#!/usr/bin/env bash
set -euo pipefail
source "$DEMO_ROOT/tests/lib.sh"

section "Application lifecycle after guided adoption"

test -s "$DEMO_ROOT/baseharbor.yaml"

reference_managed_owner
if [ -n "${CI:-}" ] && [ "${BASEHARBOR_DEMO_REFERENCE_MANAGED_OWNER:-0}" != "1" ]; then
  source "$DEMO_ROOT/tests/policy/operator-test-certificate.sh"
  trap operator_test_idp_cleanup EXIT
  operator_test_idp_setup dev
fi

(
  cd "$DEMO_ROOT"
  "$BAHA" app plan | python3 "$DEMO_ROOT/tests/backup-restore/copy_stream.py" "$ARTIFACT_DIR/plan.txt"
  reference_managed_owner
  if ! run_json plan "$BAHA" app plan -o json; then
    test "${BASEHARBOR_DEMO_REFERENCE_MANAGED_OWNER:-0}" = "1"
    jq -e --arg resource "$BASEHARBOR_TARGET/dev" '
      .contract_version == "v1" and .error.code == "authentication_failed" and
      .error.cause == "operator_authentication_required" and .error.resource == $resource
    ' "$ARTIFACT_DIR/plan.stderr.txt" >/dev/null
    reference_managed_owner
    run_json plan "$BAHA" app plan -o json
  fi
  preflight_ok=false
  for attempt in 1 2 3; do
    reference_managed_owner
    if "$BAHA" app preflight | python3 "$DEMO_ROOT/tests/backup-restore/copy_stream.py" "$ARTIFACT_DIR/preflight.txt"; then
      preflight_ok=true
      break
    fi
    sleep 2
  done
  test "$preflight_ok" = true
  reference_managed_owner
  "$BAHA" app status | python3 "$DEMO_ROOT/tests/backup-restore/copy_stream.py" "$ARTIFACT_DIR/status.txt"
  reference_managed_owner
  "$BAHA" app doctor | python3 "$DEMO_ROOT/tests/backup-restore/copy_stream.py" "$ARTIFACT_DIR/doctor.txt"
)

grep -q '^READY' "$ARTIFACT_DIR/doctor.txt"
assert_no_secret_leak "$ARTIFACT_DIR/status.txt"
assert_no_secret_leak "$ARTIFACT_DIR/doctor.txt"
pass "Plan / Preflight / Status / Doctor" "advanced read-only diagnostics remain available after the normal happy path"

(
  cd "$DEMO_ROOT"
  run_consented "$BAHA" app down --yes > "$ARTIFACT_DIR/down.json"
  jq -e --arg target "$BASEHARBOR_TARGET" '
    .contract_version == "v1" and .operation == "stop" and .state == "stopped" and
    .target == $target and .application == "demo" and .environment == "dev" and
    .verified == true and .owner_preserved == true and .data_preserved == true and .data_deleted == false
  ' "$ARTIFACT_DIR/down.json" >/dev/null
  run_consented "$BAHA" app up | python3 "$DEMO_ROOT/tests/backup-restore/copy_stream.py" "$ARTIFACT_DIR/up-after-down.txt"
  reference_managed_owner
  "$BAHA" app doctor | python3 "$DEMO_ROOT/tests/backup-restore/copy_stream.py" "$ARTIFACT_DIR/doctor-after-resume.txt"
)
grep -q '^READY' "$ARTIFACT_DIR/doctor-after-resume.txt"
pass "Down / Up" "recommended repository command resumes persistent runtime"

(
  cd "$DEMO_ROOT"
  run_consented "$BAHA" app up > "$ARTIFACT_DIR/up-idempotent.txt"
  reference_managed_owner
)
(
  cd "$DEMO_ROOT"
  "$BAHA" app status -o json > "$ARTIFACT_DIR/up-idempotent-status.json"
)
jq -e '.ready == true' "$ARTIFACT_DIR/up-idempotent-status.json" >/dev/null
pass "Idempotency" "second baha app up converged without manual repair"
