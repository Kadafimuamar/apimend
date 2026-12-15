# Security policy

apimend edits your code, runs your tests and opens pull requests, so it holds tokens and model
keys while running code it did not write. This page says how to report a problem, what
apimend protects, and where those protections stop.

## Reporting a vulnerability

Report privately through GitHub:
[open a private security advisory](https://github.com/manohosnyy/apimend/security/advisories/new).
Please don't open a public issue, discussion or pull request for a vulnerability.

Include what you ran (command or workflow, apimend version or the Action ref you pinned), what
happened, and what an attacker would need to control. Remove real tokens and keys from anything
you send.

## Supported versions

Only the latest release gets security fixes. apimend is in its first release series (0.x):
pin the Action to a release tag, or better its commit SHA, and update when a fix is released.

## The security model

### What runs where

In GitHub Actions, apimend runs as two jobs, and each job holds one kind of secret:

| Job | Token | Model keys | Runs your code |
|---|---|---|---|
| `prepare` / `respond` | read-only (`contents`, `pull-requests`, `issues`: read) | yes | yes: your tests run during verification |
| `publish` | write token (`contents`, `pull-requests`, `issues`: write) | no (it refuses any) | no |

`prepare` (or `respond`, for review comments) fixes and verifies, then uploads a plan.
`publish` downloads the plan, treats it as untrusted, checks it against its own event, a fresh
checkout and live GitHub state, rebuilds every change itself and runs the secret guard again
before it writes anything. A plan that fails any check is refused and nothing is written.

### What apimend guarantees

- **apimend never merges.** It opens draft PRs (or ready PRs only under `autonomy: pr` and
  only when every cap allows it), issues and replies. A human reviews and merges.
- **The write token never shares a job with your code.** Code in your repository or its
  dependencies can reach the read-only token and the model keys, not the write token.
- **apimend never changes a secret.** A fix may change how a credential is sent, never its
  value, which environment variable or secret it comes from, or secret-store configuration.
  Every diff passes the secret guard, in `prepare` and again in `publish`.
- **Model keys stay out of your tests' environment.** Keys passed through the `model-env`
  input go to a private file that apimend reads, deletes and loads into its own process after
  start; the tests get an allowlisted environment.
- **Memory stores metadata only.** The `apimend/state` branch holds change ids, PR numbers,
  outcomes and short filtered reasons: no code, payloads or secrets.
- **Changes come from reviewed manifests.** How far apimend goes on its own is the most
  conservative of the change's `fixability`, the manifest's trust tier, the verification
  result and your `autonomy` setting. A `generated` manifest never gets more than a draft PR
  or an issue.

### Where the protections stop

These are known and accepted; they are also recorded in the design doc (§13).

- **A compromised read-only job.** If your tests or dependencies are hostile, they control the
  `prepare` or `respond` job. They can spend the model keys and read the read-only token. They
  can make `publish` open PRs and issues with bot-written text and push a new `apimend/*`
  branch whose diff passes the secret guard and path rules. They can write `apimend/state`
  content that passes the metadata checks, which can make apimend skip or re-propose a change
  and plant learned rules that later reach the Fixer as data. Under `autonomy: pr`, they can
  get an LLM-written PR marked ready when every cap allows it. In the respond workflow, they
  can get a guarded, in-scope commit pushed in answer to a comment that is still unanswered and
  written by someone with write access. They cannot push to the default branch or to any other
  existing branch (except, as above, an open apimend PR's branch in answer to such a comment),
  push tags, approve PRs, change workflows, or read the write token.
- **Learned-rule text is not bound to the comment it came from.** Binding it would need a model
  in `publish`, which holds no model keys by design.
- **Persistent self-hosted runners.** The split assumes each job gets a fresh machine, as on
  GitHub-hosted or ephemeral self-hosted runners. On a persistent self-hosted runner, files or
  processes your code leaves behind in `prepare` can still be there when `publish` runs on the
  same machine with the write token.

### Best-effort limits

Some checks are a safety net for mistakes in model-written code, not a boundary against a
hostile repository. They are best-effort:

- **The secret guard** follows credential values through plain assignments and imports. It
  does not follow them through tuple unpacking, `for` or `with` targets, or `:=`; it counts
  credential uses per file, not per call; it does not trace a helper class back to where its
  credential came from, or a root name that is rebound without an import. A change it misses
  still goes to a human as a PR.
- **Text in PR bodies and replies** is escaped so that model or plan text can't add links,
  mentions or HTML. Routing reasons and contract-check messages are escaped for table cells
  only, and `#N` cross-links in notes are not kept as links.
- **The memory text filter** drops reasons and rules that look like they carry a credential. A
  short, lowercase, letters-only value after a credential word can get through.
- **Process cleanup on macOS.** Outside Linux, killing the test process group is best-effort:
  a process that detaches with `setsid` can outlive the run.

## Recommended setup

- Use dedicated model keys with a spend cap; your tests' code can reach them.
- Pin the Action to a release tag, or better its commit SHA (`manohosnyy/apimend@<sha>`).
- Keep the workflows' `permissions` as in `examples/workflows/`: read-only for `prepare` and
  `respond`, write only for `publish`, nothing at the workflow level.
- Run on GitHub-hosted or ephemeral self-hosted runners.
- Exclude `apimend/state` from branch rulesets, and if you use a personal access token, add
  `branches-ignore: [apimend/state]` to your `push` workflows.
- Review every apimend PR like any other contributor's: it is a draft for a reason.
