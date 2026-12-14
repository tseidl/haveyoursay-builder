"""Tests for the merge rules of a dataset: it only grows, and held content is kept."""

import pandas as pd
import pytest

from haveyoursay_builder.store import KEYS, MergeError, check_growth, merge_coverage, merge_feedback


# A feedback table with one row per (id, text, status).
def feedback(*rows, names=False):
    frame = pd.DataFrame(
        [{"feedback_id": i, "text": t, "status": s, "last_seen": pd.Timestamp(seen)} for i, t, s, seen in rows]
    )
    if names:
        frame["first_name"], frame["surname"] = "Ann", "Example"
    return frame


NO_STATUS = pd.DataFrame()


# Held feedback keeps its content; its status and last-seen time follow the portal.
def test_held_feedback_keeps_content():
    old = feedback((1, "original text", "PUBLISHED", "2026-01-01"))
    new = feedback((1, "edited text", "PUBLISHED", "2026-06-01"), (2, "new", "PUBLISHED", "2026-06-01"))
    merged = merge_feedback(old, new, NO_STATUS).set_index("feedback_id")
    assert merged.loc[1, "text"] == "original text"
    assert merged.loc[1, "last_seen"] == pd.Timestamp("2026-06-01")
    assert list(merged.index) == [1, 2]


# A later rejection, seen only as id and status, updates the status and keeps the text.
def test_later_rejection_updates_status_only():
    old = feedback((1, "original text", "PUBLISHED", "2026-01-01"))
    statuses = pd.DataFrame([{"feedback_id": 1, "status": "REJECTED", "seen": "2026-06-01T10:00:00"}])
    merged = merge_feedback(old, feedback(), statuses).set_index("feedback_id")
    assert merged.loc[1, "status"] == "REJECTED"
    assert merged.loc[1, "text"] == "original text"


# With names held, feedback its respondent anonymised later loses the names.
def test_names_removed_after_anonymisation():
    old = feedback((1, "text", "PUBLISHED", "2026-01-01"), names=True)
    new = feedback((1, "text", "ANONYMISED_BY_USER", "2026-06-01"))
    merged = merge_feedback(old, new, NO_STATUS)
    assert pd.isna(merged.loc[0, "first_name"]) and pd.isna(merged.loc[0, "surname"])


# Feedback the portal no longer returns stays in the dataset.
def test_feedback_gone_from_portal_stays():
    old = feedback((1, "a", "PUBLISHED", "2026-01-01"), (2, "b", "PUBLISHED", "2026-01-01"))
    new = feedback((2, "b", "PUBLISHED", "2026-06-01"))
    merged = merge_feedback(old, new, NO_STATUS).set_index("feedback_id")
    assert list(merged.index) == [1, 2]
    assert merged.loc[1, "last_seen"] == pd.Timestamp("2026-01-01")


# A merge that would lose rows is refused.
def test_check_growth_refuses_losses():
    old = {name: pd.DataFrame() for name in KEYS}
    new = {name: pd.DataFrame() for name in KEYS}
    old["feedback"] = feedback((1, "a", "PUBLISHED", "2026-01-01"), (2, "b", "PUBLISHED", "2026-01-01"))
    new["feedback"] = feedback((1, "a", "PUBLISHED", "2026-01-01"))
    with pytest.raises(MergeError, match="feedback: 1 rows would be lost"):
        check_growth(old, new)


# An incomplete check keeps the date of the last complete one.
def test_coverage_keeps_last_complete_check():
    old = pd.DataFrame([{"publication_id": 1, "complete": True, "last_complete_check": pd.Timestamp("2026-01-01")}])
    new = pd.DataFrame([{"publication_id": 1, "complete": False, "last_complete_check": pd.NaT}])
    merged = merge_coverage(old, new)
    assert merged.loc[0, "last_complete_check"] == pd.Timestamp("2026-01-01")
    assert not merged.loc[0, "complete"]
