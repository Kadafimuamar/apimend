#!/usr/bin/env bash
# Builds the `apimend prepare`, `publish` or `respond` command line from the action's inputs.
# Every input is one argv element: nothing is re-parsed by the shell, globbed or split
# (except pass-env names).
set -euo pipefail

cmd="${INPUT_COMMAND:-}"
case "$cmd" in
  prepare | publish | respond) ;;
  run | "")
    echo "apimend: the Action now runs as two jobs (prepare, publish); see examples/workflows/apimend.yml" >&2
    exit 2
    ;;
  *)
    echo "apimend: unknown command: $cmd (expected prepare, publish or respond)" >&2
    exit 2
    ;;
esac

# The plan prepare uploads and publish downloads: both paths are fixed by the Action.
plan_file="${RUNNER_TEMP:-}/apimend-plan.json"
plan_dir_file="${RUNNER_TEMP:-}/apimend-plan/apimend-plan.json"

if [[ -z "${INPUT_MANIFEST:-}" ]]; then
  echo "apimend: the manifest input is required for $cmd" >&2
  exit 2
fi

if [[ "$cmd" == "publish" ]]; then
  : "${RUNNER_TEMP:?apimend: RUNNER_TEMP is not set}"
  # Publish reads the same working-directory, config and manifest inputs as prepare, each
  # one argv element, so both jobs name the same checkout-relative paths; it refuses a
  # plan that names others. It takes no specs, interpreter or test environment: it runs
  # no repo code.
  args=(publish "$plan_dir_file" --working-directory "$INPUT_WORKING_DIRECTORY")
  if [[ -n "${INPUT_CONFIG:-}" ]]; then
    args+=(--config "$INPUT_CONFIG")
  fi
  case "${APIMEND_PUBLISH_STEP:-}" in
    base) args+=(--base-only) ;;
    send) args+=(--manifest "$INPUT_MANIFEST" --checkout ".apimend-publish") ;;
    *)
      echo "apimend: publish runs inside the Action only" >&2
      exit 2
      ;;
  esac
  exec uv run --locked --project "$GITHUB_ACTION_PATH" apimend "${args[@]}"
fi

args=(
  "$cmd" "$INPUT_WORKING_DIRECTORY"
  --manifest "$INPUT_MANIFEST"
)
if [[ "$cmd" == "prepare" || "$cmd" == "respond" ]]; then
  : "${RUNNER_TEMP:?apimend: RUNNER_TEMP is not set}"
  # Both write the plan the publish job re-checks. Publish reads working-directory
  # relative to its own checkout (or, for respond, its own fetch) at the workspace root.
  if [[ "$INPUT_WORKING_DIRECTORY" == /* ]]; then
    echo "apimend: apimend prepare in the Action needs the repository checked out at the workspace root, with working-directory and config relative to it" >&2
    exit 2
  fi
  args+=(--plan-out "$plan_file")
fi
# Empty spec inputs: apimend fetches the specs the manifest pins.
if [[ -n "${INPUT_SPEC:-}" ]]; then
  args+=(--spec "$INPUT_SPEC")
fi
if [[ -n "${INPUT_TO_SPEC:-}" ]]; then
  args+=(--to-spec "$INPUT_TO_SPEC")
fi
if [[ -n "${INPUT_CONFIG:-}" ]]; then
  args+=(--config "$INPUT_CONFIG")
fi
if [[ -n "${INPUT_PYTHON:-}" ]]; then
  args+=(--python "$INPUT_PYTHON")
fi
set -f  # no globbing while splitting the pass-env names
for name in ${INPUT_PASS_ENV:-}; do
  if [[ ! "$name" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]]; then
    echo "apimend: invalid pass-env name: $name" >&2
    exit 2
  fi
  args+=(--pass-env "$name")
done
set +f
if [[ "$cmd" == "respond" ]]; then
  args+=(--event "$GITHUB_EVENT_PATH")
fi

exec uv run --locked --project "$GITHUB_ACTION_PATH" apimend "${args[@]}"
