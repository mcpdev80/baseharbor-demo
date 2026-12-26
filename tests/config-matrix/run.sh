#!/usr/bin/env bash
set -euo pipefail
source "$DEMO_ROOT/tests/lib.sh"

section "Capability config matrix"

matrix_root="$(mktemp -d "$DEMO_ROOT/.config-matrix.XXXXXX")"
bootstrap_root=""
cleanup_matrix() {
  local status=$?
  if [ -n "$bootstrap_root" ]; then
    rm -rf "$bootstrap_root"
  fi
  if [ "$status" -eq 0 ]; then
    rm -rf "$matrix_root"
  else
    printf 'Config matrix failed; source retained at %s\n' "$matrix_root" >&2
  fi
}
trap cleanup_matrix EXIT

# Runtime matrix applications need an installation owner for their Target,
# including cases with no managed providers of their own. Bootstrap the shared
# control plane using the same isolated project-root convention as
# tests/core-bootstrap.sh. Keep its root under RUNNER_TEMP and bind both
# commands to that exact root; the matrix root remains separate and outside
# each application repository so `baha app up` does not read the Demo Compose
# source as an application. The static contract suite remains mutation-free and
# is qualified separately.
if [ -z "${DEMO_SUITE:-}" ]; then
  bootstrap_root="$(mktemp -d "${RUNNER_TEMP:-/tmp}/baseharbor-core-bootstrap.XXXXXX")"
  (
    cd "$bootstrap_root"
    export BASEHARBOR_DEMO_ALLOWED_PROJECT_ROOT="$bootstrap_root"
    if ! run_consented "$BAHA" platform local up --yes >"$ARTIFACT_DIR/core-bootstrap-up.txt" 2>&1; then
      cat "$ARTIFACT_DIR/core-bootstrap-up.txt" >&2
      exit 1
    fi
    assert_local_core_ready "$ARTIFACT_DIR/core-bootstrap-doctor.json"
    reference_managed_owner --fresh
  )
fi

python3 "$DEMO_ROOT/tests/config-matrix/contract_check.py"   --baha "$BAHA"   --demo-root "$DEMO_ROOT"   | python3 "$DEMO_ROOT/tests/backup-restore/copy_stream.py" "$ARTIFACT_DIR/config-matrix-contract.txt"

run_runtime_case() {
  local case_id="$1"
  local port="$2"
  local case_root="$matrix_root/$case_id"
  mkdir -p "$case_root"
  python3 "$DEMO_ROOT/tests/config-matrix/render_runtime_compose.py" \
    --matrix "$DEMO_ROOT/tests/config-matrix/cases.json" \
    --case "$case_id" \
    --output "$case_root/compose.yaml"

  python3 "$DEMO_ROOT/tests/config-matrix/render.py"     --matrix "$DEMO_ROOT/tests/config-matrix/cases.json"     --case "$case_id"     --output "$case_root/baseharbor.yaml"

  (
    cd "$case_root"
    export DEMO_HTTP_PORT="$port"
    reference_managed_owner

    manifest_before="$(sha256sum baseharbor.yaml | awk '{print $1}')"
    "$BAHA" app setup init --quick --json >"$ARTIFACT_DIR/config-matrix-$case_id-init.json"
    test "$manifest_before" = "$(sha256sum baseharbor.yaml | awk '{print $1}')"
    # Source init is read-only. The first acknowledged apply materializes the
    # selected providers; its internal preflight still precedes mutation. The
    # public preflight can then verify real OpenBao/secret prerequisites.
    if ! run_consented "$BAHA" app up --yes >"$ARTIFACT_DIR/config-matrix-$case_id-up.txt" 2>&1; then
      cat "$ARTIFACT_DIR/config-matrix-$case_id-up.txt" >&2
      return 1
    fi
    reference_managed_owner
    if ! "$BAHA" app preflight >"$ARTIFACT_DIR/config-matrix-$case_id-preflight.txt" 2>&1; then
      cat "$ARTIFACT_DIR/config-matrix-$case_id-preflight.txt" >&2
      return 1
    fi
    "$BAHA" app status -o json >"$ARTIFACT_DIR/config-matrix-$case_id-status.json"
    "$BAHA" app doctor >"$ARTIFACT_DIR/config-matrix-$case_id-doctor.txt"
    "$BAHA" app data env --format json >"$ARTIFACT_DIR/config-matrix-$case_id-env.json"

    jq -e '.state == "running"' "$ARTIFACT_DIR/config-matrix-$case_id-status.json" >/dev/null
    grep -q '^READY' "$ARTIFACT_DIR/config-matrix-$case_id-doctor.txt"

    case "$case_id" in
      workload-only)
        jq -e '
          has("DATABASE_URL") | not
        ' "$ARTIFACT_DIR/config-matrix-$case_id-env.json" >/dev/null
        jq -e '
          has("REDIS_URL") | not
        ' "$ARTIFACT_DIR/config-matrix-$case_id-env.json" >/dev/null
        jq -e '
          has("VALKEY_URL") | not
        ' "$ARTIFACT_DIR/config-matrix-$case_id-env.json" >/dev/null
        jq -e '
          has("S3_ENDPOINT") | not
        ' "$ARTIFACT_DIR/config-matrix-$case_id-env.json" >/dev/null
        jq -e '
          has("APP_SECRET") | not
        ' "$ARTIFACT_DIR/config-matrix-$case_id-env.json" >/dev/null
        jq -e '
          has("OIDC_ISSUER") | not
        ' "$ARTIFACT_DIR/config-matrix-$case_id-env.json" >/dev/null
        jq -e '
          has("OTEL_EXPORTER_OTLP_ENDPOINT") | not
        ' "$ARTIFACT_DIR/config-matrix-$case_id-env.json" >/dev/null
        ;;
      developer-core)
        jq -e 'has("DATABASE_URL")' "$ARTIFACT_DIR/config-matrix-$case_id-env.json" >/dev/null
        jq -e '(has("REDIS_URL") or has("VALKEY_URL"))' "$ARTIFACT_DIR/config-matrix-$case_id-env.json" >/dev/null
        jq -e 'has("APP_SECRET") | not' "$ARTIFACT_DIR/config-matrix-$case_id-env.json" >/dev/null
        jq -e '
          any(.checks[]?; .name == "required-secret/APP_SECRET" and .ok == true and .state == "ready")
        ' "$ARTIFACT_DIR/config-matrix-$case_id-status.json" >/dev/null
        jq -e 'has("S3_ENDPOINT") | not' "$ARTIFACT_DIR/config-matrix-$case_id-env.json" >/dev/null
        jq -e 'has("OIDC_ISSUER") | not' "$ARTIFACT_DIR/config-matrix-$case_id-env.json" >/dev/null
        jq -e 'has("OTEL_EXPORTER_OTLP_ENDPOINT") | not' "$ARTIFACT_DIR/config-matrix-$case_id-env.json" >/dev/null
        ;;
    esac

    down_result="$ARTIFACT_DIR/config-matrix-$case_id-down.txt"
    run_consented "$BAHA" app down --yes > "$down_result"
    jq -e --arg target "$BASEHARBOR_TARGET" --arg application "matrix-$case_id" '
      .contract_version == "v1" and .operation == "stop" and .state == "stopped" and
      .target == $target and .application == $application and .environment == "dev" and
      .verified == true and .owner_preserved == true and .data_preserved == true and .data_deleted == false
    ' "$down_result" >/dev/null
    run_consented "$BAHA" app up --yes >"$ARTIFACT_DIR/config-matrix-$case_id-reup.txt"
    reference_managed_owner
    "$BAHA" app doctor >"$ARTIFACT_DIR/config-matrix-$case_id-redoctor.txt"
    grep -q '^READY' "$ARTIFACT_DIR/config-matrix-$case_id-redoctor.txt"
    reference_managed_owner
    run_consented "$BAHA" app setup destroy --yes >"$ARTIFACT_DIR/config-matrix-$case_id-destroy.txt"
  )

  assert_no_secret_leak "$ARTIFACT_DIR/config-matrix-$case_id-status.json"
  assert_no_secret_leak "$ARTIFACT_DIR/config-matrix-$case_id-env.json"
}

# Standalone execution additionally proves two reduced runtime profiles.
# Atomic pre-release executes this gate as a static contract/plan proof; real
# provider semantics are proven by their dedicated minimal Docker/Podman gates.
# This avoids starting provider containers merely to validate portable planning.
if [ -z "${DEMO_SUITE:-}" ]; then
  run_runtime_case workload-only 18180
  run_runtime_case developer-core 18181
  pass "Config Matrix" "all contracts planned; reduced runtime profiles converge, restart and destroy"
else
  pass "Config Matrix" "all reduced contracts planned without mutation; targeted runtime matrix is a pre-release prerequisite"
fi
