<p align="center">
  <img src="https://raw.githubusercontent.com/mcpdev80/baseharbor/main/docs/brand/github_banner.png" alt="BaseHarbor" width="100%">
</p>

<h1 align="center">BaseHarbor Demo</h1>
<p align="center"><strong>A normal application repository adopted through BaseHarbor's source-neutral workload model.</strong></p>

This repository starts as an ordinary application repository: no committed `baseharbor.yaml`, no prepared BaseHarbor state and no provider-specific application contract. Its Compose `x-baseharbor` extension declares that the demo's management-login display uses the Target's OpenBao-managed development credentials; `baha app setup init` carries those sources into the generated app contract automatically.

## BaseHarbor compatibility

For v0.4.29 verification, use the Demo commit recorded in Core's
`docs/releases/v0.4.29.demo-ref`. Use the matching Core release archive for
release-mode checks. This repository's `baseharbor-core.ref` pins the
integrated Core source for standalone checks in source mode.

This demo explicitly requests managed SQL and other capabilities. BaseHarbor
selects their providers and dependencies from those requests. A management
Core provides SQL, Secrets and Identity. Other local applications can run
without Core or login when they have no managed capability requirements.
BaseHarbor assigns application IDs during initialization. The application
consumes standard service bindings.

The native acceptance suite exercises Docker and rootless Podman lifecycle,
backup and recovery, and foreign ownership preservation. The v0.4.29 pair
consists of Core and Demo. Console and the Node Connector are archived.

## Try it

Requirements: Linux, Docker or Podman, Git, and `baha` in `PATH`.

For this Demo on a fresh machine, start Core on the selected local Target,
wait for readiness and enroll the first managed tenant owner. On a
Podman-only host, register an explicit rootless Podman Target before starting
Core.

```bash
baha platform local up
baha access tenant init -e dev
baha platform local doctor --json
```

Complete the managed Keycloak sign-in when prompted. Then adopt the Demo from
a pristine checkout:

```bash
baha app setup inspect .
baha app setup init
baha app up
```

That's the normal developer path.

BaseHarbor keeps repository workload syntax separate from portable application intent. Compose, repository-authored Quadlet and raw Kubernetes YAML are inspected through the same Workload Source Adapter boundary; this demo is the Compose source example. You can inspect the effective destination at any time with:

```bash
baha target
baha target -o json
```

For explicit local targets, create and activate one before `baha app up`, for example:

```bash
baha target new laptop-docker --runtime-provider docker --access local-docker --reference local --scope default --default
eval "$(baha context use laptop-docker)"
```

Run the Core setup and Demo commands against the same Target. For rootless
Podman use `--runtime-provider podman --access local-podman` with a distinct
Target name.

### Optional shell integration

The normal demo does not require shell customization. If you want it afterwards:

```bash
source <(baha system shell completion bash)
source <(baha system shell init bash)
baha system shell prompt
```

`baha system shell prompt` opens the guided prompt wizard. Completion and prompt integration are optional developer conveniences and do not change Target identity or deployment ownership.

- `inspect` shows what BaseHarbor detects without changing the repository.
- `init` turns the detected application intent into `baseharbor.yaml`.
- `up` converges the managed services, secrets, runtime bindings and application workload.

On the first run BaseHarbor can ask for required setup such as the OpenBao recovery location and application-owned secrets. The demo management username/password are read from the selected Target's OpenBao-backed development login and synchronized automatically; they are not prompted as separate app secrets.

## Check the application

```bash
baha app status
baha app doctor
```

`status` shows the current application state. `doctor` verifies the application boundary and reports actionable problems.

The demo UI exercises real integrations for:

- shared PostgreSQL with an application-isolated database and role
- shared Valkey with application-isolated ACL credentials and key prefixes
- S3-compatible object storage
- secrets
- metrics
- traces
- logs
- BaseHarbor Runtime Resources
- standard OIDC application identity
- provider management surfaces for PostgreSQL, cache, durable key-value, MongoDB document storage, RabbitMQ messaging, object storage, OpenBao, identity and Prometheus
- dedicated atomic semantic proofs for `database.key-value`, `database.document`, `messaging.queue`, `messaging.pubsub` and `messaging.stream`
- cross-application connectivity

## Run the complete two-application demo

The repository also contains `companion-app/`, a second ordinary Compose application. Deploying it proves that BaseHarbor can manage two independent applications on the same Target and then create an explicit directional connection between them.

After the main demo is READY:

```bash
(
  cd companion-app
  baha app setup inspect .
  baha app setup init --quick
  baha app up --yes
  baha app doctor
)
```

The companion application exposes `/healthz` and `/hello` through its canonical BaseHarbor development route. Use `baha app status` from `companion-app/` to read the effective HTTPS URL and gateway port; the runtime may select a fallback host port when a preferred port is already occupied.

Create the same directed connection used by the release acceptance suite:

```bash
baha app connection add demo/demo-app companion-app/companion-app
baha app connection list

(
  cd companion-app
  baha app status
)
```

Remove the connection again:

```bash
baha app connection remove demo/demo-app companion-app/companion-app
```

When you are finished with the second app:

```bash
(
  cd companion-app
  baha app setup destroy --yes
)
```

The full acceptance suite performs this companion adoption and connectivity flow automatically through the `connectivity` gate.

## TLS and trust bindings

The reference workload itself is HTTPS-only. Its Compose service declares:

```yaml
labels:
  io.baseharbor.workload.protocol: "https"
```

BaseHarbor uses that declaration for the canonical development route, verifies the workload certificate with the BaseHarbor-issued workload CA, and sends the workload service name as TLS SNI. The demo intentionally has no plaintext HTTP fallback.

BaseHarbor keeps transport configuration and certificate material separate.

The workload receives URLs and file paths through environment variables, while certificate and trust material is mounted read-only as files inside the container. PEM data is not embedded in `.env` values.

The demo consumes the same runtime contract a normal application receives:

```text
DATABASE_URL
DATABASE_CA_FILE

REDIS_URL / VALKEY_URL
REDIS_CA_FILE / VALKEY_CA_FILE

S3_ENDPOINT / AWS_ENDPOINT_URL
AWS_CA_BUNDLE

OTEL_EXPORTER_OTLP_ENDPOINT
OTEL_EXPORTER_OTLP_CERTIFICATE

TLS_CERT_FILE
TLS_KEY_FILE

BASEHARBOR_RUNTIME_CA_FILE
BASEHARBOR_RUNTIME_CLIENT_CERT_FILE
BASEHARBOR_RUNTIME_CLIENT_KEY_FILE

OIDC_ISSUER
OIDC_CLIENT_ID
OIDC_SCOPES
OIDC_CLIENT_SECRET_FILE
OIDC_CA_FILE
```

For example, `DATABASE_CA_FILE=/run/baseharbor/.../ca.pem` is only a path reference. BaseHarbor mounts the referenced CA into the workload container read-only. This keeps the application contract portable and avoids multiline certificate data or private keys in environment files.

## Managed identity and management UIs

When Identity/OIDC is selected, the demo app consumes only standard application-facing bindings:

```text
OIDC_ISSUER
OIDC_CLIENT_ID
OIDC_SCOPES
OIDC_CLIENT_SECRET_FILE
OIDC_CA_FILE
```

The application calls the issuer's standard `/.well-known/openid-configuration` endpoint with the provided trust file. It does not call Keycloak administration APIs and does not depend on a BaseHarbor authentication SDK.

The guided demo keeps provider placement explicit and capability-first. Repository workload syntax stays outside the portable application contract: `baseharbor.yaml` contains only logical workload components.

Availability stays equally small in portable intent: a global `ha: true|false` plus sparse per-component overrides where needed. Provider/runtime topology, replica/member identities and failure-domain mechanics remain BaseHarbor realization details. `baha app status` and `baha app doctor` report the resolved availability truth and fail closed when a selected realization cannot satisfy the requested guarantee. Management credentials, application-service credentials and internal machine identities remain separate ownership classes; the demo never receives provider-admin credentials as application bindings. The scanner may resolve an obviously dominant repository source without persisting extra metadata; `baseharbor.repository.yaml` is written only when an explicit source choice must be retained. Shared PostgreSQL and cache Valkey remain Target-owned with application-isolated resources; durable key-value, document-database and messaging capabilities are exercised through dedicated atomic provider gates so their heavier application-scoped providers do not inflate every guided run.

The guided demo also selects the optional management surfaces. In local dev, `baha app status` reports their HTTPS URLs and semantic purpose:

- PostgreSQL -> pgAdmin
- cache -> Redis Commander
- object storage -> shared SeaweedFS Admin
- secrets -> shared OpenBao UI
- identity -> user-facing Keycloak login/account plus a separate Keycloak administration surface
- observability -> Prometheus web UI

Provider-admin credentials are not projected into the demo application.

For shared PostgreSQL this boundary is explicit: `baseharbor_admin` belongs only to the BaseHarbor control plane. The demo workload receives an application-specific PostgreSQL role, password and database through its normal Service Binding. The guided/security gates require `postgres/isolation` verification and fail if `baseharbor_admin` appears in the workload binding or status evidence.

For local development, BaseHarbor derives canonical browser URLs from one Target-scoped development domain. With the default domain the demo uses addresses such as:

```text
https://demo.baha.localhost
https://demo.baha.localhost/swagger/
https://pgadmin.baha.localhost
https://cache.baha.localhost
https://auth.baha.localhost
https://auth-admin.baha.localhost
https://storage.baha.localhost
https://secrets.baha.localhost
https://metrics.baha.localhost
```

Random loopback ports remain runtime implementation detail. The domain can be inspected or changed with `baha system domain [DOMAIN]`.

Selected development management surfaces reuse one Target- and environment-scoped developer login. The default username is `developer`, but it is only a default: set another username explicitly with `baha system credentials --username USER`. The credential is reused by later shared management surfaces in the same Target/environment. The password is revealed only through the explicit `baha system credentials` command and is never included in normal status, doctor or acceptance evidence.

## Backup and restore

Interactive backup:

```bash
baha app data backup
```

Restore the created archive:

```bash
baha app data restore ./<backup>.bhbackup
```

BaseHarbor encrypts the recovery unit, verifies it before restore and only reports success after the restored application is healthy again.

BaseHarbor recovery units can include managed SQL, the application-owned secret scope, managed S3 objects, BaseHarbor-owned workload volumes and selectable application log history. External data remains outside BaseHarbor ownership and unsupported state is reported explicitly instead of being silently omitted.

## Stop or remove it

Stop the application workload:

```bash
baha app down
```

Bring it back:

```bash
baha app up
```

Remove the managed application resources:

```bash
baha app setup destroy --yes
```

The repository-owned Compose files stay untouched.

To intentionally remove the complete BaseHarbor-managed installation state across all Targets while preserving application source repositories:

```bash
baha platform destroy
baha platform destroy --yes
```

Without `--yes`, interactive use requires confirmation. The full acceptance suite exercises this cleanup as its final destructive gate.

## What this demo proves

BaseHarbor adopts an existing application without rewriting its repository workload source or leaking source-native/provider details into the portable application contract.

The same application intent is consumed through standard interfaces:

- OCI workloads
- source-neutral logical workload components
- Compose as this repository's selected workload source
- repository-authored Podman Quadlet and raw Kubernetes YAML as equivalent inspection/adoption source families
- Docker/Podman as the current local runtime realization path
- SQL-compatible database access
- Redis/Valkey-compatible cache access
- durable key-value semantics distinct from cache
- document-database semantics through the MongoDB reference provider
- queue, pub/sub and stream messaging semantics through the RabbitMQ reference provider
- S3-compatible object storage
- OpenMetrics
- OpenTelemetry
- standard application logs
- TLS file bindings
- BaseHarbor Runtime API

The application describes what it needs. BaseHarbor decides how that intent is realized.

## Run the full acceptance suite

For a published release, set `BASEHARBOR_VERSION` to its published tag and
run the suite from the Demo revision recorded by that release.

```bash
: "${BASEHARBOR_VERSION:?Set BASEHARBOR_VERSION to the published tag}"
env -u BASEHARBOR_SOURCE_REF BASEHARBOR_VERSION="$BASEHARBOR_VERSION" bash scripts/acceptance.sh
```

For a Core candidate, use the Demo checkout named by its release pin and
provide the full Core SHA. Run separately with `docker` and `podman` in
`BASEHARBOR_TEST_RUNTIME`.

```bash
: "${CORE_SHA:?Set CORE_SHA to the full Core commit SHA}"
BASEHARBOR_SOURCE_REF="$CORE_SHA" BASEHARBOR_TEST_RUNTIME=docker \
  BASEHARBOR_DEMO_REFERENCE_MANAGED_OWNER=1 bash scripts/acceptance.sh
```

The managed-owner setting selects real Keycloak enrollment for the fresh
reference journey. The team-authority gate uses its own isolated fixture
through Core's Targeted Atomic Gate workflow.

The release validation uses independently rerunnable atomic gates. Static contract/DX gates require no provider containers; Docker and Podman gates start only the resource profile required by the selected capability. Dedicated gates cover durable key-value, MongoDB document storage, RabbitMQ messaging, managed OIDC identity, observability, reconciliation, failure, recovery and final cleanup.

Each acceptance run creates an isolated explicit BaseHarbor Target for the selected runtime and isolates BaseHarbor config/state through temporary XDG config/data roots. This proves the Target boundary and the source/capability/provider/runtime contracts instead of relying on repository-source syntax inside portable application intent.

Evidence is written below `artifacts/`.

## Run without BaseHarbor

The demo remains HTTPS-only even in standalone mode. Create a local development certificate first:

```bash
mkdir -p .demo-tls
openssl req -x509 -newkey rsa:2048 -nodes -days 30 \
  -keyout .demo-tls/tls.key \
  -out .demo-tls/tls.crt \
  -subj "/CN=localhost" \
  -addext "subjectAltName=DNS:localhost,IP:127.0.0.1"
```

Then start the normal Compose file plus the standalone TLS override:

```bash
docker compose -f compose.yaml -f compose.standalone.yaml --profile standalone up --build
```

Open:

```text
https://localhost:8080
```

The certificate is intentionally local/self-signed in standalone mode. Under BaseHarbor, certificate issuance, projection and trust are managed by BaseHarbor instead.

Shared cache bindings supply `REDIS_KEY_PREFIX` / `VALKEY_KEY_PREFIX`; the demo prefixes its keys so separate applications can safely consume one Core-owned Valkey provider. Native qualification rejects additional Shared SQL deployments, including a separate Keycloak database server. AppScoped remains an explicit independent deployment.
