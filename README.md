# Wurstlpedia (Hugo)

Eigenständiges, schlankes Hugo-Projekt für `https://wurstlpedia.kroesch.net/`.

## Noch zu kopierende Bilddateien

Diese binären Assets waren im Archiv nicht enthalten und müssen vor dem ersten Build einmalig ergänzt werden:

1. `logo.webp` → `static/logo.webp` (Startseite & Open-Graph-Vorschau)
2. `logo.png` → `static/logo.png` (50×50 px in der Artikel-Kopfzeile)
3. `screenshot.png` und `screenshot_thumb.png` → `content/artikel/gegenstandzeitfensterplanungsmitteilung/`

## Befehle

* `just dev` — lokaler Dev-Server (`hugo server -D --disableFastRender`)
* `just build` — Produktions-Build nach `public/` (`hugo --gc --minify`)
* `just new schulphysik` — neuen Artikel unter `content/artikel/schulphysik/index.md` anlegen

## Layout & Funktionen

* **Einspaltiges Artikellayout (18 px):** Keine einklappbaren Seitenleisten und kein Erscheinungsbild-Panel; das Inhaltsverzeichnis erscheint als feste Box im Artikel, sobald mindestens eine `##`-Überschrift vorhanden ist. Der Dunkelmodus folgt automatisch `prefers-color-scheme: dark`.
* **Faktenbox aus dem YAML-Header:** Über `infobox:` als Liste aus `- key:` / `value:`-Paaren mit beliebigen Begriffen in exakt der notierten Reihenfolge und Gross-/Kleinschreibung. Die Überschrift stammt automatisch aus `title` (optional überschreibbar mit `infobox_title`). Markdown und interne Links in `value` werden unterstützt.
  *(Warum nicht als reine YAML-Map `Schlüssel: Wert`? Weil Hugo Schlüssel in `.Params` automatisch kleinschreibt und Maps beim Durchlaufen alphabetisch sortiert.)*
* **Shortcode `figure`:**
  * Rasterbild mit Lightbox: `{{< figure src="thumb.png" full="vollbild.png" caption="Abb. 1: …" >}}` (`link` funktioniert als Alias für `full`).
  * Inline-SVG (folgt den CSS-Farbvariablen im Hell-/Dunkelmodus): `{{< figure src="skizze.svg" caption="Abb. 1: …" >}}` — liegt die `.svg`-Datei im selben Page Bundle, wird sie automatisch inline eingebunden.
* **Shortcode `ambox`:**
  * `{{< ambox title="Neutralität umstritten" icon="!" type="info" >}}Text mit **Markdown** und [Link](slug).{{< /ambox >}}` (`title`, `icon` und `type` sind optional).
* **Automatische Rot-/Blaulinks:** Interne Links wie `[Schulphysik](schulphysik)` werden über `layouts/_default/_markup/render-link.html` rot markiert, solange der Artikel fehlt, und nach dem Anlegen beim nächsten Build automatisch blau.
* **Suche & Startseite:** `/index.json` wird beim Build erzeugt und speist Portal-Vorschläge, Suche und „Zufälliger Blödsinn“.
* **Fussnoten:** Als Goldmark-Fussnoten `[^1]` schreiben; `## Einzelnachweise` muss als letzte Überschrift stehen.
