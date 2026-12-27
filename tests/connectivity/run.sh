#!/usr/bin/env bash
set -euo pipefail
source "$DEMO_ROOT/tests/lib.sh"

section "Cross-application connectivity"
reference_owner="${BASEHARBOR_DEMO_REFERENCE_MANAGED_OWNER:-0}"
candidate_editor=false
if [ "$reference_owner" = "1" ]; then
  reference_managed_owner
elif [ -n "${CI:-}" ]; then
  source "$DEMO_ROOT/tests/policy/operator-test-certificate.sh"
  trap operator_test_idp_cleanup EXIT
  if [ -n "${BASEHARBOR_SOURCE_REF:-}" ]; then
    candidate_editor=true
    operator_test_idp_setup dev editor
  else
    operator_test_idp_setup dev
  fi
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
      run_consented "$BAHA" app setup destroy --yes >"$ARTIFACT_DIR/companion-cleanup.json" 2>"$ARTIFACT_DIR/companion-cleanup.stderr.txt"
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
  if [ -n "${CI:-}" ] && [ "$reference_owner" != "1" ]; then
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

run_candidate_connection() {
  local action="$1"
  shift
  [ -n "${BASEHARBOR_SOURCE_REF:-}" ] || { echo "Candidate operator command used outside candidate mode." >&2; return 2; }
  python3 - "$BASEHARBOR_DEMO_FIXTURE" "$BASEHARBOR_TARGET" "$BASEHARBOR_TEST_RUNTIME" "$BAHA" "$action" "$@" <<'PY'
import json, os, re, stat, subprocess, sys
from pathlib import Path
from urllib.parse import quote, urlencode

def fail(message):
    print("candidate connectivity fixture: " + message, file=sys.stderr)
    raise SystemExit(2)

fixture, target, runtime, baha, action, *args = sys.argv[1:]
if action not in {"add", "list", "remove"}:
    fail("unsupported authenticated command")
if not re.fullmatch(r"[0-9a-f]{40}", os.environ.get("BASEHARBOR_SOURCE_REF", "")):
    fail("Core candidate source reference is not an exact commit")
if runtime not in {"docker", "podman"} or not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", target):
    fail("selected Target or runtime is invalid")
fixture_input = Path(fixture)
try: fixture_info = fixture_input.lstat()
except OSError: fail("private fixture root is unavailable")
if stat.S_ISLNK(fixture_info.st_mode) or not fixture_input.is_absolute(): fail("private fixture root is not a direct absolute path")
fixture = fixture_input.resolve(strict=True)
data, config_root = fixture / "data", fixture / "config"
config_dir, config = config_root / "baseharbor", config_root / "baseharbor" / "config.yaml"
if Path(os.environ.get("XDG_DATA_HOME", "")) != data or Path(os.environ.get("XDG_CONFIG_HOME", "")) != config_root:
    fail("XDG roots do not match the private acceptance fixture")
if os.environ.get("BASEHARBOR_TARGET") != target or "BASEHARBOR_STATE_DIR" in os.environ or "BASEHARBOR_API_DATABASE_URL" in os.environ:
    fail("ambient Target/state override is present")
for path, mode in ((fixture, 0o700), (data, 0o700), (config_root, 0o700), (config_dir, 0o700), (config, 0o600)):
    try: info = path.lstat()
    except OSError: fail("private fixture configuration is missing")
    if stat.S_ISLNK(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != mode:
        fail("private fixture ownership or mode is invalid")
try:
    target_result = subprocess.run([baha, "target", "show", target, "-o", "json"], check=False, capture_output=True, text=True, env=os.environ.copy())
    target_document = json.loads(target_result.stdout) if target_result.returncode == 0 else {}
except (OSError, ValueError):
    fail("Core could not resolve the owner-generated Target configuration")
resolved = target_document.get("target", {})
expected_root = data / "baseharbor" / "targets" / target
if resolved.get("name") != target or resolved.get("runtime_provider") != runtime or resolved.get("access_provider") != "local" or resolved.get("access_reference") != "local-" + runtime or target_document.get("state_root") != str(expected_root):
    fail("Core-resolved Target binding does not match the private local fixture")
runtime_root = data / "baseharbor" / "targets" / target / "runtime"
for path in (data / "baseharbor", data / "baseharbor" / "targets", data / "baseharbor" / "targets" / target, runtime_root):
    try: info = path.lstat()
    except OSError: fail("Core runtime path is missing")
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        fail("Core runtime path is not private and locally owned")
try:
    state_path = runtime_root / "installation.json"
    info = state_path.lstat()
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600: fail("Core installation manifest is not protected")
    state = json.loads(state_path.read_text(encoding="utf-8"))
except (OSError, ValueError): fail("Core installation manifest is invalid")
spec = state.get("spec", {})
if state.get("version") != "baseharbor.core-installation/v1" or state.get("owner") != "baseharbor" or state.get("placement") != "shared" or state.get("ready") is not True or state.get("phase") != "ready" or spec.get("target") != target or spec.get("runtime") != runtime:
    fail("Core installation is not READY for this exact Target and runtime")
env_path = runtime_root / "runtime.env"
info = env_path.lstat()
if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600: fail("Core runtime environment is not protected")
values = {}
for line in env_path.read_text(encoding="utf-8").splitlines():
    line = line.strip()
    if not line or line.startswith("#"): continue
    key, separator, value = line.partition("=")
    key, value = key.strip(), value.strip()
    if not separator or not re.fullmatch(r"[A-Z][A-Z0-9_]*", key) or key in values or any(ord(ch) < 32 for ch in value): fail("Core runtime environment has an unexpected format")
    values[key] = value
keys = ("BASEHARBOR_POSTGRES_DB", "BASEHARBOR_POSTGRES_USER", "BASEHARBOR_POSTGRES_PASSWORD", "BASEHARBOR_POSTGRES_PORT")
if any(not values.get(key) for key in keys) or not values["BASEHARBOR_POSTGRES_PORT"].isdigit() or not 1 <= int(values["BASEHARBOR_POSTGRES_PORT"]) <= 65535: fail("Core PostgreSQL binding is incomplete")
ca = runtime_root / "providers" / "postgresql" / "service-access" / "pki" / "ca.pem"
for path in (runtime_root / "providers", runtime_root / "providers" / "postgresql", runtime_root / "providers" / "postgresql" / "service-access", runtime_root / "providers" / "postgresql" / "service-access" / "pki"):
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700: fail("Core PostgreSQL trust path is not private and locally owned")
info = ca.lstat()
if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o644 or not os.access(ca, os.R_OK): fail("Core PostgreSQL CA is unavailable")
try:
    ca_check = subprocess.run(["openssl", "x509", "-in", str(ca), "-noout", "-checkend", "0"], check=False, capture_output=True)
except OSError: fail("Core PostgreSQL CA cannot be validated")
if ca_check.returncode != 0: fail("Core PostgreSQL CA is malformed or expired")
uri = "postgres://{}:{}@127.0.0.1:{}/{}?{}".format(quote(values[keys[1]], safe=""), quote(values[keys[2]], safe=""), values[keys[3]], quote(values[keys[0]], safe=""), urlencode({"sslmode":"verify-full", "sslrootcert":str(ca)}))
env = os.environ.copy()
env.pop("DEMO_ATOMIC_GATE", None)
env.pop("BASEHARBOR_DEMO_OPERATOR_GATE", None)
env["BASEHARBOR_API_DATABASE_URL"] = uri
os.execvpe(baha, [baha, "app", "connection", action, *args], env)
PY
}

# Keep each command's transcript, and report its real status before stopping.
# Commands are dependent, so later setup must not continue after a failed step.
(
  cd "$companion"
  run_connectivity_step inspect "$ARTIFACT_DIR/companion-inspect.txt" "$BAHA" app setup inspect .
  run_connectivity_step init "$ARTIFACT_DIR/companion-init.json" "$BAHA" app setup init --quick --json
  run_connectivity_step up "$ARTIFACT_DIR/companion-up.txt" run_consented "$BAHA" app up --yes
  if [ "$reference_owner" = "1" ]; then
    # Companion provisioning can outlive the session checked before app up.
    run_connectivity_step operator-refresh "$ARTIFACT_DIR/companion-operator-refresh.txt" reference_managed_owner --refresh
  fi
  run_connectivity_step doctor "$ARTIFACT_DIR/companion-doctor.txt" "$BAHA" app doctor
)
grep -q '^READY' "$ARTIFACT_DIR/companion-doctor.txt"
companion_app_name="$(awk '/^[[:space:]]*name:[[:space:]]*/ {sub(/^[[:space:]]*name:[[:space:]]*/, ""); gsub(/["'\'' ]/, ""); print; exit}' "$companion/baseharbor.yaml")"
[ -n "$companion_app_name" ]
printf '%s\n' "$companion_app_name" > "$ARTIFACT_DIR/companion-app-name.txt"
pass "Companion Adoption" "second ordinary Compose app adopted through baha app up"

if [ "$reference_owner" = "1" ]; then
  reference_managed_owner
elif [ -n "${CI:-}" ]; then
  if [ "$candidate_editor" = true ]; then
    (cd "$DEMO_ROOT" && operator_test_idp_login dev --candidate-editor-fixture)
  else
    (cd "$DEMO_ROOT" && operator_test_idp_login dev)
  fi
fi

(
  cd "$companion"
  "$BAHA" app setup inspect . -o json > "$ARTIFACT_DIR/companion-inspect-after-up.json"
  if [ "$candidate_editor" = true ]; then
    env -u DEMO_ATOMIC_GATE -u BASEHARBOR_DEMO_OPERATOR_GATE "$BAHA" app status -o json > "$ARTIFACT_DIR/companion-status.json"
  else
    "$BAHA" app status -o json > "$ARTIFACT_DIR/companion-status.json"
  fi
)
"$CONTAINER_CLI" ps -a --format '{{.ID}}	{{.Names}}	{{.Label "com.docker.compose.project"}}	{{.Label "com.docker.compose.service"}}' > "$ARTIFACT_DIR/connectivity-runtime-containers.tsv" 2>&1 || true

(
  cd "$DEMO_ROOT"
  if [ "$candidate_editor" = true ]; then
    connect_command=(run_candidate_connection add demo/demo-app "$companion_app_name/companion-app")
  else
    connect_command=("$BAHA" app connection add demo/demo-app "$companion_app_name/companion-app")
  fi
  if ! "${connect_command[@]}" > "$ARTIFACT_DIR/connect.txt" 2> "$ARTIFACT_DIR/connect.stderr.txt"; then
    cat "$ARTIFACT_DIR/connect.stderr.txt" >&2 || true
    cat "$ARTIFACT_DIR/connectivity-runtime-containers.tsv" >&2 || true
    exit 1
  fi
  if [ "$candidate_editor" = true ]; then
    run_candidate_connection list > "$ARTIFACT_DIR/connections.txt"
  else
    "$BAHA" app connection list > "$ARTIFACT_DIR/connections.txt"
  fi
)
grep -q 'demo' "$ARTIFACT_DIR/connections.txt"
grep -q "$companion_app_name" "$ARTIFACT_DIR/connections.txt"
pass "Cross-App Connectivity" "directed connection created"

(
  cd "$DEMO_ROOT"
  if [ "$candidate_editor" = true ]; then
    run_candidate_connection remove demo/demo-app "$companion_app_name/companion-app" > "$ARTIFACT_DIR/disconnect.txt"
    run_candidate_connection list > "$ARTIFACT_DIR/connections-after-disconnect.txt"
  else
    "$BAHA" app connection remove demo/demo-app "$companion_app_name/companion-app" > "$ARTIFACT_DIR/disconnect.txt"
    "$BAHA" app connection list > "$ARTIFACT_DIR/connections-after-disconnect.txt"
  fi
)
assert_no_grep_match -q "demo.*$companion_app_name" "$ARTIFACT_DIR/connections-after-disconnect.txt"
pass "Cross-App Isolation" "disconnect removed directed access"

(
  cd "$companion"
  run_consented "$BAHA" app setup destroy --yes >"$ARTIFACT_DIR/companion-destroy.json" 2>"$ARTIFACT_DIR/companion-destroy.stderr.txt"
)
trap - EXIT
rm -rf "$companion_parent"
if [ -n "${CI:-}" ] && [ "$reference_owner" != "1" ]; then
  operator_test_idp_cleanup
fi
