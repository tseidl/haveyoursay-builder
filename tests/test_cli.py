"""Tests for the command-line interface. HTTP is mocked; waiting is switched off."""

import gzip

import pytest
import responses
from conftest import CANARY, items_for, mock_feedback, mock_portal, small_portal

from haveyoursay_builder.api import API_BASE

from haveyoursay_builder import __version__
from haveyoursay_builder.cli import COMMANDS, HANDLERS, build_parser, main

NOT_YET = sorted(set(COMMANDS) - set(HANDLERS))


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda seconds: None)


# A mock portal that does not insist on every registered answer being used.
def lenient():
    return responses.RequestsMock(assert_all_requests_are_fired=False)


# Run `index` against the small portal into a data folder.
@pytest.fixture
def indexed(tmp_path, capsys):
    entries, details = small_portal()
    with responses.RequestsMock() as rsps:
        mock_portal(rsps, entries, details)
        assert main(["index", "--data-dir", str(tmp_path)]) == 0
    capsys.readouterr()
    return tmp_path


# Write a config file with a fixed selection.
def fixed_config(tmp_path, ids, collect="all", extra=""):
    path = tmp_path / "config.yaml"
    path.write_text(f"data:\n  mode: fixed\n  initiatives: {ids}\n  collect: {collect}\n{extra}", encoding="utf-8")
    return path


# The version flag prints the package version and exits cleanly.
def test_version_flag(capsys):
    with pytest.raises(SystemExit) as exit_info:
        main(["--version"])
    assert exit_info.value.code == 0
    assert __version__ in capsys.readouterr().out


# Planned commands parse, and say plainly that they are not implemented yet.
@pytest.mark.parametrize("command", NOT_YET)
def test_planned_commands_are_announced_as_missing(command, capsys):
    assert build_parser().parse_args([command]).command == command
    assert main([command]) == 2
    assert "not implemented yet" in capsys.readouterr().err


# `init` writes the template once and never overwrites.
def test_init(tmp_path, capsys):
    target = tmp_path / "config.yaml"
    assert main(["init", str(target)]) == 0
    assert "mode: fixed" in target.read_text()
    assert main(["init", str(target)]) == 1
    assert "not overwritten" in capsys.readouterr().err


# `index` builds the catalogue and reports what it did; no staff data reaches disk.
def test_index(tmp_path, capsys):
    entries, details = small_portal()
    with responses.RequestsMock() as rsps:
        mock_portal(rsps, entries, details)
        assert main(["index", "--data-dir", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "List: 4 initiatives (4 new), read 1 time(s)." in out
    assert "Details fetched: 4." in out
    assert "4 initiatives, 8 publications, 3 documents" in out
    for path in (tmp_path / "catalogue").rglob("*.gz"):
        assert CANARY not in gzip.open(path, "rt").read()
    assert (tmp_path / "catalogue" / "sessions.csv").exists()


# `search` without a catalogue explains what to do.
def test_search_without_catalogue(tmp_path, capsys):
    assert main(["search", "data", "--data-dir", str(tmp_path)]) == 1
    assert "haveyoursay index" in capsys.readouterr().err


# `search` prints matching initiatives with their address and publications with feedback.
def test_search(indexed, capsys):
    assert main(["search", "digital", "services", "--data-dir", str(indexed)]) == 0
    out = capsys.readouterr().out
    assert out.index("12417") < out.index("12418")
    assert "/initiatives/12417_en" in out
    assert "questionnaire" in out and "answers published" in out
    assert "shared with 12418" in out


# `build --dry-run` shows the selection and counts a shared questionnaire once.
def test_build_dry_run(indexed, capsys):
    config = fixed_config(indexed, "[12417, 12418]", collect="[questionnaire]")
    with responses.RequestsMock():  # details are fresh: no request is expected
        assert main(["build", str(config), "--dry-run", "--data-dir", str(indexed)]) == 0
    out = capsys.readouterr().out
    assert "Selected 2 initiatives." in out
    assert "1 publications with 2,863 feedback reported, 1 answer tables" in out
    assert "Estimate: 30 requests" in out
    assert "Dry run" in out


# A full build: questionnaire twins, a call for evidence listed by two initiatives, merged
# into a dataset folder; filtering by the DMA finds its questionnaire respondents.
def test_build_collects_into_dataset(indexed, capsys):
    import pandas as pd

    config = fixed_config(indexed, "[12418]", extra=f"output:\n  output_directory: {indexed / 'output'}\n")
    with lenient() as rsps:
        mock_feedback(rsps, 13127, items_for(13127, 120))
        mock_feedback(rsps, 25545, [])
        mock_feedback(rsps, 14000, items_for(14000, 30, first_id=9000))
        assert main(["build", str(config), "--yes", "--data-dir", str(indexed)]) == 0
    out = capsys.readouterr().out
    dataset = indexed / "output" / "have-your-say"
    assert f"Dataset: {dataset}" in out
    feedback = pd.read_parquet(dataset / "feedback.parquet")
    links = pd.read_parquet(dataset / "feedback_initiatives.parquet")
    flat = pd.read_parquet(dataset / "feedback_flat.parquet")
    coverage = pd.read_parquet(dataset / "coverage.parquet").set_index("publication_id")
    assert feedback["feedback_id"].is_unique and feedback["is_organisation"].all()
    questionnaire = set(feedback.loc[feedback["publication_id"] == 13127, "feedback_id"])
    dma = set(links.loc[links["initiative_id"] == 12418, "feedback_id"])
    assert questionnaire <= dma  # held under the DSA's publication, found under the DMA
    assert set(flat.loc[flat["initiative_id"] == 12418, "feedback_id"]) == dma
    assert flat.groupby("feedback_id").size().max() == 2  # once per initiative
    assert (~flat["shared_copy"]).sum() == len(feedback)  # each feedback once without the flag
    assert coverage.loc[25545, "feedback_publication_id"] == 13127
    assert bool(coverage.loc[13127, "complete"]) and bool(coverage.loc[14000, "complete"])
    initiatives = pd.read_parquet(dataset / "initiatives.parquet").set_index("initiative_id")
    assert bool(initiatives.loc[12418, "selected"]) and not bool(initiatives.loc[12417, "selected"])
    text = "\n".join(p.read_text(errors="ignore") for p in dataset.rglob("*.json"))
    assert CANARY not in text and CANARY not in flat.to_json(date_format="iso")


# A dataset only grows: a second build keeps what the first held, even if the portal dropped it.
def test_second_build_keeps_rows(indexed, capsys):
    import pandas as pd

    config = fixed_config(indexed, "[13045]", collect="[written_feedback]",
                          extra=f"output:\n  output_directory: {indexed / 'output'}\n")
    with lenient() as rsps:
        mock_feedback(rsps, 14626, items_for(14626, 40))
        mock_feedback(rsps, 15717, items_for(15717, 10, first_id=7000))
        assert main(["build", str(config), "--yes", "--data-dir", str(indexed)]) == 0
    dataset = indexed / "output" / "have-your-say"
    first = pd.read_parquet(dataset / "feedback.parquet")
    with lenient() as rsps:
        mock_feedback(rsps, 14626, items_for(14626, 40)[5:])  # five feedback gone from the portal
        mock_feedback(rsps, 15717, items_for(15717, 10, first_id=7000))
        assert main(["build", str(config), "--yes", "--data-dir", str(indexed)]) == 0
    second = pd.read_parquet(dataset / "feedback.parquet")
    assert set(first["feedback_id"]) <= set(second["feedback_id"])
    assert (dataset / "previous" / "feedback.parquet").exists()


# A dataset built with an option on cannot be continued with it off.
def test_build_refuses_narrower_privacy(indexed, capsys):
    out_dir = indexed / "output"
    wide = fixed_config(indexed, "[13045]", collect="[written_feedback]",
                        extra=f"privacy:\n  include_rejected: true\noutput:\n  output_directory: {out_dir}\n")
    with lenient() as rsps:
        mock_feedback(rsps, 14626, items_for(14626, 5))
        mock_feedback(rsps, 15717, [])
        assert main(["build", str(wide), "--yes", "--data-dir", str(indexed)]) == 0
    narrow = fixed_config(indexed, "[13045]", collect="[written_feedback]",
                          extra=f"output:\n  output_directory: {out_dir}\n")
    with lenient():
        assert main(["build", str(narrow), "--yes", "--data-dir", str(indexed)]) == 2
    assert "include_rejected" in capsys.readouterr().err


# An id the portal does not know is reported by build.
def test_build_unknown_initiative(indexed, capsys):
    config = fixed_config(indexed, "[99999]")
    entries, details = small_portal()
    with responses.RequestsMock() as rsps:
        mock_portal(rsps, [], {}, missing=[99999])
        assert main(["build", str(config), "--dry-run", "--data-dir", str(indexed)]) == 2
    assert "Not found on the portal: 99999." in capsys.readouterr().err


# A config with mistakes gets readable messages, not a traceback.
def test_build_config_errors(tmp_path, capsys):
    path = tmp_path / "config.yaml"
    path.write_text("data:\n  mode: fixed\n  initiatives: [Data Act]\n  colect: all\n", encoding="utf-8")
    assert main(["build", str(path), "--data-dir", str(tmp_path)]) == 2
    err = capsys.readouterr().err
    assert "data.initiatives" in err and "not an initiative id" in err
    assert "data.colect" in err


# A descriptive build right after `index` plans without fetching details again.
def test_descriptive_dry_run_after_index(indexed, capsys):
    path = indexed / "descriptive.yaml"
    path.write_text("data:\n  mode: descriptive\n  act_types: [PROP_REG]\n  collect: [written_feedback]\n", encoding="utf-8")
    with responses.RequestsMock():  # no request expected
        assert main(["build", str(path), "--dry-run", "--data-dir", str(indexed)]) == 0
    out = capsys.readouterr().out
    assert "Selected 3 initiatives." in out
    assert "Checked the details" not in out


# A second `index` soon after a complete one does not read the list again.
def test_index_skips_fresh_list(indexed, capsys):
    entries, details = small_portal()  # only the open initiative's detail is due again
    with lenient() as rsps:
        mock_portal(rsps, [], {19595: details[19595]})
        assert main(["index", "--data-dir", str(indexed)]) == 0
        assert not any("searchInitiatives" in call.request.url for call in rsps.calls)
    assert "not read again" in capsys.readouterr().out


# `status` summarises a dataset built from the small portal.
def test_status(indexed, capsys):
    config = fixed_config(indexed, "[13045]", collect="[written_feedback]",
                          extra=f"output:\n  output_directory: {indexed / 'output'}\n")
    with lenient() as rsps:
        mock_feedback(rsps, 14626, items_for(14626, 40))
        mock_feedback(rsps, 15717, items_for(15717, 10, first_id=7000))
        assert main(["build", str(config), "--yes", "--data-dir", str(indexed)]) == 0
    capsys.readouterr()
    assert main(["status", str(indexed / "output" / "have-your-say")]) == 0
    out = capsys.readouterr().out
    assert "Privacy options switched on: none" in out
    assert "Publications checked: 2; complete 2" in out
    assert "no files yet" in out


# Written feedback the portal counts but does not list is explained by its campaigns; a
# questionnaire's gap shows as not published. Only the campaigns' numbers are kept, no texts.
def test_build_records_campaigns_and_gaps(indexed, capsys):
    import pandas as pd

    config = fixed_config(indexed, "[13045]", extra=f"output:\n  output_directory: {indexed / 'output'}\n")
    campaigns = {
        "content": [
            {"id": 501, "ordinal": 1, "totalFeedback": 30, "language": "DE", "createdDate": "2021/06/01 10:00:00",
             "status": "PUBLISHED", "feedback": "Wir fordern …", "englishfeedback": "We demand …", "originalFeedbackId": 99},
            {"id": 502, "ordinal": 2, "totalFeedback": 21, "language": "FR", "createdDate": "2021/06/02 10:00:00",
             "status": "PUBLISHED", "feedback": "Nous demandons …", "englishfeedback": None, "originalFeedbackId": 98},
        ],
        "totalPages": 1,
    }
    with lenient() as rsps:
        mock_feedback(rsps, 14626, items_for(14626, 40))  # 91 reported: 51 in campaigns
        mock_feedback(rsps, 14627, items_for(14627, 100, first_id=5000))  # questionnaire, 449 reported
        mock_feedback(rsps, 15717, items_for(15717, 163, first_id=9000))  # no gap
        rsps.get(API_BASE + "/brpapi/allCampaigns", json=campaigns)
        assert main(["build", str(config), "--yes", "--data-dir", str(indexed)]) == 0
        campaign_calls = [c for c in rsps.calls if "allCampaigns" in c.request.url]
    assert len(campaign_calls) == 1 and "publicationId=14626" in campaign_calls[0].request.url
    dataset = indexed / "output" / "have-your-say"
    assert not (dataset / "campaigns.parquet").exists()
    cached = (dataset / "cache" / "campaigns" / "14626.json").read_text()
    assert "We demand" not in cached and "originalFeedbackId" not in cached
    coverage = pd.read_parquet(dataset / "coverage.parquet").set_index("publication_id")
    assert coverage.loc[14626, "in_campaigns"] == 51 and coverage.loc[14626, "not_published"] == 0
    assert coverage.loc[14627, "in_campaigns"] == 0 and coverage.loc[14627, "not_published"] == 349
    assert coverage.loc[15717, "not_published"] == 0


# Build a small dataset of the Data Act's written feedback (40 and 10 feedback).
def built_data_act(indexed):
    config = fixed_config(indexed, "[13045]", collect="[written_feedback]",
                          extra=f"output:\n  output_directory: {indexed / 'output'}\n")
    with lenient() as rsps:
        mock_feedback(rsps, 14626, items_for(14626, 40))
        mock_feedback(rsps, 15717, items_for(15717, 10, first_id=7000))
        assert main(["build", str(config), "--yes", "--data-dir", str(indexed)]) == 0
    return indexed / "output" / "have-your-say"


# The pages read of a publication's feedback list in a mocked run (not counting the one-row check).
def pages_read(rsps, publication_id):
    return sum(1 for call in rsps.calls if f"publicationId={publication_id}" in call.request.url
               and "sort=id%2Casc" in call.request.url)


# An update checks each publication with one request and reads again only those that changed.
def test_update_reads_only_what_changed(indexed, capsys):
    import pandas as pd

    dataset = built_data_act(indexed)
    before = pd.read_parquet(dataset / "feedback.parquet")
    entries, details = small_portal()
    with lenient() as rsps:
        mock_portal(rsps, [], {19595: details[19595]})  # the list is fresh; the open initiative is due
        mock_feedback(rsps, 14626, items_for(14626, 46))  # six new feedback at the end
        mock_feedback(rsps, 15717, items_for(15717, 10, first_id=7000))  # unchanged
        assert main(["update", str(dataset), "--data-dir", str(indexed)]) == 0
        assert pages_read(rsps, 14626) == 1 and pages_read(rsps, 15717) == 0
    out = capsys.readouterr().out
    assert "read again 1" in out
    after = pd.read_parquet(dataset / "feedback.parquet")
    assert set(before["feedback_id"]) < set(after["feedback_id"])
    assert set(after["feedback_id"]) - set(before["feedback_id"]) <= set(range(1040, 1046))
    import json

    updates = json.loads((dataset / "dataset.json").read_text())["updates"]
    assert updates[-1]["read_again"] == 1 and updates[-1]["finished"]


# --recheck reads every publication again.
def test_update_recheck_reads_everything(indexed, capsys):
    dataset = built_data_act(indexed)
    entries, details = small_portal()
    with lenient() as rsps:
        mock_portal(rsps, [], {19595: details[19595]})
        mock_feedback(rsps, 14626, items_for(14626, 40))
        mock_feedback(rsps, 15717, items_for(15717, 10, first_id=7000))
        assert main(["update", str(dataset), "--recheck", "--data-dir", str(indexed)]) == 0
        assert pages_read(rsps, 14626) == 1 and pages_read(rsps, 15717) == 1


# A folder that `build` did not make is refused.
def test_update_needs_a_built_dataset(tmp_path, capsys):
    assert main(["update", str(tmp_path / "nothing"), "--data-dir", str(tmp_path)]) == 2
    assert "not a dataset made by" in capsys.readouterr().err


# An update leaves no progress file when it finishes, and does not start while a build is unfinished.
def test_update_progress_and_unfinished_build(indexed, capsys):
    dataset = built_data_act(indexed)
    entries, details = small_portal()
    with lenient() as rsps:
        mock_portal(rsps, [], {19595: details[19595]})
        mock_feedback(rsps, 14626, items_for(14626, 40))
        mock_feedback(rsps, 15717, items_for(15717, 10, first_id=7000))
        assert main(["update", str(dataset), "--data-dir", str(indexed)]) == 0
    assert not (dataset / "cache" / "update.json").exists()
    (dataset / "cache" / "build.json").write_text("{}")
    assert main(["update", str(dataset), "--data-dir", str(indexed)]) == 2
    assert "build of" in capsys.readouterr().err


# A dataset of two initiatives: the Digital Markets Act (a questionnaire shared with the DSA, held
# under the DSA's publication 13127, and a shared call for evidence) and the Data Act.
def built_two(indexed):
    config = fixed_config(indexed, "[12418, 13045]", extra=f"output:\n  output_directory: {indexed / 'output'}\n")
    with lenient() as rsps:
        mock_feedback(rsps, 13127, items_for(13127, 60))
        mock_feedback(rsps, 25545, [])
        mock_feedback(rsps, 14000, items_for(14000, 30, first_id=9000))
        mock_feedback(rsps, 14626, items_for(14626, 40, first_id=5000))
        mock_feedback(rsps, 14627, items_for(14627, 20, first_id=6000))
        mock_feedback(rsps, 15717, items_for(15717, 10, first_id=7000))
        assert main(["build", str(config), "--yes", "--data-dir", str(indexed)]) == 0
    return indexed / "output" / "have-your-say"


# A subset is cut from a held dataset without any request to the portal.
def test_subset_without_the_portal(indexed, capsys):
    import json

    import pandas as pd

    source = built_two(indexed)
    config = indexed / "subset.yaml"
    config.write_text(f"data:\n  mode: fixed\n  initiatives: [13045]\n  collect: [written_feedback]\n"
                      f"output:\n  output_directory: {indexed / 'output'}\n  dataset_name: data-act\n", encoding="utf-8")
    capsys.readouterr()
    with responses.RequestsMock():  # nothing registered: any request would fail
        assert main(["subset", str(config), "--from", str(source)]) == 0
    target = indexed / "output" / "data-act"
    feedback = pd.read_parquet(target / "feedback.parquet")
    assert set(feedback["publication_id"]) == {14626, 15717}
    attachments = pd.read_parquet(target / "attachments.parquet")
    assert set(attachments["feedback_id"]) <= set(feedback["feedback_id"])
    assert set(pd.read_parquet(target / "feedback_initiatives.parquet")["initiative_id"]) == {13045}
    manifest = json.loads((target / "dataset.json").read_text())
    assert manifest["selections"][0]["data"]["initiatives"] == [13045]
    assert manifest["subset_of"]["dataset"] == "have-your-say"
    assert "Wrote" in capsys.readouterr().out


# Feedback held under a shared questionnaire's twin comes along with the initiative it belongs to.
def test_subset_keeps_shared_questionnaires(indexed):
    import pandas as pd

    source = built_two(indexed)
    config = indexed / "dma.yaml"
    config.write_text(f"data:\n  mode: fixed\n  initiatives: [12418]\n"
                      f"output:\n  output_directory: {indexed / 'output'}\n  dataset_name: dma\n", encoding="utf-8")
    assert main(["subset", str(config), "--from", str(source)]) == 0
    feedback = pd.read_parquet(indexed / "output" / "dma" / "feedback.parquet")
    assert {13127, 14000} <= set(feedback["publication_id"])  # the DSA's questionnaire twin, the shared call


# A subset does not overwrite a dataset, and reports a selection that does not fit.
def test_subset_refusals(indexed, capsys):
    source = built_two(indexed)
    config = indexed / "same.yaml"
    config.write_text(f"data:\n  mode: fixed\n  initiatives: [13045]\n"
                      f"output:\n  output_directory: {indexed / 'output'}\n  dataset_name: have-your-say\n", encoding="utf-8")
    assert main(["subset", str(config), "--from", str(source)]) == 2
    assert "holds a dataset already" in capsys.readouterr().err
    bad = indexed / "bad.yaml"
    bad.write_text(f"data:\n  mode: descriptive\n  topics: [NOT_A_TOPIC]\n"
                   f"output:\n  output_directory: {indexed / 'output'}\n  dataset_name: x\n", encoding="utf-8")
    assert main(["subset", str(bad), "--from", str(source)]) == 2
