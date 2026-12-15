# S10 PR 3: two-job split for the Action (security review F2)

Date: 2026-12-11. Status: PR 3a approved and merged (#22); the PR 3b design below is a draft for the owner's approval (2026-12-13).

## Intent

Today one Actions job holds the write token and the model keys and also runs the consumer
repo's code (`uv sync --locked`, then its tests during verification). Code in the repo or
its dependencies can therefore take the token (push to unprotected branches, push tags,
approve PRs) and the model keys. Splitting the job takes the write token out of every job
that runs repo code. This is finding F2 of the S10 security review, the last High open
before v0.1.0 is promoted to strangers.

## Goals

- No job that runs repo code holds a token with write scope.
- The job holding the write token runs no repo code: no `uv sync`, no tests, no import of
  repo modules. It runs only apimend (from the action's own locked environment), git
  plumbing and the GitHub API.
- What a compromised prepare job can make publish do is bounded and stated: at most a
  create-only push to an `apimend/*` branch whose diff passes the re-checks, PRs and issues
  as the bot, and a memory write that validates as metadata.
- Users keep full control of the prepare job's setup (Python, `uv sync`, services).

## Non-goals

- Protecting the model keys from repo code. They stay in the prepare job, because the
  LLM roles need them while the repo's tests run. Documented: use dedicated, spend-capped
  keys.
- OS-level isolation of the tests (a separate user, a container, bubblewrap). That is
  F10/F11 territory, later.
- A reusable workflow wrapper (option B). It can come later on top of this.

## Anti-goals

- A publish job that trusts the artifact. The artifact is written by the job that ran
  untrusted code, so it is untrusted input.
- Breaking local use. `apimend fix` and `apimend run` (one process, local token) keep
  working: in one process, prepare and publish are two calls in sequence.

## Approaches (the owner picked A on 2026-12-11)

- **A. One action, two commands (picked).** The user's workflow has two jobs:
  `command: prepare` (read-only token, model keys, repo setup) and `command: publish`
  (write token, no model keys, no repo setup), connected by an artifact the action
  uploads and downloads itself. It can be listed on the Marketplace and leaves setup to
  the user. Cost: a longer user workflow.
- B. A reusable workflow hosted in apimend. The shortest user file, but setup has to be
  squeezed into inputs, it can't be listed on the Marketplace, and secrets go through
  `secrets:`.
- C. Both. More to maintain; B can be added on top of A later.

The single-job `run` mode is removed from the Action (v0.1.0 is not cut yet, so no user
depends on it; the demo repo pins a commit). The `apimend run` CLI keeps its one-process
behaviour.

Delivery is two PRs. **PR 3a** splits `run` (scheduled migrations, features, digest,
memory). **PR 3b** splits `respond` (one revision pushed to a PR branch, plus a reply).

## Design (PR 3a)

### The write plan

`run_github` is split into **prepare** and **publish**. Prepare does everything that
reads GitHub, runs repo code or calls a model. Publish does every write. The hand-off is
a `WritePlan`, a new Pydantic model in `models/` (strict, `extra="forbid"`, with length
caps on every string and list). Its fields:

- `repo`, `run_id`, `release_id`, `base_sha` (the default-branch commit the worktree was
  cut from), and `autonomy`.
- `pull_requests` (at most 2: the migration PR and the feature PR). Each has `branch`,
  `title`, `body`, `draft`, `commit_message`, `files`, `diff` (the verified diff against
  `base_sha`), `change_ids` and `kind` (`migration` or `features`).
- `issues`: `title` and `body`, at most one per manifest change.
- `outcome_patches`: a PR number and its new outcome (or `null` for a reopened PR). These
  are what `record_outcomes` would have written.
- `digest`: the computed entries plus the `released` set, or none.
- `memory`: the memory changes to apply on top of a fresh read of `apimend/state` (what
  `reapply` already does).
- `summary`: the step-summary report and the notes, so the job summary is written in
  prepare and is unaffected.

In one process (`apimend run`, and the unit tests), `run_github` = `prepare` followed by
`publish(plan)`. Behaviour and outputs are unchanged, which the existing test suite pins.

### Prepare (job 1)

- Token: the workflow's `GITHUB_TOKEN` with `contents: read`, `pull-requests: read` and
  `issues: read`. It reads tracked items, the digest issue, the `apimend/state` branch,
  PR comments and commenter permissions (for the outcome learner).
- Model keys come through `model-env`, as today.
- It runs the migration pass, the feature analysis and the feature pass, the Verifier,
  the secret guard and the outcome learner, without writing anything. Decisions that
  depended on a write ("a migration PR was opened this run, so the feature pass waits")
  use the planned PR instead.
- Branch names are chosen against the remote (`free_branch`, `feature_branch`) with the
  read token. Publish re-checks them, and the push is create-only anyway.
- It writes `plan.json` and uploads it with `actions/upload-artifact` (pinned SHA, short
  retention), under an artifact name the action derives from the run id. No git bundle:
  publish builds the commit itself from `base_sha` and the diff, so nothing executable or
  ref-like crosses the hand-off.

### Publish (job 2)

- Token: `contents: write`, `pull-requests: write` and `issues: write`. No `model-env`
  input is accepted (the action refuses a non-empty one in publish).
- Steps: `actions/checkout` at `base_sha` with `persist-credentials: false` (data only:
  the source files to apply the diff to, `.apimend.yml` and the manifest), then
  `actions/download-artifact`, then `apimend publish <plan.json>` from the action's own
  environment. No `setup-python`, no `uv sync` of the repo.
- Re-checks, before any write. Each failure refuses the whole plan, with a message in the
  job log and the step summary:
  1. The plan parses under the strict model. `repo` equals `$GITHUB_REPOSITORY`, and
     `workflow_run_id` and `workflow_run_attempt` equal this run's.
  2. `base_sha` is an ancestor of, or equal to, the default branch tip.
  3. Each PR branch matches `apimend/<release>` or `apimend/<release>-features`, with an
     optional `-r<N>` suffix, where `<release>` is the manifest's release id read from the
     checkout. The branch must not exist on the remote; the push is create-only.
  4. Each diff is applied to `base_sha` in a private index. The commit is built with the
     same plumbing as `_commit_verified` (no hooks, filters or signing). The resulting
     tree changes exactly `files`, and no path is under `.github/` or `.git*`.
  5. The secret guard runs again on the applied change (old and new file contents from
     git). Any violation refuses the plan.
  6. `draft` is forced to true unless the checkout's `.apimend.yml` says
     `autonomy: pr`. Without `.apimend.yml` the default autonomy applies.
  7. Issue and PR counts are within the caps, and every `change_ids` entry is a change
     in the manifest.
  8. Outcome patches apply only to PRs that carry apimend metadata (publish re-reads the
     tracked items). The memory changes validate as `RepoMemory` (metadata only, rule 9).
- Then the writes run in today's order. Outcome patches first, then the migration PR
  (push, open, take the branch back if the open fails), then issues, then the feature
  PR, then the digest, then the memory save. The created numbers are recorded into memory
  as today.

### What a compromised prepare job can still do (documented)

- Spend the model keys.
- Make publish open PRs and issues with bot-authored text, and push a new `apimend/*`
  branch whose diff passes the secret guard and the path rules. A human still reviews
  every PR, and apimend never merges.
- Write `apimend/state` content that validates as metadata and passes the text filter.
  That can confuse apimend's own dedup (a skipped or re-proposed change), and it can
  plant learned rules that reach later Fixer prompts as data.
- Under `autonomy: pr`, mark an LLM-written PR ready for review when every
  manifest-derived cap allows it (decision 3 below).
- It cannot push to the default branch or any existing branch, push tags, approve PRs,
  change workflows, or read the write token.

### The Action and the example workflow

- `action.yml`: `command` accepts `prepare` and `publish` (and `respond`, until PR 3b).
  The old `run` value is refused with a message that points to the two-job example.
  Prepare hands the token and model keys over by file as today. Publish takes only
  `github-token`. The upload and download steps run inside the action, and both jobs read
  the artifact name from the run id.
- `examples/workflows/apimend.yml` becomes two jobs:
  - `prepare`, with `permissions: contents: read, pull-requests: read, issues: read`,
    the checkout, setup-uv, `uv sync --locked` and the action with `command: prepare`.
  - `publish`, with `needs: prepare`, `permissions: contents: write,
    pull-requests: write, issues: write` and the action with `command: publish` only.
    Nothing else.
  - Concurrency: one group around the whole workflow, as today.
- The `github-token` input's description and the README note say which job holds which
  token.

### Docs and tests

- Design doc: a §13 decisions-log row, the "Token in the Action" row updated, and the
  pipeline section mentions the plan hand-off.
- Unit tests:
  - prepare then publish in one process equals today's run (the existing `test_github_run`
    suite stays green);
  - one refusal test for each re-check, 1 to 8. Two tests are named in the security
    review: publish refuses a plan whose diff touches a file not in `files`, and one
    whose diff fails the secret guard;
  - the action's `command` validation (entrypoint script test).
- End to end: the demo repo (`apimend-demo`) gets the two-job workflow. The F2 check from
  the review: a `conftest.py` that tries to reach a write token in prepare finds none.
  Prepare's token is read-only, so nothing is there to take. The owner runs this when
  re-pinning the demo.

### Decisions from the builder check (Claude's calls, 2026-12-11)

1. **The trust context.** `publish(plan, ctx)` takes a `PublishContext`. The `apimend
   publish` CLI always builds the strict context from the Actions environment:
   `GITHUB_REPOSITORY`, `GITHUB_RUN_ID` and `GITHUB_RUN_ATTEMPT`, the default branch
   fetched from the API, and the checkout path. It has no flag to switch any check off.
   The in-process path (`apimend run`, tests) builds a local context. There, re-checks 1
   (the workflow run id) and 2 (ancestry) are satisfied by construction. Every other
   re-check runs in both paths, so the existing suite exercises them.

2. **Publish's inputs.** Publish takes only `command: publish` and `github-token`.
   - The plan carries `manifest_ref` (the path or registry id), the manifest's
     `manifest_digest`, `config_path` and `working_directory`.
   - Publish loads the manifest itself, from the checkout at `base_sha` or from the
     action's bundled registry. It refuses the plan if the digest differs, or if a path
     leaves the checkout.
   - A compromised prepare can therefore only point publish at a manifest that already
     exists in the repo or in the registry.
   - Users don't repeat inputs, so nothing can drift.

3. **Draft.** The plan carries, per PR, the change ids and each change's routed action
   (`pr` or `draft_pr`). Publish recomputes every cap it can derive without trusting
   prepare: the manifest trust tier, fixability, change kind and auth-flow caps from
   `policy.py`, plus the repo's `autonomy`. It forces `draft: true` if any of them caps
   the change, or if prepare said `draft_pr`.
   - The one cap publish can't recompute is "the change is LLM-assisted": whether the
     Fixer or a codemod wrote the diff.
   - So under `autonomy: pr` a compromised prepare can mark an LLM-written PR ready for
     review. That needs a manifest whose changes are all codemod-eligible and a repo
     that opted into `autonomy: pr`.
   - This residual goes in the compromised-prepare list. The PR still needs review, and
     apimend never merges.

4. **Memory and outcomes as an injection channel.** Publish treats memory changes as
   untrusted text.
   - Learned rules and outcome items go back through the same text filter and length
     caps the outcome learner's output uses today, and through the registry free-text
     lint (rule 9, metadata only).
   - An outcome patch is applied only when all of these hold: the PR carries apimend
     metadata; GitHub says it is closed; the planned status (`merged`/`closed`) matches
     GitHub's; and it has no outcome yet. A reopened-PR patch (`null`) applies only to a
     PR that is open and has an outcome.
   - The compromised-prepare list names the residual: it can plant learned rules that
     pass the filter and the lint, and those reach later Fixer prompts as data inside a
     data block.

5. **Re-runs and partial failure.**
   - The artifact name is `apimend-plan-<run_id>-<run_attempt>`, and publish downloads
     the one for its own attempt.
   - Publish is not resumable. Each write either completes or the job fails loudly, and
     the next scheduled run recovers through the existing dedup: an open PR's metadata,
     the issue metadata and a taken branch (`free_branch` picks `-r<N>`).
   - Re-running only the publish job after a partial success refuses at the create-only
     push. The docs say: re-run the whole workflow.
   - Writes stay in today's order, so a failure leaves the same state a failure leaves
     today.

6. **The digest when the feature PR fails.**
   - The plan carries the digest entries for both outcomes: the entries if the feature
     PR opens, and the fallback entries with every candidate listed if it doesn't.
     Publish picks one by what happened.
   - A failed migration PR stops publish before issues, the feature PR, the digest and
     memory, as today.

7. **The read-only token's coverage.** The plan's first task checks it with a live call
   in the demo repo. These calls must work with `contents: read`, `pull-requests: read`
   and `issues: read`:
   - `GET /collaborators/{login}/permission`;
   - reading the `apimend/state` branch;
   - `GET /issues?labels=`.

   If one doesn't, prepare degrades with a note, not silently. For example, outcomes
   are recorded unlearned and the run says why. The example workflow gains the smallest
   extra read permission that fixes it.

8. **Ref.**
   - Prepare refuses to run unless the checked-out commit is the default branch's tip,
     as GitHub reports it (`workflow_dispatch` from another branch gets a clear message).
   - Publish's ancestry check uses the compare API (`GET /compare/{base}...{default}`,
     status `ahead` or `identical`), so the publish checkout can stay shallow.

### Corrections to the picture of the current code

- `RunState.run_id` is a random id, not the workflow run. The plan adds
  `workflow_run_id` and `workflow_run_attempt` for re-check 1.
- `_commit_verified` stages files from a worktree. Publish needs a new sandbox function:
  apply the diff to a private index seeded from `base_sha`, build the commit with
  plumbing, and check that the commit's diff equals the plan's diff byte for byte and
  touches only `files`.
- The secret guard's AST half reads a worktree and `HEAD`. Publish needs a variant that
  reads old and new contents from two commits (`base_sha` and the built commit).
- `reapply` is a closure, so the plan carries data instead:
  - outcomes recorded (number, outcome);
  - outcomes removed (number);
  - the digest state.

  Publish builds the opened items' records with `_record`, as today, once it has the
  numbers. `record_outcomes` gains a compute-only mode: prepare runs the learner and
  returns the outcomes without patching bodies.

## Design (PR 3b: respond)

PR 3a's pattern, applied to `respond`. The outline the owner approved on 2026-12-11 said:
prepare builds the revision and the reply into a plan; publish re-checks the label and
metadata, the head sha, the commenter's permission, the scope and the secret guard, then
pushes with a lease and replies. The rest of this section is Claude's design from that
outline (2026-12-13), with PR 3a's lessons applied: publish takes its inputs from its own
job, never from the plan, and builds every marker itself.

### The respond plan

`RespondPlan`, next to `WritePlan` in `models/write_plan.py` (same strictness and caps).
Both get a `kind` field (`"run"`, `"respond"`); `apimend publish` reads either and
dispatches on it. Fields:

- `version`, `kind`, `repo`, `workflow_run_id`, `workflow_run_attempt`, `run_id`.
- `pr` (number), `head_ref`, `head_sha` (the PR head prepare fetched and built on).
- `working_directory`: the repo relative to the git root. Publish compares it with its
  own `working-directory` input and builds the commit in that folder.
- `answered`: the comment ids the reply marks answered (at most `MAX_REPLY_ANSWERED`).
- `requests`: how many change requests the reply reports (at most `len(answered)`).
- `revision`: `None`, or the diff and files of one verified revision. A revision is only
  planned when its verification passed (a model validator refuses a plan that says
  otherwise).
- `reply`: `None` (nothing to post: the event was ignored or nothing was unanswered),
  or the reply's parts: the verification report, the notes and the cost line. Not a
  rendered body: publish renders it with `render_reply`, using the commit sha it made
  itself and whether its push lost the lease.

Prepare always writes a plan, even an empty one, so the publish job's download never
fails on an ignored event.

### Prepare (the `respond` job)

`respond_github` splits like `run_github`: `prepare_respond` does everything up to the
push (screen the event, check the commenter and the PR, collect unanswered comments,
classify, revise and verify) and returns a `RespondPlan`. `revise_pr` stops before the
commit: it returns the head sha, diff, files and report. `respond_github` (local, one
process) is prepare then publish, so both paths go through the same publish checks.

`apimend respond --plan-out PATH` is prepare only. In the Action it needs the checkout
at the workspace root, as `prepare` does. The job's token is read-only
(contents, pull-requests and issues: read). It still fetches the PR branch and its base
itself, with the full history the merge base needs (`fetch-depth: 0`).

### Publish (the `publish` job, same command as PR 3a)

The publish job has the same event payload as the respond job. Publish reads the event
itself and takes the PR number from it, never from the plan. Every check runs before any
write, and a failure refuses the plan with a `PlanRefused` naming it:

1. The run: repository, run id and attempt match this job's (as in PR 3a). There is no
   `GITHUB_SHA` check: on `pull_request_review` it is the PR's merge commit, not what
   prepare checked out. Publish reads nothing from a checkout for a respond plan.
2. The event: `screen_event` on this job's own payload passes, and its PR is `plan.pr`.
3. The PR, live: open, labelled, with valid metadata, not from a fork, on the branch its
   metadata names (`_pull_refusal`), and its head branch is `plan.head_ref`.
4. The comments, live: every `answered` id is an unanswered comment on this PR
   (`unanswered_comments`, replier = the PR's author) by a user with write access now.
5. The revision, if any: publish fetches the PR head and base into a fresh scratch
   repository (`fetch_refs`). If the head is no longer `head_sha`, nothing is pushed
   and the reply says the branch moved, as today. Otherwise `commit_from_diff` builds
   the commit on `head_sha` with the message `revision_message(run_id)`, and refuses
   it unless the diff matches byte for byte and only regular files on the list change.
   Both secret guards run (`find_commit_violations` and the diff-text check), and the
   scope check: every file is one of the PR's files (merge base to head) or a test file,
   never `conftest.py`.
6. The reply text: no note, check summary or cost may carry an apimend marker (meta,
   digest or reply), as for PR 3a's bodies.

Then it pushes with the lease on `head_sha` (a lost lease is the "moved" reply) and posts
the reply. Publish builds the reply marker from `run_id` and `answered`.

### The Action and the example workflow

- `command: respond` runs prepare and uploads the plan under the same artifact name as
  `prepare`. `command: publish` is unchanged for the user.
- `publish --base-only` prints `kind=` as well. For a respond plan it prints no base and
  the Action skips the checkout step. Publish then ignores `--checkout`, `--manifest`
  and `--config`: a respond plan names no manifest or config, and publish reads no
  checkout. It uses `--working-directory` (see the plan's fields).
- `examples/workflows/apimend-respond.yml` gets two jobs:
  - `respond`: read-only token, model keys, the repo's setup, and today's `if:` filter;
  - `publish`: write token, no model keys.

  Final review change: the concurrency group moves to the workflow, so a whole respond →
  publish run is serialized per PR. With a group per job, a second comment's `respond`
  started as soon as the first `respond` ended, before the first reply was posted: it
  re-planned the first comment (model and test cost) and its publish was refused. The
  workflow group is `apimend-pr-<n>` only when the respond job's `if:` condition holds
  (repeated in the group expression) and `apimend-run-<run id>` otherwise, so an
  outsider's comment never joins or displaces a PR's run. A newer pending run may replace
  an older pending one: that comment stays unanswered and the newer run answers it. Runs
  that overlap anyway are safe: the lease and the live "still unanswered" check refuse
  the later plan.

### What a compromised respond job can still do (documented)

- Push one guarded, in-scope commit to an open apimend PR's branch in answer to any
  unanswered comment by a user with write access, even one that asked for nothing.
  Deciding whether a review comment asks for a change needs the classifier model, which
  publish does not have. A `/apimend fix` comment needs no model, but requiring one
  would drop classifier-driven revisions.
- Post a reply as the bot with text it chose (no apimend markers), as with PR bodies.
- Mark those comments answered, so a later run does not act on them.

It cannot push to any other branch, force-push, touch a file outside the PR's files and
tests, change a credential, or answer a comment by someone without write access.

### Tests

The same shape as PR 3a:
- a test for every publish refusal, with no write made;
- an in-process test (prepare then publish);
- a CliRunner test of the argument lists the entrypoint really passes;
- an end-to-end test from the prepare CLI to the plan file to a strict publish;
- the existing `respond` tests kept green through `respond_github`.

## Left to the builder

- Module layout: `orchestrator/publish.py` for publish and its re-checks, with
  `run_github` calling prepare and then publish.
- The exact length caps (generous: bodies at GitHub's 65,536-character limit, diffs at
  1 MB).
- Whether the step summary is written in prepare only (the simplest) or also in publish
  (the created URLs). The URLs are worth having, so publish appends a short "opened"
  section.
