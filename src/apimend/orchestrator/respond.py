"""`apimend respond`: answer review comments on an open apimend PR (spec §6.1, §6.2).

The event only names the PR. It is acted on only when the commenter is trusted (a
trusted association, not a bot, no reply marker, and write access by the collaborator
permission API) and the PR is an open, labelled apimend PR with a valid meta block, from
this repository, on the branch its meta block names. Anything else is ignored with a log
line and no reply.

Then every unanswered trusted comment on the PR by someone with write access is read
(at most `MAX_CLASSIFIED` go to the classifier): `/apimend fix` commands and
review comments the classifier reads as change requests become one batch for one
revision (`orchestrator/revise.py`) and one deterministic reply, whose marker answers
every comment read. Nothing here writes repo memory or edits the PR itself.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Protocol

from apimend.agents.base import ModelSpec, RunBudget
from apimend.agents.liaison import NO_FIXER_NOTE, error_note, release_mismatch_note, render_reply
from apimend.agents.responder import Classification
from apimend.config import ApimendConfig, ModelRole
from apimend.errors import (
    AgentError,
    BranchMovedError,
    BudgetExceededError,
    GitHubError,
    SandboxError,
    ToolError,
)
from apimend.log import get_logger
from apimend.memory.branch_store import BranchStore
from apimend.memory.store import MemoryStore
from apimend.models import (
    MAX_INSTRUCTION_CHARS,
    MAX_REQUESTS,
    ChangeRequest,
    LearnedRule,
    ReplyMeta,
    ReviewComment,
    RevisionResult,
    RunState,
)
from apimend.orchestrator.github_run import GitHubTarget
from apimend.orchestrator.interface import RevisingFixer
from apimend.orchestrator.pipeline import check_fix_inputs
from apimend.orchestrator.respond_checks import (
    NO_WRITE_ACCESS,
    RespondResult,
    ignored,
    pull_refusal,
    screen_event,
)
from apimend.orchestrator.revise import revise_pr
from apimend.orchestrator.stages import build_stages
from apimend.registry.schema import Manifest
from apimend.tools.checks import find_python
from apimend.tools.github import (
    MAX_REPLY_ANSWERED,
    GitHubClient,
    check_repo_name,
    parse_meta,
    scrub_token,
)
from apimend.tools.openapi_spec import SpecIndex

_log = get_logger("apimend.orchestrator.respond")

FIX_COMMAND = "/apimend fix"
_LOGGED_MESSAGE = 500
# Classifier (model) calls per run, newest comments first; slash commands need none.
MAX_CLASSIFIED = 20
# Errors a revision can meet after the filters passed: they get a reply, not a crash.
_KNOWN_ERRORS = (GitHubError, SandboxError, AgentError, BudgetExceededError)


def parse_fix_command(body: str) -> str | None:
    """The instruction of a `/apimend fix` comment: the rest of the comment after the
    command, which must open its first line (leading whitespace aside). Cut to
    `MAX_INSTRUCTION_CHARS`; may be empty ("re-run the fix"). None for any other body."""
    text = body.lstrip()
    if not text.startswith(FIX_COMMAND):
        return None
    rest = text[len(FIX_COMMAND) :]
    if rest and not rest[0].isspace():
        return None
    return rest.strip()[:MAX_INSTRUCTION_CHARS]


class Classifier(Protocol):
    """`CommentClassifier`'s interface."""

    async def classify(self, comment: ReviewComment) -> Classification: ...


async def collect_requests(
    comments: Sequence[ReviewComment], classifier: Classifier | None
) -> list[ChangeRequest]:
    """The change requests among `comments` (oldest first), the newest `MAX_REQUESTS`.

    A `/apimend fix` comment of any kind is one. Otherwise a review body or inline
    comment goes to the classifier, when there is one, for the newest `MAX_CLASSIFIED`
    such comments; a `change_request` with a non-empty instruction is one. Anything else
    is ignored. Newest first, so no model call is spent on a comment that would be cut.
    Classifier errors propagate."""
    kept: list[ChangeRequest] = []
    classified = 0
    for comment in reversed(comments):
        if len(kept) == MAX_REQUESTS:
            break
        instruction = parse_fix_command(comment.body)
        if (
            instruction is None
            and comment.kind != "comment"
            and classifier is not None
            and classified < MAX_CLASSIFIED
        ):
            classified += 1
            found = await classifier.classify(comment)
            if found.kind == "change_request" and found.instruction.strip():
                instruction = found.instruction.strip()[:MAX_INSTRUCTION_CHARS]
        if instruction is None:
            _log.info("respond.comment_ignored", comment=comment.id, kind=comment.kind)
            continue
        kept.append(
            ChangeRequest(
                comment_ids=[comment.id],
                instruction=instruction,
                path=comment.path,
                line=comment.line,
            )
        )
    kept.reverse()
    return kept


async def _writer(gh: GitHubClient, comment: ReviewComment) -> bool:
    """Whether `comment`'s author has write access. Another commenter's comment is
    dropped (never answered) when they don't."""
    if await gh.has_write_access(comment.author):
        return True
    _log.info("respond.comment_ignored", comment=comment.id, reason="no write access")
    return False


def _cost(budget: RunBudget | None) -> str | None:
    if budget is None:
        return None
    cost = f"${budget.spent:.4f}"
    if budget.unpriced_runs:
        cost += f" ({budget.unpriced_runs} unpriced)"
    return cost


async def _learned_rules(store: MemoryStore, config: ApimendConfig) -> list[LearnedRule]:
    """Repo memory's learned rules, read only. A store that fails to load gives none:
    a revision never depends on memory."""
    if not config.conventions.learn:
        return []
    try:
        snapshot = await store.load()
    except ToolError as exc:
        _log.warning("respond.memory_unreadable", error=str(exc))
        return []
    return snapshot.memory.learned_rules() if snapshot is not None else []


async def respond_github(
    repo: Path,
    manifest: Manifest,
    from_spec: SpecIndex,
    to_spec: Mapping[str, Any],
    *,
    event: Mapping[str, Any],
    config: ApimendConfig,
    target: GitHubTarget,
    python: Path | None = None,
    test_env: Mapping[str, str] | None = None,
    from_document: Mapping[str, Any] | None = None,
    use_llm: bool = True,
    models: Mapping[ModelRole, ModelSpec] | None = None,
    learned_store: MemoryStore | None = None,
) -> RespondResult:
    """Handle one comment event (a GitHub Actions event payload). `models` replaces
    config model resolution (tests); `learned_store` defaults to the `apimend/state`
    branch, read only."""
    check_repo_name(target.repo)
    found = screen_event(event)
    if isinstance(found, RespondResult):
        return found
    async with GitHubClient(
        target.repo, target.token, api_url=target.api_url, transport=target.transport
    ) as gh:
        # The association is only a pre-filter: a MEMBER or COLLABORATOR can be read-only.
        if not await gh.has_write_access(found.author):
            return ignored(NO_WRITE_ACCESS)
        pull = await gh.get_pull(found.pr)
        meta = parse_meta(pull.body)
        refusal = pull_refusal(pull, meta)
        if refusal is not None or meta is None:
            return ignored(refusal or "")
        # Only replies by the PR's author (the identity apimend acts as) answer anything.
        unanswered = await gh.unanswered_comments(pull.number, replier=pull.author)
        # Newest first up to what one reply marker can record: older comments stay
        # unanswered for a later run rather than being acted on without being recorded.
        comments = [c for c in unanswered if await _writer(gh, c)][-MAX_REPLY_ANSWERED:]
        if not comments:
            _log.info("respond.nothing_to_do", reason="no unanswered comments")
            return RespondResult(action="nothing_to_do", reason="no unanswered comments")
        run_id = RunState(repo=repo).run_id
        marker = ReplyMeta(run_id=run_id, answered=[c.id for c in comments])

        async def reply(
            result: RevisionResult,
            requests: Sequence[ChangeRequest],
            reason: str,
            budget: RunBudget | None,
        ) -> RespondResult:
            body = render_reply(result, len(requests), run_id, _cost(budget))
            try:
                reply_id = await gh.post_reply(pull.number, body, marker)
            except GitHubError:
                if result.pushed is None:
                    raise
                # The commit is on the branch but its comments are still unanswered: the
                # next trigger would apply the same instructions again. Try once more.
                _log.warning(
                    "respond.reply_failed_after_push",
                    sha=result.pushed,
                    pr=pull.number,
                    answered=marker.answered,
                )
                reply_id = await gh.post_reply(pull.number, body, marker)
            _log.info("respond.replied", reason=reason, pushed=result.pushed is not None)
            return RespondResult(
                action="replied", reason=reason, reply_id=reply_id, revision=result, budget=budget
            )

        if manifest.release.id != meta.release:
            note = release_mismatch_note(meta.release, manifest.release.id)
            return await reply(RevisionResult(notes=[note]), [], "release mismatch", None)
        checked = check_fix_inputs(manifest, from_spec, to_spec)
        stages = build_stages(
            config,
            from_spec=from_spec,
            to_spec=to_spec,
            python=find_python(repo, python),
            test_env=test_env,
            from_document=from_document,
            use_llm=use_llm,
            models=models,
        )
        requests: list[ChangeRequest] = []
        try:
            requests = await collect_requests(comments, stages.classifier)
            if not requests:
                _log.info("respond.nothing_to_do", reason="no change requests")
                return RespondResult(
                    action="nothing_to_do", reason="no change requests", budget=stages.budget
                )
            if not isinstance(stages.fixer, RevisingFixer):
                result = RevisionResult(notes=[NO_FIXER_NOTE])
                return await reply(result, requests, "no fixer model", stages.budget)
            store = learned_store or BranchStore(gh, run_id=run_id)  # never saved
            revision = await revise_pr(
                repo,
                pull,
                meta,
                checked,
                requests,
                stages=stages,
                target=target,
                learned=await _learned_rules(store, config),
                from_spec=from_spec,
                run_id=run_id,
            )
        except BranchMovedError:
            revision = RevisionResult(moved=True)
        except _KNOWN_ERRORS as exc:
            _log.warning(
                "respond.revision_failed",
                error=type(exc).__name__,
                message=scrub_token(str(exc), target.token)[:_LOGGED_MESSAGE],
            )
            revision = RevisionResult(notes=[error_note(exc)])
        return await reply(revision, requests, "revision", stages.budget)
