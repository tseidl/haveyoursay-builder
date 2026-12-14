"""Tests for the HTTP client. All requests are mocked; nothing reaches the portal."""

import csv

import pytest
import requests
import responses

from haveyoursay_builder.api import (
    API_BASE,
    RETRY_PAUSES,
    USER_AGENT,
    BudgetSpent,
    PortalClient,
    PortalError,
    Refused,
)

URL = API_BASE + "/brpapi/searchInitiatives"


class FakeTime:
    """A clock that only moves when the client sleeps, so tests run instantly."""

    def __init__(self):
        self.now = 1000.0
        self.sleeps = []

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


# Build a client whose clock and sleep are fake.
def make_client(fake, **kwargs):
    return PortalClient(sleep=fake.sleep, clock=fake.clock, **kwargs)


# A successful request returns the parsed JSON, is counted and names the package.
@responses.activate
def test_get_json_returns_answer_and_counts():
    responses.get(URL, json={"ok": True})
    client = make_client(FakeTime())
    assert client.get_json("/brpapi/searchInitiatives", {"page": 0}) == {"ok": True}
    assert client.requests == 1
    assert responses.calls[0].request.headers["User-Agent"] == USER_AGENT
    assert "page=0" in responses.calls[0].request.url


# Consecutive requests are at least `delay` seconds apart.
@responses.activate
def test_requests_are_spaced_by_delay():
    responses.get(URL, json={})
    fake = FakeTime()
    client = make_client(fake, delay=2.0)
    client.get_json("/brpapi/searchInitiatives")
    client.get_json("/brpapi/searchInitiatives")
    assert len(fake.sleeps) == 1
    assert 2.0 <= fake.sleeps[0] <= 2.0 + 2.0 / 3


# A delay below one second is refused: the portal is a public service.
def test_delay_below_one_second_is_refused():
    with pytest.raises(ValueError):
        PortalClient(delay=0.5)


# Once the budget is spent, no further request is sent.
@responses.activate
def test_budget_stops_requests():
    responses.get(URL, json={})
    client = make_client(FakeTime(), max_requests=2)
    client.get_json("/brpapi/searchInitiatives")
    client.get_json("/brpapi/searchInitiatives")
    with pytest.raises(BudgetSpent):
        client.get_json("/brpapi/searchInitiatives")
    assert len(responses.calls) == 2


# HTTP 403, 429 and an empty 400 are how the portal refuses; the client stops at once.
@pytest.mark.parametrize("status, body", [(403, b"forbidden"), (429, b""), (400, b"  ")])
@responses.activate
def test_refusals_stop_without_retry(status, body):
    responses.get(URL, body=body, status=status)
    client = make_client(FakeTime())
    with pytest.raises(Refused):
        client.get_json("/brpapi/searchInitiatives")
    assert len(responses.calls) == 1


# A 400 with a message is a bad request, not a refusal, and is not retried.
@responses.activate
def test_bad_request_with_message_is_portal_error():
    responses.get(URL, body=b'{"message": "Invalid request"}', status=400)
    client = make_client(FakeTime())
    with pytest.raises(PortalError) as error:
        client.get_json("/brpapi/searchInitiatives")
    assert error.value.status_code == 400
    assert len(responses.calls) == 1


# A server error is retried after a pause, and the retry counts against the budget.
@responses.activate
def test_server_error_is_retried():
    responses.get(URL, status=503)
    responses.get(URL, json={"ok": True})
    fake = FakeTime()
    client = make_client(fake)
    assert client.get_json("/brpapi/searchInitiatives") == {"ok": True}
    assert client.requests == 2
    assert RETRY_PAUSES[0] in fake.sleeps


# A request that never gets an answer fails after all retries.
@responses.activate
def test_network_errors_fail_after_retries():
    responses.get(URL, body=requests.ConnectionError("down"))
    client = make_client(FakeTime())
    with pytest.raises(PortalError):
        client.get_json("/brpapi/searchInitiatives")
    assert len(responses.calls) == len(RETRY_PAUSES) + 1


# The session log gets a header once and one row per session.
def test_log_session_appends_rows(tmp_path):
    log_path = tmp_path / "log" / "sessions.csv"
    client = make_client(FakeTime())
    client.log_session(log_path, "finished")
    client.log_session(log_path, "budget spent")
    rows = list(csv.reader(log_path.open()))
    assert rows[0] == ["started", "ended", "requests", "outcome"]
    assert [row[3] for row in rows[1:]] == ["finished", "budget spent"]


# A session that spends its budget is followed by a pause and another session.
def test_run_in_sessions_continues_after_budget(tmp_path):
    from haveyoursay_builder.api import SESSION_PAUSE_MINUTES, run_in_sessions

    calls, pauses = [], []

    def work(client):
        calls.append(client.max_requests)
        if len(calls) < 3:
            raise BudgetSpent("spent")

    outcome = run_in_sessions(work, tmp_path / "log.csv", "test", requests_per_session=7, sleep=pauses.append)
    assert outcome == "finished"
    assert calls == [7, 7, 7]
    assert pauses == [SESSION_PAUSE_MINUTES * 60] * 2
    assert len((tmp_path / "log.csv").read_text().splitlines()) == 4  # header and three sessions


# Repeated refusals end the run instead of hammering the portal.
def test_run_in_sessions_stops_after_refusals(tmp_path):
    from haveyoursay_builder.api import MAX_REFUSALS, run_in_sessions

    pauses = []

    def work(client):
        raise Refused("HTTP 429")

    outcome = run_in_sessions(work, tmp_path / "log.csv", "test", sleep=pauses.append)
    assert outcome == "refused"
    assert len(pauses) == MAX_REFUSALS


# A 200 answer that is not JSON is asked for again, then reported as a PortalError.
@responses.activate
def test_non_json_answer_is_retried_then_reported():
    responses.get(URL, body=b"<html>maintenance</html>", status=200)
    responses.get(URL, json={"ok": True})
    client = make_client(FakeTime())
    assert client.get_json("/brpapi/searchInitiatives") == {"ok": True}
    responses.reset()
    responses.get(URL, body=b"", status=200)
    with pytest.raises(PortalError, match="no JSON"):
        client.get_json("/brpapi/searchInitiatives")
