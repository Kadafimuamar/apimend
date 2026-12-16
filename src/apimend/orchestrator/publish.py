"""Publish (job 2 of the two-job Action): re-check an untrusted write plan, then write.

Prepare ran the repo's code and the model with a read-only token, so publish trusts
nothing in the plan it can check for itself. `check_plan` runs every re-check before any
write and refuses the whole plan on the first failure (`PlanRefused`, naming the check).
It loads the manifest and the config itself, from the checkout at `base_sha` or the
bundled registry, and never from the plan.

`publish_plan` then builds each PR's commit from its planned diff and runs the secret
guard on it (still before any write), and writes in the order a single run always did:
outcome patches, the migration PR, the issues, the feature PR, the digest issue, memory.

This module imports nothing from `orchestrator/github_run.py`: that one imports this.
"""

from __future__ import annotations

import hashlib
import json
import posixpath
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Literal

from apimend.agents.watcher import event_for
from apimend.config import CONFIG_FILE, ApimendConfig, load_config
from apimend.errors import (
    ConfigError,
    GitHubError,
    ManifestError,
    PlanRefused,
    SandboxError,
    ToolError,
)
from apimend.log import get_logger
from apimend.memory.branch_store import BranchStore
from apimend.memory.digest import choose_digest
from apimend.memory.store import MemoryStore
from apimend.memory.sync import handled_changes, with_digest_issue, with_item
from apimend.models import Delivery, RepoMemory, RunState
from apimend.models.delivery import Autonomy
from apimend.models.memory import (
    DigestEntry,
    DigestIssue,
    DigestState,
    ItemRecord,
    PRMeta,
    TrackedItem,
)
from apimend.models.write_plan import PlannedDigest, PlannedPullRequest, RespondPlan, WritePlan
from apimend.orchestrator import policy
from apimend.orchestrator.features import digest_entry, is_migration, publish_digest
from apimend.orchestrator.memory_run import (
    apply_outcome_patches,
    load_memory,
    reapply,
    save_memory,
)
from apimend.orchestrator.run_types import GitHubTarget, RunResult
from apimend.registry.digest import change_digest
from apimend.registry.loader import load_manifest, registry_ids
from apimend.registry.schema import Manifest
from apimend.tools import sandbox, secret_guard
from apimend.tools.github import (
    DIGEST_PREFIX,
    DIGEST_TITLE,
    META_PREFIX,
    REPLY_PREFIX,
    CreatedItem,
    GitHubClient,
    check_repo_name,
    delete_branch,
    parse_meta,
    push_branch,
    replace_meta,
)

_log = get_logger("apimend.orchestrator.publish")

# GitHub's compare status of the default branch's tip relative to `base_sha`: the tip
# is `base_sha` or descends from it.
_ON_DEFAULT_BRANCH = frozenset({"ahead", "identical"})


@dataclass(frozen=True)
class PublishContext:
    """What publish trusts, from outside the plan.

    `strict` (the `apimend publish` CLI, always) adds re-checks 1 (the workflow run) and
    2 (the base commit: `expected_base`, required, and ancestry). `working_directory`,
    `config_path` and `manifest_input` are the publish job's own inputs: the plan must
    name the same ones, and the config and manifest are read from these. A strict
    context needs `manifest_input`. The in-process path (`strict=False`) may pass the
    `manifest` and `config` objects it already has; the manifest digest is still
    compared. A strict context never carries them."""

    repo: str
    checkout: Path  # git root, checked out at `base_sha`
    strict: bool
    workflow_run_id: str | None
    workflow_run_attempt: str | None
    working_directory: str  # relative to the checkout
    config_path: str | None  # relative to the checkout; None: find_config's lookup
    # a registry id, or a file path relative to the checkout; None: the plan's (not strict)
    manifest_input: str | None = None
    expected_base: str | None = None  # the commit this job checked out
    registry_dir: Path | None = None  # the bundled registry; None: the package's
    manifest: Manifest | None = None
    config: ApimendConfig | None = None


@dataclass(frozen=True)
class PublishInputs:
    """What publish loaded itself once the plan passed `check_plan`."""

    manifest: Manifest
    config: ApimendConfig
    repo_dir: Path  # `checkout / prefix`, resolved
    prefix: str  # the working directory relative to the checkout; "" at its root


def manifest_digest(manifest: Manifest) -> str:
    """`sha256:` + the hex sha256 of: the provider id, the release's canonical JSON, and
    one `<change id>:<change_digest>` line per change, sorted, joined by newlines."""
    release = json.dumps(
        manifest.release.model_dump(mode="json", by_alias=True, exclude_defaults=True),
        sort_keys=True,
        separators=(",", ":"),
    )
    lines = [
        f"provider:{manifest.provider.id}",
        f"release:{release}",
        *sorted(f"{change.id}:{change_digest(change)}" for change in manifest.changes),
    ]
    return "sha256:" + hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()


async def check_plan(plan: WritePlan, ctx: PublishContext, gh: GitHubClient) -> PublishInputs:
    """Every re-check publish makes before any write, in order. Raises `PlanRefused`
    naming the first one that fails. A strict context carrying in-process overrides is
    a `ConfigError`."""
    if ctx.strict and (ctx.manifest is not None or ctx.config is not None):
        raise ConfigError("a strict publish context loads the manifest and config itself")
    _check_run(plan, ctx)
    await _check_base(plan, ctx, gh)
    await _check_checkout(plan, ctx)
    inputs = _load_inputs(plan, ctx)
    _check_branches(plan, inputs.manifest)
    _check_change_ids(plan, inputs.manifest)
    return inputs


def planned_draft(pr: PlannedPullRequest, manifest: Manifest, autonomy: Autonomy) -> bool:
    """Whether publish opens `pr` as a draft: prepare asked for one, the repo's autonomy
    is below `pr`, or a cap derived from the manifest alone stops any change short of
    `pr`, or the release's trust tier does. A PR with no change ids, or a change unknown
    to the manifest or with no planned action, makes a draft."""
    if pr.draft or autonomy != "pr" or not pr.change_ids:
        return True
    # The trust tier is the release's: it caps the PR whatever ids it lists.
    if policy.trust_cap(event_for(manifest, manifest.changes[0])) != "pr":
        return True
    changes = {change.id: change for change in manifest.changes}
    for change_id in pr.change_ids:
        change = changes.get(change_id)
        if change is None or pr.actions.get(change_id) != "pr":
            return True
        if policy.manifest_cap(event_for(manifest, change)) != "pr":
            return True
    return any(action != "pr" for action in pr.actions.values())


# --- check 1: repo and workflow run ----------------------------------------------------


def _check_run(plan: WritePlan, ctx: PublishContext) -> None:
    check_run(
        plan,
        repo=ctx.repo,
        strict=ctx.strict,
        workflow_run_id=ctx.workflow_run_id,
        workflow_run_attempt=ctx.workflow_run_attempt,
    )


def check_run(
    plan: WritePlan | RespondPlan,
    *,
    repo: str,
    strict: bool,
    workflow_run_id: str | None,
    workflow_run_attempt: str | None,
) -> None:
    """Re-check 1, for either kind of plan: its repository is this job's and, when
    strict, it was written by this workflow run and attempt."""
    if plan.repo != repo:
        raise PlanRefused(f"plan refused (repo): the plan is for {_shown(plan.repo)}, not {repo!r}")
    if not strict:
        return
    expected = (workflow_run_id, workflow_run_attempt)
    planned = (plan.workflow_run_id, plan.workflow_run_attempt)
    if None in expected or planned != expected:
        raise PlanRefused(
            "plan refused (workflow run): the plan was written by run "
            f"{_run_name(*planned)}, this is run {_run_name(*expected)}"
        )


def _run_name(run_id: str | None, attempt: str | None) -> str:
    def shown(value: str | None) -> str:
        return "<none>" if value is None else _shown(value)

    return f"{shown(run_id)} attempt {shown(attempt)}"


# --- check 2: the base commit ----------------------------------------------------------


async def _check_base(plan: WritePlan, ctx: PublishContext, gh: GitHubClient) -> None:
    """`base_sha` is the commit this job expects (no rollback to an older commit with a
    weaker config or manifest) and is on the default branch's history."""
    if ctx.strict and ctx.expected_base is None:
        raise PlanRefused("plan refused (base commit): this job names no expected base commit")
    if ctx.expected_base is not None and plan.base_sha != ctx.expected_base:
        raise PlanRefused(
            f"plan refused (base commit): the plan is based on {_shown(plan.base_sha)}, "
            f"this job expects {ctx.expected_base!r}"
        )
    if not ctx.strict:
        return
    default = await gh.default_branch()
    status = await gh.compare_status(plan.base_sha, default)
    if status not in _ON_DEFAULT_BRANCH:
        found = "unknown to GitHub" if status is None else status
        raise PlanRefused(
            f"plan refused (base commit): {_shown(plan.base_sha)} is not on {default}'s "
            f"history (compare: {found})"
        )


async def _check_checkout(plan: WritePlan, ctx: PublishContext) -> None:
    """The checkout is a git root whose HEAD is `base_sha`: the config and manifest
    publish reads from it are the ones at that commit."""
    checkout = ctx.checkout.resolve()
    try:
        out = await sandbox.run_git(["rev-parse", "--show-toplevel", "HEAD"], cwd=checkout)
    except SandboxError as exc:
        raise PlanRefused(f"plan refused (checkout): {checkout} is not a git checkout") from exc
    lines = out.splitlines()
    top = Path(lines[0]).resolve() if lines else None
    head = lines[1].strip() if len(lines) > 1 else ""
    if top != checkout:
        raise PlanRefused(f"plan refused (checkout): {checkout} is not the root of its repo")
    if head != plan.base_sha:
        raise PlanRefused(
            f"plan refused (checkout): the checkout is at {head!r}, the plan is based on "
            f"{_shown(plan.base_sha)}"
        )


# --- check 3: manifest and config, loaded by publish -----------------------------------


def _load_inputs(plan: WritePlan, ctx: PublishContext) -> PublishInputs:
    checkout = ctx.checkout.resolve()
    prefix = _checkout_relative(ctx.working_directory, "working directory")
    if _checkout_relative(plan.working_directory, "working directory") != prefix:
        raise PlanRefused(
            f"plan refused (working directory): the plan says "
            f"{_shown(plan.working_directory)}, this job's is {ctx.working_directory!r}"
        )
    config_path = (
        None if ctx.config_path is None else _checkout_relative(ctx.config_path, "config path")
    )
    planned_config = (
        None if plan.config_path is None else _checkout_relative(plan.config_path, "config path")
    )
    if planned_config != config_path:
        shown = "none" if plan.config_path is None else _shown(plan.config_path)
        raise PlanRefused(
            f"plan refused (config path): the plan says {shown}, this job's is {ctx.config_path!r}"
        )
    repo_dir = checkout / prefix
    # No symlinked component: the repo directory is exactly that path in the checkout.
    if (
        not repo_dir.is_dir()
        or _resolve(repo_dir, "working directory", prefix) != repo_dir
        or not repo_dir.is_relative_to(checkout)
    ):
        raise PlanRefused(
            f"plan refused (working directory): {_shown(plan.working_directory)} is not a "
            "directory of the checkout"
        )
    manifest = ctx.manifest if ctx.manifest is not None else _load_manifest(plan, ctx, prefix)
    digest = manifest_digest(manifest)
    if digest != plan.manifest_digest:
        raise PlanRefused(
            f"plan refused (manifest digest): the plan says {_shown(plan.manifest_digest)}, "
            f"the manifest publish loaded has {digest!r}"
        )
    if plan.release_id != manifest.release.id:
        raise PlanRefused(
            f"plan refused (manifest): the plan is for release {_shown(plan.release_id)}, "
            f"the manifest is {manifest.release.id!r}"
        )
    config = ctx.config if ctx.config is not None else _load_config(config_path, checkout, prefix)
    return PublishInputs(manifest=manifest, config=config, repo_dir=repo_dir, prefix=prefix)


def _shown(value: str) -> str:
    """An untrusted plan value for a refusal message: quoted, and cut at 100 chars."""
    return repr(value if len(value) <= 100 else value[:100] + "...")


shown = _shown


def check_no_markers(text: str, what: str) -> None:
    """Refuse plan text carrying an apimend marker (metadata, digest or reply): later
    runs trust those markers, so only publish writes them."""
    if any(prefix in text for prefix in (META_PREFIX, DIGEST_PREFIX, REPLY_PREFIX)):
        raise PlanRefused(f"plan refused (markers): {what} carries an apimend marker")


def _checkout_relative(value: str, what: str) -> str:
    """`value` as a normalized path relative to the checkout ("" for its root). Refused,
    whatever the plan model already checked, if it is absolute (POSIX or Windows form,
    drive-relative included) or climbs out of the checkout."""
    windows = PureWindowsPath(value)
    if (
        PurePosixPath(value).is_absolute()
        or windows.is_absolute()
        or windows.drive
        or value.startswith(("/", "\\"))
    ):
        raise PlanRefused(f"plan refused ({what}): {_shown(value)} is an absolute path")
    norm = posixpath.normpath(value)
    if ".." in re.split(r"[\\/]", norm):
        raise PlanRefused(f"plan refused ({what}): {_shown(value)} leaves the checkout")
    return "" if norm == "." else norm


def _resolve(path: Path, what: str, value: str) -> Path:
    """`path` with every symlink followed. A symlink loop is refused on every Python:
    up to 3.12 `resolve` raises, from 3.13 it returns a path that is still a link."""
    try:
        real = path.resolve()
    except (OSError, ValueError, RuntimeError) as exc:  # a NUL byte, a symlink loop
        raise PlanRefused(f"plan refused ({what}): {_shown(value)} cannot be resolved") from exc
    if real.is_symlink():
        raise PlanRefused(f"plan refused ({what}): {_shown(value)} cannot be resolved")
    return real


def _inside(path: Path, checkout: Path, what: str, value: str) -> Path:
    """`path` resolved (symlinks followed); refused unless it stays in `checkout`."""
    real = _resolve(path, what, value)
    if not real.is_relative_to(checkout):
        raise PlanRefused(f"plan refused ({what}): {_shown(value)} leaves the checkout")
    return real


def _load_manifest(plan: WritePlan, ctx: PublishContext, prefix: str) -> Manifest:
    """The manifest this job's own input names, refused unless the plan's `manifest_ref`
    names the same file. A strict context must have the input; without one (in-process
    only) the plan's ref is loaded."""
    checkout = ctx.checkout.resolve()
    planned = _manifest_path(plan.manifest_ref, prefix, checkout, ctx, "manifest")
    if ctx.manifest_input is None:
        if ctx.strict:
            raise PlanRefused("plan refused (manifest): this job has no manifest input")
    elif _manifest_path(ctx.manifest_input, "", checkout, ctx, "manifest input") != planned:
        raise PlanRefused(
            f"plan refused (manifest): the plan says {_shown(plan.manifest_ref)}, this job's "
            f"manifest input is {ctx.manifest_input!r}"
        )
    try:
        return load_manifest(planned)
    except ManifestError as exc:
        raise PlanRefused(f"plan refused (manifest): {exc}") from exc


def _manifest_path(ref: str, base: str, checkout: Path, ctx: PublishContext, what: str) -> Path:
    """The resolved file `ref` names. A file in the checkout wins (resolved from `base`,
    relative to the checkout, as prepare's `resolve_manifest` resolves from its working
    directory), else a registry id of the bundled registry. A path may climb out of
    `base`, never out of the checkout."""
    where = f"{what} path"
    relative = _checkout_relative(posixpath.join(base, ref), where)
    path = _inside(checkout / relative, checkout, where, ref)
    if path.is_file():
        return path
    if path.exists():
        raise PlanRefused(f"plan refused ({where}): {_shown(ref)} is not a file")
    ids = registry_ids(ctx.registry_dir)
    if ref not in ids:
        raise PlanRefused(
            f"plan refused ({what}): no manifest file {_shown(ref)} in the checkout and "
            "no registry manifest with that id"
        )
    return _resolve(ids[ref], where, ref)


def _load_config(config_path: str | None, checkout: Path, prefix: str) -> ApimendConfig:
    """`config_path` (normalized, relative to the checkout) if given, else the working
    directory's `.apimend.yml` if it is a file, else the defaults: what `find_config`
    does in prepare."""
    if config_path is not None:
        path = _inside(checkout / config_path, checkout, "config path", config_path)
    else:
        candidate = checkout / prefix / CONFIG_FILE
        if not candidate.is_file():
            return ApimendConfig()
        path = _inside(candidate, checkout, "config path", CONFIG_FILE)
    try:
        return load_config(path)
    except ConfigError as exc:
        raise PlanRefused(f"plan refused (config): {exc}") from exc


# --- check 4: branches -----------------------------------------------------------------


def _check_branches(plan: WritePlan, manifest: Manifest) -> None:
    pattern = re.compile(rf"apimend/{re.escape(manifest.release.id)}(-features)?(-r[0-9]+)?")
    seen: set[str] = set()
    for pr in plan.pull_requests:
        if not pattern.fullmatch(pr.branch):
            raise PlanRefused(
                f"plan refused (branch): {_shown(pr.branch)} is not apimend/{manifest.release.id}"
                "[-features][-r<N>]"
            )
        if pr.branch in seen:
            raise PlanRefused(f"plan refused (branch): two PRs on {_shown(pr.branch)}")
        seen.add(pr.branch)


# --- check 5: change ids ---------------------------------------------------------------


def _check_change_ids(plan: WritePlan, manifest: Manifest) -> None:
    known = {change.id for change in manifest.changes}
    if len(plan.issues) > len(known):
        raise PlanRefused(
            f"plan refused (issues): {len(plan.issues)} issues for {len(known)} changes"
        )
    planned = [
        *(cid for pr in plan.pull_requests for cid in (*pr.change_ids, *pr.actions)),
        *(cid for issue in plan.issues for cid in issue.change_ids),
    ]
    unknown = sorted(set(planned) - known)
    if unknown:
        shown = ", ".join(_shown(cid) for cid in unknown[:5])
        raise PlanRefused(f"plan refused (change ids): not changes of the manifest: {shown}")
    delivered = Counter(
        [
            *(cid for pr in plan.pull_requests for cid in pr.change_ids),
            *(cid for issue in plan.issues for cid in issue.change_ids),
        ]
    )
    twice = sorted(cid for cid, count in delivered.items() if count > 1)
    if twice:
        shown = ", ".join(_shown(cid) for cid in twice[:5])
        raise PlanRefused(
            f"plan refused (change ids): delivered more than once (one PR or issue each): {shown}"
        )
    for pr in plan.pull_requests:
        if not pr.change_ids:
            raise PlanRefused(f"plan refused (change ids): the PR on {_shown(pr.branch)} has none")
        if set(pr.actions) != set(pr.change_ids):
            raise PlanRefused(
                f"plan refused (change ids): the PR on {_shown(pr.branch)} has actions for "
                "other changes than it delivers"
            )


# --- the writes ------------------------------------------------------------------------


async def publish_plan(
    plan: WritePlan,
    *,
    target: GitHubTarget,
    ctx: PublishContext,
    memory_store: MemoryStore | None = None,
) -> RunResult:
    """Re-check `plan`, then write it.

    Before any write: `check_plan` (in strict mode it reads GitHub first: the default
    branch and the compare), `_check_writes`, the digest entries rebuilt from the
    manifest (`_trusted_digest`), each PR's commit from its diff and the secret guard on
    it, and each PR's and issue's metadata block rebuilt from trusted values
    (`_trusted_body`); then each PR's local branch is created. Every refusal is a
    `PlanRefused`, and every local failure comes before the first GitHub write.

    Then the writes, in a single run's order: outcome patches, the migration PR (push
    create-only, open; the branch is taken back if the open fails, and the error stops
    publish), the issues, the feature PR (a failure becomes a note and the digest lists
    every candidate), the digest issue, and memory: loaded fresh, the opened items
    recorded from the metadata publish built, saved with compare-and-swap. A plan with
    no memory write makes no request after the re-checks (none at all when not strict).

    `memory_store` defaults to the `apimend/state` branch of `target.repo`."""
    check_repo_name(target.repo)
    async with GitHubClient(
        target.repo, target.token, api_url=target.api_url, transport=target.transport
    ) as gh:
        inputs = await check_plan(plan, ctx, gh)
        _check_writes(plan, inputs)
        planned_digest = _trusted_digest(plan.digest, inputs.manifest)
        checkout = ctx.checkout.resolve()
        autonomy = inputs.config.autonomy
        ready: list[_ReadyPR] = []
        for pr in plan.pull_requests:
            sha = await _verified_commit(plan, pr, checkout, inputs)
            draft = planned_draft(pr, inputs.manifest, autonomy)
            body, meta = _trusted_body(
                pr.body,
                title=pr.title,
                plan=plan,
                manifest=inputs.manifest,
                change_ids=pr.change_ids,
                action="draft_pr" if draft else "pr",
                branch=pr.branch,
            )
            ready.append(_ReadyPR(pr=pr, sha=sha, draft=draft, body=body, meta=meta))
        issues = [
            _trusted_body(
                issue.body,
                title=issue.title,
                plan=plan,
                manifest=inputs.manifest,
                change_ids=issue.change_ids,
                action="issue",
                branch=None,
            )
            for issue in plan.issues
        ]
        for item in ready:  # local only, so a taken name fails before any GitHub write
            await sandbox.create_branch(checkout, item.pr.branch, item.sha)
        notes: list[str] = []
        state = RunState(repo=inputs.repo_dir, run_id=plan.run_id)
        if not plan.memory_write:  # nothing to write: `_check_writes` saw to that
            state = state.model_copy(update={"notes": list(plan.notes)})
            return RunResult(state=state, release_id=plan.release_id, notes=list(plan.notes))

        store = memory_store or BranchStore(gh, run_id=plan.run_id)
        tracked, digest_issues = await gh.tracked_and_digest()
        loaded = await load_memory(store, tracked, notes)
        digest_issue = choose_digest(digest_issues, loaded.memory)
        memory, changed = await apply_outcome_patches(
            gh,
            with_digest_issue(loaded.memory, digest_issue),
            plan.outcome_patches,
            notes,
            tracked=tracked,
        )
        # The changes an earlier apimend PR or issue already handles, from publish's own
        # memory before this run's openings: the same set prepare skipped, for the summary.
        digests = {c.id: change_digest(c) for c in inputs.manifest.changes}
        duplicates = {cid: h.url for cid, h in handled_changes(memory, digests).items()}

        opened: list[tuple[Delivery, CreatedItem, PRMeta]] = []
        branch: str | None = None
        feature_branch: str | None = None
        feature_failed = False
        for item in ready:
            if item.pr.kind == "migration":
                opened.append(await _open_pr(gh, target, checkout, item))
                branch = item.pr.branch
        for issue, (body, meta) in zip(plan.issues, issues, strict=True):
            delivery = Delivery(
                kind="issue", title=issue.title, body=body, change_ids=issue.change_ids
            )
            opened.append((delivery, await gh.open_issue(title=issue.title, body=body), meta))
        for item in ready:
            if item.pr.kind != "features":
                continue
            try:
                opened.append(await _open_pr(gh, target, checkout, item))
            except ToolError as exc:
                # As a failed feature pass: the run keeps its migration PR, issues and
                # memory, and the digest lists every candidate.
                _log.warning("publish.feature_pr_failed", error=str(exc))
                notes.append(f"feature pass failed ({exc}); features listed in the digest")
                feature_failed = True
            else:
                feature_branch = item.pr.branch

        for delivery, created, meta in opened:
            memory = with_item(memory, _record(delivery, created, meta))
            changed.add(created.number)
        stored: DigestState | None = None
        digest: DigestIssue | None = None
        if planned_digest is not None and inputs.config.adoption != "off":
            fallback = planned_digest.fallback_entries
            entries = (
                fallback if feature_failed and fallback is not None else planned_digest.entries
            )
            stored, digest = await publish_digest(
                gh,
                digest_issue,
                memory,
                entries,
                release=plan.release_id,
                released=set(planned_digest.released),
                notes=notes,
            )
            if stored is not None:
                memory = memory.model_copy(update={"digest": stored})
        before = loaded.base.memory if loaded.base is not None else RepoMemory()
        if memory != before or loaded.unreadable:
            changes = reapply(memory, changed, digest=stored)
            await save_memory(store, memory, loaded.base, changes, notes)

    _log.info("publish.done", opened=len(opened))
    all_notes = [*plan.notes, *(n for n in notes if n not in plan.notes)]
    return RunResult(
        state=state.model_copy(update={"notes": all_notes}),
        release_id=plan.release_id,
        opened=[(delivery, created) for delivery, created, _meta in opened],
        duplicates=duplicates,
        branch=branch,
        notes=all_notes,
        digest=digest,
        feature_branch=feature_branch,
    )


def _check_writes(plan: WritePlan, inputs: PublishInputs) -> None:
    """The plan was made under the config publish loaded, and writes only what that
    config allows: nothing under `autonomy: report`, and nothing without the memory
    save that records it. At most one PR of each kind, on its kind's branch; every
    issue names a change; a feature PR only under `adoption: pr`; the migration/feature
    split holds; and every change id the digest lists is a change of the manifest.
    (Each body's metadata block is rebuilt later, by `_trusted_body`; each digest
    entry, by `_trusted_digest`.)"""
    config = inputs.config
    if plan.autonomy != config.autonomy:
        raise PlanRefused(
            f"plan refused (autonomy): the plan was made for {_shown(plan.autonomy)}, "
            f"the config says {config.autonomy!r}"
        )
    writes = bool(
        plan.pull_requests or plan.issues or plan.outcome_patches or plan.digest is not None
    )
    if config.autonomy == "report" and (writes or plan.memory_write):
        raise PlanRefused("plan refused (autonomy): `autonomy: report` writes nothing")
    if writes and not plan.memory_write:
        raise PlanRefused("plan refused (autonomy): a plan that writes must save memory")
    if plan.pull_requests and config.autonomy not in ("draft_pr", "pr"):
        raise PlanRefused(f"plan refused (autonomy): `autonomy: {config.autonomy}` opens no PR")
    kinds = [pr.kind for pr in plan.pull_requests]
    if len(set(kinds)) != len(kinds):
        raise PlanRefused("plan refused (branch): two PRs of one kind")
    release = inputs.manifest.release.id
    for pr in plan.pull_requests:
        # `check_plan` matched the branch: the rest is "", -r<N>, -features[-r<N>].
        suffix = pr.branch.removeprefix(f"apimend/{release}")
        if (pr.kind == "features") != suffix.startswith("-features"):
            raise PlanRefused(f"plan refused (branch): a {pr.kind} PR on {_shown(pr.branch)}")
    if any(not issue.change_ids for issue in plan.issues):
        raise PlanRefused("plan refused (change ids): an issue has none")
    if any(pr.kind == "features" for pr in plan.pull_requests) and config.adoption != "pr":
        raise PlanRefused(
            f"plan refused (adoption): a feature PR under `adoption: {config.adoption}`"
        )
    # The split prepare makes (`features.is_migration`): a feature is never in the
    # migration PR or an issue, a migration never in the feature PR.
    changes = {change.id: change for change in inputs.manifest.changes}
    delivered = [
        *((pr.kind == "migration", pr.change_ids) for pr in plan.pull_requests),
        *((True, issue.change_ids) for issue in plan.issues),
    ]
    for migration, change_ids in delivered:
        for change_id in change_ids:
            if is_migration(changes[change_id]) != migration:
                kind = "a migration" if migration else "the feature PR"
                raise PlanRefused(
                    f"plan refused (change ids): {_shown(change_id)} does not belong in "
                    f"{kind} delivery"
                )
    if plan.digest is not None:
        known = {change.id for change in inputs.manifest.changes}
        listed = [
            *plan.digest.released,
            *(e.change_id for e in plan.digest.entries),
            *(e.change_id for e in plan.digest.fallback_entries or []),
        ]
        if not set(listed) <= known:
            raise PlanRefused("plan refused (change ids): the digest lists other changes")


def _trusted_digest(planned: PlannedDigest | None, manifest: Manifest) -> PlannedDigest | None:
    """`planned` with each entry (and fallback entry) rebuilt from the loaded manifest by
    `features.digest_entry`: provider, release, published date, change digest, summary,
    benefit and suggest-when come from the change; only `sites` and `first_seen_run` are
    the plan's. `_check_writes` already refused a change id the manifest lacks."""
    if planned is None:
        return None
    changes = {change.id: change for change in manifest.changes}

    def rebuilt(entries: list[DigestEntry]) -> list[DigestEntry]:
        return [
            digest_entry(changes[e.change_id], manifest, e.sites, e.first_seen_run) for e in entries
        ]

    fallback = planned.fallback_entries
    return planned.model_copy(
        update={
            "entries": rebuilt(planned.entries),
            "fallback_entries": None if fallback is None else rebuilt(fallback),
        }
    )


@dataclass(frozen=True)
class _ReadyPR:
    """A PR that passed every re-check: its verified commit, the draft flag publish
    chose, and its body with the metadata block publish built."""

    pr: PlannedPullRequest
    sha: str
    draft: bool
    body: str
    meta: PRMeta


def _trusted_body(
    body: str,
    *,
    title: str,
    plan: WritePlan,
    manifest: Manifest,
    change_ids: list[str],
    action: Literal["issue", "draft_pr", "pr"],
    branch: str | None,
) -> tuple[str, PRMeta]:
    """`body` with its one metadata block replaced by one publish builds from trusted
    values: the checked change ids, the loaded manifest's release and change digests,
    the checked branch, the action publish takes, and no outcome. Memory and later
    runs' dedup read this block, so nothing in it comes from the plan's text. A body
    with no well-formed block, or more than one, is refused. So is one carrying the
    digest or reply marker, or titled like the digest issue: later runs pick the digest
    issue and skip apimend's own replies by those, never by who wrote the item."""
    if body.count(META_PREFIX) != 1 or parse_meta(body) is None:
        raise PlanRefused(
            "plan refused (metadata): a PR or issue body needs exactly one apimend metadata block"
        )
    if DIGEST_PREFIX in body or REPLY_PREFIX in body:
        raise PlanRefused(
            "plan refused (metadata): a PR or issue body carries the digest or reply marker"
        )
    if title == DIGEST_TITLE:
        raise PlanRefused("plan refused (metadata): a PR or issue has the digest issue's title")
    changes = {change.id: change for change in manifest.changes}
    meta = PRMeta(
        release=manifest.release.id,
        run_id=plan.run_id,
        action=action,
        change_ids=list(change_ids),
        branch=branch,
        change_digests={cid: change_digest(changes[cid]) for cid in change_ids},
    )
    trusted = replace_meta(body, meta)
    if trusted.count(META_PREFIX) != 1 or parse_meta(trusted) != meta:
        raise PlanRefused("plan refused (metadata): the metadata block cannot be replaced")
    return trusted, meta


async def _verified_commit(
    plan: WritePlan, pr: PlannedPullRequest, checkout: Path, inputs: PublishInputs
) -> str:
    """Re-checks 4 and 5 for one PR: its diff, applied to `base_sha`, makes a commit
    that changes exactly its files and no refused path, and that commit passes the
    secret guard (old and new contents read from git) as does the diff's text."""
    where = f"the PR on {_shown(pr.branch)}"
    try:
        sha = await sandbox.commit_from_diff(
            checkout,
            base=plan.base_sha,
            prefix=inputs.prefix,
            diff=pr.diff,
            files=pr.files,
            message=pr.commit_message,
        )
        violations = await secret_guard.find_commit_violations(
            checkout, base=plan.base_sha, head=sha, prefix=inputs.prefix, files=pr.files
        )
    except SandboxError as exc:
        raise PlanRefused(f"plan refused (diff): {where}: {exc}") from exc
    violations += secret_guard.find_violations(pr.diff)
    if violations:
        first = violations[0]
        raise PlanRefused(
            f"plan refused (secret guard): {where} fails {len(violations)} check(s), "
            f"first {first.rule} in {_shown(first.file)}"
        )
    return sha


async def _open_pr(
    gh: GitHubClient, target: GitHubTarget, checkout: Path, item: _ReadyPR
) -> tuple[Delivery, CreatedItem, PRMeta]:
    """Push `item`'s verified commit to its branch on GitHub, create-only, and open the
    PR with the body and draft flag publish chose. A PR that fails to open takes its
    branch back, so it cannot block later runs."""
    pr = item.pr
    await push_branch(
        checkout,
        repo=target.repo,
        branch=pr.branch,
        sha=item.sha,
        token=target.token,
        server_url=target.server_url,
    )
    try:
        created = await gh.open_pull_request(
            head=pr.branch,
            base=await gh.default_branch(),
            title=pr.title,
            body=item.body,
            draft=item.draft,
        )
    except GitHubError as exc:
        # Without its PR (and the metadata dedup reads) the branch would block every
        # later run: take it back, then report the failure.
        try:
            await delete_branch(
                repo=target.repo,
                branch=pr.branch,
                sha=item.sha,
                token=target.token,
                server_url=target.server_url,
            )
        except GitHubError as cleanup:
            raise GitHubError(f"{exc} (and {cleanup})") from exc
        raise
    delivery = Delivery(
        kind="pull_request",
        draft=item.draft,
        title=pr.title,
        body=item.body,
        change_ids=pr.change_ids,
    )
    return delivery, created, item.meta


def _record(delivery: Delivery, created: CreatedItem, meta: PRMeta) -> ItemRecord:
    """The memory record of an item this run opened, from the metadata publish built
    for it (never from the plan's body)."""
    return ItemRecord.from_tracked(
        TrackedItem(
            number=created.number,
            kind=delivery.kind,
            state="open",
            merged=False,
            url=created.url,
            meta=meta,
            body=delivery.body,
        )
    )
