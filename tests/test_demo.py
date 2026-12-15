"""`apimend demo`: a full keyless fix on the bundled demo shop."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

import pytest
from typer.testing import CliRunner

from apimend import cli
from apimend.cli import app
from apimend.orchestrator import demo
from apimend.tools import sandbox

ROOT = Path(__file__).resolve().parents[1]
runner = CliRunner()


def test_bundled_specs_match_the_test_fixtures() -> None:
    for name in ("openapi-2026-05-01.json", "openapi-2026-11-01.json"):
        bundled = (demo.DEMO_DIR / name).read_bytes()
        assert bundled == (ROOT / "tests/fixtures/acmepay" / name).read_bytes(), name


def test_demo_fixes_and_verifies_the_shop_without_a_model(tmp_path: Path) -> None:
    result = runner.invoke(app, ["demo", "--dir", str(tmp_path / "demo")])

    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    # The result comes first, before any detail.
    assert lines[0].startswith("✓ Verified: 3 call sites rewritten in 2 files"), lines[:3]
    assert "no model, no API key" in lines[0]
    assert '"source"' in result.stdout
    assert '"payment_method"' in result.stdout
    assert "note:" not in result.output
    shop = tmp_path / "demo" / "acme-shop"
    branches = asyncio.run(sandbox.run_git(["branch", "--list", "apimend/*"], cwd=shop))
    assert "apimend/acmepay-2026-11-01" in branches
    assert (tmp_path / "demo" / "apimend-report.md").is_file()
    assert len(lines) <= 24  # one screen


def test_demo_commits_as_apimend_without_a_git_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A fresh machine or CI runner has no user.name/user.email; the demo must not need one.
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home))

    result = runner.invoke(app, ["demo", "--dir", str(tmp_path / "demo")])

    assert result.exit_code == 0, result.output
    shop = tmp_path / "demo" / "acme-shop"
    author = asyncio.run(sandbox.run_git(["log", "-1", "--format=%an <%ae>", "main"], cwd=shop))
    assert author.strip() == "apimend <apimend@localhost>"


def test_demo_refuses_a_non_empty_dir(tmp_path: Path) -> None:
    (tmp_path / "keep.txt").write_text("mine", encoding="utf-8")

    result = runner.invoke(app, ["demo", "--dir", str(tmp_path)])

    assert result.exit_code == 1
    assert "not empty" in result.stderr
    assert (tmp_path / "keep.txt").read_text(encoding="utf-8") == "mine"


def test_demo_names_the_missing_test_tools(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(demo, "missing_tools", lambda: ["respx"])

    result = runner.invoke(app, ["demo", "--dir", str(tmp_path / "demo")])

    assert result.exit_code == 1
    plain = " ".join(re.sub(r"[│╭╮╰╯─]", " ", result.stderr).split())
    assert "respx" in plain
    assert "apimend[demo]" in plain
    assert not (tmp_path / "demo").exists()


def test_missing_tools_is_empty_in_the_dev_environment() -> None:
    assert demo.missing_tools() == []


def test_demo_is_a_listed_command() -> None:
    assert "demo" in {c.callback.__name__ for c in cli.app.registered_commands if c.callback}
