#!/usr/bin/env python3
"""Lädt einen Wikipedia-Artikel über die MediaWiki-API als Hugo-Content-Bundle.

Abhängigkeiten (über uv in einer eigenen Gruppe):
    uv add --group fetch beautifulsoup4 lxml httpx

Aufruf:
    uv run --group fetch python3 fetch_wiki.py "<url-oder-titel>" -s <bereich>

Zielschema: Wurstlpedia (flache Infobox-Liste im YAML-Frontmatter,
Goldmark-Fussnoten, {{< figure >}}-Shortcodes, LaTeX-Formeln mit $ / $$,
Slug-basierte interne Links).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import unicodedata
import urllib.parse
from datetime import date
from pathlib import Path

import httpx
from bs4 import BeautifulSoup, Comment, NavigableString, Tag

# Bei häufigen Abrufen ggf. eine eigene Kontaktadresse ergänzen (Wikimedia-Richtlinie)
USER_AGENT = "WurstlpediaFetch/1.1 (https://wurstlpedia.kroesch.net/; httpx)"

# Elemente, die vor der Konvertierung aus dem Artikeltext entfernt werden
SKIP_SELECTOR = ", ".join([
    "script", "style", "noscript", "template",
    ".mw-editsection", ".mw-jump-link", ".mw-empty-elt",
    ".navbox", ".vertical-navbox", ".sistersitebox", ".sisterproject",
    ".noprint", ".catlinks", ".printfooter", ".coordinates", ".normdaten",
    ".portal", ".metadata", ".mw-cite-backlink", ".magnify", ".toc",
    ".mw-references-wrap", "ol.references",
    ".vorlage-navigationsleiste", ".vorlage-begriffsklaerung",
    ".box-verschmelzen", ".mw-authority-control",
    "#normdaten", "#coordinates", "#toc",
    "#Vorlage_Normdaten", "#Vorlage_Navigationsleiste",
])

# Rauschen innerhalb bereits extrahierter Fussnoten-Einträge
FOOTNOTE_CLEAN_SELECTOR = ".mw-cite-backlink, script, style, noscript, template, .noprint"

# Hinweiszeilen über dem eigentlichen Artikelanfang
HATNOTE_SELECTOR = ", ".join([
    ".hatnote",
    ".dablink",
    ".rellink",
    ".begriffsklaerungshinweis",
    ".vorlage-begriffsklaerungshinweis",
])

# Wikipedia-Namensräume, die im Zielwiki nicht als interne Links erscheinen sollen
IGNORED_WIKI_PREFIXES = (
    "datei:", "file:", "bild:", "image:",
    "kategorie:", "category:",
    "hilfe:", "help:",
    "wikipedia:", "projekt:", "project:",
    "spezial:", "special:",
    "diskussion:", "talk:",
    "vorlage:", "template:",
    "benutzer:", "user:",
    "portal:", "modul:", "module:",
    "mediawiki:", "medium:", "media:",
)

ALLOWED_IMAGE_EXTS = frozenset({".jpg", ".jpeg", ".png", ".webp", ".gif", ".svg"})

# Deutsche Umlaute und Eszett vor der NFKD-Normalisierung sauber ausschreiben
UMLAUT_MAP = str.maketrans({
    "ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss",
    "Ä": "ae", "Ö": "oe", "Ü": "ue", "ẞ": "ss",
})

DISPLAY_NONE_RE = re.compile(r"display\s*:\s*none", re.IGNORECASE)
# Kommas innerhalb von Wikimedia-Dateinamen (z. B. "Foo,_Bar.jpg") nicht als Trenner werten
SRCSET_RE = re.compile(r"(?:^|,\s+)(\S+)\s+(\d+(?:\.\d+)?)(?:[xw])")


# ---------------------------------------------------------------------------
# Hilfsfunktionen: URLs, Slugs, YAML, HTTP
# ---------------------------------------------------------------------------

def slugify(text: str) -> str:
    """Erzeugt einen URL-sicheren Kleinbuchstaben-Slug aus einem Titel."""
    text = urllib.parse.unquote(text).replace("_", " ").translate(UMLAUT_MAP)
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.lower()
    text = re.sub(r"[^a-z0-9]+", "-", text)
    return text.strip("-") or "artikel"


def sanitize_filename(url_or_name: str, fallback: str = "bild.jpg") -> str:
    """Bereinigt eine Bild-URL zu einem stabilen lokalen Dateinamen."""
    parsed = urllib.parse.urlparse(url_or_name)
    raw = urllib.parse.unquote(Path(parsed.path).name)
    # Führende MediaWiki-Thumbnail-Breiten wie "440px-" entfernen
    raw = re.sub(r"^\d+px-", "", raw)
    p = Path(raw)
    ext = p.suffix.lower()
    if ext not in ALLOWED_IMAGE_EXTS:
        ext = Path(fallback).suffix.lower() or ".jpg"
    stem = slugify(p.stem)[:80] or "bild"
    return f"{stem}{ext}"


def normalize_url(url: str, base_origin: str) -> str:
    """Ergänzt protokollrelative oder wurzelrelative URLs."""
    url = url.strip()
    if url.startswith("//"):
        return "https:" + url
    if url.startswith("/"):
        return base_origin + url
    return url


def parse_target(target: str, default_lang: str) -> tuple[str, str]:
    """Extrahiert (origin, page_title) aus einer Wikipedia-URL oder einem Titel."""
    t = target.strip()
    if t.startswith(("http://", "https://")):
        u = urllib.parse.urlparse(t)
        netloc = u.netloc.lower().replace(".m.wikipedia.org", ".wikipedia.org")
        origin = f"https://{netloc}"
        if "/wiki/" in u.path:
            title = urllib.parse.unquote(u.path.split("/wiki/", 1)[1]).replace("_", " ")
        else:
            qs = urllib.parse.parse_qs(u.query)
            title = qs.get("title", [""])[0].replace("_", " ")
        if not title:
            raise ValueError(f"Konnte keinen Artikeltitel aus URL extrahieren: {t}")
        return origin, title
    return f"https://{default_lang}.wikipedia.org", t.replace("_", " ")


def yaml_str(value: str) -> str:
    """Serialisiert einen String sicher als YAML-1.2-String (JSON-Untermenge)."""
    return json.dumps(value, ensure_ascii=False)


def _get_with_retry(
    client: httpx.Client,
    url: str,
    params: dict[str, str] | None = None,
) -> httpx.Response:
    """Führt einen GET-Abruf mit einem kurzen Retry bei HTTP 429 oder 503 aus."""
    for attempt in range(2):
        resp = client.get(url, params=params)
        if resp.status_code in (429, 503) and attempt == 0:
            retry_after = resp.headers.get("Retry-After", "")
            try:
                wait = min(float(retry_after), 10.0)
            except ValueError:
                wait = 2.0
            time.sleep(max(0.0, wait))
            continue
        resp.raise_for_status()
        return resp
    raise RuntimeError(f"Abruf fehlgeschlagen: {url}")


def api_get(client: httpx.Client, origin: str, params: dict[str, str]) -> dict:
    """Ruft die MediaWiki-API ab und prüft auf API-seitige Fehlermeldungen."""
    full_params = {"format": "json", "formatversion": "2", **params}
    data = _get_with_retry(client, f"{origin}/w/api.php", params=full_params).json()
    if "error" in data:
        info = data["error"].get("info", data["error"])
        raise RuntimeError(f"MediaWiki-API-Fehler: {info}")
    return data


def pick_best_image_url(img: Tag, base_origin: str) -> str:
    """Wählt die höchstauflösende Quelle aus srcset (oder Fallback auf src)."""
    srcset = img.get("srcset") or ""
    best_url = ""
    best_scale = 0.0
    if isinstance(srcset, str) and srcset:
        for url, desc in SRCSET_RE.findall(srcset.strip()):
            scale = float(desc)
            if scale > best_scale:
                best_scale = scale
                best_url = url
    src = img.get("src") or ""
    chosen = best_url or (src if isinstance(src, str) else "")
    return normalize_url(chosen, base_origin)


# ---------------------------------------------------------------------------
# Text- und Formel-Helfer
# ---------------------------------------------------------------------------

def collapse_ws(text: str) -> str:
    """Fasst Whitespace-Sequenzen zu einem einzelnen Leerzeichen zusammen."""
    return re.sub(r"[ \t\r\n]+", " ", text)


def clean_inline_md(text: str) -> str:
    """Bereinigt Leerzeichen und Satzzeichen-Abstände in Inline-Markdown."""
    text = text.replace("\xa0", " ")
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n[ \t]+", "\n", text)
    text = re.sub(r"[ \t]{2,}", " ", text)
    text = re.sub(r"\s+([,.;:!?])", r"\1", text)
    return text.strip()


def escape_shortcode_attr(text: str) -> str:
    """Escaped Backslashes und Anführungszeichen für Hugo-Shortcode-Parameter."""
    text = collapse_ws(text).strip()
    return text.replace("\\", "\\\\").replace('"', '\\"')


def extract_latex(math_container: Tag) -> str | None:
    """Liest die TeX-Quelle aus einem .mwe-math-element oder <math>-Knoten."""
    math_node = math_container if math_container.name == "math" else math_container.find("math")
    latex = ""

    if math_node is not None:
        for ann in math_node.find_all("annotation"):
            enc = (ann.get("encoding") or "").lower()
            if "tex" in enc or not enc:
                latex = ann.get_text().strip()
                break
        if not latex:
            alttext = math_node.get("alttext")
            if isinstance(alttext, str):
                latex = alttext.strip()

    if not latex:
        img = math_container.find("img")
        if img is not None:
            alt = img.get("alt")
            if isinstance(alt, str):
                latex = alt.strip()

    if not latex:
        return None

    # Äusseres MediaWiki-Wrapper-Konstrukt {\displaystyle ...} bei balancierten Klammern lösen
    prefix = "{\\displaystyle "
    if latex.startswith(prefix) and latex.endswith("}"):
        inner = latex[len(prefix):-1].strip()
        depth = 0
        balanced = True
        for ch in inner:
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth < 0:
                    balanced = False
                    break
        if balanced and depth == 0:
            latex = inner

    return latex


def has_class(tag: Tag, *names: str) -> bool:
    """Prüft, ob mindestens eine der angegebenen CSS-Klassen vorhanden ist."""
    cls = tag.get("class")
    if not cls:
        return False
    return any(n in cls for n in names)


# ---------------------------------------------------------------------------
# HTML -> Wurstlpedia-Markdown-Konverter (BeautifulSoup + lxml)
# ---------------------------------------------------------------------------

class WikiConverter:
    """Wandelt gerendertes MediaWiki-HTML in Wurstlpedia-Markdown um."""

    def __init__(
        self,
        client: httpx.Client,
        origin: str,
        bundle_dir: Path,
        download_images: bool = True,
        max_images: int = 20,
    ) -> None:
        self.client = client
        self.origin = origin
        self.bundle_dir = bundle_dir
        self.download_images = download_images
        self.max_images = max_images

        self.hatnotes: list[str] = []
        self.infobox_title: str = ""
        self.infobox_rows: list[tuple[str, str]] = []
        self.footnote_nodes: dict[str, Tag] = {}
        self.footnote_order: list[str] = []
        self.footnote_map: dict[str, int] = {}
        self.image_cache: dict[str, str] = {}
        self.used_filenames: set[str] = set()
        self.downloaded_count: int = 0
        self.warnings: list[str] = []

    def prepare(self, soup: BeautifulSoup) -> Tag:
        """Extrahiert Fussnoten, Hatnotes und Infobox und entfernt Seitenelemente."""
        content = soup.select_one("div.mw-parser-output") or soup.body or soup

        # 1. Fussnoten sichern, bevor .mw-references-wrap entfernt wird
        for ol in content.select("ol.references"):
            for li in ol.find_all("li", recursive=False):
                li_id = li.get("id")
                if isinstance(li_id, str) and li_id:
                    for junk in li.select(FOOTNOTE_CLEAN_SELECTOR):
                        junk.decompose()
                    self.footnote_nodes[li_id] = li.extract()

        # 2. Navigation, Bearbeiten-Links, Normdaten und unsichtbare Elemente löschen
        for el in list(content.select(SKIP_SELECTOR)):
            if not getattr(el, "decomposed", False):
                el.decompose()

        for el in list(content.select("[style]")):
            if getattr(el, "decomposed", False):
                continue
            style = el.get("style")
            if isinstance(style, str) and DISPLAY_NONE_RE.search(style):
                el.decompose()

        # 3. Begriffsklärungs-/Hatnote-Hinweise auf oberster Ebene herausziehen
        for el in list(content.select(HATNOTE_SELECTOR)):
            if getattr(el, "decomposed", False) or el.find_parent("table") is not None:
                continue
            md = clean_inline_md(self.render_inline(el))
            if md:
                self.hatnotes.append(md)
            el.decompose()

        # 4. Erste Infobox extrahieren und Infobox-Tabellen aus dem Fliesstext nehmen
        for table in list(content.find_all("table")):
            if getattr(table, "decomposed", False):
                continue
            if self._is_infobox(table):
                if not self.infobox_rows:
                    self._extract_infobox(table)
                table.decompose()

        return content

    @staticmethod
    def _is_infobox(table: Tag) -> bool:
        """Erkennt typische Wikipedia-Infoboxen über Klasse oder Vorlagen-ID."""
        if has_class(table, "infobox"):
            return True
        tid = table.get("id")
        return isinstance(tid, str) and tid.lower().startswith("vorlage_infobox")

    def _extract_infobox(self, table: Tag) -> None:
        """Überführt Infobox-Zeilen in eine flache (key, value)-Liste."""
        caption = table.find("caption", recursive=False)
        if caption is not None:
            self.infobox_title = collapse_ws(caption.get_text()).strip()

        rows: list[Tag] = []
        for ch in table.children:
            if not isinstance(ch, Tag):
                continue
            if ch.name == "tr":
                rows.append(ch)
            elif ch.name in ("tbody", "thead"):
                rows.extend(ch.find_all("tr", recursive=False))

        for idx, tr in enumerate(rows):
            cells = tr.find_all(["th", "td"], recursive=False)
            if not cells:
                continue

            # Einzelne durchgehende Zelle (Titelzeile, Bildzeile oder Zwischenüberschrift)
            if len(cells) == 1:
                cell = cells[0]
                if cell.find("img") is not None and not collapse_ws(cell.get_text()).strip():
                    continue
                txt = clean_inline_md(self.render_cell(cell, sep=", "))
                if not txt:
                    continue
                if idx == 0 and not self.infobox_title:
                    self.infobox_title = re.sub(r"\*+", "", txt).strip()
                elif cell.name == "th":
                    self.infobox_rows.append((re.sub(r"\*+", "", txt).strip(), ""))
                continue

            # Reguläre Schlüssel-/Wert-Zeile
            key_text = collapse_ws(cells[0].get_text()).replace("\xa0", " ").strip()
            key_text = re.sub(r":\s*$", "", key_text)
            val_parts = [self.render_cell(c, sep=", ") for c in cells[1:]]
            val_text = ", ".join(p for p in val_parts if p)
            if key_text and val_text:
                self.infobox_rows.append((key_text, val_text))

    # --- Bilder ---

    def _fetch_image(self, url: str) -> str:
        """Lädt ein Bild einmalig ins Bundle-Verzeichnis und liefert den Dateinamen."""
        if url in self.image_cache:
            return self.image_cache[url]

        filename = sanitize_filename(url)
        stem, ext = Path(filename).stem, Path(filename).suffix
        candidate = filename
        n = 2
        while candidate in self.used_filenames:
            candidate = f"{stem}-{n}{ext}"
            n += 1
        self.used_filenames.add(candidate)

        if not self.download_images:
            self.image_cache[url] = candidate
            return candidate
        if self.downloaded_count >= self.max_images:
            self.warnings.append(f"Bildlimit ({self.max_images}) erreicht, überspringe: {url}")
            self.image_cache[url] = candidate
            return candidate

        try:
            self.bundle_dir.mkdir(parents=True, exist_ok=True)
            data = _get_with_retry(self.client, url).content
            (self.bundle_dir / candidate).write_bytes(data)
            self.downloaded_count += 1
            time.sleep(0.15)
        except (httpx.HTTPError, RuntimeError, OSError) as exc:
            self.warnings.append(f"Bild-Download fehlgeschlagen ({url}): {exc}")

        self.image_cache[url] = candidate
        return candidate

    def render_figure(self, node: Tag) -> str:
        """Rendert <figure>, .thumb oder Galerie-Boxen als {{< figure >}}-Shortcode."""
        img = node.find("img")
        if img is None:
            return ""
        url = pick_best_image_url(img, self.origin)
        if not url:
            return ""
        filename = self._fetch_image(url)

        cap_node = node.select_one("figcaption, .thumbcaption, .gallerytext")
        caption = clean_inline_md(self.render_inline(cap_node)) if cap_node is not None else ""
        alt_attr = img.get("alt")
        alt = collapse_ws(alt_attr).strip() if isinstance(alt_attr, str) else ""

        parts = [f'src="{escape_shortcode_attr(filename)}"']
        if caption:
            parts.append(f'caption="{escape_shortcode_attr(caption)}"')
        elif alt:
            parts.append(f'alt="{escape_shortcode_attr(alt)}"')
        return "{{< figure " + " ".join(parts) + " >}}"

    # --- Links ---

    def render_link(self, node: Tag) -> str:
        """Wandelt interne Wiki-Links in Slugs und erhält externe Links."""
        label = clean_inline_md(self.render_inline(node))
        href_attr = node.get("href")
        href = href_attr.strip() if isinstance(href_attr, str) else ""
        if not href or not label:
            return label

        if href.startswith("#"):
            return f"[{label}]({href})"

        if href.startswith("/wiki/"):
            raw_title = urllib.parse.unquote(href[len("/wiki/"):])
            frag = ""
            if "#" in raw_title:
                raw_title, frag = raw_title.split("#", 1)
            if raw_title.lower().startswith(IGNORED_WIKI_PREFIXES):
                return label
            slug = slugify(raw_title)
            if frag:
                return f"[{label}]({slug}#{slugify(frag)})"
            return f"[{label}]({slug})"

        # Rotlinks auf noch nicht existierende Wikipedia-Artikel ebenfalls als Slug übernehmen
        if href.startswith("/w/index.php") or has_class(node, "new"):
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(href).query)
            title = qs.get("title", [""])[0]
            if title and not title.lower().startswith(IGNORED_WIKI_PREFIXES):
                return f"[{label}]({slugify(title)})"
            return label

        full_url = normalize_url(href, self.origin)
        if full_url.startswith(("http://", "https://", "mailto:")):
            return f"[{label}]({full_url})"
        return label

    # --- Fussnoten ---

    def register_footnote(self, ref_id: str) -> int | None:
        """Vergibt eine fortlaufende Fussnotennummer (Wiederverwendung inklusive)."""
        raw_key = ref_id.lstrip("#")
        key = urllib.parse.unquote(raw_key)
        if key not in self.footnote_nodes:
            if raw_key in self.footnote_nodes:
                key = raw_key
            else:
                return None
        if key not in self.footnote_map:
            self.footnote_order.append(key)
            self.footnote_map[key] = len(self.footnote_order)
        return self.footnote_map[key]

    def render_footnotes_section(self) -> str:
        """Erzeugt den abschliessenden Goldmark-Fussnotenblock unter ## Einzelnachweise."""
        if not self.footnote_order:
            return ""
        lines = ["## Einzelnachweise", ""]
        for ref_id in self.footnote_order:
            num = self.footnote_map[ref_id]
            li = self.footnote_nodes[ref_id]
            text = clean_inline_md(self.render_inline(li, keep_br=" ")) or "(ohne Text)"
            lines.append(f"[^{num}]: {text}")
        return "\n".join(lines)

    # --- Inline-Konvertierung ---

    def _render_inline_node(self, ch: object, keep_br: str) -> str:
        if isinstance(ch, Comment):
            return ""
        if isinstance(ch, NavigableString):
            return str(ch)
        if not isinstance(ch, Tag):
            return ""

        name = ch.name
        if name == "br":
            return keep_br
        if name == "sup" and has_class(ch, "reference"):
            a = ch.find("a")
            if a is not None and isinstance(a.get("href"), str):
                num = self.register_footnote(a["href"])
                if num is not None:
                    return f"[^{num}]"
            return ""
        if (name in ("span", "div") and has_class(ch, "mwe-math-element")) or name == "math":
            latex = extract_latex(ch)
            return f"${collapse_ws(latex)}$" if latex else ""
        if name == "a":
            if ch.find("img") is not None and not collapse_ws(ch.get_text()).strip():
                img = ch.find("img")
                alt = img.get("alt") if img else ""
                if isinstance(alt, str) and alt.strip() and not has_class(ch, "mw-file-description"):
                    return alt.strip()
                return ""
            return self.render_link(ch)
        if name in ("b", "strong"):
            return self._wrap_emphasis(self.render_inline(ch, keep_br=keep_br), "**")
        if name in ("i", "em"):
            return self._wrap_emphasis(self.render_inline(ch, keep_br=keep_br), "*")
        if name in ("code", "tt", "kbd", "samp"):
            inner = ch.get_text().replace("\n", " ")
            if not inner:
                return ""
            fence = "``" if "`" in inner else "`"
            return f"{fence}{inner}{fence}"
        if name == "img":
            # Kleine Inline-Icons (Flaggen, Symbole) im Fliesstext und in Tabellen überspringen
            return ""
        if name == "q":
            inner = clean_inline_md(self.render_inline(ch, keep_br=keep_br))
            return f"„{inner}“" if inner else ""
        return self.render_inline(ch, keep_br=keep_br)

    @staticmethod
    def _wrap_emphasis(raw: str, marker: str) -> str:
        """Lässt Rand-Leerzeichen ausserhalb der Markdown-Marker stehen."""
        inner = clean_inline_md(raw)
        if not inner:
            return ""
        lead = " " if raw[:1].isspace() else ""
        trail = " " if raw[-1:].isspace() else ""
        return f"{lead}{marker}{inner}{marker}{trail}"

    def render_inline(self, node: Tag, keep_br: str = " ") -> str:
        """Konvertiert alle Kindknoten eines Tags als Inline-Markdown."""
        return "".join(self._render_inline_node(ch, keep_br) for ch in node.children)

    def render_cell(self, cell: Tag, sep: str) -> str:
        """Rendert Tabellen- und Infobox-Zellen inklusive eingebetteter ul/ol-Listen."""
        chunks: list[str] = []
        buf: list[str] = []

        def flush() -> None:
            if buf:
                text = clean_inline_md("".join(buf))
                if text:
                    chunks.append(text)
                buf.clear()

        for ch in cell.children:
            if isinstance(ch, Tag) and ch.name in ("ul", "ol"):
                flush()
                for li in ch.find_all("li", recursive=False):
                    item = self.render_cell(li, sep=sep)
                    if item:
                        chunks.append(item)
            else:
                buf.append(self._render_inline_node(ch, keep_br=sep))
        flush()
        return sep.join(chunks)

    # --- Block-Konvertierung ---

    def render_table(self, table: Tag) -> str:
        """Konvertiert eine reguläre HTML-Tabelle in eine Markdown-Tabelle (inkl. colspan)."""
        raw_rows: list[list[str]] = []
        for ch in table.children:
            if not isinstance(ch, Tag):
                continue
            if ch.name == "tr":
                raw_rows.append(self._parse_table_row(ch))
            elif ch.name in ("thead", "tbody", "tfoot"):
                for sub in ch.find_all("tr", recursive=False):
                    raw_rows.append(self._parse_table_row(sub))

        raw_rows = [cells for cells in raw_rows if any(c.strip() for c in cells)]
        if not raw_rows:
            return ""

        max_cols = max(len(cells) for cells in raw_rows)
        if max_cols == 0:
            return ""

        def fmt_row(cells: list[str]) -> str:
            padded = cells + [""] * (max_cols - len(cells))
            return "| " + " | ".join(c.replace("|", "\\|") for c in padded) + " |"

        lines = [fmt_row(raw_rows[0]), "| " + " | ".join(["---"] * max_cols) + " |"]
        lines.extend(fmt_row(cells) for cells in raw_rows[1:])
        return "\n".join(lines)

    def _parse_table_row(self, tr: Tag) -> list[str]:
        cells: list[str] = []
        for c in tr.find_all(["th", "td"], recursive=False):
            cells.append(self.render_cell(c, sep="; "))
            colspan_attr = c.get("colspan", "1")
            try:
                span = max(1, int(str(colspan_attr)))
            except ValueError:
                span = 1
            cells.extend([""] * (span - 1))
        return cells

    def render_list(self, node: Tag, ordered: bool, indent: int = 0) -> str:
        """Konvertiert verschachtelte ul/ol-Listen in Markdown-Listen."""
        lines: list[str] = []
        prefix_space = "  " * indent
        idx = 1
        for li in node.find_all("li", recursive=False):
            inline_parts: list[str] = []
            sublists: list[str] = []
            for sub in li.children:
                if isinstance(sub, Comment):
                    continue
                if isinstance(sub, Tag) and sub.name in ("ul", "ol"):
                    sub_md = self.render_list(sub, ordered=(sub.name == "ol"), indent=indent + 1)
                    if sub_md:
                        sublists.append(sub_md)
                elif isinstance(sub, Tag) and sub.name == "p":
                    inline_parts.append(self.render_inline(sub) + " ")
                else:
                    inline_parts.append(self._render_inline_node(sub, keep_br=" "))

            item_text = clean_inline_md("".join(inline_parts))
            bullet = f"{idx}." if ordered else "*"
            if item_text or sublists:
                lines.append(f"{prefix_space}{bullet} {item_text}".rstrip())
                lines.extend(sublists)
                idx += 1
        return "\n".join(lines)

    def render_heading(self, h_node: Tag) -> str:
        """Konvertiert Überschriften auf Ebene h2 bis h4; filtert bestehende Einzelnachweise."""
        level = int(h_node.name[1])
        text = clean_inline_md(self.render_inline(h_node))
        if not text:
            return ""
        # Original-Überschrift auslassen, damit Goldmark die Fussnoten sauber ans Ende setzt
        if level == 2 and text.lower() in ("einzelnachweise", "belege"):
            return ""
        level = max(2, min(4, level))
        return f"{'#' * level} {text}"

    @staticmethod
    def _single_math_child(tag: Tag) -> Tag | None:
        """Erkennt Absätze oder dd-Blöcke, die ausschliesslich eine Formel enthalten."""
        meaningful = [
            c for c in tag.children
            if not isinstance(c, Comment)
            and not (isinstance(c, NavigableString) and not str(c).strip())
        ]
        if len(meaningful) == 1 and isinstance(meaningful[0], Tag):
            only = meaningful[0]
            if has_class(only, "mwe-math-element") or only.name == "math":
                return only
        return None

    def render_blocks(self, node: Tag) -> list[str]:
        """Durchläuft die Block-Elemente des Artikelrumpfs rekursiv."""
        blocks: list[str] = []
        for ch in node.children:
            if isinstance(ch, Comment):
                continue
            if isinstance(ch, NavigableString):
                txt = collapse_ws(str(ch)).strip()
                if txt:
                    blocks.append(txt)
                continue
            if not isinstance(ch, Tag):
                continue

            name = ch.name
            # Neue MediaWiki-Kapselung: <div class="mw-heading mw-heading2"><h2>...</h2></div>
            if name == "div" and has_class(ch, "mw-heading"):
                h = ch.find(["h2", "h3", "h4", "h5", "h6"])
                if h is not None:
                    md = self.render_heading(h)
                    if md:
                        blocks.append(md)
                continue

            if name in ("h2", "h3", "h4", "h5", "h6"):
                md = self.render_heading(ch)
                if md:
                    blocks.append(md)
            elif name == "figure" or (name == "div" and has_class(ch, "thumb")):
                md = self.render_figure(ch)
                if md:
                    blocks.append(md)
            elif name == "ul" and has_class(ch, "gallery"):
                for box in ch.select("li.gallerybox"):
                    md = self.render_figure(box)
                    if md:
                        blocks.append(md)
            elif name == "p":
                math_el = self._single_math_child(ch)
                if math_el is not None:
                    latex = extract_latex(math_el)
                    if latex:
                        blocks.append(f"$$\n{latex}\n$$")
                        continue
                md = clean_inline_md(self.render_inline(ch))
                if md:
                    blocks.append(md)
            elif name in ("ul", "ol"):
                md = self.render_list(ch, ordered=(name == "ol"))
                if md:
                    blocks.append(md)
            elif name == "dl":
                for sub in ch.children:
                    if not isinstance(sub, Tag):
                        continue
                    if sub.name == "dt":
                        t = clean_inline_md(self.render_inline(sub))
                        if t:
                            blocks.append(f"**{t}**")
                    elif sub.name == "dd":
                        math_el = self._single_math_child(sub)
                        if math_el is not None:
                            latex = extract_latex(math_el)
                            if latex:
                                blocks.append(f"$$\n{latex}\n$$")
                                continue
                        t = clean_inline_md(self.render_inline(sub))
                        if t:
                            blocks.append(t)
            elif name == "blockquote":
                inner_blocks = self.render_blocks(ch)
                if inner_blocks:
                    quoted = "\n>\n".join(
                        "\n".join(f"> {line}" for line in blk.splitlines())
                        for blk in inner_blocks
                    )
                    blocks.append(quoted)
            elif name == "pre":
                code_text = ch.get_text().rstrip("\n")
                if code_text:
                    # Vier Backticks wählen, falls der Code selbst drei Backticks enthält
                    triple = "`" * 3
                    fence = "`" * 4 if triple in code_text else triple
                    blocks.append(f"{fence}\n{code_text}\n{fence}")
            elif name == "table":
                if not self._is_infobox(ch):
                    md = self.render_table(ch)
                    if md:
                        blocks.append(md)
            elif name in ("div", "section"):
                if has_class(ch, "mwe-math-element"):
                    latex = extract_latex(ch)
                    if latex:
                        blocks.append(f"$$\n{latex}\n$$")
                        continue
                blocks.extend(self.render_blocks(ch))
        return blocks

    def convert(self, markup: str) -> str:
        """Parst das Artikel-HTML und liefert den fertigen Markdown-Rumpf."""
        soup = BeautifulSoup(markup, "lxml")
        content = self.prepare(soup)
        blocks = self.render_blocks(content)
        footnotes_md = self.render_footnotes_section()
        if footnotes_md:
            blocks.append(footnotes_md)
        return "\n\n".join(blocks).strip() + "\n"


# ---------------------------------------------------------------------------
# Frontmatter & MediaWiki-API-Abruf
# ---------------------------------------------------------------------------

def build_front_matter(
    title: str,
    description: str,
    pub_date: str,
    lastmod: str,
    categories: list[str],
    source_url: str,
    hatnote: str,
    infobox_title: str,
    infobox_rows: list[tuple[str, str]],
) -> str:
    """Baut das YAML-Frontmatter im Wurstlpedia-Schema zusammen."""
    lines = [
        "---",
        f"title: {yaml_str(title)}",
        f"date: {pub_date}",
        f"lastmod: {lastmod}",
    ]
    if description:
        lines.append(f"description: {yaml_str(description)}")
    if hatnote:
        lines.append(f"hatnote: {yaml_str(hatnote)}")
    if categories:
        lines.append("categories:")
        lines.extend(f"  - {yaml_str(cat)}" for cat in categories)
    lines.append(f"source_url: {yaml_str(source_url)}")
    lines.append(f"license: {yaml_str('CC BY-SA 4.0')}")
    if infobox_title and infobox_title != title:
        lines.append(f"infobox_title: {yaml_str(infobox_title)}")
    if infobox_rows:
        lines.append("infobox:")
        for k, v in infobox_rows:
            lines.append(f"  - key: {yaml_str(k)}")
            lines.append(f"    value: {yaml_str(v)}")
    lines.append("---")
    return "\n".join(lines)


def fetch_article_data(client: httpx.Client, origin: str, title: str) -> dict:
    """Lädt Artikel-HTML, Kategorien, Kurzbeschreibung und Versions-Metadaten."""
    parse_resp = api_get(client, origin, {
        "action": "parse",
        "page": title,
        "redirects": "1",
        "prop": "text|categories|revid",
        "disableeditsection": "1",
        "disabletoc": "1",
    })
    parsed = parse_resp["parse"]
    resolved_title = parsed["title"]
    revid = parsed.get("revid")
    raw_html = parsed.get("text", "")

    categories: list[str] = []
    for cat in parsed.get("categories", []):
        if isinstance(cat, dict):
            if cat.get("hidden"):
                continue
            name = cat.get("category") or cat.get("*") or ""
        else:
            name = str(cat)
        name = name.replace("_", " ").strip()
        if name:
            categories.append(name)

    description = ""
    lastmod = date.today().isoformat()
    try:
        meta_resp = api_get(client, origin, {
            "action": "query",
            "titles": resolved_title,
            "prop": "description|revisions",
            "rvprop": "timestamp",
        })
        pages = meta_resp.get("query", {}).get("pages", [])
        if pages:
            page = pages[0]
            description = page.get("description", "").strip()
            revs = page.get("revisions", [])
            if revs and revs[0].get("timestamp"):
                lastmod = revs[0]["timestamp"]
    except (httpx.HTTPError, RuntimeError):
        # Fehlende Kurzbeschreibung oder Zeitstempel sollen den Import nicht abbrechen
        pass

    encoded_title = urllib.parse.quote(resolved_title.replace(" ", "_"), safe="():,")
    canonical_url = f"{origin}/wiki/{encoded_title}"
    source_url = f"{canonical_url}?oldid={revid}" if revid else canonical_url

    return {
        "title": resolved_title,
        "html": raw_html,
        "categories": categories,
        "description": description,
        "lastmod": lastmod,
        "source_url": source_url,
    }


def main(argv: list[str] | None = None) -> int:
    """CLI-Einstiegspunkt für den Wikipedia-Import."""
    ap = argparse.ArgumentParser(
        description="Lädt einen Wikipedia-Artikel über die MediaWiki-API und speichert ihn als Hugo-Content-Bundle."
    )
    ap.add_argument("target", help="Wikipedia-URL oder Artikeltitel")
    ap.add_argument("-o", "--out", default="content/artikel", help="Basisverzeichnis (Standard: content/artikel)")
    ap.add_argument("-s", "--section", default="", help="Unterordner unterhalb von --out (z. B. filme)")
    ap.add_argument("--slug", default="", help="Eigener Bundle-Ordnername")
    ap.add_argument("--lang", default="de", help="Sprachcode bei blossem Titel (Standard: de)")
    ap.add_argument("--no-images", action="store_true", help="Keine Bilder herunterladen")
    ap.add_argument("--max-images", type=int, default=20, help="Maximale Anzahl geladener Bilder (Standard: 20)")
    ap.add_argument("--overwrite", action="store_true", help="Bestehende index.md überschreiben")
    args = ap.parse_args(argv)

    with httpx.Client(
        headers={"User-Agent": USER_AGENT},
        timeout=30.0,
        follow_redirects=True,
    ) as client:
        try:
            origin, title = parse_target(args.target, args.lang)
            article = fetch_article_data(client, origin, title)
        except (ValueError, RuntimeError, httpx.HTTPError) as exc:
            print(f"Fehler beim Abruf: {exc}", file=sys.stderr)
            return 1

        slug = slugify(args.slug) if args.slug else slugify(article["title"])
        base_dir = Path(args.out)
        if args.section:
            base_dir = base_dir / slugify(args.section)
        bundle_dir = base_dir / slug
        index_path = bundle_dir / "index.md"

        if index_path.exists() and not args.overwrite:
            print(f"Abbruch: {index_path} existiert bereits (mit --overwrite ersetzen).", file=sys.stderr)
            return 1

        conv = WikiConverter(
            client=client,
            origin=origin,
            bundle_dir=bundle_dir,
            download_images=not args.no_images,
            max_images=args.max_images,
        )
        body_md = conv.convert(article["html"])

    fm = build_front_matter(
        title=article["title"],
        description=article["description"],
        pub_date=date.today().isoformat(),
        lastmod=article["lastmod"],
        categories=article["categories"],
        source_url=article["source_url"],
        hatnote=" ".join(conv.hatnotes),
        infobox_title=conv.infobox_title,
        infobox_rows=conv.infobox_rows,
    )

    try:
        bundle_dir.mkdir(parents=True, exist_ok=True)
        index_path.write_text(f"{fm}\n\n{body_md}", encoding="utf-8")
    except OSError as exc:
        print(f"Fehler beim Schreiben von {index_path}: {exc}", file=sys.stderr)
        return 1

    print(
        f"Gespeichert: {index_path} "
        f"({conv.downloaded_count} Bild(er), "
        f"{len(conv.footnote_order)} Fussnote(n), "
        f"{len(conv.infobox_rows)} Infobox-Zeile(n))"
    )
    for w in conv.warnings:
        print(f"Hinweis: {w}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())