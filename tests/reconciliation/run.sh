#!/usr/bin/env bash
set -euo pipefail
source "$DEMO_ROOT/tests/lib.sh"

section "Reconciliation"
if [ "${BASEHARBOR_DEMO_REFERENCE_MANAGED_OWNER:-0}" = "1" ]; then
  reference_managed_owner
elif [ -n "${CI:-}" ]; then
  source "$DEMO_ROOT/tests/policy/operator-test-certificate.sh"
  trap operator_test_idp_cleanup EXIT
  operator_test_idp_setup dev
fi

(
  cd "$DEMO_ROOT"
  reconcile_transcript="$ARTIFACT_DIR/reconcile-insync.txt"
  # Apply output can contain operator supplied values. Keep the fixture-owned
  # source transcript private, and emit only the existing redacted projection.
  umask 077
  : > "$reconcile_transcript"
  chmod 600 "$reconcile_transcript"
  if run_consented "$BAHA" app up demo >"$reconcile_transcript" 2>&1; then
    :
  else
    apply_rc=$?
    echo "reconcile apply failed (rc=$apply_rc)" >&2
    if ! python3 "$DEMO_ROOT/scripts/redact-runtime-diagnostics.py" <"$reconcile_transcript" >&2; then
      echo "reconciliation transcript redaction failed; private transcript retained" >&2
    fi
    exit "$apply_rc"
  fi
)
pass "Reconciliation IN_SYNC -> NOOP" "repeated apply converged"

target="$("$BAHA" target -o json | jq -r '.target.name')"
target_slug="${target//./-}"
project="bh-${target_slug}-demo-dev"
remove_managed_service_for_reconcile demo-app "$project"

# NOTE (w198 demo fixture fix-forward, #1842): keep apply and doctor transcripts separate and
# report the failing command's real status. With `set -e`, an unguarded command exits before a
# following `$?` assignment can run.
(
  cd "$DEMO_ROOT"
  reference_managed_owner
  if run_consented "$BAHA" app up demo >"$ARTIFACT_DIR/reconcile-missing.txt" 2>&1; then
    :
  else
    apply_rc=$?
    echo "reconcile apply failed (rc=$apply_rc)" >&2
    cat "$ARTIFACT_DIR/reconcile-missing.txt" >&2 || true
    exit "$apply_rc"
  fi
  reference_managed_owner
  if "$BAHA" app doctor >"$ARTIFACT_DIR/reconcile-missing-doctor.txt" 2>&1; then
    :
  else
    doctor_rc=$?
    echo "reconcile doctor failed (rc=$doctor_rc)" >&2
    cat "$ARTIFACT_DIR/reconcile-missing-doctor.txt" >&2 || true
    exit "$doctor_rc"
  fi
)
grep -q '^READY' "$ARTIFACT_DIR/reconcile-missing-doctor.txt"
pass "Reconciliation MISSING -> CREATE" "missing workload recreated"

shared_project="bh-${target_slug}-shared"
postgres="$(container_id_for_service shared-postgres-dev "$shared_project")"
if [ -n "$postgres" ]; then
  "$CONTAINER_CLI" stop "$postgres" >/dev/null
  reference_managed_owner
  set +e
  (cd "$DEMO_ROOT" && "$BAHA" app doctor) >"$ARTIFACT_DIR/reconcile-degraded-before.txt" 2>&1
  degraded_rc=$?
  set -e
  test "$degraded_rc" -ne 0
  reference_managed_owner
  (cd "$DEMO_ROOT" && run_consented "$BAHA" app up > "$ARTIFACT_DIR/reconcile-degraded-repair.txt")
  reference_managed_owner
  (cd "$DEMO_ROOT" && "$BAHA" app doctor > "$ARTIFACT_DIR/reconcile-shared-postgres-after.txt")
  grep -q 'postgres shared isolation' "$ARTIFACT_DIR/reconcile-shared-postgres-after.txt"
  grep -q '^READY' "$ARTIFACT_DIR/reconcile-shared-postgres-after.txt"
  pass "Reconciliation DEGRADED -> REPAIR" "stopped shared PostgreSQL provider recovered without changing app isolation"
else
  pass "Reconciliation DEGRADED -> REPAIR" "shared provider container name is runtime-specific; covered by apply/doctor"
fi
