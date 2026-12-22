#!/usr/bin/env python3
"""Fetch a Wikipedia article via the MediaWiki API and save it as a Hugo page bundle.

Pure Python 3 standard library (no external dependencies).
Target schema: Wurstlpedia (flat infobox YAML list, Goldmark footnotes,
{{< figure >}} shortcodes, $ / $$ LaTeX math, slug-based internal links).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import date
from html.parser import HTMLParser
from pathlib import Path
from typing import Iterator

USER_AGENT = "WurstlpediaFetch/1.0 (https://wurstlpedia.kroesch.net/; python-urllib)"

VOID_TAGS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
})

SKIP_TAGS = frozenset({"script", "style", "noscript", "template"})

SKIP_CLASSES = frozenset({
    "mw-editsection",
    "mw-jump-link",
    "mw-empty-elt",
    "navbox",
    "vertical-navbox",
    "sistersitebox",
    "sisterproject",
    "noprint",
    "catlinks",
    "printfooter",
    "coordinates",
    "normdaten",
    "portal",
    "metadata",
    "mw-cite-backlink",
    "magnify",
    "toc",
    "mw-references-wrap",
    "references",
    "vorlage-navigationsleiste",
    "vorlage-begriffsklaerung",
    "box-verschmelzen",
    "mw-authority-control",
})

SKIP_IDS = frozenset({
    "normdaten",
    "coordinates",
    "toc",
    "Vorlage_Normdaten",
    "Vorlage_Navigationsleiste",
})

HATNOTE_CLASSES = frozenset({
    "hatnote",
    "dablink",
    "rellink",
    "begriffsklaerungshinweis",
    "vorlage-begriffsklaerungshinweis",
})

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

UMLAUT_MAP = str.maketrans({
    "ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss",
    "Ä": "ae", "Ö": "oe", "Ü": "ue", "ẞ": "ss",
})


# ---------------------------------------------------------------------------
# Lightweight DOM (stdlib html.parser)
# ---------------------------------------------------------------------------

@dataclass
class Node:
    tag: str  # "#document", "#text", or lowercase HTML tag name
    attrs: dict[str, str] = field(default_factory=dict)
    children: list[Node] = field(default_factory=list)
    parent: Node | None = field(default=None, repr=False)
    text: str = ""

    @property
    def classes(self) -> set[str]:
        cls = self.attrs.get("class", "")
        return set(cls.split()) if cls else set()

    def has_class(self, *names: str) -> bool:
        c = self.classes
        return any(n in c for n in names)

    def has_any_class(self, names: frozenset[str] | set[str]) -> bool:
        return bool(self.classes & names)

    @property
    def node_id(self) -> str:
        return self.attrs.get("id", "")

    def iter_descendants(self) -> Iterator[Node]:
        for ch in self.children:
            yield ch
            yield from ch.iter_descendants()

    def find_first(self, tag: str | None = None, class_name: str | None = None) -> Node | None:
        for n in self.iter_descendants():
            if tag is not None and n.tag != tag:
                continue
            if class_name is not None and class_name not in n.classes:
                continue
            return n
        return None

    def find_all(self, tag: str | None = None, class_name: str | None = None) -> list[Node]:
        out: list[Node] = []
        for n in self.iter_descendants():
            if tag is not None and n.tag != tag:
                continue
            if class_name is not None and class_name not in n.classes:
                continue
            out.append(n)
        return out

    def text_content(self) -> str:
        if self.tag == "#text":
            return self.text
        if self.tag in SKIP_TAGS:
            return ""
        return "".join(ch.text_content() for ch in self.children)

    def remove(self) -> None:
        if self.parent is not None and self in self.parent.children:
            self.parent.children.remove(self)
            self.parent = None


class DOMBuilder(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = Node("#document")
        self.stack: list[Node] = [self.root]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        attr_dict = {k.lower(): (v if v is not None else "") for k, v in attrs}
        node = Node(tag=tag, attrs=attr_dict, parent=self.stack[-1])
        self.stack[-1].children.append(node)
        if tag not in VOID_TAGS:
            self.stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        attr_dict = {k.lower(): (v if v is not None else "") for k, v in attrs}
        node = Node(tag=tag, attrs=attr_dict, parent=self.stack[-1])
        self.stack[-1].children.append(node)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in VOID_TAGS:
            return
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                break

    def handle_data(self, data: str) -> None:
        if data:
            self.stack[-1].children.append(Node(tag="#text", text=data, parent=self.stack[-1]))


def parse_html(markup: str) -> Node:
    builder = DOMBuilder()
    builder.feed(markup)
    builder.close()
    return builder.root


# ---------------------------------------------------------------------------
# Helpers: URL, slug, YAML, HTTP
# ---------------------------------------------------------------------------

def slugify(text: str) -> str:
    text = urllib.parse.unquote(text).replace("_", " ").translate(UMLAUT_MAP)
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.lower()
    text = re.sub(r"[^a-z0-9]+", "-", text)
    return text.strip("-") or "artikel"


def sanitize_filename(url_or_name: str, fallback: str = "bild.jpg") -> str:
    parsed = urllib.parse.urlparse(url_or_name)
    raw = urllib.parse.unquote(Path(parsed.path).name)
    # Strip leading MediaWiki thumbnail size prefix like "440px-"
    raw = re.sub(r"^\d+px-", "", raw)
    p = Path(raw)
    ext = p.suffix.lower()
    if ext not in ALLOWED_IMAGE_EXTS:
        ext = Path(fallback).suffix.lower() or ".jpg"
    stem = slugify(p.stem)[:80] or "bild"
    return f"{stem}{ext}"


def normalize_url(url: str, base_origin: str) -> str:
    url = url.strip()
    if url.startswith("//"):
        return "https:" + url
    if url.startswith("/"):
        return base_origin + url
    return url


def parse_target(target: str, default_lang: str) -> tuple[str, str]:
    """Return (origin, page_title) from either a Wikipedia URL or a bare title."""
    t = target.strip()
    if t.startswith(("http://", "https://")):
        u = urllib.parse.urlparse(t)
        netloc = u.netloc.lower().replace(".m.wikipedia.org", ".wikipedia.org")
        origin = f"https://{netloc}"
        path = u.path
        if "/wiki/" in path:
            title = urllib.parse.unquote(path.split("/wiki/", 1)[1]).replace("_", " ")
        else:
            qs = urllib.parse.parse_qs(u.query)
            title = qs.get("title", [""])[0].replace("_", " ")
        if not title:
            raise ValueError(f"Konnte keinen Artikeltitel aus URL extrahieren: {t}")
        return origin, title
    return f"https://{default_lang}.wikipedia.org", t.replace("_", " ")


def yaml_str(value: str) -> str:
    # YAML 1.2 is a strict superset of JSON; double-quoted JSON strings are always safe.
    return json.dumps(value, ensure_ascii=False)


def http_get_bytes(url: str, timeout: int = 30) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def api_get(origin: str, params: dict[str, str]) -> dict:
    full_params = {"format": "json", "formatversion": "2", **params}
    url = f"{origin}/w/api.php?{urllib.parse.urlencode(full_params)}"
    data = json.loads(http_get_bytes(url).decode("utf-8"))
    if "error" in data:
        info = data["error"].get("info", data["error"])
        raise RuntimeError(f"MediaWiki-API-Fehler: {info}")
    return data


def pick_best_image_url(img: Node, base_origin: str) -> str:
    srcset = img.attrs.get("srcset", "")
    best_url = ""
    best_scale = 0.0
    if srcset:
        for url, desc in re.findall(r"(?:^|,\s+)(\S+)\s+(\d+(?:\.\d+)?)(?:[xw])", srcset.strip()):
            scale = float(desc)
            if scale > best_scale:
                best_scale = scale
                best_url = url
    chosen = best_url or img.attrs.get("src", "")
    return normalize_url(chosen, base_origin)


# ---------------------------------------------------------------------------
# HTML -> Wurstlpedia Markdown Converter
# ---------------------------------------------------------------------------

def collapse_ws(text: str) -> str:
    return re.sub(r"[ \t\r\n]+", " ", text)


def clean_inline_md(text: str) -> str:
    text = text.replace("\xa0", " ")
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n[ \t]+", "\n", text)
    text = re.sub(r"[ \t]{2,}", " ", text)
    text = re.sub(r"\s+([,.;:!?])", r"\1", text)
    return text.strip()


def escape_shortcode_attr(text: str) -> str:
    text = collapse_ws(text).strip()
    return text.replace("\\", "\\\\").replace('"', '\\"')


def extract_latex(math_container: Node) -> tuple[str, bool] | None:
    """Return (latex, is_block) from a MediaWiki .mwe-math-element or <math> node."""
    math_node = math_container if math_container.tag == "math" else math_container.find_first("math")
    latex = ""
    is_block = math_container.has_class("mwe-math-element-block")

    if math_node is not None:
        if math_node.attrs.get("display", "").lower() == "block":
            is_block = True
        for ann in math_node.find_all("annotation"):
            enc = ann.attrs.get("encoding", "").lower()
            if "tex" in enc or not enc:
                latex = ann.text_content().strip()
                break
        if not latex:
            latex = math_node.attrs.get("alttext", "").strip()

    if not latex:
        img = math_container.find_first("img")
        if img is not None:
            alt = img.attrs.get("alt", "").strip()
            if alt:
                latex = alt

    if not latex:
        return None

    # Strip outer MediaWiki display wrappers like {\displaystyle ...} if cleanly balanced
    if latex.startswith("{\\displaystyle ") and latex.endswith("}"):
        inner = latex[len("{\\displaystyle "): -1].strip()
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

    return latex, is_block


def is_skip_node(node: Node) -> bool:
    if node.tag in SKIP_TAGS:
        return True
    if node.node_id in SKIP_IDS:
        return True
    if node.has_any_class(SKIP_CLASSES):
        return True
    # Inline display:none elements
    style = node.attrs.get("style", "").replace(" ", "").lower()
    if "display:none" in style:
        return True
    return False


class WikiConverter:
    def __init__(
        self,
        origin: str,
        bundle_dir: Path,
        download_images: bool = True,
        max_images: int = 20,
    ) -> None:
        self.origin = origin
        self.bundle_dir = bundle_dir
        self.download_images = download_images
        self.max_images = max_images

        self.hatnotes: list[str] = []
        self.infobox_title: str = ""
        self.infobox_rows: list[tuple[str, str]] = []
        self.footnote_nodes: dict[str, Node] = {}
        self.footnote_order: list[str] = []
        self.footnote_map: dict[str, int] = {}
        self.image_cache: dict[str, str] = {}
        self.used_filenames: set[str] = set()
        self.downloaded_count: int = 0
        self.warnings: list[str] = []

    # --- Pre-extraction ---

    def prepare(self, root: Node) -> None:
        # 1. Collect footnote definitions before stripping .references
        for ol in root.find_all("ol", class_name="references"):
            for li in ol.children:
                if li.tag == "li" and li.node_id:
                    self.footnote_nodes[li.node_id] = li

        # 2. Extract hatnote(s)
        for node in list(root.iter_descendants()):
            if node.parent is None:
                continue
            if node.has_any_class(HATNOTE_CLASSES) and not self._inside_table(node):
                md = clean_inline_md(self.render_inline(node))
                if md:
                    self.hatnotes.append(md)
                node.remove()

        # 3. Extract first infobox (and drop any extra empty boxes)
        for table in list(root.find_all("table")):
            if table.parent is None:
                continue
            if self._is_infobox(table):
                if not self.infobox_rows:
                    self._extract_infobox(table)
                table.remove()

    @staticmethod
    def _inside_table(node: Node) -> bool:
        cur = node.parent
        while cur is not None:
            if cur.tag == "table":
                return True
            cur = cur.parent
        return False

    @staticmethod
    def _is_infobox(table: Node) -> bool:
        if table.has_class("infobox"):
            return True
        tid = table.node_id.lower()
        if tid.startswith("vorlage_infobox"):
            return True
        return False

    def _extract_infobox(self, table: Node) -> None:
        caption = table.find_first("caption")
        if caption is not None:
            self.infobox_title = collapse_ws(caption.text_content()).strip()

        rows: list[Node] = []
        for ch in table.children:
            if ch.tag == "tr":
                rows.append(ch)
            elif ch.tag in ("tbody", "thead"):
                rows.extend(r for r in ch.children if r.tag == "tr")

        for idx, tr in enumerate(rows):
            cells = [c for c in tr.children if c.tag in ("th", "td")]
            if not cells:
                continue

            # Single spanning cell (title row, poster row, or section subheader)
            if len(cells) == 1:
                cell = cells[0]
                if cell.find_first("img") is not None and not collapse_ws(cell.text_content()).strip():
                    continue
                txt = clean_inline_md(self.render_inline(cell, keep_br=", "))
                if not txt:
                    continue
                if idx == 0 and not self.infobox_title:
                    self.infobox_title = re.sub(r"\*+", "", txt).strip()
                elif cell.tag == "th":
                    self.infobox_rows.append((re.sub(r"\*+", "", txt).strip(), ""))
                continue

            # Standard key / value row
            key_text = collapse_ws(cells[0].text_content()).replace("\xa0", " ").strip()
            key_text = re.sub(r":\s*$", "", key_text)
            val_text = clean_inline_md(self.render_inline(cells[1], keep_br=", "))
            # Join multiple value cells if a row has >2 cells
            if len(cells) > 2:
                extra = [clean_inline_md(self.render_inline(c, keep_br=", ")) for c in cells[2:]]
                extra = [e for e in extra if e]
                if extra:
                    val_text = ", ".join([val_text, *extra]) if val_text else ", ".join(extra)
            if key_text and val_text:
                self.infobox_rows.append((key_text, val_text))

    # --- Images ---

    def _fetch_image(self, url: str) -> str:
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
            data = http_get_bytes(url)
            (self.bundle_dir / candidate).write_bytes(data)
            self.downloaded_count += 1
            time.sleep(0.15)
        except Exception as exc:
            self.warnings.append(f"Bild-Download fehlgeschlagen ({url}): {exc}")

        self.image_cache[url] = candidate
        return candidate

    def render_figure(self, node: Node) -> str:
        img = node.find_first("img")
        if img is None:
            return ""
        url = pick_best_image_url(img, self.origin)
        if not url:
            return ""
        filename = self._fetch_image(url)

        cap_node = node.find_first("figcaption") or node.find_first(class_name="thumbcaption")
        caption = ""
        if cap_node is not None:
            caption = clean_inline_md(self.render_inline(cap_node))
        alt = collapse_ws(img.attrs.get("alt", "")).strip()

        parts = [f'src="{escape_shortcode_attr(filename)}"']
        if caption:
            parts.append(f'caption="{escape_shortcode_attr(caption)}"')
        elif alt:
            parts.append(f'alt="{escape_shortcode_attr(alt)}"')
        return "{{< figure " + " ".join(parts) + " >}}"

    # --- Links ---

    def render_link(self, node: Node) -> str:
        label = clean_inline_md(self.render_inline(node))
        href = node.attrs.get("href", "").strip()
        if not href or not label:
            return label

        # Fragment-only anchor link
        if href.startswith("#"):
            return f"[{label}]({href})"

        # Internal Wikipedia link (/wiki/...)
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

        # Red link (/w/index.php?title=...&redlink=1)
        if href.startswith("/w/index.php") or node.has_class("new"):
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(href).query)
            title = qs.get("title", [""])[0]
            if title and not title.lower().startswith(IGNORED_WIKI_PREFIXES):
                return f"[{label}]({slugify(title)})"
            return label

        # External link
        full_url = normalize_url(href, self.origin)
        if full_url.startswith(("http://", "https://", "mailto:")):
            return f"[{label}]({full_url})"
        return label

    # --- Footnotes ---

    def register_footnote(self, ref_id: str) -> int | None:
        ref_id = ref_id.lstrip("#")
        if ref_id not in self.footnote_nodes:
            return None
        if ref_id not in self.footnote_map:
            self.footnote_order.append(ref_id)
            self.footnote_map[ref_id] = len(self.footnote_order)
        return self.footnote_map[ref_id]

    def render_footnotes_section(self) -> str:
        if not self.footnote_order:
            return ""
        lines = ["## Einzelnachweise", ""]
        for ref_id in self.footnote_order:
            num = self.footnote_map[ref_id]
            li = self.footnote_nodes[ref_id]
            text = clean_inline_md(self.render_inline(li, keep_br=" "))
            if not text:
                text = "(ohne Text)"
            lines.append(f"[^{num}]: {text}")
        return "\n".join(lines)

    # --- Inline rendering ---

    def render_inline(self, node: Node, keep_br: str = " ") -> str:
        parts: list[str] = []
        for ch in node.children:
            if ch.tag == "#text":
                parts.append(ch.text)
                continue
            if is_skip_node(ch):
                continue

            if ch.tag == "br":
                parts.append(keep_br)
            elif ch.tag == "sup" and ch.has_class("reference"):
                a = ch.find_first("a")
                if a is not None:
                    num = self.register_footnote(a.attrs.get("href", ""))
                    if num is not None:
                        parts.append(f"[^{num}]")
            elif ch.tag in ("span", "div") and ch.has_class("mwe-math-element"):
                res = extract_latex(ch)
                if res:
                    latex, _ = res
                    parts.append(f"${collapse_ws(latex)}$")
            elif ch.tag == "math":
                res = extract_latex(ch)
                if res:
                    latex, _ = res
                    parts.append(f"${collapse_ws(latex)}$")
            elif ch.tag == "a":
                # Wrap links around images gracefully: skip tiny inline icons
                if ch.find_first("img") is not None and not collapse_ws(ch.text_content()).strip():
                    img = ch.find_first("img")
                    alt = img.attrs.get("alt", "").strip() if img else ""
                    if alt and not ch.has_class("mw-file-description"):
                        parts.append(alt)
                    continue
                parts.append(self.render_link(ch))
            elif ch.tag in ("b", "strong"):
                inner = clean_inline_md(self.render_inline(ch, keep_br=keep_br))
                if inner:
                    parts.append(f"**{inner}**")
            elif ch.tag in ("i", "em"):
                inner = clean_inline_md(self.render_inline(ch, keep_br=keep_br))
                if inner:
                    parts.append(f"*{inner}*")
            elif ch.tag in ("code", "tt", "kbd", "samp"):
                inner = ch.text_content().replace("\n", " ")
                if inner:
                    fence = "``" if "`" in inner else "`"
                    parts.append(f"{fence}{inner}{fence}")
            elif ch.tag == "img":
                # Skip tiny inline icons inside prose/tables (flags, UI glyphs)
                continue
            elif ch.tag == "q":
                inner = clean_inline_md(self.render_inline(ch, keep_br=keep_br))
                if inner:
                    parts.append(f"„{inner}“")
            else:
                parts.append(self.render_inline(ch, keep_br=keep_br))
        return "".join(parts)

    # --- Block rendering ---

    def render_table(self, table: Node) -> str:
        raw_rows: list[tuple[list[str], bool]] = []
        for ch in table.children:
            if ch.tag == "tr":
                raw_rows.append(self._parse_table_row(ch))
            elif ch.tag in ("thead", "tbody", "tfoot"):
                for sub in ch.children:
                    if sub.tag == "tr":
                        raw_rows.append(self._parse_table_row(sub))

        raw_rows = [(cells, is_hdr) for cells, is_hdr in raw_rows if any(c.strip() for c in cells)]
        if not raw_rows:
            return ""

        max_cols = max(len(cells) for cells, _ in raw_rows)
        if max_cols == 0:
            return ""

        def fmt_row(cells: list[str]) -> str:
            padded = cells + [""] * (max_cols - len(cells))
            escaped = [c.replace("|", "\\|") for c in padded]
            return "| " + " | ".join(escaped) + " |"

        lines = [fmt_row(raw_rows[0][0])]
        lines.append("| " + " | ".join(["---"] * max_cols) + " |")
        for cells, _ in raw_rows[1:]:
            lines.append(fmt_row(cells))
        return "\n".join(lines)

    def _parse_table_row(self, tr: Node) -> tuple[list[str], bool]:
        cells: list[str] = []
        all_th = True
        for c in tr.children:
            if c.tag not in ("th", "td"):
                continue
            if c.tag == "td":
                all_th = False
            txt = clean_inline_md(self.render_inline(c, keep_br="; "))
            cells.append(txt)
            colspan = c.attrs.get("colspan", "1")
            try:
                span = max(1, int(colspan))
            except ValueError:
                span = 1
            for _ in range(span - 1):
                cells.append("")
        return cells, all_th

    def render_list(self, node: Node, ordered: bool, indent: int = 0) -> str:
        lines: list[str] = []
        prefix_space = "  " * indent
        idx = 1
        for ch in node.children:
            if ch.tag != "li":
                continue
            inline_parts: list[str] = []
            sublists: list[str] = []
            for sub in ch.children:
                if sub.tag in ("ul", "ol"):
                    sub_md = self.render_list(sub, ordered=(sub.tag == "ol"), indent=indent + 1)
                    if sub_md:
                        sublists.append(sub_md)
                elif is_skip_node(sub):
                    continue
                elif sub.tag == "#text":
                    inline_parts.append(sub.text)
                elif sub.tag == "p":
                    inline_parts.append(self.render_inline(sub) + " ")
                else:
                    tmp = Node("#tmp", children=[sub])
                    inline_parts.append(self.render_inline(tmp))

            item_text = clean_inline_md("".join(inline_parts))
            bullet = f"{idx}." if ordered else "*"
            if item_text or sublists:
                lines.append(f"{prefix_space}{bullet} {item_text}".rstrip())
                lines.extend(sublists)
                idx += 1
        return "\n".join(lines)

    def render_heading(self, h_node: Node) -> str:
        level = int(h_node.tag[1])
        # Clone/filter inline content without mw-editsection
        text = clean_inline_md(self.render_inline(h_node))
        if not text:
            return ""
        # Skip existing "Einzelnachweise" heading so Goldmark footnotes appear cleanly at the end
        if level == 2 and text.lower() in ("einzelnachweise", "belege"):
            return ""
        level = max(2, min(4, level))
        return f"{'#' * level} {text}"

    def render_blocks(self, node: Node) -> list[str]:
        blocks: list[str] = []
        for ch in node.children:
            if ch.tag == "#text":
                txt = collapse_ws(ch.text).strip()
                if txt:
                    blocks.append(txt)
                continue
            if is_skip_node(ch):
                continue

            # Modern MediaWiki heading wrapper: <div class="mw-heading mw-heading2"><h2>...</h2></div>
            if ch.tag == "div" and ch.has_class("mw-heading"):
                h = ch.find_first("h2") or ch.find_first("h3") or ch.find_first("h4") or ch.find_first("h5")
                if h is not None:
                    md = self.render_heading(h)
                    if md:
                        blocks.append(md)
                continue

            if ch.tag in ("h2", "h3", "h4", "h5", "h6"):
                md = self.render_heading(ch)
                if md:
                    blocks.append(md)
            elif ch.tag == "figure" or (ch.tag == "div" and ch.has_class("thumb")):
                md = self.render_figure(ch)
                if md:
                    blocks.append(md)
            elif ch.tag == "p":
                # Standalone display-math paragraph
                non_ws = [c for c in ch.children if not (c.tag == "#text" and not c.text.strip())]
                if len(non_ws) == 1 and non_ws[0].has_class("mwe-math-element"):
                    res = extract_latex(non_ws[0])
                    if res:
                        latex, _ = res
                        blocks.append(f"$$\n{latex}\n$$")
                        continue
                md = clean_inline_md(self.render_inline(ch))
                if md:
                    blocks.append(md)
            elif ch.tag == "ul":
                md = self.render_list(ch, ordered=False)
                if md:
                    blocks.append(md)
            elif ch.tag == "ol":
                md = self.render_list(ch, ordered=True)
                if md:
                    blocks.append(md)
            elif ch.tag == "dl":
                for sub in ch.children:
                    if sub.tag == "dt":
                        t = clean_inline_md(self.render_inline(sub))
                        if t:
                            blocks.append(f"**{t}**")
                    elif sub.tag == "dd":
                        non_ws = [c for c in sub.children if not (c.tag == "#text" and not c.text.strip())]
                        if len(non_ws) == 1 and non_ws[0].has_class("mwe-math-element"):
                            res = extract_latex(non_ws[0])
                            if res:
                                latex, _ = res
                                blocks.append(f"$$\n{latex}\n$$")
                                continue
                        t = clean_inline_md(self.render_inline(sub))
                        if t:
                            blocks.append(t)
            elif ch.tag == "blockquote":
                inner_blocks = self.render_blocks(ch)
                if inner_blocks:
                    quoted = "\n>\n".join(
                        "\n".join(f"> {line}" for line in blk.splitlines())
                        for blk in inner_blocks
                    )
                    blocks.append(quoted)
            elif ch.tag == "pre":
                code_text = ch.text_content().rstrip("\n")
                if code_text:
                    blocks.append(f"```\n{code_text}\n```")
            elif ch.tag == "table":
                if not ch.has_class("infobox"):
                    md = self.render_table(ch)
                    if md:
                        blocks.append(md)
            elif ch.tag in ("div", "section"):
                if ch.has_class("mwe-math-element"):
                    res = extract_latex(ch)
                    if res:
                        latex, _ = res
                        blocks.append(f"$$\n{latex}\n$$")
                        continue
                blocks.extend(self.render_blocks(ch))
        return blocks

    def convert(self, root: Node) -> str:
        self.prepare(root)
        content_root = root.find_first("div", class_name="mw-parser-output") or root
        blocks = self.render_blocks(content_root)
        footnotes_md = self.render_footnotes_section()
        if footnotes_md:
            blocks.append(footnotes_md)
        return "\n\n".join(blocks).strip() + "\n"


# ---------------------------------------------------------------------------
# Front matter assembly & main CLI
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
        for cat in categories:
            lines.append(f"  - {yaml_str(cat)}")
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


def fetch_article_data(origin: str, title: str) -> dict:
    parse_resp = api_get(origin, {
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
        meta_resp = api_get(origin, {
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
    except Exception:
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

    try:
        origin, title = parse_target(args.target, args.lang)
        article = fetch_article_data(origin, title)
    except (ValueError, RuntimeError, urllib.error.URLError) as exc:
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

    root = parse_html(article["html"])
    conv = WikiConverter(
        origin=origin,
        bundle_dir=bundle_dir,
        download_images=not args.no_images,
        max_images=args.max_images,
    )
    body_md = conv.convert(root)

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

    bundle_dir.mkdir(parents=True, exist_ok=True)
    index_path.write_text(f"{fm}\n\n{body_md}", encoding="utf-8")

    print(f"Gespeichert: {index_path} ({conv.downloaded_count} Bild(er), {len(conv.footnote_order)} Fussnote(n), {len(conv.infobox_rows)} Infobox-Zeile(n))")
    for w in conv.warnings:
        print(f"Hinweis: {w}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
