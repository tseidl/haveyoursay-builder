"""Feedback from the portal into a dataset's cache, one publication at a time.

The cache of one publication is the folder `<dataset>/cache/feedback/<publication_id>/`:

  pass.json              while a pass over its pages is under way: when it started, restarts
  page-00000.json.gz …   one file per page of the current pass, holding only what the privacy
                         rules keep (see privacy.py), plus counts of everything returned
  record.json            once the pass is finished: what was returned, kept and left out

Pages are read in ascending id order, so new feedback arrives at the end. An interrupted pass
continues where it stopped, after checking that the last stored page is unchanged.

Questionnaires shared by several initiatives appear as one publication per initiative, with
different ids; only one of them returns the feedback (its "home"). Such a group is read once,
and the other members get a record pointing to the home (`feedback_publication_id`).
"""

from __future__ import annotations

import hashlib
import json
import shutil
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pandas as pd
from tqdm import tqdm

from haveyoursay_builder.api import PAGE_SIZE, PortalClient, PortalError
from haveyoursay_builder.catalogue import now_iso, read_json_gz, write_json_gz
from haveyoursay_builder.config import PrivacyConfig
from haveyoursay_builder.privacy import clean_campaign, clean_feedback, left_out_reason, rejected_only

FEEDBACK_PATH = "/api/allFeedback"
CAMPAIGNS_PATH = "/brpapi/allCampaigns"
# A pass that finds its last page changed starts again, at most this often.
MAX_RESTARTS = 2


# --- Files --------------------------------------------------------------------------------


# The cache folder of one publication.
def publication_dir(dataset: Path, publication_id: int) -> Path:
    return dataset / "cache" / "feedback" / str(int(publication_id))


# Path of one page file.
def page_path(dataset: Path, publication_id: int, page: int) -> Path:
    return publication_dir(dataset, publication_id) / f"page-{page:05d}.json.gz"


# Write a small JSON file via a temporary file.
def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    temporary.replace(path)


# Read a small JSON file, or None if it does not exist.
def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


# The record of a publication's last finished pass, or None.
def read_record(dataset: Path, publication_id: int) -> dict[str, Any] | None:
    return read_json(publication_dir(dataset, publication_id) / "record.json")


# The pages of the current or last pass, in order (an unbroken run from page 0).
def stored_pages(dataset: Path, publication_id: int) -> list[dict[str, Any]]:
    pages = []
    while page_path(dataset, publication_id, len(pages)).exists():
        pages.append(read_json_gz(page_path(dataset, publication_id, len(pages))))
    return pages


# Every feedback kept from a publication's last finished pass, each once.
def read_items(dataset: Path, publication_id: int) -> list[dict[str, Any]]:
    if read_record(dataset, publication_id) is None:
        return []
    items, seen = [], set()
    for page in stored_pages(dataset, publication_id):
        for item in page["items"]:
            if item["id"] not in seen:
                seen.add(item["id"])
                items.append(item)
    return items


# --- Pages --------------------------------------------------------------------------------


# Ask the portal for one page of a publication's feedback.
def get_page(
    client: PortalClient, publication_id: int, page: int, size: int = PAGE_SIZE, sort: str | None = "id,asc"
) -> dict[str, Any]:
    params: dict[str, Any] = {"publicationId": int(publication_id), "size": size, "page": page}
    if sort:
        params["sort"] = sort
    return client.get_json(FEEDBACK_PATH, params)


# A short hash of a page's ids, to notice a changed page without storing ids left out.
def ids_hash(ids: list[int]) -> str:
    return hashlib.sha1(",".join(map(str, ids)).encode()).hexdigest()[:16]


# Apply the privacy rules to one page: what is kept, and counts of everything returned.
def filter_page(answer: dict[str, Any], privacy: PrivacyConfig) -> dict[str, Any]:
    items = [item for item in answer.get("content") or [] if isinstance(item, dict)]
    ids = [int(item["id"]) for item in items]
    kept, rejected = [], []
    returned_by_type, kept_by_type, left_out = Counter(), Counter(), Counter()
    for item in items:
        user_type = item.get("userType") or "NONE"
        returned_by_type[user_type] += 1
        reason = left_out_reason(item, privacy.feedback_without_organisation, privacy.include_rejected)
        if reason is None:
            kept.append(clean_feedback(item, privacy.person_names))
            kept_by_type[user_type] += 1
            continue
        left_out[reason] += 1
        if reason == "rejected" and rejected_only(item, privacy.feedback_without_organisation):
            rejected.append({"id": int(item["id"]), "status": item.get("status")})
    return {
        "n_returned": len(ids),
        "first_id": ids[0] if ids else None,
        "last_id": ids[-1] if ids else None,
        "ids_hash": ids_hash(ids),
        "ordered": ids == sorted(ids),
        "total_elements": int(answer.get("totalElements") or 0),
        "total_pages": int(answer.get("totalPages") or 0),
        "items": kept,
        "rejected": rejected,
        "returned_by_type": dict(returned_by_type),
        "kept_by_type": dict(kept_by_type),
        "left_out": dict(left_out),
    }


# --- One publication ----------------------------------------------------------------------


# Begin a new pass over a publication: forget the pages and record of the previous one.
def start_pass(dataset: Path, publication_id: int, restarts: int = 0) -> dict[str, Any]:
    folder = publication_dir(dataset, publication_id)
    if folder.exists():
        shutil.rmtree(folder)
    info = {"started_at": now_iso(), "restarts": restarts}
    write_json(folder / "pass.json", info)
    return info


# Sum the counts of all pages of a pass.
def add_counts(pages: list[dict[str, Any]], key: str) -> dict[str, int]:
    total: Counter = Counter()
    for page in pages:
        total.update(page[key])
    return dict(total)


# Close a pass: write its record and return it.
#
# `complete` means: every page was read, ids rose throughout, and the number returned equals
# what the portal said it would return. Only a complete pass may later show that feedback left
# the portal.
def finish_pass(
    dataset: Path,
    publication_id: int,
    pages: list[dict[str, Any]],
    privacy: PrivacyConfig,
    info: dict[str, Any],
    refused: str | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    returned = sum(page["n_returned"] for page in pages)
    total_elements = pages[-1]["total_elements"] if pages else 0
    total_pages = pages[-1]["total_pages"] if pages else 0
    ordered = all(page["ordered"] for page in pages) and all(
        later["first_id"] > earlier["last_id"]
        for earlier, later in zip(pages, pages[1:])
        if earlier["last_id"] is not None and later["first_id"] is not None
    )
    all_read = len(pages) >= max(total_pages, 1)
    record = {
        "publication_id": int(publication_id),
        "feedback_publication_id": int(publication_id) if returned else None,
        "pass_started": info["started_at"],
        "checked_at": now_iso(),
        "complete": refused is None and note is None and all_read and ordered and returned == total_elements,
        "refused": refused,
        "note": note,
        "restarts": info["restarts"],
        "total_elements": total_elements,
        "returned": returned,
        "kept": sum(len(page["items"]) for page in pages),
        "highest_id": max((page["last_id"] for page in pages if page["last_id"] is not None), default=None),
        "returned_by_type": add_counts(pages, "returned_by_type"),
        "kept_by_type": add_counts(pages, "kept_by_type"),
        "left_out": add_counts(pages, "left_out"),
        "privacy": privacy.model_dump(),
    }
    folder = publication_dir(dataset, publication_id)
    write_json(folder / "record.json", record)
    (folder / "pass.json").unlink(missing_ok=True)
    return record


# Read all feedback of one publication into the cache, continuing an interrupted pass.
def fetch_publication(
    dataset: Path, client: PortalClient, publication_id: int, privacy: PrivacyConfig, progress: bool = False
) -> dict[str, Any]:
    folder = publication_dir(dataset, publication_id)
    info = read_json(folder / "pass.json")
    pages = stored_pages(dataset, publication_id) if info else []
    if info is None:
        info = start_pass(dataset, publication_id)
    elif pages:
        # The feedback list may have changed since the last session: check the last page.
        check = filter_page(get_page(client, publication_id, len(pages) - 1), privacy)
        if check["ids_hash"] != pages[-1]["ids_hash"]:
            if info["restarts"] >= MAX_RESTARTS:
                note = f"not completed: the feedback list kept changing ({info['restarts']} restarts)"
                return finish_pass(dataset, publication_id, pages, privacy, info, note=note)
            info = start_pass(dataset, publication_id, info["restarts"] + 1)
            pages = []
    total_pages = pages[-1]["total_pages"] if pages else None
    try:
        with tqdm(total=total_pages, initial=len(pages), desc=f"Publication {publication_id}",
                  unit="page", leave=False, disable=not progress) as bar:
            while total_pages is None or len(pages) < total_pages:
                page = filter_page(get_page(client, publication_id, len(pages)), privacy)
                write_json_gz(page_path(dataset, publication_id, len(pages)), page)
                pages.append(page)
                total_pages = page["total_pages"]
                bar.total = total_pages
                bar.update(1)
    except PortalError as error:
        # A bad request with a message: the portal refuses this publication (not a limit).
        # Our sort parameter could be the cause, so ask once without it before recording.
        if error.status_code != 400 or pages:
            raise
        try:
            get_page(client, publication_id, 0, size=1, sort=None)
            refused = f"{error} (works without sorting)"
        except PortalError:
            refused = str(error)
        return finish_pass(dataset, publication_id, [], privacy, info, refused=refused)
    return finish_pass(dataset, publication_id, pages, privacy, info)


# --- Questionnaires shared by several initiatives -------------------------------------------


@dataclass
class Group:
    """Publications that are one and the same: alone, or questionnaire twins."""

    members: list[int]  # ascending ids


# Group a selection's publications for fetching: questionnaire twins (same `twin_group` in the
# catalogue) form one group with all their members, selected or not; every other publication
# is a group of its own.
def groups_for(selected_ids: list[int], publications: pd.DataFrame) -> list[Group]:
    twin_group = publications.drop_duplicates("publication_id").set_index("publication_id")["twin_group"].dropna()
    members_of = {int(group): sorted(int(i) for i in ids) for group, ids in twin_group.groupby(twin_group).groups.items()}
    groups, seen = [], set()
    for publication_id in sorted(set(int(i) for i in selected_ids)):
        if publication_id in seen:
            continue
        group = twin_group.get(publication_id)
        members = members_of[int(group)] if group is not None and not pd.isna(group) else [publication_id]
        seen.update(members)
        groups.append(Group(members=members))
    return groups


# The number of feedback a publication returns and the highest id, from one one-row page,
# and the portal's message if it refuses the publication (HTTP 400 with a message, as for
# some questionnaire twins; first seen in the full build of 25 November): then it returns none.
def probe(client: PortalClient, publication_id: int) -> tuple[int, int | None, str | None]:
    try:
        answer = get_page(client, publication_id, 0, size=1, sort="id,desc")
    except PortalError as error:
        if error.status_code != 400:
            raise
        return 0, None, str(error)
    content = answer.get("content") or []
    return int(answer.get("totalElements") or 0), (int(content[0]["id"]) if content else None), None


# A record for a group member whose feedback is held under another member.
def pointer_record(
    dataset: Path,
    publication_id: int,
    home: int | None,
    total: int,
    privacy: PrivacyConfig,
    refused: str | None = None,
) -> dict[str, Any]:
    now = now_iso()
    record = {
        "publication_id": int(publication_id),
        "feedback_publication_id": home,
        "pass_started": now,
        "checked_at": now,
        "complete": True,
        "refused": refused,
        "note": None if home else "no member of this shared questionnaire returns feedback",
        "restarts": 0,
        "total_elements": total,
        "returned": 0,
        "kept": 0,
        "highest_id": None,
        "returned_by_type": {},
        "kept_by_type": {},
        "left_out": {},
        "privacy": privacy.model_dump(),
    }
    folder = publication_dir(dataset, publication_id)
    if folder.exists():
        shutil.rmtree(folder)
    write_json(folder / "record.json", record)
    return record


# --- Updates --------------------------------------------------------------------------------


# Whether a group's feedback may have changed since it was read: new or incomplete, or its home now
# reports another number of feedback or a newer one, or another member another number (one one-row
# request per member), or a refusal began or ended. An item replaced in the middle with count and
# newest id unchanged is not noticed (`update --recheck` is).
def group_changed(dataset: Path, client: PortalClient, group: Group) -> bool:
    records = [read_record(dataset, member) for member in group.members]
    if any(record is None or (not record["complete"] and not record["refused"]) for record in records):
        return True
    home = next((r for r in records if r["feedback_publication_id"] == r["publication_id"]), records[0])
    try:
        for record in records:
            total, highest, refused = probe(client, record["publication_id"])
            if (refused is not None) != (record["refused"] is not None):
                return True
            if record is home and (total != home["total_elements"] or highest != home["highest_id"]):
                return True
            if record is not home and total != record["total_elements"]:
                return True
    except PortalError:
        return True  # the re-read records what goes wrong
    return False


# The groups to read again in an update (all of them with recheck). `checked` (first member -> changed?)
# carries the answers over between sessions of one run, so nothing is asked twice.
def changed_groups(
    dataset: Path, client: PortalClient, groups: list[Group], checked: dict[int, bool],
    recheck: bool = False, progress: bool = False,
) -> list[Group]:
    todo = [group for group in groups if group.members[0] not in checked]
    for group in tqdm(todo, desc="Checking", unit="publication", disable=not progress):
        checked[group.members[0]] = recheck or group_changed(dataset, client, group)
    return [group for group in groups if checked.get(group.members[0])]


# Fetch one group and return its home (the member whose feedback was read), or None.
#
# The home is the lowest id that returns feedback, whatever the selection, so that the same
# feedback always sits under the same publication. Members finished in this run (records
# checked at or after `since`) are reused. Another member that returns feedback is checked
# with one request (count and highest id); if it differs from the home, it is read as well.
def fetch_group(
    dataset: Path, client: PortalClient, group: Group, privacy: PrivacyConfig, since: str, progress: bool = False
) -> int | None:
    if len(group.members) == 1:
        record = read_record(dataset, group.members[0])
        if record is None or record["checked_at"] < since:
            record = fetch_publication(dataset, client, group.members[0], privacy, progress)
        return group.members[0] if record["returned"] else None
    done = {}
    for member in group.members:
        record = read_record(dataset, member)
        if record is not None and record["checked_at"] >= since:
            done[member] = record
    home = next((m for m, r in done.items() if r["feedback_publication_id"] == m), None)
    probes: dict[int, tuple[int, int | None, str | None]] = {}
    if home is None:
        for member in group.members:
            if member in done:
                continue
            resuming = read_json(publication_dir(dataset, member) / "pass.json") is not None
            if not resuming:
                probes[member] = probe(client, member)
                if probes[member][0] == 0:
                    continue
            done[member] = fetch_publication(dataset, client, member, privacy, progress)
            if done[member]["returned"]:
                home = member
                break
    for member in group.members:
        if member in done:
            continue
        total, highest, refused = probes[member] if member in probes else probe(client, member)
        same = home is not None and (total, highest) == (done[home]["total_elements"], done[home]["highest_id"])
        if total == 0 or same:
            done[member] = pointer_record(dataset, member, home, total, privacy, refused)
        else:  # different feedback after all: read this member as well
            done[member] = fetch_publication(dataset, client, member, privacy, progress)
    return home


# --- Campaigns ------------------------------------------------------------------------------
#
# For written feedback, the portal groups identical submissions into campaigns and lists each
# campaign once (a representative text and the number of submissions) instead of each
# submission. Campaigns are what makes the portal's count of a publication larger than its
# feedback list (checked on all 98 publications with such a gap, 25 November 2026). They are
# not part of the data; only their numbers are kept, to explain the count in `coverage`.


# Path of a publication's campaigns in the cache.
def campaigns_path(dataset: Path, publication_id: int) -> Path:
    return dataset / "cache" / "campaigns" / f"{int(publication_id)}.json"


# Read the numbers of submissions of a publication's campaigns and store them.
def fetch_campaigns(dataset: Path, client: PortalClient, publication_id: int) -> dict[str, Any]:
    campaigns, page, pages = [], 0, 1
    while page < pages:
        answer = client.get_json(
            CAMPAIGNS_PATH, {"publicationId": int(publication_id), "page": page, "size": 100, "language": "EN"}
        )
        pages = int(answer.get("totalPages") or 0)
        campaigns += [clean_campaign(c) for c in answer.get("content") or [] if isinstance(c, dict)]
        page += 1
    record = {"publication_id": int(publication_id), "checked_at": now_iso(), "campaigns": campaigns}
    write_json(campaigns_path(dataset, publication_id), record)
    return record


# --- A whole selection ----------------------------------------------------------------------


@dataclass
class FetchResult:
    """What fetching a selection did so far in this run."""

    groups_done: list[int] = field(default_factory=list)  # first member of each finished group
    without_feedback: list[int] = field(default_factory=list)  # groups where no member returned any
    failed: dict[int, str] = field(default_factory=dict)  # first member of a group -> error


# True if every member of a group was finished in this run.
def done_in_run(dataset: Path, group: Group, since: str) -> bool:
    records = [read_record(dataset, member) for member in group.members]
    return all(record is not None and record["checked_at"] >= since for record in records)


# Fetch every group not finished in this run. Stops when the budget is spent or the portal
# refuses; called again (next session), it continues. A group that fails with another portal
# error is recorded in the result and not tried again in this run; the next build tries again.
# `written_reported` (publication id -> number the portal reports, for written feedback) lets
# it read the campaigns of publications whose list is shorter than the portal's count.
def fetch_selection(
    dataset: Path,
    client: PortalClient,
    groups: list[Group],
    privacy: PrivacyConfig,
    since: str,
    progress: bool = False,
    result: FetchResult | None = None,
    written_reported: dict[int, int] | None = None,
) -> FetchResult:
    result = result if result is not None else FetchResult()
    todo = [
        group for group in groups
        if group.members[0] not in result.failed and not done_in_run(dataset, group, since)
    ]
    for group in tqdm(todo, desc="Publications", unit="publication", disable=not progress):
        try:
            home = fetch_group(dataset, client, group, privacy, since, progress)
            # Written feedback the portal counts but does not list: read its campaigns.
            reported = (written_reported or {}).get(home) if home is not None else None
            if reported and reported > read_record(dataset, home)["total_elements"]:
                stored = read_json(campaigns_path(dataset, home))
                if stored is None or stored["checked_at"] < since:
                    fetch_campaigns(dataset, client, home)
        except PortalError as error:
            result.failed[group.members[0]] = str(error)
            continue
        result.groups_done.append(group.members[0])
        if home is None:
            result.without_feedback.append(group.members[0])
    return result
