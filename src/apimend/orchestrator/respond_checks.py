"""What `respond` and its publish step both check about a comment event and its PR,
and the result they return (`respond.py` and `respond_publish.py`, without either
importing the other)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from apimend.agents.base import RunBudget
from apimend.log import get_logger
from apimend.models import PRMeta, RespondEvent, RevisionResult
from apimend.tools.github import (
    LABEL,
    REPLY_PREFIX,
    TRUSTED_ASSOCIATIONS,
    PullInfo,
    parse_event,
)

_log = get_logger("apimend.orchestrator.respond")


@dataclass(frozen=True)
class RespondResult:
    action: Literal["ignored", "nothing_to_do", "planned", "replied"]
    reason: str
    reply_id: int | None = None
    revision: RevisionResult | None = None
    budget: RunBudget | None = None


NO_WRITE_ACCESS = "the commenter has no write access"


def _event_refusal(event: RespondEvent | None) -> str | None:
    if event is None:
        return "not a comment or review on a pull request"
    if event.association not in TRUSTED_ASSOCIATIONS:
        return NO_WRITE_ACCESS
    if event.user_type == "Bot":
        return "the commenter is a bot"
    if REPLY_PREFIX in event.body:
        return "the comment carries the apimend reply marker"
    return None


def screen_event(event: Mapping[str, Any]) -> RespondEvent | RespondResult:
    """The comment `event` (a GitHub Actions event payload) names, or the `ignored`
    result when the static filters refuse it: not a new comment or review on a PR, an
    untrusted association, a bot, or a reply marker. Needs no network, so the CLI runs it
    before loading the manifest and specs."""
    found = parse_event(event)
    refusal = _event_refusal(found)
    if refusal is not None or found is None:
        return ignored(refusal or "")
    return found


def pull_refusal(pull: PullInfo, meta: PRMeta | None) -> str | None:
    if pull.state != "open":
        return "the PR is not open"
    if LABEL not in pull.labels:
        return f"the PR has no {LABEL} label"
    if meta is None:
        return "the PR has no valid apimend metadata"
    if not pull.head_repo or pull.head_repo != pull.base_repo:
        return "the PR's head is a fork"
    # Decision 1: re-proposals live on `apimend/<release>-r<N>`, named in the meta block.
    expected = meta.branch or f"apimend/{meta.release}"
    if pull.head_ref != expected:
        return f"the PR's head branch is not {expected}"
    return None


def ignored(reason: str) -> RespondResult:
    _log.info("respond.ignored", reason=reason)
    return RespondResult(action="ignored", reason=reason)
