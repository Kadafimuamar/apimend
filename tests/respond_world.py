"""A PR for `apimend respond` to work on, shared by the respond tests.

`build_world` runs `run_github` once (deterministic) so PR #1 exists, its branch and
`main` are on a local bare remote, and `FakeGitHub` reports the PR's head. Tests work on
a copy (`copy_world`). Models are `FunctionModel`s.
"""

from __future__ import annotations

import asyncio
import copy
import shutil
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from github_fake import API_URL, FakeGitHub
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from apimend.agents.base import ModelSpec
from apimend.config import ApimendConfig, ModelRole
from apimend.orchestrator.github_run import GitHubTarget, run_github
from apimend.registry.loader import load_manifest
from apimend.tools.openapi_spec import load_spec, load_spec_document
from apimend.tools.sandbox import run_git

ROOT = Path(__file__).resolve().parents[1]
SAMPLE_REPO = ROOT / "examples" / "sample-repo"
MANIFEST = ROOT / "src/apimend/registry/providers/acmepay/acmepay-2026-11-01.yaml"
OLD_SPEC = ROOT / "tests/fixtures/acmepay/openapi-2026-05-01.json"
NEW_SPEC = ROOT / "tests/fixtures/acmepay/openapi-2026-11-01.json"
BRANCH = "apimend/acmepay-2026-11-01"
TOKEN = "ghs_FAKEtoken0123456789"
CHECKOUT = "acme_shop/checkout.py"
OLD_DOC = '    """Charge the cart and return the charge id."""'
NEW_DOC = '    """Charge the cart and return the new charge id."""'
ASK = "Say 'new charge id' in the checkout docstring."
Edit = tuple[str, str, str]
DOC_EDIT: Edit = (CHECKOUT, OLD_DOC, NEW_DOC)
ACCEPT: dict[str, Any] = {"accept": True, "objections": []}


def git(cwd: Path, *args: str) -> str:
    return asyncio.run(run_git(list(args), cwd=cwd)).strip()


@dataclass
class World:
    root: Path  # the git root of the consumer repo
    remote: Path  # the server root: <remote>/acme/shop.git
    fake: FakeGitHub
    head: str  # the PR head on the remote
    python: Path
    subdir: str = ""  # the repo inside `root` ("" at the root)

    @property
    def repo(self) -> Path:
        return self.root / self.subdir if self.subdir else self.root

    @property
    def bare(self) -> Path:
        return self.remote / "acme" / "shop.git"

    def remote_head(self, branch: str = BRANCH) -> str:
        return git(self.bare, "rev-parse", f"refs/heads/{branch}")

    @property
    def replies(self) -> list[dict[str, Any]]:
        return [
            c.json
            for c in self.fake.writes
            if c.method == "POST" and c.path == f"/repos/{self.fake.repo}/issues/1/comments"
        ]


def target_for(fake: FakeGitHub, remote: Path) -> GitHubTarget:
    return GitHubTarget(
        repo=fake.repo,
        token=TOKEN,
        api_url=API_URL,
        server_url=remote.as_uri(),
        transport=fake.transport,
    )


def build_world(root: Path, sample_python: Path, *, subdir: str = "") -> World:
    """PR #1 opened by `run_github` on a copy of the sample repo (under `subdir` of the
    git root, if given), with `main` and the PR branch on a bare remote under `root`."""
    git_root = root / "repo"
    repo = git_root / subdir if subdir else git_root
    shutil.copytree(
        SAMPLE_REPO,
        repo,
        ignore=shutil.ignore_patterns(".venv", ".pytest_cache", "__pycache__", ".DS_Store"),
    )
    git(git_root, "init", "-q", "-b", "main")
    git(git_root, "add", "-A")
    git(git_root, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "i")
    remote = root / "remote"
    (remote / "acme").mkdir(parents=True)
    git(remote / "acme", "init", "-q", "--bare", "shop.git")
    fake = FakeGitHub()
    asyncio.run(
        run_github(
            repo,
            load_manifest(MANIFEST),
            load_spec(OLD_SPEC),
            load_spec_document(NEW_SPEC),
            config=ApimendConfig(),
            target=target_for(fake, remote),
            python=sample_python,
        )
    )
    bare = remote / "acme" / "shop.git"
    git(git_root, "push", "-q", str(bare), "main:refs/heads/main")
    head = git(bare, "rev-parse", f"refs/heads/{BRANCH}")
    fake.set_pull(1, head_ref=BRANCH, head_sha=head, head_repo=fake.repo)
    return World(
        root=git_root, remote=remote, fake=fake, head=head, python=sample_python, subdir=subdir
    )


def copy_world(template: World, tmp_path: Path) -> World:
    root, remote = tmp_path / "repo", tmp_path / "remote"
    shutil.copytree(template.root, root, symlinks=True)
    shutil.copytree(template.remote, remote, symlinks=True)
    return World(
        root=root,
        remote=remote,
        fake=copy.deepcopy(template.fake),
        head=template.head,
        python=template.python,
        subdir=template.subdir,
    )


def add_comment(
    world: World,
    body: str,
    *,
    kind: str = "comment",
    association: str = "COLLABORATOR",
    user_type: str = "User",
) -> dict[str, Any]:
    return world.fake.add_comment(1, body, kind=kind, association=association, user_type=user_type)


def event_for(comment: Mapping[str, Any], *, on_pr: bool = True) -> dict[str, Any]:
    raw = {k: comment[k] for k in ("id", "user", "author_association", "body")}
    if comment["kind"] == "review":
        return {"action": "submitted", "review": raw, "pull_request": {"number": 1}}
    issue: dict[str, Any] = {"number": 1}
    if on_pr:
        issue["pull_request"] = {"url": "https://api.github.test/pulls/1"}
    return {"action": "created", "issue": issue, "comment": raw}


def output_model(args: Mapping[str, Any], calls: list[str] | None = None) -> FunctionModel:
    """A model that answers with its structured output at once."""

    def answer(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        if calls is not None:
            calls.append("called")
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, dict(args))])

    return FunctionModel(answer)


def fixer_model(
    edits: list[Edit],
    *,
    calls: list[str] | None = None,
    first: Callable[[], Awaitable[None]] | None = None,
    repair: list[Edit] | None = None,
) -> FunctionModel:
    """A Fixer that makes `edits` on its first revision call and `repair` on its second
    (later calls edit nothing). `first` runs once, before the first edit."""
    seen: list[str] = []

    async def script(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        if calls is not None:
            calls.append("called")
        if not seen and first is not None:
            await first()
        if not any(isinstance(m, ModelResponse) for m in messages):
            seen.append("call")
        todo = edits if len(seen) == 1 else (repair or []) if len(seen) == 2 else []
        done = sum(isinstance(m, ModelResponse) for m in messages)
        if done < len(todo):
            path, old, new = todo[done]
            args = {"path": path, "old_text": old, "new_text": new}
            return ModelResponse(parts=[ToolCallPart("edit_file", args)])
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"done": True})])

    return FunctionModel(script)


def models_for(
    edits: list[Edit],
    *,
    classify: Mapping[str, Any] | None = None,
    classifier_calls: list[str] | None = None,
    fixer_calls: list[str] | None = None,
    first: Callable[[], Awaitable[None]] | None = None,
    repair: list[Edit] | None = None,
) -> dict[ModelRole, ModelSpec]:
    models: dict[ModelRole, ModelSpec] = {
        "fixer": fixer_model(edits, calls=fixer_calls, first=first, repair=repair),
        "critic": output_model(ACCEPT),
    }
    if classify is not None:
        models["liaison"] = output_model(classify, classifier_calls)
    return models
