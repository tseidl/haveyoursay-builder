"""A dataset folder: tables built from the cache and the catalogue, merged so that it only grows.

  <dataset>/
    dataset.json                  manifest: settings, selections, versions
    initiatives.parquet           the initiatives the dataset concerns (`selected`: named by a config)
    publications.parquet          their publications (portal facts)
    initiative_publications.parquet
    publication_documents.parquet
    coverage.parquet              per publication: what was returned, kept and left out
    coverage_by_type.parquet      the same counts per type of respondent
    feedback.parquet              one row per feedback
    feedback_initiatives.parquet  every initiative each feedback belongs to
    attachments.parquet           one row per attached file
    feedback_flat.parquet         one row per feedback and initiative, for people who avoid joins
    cache/                        what the portal returned, after the privacy rules
    previous/                     the tables before the last merge

Rules of the merge: no row once held is removed; feedback held from before keeps its content
(the portal may change or remove it later), and only its status and when it was last seen are
updated; links between feedback and initiatives are only ever added.
"""

from __future__ import annotations

import hashlib
import json
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any

import pandas as pd

from haveyoursay_builder import __version__
from haveyoursay_builder.catalogue import Catalogue
from haveyoursay_builder.fetch import campaigns_path, read_items, read_json, read_record, stored_pages
from haveyoursay_builder.privacy import is_organisation

LAYOUT_VERSION = 1
# The key of each table that is merged; feedback_flat is rebuilt from the others.
KEYS = {
    "initiatives": ["initiative_id"],
    "publications": ["publication_id"],
    "initiative_publications": ["initiative_id", "publication_id"],
    "publication_documents": ["document_id", "publication_id"],
    "coverage": ["publication_id"],
    "coverage_by_type": ["publication_id", "user_type"],
    "feedback": ["feedback_id"],
    "feedback_initiatives": ["feedback_id", "initiative_id"],
    "attachments": ["attachment_id"],
}
PRIVACY_OPTIONS = ("person_names", "feedback_without_organisation", "include_rejected")


class MergeError(RuntimeError):
    """A merge would lose rows; nothing was written."""


# --- Reading and writing ------------------------------------------------------------------


# The dataset's tables as they are on disk (empty tables where there are none yet).
def read_tables(dataset: Path) -> dict[str, pd.DataFrame]:
    tables = {}
    for name in KEYS:
        path = dataset / f"{name}.parquet"
        tables[name] = pd.read_parquet(path) if path.exists() else pd.DataFrame()
    return tables


# The dataset's manifest, or None for a new dataset.
def read_manifest(dataset: Path) -> dict[str, Any] | None:
    path = dataset / "dataset.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


# Write tables: new files first, then the old ones to previous/, then the new ones in place.
# Large text tables are written in row groups, so readers need not load them whole.
def write_tables(dataset: Path, tables: dict[str, pd.DataFrame], row_group_size: int | None = None) -> None:
    dataset.mkdir(parents=True, exist_ok=True)
    previous = dataset / "previous"
    previous.mkdir(exist_ok=True)
    for name, table in tables.items():
        table.to_parquet(dataset / f"{name}.parquet.tmp", index=False, row_group_size=row_group_size)
    for name in tables:
        current = dataset / f"{name}.parquet"
        if current.exists():
            shutil.copy2(current, previous / current.name)
        (dataset / f"{name}.parquet.tmp").replace(current)


# Write the manifest.
def write_manifest(dataset: Path, manifest: dict[str, Any]) -> None:
    path = dataset / "dataset.json"
    temporary = path.with_name("dataset.json.tmp")
    temporary.write_text(json.dumps(manifest, indent=1, ensure_ascii=False, default=str), encoding="utf-8")
    temporary.replace(path)


# --- Rows from the cache ------------------------------------------------------------------


# A short hash of a text, to find identical texts (campaigns) without comparing them in full.
def text_hash(text: str | None) -> str | None:
    text = " ".join((text or "").split()).lower()
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:16] if text else None


# Turn a portal date ("2021/06/25 10:00:00") into a timestamp.
def portal_time(value: Any) -> pd.Timestamp:
    return pd.to_datetime(value, format="%Y/%m/%d %H:%M:%S", errors="coerce")


# One row of the feedback table from one kept item.
def feedback_row(item: dict[str, Any], publication_id: int, kind: str | None, seen: str) -> dict[str, Any]:
    row = {
        "feedback_id": int(item["id"]),
        "publication_id": int(publication_id),
        "feedback_kind": kind,
        "submitted_at": portal_time(item.get("dateFeedback")),
        "user_type": item.get("userType"),
        "is_organisation": is_organisation(item),
        "organisation": (item.get("organization") or "").strip() or None,
        "organisation_size": item.get("companySize"),
        "transparency_register_number": item.get("trNumber") or None,
        "scope": item.get("scope"),
        "country": item.get("country"),
        "language": item.get("language"),
        "status": item.get("status"),
        "published_anonymously": item.get("publication") == "ANONYMOUS",
        "text": item.get("feedback") or None,
        "text_english_portal": item.get("feedbackTextUserLanguage") or None,
        "text_hash": text_hash(item.get("feedback")),
        "n_attachments": len(item.get("attachments") or []),
        "source": "portal",
        "first_seen": pd.Timestamp(seen),
        "last_seen": pd.Timestamp(seen),
    }
    if "firstName" in item or "surname" in item:
        row["first_name"] = item.get("firstName")
        row["surname"] = item.get("surname")
    return row


# One row of the attachments table.
def attachment_row(attachment: dict[str, Any], feedback_id: int, seen: str) -> dict[str, Any]:
    return {
        "attachment_id": int(attachment["id"]),
        "feedback_id": int(feedback_id),
        "download_id": attachment.get("documentId"),
        "file_name": attachment.get("fileName"),
        "pages": attachment.get("pages"),
        "size": attachment.get("size"),
        "source": "portal",
        "first_seen": pd.Timestamp(seen),
        "last_seen": pd.Timestamp(seen),
    }


# Feedback, attachments and later status changes from the cache of the given publications.
def rows_from_cache(
    dataset: Path, publication_ids: list[int], catalogue: Catalogue
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    kinds = catalogue.publications.set_index("publication_id")["feedback_kind"]
    feedback, attachments, statuses = [], [], []
    for publication_id in sorted(set(publication_ids)):
        record = read_record(dataset, publication_id)
        if record is None or not record["returned"]:
            continue
        seen = record["pass_started"]
        for item in read_items(dataset, publication_id):
            feedback.append(feedback_row(item, publication_id, kinds.get(publication_id), seen))
            attachments += [attachment_row(a, item["id"], seen) for a in item.get("attachments") or []]
        for page in stored_pages(dataset, publication_id):
            statuses += [{"feedback_id": entry["id"], "status": entry["status"], "seen": seen} for entry in page["rejected"]]
    return pd.DataFrame(feedback), pd.DataFrame(attachments), pd.DataFrame(statuses)


# Coverage of the given publications: what the portal reported and returned, what was kept.
def coverage_from_cache(
    dataset: Path, publication_ids: list[int], catalogue: Catalogue
) -> tuple[pd.DataFrame, pd.DataFrame]:
    reported = catalogue.publications.set_index("publication_id")["feedback_reported"]
    rows, by_type = [], []
    for publication_id in sorted(set(publication_ids)):
        record = read_record(dataset, publication_id)
        if record is None:
            continue
        rows.append(
            {
                "publication_id": int(publication_id),
                "feedback_publication_id": record["feedback_publication_id"],
                "feedback_reported": reported.get(publication_id),
                "returned_total": record["total_elements"],
                "returned": record["returned"],
                "kept": record["kept"],
                "left_out_without_organisation": record["left_out"].get("without_organisation", 0),
                "left_out_rejected": record["left_out"].get("rejected", 0),
                "complete": record["complete"],
                "refused": record["refused"],
                "note": record["note"],
                "checked_at": pd.Timestamp(record["checked_at"]),
                "last_complete_check": pd.Timestamp(record["pass_started"]) if record["complete"] else pd.NaT,
                "highest_id": record["highest_id"],
                **{option: record["privacy"][option] for option in PRIVACY_OPTIONS},
            }
        )
        for user_type, count in record["returned_by_type"].items():
            by_type.append(
                {
                    "publication_id": int(publication_id),
                    "user_type": user_type,
                    "returned": count,
                    "kept": record["kept_by_type"].get(user_type, 0),
                }
            )
    return pd.DataFrame(rows), pd.DataFrame(by_type)


# Number of campaign submissions per publication, from the cache.
def campaign_counts(dataset: Path, publication_ids: list[int]) -> pd.Series:
    counts = {}
    for publication_id in sorted(set(publication_ids)):
        record = read_json(campaigns_path(dataset, publication_id))
        if record is not None:
            counts[int(publication_id)] = sum(int(c.get("totalFeedback") or 0) for c in record["campaigns"])
    return pd.Series(counts, dtype="int64")


# Split each publication's reported number: listed one by one (`returned_total`), in campaigns
# (`in_campaigns`, written feedback), and counted but not published (`not_published`; for
# questionnaires mostly campaign responses that the Commission reports only in its summary
# reports). Twins that point to another publication get no split: it is at their home.
def split_reported(coverage: pd.DataFrame, in_campaigns: pd.Series) -> pd.DataFrame:
    if coverage.empty:
        return coverage
    coverage = coverage.copy()
    if "in_campaigns" in coverage:  # counts of earlier builds, for publications not checked now
        earlier = coverage.set_index("publication_id")["in_campaigns"].dropna()
        in_campaigns = in_campaigns.combine_first(earlier)
    home = coverage["feedback_publication_id"] == coverage["publication_id"]
    coverage["in_campaigns"] = coverage["publication_id"].map(in_campaigns).fillna(0).astype(int).where(home)
    rest = coverage["feedback_reported"] - coverage["returned_total"] - coverage["in_campaigns"]
    coverage["not_published"] = rest.clip(lower=0).where(home)
    return coverage


# --- Catalogue parts ----------------------------------------------------------------------


# The initiatives a dataset concerns: those selected, and every initiative its feedback belongs to.
def catalogue_parts(catalogue: Catalogue, initiative_ids: set[int], selected: set[int]) -> dict[str, pd.DataFrame]:
    initiatives = catalogue.initiatives[catalogue.initiatives["initiative_id"].isin(initiative_ids)].copy()
    initiatives["selected"] = initiatives["initiative_id"].isin(selected)
    links = catalogue.initiative_publications
    links = links[links["initiative_id"].isin(initiative_ids)]
    publications = catalogue.publications[catalogue.publications["publication_id"].isin(links["publication_id"])]
    documents = catalogue.publication_documents
    documents = documents[documents["publication_id"].isin(publications["publication_id"])]
    return {
        "initiatives": initiatives,
        "publications": publications,
        "initiative_publications": links,
        "publication_documents": documents,
    }


# Every initiative each feedback belongs to: through its publication, its twins, and the
# initiatives listing any of them. The "home" is the lowest initiative listing the feedback's
# own publication; the others are shared.
def links_for(feedback: pd.DataFrame, catalogue: Catalogue) -> pd.DataFrame:
    rows = []
    links = catalogue.initiative_publications
    listing = links.groupby("publication_id")["initiative_id"].agg(lambda ids: sorted(set(int(i) for i in ids)))
    for publication_id in feedback["publication_id"].unique() if not feedback.empty else []:
        initiatives = catalogue.initiatives_of(int(publication_id))
        own = listing.get(publication_id, [])
        home = own[0] if own else (initiatives[0] if initiatives else None)
        ids = feedback.loc[feedback["publication_id"] == publication_id, "feedback_id"]
        for feedback_id in ids:
            for initiative_id in initiatives:
                rows.append({"feedback_id": int(feedback_id), "initiative_id": initiative_id, "shared": initiative_id != home})
    return pd.DataFrame(rows, columns=["feedback_id", "initiative_id", "shared"])


# --- Merging ------------------------------------------------------------------------------


# Rows of `old` whose key is not in `new`, followed by all of `new`.
def union_by_key(old: pd.DataFrame, new: pd.DataFrame, key: list[str]) -> pd.DataFrame:
    if old.empty:
        return new.reset_index(drop=True)
    if new.empty:
        return old.reset_index(drop=True)
    new_keys = pd.MultiIndex.from_frame(new[key])
    keep = ~pd.MultiIndex.from_frame(old[key]).isin(new_keys)
    return pd.concat([old[keep], new], ignore_index=True)


# Merge feedback: new rows are added; rows held from before keep their content, and get the
# new status and last-seen time. A later rejection seen only as id and status is applied too.
# Names are removed from feedback that its respondent anonymised later.
def merge_feedback(old: pd.DataFrame, new: pd.DataFrame, statuses: pd.DataFrame) -> pd.DataFrame:
    if old.empty:
        merged = new.copy()
    else:
        merged = old.copy().set_index("feedback_id")
        if not new.empty:
            fresh = new.set_index("feedback_id")
            held = fresh.index.intersection(merged.index)
            merged.loc[held, "status"] = fresh.loc[held, "status"]
            merged.loc[held, "last_seen"] = fresh.loc[held, "last_seen"]
            added = fresh.loc[fresh.index.difference(merged.index)]
            merged = pd.concat([merged, added])
        merged = merged.reset_index()
    if not statuses.empty and not merged.empty:
        latest = statuses.drop_duplicates("feedback_id", keep="last").set_index("feedback_id")
        held = merged["feedback_id"].isin(latest.index)
        merged.loc[held, "status"] = merged.loc[held, "feedback_id"].map(latest["status"])
        merged.loc[held, "last_seen"] = merged.loc[held, "feedback_id"].map(pd.to_datetime(latest["seen"]))
    if "first_name" in merged:
        anonymised = merged["status"] == "ANONYMISED_BY_USER"
        merged.loc[anonymised, ["first_name", "surname"]] = None
    return merged


# Merge attachments: new files are added; files held from before get the new last-seen time.
def merge_attachments(old: pd.DataFrame, new: pd.DataFrame) -> pd.DataFrame:
    if old.empty or new.empty:
        return (new if old.empty else old).reset_index(drop=True)
    merged = old.set_index("attachment_id")
    fresh = new.set_index("attachment_id")
    held = fresh.index.intersection(merged.index)
    merged.loc[held, "last_seen"] = fresh.loc[held, "last_seen"]
    return pd.concat([merged, fresh.loc[fresh.index.difference(merged.index)]]).reset_index()


# Merge coverage: rows of publications checked now replace the old ones, but a check that was
# not complete keeps the date of the last complete one.
def merge_coverage(old: pd.DataFrame, new: pd.DataFrame) -> pd.DataFrame:
    if not old.empty and not new.empty:
        before = old.set_index("publication_id")["last_complete_check"]
        missing = new["last_complete_check"].isna()
        new = new.copy()
        new.loc[missing, "last_complete_check"] = new.loc[missing, "publication_id"].map(before)
    return union_by_key(old, new, KEYS["coverage"])


# Refuse a merge that would lose rows.
def check_growth(old: dict[str, pd.DataFrame], new: dict[str, pd.DataFrame]) -> None:
    for name, key in KEYS.items():
        if old[name].empty:
            continue
        lost = ~pd.MultiIndex.from_frame(old[name][key]).isin(pd.MultiIndex.from_frame(new[name][key]))
        if lost.any():
            raise MergeError(f"{name}: {int(lost.sum())} rows would be lost; nothing was written")


# The convenience table: one row per feedback and initiative it belongs to.
def flat_table(tables: dict[str, pd.DataFrame]) -> pd.DataFrame:
    feedback, links = tables["feedback"], tables["feedback_initiatives"]
    if feedback.empty:
        return pd.DataFrame()
    initiatives = tables["initiatives"][["initiative_id", "title"]].rename(columns={"title": "initiative_title"})
    publications = tables["publications"][["publication_id", "type", "title", "published_date"]].rename(
        columns={"type": "publication_type", "title": "publication_title", "published_date": "publication_date"}
    )
    flat = (
        links.rename(columns={"shared": "shared_copy"})
        .merge(feedback, on="feedback_id", how="left")
        .merge(initiatives, on="initiative_id", how="left")
        .merge(publications, on="publication_id", how="left")
    )
    first = ["initiative_id", "initiative_title", "publication_id", "publication_type", "publication_title",
             "publication_date", "feedback_id", "shared_copy"]
    return flat[first + [c for c in flat.columns if c not in first]].sort_values(["initiative_id", "feedback_id"])


# Merge what the cache holds for the given publications into the dataset, and write it.
#
# `selected` are the initiatives the config named (they are marked in `initiatives`). Returns
# the merged tables. Raises MergeError, writing nothing, if a row held before would be lost.
def merge_into_dataset(
    dataset: Path, catalogue: Catalogue, publication_ids: list[int], selected: set[int], manifest: dict[str, Any]
) -> dict[str, pd.DataFrame]:
    old = read_tables(dataset)
    feedback, attachments, statuses = rows_from_cache(dataset, publication_ids, catalogue)
    coverage, by_type = coverage_from_cache(dataset, publication_ids, catalogue)
    merged: dict[str, pd.DataFrame] = {
        "feedback": merge_feedback(old["feedback"], feedback, statuses),
        "attachments": merge_attachments(old["attachments"], attachments),
        "coverage": merge_coverage(old["coverage"], coverage),
    }
    old_by_type = old["coverage_by_type"]
    if not old_by_type.empty and not by_type.empty:
        old_by_type = old_by_type[~old_by_type["publication_id"].isin(by_type["publication_id"])]
    merged["coverage_by_type"] = pd.concat([old_by_type, by_type], ignore_index=True)
    merged["coverage"] = split_reported(merged["coverage"], campaign_counts(dataset, publication_ids))
    merged["feedback_initiatives"] = union_by_key(
        old["feedback_initiatives"], links_for(merged["feedback"], catalogue), KEYS["feedback_initiatives"]
    )
    concerned = set(selected) | set(int(i) for i in merged["feedback_initiatives"].get("initiative_id", []))
    if not old["initiatives"].empty:
        concerned |= set(int(i) for i in old["initiatives"]["initiative_id"])
        selected = set(selected) | set(int(i) for i in old["initiatives"].loc[old["initiatives"]["selected"], "initiative_id"])
    for name, part in catalogue_parts(catalogue, concerned, selected).items():
        merged[name] = union_by_key(old[name], part, KEYS[name])
    check_growth(old, merged)
    write_tables(dataset, {**merged, "feedback_flat": flat_table(merged)})
    previous = read_manifest(dataset) or {}
    write_manifest(
        dataset,
        {
            **previous,
            **manifest,
            "layout_version": LAYOUT_VERSION,
            "package_version": __version__,
            "created_at": previous.get("created_at", datetime.now().isoformat(timespec="seconds")),
            "updated_at": datetime.now().isoformat(timespec="seconds"),
            "selected_initiatives": sorted(selected),
        },
    )
    return merged


# Write the file columns (path, status, size, checksum, type) into the attachments table.
def record_files(dataset: Path, columns: pd.DataFrame) -> pd.DataFrame:
    attachments = pd.read_parquet(dataset / "attachments.parquet")
    attachments = attachments.drop(columns=[c for c in columns.columns if c in attachments])
    attachments = attachments.merge(columns, left_on="attachment_id", right_index=True, how="left")
    write_tables(dataset, {"attachments": attachments})
    return attachments


# --- Subsets ------------------------------------------------------------------------------


# A selection of a dataset held already, written as a dataset of its own (no requests to the
# portal): the selected initiatives, their publications, the feedback on them (also feedback held
# under a twin of a selected publication), its attachments, texts and translations. Returns rows.
def subset_dataset(source: Path, target: Path, initiative_ids: set[int], publication_ids: set[int],
                   manifest: dict[str, Any]) -> dict[str, int]:
    tables = {path.stem: pd.read_parquet(path) for path in sorted(source.glob("*.parquet"))}
    publications = tables["publications"]
    twins = publications.loc[publications["publication_id"].isin(publication_ids), "twin_group"].dropna()
    allowed = set(publication_ids) | set(publications.loc[publications["twin_group"].isin(twins), "publication_id"])
    links = tables["feedback_initiatives"]
    links = links[links["initiative_id"].isin(initiative_ids)]
    feedback = tables["feedback"]
    feedback = feedback[feedback["feedback_id"].isin(links["feedback_id"]) & feedback["publication_id"].isin(allowed)]
    kept = set(feedback["feedback_id"])
    listing = tables["initiative_publications"]
    listing = listing[listing["initiative_id"].isin(initiative_ids)]
    out = {
        "initiatives": tables["initiatives"][tables["initiatives"]["initiative_id"].isin(initiative_ids)]
        .assign(selected=True),
        "initiative_publications": listing,
        "publications": publications[publications["publication_id"].isin(listing["publication_id"])
                                     | publications["publication_id"].isin(allowed)],
        "feedback": feedback,
        "feedback_initiatives": links[links["feedback_id"].isin(kept)],
    }
    out["publication_documents"] = tables["publication_documents"][
        tables["publication_documents"]["publication_id"].isin(out["publications"]["publication_id"])]
    for name in ("coverage", "coverage_by_type"):
        if name in tables:
            out[name] = tables[name][tables[name]["publication_id"].isin(out["publications"]["publication_id"])]
    if "feedback_flat" in tables:
        flat = tables["feedback_flat"]
        out["feedback_flat"] = flat[flat["feedback_id"].isin(kept) & flat["initiative_id"].isin(initiative_ids)]
    if "attachments" in tables:
        out["attachments"] = tables["attachments"][tables["attachments"]["feedback_id"].isin(kept)]
        attachment_ids = set(out["attachments"]["attachment_id"])
        for name in ("attachment_texts", "attachment_translations"):
            if name in tables:
                out[name] = tables[name][tables[name]["attachment_id"].isin(attachment_ids)]
    target.mkdir(parents=True, exist_ok=True)
    write_tables(target, {name: table.reset_index(drop=True) for name, table in out.items()}, row_group_size=5_000)
    write_manifest(target, manifest)
    return {name: len(table) for name, table in out.items()}
