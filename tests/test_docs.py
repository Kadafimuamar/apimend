"""Doc checks: what the user-facing docs can get wrong mechanically (links, ids, lists that
must match the code). Wording and accuracy beyond these are for review."""

from __future__ import annotations

import re
from pathlib import Path

from apimend import cli
from apimend.tools.sandbox import ENV_ALLOWLIST

ROOT = Path(__file__).resolve().parents[1]
GUIDE = ROOT / "docs/guide.md"
DOCS: tuple[Path, ...] = (GUIDE,)

_LINK = re.compile(r"\]\(([^)\s]+)\)")


def _prose(path: Path) -> str:
    """The file's text with every run of whitespace as one space (wrapped lines joined)."""
    return " ".join(path.read_text(encoding="utf-8").split())


def _relative_links(path: Path) -> list[str]:
    """Markdown link targets in `path` that point into the repository (no scheme, not an
    in-page anchor), with any `#anchor` removed."""
    targets: list[str] = []
    for target in _LINK.findall(path.read_text(encoding="utf-8")):
        if target.startswith(("http://", "https://", "mailto:", "#")):
            continue
        targets.append(target.split("#", 1)[0])
    return targets


def test_relative_links_resolve() -> None:
    for doc in DOCS:
        for target in _relative_links(doc):
            assert (doc.parent / target).exists(), f"{doc.name}: {target}"


def test_guide_model_env_refusals_match_the_cli() -> None:
    text = GUIDE.read_text(encoding="utf-8")
    names = (
        *cli._OWN_CREDENTIALS,  # pyright: ignore[reportPrivateUsage]
        *cli._REDIRECT_NAMES,  # pyright: ignore[reportPrivateUsage]
    )
    for name in names:
        assert f"`{name}`" in text, name
    prefixes = (
        *cli._OWN_PREFIXES,  # pyright: ignore[reportPrivateUsage]
        *cli._REDIRECT_PREFIXES,  # pyright: ignore[reportPrivateUsage]
        *cli._LOADER_PREFIXES,  # pyright: ignore[reportPrivateUsage]
        "APIMEND_",
    )
    for prefix in prefixes:
        assert f"`{prefix}`" in text, prefix
    for name in ENV_ALLOWLIST:
        assert f"`{name}`" in text, name


def test_guide_keeps_the_readme_reference() -> None:
    text = _prose(GUIDE)
    facts = (
        "Re-run all jobs",
        "fetch-depth: 0",
        "apimend/state",
        "branches-ignore",
        "adoption: digest",
        "/apimend fix",
        "persistent self-hosted runner",
        "registry draft",
        "--pass-env",
        "binary",
    )
    for fact in facts:
        assert fact in text, fact
