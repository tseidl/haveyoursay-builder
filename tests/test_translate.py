"""Tests for translation: chunks, checks, retries, resuming, and the table. The server is a stand-in."""

import json

import pandas as pd
import pytest
import requests
import responses

from haveyoursay_builder.cli import main
from haveyoursay_builder.translate import (
    Server,
    source_hash,
    ServerError,
    check,
    chunks,
    partial_path,
    read_record,
    texts_to_translate,
    translate_chunk,
    translate_texts,
    write_translations_table,
)

URL = "http://translate.test"
GERMAN = ("Die Kommission sollte die Kosten für kleine Unternehmen im Jahr 2024 sorgfältig prüfen, bevor sie "
          "den Rechtsakt nach Artikel 114 annimmt, der die Kosten um 15 Prozent senkt. ") * 3
ENGLISH = "The Commission should carefully examine the costs for small firms before adopting the act. "


# An English stand-in translation of about the source's length, keeping its numbers.
def english_for(source):
    import re

    found = ", ".join(sorted(set(re.findall(r"\d+", source))))
    return f"EN {source[:12]}: " + ENGLISH * max(1, len(source) // len(ENGLISH)) + found


# A stand-in server that answers "EN:" plus the source; `bad` sources get a Chinese answer first.
def fake_server(rsps, bad=(), fail=False):
    rsps.add(responses.GET, f"{URL}/v1/models", json={"data": [{"id": "hy-mt3-test"}]})
    asked = []

    def answer(request):
        body = json.loads(request.body)
        source = body["messages"][0]["content"].split("\n\n", 1)[1]
        asked.append((source, body["temperature"]))
        if fail:
            return 503, {}, "busy"
        text = "翻译" if any(b in source for b in bad) and body["temperature"] > 0 else english_for(source)
        return 200, {}, json.dumps({"choices": [{"message": {"content": text}, "finish_reason": "stop"}]})

    rsps.add_callback(responses.POST, f"{URL}/v1/chat/completions", callback=answer)
    return asked


# Chunks break at paragraphs, stay under the size, drop image placeholders, and remember their joins.
def test_chunks():
    text = "para one\n\n<!-- image -->\n\npara two\n\n" + "x" * 25
    assert chunks(text, size=20) == [("para one\n\npara two", "\n\n"), ("x" * 20, " "), ("x" * 5, "\n\n")]
    assert all(len(c) <= 3500 for c, _ in chunks(GERMAN * 30))
    table = "\n".join(f"| row {i} | {'cell ' * 8}|" for i in range(30))
    parts = chunks(table, size=500)
    assert all(sep == "\n" for _, sep in parts[:-1])  # a long table is cut between rows
    assert "\n".join(p for p, _ in parts) == table
    sentences = "First sentence here. Second sentence follows. " * 3
    assert chunks(sentences, size=60)[0][0] == "First sentence here. Second sentence follows."


# The checks: wrong script, length, lost numbers, cut off.
def test_checks():
    good = english_for(GERMAN)
    assert check(GERMAN, good) == []
    assert check(GERMAN, "翻译 " + good) == ["wrong_script"]
    assert check(GERMAN, GERMAN) == ["not_english"]  # an untranslated echo
    assert check(GERMAN, "Short.") == ["length", "numbers"]
    assert check(GERMAN, good.replace("2024", "").replace("114", "")) == ["numbers"]
    assert check(GERMAN, good, finish_reason="length") == ["cut_off"]
    assert check("Kurz.", "翻") == ["wrong_script"]
    assert check(GERMAN + " Bis zum 08. September.", good + " By 8 September.") == []
    table = "\n".join(f"| {i} | Zeile |" for i in range(5))
    assert check(table, "| 0 | row |") == ["table"]


# A flagged chunk is tried once more without sampling, and the better answer is kept.
@responses.activate
def test_flagged_chunk_is_retried():
    asked = fake_server(responses, bad=["Kommission"])
    server = Server(URL)
    outcome = translate_chunk(server, GERMAN)
    assert [t for _, t in asked] == [0.7, 0.7, 0.0]  # resampled once, then without sampling
    assert outcome["flags"] == [] and outcome["attempts"] == 3


# A cut-off answer is not kept: the chunk is split in two and each half translated.
@responses.activate
def test_cut_off_chunk_is_split():
    responses.add(responses.GET, f"{URL}/v1/models", json={"data": [{"id": "m"}]})
    calls = []

    def answer(request):
        source = json.loads(request.body)["messages"][0]["content"].split("\n\n", 1)[1]
        calls.append(len(source))
        finish = "length" if len(source) > 400 else "stop"
        return 200, {}, json.dumps({"choices": [{"message": {"content": english_for(source)}, "finish_reason": finish}]})

    responses.add_callback(responses.POST, f"{URL}/v1/chat/completions", callback=answer)
    text = "\n\n".join([GERMAN[:300]] * 2)
    outcome = translate_chunk(Server(URL), text)
    assert calls[0] == len(text) and all(c <= 400 for c in calls[1:])
    assert "cut_off" not in outcome["flags"]


# Chunks without letters are kept as they are, without asking the server.
def test_chunk_without_letters_is_not_sent():
    assert translate_chunk(None, "| 1 | 2 |\n|---|---|") == {"translation": "| 1 | 2 |\n|---|---|", "flags": [], "attempts": 0}


# A failing server is waited for and tried again, then the run stops with ServerError.
@responses.activate
def test_server_failure():
    asked = fake_server(responses, fail=True)
    waits = []
    server = Server(URL, sleep=waits.append)
    with pytest.raises(ServerError):
        server.translate("Hallo", {"temperature": 0.7})
    assert waits == [10, 60, 300] and len(asked) == 4


# A dataset folder with texts: two in German (one shared by two attachments), one in English, one empty.
@pytest.fixture
def dataset(tmp_path):
    folder = tmp_path / "ds"
    folder.mkdir()
    pd.DataFrame({
        "attachment_id": [1, 2, 3, 4, 5],
        "text": [GERMAN, GERMAN, "In English only.", "Ein kurzer Text " * 20, None],
        "text_sha256": ["g" * 64, "g" * 64, "e" * 64, "k" * 64, None],
        "text_language": ["DE", "DE", "EN", "DE", None],
        "status": ["ok", "ok", "ok", "ok", "empty"],
    }).to_parquet(folder / "attachment_texts.parquet", index=False)
    (folder / "dataset.json").write_text("{}", encoding="utf-8")
    return folder


# Texts not in English are translated once each, shortest first; the table has a row per attachment.
@responses.activate
def test_run_and_table(dataset):
    fake_server(responses)
    todo = texts_to_translate(dataset)
    assert list(todo["text_sha256"]) == ["k" * 64, "g" * 64]
    server = Server(URL)
    server.connect()
    result = translate_texts(dataset, todo, server, workers=2)
    assert (result.texts, result.flagged) == (2, 0)
    record = read_record(dataset, "g" * 64)
    assert record["text_english"].startswith("EN Die Kommissi") and record["sampling"]["temperature"] == 0.7
    assert texts_to_translate(dataset).empty
    table = write_translations_table(dataset)
    assert sorted(table["attachment_id"]) == [1, 2, 4]
    assert set(table["model"]) == {"hy-mt3-test"}


# A stopped run resumes inside a text: chunks finished before are not sent again.
@responses.activate
def test_resume_inside_a_text(dataset):
    asked = fake_server(responses)
    long = "\n\n".join(f"Absatz {i}. " + GERMAN for i in range(12))  # several chunks
    texts = pd.read_parquet(dataset / "attachment_texts.parquet")
    texts.loc[0:1, "text"] = long
    texts.to_parquet(dataset / "attachment_texts.parquet", index=False)
    path = partial_path(dataset, "g" * 64)
    path.parent.mkdir(parents=True)
    first = chunks(long)[0][0]
    stale = {"n": 1, "source": "0" * 16, "translation": "stale", "flags": [], "attempts": 1}  # another chunking
    path.write_text(json.dumps({"n": 0, "source": source_hash(first), "translation": "EN: earlier", "flags": [],
                                "attempts": 1}) + "\n" + json.dumps(stale) + "\n{broken", encoding="utf-8")
    server = Server(URL)
    translate_texts(dataset, texts_to_translate(dataset), server, workers=3)
    assert not any(source.startswith("Absatz 0.") for source, _ in asked)
    record = read_record(dataset, "g" * 64)
    assert record["text_english"].startswith("EN: earlier") and record["chunks"] > 1
    assert "stale" not in record["text_english"]
    assert not path.exists()


# If the server goes away, the run stops cleanly and keeps what it has.
@responses.activate
def test_run_stops_when_server_fails(dataset, monkeypatch):
    fake_server(responses, fail=True)
    monkeypatch.setattr("haveyoursay_builder.translate.SERVER_PAUSES", ())
    result = translate_texts(dataset, texts_to_translate(dataset), Server(URL), workers=1)
    assert result.stopped and result.texts == 0


# The command needs a server, translates, writes the table and records the model.
@responses.activate
def test_command_translate(dataset, capsys):
    assert main(["translate", str(dataset), "--server", "http://nothing.test"]) == 2
    assert "no translation server" in capsys.readouterr().err
    fake_server(responses)
    assert main(["translate", str(dataset), "--server", URL]) == 0
    assert "attachment_translations: 3 rows" in capsys.readouterr().out
    assert json.loads((dataset / "dataset.json").read_text())["translations"]["model"] == "hy-mt3-test"


# Numbers: thousands separators are joined; short numbers (dates, lists) are not compared.
def test_numbers_are_compared_sensibly():
    source = GERMAN + " Das sichert 1200 Familien, also 2/5 der Bevölkerung, seit dem 26.2.2016."
    assert check(source, english_for(GERMAN) + " It secures 1,200 families, two fifths, since 26 February 2016.") == []
    assert "numbers" in check(source, english_for(GERMAN).replace("2024", "").replace("114", ""))
    french = GERMAN + " Soit 1 200 000 tonnes et 12 500 emplois."
    assert check(french, english_for(GERMAN) + " That is 1,200,000 tonnes and 12,500 jobs.") == []


# A list of names and addresses rightly stays as it is: no not_english flag.
def test_name_lists_are_not_flagged():
    names = "\n\n".join(f"Stahlwerk Bous GmbH {i}) 66359 Bous Hagener Feinstahl GmbH 58089 Hagen" for i in range(12))
    assert check(names, names) == []


# --retry-flagged: chunks that pass today's checks are kept; only the others are sent again.
@responses.activate
def test_retry_flagged(dataset):
    asked = fake_server(responses)
    long = "\n\n".join(f"Absatz {i}. " + GERMAN for i in range(12))
    texts = pd.read_parquet(dataset / "attachment_texts.parquet")
    texts.loc[0:1, "text"] = long
    texts.to_parquet(dataset / "attachment_texts.parquet", index=False)
    server = Server(URL)
    translate_texts(dataset, texts_to_translate(dataset), server, workers=2)
    record = read_record(dataset, "g" * 64)
    record["chunk_details"][1]["flags"] = ["cut_off"]  # a retry can cure this
    record["chunk_details"][0]["translation"] = "Zu kurz."  # fails today's checks, but a retry rarely helps
    record["status"], record["chunks_flagged"] = "flagged", 2
    from haveyoursay_builder.translate import write_record

    write_record(dataset, "g" * 64, record)
    assert texts_to_translate(dataset).empty
    todo = texts_to_translate(dataset, retry_flagged=True)
    assert list(todo["text_sha256"]) == ["g" * 64]
    asked.clear()
    translate_texts(dataset, todo, server, workers=2)
    assert len(asked) == 1 and asked[0][0] == chunks(long)[1][0]
    again = read_record(dataset, "g" * 64)
    assert again["status"] == "flagged" and again["chunks_flagged"] == 1  # the length flag stays
    assert again["chunk_details"][1]["retried"] and again["chunk_details"][1]["flags"] == []
    asked.clear()  # a second check sends nothing: one chunk is fine now, the other has a flag a retry rarely cures
    translate_texts(dataset, texts_to_translate(dataset, retry_flagged=True), server, workers=2)
    assert asked == []


# --max-chars and --min-chars split the texts by length without overlap.
def test_split_by_length(dataset):
    short = texts_to_translate(dataset, max_chars=400)
    long = texts_to_translate(dataset, min_chars=400)
    assert set(short["text_sha256"]).isdisjoint(long["text_sha256"])
    assert len(short) + len(long) == len(texts_to_translate(dataset))


# A chunk the server refuses (e.g. too long for a slot) is split, not taken for a server failure.
@responses.activate
def test_refused_chunk_is_split_and_run_goes_on():
    responses.add(responses.GET, f"{URL}/v1/models", json={"data": [{"id": "m"}]})
    calls = []

    def answer(request):
        source = json.loads(request.body)["messages"][0]["content"].split("\n\n", 1)[1]
        calls.append(len(source))
        if len(source) > 400:
            return 400, {}, json.dumps({"error": {"message": "the request exceeds the available context size"}})
        return 200, {}, json.dumps({"choices": [{"message": {"content": english_for(source)}, "finish_reason": "stop"}]})

    responses.add_callback(responses.POST, f"{URL}/v1/chat/completions", callback=answer)
    waits = []
    text = "\n\n".join([GERMAN[:300]] * 2)
    outcome = translate_chunk(Server(URL, sleep=waits.append), text)
    assert waits == [] and calls[0] == len(text) and all(c <= 400 for c in calls[1:])
    assert "rejected" not in outcome["flags"]


# A chunk refused even in halves is kept untranslated and flagged, without stopping anything.
@responses.activate
def test_chunk_refused_entirely_is_flagged():
    responses.add(responses.GET, f"{URL}/v1/models", json={"data": [{"id": "m"}]})
    responses.add(responses.POST, f"{URL}/v1/chat/completions", status=400, json={"error": "too long"})
    outcome = translate_chunk(Server(URL, sleep=lambda s: None), GERMAN)
    assert outcome["flags"] == ["rejected"] and outcome["translation"] == GERMAN
