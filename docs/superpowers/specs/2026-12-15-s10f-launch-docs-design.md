# S10 PR 4: launch docs (design)

Status: draft, 2026-12-15.

## Intent

S10's goal is "something strangers can install and trust". The code for the trusted design
(PRs 2a, 2b, 3a, 3b) has merged; the documentation has not caught up. The README is a build log
(per-slice sections, "Status: pre-alpha (slice S7)"), and there is no `CONTRIBUTING.md`,
`SECURITY.md` or issue template. This PR writes the documents a stranger reads before
installing, trusting and contributing, so the S10 Done-when "a new user goes from zero to a draft
PR on their repo in under 10 minutes following the README" can be tested once v0.1.0 is out.

## Goals

- A README in launch shape (IMPLEMENTATION_PLAN S10 task 1): the problem, a 60-second
  quickstart, how verification works, safety guarantees, a comparison with Dependabot and coding
  agents, then the path to draft PRs through the Action.
- `CONTRIBUTING.md` with a "write a manifest" guide, and issue templates for new providers and
  new kinds (S10 task 4).
- `SECURITY.md`: how to report a vulnerability, the security model of the two-job Action, the
  accepted residuals and the best-effort limits, in plain words.
- The items parked for this PR (see "Parked items").

## Non-goals

- The model capability matrix (S10 task 2): a separate step after this PR. The README links a
  placeholder line, not a table.
- Dogfooding, the release itself, Marketplace listing: owner steps or later steps.
- The deferred code minors from PRs 3a and 3b: a separate small `fix` PR, so this one stays
  docs-only.
- New features or behaviour changes of any kind.

## Anti-goals

- A claim the code does not back. Every guarantee in README and SECURITY.md must match
  `docs/design-doc.md` (§13 in particular) and the code. Where a guarantee has limits, the doc
  says so next to it.
- Any exploit or probe detail from the git-ignored security review. SECURITY.md describes what is
  and is not protected, never how to attack it.
- A quickstart that silently fails before v0.1.0 exists. Until the release, the install line is
  correct for the release and a one-line note says how to run from a clone.

## Constraints

- Facts to build on (checked 2026-12-15):
  - The package is `apimend` 0.1.0 with the `apimend` console script; provider SDKs are extras
    (`openai`, `anthropic`, `google`, `groq`).
  - Bundled manifests (`apimend registry list`): `github/github-2026-03-10`,
    `stripe/stripe-2026-09-30.endive`, `openai/openai-2026-12-01` and two `acmepay` samples.
    Each pins its specs, so `scan` needs no `--spec`.
  - `apimend scan <repo> --manifest github/github-2026-03-10` runs with no keys and no model,
    in about a second, and prints the affected call sites with their `fixability`.
  - Fixing an `assisted` change needs a model; `deterministic` changes do not.
  - The Action is at the repository root (`manohosnyy/apimend@<ref>`), two jobs per workflow
    (`prepare`/`publish`, `respond`/`publish`), examples in `examples/workflows/`.
  - Private vulnerability reporting is off on the repository (an owner step turns it on).
- Docs only: no change under `src/` except docstrings and the `action.yml` input description.
- Every existing test stays green; README text that tests read (if any) stays consistent.
- Plain language, short sentences, consistent with the design doc's domain names.

## Approaches

1. **What a new visitor does first.**
   - A. Local scan first: install, `apimend scan . --manifest <bundled id>`, see affected call
     sites in a minute with no keys; the Action setup for draft PRs comes next.
   - B. Action first: copy two workflows, add a model key, wait for a draft PR.
   - Chosen: **A** (Claude's call; the owner delegated it). It keeps the 60-second promise, and
     shows value before the user grants any token or key. B is still the second section, and
     it is the path the 10-minute Done-when measures.
2. **Where the build-log detail goes.**
   - A. Keep it in the README under the new sections.
   - B. Move it to `docs/guide.md` (CLI and Action reference) and link it.
   - Chosen: **B**. The README stays readable in one screen-scroll per section; no fact is
     dropped, only moved.
3. **The deferred code minors.** In this PR, or a separate `fix` PR. Chosen: separate, so the
   docs PR has no behaviour change to review.

## The design

### README.md (rewritten)

In this order:

1. Title, one-line pitch, a status line ("early release: Python consumer repos; Stripe, GitHub
   and OpenAI").
2. **The problem**: APIs change; Dependabot bumps package versions but not the calls your code
   makes; apimend reads the provider's change and fixes the call sites.
3. **Quickstart (60 seconds)**: `pipx install apimend` (or `uv tool install apimend`),
   `apimend registry list`, `apimend scan . --manifest <id>`, what the output means. A note for
   running from a clone before the release.
4. **Get draft PRs (about 10 minutes)**: copy the two workflows, pick the manifest (bundled id
   or a file), add a model key through `model-env`, enable the "Allow GitHub Actions to create
   and approve pull requests" setting, run the workflow; what a PR looks like; `/apimend fix`
   comments. Links to `docs/guide.md` for every input.
5. **How verification works**: contract check of every outgoing request against the new
   OpenAPI spec while the repo's tests run, the tests, the secret guard, lint and types if
   configured, the Critic, the repair loop, and routing (the most conservative of fixability,
   trust tier, verification and autonomy decides PR, issue, digest or skip).
6. **Safety guarantees**: never merges; never changes a secret's value or source; the write
   token never shares a job with your code; model keys stay in the read-only job; memory stores
   metadata only. Each with its one-line limit, then a link to SECURITY.md.
7. **How it compares**: a short table: Dependabot (versions, no code changes), coding agents
   (code changes, no contract or provider knowledge, unverified), apimend (code changes from a
   reviewed manifest, verified against the new spec).
8. **Scope**: what is supported now (Python, `requests`/`httpx`/official SDKs, three providers,
   webhooks), models (any `provider:model` pydantic-ai supports; capability matrix coming).
9. **Configuration**: a minimal `.apimend.yml`.
10. **Contributing / Security / License** links.

### docs/guide.md (new)

The reference the README links: every CLI command with an example (moved from today's README:
scan, fix, run, respond, registry draft/check/list, feature suggestions), every Action input,
the two-job notes (plan artifact, re-runs, fresh checkout, `.gitattributes` binary limit,
self-hosted runner caveat), `model-env` rules, repo memory and the `apimend/state` branch,
`.apimend.yml` keys.

### CONTRIBUTING.md (new)

Dev setup and the commands from CLAUDE.md; the hard rules in short (with a link to the design
doc); Conventional Commits; tests without network or real models; "Write a manifest": draft
with `apimend registry draft`, review every change (fixability, transforms, notes), the trust
tiers, change ids never change once published, run `apimend registry check`, open a PR with the
provider template. "Add a kind or transform": where it lives and what tests it needs.

### SECURITY.md (new)

Reporting (GitHub private vulnerability reporting; no public issues), supported versions (the
latest release), the security model of the Action (what each job holds, what code runs where),
what apimend guarantees and its limits, and recommended setup (dedicated spend-capped model
keys, pin the Action to a release tag or better its commit SHA, rulesets that exclude
`apimend/state`).

Sources for the limits, all committed (the git-ignored security review is not a source):

- Accepted residuals: `docs/design-doc.md` §13, the rows "Two-job split of run (S10 PR 3a)"
  and "Two-job split of respond (S10 PR 3b)", and the "Sandbox environment" row: a compromised
  read-only job can still get a guarded, in-scope change published; learned-rule text is not
  bound to the comment's content; on a persistent self-hosted runner, what `prepare` leaves
  behind can still be there when `publish` runs.
- Best-effort limits of the secret guard (it is a safety net for the Fixer's diffs, not a
  boundary against a hostile repository): it follows credential values through plain
  assignments and imports, not through tuple unpacking, `for`/`with` targets or `:=`; it counts
  per file, not per call; it does not trace a helper class's provenance or a root name rebound
  without an import. Describe these as categories, at this level, with no example of a diff
  that gets past the guard.
- Best-effort limits of text escaping in PR bodies and replies: routing reasons and contract
  messages are escaped for table cells only; `#N` cross-links in notes are not kept as links.
- The reporting channel is GitHub private vulnerability reporting only (no email: the owner's
  address stays private). Turning it on is a pre-merge owner step, so the link is live when
  SECURITY.md lands.

### Issue templates (new, `.github/ISSUE_TEMPLATE/`)

`new-provider.yml`, `new-kind.yml`, `bug.yml`, and `config.yml` turning off blank issues and
linking SECURITY.md for vulnerabilities.

### Parked items

- README: the `model-env` refusal list matches `entrypoint.sh`/the CLI today.
- `action.yml`: the `github-token` input description points to SECURITY.md.
- `registry/schema.py` docstring: drop the removed `python -m apimend.registry.schema` line.
- `evals/RESULTS.md`: the 2026-12-15 fix eval on `eee8227` (charge-lookup, ledger-refund-reason,
  Mistral Large 4 via NVIDIA, 2/2 verified).
- `CHANGELOG.md`: an entry for the docs.
- `IMPLEMENTATION_PLAN.md`: tick S10 tasks 1 (README), 4 (CONTRIBUTING and templates) and 6
  (security review, done by PRs 2a-3b).

## Owner steps

- Before merge: turn on private vulnerability reporting (Settings → Security).
- After v0.1.0: follow the README from zero on a fresh repo and time it (the Done-when).

## Builder check: calls made

- Install line and pins: the PyPI project is `apimend` (the release workflow's trusted
  publisher is set up for it), so `pipx install apimend` is the release-day line. The README
  and examples keep `manohosnyy/apimend@v0.1.0`, as `docs/runbooks/release.md` step 2 bumps
  them, with the existing comment "pin a release tag, or better its commit SHA"; SECURITY.md
  gives the same advice. Until the tag exists, the README's existing note ("until then pin a
  commit SHA") stays.
- Moving README text to `docs/guide.md`: nothing links to README anchors today (checked), so no
  redirect stubs. Links from `action.yml` or the design doc to README sections, if any, are
  updated.
- The comparison table names Dependabot and Renovate (both widely documented as version
  updaters) and "coding agents" as a category, without naming agent products.

## Left to the builder

Wording, section lengths, examples' exact text, and the comparison table's rows, within the
anti-goals above.
