---
title: "{{ replace .File.ContentBaseName "-" " " | title }}"
date: {{ .Date }}
lastmod: {{ .Date }}
description: ""
dialect: "Wurstlpedisches Amtsdeutsch"
hatnote: ""
categories: []
# Faktenbox: beliebige Schlüssel-Wert-Paare in gewünschter Reihenfolge.
# Die Überschrift entspricht automatisch dem Artikeltitel (optional: infobox_title).
infobox:
  - key: "Kategorie"
    value: ""
# Hinweis: Einzelnachweise als Markdown-Fussnoten [^1] schreiben;
# die Überschrift "## Einzelnachweise" muss als letzte im Artikel stehen.
---

Einleitungstext …

## Erster Abschnitt

{{< figure src="abbildung.png" full="abbildung_gross.png" caption="Abb. 1: Kurzbeschreibung." >}}

<!-- Optional für Wikipedia-typische Parodie-Hinweisboxen:
{{< ambox title="Die Neutralität dieses Artikels ist umstritten." >}}
Eine genauere Begründung findet sich auf der Diskussionsseite.
{{< /ambox >}}
-->

Text mit internem Link: [Neuschwabenlandphysik](neuschwabenlandphysik) oder noch fehlendem Artikel: [Schulphysik](schulphysik).[^1]

## Siehe auch

* [Retroaktive Mondartefakt-Legalisierung](retroaktive-mondartefakt-legalisierung)

## Einzelnachweise

[^1]: Quelle oder Fussnote.
