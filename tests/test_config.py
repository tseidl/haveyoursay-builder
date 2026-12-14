"""Tests for config loading and checking."""

import pytest
import yaml
from pydantic import ValidationError

from haveyoursay_builder.config import FEEDBACK_KINDS, Config, example_config, load_config


# Build a config from a data section and optional other sections.
def make(data, **sections):
    return Config.model_validate({"data": data, **sections})


# The template written by `init` is itself a valid config.
def test_template_is_valid(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(example_config(), encoding="utf-8")
    config = load_config(path)
    assert config.data.mode == "fixed"
    assert config.data.initiatives == [12270, 12417, 13045]
    assert config.data.collect == list(FEEDBACK_KINDS)


# Initiatives can be given as numbers, digit strings or pasted portal addresses.
def test_initiatives_accept_ids_and_addresses():
    url = (
        "https://ec.europa.eu/info/law/better-regulation/have-your-say/initiatives/"
        "13045-Data-Act-amended-rules-on-the-legal-protection-of-databases_en"
    )
    config = make({"mode": "fixed", "initiatives": [12270, "12417", url]})
    assert config.data.initiatives == [12270, 12417, 13045]


# Text that is neither an id nor a portal address is refused with a clear message.
def test_initiatives_reject_other_text():
    with pytest.raises(ValidationError, match="not an initiative id"):
        make({"mode": "fixed", "initiatives": ["Data Act"]})


# `collect` takes "all", a list, or a single kind.
@pytest.mark.parametrize(
    "value, expected",
    [
        ("all", ["written_feedback", "questionnaire"]),
        (["questionnaire"], ["questionnaire"]),
        ("written_feedback", ["written_feedback"]),
    ],
)
def test_collect_forms(value, expected):
    assert make({"mode": "fixed", "initiatives": [1], "collect": value}).data.collect == expected


# An unknown kind of feedback is an error.
def test_collect_rejects_unknown_kind():
    with pytest.raises(ValidationError):
        make({"mode": "fixed", "initiatives": [1], "collect": ["comments"]})


# Fixed mode needs initiatives and takes no filters.
def test_fixed_mode_rules():
    with pytest.raises(ValidationError, match="needs a list of initiatives"):
        make({"mode": "fixed"})
    with pytest.raises(ValidationError, match="takes no filters"):
        make({"mode": "fixed", "initiatives": [1], "topics": ["DIGITAL"]})


# Descriptive mode takes filters and no initiatives; codes are put in capitals.
def test_descriptive_mode_rules():
    config = make({"mode": "descriptive", "topics": ["digital"], "dgs": "cnect", "title_contains": "AI"})
    assert config.data.topics == ["DIGITAL"]
    assert config.data.dgs == ["CNECT"]
    assert config.data.title_contains == ["AI"]
    with pytest.raises(ValidationError, match="not a list of initiatives"):
        make({"mode": "descriptive", "initiatives": [1]})


# A misspelled key is an error, not silently ignored.
def test_misspelled_key_is_an_error():
    with pytest.raises(ValidationError):
        make({"mode": "fixed", "initiative": [1]})
    with pytest.raises(ValidationError):
        make({"mode": "fixed", "initiatives": [1]}, privacy={"person_name": True})


# Politeness and safe folder names are enforced.
def test_processing_and_output_limits():
    with pytest.raises(ValidationError):
        make({"mode": "fixed", "initiatives": [1]}, processing={"request_delay": 0.5})
    with pytest.raises(ValidationError):
        make({"mode": "fixed", "initiatives": [1]}, output={"dataset_name": "../elsewhere"})


# Privacy options are all off unless switched on.
def test_privacy_defaults_off():
    privacy = make({"mode": "fixed", "initiatives": [1]}).privacy
    assert not (privacy.person_names or privacy.feedback_without_organisation or privacy.include_rejected)


# The template file parses as YAML with the five expected sections.
def test_template_sections():
    assert set(yaml.safe_load(example_config())) == {"metadata", "data", "processing", "privacy", "output"}


# "~" in the output folder means the home folder.
def test_output_directory_expands_home():
    from pathlib import Path

    config = make({"mode": "fixed", "initiatives": [1]}, output={"output_directory": "~/data/haveyoursay"})
    assert config.output.output_directory == Path.home() / "data/haveyoursay"
