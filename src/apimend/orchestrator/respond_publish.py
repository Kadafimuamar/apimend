"""Publish for a respond plan (S10 PR 3b): re-check, then push one commit and reply.

The plan comes from the job that ran the repo's code, so it is untrusted input. Before
any write, publish re-checks, against this job's own inputs and GitHub as it is now:
the workflow run, the working directory, this job's own event (the PR number comes from
it, never from the plan), the commenter's write access, the PR (open, labelled, valid
metadata, not a fork, on its branch), that every comment the reply will mark answered
is still unanswered and by someone with write access, that no reply text carries an
apimend marker, and for a revision: the commit rebuilt from the planned diff on the
fetched head, both secret guards, and the scope (the PR's files and test files, never
`conftest.py`). Then it pushes with a lease on the planned head and posts the reply,
whose body and marker it builds itself. Every refusal is a `PlanRefused`.
"""

from __future__ import annotations

import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from apimend.agents.liaison import error_note, render_reply
from apimend.errors import BranchMovedError, GitHubError, PlanRefused, SandboxError
from apimend.log import get_logger
from apimend.models import ReplyMeta, RevisionResult
from apimend.models.write_plan import PlannedReply, PlannedRevision, RespondPlan
from apimend.orchestrator.publish import check_no_markers, check_run, shown
from apimend.orchestrator.respond_checks import RespondResult, pull_refusal, screen_event
from apimend.orchestrator.revise import revision_message
from apimend.orchestrator.run_types import GitHubTarget
from apimend.tools import sandbox, secret_guard
from apimend.tools.code_search import is_test_file
from apimend.tools.github import (
    GitHubClient,
    PullInfo,
    check_repo_name,
    fetch_refs,
    parse_meta,
    push_commit,
)

_log = get_logger("apimend.orchestrator.respond_publish")


@dataclass(frozen=True)
class RespondContext:
    """What publish trusts, from outside the plan: this job's repository, workflow run,
    `working-directory` input and event payload. `strict` (the CLI, always) adds the
    workflow run check."""

    repo: str
    strict: bool
    workflow_run_id: str | None
    workflow_run_attempt: str | None
    working_directory: str
    event: Mapping[str, Any]


def _prefix(value: str) -> str:
    """A working directory as the path prefix inside the repository that git commands
    take: POSIX form, with `.` and the empty string (the repository root) as ""."""
    norm = PurePosixPath(value).as_posix()
    return "" if norm in (".", "") else norm


async def publish_respond(
    plan: RespondPlan, *, target: GitHubTarget, ctx: RespondContext
) -> RespondResult:
    """Re-check `plan`, then push its revision (if any) and post its reply."""
    check_repo_name(target.repo)
    check_run(
        plan,
        repo=ctx.repo,
        strict=ctx.strict,
        workflow_run_id=ctx.workflow_run_id,
        workflow_run_attempt=ctx.workflow_run_attempt,
    )
    prefix = _prefix(ctx.working_directory)
    if _prefix(plan.working_directory) != prefix:
        raise PlanRefused(
            f"plan refused (working directory): the plan says "
            f"{shown(plan.working_directory)}, this job's is {ctx.working_directory!r}"
        )
    if plan.reply is None:
        _log.info("respond_publish.nothing", reason="nothing to publish")
        return RespondResult(action="nothing_to_do", reason="nothing to publish")
    reply = plan.reply
    _check_text(reply)
    async with GitHubClient(
        target.repo, target.token, api_url=target.api_url, transport=target.transport
    ) as gh:
        pull = await _check_github(plan, ctx, gh)
        result = RevisionResult(
            files=[] if plan.revision is None else list(plan.revision.files),
            verification=reply.verification,
            notes=list(reply.notes),
        )
        if plan.revision is not None:
            result = await _push(plan, plan.revision, pull, prefix, target, result)
        body = render_reply(result, plan.requests, plan.run_id, reply.cost)
        meta = ReplyMeta(run_id=plan.run_id, answered=list(plan.answered))
        try:
            reply_id = await gh.post_reply(plan.pr, body, meta)
        except GitHubError:
            if result.pushed is None:
                raise
            # The commit is on the branch but its comments are still unanswered: the next
            # trigger would apply the same instructions again. Try once more.
            _log.warning(
                "respond.reply_failed_after_push",
                sha=result.pushed,
                pr=plan.pr,
                answered=list(plan.answered),
            )
            reply_id = await gh.post_reply(plan.pr, body, meta)
    _log.info("respond.replied", pushed=result.pushed is not None, moved=result.moved)
    return RespondResult(
        action="replied", reason=_published(result), reply_id=reply_id, revision=result
    )


def _published(result: RevisionResult) -> str:
    """What publish did besides replying: pushed a revision, found the branch moved, or
    only replied (the plan's notes, or a push that failed)."""
    if result.pushed is not None:
        return "revision"
    return "branch moved" if result.moved else "reply"


def _check_text(reply: PlannedReply) -> None:
    """No reply text from the plan may carry an apimend marker."""
    for note in reply.notes:
        check_no_markers(note, "a reply note")
    if reply.cost is not None:
        check_no_markers(reply.cost, "the cost line")
    report = reply.verification
    if report is None:
        return
    for check in report.checks:
        check_no_markers(check.summary, "a check summary")
    for objection in report.objections:
        check_no_markers(objection.model_dump_json(), "a Critic objection")


async def _check_github(plan: RespondPlan, ctx: RespondContext, gh: GitHubClient) -> PullInfo:
    """The event, the commenter, the PR and the comments, read live (GETs only)."""
    event = screen_event(ctx.event)
    if isinstance(event, RespondResult):
        raise PlanRefused(f"plan refused (event): this job's event is ignored: {event.reason}")
    if event.pr != plan.pr:
        raise PlanRefused(
            f"plan refused (event): the plan is for PR #{plan.pr}, this job's event is for "
            f"PR #{event.pr}"
        )
    if not await gh.has_write_access(event.author):
        raise PlanRefused("plan refused (commenter): the commenter has no write access")
    pull = await gh.get_pull(plan.pr)
    refusal = pull_refusal(pull, parse_meta(pull.body))
    if refusal is None and pull.head_ref != plan.head_ref:
        refusal = f"the PR's head branch is not {shown(plan.head_ref)}"
    if refusal is not None:
        raise PlanRefused(f"plan refused (pull request): {refusal}")
    unanswered = await gh.unanswered_comments(plan.pr, replier=pull.author)
    wanted = set(plan.answered)
    live = {c.id for c in unanswered if c.id in wanted and await gh.has_write_access(c.author)}
    missing = [cid for cid in plan.answered if cid not in live]
    if missing:
        raise PlanRefused(
            f"plan refused (comments): {len(missing)} comment(s) the reply would answer "
            "are not unanswered comments by a user with write access on this PR; they may "
            "have been answered by another run; comment again to retry"
        )
    return pull


async def _push(
    plan: RespondPlan,
    revision: PlannedRevision,
    pull: PullInfo,
    prefix: str,
    target: GitHubTarget,
    result: RevisionResult,
) -> RevisionResult:
    """Fetch the PR into a scratch repository, rebuild and check the commit, and push it
    with a lease on the planned head. A fetch failure or a moved branch is a reply, not
    a refusal, as before the split."""
    with tempfile.TemporaryDirectory(prefix="apimend-respond-") as tmp:
        scratch = Path(tmp)
        await sandbox.run_git(["init", "-q"], cwd=scratch)
        # `commit_from_diff` takes its check diff from inside the repo directory; the
        # scratch repository has no checkout, so make it (empty). `prefix` is this job's
        # own input, equal to the plan's, and relative with no `..` (checked above).
        (scratch / prefix).mkdir(parents=True, exist_ok=True)
        try:
            fetched = await fetch_refs(
                scratch,
                repo=target.repo,
                refs=[plan.head_ref, pull.base_ref],
                token=target.token,
                server_url=target.server_url,
            )
        except GitHubError as exc:
            _log.warning("respond_publish.fetch_failed", error=type(exc).__name__)
            return result.model_copy(update={"notes": [*result.notes, error_note(exc)]})
        head = fetched[plan.head_ref]
        if head != plan.head_sha:
            _log.info("respond_publish.moved")
            return result.model_copy(update={"moved": True})
        sha = await _verified_commit(plan, revision, scratch, prefix, fetched[pull.base_ref])
        try:
            await push_commit(
                scratch,
                repo=target.repo,
                branch=plan.head_ref,
                sha=sha,
                expected_sha=plan.head_sha,
                token=target.token,
                server_url=target.server_url,
            )
        except BranchMovedError:
            return result.model_copy(update={"moved": True})
        except GitHubError as exc:
            # A ruleset, a protected branch or the transport: answered, as before the
            # split, so the comments are not planned again on every trigger.
            _log.warning("respond_publish.push_failed", error=type(exc).__name__)
            return result.model_copy(update={"notes": [*result.notes, error_note(exc)]})
    return result.model_copy(update={"pushed": sha})


async def _verified_commit(
    plan: RespondPlan, revision: PlannedRevision, scratch: Path, prefix: str, base_tip: str
) -> str:
    try:
        # The planned diff was taken in a checkout of the head, where its `.gitattributes`
        # applied (a diff driver changes hunk headers): give git the same attributes here.
        # A plan may never change a `.gitattributes` file (`commit_from_diff` refuses it).
        await sandbox.write_attributes(scratch, plan.head_sha)
        sha = await sandbox.commit_from_diff(
            scratch,
            base=plan.head_sha,
            prefix=prefix,
            diff=revision.diff,
            files=revision.files,
            message=revision_message(plan.run_id),
        )
        violations = await secret_guard.find_commit_violations(
            scratch, base=plan.head_sha, head=sha, prefix=prefix, files=revision.files
        )
    except SandboxError as exc:
        raise PlanRefused(f"plan refused (diff): {exc}") from exc
    try:
        merge_base = await sandbox.merge_base(scratch, plan.head_sha, base_tip)
        scope = set(await sandbox.files_between(scratch, merge_base, plan.head_sha, prefix))
    except SandboxError as exc:
        raise PlanRefused(f"plan refused (scope): {exc}") from exc
    violations += secret_guard.find_violations(revision.diff)
    if violations:
        first = violations[0]
        raise PlanRefused(
            f"plan refused (secret guard): the revision fails {len(violations)} check(s), "
            f"first {first.rule} in {shown(first.file)}"
        )
    outside = [
        f
        for f in revision.files
        if PurePosixPath(f).name == "conftest.py" or (f not in scope and not is_test_file(f))
    ]
    if outside:
        raise PlanRefused(
            f"plan refused (scope): {len(outside)} file(s) outside this PR's files and tests, "
            f"first {shown(outside[0])}"
        )
    return sha
