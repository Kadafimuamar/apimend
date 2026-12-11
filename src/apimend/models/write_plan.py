"""The write plan: the JSON hand-off from the prepare job to the publish job.

Untrusted input to publish, so every field is strict and every size is capped.
"""

from __future__ import annotations

import re
from pathlib import PurePosixPath, PureWindowsPath
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from apimend.models.delivery import Autonomy
from apimend.models.memory import DigestEntry, Outcome

MAX_PULL_REQUESTS = 2
MAX_ISSUES = 200
MAX_OUTCOME_PATCHES = 500
MAX_FILES = 1000
MAX_TITLE_CHARS = 256
MAX_BODY_CHARS = 65_536
MAX_DIFF_CHARS = 1_000_000

_SHA_RE = re.compile(r"[0-9a-f]{40}")
# `RunState.run_id`: a UUID as 32 lowercase hex digits (`uuid4().hex`).
_RUN_ID_RE = re.compile(r"[0-9a-f]{32}")

Title = Annotated[str, Field(max_length=MAX_TITLE_CHARS)]
Body = Annotated[str, Field(max_length=MAX_BODY_CHARS)]
ChangeIds = Annotated[list[str], Field(max_length=MAX_FILES)]

_STRICT = ConfigDict(extra="forbid", frozen=True)


class PlannedPullRequest(BaseModel):
    model_config = _STRICT

    kind: Literal["migration", "features"]
    branch: str = Field(max_length=MAX_TITLE_CHARS)
    title: Title
    body: Body
    draft: bool
    commit_message: Body
    files: Annotated[list[str], Field(max_length=MAX_FILES)]
    diff: str = Field(max_length=MAX_DIFF_CHARS)
    change_ids: ChangeIds
    actions: dict[str, Literal["pr", "draft_pr"]]


class PlannedIssue(BaseModel):
    model_config = _STRICT

    title: Title
    body: Body
    change_ids: ChangeIds


class OutcomePatch(BaseModel):
    """A `None` outcome strips the outcome of a reopened PR."""

    model_config = _STRICT

    number: int
    outcome: Outcome | None


class PlannedDigest(BaseModel):
    model_config = _STRICT

    entries: list[DigestEntry]
    released: list[str]
    # Applies if the feature PR fails to open.
    fallback_entries: list[DigestEntry] | None


def _check_relative(value: str) -> str:
    if (
        PurePosixPath(value).is_absolute()
        or PureWindowsPath(value).is_absolute()
        or value.startswith(("/", "\\"))
    ):
        raise ValueError("path must be relative")
    if ".." in re.split(r"[\\/]", value):
        raise ValueError("path must not contain '..'")
    return value


class WritePlan(BaseModel):
    model_config = _STRICT

    version: Literal[1]
    repo: str
    workflow_run_id: str | None
    workflow_run_attempt: str | None
    run_id: str
    release_id: str
    base_sha: str
    manifest_ref: str
    manifest_digest: str
    config_path: str | None
    working_directory: str
    autonomy: Autonomy
    pull_requests: Annotated[list[PlannedPullRequest], Field(max_length=MAX_PULL_REQUESTS)]
    issues: Annotated[list[PlannedIssue], Field(max_length=MAX_ISSUES)]
    outcome_patches: Annotated[list[OutcomePatch], Field(max_length=MAX_OUTCOME_PATCHES)]
    digest: PlannedDigest | None
    memory_write: bool
    notes: list[str]

    @field_validator("base_sha")
    @classmethod
    def _sha(cls, value: str) -> str:
        if not _SHA_RE.fullmatch(value):
            raise ValueError("base_sha must be 40 lowercase hex characters")
        return value

    @field_validator("run_id")
    @classmethod
    def _run_id(cls, value: str) -> str:
        if not _RUN_ID_RE.fullmatch(value):
            raise ValueError("run_id must be a UUID as 32 lowercase hex characters")
        return value

    @field_validator("working_directory", "config_path")
    @classmethod
    def _relative(cls, value: str | None) -> str | None:
        return None if value is None else _check_relative(value)
