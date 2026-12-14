"""Tests for text extraction: routing pages, the completeness check, the cache and the table.

docling and OCRia are replaced by stand-in readers; the PDFs are written by hand below.
"""

import json

import pandas as pd
import pytest

from haveyoursay_builder.cli import main
from haveyoursay_builder.texts import (
    cache_path,
    detect_language,
    extract_file,
    extract_texts,
    files_to_read,
    language_detector,
    marker_path,
    plain_layer,
    read_record,
    recognition_reason,
    record_crashes,
    runs,
    write_texts_table,
)

PROSE = ("The committee welcomes the proposal and asks the Commission to consider the costs for small firms "
         "carefully before adopting the act. ") * 4  # about 400 letters


# A PDF with one page per entry: {"text": lines or None, "image": True for a picture covering most of the page}.
def make_pdf(pages: list[dict]) -> bytes:
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>", None,
               b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
               b"<< /Type /XObject /Subtype /Image /Width 1 /Height 1 /ColorSpace /DeviceGray "
               b"/BitsPerComponent 8 /Length 1 >>\nstream\n\x80\nendstream"]
    kids = []
    for page in pages:
        content = b""
        if page.get("image"):
            content += b"q 500 0 0 700 50 50 cm /Im1 Do Q\n"
        if page.get("text"):
            lines = [line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)") for line in page["text"]]
            content += b"BT /F1 9 Tf 40 780 Td 11 TL " + b" ".join(f"({line}) Tj T*".encode("latin-1") for line in lines) + b" ET"
        objects.append(b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream")
        content_id = len(objects)
        objects.append(b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents %d 0 R "
                       b"/Resources << /Font << /F1 3 0 R >> /XObject << /Im1 4 0 R >> >> >>" % content_id)
        kids.append(len(objects))
    objects[1] = b"<< /Type /Pages /Kids [" + b" ".join(b"%d 0 R" % k for k in kids) + b"] /Count %d >>" % len(kids)
    out, offsets = b"%PDF-1.4\n", []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref)
    return out


# Lines of about 80 characters from a text, for make_pdf.
def lines(text: str) -> list[str]:
    words, result, line = text.split(), [], ""
    for word in words:
        if len(line) + len(word) > 80:
            result.append(line.strip())
            line = ""
        line += word + " "
    return result + [line.strip()]


class FakeReader:
    """A stand-in reader that returns given texts per page and remembers what it was asked."""

    def __init__(self, name, texts=None, fail=False):
        self.name, self.texts, self.fail, self.asked = name, texts or {}, fail, []

    def read(self, path, pages, language=None):
        self.asked.append((list(pages), language))
        if self.fail:
            raise RuntimeError("boom")
        return {n: self.texts.get(n, f"text of page {n} " + PROSE) for n in pages}


@pytest.fixture
def pdf(tmp_path):
    def write(pages, name="file.pdf"):
        path = tmp_path / name
        path.write_bytes(make_pdf(pages))
        return path
    return write


# Pages without letters, with a broken layer, or a big image with a stamp need recognition.
def test_recognition_reasons():
    assert recognition_reason("Ref. Ares 1") == "no_text"
    assert recognition_reason(PROSE) is None
    broken = "".join(chr(0xE000 + i % 50) for i in range(300)) + PROSE[:100]
    assert recognition_reason(broken) == "broken"
    assert recognition_reason("Sent by fax from the office of the association", image_share=0.9) == "image"
    assert recognition_reason(PROSE, image_share=0.9) is None  # enough text: the layer is the page


# Runs of pages, and the text layer as plain text.
def test_runs_and_plain_layer():
    assert runs([7, 1, 2, 3, 9]) == [(1, 3), (7, 7), (9, 9)]
    assert plain_layer("regu­\r\nlation text\r\n") == "regulation text"


# Pages with text go to docling, the others to recognition; the text keeps page order.
def test_pages_are_routed_and_spliced(pdf):
    path = pdf([{"text": lines(PROSE)}, {"text": None}, {"text": ["Received by fax on 12 May 2021 from the association office"], "image": True},
                {"text": lines(PROSE)}])
    docling = FakeReader("docling X")
    ocr = FakeReader("ocr Y", {2: "scanned page two " + PROSE, 3: "scanned page three " + PROSE})
    record = extract_file(path, "DE", docling, ocr)
    assert docling.asked == [([1, 4], None)]
    assert ocr.asked[0][0] == [2, 3]
    text = record["text"]
    assert text.index("page 1") < text.index("page two") < text.index("page three") < text.index("page 4")
    assert record["method"] == "docling+ocr"
    assert (record["pages"], record["pages_ocr"], record["pages_text_layer"]) == (4, 2, 0)
    assert record["tool"] == "docling X; ocr Y"
    assert [p["reason"] for p in record["page_details"]] == [None, "no_text", "image", None]


# The recogniser's language comes from the file's own text where there is enough of it.
def test_recognition_language_from_the_file(pdf):
    german = ("Die Kommission sollte die Kosten für kleine Unternehmen sorgfältig prüfen, bevor sie den "
              "Rechtsakt annimmt. Wir begrüßen den Vorschlag grundsätzlich. ") * 4
    path = pdf([{"text": lines(PROSE)}, {"text": None}])
    ocr = FakeReader("ocr")
    extract_file(path, "EN", FakeReader("docling", {1: german}), ocr, language_detector())
    assert ocr.asked[0][1] == "DE"


# A page where docling returns much less than the text layer gets the text layer instead.
def test_lost_text_falls_back_to_the_layer(pdf):
    path = pdf([{"text": lines(PROSE)}, {"text": lines(PROSE)}])
    record = extract_file(path, None, FakeReader("docling", {2: "Chart"}), None)
    assert record["pages_text_layer"] == 1
    assert record["page_details"][1]["source"] == "text_layer"
    assert record["text"].count("committee welcomes") == 8
    assert record["method"] == "docling+text_layer"


# If docling fails on a file, its text layer is used for every page and the file is not failed.
def test_docling_failure_uses_the_layer(pdf):
    path = pdf([{"text": lines(PROSE)}, {"text": ["Short page with some forty letters in it, more or less."]}])
    record = extract_file(path, None, FakeReader("docling", fail=True), None)
    assert record["status"] == "ok"
    assert record["method"] == "text_layer"
    assert "Short page" in record["text"]
    assert record["error"].startswith("docling: RuntimeError")


# A scan without recognition is marked as needing it; recognition finding less than a stamp's layer keeps the layer.
def test_scans_without_recognition_and_weak_recognition(pdf):
    scan = pdf([{"text": None, "image": True}], name="scan.pdf")
    assert extract_file(scan, None, FakeReader("docling"), None)["status"] == "needs_ocr"
    stamped = pdf([{"text": ["Received by fax on 12 May 2021 from the association office"], "image": True}],
                  name="stamped.pdf")
    record = extract_file(stamped, None, FakeReader("docling"), FakeReader("ocr", {1: "x"}))
    assert record["page_details"][0]["source"] == "text_layer"
    assert "Received by fax" in record["text"]


# E-mail addresses are replaced before the text is kept; the text gets a checksum and a language.
def test_emails_checksum_language(pdf):
    path = pdf([{"text": lines(PROSE)}])
    record = extract_file(path, None, FakeReader("docling", {1: PROSE + " Contact: jane.doe@example.org"}), None,
                          language_detector())
    assert "@" not in record["text"] and "[e-mail removed]" in record["text"]
    assert len(record["text_sha256"]) == 64
    assert record["text_language"] == "EN"


# Language detection answers None for short texts.
def test_language_needs_enough_text():
    detector = language_detector()
    assert detect_language("text text", detector) is None
    assert detect_language(PROSE, detector) == "EN"


# A small dataset folder with two attachments sharing one file, one other file and one missing.
@pytest.fixture
def dataset(tmp_path):
    folder = tmp_path / "ds"
    (folder / "files" / "1").mkdir(parents=True)
    (folder / "files" / "1" / "11.pdf").write_bytes(make_pdf([{"text": lines(PROSE)}]))
    (folder / "files" / "1" / "12.pdf").write_bytes(make_pdf([{"text": lines(PROSE)}]))
    (folder / "files" / "1" / "13.pdf").write_bytes(make_pdf([{"text": None}]))
    pd.DataFrame({
        "attachment_id": [11, 12, 13, 14],
        "feedback_id": [101, 102, 103, 104],
        "file_path": ["files/1/11.pdf", "files/1/12.pdf", "files/1/13.pdf", None],
        "file_status": ["downloaded", "downloaded", "downloaded", "missing"],
        "file_sha256": ["a" * 64, "a" * 64, "b" * 64, None],
        "file_type": ["pdf", "pdf", "pdf", None],
        "pages": [1, 1, 1, 2],
    }).to_parquet(folder / "attachments.parquet", index=False)
    pd.DataFrame({"feedback_id": [101, 102, 103, 104], "language": ["EN", "EN", "FR", "DE"]}).to_parquet(
        folder / "feedback.parquet", index=False)
    (folder / "dataset.json").write_text("{}", encoding="utf-8")
    return folder


# Each distinct file is read once; the table has a row per downloaded attachment; a second run reads nothing.
def test_run_resumes_and_table_has_a_row_per_attachment(dataset):
    files = files_to_read(dataset)
    assert sorted(files["file_sha256"]) == ["a" * 64, "b" * 64]
    result = extract_texts(dataset, files, "none", docling=FakeReader("docling"))
    assert result.extracted == 2
    assert files_to_read(dataset).empty
    table = write_texts_table(dataset)
    assert sorted(table["attachment_id"]) == [11, 12, 13]
    assert table.set_index("attachment_id").loc[13, "status"] == "needs_ocr"
    assert table.set_index("attachment_id").loc[11, "text"] == table.set_index("attachment_id").loc[12, "text"]


# The table only grows: rows held from before (e.g. from the provided dataset, without a cache) are kept.
def test_table_keeps_rows_without_cache(dataset):
    pd.DataFrame({"attachment_id": [99], "text": ["legacy text"], "status": ["ok"]}).to_parquet(
        dataset / "attachment_texts.parquet", index=False)
    extract_texts(dataset, files_to_read(dataset), "none", docling=FakeReader("docling"))
    table = write_texts_table(dataset)
    assert 99 in set(table["attachment_id"])
    assert len(table) == 4


# A file that was being read when the process died is recorded as failed, skipped, and retried on request.
def test_crash_marker_and_retry(dataset):
    sha = "b" * 64
    marker = marker_path(dataset, sha)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.touch()
    assert record_crashes(dataset) == 1
    assert read_record(dataset, sha)["status"] == "failed"
    assert sha not in set(files_to_read(dataset)["file_sha256"])
    assert sha in set(files_to_read(dataset, retry_failed=True)["file_sha256"])


# A file that raises is recorded as failed and the run goes on.
def test_failed_file_is_recorded(dataset, monkeypatch):
    import haveyoursay_builder.texts as texts

    original = texts.extract_file

    def flaky(path, *args, **kwargs):
        if path.name == "13.pdf":
            raise ValueError("unreadable")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(texts, "extract_file", flaky)
    result = extract_texts(dataset, files_to_read(dataset), "none", docling=FakeReader("docling"))
    assert list(result.failed.values()) == ["ValueError: unreadable"]
    assert read_record(dataset, "b" * 64)["status"] == "failed"
    assert not cache_path(dataset, "b" * 64).with_name("b" * 64 + ".started").exists()


# The command writes the table and records its settings in the manifest; OCRia comes with a licence note.
def test_command_texts(dataset, monkeypatch, capsys):
    import sys
    import types

    import haveyoursay_builder.cli as cli

    monkeypatch.setitem(sys.modules, "docling", types.ModuleType("docling"))  # the readers are stand-ins

    real = cli.extract_texts
    monkeypatch.setattr(cli, "extract_texts", lambda d, f, ocr, progress: real(
        d, f, ocr, docling=FakeReader("docling"), recognition=FakeReader("ocr")))
    assert main(["texts", str(dataset), "--ocr", "ocria-nano"]) == 0
    output = capsys.readouterr().out
    assert "licence" in output and "attachment_texts: 3 rows" in output
    assert json.loads((dataset / "dataset.json").read_text())["texts"]["ocr"] == "ocria-nano"


class FakeDocument:
    """A stand-in docling document: items on pages, exported with page-break markers."""

    def __init__(self, items):
        self.items = items  # (page, text)

    def iterate_items(self):
        for page, text in self.items:
            yield type("Item", (), {"prov": [type("Prov", (), {"page_no": page})()], "text": text})(), 0

    def export_to_markdown(self, page_no=None, page_break_placeholder=None):
        if page_no is not None:
            return "\n\n".join(text for page, text in self.items if page == page_no)
        parts, last = [], None
        for page, text in self.items:
            if last is not None and page != last and page_break_placeholder:
                parts.append(page_break_placeholder)
            parts.append(text)
            last = page
        return "\n\n".join(parts)


# One export split at page breaks gives each page its text; pages without items get nothing.
def test_markdown_by_page():
    from haveyoursay_builder.texts import markdown_by_page

    document = FakeDocument([(1, "a"), (1, "b"), (3, "c"), (4, "d")])
    assert markdown_by_page(document, [1, 2, 3, 4]) == {1: "a\n\nb", 2: "", 3: "c", 4: "d"}
    odd = FakeDocument([(1, "a"), (2, "b")])
    odd.export_to_markdown = lambda page_no=None, page_break_placeholder=None: (
        "x" if page_no is None else {1: "a", 2: "b"}[page_no])  # no markers: each page on its own
    assert markdown_by_page(odd, [1, 2]) == {1: "a", 2: "b"}


# A layer that repeats its text (fake bold, hidden copies) does not count as text lost by docling.
def test_repeated_layer_is_not_lost_text(pdf):
    path = pdf([{"text": lines(PROSE) + lines(PROSE)}])
    record = extract_file(path, None, FakeReader("docling", {1: PROSE}), None)
    assert record["page_details"][0]["source"] == "docling"
    assert record["page_details"][0]["word_recall"] == 1.0


# In batches, the table is written after each batch, and the full table at the end.
def test_command_texts_in_batches(dataset, monkeypatch, capsys):
    import sys
    import types

    import haveyoursay_builder.cli as cli

    monkeypatch.setitem(sys.modules, "docling", types.ModuleType("docling"))  # the readers are stand-ins

    real, writes = cli.extract_texts, []
    monkeypatch.setattr(cli, "TEXTS_BATCH", 1)
    monkeypatch.setattr(cli, "extract_texts", lambda d, f, ocr, progress: real(d, f, ocr, docling=FakeReader("docling")))
    real_write = cli.write_texts_table
    monkeypatch.setattr(cli, "write_texts_table", lambda d, only=None: writes.append(only) or real_write(d, only))
    assert main(["texts", str(dataset), "--ocr", "none"]) == 0
    assert "Batch 2 of 2" in capsys.readouterr().out
    assert writes[:2] == [{"a" * 64}, {"b" * 64}] and writes[2] is None
    assert len(pd.read_parquet(dataset / "attachment_texts.parquet")) == 3


# Text layers of fonts whose glyphs map to wrong letters go to text recognition; Word's ligature
# characters are put back as letters.
def test_garbled_layers_and_ligatures(pdf):
    garbled = "Ƌ±ųƋĜĹč ±ųŅƚĹÚ ƋĘå üŅƚųƋĘ ÚåÏ±ÚåØ ŸƋųƚÏƋƚų±Ĭ ÏĘ±ĹčåŸ ±ýåÏƋ ƋĘå ųåƋĜĹ± ±ĹÚ ŞåųĜŞĘåų±Ĭ Ĺåųƴå " * 4
    assert recognition_reason(garbled) == "garbled"
    english = "The regulaƟon of arƟcles in the Commission's proposal makes a diƯerence. " * 6
    assert recognition_reason(english) is None  # readable: only ligatures
    path = pdf([{"text": lines(PROSE)}])
    record = extract_file(path, None, FakeReader("docling", {1: english}), None)
    assert "regulation of articles" in record["text"] and "difference" in record["text"]
