#!/usr/bin/env bash
set -euo pipefail

: "${DEMO_ROOT:?DEMO_ROOT is required}"
: "${ARTIFACT_DIR:?ARTIFACT_DIR is required}"
: "${BAHA:?BAHA is required}"

mkdir -p "$ARTIFACT_DIR"
RESULTS_FILE="$ARTIFACT_DIR/results.tsv"
touch "$RESULTS_FILE"

set -E
record_unexpected_assertion_failure() {
  local exit_code=$?
  local source_line="$1"
  local failed_command="$2"
  if [ -n "${DEMO_FAILURE_RECORD:-}" ]; then
    printf -v failure_detail '%s:%s: assertion command failed (exit %s): %q' \
      "${BASH_SOURCE[1]:-${BASH_SOURCE[0]}}" "$source_line" "$exit_code" "$failed_command"
    printf '%s\n' "$failure_detail" > "$DEMO_FAILURE_RECORD"
  fi
  return "$exit_code"
}
if [ -z "$(trap -p ERR)" ]; then
  trap 'record_unexpected_assertion_failure "$LINENO" "$BASH_COMMAND"' ERR
fi

CONTAINER_CLI="${BASEHARBOR_TEST_RUNTIME:-}"
if [ "$CONTAINER_CLI" = "static" ]; then
  CONTAINER_CLI=""
elif [ -z "$CONTAINER_CLI" ]; then
  if command -v docker >/dev/null 2>&1; then
    CONTAINER_CLI=docker
  elif command -v podman >/dev/null 2>&1; then
    CONTAINER_CLI=podman
  else
    echo "Neither docker nor podman is available for runtime acceptance diagnostics." >&2
    exit 1
  fi
fi
if [ -n "$CONTAINER_CLI" ]; then
  command -v "$CONTAINER_CLI" >/dev/null 2>&1
fi
export CONTAINER_CLI

section() {
  printf '\n== %s ==\n' "$1"
}

record() {
  printf '%s\t%s\t%s\n' "$1" "$2" "${3:-}" >> "$RESULTS_FILE"
}

pass() {
  printf 'PASS  %s\n' "$1"
  record "$1" PASS "${2:-}"
}

fail() {
  printf 'FAIL  %s: %s\n' "$1" "${2:-failed}" >&2
  record "$1" FAIL "${2:-failed}"
  return 1
}

reference_managed_owner() {
  if [ "${BASEHARBOR_DEMO_REFERENCE_MANAGED_OWNER:-0}" = "1" ]; then
    timeout --kill-after=5s 540s python3 "$DEMO_ROOT/tests/policy/reference-managed-owner.py" "$@"
  fi
}

assert_local_core_ready() {
  local report="$1"
  if ! "$BAHA" platform local doctor --json </dev/null >"$report" ||
     ! jq -e '.ready == true' "$report" >/dev/null; then
    cat "$report" >&2
    return 1
  fi
}

clean_generated_state() {
  rm -rf "$DEMO_ROOT/.baseharbor" "$DEMO_ROOT/baseharbor.yaml" "$DEMO_ROOT/baseharbor.repository.yaml" "$DEMO_ROOT/envs/dev/baseharbor.yaml" "$DEMO_ROOT/envs/test/baseharbor.yaml" "$DEMO_ROOT/envs/prod/baseharbor.yaml"
}

assert_no_secret_leak() {
  local file="$1"
  if [ ! -f "$file" ] || [ ! -r "$file" ]; then
    echo "secret-disclosure evidence file is missing or unreadable: $file" >&2
    return 1
  fi
  if grep -Fq 'acceptance-secret-value' "$file" ||
     grep -Eqi '(AWS_SECRET_ACCESS_KEY|APP_SECRET)=([^<]|$)' "$file"; then
    echo "secret disclosure detected in $file" >&2
    return 1
  fi
  return 0
}


assert_no_grep_match() {
  local status=0
  grep "$@" >/dev/null || status=$?
  if [ "$status" -ne 1 ]; then
    echo "negative content assertion failed (grep exit $status)" >&2
    return 1
  fi
}

remove_managed_service_for_reconcile() {
  local service="$1"
  local project="$2"

  if [ "$CONTAINER_CLI" = "podman" ]; then
    local expected unit
    expected="$project-$service"
    unit="$expected.service"
    systemctl --user stop "$unit" >/dev/null 2>&1 || true
    for _ in 1 2 3 4 5; do
      if ! "$CONTAINER_CLI" container exists "$expected" >/dev/null 2>&1; then
        return 0
      fi
      sleep 1
    done
    "$CONTAINER_CLI" rm -f "$expected" >/dev/null 2>&1 || true
    return 0
  fi

  local container
  container="$(container_id_for_service "$service" "$project")"
  test -n "$container"
  "$CONTAINER_CLI" rm -f "$container" >/dev/null
}
container_id_for_service() {
  local service="$1"
  local project="${2:-}"
  local id=""

  if [ -n "$project" ]; then
    id="$("$CONTAINER_CLI" ps -q       --filter "label=com.docker.compose.project=$project"       --filter "label=com.docker.compose.service=$service" | head -n1 || true)"
  else
    id="$("$CONTAINER_CLI" ps -q       --filter "label=com.docker.compose.service=$service" | head -n1 || true)"
  fi

  if [ -z "$id" ] && [ "$CONTAINER_CLI" = "podman" ]; then
    if [ -n "$project" ]; then
      expected="$project-$service"
      if "$CONTAINER_CLI" container exists "$expected" >/dev/null 2>&1; then
        id="$expected"
      fi
    fi
    if [ -z "$id" ]; then
      id="$("$CONTAINER_CLI" ps --format '{{.ID}} {{.Names}}' | awk -v s="$service" '$2 == s || $2 ~ ("(^|[-_])" s "($|[-_])") {print $1; exit}')"
    fi
  fi

  printf '%s\n' "$id"
}

run_json() {
  local name="$1"; shift
  local stdout_file="$ARTIFACT_DIR/$name.json"
  local stderr_file="$ARTIFACT_DIR/$name.stderr.txt"
  local rc

  set +e
  "$@" >"$stdout_file" 2>"$stderr_file"
  rc=$?
  set -e

  if [ "$rc" -ne 0 ]; then
    printf 'run_json %s failed with exit code %s\n' "$name" "$rc" >&2
    cat "$stderr_file" >&2 || true
    return "$rc"
  fi

  if ! jq -e . "$stdout_file" >/dev/null; then
    printf 'run_json %s produced invalid JSON\n' "$name" >&2
    cat "$stdout_file" >&2 || true
    cat "$stderr_file" >&2 || true
    return 1
  fi

  assert_no_secret_leak "$stdout_file"
}


dev_gateway_port() {
  local state port
  state="$XDG_DATA_HOME/baseharbor/targets/$BASEHARBOR_TARGET/developer-access/dev/gateway/routes.json"
  if [ ! -s "$state" ]; then
    echo "developer gateway state is missing: $state" >&2
    return 1
  fi
  port="$(jq -r '.host_port // empty' "$state")"
  if [[ ! "$port" =~ ^[0-9]+$ ]] || [ "$port" -lt 1 ] || [ "$port" -gt 65535 ]; then
    echo "developer gateway state contains invalid host_port: $state" >&2
    return 1
  fi
  printf '%s\n' "$port"
}

dev_gateway_url() {
  local host="$1"
  local port
  port="$(dev_gateway_port)"
  if [ "$port" = "443" ]; then
    printf 'https://%s\n' "$host"
  else
    printf 'https://%s:%s\n' "$host" "$port"
  fi
}

# Positive native fixtures only; negative consent tests invoke Core directly.
run_consented() {
  python3 "$DEMO_ROOT/tests/fixture-consent.py" "$@"
}
