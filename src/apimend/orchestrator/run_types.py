"""The GitHub run's target and result, shared by prepare (`github_run.py`) and publish
(`publish.py`) without either importing the other."""

from __future__ import annotations

from dataclasses import dataclass, field

import httpx

from apimend.agents.base import RunBudget
from apimend.models import Decision, Delivery, RunState
from apimend.models.memory import DigestIssue
from apimend.tools.github import CreatedItem


@dataclass(frozen=True)
class GitHubTarget:
    repo: str  # OWNER/NAME
    token: str = field(repr=False)
    api_url: str = "https://api.github.com"
    server_url: str = "https://github.com"
    transport: httpx.AsyncBaseTransport | None = field(default=None, repr=False)


@dataclass(frozen=True)
class RunResult:
    state: RunState
    release_id: str
    opened: list[tuple[Delivery, CreatedItem]] = field(
        default_factory=list[tuple[Delivery, CreatedItem]]
    )
    duplicates: dict[str, str] = field(default_factory=dict[str, str])  # change id -> URL
    branch: str | None = None  # pushed branch, when a PR was opened
    budget: RunBudget | None = None  # the run's LLM spend, when a model ran
    notes: list[str] = field(default_factory=list[str])  # memory notes, also in state.notes
    digest: DigestIssue | None = None  # the digest issue after the run, when one counts
    feature_decisions: list[Decision] = field(default_factory=list[Decision])
    feature_branch: str | None = None  # pushed feature branch, when a feature PR was opened
