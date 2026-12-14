"""Fixtures shared by the orchestrator tests: the respond tests' PR (`respond_world`)."""

from __future__ import annotations

from pathlib import Path

import pytest
from respond_world import World, build_world, copy_world


@pytest.fixture(scope="module")
def template(tmp_path_factory: pytest.TempPathFactory, sample_python: Path) -> World:
    return build_world(tmp_path_factory.mktemp("respond"), sample_python)


@pytest.fixture
def world(template: World, tmp_path: Path) -> World:
    return copy_world(template, tmp_path)
