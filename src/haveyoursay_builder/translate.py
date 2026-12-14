"""English translations of attachment texts, with a local model behind an OpenAI-style server.

Made for Tencent's HY-MT3 (30B-A3B, Q8) run with llama-server, which this week's tests found as
faithful as Mistral Large 3 at no cost; any server with /v1/chat/completions works. Comments need
no model: the portal supplies English versions of them (`text_english_portal`).

Each distinct text not detected as English (by `text_sha256` in attachment_texts; texts too short
for a language are included) is cut into chunks of at most 3,500 characters at paragraph breaks,
remembering how they were joined, and translated with the model card's prompt and sampling. Each
chunk is checked: Chinese, Japanese or Korean script that the source lacks; a translation not
detected as English; far too short or long; numbers or table rows of the source missing; cut off.
A cut-off chunk is split in two and tried again; a flagged chunk is sampled once more, then tried
without sampling, and the answer with fewest flags is kept and its flags recorded. Shortest texts
go first. Finished chunks are kept as they come (a stopped run resumes inside long documents);
a record per text is written when all its chunks are done. The table `attachment_translations`
(one row per attachment whose current text was translated) is merged into the table as it was,
never shrunk; join it to attachment_texts on attachment_id and text_sha256, so that a translation
of an earlier text of the same attachment is not taken for the current one.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pandas as pd
import requests
from tqdm import tqdm

from haveyoursay_builder.store import union_by_key, write_tables
from haveyoursay_builder.texts import language_detector, letters

CHUNK_CHARS = 3_500
# The model card's prompt (no system prompt) and sampling, with the other samplers set as in the
# Ollama setup that was quality-tested on 24-25 November, so that no server default decides.
PROMPT = ("Translate the following text into English, only output the translated result "
          "without any additional explanation:\n\n")
SAMPLING = {"temperature": 0.7, "top_p": 1.0, "top_k": 40, "min_p": 0.0, "repeat_penalty": 1.1}
ATTEMPTS = (SAMPLING, SAMPLING, {**SAMPLING, "temperature": 0.0})  # first try, resample, no sampling
TOKENS_PER_CHAR = 0.6  # output allowance; translations used about 0.18 tokens per source character
MIN_TOKENS = 256
CHECK_MIN_LETTERS = 200  # language, length and number checks only for chunks with this many letters
LENGTH_RANGE = (0.5, 2.0)  # letters of the translation per letter of the source
NUMBERS_KEPT = 0.8  # share of the source's numbers the translation must keep
MIN_CONTEXT = 6_000  # tokens per server slot below which a warning is given
CJK = re.compile(r"[぀-ヿ一-鿿가-힯]")
IMAGE_PLACEHOLDER = re.compile(r"^\s*<!-- image -->\s*$", re.MULTILINE)
SENTENCE_END = re.compile(r"[.!?;:](?=\s)")
NUMBER = re.compile(r"\d{1,3}(?:[.,\u00a0\u202f ]\d{3}(?!\d))+|\d+")  # "1 200" (French, Swedish, ...) is one number
PROSE_LOWERCASE = 0.4  # share of lowercase words above which a chunk counts as prose
SERVER_PAUSES = (10, 60, 300)  # seconds to wait before trying a failing server again
COLUMNS = ["attachment_id", "text_sha256", "text_english", "source_language", "status", "chunks",
           "chunks_flagged", "flags", "model", "translated_at"]
_detector = None


class ServerError(RuntimeError):
    """The translation server did not answer, even after waiting."""


class ChunkRejected(RuntimeError):
    """The server refused one request (HTTP 4xx), e.g. a chunk too long for a slot's context."""


@dataclass
class TranslateResult:
    """What a run of translation did."""

    texts: int = 0
    chunks: int = 0
    flagged: int = 0
    stopped: str | None = None


# --- Chunks and checks --------------------------------------------------------------------


# Cut a line longer than size at sentence ends (else at a space, else anywhere).
def cut_line(line: str, size: int) -> list[str]:
    pieces = []
    while len(line) > size:
        ends = [m.end() for m in SENTENCE_END.finditer(line, 0, size)]
        cut = ends[-1] if ends else (line.rfind(" ", 0, size) if " " in line[:size] else size)
        cut = cut if cut > 0 else size
        pieces.append(line[:cut].strip())
        line = line[cut:].lstrip()
    return pieces + ([line] if line else [])


# Split a text into chunks of at most `size` characters, each with the separator that followed it:
# at blank lines ("\n\n"), else at line ends ("\n", which keeps tables whole), else inside a line (" ").
def chunks(text: str, size: int = CHUNK_CHARS) -> list[tuple[str, str]]:
    units: list[tuple[str, str]] = []  # (piece, separator after it)
    for paragraph in re.split(r"\n\s*\n", IMAGE_PLACEHOLDER.sub("", text)):
        if not paragraph.strip():
            continue
        if len(paragraph) <= size:
            units.append((paragraph.strip("\n"), "\n\n"))
            continue
        lines = paragraph.split("\n")
        for i, line in enumerate(lines):
            last_line = i == len(lines) - 1
            pieces = cut_line(line, size) if len(line) > size else [line]
            for j, piece in enumerate(pieces):
                units.append((piece, " " if j < len(pieces) - 1 else ("\n\n" if last_line else "\n")))
    result: list[tuple[str, str]] = []
    current, separator = "", ""
    for piece, after in units:
        if current and len(current) + len(separator) + len(piece) > size:
            result.append((current, separator))
            current = ""
        current = f"{current}{separator}{piece}" if current else piece
        separator = after
    if current:
        result.append((current, separator))
    return result


# Numbers of three digits or more (years, amounts, article numbers), with thousands separators joined
# ("1.200" and "1 200" become "1,200"; 12 December: 75% of numbers flags came from spaced numbers); shorter ones are left out, as dates and lists are rightly rewritten
# ("26.2.2016" becomes "26 February 2016").
def numbers(text: str) -> set[str]:
    found = (re.sub(r"\D", "", match) for match in NUMBER.findall(text or ""))
    return {digits.lstrip("0") or "0" for digits in found if len(digits.lstrip("0")) >= 3}


# Whether a text reads like prose (many lowercase words), not a list of names, addresses or a table.
def is_prose(text: str) -> bool:
    words = re.findall(r"[^\W\d_]{2,}", text or "")
    return len(words) >= 20 and sum(word[0].islower() for word in words) / len(words) >= PROSE_LOWERCASE


# Lines of a Markdown table.
def table_rows(text: str) -> int:
    return sum(1 for line in (text or "").splitlines() if line.lstrip().startswith("|"))


# Whether a translation is detected as English (None counts as English: too short or unsure).
def is_english(text: str) -> bool:
    global _detector
    if _detector is None:
        _detector = language_detector() or False
    if not _detector or letters(text) < CHECK_MIN_LETTERS:
        return True
    found = _detector.detect_language_of(text[:3000])
    return found is None or found.iso_code_639_1.name == "EN"


# What looks wrong with a chunk's translation: wrong_script, not_english, length, numbers, table, cut_off.
def check(source: str, translation: str, finish_reason: str | None = None) -> list[str]:
    flags = []
    if CJK.search(translation or "") and not CJK.search(source):
        flags.append("wrong_script")
    if letters(source) >= CHECK_MIN_LETTERS:
        if is_prose(source) and not is_english(translation):  # names and tables rightly stay as they are
            flags.append("not_english")
        ratio = letters(translation) / letters(source)
        if not LENGTH_RANGE[0] <= ratio <= LENGTH_RANGE[1]:
            flags.append("length")
        expected = numbers(source)
        if len(expected) >= 2 and len(expected & numbers(translation)) / len(expected) < NUMBERS_KEPT:
            flags.append("numbers")
    if table_rows(source) >= 3 and table_rows(translation) != table_rows(source):
        flags.append("table")
    if finish_reason == "length":
        flags.append("cut_off")
    return flags


# --- The server ---------------------------------------------------------------------------


class Server:
    """An OpenAI-style chat server (llama-server, Ollama, vLLM, ...)."""

    def __init__(self, url: str, session: requests.Session | None = None, sleep=time.sleep):
        self.url = url.rstrip("/")
        self.session = session or requests.Session()
        self.sleep = sleep
        self.model = "unknown"
        self.context: int | None = None  # tokens per slot, if the server says

    # Check that the server answers; read the model's name and (llama-server) the context per slot.
    def connect(self) -> str:
        try:
            answer = self.session.get(f"{self.url}/v1/models", timeout=30)
            answer.raise_for_status()
            self.model = answer.json()["data"][0]["id"]
        except (requests.RequestException, KeyError, IndexError, ValueError) as error:
            raise ServerError(f"no translation server at {self.url} ({error})") from error
        try:
            props = self.session.get(f"{self.url}/props", timeout=30).json()
            self.context = int(props["default_generation_settings"]["n_ctx"])
        except (requests.RequestException, KeyError, TypeError, ValueError):
            self.context = None
        return self.model

    # Translate one chunk; returns the translation and why the model stopped. Waits and retries if the server fails.
    def translate(self, source: str, sampling: dict[str, float]) -> tuple[str, str | None]:
        body = {"messages": [{"role": "user", "content": PROMPT + source}],
                "max_tokens": max(MIN_TOKENS, int(len(source) * TOKENS_PER_CHAR)), **sampling}
        for pause in (*SERVER_PAUSES, None):
            try:
                answer = self.session.post(f"{self.url}/v1/chat/completions", json=body, timeout=900)
                if 400 <= answer.status_code < 500:  # this request, not the server: no waiting, no retry
                    raise ChunkRejected(f"HTTP {answer.status_code}: {answer.text[:200]}")
                answer.raise_for_status()
                choice = answer.json()["choices"][0]
                return choice["message"]["content"].strip(), choice.get("finish_reason")
            except (requests.RequestException, KeyError, IndexError, ValueError) as error:
                if pause is None:
                    raise ServerError(f"translation server failed: {error}") from error
                self.sleep(pause)
        raise AssertionError("unreachable")


# Translate a chunk and check it; a cut-off or refused chunk is split in two, a flagged one tried again.
# A chunk refused even when split is kept untranslated and flagged "rejected".
def translate_chunk(server: Server, source: str, split: bool = True) -> dict[str, Any]:
    if letters(source) == 0:  # numbers, rules, table borders: nothing to translate
        return {"translation": source, "flags": [], "attempts": 0}
    best = None
    for attempt, sampling in enumerate(ATTEMPTS, start=1):
        try:
            translation, finish = server.translate(source, sampling)
            flags = check(source, translation, finish)
        except ChunkRejected:
            translation, flags = source, ["rejected"]
        if ("cut_off" in flags or "rejected" in flags) and split and len(source) > 400:
            halves = chunks(source, size=len(source) // 2 + 1)
            parts = [translate_chunk(server, piece, split=False) for piece, _ in halves]
            joined = "".join(p["translation"] + (sep if i < len(parts) - 1 else "")
                             for i, (p, (_, sep)) in enumerate(zip(parts, halves)))
            return {"translation": joined, "flags": sorted({f for p in parts for f in p["flags"]}),
                    "attempts": attempt + sum(p["attempts"] for p in parts)}
        if best is None or len(flags) < len(best["flags"]):
            best = {"translation": translation, "flags": flags, "attempts": attempt}
        if not flags or flags == ["rejected"]:  # trying a refused chunk again does not help
            break
    best["attempts"] = attempt
    return best


# --- The cache ----------------------------------------------------------------------------


# Where a text's finished translation is kept.
def cache_path(dataset: Path, sha256: str) -> Path:
    return dataset / "cache" / "translations" / sha256[:2] / f"{sha256}.json.gz"


# Where a text's finished chunks are kept until all are done.
def partial_path(dataset: Path, sha256: str) -> Path:
    return cache_path(dataset, sha256).with_name(f"{sha256}.partial.jsonl")


# A short checksum of a chunk's source, so a kept chunk is only reused for the same source.
def source_hash(source: str) -> str:
    return hashlib.sha256(source.encode("utf-8")).hexdigest()[:16]


# A text's finished record, or None.
def read_record(dataset: Path, sha256: str) -> dict[str, Any] | None:
    path = cache_path(dataset, sha256)
    if not path.exists():
        return None
    with gzip.open(path, "rt", encoding="utf-8") as handle:
        return json.load(handle)


# Keep a text's finished record (via a temporary file).
def write_record(dataset: Path, sha256: str, record: dict[str, Any]) -> None:
    path = cache_path(dataset, sha256)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    with gzip.open(temporary, "wt", encoding="utf-8") as handle:
        json.dump(record, handle, ensure_ascii=False)
    os.replace(temporary, path)


# The chunks of a text finished before, chunk number -> result (only those whose source is unchanged).
def read_partial(dataset: Path, sha256: str, sources: list[str]) -> dict[int, dict[str, Any]]:
    path = partial_path(dataset, sha256)
    if not path.exists():
        return {}
    done = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:  # a line cut short when the process stopped
            continue
        n = entry.get("n")
        if isinstance(n, int) and n < len(sources) and entry.get("source") == source_hash(sources[n]):
            done[n] = entry
    return done


# Flags a new attempt can cure; the others (numbers, length, language, table) mostly stay, so a
# chunk with them is not sent again (11 December: 1,538 of 1,630 re-sent chunks were flagged again).
RETRYABLE = {"cut_off", "rejected", "wrong_script"}


# The chunks of a text translated before (a flagged text checked again) that are kept, with their
# flags under today's checks: all but those flagged in a way a retry can cure and not retried yet.
def kept_chunks(dataset: Path, sha256: str, parts: list[tuple[str, str]]) -> dict[int, dict[str, Any]]:
    record = read_record(dataset, sha256)
    if record is None:
        return {}
    kept = {}
    for entry in record.get("chunk_details", []):
        n = entry.get("n")
        if not (isinstance(n, int) and n < len(parts) and entry.get("source") == source_hash(parts[n][0])
                and "translation" in entry):
            continue
        flags = sorted(set(check(parts[n][0], entry["translation"]))
                       | (set(entry.get("flags", [])) & {"cut_off", "rejected"}))  # not visible afterwards
        if set(flags) & RETRYABLE and not entry.get("retried"):
            continue  # translated again
        kept[n] = {"n": n, "source": entry["source"], "translation": entry["translation"], "flags": flags,
                   "attempts": entry.get("attempts", 1), "retried": bool(entry.get("retried"))}
    return kept


# --- A run --------------------------------------------------------------------------------


# The texts to translate: distinct texts not detected as English, not translated yet (or, with
# retry_flagged, translated with flags), shortest first.
def texts_to_translate(dataset: Path, max_chars: int | None = None, retry_flagged: bool = False,
                       min_chars: int | None = None) -> pd.DataFrame:
    path = dataset / "attachment_texts.parquet"
    if not path.exists():
        return pd.DataFrame(columns=["text_sha256", "text", "text_language", "chars"])
    texts = pd.read_parquet(path, columns=["text_sha256", "text", "text_language", "status"])
    texts = texts[(texts["status"] == "ok") & (texts["text_language"] != "EN")].dropna(subset=["text_sha256"])
    texts = texts.drop_duplicates("text_sha256")
    keep = []
    for sha in texts["text_sha256"]:
        record = read_record(dataset, sha) if cache_path(dataset, sha).exists() else None
        keep.append(record is None or (retry_flagged and record.get("status") == "flagged"))
    texts = texts[keep]
    texts = texts.assign(chars=texts["text"].str.len()).sort_values("chars", kind="stable")
    if max_chars is not None:
        texts = texts[texts["chars"] <= max_chars]
    if min_chars is not None:
        texts = texts[texts["chars"] > min_chars]
    return texts.reset_index(drop=True)


# Translate the texts with `workers` chunks in flight at a time; keeps every finished chunk and text.
def translate_texts(dataset: Path, todo: pd.DataFrame, server: Server, workers: int = 8,
                    progress: bool = False) -> TranslateResult:
    result = TranslateResult()
    pieces = {row.text_sha256: chunks(row.text) for row in todo.itertuples()}
    retrying = {sha for sha in pieces if cache_path(dataset, sha).exists()}
    languages = {sha: (lang if isinstance(lang, str) else None) for sha, lang in zip(todo["text_sha256"], todo["text_language"])}
    done = {sha: read_partial(dataset, sha, [p for p, _ in parts]) | kept_chunks(dataset, sha, parts)
            for sha, parts in pieces.items()}
    jobs = iter([(sha, n, piece) for sha, parts in pieces.items() for n, (piece, _) in enumerate(parts)
                 if n not in done[sha]])
    lock = threading.Lock()
    bar = tqdm(total=sum(len(parts) for parts in pieces.values()), initial=sum(len(d) for d in done.values()),
               desc="Chunks", unit="chunk", disable=not progress)

    # Write a text's record from its finished chunks (called with the lock held).
    def complete(sha: str) -> None:
        parts = [done[sha][i] for i in range(len(pieces[sha]))]
        separators = [separator for _, separator in pieces[sha]]
        flagged = sum(bool(p["flags"]) for p in parts)
        english = "".join(p["translation"] + (separators[i] if i < len(parts) - 1 else "") for i, p in enumerate(parts))
        write_record(dataset, sha, {
            "text_sha256": sha, "source_language": languages[sha], "text_english": english,
            "status": "flagged" if flagged else "ok", "chunks": len(parts), "chunks_flagged": flagged,
            "flags": ",".join(sorted({f for p in parts for f in p["flags"]})) or None,
            "chunk_details": [{"n": i, "source": source_hash(pieces[sha][i][0]), "translation": p["translation"],
                               "flags": p["flags"], "attempts": p["attempts"], "retried": bool(p.get("retried")),
                               "separator": separators[i]}
                              for i, p in enumerate(parts)],
            "model": server.model, "sampling": SAMPLING, "prompt": PROMPT, "chunk_chars": CHUNK_CHARS,
            "translated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        })
        partial_path(dataset, sha).unlink(missing_ok=True)
        result.texts += 1

    # Keep a finished chunk; when it was a text's last, complete the text.
    def finish(sha: str, n: int, outcome: dict[str, Any]) -> None:
        if sha in retrying:  # a chunk of a finished text sent again: never a third time
            outcome = {**outcome, "retried": True}
        entry = {"n": n, "source": source_hash(pieces[sha][n][0]), **outcome}
        with lock:
            path = partial_path(dataset, sha)
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
            done[sha][n] = entry
            result.chunks += 1
            result.flagged += bool(outcome["flags"])
            bar.update(1)
            if len(done[sha]) == len(pieces[sha]):
                complete(sha)

    with lock:  # texts whose chunks were all done when the last run stopped
        for sha, parts in pieces.items():
            if parts and len(done[sha]) == len(parts):
                complete(sha)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        running = {}
        try:
            while True:
                while len(running) < workers * 2:
                    job = next(jobs, None)
                    if job is None:
                        break
                    running[pool.submit(translate_chunk, server, job[2])] = job
                if not running:
                    break
                finished, _ = wait(running, return_when=FIRST_COMPLETED)
                for future in finished:
                    sha, n, _ = running.pop(future)
                    finish(sha, n, future.result())
        except ServerError as error:
            result.stopped = str(error)
            for future in running:
                future.cancel()
    bar.close()
    return result


# New rows for attachment_translations: one per attachment whose current text has a finished translation.
def rows_from_cache(dataset: Path) -> pd.DataFrame:
    texts = pd.read_parquet(dataset / "attachment_texts.parquet", columns=["attachment_id", "text_sha256"])
    texts = texts.dropna(subset=["text_sha256"])
    records = {sha: read_record(dataset, sha) for sha in texts["text_sha256"].unique()
               if cache_path(dataset, sha).exists()}
    rows = [{column: records[row.text_sha256].get(column) for column in COLUMNS} | {"attachment_id": int(row.attachment_id)}
            for row in texts.itertuples() if row.text_sha256 in records]
    return pd.DataFrame(rows, columns=COLUMNS)


# Merge the cache's rows into attachment_translations as it was (rows added or replaced, never dropped).
def write_translations_table(dataset: Path) -> pd.DataFrame:
    path = dataset / "attachment_translations.parquet"
    old = pd.read_parquet(path) if path.exists() else pd.DataFrame(columns=COLUMNS)
    table = union_by_key(old, rows_from_cache(dataset), ["attachment_id"])
    table["attachment_id"] = table["attachment_id"].astype("int64")
    for column in ("chunks", "chunks_flagged"):
        table[column] = pd.to_numeric(table[column]).astype("Int64")
    table = table.sort_values("attachment_id").reset_index(drop=True)
    write_tables(dataset, {"attachment_translations": table}, row_group_size=5_000)
    return table
