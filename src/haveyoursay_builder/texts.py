"""Texts of attached files: docling for pages with text, text recognition for pages without.

Each distinct file (by its checksum) is read once, page by page:

  - The PDF's own text layer is read first (pypdfium2). A page needs text recognition if its
    layer has fewer than 30 letters (a scan or an image), if it is broken (more than 5% of its
    characters are glyphs never mapped to letters), or if it has fewer than 300 letters and
    one image covers most of it (a scan carrying a stamp, fax header or signature line).
  - The other pages are read by docling without text recognition (0.06 s per page on an Apple
    GPU; with recognition switched on for whole files it would be 0.37). If docling returns
    less than 70% of a page's letters and of its distinct words, the page's own text layer is
    used instead (docling drops text inside pictures, e.g. a scan's hidden text layer, and
    failed on some odd pages, tested on 26 November); if docling
    fails on a file, its text layer is used for every page.
  - Pages that need recognition are read with the chosen tool: RapidOCR through docling (the
    default; the recogniser is chosen from the file's language, which Greek and Cyrillic
    need), or OCRia-nano-1 through LiteParse (an option; see its licence), or not at all.

The text is the pages in order (paragraphs and tables that run over a page break are split
there), with e-mail addresses replaced, and its language is detected. A record per file is
kept in <dataset>/cache/texts/, with what happened on each page, so a run resumes where the
last one stopped. The table `attachment_texts` (one row per downloaded attachment) is merged
from that cache into the table as it was: rows are added or replaced, never dropped.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import subprocess
import sys
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timezone
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any, Protocol

import pandas as pd
from tqdm import tqdm

from haveyoursay_builder.privacy import scrub_contacts
from haveyoursay_builder.store import union_by_key, write_tables

OCR_TOOLS = ("rapidocr", "ocria-nano", "none")
MIN_LETTERS = 30  # a page with fewer letters in its text layer needs text recognition
JUNK_SHARE = 0.05  # a page whose text layer has more junk characters than this is broken
GARBLED_SHARE = 0.10  # ... or more characters that no EU language uses (glyphs mapped to wrong letters)
# Ligatures that PDFs exported from Word map to letters no EU language uses (14 December: 641 texts,
# e.g. "regulaƟon", "hƩps", "eƯect", "seƫng"); put back in every text.
LIGATURES = str.maketrans({"\u019f": "ti", "\u01bc": "ti", "\u01a9": "tt", "\u01af": "ff", "\u01ab": "tti"})
# Characters EU languages do not use (Latin Extended-B except Romanian ș ț, spacing modifiers, stray
# symbols; not the middle dot, used for dotted leaders): a page made largely of them is a font whose
# glyphs were mapped to the wrong letters.
ODD_CHARACTERS = re.compile(r"[\u0180-\u0217\u021c-\u024f\u02b0-\u02ff±²³¹½¼¾¥¨ª¬¤¦¸º¿⁄]")
IMAGE_PAGE_LETTERS = 300  # a page with fewer letters than this ...
IMAGE_SHARE = 0.6  # ... and one image covering more of it than this is a scan with a stamp
LOST_SHARE = 0.7  # docling returning less than this share of a page's letters and of its distinct words lost text
PAGE_BREAK = "<!-- haveyoursay page break -->"
DOCUMENT_TIMEOUT = 600  # seconds docling may spend on one file
LANGUAGE_MIN_LETTERS = 200  # shorter texts get no language (detection guesses on short texts)
LANGUAGE_SAMPLE = 5000  # characters looked at for the language
# The EU's official languages that the language detector knows (it has no Maltese).
EU_LANGUAGES = ("BG", "CS", "DA", "DE", "EL", "EN", "ES", "ET", "FI", "FR", "GA", "HR", "HU", "IT", "LT", "LV",
                "NL", "PL", "PT", "RO", "SK", "SL", "SV")
COLUMNS = ["attachment_id", "file_sha256", "text", "text_sha256", "text_language", "status", "method", "pages",
           "pages_ocr", "pages_text_layer", "pages_without_text", "letters", "tool", "ocr_option", "extracted_at",
           "error"]
STARTED = "started"  # marker of a file being read; left behind only if the process died


class Reader(Protocol):
    """Something that turns pages of a PDF into Markdown, page number (from 1) -> text."""

    name: str

    def read(self, path: Path, pages: list[int], language: str | None) -> dict[int, str]: ...


@dataclass
class TextsResult:
    """What a run of text extraction did."""

    extracted: int = 0
    failed: dict[str, str] = field(default_factory=dict)  # file_sha256 -> reason


# --- The text layer -----------------------------------------------------------------------


# A character that is not text: private-use glyphs, unassigned code points, replacement marks.
def is_junk(character: str) -> bool:
    category = unicodedata.category(character)
    return character == "�" or category in ("Co", "Cn") or (category == "Cc" and character not in "\r\n\t")


# The letters in a text.
def letters(text: str | None) -> int:
    return sum(character.isalpha() for character in text or "")


# The distinct words (two letters or more, lower case) of a text, without HTML tags.
def word_set(text: str | None) -> set[str]:
    return set(re.findall(r"[^\W\d_]{2,}", re.sub(r"<[^>]+>", " ", text or "").lower()))


# Whether docling lost text on a page: fewer letters and fewer distinct words than the layer (both
# measures, since some layers repeat their text, for fake bold or hidden copies, and some split words).
def lost_text(layer: str, found: str | None) -> tuple[bool, float]:
    layer_words = word_set(layer)
    recall = len(layer_words & word_set(found)) / len(layer_words) if layer_words else 1.0
    return letters(found) < LOST_SHARE * letters(layer) and recall < LOST_SHARE, round(recall, 3)


# Each page's own text layer and, for pages with little text, the share of the page its largest image covers.
def page_layers(path: Path) -> list[dict[str, Any]]:
    import pypdfium2
    import pypdfium2.raw as pdfium_c

    pdf = pypdfium2.PdfDocument(path)
    try:
        pages = []
        for number in range(len(pdf)):
            page = pdf[number]
            layer = page.get_textpage().get_text_range()
            image_share = 0.0
            if letters(layer) < IMAGE_PAGE_LETTERS:
                width, height = page.get_size()
                for image in page.get_objects(filter=[pdfium_c.FPDF_PAGEOBJ_IMAGE]):
                    left, bottom, right, top = image.get_bounds()
                    covered = max(0.0, min(right, width) - max(left, 0)) * max(0.0, min(top, height) - max(bottom, 0))
                    image_share = max(image_share, covered / max(1.0, width * height))
            pages.append({"layer": layer, "image_share": image_share})
        return pages
    finally:
        pdf.close()


# Why a page's text layer cannot be used ("no_text", "broken", "garbled", "image"), or None if it can.
def recognition_reason(layer: str, image_share: float = 0.0) -> str | None:
    found = letters(layer)
    if found < MIN_LETTERS:
        return "no_text"
    visible = [character for character in layer if not character.isspace()]
    if len(visible) >= 50 and sum(is_junk(c) for c in visible) / len(visible) > JUNK_SHARE:
        return "broken"
    if len(visible) >= 200 and len(ODD_CHARACTERS.findall(layer.translate(LIGATURES))) / len(visible) > GARBLED_SHARE:
        return "garbled"
    if found < IMAGE_PAGE_LETTERS and image_share > IMAGE_SHARE:
        return "image"
    return None


# A text layer as plain text: line breaks inside words rejoined, junk characters removed.
def plain_layer(layer: str) -> str:
    text = re.sub(r"[­￾\x02]\r?\n", "", layer)
    text = "".join(character for character in text if not is_junk(character))
    return text.replace("\r\n", "\n").strip()


# --- Readers ------------------------------------------------------------------------------


# The installed version of a package, or "unknown".
def package_version(name: str) -> str:
    try:
        return version(name)
    except PackageNotFoundError:
        return "unknown"


# Consecutive runs in a list of page numbers: [1, 2, 3, 7] -> [(1, 3), (7, 7)].
def runs(pages: list[int]) -> list[tuple[int, int]]:
    result: list[tuple[int, int]] = []
    for number in sorted(pages):
        if result and number == result[-1][1] + 1:
            result[-1] = (result[-1][0], number)
        else:
            result.append((number, number))
    return result


class DoclingReader:
    """docling: pages with a text layer without recognition; with ocr=True, full-page RapidOCR."""

    def __init__(self, ocr: bool = False):
        self.ocr = ocr
        self.name = f"docling {package_version('docling')}"
        if ocr:
            self.name += f" with rapidocr {package_version('rapidocr')}"
        self.converters: dict[str | None, Any] = {}

    # A converter (made once) for a recognition language; without recognition, one for all.
    def converter(self, language: str | None):
        key = language if self.ocr else None
        if key not in self.converters:
            from docling.datamodel.base_models import InputFormat
            from docling.datamodel.pipeline_options import PdfPipelineOptions, RapidOcrOptions
            from docling.document_converter import DocumentConverter, PdfFormatOption

            if self.ocr:
                ocr_options = RapidOcrOptions(force_full_page_ocr=True, **({"lang": [key]} if key else {}))
                options = PdfPipelineOptions(do_ocr=True, ocr_options=ocr_options, document_timeout=DOCUMENT_TIMEOUT)
            else:
                options = PdfPipelineOptions(do_ocr=False, document_timeout=DOCUMENT_TIMEOUT)
            converter = DocumentConverter(format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=options)})
            converter.initialize_pipeline(InputFormat.PDF)  # an unknown language fails here, not mid-file
            self.converters[key] = converter
        return self.converters[key]

    # Markdown of the given pages. Without recognition the file is read in one go; with it, runs of pages.
    def read(self, path: Path, pages: list[int], language: str | None = None) -> dict[int, str]:
        if not pages:
            return {}
        language = language.lower() if self.ocr and language else None
        try:
            converter = self.converter(language)
        except Exception:  # a language the recogniser does not know: its default
            converter = self.converter(None)
        found: dict[int, str] = {}
        for first, last in (runs(pages) if self.ocr else [(min(pages), max(pages))]):
            document = converter.convert(path, page_range=(first, last)).document
            found.update(markdown_by_page(document, [n for n in pages if first <= n <= last]))
        return found


# Markdown of each page of a docling document, from one export with page-break markers; the parts are
# matched to the pages their items are on. If they do not match, each page is exported on its own (slow).
def markdown_by_page(document: Any, pages: list[int]) -> dict[int, str]:
    on_page = [item.prov[0].page_no for item, _ in document.iterate_items() if getattr(item, "prov", None)]
    order = [n for i, n in enumerate(on_page) if i == 0 or n != on_page[i - 1]]
    parts = document.export_to_markdown(page_break_placeholder=PAGE_BREAK).split(PAGE_BREAK)
    if len(parts) != max(1, len(order)):
        return {n: document.export_to_markdown(page_no=n) for n in pages}
    found = {n: "" for n in pages}
    for number, part in zip(order, parts):
        if number in found and part.strip():
            found[number] = f"{found[number]}\n\n{part.strip()}".strip()
    return found


# LiteParse runs in a process of its own: its ONNX Runtime clashes with docling's in one process.
OCRIA_WORKER = """
import json, os, sys
from importlib.metadata import version
from pathlib import Path
from liteparse import LiteParse
models = Path(os.environ.get("LITEPARSE_MODEL_DIR", Path.home() / ".cache/liteparse/models")) / "ocria-nano"
model_version = json.loads((models / "manifest.json").read_text()).get("version", "unknown")
parser = LiteParse(ocr_backend="ocria-nano", output_format="markdown", table_model=str(models / "tablenet.bin"),
                   continue_on_page_error=True, quiet=True)
parser.warm_up()
print(json.dumps({"name": f"ocria-nano {model_version} via liteparse {version('liteparse')}"}), flush=True)
for line in sys.stdin:
    request = json.loads(line)
    try:
        result = parser.parse(request["path"])
        pages = {p.page_num: p.markdown for p in result.pages if p.page_num in request["pages"]}
        print(json.dumps({"pages": pages}), flush=True)
    except Exception as error:
        print(json.dumps({"error": f"{type(error).__name__}: {error}"[:300]}), flush=True)
"""


class OcriaReader:
    """OCRia-nano-1 through LiteParse, in a worker process started on first use and restarted if it dies."""

    def __init__(self):
        self.process: subprocess.Popen | None = None
        self.name = "ocria-nano"

    # Start the worker and read the tool's name and versions from its first line.
    def start(self) -> None:
        self.process = subprocess.Popen([sys.executable, "-I", "-c", OCRIA_WORKER], stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        first = self.process.stdout.readline()
        if not first:
            self.process = None
            raise RuntimeError("OCRia-nano-1 did not start: install liteparse and run `lit models pull ocria-nano`")
        self.name = json.loads(first)["name"]

    # Markdown of the given pages; LiteParse reads the whole file (pages with text cost it little).
    def read(self, path: Path, pages: list[int], language: str | None = None) -> dict[int, str]:
        if not pages:
            return {}
        if self.process is None or self.process.poll() is not None:
            self.start()
        self.process.stdin.write(json.dumps({"path": str(path), "pages": pages}) + "\n")
        self.process.stdin.flush()
        line = self.process.stdout.readline()
        if not line:
            self.process = None
            raise RuntimeError("OCRia-nano-1 worker stopped")
        answer = json.loads(line)
        if "error" in answer:
            raise RuntimeError(answer["error"])
        return {int(number): text for number, text in answer["pages"].items()}

    # Stop the worker.
    def close(self) -> None:
        if self.process is not None and self.process.poll() is None:
            self.process.stdin.close()
            self.process.wait(timeout=30)


# The reader for pages that need text recognition, or None.
def recognition_reader(ocr: str) -> Reader | None:
    if ocr == "rapidocr":
        return DoclingReader(ocr=True)
    if ocr == "ocria-nano":
        return OcriaReader()
    return None


# --- Language -----------------------------------------------------------------------------


# A detector for the EU's languages (lingua) that answers None when unsure, or None if not installed.
def language_detector() -> Any | None:
    try:
        from lingua import IsoCode639_1, Language, LanguageDetectorBuilder
    except ImportError:
        return None
    languages = [Language.from_iso_code_639_1(getattr(IsoCode639_1, code)) for code in EU_LANGUAGES]
    return LanguageDetectorBuilder.from_languages(*languages).with_minimum_relative_distance(0.1).build()


# The language of a text (ISO 639-1 in capitals, as in the feedback table), or None.
def detect_language(text: str, detector: Any | None) -> str | None:
    if detector is None or letters(text) < LANGUAGE_MIN_LETTERS:
        return None
    start = max(0, len(text) // 4 - LANGUAGE_SAMPLE // 2) if len(text) > 2 * LANGUAGE_SAMPLE else 0
    found = detector.detect_language_of(text[start:start + LANGUAGE_SAMPLE])
    return found.iso_code_639_1.name if found is not None else None


# --- One file -----------------------------------------------------------------------------


# Read one PDF: text layer, docling for pages with text, recognition for the others. A cache record.
def extract_file(path: Path, language: str | None, docling: Reader, recognition: Reader | None,
                 detector: Any | None = None) -> dict[str, Any]:
    layers = page_layers(path)
    numbers = list(range(1, len(layers) + 1))
    reasons = {n: recognition_reason(layers[n - 1]["layer"], layers[n - 1]["image_share"]) for n in numbers}
    to_recognise = [n for n in numbers if reasons[n]]
    with_text = [n for n in numbers if not reasons[n]]
    pages = {n: {"page": n, "layer_letters": letters(layers[n - 1]["layer"]), "reason": reasons[n],
                 "source": None, "tool_letters": None} for n in numbers}
    texts: dict[int, str] = {}
    tools, errors = [], []

    if with_text:
        try:
            read = docling.read(path, with_text, None)
            tools.append(docling.name)
        except Exception as error:  # docling failed on the file: the text layer is used for every page
            read = {}
            errors.append(f"docling: {type(error).__name__}: {error}"[:300])
        for n in with_text:
            pages[n]["tool_letters"] = letters(read.get(n)) if n in read else None
            lost, pages[n]["word_recall"] = lost_text(layers[n - 1]["layer"], read.get(n))
            texts[n] = plain_layer(layers[n - 1]["layer"]) if lost else read[n]
            pages[n]["source"] = "text_layer" if lost else "docling"

    if to_recognise and recognition is not None:
        so_far = "\n".join(texts.values())
        guess = detect_language(so_far, detector) or language  # the file's own language before the comment's
        try:
            recognised = recognition.read(path, to_recognise, guess)
            tools.append(recognition.name)
        except Exception as error:  # recorded; those pages fall back to their text layer, if any
            recognised = {}
            errors.append(f"recognition: {type(error).__name__}: {error}"[:300])
        for n in to_recognise:
            found, layer = recognised.get(n, ""), layers[n - 1]["layer"]
            pages[n]["tool_letters"] = letters(found) if n in recognised else None
            if letters(found) >= max(MIN_LETTERS, pages[n]["layer_letters"]):
                texts[n], pages[n]["source"] = found, "ocr"
            elif reasons[n] == "image":  # recognition found less than the stamp-and-scan page's own layer
                texts[n], pages[n]["source"] = plain_layer(layer), "text_layer"

    text = "\n\n".join(texts[n].strip() for n in numbers if texts.get(n, "").strip())
    text = scrub_contacts(text.translate(LIGATURES))  # e-mail addresses and phone numbers, before anything is written
    sources = [pages[n]["source"] for n in numbers]
    without_text = sum(1 for n in to_recognise if pages[n]["source"] is None)
    if letters(text) >= MIN_LETTERS:
        status = "ok"
    elif without_text and recognition is None:
        status = "needs_ocr"
    else:
        status = "empty"
    return {
        "text": text,
        "text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest() if text else None,
        "text_language": detect_language(text, detector),
        "status": status,
        "method": "+".join(s for s in ("docling", "text_layer", "ocr") if s in sources) or "none",
        "pages": len(numbers),
        "pages_ocr": sources.count("ocr"),
        "pages_text_layer": sources.count("text_layer"),
        "pages_without_text": without_text,
        "letters": letters(text),
        "tool": "; ".join(tools) or None,
        "error": "; ".join(errors) or None,
        "page_details": [pages[n] for n in numbers],
    }


# --- The cache ----------------------------------------------------------------------------


# Where a file's record is kept.
def cache_path(dataset: Path, sha256: str) -> Path:
    return dataset / "cache" / "texts" / sha256[:2] / f"{sha256}.json.gz"


# The marker left while a file is being read.
def marker_path(dataset: Path, sha256: str) -> Path:
    return cache_path(dataset, sha256).with_name(f"{sha256}.{STARTED}")


# Keep one file's record (via a temporary file, so a crash never leaves half a record).
def write_record(dataset: Path, sha256: str, record: dict[str, Any]) -> None:
    path = cache_path(dataset, sha256)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    with gzip.open(temporary, "wt", encoding="utf-8") as handle:
        json.dump(record, handle, ensure_ascii=False)
    os.replace(temporary, path)


# One file's record, or None.
def read_record(dataset: Path, sha256: str) -> dict[str, Any] | None:
    path = cache_path(dataset, sha256)
    if not path.exists():
        return None
    with gzip.open(path, "rt", encoding="utf-8") as handle:
        return json.load(handle)


# Files whose reading was cut short by a crash: recorded as failed, so the next run skips them.
def record_crashes(dataset: Path) -> int:
    found = 0
    for marker in (dataset / "cache" / "texts").glob(f"*/*.{STARTED}"):
        sha = marker.name.split(".")[0]
        write_record(dataset, sha, {"file_sha256": sha, "status": "failed", "method": "none", "text": None,
                                    "error": "the process stopped while reading this file (crash or interruption)",
                                    "extracted_at": now()})
        marker.unlink()
        found += 1
    return found


# The current time, for records.
def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# --- A run --------------------------------------------------------------------------------


# The downloaded files to read: one row per distinct file, with its feedback's language.
def files_to_read(dataset: Path, redo: bool = False, retry_failed: bool = False) -> pd.DataFrame:
    attachments = pd.read_parquet(dataset / "attachments.parquet")
    if "file_status" not in attachments:
        return attachments.iloc[0:0]
    downloaded = attachments[attachments["file_status"] == "downloaded"]
    feedback = pd.read_parquet(dataset / "feedback.parquet", columns=["feedback_id", "language"])
    files = downloaded.merge(feedback, on="feedback_id", how="left").drop_duplicates("file_sha256")
    if redo:
        return files
    keep = []
    for sha in files["file_sha256"]:
        record = read_record(dataset, sha) if cache_path(dataset, sha).exists() else None
        keep.append(record is None or (retry_failed and record.get("status") == "failed"))
    return files[keep]


# Read the files, keeping a record for each. Quiet unless progress is asked for.
def extract_texts(dataset: Path, files: pd.DataFrame, ocr: str, progress: bool = False,
                  docling: Reader | None = None, recognition: Reader | None = None) -> TextsResult:
    docling = docling or DoclingReader()
    recognition = recognition if recognition is not None else recognition_reader(ocr)
    detector = language_detector()
    result = TextsResult()
    try:
        for row in tqdm(files.itertuples(), total=len(files), desc="Texts", unit="file", disable=not progress):
            sha = row.file_sha256
            base = {"file_sha256": sha, "ocr_option": ocr, "extracted_at": now()}
            if row.file_type != "pdf":
                write_record(dataset, sha, {**base, "status": "not_pdf", "method": "none", "text": None})
                continue
            language = row.language if isinstance(row.language, str) else None
            marker = marker_path(dataset, sha)
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.touch()
            try:
                record = {**base, **extract_file(dataset / row.file_path, language, docling, recognition, detector)}
                result.extracted += 1
            except KeyboardInterrupt:  # stopped by the user: not the file's fault
                marker.unlink(missing_ok=True)
                raise
            except Exception as error:  # a file that cannot be read at all is recorded and skipped
                reason = f"{type(error).__name__}: {error}"[:300]
                result.failed[sha] = reason
                record = {**base, "status": "failed", "method": "none", "text": None, "error": reason}
            write_record(dataset, sha, record)
            marker.unlink()
    finally:
        if isinstance(recognition, OcriaReader):
            recognition.close()
    return result


# New rows for attachment_texts from the cache: one per downloaded attachment that has a record
# (only for the given files, if any are given).
def rows_from_cache(dataset: Path, only: set[str] | None = None) -> pd.DataFrame:
    attachments = pd.read_parquet(dataset / "attachments.parquet", columns=["attachment_id", "file_status", "file_sha256"])
    downloaded = attachments[attachments["file_status"] == "downloaded"]
    if only is not None:
        downloaded = downloaded[downloaded["file_sha256"].isin(only)]
    records = {sha: read_record(dataset, sha) for sha in downloaded["file_sha256"].unique()}
    rows = []
    for row in downloaded.itertuples():
        record = records.get(row.file_sha256)
        if record is not None:
            rows.append({column: record.get(column) for column in COLUMNS} | {"attachment_id": int(row.attachment_id)})
    return pd.DataFrame(rows, columns=COLUMNS)


# Merge the cache's rows (all, or those of the given files) into attachment_texts as it was
# (rows are added or replaced, never dropped) and write it.
def write_texts_table(dataset: Path, only: set[str] | None = None) -> pd.DataFrame:
    path = dataset / "attachment_texts.parquet"
    old = pd.read_parquet(path) if path.exists() else pd.DataFrame(columns=COLUMNS)
    table = union_by_key(old, rows_from_cache(dataset, only), ["attachment_id"])
    table["attachment_id"] = table["attachment_id"].astype("int64")
    for column in ("pages", "pages_ocr", "pages_text_layer", "pages_without_text", "letters"):
        table[column] = pd.to_numeric(table[column]).astype("Int64")
    table = table.sort_values("attachment_id").reset_index(drop=True)
    write_tables(dataset, {"attachment_texts": table}, row_group_size=5_000)
    return table
