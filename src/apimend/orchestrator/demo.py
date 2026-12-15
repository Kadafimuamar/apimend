"""`apimend demo`: the deterministic pipeline on a bundled demo shop, with no model.

The shop (`demo/project`) is copied into a fresh git repository, then fixed for AcmePay
2026-11-01 exactly as `apimend fix --local --static` would, with the bundled specs. Its
tests run with this interpreter, so they need pytest and respx: the `demo` extra.
"""

from __future__ import annotations

import importlib.util
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path

from apimend.config import ApimendConfig
from apimend.errors import ConfigError
from apimend.models import ChangeEvent
from apimend.orchestrator.pipeline import FixResult
from apimend.orchestrator.pipeline import fix as run_fix
from apimend.orchestrator.stages import build_stages
from apimend.registry.loader import load_manifest, resolve_manifest
from apimend.tools import sandbox
from apimend.tools.openapi_spec import SpecIndex, load_spec_document

DEMO_DIR = Path(__file__).resolve().parent.parent / "demo"
DEMO_MANIFEST = "acmepay/acmepay-2026-11-01"
SHOP = "acme-shop"
# What the shop's tests import besides httpx (a dependency of apimend itself).
TEST_TOOLS = ("pytest", "respx")


def missing_tools() -> list[str]:
    """The test tools this interpreter lacks."""
    return [name for name in TEST_TOOLS if importlib.util.find_spec(name) is None]


@dataclass(frozen=True)
class DemoResult:
    shop: Path
    fix: FixResult
    changes: list[ChangeEvent]  # the changes that had call sites


def _prepare(dest: Path) -> Path:
    if dest.exists() and (not dest.is_dir() or any(dest.iterdir())):
        raise ConfigError(f"demo directory {dest} is not empty")
    shop = dest / SHOP
    shutil.copytree(
        DEMO_DIR / "project", shop, ignore=shutil.ignore_patterns("__pycache__", "*.pyc")
    )
    return shop


async def run_demo(dest: Path) -> DemoResult:
    """Copy the shop under `dest` (absent or empty), commit it, and fix it."""
    shop = _prepare(dest)
    await sandbox.run_git(["init", "--quiet", "--initial-branch=main"], cwd=shop)
    await sandbox.run_git(["add", "--all"], cwd=shop)
    await sandbox.run_git(
        ["commit", "--quiet", "-m", "acme-shop on AcmePay 2026-05-01"],
        cwd=shop,
        env=sandbox.BOT_IDENTITY,  # the machine may have no git identity (CI, a fresh install)
    )
    manifest = load_manifest(resolve_manifest(DEMO_MANIFEST))
    from_document = load_spec_document(DEMO_DIR / "openapi-2026-05-01.json")
    to_document = load_spec_document(DEMO_DIR / "openapi-2026-11-01.json")
    from_index = SpecIndex.from_document(from_document)
    python = Path(sys.executable)
    stages = build_stages(
        ApimendConfig(),
        from_spec=from_index,
        to_spec=to_document,
        python=python,
        test_env={},
        from_document=from_document,
        use_llm=False,
    )
    result = await run_fix(
        shop,
        manifest,
        from_index,
        to_document,
        python=python,
        test_env={},
        from_document=from_document,
        stages=stages,
    )
    fixed = {plan.change_id for plan in result.state.plans}
    changes = [e for e in result.state.events if e.change_id in fixed]
    return DemoResult(shop=shop, fix=result, changes=changes)
