"""Attached files: copied from an earlier collection or downloaded, into the dataset folder.

  <dataset>/files/<publication_id>/<attachment_id><extension from the content: .pdf, …>

Downloads go one at a time through the polite client. Files are small (the portal caps an
upload at a few MB; the largest of 101,112 in November 2026 was 6.5 MB), so each is fetched
whole and written via a temporary file; an existing file is never overwritten. A document
shared by several attachments (same portal document id) is downloaded once and copied.

What happened to each file is recorded in the `attachments` table: `file_path` (relative to
the dataset folder), `file_status` (downloaded, failed, gone, missing, no_download_id),
`file_error` (HTTP code or reason, never a file name), `file_bytes`, `file_sha256` (the same
file attached twice is extracted once) and `file_type` (from the file's first bytes, since
names and contents sometimes disagree: the portal renders some Word files as PDF).

The portal's `size` is not the size of the file it delivers (often half of it, checked on
25 November), so files are checked for completeness instead: a PDF must end with %%EOF, a
zip-based office file must contain its end-of-archive record.
"""

from __future__ import annotations

import hashlib
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path

import pandas as pd
from tqdm import tqdm

from haveyoursay_builder.api import PortalClient, PortalError

DOWNLOAD_PATH = "/api/download/{}"
# Extensions taken over from file names; anything else is stored as .bin.
EXTENSIONS = {".pdf", ".docx", ".doc", ".odt", ".rtf", ".txt", ".xlsx", ".xls", ".ods", ".pptx", ".jpg", ".jpeg", ".png"}
# The file type a file's first bytes show, and which extensions fit it.
SIGNATURES = [(b"%PDF", "pdf"), (b"PK\x03\x04", "zip"), (b"\xd0\xcf\x11\xe0", "ole"), (b"{\\rtf", "rtf"),
              (b"\xff\xd8\xff", "jpeg"), (b"\x89PNG", "png")]
FITTING = {"pdf": {".pdf"}, "zip": {".docx", ".odt", ".xlsx", ".ods", ".pptx"}, "ole": {".doc", ".xls"},
           "rtf": {".rtf", ".doc"}, "jpeg": {".jpg", ".jpeg"}, "png": {".png"}}


@dataclass
class FilesResult:
    """What a run of copying and downloading did."""

    copied: int = 0
    downloaded: int = 0
    failed: dict[int, str] = field(default_factory=dict)  # attachment_id -> reason
    gone: dict[int, str] = field(default_factory=dict)  # attachment_id -> reason (404, 410)


# The extension for an attachment's file: from its name if known, else ".bin".
def extension(file_name: str | None) -> str:
    suffix = Path(file_name or "").suffix.lower()
    return suffix if suffix in EXTENSIONS else ".bin"


# The type a file's first bytes show: pdf, zip, ole, rtf, jpeg, png, html or other.
def detect_type(head: bytes) -> str:
    for signature, kind in SIGNATURES:
        if head.startswith(signature):
            return kind
    if re.match(rb"\s*<(!doctype|html)", head[:200], re.IGNORECASE):
        return "html"
    return "other"


# The extension a file gets from its content; for office formats, from the file name if it fits.
def extension_for(content: bytes, file_name: str | None) -> str:
    kind = detect_type(content[:512])
    named = extension(file_name)
    if kind in ("zip", "ole") and named in FITTING[kind]:
        return named
    return {"pdf": ".pdf", "rtf": ".rtf", "jpeg": ".jpg", "png": ".png", "zip": ".zip", "ole": ".ole"}.get(
        kind, named if named in (".txt",) else ".bin"
    )


# The folder of an attachment's file, relative to the dataset folder.
def folder_for(publication_id: int) -> str:
    return f"files/{int(publication_id)}"


# The files on disk, by attachment id, as paths relative to the dataset folder.
def files_on_disk(dataset: Path) -> dict[int, str]:
    found = {}
    for path in (dataset / "files").glob("*/*"):
        if path.stem.isdigit() and path.suffix != ".tmp" and path.is_file():
            found[int(path.stem)] = path.relative_to(dataset).as_posix()
    return found


# The dataset's attachments with the publication they belong to and their file, if on disk.
def attachment_list(dataset: Path) -> pd.DataFrame:
    attachments = pd.read_parquet(dataset / "attachments.parquet")
    feedback = pd.read_parquet(dataset / "feedback.parquet", columns=["feedback_id", "publication_id"])
    listed = attachments.merge(feedback, on="feedback_id", how="left")
    listed["folder"] = listed["publication_id"].map(folder_for)
    listed["path"] = listed["attachment_id"].map(files_on_disk(dataset))
    return listed


# The attachments whose file is not on disk yet.
def missing(dataset: Path, listed: pd.DataFrame) -> pd.DataFrame:
    on_disk = set(files_on_disk(dataset))
    return listed[~listed["attachment_id"].isin(on_disk)]


# Remove temporary files left by an interrupted run.
def remove_leftovers(dataset: Path) -> None:
    for path in (dataset / "files").glob("*/*.tmp"):
        path.unlink()


# Write a file via a temporary file, so that an interruption cannot leave half a file.
def write_file(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_bytes(content)
    temporary.replace(path)


# True if a file's content is complete as far as its type shows (PDF end marker, zip archive end).
def complete(content: bytes) -> bool:
    kind = detect_type(content[:512])
    if kind == "pdf":
        return b"%%EOF" in content[-2048:]
    if kind == "zip":
        return b"PK\x05\x06" in content[-66_000:]
    return kind != "html" and len(content) > 0


# True if a file from elsewhere plausibly is the attachment: a type that fits (a PDF for any
# office file too, as the portal renders uploads as PDF) and complete.
def plausible(content: bytes, file_name: str | None) -> bool:
    if not content:
        return False
    kind = detect_type(content[:512])
    fits = extension(file_name) in FITTING.get(kind, {".txt", ".bin"}) or kind == "pdf"
    return fits and complete(content)


# Copy files of an earlier collection, named <attachment_id>.<extension> in one folder.
# Files are copied, never moved, and only if their type fits and they are complete.
def copy_existing(dataset: Path, source: Path, listed: pd.DataFrame, result: FilesResult) -> FilesResult:
    available = {int(p.stem): p for p in source.iterdir() if p.stem.isdigit() and p.is_file()}
    for row in missing(dataset, listed).itertuples():
        found = available.get(int(row.attachment_id))
        if found is None:
            continue
        content = found.read_bytes()
        if plausible(content, row.file_name):
            target = dataset / row.folder / f"{int(row.attachment_id)}{extension_for(content, row.file_name)}"
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(found, target)
            result.copied += 1
    return result


# Ask the portal for one file. An empty, truncated or HTML answer counts as a failure.
def download(client: PortalClient, download_id: str) -> bytes:
    response = client.get_file(DOWNLOAD_PATH.format(download_id))
    content = response.content
    expected = response.headers.get("Content-Length")
    if not content:
        raise PortalError("empty answer", response.status_code)
    if expected and expected.isdigit() and len(content) < int(expected):
        raise PortalError(f"truncated: {len(content)} of {expected} bytes", response.status_code)
    if response.headers.get("Content-Type", "").startswith("text/html") or detect_type(content[:512]) == "html":
        raise PortalError("an HTML page instead of a file", response.status_code)
    if not complete(content):
        raise PortalError("incomplete file (no end marker)", response.status_code)
    return content


# Download the missing files. Stops when the client's budget is spent or the portal refuses;
# called again (next session), it continues. Failures are recorded and skipped in this run.
def download_files(
    dataset: Path, client: PortalClient, todo: pd.DataFrame, result: FilesResult, progress: bool = False
) -> FilesResult:
    todo = missing(dataset, todo)
    skip = set(result.failed) | set(result.gone)
    todo = todo[~todo["attachment_id"].isin(skip) & todo["download_id"].notna()]
    for download_id, rows in tqdm(todo.groupby("download_id", sort=False), desc="Files", unit="file",
                                  disable=not progress):
        try:
            content = download(client, download_id)
        except PortalError as error:
            reason = f"HTTP {error.status_code}: {error}" if error.status_code else str(error)
            target = result.gone if error.status_code in (404, 410) else result.failed
            for attachment_id in rows["attachment_id"]:
                target[int(attachment_id)] = reason[:200]
            continue
        for row in rows.itertuples():  # one document attached to several feedback: one download
            name = f"{int(row.attachment_id)}{extension_for(content, row.file_name)}"
            write_file(dataset / row.folder / name, content)
        result.downloaded += 1
    return result


# The file columns of the attachments table, from the disk and from this run's failures.
# Checksums already in `previous` (the attachments table as it was) are not computed again.
def file_columns(dataset: Path, listed: pd.DataFrame, result: FilesResult, previous: pd.DataFrame) -> pd.DataFrame:
    known = {}
    if "file_sha256" in previous:
        held = previous.dropna(subset=["file_sha256"])
        known = {int(r.attachment_id): (r.file_bytes, r.file_sha256, r.file_type) for r in held.itertuples()}
    on_disk = files_on_disk(dataset)
    rows = []
    for row in listed.itertuples():
        attachment_id = int(row.attachment_id)
        relative = on_disk.get(attachment_id)
        entry = {"attachment_id": attachment_id, "file_path": None, "file_status": None, "file_error": None,
                 "file_bytes": None, "file_sha256": None, "file_type": None}
        if relative is not None:
            if attachment_id in known:
                size, digest, kind = known[attachment_id]
            else:
                content = (dataset / relative).read_bytes()
                size, digest, kind = len(content), hashlib.sha256(content).hexdigest(), detect_type(content[:512])
            entry.update(file_path=relative, file_status="downloaded", file_bytes=size, file_sha256=digest, file_type=kind)
        elif pd.isna(row.download_id):
            entry["file_status"] = "no_download_id"
        elif attachment_id in result.gone:
            entry.update(file_status="gone", file_error=result.gone[attachment_id])
        elif attachment_id in result.failed:
            entry.update(file_status="failed", file_error=result.failed[attachment_id])
        else:
            entry["file_status"] = "missing"
        rows.append(entry)
    return pd.DataFrame(rows).set_index("attachment_id")
