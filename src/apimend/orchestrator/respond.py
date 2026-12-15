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
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Protocol

from apimend.agents.base import ModelSpec, RunBudget
from apimend.agents.liaison import NO_FIXER_NOTE, error_note, release_mismatch_note, too_large_note
from apimend.agents.responder import Classification
from apimend.config import ApimendConfig, ModelRole
from apimend.errors import (
    AgentError,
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
    ReviewComment,
    RevisionResult,
    RunState,
)
from apimend.models.write_plan import (
    MAX_DIFF_CHARS,
    MAX_FILES,
    MAX_NOTE_CHARS,
    MAX_NOTES,
    PlannedReply,
    PlannedRevision,
    RespondPlan,
)
from apimend.orchestrator.github_run import GitHubTarget, checkout_location
from apimend.orchestrator.interface import RevisingFixer
from apimend.orchestrator.pipeline import check_fix_inputs
from apimend.orchestrator.respond_checks import (
    NO_WRITE_ACCESS,
    RespondResult,
    ignored,
    pull_refusal,
    screen_event,
)
from apimend.orchestrator.respond_publish import RespondContext, publish_respond
from apimend.orchestrator.revise import revise_pr
from apimend.orchestrator.stages import build_stages
from apimend.registry.schema import Manifest
from apimend.tools.checks import find_python
from apimend.tools.github import (
    MAX_REPLY_ANSWERED,
    GitHubClient,
    PullInfo,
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


@dataclass(frozen=True)
class PreparedRespond:
    """What `prepare_respond` planned, and the outcome to report: ignored or nothing to
    do (no reply in the plan), or `planned` (a reply, and maybe a revision, that publish
    posts and pushes). It always carries the budget."""

    plan: RespondPlan
    result: RespondResult


def no_reply_plan(
    repo: str,
    *,
    run_id: str,
    working_directory: str,
    workflow_run_id: str | None,
    workflow_run_attempt: str | None,
) -> RespondPlan:
    """The plan of an event that needs no reply (ignored, or nothing to answer): publish
    does nothing with it."""
    return RespondPlan(
        version=1,
        kind="respond",
        repo=repo,
        workflow_run_id=workflow_run_id,
        workflow_run_attempt=workflow_run_attempt,
        run_id=run_id,
        pr=0,
        head_ref="",
        head_sha="",
        working_directory=working_directory,
        answered=[],
        requests=0,
        revision=None,
        reply=None,
    )


async def prepare_respond(
    repo: Path,
    manifest: Manifest,
    from_spec: SpecIndex,
    to_spec: Mapping[str, Any],
    *,
    event: Mapping[str, Any],
    config: ApimendConfig,
    target: GitHubTarget,
    working_directory: str,
    workflow_run_id: str | None = None,
    workflow_run_attempt: str | None = None,
    python: Path | None = None,
    test_env: Mapping[str, str] | None = None,
    from_document: Mapping[str, Any] | None = None,
    use_llm: bool = True,
    models: Mapping[ModelRole, ModelSpec] | None = None,
    learned_store: MemoryStore | None = None,
) -> PreparedRespond:
    """Plan the answer to one comment event (a GitHub Actions event payload): read the
    PR and its comments, revise in a worktree, and return the plan. No GitHub write and
    no push. `models` replaces config model resolution (tests); `learned_store` defaults
    to the `apimend/state` branch, read only."""
    check_repo_name(target.repo)
    run_id = RunState(repo=repo).run_id

    def planned(
        result: RespondResult,
        *,
        pull: PullInfo | None = None,
        answered: Sequence[int] = (),
        requests: int = 0,
        revision: PlannedRevision | None = None,
        reply: PlannedReply | None = None,
    ) -> PreparedRespond:
        if reply is None:
            plan = no_reply_plan(
                target.repo,
                run_id=run_id,
                working_directory=working_directory,
                workflow_run_id=workflow_run_id,
                workflow_run_attempt=workflow_run_attempt,
            )
            return PreparedRespond(plan=plan, result=result)
        plan = RespondPlan(
            version=1,
            kind="respond",
            repo=target.repo,
            workflow_run_id=workflow_run_id,
            workflow_run_attempt=workflow_run_attempt,
            run_id=run_id,
            pr=0 if pull is None else pull.number,
            head_ref="" if pull is None else pull.head_ref,
            head_sha="" if pull is None else pull.head_sha,
            working_directory=working_directory,
            answered=list(answered),
            requests=requests,
            revision=revision,
            reply=reply,
        )
        return PreparedRespond(plan=plan, result=result)

    found = screen_event(event)
    if isinstance(found, RespondResult):
        return planned(found)
    async with GitHubClient(
        target.repo, target.token, api_url=target.api_url, transport=target.transport
    ) as gh:
        # The association is only a pre-filter: a MEMBER or COLLABORATOR can be read-only.
        if not await gh.has_write_access(found.author):
            return planned(ignored(NO_WRITE_ACCESS))
        pull = await gh.get_pull(found.pr)
        meta = parse_meta(pull.body)
        refusal = pull_refusal(pull, meta)
        if refusal is not None or meta is None:
            return planned(ignored(refusal or ""))
        # Only replies by the PR's author (the identity apimend acts as) answer anything.
        unanswered = await gh.unanswered_comments(pull.number, replier=pull.author)
        # Newest first up to what one reply marker can record: older comments stay
        # unanswered for a later run rather than being acted on without being recorded.
        comments = [c for c in unanswered if await _writer(gh, c)][-MAX_REPLY_ANSWERED:]
        if not comments:
            _log.info("respond.nothing_to_do", reason="no unanswered comments")
            return planned(RespondResult(action="nothing_to_do", reason="no unanswered comments"))
        answered = [c.id for c in comments]

        def reply(
            result: RevisionResult,
            requests: Sequence[ChangeRequest],
            reason: str,
            budget: RunBudget | None,
            *,
            head: str = pull.head_sha,
            diff: str | None = None,
        ) -> PreparedRespond:
            notes = [note[:MAX_NOTE_CHARS] for note in result.notes]
            if diff is not None and (len(diff) > MAX_DIFF_CHARS or len(result.files) > MAX_FILES):
                # Over what a plan carries: answered, never a crash with no plan.
                notes.append(too_large_note(len(result.files), len(diff)))
                diff = None
            notes = notes[:MAX_NOTES]
            _log.info("respond.planned", reason=reason, revision=diff is not None)
            return planned(
                RespondResult(action="planned", reason=reason, revision=result, budget=budget),
                pull=pull.model_copy(update={"head_sha": head}),
                answered=answered,
                requests=len(requests),
                revision=None if diff is None else PlannedRevision(files=result.files, diff=diff),
                reply=PlannedReply(
                    verification=result.verification, notes=notes, cost=_cost(budget)
                ),
            )

        if manifest.release.id != meta.release:
            note = release_mismatch_note(meta.release, manifest.release.id)
            return reply(RevisionResult(notes=[note]), [], "release mismatch", None)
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
                return planned(
                    RespondResult(
                        action="nothing_to_do", reason="no change requests", budget=stages.budget
                    )
                )
            if not isinstance(stages.fixer, RevisingFixer):
                result = RevisionResult(notes=[NO_FIXER_NOTE])
                return reply(result, requests, "no fixer model", stages.budget)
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
        except _KNOWN_ERRORS as exc:
            _log.warning(
                "respond.revision_failed",
                error=type(exc).__name__,
                message=scrub_token(str(exc), target.token)[:_LOGGED_MESSAGE],
            )
            return reply(
                RevisionResult(notes=[error_note(exc)]), requests, "revision", stages.budget
            )
        return reply(
            revision.result,
            requests,
            "revision",
            stages.budget,
            head=revision.head,
            diff=revision.diff,
        )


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
    """Handle one comment event in one process: `prepare_respond`, then (when the plan
    has a reply) `publish_respond`, which re-checks the plan and makes the writes."""
    _, working_directory = await checkout_location(repo)
    prepared = await prepare_respond(
        repo,
        manifest,
        from_spec,
        to_spec,
        event=event,
        config=config,
        target=target,
        working_directory=working_directory,
        python=python,
        test_env=test_env,
        from_document=from_document,
        use_llm=use_llm,
        models=models,
        learned_store=learned_store,
    )
    if prepared.plan.reply is None:
        return prepared.result
    ctx = RespondContext(
        repo=target.repo,
        strict=False,
        workflow_run_id=None,
        workflow_run_attempt=None,
        working_directory=working_directory,
        event=event,
    )
    published = await publish_respond(prepared.plan, target=target, ctx=ctx)
    return replace(published, reason=prepared.result.reason, budget=prepared.result.budget)
