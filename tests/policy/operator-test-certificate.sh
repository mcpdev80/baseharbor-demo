#!/usr/bin/env bash
# Provision a disposable Keycloak issuer and authenticate a CI test operator
# with a CA-signed client certificate over OIDC Authorization Code + PKCE.
# Acceptance gates that need an authenticated operator use this fixture.
set -euo pipefail

operator_test_idp_runtime() {
  local runtime="$1"
  shift
  if [ "$runtime" = podman ]; then
    # Keep Podman's native storage outside the application's private fixture.
    env -u XDG_CONFIG_HOME -u XDG_DATA_HOME "$runtime" "$@"
  else
    "$runtime" "$@"
  fi
}

operator_test_idp_setup() {
  local operator_environment="${1:-dev}"
  local claim_profile="${2:-}" defer_login=0
  case "$claim_profile" in
    "") ;;
    editor) [ -n "${BASEHARBOR_SOURCE_REF:-}" ] || { echo "Editor membership fixture requires explicit candidate mode." >&2; return 2; }; defer_login=1 ;;
    *) echo "Unsupported operator test claim profile." >&2; return 2 ;;
  esac
  case "$operator_environment" in
    dev|test) ;;
    *) echo "Unsupported operator test environment: $operator_environment" >&2; return 2 ;;
  esac
  local operator_runtime="${BASEHARBOR_TEST_RUNTIME:-docker}"
  case "$operator_runtime" in
    docker|podman) ;;
    *) echo "Unsupported operator test runtime: $operator_runtime" >&2; return 2 ;;
  esac
  command -v "$operator_runtime" >/dev/null && command -v openssl >/dev/null && command -v curl >/dev/null || {
    echo "CI test-certificate login requires $operator_runtime, OpenSSL, and curl." >&2
    return 2
  }
  local suffix port callback_port name image dir password token base realm_url execution user_id
  local fixture_id cidfile container_id inspected_id
  suffix="${BASHPID:-$$}"
  port=$((24000 + (suffix % 12000)))
  callback_port=$((36000 + (suffix % 20000)))
  fixture_id="$(openssl rand -hex 16)"
  name="bh-operator-test-idp-${suffix}-${fixture_id}"
  image="quay.io/keycloak/keycloak:26.8.0@sha256:b0f60d489d51c5d113390bdf5461d4c06e6051be026c05549f2e1e10ec352bcc"
  dir="$(mktemp -d "${RUNNER_TEMP:-/tmp}/baseharbor-operator-idp.XXXXXX")"
  cidfile="$dir/container.cid"
  password="test-only-${suffix}-$(openssl rand -hex 12)"
  realm_url="https://localhost:${port}/realms/demo-operator-test"
  base="https://localhost:${port}/admin/realms"
  OPERATOR_TEST_IDP_DIR="${dir}"
  OPERATOR_TEST_IDP_NAME="${name}"
  OPERATOR_TEST_IDP_RUNTIME="$operator_runtime"
  OPERATOR_TEST_IDP_FIXTURE_ID="$fixture_id"
  OPERATOR_TEST_IDP_CIDFILE="$cidfile"
  export OPERATOR_TEST_IDP_DIR OPERATOR_TEST_IDP_NAME OPERATOR_TEST_IDP_RUNTIME
  export OPERATOR_TEST_IDP_FIXTURE_ID OPERATOR_TEST_IDP_CIDFILE
  chmod 0700 "$dir"

  openssl req -x509 -newkey rsa:2048 -nodes -keyout "$dir/ca.key" -out "$dir/ca.pem" -days 1 -subj '/CN=BaseHarbor ephemeral operator-test CA' >/dev/null 2>&1
  openssl req -newkey rsa:2048 -nodes -keyout "$dir/server.key" -out "$dir/server.csr" -subj '/CN=localhost' >/dev/null 2>&1
  printf 'subjectAltName=DNS:localhost,IP:127.0.0.1\nextendedKeyUsage=serverAuth\n' >"$dir/server.ext"
  openssl x509 -req -in "$dir/server.csr" -CA "$dir/ca.pem" -CAkey "$dir/ca.key" -CAcreateserial -out "$dir/server.pem" -days 1 -extfile "$dir/server.ext" >/dev/null 2>&1
  openssl req -newkey rsa:2048 -nodes -keyout "$dir/operator.key" -out "$dir/operator.csr" -subj '/CN=ci-test-operator/emailAddress=ci-test-operator@example.invalid' >/dev/null 2>&1
  printf 'subjectAltName=email:ci-test-operator@example.invalid\nextendedKeyUsage=clientAuth\n' >"$dir/operator.ext"
  openssl x509 -req -in "$dir/operator.csr" -CA "$dir/ca.pem" -CAkey "$dir/ca.key" -CAcreateserial -out "$dir/operator.pem" -days 1 -extfile "$dir/operator.ext" >/dev/null 2>&1
  chmod 0600 "$dir"/*.key

  # NOTE (w198 demo fixture fix-forward, #1842): the server TLS key is bind-mounted read-only into a
  # Keycloak container running under a different UID. Keeping server.key at 0600 makes it unreadable
  # there, so Keycloak fails with `Invalid key/certificate pair configuration` / `Unable to read file
  # /opt/keycloak/conf/server.key`. Grant read to the service UID ONLY on this ephemeral key, inside
  # the private 0700 fixture directory; keep operator.key (and every other key) at 0600. The server
  # certificate is already world-readable, so the mounted pair is complete.
  chmod 0644 "$dir/server.key"
  chmod 0644 "$dir/server.pem"

  operator_test_idp_runtime "$operator_runtime" run --detach --cidfile "$cidfile" --name "$name" \
    --label io.baseharbor.test-fixture=baseharbor-operator-idp \
    --label "io.baseharbor.test-fixture-id=$fixture_id" \
    --publish "127.0.0.1:${port}:8443" \
    --env KC_BOOTSTRAP_ADMIN_USERNAME=admin --env "KC_BOOTSTRAP_ADMIN_PASSWORD=$password" \
    --env KC_HTTPS_CERTIFICATE_FILE=/opt/keycloak/conf/server.pem \
    --env KC_HTTPS_CERTIFICATE_KEY_FILE=/opt/keycloak/conf/server.key \
    --env KC_HTTPS_TRUST_STORE_FILE=/opt/keycloak/conf/ca.pem \
    --env KC_HTTPS_CLIENT_AUTH=request --env "KC_HOSTNAME=https://localhost:${port}" \
    --volume "$dir/server.pem:/opt/keycloak/conf/server.pem:ro" \
    --volume "$dir/server.key:/opt/keycloak/conf/server.key:ro" \
    --volume "$dir/ca.pem:/opt/keycloak/conf/ca.pem:ro" \
    quay.io/keycloak/keycloak:26.8.0@sha256:b0f60d489d51c5d113390bdf5461d4c06e6051be026c05549f2e1e10ec352bcc start-dev --https-port=8443 >/dev/null

  if ! container_id="$(cat -- "$cidfile")" || ! [[ "$container_id" =~ ^[0-9a-f]{64}$ ]]; then
    echo "CI test Keycloak cidfile did not contain a full container ID." >&2
    return 1
  fi
  if ! inspected_id="$(operator_test_idp_owned_container_id "$container_id")" || [ "$inspected_id" != "$container_id" ]; then
    echo "CI test Keycloak container did not match its cidfile and ownership labels." >&2
    return 1
  fi
  OPERATOR_TEST_IDP_CONTAINER_ID="$container_id"
  export OPERATOR_TEST_IDP_CONTAINER_ID

  local ready=0
  for _ in $(seq 1 90); do
    if curl --silent --fail --cacert "$dir/ca.pem" "https://localhost:${port}/realms/master/.well-known/openid-configuration" >/dev/null 2>&1; then ready=1; break; fi
    sleep 2
  done
  [ "$ready" = 1 ] || { echo "CI test Keycloak did not become ready." >&2; operator_test_idp_runtime "$operator_runtime" logs "$name" >&2 || true; return 1; }
  token="$(curl --silent --show-error --cacert "$dir/ca.pem" --data-urlencode grant_type=password --data-urlencode client_id=admin-cli --data-urlencode username=admin --data-urlencode "password=$password" "https://localhost:${port}/realms/master/protocol/openid-connect/token" | jq -er .access_token)"
  curl --silent --show-error --cacert "$dir/ca.pem" -H "Authorization: Bearer $token" -H 'Content-Type: application/json' --data '{"realm":"demo-operator-test","enabled":true,"registrationAllowed":false}' "$base" >/dev/null
  curl --silent --show-error --cacert "$dir/ca.pem" -H "Authorization: Bearer $token" -H 'Content-Type: application/json' --data '{"username":"ci-test-operator","email":"ci-test-operator@example.invalid","firstName":"CI","lastName":"Operator","enabled":true,"emailVerified":true}' "$base/demo-operator-test/users" >/dev/null
  user_id="$(curl --silent --show-error --cacert "$dir/ca.pem" -H "Authorization: Bearer $token" "$base/demo-operator-test/users?username=ci-test-operator" | jq -er '.[0].id')"
  if [ "$claim_profile" = editor ]; then
    curl --silent --show-error --cacert "$dir/ca.pem" -H "Authorization: Bearer $token" -H 'Content-Type: application/json' --data '{"name":"editor","path":"/editor","attributes":{}}' "$base/demo-operator-test/groups" >/dev/null
    local group_id
    group_id="$(curl --silent --show-error --cacert "$dir/ca.pem" -H "Authorization: Bearer $token" "$base/demo-operator-test/groups?search=editor" | jq -er '[.[] | select(.name == "editor" and .path == "/editor")] | if length == 1 then .[0].id else error("editor group missing or ambiguous") end')"
    curl --silent --show-error --cacert "$dir/ca.pem" -H "Authorization: Bearer $token" -X PUT "$base/demo-operator-test/users/$user_id/groups/$group_id" >/dev/null
  fi
  curl --silent --show-error --cacert "$dir/ca.pem" -H "Authorization: Bearer $token" -H 'Content-Type: application/json' --data "{\"clientId\":\"baha-ci-test\",\"enabled\":true,\"publicClient\":true,\"standardFlowEnabled\":true,\"directAccessGrantsEnabled\":false,\"redirectUris\":[\"http://127.0.0.1:${callback_port}/callback\"],\"attributes\":{\"pkce.code.challenge.method\":\"S256\"}}" "$base/demo-operator-test/clients" >/dev/null
  if [ "$claim_profile" = editor ]; then
    local client_uuid
    client_uuid="$(curl --silent --show-error --cacert "$dir/ca.pem" -H "Authorization: Bearer $token" "$base/demo-operator-test/clients?clientId=baha-ci-test" | jq -er '[.[] | select(.clientId == "baha-ci-test")] | if length == 1 then .[0].id else error("OIDC client missing or ambiguous") end')"
    curl --silent --show-error --cacert "$dir/ca.pem" -H "Authorization: Bearer $token" -H 'Content-Type: application/json' --data '{"name":"baseharbor-editor-group-claim","protocol":"openid-connect","protocolMapper":"oidc-group-membership-mapper","consentRequired":false,"config":{"full.path":"false","claim.name":"groups","id.token.claim":"true","access.token.claim":"true","userinfo.token.claim":"true"}}' "$base/demo-operator-test/clients/$client_uuid/protocol-mappers/models" >/dev/null
  fi

  curl --silent --show-error --cacert "$dir/ca.pem" -H "Authorization: Bearer $token" -H 'Content-Type: application/json' --data '{"newName":"test-x509-browser"}' "$base/demo-operator-test/authentication/flows/browser/copy" >/dev/null
  curl --silent --show-error --cacert "$dir/ca.pem" -H "Authorization: Bearer $token" -H 'Content-Type: application/json' --data '{"provider":"auth-x509-client-username-form"}' "$base/demo-operator-test/authentication/flows/test-x509-browser/executions/execution" >/dev/null
  execution="$(curl --silent --show-error --cacert "$dir/ca.pem" -H "Authorization: Bearer $token" "$base/demo-operator-test/authentication/flows/test-x509-browser/executions" | jq -er '.[] | select(.providerId == "auth-x509-client-username-form") | .id')"
  curl --silent --show-error --cacert "$dir/ca.pem" -H "Authorization: Bearer $token" -H 'Content-Type: application/json' --data '{"alias":"test-client-certificate","config":{"x509-cert-auth.mapping-source-selection":"Subject\u0027s Common Name","x509-cert-auth.mapper-selection":"Username or Email","x509-cert-auth.confirmation-page-disallowed":"true","x509-cert-auth.certificate-ca":"CN=BaseHarbor ephemeral operator-test CA"}}' "$base/demo-operator-test/authentication/executions/$execution/config" >/dev/null
  curl --silent --show-error --cacert "$dir/ca.pem" -H "Authorization: Bearer $token" -H 'Content-Type: application/json' --data "{\"id\":\"$execution\",\"requirement\":\"ALTERNATIVE\"}" -X PUT "$base/demo-operator-test/authentication/flows/test-x509-browser/executions" >/dev/null
  curl --silent --show-error --cacert "$dir/ca.pem" -H "Authorization: Bearer $token" "$base/demo-operator-test" | jq '.browserFlow="test-x509-browser"' >"$dir/realm.json"
  curl --silent --show-error --cacert "$dir/ca.pem" -H "Authorization: Bearer $token" -H 'Content-Type: application/json' -X PUT --data-binary @"$dir/realm.json" "$base/demo-operator-test" >/dev/null

  export BASEHARBOR_OPERATOR_OIDC_ISSUER="$realm_url"
  export BASEHARBOR_OPERATOR_OIDC_CLIENT_ID=baha-ci-test
  export BASEHARBOR_OPERATOR_OIDC_CA_FILE="$dir/ca.pem"
  export BASEHARBOR_OPERATOR_OIDC_CALLBACK_PORT="$callback_port"
  export BASEHARBOR_NO_BROWSER=1
  export BASEHARBOR_OPERATOR_TEST_CERT_FILE="$dir/operator.pem"
  export BASEHARBOR_OPERATOR_TEST_KEY_FILE="$dir/operator.key"
  OPERATOR_TEST_IDP_USER_ID="$user_id"
  export OPERATOR_TEST_IDP_USER_ID
  python3 "$DEMO_ROOT/tests/policy/seed-operator-auth.py" \
    "$BASEHARBOR_DEMO_FIXTURE" "$BASEHARBOR_TARGET" "$operator_environment" "$BASEHARBOR_OPERATOR_OIDC_ISSUER" \
    "$BASEHARBOR_OPERATOR_OIDC_CLIENT_ID" "$callback_port"
  if [ "$defer_login" -eq 0 ]; then
    operator_test_idp_login "$operator_environment"
  fi
}

# Re-authenticate the disposable fixture operator against the existing exact
# Target, XDG owner, and PKCE issuer after a fixture step can change session state.
operator_test_idp_login() {
  local operator_environment="${1:-dev}"
  shift || true
  local candidate_editor_bootstrap=0
  if [ "${1:-}" = "--candidate-editor-fixture" ]; then
    candidate_editor_bootstrap=1
    shift
  fi
  case "$operator_environment" in
    dev|test) ;;
    *) echo "Unsupported operator test environment: $operator_environment" >&2; return 2 ;;
  esac
  local dir="${OPERATOR_TEST_IDP_DIR:-}" callback_port="${BASEHARBOR_OPERATOR_OIDC_CALLBACK_PORT:-}"
  local user_id="${OPERATOR_TEST_IDP_USER_ID:-}" auth_url login_pid
  if [ -z "$dir" ] || [ -z "$user_id" ] || [ -z "${BASEHARBOR_OPERATOR_OIDC_ISSUER:-}" ] \
    || [ -z "${BASEHARBOR_OPERATOR_OIDC_CLIENT_ID:-}" ] || [ -z "$callback_port" ] \
    || [ -z "${BASEHARBOR_OPERATOR_TEST_CERT_FILE:-}" ] || [ -z "${BASEHARBOR_OPERATOR_TEST_KEY_FILE:-}" ]; then
    echo "CI test-certificate login context is incomplete." >&2
    return 2
  fi
  if [ "$candidate_editor_bootstrap" -eq 1 ]; then
    test -n "${BASEHARBOR_SOURCE_REF:-}" || return 2
    env -u DEMO_ATOMIC_GATE -u BASEHARBOR_DEMO_OPERATOR_GATE "$BAHA" access tenant init -e "$operator_environment" --no-browser "$@" >"$dir/login.log" 2>&1 &
  else
    "$BAHA" access login -e "$operator_environment" --no-browser "$@" >"$dir/login.log" 2>&1 &
  fi
  login_pid=$!
  auth_url=""
  for _ in $(seq 1 40); do
    auth_url="$(sed -n 's/^\(https:\/\/localhost:[^ ]*\)$/\1/p' "$dir/login.log" | head -n1)"
    [ -n "$auth_url" ] && break
    if ! kill -0 "$login_pid" 2>/dev/null; then cat "$dir/login.log" >&2; wait "$login_pid" || true; return 1; fi
    sleep 0.25
  done
  [ -n "$auth_url" ] || { echo "baha access login did not emit its authorization URL." >&2; cat "$dir/login.log" >&2; kill "$login_pid" 2>/dev/null || true; wait "$login_pid" || true; return 1; }
  # auth-code-file is read before the generated URL is printed, so a harness
  # cannot obtain the PKCE challenge for that hook. The existing no-browser
  # loopback callback accepts the same authorization-code flow and is driven
  # here with curl presenting the ephemeral test certificate to Keycloak.
  curl --silent --show-error --fail --location --max-redirs 5 --cacert "$dir/ca.pem" --cert "$BASEHARBOR_OPERATOR_TEST_CERT_FILE" --key "$BASEHARBOR_OPERATOR_TEST_KEY_FILE" "$auth_url" >/dev/null
  wait "$login_pid" || { cat "$dir/login.log" >&2; return 1; }
  grep -Fxq "Authenticated operator: $user_id" "$dir/login.log" \
    && grep -Fxq "Issuer: $BASEHARBOR_OPERATOR_OIDC_ISSUER" "$dir/login.log" \
    && grep -Fxq "Target: $BASEHARBOR_TARGET" "$dir/login.log" \
    && grep -Fxq "Environment: $operator_environment" "$dir/login.log" \
    || { echo "baha authenticated with an unexpected subject, Target, or environment." >&2; cat "$dir/login.log" >&2; return 1; }
}

operator_test_idp_owned_container_id() {
  local reference="$1"
  local runtime="${OPERATOR_TEST_IDP_RUNTIME:-${BASEHARBOR_TEST_RUNTIME:-docker}}"
  local record observed_id fixture_label fixture_id
  [ -n "${OPERATOR_TEST_IDP_FIXTURE_ID:-}" ] || return 2
  record="$(operator_test_idp_runtime "$runtime" container inspect --format '{{.Id}}|{{ index .Config.Labels "io.baseharbor.test-fixture" }}|{{ index .Config.Labels "io.baseharbor.test-fixture-id" }}' "$reference")" || return 1
  IFS='|' read -r observed_id fixture_label fixture_id <<< "$record"
  [[ "$observed_id" =~ ^[0-9a-f]{64}$ ]] \
    && [ "$fixture_label" = "baseharbor-operator-idp" ] \
    && [ "$fixture_id" = "$OPERATOR_TEST_IDP_FIXTURE_ID" ] || return 2
  printf '%s\n' "$observed_id"
}

operator_test_idp_cleanup() {
  local gate_status=$?
  local cleanup_status=0
  local observed_status inventory runtime_id runtime_name
  local candidate_id="${OPERATOR_TEST_IDP_CONTAINER_ID:-}" named_id="" owner_id="" inspect_id
  local runtime="${OPERATOR_TEST_IDP_RUNTIME:-${BASEHARBOR_TEST_RUNTIME:-docker}}"
  set +e

  if [ -n "${OPERATOR_TEST_IDP_NAME:-}" ]; then
    if ! command -v "$runtime" >/dev/null 2>&1; then
      echo "IDP cleanup failed: selected runtime $runtime is unavailable; expected container absence is unverified." >&2
      cleanup_status=1
    else
      if [ -z "$candidate_id" ] && [ -n "${OPERATOR_TEST_IDP_CIDFILE:-}" ] && [ -e "$OPERATOR_TEST_IDP_CIDFILE" ]; then
        if ! candidate_id="$(cat -- "$OPERATOR_TEST_IDP_CIDFILE" 2>/dev/null)" || ! [[ "$candidate_id" =~ ^[0-9a-f]{64}$ ]]; then
          echo "IDP cleanup failed: cidfile is unreadable or does not contain a full container ID." >&2
          cleanup_status=1
        fi
      fi

      if [ "$cleanup_status" -eq 0 ]; then
        inventory="$(operator_test_idp_runtime "$runtime" container ls -a --no-trunc --format '{{.ID}}|{{.Names}}' 2>&1)"
        observed_status=$?
      else
        observed_status=1
      fi
      if [ "$observed_status" -ne 0 ]; then
        echo "IDP cleanup failed: container listing failed; fixture ownership/absence is unverified." >&2
        cleanup_status=1
      else
        while IFS='|' read -r runtime_id runtime_name; do
          [ -n "$runtime_id" ] || continue
          if [ -n "$candidate_id" ] && [ "$runtime_id" = "$candidate_id" ]; then
            owner_id="$runtime_id"
          fi
          if [ "$runtime_name" = "$OPERATOR_TEST_IDP_NAME" ]; then
            named_id="$runtime_id"
          fi
        done <<< "$inventory"

        if [ -n "$candidate_id" ] && [ -n "$named_id" ] && [ "$named_id" != "$candidate_id" ]; then
          echo "IDP cleanup failed: expected name is occupied by a different container; leaving it untouched." >&2
          cleanup_status=1
        elif [ -n "$owner_id" ]; then
          inspect_id="$(operator_test_idp_owned_container_id "$owner_id" 2>/dev/null)"
          observed_status=$?
          if [ "$observed_status" -ne 0 ] || [ "$inspect_id" != "$candidate_id" ]; then
            echo "IDP cleanup failed: full ID or fixture ownership label did not verify; leaving the container untouched." >&2
            cleanup_status=1
          fi
        elif [ -z "$candidate_id" ] && [ -n "$named_id" ]; then
          inspect_id="$(operator_test_idp_owned_container_id "$OPERATOR_TEST_IDP_NAME" 2>/dev/null)"
          observed_status=$?
          if [ "$observed_status" -ne 0 ]; then
            echo "IDP cleanup failed: same-name container has no matching fixture ownership label; leaving it untouched." >&2
            cleanup_status=1
          else
            candidate_id="$inspect_id"
            owner_id="$inspect_id"
          fi
        fi

        if [ -n "$owner_id" ] && [ "$cleanup_status" -eq 0 ]; then
          if ! operator_test_idp_runtime "$runtime" container rm --force "$owner_id" >/dev/null 2>&1; then
            echo "IDP cleanup failed: could not remove the verified fixture container by full ID." >&2
            cleanup_status=1
          fi
          inventory="$(operator_test_idp_runtime "$runtime" container ls -a --no-trunc --format '{{.ID}}|{{.Names}}' 2>&1)"
          observed_status=$?
          if [ "$observed_status" -ne 0 ]; then
            echo "IDP cleanup failed: post-removal container listing failed; absence is unverified." >&2
            cleanup_status=1
          else
            while IFS='|' read -r runtime_id runtime_name; do
              if [ "$runtime_id" = "$owner_id" ]; then
                echo "IDP cleanup failed: verified fixture container remains after removal." >&2
                cleanup_status=1
              fi
            done <<< "$inventory"
          fi
        elif [ -n "$candidate_id" ] && [ -z "$owner_id" ] && [ -z "$named_id" ] && [ "$cleanup_status" -eq 0 ]; then
          : # The cidfile ID and exact fixture name are both absent.
        elif [ -z "$candidate_id" ] && [ -z "$named_id" ] && [ "$cleanup_status" -eq 0 ]; then
          : # Setup failed before creating a container; no owned resource exists.
        elif [ "$cleanup_status" -eq 0 ]; then
          echo "IDP cleanup failed: fixture container state could not be proven." >&2
          cleanup_status=1
        fi
      fi
    fi
  fi

  if [ -n "${OPERATOR_TEST_IDP_DIR:-}" ]; then
    rm -rf -- "$OPERATOR_TEST_IDP_DIR"
    if [ -e "$OPERATOR_TEST_IDP_DIR" ] || [ -L "$OPERATOR_TEST_IDP_DIR" ]; then
      echo "IDP cleanup failed: private temporary test state remains." >&2
      cleanup_status=1
    fi
  fi

  unset OPERATOR_TEST_IDP_DIR OPERATOR_TEST_IDP_NAME OPERATOR_TEST_IDP_RUNTIME
  unset OPERATOR_TEST_IDP_FIXTURE_ID OPERATOR_TEST_IDP_CIDFILE OPERATOR_TEST_IDP_CONTAINER_ID
  unset OPERATOR_TEST_IDP_USER_ID
  unset BASEHARBOR_OPERATOR_OIDC_ISSUER BASEHARBOR_OPERATOR_OIDC_CLIENT_ID
  unset BASEHARBOR_OPERATOR_OIDC_CA_FILE BASEHARBOR_OPERATOR_OIDC_CALLBACK_PORT
  unset BASEHARBOR_NO_BROWSER BASEHARBOR_OPERATOR_TEST_CERT_FILE BASEHARBOR_OPERATOR_TEST_KEY_FILE

  if [ "$cleanup_status" -ne 0 ] && [ "$gate_status" -ne 0 ]; then
    echo "IDP cleanup failed; preserving original acceptance failure (exit $gate_status)." >&2
  fi
  if [ "$gate_status" -ne 0 ]; then
    return "$gate_status"
  fi
  return "$cleanup_status"
}
