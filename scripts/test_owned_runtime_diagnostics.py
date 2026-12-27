"""Execute the actual scoped shell helper against a hostile native inventory."""
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
OWN = 'a' * 64
FOREIGN = 'b' * 64
CONFLICT = 'c' * 64
UNLISTED = 'd' * 64


class FullDestroyReceiptTests(unittest.TestCase):
    def test_only_canonical_untracked_host_ca_is_allowed_to_remain(self):
        source = (ROOT / 'tests/full-destroy/run.sh').read_text()
        receipt_check = source.split('jq -e --arg target', 1)[1]
        receipt_check = receipt_check.split("'\n", 1)[1].split("\n' ", 1)[0]
        anchor = '/usr/local/share/ca-certificates/baseharbor-3363a99a89c3a822.crt'
        preserved = {'status': 'PRESERVED', 'resource': 'host-CA-untracked',
                     'detail': anchor + ' (ownership not verified)'}
        for expected, row in (
                (True, preserved),
                (True, dict(preserved, detail='/etc/pki/ca-trust/source/anchors/baseharbor-3363a99a89c3a822.pem (ownership not verified)')),
                (False, dict(preserved, resource='host-CA')),
                (False, dict(preserved, target='fixture')),
                (False, dict(preserved, detail='/tmp/baseharbor-3363a99a89c3a822.crt (ownership not verified)')),
                (False, dict(preserved, detail=preserved['detail'] + '\nextra')),
                (False, dict(preserved, status='SKIPPED'))):
            with self.subTest(row=row):
                result = subprocess.run(
                    ['jq', '-e', '--arg', 'target', 'fixture',
                     '--arg', 'fixture_recovery', '', '--arg', 'recovery_contract', 'preserve',
                     '--argjson', 'fixture_had_recovery', 'false', receipt_check],
                    input=json.dumps({'destroyed': True, 'all': True, 'preview': False,
                                      'results': [{'status': 'REMOVED', 'resource': 'xdg-data'}, row]}),
                    text=True, capture_output=True, check=False,
                )
                self.assertEqual(0 if expected else 1, result.returncode, result.stderr)

FAKE = r'''#!/usr/bin/env python3
import json, os, pathlib, subprocess, sys, time
args=sys.argv[1:]
path=pathlib.Path(os.environ['FAKE_STATE'])
s=json.loads(path.read_text())
with open(os.environ['FAKE_CALLS'],'a') as f:
 f.write(json.dumps({'program':pathlib.Path(sys.argv[0]).name,'args':args,
                     'xdg_present':'XDG_DATA_HOME' in os.environ})+'\n')
if pathlib.Path(sys.argv[0]).name=='baha':
 if '--yes' in args:
  print('cleanup original failure',file=sys.stderr) if s.get('destroy_error') else None
  sys.exit(s.get('destroy_error',0))
 if args==['platform', 'destroy', '--json']:
  time.sleep(s.get('preview_delay', 0))
  if s.get('preview_hang'):
   child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(120)'])
   pathlib.Path(os.environ['FAKE_STATE']+'.child').write_text(str(child.pid))
   time.sleep(120)
  if s.get('preview_error'):
   print('x509 unavailable token=private-token',file=sys.stderr)
   sys.exit(s.get('preview_error'))
  print(json.dumps(s['preview']))
 else: print(json.dumps({'status':'unavailable','error':'original diagnostic'}))
 sys.exit(0)
if args[:1]==['ps']:
 if s.get('list_error'): sys.exit(4)
 # Deliberately ignore --filter. The caller must authenticate every row.
 for row in s['rows']:
  print('\t'.join(row))
 sys.exit(0)
if args[:1]==['exec']:
 if s.get('probe_error'):
  print('private raw probe failure',file=sys.stderr)
  sys.exit(s['probe_error'])
 sys.stdout.write(s.get('probe_stdout', 'uid=100\ngid=1000\n'))
 sys.exit(s.get('probe_returncode', 0))
identity=args[-1]
if identity not in s['containers']: sys.exit(5)
if args[:1]==['inspect']:
 if s.get('inspect_error'): sys.exit(6)
 if len(args)>2 and args[1]=='--format' and '.ImageDigest' in args[2]:
  print(json.dumps([s['containers'][identity], s['image_id'],
                    s['image_digest'], s['configured_user'],
                    s.get('mounts', []), s.get('userns_mode', '')]))
 else: print(json.dumps(s['containers'][identity]))
elif args[:1]==['logs']:
 print('database readiness failed; token=private-token')
 print('Authorization: Bearer private-auth',file=sys.stderr)
elif args[:1]==['unpause']:
 if s.get('unpause_error'): sys.exit(7)
 s['containers'][identity]['Paused']=False
 path.write_text(json.dumps(s))
else: sys.exit(8)
'''


class OwnedRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)
        self.fixture = self.base / 'fixture'
        self.fixture.mkdir()
        (self.fixture / 'config').mkdir()
        (self.fixture / 'data').mkdir()
        self.artifacts = self.base / 'artifacts'
        self.artifacts.mkdir()
        self.calls = self.base / 'calls.jsonl'
        self.state_file = self.base / 'state.json'
        self.bin = self.base / 'bin'
        self.bin.mkdir()
        for name in ('baha', 'docker', 'podman'):
            path = self.bin / name
            path.write_text(FAKE)
            path.chmod(0o700)
        self.target = 'demo-docker'
        self.project = 'bh-demo-docker-shared'
        self.state = {
            'preview': {'all': True, 'preview': True, 'destroyed': False, 'resources': [
                {'target': self.target, 'project': self.project, 'kind': 'container',
                 'name': self.project + '-postgres-1'},
                {'target': 'foreign-target', 'project': 'foreign-project', 'kind': 'container',
                 'name': 'bh-demo-docker-foreign-1'}]},
            'rows': [
                [OWN, self.project + '-postgres-1', self.project, '', 'postgres', ''],
                [FOREIGN, 'bh-demo-docker-foreign-1', 'foreign-project', '', 'postgres', ''],
                [CONFLICT, self.project + '-postgres-1', self.project, 'foreign-project', 'postgres', ''],
                [UNLISTED, self.project + '-unknown-1', self.project, '', 'unknown', '']],
            'containers': {identity: {'Paused': True, 'Running': True}
                           for identity in (OWN, FOREIGN, CONFLICT, UNLISTED)}}
        self.env = dict(os.environ, DEMO_ROOT=str(ROOT), BASEHARBOR_DEMO_FIXTURE=str(self.fixture),
                        ARTIFACT_DIR=str(self.artifacts), XDG_CONFIG_HOME=str(self.fixture / 'config'),
                        XDG_DATA_HOME=str(self.fixture / 'data'), BASEHARBOR_TARGET=self.target,
                        BASEHARBOR_TEST_RUNTIME='docker', BAHA=str(self.bin / 'baha'),
                        FAKE_STATE=str(self.state_file), FAKE_CALLS=str(self.calls),
                        PATH=str(self.bin) + ':' + os.environ['PATH'])

    def save(self):
        self.state_file.write_text(json.dumps(self.state))

    def invoke(self, mode='diagnostics', timeout=10, gate='test'):
        self.save()
        return subprocess.run(['bash', str(ROOT / 'scripts/failure-runtime-diagnostics.sh'), gate, mode],
                              env=self.env, capture_output=True, text=True, timeout=timeout)

    def recorded(self):
        return [json.loads(line) for line in self.calls.read_text().splitlines()]

    def native_actions(self):
        return [row['args'] for row in self.recorded() if row['program'] in ('docker', 'podman')]

    def select_openbao_member(self, *, runtime='podman', service='openbao-member-1'):
        identity = 'e' * 64
        name = self.project + '-' + service
        self.env['BASEHARBOR_TEST_RUNTIME'] = runtime
        self.state['preview']['resources'] = [{
            'target': self.target, 'project': self.project,
            'kind': 'container', 'name': name}]
        self.state['rows'] = [[identity, name, self.project, self.project,
                               service, service]]
        self.state['containers'] = {identity: {'Paused': False, 'Running': True}}
        self.state['image_id'] = '8b664b4dd46db74a327e373f7b9581e39a1447b7d788b9b69f664896683c14d5'
        self.state['image_digest'] = 'sha256:6d2b93856e3fcf7b18ad855a0b51eaba474dc8b79cf554379ea32034797d2acf'
        self.state['configured_user'] = 'openbao'
        self.state['mounts'] = [{'Destination': '/run/baseharbor/openbao/openbao.hcl',
                                 'Source': '/private/host/path/openbao.hcl'}]
        self.state['userns_mode'] = 'keep-id'
        return identity

    def enable_full_destroy_probe_context(self):
        self.env.update({
            'CI': 'true',
            'DEMO_ATOMIC_GATE': '1',
            'GATE': 'full-destroy',
            'BASEHARBOR_DEMO_OPERATOR_TRACE': '1',
        })
        record = self.artifacts / 'failure-full-destroy.txt'
        record.write_text('/tmp/demo/tests/full-destroy/run.sh:28: assertion command failed (exit 1)\n')
        self.env['DEMO_FAILURE_RECORD'] = str(record)
        return record

    def test_podman_owned_openbao_image_user_is_in_scope_result(self):
        identity = self.select_openbao_member()
        result = self.invoke()
        self.assertEqual(0, result.returncode, result.stderr)
        receipt_path = self.artifacts / 'failure-runtime/test/scope-result.json'
        receipt = json.loads(receipt_path.read_text())
        self.assertEqual('success', receipt['outcome'])
        self.assertEqual([{
            'image_id': '8b664b4dd46db74a327e373f7b9581e39a1447b7d788b9b69f664896683c14d5',
            'image_digest': 'sha256:6d2b93856e3fcf7b18ad855a0b51eaba474dc8b79cf554379ea32034797d2acf',
            'configured_user': 'openbao',
        }], receipt['podman_openbao_member_image_users'])
        self.assertEqual([{
            'mount_inventory': 'available',
            'mount_masks_etc': False,
            'mount_masks_passwd': False,
            'userns_mode': 'keep-id',
            'numeric_probe': 'not_requested',
        }], receipt['podman_openbao_member_runtime_users'])
        self.assertFalse(any(path.name.endswith('.openbao-image-user.json')
                             for path in self.artifacts.rglob('*') if path.is_file()))
        inspect = [args for args in self.native_actions() if args[0] == 'inspect']
        self.assertEqual([['inspect', '--format',
                           '[{{json .State}},{{json .Image}},{{json .ImageDigest}},{{json .Config.User}},'
                           '{{json .Mounts}},{{json .HostConfig.UsernsMode}}]',
                           identity]], inspect)
        self.assertFalse(any(args[0] == 'exec' for args in self.native_actions()))
        receipt_text = receipt_path.read_text()
        self.assertNotIn('/private/host/path', receipt_text)
        self.assertNotIn('openbao.hcl', receipt_text)

    def test_exact_podman_openbao_image_allows_only_opt_in_numeric_nonroot_probe(self):
        identity = self.select_openbao_member()
        self.enable_full_destroy_probe_context()
        foreign = 'f' * 64
        self.state['rows'].append([foreign, self.project + '-openbao-member-2',
                                   self.project, self.project,
                                   'openbao-member-2', 'openbao-member-2'])
        self.state['containers'][foreign] = {'Paused': False, 'Running': True}
        self.state['mounts'] = [
            {'Destination': '/etc/passwd', 'Source': '/private/host/passwd'},
            {'Destination': '/run/baseharbor/openbao/ca.pem', 'Source': '/private/host/ca.pem'},
        ]
        self.state['probe_stdout'] = 'uid=100\ngid=1000\n'
        self.state['probe_returncode'] = 1
        result = self.invoke(gate='full-destroy')
        self.assertEqual(0, result.returncode, result.stderr)
        receipt_path = self.artifacts / 'failure-runtime/full-destroy/scope-result.json'
        receipt = json.loads(receipt_path.read_text())
        probe = receipt['podman_openbao_member_runtime_users'][0]
        self.assertEqual({
            'mount_inventory': 'available',
            'mount_masks_etc': False,
            'mount_masks_passwd': True,
            'userns_mode': 'keep-id',
            'numeric_probe': 'started',
            'effective_uid_matches_image': True,
            'effective_gid_matches_image': True,
            'numeric_identity': 'image_uid_gid',
            'passwd_file': 'readable',
            'openbao_account': 'missing_or_uid_gid_changed',
        }, probe)
        execs = [args for args in self.native_actions() if args[0] == 'exec']
        self.assertEqual(1, len(execs))
        self.assertEqual(['exec', '--user', '100:1000', identity], execs[0][:4])
        self.assertNotIn(foreign, execs[0])
        self.assertNotIn('/private/host', receipt_path.read_text())
        self.assertNotIn('private raw probe failure', receipt_path.read_text())

    def test_numeric_probe_discards_raw_exec_error(self):
        self.select_openbao_member()
        self.enable_full_destroy_probe_context()
        self.state['probe_error'] = 70
        result = self.invoke(gate='full-destroy')
        self.assertEqual(0, result.returncode, result.stderr)
        receipt_path = self.artifacts / 'failure-runtime/full-destroy/scope-result.json'
        receipt = json.loads(receipt_path.read_text())
        self.assertEqual('result_unavailable', receipt['podman_openbao_member_runtime_users'][0]['numeric_probe'])
        self.assertNotIn('private raw probe failure', receipt_path.read_text())
        self.assertNotIn('private raw probe failure', result.stdout + result.stderr)

    def test_exact_podman_openbao_mount_over_etc_is_reported_without_source_path(self):
        self.select_openbao_member()
        self.state['mounts'] = [{'Destination': '/etc', 'Source': '/private/host/etc'}]
        result = self.invoke()
        self.assertEqual(0, result.returncode, result.stderr)
        receipt_path = self.artifacts / 'failure-runtime/test/scope-result.json'
        receipt = json.loads(receipt_path.read_text())
        self.assertEqual({
            'mount_inventory': 'available',
            'mount_masks_etc': True,
            'mount_masks_passwd': True,
            'userns_mode': 'keep-id',
            'numeric_probe': 'not_requested',
        }, receipt['podman_openbao_member_runtime_users'][0])
        self.assertNotIn('/private/host', receipt_path.read_text())

    def test_numeric_probe_is_not_run_for_mismatched_image(self):
        identity = self.select_openbao_member()
        self.enable_full_destroy_probe_context()
        self.state['image_id'] = 'sha256:' + '1' * 64
        result = self.invoke(gate='full-destroy')
        self.assertEqual(0, result.returncode, result.stderr)
        actions = self.native_actions()
        self.assertTrue(all(args[-1] == identity for args in actions if args[0] == 'inspect'))
        self.assertFalse(any(args[0] == 'exec' for args in actions))

    def test_numeric_probe_requires_exact_official_failed_full_destroy_capture(self):
        for case in ('ci', 'atomic', 'gate_env', 'trace', 'gate_arg', 'scope',
                     'missing_record', 'record_content', 'cleanup_mode'):
            with self.subTest(case=case):
                identity = self.select_openbao_member()
                record = self.enable_full_destroy_probe_context()
                gate = 'full-destroy'
                mode = 'diagnostics'
                if case == 'ci':
                    self.env['CI'] = 'false'
                elif case == 'atomic':
                    self.env['DEMO_ATOMIC_GATE'] = '0'
                elif case == 'gate_env':
                    self.env['GATE'] = 'cleanup'
                elif case == 'trace':
                    self.env['BASEHARBOR_DEMO_OPERATOR_TRACE'] = '0'
                elif case == 'gate_arg':
                    gate = 'cleanup'
                elif case == 'scope':
                    self.env['DEMO_FAILURE_RECORD'] = str(self.artifacts / 'failure-cleanup.txt')
                    (self.artifacts / 'failure-cleanup.txt').write_text(
                        '/tmp/demo/tests/cleanup/run.sh:28: assertion failed\n')
                elif case == 'missing_record':
                    record.unlink()
                elif case == 'record_content':
                    record.write_text('/tmp/demo/tests/policy/run.sh:28: assertion failed\n')
                elif case == 'cleanup_mode':
                    mode = '--unpause-owned'
                self.calls.unlink(missing_ok=True)
                result = self.invoke(mode=mode, gate=gate)
                self.assertEqual(0, result.returncode, result.stderr)
                self.assertFalse(any(args[0] == 'exec' for args in self.native_actions()))

    def test_numeric_probe_with_uid_gid_mismatch_reports_no_passwd_claim(self):
        self.select_openbao_member()
        self.enable_full_destroy_probe_context()
        self.state['probe_stdout'] = 'uid=101\ngid=1000\n'
        self.state['probe_returncode'] = 0
        result = self.invoke(gate='full-destroy')
        self.assertEqual(0, result.returncode, result.stderr)
        receipt = json.loads((self.artifacts / 'failure-runtime/full-destroy/scope-result.json').read_text())
        probe = receipt['podman_openbao_member_runtime_users'][0]
        self.assertEqual('uid_gid_mismatch', probe['numeric_identity'])
        self.assertFalse(probe['effective_uid_matches_image'])
        self.assertTrue(probe['effective_gid_matches_image'])
        self.assertNotIn('passwd_file', probe)
        self.assertNotIn('openbao_account', probe)

    def test_openbao_image_user_is_omitted_for_docker_and_other_podman_service(self):
        for runtime, service in (('docker', 'openbao-member-1'),
                                 ('podman', 'openbao-member-2')):
            with self.subTest(runtime=runtime, service=service):
                identity = self.select_openbao_member(runtime=runtime, service=service)
                self.calls.unlink(missing_ok=True)
                result = self.invoke()
                self.assertEqual(0, result.returncode, result.stderr)
                receipt = json.loads((self.artifacts / 'failure-runtime/test/scope-result.json').read_text())
                self.assertNotIn('podman_openbao_member_image_users', receipt)
                inspect = [args for args in self.native_actions() if args[0] == 'inspect']
                self.assertEqual([['inspect', '--format', '{{json .State}}', identity]], inspect)

    def handoff_foreign(self, check_error=0, remove_error=0):
        (self.fixture / 'new-edit-foreign.json').write_text('private fake owner receipt')
        self.env['FAKE_FOREIGN_CHECK_ERROR'] = str(check_error)
        self.env['FAKE_FOREIGN_REMOVE_ERROR'] = str(remove_error)
        shim = self.bin / 'python3'
        shim.write_text('#!' + sys.executable + '\n' + r'''
import json, os, pathlib, sys
args=sys.argv[1:]
if args[0].endswith('/tests/data-capabilities/new_edit.py'):
 with open(os.environ['FAKE_CALLS'],'a') as f:
  f.write(json.dumps({'program':'foreign-helper','args':args[1:]})+'\n')
 action=args[1]
 print('foreign sentinel '+action)
 code=os.environ['FAKE_FOREIGN_CHECK_ERROR' if action=='--foreign-check' else 'FAKE_FOREIGN_REMOVE_ERROR']
 sys.exit(int(code))
os.execv(sys.executable,[sys.executable,*args])
''')
        shim.chmod(0o700)

    def test_diagnostics_never_inspect_or_log_foreign_conflicting_or_unlisted_ids(self):
        result = self.invoke()
        self.assertEqual(0, result.returncode, result.stderr)
        actions = self.native_actions()
        self.assertTrue(all('--filter' in args for args in actions if args[0] == 'ps'))
        sensitive = [args for args in actions if args[0] in ('inspect', 'logs', 'unpause')]
        self.assertEqual({'inspect', 'logs'}, {args[0] for args in sensitive})
        self.assertTrue(all(args[-1] == OWN for args in sensitive), sensitive)
        retained = '\n'.join(path.read_text() for path in self.artifacts.rglob('*') if path.is_file())
        self.assertIn('database readiness failed', retained)
        self.assertNotIn('private-token', retained)
        self.assertNotIn('private-auth', retained)
        self.assertNotIn(FOREIGN, retained)

    def test_cleanup_unpauses_only_proven_owned_paused_id_once(self):
        result = self.invoke('--unpause-owned')
        self.assertEqual(0, result.returncode, result.stderr)
        actions = self.native_actions()
        self.assertEqual([['unpause', OWN]], [args for args in actions if args[0] == 'unpause'])
        state = json.loads(self.state_file.read_text())
        self.assertFalse(state['containers'][OWN]['Paused'])
        self.assertTrue(all(state['containers'][identity]['Paused'] for identity in (FOREIGN, CONFLICT, UNLISTED)))
        self.assertFalse(any(args[0] in ('rm', 'logs') for args in actions))

    def test_native_quadlet_exact_names_and_host_runtime_context(self):
        self.env['BASEHARBOR_TEST_RUNTIME'] = 'podman'
        native_name = self.project + '-postgres'
        self.state['preview']['resources'][0]['name'] = native_name
        self.state['rows'][0] = [OWN, native_name, self.project, self.project, 'postgres', 'postgres']
        result = self.invoke('--unpause-owned')
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertTrue(all(not row['xdg_present'] for row in self.recorded() if row['program'] == 'podman'))
        self.assertTrue(all(row['xdg_present'] for row in self.recorded() if row['program'] == 'baha'))
        self.assertEqual([['unpause', OWN]], [args for args in self.native_actions() if args[0] == 'unpause'])

    def test_two_owned_containers_in_one_project_both_unpaused(self):
        second = 'e' * 64
        second_name = self.project + '-app-1'
        self.state['preview']['resources'].append({
            'target': self.target, 'project': self.project,
            'kind': 'container', 'name': second_name})
        self.state['rows'].append([second, second_name, self.project, '', 'app', ''])
        self.state['containers'][second] = {'Paused': True, 'Running': True}
        result = self.invoke('--unpause-owned')
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual({OWN, second},
                         {args[-1] for args in self.native_actions() if args[0] == 'unpause'})
        state = json.loads(self.state_file.read_text())
        self.assertFalse(state['containers'][OWN]['Paused'])
        self.assertFalse(state['containers'][second]['Paused'])
        self.assertTrue(all(state['containers'][identity]['Paused']
                            for identity in (FOREIGN, CONFLICT, UNLISTED)))
        receipt = json.loads((self.artifacts / 'failure-runtime/test/scope-result.json').read_text())
        self.assertEqual('success', receipt['outcome'])
        self.assertEqual([], receipt['errors'])

    def test_accounted_gap_but_other_resource_verified_still_fails(self):
        # MERGE-118-G: accounting ONE preview resource (reported exited/dead)
        # cannot rescue a DIFFERENT preview resource that is a genuine ownership
        # gap. postgres-1 verifies (accounted, exited/dead) but unknown-1 has no
        # native row and the daemon reports the project running -> the exact
        # equality union misses unknown-1 -> failure.
        original_rows = json.loads(json.dumps(self.state['rows']))
        original_containers = json.loads(json.dumps(self.state['containers']))
        try:
            self.state['preview']['resources'].append({
                'target': self.target, 'project': self.project,
                'kind': 'container', 'name': self.project + '-unknown-1'})
            self.state['rows'] = [[OWN, self.project + '-postgres-1', self.project, '', 'postgres', ''],
                [FOREIGN, 'bh-demo-docker-foreign-1', 'foreign-project', '', 'postgres', ''],
                [CONFLICT, self.project + '-postgres-1', self.project, 'foreign-project', 'postgres', '']]
            # postgres-1's project reports exited/dead -> accounted; unknown-1's
            # project reports running -> genuinely unaccounted gap.
            for name in ['docker', 'podman']:
                path = self.bin / name
                code = path.read_text()
                code = code.replace("if args[:1]==['ps']:",
                    "if args[:1]==['ps'] and '--format' in args and args[args.index('--format')+1] == '{{.State}}':\n"
                    " print('exited')\n sys.exit(0)\nif args[:1]==['ps']:")
                path.write_text(code)
            self.calls.unlink(missing_ok=True)
            result = self.invoke('--unpause-owned')
            self.assertNotEqual(0, result.returncode)
            receipt = json.loads((self.artifacts / 'failure-runtime/test/scope-result.json').read_text())
            self.assertEqual('failure', receipt['outcome'])
            self.assertTrue(any('ownership' in error or 'equality' in error
                                for error in receipt['errors']))
        finally:
            self.state['rows'] = original_rows
            self.state['containers'] = original_containers
            for name in ['docker', 'podman']:
                path = self.bin / name
                code = path.read_text()
                code = code.replace(
                    "if args[:1]==['ps'] and '--format' in args and args[args.index('--format')+1] == '{{.State}}':\n"
                    " print('exited')\n sys.exit(0)\nif args[:1]==['ps']:",
                    "if args[:1]==['ps']:")
                path.write_text(code)

    def test_unexplained_gap_with_another_accounted_resource_fails(self):
        # MERGE-118-G: the guard must not pass just because ONE resource was
        # accounted while another preview resource is a genuine ownership gap.
        # The OWN postgres container verifies (unpaused); a second preview
        # resource (unknown-1) has no native row and the daemon reports the
        # project neither exited nor dead -> genuinely unaccounted. Any other
        # accounted resource cannot rescue the union.
        original_rows = json.loads(json.dumps(self.state['rows']))
        original_preview = json.loads(json.dumps(self.state['preview']['resources']))
        original_containers = json.loads(json.dumps(self.state['containers']))
        try:
            self.state['preview']['resources'].append({
                'target': self.target, 'project': self.project,
                'kind': 'container', 'name': self.project + '-unknown-1'})
            # Drop the UNLISTED native row so unknown-1 has no verified owner.
            self.state['rows'] = [[OWN, self.project + '-postgres-1', self.project, '', 'postgres', ''],
                [FOREIGN, 'bh-demo-docker-foreign-1', 'foreign-project', '', 'postgres', ''],
                [CONFLICT, self.project + '-postgres-1', self.project, 'foreign-project', 'postgres', '']]
            # Report the project as still running (not exited/dead) so unknown-1
            # is NOT accounted as auto-collected -> a real, unexplained gap.
            for name in ['docker', 'podman']:
                path = self.bin / name
                code = path.read_text()
                code = code.replace("if args[:1]==['ps']:",
                    "if args[:1]==['ps'] and '--format' in args and args[args.index('--format')+1] == '{{.State}}':\n"
                    " sys.exit(0)\nif args[:1]==['ps']:")
                path.write_text(code)
            self.calls.unlink(missing_ok=True)
            result = self.invoke('--unpause-owned')
            self.assertNotEqual(0, result.returncode)
            receipt = json.loads((self.artifacts / 'failure-runtime/test/scope-result.json').read_text())
            self.assertEqual('failure', receipt['outcome'])
            self.assertTrue(any('ownership' in error or 'equality' in error
                                for error in receipt['errors']))
        finally:
            self.state['rows'] = original_rows
            self.state['preview']['resources'] = original_preview
            self.state['containers'] = original_containers
            for name in ['docker', 'podman']:
                path = self.bin / name
                code = path.read_text()
                code = code.replace(
                    "if args[:1]==['ps'] and '--format' in args and args[args.index('--format')+1] == '{{.State}}':\n"
                    " sys.exit(0)\nif args[:1]==['ps']:",
                    "if args[:1]==['ps']:")
                path.write_text(code)

    def test_missing_unknown_or_failed_owner_never_uses_global_fallback(self):
        mutations = [lambda: self.state.update(preview_error=True),
                     lambda: self.state.update(preview=[]),
                     lambda: self.state['preview'].update(preview=False),
                     lambda: self.state['preview'].pop('resources'),
                     lambda: self.state['preview']['resources'][0].update(project='unsafe/project')]
        for change in mutations:
            with self.subTest(change=change):
                original = json.loads(json.dumps(self.state))
                change()
                self.calls.unlink(missing_ok=True)
                result = self.invoke('--unpause-owned')
                self.assertNotEqual(0, result.returncode)
                self.assertEqual([], self.native_actions())
                self.state = original

    def test_unresolved_or_conflicting_native_ownership_blocks_before_inspection(self):
        for rows in ([], [self.state['rows'][2]], [self.state['rows'][3]]):
            with self.subTest(rows=rows):
                self.state['rows'] = rows
                self.calls.unlink(missing_ok=True)
                result = self.invoke('--unpause-owned')
                self.assertNotEqual(0, result.returncode)
                self.assertFalse(any(args[0] in ('inspect', 'logs', 'unpause', 'rm')
                                     for args in self.native_actions()))
                receipt = json.loads((self.artifacts / 'failure-runtime/test/scope-result.json').read_text())
                self.assertEqual('failure', receipt['outcome'])

    def test_empty_owner_inventory_never_enumerates_native_daemon(self):
        self.state['preview']['resources'] = []
        result = self.invoke('--unpause-owned')
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual([], self.native_actions())

    def test_podman_owner_preview_over_twenty_seconds_preserves_exact_cleanup(self):
        self.env['BASEHARBOR_TEST_RUNTIME'] = 'podman'
        self.state['preview_delay'] = 21
        result = self.invoke('--unpause-owned', timeout=30)
        self.assertEqual(0, result.returncode, result.stderr)
        receipt = json.loads((self.artifacts / 'failure-runtime/test/scope-result.json').read_text())
        self.assertEqual('success', receipt['outcome'])
        self.assertEqual([], receipt['errors'])
        self.assertEqual([['unpause', OWN]],
                         [args for args in self.native_actions() if args[0] == 'unpause'])
        self.assertTrue(json.loads(self.state_file.read_text())['containers'][FOREIGN]['Paused'])

    def test_large_podman_owner_preview_uses_only_exact_native_inventory(self):
        self.env['BASEHARBOR_TEST_RUNTIME'] = 'podman'
        self.state['preview']['impact'] = {'applications': [{'description': 'x' * 1_750_000}]}
        self.state['preview']['resources'].append({
            'target': self.target, 'project': self.project,
            'kind': 'quadlet-unit', 'name': self.project + '-retired.container',
        })
        result = self.invoke('--unpause-owned')
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual([['unpause', OWN]],
                         [args for args in self.native_actions() if args[0] == 'unpause'])
        self.assertTrue(json.loads(self.state_file.read_text())['containers'][FOREIGN]['Paused'])

    def test_owner_preview_rejects_output_above_the_engine_limit(self):
        for engine, limit in (('docker', 1024 * 1024), ('podman', 4 * 1024 * 1024)):
            with self.subTest(engine=engine):
                self.env['BASEHARBOR_TEST_RUNTIME'] = engine
                self.state['preview']['impact'] = {'applications': [{'description': 'x' * limit}]}
                self.calls.unlink(missing_ok=True)
                result = self.invoke('--unpause-owned')
                self.assertNotEqual(0, result.returncode)
                self.assertEqual([], self.native_actions())
                receipt = json.loads((self.artifacts / 'failure-runtime/test/scope-result.json').read_text())
                self.assertEqual('failure', receipt['outcome'])
                self.assertEqual(['owned runtime evidence unavailable: ValueError (phase=owner-preview)'],
                                 receipt['errors'])

    def test_owner_timeout_kills_native_descendants_and_retains_incomplete_result(self):
        self.state['preview_hang'] = True
        result = self.invoke('--unpause-owned', timeout=27)
        self.assertNotEqual(0, result.returncode)
        self.assertEqual([], self.native_actions())
        child = int(Path(str(self.state_file) + '.child').read_text())
        status = Path('/proc') / str(child) / 'stat'
        self.assertTrue(not status.exists() or status.read_text().split()[2] == 'Z')
        receipt = json.loads((self.artifacts / 'failure-runtime/test/scope-result.json').read_text())
        self.assertEqual('failure', receipt['outcome'])
        self.assertEqual(['owned runtime evidence unavailable: TimeoutExpired (phase=owner-preview)'],
                         receipt['errors'])

    def test_owned_query_inspection_and_unpause_errors_remain_incomplete(self):
        for error in ('list_error', 'inspect_error', 'unpause_error'):
            with self.subTest(error=error):
                self.state[error] = True
                self.calls.unlink(missing_ok=True)
                result = self.invoke('--unpause-owned')
                self.assertNotEqual(0, result.returncode)
                actions = self.native_actions()
                self.assertTrue(all(args[-1] == OWN for args in actions if args[0] in ('inspect', 'unpause')))
                receipt = json.loads((self.artifacts / 'failure-runtime/test/scope-result.json').read_text())
                self.assertEqual('failure', receipt['outcome'])
                self.state.pop(error)

    def cleanup(self, initial_status, signal=None, *, last_gate_activity='',
                last_executed_gate='', last_executed_gate_status='',
                gate_failure_seen=0):
        self.save()
        source = (ROOT / 'scripts/acceptance.sh').read_text()
        function_and_traps = source.split('cleanup() {\n', 1)[1].split('\nrecord_group() {', 1)[0]
        action = 'kill -' + signal + ' $$' if signal else 'exit ' + str(initial_status)
        tracked = '\n'.join((
            'last_gate_activity=' + shlex.quote(last_gate_activity),
            'last_executed_gate=' + shlex.quote(last_executed_gate),
            'last_executed_gate_status=' + shlex.quote(last_executed_gate_status),
            'gate_failure_seen=' + str(gate_failure_seen),
        ))
        script = tracked + '\ncleanup() {\n' + function_and_traps + '\n' + action
        return subprocess.run(['bash', '-c', script], cwd=ROOT, env=self.env,
                              capture_output=True, text=True, timeout=15)

    def test_successful_terminal_full_destroy_skips_only_redundant_registered_destroy(self):
        self.handoff_foreign()
        # If cleanup-preparation runs, this fake Core owner preview fails.
        # A verified terminal full-destroy must skip it before the preview call.
        self.state['preview_error'] = 1
        receipt_path = self.artifacts / 'recovery-qualified.json'
        receipt_path.write_text(json.dumps({
            'result': 'success', 'cleanup': 'pending',
            'operator_recovery': {'preserved': True},
        }))
        result = self.cleanup(
            0, last_gate_activity='full-destroy', last_executed_gate='full-destroy',
            last_executed_gate_status='PASS')
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn('skip owner preparation and duplicate registered destroy after verified full-destroy',
                      result.stderr)
        calls = self.recorded()
        self.assertFalse(any(row['program'] == 'baha' and row['args'] == ['platform', 'destroy', '--json']
                             for row in calls), calls)
        self.assertFalse(any(row['program'] == 'baha' and '--yes' in row['args']
                             for row in calls))
        self.assertEqual([['--foreign-check'], ['--foreign-remove']],
                         [row['args'] for row in calls if row['program'] == 'foreign-helper'])
        receipt = json.loads(receipt_path.read_text())
        self.assertEqual('success', receipt['result'])
        self.assertEqual('success', receipt['cleanup'])
        self.assertEqual({'preserved': True}, receipt['operator_recovery'])

    def test_full_destroy_shortcut_requires_success_latest_gate_and_missing_state(self):
        controls = [
            ('nonzero parent', 19, 'full-destroy', 'full-destroy', 'PASS', 0, '', 19),
            ('later gate', 0, 'reconciliation', 'reconciliation', 'PASS', 0, '', 0),
            ('failed gate', 0, 'full-destroy', 'full-destroy', 'FAIL', 1, '', 0),
            ('config remains', 0, 'full-destroy', 'full-destroy', 'PASS', 0, 'config', 0),
            ('data remains', 0, 'full-destroy', 'full-destroy', 'PASS', 0, 'data', 0),
            ('owner preparation failed', 0, 'reconciliation', 'reconciliation', 'PASS', 0,
             'preview-error', 1),
        ]
        for label, initial, activity, executed, gate_status, gate_failure, state, expected in controls:
            with self.subTest(control=label):
                self.calls.unlink(missing_ok=True)
                self.state.pop('preview_error', None)
                for root in (self.fixture / 'config/baseharbor',
                             self.fixture / 'data/baseharbor'):
                    shutil.rmtree(root, ignore_errors=True)
                if state == 'config':
                    (self.fixture / 'config/baseharbor').mkdir(parents=True)
                elif state == 'data':
                    (self.fixture / 'data/baseharbor').mkdir(parents=True)
                elif state == 'preview-error':
                    self.state['preview_error'] = True
                result = self.cleanup(
                    initial, last_gate_activity=activity,
                    last_executed_gate=executed,
                    last_executed_gate_status=gate_status,
                    gate_failure_seen=gate_failure)
                self.assertEqual(expected, result.returncode, result.stderr)
                self.assertNotIn('skip duplicate registered destroy', result.stderr)
                self.assertTrue(any(row['program'] == 'baha' and '--yes' in row['args']
                                    for row in self.recorded()))
                if state == 'preview-error':
                    self.assertTrue(any(row['program'] == 'baha'
                                        and row['args'] == ['platform', 'destroy', '--json']
                                        for row in self.recorded()))
                    receipt = json.loads((self.artifacts / 'failure-runtime/cleanup-preparation/scope-result.json').read_text())
                    self.assertEqual('failure', receipt['outcome'])

    def test_terminal_full_destroy_preserves_an_earlier_gate_failure(self):
        self.handoff_foreign()
        self.state['preview_error'] = 1
        receipt_path = self.artifacts / 'recovery-qualified.json'
        receipt_path.write_text(json.dumps({'result': 'success', 'cleanup': 'pending'}))

        result = self.cleanup(
            1, last_gate_activity='full-destroy', last_executed_gate='full-destroy',
            last_executed_gate_status='PASS', gate_failure_seen=1)

        self.assertEqual(1, result.returncode, result.stderr)
        self.assertIn('cleanup: complete', result.stderr)
        self.assertFalse(any(row['program'] == 'baha' for row in self.recorded()))
        self.assertEqual([['--foreign-check'], ['--foreign-remove']],
                         [row['args'] for row in self.recorded() if row['program'] == 'foreign-helper'])
        receipt = json.loads(receipt_path.read_text())
        self.assertEqual('failure', receipt['result'])
        self.assertEqual('success', receipt['cleanup'])

    def test_real_cleanup_trap_preserves_original_error_and_foreign_pause(self):
        result = self.cleanup(19)
        self.assertEqual(19, result.returncode, result.stderr)
        self.assertTrue(json.loads(self.state_file.read_text())['containers'][FOREIGN]['Paused'])
        self.assertTrue(any(row['program'] == 'baha' and '--yes' in row['args'] for row in self.recorded()))
        self.assertTrue(all(args[-1] == OWN for args in self.native_actions() if args[0] in ('inspect', 'logs', 'unpause')))

    def test_real_cancellation_traps_cleanup_owned_pause_and_preserve_foreign(self):
        for signal, status in (('INT', 130), ('TERM', 143)):
            with self.subTest(signal=signal):
                self.calls.unlink(missing_ok=True)
                result = self.cleanup(0, signal=signal)
                self.assertEqual(status, result.returncode, result.stderr)
                state = json.loads(self.state_file.read_text())
                self.assertFalse(state['containers'][OWN]['Paused'])
                self.assertTrue(state['containers'][FOREIGN]['Paused'])
                self.assertEqual([['unpause', OWN]], [args for args in self.native_actions() if args[0] == 'unpause'])

    def test_receipt_failure_cannot_replace_original_gate_exit(self):
        (self.artifacts / 'recovery-qualified.json').write_text('malformed receipt')
        result = self.cleanup(19)
        self.assertEqual(19, result.returncode, result.stderr)
        self.assertTrue(json.loads(self.state_file.read_text())['containers'][FOREIGN]['Paused'])

    def test_foreign_handoff_checks_after_core_destroy_before_separate_removal(self):
        self.handoff_foreign()
        result = self.cleanup(0)
        self.assertEqual(0, result.returncode, result.stderr)
        sequence = [(row['program'], row['args']) for row in self.recorded()
                    if row['program'] == 'foreign-helper' or '--yes' in row['args']]
        self.assertEqual('baha', sequence[0][0])
        self.assertEqual([('foreign-helper', ['--foreign-check']),
                          ('foreign-helper', ['--foreign-remove'])], sequence[1:])
        self.assertTrue((self.artifacts / 'foreign-check.txt').is_file())
        self.assertTrue((self.artifacts / 'foreign-remove.txt').is_file())

    def test_foreign_check_or_removal_failure_blocks_success_and_preserves_original_exit(self):
        for check_error, remove_error in ((8, 0), (0, 9)):
            for initial in (0, 19):
                with self.subTest(check_error=check_error, remove_error=remove_error, initial=initial):
                    self.handoff_foreign(check_error, remove_error)
                    self.calls.unlink(missing_ok=True)
                    result = self.cleanup(initial)
                    self.assertEqual(initial or 1, result.returncode, result.stderr)
                    actions = [row['args'] for row in self.recorded() if row['program'] == 'foreign-helper']
                    self.assertEqual([['--foreign-check'], ['--foreign-remove']], actions)
                    self.assertIn('cleanup: incomplete', result.stderr)

    def test_symlink_handoff_is_checked_and_cannot_silently_skip_cleanup_failure(self):
        self.handoff_foreign(check_error=8, remove_error=9)
        receipt = self.fixture / 'new-edit-foreign.json'
        receipt.unlink()
        receipt.symlink_to(self.fixture / 'missing-owner')
        result = self.cleanup(0)
        self.assertEqual(1, result.returncode, result.stderr)
        self.assertEqual([['--foreign-check'], ['--foreign-remove']],
                         [row['args'] for row in self.recorded() if row['program'] == 'foreign-helper'])

    def test_core_destroy_failure_still_checks_and_removes_the_gate_owned_sentinel(self):
        self.handoff_foreign()
        self.state['destroy_error'] = 7
        result = self.cleanup(0)
        self.assertEqual(1, result.returncode, result.stderr)
        self.assertEqual([['--foreign-check'], ['--foreign-remove']],
                         [row['args'] for row in self.recorded() if row['program'] == 'foreign-helper'])

    def test_successful_native_journey_cannot_skip_missing_foreign_owner_evidence(self):
        (self.artifacts / 'new-edit-sql.json').write_text('{"native_runtime_qualified":true}')
        result = self.cleanup(0)
        self.assertEqual(1, result.returncode, result.stderr)
        self.assertIn('private foreign sentinel owner receipt', (self.artifacts / 'foreign-check.txt').read_text())
        self.assertFalse(any(row['program'] == 'foreign-helper' for row in self.recorded()))

    def test_real_cleanup_trap_never_claims_success_after_incomplete_preparation_or_destroy(self):
        for error in ('preview_error', 'destroy_error'):
            with self.subTest(error=error):
                self.state[error] = 9
                self.calls.unlink(missing_ok=True)
                result = self.cleanup(0)
                self.assertNotEqual(0, result.returncode)
                self.assertIn('incomplete', result.stderr)
                self.assertTrue(json.loads(self.state_file.read_text())['containers'][FOREIGN]['Paused'])
                self.state.pop(error)


if __name__ == '__main__':
    unittest.main()
