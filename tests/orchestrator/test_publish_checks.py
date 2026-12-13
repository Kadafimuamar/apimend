"""Publish's re-checks of an untrusted write plan (spec: "Publish (job 2)")."""

from __future__ import annotations

import asyncio
import shutil
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from github_fake import API_URL, FakeGitHub

from apimend.config import ApimendConfig
from apimend.errors import ConfigError, PlanRefused, ToolError
from apimend.models.delivery import Autonomy
from apimend.models.write_plan import PlannedIssue, PlannedPullRequest, WritePlan
from apimend.orchestrator.publish import (
    PublishContext,
    PublishInputs,
    check_plan,
    manifest_digest,
    planned_draft,
)
from apimend.registry.loader import load_manifest
from apimend.registry.schema import Manifest
from apimend.tools.github import GitHubClient
from apimend.tools.sandbox import run_git

ROOT = Path(__file__).resolve().parents[2]
MANIFEST_FILE = ROOT / "src/apimend/registry/providers/acmepay/acmepay-2026-11-01.yaml"
MANIFEST_ID = "acmepay/acmepay-2026-11-01"
MANIFEST = load_manifest(MANIFEST_FILE)
RELEASE = "acmepay-2026-11-01"
CHANGE = "acmepay/2026-11-01/charges-source-renamed"
WEBHOOK_CHANGE = "acmepay/2026-11-01/webhook-charge-source-renamed"
BRANCH = f"apimend/{RELEASE}"
REPO = "acme/shop"
RUN_ID = "0123456789abcdef0123456789abcdef"
# The commit `_init_checkout` makes: empty, with a fixed identity, dates and message.
BASE = "2c8a1ec558a15120acdbfe3a21367d6e605a7edf"
_GIT_ID = ("-c", "user.name=apimend-test", "-c", "user.email=test@apimend.invalid")
_GIT_DATES = {
    "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z",
    "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z",
}


def _git(repo: Path, *args: str) -> str:
    return asyncio.run(run_git([*_GIT_ID, *args], cwd=repo, env=_GIT_DATES)).strip()


def _init_checkout(checkout: Path) -> None:
    """A git checkout at `BASE`, once; files tests add stay untracked."""
    checkout.mkdir(parents=True, exist_ok=True)
    if (checkout / ".git").exists():
        return
    _git(checkout, "init", "-q")
    _git(checkout, "-c", "commit.gpgsign=false", "commit", "-q", "--allow-empty", "-m", "base")
    assert _git(checkout, "rev-parse", "HEAD") == BASE


def _pr(**overrides: Any) -> PlannedPullRequest:
    fields: dict[str, Any] = {
        "kind": "migration",
        "branch": BRANCH,
        "title": "Migrate",
        "body": "body",
        "draft": False,
        "commit_message": "fix: migrate",
        "files": ["app.py"],
        "diff": "",
        "change_ids": [CHANGE],
        "actions": {CHANGE: "pr"},
    }
    fields.update(overrides)
    return PlannedPullRequest(**fields)


def _plan(**overrides: Any) -> WritePlan:
    fields: dict[str, Any] = {
        "version": 1,
        "repo": REPO,
        "workflow_run_id": "7",
        "workflow_run_attempt": "1",
        "run_id": RUN_ID,
        "release_id": RELEASE,
        "base_sha": BASE,
        "manifest_ref": MANIFEST_ID,
        "manifest_digest": manifest_digest(MANIFEST),
        "config_path": None,
        "working_directory": ".",
        "autonomy": "pr",
        "pull_requests": [_pr()],
        "issues": [],
        "outcome_patches": [],
        "digest": None,
        "memory_write": False,
        "notes": [],
    }
    fields.update(overrides)
    return WritePlan(**fields)


def _ctx(checkout: Path, *, strict: bool = True, **overrides: Any) -> PublishContext:
    _init_checkout(checkout)
    fields: dict[str, Any] = {
        "repo": REPO,
        "checkout": checkout,
        "strict": strict,
        "workflow_run_id": "7",
        "workflow_run_attempt": "1",
        "working_directory": ".",
        "config_path": None,
        "manifest_input": MANIFEST_ID,
        "expected_base": BASE,
        "registry_dir": None,
    }
    fields.update(overrides)
    return PublishContext(**fields)


def _fake(status: str | None = "identical") -> FakeGitHub:
    fake = FakeGitHub(repo=REPO)
    if status is not None:
        fake.set_compare(BASE, "main", status)
    return fake


def _check(plan: WritePlan, ctx: PublishContext, fake: FakeGitHub) -> PublishInputs:
    async def go() -> PublishInputs:
        async with GitHubClient(REPO, "t", api_url=API_URL, transport=fake.transport) as gh:
            return await check_plan(plan, ctx, gh)

    return asyncio.run(go())


def _refused(plan: WritePlan, ctx: PublishContext, fake: FakeGitHub, check: str) -> str:
    with pytest.raises(PlanRefused) as info:
        _check(plan, ctx, fake)
    message = str(info.value)
    assert f"plan refused ({check}):" in message
    assert not fake.writes
    return message


def test_plan_refused_is_a_tool_error() -> None:
    assert issubclass(PlanRefused, ToolError)


# --- check 1: repo and workflow run ----------------------------------------------


def test_check_plan_refuses_another_repo(tmp_path: Path) -> None:
    fake = _fake()
    _refused(_plan(repo="evil/shop"), _ctx(tmp_path), fake, "repo")
    assert fake.calls == []


@pytest.mark.parametrize(
    ("run_id", "attempt"),
    [("8", "1"), ("7", "2"), (None, "1"), ("7", None)],
)
def test_check_plan_refuses_another_workflow_run(
    tmp_path: Path, run_id: str | None, attempt: str | None
) -> None:
    fake = _fake()
    plan = _plan(workflow_run_id=run_id, workflow_run_attempt=attempt)
    _refused(plan, _ctx(tmp_path), fake, "workflow run")
    assert fake.calls == []


def test_check_plan_refuses_a_strict_context_without_a_workflow_run(tmp_path: Path) -> None:
    plan = _plan(workflow_run_id=None, workflow_run_attempt=None)
    ctx = _ctx(tmp_path, workflow_run_id=None, workflow_run_attempt=None)
    _refused(plan, ctx, _fake(), "workflow run")


# --- check 2: base_sha on the default branch (Review Focus 2) ----------------------


@pytest.mark.parametrize("status", ["ahead", "identical"])
def test_check_plan_accepts_a_base_behind_the_default_branch(tmp_path: Path, status: str) -> None:
    fake = _fake(status)
    inputs = _check(_plan(), _ctx(tmp_path), fake)
    assert inputs.manifest == MANIFEST
    assert [(c.method, c.path) for c in fake.calls] == [
        ("GET", f"/repos/{REPO}"),
        ("GET", f"/repos/{REPO}/compare/{BASE}...main"),
    ]


@pytest.mark.parametrize("status", ["diverged", "behind"])
def test_check_plan_refuses_a_base_not_on_the_default_branch(tmp_path: Path, status: str) -> None:
    message = _refused(_plan(), _ctx(tmp_path), _fake(status), "base commit")
    assert status in message


def test_check_plan_refuses_a_base_github_does_not_know(tmp_path: Path) -> None:
    _refused(_plan(), _ctx(tmp_path), _fake(None), "base commit")


# --- check 3: manifest and config ----------------------------------------------------


def test_check_plan_refuses_a_manifest_digest_mismatch(tmp_path: Path) -> None:
    plan = _plan(manifest_digest="sha256:" + "0" * 64)
    _refused(plan, _ctx(tmp_path), _fake(), "manifest digest")


def test_check_plan_refuses_a_release_other_than_the_manifests(tmp_path: Path) -> None:
    _refused(_plan(release_id="acmepay-2027-03-01"), _ctx(tmp_path), _fake(), "manifest")


def test_check_plan_loads_a_manifest_path_from_the_working_directory(tmp_path: Path) -> None:
    (tmp_path / "svc" / "ops").mkdir(parents=True)
    shutil.copy(MANIFEST_FILE, tmp_path / "svc" / "ops" / "m.yaml")
    plan = _plan(manifest_ref="ops/m.yaml", working_directory="svc")
    ctx = _ctx(tmp_path, working_directory="svc", manifest_input="svc/ops/m.yaml")
    inputs = _check(plan, ctx, _fake())
    assert inputs.manifest == MANIFEST
    assert inputs.repo_dir == (tmp_path / "svc").resolve()
    assert inputs.prefix == "svc"


def test_check_plan_refuses_a_manifest_other_than_the_jobs_input(tmp_path: Path) -> None:
    """Publish loads the manifest its own input names. A plan naming another one, even
    a real manifest in the checkout or the registry, is refused."""
    shutil.copy(MANIFEST_FILE, tmp_path / "m.yaml")
    plan = _plan(manifest_ref="m.yaml")
    assert _check(plan, _ctx(tmp_path, manifest_input="m.yaml"), _fake()).manifest == MANIFEST
    assert _check(plan, _ctx(tmp_path, manifest_input="./m.yaml"), _fake()).manifest == MANIFEST

    message = _refused(plan, _ctx(tmp_path), _fake(), "manifest")  # the job names the id
    assert repr(MANIFEST_ID) in message
    _refused(_plan(), _ctx(tmp_path, manifest_input="m.yaml"), _fake(), "manifest")
    _refused(_plan(), _ctx(tmp_path, manifest_input="acmepay/nope"), _fake(), "manifest input")


def test_check_plan_needs_the_jobs_manifest_input_when_strict(tmp_path: Path) -> None:
    message = _refused(_plan(), _ctx(tmp_path, manifest_input=None), _fake(), "manifest")
    assert "no manifest input" in message
    lax = _ctx(tmp_path, strict=False, manifest_input=None)
    assert _check(_plan(), lax, _fake(None)).manifest == MANIFEST


@pytest.mark.parametrize("kind", ["parent", "absolute", "symlink"])
def test_check_plan_refuses_a_manifest_path_outside_the_checkout(tmp_path: Path, kind: str) -> None:
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    outside = tmp_path / "outside.yaml"
    shutil.copy(MANIFEST_FILE, outside)
    if kind == "parent":
        ref = "../outside.yaml"
    elif kind == "absolute":
        ref = str(outside)
    else:
        (checkout / "m.yaml").symlink_to(outside)
        ref = "m.yaml"
    _refused(_plan(manifest_ref=ref), _ctx(checkout), _fake(), "manifest path")


def test_check_plan_refuses_an_unknown_manifest_ref(tmp_path: Path) -> None:
    _refused(_plan(manifest_ref="acmepay/nope"), _ctx(tmp_path), _fake(), "manifest")


def test_check_plan_reads_registry_ids_from_the_registry_dir(tmp_path: Path) -> None:
    registry = tmp_path / "registry"
    (registry / "acmepay").mkdir(parents=True)
    shutil.copy(MANIFEST_FILE, registry / "acmepay" / "acmepay-2026-11-01.yaml")
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    inputs = _check(_plan(), _ctx(checkout, registry_dir=registry), _fake())
    assert inputs.manifest == MANIFEST
    empty = tmp_path / "empty"
    empty.mkdir()
    _refused(_plan(), _ctx(checkout, registry_dir=empty), _fake(), "manifest")


def test_check_plan_compares_the_digest_of_an_in_process_manifest(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path, strict=False, manifest=MANIFEST, config=ApimendConfig(autonomy="pr"))
    plan = _plan(manifest_ref="not/a-real-ref")
    inputs = _check(plan, ctx, _fake(None))
    assert inputs.manifest is MANIFEST
    assert inputs.config.autonomy == "pr"
    _refused(_plan(manifest_digest="sha256:x"), ctx, _fake(None), "manifest digest")


def test_check_plan_loads_the_config_path_or_the_working_directorys_config(
    tmp_path: Path,
) -> None:
    (tmp_path / "svc").mkdir()
    (tmp_path / "svc" / ".apimend.yml").write_text("autonomy: report\n")
    (tmp_path / "ci.yml").write_text("autonomy: pr\n")
    svc = _ctx(tmp_path, working_directory="svc")
    found = _check(_plan(working_directory="svc"), svc, _fake())
    assert found.config.autonomy == "report"
    ci = _ctx(tmp_path, working_directory="svc", config_path="ci.yml")
    explicit = _check(_plan(working_directory="svc", config_path="ci.yml"), ci, _fake())
    assert explicit.config.autonomy == "pr"
    default = _check(_plan(), _ctx(tmp_path), _fake())
    assert default.config == ApimendConfig()


def test_check_plan_refuses_a_config_path_outside_the_checkout(tmp_path: Path) -> None:
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (tmp_path / "outside.yml").write_text("autonomy: pr\n")
    (checkout / "ci.yml").symlink_to(tmp_path / "outside.yml")
    ctx = _ctx(checkout, config_path="ci.yml")
    _refused(_plan(config_path="ci.yml"), ctx, _fake(), "config path")
    (checkout / ".apimend.yml").symlink_to(tmp_path / "outside.yml")
    _refused(_plan(), _ctx(checkout), _fake(), "config path")


def test_check_plan_refuses_a_working_directory_outside_the_checkout(tmp_path: Path) -> None:
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (tmp_path / "elsewhere").mkdir()
    (checkout / "svc").symlink_to(tmp_path / "elsewhere")
    for wd in ("svc", "missing"):
        ctx = _ctx(checkout, working_directory=wd)
        _refused(_plan(working_directory=wd), ctx, _fake(), "working directory")


# --- check 4: branches ---------------------------------------------------------------


@pytest.mark.parametrize(
    "branch",
    ["main", "apimend/other-release", f"apimend/{RELEASE}/x", f"refs/heads/apimend/{RELEASE}"],
)
def test_check_plan_refuses_a_branch_outside_the_pattern(tmp_path: Path, branch: str) -> None:
    plan = _plan(pull_requests=[_pr(branch=branch)])
    _refused(plan, _ctx(tmp_path), _fake(), "branch")


@pytest.mark.parametrize("suffix", ["", "-features", "-r2", "-features-r12"])
def test_check_plan_accepts_the_branch_pattern(tmp_path: Path, suffix: str) -> None:
    plan = _plan(pull_requests=[_pr(branch=f"{BRANCH}{suffix}")])
    _check(plan, _ctx(tmp_path), _fake())


def test_check_plan_refuses_two_prs_on_one_branch(tmp_path: Path) -> None:
    plan = _plan(pull_requests=[_pr(), _pr(kind="features")])
    _refused(plan, _ctx(tmp_path), _fake(), "branch")


# --- check 5: change ids -------------------------------------------------------------


def test_check_plan_refuses_an_unknown_change_id(tmp_path: Path) -> None:
    unknown = "acmepay/2026-11-01/not-in-the-manifest"
    for plan in (
        _plan(pull_requests=[_pr(change_ids=[CHANGE, unknown])]),
        _plan(pull_requests=[_pr(actions={CHANGE: "pr", unknown: "pr"})]),
        _plan(issues=[PlannedIssue(title="t", body="b", change_ids=[unknown])]),
    ):
        _refused(plan, _ctx(tmp_path), _fake(), "change ids")


def test_check_plan_refuses_a_change_id_delivered_twice(tmp_path: Path) -> None:
    issue = PlannedIssue(title="t", body="b", change_ids=[CHANGE])
    for plan in (
        _plan(issues=[issue]),  # in the PR and in an issue
        _plan(pull_requests=[], issues=[issue, issue]),
        _plan(pull_requests=[_pr(change_ids=[CHANGE, CHANGE])]),
    ):
        message = _refused(plan, _ctx(tmp_path), _fake(), "change ids")
        assert f"delivered more than once (one PR or issue each): {CHANGE!r}" in message


def test_check_plan_refuses_more_issues_than_changes(tmp_path: Path) -> None:
    issue = PlannedIssue(title="t", body="b", change_ids=[CHANGE])
    plan = _plan(issues=[issue, issue, issue])
    _refused(plan, _ctx(tmp_path), _fake(), "issues")


# --- strict off ----------------------------------------------------------------------


def test_check_plan_skips_run_and_ancestry_checks_when_not_strict(tmp_path: Path) -> None:
    fake = _fake(None)  # a compare request would 404 and refuse
    plan = _plan(workflow_run_id=None, workflow_run_attempt=None)
    ctx = _ctx(tmp_path, strict=False, workflow_run_id="99", workflow_run_attempt="3")
    inputs = _check(plan, ctx, fake)
    assert inputs.manifest == MANIFEST
    assert fake.calls == []
    _refused(_plan(repo="evil/shop"), ctx, fake, "repo")


# --- planned_draft -------------------------------------------------------------------


def _with_change(**update: Any) -> Manifest:
    change = MANIFEST.changes[0].model_copy(update=update)
    return MANIFEST.model_copy(update={"changes": [change, *MANIFEST.changes[1:]]})


@pytest.mark.parametrize("autonomy", ["report", "issue", "draft_pr"])
def test_planned_draft_forced_by_autonomy(autonomy: Autonomy) -> None:
    assert planned_draft(_pr(), MANIFEST, autonomy)


def test_planned_draft_forced_by_a_generated_manifest() -> None:
    release = MANIFEST.release.model_copy(update={"provenance": "generated"})
    generated = MANIFEST.model_copy(update={"release": release})
    assert planned_draft(_pr(), generated, "pr")


def test_planned_draft_forced_by_an_assisted_change() -> None:
    assert planned_draft(_pr(), _with_change(fixability="assisted"), "pr")
    assert planned_draft(_pr(), _with_change(kind="auth-flow-changed"), "pr")
    assert planned_draft(_pr(actions={CHANGE: "draft_pr"}), MANIFEST, "pr")


def test_planned_draft_false_only_when_every_cap_allows_pr() -> None:
    both = _pr(change_ids=[CHANGE, WEBHOOK_CHANGE], actions={CHANGE: "pr", WEBHOOK_CHANGE: "pr"})
    assert not planned_draft(both, MANIFEST, "pr")
    assert planned_draft(both.model_copy(update={"draft": True}), MANIFEST, "pr")
    # A change prepare gave no action for is not trusted to be `pr`.
    assert planned_draft(_pr(actions={}), MANIFEST, "pr")
    report_only = _with_change(fixability="report_only")
    assert planned_draft(both, report_only, "pr")


def test_check_plan_refuses_a_path_that_cannot_be_resolved(tmp_path: Path) -> None:
    (tmp_path / "loop.yaml").symlink_to(tmp_path / "loop.yaml")
    for plan in (_plan(manifest_ref="m\x00.yaml"), _plan(manifest_ref="loop.yaml")):
        _refused(plan, _ctx(tmp_path), _fake(), "manifest path")


def test_refusal_messages_cut_a_long_plan_value(tmp_path: Path) -> None:
    message = _refused(_plan(repo="x" * 5000), _ctx(tmp_path), _fake(), "repo")
    assert len(message) < 300


# --- defence in depth: paths refused even when the plan model is bypassed ---------------


def _unchecked_plan(**overrides: Any) -> WritePlan:
    """A plan built with `model_construct`: no validator ran on `overrides`."""
    return WritePlan.model_construct(**{**_plan().model_dump(), **overrides})


@pytest.mark.parametrize("value", ["/etc", "../x", "a/../../x", "C:\\x", "\\\\host\\share"])
def test_check_plan_refuses_an_escaping_working_directory_without_the_model(
    tmp_path: Path, value: str
) -> None:
    plan = _unchecked_plan(working_directory=value)
    message = _refused(plan, _ctx(tmp_path), _fake(), "working directory")
    assert "absolute path" in message or "leaves the checkout" in message


@pytest.mark.parametrize("value", ["/etc/passwd", "../x.yml", "a/../../x.yml", "C:x.yml"])
def test_check_plan_refuses_an_escaping_config_path_without_the_model(
    tmp_path: Path, value: str
) -> None:
    plan = _unchecked_plan(config_path=value)
    message = _refused(plan, _ctx(tmp_path), _fake(), "config path")
    assert "absolute path" in message or "leaves the checkout" in message


@pytest.mark.parametrize("value", ["/etc/x.yaml", "../../x.yaml", "a/../../../x.yaml"])
def test_check_plan_refuses_an_escaping_manifest_ref(tmp_path: Path, value: str) -> None:
    checkout = tmp_path / "checkout"
    (checkout / "svc").mkdir(parents=True)
    plan = _unchecked_plan(manifest_ref=value, working_directory="svc")
    message = _refused(plan, _ctx(checkout, working_directory="svc"), _fake(), "manifest path")
    assert "absolute path" in message or "leaves the checkout" in message


def test_check_plan_accepts_a_manifest_above_the_working_directory(tmp_path: Path) -> None:
    (tmp_path / "svc").mkdir()
    (tmp_path / "manifests").mkdir()
    shutil.copy(MANIFEST_FILE, tmp_path / "manifests" / "m.yaml")
    plan = _plan(manifest_ref="../manifests/m.yaml", working_directory="svc")
    ctx = _ctx(tmp_path, working_directory="svc", manifest_input="manifests/m.yaml")
    assert _check(plan, ctx, _fake()).manifest == MANIFEST


@pytest.mark.parametrize("value", ["/etc", "../x", "a/../../x"])
def test_check_plan_refuses_an_escaping_working_directory_of_the_job(
    tmp_path: Path, value: str
) -> None:
    plan = _unchecked_plan(working_directory=value)
    message = _refused(plan, _ctx(tmp_path, working_directory=value), _fake(), "working directory")
    assert "absolute path" in message or "leaves the checkout" in message


# --- fix round 1: draft fails closed ---------------------------------------------------


def test_check_plan_refuses_a_pr_with_no_change_ids(tmp_path: Path) -> None:
    plan = _plan(pull_requests=[_pr(change_ids=[], actions={})])
    _refused(plan, _ctx(tmp_path), _fake(), "change ids")


@pytest.mark.parametrize(
    ("change_ids", "actions"),
    [
        ([CHANGE], {CHANGE: "pr", WEBHOOK_CHANGE: "pr"}),  # an action for a change not listed
        ([CHANGE, WEBHOOK_CHANGE], {CHANGE: "pr"}),  # a listed change with no action
        ([CHANGE], {WEBHOOK_CHANGE: "pr"}),
    ],
)
def test_check_plan_refuses_actions_other_than_the_change_ids(
    tmp_path: Path, change_ids: list[str], actions: dict[str, str]
) -> None:
    plan = _plan(pull_requests=[_pr(change_ids=change_ids, actions=actions)])
    _refused(plan, _ctx(tmp_path), _fake(), "change ids")


def test_planned_draft_forced_for_a_pr_with_no_change_ids() -> None:
    assert planned_draft(_pr(change_ids=[], actions={}), MANIFEST, "pr")
    assert planned_draft(_pr(change_ids=[], actions={WEBHOOK_CHANGE: "pr"}), MANIFEST, "pr")


@pytest.mark.parametrize("change_ids", [[], [CHANGE], [WEBHOOK_CHANGE], ["acmepay/x/unknown"]])
def test_planned_draft_forced_by_a_generated_manifest_whatever_ids_are_listed(
    change_ids: list[str],
) -> None:
    release = MANIFEST.release.model_copy(update={"provenance": "generated"})
    generated = MANIFEST.model_copy(update={"release": release})
    pr = _pr(change_ids=change_ids, actions=dict.fromkeys(change_ids, "pr"))
    assert planned_draft(pr, generated, "pr")


# --- fix round 1: the base commit and the checkout -------------------------------------


def test_check_plan_refuses_a_base_other_than_the_expected_one(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path, expected_base="b" * 40)
    fake = _fake()
    _refused(_plan(), ctx, fake, "base commit")
    assert fake.calls == []
    # In-process too, when the context names one.
    _refused(_plan(), _ctx(tmp_path, strict=False, expected_base="b" * 40), fake, "base commit")


def test_check_plan_refuses_a_strict_context_without_an_expected_base(tmp_path: Path) -> None:
    fake = _fake()
    _refused(_plan(), _ctx(tmp_path, expected_base=None), fake, "base commit")
    assert fake.calls == []


def test_check_plan_refuses_a_checkout_at_another_commit(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    _git(tmp_path, "-c", "commit.gpgsign=false", "commit", "-q", "--allow-empty", "-m", "newer")
    message = _refused(_plan(), ctx, _fake(), "checkout")
    assert _git(tmp_path, "rev-parse", "HEAD") in message


def test_check_plan_refuses_a_checkout_that_is_not_a_git_root(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    (tmp_path / "sub").mkdir()
    _refused(_plan(), replace(ctx, checkout=tmp_path / "sub"), _fake(), "checkout")
    plain = tmp_path.parent / f"{tmp_path.name}-plain"
    plain.mkdir()
    _refused(_plan(), replace(ctx, checkout=plain), _fake(), "checkout")


def test_a_strict_context_never_carries_in_process_overrides(tmp_path: Path) -> None:
    base = _ctx(tmp_path)
    for ctx in (replace(base, manifest=MANIFEST), replace(base, config=ApimendConfig())):
        fake = _fake()
        with pytest.raises(ConfigError, match="strict"):
            _check(_plan(), ctx, fake)
        assert fake.calls == []


# --- fix round 1: the job, not the plan, picks the config ------------------------------


def test_check_plan_refuses_a_config_path_other_than_the_jobs(tmp_path: Path) -> None:
    (tmp_path / "tests" / "fixtures").mkdir(parents=True)
    (tmp_path / "tests" / "fixtures" / "permissive.yml").write_text("autonomy: pr\n")
    (tmp_path / ".apimend.yml").write_text("autonomy: report\n")
    plan = _plan(config_path="tests/fixtures/permissive.yml")
    _refused(plan, _ctx(tmp_path), _fake(), "config path")
    _refused(_plan(), _ctx(tmp_path, config_path=".apimend.yml"), _fake(), "config path")
    assert _check(_plan(), _ctx(tmp_path), _fake()).config.autonomy == "report"


def test_check_plan_refuses_a_working_directory_other_than_the_jobs(tmp_path: Path) -> None:
    (tmp_path / "fixtures").mkdir()
    (tmp_path / "fixtures" / ".apimend.yml").write_text("autonomy: pr\n")
    _refused(_plan(working_directory="fixtures"), _ctx(tmp_path), _fake(), "working directory")
    # The same directory, spelled differently, is the same one.
    ctx = _ctx(tmp_path, working_directory="fixtures/")
    assert _check(_plan(working_directory="./fixtures"), ctx, _fake()).prefix == "fixtures"


@pytest.mark.parametrize("kind", ["dangling", "directory"])
def test_the_default_config_lookup_skips_what_is_not_a_file(tmp_path: Path, kind: str) -> None:
    if kind == "dangling":
        (tmp_path / ".apimend.yml").symlink_to(tmp_path / "gone.yml")
    else:
        (tmp_path / ".apimend.yml").mkdir()
    assert _check(_plan(), _ctx(tmp_path), _fake()).config == ApimendConfig()
