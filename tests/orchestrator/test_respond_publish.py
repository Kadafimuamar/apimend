"""S10 PR 3b: publish re-checks a respond plan before it pushes and replies.

Each test builds the plan the respond job would write (a revision made in a worktree at
the PR head, as `revise_pr` does), then hands it to `publish_respond`.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from respond_world import (
    BRANCH,
    CHECKOUT,
    NEW_DOC,
    OLD_DOC,
    World,
    add_comment,
    build_world,
    copy_world,
    event_for,
    git,
    target_for,
)

from apimend.errors import GitHubError, PlanRefused, SandboxError
from apimend.models.review import ReplyMeta
from apimend.models.verification import CheckResult, VerificationReport
from apimend.models.write_plan import MAX_ANSWERED, PlannedReply, PlannedRevision, RespondPlan
from apimend.orchestrator.respond_checks import RespondResult
from apimend.orchestrator.respond_publish import RespondContext, publish_respond
from apimend.orchestrator.revise import revision_message
from apimend.tools import sandbox
from apimend.tools.github import (
    MAX_REPLY_ANSWERED,
    REPLY_MARKER,
    parse_reply_meta,
    render_reply_meta,
)

RUN_ID = "0123456789abcdef0123456789abcdef"
Edit = Callable[[Path], None]


def _doc_edit(repo: Path) -> None:
    path = repo / CHECKOUT
    path.write_text(path.read_text().replace(OLD_DOC, NEW_DOC))


def _write(name: str, text: str) -> Edit:
    def edit(repo: Path) -> None:
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)

    return edit


def _revision(world: World, edit: Edit) -> PlannedRevision:
    async def scenario() -> PlannedRevision:
        async with sandbox.worktree(world.repo, world.head) as wt:
            edit(wt.repo_dir)
            new = await sandbox.run_git(["ls-files", "-z", "--others"], cwd=wt.repo_dir)
            names = [n for n in new.split("\0") if n]
            if names:
                await sandbox.run_git(["add", "-N", "--", *names], cwd=wt.repo_dir)
            diff = await sandbox.diff(wt.repo_dir)
            return PlannedRevision(files=await sandbox.changed_files(wt.repo_dir), diff=diff)

    return asyncio.run(scenario())


def _passed() -> VerificationReport:
    return VerificationReport(
        checks=[
            CheckResult(name=name, status="passed", summary="ok")
            for name in ("secret_guard", "tests", "contract")
        ]
    )


def _plan(
    world: World, *, edit: Edit | None = _doc_edit, **update: Any
) -> tuple[RespondPlan, dict[str, Any]]:
    """The plan for one `/apimend fix` comment, and that comment's event."""
    comment = add_comment(world, "/apimend fix say new charge id")
    plan = RespondPlan(
        version=1,
        kind="respond",
        repo=world.fake.repo,
        workflow_run_id="4242",
        workflow_run_attempt="1",
        run_id=RUN_ID,
        pr=1,
        head_ref=BRANCH,
        head_sha=world.head,
        working_directory=world.subdir or ".",
        answered=[comment["id"]],
        requests=1,
        revision=None if edit is None else _revision(world, edit),
        reply=PlannedReply(verification=_passed(), notes=[], cost=None),
    )
    return plan.model_copy(update=update), event_for(comment)


def _ctx(world: World, event: dict[str, Any], **update: Any) -> RespondContext:
    fields: dict[str, Any] = {
        "repo": world.fake.repo,
        "strict": True,
        "workflow_run_id": "4242",
        "workflow_run_attempt": "1",
        "working_directory": world.subdir or ".",
        "event": event,
    }
    fields.update(update)
    return RespondContext(**fields)


def _publish(world: World, plan: RespondPlan, ctx: RespondContext) -> RespondResult:
    target = target_for(world.fake, world.remote)
    return asyncio.run(publish_respond(plan, target=target, ctx=ctx))


def _refs(world: World) -> str:
    return git(world.bare, "for-each-ref", "--format=%(refname) %(objectname)")


def test_publish_respond_pushes_and_replies(world: World) -> None:
    plan, event = _plan(world)

    result = _publish(world, plan, _ctx(world, event))

    head = world.remote_head()
    assert head != world.head
    assert git(world.bare, "log", "-1", "--format=%P", head) == world.head
    assert git(world.bare, "log", "-1", "--format=%s", head) == revision_message(RUN_ID)
    assert git(world.bare, "diff", "--name-only", world.head, head) == CHECKOUT
    [reply] = world.replies
    assert f"Pushed {head[:7]}" in reply["body"]
    assert parse_reply_meta(reply["body"]) == ReplyMeta(run_id=RUN_ID, answered=plan.answered)
    assert (result.action, result.reason) == ("replied", "revision")
    assert result.revision is not None
    assert result.revision.pushed == head


def test_publish_respond_reply_only(world: World) -> None:
    reply = PlannedReply(verification=None, notes=["x note"], cost=None)
    plan, event = _plan(world, edit=None, reply=reply)
    before = _refs(world)

    result = _publish(world, plan, _ctx(world, event))

    [posted] = world.replies
    assert "x note" in posted["body"]
    assert _refs(world) == before
    assert (result.action, result.reason) == ("replied", "reply")


def test_publish_respond_moved(world: World) -> None:
    plan, event = _plan(world)
    git(world.root, "checkout", "-q", world.head)
    (world.repo / "MOVED.txt").write_text("someone else\n")
    git(world.root, "add", "MOVED.txt")
    git(world.root, "-c", "user.name=t", "-c", "user.email=t@e", "commit", "-qm", "other")
    git(world.root, "push", "-q", str(world.bare), f"HEAD:refs/heads/{BRANCH}")
    moved = world.remote_head()

    result = _publish(world, plan, _ctx(world, event))

    assert world.remote_head() == moved
    [reply] = world.replies
    assert "The branch moved" in reply["body"]
    assert (result.action, result.reason) == ("replied", "branch moved")
    assert result.revision is not None
    assert result.revision.moved


def _other_pr_event(world: World, plan: RespondPlan, ctx: RespondContext) -> Any:
    event = dict(ctx.event)
    event["issue"] = {**event["issue"], "number": 2}
    return plan, _ctx(world, event)


def _read_only(world: World, plan: RespondPlan, ctx: RespondContext) -> Any:
    world.fake.set_permission("alice", "read")
    return plan, ctx


def _closed(world: World, plan: RespondPlan, ctx: RespondContext) -> Any:
    world.fake.close(1, merged=False)
    return plan, ctx


def _no_label(world: World, plan: RespondPlan, ctx: RespondContext) -> Any:
    world.fake.items[0]["labels"] = []
    return plan, ctx


def _plan_update(**update: Any) -> Callable[[World, RespondPlan, RespondContext], Any]:
    def change(world: World, plan: RespondPlan, ctx: RespondContext) -> Any:
        return plan.model_copy(update=update), ctx

    return change


def _ctx_update(**update: Any) -> Callable[[World, RespondPlan, RespondContext], Any]:
    def change(world: World, plan: RespondPlan, ctx: RespondContext) -> Any:
        return plan, _ctx(world, dict(ctx.event), **update)

    return change


def _revision_of(edit: Edit) -> Callable[[World, RespondPlan, RespondContext], Any]:
    def change(world: World, plan: RespondPlan, ctx: RespondContext) -> Any:
        return plan.model_copy(update={"revision": _revision(world, edit)}), ctx

    return change


def _unlisted_file(world: World, plan: RespondPlan, ctx: RespondContext) -> Any:
    def both(repo: Path) -> None:
        _doc_edit(repo)
        _write("tests/test_extra.py", "def test_x() -> None:\n    pass\n")(repo)

    revision = _revision(world, both)
    short = revision.model_copy(update={"files": [CHECKOUT]})
    return plan.model_copy(update={"revision": short}), ctx


def _token(repo: Path) -> None:
    path = repo / "acme_shop" / "acmepay.py"
    text = path.read_text().replace("os.environ['ACMEPAY_API_KEY']", "'sk_live_51HardCodedKey'")
    path.write_text(text)


def _refunds(repo: Path) -> None:
    path = repo / "acme_shop" / "refunds.py"
    path.write_text(path.read_text() + "\n# tidy\n")


_GARBAGE = PlannedRevision(
    files=[CHECKOUT], diff=f"--- a/{CHECKOUT}\n+++ b/{CHECKOUT}\n@@ -1 +1 @@\n-nope\n+nope2\n"
)
_NOTE = PlannedReply(verification=_passed(), notes=[f"see {REPLY_MARKER}"], cost=None)


@pytest.mark.parametrize(
    ("case", "change", "label"),
    [
        ("event for another PR", _other_pr_event, "event"),
        ("read-only commenter", _read_only, "commenter"),
        ("closed PR", _closed, "pull request"),
        ("unlabelled PR", _no_label, "pull request"),
        ("other head branch", _plan_update(head_ref="apimend/other"), "pull request"),
        ("unknown comment", _plan_update(answered=[1, 999]), "comments"),
        ("marker in a note", _plan_update(reply=_NOTE), "markers"),
        ("diff that does not apply", _plan_update(revision=_GARBAGE), "diff"),
        ("file not listed", _unlisted_file, "diff"),
        ("hard-coded token", _revision_of(_token), "secret guard"),
        ("file outside the PR", _revision_of(_refunds), "scope"),
        (
            "conftest",
            _revision_of(
                _write("tests/unit/conftest.py", "def pytest_configure() -> None:\n    pass\n")
            ),
            "scope",
        ),
        ("another repo", _ctx_update(repo="other/repo"), "repo"),
        ("working directory", _ctx_update(working_directory="svc"), "working directory"),
        ("another attempt", _ctx_update(workflow_run_attempt="2"), "workflow run"),
    ],
)
def test_publish_respond_refuses(world: World, case: str, change: Any, label: str) -> None:
    plan, event = _plan(world)
    plan, ctx = change(world, plan, _ctx(world, event))
    head = world.remote_head()
    writes = len(world.fake.writes)

    with pytest.raises(PlanRefused, match=rf"^plan refused \({label}\): "):
        _publish(world, plan, ctx)

    assert len(world.fake.writes) == writes, case
    assert world.remote_head() == head


def test_publish_respond_refuses_comments_answered_meanwhile(world: World) -> None:
    plan, event = _plan(world)
    marker = render_reply_meta(ReplyMeta(run_id="f" * 32, answered=plan.answered))
    world.fake.add_comment(1, f"done\n\n{marker}", author=world.fake.bot_login, user_type="Bot")
    writes = len(world.fake.writes)

    with pytest.raises(PlanRefused, match=r"plan refused \(comments\): .*comment again"):
        _publish(world, plan, _ctx(world, event))

    assert len(world.fake.writes) == writes
    assert world.remote_head() == world.head


def test_publish_respond_scope(world: World) -> None:
    plan, event = _plan(
        world, edit=_write("tests/test_new.py", "def test_n() -> None:\n    pass\n")
    )

    _publish(world, plan, _ctx(world, event))

    assert git(world.bare, "diff", "--name-only", world.head, world.remote_head()) == (
        "tests/test_new.py"
    )


def test_publish_respond_in_a_subdirectory(
    tmp_path_factory: pytest.TempPathFactory, sample_python: Path, tmp_path: Path
) -> None:
    template = build_world(tmp_path_factory.mktemp("svc"), sample_python, subdir="svc")
    world = copy_world(template, tmp_path)
    plan, event = _plan(world)

    _publish(world, plan, _ctx(world, event))

    changed = git(world.bare, "diff", "--name-only", world.head, world.remote_head())
    assert changed == f"svc/{CHECKOUT}"


def test_publish_respond_empty_plan(world: World) -> None:
    plan = RespondPlan(
        version=1,
        kind="respond",
        repo=world.fake.repo,
        workflow_run_id="4242",
        workflow_run_attempt="1",
        run_id=RUN_ID,
        pr=0,
        head_ref="",
        head_sha="",
        working_directory=".",
        answered=[],
        requests=0,
        revision=None,
        reply=None,
    )
    calls = len(world.fake.calls)

    result = _publish(world, plan, _ctx(world, {}))

    assert (result.action, result.reason) == ("nothing_to_do", "nothing to publish")
    assert len(world.fake.calls) == calls


def test_the_plan_cap_matches_the_reply_marker() -> None:
    assert MAX_ANSWERED == MAX_REPLY_ANSWERED


def test_publish_respond_reply_text_from_the_plan_is_inert(world: World) -> None:
    text = "see [docs](https://example.test/x) and @team #12 <b>x</b>"
    reply = PlannedReply(verification=None, notes=[text, "second"], cost=text[:60])
    plan, event = _plan(world, edit=None, reply=reply)

    _publish(world, plan, _ctx(world, event))

    [posted] = world.replies
    body = posted["body"]
    assert "[docs](" not in body
    assert "https://" not in body
    assert "@team" not in body
    assert "#12 " not in body
    assert "<b>" not in body


_SHAPES = (
    "class Square:\n    side = 1\n\n    def area(self) -> int:\n"
    "        a = self.side\n        b = a * a\n        c = b\n        return c\n"
)


def test_publish_respond_with_a_python_diff_driver(world: World) -> None:
    """`*.py diff=python` changes hunk headers: publish must diff the rebuilt commit with
    the same attributes prepare's checkout had."""
    git(world.root, "checkout", "-q", world.head)
    (world.repo / ".gitattributes").write_text("*.py diff=python\n")
    (world.repo / "acme_shop" / "shapes.py").write_text(_SHAPES)
    git(world.root, "add", "-A")
    git(world.root, "-c", "user.name=t", "-c", "user.email=t@e", "commit", "-qm", "shapes")
    git(world.root, "push", "-q", str(world.bare), f"HEAD:refs/heads/{BRANCH}")
    world.head = world.remote_head()
    world.fake.set_pull(1, head_ref=BRANCH, head_sha=world.head, head_repo=world.fake.repo)
    edit = _write("acme_shop/shapes.py", _SHAPES.replace("return c", "return b"))
    plan, event = _plan(world, edit=edit)

    _publish(world, plan, _ctx(world, event))

    assert git(world.bare, "rev-parse", f"{world.remote_head()}^") == world.head


def test_publish_respond_push_error_is_a_reply(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rejected push (a ruleset, a transport error) is answered, as before the split,
    so the comments are not planned again on every trigger."""

    async def rejected(*args: Any, **kwargs: Any) -> None:
        raise GitHubError("push rejected by a ruleset")

    monkeypatch.setattr("apimend.orchestrator.respond_publish.push_commit", rejected)
    plan, event = _plan(world)

    result = _publish(world, plan, _ctx(world, event))

    assert world.remote_head() == world.head
    [reply] = world.replies
    assert "could not finish this revision (GitHubError" in reply["body"]
    assert (result.action, result.reason) == ("replied", "reply")
    assert result.revision is not None
    assert result.revision.pushed is None


def test_publish_respond_scope_failure_is_its_own_refusal(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Failing to find the PR's own files is a scope refusal, not a diff one."""

    async def broken(*args: Any, **kwargs: Any) -> str:
        raise SandboxError("git merge-base failed")

    monkeypatch.setattr(sandbox, "merge_base", broken)
    plan, event = _plan(world)

    with pytest.raises(PlanRefused, match=r"^plan refused \(scope\): git merge-base failed"):
        _publish(world, plan, _ctx(world, event))
    assert world.remote_head() == world.head
    assert world.replies == []
