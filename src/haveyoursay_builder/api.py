"""HTTP client for the Have your say portal: one request at a time, pauses, a budget, a log."""

from __future__ import annotations

import csv
import random
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import requests

from haveyoursay_builder import __version__

API_BASE = "https://ec.europa.eu/info/law/better-regulation"
USER_AGENT = f"haveyoursay-builder/{__version__} (+https://github.com/tseidl/haveyoursay-builder)"
PAGE_SIZE = 100
TIMEOUT_SECONDS = 75
# Pauses before the second and third attempt of a request that failed.
RETRY_PAUSES = (10, 60)


class BudgetSpent(RuntimeError):
    """The request budget of this session is used up."""


class Refused(RuntimeError):
    """The portal refuses requests in the way it does when a limit is hit."""


class PortalError(RuntimeError):
    """A request failed after all retries, without being a refusal."""

    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


# True if an HTTP answer looks like the portal's request limit rather than a bad request.
def is_refusal(status_code: int, body: bytes) -> bool:
    return status_code in (403, 429) or (status_code == 400 and not body.strip())


class PortalClient:
    """Sends requests to the portal one at a time, counts them and pauses between them."""

    def __init__(
        self,
        max_requests: int = 200,
        delay: float = 1.0,
        session: requests.Session | None = None,
        sleep: Callable[[float], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        if delay < 1.0:
            raise ValueError("delay must be at least one second: the portal is a public service")
        self.max_requests = max_requests
        self.delay = delay
        self.requests = 0
        self.started = datetime.now()
        self._session = session or requests.Session()
        self._session.headers.update({"User-Agent": USER_AGENT})
        self._sleep = sleep or time.sleep
        self._clock = clock
        self._last_request: float | None = None

    # Wait until at least `delay` seconds (plus a little jitter) have passed since the last request.
    def _pause(self) -> None:
        if self._last_request is None:
            return
        wanted = self.delay + random.uniform(0, self.delay / 3)
        waited = self._clock() - self._last_request
        if waited < wanted:
            self._sleep(wanted - waited)

    # Send one GET request within the budget, retrying network errors and server errors.
    def _get(self, path: str, params: dict[str, Any] | None, accept: str) -> requests.Response:
        url = API_BASE + path
        for attempt in range(len(RETRY_PAUSES) + 1):
            if self.requests >= self.max_requests:
                raise BudgetSpent(f"request budget of {self.max_requests} spent")
            self._pause()
            self.requests += 1
            self._last_request = self._clock()
            try:
                response = self._session.get(
                    url, params=params, headers={"Accept": accept}, timeout=TIMEOUT_SECONDS
                )
            except requests.RequestException as error:
                problem, status_code = f"no answer from {url}: {error}", None
            else:
                if response.ok:
                    return response
                if is_refusal(response.status_code, response.content):
                    raise Refused(f"HTTP {response.status_code} on {path}")
                problem = f"HTTP {response.status_code} on {path}: {response.content[:160]!r}"
                status_code = response.status_code
                # A bad request is not cured by asking again.
                if 400 <= response.status_code < 500:
                    raise PortalError(problem, status_code)
            if attempt < len(RETRY_PAUSES):
                self._sleep(RETRY_PAUSES[attempt])
        raise PortalError(problem, status_code)

    # Return the JSON answer to one request to the portal's API.
    #
    # The portal sometimes answers 200 with a body that is not JSON (seen on 24 November
    # during the first full index). Such an answer is asked for once more after a pause, then
    # reported as a PortalError, so that the caller can record it and go on.
    def get_json(self, path: str, params: dict[str, Any] | None = None) -> Any:
        for attempt in range(2):
            response = self._get(path, params, accept="application/json")
            try:
                return response.json()
            except ValueError:
                if attempt == 0:
                    self._sleep(RETRY_PAUSES[0])
        raise PortalError(f"no JSON from {path}: {response.content[:120]!r}", response.status_code)

    # Return the raw answer to one request for a file (content and headers).
    def get_file(self, path: str) -> requests.Response:
        return self._get(path, None, accept="*/*")

    # Append this session to a CSV log: when it ran, how many requests, how it ended.
    def log_session(self, log_path: Path, outcome: str) -> None:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        is_new = not log_path.exists()
        with log_path.open("a", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle)
            if is_new:
                writer.writerow(["started", "ended", "requests", "outcome"])
            writer.writerow(
                [
                    self.started.isoformat(timespec="seconds"),
                    datetime.now().isoformat(timespec="seconds"),
                    self.requests,
                    outcome,
                ]
            )


# Pause between two sessions, and how many refusals in a row end a run.
SESSION_PAUSE_MINUTES = 5
MAX_REFUSALS = 2


# Run `work` in sessions of at most `requests_per_session` requests, pausing between them.
#
# `work` gets a fresh client per session and must save its own progress, so that calling it
# again continues where it stopped. It returns normally when nothing is left. A session that
# spends its budget is followed by a pause; a refusal by a pause four times as long; after
# MAX_REFUSALS refusals in a row the run stops. Returns "finished" or "refused".
def run_in_sessions(
    work: Callable[[PortalClient], None],
    log_path: Path,
    label: str,
    requests_per_session: int = 500,
    delay: float = 1.0,
    pause_minutes: float = SESSION_PAUSE_MINUTES,
    sleep: Callable[[float], None] | None = None,
    make_client: Callable[..., PortalClient] = PortalClient,
) -> str:
    sleep = sleep or time.sleep
    refusals = 0
    while True:
        client = make_client(max_requests=requests_per_session, delay=delay)
        try:
            work(client)
        except BudgetSpent:
            client.log_session(log_path, f"{label}: budget spent")
            refusals = 0
            sleep(pause_minutes * 60)
            continue
        except Refused as error:
            client.log_session(log_path, f"{label}: refused ({error})")
            refusals += 1
            if refusals > MAX_REFUSALS:
                return "refused"
            sleep(4 * pause_minutes * 60)
            continue
        client.log_session(log_path, f"{label}: finished")
        return "finished"
