"""The catalogue: every initiative and publication on the portal, as the portal describes them.

Facts about the portal only, no feedback. It lives in `<data-dir>/catalogue/`:

  list.json.gz                 the list of all initiatives, with when each was first and last listed
  details/<id>.json.gz         each initiative's detail (allow-listed) and when it was checked
  initiatives.parquet          one row per initiative
  publications.parquet         one row per publication
  initiative_publications.parquet  which initiative lists which publication (some publications
                               are listed by several initiatives)
  publication_documents.parquet  one row per file the Commission published at a publication

The two JSON parts are what the portal said; the tables are rebuilt from them at any time.
Nothing is removed: an initiative that is no longer listed stays, with `on_portal` false.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd
from tqdm import tqdm

from haveyoursay_builder.api import PAGE_SIZE, SESSION_PAUSE_MINUTES, PortalClient, PortalError
from haveyoursay_builder.config import DataConfig, ProcessingConfig
from haveyoursay_builder.privacy import clean_initiative, clean_list_entry

PORTAL_ADDRESS = "https://ec.europa.eu/info/law/better-regulation/have-your-say/initiatives/{}_en"
QUESTIONNAIRE = "OPC_LAUNCHED"
ANSWER_TABLE = "CONTRIBUTIONS_METADATA"
PORTAL_DATE = "%Y/%m/%d %H:%M:%S"
# Details are fetched again while feedback counts may still settle after a publication closed,
# and while the Commission may still publish a questionnaire's answer table.
RECENTLY_CLOSED = timedelta(days=60)
ANSWERS_MAY_FOLLOW = timedelta(days=730)
# Seconds a request takes on top of the pause, for estimates (measured in November 2026).
SECONDS_PER_REQUEST = 0.35
TABLES = ("initiatives", "publications", "initiative_publications", "publication_documents")


# --- Files ------------------------------------------------------------------------------


# Write JSON gzipped, via a temporary file so that an interruption cannot leave a broken file.
def write_json_gz(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    with gzip.open(temporary, "wt", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False)
    temporary.replace(path)


# Read gzipped JSON.
def read_json_gz(path: Path) -> Any:
    with gzip.open(path, "rt", encoding="utf-8") as handle:
        return json.load(handle)


# The current time as an ISO string, to the second.
def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


# A date as the portal writes it ("2021/05/28 09:56:00"), or None.
def parse_portal_date(value: Any) -> datetime | None:
    try:
        return datetime.strptime(value, PORTAL_DATE)
    except (TypeError, ValueError):
        return None


# A short hash of a list entry, to notice when the portal changed it.
def fingerprint(entry: dict[str, Any] | None) -> str | None:
    if entry is None:
        return None
    return hashlib.sha1(json.dumps(entry, sort_keys=True).encode("utf-8")).hexdigest()[:16]


# --- The list of all initiatives ----------------------------------------------------------


@dataclass
class ListResult:
    """What one run over the list of initiatives found."""

    listed: int  # distinct initiatives seen
    total: int  # how many the portal says it has
    returned: int  # rows returned, duplicates included
    sweeps: int  # times the list was read in this run
    new: int
    complete: bool


# The list is read again when a sweep missed some initiatives, each time with another page
# size. Its default order has ties that fall between pages the same way on every read: on 24
# November three reads of 100 per page all missed the same 15 of 4,168 initiatives (and
# returned 15 others twice). The portal caps pages at 100 and refuses a sort parameter.
LIST_PAGE_SIZES = (100, 90, 80)


# Path of the stored list.
def list_path(folder: Path) -> Path:
    return folder / "list.json.gz"


# The stored list, or an empty one.
def read_list(folder: Path) -> dict[str, Any]:
    path = list_path(folder)
    if path.exists():
        return read_json_gz(path)
    return {"initiatives": {}, "passes": 0, "last_complete_pass": None, "last_complete_listing": None}


# True if the stored list was read completely within the given time.
def list_is_fresh(folder: Path, age: timedelta) -> bool:
    last = read_list(folder).get("last_complete_listing")
    return last is not None and datetime.now() - datetime.fromisoformat(last) < age


# Read the whole list of initiatives from the portal and merge it into the stored list.
#
# One run may read the list several times, with different page sizes, because one sweep can
# return some initiatives twice and miss others. The run counts as complete when the sweeps
# together saw as many initiatives as the portal reports.
def refresh_list(
    folder: Path, client: PortalClient, progress: bool = False, page_sizes: tuple[int, ...] = LIST_PAGE_SIZES
) -> ListResult:
    state = read_list(folder)
    now = now_iso()
    state["passes"] += 1
    seen: set[int] = set()
    new = returned = total = sweeps = 0
    while sweeps < len(page_sizes) and (sweeps == 0 or len(seen) < total):
        size = page_sizes[sweeps]
        sweeps += 1
        page, total_pages = 0, 1
        with tqdm(desc=f"List of initiatives ({sweeps})", unit="page", disable=not progress) as bar:
            while page < total_pages:
                answer = client.get_json("/brpapi/searchInitiatives", {"size": size, "page": page})
                result = answer["initiativeResultDtoPage"]
                total_pages, total = int(result["totalPages"]), int(result["totalElements"])
                bar.total = total_pages
                for raw_entry in result.get("content") or []:
                    entry = clean_list_entry(raw_entry)
                    initiative_id = int(float(entry["id"]))
                    entry["id"] = initiative_id
                    record = state["initiatives"].get(str(initiative_id))
                    if record is None:
                        record = {"first_listed": now}
                        state["initiatives"][str(initiative_id)] = record
                        new += 1
                    record.update(entry=entry, last_listed=now, last_pass=state["passes"])
                    seen.add(initiative_id)
                    returned += 1
                page += 1
                bar.update(1)
        # Save after every sweep, so that an interruption keeps what was read.
        write_json_gz(list_path(folder), state)
    # Only a run that saw every initiative may later mark others as gone.
    complete = len(seen) >= total
    if complete:
        state["last_complete_pass"] = state["passes"]
        state["last_complete_listing"] = now
        write_json_gz(list_path(folder), state)
    return ListResult(
        listed=len(seen), total=total, returned=returned, sweeps=sweeps, new=new, complete=complete
    )


# --- Details of initiatives ---------------------------------------------------------------


# Path of one initiative's stored detail.
def detail_path(folder: Path, initiative_id: int) -> Path:
    return folder / "details" / f"{int(initiative_id)}.json.gz"


# One initiative's stored detail record, or None.
def read_detail(folder: Path, initiative_id: int) -> dict[str, Any] | None:
    path = detail_path(folder, initiative_id)
    return read_json_gz(path) if path.exists() else None


# True if an initiative's detail should be fetched (again).
def needs_details(record: dict[str, Any] | None, entry: dict[str, Any] | None, now: datetime) -> bool:
    if record is None:
        return True
    if entry is not None and record.get("list_fingerprint") != fingerprint(entry):
        return True
    for publication in record["detail"].get("publications") or []:
        if publication.get("receivingFeedbackStatus") == "OPEN":
            return True
        end = parse_portal_date(publication.get("endDate"))
        if end is None:
            continue
        if now - end < RECENTLY_CLOSED:
            return True
        documents = {document.get("workType") for document in publication.get("attachments") or []}
        if (
            publication.get("type") == QUESTIONNAIRE
            and ANSWER_TABLE not in documents
            and now - end < ANSWERS_MAY_FOLLOW
        ):
            return True
    return False


# Fetch one initiative's detail, keep the allowed fields, and store it.
def fetch_detail(
    folder: Path, client: PortalClient, initiative_id: int, entry: dict[str, Any] | None
) -> dict[str, Any]:
    answer = client.get_json(f"/brpapi/groupInitiatives/{int(initiative_id)}")
    record = {
        "initiative_id": int(initiative_id),
        "checked_at": now_iso(),
        "list_fingerprint": fingerprint(entry),
        "detail": clean_initiative(answer),
    }
    write_json_gz(detail_path(folder, initiative_id), record)
    return record


@dataclass
class DetailsResult:
    """What one session of fetching details did."""

    fetched: list[int] = field(default_factory=list)
    failed: dict[int, str] = field(default_factory=dict)


# The initiatives whose details are due: all listed ones, or the given ids.
def details_due(
    folder: Path,
    ids: list[int] | None = None,
    full: bool = False,
    since: str | None = None,
    skip: set[int] | frozenset[int] = frozenset(),
) -> list[int]:
    entries = {int(key): value["entry"] for key, value in read_list(folder)["initiatives"].items()}
    candidates = sorted(entries) if ids is None else [int(i) for i in ids]
    now = datetime.now()
    due = []
    for initiative_id in candidates:
        if initiative_id in skip:
            continue
        record = read_detail(folder, initiative_id)
        # Checked during this run already: do not fetch twice, even if it is still open.
        if record is not None and since is not None and record["checked_at"] >= since:
            continue
        if full or needs_details(record, entries.get(initiative_id), now):
            due.append(initiative_id)
    return due


# Fetch the details that are due. Stops when the client's budget is spent or the portal refuses.
#
# An initiative that fails (for instance because the portal no longer has it) is recorded in the
# result and not tried again in this run (pass the failed ids as `skip` to the next session).
def refresh_details(
    folder: Path,
    client: PortalClient,
    ids: list[int] | None = None,
    full: bool = False,
    since: str | None = None,
    skip: set[int] | frozenset[int] = frozenset(),
    progress: bool = False,
    result: DetailsResult | None = None,
) -> DetailsResult:
    result = result if result is not None else DetailsResult()
    entries = {int(key): value["entry"] for key, value in read_list(folder)["initiatives"].items()}
    due = details_due(folder, ids=ids, full=full, since=since, skip=set(skip) | set(result.failed))
    for initiative_id in tqdm(due, desc="Details", unit="initiative", disable=not progress):
        try:
            fetch_detail(folder, client, initiative_id, entries.get(initiative_id))
        except PortalError as error:
            result.failed[initiative_id] = str(error)
            continue
        result.fetched.append(initiative_id)
    return result


# --- Tables -------------------------------------------------------------------------------


# The kind of feedback a publication takes: none, written_feedback or questionnaire.
def feedback_kind(publication: dict[str, Any]) -> str:
    if publication.get("type") == QUESTIONNAIRE:
        return "questionnaire"
    status = publication.get("receivingFeedbackStatus")
    if status in ("OPEN", "CLOSED") or int(publication.get("totalFeedback") or 0) > 0:
        return "written_feedback"
    return "none"


# Join several values into one "; "-separated string, or None if there are none.
def joined(values: Any) -> str | None:
    values = [str(value) for value in (values or []) if value not in (None, "")]
    return "; ".join(values) if values else None


# Turn columns of portal dates into datetimes.
def to_datetimes(frame: pd.DataFrame, columns: tuple[str, ...]) -> pd.DataFrame:
    for column in columns:
        frame[column] = pd.to_datetime(frame[column], format=PORTAL_DATE, errors="coerce")
    return frame


# One row of the initiatives table, from the stored list entry and detail (either may be empty).
def initiative_row(
    initiative_id: int | None, listed: dict[str, Any], record: dict[str, Any] | None, last_complete: int | None
) -> dict[str, Any]:
    entry = listed.get("entry", {})
    detail = record["detail"] if record else {}
    last_listed = listed.get("last_listed")
    # Still on the portal if it was seen in the last pass over the list that saw everything.
    on_portal = None
    if last_complete is not None and "last_pass" in listed:
        on_portal = listed["last_pass"] >= last_complete
    return {
        "initiative_id": initiative_id,
        "title": (detail.get("shortTitle") or entry.get("shortTitle") or "").strip(),
        "reference": detail.get("reference") or entry.get("reference"),
        "act_type": detail.get("foreseenActType") or entry.get("foreseenActType"),
        "dg": detail.get("dg"),
        "unit": detail.get("unit"),
        "stage": detail.get("stage"),
        "status": detail.get("initiativeStatus") or entry.get("initiativeStatus"),
        "feedback_status": detail.get("receivingFeedbackStatus"),
        "is_major": detail.get("isMajor"),
        "is_evaluation": detail.get("isEvaluation"),
        "published_date": detail.get("publishedDate"),
        "modified_date": detail.get("modifiedDate"),
        "topics": joined(t.get("code") for t in detail.get("topics") or entry.get("topics") or []),
        "policy_areas": joined(p.get("code") for p in detail.get("policyAreas") or []),
        "categories": joined(detail.get("initiativeCategory")),
        "better_regulation_requirements": joined(detail.get("betterRegulationRequirement")),
        "committee": detail.get("committee"),
        "expert_group": detail.get("expertGroup"),
        "legal_basis": joined(b.get("documentLegal") for b in detail.get("legalBasis") or []),
        "summary": detail.get("dossierSummary"),
        "url": PORTAL_ADDRESS.format(initiative_id) if initiative_id is not None else None,
        "first_listed": listed.get("first_listed"),
        "last_listed": last_listed,
        "on_portal": on_portal,
        "details_checked_at": record["checked_at"] if record else None,
    }


# One row of the publications table.
def publication_row(publication: dict[str, Any]) -> dict[str, Any]:
    kind = feedback_kind(publication)
    work_types = {d.get("workType") for d in publication.get("attachments") or []}
    return {
        "publication_id": publication.get("id"),
        "type": publication.get("type"),
        "feedback_kind": kind,
        "title": publication.get("title"),
        "reference": publication.get("reference"),
        "reference_number": publication.get("referenceNumber"),
        "stage": publication.get("stage"),
        "front_end_stage": publication.get("frontEndStage"),
        "feedback_status": publication.get("receivingFeedbackStatus"),
        "published_date": publication.get("publishedDate"),
        "adoption_date": publication.get("adoptionDate"),
        "feedback_end_date": publication.get("endDate"),
        "feedback_period_weeks": publication.get("feedbackPeriod"),
        "planned_period": publication.get("plannedPeriod") or None,
        "feedback_reported": int(publication.get("totalFeedback") or 0),
        "is_current": publication.get("isCurrent"),
        "answers_published": (ANSWER_TABLE in work_types) if kind == "questionnaire" else None,
        "consultation_objective": publication.get("consultationObjective"),
        "target_groups": publication.get("targetGroups"),
        "useful_links": joined(link.get("url") for link in publication.get("usefulLinks") or []),
    }


# One row of the publication_documents table.
def document_row(document: dict[str, Any], publication_id: int | None) -> dict[str, Any]:
    return {
        "document_id": document.get("id"),
        "publication_id": publication_id,
        "download_id": document.get("documentId"),
        "work_type": document.get("workType"),
        "type": document.get("type"),
        "category": document.get("category"),
        "work_group": document.get("workGroup"),
        "language": document.get("language"),
        "is_original": document.get("isOriginal"),
        "title": document.get("title"),
        "file_name": document.get("filename"),
        "pages": document.get("pages"),
        "size": document.get("size"),
        "reference": document.get("reference"),
        "registration_number": document.get("registrationNumber"),
        "date": document.get("date"),
        "published": document.get("published"),
    }


# Build the catalogue tables from the stored list and details.
#
# A publication listed by several initiatives (47 calls for evidence and the like in November
# 2026) is one row in `publications` and several in `initiative_publications`.
def build_tables(folder: Path) -> dict[str, pd.DataFrame]:
    listing = read_list(folder)
    last_complete = listing.get("last_complete_pass")
    listed = {int(key): value for key, value in listing["initiatives"].items()}
    details = {}
    for path in sorted((folder / "details").glob("*.json.gz")):
        record = read_json_gz(path)
        details[int(record["initiative_id"])] = record

    initiatives, links, publications, documents = [], [], {}, {}
    for initiative_id in sorted(set(listed) | set(details)):
        record = details.get(initiative_id)
        initiatives.append(initiative_row(initiative_id, listed.get(initiative_id, {}), record, last_complete))
        for publication in (record["detail"].get("publications") or []) if record else []:
            publication_id = int(publication["id"])
            links.append({"initiative_id": initiative_id, "publication_id": publication_id})
            publications.setdefault(publication_id, publication_row(publication))
            for document in publication.get("attachments") or []:
                documents.setdefault((document.get("id"), publication_id), document_row(document, publication_id))

    tables = {
        "initiatives": pd.DataFrame(initiatives, columns=list(initiative_row(None, {}, None, None))),
        "publications": pd.DataFrame(list(publications.values()), columns=list(publication_row({}))),
        "initiative_publications": pd.DataFrame(links, columns=["initiative_id", "publication_id"]),
        "publication_documents": pd.DataFrame(list(documents.values()), columns=list(document_row({}, None))),
    }
    tables["publications"]["twin_group"] = twin_groups(tables["publications"])
    to_datetimes(tables["initiatives"], ("published_date", "modified_date"))
    to_datetimes(tables["publications"], ("published_date", "adoption_date", "feedback_end_date"))
    to_datetimes(tables["publication_documents"], ("date",))
    for column in ("first_listed", "last_listed", "details_checked_at"):
        tables["initiatives"][column] = pd.to_datetime(tables["initiatives"][column])
    return tables


# For each publication, the id of its twin group, or None.
#
# A questionnaire shared by several initiatives appears as one publication per initiative,
# with different ids but the same type and reference number; only one of them returns the
# feedback. Such twins share a group id: the lowest of their publication ids.
def twin_groups(publications: pd.DataFrame) -> pd.Series:
    if publications.empty:
        return pd.Series(dtype="Int64")
    reference = publications["reference_number"].fillna("").str.strip()
    keyed = publications[reference != ""]
    lowest = keyed.groupby(["type", "reference_number"])["publication_id"].agg(["min", "nunique"])
    values = []
    for row in publications.itertuples():
        group = lowest.loc[(row.type, row.reference_number)] if (row.type, row.reference_number) in lowest.index else None
        values.append(int(group["min"]) if group is not None and group["nunique"] > 1 else None)
    return pd.Series(values, index=publications.index, dtype="Int64")


# Rebuild the tables and write them as Parquet files; returns the number of rows of each.
def write_tables(folder: Path) -> dict[str, int]:
    tables = build_tables(folder)
    for name, table in tables.items():
        temporary = folder / f"{name}.parquet.tmp"
        table.to_parquet(temporary, index=False)
        temporary.replace(folder / f"{name}.parquet")
    return {name: len(table) for name, table in tables.items()}


@dataclass
class Catalogue:
    """The catalogue tables in memory."""

    initiatives: pd.DataFrame
    publications: pd.DataFrame
    initiative_publications: pd.DataFrame
    publication_documents: pd.DataFrame

    # Ids of listed initiatives whose details have not been fetched yet.
    def missing_details(self) -> list[int]:
        missing = self.initiatives["details_checked_at"].isna()
        return sorted(int(i) for i in self.initiatives.loc[missing, "initiative_id"])

    # The publications that the given initiatives list, each once.
    def publications_of(self, initiative_ids: list[int]) -> pd.DataFrame:
        links = self.initiative_publications
        ids = set(links.loc[links["initiative_id"].isin(initiative_ids), "publication_id"])
        return self.publications[self.publications["publication_id"].isin(ids)]

    # The initiatives a publication belongs to: those listing it or one of its twins.
    def initiatives_of(self, publication_id: int) -> list[int]:
        publications = self.publications.set_index("publication_id")
        group = publications["twin_group"].get(publication_id)
        members = (
            list(publications.index[publications["twin_group"] == group]) if pd.notna(group) else [publication_id]
        )
        links = self.initiative_publications
        return sorted(set(int(i) for i in links.loc[links["publication_id"].isin(members), "initiative_id"]))


# Load the catalogue tables, or None if `index` has not been run.
def load_catalogue(folder: Path) -> Catalogue | None:
    paths = [folder / f"{name}.parquet" for name in TABLES]
    if not all(path.exists() for path in paths):
        return None
    return Catalogue(*(pd.read_parquet(path) for path in paths))


# --- Search -------------------------------------------------------------------------------


# One search word as a pattern: short words must match whole ("AI" not inside "maintain").
def word_pattern(word: str) -> re.Pattern[str]:
    escaped = re.escape(word)
    return re.compile(rf"\b{escaped}\b" if len(word) <= 3 else escaped, re.IGNORECASE)


# Initiatives whose title, reference, publication titles or summary contain all the words.
#
# Initiatives whose title alone matches come first, then the newest.
def search(catalogue: Catalogue, text: str) -> pd.DataFrame:
    patterns = [word_pattern(word) for word in text.split()]
    initiatives = catalogue.initiatives
    listed = catalogue.initiative_publications.merge(
        catalogue.publications[["publication_id", "title"]], on="publication_id"
    )
    publication_titles = (
        listed.groupby("initiative_id")["title"].agg(lambda t: " ".join(t.dropna()))
        if not listed.empty
        else pd.Series(dtype="object")
    )
    ranks = []
    for row in initiatives.itertuples():
        title = f"{row.title} {row.reference or ''} {row.initiative_id}"
        everything = f"{title} {publication_titles.get(row.initiative_id, '')} {row.summary or ''}"
        if all(p.search(title) for p in patterns):
            ranks.append(0)
        elif all(p.search(everything) for p in patterns):
            ranks.append(1)
        else:
            ranks.append(None)
    found = initiatives.assign(match_rank=ranks)
    found = found[found["match_rank"].notna()]
    return found.sort_values(
        ["match_rank", "published_date", "initiative_id"], ascending=[True, False, False], na_position="last"
    ).drop(columns="match_rank")


# --- Selection and plan -------------------------------------------------------------------


@dataclass
class Selection:
    """What a config selects from the catalogue."""

    initiative_ids: list[int]
    publications: pd.DataFrame
    too_large: pd.DataFrame
    missing_details: list[int]
    unknown_ids: list[int]
    problems: list[str]


# Check filter values against the catalogue; returns a message per unknown value.
def unknown_values(wanted: list[str], available: set[str], name: str) -> list[str]:
    unknown = [value for value in wanted if value not in available]
    if not unknown:
        return []
    return [f"unknown {name}: {', '.join(unknown)}. Known: {', '.join(sorted(available))}"]


# Apply the data part of a config to the catalogue.
def select(catalogue: Catalogue, data: DataConfig) -> Selection:
    initiatives = catalogue.initiatives
    known = set(int(i) for i in initiatives["initiative_id"])
    problems: list[str] = []
    unknown_ids: list[int] = []

    if data.mode == "fixed":
        unknown_ids = [i for i in data.initiatives if i not in known]
        chosen = initiatives[initiatives["initiative_id"].isin(data.initiatives)]
    else:
        topics = {code for value in initiatives["topics"].dropna() for code in value.split("; ")}
        problems += unknown_values(data.topics, topics, "topics")
        problems += unknown_values(data.act_types, set(initiatives["act_type"].dropna()), "act_types")
        needs_details = bool(data.dgs or data.published_from or data.published_to)
        if needs_details and catalogue.missing_details():
            problems.append(
                f"filters on dgs or dates need the details of every initiative; "
                f"{len(catalogue.missing_details()):,} are missing. Run `haveyoursay index` first."
            )
        if data.dgs:
            problems += unknown_values(data.dgs, set(initiatives["dg"].dropna()), "dgs")
        keep = pd.Series(True, index=initiatives.index)
        if data.topics:
            wanted = set(data.topics)
            keep &= initiatives["topics"].fillna("").map(lambda value: bool(wanted & set(value.split("; "))))
        if data.act_types:
            keep &= initiatives["act_type"].isin(data.act_types)
        if data.dgs:
            keep &= initiatives["dg"].isin(data.dgs)
        if data.title_contains:
            pattern = "|".join(re.escape(fragment) for fragment in data.title_contains)
            keep &= initiatives["title"].str.contains(pattern, case=False, regex=True, na=False)
        chosen = initiatives[keep]

    chosen_ids = sorted(int(i) for i in chosen["initiative_id"])
    missing = sorted(set(chosen_ids) & set(catalogue.missing_details()))
    publications = catalogue.publications_of(chosen_ids)
    if not publications.empty:
        publications = publications[
            publications["feedback_kind"].isin(data.collect) & (publications["feedback_reported"] > 0)
        ]
        # Date filters apply to publications: feedback on publications published in the range.
        if data.published_from:
            publications = publications[publications["published_date"] >= pd.Timestamp(data.published_from)]
        if data.published_to:
            end = pd.Timestamp(data.published_to) + pd.Timedelta(days=1)
            publications = publications[publications["published_date"] < end]
        if data.mode == "descriptive" and (data.published_from or data.published_to):
            links = catalogue.initiative_publications
            listing = links.loc[links["publication_id"].isin(publications["publication_id"]), "initiative_id"]
            chosen_ids = sorted(set(chosen_ids) & set(int(i) for i in listing))
    too_large = publications.iloc[0:0]
    if data.max_feedback_per_publication is not None and not publications.empty:
        large = publications["feedback_reported"] > data.max_feedback_per_publication
        too_large, publications = publications[large], publications[~large]
    return Selection(chosen_ids, publications, too_large, missing, unknown_ids, problems)


@dataclass
class Plan:
    """An estimate of what collecting a selection costs."""

    initiatives: int
    publications: int
    feedback_reported: int
    answer_tables: int
    requests: int
    sessions: int
    hours: float


# Estimate the requests and time a selection needs. Questionnaire twins are counted once.
def plan(selection: Selection, processing: ProcessingConfig) -> Plan:
    publications = selection.publications
    if publications.empty:
        pages, reported, answer_tables, count = 0, 0, 0, 0
    else:
        group = publications["twin_group"].fillna(publications["publication_id"])
        once = publications.assign(group=group).drop_duplicates("group")
        pages = int(sum(math.ceil(n / PAGE_SIZE) for n in once["feedback_reported"]))
        reported = int(once["feedback_reported"].sum())
        answer_tables = int((once["answers_published"] == True).sum())  # noqa: E712 (nullable column)
        count = len(once)
    requests = len(selection.missing_details) + pages + answer_tables
    sessions = max(1, math.ceil(requests / processing.requests_per_session))
    seconds = requests * (processing.request_delay + SECONDS_PER_REQUEST)
    seconds += (sessions - 1) * SESSION_PAUSE_MINUTES * 60
    return Plan(
        initiatives=len(selection.initiative_ids),
        publications=count,
        feedback_reported=reported,
        answer_tables=answer_tables,
        requests=requests,
        sessions=sessions,
        hours=seconds / 3600,
    )
