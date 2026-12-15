from __future__ import annotations

import json
from typing import Any, get_args

import pytest
from pydantic import ValidationError

from apimend.config import ApimendConfig
from apimend.models import WritePlan
from apimend.models.write_plan import RespondPlan, parse_plan

SHA = "a" * 40
RUN_ID = "0123456789abcdef0123456789abcdef"


def _pr(**over: Any) -> dict[str, Any]:
    pr: dict[str, Any] = {
        "kind": "migration",
        "branch": "apimend/stripe/2026-01-01",
        "title": "Migrate Stripe",
        "body": "body",
        "draft": True,
        "commit_message": "fix: migrate",
        "files": ["app.py"],
        "diff": "--- a/app.py\n+++ b/app.py\n",
        "change_ids": ["stripe/2026-01-01/rename"],
        "actions": {"stripe/2026-01-01/rename": "draft_pr"},
    }
    pr.update(over)
    return pr


def _issue(**over: Any) -> dict[str, Any]:
    issue: dict[str, Any] = {"title": "t", "body": "b", "change_ids": ["x/y/z"]}
    issue.update(over)
    return issue


def _plan(**over: Any) -> dict[str, Any]:
    plan: dict[str, Any] = {
        "version": 1,
        "repo": "acme/app",
        "workflow_run_id": "123",
        "workflow_run_attempt": "1",
        "run_id": RUN_ID,
        "release_id": "stripe/2026-01-01",
        "base_sha": SHA,
        "manifest_ref": "main",
        "manifest_digest": "sha256:abc",
        "config_path": "apimend.yml",
        "working_directory": ".",
        "autonomy": "draft_pr",
        "pull_requests": [_pr()],
        "issues": [_issue()],
        "outcome_patches": [],
        "digest": None,
        "memory_write": True,
        "notes": [],
    }
    plan.update(over)
    return plan


def test_write_plan_round_trips_through_json() -> None:
    plan = WritePlan.model_validate(_plan())
    assert WritePlan.model_validate_json(plan.model_dump_json()) == plan


@pytest.mark.parametrize(
    "run_id",
    [
        "run-1",
        "",
        "0123456789ABCDEF0123456789ABCDEF",
        "01234567-89ab-cdef-0123-456789abcdef",
        "0" * 33,
    ],
)
def test_write_plan_run_id_is_a_uuid_in_hex(run_id: str) -> None:
    with pytest.raises(ValidationError, match="run_id"):
        WritePlan.model_validate(_plan(run_id=run_id))


def test_write_plan_refuses_unknown_fields() -> None:
    with pytest.raises(ValidationError):
        WritePlan.model_validate(_plan(surprise=1))
    with pytest.raises(ValidationError):
        WritePlan.model_validate(_plan(pull_requests=[_pr(surprise=1)]))


@pytest.mark.parametrize(
    "over",
    [
        {"pull_requests": [_pr()] * 3},
        {"pull_requests": [_pr(body="x" * 65_537)]},
        {"pull_requests": [_pr(diff="x" * 1_000_001)]},
        {"pull_requests": [_pr(files=["f"] * 1_001)]},
        {"pull_requests": [_pr(title="x" * 257)]},
        {"outcome_patches": [{"number": i, "outcome": None} for i in range(501)]},
        {"issues": [_issue()] * 201},
    ],
    ids=["prs", "body", "diff", "files", "title", "patches", "issues"],
)
def test_write_plan_enforces_caps(over: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        WritePlan.model_validate(_plan(**over))


def test_write_plan_accepts_caps_exactly() -> None:
    WritePlan.model_validate(
        _plan(
            pull_requests=[_pr(body="x" * 65_536, diff="x" * 1_000_000, title="x" * 256)] * 2,
            issues=[_issue()] * 200,
        )
    )


@pytest.mark.parametrize("sha", ["HEAD", "a" * 39, "A" * 40, "a" * 41])
def test_write_plan_refuses_a_bad_base_sha(sha: str) -> None:
    with pytest.raises(ValidationError):
        WritePlan.model_validate(_plan(base_sha=sha))


@pytest.mark.parametrize("field", ["working_directory", "config_path"])
@pytest.mark.parametrize("path", ["/etc", "a/../b", "..", "C:\\x", "\\x"])
def test_working_directory_and_config_path_are_relative(field: str, path: str) -> None:
    with pytest.raises(ValidationError):
        WritePlan.model_validate(_plan(**{field: path}))


def test_config_path_may_be_null_and_nested_paths_pass() -> None:
    plan = WritePlan.model_validate(_plan(config_path=None, working_directory="svc/api"))
    assert plan.config_path is None


def test_autonomy_literal_matches_config() -> None:
    plan_field = WritePlan.model_fields["autonomy"].annotation
    config_field = ApimendConfig.model_fields["autonomy"].annotation
    assert get_args(plan_field) == get_args(config_field) != ()


# --- the respond plan (S10 PR 3b) -------------------------------------------------------


def _report(passed: bool = True) -> dict[str, Any]:
    status = "passed" if passed else "failed"
    return {
        "checks": [
            {"name": name, "status": status, "summary": "ok"}
            for name in ("secret_guard", "tests", "contract")
        ]
    }


def _respond(**over: Any) -> dict[str, Any]:
    plan: dict[str, Any] = {
        "version": 1,
        "kind": "respond",
        "repo": "acme/app",
        "workflow_run_id": "123",
        "workflow_run_attempt": "1",
        "run_id": RUN_ID,
        "pr": 7,
        "head_ref": "apimend/acmepay-2026-11-01",
        "head_sha": SHA,
        "working_directory": ".",
        "answered": [11, 12],
        "requests": 1,
        "revision": {"files": ["app.py"], "diff": "--- a/app.py\n+++ b/app.py\n"},
        "reply": {"verification": _report(), "notes": ["a note"], "cost": "$0.0100"},
    }
    plan.update(over)
    return plan


def _empty_respond(**over: Any) -> dict[str, Any]:
    plan = _respond(
        pr=0, head_ref="", head_sha="", answered=[], requests=0, revision=None, reply=None
    )
    plan.update(over)
    return plan


def test_respond_plan_round_trips() -> None:
    plan = RespondPlan.model_validate(_respond())
    again = parse_plan(plan.model_dump_json())
    assert isinstance(again, RespondPlan)
    assert again == plan


def test_parse_plan_dispatches_on_kind() -> None:
    without = _plan()
    assert isinstance(parse_plan(json.dumps(without)), WritePlan)
    assert parse_plan(json.dumps(without)).kind == "run"
    assert isinstance(parse_plan(json.dumps(_plan(kind="run"))), WritePlan)
    assert isinstance(parse_plan(json.dumps(_respond())), RespondPlan)
    with pytest.raises(ValidationError):
        parse_plan(json.dumps(_plan(kind="other")))
    with pytest.raises(ValidationError):
        parse_plan("{not json")
    with pytest.raises(ValidationError):
        parse_plan("[]")


@pytest.mark.parametrize(
    "over",
    [
        {"reply": None},
        {"reply": {"verification": None, "notes": [], "cost": None}},
        {"reply": {"verification": _report(passed=False), "notes": [], "cost": None}},
        {"requests": 3},
        {"answered": [11, 11]},
        {"answered": list(range(1, 102)), "requests": 1},
        {"requests": 0},
        {"head_sha": "A" * 40},
        {"run_id": "x" * 32},
        {"working_directory": "/abs"},
        {"working_directory": "a/../b"},
        {"surprise": 1},
        {"pr": 0},
        {"head_ref": ""},
        {"head_sha": ""},
    ],
)
def test_respond_plan_invariants(over: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        RespondPlan.model_validate(_respond(**over))


def test_respond_plan_with_a_reply_and_no_revision_is_valid() -> None:
    plan = RespondPlan.model_validate(
        _respond(revision=None, reply={"verification": None, "notes": ["x"], "cost": None})
    )
    assert plan.revision is None


def test_empty_respond_plan() -> None:
    plan = RespondPlan.model_validate(_empty_respond())
    assert plan.reply is None
    with pytest.raises(ValidationError):
        RespondPlan.model_validate(_empty_respond(answered=[1]))
    with pytest.raises(ValidationError):
        RespondPlan.model_validate(_empty_respond(revision={"files": ["a"], "diff": "d"}))


@pytest.mark.parametrize(
    "over",
    [
        {"reply": {"verification": _report(), "notes": ["n"] * 51, "cost": None}},
        {"reply": {"verification": _report(), "notes": ["n" * 2001], "cost": None}},
        {"reply": {"verification": _report(), "notes": [], "cost": "c" * 65}},
        {"revision": {"files": [], "diff": "d"}},
        {"revision": {"files": ["a"], "diff": ""}},
    ],
)
def test_respond_plan_caps(over: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        RespondPlan.model_validate(_respond(**over))
