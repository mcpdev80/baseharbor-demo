"""Exercise the shared deployment using two separately enrolled workstations."""

import concurrent.futures
import fcntl
import http.client
import json
import os
import re
import runpy
import secrets
import shutil
import ssl
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urlencode

from client import Workstation, WorkstationCommandError, issue_invitation


APP = 'team-authority-app'
ENVIRONMENT = 'dev'
APPLY_OPERATION = 'app.up'
WORKLOAD = '''services:
  api:
    image: docker.io/library/python:3.13-alpine
    user: "1000:1000"
    read_only: true
    cap_drop: [ALL]
    security_opt: [no-new-privileges:true]
    tmpfs: [/tmp]
    command: [sh, -ec, "mkdir -p /tmp/www; printf VERSION >/tmp/www/index.html; exec python -m http.server 8080 --directory /tmp/www"]
    healthcheck:
      test: [CMD, python, -c, "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/')"]
      interval: 1s
      timeout: 2s
      retries: 30
'''


def checked(result, operation):
    if result['state'] != 'succeeded':
        code = (result.get('error') or {}).get('code', 'unknown')
        raise RuntimeError(f'{operation} did not succeed ({code})')
    return result['result']


def write_source(device, version):
    (device.checkout / 'compose.yaml').write_text(WORKLOAD.replace('VERSION', version))


def prepare_candidate(device):
    process = subprocess.run([device.binary, '--no-input', 'app', 'up', '--json'], env=device.environment,
                             cwd=device.checkout, capture_output=True, timeout=120)
    lines = process.stderr.strip().splitlines()
    if process.returncode and lines:
        try:
            error = json.loads(lines[-1])['error']
        except (ValueError, KeyError, TypeError):
            error = {}
        exact = re.search(r'--confirm-candidate ([0-9a-f]{64})$', error.get('next', ''))
        if error.get('code') == 'approval_required' and error.get('cause') == 'candidate_confirmation_required' and exact:
            return exact[1]
        raise RuntimeError(f"Expected a candidate challenge, got {error.get('code', 'unknown')}/{error.get('cause', 'unknown')}")
    raise RuntimeError('Expected an exact candidate challenge before mutation')


def attachment(device, app_id, request_key):
    request = {'application_id': app_id, 'application': APP, 'environment': ENVIRONMENT}
    execution = device.execute('app.attach.inspect', app_id, ENVIRONMENT, request, request_key)
    result = checked(execution, 'checkout attachment')
    if any(result.get(key) != value for key, value in request.items()) or not result.get('revision'):
        raise RuntimeError('Core returned a different application identity or no revision')
    return execution['actor']['subject'], result


def current_snapshot(device):
    query = urlencode({'application': APP, 'environment': ENVIRONMENT, 'target': device.target})
    code, body = device.request('GET', '/api/v1/machine/source-transfers?' + query)
    if code != 200 or not body.get('digest'):
        raise RuntimeError('Core has no verified source snapshot for the team application')
    return body['digest']


def enroll(binary, root, target, stations=('team-alpha', 'team-beta')):
    core = root / 'core'
    core.mkdir(mode=0o700)
    devices = []
    for station in stations:
        invitation = root / f'{station}.invitation.json'
        issue_invitation(binary, core, target, station, invitation)
        devices.append(Workstation(binary, root / station, 'team-core', invitation))
    first, peer = devices
    if first.installation != peer.installation or first.tenant != peer.tenant or first.target != peer.target:
        raise RuntimeError('The two workstations did not enroll to the same canonical Core and Target')
    return first, peer


def first_deployment(first, peer):
    manifest = f'version: 1\napp:\n  name: {APP}\n  environment: {ENVIRONMENT}\nworkload:\n  components:\n    - api\n'
    (first.checkout / 'baseharbor.yaml').write_text(manifest)
    write_source(first, 'first')
    first.cli('app', 'setup', 'init')
    args = ('app', 'up', '--confirm-candidate', prepare_candidate(first), '--json')
    tight_memory = False
    try:
        first.cli(*args)
    except WorkstationCommandError as error:
        if error.payload.get('code') != 'approval_required' or error.payload.get('cause') != 'host_memory_tight':
            raise
        # A previous exact candidate was confirmed separately. Permit this
        # small fixture on TIGHT hosts after Core reports that specific state.
        first.cli(*args, '--skip-memory-preflight')
        tight_memory = True
    status = json.loads(first.cli('app', 'status', APP, '--environment', ENVIRONMENT, '--json'))
    deployment = status['deployment_id']
    if not status['ready'] or not deployment:
        raise RuntimeError('The first deployment did not become ready with a stable identity')
    actor_a, owner_result = attachment(first, status['application_id'], 'first-attachment')
    actor_b, peer_result = attachment(peer, status['application_id'], 'peer-attachment')
    if actor_a == actor_b or owner_result != peer_result or any(peer.checkout.iterdir()):
        raise RuntimeError('The second checkout did not independently observe the canonical revision')
    return status['application_id'], deployment, owner_result['revision'], tight_memory


def prepare_mutation(first, peer, app_id, original_revision, tight_memory):
    attempt = secrets.token_hex(6)
    write_source(first, 'stale-' + attempt)
    stale = prepare_candidate(first)
    write_source(first, 'current-' + attempt)
    current = prepare_candidate(first)
    if stale == current:
        raise RuntimeError('The source change did not invalidate candidate approval')
    snapshot = current_snapshot(first)
    base = {'source_snapshot_digest': snapshot, 'skip_memory_preflight': tight_memory}
    rejected = first.execute(APPLY_OPERATION, APP, ENVIRONMENT, dict(base, confirm_candidate=stale), 'stale-approval-' + attempt)
    error = rejected.get('error') or {}
    if (rejected['state'] != 'failed' or 'candidate confirmation no longer matches the current submission' not in error.get('message', '')
            or attachment(peer, app_id, 'revision-after-stale-' + attempt)[1]['revision'] != original_revision):
        raise RuntimeError('Stale approval did not fail before applying an altered source')
    return dict(base, confirm_candidate=current)


def race_deployment(first, peer, deployment, app_id, original_revision, arguments):
    state = Path(os.environ.get('BASEHARBOR_STATE_DIR') or (Path(os.environ['XDG_DATA_HOME']) / 'baseharbor'))
    target_root = state / 'targets' / first.target
    lock_path = target_root / '.installation.lock'
    if not lock_path.is_file() or lock_path.is_symlink() or not (target_root / 'deployments' / deployment).is_dir():
        raise RuntimeError('Expected the verified deployment’s owning Target and lifecycle lock')
    enrolled = [first, peer]
    admitted = [threading.Event() for _ in enrolled]
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool, lock_path.open('r+') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        jobs = []
        try:
            for index, device in enumerate(enrolled):
                jobs.append(pool.submit(device.execute, APPLY_OPERATION, APP, ENVIRONMENT, arguments,
                                        f'concurrent-{index}',
                                        after_admission=lambda _path, event=admitted[index]: event.set()))
            if not all(event.wait(timeout=5) for event in admitted):
                raise RuntimeError('Both authenticated mutation requests must reach the Core concurrently')
            if attachment(peer, app_id, 'revision-while-locked')[1]['revision'] != original_revision:
                raise RuntimeError('Core changed the deployment while its lifecycle lock was held')
            if any(job.done() for job in jobs):
                raise RuntimeError('A concurrent mutation returned before the lifecycle lock was released')
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
        results = [job.result(timeout=120) for job in jobs]
    successful = [result for result in results if result['state'] == 'succeeded']
    if not successful or any(
        result['state'] not in ('succeeded', 'failed') or (
            result['state'] == 'failed' and
            'acquisition deadline of 15s exceeded while the target owner was busy'
            not in (result.get('error') or {}).get('message', '')
        ) for result in results
    ):
        raise RuntimeError('The concurrent requests did not converge or refuse bounded lock contention')
    if results[0]['execution_id'] == results[1]['execution_id']:
        raise RuntimeError('The two clients did not submit independent mutations')
    observed = attachment(peer, app_id, 'revision-after-race')[1]['revision']
    if observed == original_revision or observed != attachment(first, app_id, 'owner-revision-after-race')[1]['revision']:
        raise RuntimeError('After concurrent requests the two clients do not see one updated revision')
    return observed


def restart_management(target):
    unit = f'baseharbor-core-{target}.service'

    def property_value(name):
        return subprocess.check_output(['systemctl', '--user', 'show', unit, '--property', name, '--value'],
                                       text=True, timeout=15).strip()

    if property_value('Description') != f'BaseHarbor owned Core LAN HTTPS ({target})':
        raise RuntimeError('Management service does not identify this fixture Target')
    old_pid = property_value('MainPID')
    subprocess.run(['systemctl', '--user', 'restart', unit], check=True, timeout=45)
    fresh_pid = property_value('MainPID')
    if not old_pid.isdecimal() or not fresh_pid.isdecimal() or fresh_pid in ('0', old_pid):
        raise RuntimeError('The exact fixture management process did not restart')


def response_loss_and_replay(first, peer, app_id, previous_revision, target, tight_memory):
    attempt = 'response-loss-' + secrets.token_hex(6)
    write_source(first, attempt)
    consent = prepare_candidate(first)
    arguments = {'source_snapshot_digest': current_snapshot(first), 'confirm_candidate': consent,
                 'skip_memory_preflight': tight_memory}
    location = first.execute(APPLY_OPERATION, APP, ENVIRONMENT, arguments, attempt, lose_receipt=True,
                             after_admission=first.wait_for_execution)
    status, original = first.request('GET', location)
    if status != 200 or original['state'] != 'succeeded' or not original.get('finished_at'):
        raise RuntimeError('The original mutation did not reach a durable terminal result')
    applied_revision = attachment(peer, app_id, attempt + '-before-restart')[1]['revision']
    if applied_revision == previous_revision:
        raise RuntimeError('The original execution did not advance the applied revision')
    restart_management(target)
    deadline = time.monotonic() + 30
    while True:
        try:
            code, identity = peer.request('GET', '/api/v1/management/installation')
            if code == 200 and identity['installation_id'] == peer.installation:
                break
        except (ConnectionError, ssl.SSLError):
            pass
        if time.monotonic() >= deadline:
            raise TimeoutError('The original Core did not return after management restart')
        time.sleep(0.5)
    recovered = Workstation(first.binary, first.root, first.alias)
    replay = recovered.execute(APPLY_OPERATION, APP, ENVIRONMENT, arguments, attempt)
    receipt_fields = ('execution_id', 'operation_id', 'actor', 'context', 'state', 'started_at', 'finished_at')
    if any(replay[field] != original[field] for field in receipt_fields):
        raise RuntimeError('The lost-response retry did not return the same durable execution')
    revision = attachment(peer, app_id, attempt + '-after-restart')[1]['revision']
    if revision != applied_revision or revision != attachment(recovered, app_id, attempt + '-owner')[1]['revision']:
        raise RuntimeError('The applied revision did not survive management restart')
    return revision


def secret_privacy_and_revocation(binary, core, first, peer, app_id, revision, station='team-alpha'):
    state = Path(os.environ.get('BASEHARBOR_STATE_DIR') or (Path(os.environ['XDG_DATA_HOME']) / 'baseharbor'))
    key_path = state / 'targets' / first.target / 'runtime/providers/openbao/runtime/server-key.pem'
    if key_path.is_symlink() or not key_path.is_file():
        raise RuntimeError('The Core did not provision the private Target service key')
    key_body = key_path.read_bytes().splitlines()
    if not key_body or b'PRIVATE KEY' not in key_body[0]:
        raise RuntimeError('Expected the Core-owned private service key')
    private_key_fragment = next((line for line in key_body[1:-1] if len(line) >= 48), None)
    if private_key_fragment is None:
        raise RuntimeError('The private key has no suitable nonpublic witness')
    for index, device in enumerate((first, peer)):
        app_status = checked(device.execute('app.status', APP, ENVIRONMENT, {}, f'private-status-{index}'), 'application status')
        app_list = checked(device.execute('app.list', '', ENVIRONMENT, {}, f'private-list-{index}'), 'application inventory')
        observations = [json.dumps(app_status).encode(), json.dumps(app_list).encode(),
                        json.dumps(attachment(device, app_id, 'private-read-' + str(index))).encode()]
        if any(private_key_fragment in observed for observed in observations):
            raise RuntimeError('The Core disclosed its private secret to a workstation')
        for path in device.checkout.parent.rglob('*'):
            if path.is_file() and not path.is_symlink() and path.stat().st_size <= 1024 * 1024:
                if private_key_fragment in path.read_bytes():
                    raise RuntimeError('The Core secret was persisted in a workstation home')
    subprocess.run([binary, '--no-input', 'access', 'workstation', 'revoke', station, '--yes'],
                   capture_output=True, check=True, timeout=60, cwd=core)
    try:
        status, _ = first.request('GET', '/api/v1/management/installation')
    except ssl.SSLError:
        status = 403
    if status not in (401, 403):
        raise RuntimeError('The revoked workstation still reaches its owning Core')
    if attachment(peer, app_id, 'peer-after-revocation')[1]['revision'] != revision:
        raise RuntimeError('Revoking one device changed its peer’s access or revision')


def destroy_core(device, fixture):
    status, core = device.request('GET', '/api/v1/management/installation')
    if status != 200 or core['installation_id'] != device.installation or core['tenant_id'] != device.tenant:
        raise RuntimeError('Cleanup is restricted to the enrolled fixture Core')
    subject = {'target': device.target, 'environment': ENVIRONMENT}
    request = {'operation_id': 'platform.destroy', 'context': subject, 'wait_for_terminal': True,
               'input': {'approval': False}}
    status, preview = device.request('POST', '/api/v1/machine/executions', request, 'team-cleanup-preview')
    if status != 200:
        raise RuntimeError(f'Cleanup preview returned HTTP {status}')
    report = checked(preview, 'fixture teardown preview')
    if not report['all'] or not report['preview'] or report['destroyed']:
        raise RuntimeError('Cleanup preview did not describe the fixture installation')
    plan = report['provider_change_plan']
    owner = plan['scope']['owner']
    targets = {entry['target'] for entry in plan['scope']['targets']}
    resources = {entry['target'] for entry in report['resources']}
    reference = Path(owner['reference']).resolve()
    if (owner['owner'] != 'installation.destroy' or owner['subject'] != 'installation.destroy'
            or not reference.is_relative_to(fixture.resolve(strict=True)) or not resources
            or (targets | resources) != {device.target}):
        raise RuntimeError('Cleanup preview includes authority outside this isolated fixture')
    script = Path(os.environ['DEMO_ROOT']) / 'tests' / 'fixture-consent.py'
    consent = runpy.run_path(str(script))['consent_for_plan'](plan['scope'])
    state = Path(os.environ.get('BASEHARBOR_STATE_DIR') or (Path(os.environ['XDG_DATA_HOME']) / 'baseharbor'))
    if fixture != Path(os.environ['BASEHARBOR_DEMO_FIXTURE']):
        state = fixture / 'state'
    native_names = {
        kind: {entry['name'] for entry in report['resources'] if entry['kind'] == kind}
        for kind in ('container', 'network', 'volume')
    }
    if (not native_names['container'] or not state.is_relative_to(fixture.resolve(strict=True))
            or not state.is_dir() or state.is_symlink() or not preview.get('execution_id')):
        raise RuntimeError('Fixture teardown lacks scoped state or native container identities')
    request['input'] = {'approval': True, 'provider_change_consent': consent}
    try:
        status, terminal = device.request('POST', '/api/v1/machine/executions', request,
                                          'team-cleanup-complete', timeout=480)
    except (ConnectionResetError, ssl.SSLError, http.client.RemoteDisconnected):
        # The authenticated terminal route may dismantle its own transport.
        # Verify the exact preflight state and native inventory independently.
        proof = 'verified-native-removal-after-disconnect'
    else:
        if status != 200 or terminal['operation_id'] != 'platform.destroy':
            raise RuntimeError(f'Fixture teardown returned HTTP {status}')
        removed = checked(terminal, 'fixture teardown')
        if not removed['all'] or removed['preview'] or not removed['destroyed']:
            raise RuntimeError('Fixture teardown returned an inconsistent terminal response')
        proof = 'terminal-response-and-native-removal'
    runtime = os.environ['BASEHARBOR_TEST_RUNTIME']
    native_environment = dict(os.environ)
    if runtime == 'podman':
        for key in ('XDG_CONFIG_HOME', 'XDG_DATA_HOME'):
            native_environment.pop(key, None)
    if state.exists() or state.is_symlink():
        raise RuntimeError('The fixture Core state remained after teardown')
    for kind, names in native_names.items():
        if not names:
            continue
        arguments = ['--all'] if kind == 'container' else []
        pattern = '{{.Names}}' if kind == 'container' else '{{.Name}}'
        live = subprocess.check_output([runtime, kind, 'ls', *arguments, '--format', pattern],
                                       text=True, env=native_environment, timeout=30)
        if not names.isdisjoint(live.splitlines()):
            raise RuntimeError(f'Fixture teardown left verified native {kind} resources')
    return {'installation_id': device.installation, 'target': device.target,
            'preview_execution_id': preview['execution_id'], 'verification': proof}


def remove_owned_management(target):
    unit = f'baseharbor-core-{target}.service'
    path = Path.home() / '.config' / 'systemd' / 'user' / unit
    if not path.exists():
        return
    description = f'Description=BaseHarbor owned Core LAN HTTPS ({target})'
    if path.is_symlink() or description not in path.read_text().splitlines():
        raise RuntimeError('Refusing to remove a management unit outside the fixture')
    subprocess.run(['systemctl', '--user', 'disable', '--now', unit], check=True, timeout=30)
    path.unlink()
    subprocess.run(['systemctl', '--user', 'daemon-reload'], check=True, timeout=30)


def verify_foreign_alias(binary, root, target, original, original_app):
    first_receipt = destroy_core(original, Path(os.environ['BASEHARBOR_DEMO_FIXTURE']))
    remove_owned_management(target)
    foreign = root / 'second-installation'
    foreign.mkdir(mode=0o700)
    artifacts = Path(os.environ['ARTIFACT_DIR']) / 'second-core'
    artifacts.mkdir()
    environment = dict(os.environ, XDG_CONFIG_HOME=str(foreign / 'config'),
                       XDG_DATA_HOME=str(foreign / 'data'), XDG_CACHE_HOME=str(foreign / 'cache'),
                       BASEHARBOR_STATE_DIR=str(foreign / 'state'),
                       BASEHARBOR_DEMO_FIXTURE=str(foreign), ARTIFACT_DIR=str(artifacts))
    runtime = environment['BASEHARBOR_TEST_RUNTIME']
    bootstrap = Path(environment['DEMO_ROOT']) / 'tests' / 'core-bootstrap.sh'
    enrolled = None
    second_receipt = None
    try:
        subprocess.run([binary, 'target', 'new', target, '--runtime-provider', runtime, '--access', f'local-{runtime}',
                        '--reference', 'local', '--scope', 'default', '--default'],
                       env=environment, cwd=foreign, capture_output=True, check=True, timeout=45)
        subprocess.run(['bash', str(bootstrap)], env=environment, cwd=foreign,
                       capture_output=True, check=True, timeout=300)
        invitation = foreign / 'foreign.invitation.json'
        issue_invitation(binary, foreign, target, 'team-gamma', invitation, environment)
        enrolled = Workstation(binary, foreign / 'workstation', 'team-core', invitation)
        if original.target != enrolled.target or original.installation == enrolled.installation:
            raise RuntimeError('Second fixture did not create an independent Core with the same Target alias')
        connection = http.client.HTTPSConnection(enrolled.origin.hostname, enrolled.origin.port,
                                                  context=original.tls_for_core(enrolled.trust), timeout=15)
        try:
            connection.request('GET', '/api/v1/management/installation')
            denied = connection.getresponse().status in (401, 403)
        except ssl.SSLError:
            denied = True
        finally:
            connection.close()
        if not denied or enrolled.request('GET', '/api/v1/management/installation')[0] != 200:
            raise RuntimeError('The second Core did not distinguish its own device from a foreign equal-alias device')
        request = {
            'operation_id': 'app.attach.inspect',
            'context': {'application': original_app, 'environment': ENVIRONMENT, 'target': enrolled.target},
            'input': {'application_id': original_app, 'application': APP, 'environment': ENVIRONMENT},
        }
        status, execution = enrolled.request('POST', '/api/v1/machine/executions', request, 'foreign-application')
        if status == 202:
            execution = enrolled.wait_for_execution('/api/v1/machine/executions/' + execution['execution_id'])
            denied = execution['state'] == 'failed' and not execution.get('result')
        else:
            denied = status in (403, 404) and not (execution or {}).get('result')
        if not denied:
            raise RuntimeError('A workstation attached to an application owned by a different installation')
    finally:
        try:
            if enrolled is not None:
                second_receipt = destroy_core(enrolled, foreign)
        finally:
            remove_owned_management(target)
    if second_receipt is None:
        raise RuntimeError('Second fixture lacks its completed teardown receipt')
    return [first_receipt, second_receipt]


def main():
    binary = os.environ['BAHA']
    target = os.environ['BASEHARBOR_TARGET']
    fixture = Path(os.environ['BASEHARBOR_DEMO_FIXTURE'])
    root = Path(tempfile.mkdtemp(prefix='team-clients-', dir=fixture))
    first, peer = enroll(binary, root, target)
    app_id, deployment, revision, tight_memory = first_deployment(first, peer)
    print('Independent workstations observed one Core application and applied revision.')
    arguments = prepare_mutation(first, peer, app_id, revision, tight_memory)
    revision = race_deployment(first, peer, deployment, app_id, revision, arguments)
    print('Core rejected stale consent and serialized concurrent mutations.')
    revision = response_loss_and_replay(first, peer, app_id, revision, target, tight_memory)
    print('Replay after management restart recovered the same execution and revision.')
    secret_privacy_and_revocation(binary, root / 'core', first, peer, app_id, revision)
    print('The private key stayed on Core and revocation preserved the peer’s access.')
    receipts = verify_foreign_alias(binary, root, target, peer, app_id)
    print('The equal-alias installation denied the foreign identity and application.')
    path = fixture / 'team-authority-cleanup.json'
    with path.open('x') as output:
        json.dump(receipts, output)
    shutil.rmtree(root)


if __name__ == '__main__':
    main()
