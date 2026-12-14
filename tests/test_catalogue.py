"""Tests for the catalogue: list, details, tables, search, selection and plan. HTTP is mocked."""

import gzip

import pandas as pd
import pytest
import responses
from conftest import CANARY, list_entry, mock_portal, small_portal

from haveyoursay_builder.api import PortalClient
from haveyoursay_builder.catalogue import (
    DetailsResult,
    details_due,
    load_catalogue,
    plan,
    refresh_details,
    refresh_list,
    search,
    select,
    write_tables,
)
from haveyoursay_builder.config import DataConfig, ProcessingConfig


# A client that never waits.
def client(max_requests=1000):
    return PortalClient(max_requests=max_requests, sleep=lambda seconds: None)


# A mock portal that does not insist on every registered answer being asked for.
def lenient():
    return responses.RequestsMock(assert_all_requests_are_fired=False)


# Everything a folder holds as text: gzipped JSON unpacked, Parquet read back.
def folder_text(folder):
    parts = []
    for path in folder.rglob("*"):
        if path.suffix == ".gz":
            parts.append(gzip.open(path, "rt", encoding="utf-8").read())
        elif path.suffix == ".parquet":
            parts.append(pd.read_parquet(path).to_json(date_format="iso"))
        elif path.is_file():
            parts.append(path.read_text(encoding="utf-8", errors="ignore"))
    return "\n".join(parts)


# Build the whole catalogue of the small portal in a folder and load it.
@pytest.fixture
def catalogue(tmp_path):
    entries, details = small_portal()
    with responses.RequestsMock() as rsps:
        mock_portal(rsps, entries, details)
        refresh_list(tmp_path, client())
        refresh_details(tmp_path, client())
    write_tables(tmp_path)
    return load_catalogue(tmp_path)


# The list is read page by page; a pass that saw everything counts as complete.
def test_refresh_list(tmp_path):
    entries, details = small_portal()
    with lenient() as rsps:
        mock_portal(rsps, entries, details)
        result = refresh_list(tmp_path, client())
    assert (result.listed, result.new, result.complete) == (4, 4, True)


# Tables: one row per initiative and publication, kinds of feedback, shared publications.
def test_tables(catalogue):
    initiatives, publications = catalogue.initiatives, catalogue.publications
    assert sorted(initiatives["initiative_id"]) == [12417, 12418, 13045, 19595]
    assert initiatives.set_index("initiative_id").loc[13045, "url"].endswith("/initiatives/13045_en")
    assert publications["publication_id"].is_unique
    assert len(publications) == 8 and len(catalogue.initiative_publications) == 9
    by_id = publications.set_index("publication_id")
    assert by_id.loc[14614, "feedback_kind"] == "none"
    assert by_id.loc[14626, "feedback_kind"] == "written_feedback"
    assert by_id.loc[13127, "feedback_kind"] == "questionnaire"
    assert by_id.loc[30001, "feedback_kind"] == "written_feedback"  # open, nothing yet
    assert by_id.loc[13127, "answers_published"] == True  # noqa: E712
    assert by_id.loc[25545, "answers_published"] == False  # noqa: E712
    assert pd.isna(by_id.loc[14626, "answers_published"])
    # Questionnaire twins share a group; a call for evidence listed twice under one id does not.
    assert by_id.loc[13127, "twin_group"] == 13127 and by_id.loc[25545, "twin_group"] == 13127
    assert pd.isna(by_id.loc[14000, "twin_group"])
    assert catalogue.initiatives_of(25545) == [12417, 12418]
    assert catalogue.initiatives_of(14000) == [12417, 12418]
    assert catalogue.initiatives_of(14626) == [13045]
    assert len(catalogue.publication_documents) == 3


# Staff contact data and dropped fields never reach any file of the catalogue.
def test_no_staff_data_on_disk(catalogue, tmp_path):
    assert CANARY not in folder_text(tmp_path)


# After a full pass only open, recently closed or changed initiatives are due again.
def test_details_due_after_a_pass(tmp_path):
    entries, details = small_portal()
    with responses.RequestsMock() as rsps:
        mock_portal(rsps, entries, details)
        refresh_list(tmp_path, client())
        refresh_details(tmp_path, client())
    assert details_due(tmp_path) == [19595]
    # The portal changes the title of the Data Act in its list: its detail is due again.
    entries[1] = list_entry(13045, "Data Act (amended)")
    with lenient() as rsps:
        mock_portal(rsps, entries, details)
        refresh_list(tmp_path, client())
    assert details_due(tmp_path) == [13045, 19595]
    assert details_due(tmp_path, full=True) == [12417, 12418, 13045, 19595]


# An initiative the portal does not return is recorded and skipped; the others are fetched.
def test_failed_detail_is_recorded(tmp_path):
    entries, details = small_portal()
    del details[12418]
    with responses.RequestsMock() as rsps:
        mock_portal(rsps, entries, details, missing=[12418])
        refresh_list(tmp_path, client())
        result = refresh_details(tmp_path, client())
    assert sorted(result.fetched) == [12417, 13045, 19595]
    assert list(result.failed) == [12418]


# A budget that runs out leaves the rest for the next session, which continues.
def test_details_continue_in_next_session(tmp_path):
    entries, details = small_portal()
    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
        mock_portal(rsps, entries, details)
        refresh_list(tmp_path, client())
        result = DetailsResult()
        with pytest.raises(Exception):
            refresh_details(tmp_path, client(max_requests=2), result=result)
        assert len(result.fetched) == 2
        refresh_details(tmp_path, client(), result=result)
    assert len(result.fetched) == 4


# An initiative no longer listed after a complete pass is kept, marked as not on the portal.
def test_unlisted_initiative_is_kept(tmp_path):
    entries, details = small_portal()
    with lenient() as rsps:
        mock_portal(rsps, entries, details)
        refresh_list(tmp_path, client())
    with lenient() as rsps:
        mock_portal(rsps, entries[:3], details)
        refresh_list(tmp_path, client())
    write_tables(tmp_path)
    initiatives = load_catalogue(tmp_path).initiatives.set_index("initiative_id")
    assert initiatives.loc[12417, "on_portal"] == False  # noqa: E712
    assert initiatives.loc[13045, "on_portal"] == True  # noqa: E712


# Search: all words must occur; title matches come first; short words match whole only.
def test_search(catalogue):
    found = search(catalogue, "digital services")
    assert list(found["initiative_id"])[:1] == [12417]
    assert 12418 in set(found["initiative_id"])  # through its publication's title
    assert list(search(catalogue, "data act")["initiative_id"]) == [13045]
    assert search(catalogue, "AI").empty  # not inside "maintaining"
    assert list(search(catalogue, "13045")["initiative_id"]) == [13045]


# Fixed mode: chosen initiatives, only the kinds asked for, ids not in the catalogue reported.
def test_select_fixed(catalogue):
    data = DataConfig(mode="fixed", initiatives=[13045, 99999], collect=["questionnaire"])
    selection = select(catalogue, data)
    assert selection.initiative_ids == [13045]
    assert selection.unknown_ids == [99999]
    assert list(selection.publications["publication_id"]) == [14627]


# Descriptive mode: filters combine; unknown codes are reported with the known ones.
def test_select_descriptive(catalogue):
    selection = select(catalogue, DataConfig(mode="descriptive", act_types=["REG_IMPL"]))
    assert selection.initiative_ids == [19595]
    assert selection.publications.empty  # open, but nothing reported yet
    selection = select(catalogue, DataConfig(mode="descriptive", topics=["DIGTAL"]))
    assert "unknown topics: DIGTAL" in selection.problems[0]
    selection = select(catalogue, DataConfig(mode="descriptive", title_contains=["data act", "gatekeeper"]))
    assert selection.initiative_ids == [12418, 13045]
    selection = select(catalogue, DataConfig(mode="descriptive", dgs=["CNECT"], published_from="2026-01-01"))
    assert selection.initiative_ids == []  # 19595's only publication has no feedback yet


# Mass campaigns above the limit are set aside, not collected.
def test_select_too_large(catalogue):
    data = DataConfig(mode="fixed", initiatives=[12417], max_feedback_per_publication=1000)
    selection = select(catalogue, data)
    assert list(selection.publications["publication_id"]) == [14000]
    assert list(selection.too_large["publication_id"]) == [13127]


# The plan counts a shared questionnaire once, and its answer table once.
def test_plan_counts_shared_publication_once(catalogue):
    data = DataConfig(mode="fixed", initiatives=[12417, 12418], collect=["questionnaire"])
    estimate = plan(select(catalogue, data), ProcessingConfig())
    assert estimate.publications == 1
    assert estimate.feedback_reported == 2863
    assert estimate.answer_tables == 1
    assert estimate.requests == 29 + 1
    assert estimate.sessions == 1


# A sweep that repeats one initiative and misses another is followed by a sweep with another
# page size, and the run is complete once all were seen.
def test_refresh_list_sweeps_again_when_incomplete(tmp_path):
    from conftest import list_page
    from responses import matchers

    from haveyoursay_builder.api import API_BASE

    entries, _ = small_portal()
    a, b, c, d = entries
    url = API_BASE + "/brpapi/searchInitiatives"
    with responses.RequestsMock() as rsps:
        # Same pages each time at 100 per page (d always missed); 90 per page shifts the boundary.
        for size, page, content in [(100, 0, [a, b]), (100, 1, [b, c]), (90, 0, [a, b]), (90, 1, [c, d])]:
            answer = list_page(content, page, 2)
            answer["initiativeResultDtoPage"]["totalElements"] = 4
            rsps.get(url, json=answer, match=[matchers.query_param_matcher({"size": str(size), "page": str(page)})])
        result = refresh_list(tmp_path, client())
    assert (result.listed, result.returned, result.sweeps, result.complete) == (4, 8, 2, True)


# A run that never sees everything is not complete and marks nothing as gone.
def test_refresh_list_gives_up_after_max_sweeps(tmp_path):
    from conftest import list_page

    from haveyoursay_builder.api import API_BASE

    entries, _ = small_portal()
    answer = list_page(entries[:2], 0, 1)
    answer["initiativeResultDtoPage"]["totalElements"] = 3
    with responses.RequestsMock() as rsps:
        rsps.get(API_BASE + "/brpapi/searchInitiatives", json=answer)
        result = refresh_list(tmp_path, client(), page_sizes=(100, 90))
    assert (result.listed, result.sweeps, result.complete) == (2, 2, False)
