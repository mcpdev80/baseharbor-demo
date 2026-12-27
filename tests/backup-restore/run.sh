#!/usr/bin/env bash
set -Eeuo pipefail

backup_unexpected_err() {
  local source_line="$1"
  local exit_code="$2"
  local failed_command="$3"
  if [[ "$failed_command" == "("* ]]; then
    return "$exit_code"
  fi
  printf 'backup-restore gate unexpected ERR: line=%s exit=%s\n' \
    "$source_line" "$exit_code" >&2
  return "$exit_code"
}

trap 'backup_unexpected_err "$LINENO" "$?" "$BASH_COMMAND"' ERR

source "$DEMO_ROOT/tests/lib.sh"

section "Backup and restore"

printf '%s' 'acceptance-backup-password' > "$ARTIFACT_DIR/backup.pass"
chmod 600 "$ARTIFACT_DIR/backup.pass"

# Build one deterministic recovery contract that exercises SQL, secrets, S3,
# application-owned workload storage and application log history.
# In the full reference journey earlier gates share this Target and may have
# left target-wide providers from their selected SQL topology. Recreate the
# owned installation before this gate so its one-provider recovery assertion
# observes a fresh Target. Atomic gates already receive that isolated setup
# from atomic-bootstrap.sh and retain their existing path.
if [ "${DEMO_ATOMIC_GATE:-0}" != "1" ]; then
  ( cd "$DEMO_ROOT" && run_consented "$BAHA" platform destroy --yes )
  test ! -e "$XDG_CONFIG_HOME/baseharbor"
  test ! -e "$XDG_DATA_HOME/baseharbor"
  rm -rf "$XDG_DATA_HOME/baseharbor-recovery"
  clean_generated_state
  "$BAHA" target new "$BASEHARBOR_TARGET" \
    --runtime-provider "$BASEHARBOR_TEST_RUNTIME" \
    --access "local-$BASEHARBOR_TEST_RUNTIME" \
    --reference local \
    --scope default \
    --default >/dev/null
  bash "$DEMO_ROOT/tests/core-bootstrap.sh"
  reference_managed_owner --fresh
fi

# Retire a previous app manifest only when its canonical owner exists.
if [ -s "$DEMO_ROOT/baseharbor.yaml" ]; then
  ( cd "$DEMO_ROOT" && run_consented "$BAHA" app setup destroy --yes )
fi
# Preserve the system-owned source identity and retained deployment owner.
# Editing selected capabilities must not manufacture another application ID.
rm -f "$DEMO_ROOT/baseharbor.yaml" "$DEMO_ROOT/baseharbor.repository.yaml"

(
  cd "$DEMO_ROOT"
  "$BAHA" app setup init demo \
    --environment dev \
    --sql \
    --cache \
    --s3-bucket uploads \
    --require-secret APP_SECRET \
    --workload-source compose:compose.yaml \
    --workload-component demo-app

  # The demo workload uses the Runtime Resource API to create S3 resources.
  # Explicit recovery init must preserve that authorization just like guided
  # repository adoption; without it the workload also loses its runtime mTLS
  # identity and application TLS certificate projection.
  python3 - <<'PY'
from pathlib import Path
p = Path("baseharbor.yaml")
s = p.read_text()
needle = "    - name: APP_SECRET\n"
replacement = "    - name: APP_SECRET\n      generate:\n        type: random\n        length: 32\n"
if needle not in s:
    raise SystemExit("APP_SECRET requirement not found in generated manifest")
s = s.replace(needle, replacement, 1)
p.write_text(s)
PY

  cat >> baseharbor.yaml <<'EOF'
runtime:
  permissions:
    - capability: object-storage.s3/v1
      services:
        - demo-app
      operations:
        - runtime.create
exposure:
  http:
    - name: demo-app
      service: demo-app
      port: 8080
      protocol: https
      visibility: public
logs:
  collect:
    - application
EOF

  "$BAHA" app setup init --tls local --yes

  # Shared Core services can predate this recovery fixture. Record the exact
  # running target-owned Keycloak set before apply, then reject additions.
  python3 "$DEMO_ROOT/tests/native-default-topology.py" \
    --snapshot-keycloak-baseline \
    --output "$ARTIFACT_DIR/recovery-keycloak-baseline.json"
  run_consented "$BAHA" --verbose app up --yes 2>&1 \
    | python3 "$DEMO_ROOT/tests/backup-restore/copy_stream.py" "$ARTIFACT_DIR/recovery-apply.txt"
)

api_host="demo.baha.localhost"
python3 "$DEMO_ROOT/tests/native-default-topology.py" --profile recovery \
  --compare-keycloak-baseline "$ARTIFACT_DIR/recovery-keycloak-baseline.json" \
  --wait-required-providers-seconds 30 \
  --output "$ARTIFACT_DIR/native-topology-before.json"
( cd "$DEMO_ROOT" && run_consented "$BAHA" app up --yes )
reference_managed_owner
python3 "$DEMO_ROOT/tests/native-default-topology.py" --profile recovery \
  --compare-keycloak-baseline "$ARTIFACT_DIR/recovery-keycloak-baseline.json" \
  --wait-required-providers-seconds 30 \
  --output "$ARTIFACT_DIR/native-topology-repeated-up.json"
gateway_port="$(dev_gateway_port)"
base="$(dev_gateway_url "$api_host")"
gateway_ca="$XDG_DATA_HOME/baseharbor/targets/$BASEHARBOR_TARGET/developer-access/dev/gateway/runtime/ca.pem"
test -s "$gateway_ca"
curl_dev=(curl -fsS --cacert "$gateway_ca" --resolve "$api_host:$gateway_port:127.0.0.1")

"${curl_dev[@]}" -X POST "$base"/api/sql > "$ARTIFACT_DIR/recovery-sql-seed.json"

"${curl_dev[@]}" -X POST "$base"/api/object > "$ARTIFACT_DIR/recovery-s3-seed.json"
jq -r '.object' "$ARTIFACT_DIR/recovery-s3-seed.json" > "$ARTIFACT_DIR/recovery-s3-object.txt"

"${curl_dev[@]}" -X POST --data-binary 'durable-workload-state-v0417' "$base/api/file" \
  > "$ARTIFACT_DIR/recovery-volume-seed.json"

"${curl_dev[@]}" -X POST "$base"/api/secret \
  | jq -e '.present==true and .value_exposed==false' >/dev/null

curl -sS --cacert "$gateway_ca" --resolve "$api_host:$gateway_port:127.0.0.1" -o /dev/null "$base/recovery-marker-v0417" || true
python3 "$DEMO_ROOT/tests/recovery-continuity.py" capture --private-state "$BASEHARBOR_DEMO_FIXTURE/recovery-continuity.json"

(
  cd "$DEMO_ROOT"
  "$BAHA" app data backup \
    --include-state observability.logs \
    --password-file "$ARTIFACT_DIR/backup.pass" \
    --output "$ARTIFACT_DIR/demo.bhbackup"

  test -s "$ARTIFACT_DIR/demo.bhbackup"

  # Prove recovery uses the archive rather than merely reading retained state.
  # Restore's separate data consent explicitly authorizes losing these newer
  # writes in the isolated application's selected recovery scope.
  post_backup_ready=false
  for attempt in $(seq 1 30); do
    if "${curl_dev[@]}" "$base/healthz" 2>/dev/null | jq -e '.status=="ok"' >/dev/null; then
      post_backup_ready=true
      break
    fi
    sleep 1
  done
  "$post_backup_ready" || { echo 'application did not resume after backup' >&2; exit 1; }
  "${curl_dev[@]}" -X POST "$base/api/sql" \
    | jq -e --argjson expected "$(jq '.records + 1' "$ARTIFACT_DIR/recovery-sql-seed.json")" '.records==$expected' >/dev/null
  "${curl_dev[@]}" -X POST --data-binary 'newer-workload-state-after-backup' "$base/api/file" \
    | jq -e '.stored==true' >/dev/null

  if [ "${BASEHARBOR_DEMO_RECOVERY_MODE:-retained}" = fresh-owner ]; then
    # Separate explicit owned-data consent is supplied only for the actual
    # full-reset plan. Simulate loss of the one canonical fixture owner after
    # native reset; never recursively remove a source or foreign directory.
    run_consented "$BAHA" app setup destroy --yes
    python3 - <<'PY'
import json, os, pathlib, re
root = pathlib.Path(os.environ['DEMO_ROOT']).resolve(strict=True)
private = pathlib.Path(os.environ['BASEHARBOR_DEMO_FIXTURE']) / 'recovery-continuity.json'
identity = json.loads(private.read_text())['identity']
deployment = pathlib.Path(os.environ['XDG_DATA_HOME']) / 'baseharbor' / 'targets' / os.environ['BASEHARBOR_TARGET'] / 'deployments' / identity['deployment_id']
assert not deployment.exists() and not deployment.is_symlink(), 'full reset retained deployment owner'
owner = root / '.baseharbor' / 'apps' / 'demo'
assert owner.resolve(strict=True) == owner and not owner.is_symlink()
assert sorted(p.name for p in owner.iterdir()) == ['baseharbor.yaml'], 'unexpected canonical fixture owner entries'
manifest = owner / 'baseharbor.yaml'
assert manifest.is_file() and not manifest.is_symlink() and not manifest.stat().st_mode & 0o077
assert re.search(r'^\s+id:\s*' + re.escape(identity['application_id']) + r'\s*$', manifest.read_text(), re.M)
manifest.unlink()
owner.rmdir()
print('Fresh-owner fixture: native full reset completed; only exact original canonical fixture owner removed')
PY
  fi

  if [ "${BASEHARBOR_DEMO_REFERENCE_MANAGED_OWNER:-0}" = "1" ]; then
    reference_managed_owner
  elif [ -n "${CI:-}" ]; then
    # Restore verifies Doctor before it reports a healthy recovered application.
    source "$DEMO_ROOT/tests/policy/operator-test-certificate.sh"
    trap operator_test_idp_cleanup EXIT
    operator_test_idp_setup dev
  fi
  # In retained-owner mode, keep the registered deployment identity in place.
  # Restore performs its own scoped reset under the separate restore consent.
  run_consented "$BAHA" app data restore "$ARTIFACT_DIR/demo.bhbackup" \
    --password-file "$ARTIFACT_DIR/backup.pass" \
    > "$ARTIFACT_DIR/restore.txt"
  # Verify the recovered app with a fresh session after the long restore.
  reference_managed_owner --refresh

  python3 "$DEMO_ROOT/tests/native-default-topology.py" --profile recovery \
    --compare-keycloak-baseline "$ARTIFACT_DIR/recovery-keycloak-baseline.json" \
    --output "$ARTIFACT_DIR/native-topology-immediate-restore.json"
  "$BAHA" app doctor > "$ARTIFACT_DIR/restore-doctor.txt"
  "$BAHA" app evidence -o json > "$ARTIFACT_DIR/recovery-evidence-after-restore.json"

  loki_dir="$XDG_DATA_HOME/baseharbor/targets/$BASEHARBOR_TARGET/providers/loki/shared"
  loki_port="$(awk -F= '$1=="BASEHARBOR_LOKI_PORT" { print $2 }' "$loki_dir/runtime.env")"
  test -n "$loki_port"
  loki_tls="$loki_dir/service-access/runtime"
  curl -fsS \
    --cacert "$loki_tls/ca.pem" \
    --cert "$loki_tls/client-cert.pem" \
    --key "$loki_tls/client-key.pem" \
    --resolve "localhost:$loki_port:127.0.0.1" \
    --header 'Host: localhost' \
    --get "https://localhost:$loki_port/loki/api/v1/query_range" \
    --data-urlencode 'query={baseharbor_application="demo",baseharbor_environment="dev"} |= "recovery-marker-v0417"' \
    --data-urlencode 'limit=10' \
    > "$ARTIFACT_DIR/recovery-logs-after-restore.json"
)

grep -q '^READY' "$ARTIFACT_DIR/restore-doctor.txt"
python3 "$DEMO_ROOT/tests/native-default-topology.py" --profile recovery \
  --compare-keycloak-baseline "$ARTIFACT_DIR/recovery-keycloak-baseline.json" \
  --output "$ARTIFACT_DIR/native-topology-after-restore.json"

post_restore_ready=false
for attempt in 1 2 3 4 5 6; do
  code="$(curl -sS --cacert "$gateway_ca" --resolve "$api_host:$gateway_port:127.0.0.1" -o "$ARTIFACT_DIR/post-restore-health-body.json" -w '%{http_code}' "$base/healthz" || true)"
  printf '%s\t%s\n' "$attempt" "$code" >> "$ARTIFACT_DIR/post-restore-health-attempts.tsv"
  if [ "$code" = "200" ] && jq -e '.status=="ok"' "$ARTIFACT_DIR/post-restore-health-body.json" >/dev/null 2>&1; then
    post_restore_ready=true
    break
  fi
  if [ "$attempt" = "1" ]; then
    cp "$XDG_DATA_HOME/baseharbor/targets/$BASEHARBOR_TARGET/developer-access/dev/gateway/routes.json" "$ARTIFACT_DIR/post-restore-routes.json" 2>/dev/null || true
    "$CONTAINER_CLI" ps -a --format '{{.ID}} {{.Names}} {{.Status}}' > "$ARTIFACT_DIR/post-restore-runtime-ps.txt" 2>&1 || true
    (cd "$DEMO_ROOT" && "$BAHA" app status --verbose) > "$ARTIFACT_DIR/post-restore-status.txt" 2>&1 || true
    (cd "$DEMO_ROOT" && "$BAHA" app doctor) > "$ARTIFACT_DIR/post-restore-doctor-debug.txt" 2>&1 || true
  fi
  sleep 2
done
if [ "$post_restore_ready" != true ]; then
  echo "post-restore canonical workload route did not become ready" >&2
  cat "$ARTIFACT_DIR/post-restore-health-attempts.tsv" >&2 || true
  cat "$ARTIFACT_DIR/post-restore-health-body.json" >&2 || true
  exit 1
fi

"${curl_dev[@]}" -X POST "$base"/api/sql \
  | jq -e --argjson expected "$(jq '.records + 1' "$ARTIFACT_DIR/recovery-sql-seed.json")" '.records==$expected and .records>=2' >/dev/null

object_name="$(cat "$ARTIFACT_DIR/recovery-s3-object.txt")"
"${curl_dev[@]}" "$base/api/object?name=$object_name" \
  | jq -e '.content=="BaseHarbor portable object storage demo\n"' >/dev/null

"${curl_dev[@]}" "$base/api/file" \
  | jq -e '.content=="durable-workload-state-v0417"' >/dev/null

"${curl_dev[@]}" -X POST "$base"/api/secret \
  | jq -e '.present==true and .value_exposed==false' >/dev/null

jq -e '
  .status=="success" and
  any(.data.result[].values[][]; contains("recovery-marker-v0417"))
' "$ARTIFACT_DIR/recovery-logs-after-restore.json" >/dev/null

jq -e '
  any(.recovery.contributors[]; .state_class=="database.sql" and .verified==true) and
  any(.recovery.contributors[]; .state_class=="secrets" and .verified==true) and
  any(.recovery.contributors[]; .state_class=="object-storage.s3" and .verified==true) and
  any(.recovery.contributors[]; .state_class=="workload.storage" and .verified==true) and
  any(.recovery.contributors[]; .state_class=="observability.logs" and .verified==true) and
  any(.audit_events[]; .operation=="restore" and .outcome=="success") and
  any(.observed_state[]; .id=="status:postgres/isolation" and .status=="ready") and
  any(.verified_result[]; .id=="doctor:postgres shared isolation" and .status=="verified")
' "$ARTIFACT_DIR/recovery-evidence-after-restore.json" >/dev/null

assert_no_grep_match -Fq 'baseharbor_admin' "$ARTIFACT_DIR/recovery-evidence-after-restore.json"
assert_no_secret_leak "$ARTIFACT_DIR/recovery-evidence-after-restore.json"

continuity_options=()
if [ "${BASEHARBOR_DEMO_RECOVERY_MODE:-retained}" = fresh-owner ]; then
  continuity_options+=(--fresh-owner)
fi
python3 "$DEMO_ROOT/tests/recovery-continuity.py" verify --private-state "$BASEHARBOR_DEMO_FIXTURE/recovery-continuity.json" "${continuity_options[@]}"

# This public receipt contains only source bindings and completed assertions.
# Private original-secret digests remain outside the artifact directory.
python3 - <<'PY'
import json, os, pathlib, re, subprocess
root = pathlib.Path(os.environ['DEMO_ROOT'])
core = (root / 'baseharbor-core.ref').read_text().strip()
demo = subprocess.check_output(['git', '-C', str(root), 'rev-parse', 'HEAD'], text=True).strip()
assert all(re.fullmatch(r'[0-9a-f]{40}', value) for value in (core, demo))
runtime = os.environ['CONTAINER_CLI']
assert runtime in {'docker', 'podman'}
receipt = {'schema': 'baseharbor.demo-recovery-result/v1', 'core': core, 'demo': demo,
           'runtime': runtime, 'result': 'success', 'run_id': os.environ.get('GITHUB_RUN_ID'),
           'recovery_mode': os.environ.get('BASEHARBOR_DEMO_RECOVERY_MODE', 'retained'),
           'run_attempt': os.environ.get('GITHUB_RUN_ATTEMPT'),
           'verified': {key: True for key in ['encrypted_backup', 'restore_doctor_ready',
             'sql_original_rows_at_least_two', 'sql_row_count_matches_archive', 's3_original_content', 'workload_original_file', 'newer_sql_and_file_writes_replaced_from_archive',
             'original_application_identity', 'deployment_identity_matches_recovery_mode', 'unchanged_authored_source', 'original_managed_secret_delivery',
             'log_history', 'recovery_contributors', 'shared_sql_isolation', 'native_topology']},
           'cleanup': 'not_yet_run', 'pre_release_ready': False}
(pathlib.Path(os.environ['ARTIFACT_DIR']) / 'recovery-qualified.json').write_text(json.dumps(receipt, indent=2) + '\n')
PY

pass "Backup / Restore" "SQL + secrets + S3 + workload storage + log history restored with verified evidence"
