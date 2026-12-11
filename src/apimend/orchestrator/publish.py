"""Publish (job 2 of the two-job Action): re-check an untrusted write plan, then write.

Prepare ran the repo's code and the model with a read-only token, so publish trusts
nothing in the plan it can check for itself. `check_plan` runs every re-check before any
write and refuses the whole plan on the first failure (`PlanRefused`, naming the check).
It loads the manifest and the config itself, from the checkout at `base_sha` or the
bundled registry, and never from the plan.

This module imports nothing from `orchestrator/github_run.py`: that one imports this.
"""

from __future__ import annotations

import hashlib
import json
import posixpath
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath

from apimend.agents.watcher import event_for
from apimend.config import CONFIG_FILE, ApimendConfig, load_config
from apimend.errors import ConfigError, ManifestError, PlanRefused
from apimend.models.delivery import Autonomy
from apimend.models.write_plan import PlannedPullRequest, WritePlan
from apimend.orchestrator import policy
from apimend.registry.digest import change_digest
from apimend.registry.loader import load_manifest, registry_ids
from apimend.registry.schema import Manifest
from apimend.tools.github import GitHubClient

# GitHub's compare status of the default branch's tip relative to `base_sha`: the tip
# is `base_sha` or descends from it.
_ON_DEFAULT_BRANCH = frozenset({"ahead", "identical"})


@dataclass(frozen=True)
class PublishContext:
    """What publish trusts, from outside the plan.

    `strict` (the `apimend publish` CLI, always) adds re-checks 1 (the workflow run) and
    2 (ancestry). The in-process path (`strict=False`) may pass the `manifest` and
    `config` objects it already has; the manifest digest is still compared."""

    repo: str
    checkout: Path  # git root holding `base_sha`
    strict: bool
    workflow_run_id: str | None
    workflow_run_attempt: str | None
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
    naming the first one that fails."""
    _check_run(plan, ctx)
    if ctx.strict:
        await _check_base(plan, gh)
    inputs = _load_inputs(plan, ctx)
    _check_branches(plan, inputs.manifest)
    _check_change_ids(plan, inputs.manifest)
    return inputs


def planned_draft(pr: PlannedPullRequest, manifest: Manifest, autonomy: Autonomy) -> bool:
    """Whether publish opens `pr` as a draft: prepare asked for one, the repo's autonomy
    is below `pr`, or a cap derived from the manifest alone stops any change short of
    `pr`. A change unknown to the manifest, or with no planned action, makes a draft."""
    if pr.draft or autonomy != "pr":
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
    if plan.repo != ctx.repo:
        raise PlanRefused(
            f"plan refused (repo): the plan is for {_shown(plan.repo)}, not {ctx.repo!r}"
        )
    if not ctx.strict:
        return
    expected = (ctx.workflow_run_id, ctx.workflow_run_attempt)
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


# --- check 2: base_sha on the default branch -------------------------------------------


async def _check_base(plan: WritePlan, gh: GitHubClient) -> None:
    default = await gh.default_branch()
    status = await gh.compare_status(plan.base_sha, default)
    if status not in _ON_DEFAULT_BRANCH:
        found = "unknown to GitHub" if status is None else status
        raise PlanRefused(
            f"plan refused (base commit): {plan.base_sha} is not on {default}'s history "
            f"(compare: {found})"
        )


# --- check 3: manifest and config, loaded by publish -----------------------------------


def _load_inputs(plan: WritePlan, ctx: PublishContext) -> PublishInputs:
    checkout = ctx.checkout.resolve()
    prefix = _checkout_relative(plan.working_directory, "working directory")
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
    manifest = (
        ctx.manifest
        if ctx.manifest is not None
        else _load_manifest(plan.manifest_ref, checkout, prefix, ctx)
    )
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
    config = (
        ctx.config if ctx.config is not None else _load_config(plan.config_path, checkout, prefix)
    )
    return PublishInputs(manifest=manifest, config=config, repo_dir=repo_dir, prefix=prefix)


def _shown(value: str) -> str:
    """An untrusted plan value for a refusal message: quoted, and cut at 100 chars."""
    return repr(value if len(value) <= 100 else value[:100] + "...")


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
    try:
        return path.resolve()
    except (OSError, ValueError, RuntimeError) as exc:  # a NUL byte, a symlink loop
        raise PlanRefused(f"plan refused ({what}): {_shown(value)} cannot be resolved") from exc


def _inside(path: Path, checkout: Path, what: str, value: str) -> Path:
    """`path` resolved (symlinks followed); refused unless it stays in `checkout`."""
    real = _resolve(path, what, value)
    if not real.is_relative_to(checkout):
        raise PlanRefused(f"plan refused ({what}): {_shown(value)} leaves the checkout")
    return real


def _load_manifest(ref: str, checkout: Path, prefix: str, ctx: PublishContext) -> Manifest:
    """A file in the checkout wins (resolved from the working directory, as prepare's
    `resolve_manifest` does), else a registry id of the bundled registry. A path may
    climb out of the working directory, never out of the checkout."""
    relative = _checkout_relative(posixpath.join(prefix, ref), "manifest path")
    path = _inside(checkout / relative, checkout, "manifest path", ref)
    if not path.is_file():
        if path.exists():
            raise PlanRefused(f"plan refused (manifest path): {_shown(ref)} is not a file")
        ids = registry_ids(ctx.registry_dir)
        if ref not in ids:
            raise PlanRefused(
                f"plan refused (manifest): no manifest file {_shown(ref)} in the checkout and "
                "no registry manifest with that id"
            )
        path = ids[ref]
    try:
        return load_manifest(path)
    except ManifestError as exc:
        raise PlanRefused(f"plan refused (manifest): {exc}") from exc


def _load_config(config_path: str | None, checkout: Path, prefix: str) -> ApimendConfig:
    """`config_path` (relative to the checkout) if given, else the working directory's
    `.apimend.yml` if present, else the defaults: what `find_config` does in prepare."""
    if config_path is not None:
        relative = _checkout_relative(config_path, "config path")
        path = _inside(checkout / relative, checkout, "config path", config_path)
    else:
        candidate = checkout / prefix / CONFIG_FILE
        if not (candidate.exists() or candidate.is_symlink()):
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
