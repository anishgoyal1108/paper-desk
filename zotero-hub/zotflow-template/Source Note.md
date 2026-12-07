---
{% assign authors = item.creators | where: "creatorType", "author" %}
{% if authors.size == 0 %}{% assign authors = item.creators %}{% endif %}
{% assign venue = item.publicationTitle | default: item.proceedingsTitle | default: item.conferenceName | default: item.university | default: item.institution | default: item.repository | default: item.publisher | default: "" %}
{% assign added = item.dateAdded | date: "%Y-%m-%d" %}
{% assign topic = "" %}
{% assign archive = false %}
{% for p in item.itemPaths %}{% if p contains "/Archive/" %}{% assign archive = true %}{% else %}{% assign segs = p | remove_last: "/" | split: "/" %}{% if topic == "" and segs.size > 1 %}{% assign topic = segs | last %}{% endif %}{% endif %}{% endfor %}
{% assign feedtag = "" %}
{% for t in item.tags %}{% assign head = t.tag | slice: 0, 5 %}{% if head == "feed/" %}{% assign feedtag = t.tag | remove_first: "feed/" %}{% endif %}{% endfor %}
type: literature
citekey: {{ item.citationKey | default: item.key | json }}
title: {{ item.title | json }}
??aliases: [{{ item.title | json }}]
authors: [{% for c in authors %}{{ c.name | json }}{% unless forloop.last %}, {% endunless %}{% endfor %}]
year: {{ item.year | default: "null" }}
venue: {{ venue | json }}
doi: {{ item.DOI | default: "" | json }}
url: {{ item.url | default: "" | json }}
zotero: {% if item.citationKey %}{{ "zotero://select/items/@" | append: item.citationKey | json }}{% else %}{{ "zotero://select/library/items/" | append: item.key | json }}{% endif %}
topic: {{ topic | json }}
archive: {{ archive }}
highlights: {{ item.attachmentAnnotations.size | default: 0 }}
added: {{ added | json }}
{% if feedtag != "" %}feed: {{ feedtag | json }}{% endif %}
??status: {% if added >= "2026-10-26" %}unread{% else %}shelved{% endif %}
??tags: ["literature"]
---
{%- assign authors = item.creators | where: "creatorType", "author" -%}
{%- if authors.size == 0 -%}{%- assign authors = item.creators -%}{%- endif -%}
{%- assign venue = item.publicationTitle | default: item.proceedingsTitle | default: item.conferenceName | default: item.university | default: item.institution | default: item.repository | default: item.publisher | default: "" -%}
{%- capture quote_string %}{{ newline }}> {% endcapture -%}
{%- capture quote_string_2 %}{{ newline }}> >{% endcapture -%}
# {{ item.title }}

> [!info] Source
> {% for c in authors limit: 3 %}{{ c.lastName | default: c.name }}{% unless forloop.last %}, {% endunless %}{% endfor %}{% if authors.size > 3 %} et al.{% endif %} — *{{ venue }}*, {{ item.year }}.{% if item.DOI %} [doi:{{ item.DOI }}](https://doi.org/{{ item.DOI }}){% endif %}
> {% if item.citationKey %}[Zotero](zotero://select/items/@{{ item.citationKey }}){% else %}[Zotero](zotero://select/library/items/{{ item.key }}){% endif %}{% for a in item.attachments %}{% if a.contentType == "application/pdf" %} · [Read in ZotFlow]({{ a | attachment_link }}){% break %}{% endif %}{% endfor %}
{%- if item.abstractNote %}

> [!abstract]- Abstract
> {{ item.abstractNote | replace: newline, " " }}
{%- endif %}

<!-- ZF_PERSIST_BEG_lens -->
<!-- ZF_PERSIST_END_lens -->

## My notes
<!-- ZF_PERSIST_BEG_notes -->
<!-- ZF_PERSIST_END_notes -->
{%- if item.notes.size > 0 %}

## Zotero notes
{%- for note in item.notes %}

{{ note.note | html2md | wrap_editable: "NOTE", note.key }}
{%- endfor %}
{%- endif %}
{%- if item.attachmentAnnotations.size > 0 %}

## Highlights
{%- for attachment in item.attachments %}
{%- for annotation in attachment.annotations %}

> [!zotflow-{{ annotation.type }}-{{ annotation.color }}] [p. {{ annotation.pageLabel }}]({{ annotation | annotation_link }})
{%- if annotation.type == "ink" or annotation.type == "image" %}
> > ![[Attachments/ZotFlow/{{ annotation.key }}.png]]
{%- else %}
> > {{ annotation.text | replace: newline, quote_string_2 }}
{%- endif %}
>
> {{ annotation.comment | wrap_editable: "ANNO", annotation.key | replace: newline, quote_string }}
^{{ annotation.key }}
{%- endfor %}
{%- endfor %}
{%- endif %}

<!-- ZF_PERSIST_BEG_summary -->
<!-- ZF_PERSIST_END_summary -->
<!-- ZF_PERSIST_BEG_legacy-highlights -->
<!-- ZF_PERSIST_END_legacy-highlights -->
<!-- ZF_PERSIST_BEG_legacy-body -->
<!-- ZF_PERSIST_END_legacy-body -->
