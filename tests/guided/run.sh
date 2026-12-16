#!/usr/bin/env bash
set -euo pipefail
source "$DEMO_ROOT/tests/lib.sh"

# Fail-closed guided candidate-consent suite (review-128d R2 wiring).
# These regressions drive the PRODUCTION decision path against fake cores and
# exercise the New/Edit PTY helpers — neither needs a BaseHarbor runtime. They
# are discovered explicitly here (the repository workflow's unittest command
# only discovers tests/test_fixture_consent.py) and recorded into the shared
# results registry so the guided gate's transcript carries them. A bounded,
# writable ARTIFACT_DIR is required for the harness (drive.run_tty logs there).
export ARTIFACT_DIR="${ARTIFACT_DIR:-$DEMO_ROOT/artifacts}"
mkdir -p "$ARTIFACT_DIR"
export PYTHONDONTWRITEBYTECODE=1
section "Guided fail-closed candidate-consent + New/Edit regressions"
(
  cd "$DEMO_ROOT"
  python3 -m unittest discover -s tests/guided -p "test_*.py" -v \
    >"$ARTIFACT_DIR/guided-consent-discovery.txt" 2>&1
  rc=$?
  cat "$ARTIFACT_DIR/guided-consent-discovery.txt"
  [ "$rc" -eq 0 ]
)
pass "Guided Fail-Closed Consent + New/Edit" "production-path consent regressions + PTY helper regressions discovered and green"

section "Guided pristine-repository happy path"

# Config-matrix may have left target-wide providers running. Destroy them while
# their ownership and credentials are still available; deleting XDG state alone
# would orphan the runtime and mix fresh credentials with old database volumes.
echo "[phase] guided: destroy previous acceptance runtime before pristine init"
(
  cd "$DEMO_ROOT"
  reference_managed_owner
  run_consented "$BAHA" platform destroy --yes
) | python3 "$DEMO_ROOT/tests/backup-restore/copy_stream.py" "$ARTIFACT_DIR/guided-pristine-cleanup.txt"
test ! -e "$XDG_CONFIG_HOME/baseharbor"
test ! -e "$XDG_DATA_HOME/baseharbor"
# Recovery files are operator-held and intentionally survive full destroy.
# This isolated acceptance fixture owns its recovery directory and clears it
# only after the managed runtime has been successfully destroyed.
rm -rf "$XDG_DATA_HOME/baseharbor-recovery"
clean_generated_state
"$BAHA" target new "$BASEHARBOR_TARGET"   --runtime-provider "$BASEHARBOR_TEST_RUNTIME"   --access "local-$BASEHARBOR_TEST_RUNTIME"   --reference local   --scope default   --default >/dev/null

# Full installation destroy removed the prior installation owner as intended.
# Recreate the Core installation on the fresh Target before guided app `up`;
# otherwise the app lifecycle correctly refuses to load deployment state from
# a Target that has no authoritative installation owner.
guided_core_root="$DEMO_ROOT/tests/.guided-control-plane"
mkdir -p "$guided_core_root"
(
  cd "$guided_core_root"
  if ! run_consented "$BAHA" platform local up --yes >"$ARTIFACT_DIR/guided-core-up.txt" 2>&1; then
    cat "$ARTIFACT_DIR/guided-core-up.txt" >&2
    exit 1
  fi
  assert_local_core_ready "$ARTIFACT_DIR/guided-core-doctor.json"
  reference_managed_owner --fresh
  cd "$DEMO_ROOT"
  rmdir "$guided_core_root"
)

test ! -e "$DEMO_ROOT/baseharbor.yaml"
test ! -e "$DEMO_ROOT/baseharbor.repository.yaml"
test ! -e "$DEMO_ROOT/.baseharbor"

compose_before="$(sha256sum "$DEMO_ROOT/compose.yaml" | awk '{print $1}')"

echo "[phase] guided: initialize and converge application"
if [ "${DEMO_ATOMIC_GATE:-0}" = "1" ]; then
  BASEHARBOR_GUIDED_CAPABILITIES=""   BASEHARBOR_GUIDED_MANAGEMENT_UI="none"   python3 "$DEMO_ROOT/tests/guided/drive.py"
else
  python3 "$DEMO_ROOT/tests/guided/drive.py"
fi
reference_managed_owner

test -s "$DEMO_ROOT/baseharbor.yaml"
compose_after="$(sha256sum "$DEMO_ROOT/compose.yaml" | awk '{print $1}')"
test "$compose_before" = "$compose_after"

grep -q '^workload:' "$DEMO_ROOT/baseharbor.yaml"
grep -q '^  components:' "$DEMO_ROOT/baseharbor.yaml"
grep -q '^    - demo-app$' "$DEMO_ROOT/baseharbor.yaml"
if grep -Eq '^  (compose|services):' "$DEMO_ROOT/baseharbor.yaml"; then
  echo "guided manifest contains legacy workload source fields" >&2
  exit 1
fi
if [ "${DEMO_ATOMIC_GATE:-0}" != "1" ]; then
  grep -q '^metrics:' "$DEMO_ROOT/baseharbor.yaml"
  grep -q '^telemetry:' "$DEMO_ROOT/baseharbor.yaml"
  grep -q '^logs:' "$DEMO_ROOT/baseharbor.yaml"
  grep -q '^runtime:' "$DEMO_ROOT/baseharbor.yaml"
  grep -q '^identity:' "$DEMO_ROOT/baseharbor.yaml"
  grep -q 'management_ui' "$DEMO_ROOT/baseharbor.yaml"
  grep -q 'APP_SECRET' "$DEMO_ROOT/baseharbor.yaml"
  grep -q 'uploads' "$DEMO_ROOT/baseharbor.yaml"
fi

if [ -n "${CI:-}" ] && [ "${BASEHARBOR_DEMO_REFERENCE_MANAGED_OWNER:-0}" != "1" ]; then
  source "$DEMO_ROOT/tests/policy/operator-test-certificate.sh"
  trap operator_test_idp_cleanup EXIT
  operator_test_idp_setup dev
fi

# Provider and route assertions can outlast the managed owner's verified
# session. Check the same owner at each authenticated CLI boundary.
read_guided_state() {
  reference_managed_owner >&2 || return
  "$BAHA" "$@"
}

(
  cd "$DEMO_ROOT"
  echo "[phase] guided status: collect application readiness"
  read_guided_state app status --verbose | python3 "$DEMO_ROOT/tests/backup-restore/copy_stream.py" "$ARTIFACT_DIR/guided-status.txt"
  echo "[phase] guided doctor: verify provider and workload health"
  read_guided_state app doctor | python3 "$DEMO_ROOT/tests/backup-restore/copy_stream.py" "$ARTIFACT_DIR/guided-doctor.txt"
)

grep -q '^READY' "$ARTIFACT_DIR/guided-doctor.txt"
dev_domain="$(read_guided_state system domain | awk '$1 == "Domain" {print $2}')"
test "$dev_domain" = "baha.localhost"

if [ "${DEMO_ATOMIC_GATE:-0}" != "1" ]; then
  dev_credentials="$(mktemp)"
  chmod 600 "$dev_credentials"
  read_guided_state system credentials >"$dev_credentials"
  grep -Eq '^[[:space:]]*Username[[:space:]]+developer$' "$dev_credentials"
  password="$(awk '$1 == "Password" {print $2}' "$dev_credentials")"
  test -n "$password"
  rm -f "$dev_credentials"
  unset password
fi

gateway_ca="$XDG_DATA_HOME/baseharbor/targets/$BASEHARBOR_TARGET/developer-access/dev/gateway/runtime/ca.pem"
test -s "$gateway_ca"

canonical_hosts=(demo.baha.localhost)
if [ "${DEMO_ATOMIC_GATE:-0}" != "1" ]; then
  canonical_hosts+=(
    pgadmin.baha.localhost
    cache.baha.localhost
    storage.baha.localhost
    auth.baha.localhost
    auth-admin.baha.localhost
    secrets.baha.localhost
    metrics.baha.localhost
  )
fi

gateway_port="$(dev_gateway_port)"
for host in "${canonical_hosts[@]}"; do
  url="$(dev_gateway_url "$host")"
  grep -q "$url" "$ARTIFACT_DIR/guided-status.txt"
  code="$(curl -sS --cacert "$gateway_ca" --resolve "$host:$gateway_port:127.0.0.1" -o /dev/null -w '%{http_code}' "$url/")"
  test "$code" -ge 200
  test "$code" -lt 500
done

swagger_host="demo.baha.localhost"
swagger_url="$(dev_gateway_url "$swagger_host")/swagger/"
grep -q "$swagger_url" "$ARTIFACT_DIR/guided-status.txt"
swagger_code="$(curl -sS --cacert "$gateway_ca" --resolve "$swagger_host:$gateway_port:127.0.0.1" -o /dev/null -w '%{http_code}' "$swagger_url")"
test "$swagger_code" -ge 200
test "$swagger_code" -lt 400

if [ "${DEMO_ATOMIC_GATE:-0}" != "1" ]; then
  (
    cd "$DEMO_ROOT"
    read_guided_state app status -o json > "$ARTIFACT_DIR/guided-status.json"
  )
  jq -e '
    .ready == true and
    any(.checks[];
      .name == "postgres/default" and .ok == true and
      (.detail | contains("scope=shared owner=demo/dev"))
    ) and
    any(.checks[];
      .name == "valkey" and .ok == true and
      (.detail | contains("app-isolated Valkey resource")) and
      (.detail | contains("shared Target provider"))
    ) and
    any(.checks[];
      .name == "postgres/isolation" and .ok == true and
      (.detail | contains("cross-application access isolation verified"))
    )
  ' "$ARTIFACT_DIR/guided-status.json" >/dev/null
  assert_no_secret_leak "$ARTIFACT_DIR/guided-status.json"
fi

if grep -Eq 'https://(127\.0\.0\.1|localhost):[0-9]+' "$ARTIFACT_DIR/guided-status.txt"; then
  echo "guided status exposed implementation-detail loopback URLs" >&2
  exit 1
fi

assert_no_secret_leak "$ARTIFACT_DIR/guided-init.txt"
assert_no_secret_leak "$ARTIFACT_DIR/guided-up.txt"
assert_no_secret_leak "$ARTIFACT_DIR/guided-status.txt"
assert_no_secret_leak "$ARTIFACT_DIR/guided-doctor.txt"

if [ "${DEMO_ATOMIC_GATE:-0}" = "1" ]; then
  pass "Guided Adoption Happy Path" "pristine repository -> source-neutral workload.components -> canonical HTTPS route -> READY"
else
  pass "Guided Adoption Happy Path" "pristine repository -> source-neutral components + full capability selection -> canonical HTTPS routes -> READY"
fi

section "Actual New/Edit zero-needs application journey"
python3 "$DEMO_ROOT/tests/guided/new_edit.py"
pass "New/Edit Zero Needs" "actual New run + No/Cancel unchanged + native CLI/JSON/MCP Footprint parity"
