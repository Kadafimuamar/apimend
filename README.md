# apimend

Dependabot for APIs: an open-source, model-agnostic agentic engine that turns API changes into verified pull requests.

> Status: pre-alpha (slice S7). `scan` reports call sites affected by a hand-written manifest; with a model it also finds the ones static rules miss (wrapper clients, URLs built across functions, base URLs from settings), each with a confidence and a reason, and every site the model claims is checked against the source. `fix --local` rewrites them, runs the repo's tests while checking every outgoing request against the new OpenAPI spec, and commits a local branch only if that passes. `run` does the same in GitHub mode: it opens a draft PR with the evidence, or an issue, or only a job summary, and never opens a second one for a change it already handled. With a model, `fix` and `run` also handle `assisted` changes: an LLM Planner, Fixer and Critic edit the code, a repair loop feeds failed checks back to the Fixer, and LLM work is never more than a draft PR. `registry draft` diffs two real Stripe, GitHub or OpenAI spec versions with oasdiff and drafts a `generated` manifest for review; `registry check` runs registry CI. Webhook receivers are fixed too: a payload field rename (`payload_shape_change`) is found in event-type dispatch (routing tables, decorators, `if`/`match` branches), rewritten by a codemod and verified by running the handler on a payload generated from the new spec (no LLM touches webhook handlers yet).

```bash
uv sync
uv run apimend --version
uv run pytest
uv run apimend scan examples/sample-repo \
  --manifest src/apimend/registry/providers/acmepay/acmepay-2026-11-01.yaml \
  --spec tests/fixtures/acmepay/openapi-2026-05-01.json

uv sync --directory examples/sample-repo   # the sample repo's own test environment
uv run apimend fix examples/sample-repo --local \
  --manifest src/apimend/registry/providers/acmepay/acmepay-2026-11-01.yaml \
  --spec tests/fixtures/acmepay/openapi-2026-05-01.json \
  --to-spec tests/fixtures/acmepay/openapi-2026-11-01.json
git show apimend/acmepay-2026-11-01         # the verified fix; details in apimend-report.md
```

Any `--manifest` also takes the id of a bundled manifest, e.g. `--manifest acmepay/acmepay-2026-11-01`; `apimend registry list` shows them.

### LLM Analyst (S4)

```bash
uv sync --extra openai          # or anthropic, google, groq; the base install has no provider SDK
export OPENAI_API_KEY=...
uv run apimend scan examples/sample-repo-wrapped \
  --manifest src/apimend/registry/providers/acmepay/acmepay-2026-11-01.yaml \
  --spec tests/fixtures/acmepay/openapi-2026-05-01.json \
  --model openai:<model>        # or --config <file> with models.analyst; --max-cost 0.50
uv run python -m evals.run --model openai:<model> --model anthropic:<model>   # see evals/README.md
```

The LLM runs only with `--model` or `--config`: the scanned repo's own `.apimend.yml` never picks a model or a budget.

### LLM Fixer, Critic and repair loop (S5)

```bash
cp -r evals/repos/refund-desk /tmp/refund-desk && git -C /tmp/refund-desk init -q -b main \
  && git -C /tmp/refund-desk add -A && git -C /tmp/refund-desk commit -qm init
uv run apimend fix /tmp/refund-desk --local \
  --manifest src/apimend/registry/providers/acmepay/acmepay-2027-03-01.yaml \
  --spec tests/fixtures/acmepay/openapi-2026-11-01.json \
  --to-spec tests/fixtures/acmepay/openapi-2027-03-01.json \
  --python examples/sample-repo/.venv/bin/python \
  --model groq:openai/gpt-oss-120b   # or --config <file> with models.fixer / models.critic
uv run python -m evals.run --suite fix --model <model>   # see evals/README.md
```

`fix --local` takes models only from `--model` / `--config`, like `scan`; `run` (GitHub mode) reads the repository's own `.apimend.yml`, since there it is the owner's config. `--static` turns every model off.

### Drafting manifests (S6)

```bash
brew install oasdiff              # 1.41.0; CI installs the pinned release tarball
uv run apimend registry draft stripe \
  --from 2026-08-26.dahlia@v2500 --to 2026-09-30.endive@v2603 \
  --only /v1/payment_intents --model <provider:model>   # without a model: oasdiff facts only
uv run apimend registry check registry-drafts/stripe/stripe-2026-09-30.endive.yaml
```

A version is the provider's API version (Stripe `info.version`, GitHub's API date, OpenAI's spec snapshot date), optionally `@<tag or commit>`; the draft pins both specs by commit permalink and sha256, so `scan`, `fix` and `run` need no `--spec` for it. Review a draft, delete the changes you did not check, then set `provenance: community` and `reviewed_by`.

## GitHub Action

Copy [`examples/workflows/apimend.yml`](examples/workflows/apimend.yml) to `.github/workflows/` in the repository to keep current, and put the manifest in the repository, plus both specs unless the manifest pins them (`spec` / `to-spec` inputs). Enable *Settings → Actions → General → Allow GitHub Actions to create and approve pull requests*. The example pins `manohosnyy/apimend@v0.1.0`, which resolves once that release is published; until then pin a commit SHA.

The workflow has two jobs, and each holds one kind of secret:

- `prepare` runs your repository's code (its tests run during verification). It gets a **read-only** token (`contents`, `pull-requests` and `issues`: read) and the model keys. It fixes and verifies, then uploads a plan as a one-day artifact.
- `publish` gets the **write** token (`contents`, `pull-requests` and `issues`: write) and no model keys. It runs none of your code: it downloads the plan, checks it against a fresh checkout of the run's commit, and opens the PRs and issues. It refuses a plan that does not pass its checks. Give it the same `manifest` input as `prepare` (it refuses a plan that names another manifest), and the same `working-directory` and `config` inputs if you set any. These inputs are relative to the repository root: check the repository out at the workspace root (no `path:` on `actions/checkout`), or `prepare` refuses before doing any work.

So code in your repository or its dependencies can reach the model keys, but not the write token. Use dedicated model keys with a spend cap. This holds when each job gets a fresh machine, as on GitHub-hosted runners or ephemeral self-hosted runners. On a persistent self-hosted runner, files or processes your code leaves behind in `prepare` can still be there when `publish` runs on the same machine with the write token.

The plan artifact is named after the run attempt, and `publish` accepts only a plan from its own attempt. To retry a failed run, use *Re-run all jobs*: re-running only the failed `publish` job finds no plan for the new attempt and fails. `command: run` is gone from the Action (`apimend run` still works locally and in one process).

A few things follow from `publish` reading only a fresh checkout of the run's commit:

- Commit the manifest (unless you use a bundled registry id) and `.apimend.yml` at that commit: `publish` reads both from its checkout, not from the `prepare` job's files.
- `prepare` runs only on the default branch's latest commit. If the default branch moved after the run was triggered, it refuses; re-run the workflow.
- `publish` can't commit a change to a `.py` file that `.gitattributes` marks binary (`binary` or `-diff`): the plan's diff has no text for it, so `publish` refuses the plan.

Optional `.apimend.yml`:

```yaml
version: 1
autonomy: draft_pr   # report | issue | draft_pr | pr  (apimend never merges)
```

Model keys for LLM roles go in the `prepare` step's `model-env` input (the `publish` job refuses any), one `NAME=value` per line, never in the step's `env:`:

```yaml
      - uses: manohosnyy/apimend@<sha>
        with:
          command: prepare
          manifest: apimend/acme-2026-11-01.yaml
          model-env: |
            OPENAI_API_KEY=${{ secrets.OPENAI_API_KEY }}
            OPENAI_BASE_URL=${{ vars.OPENAI_BASE_URL }}
```

The repo's tests run during verification, as the same user as apimend. A key in the step's `env:` would be in the environment apimend starts with, which those tests can read from `/proc`. Through `model-env` it goes to a private file that apimend reads, deletes and loads into its own process after start. Names the tests get anyway (`PATH`, `HOME`, ...), `GITHUB_TOKEN` and `APIMEND_*` are refused, an empty value (a missing secret) is an error, and `--pass-env` refuses the names loaded.

Repo memory lives on the orphan branch `apimend/state` (`memory.json`), committed through the API once per run:

- The `publish` job writes it, so it needs `contents: write`. If the token can't write it (a 403 on save), the run fails after its PRs and issues were opened; they carry their metadata, so the next run with a writable token rebuilds memory from them.
- With a personal access token instead of `GITHUB_TOKEN`, the state-branch commits trigger `on: push` workflows. Add `branches-ignore: [apimend/state]` to those workflows' `push` trigger.
- A branch ruleset or protection rule covering `apimend/state` rejects the ref update; the job summary then shows "memory: not saved after 3 conflicts". Exclude `apimend/state` from rulesets.

Locally, the same thing: `GITHUB_TOKEN=… uv run apimend run <repo> --github-repo OWNER/NAME --manifest … [--spec … --to-spec …]`.

### Revising PRs from review comments

Copy [`examples/workflows/apimend-respond.yml`](examples/workflows/apimend-respond.yml) too. When a collaborator comments on an open apimend PR, apimend pushes one verified revision to the PR branch and replies.

Like `apimend.yml`, it has two jobs. `respond` runs your tests with a read-only token and the model keys, and writes a plan. `publish` holds the write token, runs none of your code, re-checks the plan against its own event and GitHub, then pushes and replies. Give `publish` the same `manifest` as `respond` (and the same `working-directory`, if you set one).

- Needs a fixer model (`models.fixer`) and a critic model (`models.critic`): without a critic every revision fails the `critic` check and nothing is pushed. Natural-language review comments also need a liaison model (`models.liaison`); `/apimend fix <instruction>` works without one. `models.default` covers all three.
- Only commenters with write, maintain or admin access act (checked with GitHub's collaborator permission API, after the `OWNER` / `MEMBER` / `COLLABORATOR` association). Comments by anyone else are ignored and never answered. Bots and your own replies are ignored. If the token can't read collaborator permissions, every comment is ignored.
- Use the same `github-token` in `apimend.yml` and `apimend-respond.yml` (the default `github.token` in both works): a reply counts only when it comes from the identity that opened the PR.
- The checkout needs `fetch-depth: 0`.
- Known limitation: the classifier treats review comments asking to delete, skip or disable tests or checks as not a change request. Make those changes by hand.
- A revision never changes the PR's title, body or draft state, and never merges.

### Feature suggestions

New API features (`category: feature` changes your code could use) are suggested, never forced. Set `adoption` in `.apimend.yml`:

```yaml
adoption: digest   # off | digest | pr
```

- `digest` (default): one issue titled "API opportunities (apimend)", updated in place each run, lists the features with the call sites they would touch. Close it to turn suggestions off: apimend leaves a closed digest closed and opens no new one.
- Every run re-analyses the features still listed: one Analyst pass, which is a model call per feature when the Analyst uses an LLM.
- Migration PRs get a "Related API opportunities" note when a feature touches a call site the PR already changes.
- `pr`: also opens a standalone feature PR on `apimend/<release>-features` when a verified fix exists. A feature that can't be verified stays in the digest. While a migration PR from the same release is open, the feature PR waits (no model budget is spent on it) and comes on the first run after that PR is merged or closed.
- `off`: no suggestions. apimend stops updating an existing digest issue but leaves it open; closing it is up to your team.

Design: [`docs/design-doc.md`](docs/design-doc.md) · Manifest format: [`docs/manifest-spec.md`](docs/manifest-spec.md) · Build plan: [`IMPLEMENTATION_PLAN.md`](IMPLEMENTATION_PLAN.md)

Licensed under the [Apache License 2.0](LICENSE).
