# Two-job split of `respond` (S10 PR 3b) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Split the Action's `respond` the way PR 3a split `run`. A read-only `respond` job revises and verifies the PR and writes a `RespondPlan`. The existing `publish` job re-checks that plan against GitHub, pushes one commit with a lease and posts the reply.

**Architecture:** `revise_pr` stops before the commit. `prepare_respond` (in `orchestrator/respond.py`) returns a `RespondPlan`. The new `orchestrator/respond_publish.py` re-checks the plan and does both writes. `respond_github` (local, one process) is prepare followed by publish. `apimend publish` reads either kind of plan and dispatches on its `kind`.

**Tech Stack:** Python 3.11+, Pydantic v2, typer, git plumbing through `tools/sandbox.py`, and the GitHub API through `tools/github.py`.

**Spec:** `docs/superpowers/specs/2026-12-11-s10d-two-job-split-design.md`, section "Design (PR 3b: respond)". The PR 3a sections give the shared rules.

## Global Constraints

- CLAUDE.md hard rules:
  - `models/` imports nothing from the package.
  - `tools/` never calls an LLM.
  - Shell out only through `tools/sandbox.py`, never with `shell=True`.
  - Never log request bodies, headers or tokens.
  - Never touch secrets: every committed diff passes `tools/secret_guard.py`.
  - Never auto-merge.
  - Memory stores metadata only.
  - No new runtime dependency.
- Publish takes every trusted input from its own job, never from the plan:
  - the PR number comes from this job's event payload (`GITHUB_EVENT_PATH`);
  - the working directory comes from its `--working-directory`;
  - the run is identified by `GITHUB_RUN_ID` and `GITHUB_RUN_ATTEMPT`.
- Publish builds every marker itself: the reply marker comes from `run_id` and `answered`.
  - No plan text may carry `META_PREFIX`, `DIGEST_PREFIX` or `REPLY_PREFIX`. Here, plan text means a note, a check summary, a Critic objection or the cost.
- Every refusal is a `PlanRefused`, raised before any GitHub write or push, whose message starts `plan refused (<check>): `. A value quoted from the plan goes through `_shown` (100-character cut).
- A respond plan gets no `GITHUB_SHA` check, and publish reads no checkout for it.
- Artifact name and file paths are PR 3a's:
  - the artifact is `apimend-plan-${{ github.run_id }}-${{ github.run_attempt }}`;
  - prepare writes `$RUNNER_TEMP/apimend-plan.json`;
  - publish reads `$RUNNER_TEMP/apimend-plan/apimend-plan.json`.
- Commit messages use Conventional Commits and end with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- Never quote exploit or probe steps in code, comments, tests or docs.
- Gate before each commit:
  - `uv run ruff check . && uv run ruff format --check . && uv run pyright` are clean;
  - the task's tests pass;
  - before the last commit, the full `uv run pytest`.

## Review Focus

1. **A repo in a subdirectory** (`working_directory` = `svc`). Prepare's diff, the commit, the scope and the guards all use the same prefix. Expect: the commit lands and the scope is measured inside `svc`. Test: Task 2, `test_publish_respond_in_a_subdirectory`.
2. **A revision that only adds a new test file.** The file is outside the PR's files but is a test file. Expect: pushed. A `conftest.py` is refused. Test: Task 2, `test_publish_respond_scope`.
3. **Two runs overlapping on one PR.** The second plan's comments were answered meanwhile. Expect: refused before any write, and the message tells the user to comment again. Test: Task 2, `test_publish_respond_refuses_comments_answered_meanwhile`.
4. **A plan with a reply but no revision** (not verified, an error note, a release mismatch). Expect: only the reply is posted, with no fetch and no push. Test: Task 2, `test_publish_respond_reply_only`.
5. **An ignored or empty event.** The plan's `reply` is None. Expect: `apimend publish` exits 0 with no GitHub request beyond the read checks, and the prepare job still uploads a plan. Test: Task 4, `test_publish_cli_empty_respond_plan`.

---

### Task 1: The respond plan model

**Files:**
- Modify: `src/apimend/models/write_plan.py`
- Test: `tests/models/test_write_plan.py`

**Interfaces:**
- Produces:
  - `WritePlan.kind: Literal["run"] = "run"`.
  - `MAX_NOTES = 50`, `MAX_NOTE_CHARS = 2000`, `MAX_COST_CHARS = 64`.
  - `PlannedRevision(files: list[str] (max MAX_FILES, min 1), diff: str (max MAX_DIFF_CHARS, min 1))`.
  - `PlannedReply(verification: VerificationReport | None, notes: list[str] (max MAX_NOTES, each max MAX_NOTE_CHARS), cost: str | None (max MAX_COST_CHARS))`.
  - `RespondPlan` with fields `version: Literal[1]`, `kind: Literal["respond"]`, `repo`, `workflow_run_id: str | None`, `workflow_run_attempt: str | None`, `run_id` (32 hex, as `WritePlan`), `pr: int (>= 0)`, `head_ref: str (max MAX_TITLE_CHARS)`, `head_sha` (40 hex, or "" in an empty plan), `working_directory` (`_check_relative`), `answered: list[int] (max MAX_REPLY_ANSWERED = 100)`, `requests: int (>= 0)`, `revision: PlannedRevision | None`, `reply: PlannedReply | None`.
  - `parse_plan(text: str) -> WritePlan | RespondPlan`.
  - `VerificationReport` comes from `apimend.models.verification`, which is allowed inside `models/`.
  - `MAX_REPLY_ANSWERED` is defined in `tools/github.py`, and `models/` must not import it. Define `MAX_ANSWERED = 100` here, and add an assert in the Task 2 module that `MAX_ANSWERED == MAX_REPLY_ANSWERED`.

- [ ] **Step 1: Write failing tests** in `tests/models/test_write_plan.py`:
  - `test_respond_plan_round_trips`: a full `RespondPlan` survives `model_dump_json` followed by `parse_plan`, and comes back as a `RespondPlan` equal to the original.
  - `test_parse_plan_dispatches_on_kind`: a `WritePlan` JSON without `kind` parses as a `WritePlan`, as does one with `"kind": "run"`. `"kind": "respond"` parses as a `RespondPlan`. `"kind": "other"` raises `ValidationError`, as does invalid JSON.
  - `test_respond_plan_invariants`, each case raising `ValidationError`:
    - a `revision` with `reply` None;
    - a `revision` whose `reply.verification` is None or has `passed` False;
    - `requests > len(answered)`;
    - `answered` with a duplicate id;
    - 101 answered ids;
    - a `revision` with `requests == 0`;
    - a bad `head_sha` or `run_id`;
    - an absolute `working_directory` or one containing `..`;
    - an extra field;
    - a plan with a `reply` and `pr == 0`, `head_ref == ""` or `head_sha == ""`.
  - `test_empty_respond_plan`: `reply=None`, `revision=None`, `answered=[]`, `requests=0`, `pr=0`, `head_ref=""` and `head_sha=""` is valid. This is the plan of an ignored event, written before the PR is known. The same plan with `answered=[1]` raises `ValidationError`.
  - `test_respond_plan_caps`, each case raising `ValidationError`: 51 notes, a 2001-character note, a 65-character cost, and a `PlannedRevision` with an empty `files` or `diff`.
- [ ] **Step 2: Run** `uv run pytest tests/models/test_write_plan.py -q`. Expect the new tests to fail with ImportError.
- [ ] **Step 3: Implement** the models with a `model_validator(mode="after")` on `RespondPlan` for the cross-field rules. A plan with a `reply` needs `pr >= 1`, a non-empty `head_ref` and a 40-hex `head_sha`. A plan without one has no `revision` and no `answered`. For `parse_plan`, read `kind` with `json.loads` (invalid JSON raises `ValidationError` through `WritePlan.model_validate_json(text)`), then call `RespondPlan.model_validate_json(text)` when it is `"respond"`, otherwise `WritePlan.model_validate_json(text)`. An unknown `kind` fails on WritePlan's `Literal`.
- [ ] **Step 4: Run** the same command. Expect PASS.
- [ ] **Step 5: Commit** `feat(models): the respond plan`.

### Task 2: Publish for a respond plan

**Files:**
- Create: `src/apimend/orchestrator/respond_publish.py`
- Create: `tests/respond_world.py`. Move `World`, `_target` (as `target_for`), `_comment` (as `add_comment`), `_event` (as `event_for`), `_output`, `_fixer`, `_models`, `ACCEPT` and the template builder (as `build_world(root: Path, sample_python: Path) -> World`) out of `tests/orchestrator/test_respond.py`. The test file imports them back, so the existing tests are unchanged.
- Create: `tests/orchestrator/conftest.py`, holding the `template` (module scope) and `world` fixtures moved from `test_respond.py`.
- Modify:
  - `src/apimend/orchestrator/publish.py`:
    - add a public `check_run`, and make `_check_run` call it;
    - add a public `check_no_markers`, and use it in `_trusted_body`;
    - make `shown` a public alias of `_shown`.
  - `src/apimend/tools/sandbox.py`: add `files_between`.
  - `src/apimend/agents/liaison.py`: `render_reply` takes `request_count: int` in place of `requests`. Update the `respond.py` caller to pass `len(requests)`, and the two calls in `tests/agents/test_liaison.py`.
  - `src/apimend/orchestrator/respond.py`: rename `_pull_refusal` to the public `pull_refusal`, and update the `render_reply` call.
- Test: `tests/orchestrator/test_respond_publish.py`, `tests/tools/test_sandbox.py`

**Interfaces:**
- Consumes: Task 1's `RespondPlan`, `PlannedRevision` and `PlannedReply`.
- Produces:
  - `check_run(plan: WritePlan | RespondPlan, *, repo: str, strict: bool, workflow_run_id: str | None, workflow_run_attempt: str | None) -> None`. Its refusal labels are PR 3a's (`repo`, `workflow run`).
  - `check_no_markers(text: str, what: str) -> None` raises `PlanRefused("plan refused (markers): <what> carries an apimend marker")` if any of the three prefixes appears.
  - `sandbox.files_between(git_root: Path, base: str, head: str, prefix: str) -> list[str]`: the sorted paths, relative to `prefix`, that differ between the two commits under `prefix`. It uses `--no-renames` and `-z`, and `_check_rev` on both commits.
  - `@dataclass(frozen=True) class RespondContext` with fields `repo: str`, `strict: bool`, `workflow_run_id: str | None`, `workflow_run_attempt: str | None`, `working_directory: str`, `event: Mapping[str, Any]`.
  - `async def publish_respond(plan: RespondPlan, *, target: GitHubTarget, ctx: RespondContext) -> RespondResult`.

The order of checks in `publish_respond`, all before any write:
1. Run `check_run`.
2. Compare the working directory: normalize both with `_checkout_relative` and refuse a mismatch, using PR 3a's `working directory` label.
3. If `plan.reply is None`, return `RespondResult(action="nothing_to_do", reason="nothing to publish")` with no GitHub request.
4. The event: call `screen_event(ctx.event)`.
   - An `ignored` result is refused with the `event` label.
   - Its `pr` must equal `plan.pr`.
   - `has_write_access(event.author)` must hold, or the plan is refused with the `commenter` label.
5. The PR: `get_pull(plan.pr)` must pass `_pull_refusal` (import it, renamed to public `pull_refusal` in `respond.py`) and have `pull.head_ref == plan.head_ref`. Otherwise refuse with the `pull request` label.
6. The comments: let `live` be the ids from `unanswered_comments(plan.pr, replier=pull.author)` whose author `has_write_access`. If any id in `plan.answered` is missing from `live`, refuse with the `comments` label. The message ends "they may have been answered by another run; comment again to retry".
7. Run `check_no_markers` over every note, every check summary in the report, every Critic objection's text, and the cost.
8. The revision, if there is one:
   - Make a scratch repo with `tempfile.TemporaryDirectory` and `git init -q` through `sandbox.run_git`.
   - Call `fetch_refs` for `[plan.head_ref, pull.base_ref]`. A `GitHubError` here is not a refusal: skip the push and reply with `error_note(exc)`, as today.
   - If the fetched head is not `plan.head_sha`, the result is `moved` and nothing is pushed.
   - Otherwise:
     - build the commit with `commit_from_diff(scratch, base=head_sha, prefix=plan.working_directory normalized, diff, files, message=revision_message(plan.run_id))`;
     - run `find_commit_violations(...)` and add `find_violations(diff)`;
     - check the scope: `files_between(scratch, merge_base(scratch, head, base), head, prefix)` gives the PR's files. Every revision file must be in it or be a test file (`is_test_file`), and never be named `conftest.py`.
   - A `SandboxError` means a `diff` refusal. Guard hits mean a `secret guard` refusal. A file out of scope means a `scope` refusal.
9. Write:
   - Call `push_commit(scratch, branch=plan.head_ref, sha, expected_sha=plan.head_sha)`. `BranchMovedError` means `moved`.
   - Build the reply with `render_reply(RevisionResult(pushed, files, verification, notes, moved), plan.requests, plan.run_id, plan.reply.cost)`.
   - Post it with `post_reply(plan.pr, body, ReplyMeta(run_id=plan.run_id, answered=plan.answered))`, retrying once if the push succeeded, as today's `reply` closure does.

- [ ] **Step 1: Write failing tests.**
  - In `tests/tools/test_sandbox.py`, `test_files_between`: between two commits it lists a modified file and an added file, and lists a renamed file as both the old and new paths. Files outside the prefix are left out, and the listed paths are relative to the prefix.
  - In `tests/orchestrator/test_respond_publish.py`, using the `world` fixture and `respond_world` helpers. Build a plan for each test with a helper `_plan(world, **update) -> RespondPlan`. The helper:
    - writes the edit in a worktree at `world.head`;
    - takes `sandbox.diff`;
    - passes it with `files` and a passed `VerificationReport` (checks `secret_guard`, `tests` and `contract` all passed);
    - sets `answered` to the ids of comments it added with `add_comment`.

    The tests:
  - `test_publish_respond_pushes_and_replies`:
    - the remote head is a new commit whose parent is `world.head`, with message `revision_message(run_id)`;
    - one reply whose marker is `(run_id, answered)`, and whose body contains `Pushed <sha7>`.
  - `test_publish_respond_reply_only`: a plan with `revision=None` and notes `["x"]` posts one reply whose body contains `x`, and the remote's refs are unchanged.
  - `test_publish_respond_moved`: the remote branch moves after the plan is built. Nothing is pushed, and the reply contains the moved text.
  - Parametrized `test_publish_respond_refuses`. For each case it asserts `PlanRefused` with the label, `fake.writes == []` and the remote head unchanged:
    - event for PR 2 (`event`);
    - commenter without write access (`commenter`);
    - PR closed, without the label, or with another `head_ref` (`pull request`);
    - an answered id that is not a comment on the PR (`comments`);
    - a note containing `REPLY_MARKER` (`markers`);
    - a diff that does not apply, or touches a file not on `files` (`diff`);
    - a revision adding a hard-coded token where an env var read was (`secret guard`);
    - a revision touching a file outside the PR that is not a test (`scope`);
    - a `conftest.py` (`scope`);
    - another repo (`repo`);
    - a working-directory mismatch (`working directory`);
    - a strict context with another run attempt (`workflow run`).
  - `test_publish_respond_refuses_comments_answered_meanwhile`: post a reply marker answering the plan's ids (as the PR's author) before publishing. Expect a `comments` refusal whose message contains "comment again", and no write.
  - `test_publish_respond_scope`: adding a new `tests/test_new.py` is pushed. Adding `tests/conftest.py` is refused with `scope`.
  - `test_publish_respond_in_a_subdirectory`: `build_world` with the sample repo under `svc/` (add a `subdir: str = ""` parameter to `build_world`) and `working_directory="svc"`. The commit lands, and its changed path is `svc/<file>`.
  - `test_publish_respond_empty_plan`: `reply=None` returns `nothing_to_do`, and `fake.calls == []`.
- [ ] **Step 2: Run** `uv run pytest tests/orchestrator/test_respond_publish.py tests/tools/test_sandbox.py -k "files_between or respond" -q`. Expect the new tests to fail.
- [ ] **Step 3: Implement** the interfaces above. The move of shared test helpers must leave `uv run pytest tests/orchestrator/test_respond.py -q` green with no test edits beyond imports.
- [ ] **Step 4: Run** the step 2 command, `tests/orchestrator/test_respond.py` and `tests/agents/test_liaison.py`. Expect PASS.
- [ ] **Step 5: Commit** `feat(orchestrator): publish a respond plan`.

### Task 3: Prepare for respond, and the in-process path

**Files:**
- Modify: `src/apimend/orchestrator/revise.py`, `src/apimend/orchestrator/respond.py`
- Test: `tests/orchestrator/test_respond.py`

**Interfaces:**
- Consumes: Task 1's models, and Task 2's `publish_respond`, `RespondContext` and `pull_refusal`.
- Produces:
  - `revise_pr(...)` keeps its parameters but returns `Revision`, a frozen dataclass in `revise.py` with fields `result: RevisionResult` (never `pushed` or `moved`), `head: str` and `diff: str | None`. `diff` holds the verified, in-scope revision diff (relative to the repo dir); it is None when nothing is to be committed. The commit and push code moves out. `push_commit` and `commit_detached` are no longer imported there.
  - `@dataclass(frozen=True) class PreparedRespond` with fields `plan: RespondPlan` and `result: RespondResult`. `result` is the ignored or nothing-to-do outcome, or a `replied` placeholder when there is a reply to publish. It always carries the budget.
  - `async def prepare_respond(repo, manifest, from_spec, to_spec, *, event, config, target, working_directory: str, workflow_run_id: str | None = None, workflow_run_attempt: str | None = None, python=None, test_env=None, from_document=None, use_llm=True, models=None, learned_store=None) -> PreparedRespond`. It makes no GitHub write and no push.
  - `respond_github` keeps its signature. It calls `prepare_respond` with `working_directory` from `checkout_location(repo)`. If the plan has a reply, it calls `publish_respond` with a non-strict `RespondContext(event=event, …)` and returns that result with prepare's budget. Otherwise it returns prepare's result.

- [ ] **Step 1: Write failing tests** in `tests/orchestrator/test_respond.py`:
  - `test_prepare_respond_writes_nothing`: for an event that leads to a verified revision, `prepare_respond` returns a plan whose `revision.files` are the edited files. `fake.writes == []`, and the remote head is unchanged.
  - `test_respond_plan_survives_the_job_boundary`: for the same event, run `prepare_respond`. Pass `parse_plan(plan.model_dump_json())` to `publish_respond` with a strict `RespondContext` (same run id and attempt, `event` = the event). The remote head and reply match what `respond_github` produces in the existing push test.
  - `test_prepare_respond_ignored_event_plans_nothing`: a bot comment gives `plan.reply is None` and `result.action == "ignored"`.
- [ ] **Step 2: Run** `uv run pytest tests/orchestrator/test_respond.py -q`. Expect the new tests to fail.
- [ ] **Step 3: Implement.** Move today's body of `respond_github` up to the `reply` closure into `prepare_respond`, which builds the plan instead of posting:
  - release mismatch, no fixer, `_KNOWN_ERRORS` and not verified all give `revision=None` with the reply parts;
  - `BranchMovedError` cannot happen in prepare any more, so remove that branch.

  Every existing test in the file must pass unchanged. They exercise the in-process path, which now goes through `publish_respond`.
- [ ] **Step 4: Run** `uv run pytest tests/orchestrator/test_respond.py tests/orchestrator/test_respond_publish.py -q`. Expect PASS.
- [ ] **Step 5: Commit** `feat(orchestrator): prepare a respond plan; respond is prepare then publish`.

### Task 4: The CLI

**Files:**
- Modify: `src/apimend/cli.py`
- Test: `tests/test_respond_cli.py`, `tests/test_run_cli.py`

**Interfaces:**
- Consumes: Task 1's `parse_plan`, Task 2's `publish_respond` and `RespondContext`, and Task 3's `prepare_respond`.
- Produces:
  - `apimend respond … --plan-out PATH` runs prepare only. With `GITHUB_ACTIONS=true` it applies `_require_workspace_root` first, as `prepare` does.
    - It writes the plan with `_write_plan` (widened to `WritePlan | RespondPlan`), mode 0600, `O_NOFOLLOW`.
    - It prints `<action>: <reason>` and, when a model ran, the cost line.
    - It exits 0 for ignored, nothing to do and planned replies.
    - It writes a plan even for an ignored event: screening happens before the manifest load, so that plan is Task 1's empty plan (`pr=0`, `head_ref=""`, `head_sha=""`, `reply=None`).
  - `_load_plan` returns `WritePlan | RespondPlan` through `parse_plan`.
  - `apimend publish --base-only` prints `base=<sha>` then `kind=run` for a run plan, as today. For a respond plan it prints only `kind=respond` and does no `GITHUB_SHA` check.
  - `apimend publish` (send) on a respond plan:
    - needs neither `--checkout` nor `--manifest`, and accepts and ignores `--checkout`, `--manifest` and `--config`;
    - reads the event with `_read_event(None)` (`GITHUB_EVENT_PATH`);
    - builds a strict `RespondContext` with `working_directory` from `--working-directory`;
    - prints `<action>: <reason>`.

- [ ] **Step 1: Write failing tests.**
  - `tests/test_respond_cli.py`:
    - `test_respond_cli_plan_out_writes_the_plan`: `prepare_respond` is monkeypatched to return a fixed `PreparedRespond`. The file mode is 0600, `parse_plan` reads it back as the same plan, and the exit code is 0.
    - `test_respond_cli_plan_out_ignored_event`: a bot comment event with no manifest loaded. A plan with `reply is None` is written, and the exit code is 0.
    - `test_respond_cli_plan_out_needs_workspace_root_in_actions`: mirrors the `prepare` test of the same name.
  - `tests/test_run_cli.py`:
    - update the `--base-only` tests to expect `base=<sha>\nkind=run`;
    - `test_publish_cli_base_only_respond_plan` prints `kind=respond` even when `GITHUB_SHA` differs from everything in the plan;
    - `test_publish_cli_respond_plan` monkeypatches `publish_respond`. It is called with a strict context whose `event` is the file at `GITHUB_EVENT_PATH` and whose `working_directory` is the option's value. No `--checkout` or `--manifest` is needed;
    - `test_publish_cli_empty_respond_plan` runs with no monkeypatch on a plan with `reply=None`. It exits 0, prints `nothing_to_do: nothing to publish`, and the fake sees no calls.
- [ ] **Step 2: Run** `uv run pytest tests/test_respond_cli.py tests/test_run_cli.py -q`. Expect the new tests to fail.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** the same command. Expect PASS.
- [ ] **Step 5: Commit** `feat(cli): respond --plan-out and publish for respond plans`.

### Task 5: The Action, the example workflow, the end-to-end test and the docs

**Files:**
- Modify: `action.yml`, `action/entrypoint.sh`, `examples/workflows/apimend-respond.yml`, `README.md`, `docs/design-doc.md`, `IMPLEMENTATION_PLAN.md`
- Test: `tests/test_action.py`, `tests/test_two_job_e2e.py`

**Interfaces:**
- Consumes: everything above.
- Produces:
  - `entrypoint.sh`: `respond` gets `--plan-out "$plan_file"`, like `prepare`, and the same refusal of an absolute `working-directory`.
  - `action.yml`:
    - "Upload the plan" runs `if: inputs.command == 'prepare' || inputs.command == 'respond'`;
    - "Check out the base commit" runs `if: inputs.command == 'publish' && steps.base.outputs.kind == 'run'`;
    - update the `command` and `manifest` input descriptions.
  - `examples/workflows/apimend-respond.yml`:
    - top-level `permissions: {}`;
    - the job `respond` keeps today's `if:`, concurrency group `apimend-pr-<n>`, checkout of the default branch with `fetch-depth: 0` and `persist-credentials: false`, `uv sync`, and `command: respond`. Its permissions are `contents: read`, `pull-requests: read` and `issues: read`;
    - the job `publish` has `needs: respond`, permissions `contents: write`, `pull-requests: write` and `issues: write`, and concurrency group `apimend-pr-${{ github.event.issue.number || github.event.pull_request.number }}-publish` with `cancel-in-progress: false`. Its one step is `uses: manohosnyy/apimend@v0.1.0` with `command: publish` and the same `manifest` as the respond job.

- [ ] **Step 1: Write failing tests** in `tests/test_action.py`:
  - `test_respond_workflow_has_two_jobs`: checks the permissions above, `needs`, both concurrency groups, and that the publish job has a single step with no `model-env`;
  - `test_entrypoint_builds_respond_argv`: `--plan-out /rt/apimend-plan.json` is present;
  - `test_respond_uploads_the_plan`: the upload step's `if` covers respond;
  - `test_publish_skips_the_checkout_for_a_respond_plan`: the checkout step's `if` is the expression above.

  In `tests/test_two_job_e2e.py`, add `test_respond_two_jobs_end_to_end`. It follows the PR 3a e2e test and uses `respond_world`:
  - the respond prepare goes through the entrypoint argv and the real CLI, The models come from monkeypatching `apimend.orchestrator.respond.build_stages` with a wrapper that calls the real one with `models=_models(edits)` and `use_llm=True` forced into its keyword arguments;
  - the plan file moves to the publish job's `RUNNER_TEMP`;
  - the `--base-only` step prints `kind=respond`;
  - the send step pushes and replies.
- [ ] **Step 2: Run** `uv run pytest tests/test_action.py tests/test_two_job_e2e.py -q`. Expect the new tests to fail.
- [ ] **Step 3: Implement** the Action and workflow changes, then the docs:
  - `docs/design-doc.md`:
    - v0.23 changelog line;
    - §13 row "Two-job split of respond (S10 PR 3b)", with the checks and the residual in spec words;
    - §4 hand-off subsection gains respond;
    - §7 gains `orchestrator/respond_publish.py`.
  - `README.md`: the respond section describes two jobs, and that `publish` needs the same `manifest`.
  - `IMPLEMENTATION_PLAN.md`: tick the S10 PR 3b item.
- [ ] **Step 4: Run** the full gate: `uv run ruff check . && uv run ruff format --check . && uv run pyright && uv run pytest -q`. Expect everything to pass.
- [ ] **Step 5: Commit** `feat(action): respond runs as two jobs`.
