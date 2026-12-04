#!/usr/bin/env bash
set -euo pipefail
source "$DEMO_ROOT/tests/lib.sh"

section "Full BaseHarbor installation destroy"

test -s "$DEMO_ROOT/baseharbor.yaml"

"$BAHA" app list --all-targets | tee "$ARTIFACT_DIR/full-destroy-before.txt"
grep -q 'demo' "$ARTIFACT_DIR/full-destroy-before.txt"

run_consented "$BAHA" destroy --all --yes | tee "$ARTIFACT_DIR/full-destroy.txt"

jq -e '.destroyed == true and any(.results[]; .status == "REMOVED")' "$ARTIFACT_DIR/full-destroy.txt" >/dev/null

# Core's pinned `app list --all-targets` resolves the effective Target before listing, so after
# installation destroy removes that Target it reports the missing selection instead of reaching
# the registry. Check the exact Target registry path directly and preserve the CLI's observed
# missing-Target diagnostic as a separate post-destroy boundary.
state_root="${BASEHARBOR_STATE_DIR:-$XDG_DATA_HOME/baseharbor}"
deployment_registry="$state_root/targets/$BASEHARBOR_TARGET/deployments"
if [ -e "$deployment_registry" ]; then
  echo "Target deployment registry remains after full destroy: $deployment_registry" >&2
  find "$deployment_registry" -maxdepth 3 -print >&2 || true
  exit 1
fi
if "$BAHA" --no-color app list --all-targets >"$ARTIFACT_DIR/full-destroy-after.txt" 2>&1; then
  echo "app list --all-targets unexpectedly resolved after the destroyed Target was removed" >&2
  cat "$ARTIFACT_DIR/full-destroy-after.txt" >&2
  exit 1
fi
if ! grep -Fxq "Error: target \"$BASEHARBOR_TARGET\" is not configured" "$ARTIFACT_DIR/full-destroy-after.txt"; then
  echo "app list --all-targets did not report the pinned Core missing-Target result" >&2
  cat "$ARTIFACT_DIR/full-destroy-after.txt" >&2
  exit 1
fi

if [ -e "$XDG_CONFIG_HOME/baseharbor" ]; then
  echo "BaseHarbor config state remains after full destroy: $XDG_CONFIG_HOME/baseharbor" >&2
  find "$XDG_CONFIG_HOME/baseharbor" -maxdepth 3 -print >&2 || true
  exit 1
fi
if [ -e "$XDG_DATA_HOME/baseharbor" ]; then
  echo "BaseHarbor data state remains after full destroy: $XDG_DATA_HOME/baseharbor" >&2
  find "$XDG_DATA_HOME/baseharbor" -maxdepth 4 -print >&2 || true
  exit 1
fi
if [ ! -s "$DEMO_ROOT/baseharbor.yaml" ]; then
  echo "Primary source manifest was removed by full destroy: $DEMO_ROOT/baseharbor.yaml" >&2
  exit 1
fi

target_container_prefix="bh-${BASEHARBOR_TARGET}-"
is_target_container_name() {
  case "$1" in
    "${target_container_prefix}"*) return 0 ;;
    *) return 1 ;;
  esac
}

# Regression: persistent shared infrastructure and another Target's project
# namespace are not application leftovers for this full-destroy fixture.
if is_target_container_name "baseharbor-pre-release-registry" \
  || is_target_container_name "bh-unrelated-target-demo-app" \
  || ! is_target_container_name "${target_container_prefix}demo-app"; then
  echo "Full-destroy container scope regression: target prefix is not exact" >&2
  exit 1
fi

remaining_target_containers=()
while IFS= read -r container_name; do
  if is_target_container_name "$container_name"; then
    remaining_target_containers+=("$container_name")
  fi
done < <("$BASEHARBOR_TEST_RUNTIME" ps -a --format '{{.Names}}')

if ((${#remaining_target_containers[@]} > 0)); then
  echo "BaseHarbor-managed/application containers remain after full destroy" >&2
  printf '%s\n' "${remaining_target_containers[@]}" >&2
  exit 1
fi

pass "Full destroy" "all registered deployments and BaseHarbor XDG state removed while source repositories remain"
