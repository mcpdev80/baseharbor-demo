#!/usr/bin/env bash
set -euo pipefail
source "$DEMO_ROOT/tests/lib.sh"

section "Cross-application connectivity"
if [ -n "${CI:-}" ]; then
  source "$DEMO_ROOT/tests/policy/operator-test-certificate.sh"
  trap operator_test_idp_cleanup EXIT
  operator_test_idp_setup dev
fi
companion_parent="$(mktemp -d "$DEMO_ROOT/.connectivity.XXXXXX")"
companion="$companion_parent/companion-app"
cp -a "$DEMO_ROOT/companion-app" "$companion"
cleanup_companion() {
  local status=$? cleanup_status=0
  set +e
  if [ -d "$companion" ]; then
    (
      cd "$companion"
      run_consented "$BAHA" app destroy --yes --full-reset >"$ARTIFACT_DIR/companion-cleanup.json" 2>"$ARTIFACT_DIR/companion-cleanup.stderr.txt"
    )
    cleanup_status=$?
  fi
  if [ "$cleanup_status" -eq 0 ]; then
    rm -rf "$companion_parent"
  else
    cat "$ARTIFACT_DIR/companion-cleanup.stderr.txt" >&2
    printf 'Companion cleanup failed; source retained at %s\n' "$companion" >&2
    [ "$status" -ne 0 ] || status="$cleanup_status"
  fi
  if [ -n "${CI:-}" ]; then
    operator_test_idp_cleanup
  fi
  exit "$status"
}
trap cleanup_companion EXIT

run_connectivity_step() {
  local step="$1" output="$2" rc=0
  shift 2
  if "$@" >"$output" 2>&1; then
    return 0
  else
    rc=$?
  fi
  echo "connectivity $step failed (rc=$rc)" >&2
  cat "$output" >&2 || true
  return "$rc"
}

# Keep each command's transcript, and report its real status before stopping.
# Commands are dependent, so later setup must not continue after a failed step.
(
  cd "$companion"
  run_connectivity_step inspect "$ARTIFACT_DIR/companion-inspect.txt" "$BAHA" app inspect .
  run_connectivity_step init "$ARTIFACT_DIR/companion-init.json" "$BAHA" app init --quick --json
  run_connectivity_step up "$ARTIFACT_DIR/companion-up.txt" run_consented "$BAHA" up --yes
  run_connectivity_step doctor "$ARTIFACT_DIR/companion-doctor.txt" "$BAHA" app doctor
)
grep -q '^READY' "$ARTIFACT_DIR/companion-doctor.txt"
companion_app_name="$(awk '/^[[:space:]]*name:[[:space:]]*/ {sub(/^[[:space:]]*name:[[:space:]]*/, ""); gsub(/["'\'' ]/, ""); print; exit}' "$companion/baseharbor.yaml")"
[ -n "$companion_app_name" ]
printf '%s\n' "$companion_app_name" > "$ARTIFACT_DIR/companion-app-name.txt"
pass "Companion Adoption" "second ordinary Compose app adopted through baha up"

if [ -n "${CI:-}" ]; then
  (cd "$DEMO_ROOT" && operator_test_idp_login dev)
fi

(
  cd "$companion"
  "$BAHA" app inspect . -o json > "$ARTIFACT_DIR/companion-inspect-after-up.json"
  "$BAHA" status -o json > "$ARTIFACT_DIR/companion-status.json"
)
"$CONTAINER_CLI" ps -a --format '{{.ID}}	{{.Names}}	{{.Label "com.docker.compose.project"}}	{{.Label "com.docker.compose.service"}}' > "$ARTIFACT_DIR/connectivity-runtime-containers.tsv" 2>&1 || true

(
  cd "$DEMO_ROOT"
  if ! "$BAHA" connect demo/demo-app "$companion_app_name/companion-app" > "$ARTIFACT_DIR/connect.txt" 2> "$ARTIFACT_DIR/connect.stderr.txt"; then
    cat "$ARTIFACT_DIR/connect.stderr.txt" >&2 || true
    cat "$ARTIFACT_DIR/connectivity-runtime-containers.tsv" >&2 || true
    exit 1
  fi
  "$BAHA" connections > "$ARTIFACT_DIR/connections.txt"
)
grep -q 'demo' "$ARTIFACT_DIR/connections.txt"
grep -q "$companion_app_name" "$ARTIFACT_DIR/connections.txt"
pass "Cross-App Connectivity" "directed connection created"

(
  cd "$DEMO_ROOT"
  "$BAHA" disconnect demo/demo-app "$companion_app_name/companion-app" > "$ARTIFACT_DIR/disconnect.txt"
  "$BAHA" connections > "$ARTIFACT_DIR/connections-after-disconnect.txt"
)
assert_no_grep_match -q "demo.*$companion_app_name" "$ARTIFACT_DIR/connections-after-disconnect.txt"
pass "Cross-App Isolation" "disconnect removed directed access"

(
  cd "$companion"
  run_consented "$BAHA" app destroy --yes --full-reset >"$ARTIFACT_DIR/companion-destroy.json" 2>"$ARTIFACT_DIR/companion-destroy.stderr.txt"
)
trap - EXIT
rm -rf "$companion_parent"
if [ -n "${CI:-}" ]; then
  operator_test_idp_cleanup
fi
