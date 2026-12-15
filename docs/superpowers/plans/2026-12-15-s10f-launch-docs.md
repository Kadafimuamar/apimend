# S10 PR 4: Launch Docs Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Launch-shape README, a `docs/guide.md` reference, `CONTRIBUTING.md`, `SECURITY.md`, issue templates and the parked doc fixes, each pinned by a doc-check test.

**Architecture:** Docs only. One new test module, `tests/test_docs.py`, checks what docs can get wrong mechanically: relative links resolve, the quickstart's manifest id is bundled, issue templates parse, the `model-env` refusals in the guide match the CLI's lists, and no fact from today's README is lost in the move.

**Tech Stack:** Markdown, GitHub issue forms (YAML), pytest + PyYAML (already dependencies).

**Spec:** `docs/superpowers/specs/2026-12-15-s10f-launch-docs-design.md`

## Global Constraints

- Docs only: no change under `src/` except the `registry/schema.py` docstring; `action.yml` changes only the `github-token` description.
- Every guarantee matches `docs/design-doc.md` (§13) and the code; a guarantee with limits states the limit next to it.
- No exploit or probe detail; the git-ignored security review (`.superpowers/security/`) is not a source and is never opened.
- Secret-guard limits are described as categories only (plain assignments and imports followed; tuple unpacking, `for`/`with` targets and `:=` not; counts per file; no helper-class provenance; no root rebound without an import), with no example of a diff that passes the guard.
- Reporting channel: GitHub private vulnerability reporting only; no email address anywhere.
- Install line `pipx install apimend` (or `uv tool install apimend`); Action pins stay `manohosnyy/apimend@v0.1.0` with the existing note to pin a commit SHA until the tag exists.
- Comparison table names Dependabot and Renovate as version updaters and "coding agents" as a category, no agent product names.
- No literal `@name` mentions in docs (write `@v0.1.0`-style refs only inside code).
- Plain language, short sentences, domain names as in the design doc (`fixability`, `ChangeEvent`, transform names).
- Conventional Commits ending with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- Gate per task: `uv run ruff check . && uv run ruff format --check . && uv run pyright` clean and `uv run pytest tests/test_docs.py` green; full `uv run pytest` at the end.

## Review Focus

1. A doc claim the code contradicts (permissions per job, `model-env` refusals, what `publish` refuses): pinned for `model-env` by `test_guide_model_env_refusals_match_the_cli` (Task 1); the rest is the final reviewer's to check against `action.yml` and design-doc §13.
2. A relative link that breaks when README text moves to `docs/guide.md`: `test_relative_links_resolve` (Task 1, extended per task).
3. A quickstart command that fails on day one (an id that is not bundled): `test_readme_quickstart_uses_a_bundled_manifest` (Task 2).
4. An issue form GitHub silently ignores (bad YAML, missing `name`/`description`/`body`): `test_issue_forms_parse` (Task 3).
5. A fact lost in the move (re-run rules, `fetch-depth: 0`, `apimend/state` rulesets, `branches-ignore`, `adoption` modes): `test_guide_keeps_the_readme_reference` (Task 1).

---

### Task 1: `docs/guide.md`, the reference

**Files:**
- Create: `docs/guide.md`, `tests/test_docs.py`

**Interfaces:**
- Produces in `tests/test_docs.py`: `ROOT: Path`, `DOCS: tuple[Path, ...]` (the doc files checked for links; later tasks append to it), `_relative_links(path: Path) -> list[str]` (markdown link targets that are not `http(s):`, `mailto:` or `#...`, anchors stripped).

- [ ] **Step 1: Write the failing tests**

```python
DOCS = (ROOT / "docs/guide.md",)


def test_relative_links_resolve() -> None:
    for doc in DOCS:
        for target in _relative_links(doc):
            assert (doc.parent / target).exists(), f"{doc.name}: {target}"


def test_guide_model_env_refusals_match_the_cli() -> None:
    text = (ROOT / "docs/guide.md").read_text(encoding="utf-8")
    from apimend import cli
    from apimend.tools.sandbox import ENV_ALLOWLIST

    for name in (*cli._OWN_CREDENTIALS, *cli._REDIRECT_NAMES):
        assert name in text, name
    for prefix in (*cli._OWN_PREFIXES, *cli._REDIRECT_PREFIXES, *cli._LOADER_PREFIXES, "APIMEND_"):
        assert prefix in text, prefix
    assert "PATH" in text and "HOME" in text and len(ENV_ALLOWLIST) > 2


def test_guide_keeps_the_readme_reference() -> None:
    text = (ROOT / "docs/guide.md").read_text(encoding="utf-8")
    for fact in (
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
    ):
        assert fact in text, fact
```

(Private-name access gets `# pyright: ignore[reportPrivateUsage]` as elsewhere in the tests.)

- [ ] **Step 2: Run** `uv run pytest tests/test_docs.py -q`. Expected: FAIL (`docs/guide.md` missing).

- [ ] **Step 3: Write `docs/guide.md`**: everything below today's README quickstart, reorganised by topic (CLI commands with examples: scan, fix, run, respond, registry list/draft/check, LLM Analyst/Fixer usage and extras; the Action: inputs, the two jobs, plan artifact and re-runs, fresh-checkout rules, `.gitattributes` binary limit, self-hosted runner caveat; `model-env` rules, with the refused names exactly as the CLI lists them: names the tests get (`ENV_ALLOWLIST`), `GITHUB_TOKEN`/`GH_TOKEN`, `ACTIONS_`/`APIMEND_GITHUB_`/`APIMEND_` prefixes, the redirect names and `GITHUB_`/`RUNNER_` prefixes, `GIT_`/`LD_`/`DYLD_`, empty values; revising PRs from review comments; feature suggestions; repo memory; `.apimend.yml` keys). Drop the "(S4)"-style slice labels.

- [ ] **Step 4: Run** `uv run pytest tests/test_docs.py -q`. Expected: PASS.

- [ ] **Step 5: Commit** `docs: move the CLI and Action reference to docs/guide.md` (README untouched until Task 2).

### Task 2: README in launch shape

**Files:**
- Modify: `README.md` (rewrite), `tests/test_docs.py`

**Interfaces:**
- Consumes: `DOCS`, `_relative_links` (Task 1); `docs/guide.md` anchors.

- [ ] **Step 1: Write the failing tests**: add `ROOT / "README.md"` to `DOCS`, and:

```python
def test_readme_quickstart_uses_a_bundled_manifest() -> None:
    from apimend.registry.loader import registry_ids

    text = (ROOT / "README.md").read_text(encoding="utf-8")
    ids = re.findall(r"apimend scan \S+ --manifest (\S+)", text)
    assert ids and all(i in registry_ids() for i in ids)


def test_readme_has_the_launch_sections() -> None:
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    for heading in (
        "## Quickstart",
        "## Get draft PRs",
        "## How verification works",
        "## Safety",
        "## How it compares",
        "## Scope",
    ):
        assert heading in text, heading
    assert "pre-alpha" not in text and "(S4)" not in text
    assert "pipx install apimend" in text and "SECURITY.md" in text and "docs/guide.md" in text
```


- [ ] **Step 2: Run** `uv run pytest tests/test_docs.py -q`. Expected: FAIL (old README).

- [ ] **Step 3: Rewrite `README.md`** per the spec's ten sections: quickstart with `pipx install apimend`, `apimend registry list`, `apimend scan . --manifest github/github-2026-03-10` and what the output lines mean (change id, `fixability`, file:line); a one-line note for running from a clone before the release (`uv run apimend …`); "Get draft PRs" in numbered steps linking `examples/workflows/`; verification, safety (each guarantee with its limit), comparison table, scope (capability matrix: "coming", no table), minimal `.apimend.yml`, then Contributing/Security/License links. Existing `tests/test_fix_sample_repo.py` and other tests that read README stay green.

- [ ] **Step 4: Run** `uv run pytest tests/test_docs.py tests/test_fix_sample_repo.py -q`. Expected: PASS.

- [ ] **Step 5: Commit** `docs: README in launch shape`.

### Task 3: CONTRIBUTING.md and issue forms

**Files:**
- Create: `CONTRIBUTING.md`, `.github/ISSUE_TEMPLATE/new-provider.yml`, `.github/ISSUE_TEMPLATE/new-kind.yml`, `.github/ISSUE_TEMPLATE/bug.yml`, `.github/ISSUE_TEMPLATE/config.yml`
- Modify: `tests/test_docs.py`

- [ ] **Step 1: Write the failing tests**: add `ROOT / "CONTRIBUTING.md"` to `DOCS`, and:

```python
FORMS = ("new-provider.yml", "new-kind.yml", "bug.yml")


def test_issue_forms_parse() -> None:
    folder = ROOT / ".github/ISSUE_TEMPLATE"
    for name in FORMS:
        form = yaml.safe_load((folder / name).read_text(encoding="utf-8"))
        assert form["name"] and form["description"] and form["body"], name
        assert all("type" in item for item in form["body"]), name
    config = yaml.safe_load((folder / "config.yml").read_text(encoding="utf-8"))
    assert config["blank_issues_enabled"] is False
    assert any("security" in link["url"].lower() for link in config["contact_links"])


def test_contributing_covers_manifests() -> None:
    text = (ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
    for fact in (
        "apimend registry draft",
        "apimend registry check",
        "docs/manifest-spec.md",
        "never change",
        "Conventional Commits",
    ):
        assert fact in text, fact
```

- [ ] **Step 2: Run** `uv run pytest tests/test_docs.py -q`. Expected: FAIL.

- [ ] **Step 3: Write `CONTRIBUTING.md`** (dev setup and commands from CLAUDE.md, the hard rules in short with a design-doc link, tests without network or real models, Conventional Commits, "Write a manifest", "Add a kind or transform") and the forms (provider form: provider, API versions, spec URLs, call styles; kind form: the change, a before/after snippet; bug form: version, command, output with secrets removed). `config.yml` links `https://github.com/manohosnyy/apimend/security/advisories/new` and `SECURITY.md`.

- [ ] **Step 4: Run** `uv run pytest tests/test_docs.py -q`. Expected: PASS.

- [ ] **Step 5: Commit** `docs: CONTRIBUTING.md and issue forms`.

### Task 4: SECURITY.md and the `github-token` pointer

**Files:**
- Create: `SECURITY.md`
- Modify: `action.yml` (the `github-token` description), `tests/test_docs.py`

- [ ] **Step 1: Write the failing tests**: add `ROOT / "SECURITY.md"` to `DOCS`, and:

```python
def test_security_policy() -> None:
    text = (ROOT / "SECURITY.md").read_text(encoding="utf-8")
    assert "security/advisories/new" in text
    assert "@" not in re.sub(r"`[^`]*`", "", text)  # no email, no mention
    for fact in (
        "read-only",
        "write token",
        "model keys",
        "self-hosted",
        "never merges",
        "secret guard",
        "best-effort",
    ):
        assert fact in text, fact


def test_action_token_input_points_to_security() -> None:
    action = yaml.safe_load((ROOT / "action.yml").read_text(encoding="utf-8"))
    assert "SECURITY.md" in action["inputs"]["github-token"]["description"]
```

- [ ] **Step 2: Run** `uv run pytest tests/test_docs.py -q`. Expected: FAIL.

- [ ] **Step 3: Write `SECURITY.md`** per the spec's SECURITY section and its "Sources for the limits" list (reporting, supported versions, what each job holds, guarantees and limits, the accepted residuals from design-doc §13, the best-effort limits as categories, recommended setup). Append to the `github-token` description: "See SECURITY.md for what each job can reach."

- [ ] **Step 4: Run** `uv run pytest tests/test_docs.py tests/test_action.py -q`. Expected: PASS.

- [ ] **Step 5: Commit** `docs: SECURITY.md; point the github-token input to it`.

### Task 5: Parked fixes, results and ticks

**Files:**
- Modify: `src/apimend/registry/schema.py` (docstring), `evals/RESULTS.md`, `CHANGELOG.md`, `IMPLEMENTATION_PLAN.md`, `tests/test_docs.py`

- [ ] **Step 1: Write the failing test**

```python
def test_schema_docstring_names_the_cli() -> None:
    from apimend.registry import schema

    assert "python -m apimend.registry.schema" not in (schema.__doc__ or "")
    assert "apimend registry schema" in (schema.__doc__ or "")
```

- [ ] **Step 2: Run** it. Expected: FAIL.

- [ ] **Step 3:** Fix the docstring line to "`apimend registry schema` prints the JSON Schema."; add the RESULTS.md section "## 2026-12-15, fix suite after the two-job split (S10), openai-chat:mistralai/mistral-large-4-1t-a52b" with the table (charge-lookup 1/1, ledger-refund-reason 1/1, 0 bad PRs, 0 repair rounds, cost unpriced, pass) and one line that no prompt changed; add a CHANGELOG `### Added` line for README, guide, CONTRIBUTING, SECURITY and issue forms; tick S10 tasks "README", "`CONTRIBUTING.md` …" and "Security review …" in IMPLEMENTATION_PLAN.md with a sub-bullet "PR 4 (docs) done".

- [ ] **Step 4: Run** the full gate: `uv run ruff check . && uv run ruff format --check . && uv run pyright && uv run pytest -q`. Expected: all green.

- [ ] **Step 5: Commit** `docs: parked fixes, eval results and S10 ticks`.
