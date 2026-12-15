# haveyoursay-builder

[![CI](https://github.com/tseidl/haveyoursay-builder/actions/workflows/ci.yml/badge.svg)](https://github.com/tseidl/haveyoursay-builder/actions/workflows/ci.yml)
[![Software DOI](https://img.shields.io/badge/software%20DOI-10.5281%2Fzenodo.25226584-blue)](https://doi.org/10.5281/zenodo.25226584)
[![Dataset DOI](https://img.shields.io/badge/dataset%20DOI-10.5281%2Fzenodo.25208510-blue)](https://doi.org/10.5281/zenodo.25208510)

> Build research-ready datasets from the European Commission's
> [Have your say](https://ec.europa.eu/info/law/better-regulation/have-your-say) portal:
> initiatives, the publications at which the public could respond, the feedback
> organisations and citizens sent in, and the files they attached, as tidy Parquet tables.

On "Have your say", the Commission announces what it plans to do and asks for feedback along
the way. Since 2016, organisations and citizens have sent in more than a million comments,
questionnaire responses and position papers. `haveyoursay-builder` collects them into tidy
tables you can analyse in R or Python, extracts the text of the attached files, translates it
into English, and keeps the dataset up to date. No knowledge of web scraping is needed: you
describe what you want in a short config file and run a few commands. A
[ready-made dataset](#the-ready-made-dataset) holds organisations' feedback on every initiative.

![The four levels of "Have your say" (initiative, publication, feedback, attachment) with the Data Act as example, and the tables that hold each level](docs/figures/have-your-say-structure.png)

---

## Highlights

- **Four levels, tidy tables.** Initiatives, publications, feedback and attachments, one table
  each, linked by ids and named in the Commission's own words. A questionnaire shared by two
  initiatives is stored once and linked to both, so counts stay right.
- **Two query modes.** Fixed (a list of initiatives you know, by id or portal address) or
  descriptive (topics, lead department, type of act, dates, words in the title).
- **Texts of attached files.** Position papers are read with docling; pages without usable
  text (scans, broken or garbled fonts) go to text recognition, page by page; every page is
  checked against the PDF's own text so nothing is silently lost.
- **Translation built in.** Texts not in English are translated by an open model you run
  yourself (tested with Tencent's HY-MT3), with checks on every chunk; comments come with the
  portal's own English version.
- **A dataset that only grows.** `update` checks every publication with one request and reads
  again only what changed; what the portal later drops is kept and marked.
- **Privacy by default.** Organisations' feedback only, no names of persons, unless you switch
  more on; e-mail addresses and phone numbers are removed from all free text.
- **Polite and resumable.** One request at a time, in sessions with pauses; interrupted runs
  continue where they stopped.

> **What the portal counts is not all it publishes.** Campaigns make the number shown for some
> consultations far larger than the feedback published one by one; they are not in the data,
> but `coverage` records their size. See [What is not in the data](#what-is-not-in-the-data-and-why).

---

## Quick start

Install the package (Python 3.11 or later; `[pdf]` adds text extraction):

```bash
pip install "haveyoursay-builder[pdf]"
```

Then start in one of two ways.

### A. Start from the ready-made dataset (quickest)

1. **Download it.** Get the files of the [ready-made dataset](https://doi.org/10.5281/zenodo.25208510)
   from Zenodo ("Download all" gives one zip file) and put them into a folder, for example
   `~/data/haveyoursay/have-your-say`. It holds organisations'
   feedback on every initiative, with the texts of their attached files and English
   translations.
2. **Keep only what you need (optional).** Write a short config file that says what you want,
   for example every initiative on digital policy:

   ```yaml
   data:
     mode: descriptive
     topics: [DIGITAL]
   output:
     output_directory: ~/data/haveyoursay
     dataset_name: digital
   ```

   and run:

   ```bash
   haveyoursay subset digital.yaml --from ~/data/haveyoursay/have-your-say
   ```

   This writes a smaller dataset with the same tables into `~/data/haveyoursay/digital`. Nothing
   is fetched from the portal; it takes seconds.
3. **Load it** in R or Python:

   ```r
   library(arrow)
   feedback <- read_parquet("~/data/haveyoursay/digital/feedback.parquet")
   ```

### B. Build your own from the portal

Use this for initiatives or material the ready-made dataset does not have (citizens' feedback,
for example), or if you want to collect yourself.

1. **Say what you want** in a config file (`haveyoursay init config.yaml` writes a template that
   explains every setting). Either list initiatives you know (*fixed mode*):

   ```yaml
   data:
     mode: fixed
     initiatives: [12270, 12417, 13045]   # ids, or portal addresses pasted as they are
     collect: [questionnaire]             # or [written_feedback], or all (the default)
   output:
     output_directory: ~/data/haveyoursay
     dataset_name: three-questionnaires
   ```

   or describe them (*descriptive mode*): topics, lead department, type of act, dates, words in
   the title.

   ```yaml
   data:
     mode: descriptive
     topics: [DIGITAL]
     published_from: 2020-01-01
     title_contains: [artificial intelligence, data]   # any of these in the title
   output:
     output_directory: ~/data/haveyoursay
     dataset_name: ai-and-data-since-2020
   ```

2. **Get the catalogue** of every initiative and publication on the portal, into a folder of
   your choice (created if it does not exist). This takes about two and a half hours the first
   time; later runs fetch only what changed. `haveyoursay search WORDS` then finds initiatives in
   it by words in their titles.

   ```bash
   haveyoursay index --data-dir ~/data/haveyoursay
   ```

3. **Collect.** `build` fetches the feedback, `files` the attached files, `texts` their text.
   `build --dry-run` first shows what the config selects and how long it will take.

   ```bash
   haveyoursay build config.yaml --data-dir ~/data/haveyoursay
   haveyoursay files ~/data/haveyoursay/three-questionnaires
   haveyoursay texts ~/data/haveyoursay/three-questionnaires
   ```

4. **Load it**, as in A.

Interrupted runs continue where they stopped when you run the same command again. To bring any
dataset up to date later, see [Keeping a dataset up to date](#keeping-a-dataset-up-to-date).

---

## Installation

```bash
pip install haveyoursay-builder                 # collecting, tables, updates
pip install "haveyoursay-builder[pdf]"          # plus text extraction (docling, RapidOCR, lingua)
pip install "haveyoursay-builder[pdf,ocria]"    # plus OCRia-nano-1 for scans (see its licence below)
```

Translation needs no extra package, but a model server you run yourself (see
[Texts and translations](#texts-and-translations)).

## What is on the portal

The data has four levels, each inside the one above. An initiative's id is the number in its
portal address: the Data Act is 13045. It has four publications: the announcement (nothing to
respond to), the first outline and the proposed regulation (written feedback), and a
questionnaire.

Same thing, different words: the portal says *feedback* for every response; the Commission
calls the questionnaire a *public consultation*; the first outline of a plan is called a
*call for evidence* (earlier: *roadmap* or *inception impact assessment*). This package uses
the portal's words and adds its own only where the portal has none, such as
`publication_documents` for the Commission's own files.

## The tables

Each dataset is a folder of Parquet files, one per level, linked by ids:

| Table | One row per |
|---|---|
| `initiatives` | initiative (`selected`: named by your config) |
| `publications` | publication: type, kind of feedback, dates, number of feedback the portal reports |
| `initiative_publications` | initiative and publication it lists (a few publications are listed by several initiatives) |
| `feedback` | feedback: date, type of respondent, organisation, country, language, status, text, the portal's own English version where it has one |
| `feedback_initiatives` | feedback and initiative it belongs to |
| `attachments` | attached file: name, pages, and once downloaded its path, status, type and checksum |
| `attachment_texts` | attached file's text (Markdown), its detected language, and how it was read |
| `attachment_translations` | attached file whose text is not in English: its English translation |
| `publication_documents` | file the Commission published at a publication (proposals, annexes, summary reports), one row per language |
| `coverage` | publication: what the portal reported, what it returned, what was kept and left out, whether the check was complete |
| `coverage_by_type` | the same counts per type of respondent |
| `feedback_flat` | feedback and initiative, with initiative and publication columns attached: one table for people who prefer not to join |

In R:

```r
library(arrow)
library(dplyr)

ds <- "~/data/haveyoursay/three-questionnaires"
feedback <- read_parquet(file.path(ds, "feedback.parquet"))
links <- read_parquet(file.path(ds, "feedback_initiatives.parquet"))

# Everything on one initiative (this also finds feedback on publications it shares)
dma <- feedback |> semi_join(filter(links, initiative_id == 12418), by = "feedback_id")

# Or, without joins: one row per feedback and initiative
flat <- read_parquet(file.path(ds, "feedback_flat.parquet"))
dma_flat <- filter(flat, initiative_id == 12418)
```

In Python:

```python
import pandas as pd

ds = "~/data/haveyoursay/three-questionnaires"
flat = pd.read_parquet(f"{ds}/feedback_flat.parquet")
dma = flat[flat["initiative_id"] == 12418]
```

Why the link table: a questionnaire shared by two initiatives (the Digital Services Act and
the Digital Markets Act, for example) is stored once, under the publication that returns it.
`feedback` has one row per feedback, so counts are always right; `feedback_initiatives` and
`feedback_flat` find it under every initiative it belongs to. In `feedback_flat`, shared
feedback therefore appears once per initiative: when you count across initiatives, use
`filter(!shared_copy)` or `distinct(feedback_id)`.

## Texts and translations

`haveyoursay texts DATASET` reads the downloaded files (`pip install "haveyoursay-builder[pdf]"`
first). Pages with a text layer are read by [docling](https://github.com/docling-project/docling);
if docling returns clearly less than the page's own text layer (text inside charts, some odd
layouts), the text layer is used. Pages without usable text (scans, images, broken fonts) go to
text recognition, chosen with `--ocr`:

- `rapidocr` (default): RapidOCR through docling, free of restrictions. It sometimes drops a line
  on scans.
- `ocria-nano`: [OCRia-nano-1](https://huggingface.co/llamaindex/OCRia-nano-1) through LiteParse,
  more complete on scans in our tests and fast on a CPU (`pip install "haveyoursay-builder[ocria]"`,
  then `lit models pull ocria-nano`). Its licence also binds its output: organisations above
  USD 2 million of revenue or funding may use it only for personal use or research. The
  ready-made dataset uses it for scans (about 2% of files).
- `none`: such pages stay empty (`status` is `needs_ocr` if nothing else was found).

Each text records how it was made (`method`, `tool`, pages read each way). Texts run over page
breaks: a paragraph or table split by a page break is split in the text too.

`haveyoursay translate DATASET` translates texts not in English with a model you run yourself
behind an OpenAI-style server. The ready-made dataset uses Tencent's
[HY-MT3](https://huggingface.co/collections/tencent/hy-mt3) (30B-A3B, Q8), which our tests found
as faithful as Mistral Large 3, with [llama.cpp](https://github.com/ggml-org/llama.cpp)'s server:

```bash
llama-server -m Hy-MT3-30B-A3B-Q8_0.gguf -ngl 99 -fa on --parallel 8 -c 65536 --port 8089 \
  --jinja --alias hy-mt3-30b-a3b-q8_0
haveyoursay translate ~/data/haveyoursay/three-questionnaires
```

About 1.3 million characters an hour on an Apple M4 Max. Every chunk is checked (wrong script,
not English, too short or long, numbers or table rows lost, cut off) and tried again if
something looks wrong; what stays flagged is counted in `chunks_flagged`. Comments need no
model: `feedback` has the portal's own English version (`text_english_portal`).

English for every attached file, in R (join on both columns, so a translation of an earlier
version of a text is never taken for the current one):

```r
texts <- read_parquet(file.path(ds, "attachment_texts.parquet"))
english <- read_parquet(file.path(ds, "attachment_translations.parquet"))
texts <- texts |>
  left_join(select(english, attachment_id, text_sha256, text_english), by = c("attachment_id", "text_sha256")) |>
  mutate(text_en = coalesce(text_english, if_else(text_language %in% "EN", text, NA_character_)))
```

## The ready-made dataset

<!-- STATS:OVERVIEW -->
**264,778 organisations' feedback** (148,762 written feedback, 116,016 questionnaire responses) · 105,027 attached files · 4,186 initiatives, 11,443 publications · 2016-07-06 to 2026-12-12 · as of 2026-12-12
<!-- /STATS:OVERVIEW -->

Organisations' feedback on every initiative on the portal, with the texts of their attached
files and English translations of those not in English: the same tables as described below,
built with this package (`configs/full-portal.yaml`) and updated from time to time. How to start
from it is in the [Quick start](#a-start-from-the-ready-made-dataset-quickest).

- **Where:** on Zenodo, [doi.org/10.5281/zenodo.25208510](https://doi.org/10.5281/zenodo.25208510). Each update is a new version;
  this DOI always points to the latest (version 2026.12 is 10.5281/zenodo.25208511). A `download` command that fetches it in one step
  will follow.
- **What is left out:** names of persons, citizens' feedback and rejected feedback (see
  [Personal data](#personal-data)), and the attached files themselves (51 GB); `haveyoursay
  files` fetches those from the portal for any dataset.
- **Texts from scans:** texts read by text recognition (`method` contains `ocr`) were made with
  OCRia-nano-1, whose licence allows their use for research (see [Texts and
  translations](#texts-and-translations)).
- **Licence:** CC BY 4.0 for the tables and the compilation; the texts remain their authors'
  (see [Rights](#rights-licence-and-removal-requests)).

## Keeping a dataset up to date

`haveyoursay update DATASET --data-dir FOLDER` checks every publication with one request and reads
again only what is new or changed; then run `files`, `texts` and `translate` again, which also do
only what is new. `update --recheck` reads everything again (as long as a build), which also
notices feedback the portal removed or rejected later. A dataset only grows: what the portal no
longer shows is kept, and `last_seen` tells when it was last there.

## Commands

| Command | Does |
|---|---|
| `index` | Refresh the catalogue of every initiative and publication on the portal |
| `search WORDS` | Find initiatives in the catalogue by words in their titles |
| `init [PATH]` | Write a template config |
| `build CONFIG [--dry-run]` | Collect what a config selects and write the tables |
| `subset CONFIG --from DATASET` | Select from a dataset you hold (e.g. the ready-made one), without asking the portal |
| `update DATASET [--recheck]` | Top up a dataset with what is new on the portal |
| `files DATASET` | Download the attached files |
| `texts DATASET [--ocr rapidocr\|ocria-nano\|none]` | Extract the text of downloaded files |
| `translate DATASET [--server URL]` | Translate texts not in English with a model server |
| `status DATASET` | Show what a dataset holds and what is missing |

`haveyoursay COMMAND --help` lists every option.

## Where an organisation's position is

An organisation's statement can sit in the comment field, in an attached file, or in both,
and the two play different roles. Among organisations' written feedback:

<!-- STATS:POSITIONS -->
| | Number | What it usually is |
|---|---:|---|
| Comment, no file | 68,391 | the whole statement |
| Short comment (under 300 characters) with a file | 20,233 | a cover note ("please find our position attached"); the file is the statement |
| Longer comment with a file | 60,138 | a summary of the file or a statement of its own; the file adds to it |

Attached files are mostly position papers written for the consultation (median 4 pages; 58% of file names say "position", "response", "Stellungnahme" and the like, 2% "report" or "study"), but some are studies, annual reports or annexes. (As of 2026-12-12.)
<!-- /STATS:POSITIONS -->

For most analyses, treat comment
and attached files together as one statement (`feedback_flat` puts them side by side). Where
the roles matter, comment length (`nchar(text)`), the number of files, their pages and file
names separate most cases.

## What is not in the data, and why

- **Names of persons, citizens' feedback, rejected feedback.** Off by default (see "Personal
  data"). The ready-made dataset holds organisations' feedback only. Build your own with the
  options under `privacy:` if you need more; the Commission's website shows the same.
- **Campaigns.** The number of feedback the portal shows for a publication can be much larger
  than the feedback it publishes one by one. Campaigns are the reason, and they are not part
  of the data:
  - *Written feedback*: identical submissions are grouped into campaigns, which the portal
    lists once each with a representative text and the number of submissions (from citizens,
    as far as checked).
  - *Questionnaires*: responses to pre-filled questionnaires distributed by campaigns are
    counted but not published. The Commission identifies them, analyses them separately and
    reports them in its summary reports. The questionnaire on deforestation (2020) counts
    1,194,761 responses, of which 1,193,611 came through one NGO campaign; the portal publishes
    the other 1,146 or so.

  `coverage` shows, per publication, the portal's number and how it splits: published one by
  one (`returned_total`), in campaigns (`in_campaigns`), counted but not published
  (`not_published`).

<!-- STATS:CAMPAIGNS -->
As of 2026-12-12: 134,855 submissions in campaigns on 80 publications of written feedback, and 2,232,088 feedback counted but not published on 19 publications (nearly all of it questionnaire campaigns).
<!-- /STATS:CAMPAIGNS -->

- **Shared questionnaires** return their feedback under one initiative only; the package
  finds the others (see above).
- **Answers to questionnaires** are not part of the feedback: the Commission publishes them,
  for about half of its questionnaires, as a table among the publication's documents.

## Personal data

Respondent-level data includes names of private persons. The defaults keep risk low:

| What | Default | Option |
|---|---|---|
| Names of persons | not kept | `privacy.person_names: true` |
| Feedback without an organisation (citizens, anonymous respondents) | not kept | `privacy.feedback_without_organisation: true` |
| Rejected feedback | not kept | `privacy.include_rejected: true` |
| Organisations' feedback, with organisation names | kept | |
| Contact data of Commission staff | never kept | |

What is switched off is removed before anything is written to disk. If you switch an option
on, you collect that material from the portal on your own machine and are responsible for
what you do with it.

E-mail addresses and phone numbers are removed from all free text the dataset holds: comments,
the portal's English versions, the Commission's texts, and the text and translation of attached
files. They become `[e-mail removed]` and `[phone removed]`. Phone numbers are recognised in
international format (`+49 30 …`, `0033 1 …`) or after a label (`Tel.`, `Fax`, `Mobile` …); a
number written in national format without a label can remain, and figures, Transparency Register
numbers, DOIs and references are left alone. Names of persons inside attached papers (signatures,
contact persons, authors) are not removed: the papers are organisations' public submissions.

## Be polite to the portal

The portal is a public service. The package sends one request at a time, at least a second
apart, in sessions with pauses, and stops when the portal refuses. A dataset of a few
initiatives takes minutes; the whole portal takes about a day.

## Rights, licence and removal requests

The code is MIT-licensed. The Commission's own content is reusable under its reuse policy
(CC BY 4.0). The texts of feedback and attached files belong to the organisations and people
who wrote them; the ready-made dataset reproduces organisations' texts for research, and its
CC BY licence covers only the compilation and the tables we made, not those texts. If you
want something removed, write to the maintainer; it is removed from the next version.

## Citation

If you use the package, please cite it, and the ready-made dataset if you use that:

```bibtex
@software{haveyoursay_builder,
  author  = {Seidl, Timo},
  title   = {haveyoursay-builder: research-ready datasets from the European Commission's Have your say portal},
  year    = {2026},
  version = {0.1.0},
  url     = {https://github.com/tseidl/haveyoursay-builder},
  doi     = {10.5281/zenodo.25226584}
}
```

The ready-made dataset:

```bibtex
@dataset{seidl_haveyoursay_2026,
  author    = {Seidl, Timo},
  title     = {Have your say: organisations' feedback to the European Commission, 2016--2026},
  year      = {2026},
  version   = {2026.12},
  publisher = {Zenodo},
  doi       = {10.5281/zenodo.25208511}
}
```

The software DOI above is the concept DOI, which always points to the latest release
(0.1.0 is 10.5281/zenodo.25226585). For reproducibility, cite the version you used. See also [`CITATION.cff`](CITATION.cff).

## Authors

- **Timo Seidl** — Technical University of Munich
- **Claude (Anthropic)** — co-author (software design and implementation). Built with
  [Claude Code](https://claude.ai/code).

Sibling packages: [`eurlex-builder`](https://github.com/tseidl/eurlex-builder) (EU legislation),
[`presscorner-builder`](https://github.com/tseidl/presscorner-builder) (Commission press
material).

## Acknowledgments

- The [Have your say](https://ec.europa.eu/info/law/better-regulation/have-your-say) portal of
  the European Commission, whose content is reusable under the Commission's reuse policy.
- The maintainers of [docling](https://github.com/docling-project/docling),
  [LiteParse and OCRia-nano-1](https://huggingface.co/llamaindex/OCRia-nano-1),
  [RapidOCR](https://github.com/RapidAI/RapidOCR), [lingua](https://github.com/pemistahl/lingua-py),
  [llama.cpp](https://github.com/ggml-org/llama.cpp) and Tencent's
  [HY-MT3](https://huggingface.co/collections/tencent/hy-mt3).

## License

MIT (the code). The ready-made dataset has its own licence (see above).
