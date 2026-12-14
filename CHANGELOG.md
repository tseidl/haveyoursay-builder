# Changelog

## 0.1.0 (December 2026)

First release.

- `index`, `search`: the catalogue of every initiative and publication on the portal.
- `init`, `build`: collect what a config selects (a fixed list of initiatives, or filters in
  descriptive mode), politely and resumably, into tidy Parquet tables; shared publications
  are stored once and linked to every initiative.
- `subset`: select from a dataset held already (such as the ready-made one) with the same config
  language, without asking the portal.
- `update`: top up a dataset with one request per publication, reading again only what is new
  or changed (`--recheck` reads everything).
- `files`: download attached files, checked for completeness.
- `texts`: extract their text (docling; text recognition for pages without usable text, with
  RapidOCR by default or OCRia-nano-1 as an option); Word ligatures repaired, garbled text
  layers read by recognition.
- `translate`: English translations of texts not in English with a local model server
  (tested with HY-MT3 30B-A3B), with checks per chunk.
- `status`: what a dataset holds and what is missing.
- Privacy by default: names of persons, citizens' feedback and rejected feedback are left out
  unless switched on; e-mail addresses and phone numbers are removed from all free text.
