"""Tests for fetching feedback into the cache. HTTP is mocked; no request reaches the portal."""

import gzip
import json

import pytest
import responses
from conftest import CANARY, items_for, mock_feedback
from haveyoursay_builder.api import API_BASE, BudgetSpent, PortalClient
from haveyoursay_builder.config import PrivacyConfig
from haveyoursay_builder.fetch import (
    Group,
    fetch_group,
    fetch_publication,
    fetch_selection,
    groups_for,
    publication_dir,
    read_items,
    read_record,
)

URL = API_BASE + "/api/allFeedback"
SINCE = "2000-01-01T00:00:00"


# A client that never waits.
def client(max_requests=1000):
    return PortalClient(max_requests=max_requests, sleep=lambda seconds: None)


# A mock portal that does not insist on every registered answer being used.
def lenient():
    return responses.RequestsMock(assert_all_requests_are_fired=False)


# Everything under a folder as text, gzipped files unpacked.
def folder_text(folder):
    parts = []
    for path in folder.rglob("*"):
        if path.suffix == ".gz":
            parts.append(gzip.open(path, "rt").read())
        elif path.is_file():
            parts.append(path.read_text())
    return "\n".join(parts)


# A publication is read page by page; only organisations' published feedback is kept, without
# names; counts say what was returned and left out.
def test_fetch_publication(tmp_path):
    items = items_for(14626, 250)
    with lenient() as rsps:
        mock_feedback(rsps, 14626, items)
        record = fetch_publication(tmp_path, client(), 14626, PrivacyConfig())
    citizens = sum(1 for n in range(250) if n % 3 == 0)
    rejected = sum(1 for n in range(250) if n % 3 and n % 7 == 0)
    assert record["complete"] is True
    assert (record["total_elements"], record["returned"]) == (250, 250)
    assert record["kept"] == 250 - citizens - rejected
    assert record["left_out"] == {"without_organisation": citizens, "rejected": rejected}
    assert record["returned_by_type"]["EU_CITIZEN"] == citizens
    assert record["highest_id"] == 1249
    assert record["feedback_publication_id"] == 14626
    kept = read_items(tmp_path, 14626)
    assert len(kept) == record["kept"] and all(item["organization"] for item in kept)
    assert not (publication_dir(tmp_path, 14626) / "pass.json").exists()
    assert CANARY not in folder_text(tmp_path)


# Rejected organisations' feedback leaves only its id and status, for a later status update.
def test_rejected_feedback_leaves_id_and_status(tmp_path):
    with lenient() as rsps:
        mock_feedback(rsps, 1, items_for(1, 20))
        fetch_publication(tmp_path, client(), 1, PrivacyConfig())
    page = json.loads(gzip.open(publication_dir(tmp_path, 1) / "page-00000.json.gz", "rt").read())
    assert page["rejected"] == [{"id": 1007, "status": "REJECTED"}, {"id": 1014, "status": "REJECTED"}]
    assert all(set(entry) == {"id", "status"} for entry in page["rejected"])


# With the options on, citizens' feedback and names are kept.
def test_fetch_with_options(tmp_path):
    privacy = PrivacyConfig(person_names=True, feedback_without_organisation=True, include_rejected=True)
    with lenient() as rsps:
        mock_feedback(rsps, 2, items_for(2, 30))
        record = fetch_publication(tmp_path, client(), 2, privacy)
    assert record["kept"] == 30 and record["left_out"] == {}
    assert record["privacy"]["person_names"] is True
    assert read_items(tmp_path, 2)[0]["firstName"].startswith("First")


# An interrupted pass continues after checking that the last stored page is unchanged.
def test_resume_after_budget(tmp_path):
    items = items_for(3, 250)
    with lenient() as rsps:
        mock_feedback(rsps, 3, items)
        with pytest.raises(BudgetSpent):
            fetch_publication(tmp_path, client(max_requests=2), 3, PrivacyConfig())
        assert read_record(tmp_path, 3) is None  # not finished
        second = client()
        record = fetch_publication(tmp_path, second, 3, PrivacyConfig())
    assert second.requests == 2  # page 1 again (the check), then page 2
    assert record["complete"] is True and record["restarts"] == 0


# If the last stored page changed (feedback removed earlier in the list), the pass restarts.
def test_resume_restarts_when_page_changed(tmp_path):
    items = items_for(4, 250)
    with lenient() as rsps:
        mock_feedback(rsps, 4, items)
        with pytest.raises(BudgetSpent):
            fetch_publication(tmp_path, client(max_requests=2), 4, PrivacyConfig())
    changed = items[:50] + items[51:]  # one feedback removed from the first page
    with lenient() as rsps:
        mock_feedback(rsps, 4, changed)
        record = fetch_publication(tmp_path, client(), 4, PrivacyConfig())
    assert record["restarts"] == 1
    assert record["complete"] is True and record["returned"] == 249


# A publication the portal refuses (bad request with a message) is recorded, not retried forever.
def test_refused_publication(tmp_path):
    with lenient() as rsps:
        rsps.get(URL, body=b'{"message": "Invalid request"}', status=400)
        record = fetch_publication(tmp_path, client(), 5, PrivacyConfig())
    assert record["complete"] is False
    assert "HTTP 400" in record["refused"]


# Questionnaire twins: the member that returns feedback is read; the other points to it.
def test_twins_point_to_home(tmp_path):
    with lenient() as rsps:
        mock_feedback(rsps, 13127, items_for(13127, 120))
        mock_feedback(rsps, 25545, [])
        home = fetch_group(tmp_path, client(), Group(members=[13127, 25545]), PrivacyConfig(), SINCE)
    assert home == 13127
    pointer = read_record(tmp_path, 25545)
    assert pointer["feedback_publication_id"] == 13127 and pointer["kept"] == 0
    assert read_record(tmp_path, 13127)["returned"] == 120


# The home does not depend on which twin was selected: the lowest id that returns feedback.
def test_home_is_lowest_returning_member(tmp_path):
    with lenient() as rsps:
        mock_feedback(rsps, 100, [])
        mock_feedback(rsps, 200, items_for(200, 10))
        mock_feedback(rsps, 300, [])
        home = fetch_group(tmp_path, client(), Group(members=[100, 200, 300]), PrivacyConfig(), SINCE)
    assert home == 200
    assert read_record(tmp_path, 100)["feedback_publication_id"] == 200
    assert read_record(tmp_path, 300)["feedback_publication_id"] == 200


# A twin that returns different feedback after all is read as well.
def test_twin_with_different_feedback_is_read(tmp_path):
    with lenient() as rsps:
        mock_feedback(rsps, 100, items_for(100, 10))
        mock_feedback(rsps, 200, items_for(200, 5, first_id=5000))
        fetch_group(tmp_path, client(), Group(members=[100, 200]), PrivacyConfig(), SINCE)
    assert read_record(tmp_path, 200)["feedback_publication_id"] == 200
    assert read_record(tmp_path, 200)["returned"] == 5


# Groups come from the catalogue's twin groups, whatever was selected.
def test_groups_for(tmp_path):
    import pandas as pd

    publications = pd.DataFrame(
        {"publication_id": [13127, 25545, 14000, 14626], "twin_group": pd.array([13127, 13127, None, None], dtype="Int64")}
    )
    groups = groups_for([25545, 14626, 14000], publications)
    assert [g.members for g in groups] == [[14000], [14626], [13127, 25545]]


# A selection is fetched once per run; a second call in the same run sends no request.
def test_fetch_selection_once_per_run(tmp_path):
    groups = [Group(members=[7]), Group(members=[8])]
    with lenient() as rsps:
        mock_feedback(rsps, 7, items_for(7, 5))
        mock_feedback(rsps, 8, items_for(8, 5, first_id=2000))
        result = fetch_selection(tmp_path, client(), groups, PrivacyConfig(), since=SINCE)
        again = client()
        fetch_selection(tmp_path, again, groups, PrivacyConfig(), since=SINCE)
    assert result.groups_done == [7, 8]
    assert again.requests == 0


# A twin that the portal refuses (HTTP 400 with a message) counts as returning nothing.
def test_refused_twin_points_to_home(tmp_path):
    from responses import matchers

    with lenient() as rsps:
        mock_feedback(rsps, 100, items_for(100, 10))
        rsps.get(
            API_BASE + "/api/allFeedback",
            body=b'{"code":"bad_request","message":"Invalid request"}',
            status=400,
            match=[matchers.query_param_matcher({"publicationId": "200", "size": "1", "page": "0", "sort": "id,desc"})],
        )
        home = fetch_group(tmp_path, client(), Group(members=[100, 200]), PrivacyConfig(), SINCE)
    assert home == 100
    pointer = read_record(tmp_path, 200)
    assert pointer["feedback_publication_id"] == 100 and "HTTP 400" in pointer["refused"]


# A portal error in one group is recorded; the other groups are still fetched.
def test_failed_group_does_not_stop_the_selection(tmp_path, monkeypatch):
    import haveyoursay_builder.fetch as fetch_module
    from haveyoursay_builder.api import PortalError

    real = fetch_module.fetch_group

    def flaky(dataset, client_, group, *args, **kwargs):
        if group.members == [7]:
            raise PortalError("HTTP 500 on /api/allFeedback", 500)
        return real(dataset, client_, group, *args, **kwargs)

    monkeypatch.setattr(fetch_module, "fetch_group", flaky)
    with lenient() as rsps:
        mock_feedback(rsps, 8, items_for(8, 5))
        result = fetch_selection(tmp_path, client(), [Group(members=[7]), Group(members=[8])], PrivacyConfig(), since=SINCE)
    assert list(result.failed) == [7] and result.groups_done == [8]
