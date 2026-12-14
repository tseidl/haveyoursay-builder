"""Tests for copying and downloading attached files. HTTP is mocked."""

import pandas as pd
import pytest
import responses

from haveyoursay_builder.api import API_BASE, PortalClient
from haveyoursay_builder.cli import main
from haveyoursay_builder.files import (
    FilesResult,
    attachment_list,
    copy_existing,
    detect_type,
    download_files,
    extension,
    file_columns,
)

PDF = b"%PDF-1.7\n" + b"x" * 200 + b"\n%%EOF\n"


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda seconds: None)


# A dataset folder with five attachments: a PDF, an HTML answer, the PDF's document again,
# one without download id, and one the portal no longer has.
@pytest.fixture
def dataset(tmp_path):
    folder = tmp_path / "ds"
    folder.mkdir()
    pd.DataFrame(
        {
            "attachment_id": [1, 2, 3, 4, 5],
            "feedback_id": [10, 10, 11, 11, 12],
            "download_id": ["d1", "d2", "d1", None, "d5"],
            "file_name": ["Paper.PDF", "web.pdf", "paper.pdf", "x.pdf", "gone.docx"],
            "size": [len(PDF)] * 5,
        }
    ).to_parquet(folder / "attachments.parquet")
    pd.DataFrame({"feedback_id": [10, 11, 12], "publication_id": [100, 100, 200]}).to_parquet(
        folder / "feedback.parquet"
    )
    return folder


# Register the download answers.
def mock_downloads(rsps):
    rsps.get(f"{API_BASE}/api/download/d1", body=PDF, content_type="application/pdf")
    rsps.get(f"{API_BASE}/api/download/d2", body=b"<!DOCTYPE html><html>error</html>", content_type="text/html")
    rsps.get(f"{API_BASE}/api/download/d5", status=404, body=b"not found")


# Extensions come from a known list; file types from the first bytes.
def test_extension_and_type():
    assert extension("Position Paper.PDF") == ".pdf"
    assert extension("evil.exe") == ".bin" and extension(None) == ".bin"
    assert detect_type(PDF) == "pdf" and detect_type(b"PK\x03\x04...") == "zip"
    assert detect_type(b"  <!DOCTYPE html>") == "html"


# Downloads: one request per document, HTML is a failure, 404 means gone; status columns.
def test_download_and_status(dataset):
    listed = attachment_list(dataset)
    result = FilesResult()
    with responses.RequestsMock() as rsps:
        mock_downloads(rsps)
        download_files(dataset, PortalClient(sleep=lambda s: None), listed, result)
        assert len(rsps.calls) == 3  # d1 once for two attachments
    assert (dataset / "files/100/1.pdf").read_bytes() == PDF
    assert (dataset / "files/100/3.pdf").exists()
    columns = file_columns(dataset, listed, result, pd.DataFrame())
    assert columns.loc[1, "file_status"] == "downloaded" and columns.loc[1, "file_type"] == "pdf"
    assert columns.loc[1, "file_sha256"] == columns.loc[3, "file_sha256"]
    assert columns.loc[2, "file_status"] == "failed" and "HTML" in columns.loc[2, "file_error"]
    assert columns.loc[4, "file_status"] == "no_download_id"
    assert columns.loc[5, "file_status"] == "gone" and "404" in columns.loc[5, "file_error"]
    assert not (dataset / "files/100/2.pdf").exists()


# Files of an earlier collection are copied only if their type fits and they are complete.
def test_copy_existing(dataset, tmp_path):
    source = tmp_path / "old"
    source.mkdir()
    (source / "1.pdf").write_bytes(PDF)
    (source / "3.pdf").write_bytes(b"<html>not a pdf</html>" + b" " * 200)
    (source / "5.docx").write_bytes(b"PK\x03\x04" + b"y" * 5000)  # no end-of-archive record
    result = copy_existing(dataset, source, attachment_list(dataset), FilesResult())
    assert result.copied == 1
    assert (dataset / "files/100/1.pdf").exists() and not (dataset / "files/100/3.pdf").exists()
    assert (source / "1.pdf").exists()  # copied, not moved


# The command copies, downloads and writes the file columns into the attachments table.
def test_files_command(dataset, tmp_path, capsys):
    source = tmp_path / "old"
    source.mkdir()
    (source / "1.pdf").write_bytes(PDF)
    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
        mock_downloads(rsps)
        assert main(["files", str(dataset), "--copy-from", str(source)]) == 0
    out = capsys.readouterr().out
    assert "Copied 1 files" in out
    attachments = pd.read_parquet(dataset / "attachments.parquet").set_index("attachment_id")
    assert attachments.loc[1, "file_path"] == "files/100/1.pdf"
    assert attachments["file_status"].value_counts().to_dict() == {"downloaded": 2, "failed": 1, "no_download_id": 1, "gone": 1}
    assert (dataset / "previous" / "attachments.parquet").exists()


# A PDF without its end marker is incomplete, as downloaded or copied.
def test_incomplete_pdf_is_a_failure(dataset):
    listed = attachment_list(dataset)
    result = FilesResult()
    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
        rsps.get(f"{API_BASE}/api/download/d1", body=b"%PDF-1.7 cut off", content_type="application/pdf")
        rsps.get(f"{API_BASE}/api/download/d2", body=PDF, content_type="application/pdf")
        rsps.get(f"{API_BASE}/api/download/d5", body=PDF, content_type="application/pdf")
        download_files(dataset, PortalClient(sleep=lambda s: None), listed, result)
    assert "incomplete" in result.failed[1]


# With nothing to download, the command still records the file columns.
def test_files_command_with_nothing_to_download(dataset, capsys):
    with responses.RequestsMock():
        assert main(["files", str(dataset), "--limit", "0"]) == 0
    assert "0 files to download" in capsys.readouterr().out


# An attachment named .docx that the portal delivers as a PDF is stored as .pdf.
def test_file_named_by_content(dataset):
    listed = attachment_list(dataset)
    result = FilesResult()
    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
        rsps.get(f"{API_BASE}/api/download/d1", body=PDF, content_type="application/pdf")
        rsps.get(f"{API_BASE}/api/download/d2", body=PDF, content_type="application/pdf")
        rsps.get(f"{API_BASE}/api/download/d5", body=PDF, content_type="application/pdf")
        download_files(dataset, PortalClient(sleep=lambda s: None), listed, result)
    assert (dataset / "files/200/5.pdf").exists() and not (dataset / "files/200/5.docx").exists()
