#!/usr/bin/env bash
set -euo pipefail
source "$DEMO_ROOT/tests/lib.sh"

section "Full BaseHarbor installation destroy"

if [ "${BASEHARBOR_DEMO_REFERENCE_MANAGED_OWNER:-0}" = "1" ]; then
  reference_managed_owner
elif [ -n "${CI:-}" ]; then
  source "$DEMO_ROOT/tests/policy/operator-test-certificate.sh"
  trap operator_test_idp_cleanup EXIT
  operator_test_idp_setup dev
fi

test -s "$DEMO_ROOT/baseharbor.yaml"

"$BAHA" app list --all-targets | python3 "$DEMO_ROOT/tests/backup-restore/copy_stream.py" "$ARTIFACT_DIR/full-destroy-before.txt"
grep -q 'demo' "$ARTIFACT_DIR/full-destroy-before.txt"

fixture_recovery="$XDG_DATA_HOME/baseharbor-recovery/$BASEHARBOR_TARGET/openbao-recovery.json"
fixture_had_recovery=false
fixture_recovery_sha=""
if [ -e "$fixture_recovery" ] || [ -L "$fixture_recovery" ]; then
  fixture_had_recovery=true
  if [ -f "$fixture_recovery" ] && [ ! -L "$fixture_recovery" ]; then
    fixture_recovery_sha="$(sha256sum -- "$fixture_recovery" | awk '{print $1}')"
  fi
fi

run_consented "$BAHA" platform destroy --yes | python3 "$DEMO_ROOT/tests/backup-restore/copy_stream.py" "$ARTIFACT_DIR/full-destroy.txt"

jq -e --arg target "$BASEHARBOR_TARGET" --arg fixture_recovery "$fixture_recovery" \
  --arg recovery_contract "${BASEHARBOR_SOURCE_REF:+preserve}" \
  --argjson fixture_had_recovery "$fixture_had_recovery" '
  . as $receipt |
  ($receipt.results | map(select(.resource == "external recovery file"))) as $recovery_rows |
  .destroyed == true and .all == true and .preview == false and
  any(.results[]; .status == "REMOVED") and
  (if $fixture_had_recovery == false then
     ($recovery_rows | length) == 0
   elif $recovery_contract == "preserve" then
     ($recovery_rows | length) == 1 and
     $recovery_rows[0].status == "PRESERVED" and
     ([$receipt.provider_change_plan.recovery_files_selected_for_deletion[]? |
       select(.resource == "external recovery file" and .target == $target)] | length) == 0 and
     ([$receipt.results[] | select(.resource == "recovery-file" and .detail == $fixture_recovery)] | length) == 0
   else
     ($recovery_rows | length) == 1 and $recovery_rows[0].status == "DELETE" and
     any(.results[]; .status == "DELETE")
   end) and
  all(.results[];
    . as $row |
    .status == "REMOVED" or
    (.status == "PRESERVED" and .resource == "host-CA-untracked" and
      .target == null and
      (.detail | test("\\A(/usr/local/share/ca-certificates/baseharbor-[0-9a-f]{16}\\.crt|/etc/pki/ca-trust/source/anchors/baseharbor-[0-9a-f]{16}\\.pem) \\(ownership not verified\\)\\z"))) or
    (.status == "PRESERVED" and .resource == "external recovery file" and
      .target == $target and
      .detail == ($fixture_recovery + "; operator-held recovery material is retained after installation destroy")) or
    (.status == "DELETE" and .resource == "external recovery file" and .target == $target and
      .detail == ($fixture_recovery + "; removed after the acknowledged installation destroy") and
      any($receipt.provider_change_plan.recovery_files_selected_for_deletion[]?; . == $row) and
      any($receipt.results[]; .status == "REMOVED" and .target == $target and
        .resource == "recovery-file" and .detail == $fixture_recovery))
  )
' "$ARTIFACT_DIR/full-destroy.txt" >/dev/null

# An untracked trust anchor is external to the installation. Verify it still
# exists without changing host trust or overlooking any owned runtime residue.
while IFS= read -r host_ca; do
  if [ ! -e "$host_ca" ] && [ ! -L "$host_ca" ]; then
    printf 'Untracked host CA is missing after full destroy: %s\n' "$host_ca" >&2
    exit 1
  fi
done < <(jq -r '.results[] | select(.resource == "host-CA-untracked") |
  .detail | sub(" \\(ownership not verified\\)$"; "")' "$ARTIFACT_DIR/full-destroy.txt")

if [ "$fixture_had_recovery" = true ]; then
  if [ -n "${BASEHARBOR_SOURCE_REF:-}" ]; then
    if [ ! -f "$fixture_recovery" ] || [ -L "$fixture_recovery" ] || [ -z "$fixture_recovery_sha" ] \
      || [ "$(sha256sum -- "$fixture_recovery" | awk '{print $1}')" != "$fixture_recovery_sha" ]; then
      echo "Core candidate destroy changed or removed operator-held recovery material: $fixture_recovery" >&2
      exit 1
    fi
  elif [ -e "$fixture_recovery" ] || [ -L "$fixture_recovery" ]; then
    echo "Pinned Core destroy left its explicitly selected fixture recovery file: $fixture_recovery" >&2
    exit 1
  fi
elif [ -e "$fixture_recovery" ] || [ -L "$fixture_recovery" ]; then
  echo "Full destroy created an unexpected recovery file: $fixture_recovery" >&2
  exit 1
fi

# Check the exact Target registry and the full isolated XDG state directly. After installation
# destroy, `app list` is an authenticated managed-environment operation; its authentication gate
# is independent of whether the deleted Target's registry was removed.
state_root="${BASEHARBOR_STATE_DIR:-$XDG_DATA_HOME/baseharbor}"
deployment_registry="$state_root/targets/$BASEHARBOR_TARGET/deployments"
if [ -e "$deployment_registry" ]; then
  echo "Target deployment registry remains after full destroy: $deployment_registry" >&2
  find "$deployment_registry" -maxdepth 3 -print >&2 || true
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

target_resource_slug="${BASEHARBOR_TARGET,,}"
target_resource_slug="${target_resource_slug//./-}"
target_compose_project="bh-${target_resource_slug}-shared"
target_core_compose_project="bh-${target_resource_slug}-core-shared"
target_demo_compose_project="bh-${target_resource_slug}-demo-dev"
target_dev_gateway_compose_project="bh-${target_resource_slug}-dev-gateway-dev"
is_target_compose_project() {
  case "$1" in
    "$target_compose_project"|"$target_core_compose_project"|"$target_demo_compose_project"|"$target_dev_gateway_compose_project") return 0 ;;
    *) return 1 ;;
  esac
}

# The successful full-destroy fixture emits these exact Compose project labels:
# BaseHarbor shared, Core shared, demo/dev, and dev-gateway/dev. Do not infer
# ownership from a target prefix: another valid Target may share that prefix.
if is_target_compose_project "bh-${target_resource_slug}-shared" \
  && is_target_compose_project "bh-${target_resource_slug}-core-shared" \
  && is_target_compose_project "bh-${target_resource_slug}-demo-dev" \
  && is_target_compose_project "bh-${target_resource_slug}-dev-gateway-dev" \
  && ! is_target_compose_project "foreign-${target_resource_slug}-cache" \
  && ! is_target_compose_project "bh-unrelated-target-demo-app" \
  && ! is_target_compose_project "bh-${target_resource_slug}-west-demo-dev"; then
  :
else
  echo "Full-destroy resource scope regression: exact Target project labels are not recognized" >&2
  exit 1
fi

remaining_target_containers=()
container_names="$("$BASEHARBOR_TEST_RUNTIME" container ls -a --format '{{.Names}}')" || {
  echo "Could not list runtime containers; full-destroy inventory is unverified" >&2
  exit 1
}
while IFS= read -r container_name; do
  [ -n "$container_name" ] || continue
  container_record="$("$BASEHARBOR_TEST_RUNTIME" container inspect --format '{{.Name}}|{{ index .Config.Labels "com.docker.compose.project" }}|{{ index .Config.Labels "io.podman.compose.project" }}' "$container_name")" || {
    echo "Could not inspect runtime container $container_name; full-destroy inventory is unverified" >&2
    exit 1
  }
  IFS='|' read -r inspected_name docker_project podman_project <<< "$container_record"
  if is_target_compose_project "$docker_project" || is_target_compose_project "$podman_project"; then
    remaining_target_containers+=("$inspected_name ($docker_project $podman_project)")
  fi
done <<< "$container_names"

if ((${#remaining_target_containers[@]} > 0)); then
  echo "BaseHarbor-managed/application containers remain after full destroy" >&2
  printf '%s\n' "${remaining_target_containers[@]}" >&2
  exit 1
fi

remaining_target_networks=()
network_names="$("$BASEHARBOR_TEST_RUNTIME" network ls --format '{{.Name}}')" || {
  echo "Could not list runtime networks; full-destroy inventory is unverified" >&2
  exit 1
}
while IFS= read -r network_name; do
  [ -n "$network_name" ] || continue
  network_record="$("$BASEHARBOR_TEST_RUNTIME" network inspect --format '{{.Name}}|{{ index .Labels "com.docker.compose.project" }}|{{ index .Labels "io.podman.compose.project" }}' "$network_name")" || {
    echo "Could not inspect runtime network $network_name; full-destroy inventory is unverified" >&2
    exit 1
  }
  IFS='|' read -r inspected_name docker_project podman_project <<< "$network_record"
  if is_target_compose_project "$docker_project" || is_target_compose_project "$podman_project"; then
    remaining_target_networks+=("$inspected_name ($docker_project $podman_project)")
  fi
done <<< "$network_names"
if ((${#remaining_target_networks[@]} > 0)); then
  echo "Target-managed networks remain after full destroy" >&2
  printf '%s\n' "${remaining_target_networks[@]}" >&2
  exit 1
fi

remaining_target_volumes=()
volume_names="$("$BASEHARBOR_TEST_RUNTIME" volume ls --format '{{.Name}}')" || {
  echo "Could not list runtime volumes; full-destroy inventory is unverified" >&2
  exit 1
}
while IFS= read -r volume_name; do
  [ -n "$volume_name" ] || continue
  volume_record="$("$BASEHARBOR_TEST_RUNTIME" volume inspect --format '{{.Name}}|{{ index .Labels "com.docker.compose.project" }}|{{ index .Labels "io.podman.compose.project" }}' "$volume_name")" || {
    echo "Could not inspect runtime volume $volume_name; full-destroy inventory is unverified" >&2
    exit 1
  }
  IFS='|' read -r inspected_name docker_project podman_project <<< "$volume_record"
  if is_target_compose_project "$docker_project" || is_target_compose_project "$podman_project"; then
    remaining_target_volumes+=("$inspected_name")
  fi
done <<< "$volume_names"
if ((${#remaining_target_volumes[@]} > 0)); then
  echo "Target-managed volumes remain after full destroy" >&2
  printf '%s\n' "${remaining_target_volumes[@]}" >&2
  exit 1
fi

pass "Full destroy" "all registered deployments and BaseHarbor XDG state removed while source repositories remain"
