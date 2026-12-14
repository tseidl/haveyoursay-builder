"""Strict configuration models and YAML loading."""

from __future__ import annotations

import re
from datetime import date
from importlib.resources import files
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

# The kinds of feedback a config can ask for; "all" in a config means both.
FEEDBACK_KINDS = ("written_feedback", "questionnaire")
# An initiative id inside a portal address, e.g. ".../initiatives/13045-Data-Act_en".
INITIATIVE_URL = re.compile(r"/initiatives/(\d+)")


class StrictModel(BaseModel):
    """Base model that rejects misspelled or misplaced keys."""

    model_config = ConfigDict(extra="forbid")


class MetadataConfig(StrictModel):
    """Free-text description of the dataset, copied into its manifest."""

    project_name: str = ""
    author: str = ""
    description: str = ""


class DataConfig(StrictModel):
    """What to collect: chosen initiatives (fixed) or everything matching filters (descriptive)."""

    mode: Literal["fixed", "descriptive"]
    initiatives: list[int] = Field(default_factory=list)
    topics: list[str] = Field(default_factory=list)
    act_types: list[str] = Field(default_factory=list)
    dgs: list[str] = Field(default_factory=list)
    published_from: date | None = None
    published_to: date | None = None
    title_contains: list[str] = Field(default_factory=list)
    collect: list[Literal["written_feedback", "questionnaire"]] = Field(
        default_factory=lambda: list(FEEDBACK_KINDS)
    )
    max_feedback_per_publication: int | None = Field(default=None, gt=0)

    # Accept initiative ids as numbers or as portal addresses pasted as they are.
    @field_validator("initiatives", mode="before")
    @classmethod
    def parse_initiatives(cls, values: object) -> object:
        if values is None:
            return []
        if not isinstance(values, list):
            values = [values]
        parsed = []
        for value in values:
            if isinstance(value, str) and not value.strip().isdigit():
                match = INITIATIVE_URL.search(value)
                if match is None:
                    raise ValueError(f"not an initiative id or portal address: {value!r}")
                value = match.group(1)
            parsed.append(int(value))
        return parsed

    # Codes are compared in capitals, as the portal writes them.
    @field_validator("topics", "act_types", "dgs", mode="before")
    @classmethod
    def upper_case_codes(cls, values: object) -> object:
        if values is None:
            return []
        if isinstance(values, str):
            values = [values]
        return [str(value).strip().upper() for value in values]

    # A single title fragment may be given without list brackets.
    @field_validator("title_contains", mode="before")
    @classmethod
    def listify_title_fragments(cls, values: object) -> object:
        if values is None:
            return []
        return [values] if isinstance(values, str) else values

    # "all" (the default) means every kind of feedback.
    @field_validator("collect", mode="before")
    @classmethod
    def expand_all(cls, values: object) -> object:
        if values is None or values == "all" or values == ["all"]:
            return list(FEEDBACK_KINDS)
        return [values] if isinstance(values, str) else values

    # Fixed mode names initiatives and nothing else; descriptive mode uses filters only.
    @model_validator(mode="after")
    def check_mode(self) -> "DataConfig":
        filters = {
            "topics": self.topics,
            "act_types": self.act_types,
            "dgs": self.dgs,
            "published_from": self.published_from,
            "published_to": self.published_to,
            "title_contains": self.title_contains,
        }
        used = [name for name, value in filters.items() if value]
        if self.mode == "fixed":
            if not self.initiatives:
                raise ValueError("mode fixed needs a list of initiatives")
            if used:
                raise ValueError(f"mode fixed takes no filters, found: {', '.join(used)}")
        if self.mode == "descriptive" and self.initiatives:
            raise ValueError("mode descriptive takes filters, not a list of initiatives")
        if self.published_from and self.published_to and self.published_from > self.published_to:
            raise ValueError("published_from must be on or before published_to")
        if not self.collect:
            raise ValueError("collect must name at least one kind of feedback, or be 'all'")
        return self


class ProcessingConfig(StrictModel):
    """How to collect: politeness towards the portal and optional later stages."""

    request_delay: float = Field(default=1.0, ge=1.0)
    requests_per_session: int = Field(default=500, gt=0)
    download_attachments: bool = False
    extract_text: bool = False
    ocr: Literal["rapidocr", "ocria-nano", "none"] = "rapidocr"

    # `ocr: false` or `true` as in earlier configs: no recognition, or the default tool.
    @field_validator("ocr", mode="before")
    @classmethod
    def ocr_tool(cls, value):
        if value is False:
            return "none"
        if value is True:
            return "rapidocr"
        return value


class PrivacyConfig(StrictModel):
    """What is kept beyond organisations' feedback; everything is off by default."""

    person_names: bool = False
    feedback_without_organisation: bool = False
    include_rejected: bool = False


class OutputConfig(StrictModel):
    """Where the dataset is written."""

    output_directory: Path = Path("./output")
    dataset_name: str = "have-your-say"

    # "~" in a path means the home folder, as in a terminal.
    @field_validator("output_directory")
    @classmethod
    def expand_home(cls, value: Path) -> Path:
        return value.expanduser()

    # The dataset name becomes a folder name, so keep it to safe characters.
    @field_validator("dataset_name")
    @classmethod
    def check_dataset_name(cls, value: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", value):
            raise ValueError("dataset_name may contain letters, digits, '.', '_' and '-' only")
        return value


class Config(StrictModel):
    """A whole config file."""

    metadata: MetadataConfig = Field(default_factory=MetadataConfig)
    data: DataConfig
    processing: ProcessingConfig = Field(default_factory=ProcessingConfig)
    privacy: PrivacyConfig = Field(default_factory=PrivacyConfig)
    output: OutputConfig = Field(default_factory=OutputConfig)


# Read and check a YAML config file.
def load_config(path: Path) -> Config:
    with path.open(encoding="utf-8") as handle:
        raw = yaml.safe_load(handle) or {}
    return Config.model_validate(raw)


# The commented template that `haveyoursay init` writes.
def example_config() -> str:
    return files("haveyoursay_builder").joinpath("example-config.yaml").read_text(encoding="utf-8")
