"""Private fixture clients using the normal enrollment and HTTPS transports."""

import errno
import hashlib
import http.client
import json
import os
import pty
import secrets
import select
import ssl
import subprocess
import time
from pathlib import Path
from urllib.parse import quote, urlsplit


def issue_invitation(binary, core_root, target, station, invitation):
    args = [binary, 'onboard', '--invite', '--target', target, '--name', station,
            '--login', station, '--email', f'{station}@example.invalid',
            '--station', station, '--certificate-ttl', '1d', '--output', str(invitation)]
    master, terminal = pty.openpty()
    password = secrets.token_urlsafe(24).encode() + b'\n'
    prompts = iter((b'Initial password (hidden):', b'Confirm initial password:'))
    prompt = next(prompts)
    output = b''
    deadline = time.monotonic() + 120
    process = None
    try:
        process = subprocess.Popen(args, stdin=terminal, stdout=terminal,
                                   stderr=terminal, cwd=core_root)
        os.close(terminal)
        terminal = None
        while process.poll() is None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('Core did not issue the workstation invitation')
            readable, _, _ = select.select([master], [], [], min(1, remaining))
            if not readable:
                continue
            try:
                chunk = os.read(master, 8192)
            except OSError as error:
                if error.errno == errno.EIO:
                    break
                raise
            if not chunk:
                break
            output += chunk
            if prompt and prompt in output:
                output = output.split(prompt, 1)[1]
                os.write(master, password)
                prompt = next(prompts, None)
            output = output[-8192:]
        if process.wait(timeout=5) or prompt or not invitation.is_file():
            raise RuntimeError(f'Core did not create an invitation for {station}')
        if invitation.stat().st_mode & 0o077:
            raise RuntimeError('Workstation invitation permissions are too broad')
    finally:
        if process is not None and process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        os.close(master)
        if terminal is not None:
            os.close(terminal)


class Workstation:
    def __init__(self, binary, root, alias, invitation):
        root.mkdir(mode=0o700)
        self.checkout = root / 'checkout'
        self.checkout.mkdir(mode=0o700)
        self.environment = dict(os.environ, HOME=str(root), XDG_CONFIG_HOME=str(root / 'config'),
                                XDG_DATA_HOME=str(root / 'data'), XDG_CACHE_HOME=str(root / 'cache'),
                                BASEHARBOR_STATE_DIR=str(root / 'state'))
        for key in ('BASEHARBOR_TARGET', 'BASEHARBOR_CONNECTION_PROFILE', 'BASEHARBOR_DEMO_OPERATOR_GATE'):
            self.environment.pop(key, None)
        self.binary = binary
        self.cli('onboard', '--import', str(invitation), '--target-name', alias,
                 '--skip-host-trust', '--skip-hosts')
        self.environment['BASEHARBOR_TARGET'] = alias
        profile_path = root / 'state' / 'remote-connections' / alias / 'profile.json'
        profile = json.loads(profile_path.read_text())
        target, = profile['targets']
        if target['name'] != alias:
            raise RuntimeError('Enrollment did not bind the requested workstation Target')
        self.installation = profile['core']['installation_id']
        self.tenant = target['tenant_id']
        self.target = target.get('core_target') or target['name']
        self.origin = urlsplit(profile['core']['url'])
        if (self.origin.scheme != 'https' or not self.origin.hostname or self.origin.username
                or self.origin.path not in ('', '/') or self.origin.query or self.origin.fragment):
            raise RuntimeError('Workstation enrollment did not record an HTTPS origin')
        ca = profile['trust']['ca_pem']
        if hashlib.sha256(ca.encode()).hexdigest() != profile['trust']['sha256']:
            raise RuntimeError('Workstation enrollment did not preserve the Core CA pin')
        self.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        self.tls.minimum_version = ssl.TLSVersion.TLSv1_3
        self.tls.load_verify_locations(cadata=ca)
        identity = Path(profile['device']['identity_dir']).resolve(strict=True)
        if not identity.is_relative_to(root.resolve(strict=True)):
            raise RuntimeError('Workstation certificate material escaped its private home')
        self.tls.load_cert_chain(identity / 'certificate.pem', identity / 'private-key.pem')
        status, observed = self.request('GET', '/api/v1/management/installation')
        if (status != 200 or observed['installation_id'] != self.installation
                or observed['tenant_id'] != self.tenant):
            raise RuntimeError('The enrolled certificate did not authenticate to its owning Core')

    def cli(self, *args):
        result = subprocess.run([self.binary, '--no-input', *args], env=self.environment,
                                cwd=self.checkout, capture_output=True, timeout=120)
        if result.returncode:
            raise RuntimeError(f'Workstation command {args[0]} failed with exit {result.returncode}')
        return result.stdout

    def request(self, method, path, input_body=None, idempotency_key=None, lose_receipt=False):
        connection = http.client.HTTPSConnection(self.origin.hostname, self.origin.port,
                                                 context=self.tls, timeout=120)
        headers = {'Accept': 'application/json'}
        body = None
        if input_body is not None:
            headers['Content-Type'] = 'application/json'
            body = json.dumps(input_body).encode()
        if idempotency_key is not None:
            headers['Idempotency-Key'] = idempotency_key
        try:
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            if lose_receipt and response.status == 202:
                return response.status, None
            payload = response.read(1024 * 1024 + 1)
            if len(payload) > 1024 * 1024:
                raise RuntimeError('Core response exceeded the fixture limit')
            return response.status, json.loads(payload) if payload else None
        finally:
            connection.close()

    def execute(self, operation, application, environment, arguments, request_key, lose_receipt=False):
        context = {'application': application, 'environment': environment, 'target': self.target}
        request = {'operation_id': operation, 'context': context, 'input': arguments}
        status, execution = self.request('POST', '/api/v1/machine/executions', request, request_key,
                                         lose_receipt=lose_receipt)
        if status != 202:
            raise RuntimeError(f'Core refused {operation} admission with HTTP {status}')
        if lose_receipt:
            return None
        execution_id = execution['execution_id']
        deadline = time.monotonic() + 120
        while execution['state'] in ('pending', 'running'):
            if time.monotonic() >= deadline:
                raise TimeoutError(f'Core did not complete {operation}')
            time.sleep(0.5)
            path = '/api/v1/machine/executions/' + quote(execution_id, safe='')
            status, execution = self.request('GET', path)
            if status != 200:
                raise RuntimeError(f'Core refused {operation} result with HTTP {status}')
        if (execution['execution_id'] != execution_id or execution['operation_id'] != operation
                or execution['context'] != context or not execution['actor']['subject']
                or execution['state'] not in ('succeeded', 'failed', 'cancelled')):
            raise RuntimeError(f'Core returned an inconsistent {operation} execution')
        return execution
