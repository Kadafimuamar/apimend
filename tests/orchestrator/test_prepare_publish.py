"""The GitHub run split in two (spec: "Prepare (job 1)", "Publish (job 2)"): prepare
writes nothing, publish re-checks the plan and makes the writes a single run made.

GitHub is `FakeGitHub` (in-memory REST API) and pushes go to a local bare repo.
"""

from __future__ import annotations

import asyncio
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

import pytest
from github_fake import API_URL, FakeGitHub

from apimend.config import ApimendConfig
from apimend.errors import PlanRefused
from apimend.models import Autonomy
from apimend.models.write_plan import WritePlan
from apimend.orchestrator import publish
from apimend.orchestrator.github_run import (
    GitHubTarget,
    Prepared,
    RunResult,
    prepare_run,
    run_github,
)
from apimend.orchestrator.publish import PublishContext, manifest_digest, publish_plan
from apimend.registry.loader import load_manifest
from apimend.registry.schema import Manifest
from apimend.tools import sandbox
from apimend.tools.github import DIGEST_TITLE, parse_digest_meta
from apimend.tools.openapi_spec import load_spec, load_spec_document
from apimend.tools.sandbox import run_git

ROOT = Path(__file__).resolve().parents[2]
MANIFEST = ROOT / "src/apimend/registry/providers/acmepay/acmepay-2026-11-01.yaml"
MANIFEST_ID = "acmepay/acmepay-2026-11-01"
FEATURES = ROOT / "tests/fixtures/manifests/acmepay-features.yaml"
OLD_SPEC = ROOT / "tests/fixtures/acmepay/openapi-2026-05-01.json"
NEW_SPEC = ROOT / "tests/fixtures/acmepay/openapi-2026-11-01.json"
CHANGE = "acmepay/2026-11-01/charges-source-renamed"
WEBHOOK_CHANGE = "acmepay/2026-11-01/webhook-charge-source-renamed"
FEATURE = "acmepay/2026-11-01/version-header"
BRANCH = "apimend/acmepay-2026-11-01"
FEATURE_BRANCH = "apimend/acmepay-2026-11-01-features"
FAILED_PASS = "no feature PR: listed in the digest"
TOKEN = "ghs_FAKEtoken0123456789"


def _git(repo: Path, *args: str) -> str:
    return asyncio.run(run_git(list(args), cwd=repo))


def _bare(root: Path) -> Path:
    """A local bare `acme/shop.git` under `root`, standing in for github.com."""
    (root / "acme").mkdir(parents=True)
    _git(root / "acme", "init", "-q", "--bare", "shop.git")
    return root


@pytest.fixture
def remote(tmp_path: Path) -> Path:
    return _bare(tmp_path / "remote")


def _remote_refs(remote: Path) -> str:
    return _git(remote / "acme" / "shop.git", "for-each-ref")


def _target(fake: FakeGitHub, remote: Path) -> GitHubTarget:
    return GitHubTarget(
        repo=fake.repo,
        token=TOKEN,
        api_url=API_URL,
        server_url=remote.as_uri(),
        transport=fake.transport,
    )


def _prepare(
    repo: Path,
    python: Path,
    fake: FakeGitHub,
    remote: Path,
    *,
    config: ApimendConfig | None = None,
    manifest: Manifest | None = None,
) -> Prepared:
    return asyncio.run(
        prepare_run(
            repo,
            manifest or load_manifest(MANIFEST),
            load_spec(OLD_SPEC),
            load_spec_document(NEW_SPEC),
            config=config or ApimendConfig(),
            target=_target(fake, remote),
            manifest_ref=MANIFEST_ID,
            config_path=None,
            working_directory=".",
            workflow_run_id="42",
            workflow_run_attempt="1",
            python=python,
        )
    )


def _ctx(
    repo: Path,
    plan: WritePlan,
    *,
    manifest: Manifest | None = None,
    config: ApimendConfig | None = None,
) -> PublishContext:
    """The in-process context; without `manifest` and `config` publish loads both itself,
    from the registry and the checkout."""
    return PublishContext(
        repo="acme/shop",
        checkout=repo,
        strict=False,
        workflow_run_id=None,
        workflow_run_attempt=None,
        working_directory=".",
        config_path=None,
        expected_base=plan.base_sha,
        manifest=manifest,
        config=config,
    )


def _publish(plan: WritePlan, fake: FakeGitHub, remote: Path, ctx: PublishContext) -> RunResult:
    return asyncio.run(publish_plan(plan, target=_target(fake, remote), ctx=ctx))


def _run_github(
    repo: Path, python: Path, fake: FakeGitHub, remote: Path, *, config: ApimendConfig
) -> RunResult:
    return asyncio.run(
        run_github(
            repo,
            load_manifest(MANIFEST),
            load_spec(OLD_SPEC),
            load_spec_document(NEW_SPEC),
            config=config,
            target=_target(fake, remote),
            python=python,
        )
    )


def _with_pr(plan: WritePlan, **update: Any) -> WritePlan:
    """`plan` with its first PR changed (a tampered plan)."""
    [pr, *rest] = plan.pull_requests
    return plan.model_copy(update={"pull_requests": [pr.model_copy(update=update), *rest]})


def _edited_diff(repo: Path, diff: str, edit: Callable[[Path], None]) -> tuple[str, list[str]]:
    """The plan's `diff` plus `edit` of the checkout, as `diff()` writes it, and the files
    it touches. The checkout is left clean."""

    async def go() -> tuple[str, list[str]]:
        await run_git(["apply"], cwd=repo, input=diff.encode("utf-8"))
        edit(repo)
        try:
            return await sandbox.diff(repo), await sandbox.changed_files(repo)
        finally:
            await run_git(["checkout", "--", "."], cwd=repo)

    return asyncio.run(go())


def _no_push(monkeypatch: pytest.MonkeyPatch) -> None:
    async def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("prepare must not push")

    monkeypatch.setattr(publish, "push_branch", refuse)


# --- prepare ------------------------------------------------------------------------


def test_prepare_run_makes_no_write_request(
    sample_git_repo: Path, sample_python: Path, remote: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_push(monkeypatch)
    fake = FakeGitHub()

    prepared = _prepare(sample_git_repo, sample_python, fake, remote)

    assert fake.calls
    assert {c.method for c in fake.calls} == {"GET"}
    assert _remote_refs(remote) == ""
    assert _git(sample_git_repo, "branch", "--list", "apimend/*") == ""
    plan = prepared.plan
    assert plan.base_sha == _git(sample_git_repo, "rev-parse", "HEAD").strip()
    assert (plan.workflow_run_id, plan.workflow_run_attempt) == ("42", "1")
    assert (plan.manifest_ref, plan.working_directory, plan.config_path) == (MANIFEST_ID, ".", None)
    [pr] = plan.pull_requests
    assert (pr.kind, pr.branch, pr.draft) == ("migration", BRANCH, True)
    assert pr.change_ids == [CHANGE, WEBHOOK_CHANGE]
    assert pr.actions == {CHANGE: "draft_pr", WEBHOOK_CHANGE: "draft_pr"}
    assert "payment_method" in pr.diff
    assert pr.commit_message.startswith("fix(acmepay): migrate to API 2026-11-01")
    assert plan.issues == []
    assert plan.memory_write
    assert [(d.change_id, d.action) for d in prepared.state.decisions] == [
        (CHANGE, "draft_pr"),
        (WEBHOOK_CHANGE, "draft_pr"),
    ]


# --- the job boundary ---------------------------------------------------------------


def _opened(result: RunResult) -> list[tuple[str, str, list[str], bool, int, str, str]]:
    """The opened items, with the run id taken out of the bodies (each run has its own)."""
    return [
        (
            d.kind,
            d.title,
            d.change_ids,
            d.draft,
            item.number,
            item.url,
            d.body.replace(result.state.run_id, "<run>"),
        )
        for d, item in result.opened
    ]


def test_plan_survives_the_job_boundary(
    sample_git_repo: Path, sample_python: Path, tmp_path: Path
) -> None:
    """Prepare, the plan through JSON, then publish with nothing but the plan and the
    checkout (it loads the manifest and config itself): the same requests, in the same
    order, and the same opened items as `run_github` on an identical fixture."""
    other = tmp_path / "other"
    shutil.copytree(sample_git_repo, other)
    config = ApimendConfig()

    in_process = FakeGitHub()
    expected = _run_github(other, sample_python, in_process, _bare(tmp_path / "r1"), config=config)

    fake = FakeGitHub()
    remote = _bare(tmp_path / "r2")
    prepared = _prepare(sample_git_repo, sample_python, fake, remote, config=config)
    text = prepared.plan.model_dump_json()
    plan = WritePlan.model_validate_json(text)
    assert plan == prepared.plan
    result = _publish(plan, fake, remote, _ctx(sample_git_repo, plan))

    assert [(c.method, c.path) for c in fake.calls] == [
        (c.method, c.path) for c in in_process.calls
    ]
    assert _opened(result) == _opened(expected)
    assert result.branch == expected.branch == BRANCH
    pushed = _git(remote / "acme" / "shop.git", "rev-parse", f"refs/heads/{BRANCH}")
    assert pushed == _git(sample_git_repo, "rev-parse", BRANCH)
    assert _git(sample_git_repo, "diff", "main", BRANCH) == _git(other, "diff", "main", BRANCH)


# --- publish's re-checks of the diff ------------------------------------------------


def test_publish_refuses_a_plan_whose_diff_fails_the_guard(
    sample_git_repo: Path, sample_python: Path, remote: Path
) -> None:
    fake = FakeGitHub()
    prepared = _prepare(sample_git_repo, sample_python, fake, remote)
    [pr] = prepared.plan.pull_requests

    def swap_env(repo: Path) -> None:
        path = repo / "acme_shop/acmepay.py"
        text = path.read_text()
        assert "ACMEPAY_API_KEY" in text
        path.write_text(text.replace("ACMEPAY_API_KEY", "ACMEPAY_OTHER_KEY"))

    diff, files = _edited_diff(sample_git_repo, pr.diff, swap_env)
    assert "acme_shop/acmepay.py" in files
    plan = _with_pr(prepared.plan, diff=diff, files=files)
    calls = len(fake.calls)

    with pytest.raises(PlanRefused, match=r"plan refused \(secret guard\)"):
        _publish(plan, fake, remote, _ctx(sample_git_repo, plan))

    assert fake.calls[calls:] == []
    assert fake.writes == []
    assert _remote_refs(remote) == ""
    assert _git(sample_git_repo, "branch", "--list", "apimend/*") == ""


def test_publish_refuses_a_diff_touching_an_unlisted_file(
    sample_git_repo: Path, sample_python: Path, remote: Path
) -> None:
    fake = FakeGitHub()
    prepared = _prepare(sample_git_repo, sample_python, fake, remote)
    [pr] = prepared.plan.pull_requests

    def touch_readme(repo: Path) -> None:
        path = repo / "README.md"
        path.write_text(path.read_text() + "\nOne more line.\n")

    diff, files = _edited_diff(sample_git_repo, pr.diff, touch_readme)
    assert "README.md" in files
    assert "README.md" not in pr.files
    plan = _with_pr(prepared.plan, diff=diff)  # the file list stays as planned

    with pytest.raises(PlanRefused, match=r"plan refused \(diff\).*README\.md"):
        _publish(plan, fake, remote, _ctx(sample_git_repo, plan))

    assert fake.writes == []
    assert _remote_refs(remote) == ""


@pytest.mark.parametrize(("fixability", "draft"), [("assisted", True), ("auto", False)])
def test_publish_forces_draft_for_an_assisted_change(
    sample_git_repo: Path,
    sample_python: Path,
    remote: Path,
    tmp_path: Path,
    fixability: str,
    draft: bool,
) -> None:
    """The plan asks for a ready PR (`draft: false`, every action `pr`), as a compromised
    prepare could. Publish recomputes the caps from the manifest it loaded: an `assisted`
    change opens a draft; with every change `auto` the request holds."""
    path = tmp_path / "manifest.yaml"
    path.write_text(
        MANIFEST.read_text().replace("fixability: auto", f"fixability: {fixability}", 1)
    )
    manifest = load_manifest(path)
    config = ApimendConfig(autonomy="pr")
    fake = FakeGitHub()
    # The patch of the `auto` manifest (the codemod fixes it); the plan then claims the
    # manifest publish loads.
    prepared = _prepare(sample_git_repo, sample_python, fake, remote, config=config)
    [pr] = prepared.plan.pull_requests
    assert (pr.draft, pr.actions) == (False, {CHANGE: "pr", WEBHOOK_CHANGE: "pr"})
    plan = _with_pr(prepared.plan, draft=False).model_copy(
        update={"manifest_digest": manifest_digest(manifest)}
    )

    _publish(plan, fake, remote, _ctx(sample_git_repo, plan, manifest=manifest, config=config))

    [pull] = [c for c in fake.writes if c.path.endswith("/pulls")]
    assert pull.json["draft"] is draft


# --- Review Focus 3: nothing to write -----------------------------------------------


@pytest.fixture
def unaffected_git_repo(tmp_path: Path) -> Path:
    """A repo with no AcmePay code: every change is skipped and nothing is opened."""
    repo = tmp_path / "unaffected"
    repo.mkdir()
    (repo / "README.md").write_text("nothing here\n")
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "i")
    return repo


@pytest.mark.parametrize("case", ["all_handled", "no_call_sites", "report"])
def test_nothing_to_write(
    sample_git_repo: Path,
    unaffected_git_repo: Path,
    sample_python: Path,
    remote: Path,
    case: Literal["all_handled", "no_call_sites", "report"],
) -> None:
    """A plan with no PRs or issues. Publish makes no write a single run would not make:
    here none (memory is unchanged), and under `autonomy: report` no request at all."""
    fake = FakeGitHub()
    repo = unaffected_git_repo if case == "no_call_sites" else sample_git_repo
    autonomy: Autonomy = "report" if case == "report" else "draft_pr"
    config = ApimendConfig(autonomy=autonomy)
    if case == "all_handled":
        _run_github(repo, sample_python, fake, remote, config=config)  # PR #1, memory
    writes = len(fake.writes)

    prepared = _prepare(repo, sample_python, fake, remote, config=config)
    plan = prepared.plan
    assert (plan.pull_requests, plan.issues, plan.outcome_patches) == ([], [], [])
    assert plan.memory_write is (case != "report")
    calls = len(fake.calls)

    result = _publish(plan, fake, remote, _ctx(repo, plan, config=config))

    assert len(fake.writes) == writes
    assert result.opened == []
    if case == "report":
        assert fake.calls[calls:] == []
    if case == "all_handled":
        assert [(d.change_id, d.action) for d in prepared.state.decisions] == [
            (CHANGE, "skip"),
            (WEBHOOK_CHANGE, "skip"),
        ]


def test_publish_refuses_a_plan_the_config_does_not_allow(
    sample_git_repo: Path, sample_python: Path, remote: Path
) -> None:
    """The plan's autonomy is the config's: `autonomy: report` writes nothing, a plan
    that writes saves memory, and only `draft_pr` or `pr` opens a PR."""
    fake = FakeGitHub()
    prepared = _prepare(sample_git_repo, sample_python, fake, remote)
    plan = prepared.plan
    report = ApimendConfig(autonomy="report")

    with pytest.raises(PlanRefused, match=r"plan refused \(autonomy\): the plan was made"):
        _publish(plan, fake, remote, _ctx(sample_git_repo, plan, config=report))
    as_report = plan.model_copy(update={"autonomy": "report"})
    with pytest.raises(PlanRefused, match=r"`autonomy: report` writes nothing"):
        _publish(as_report, fake, remote, _ctx(sample_git_repo, as_report, config=report))
    silent = plan.model_copy(update={"memory_write": False})
    with pytest.raises(PlanRefused, match="must save memory"):
        _publish(silent, fake, remote, _ctx(sample_git_repo, silent))
    issue = ApimendConfig(autonomy="issue")
    as_issue = plan.model_copy(update={"autonomy": "issue"})
    with pytest.raises(PlanRefused, match=r"`autonomy: issue` opens no PR"):
        _publish(as_issue, fake, remote, _ctx(sample_git_repo, as_issue, config=issue))

    assert fake.writes == []
    assert _remote_refs(remote) == ""


# --- the feature PR -----------------------------------------------------------------


def _http_migrated(repo: Path) -> None:
    """The sample repo already sending `payment_method`, its tests unpinned from the old
    `Acme-Version`, so the feature pass's fix verifies."""
    for name in ("acme_shop/billing.py", "acme_shop/checkout.py"):
        path = repo / name
        path.write_text(path.read_text().replace('"source": ', '"payment_method": '))
    test = repo / "tests/test_billing.py"
    pinned = 'assert sent.headers["Acme-Version"] == "2026-05-01"'
    assert pinned in test.read_text()
    test.write_text(
        test.read_text().replace(
            pinned, 'assert sent.headers["Acme-Version"] in ("2026-05-01", "2026-11-01")'
        )
    )
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qam", "pm")


def test_feature_pr_failure_uses_the_fallback_digest(
    sample_git_repo: Path, sample_python: Path, remote: Path
) -> None:
    _http_migrated(sample_git_repo)
    full = load_manifest(FEATURES)
    only = full.model_copy(update={"changes": [c for c in full.changes if c.category == "feature"]})
    config = ApimendConfig(adoption="pr")
    fake = FakeGitHub()
    prepared = _prepare(sample_git_repo, sample_python, fake, remote, config=config, manifest=only)
    [pr] = prepared.plan.pull_requests
    assert (pr.kind, pr.branch, pr.change_ids) == ("features", FEATURE_BRANCH, [FEATURE])
    assert [(d.change_id, d.action) for d in prepared.feature_decisions] == [
        (FEATURE, "draft_pr"),
        ("acmepay/2026-11-01/payment-methods-version-header", "skip"),
    ]
    assert prepared.feature_fallback is not None
    fallback = next(d for d in prepared.feature_fallback if d.change_id == FEATURE)
    assert (fallback.action, fallback.reasons[-1]) == ("digest", FAILED_PASS)
    digest = prepared.plan.digest
    assert digest is not None
    assert digest.fallback_entries is not None
    assert [e.change_id for e in digest.fallback_entries] == [FEATURE]
    # Tell the two entry lists apart: only the fallback lists the feature now.
    plan = prepared.plan.model_copy(update={"digest": digest.model_copy(update={"entries": []})})
    fake.fail_next(403, "GitHub Actions is not permitted to create pull requests", on="/pulls")

    result = _publish(plan, fake, remote, _ctx(sample_git_repo, plan, manifest=only, config=config))

    assert result.opened == []
    assert result.feature_branch is None
    assert _remote_refs(remote) == ""  # the pushed feature branch was taken back
    assert any(
        n.startswith("feature pass failed (") and n.endswith("features listed in the digest")
        for n in result.notes
    )
    [issue] = [i for i in fake.items if i.get("title") == DIGEST_TITLE]
    state = parse_digest_meta(issue["body"])
    assert state is not None
    assert [(e.change_id, e.adopted_in) for e in state.entries] == [(FEATURE, None)]
