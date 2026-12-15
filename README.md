# apimend

Dependabot for APIs: an open-source, model-agnostic engine that turns API changes into verified
pull requests.

> Early release (0.x). Python repositories that call Stripe, GitHub or OpenAI through
> `requests`, `httpx` or the official SDKs.

## The problem

APIs change under your code. A field is renamed, a parameter becomes required, an endpoint
moves, a webhook payload changes shape. Dependabot and Renovate bump the SDK version, but they
don't touch the calls your code makes, so the breakage shows up in production or in a
deprecation email.

apimend reads what changed in the provider's API (a migration manifest, built from the two
OpenAPI specs and reviewed by people), finds the call sites in your repository that the change
affects, fixes them, checks the fix against the new API contract, and opens a pull request with
the evidence. It never merges.

## Quickstart (60 seconds)

No API keys, no workflow, no changes to your code:

```bash
pipx install apimend          # or: uv tool install apimend
apimend registry list         # the bundled manifests
cd your-repo
apimend scan . --manifest github/github-2026-03-10
```

```text
github/2026-03-10/request-property-removed-repos-owner-repo-issues-assignee  POST /repos/{owner}/{repo}/issues  fixability=assisted
  issue_bot/issues.py:24:16  requests  POST /repos/{owner}/{repo}/issues
github/2026-03-10/request-property-removed-repos-owner-repo-issues-issue  PATCH /repos/{owner}/{repo}/issues/{issue_number}  fixability=assisted
  issue_bot/issues.py:36:16  requests  PATCH /repos/{owner}/{repo}/issues/{issue_number}
2 affected call sites across 2 changes.
```

Each change is listed by its id, with the operation it affects and its `fixability`: `auto`
changes are fixed by a deterministic rewrite, `assisted` ones need a model, `report_only` ones
need a human. Under each change are the call sites it affects, as `file:line:column` and call
style. `scan` makes no edits.

Before the 0.1.0 release is on PyPI, run it from a clone instead: `uv sync`, then
`uv run apimend …` with the same arguments.

## Get draft PRs (about 10 minutes)

The GitHub Action runs apimend on a schedule and opens a draft PR for each API release your
code needs to adopt.

1. Copy [`examples/workflows/apimend.yml`](examples/workflows/apimend.yml) to
   `.github/workflows/` in your repository. Set `manifest:` in both jobs to a bundled id (from
   `apimend registry list`) or a manifest file in your repository.
2. `assisted` changes need a model. Add its key as a repository secret and pass it through the
   `prepare` step's `model-env` input, never the step's `env:` (see the commented lines in the
   example), and name the model in `.apimend.yml` (below). Use a dedicated key with a spend
   cap.
3. Turn on *Settings → Actions → General → Allow GitHub Actions to create and approve pull
   requests*.
4. Run the workflow from the Actions tab (or wait for the daily schedule).

A PR carries the changed call sites, the verification results and the cost. To ask for a change,
copy [`examples/workflows/apimend-respond.yml`](examples/workflows/apimend-respond.yml) too and
comment `/apimend fix <instruction>` on the PR: apimend pushes one verified revision and
replies.

The examples pin `manohosnyy/apimend@v0.1.0`, which resolves once that release is published;
until then pin a commit SHA. Every command, input and option is in
[docs/guide.md](docs/guide.md).

## How verification works

A fix becomes a PR only if it passes these checks, all run on your repository:

- **Contract check.** Your tests run while apimend records every outgoing request at the client
  layer, before any mock intercepts it, and validates it against the new OpenAPI spec. So it
  works even when your tests mock the API. Webhook handlers run on a payload generated from the
  new spec.
- **Your tests.** The repository's own test suite must pass.
- **Secret guard.** The diff may change how a credential is sent, never its value or where it
  comes from.
- **Lint and types**, when the repository configures them.
- **Critic.** For model-written fixes, a separate model reviews the diff (never the Fixer's
  reasoning). A failed check goes back to the Fixer in a repair loop, a few rounds at most.

What happens next is the most conservative of four things: the change's `fixability`, the
manifest's trust tier, the verification result and your `autonomy` setting. The result is a
PR, an issue, a digest entry or nothing. Model-written work is never more than a draft PR.

## Safety guarantees

- **apimend never merges.** A human reviews and merges every PR.
- **It never changes a secret.** Every diff passes the secret guard. The guard is a safety net
  for model mistakes, with known limits listed in SECURITY.md.
- **The write token never shares a job with your code.** In the Action, your tests run in a
  job with a read-only token; a second job with the write token runs none of your code and
  re-checks everything before it writes. This assumes GitHub-hosted or ephemeral runners.
- **Model keys stay out of your tests' environment**, though code in your repository can still
  reach them in the job that runs it: use dedicated, spend-capped keys.
- **Memory stores metadata only**: change ids, PR numbers and outcomes, never code or secrets.

What each job can reach, the accepted risks and how to report a vulnerability:
[SECURITY.md](SECURITY.md).

## How it compares

| | Dependabot, Renovate | Coding agents | apimend |
|---|---|---|---|
| Notices an API change | SDK version bumps | when asked | from reviewed manifests of each API release |
| Changes your call sites | no | yes | yes |
| Checks the fix against the new API contract | no | not built in | yes, every request your tests make |
| Output | version bump PR | a diff | a verified draft PR, an issue or a report |

## Scope

- **Languages:** Python.
- **Call styles:** `requests`, `httpx`, the official SDKs, and webhook handlers.
- **Providers:** Stripe, GitHub and OpenAI (bundled manifests); any provider with an OpenAPI
  spec through a manifest you write.
- **Models:** any `provider:model` that pydantic-ai supports, including OpenAI-compatible
  endpoints. Deterministic changes need no model. A capability matrix of which models pass
  which roles is coming.
- **Delivery:** the CLI and the GitHub Action. No hosted service.

## Configuration

Optional, `.apimend.yml` at the repository root:

```yaml
version: 1
autonomy: draft_pr   # report | issue | draft_pr | pr  (apimend never merges)
models:
  default: openai:<model>
```

All keys: [docs/guide.md](docs/guide.md#configuration-apimendyml).

## Contributing

Manifests for new API releases are the most useful contribution. See
[CONTRIBUTING.md](CONTRIBUTING.md) for setup, the rules the code follows, and how to write a
manifest.

Design: [docs/design-doc.md](docs/design-doc.md) · Manifest format:
[docs/manifest-spec.md](docs/manifest-spec.md) · Security: [SECURITY.md](SECURITY.md) ·
Changes: [CHANGELOG.md](CHANGELOG.md)

Licensed under the [Apache License 2.0](LICENSE).
