#!/usr/bin/env bash
set -euo pipefail
source "$DEMO_ROOT/tests/lib.sh"

source_runtime="${CONTAINER_CLI:-docker}"

section "Read-only inspection and deterministic init"

workdir="$(mktemp -d)"
trap 'rm -rf "$workdir"' EXIT

cp "$DEMO_ROOT/compose.yaml" "$workdir/compose.yaml"
cp -a "$DEMO_ROOT/demo-app" "$workdir/demo-app"

before="$(sha256sum "$workdir/compose.yaml" | awk '{print $1}')"
inspect_baha="${BAHA_INSPECT:-$BAHA}"
export XDG_CONFIG_HOME="$workdir/config" XDG_DATA_HOME="$workdir/data" XDG_CACHE_HOME="$workdir/cache"
export BASEHARBOR_STATE_DIR="$workdir/state"
export BASEHARBOR_TARGET=init-source-fixture

(
  cd "$workdir"
  "$inspect_baha" app setup inspect . | python3 "$DEMO_ROOT/tests/backup-restore/copy_stream.py" "$ARTIFACT_DIR/inspect.txt"
  "$inspect_baha" app setup inspect . -o json > "$ARTIFACT_DIR/inspect.json"
  jq -e . "$ARTIFACT_DIR/inspect.json" >/dev/null
  test ! -e baseharbor.yaml
  test ! -e .baseharbor

  # Static source authoring uses an authorized disposable Target. The product
  # executable has already proved read-only inspection without that Target.
  "$BAHA" target new "$BASEHARBOR_TARGET" --runtime-provider "$source_runtime" --access "local-$source_runtime" --reference local --scope default --default >/dev/null
  (
    mkdir "$workdir/source-only"
    cp "$DEMO_ROOT/compose.yaml" "$workdir/source-only/compose.yaml"
    cp -a "$DEMO_ROOT/demo-app" "$workdir/source-only/demo-app"
    cd "$workdir/source-only"
    "$BAHA" app setup init --quick --json > "$ARTIFACT_DIR/init-no-core.json"
    app_id="$(jq -er '.application_id | select(test("^[0-9a-f-]{36}$"))' "$ARTIFACT_DIR/init-no-core.json")"
    test -d .baseharbor
    assert_no_grep_match -q '^  id:' baseharbor.yaml
    original="$(sha256sum baseharbor.yaml | awk '{print $1}')"
    "$BAHA" app setup init --quick --json > "$ARTIFACT_DIR/init-no-core-repeat.json"
    jq -e --arg app_id "$app_id" '.application_id == $app_id' "$ARTIFACT_DIR/init-no-core-repeat.json" >/dev/null
    test "$original" = "$(sha256sum baseharbor.yaml | awk '{print $1}')"
  )

  python3 "$DEMO_ROOT/tests/static-adopt-fixture.py" "$BAHA" "$workdir" demo demo-app "$ARTIFACT_DIR/source-adopt.json"
  manifest_before="$(sha256sum baseharbor.yaml | awk '{print $1}')"
  "$BAHA" app setup init --quick | python3 "$DEMO_ROOT/tests/backup-restore/copy_stream.py" "$ARTIFACT_DIR/init-quick.txt"
  test "$manifest_before" = "$(sha256sum baseharbor.yaml | awk '{print $1}')"
)
runtime_state="$(find "$BASEHARBOR_STATE_DIR" -type f -name runtime.env -print -quit)"
test -z "$runtime_state"

after="$(sha256sum "$workdir/compose.yaml" | awk '{print $1}')"
test "$before" = "$after"
test -s "$workdir/baseharbor.yaml"

grep -q '^workload:' "$workdir/baseharbor.yaml"
grep -q '^  components:' "$workdir/baseharbor.yaml"
grep -q '^    - demo-app$' "$workdir/baseharbor.yaml"
assert_no_grep_match -q '^  compose:' "$workdir/baseharbor.yaml"
assert_no_grep_match -q '^  services:' "$workdir/baseharbor.yaml"
test ! -e "$workdir/baseharbor.repository.yaml"

jq -e '.workload_source_resolution.schema_version == "baseharbor.workload-source-resolution/v1"' "$ARTIFACT_DIR/inspect.json" >/dev/null
jq -e '.workload_source_resolution.state == "selected"' "$ARTIFACT_DIR/inspect.json" >/dev/null
jq -e '.workload_source_resolution.reason == "single_candidate"' "$ARTIFACT_DIR/inspect.json" >/dev/null
jq -e '.workload_source_resolution.selected.kind == "compose"' "$ARTIFACT_DIR/inspect.json" >/dev/null
jq -e '.workload_source_resolution.selected.path == "compose.yaml"' "$ARTIFACT_DIR/inspect.json" >/dev/null
jq -e '.workload_evidence.components[] | select(.id == "demo-app")' "$ARTIFACT_DIR/inspect.json" >/dev/null

# Suggested-only OTLP/log collection and heuristic secret names are intentionally
# not promoted into the portable contract by --quick.
assert_no_grep_match -q '^telemetry:' "$workdir/baseharbor.yaml"
assert_no_grep_match -q '^logs:' "$workdir/baseharbor.yaml"
assert_no_grep_match -q '^secrets:' "$workdir/baseharbor.yaml"

pass "Repository Inspection" "read-only human + standardized source-resolution JSON"
pass "Source-only initialization" "authorized source fixture preserves identity and authored source without installing Core"
pass "Application Init Quick" "explicit MCP source authoring and idempotent CLI quick init preserve source-neutral workload.components and existing intent"
