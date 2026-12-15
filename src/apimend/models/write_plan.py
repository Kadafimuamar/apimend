"""The plans: the JSON hand-off from the prepare job to the publish job. `WritePlan`
comes from `apimend prepare` (a scheduled run), `RespondPlan` from `apimend respond`
(one revision and reply on an apimend PR); `parse_plan` reads either by its `kind`.

Untrusted input to publish, so every field is strict and every size is capped.
"""

from __future__ import annotations

import json
import re
from pathlib import PurePosixPath, PureWindowsPath
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from apimend.models.delivery import Autonomy
from apimend.models.memory import DigestEntry, Outcome
from apimend.models.verification import VerificationReport

MAX_PULL_REQUESTS = 2
MAX_ISSUES = 200
MAX_OUTCOME_PATCHES = 500
MAX_FILES = 1000
MAX_TITLE_CHARS = 256
MAX_BODY_CHARS = 65_536
MAX_DIFF_CHARS = 1_000_000
MAX_NOTES = 50
MAX_NOTE_CHARS = 2000
MAX_COST_CHARS = 64
# One reply marker's `answered` list (`tools/github.MAX_REPLY_ANSWERED`, which `models/`
# cannot import; `tests/orchestrator/test_respond_publish.py` checks the two agree).
MAX_ANSWERED = 100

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
    kind: Literal["run"] = "run"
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


class PlannedRevision(BaseModel):
    """One verified revision: `diff` (relative to the working directory, `sandbox.diff`
    output) and the files it changes."""

    model_config = _STRICT

    files: Annotated[list[str], Field(min_length=1, max_length=MAX_FILES)]
    diff: str = Field(min_length=1, max_length=MAX_DIFF_CHARS)


Note = Annotated[str, Field(max_length=MAX_NOTE_CHARS)]


class PlannedReply(BaseModel):
    """The parts of the reply publish renders; the commit sha and whether the push lost
    its lease are publish's own."""

    model_config = _STRICT

    verification: VerificationReport | None
    notes: Annotated[list[Note], Field(max_length=MAX_NOTES)]
    cost: str | None = Field(max_length=MAX_COST_CHARS)


class RespondPlan(BaseModel):
    """What `apimend respond` planned for one comment event. With no `reply` it is the
    plan of an event that needs nothing (ignored, or nothing unanswered): `pr`,
    `head_ref` and `head_sha` may then be empty, as for an event screened out before
    any PR was read."""

    model_config = _STRICT

    version: Literal[1]
    kind: Literal["respond"]
    repo: str
    workflow_run_id: str | None
    workflow_run_attempt: str | None
    run_id: str
    pr: int = Field(ge=0)
    head_ref: str = Field(max_length=MAX_TITLE_CHARS)
    head_sha: str
    working_directory: str
    answered: Annotated[list[int], Field(max_length=MAX_ANSWERED)]
    requests: int = Field(ge=0)
    revision: PlannedRevision | None
    reply: PlannedReply | None

    @field_validator("run_id")
    @classmethod
    def _run_id(cls, value: str) -> str:
        if not _RUN_ID_RE.fullmatch(value):
            raise ValueError("run_id must be a UUID as 32 lowercase hex characters")
        return value

    @field_validator("head_sha")
    @classmethod
    def _sha(cls, value: str) -> str:
        if value and not _SHA_RE.fullmatch(value):
            raise ValueError("head_sha must be 40 lowercase hex characters")
        return value

    @field_validator("working_directory")
    @classmethod
    def _relative(cls, value: str) -> str:
        return _check_relative(value)

    @model_validator(mode="after")
    def _consistent(self) -> RespondPlan:
        if len(set(self.answered)) != len(self.answered):
            raise ValueError("answered lists a comment id twice")
        if self.requests > len(self.answered):
            raise ValueError("more requests than answered comments")
        if self.reply is None:
            if self.revision is not None or self.answered:
                raise ValueError("a plan with no reply has no revision and answers nothing")
            return self
        if self.pr < 1 or not self.head_ref or not self.head_sha:
            raise ValueError("a plan with a reply names its PR, head branch and head sha")
        if self.revision is not None:
            report = self.reply.verification
            if report is None or not report.passed:
                raise ValueError("a revision is planned only when its verification passed")
            if self.requests == 0:
                raise ValueError("a revision answers at least one request")
        return self


def parse_plan(text: str) -> WritePlan | RespondPlan:
    """The plan in `text` (JSON), a `RespondPlan` if its `kind` is "respond", else a
    `WritePlan` (whose `kind` defaults to "run" and refuses any other value). Anything
    invalid, malformed JSON included, raises `ValidationError`."""
    try:
        data: object = json.loads(text)
    except ValueError:
        return WritePlan.model_validate_json(text)  # raises the ValidationError
    if isinstance(data, dict) and data.get("kind") == "respond":  # pyright: ignore[reportUnknownMemberType]
        return RespondPlan.model_validate_json(text)
    return WritePlan.model_validate_json(text)
