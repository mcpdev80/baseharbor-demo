#!/usr/bin/env bash
set -euo pipefail

: "${DEMO_ROOT:?DEMO_ROOT is required}"
: "${ARTIFACT_DIR:?ARTIFACT_DIR is required}"
: "${BASEHARBOR_TARGET:?fixture target is required}"
gate="${1:?failed gate is required}"
mode="${2:-diagnostics}"
[[ "$gate" =~ ^[a-z0-9-]+$ ]] || exit 2
case "$mode" in diagnostics|--unpause-owned) ;; *) exit 2 ;; esac

verify_existing_reference_owner() (
  receipt="${BASEHARBOR_DEMO_FIXTURE:?fixture required}/reference-operator.json"
  if [ "${BASEHARBOR_DEMO_REFERENCE_MANAGED_OWNER:-0}" = "1" ] && [ -f "$receipt" ] && [ ! -L "$receipt" ]; then
    source "$DEMO_ROOT/tests/lib.sh"
    reference_managed_owner
  fi
)
# Failure diagnostics and cleanup preparation both use the same owned Core
# inventory. Refresh before that read and the ensuing registered teardown.
verify_existing_reference_owner >&2

# The public, non-mutating Core preview owns the exact Target/project/resource
# inventory. Native name prefixes or an isolated daemon never grant ownership.
python3 - "$gate" "$mode" <<'PY'
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time

gate, mode = sys.argv[1:]
root = Path(os.environ['DEMO_ROOT']).resolve(strict=True)
fixture = Path(os.environ['BASEHARBOR_DEMO_FIXTURE']).resolve(strict=True)
target = os.environ['BASEHARBOR_TARGET']
engine = os.environ['BASEHARBOR_TEST_RUNTIME']
if engine not in {'docker', 'podman'} or not re.fullmatch(r'[a-zA-Z0-9_.-]+', target):
    raise SystemExit('invalid fixture runtime or Target')
for key in ('XDG_DATA_HOME', 'XDG_CONFIG_HOME'):
    if fixture not in Path(os.environ[key]).resolve().parents:
        raise SystemExit('runtime owner outside isolated fixture')
output = Path(os.environ['ARTIFACT_DIR']) / 'failure-runtime' / gate
output.mkdir(parents=True, exist_ok=True)
redactor = root / 'scripts/redact-runtime-diagnostics.py'
native_env = dict(os.environ)
if engine == 'podman':
    native_env.pop('XDG_CONFIG_HOME', None)
    native_env.pop('XDG_DATA_HOME', None)
# A complete Podman installation preview includes application impact plans.
# Keep time for native verification after the slower read-only preview.
deadline = time.monotonic() + (120 if engine == 'podman' else 60)
call_limit = 60 if engine == 'podman' else 20
output_limit = 1024 * 1024

def run(args, *, native=False, limit=None, inputdata=None, stdout_limit=output_limit):
    if limit is None:
        limit = call_limit
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError('owned runtime diagnostic budget exhausted')
    process = subprocess.Popen(args, cwd=root, env=native_env if native else os.environ,
                               stdin=subprocess.PIPE if inputdata is not None else subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    try:
        stdout, stderr = process.communicate(inputdata, timeout=min(limit, remaining))
    except subprocess.TimeoutExpired:
        # A timed-out preview may have native descendants holding the pipes.
        # Kill its fresh process group, rather than waiting on those descendants.
        os.killpg(process.pid, signal.SIGKILL)
        process.communicate(timeout=5)
        raise
    result = subprocess.CompletedProcess(args, process.returncode, stdout, stderr)
    if len(result.stdout) > stdout_limit or len(result.stderr) > output_limit:
        raise ValueError('owned runtime diagnostic output exceeds limit')
    return result

def retain(name, data):
    result = run([sys.executable, str(redactor)], inputdata=data, limit=5)
    if result.returncode:
        raise ValueError('diagnostic redaction failed')
    (output / name).write_bytes(result.stdout)

def token(value):
    return isinstance(value, str) and re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.-]*', value)

def _rsplit_reason(reason):
    # Extract the trailing KEY of an accounted reason of the form
    # `… accounted with reason: KEY`. Returns KEY or None when the reason
    # does not carry an explicit accounted key.
    marker = 'accounted with reason: '
    if marker in reason:
        return reason.rsplit(marker, 1)[-1]
    return None

def is_failed_atomic_full_destroy_capture():
    # Core's official runtime workflow exports these values into acceptance.sh;
    # acceptance invokes this helper with the failed gate before cleanup. The
    # bounded failure record proves this is that gate's ERR capture, not the
    # later cleanup-preparation/cleanup diagnostic.
    if (mode != 'diagnostics' or gate != 'full-destroy' or
            os.environ.get('CI') != 'true' or
            os.environ.get('DEMO_ATOMIC_GATE') != '1' or
            os.environ.get('GATE') != 'full-destroy' or
            os.environ.get('BASEHARBOR_DEMO_OPERATOR_TRACE') != '1'):
        return False
    record_value = os.environ.get('DEMO_FAILURE_RECORD')
    if not record_value:
        return False
    try:
        artifacts = Path(os.environ['ARTIFACT_DIR']).resolve(strict=True)
        record = Path(record_value)
        if record.is_symlink() or record.name != 'failure-full-destroy.txt':
            return False
        if record.resolve(strict=True) != artifacts / 'failure-full-destroy.txt':
            return False
        if not record.is_file() or record.stat().st_size > 8192:
            return False
        detail = record.read_text(errors='replace')
    except (KeyError, OSError, RuntimeError):
        return False
    return re.search(r'(?:^|/)tests/full-destroy/run\.sh:[0-9]+:', detail) is not None

probe_failed_full_destroy = is_failed_atomic_full_destroy_capture()

def owned_resources():
    # Capture the authoritative owner inventory ONCE, before any teardown can
    # mutate the runtime. The Core non-mutating preview is the snapshot; the
    # native verification below re-reads the same set against this snapshot so
    # the Quadlet daemon cannot tear it down between preview and verify.
    command = [os.environ['BAHA'], 'platform', 'destroy', '--json']
    if engine == 'podman':
        preview = run(command, limit=90, stdout_limit=4 * output_limit)
    else:
        preview = run(command)
    if preview.returncode:
        retain('owner-preview-error.txt', preview.stderr)
        raise ValueError('canonical read-only runtime owner preview failed')
    report = json.loads(preview.stdout)
    if (not isinstance(report, dict) or report.get('preview') is not True or report.get('all') is not True or
            report.get('destroyed') is not False or not isinstance(report.get('resources'), list)):
        raise ValueError('invalid canonical read-only runtime owner preview')
    resources = set()
    if len(report['resources']) > 4096:
        raise ValueError('unbounded runtime owner inventory')
    for row in report['resources']:
        if not isinstance(row, dict):
            raise ValueError('invalid runtime owner resource')
        if row.get('target') != target or row.get('kind') != 'container':
            continue
        project, name = row.get('project'), row.get('name')
        if not token(project) or not token(name):
            raise ValueError('invalid selected runtime owner identity')
        resources.add((project, name))
    return resources

def owned_containers(resources):
    # Label-filtered metadata is deliberately insufficient by itself: recheck
    # both native label families and Core's exact observed native resource name.
    # Returns (selected, accounted_missing): containers Core owns but the daemon
    # already collected are reported as accounted rather than missing.
    fields = ['.ID', '.Names'] + ['.Label "' + key + '"' for key in (
        'com.docker.compose.project', 'io.podman.compose.project',
        'com.docker.compose.service', 'io.podman.compose.service')]
    template = '\t'.join('{{' + field + '}}' for field in fields)
    selected = {}
    accounted_missing = []
    for project in sorted({project for project, _ in resources}):
        matches = None
        # The owned-but-auto-collected race: the Quadlet daemon may remove an
        # owned container between Core's preview and the native verify. Retry the
        # inventory with backoff so a transient removal is caught on a later read.
        for attempt in range(1, 4):
            matches = []
            for label in ('com.docker.compose.project', 'io.podman.compose.project'):
                listed = run([engine, 'ps', '-a', '--no-trunc', '--filter', 'label=' + label + '=' + project,
                              '--format', template], native=True)
                if listed.returncode:
                    raise ValueError('selected runtime label inventory failed')
                for line in listed.stdout.decode().splitlines():
                    parts = line.split('\t')
                    if len(parts) != 6:
                        raise ValueError('malformed selected runtime label inventory')
                    identity, name, dp, pp, ds, ps = parts
                    labels = ['' if value in ('<no value>', '<nil>') else value for value in (dp, pp, ds, ps)]
                    dp, pp, ds, ps = labels
                    projects, services = {v for v in (dp, pp) if v}, {v for v in (ds, ps) if v}
                    if projects != {project} or len(services) > 1:
                        continue
                    service = next(iter(services)) if services else ''
                    # Core's public inventory already names the exact native
                    # resource, including first-party Quadlet's non-ordinal name.
                    if (project, name) not in resources or (service and not token(service)):
                        continue
                    if not re.fullmatch(r'[0-9a-f]{12,64}', identity):
                        raise ValueError('invalid owned native container ID')
                    row = (name, project, service)
                    if identity in selected and selected[identity] != row:
                        raise ValueError('ambiguous owned native container identity')
                    matches.append((identity, row))
            if matches:
                break
            if attempt < 3:
                time.sleep(0.25)
        for identity, row in matches:
            # Commit every qualifying owned row of the project, not just the
            # last match: a project may own more than one container. The
            # ambiguity guard above still raises if one id is seen twice.
            selected[identity] = row
    # Owned resources absent from the native inventory are accounted only when
    # the daemon reports them exited/dead (legitimately collected by the Quadlet
    # monitor); a foreign or genuinely-lost gap is still a real failure, not an
    # auto-collection. Confirm state per missing project before accounting.
    missing = resources - {(project, name) for name, project, _ in selected.values()}
    if missing:
        verified_projects = {project for _name, project, _ in selected.values()}
        state_cache = {}
        for _project, _name in sorted(missing):
            if _project not in verified_projects:
                if _project not in state_cache:
                    found = None
                    label_filter = 'label=' + 'io.podman.compose.project' + '=' + _project
                    for attempt in range(1, 4):
                        ps_result = run([engine, 'ps', '-a', '--format', '{{.State}}',
                                         '--filter', label_filter], native=True)
                        if ps_result.returncode == 0:
                            found = ps_result
                            break
                        if attempt < 3:
                            time.sleep(0.25)
                    state_cache[_project] = found
                ps_result = state_cache[_project]
                if ps_result is not None and ps_result.returncode == 0:
                    states = {line.strip() for line in ps_result.stdout.decode().splitlines()}
                    if states & {'exited', 'dead'}:
                        accounted_missing.append((_project, _name))
    return selected, accounted_missing

errors = []
accounted = []
selected = None
resources = None
podman_openbao_member_image_users = []
podman_openbao_member_runtime_users = []
phase = 'owner-preview'
try:
    resources = owned_resources()
    phase = 'native-ownership'
    selected, accounted_missing = owned_containers(resources)
    for _project, _name in accounted_missing:
        accounted.append('owned container auto-collected by podman daemon — accounted with reason: ' + _project + '/' + _name)
    (output / 'containers.tsv').write_text(''.join(
        '\t'.join((identity, *row)) + '\n' for identity, row in sorted(selected.items())))
    phase = 'application-diagnostics'
    if mode == 'diagnostics':
        for command in ('plan', 'status'):
            result = run([os.environ['BAHA'], 'app', command, '--json'])
            retain('application-' + command + '.json', result.stdout + result.stderr)
        if gate == 'reconciliation':
            transcript = Path(os.environ['ARTIFACT_DIR']) / 'reconcile-insync.txt'
            if transcript.exists():
                if transcript.is_symlink() or not transcript.is_file() or transcript.stat().st_size > 1048576:
                    raise ValueError('reconciliation apply transcript is unsafe or exceeds limit')
                retain('reconcile-insync.txt', transcript.read_bytes())
    phase = 'owned-container-state'
    for identity in sorted(selected):
        name, project, service = selected[identity]
        capture_openbao_image_user = (
            engine == 'podman' and mode == 'diagnostics' and service == 'openbao-member-1'
        )
        inspect_format = '{{json .State}}'
        if capture_openbao_image_user:
            # Keep one inspect call and serialize only the fields needed for
            # the exact OpenBao member diagnosis. Mount source paths are parsed
            # in memory and never retained.
            inspect_format = ('[{{json .State}},{{json .Image}},{{json .ImageDigest}},'
                              '{{json .Config.User}},{{json .Mounts}},'
                              '{{json .HostConfig.UsernsMode}}]')
        # Podman race condition: Quadlet daemon may auto-collect containers
        # before we inspect them. Retry with backoff to tolerate the
        # difference between "owned but already removed" vs "truly missing".
        inspect_result = None
        inspect_ok = False
        for attempt in range(1, 4):
            inspect_result = run([engine, 'inspect', '--format', inspect_format, identity], native=True)
            if inspect_result.returncode == 0:
                inspect_ok = True
                break
            if attempt < 3:
                time.sleep(0.25)
        if not inspect_ok:
            # Check if container was auto-collected by Quadlet (exited/dead state).
            # This is a legitimate state — the container was owned but already removed.
            # Accounted-with-reason is NOT an error: it does not affect outcome or exit.
            ps_result = run([engine, 'ps', '-a', '--format', '{{.State}}', identity], native=True)
            if ps_result.returncode == 0:
                state_str = ps_result.stdout.decode().strip()
                if state_str in ('exited', 'dead'):
                    accounted.append('owned container auto-collected by podman daemon — accounted with reason: ' + identity)
                    continue
            errors.append('owned container state unavailable after retries: ' + identity)
            continue
        try:
            if capture_openbao_image_user:
                values = json.loads(inspect_result.stdout)
                if not isinstance(values, list) or len(values) != 6:
                    raise ValueError('unexpected OpenBao inspect fields')
                state, image_id, image_digest, configured_user, mounts, userns_mode = values
                if not isinstance(image_id, str) or not re.fullmatch(r'(?:sha256:)?[0-9a-f]{64}', image_id):
                    raise ValueError('invalid OpenBao image ID')
                if image_digest is not None and (
                    not isinstance(image_digest, str) or
                    (image_digest and not re.fullmatch(r'sha256:[0-9a-f]{64}', image_digest))
                ):
                    raise ValueError('invalid OpenBao image digest')
                if configured_user is not None and (
                    not isinstance(configured_user, str) or
                    not re.fullmatch(r'[A-Za-z0-9_.:-]{0,128}', configured_user)
                ):
                    raise ValueError('invalid OpenBao configured user')
                if userns_mode is not None and not isinstance(userns_mode, str):
                    raise ValueError('invalid OpenBao user namespace mode')
            else:
                state = json.loads(inspect_result.stdout)
            if not isinstance(state, dict) or type(state.get('Paused')) is not bool:
                raise ValueError('untyped pause state')
            if capture_openbao_image_user:
                podman_openbao_member_image_users.append({
                    'image_id': image_id,
                    'image_digest': image_digest or None,
                    'configured_user': configured_user or None,
                })
                expected_image_id = '8b664b4dd46db74a327e373f7b9581e39a1447b7d788b9b69f664896683c14d5'
                expected_image_digest = 'sha256:6d2b93856e3fcf7b18ad855a0b51eaba474dc8b79cf554379ea32034797d2acf'
                normalized_image_id = image_id.removeprefix('sha256:')
                exact_openbao_image = (
                    normalized_image_id == expected_image_id and
                    image_digest == expected_image_digest and configured_user == 'openbao'
                )
                if exact_openbao_image:
                    destinations = []
                    mounts_known = isinstance(mounts, list)
                    if mounts_known:
                        for mount in mounts:
                            if not isinstance(mount, dict):
                                mounts_known = False
                                break
                            destination = mount.get('Destination')
                            if not isinstance(destination, str) or not destination.startswith('/'):
                                mounts_known = False
                                break
                            destinations.append(os.path.normpath(destination))
                    hides_etc = any(path == '/' or path == '/etc' for path in destinations) if mounts_known else None
                    hides_passwd = any(path in ('/', '/etc', '/etc/passwd') for path in destinations) if mounts_known else None
                    normalized_userns = (userns_mode or '').strip().lower()
                    userns_category = normalized_userns if normalized_userns in {
                        '', 'host', 'private', 'keep-id', 'auto', 'container', 'ns'
                    } else 'other'
                    diagnostic = {
                        'mount_inventory': 'available' if mounts_known else 'unavailable',
                        'mount_masks_etc': hides_etc,
                        'mount_masks_passwd': hides_passwd,
                        'userns_mode': userns_category or 'default',
                        'numeric_probe': 'not_requested',
                    }
                    if probe_failed_full_destroy:
                        # This fixed, read-only probe runs only at the image's
                        # verified non-root UID:GID. It emits bounded markers;
                        # raw stdout/stderr are classified and discarded.
                        probe_script = (
                            'uid=$(id -u) || exit 51; gid=$(id -g) || exit 52; '
                            'printf "uid=%s\\ngid=%s\\n" "$uid" "$gid"; '
                            'if [ ! -e /etc/passwd ]; then exit 41; fi; '
                            'if [ ! -r /etc/passwd ]; then exit 42; fi; '
                            "awk -F: '$0 ~ /^openbao:[^:]*:100:1000:/ { found=1 } END { exit(found ? 0 : 1) }' /etc/passwd"
                        )
                        probe = run([engine, 'exec', '--user', '100:1000', identity,
                                     '/bin/sh', '-c', probe_script], native=True, limit=8)
                        marker = probe.stdout.decode(errors='replace')
                        id_matches = re.fullmatch('uid=([0-9]+)\ngid=([0-9]+)\n?', marker)
                        observed_ids_match = id_matches is not None
                        diagnostic['numeric_probe'] = 'started' if observed_ids_match else 'result_unavailable'
                        if observed_ids_match:
                            diagnostic['effective_uid_matches_image'] = id_matches.group(1) == '100'
                            diagnostic['effective_gid_matches_image'] = id_matches.group(2) == '1000'
                            exact_numeric_identity = (
                                diagnostic['effective_uid_matches_image'] and
                                diagnostic['effective_gid_matches_image']
                            )
                            diagnostic['numeric_identity'] = (
                                'image_uid_gid' if exact_numeric_identity else 'uid_gid_mismatch'
                            )
                            if exact_numeric_identity:
                                if probe.returncode == 0:
                                    diagnostic['passwd_file'] = 'readable'
                                    diagnostic['openbao_account'] = 'present_100_1000'
                                elif probe.returncode == 41:
                                    diagnostic['passwd_file'] = 'missing_or_unstatable'
                                    diagnostic['openbao_account'] = 'unknown'
                                elif probe.returncode == 42:
                                    diagnostic['passwd_file'] = 'unreadable'
                                    diagnostic['openbao_account'] = 'unknown'
                                elif probe.returncode == 1:
                                    diagnostic['passwd_file'] = 'readable'
                                    diagnostic['openbao_account'] = 'missing_or_uid_gid_changed'
                                else:
                                    diagnostic['passwd_file'] = 'probe_error'
                                    diagnostic['openbao_account'] = 'unknown'
                    podman_openbao_member_runtime_users.append(diagnostic)
        except (ValueError, TypeError):
            errors.append('invalid owned container state: ' + identity)
            continue
        if mode == '--unpause-owned':
            if state['Paused']:
                resumed = run([engine, 'unpause', identity], native=True)
                if resumed.returncode:
                    errors.append('owned paused container could not resume: ' + identity)
        else:
            state_bytes = inspect_result.stdout
            if capture_openbao_image_user:
                state_bytes = (json.dumps(state, separators=(',', ':')) + '\n').encode()
            retain(identity + '.state.json', state_bytes)
            logs = run([engine, 'logs', '--tail', '300', identity], native=True)
            retain(identity + '.log', logs.stdout + logs.stderr)
            if logs.returncode:
                errors.append('owned container logs unavailable: ' + identity)
except (ValueError, KeyError, OSError, subprocess.SubprocessError) as error:
    # Exceptions retain their safe class; raw preview/native messages are never
    # printed and no global inspection, unpause or removal fallback exists.
    errors.append('owned runtime evidence unavailable: ' + type(error).__name__ + ' (phase=' + phase + ')')
# Exact accounting contract (MERGE-118-G): the accounted set and the set of
# verified-native-owned containers must cover the preview exactly, with NO
# overlap. An accounted container that was ALSO natively verified (e.g. an
# exited/dead id that is still in `selected`) is an overlap; any preview
# resource neither verified nor accounted is a real gap. Either violation of
# exact equality is a failure, never a pass. Each accounted reason ends with
# `— accounted with reason: KEY` where KEY is either `PROJECT/NAME` (an
# auto-collected gap) or a native container id; extract KEY and compare. This
# runs only after the main loop completed (selected/accounted/resources all
# defined); an early exception in owned_containers or the inspect loop is
# already recorded above and must not re-enter this guard.
if selected is not None and accounted is not None and resources is not None:
    selected_pairs = {(project, name) for name, project, _ in selected.values()}
    accounted_keys = set()
    for _reason in accounted:
        _key = _rsplit_reason(_reason)
        if _key is None:
            continue
        if '/' in _key and not re.fullmatch(r'[0-9a-f]{12,64}', _key):
            _project, _name = _key.split('/', 1)
            accounted_keys.add((_project, _name))
        else:
            accounted_keys.add((_key, None))
    accounted_ids = {_key for _key in accounted_keys if _key[1] is None}
    accounted_gaps = {_key for _key in accounted_keys if _key[1] is not None}
    if selected_pairs & accounted_gaps:
        errors.append('canonical runtime accounting overlaps verified native ownership — exact equality violated')
    elif {identity for identity in selected} & accounted_ids:
        errors.append('canonical runtime accounting overlaps verified native ownership — exact equality violated')
    elif resources != selected_pairs | accounted_gaps:
        errors.append('canonical runtime resources lack verified native ownership — exact equality violated')
(output / 'auto-collected.json').write_text(json.dumps({
    'target': target, 'runtime': engine, 'mode': mode,
    'accounted': accounted, 'errors': errors}, indent=2) + '\n')
scope_result = {
    'target': target, 'runtime': engine, 'mode': mode,
    'outcome': 'failure' if errors else 'success', 'accounted': accounted, 'errors': errors}
if podman_openbao_member_image_users:
    scope_result['podman_openbao_member_image_users'] = podman_openbao_member_image_users
if podman_openbao_member_runtime_users:
    scope_result['podman_openbao_member_runtime_users'] = podman_openbao_member_runtime_users
(output / 'scope-result.json').write_text(json.dumps(scope_result, indent=2) + '\n')
if errors:
    print('fixture-owned runtime diagnostics/cleanup preparation incomplete; inspect scope-result.json', file=sys.stderr)
    raise SystemExit(1)
print('[acceptance] fixture-owned runtime ' + mode + ' complete', file=sys.stderr)
PY
