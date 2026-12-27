import contextlib
import copy
import hashlib
import importlib.util
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

spec = importlib.util.spec_from_file_location("fixture_consent", Path(__file__).with_name("fixture-consent.py"))
fixture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixture)
owner_spec = importlib.util.spec_from_file_location(
    "reference_managed_owner", Path(__file__).parent / "policy/reference-managed-owner.py"
)
owner = importlib.util.module_from_spec(owner_spec)
owner_spec.loader.exec_module(owner)


def fixture_stop_receipt(application, target):
    return json.dumps({
        "contract_version": "v1",
        "operation": "stop",
        "state": "stopped",
        "target": target,
        "application": application,
        "environment": "dev",
        "verified": True,
        "owner_preserved": True,
        "data_preserved": True,
        "data_deleted": False,
    })


class ConsentTests(unittest.TestCase):
    def test_fixture_capture_preserves_bytes_without_the_host_tee(self):
        repository = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            payload = bytes(range(256)) * 1024
            artifact = root / "capture"
            copier = repository / "tests/backup-restore/copy_stream.py"
            for pipeline, expected_output in (('', payload), (' | head -c 9', payload[:9])):
                with self.subTest(pipeline=pipeline):
                    result = subprocess.run(
                        ["bash", "-o", "pipefail", "-c", '"$@"' + pipeline,
                         "capture", sys.executable, str(copier), str(artifact)],
                        input=payload, capture_output=True, check=False,
                    )
                    self.assertEqual(0, result.returncode, result.stderr)
                    self.assertEqual(expected_output, result.stdout)
                    self.assertEqual(payload, artifact.read_bytes())
            failed = subprocess.run(
                ["bash", "-o", "pipefail", "-c", '(printf data; exit 42) | "$@"',
                 "capture", sys.executable, str(copier), str(artifact)],
                capture_output=True, check=False,
            )
            self.assertEqual(42, failed.returncode, failed.stderr)
            self.assertEqual(b"data", artifact.read_bytes())

    def test_security_requires_the_actual_privileged_denial_and_checks_operator_before_exec(self):
        test = Path(__file__).parent / "security/run.sh"
        for reason, reached_exec in (
                ("privileged containers bypass the documented workload isolation boundary", True),
                ("authenticated BaseHarbor operator session is required", False)):
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                (root / "tests").mkdir()
                compose = (test.parents[2] / "compose.yaml").read_text()
                (root / "compose.yaml").write_text(compose)
                (root / "tests/lib.sh").write_text(
                    'section() { :; }\n'
                    'pass() { :; }\n'
                    'reference_managed_owner() { echo owner >> "$ARTIFACT_DIR/trace"; }\n')
                binary = root / "baha"
                binary.write_text(
                    '#!/bin/sh\n'
                    'case "$2" in\n'
                    '  preflight) echo preflight >>"$ARTIFACT_DIR/trace"; '
                    'grep -q -x "    privileged: true" compose.yaml || exit 43; echo "$REASON" >&2; exit 1;;\n'
                    '  exec) echo exec >>"$ARTIFACT_DIR/trace"; exit 42;;\n'
                    'esac\n')
                binary.chmod(0o700)
                result = subprocess.run(
                    ["bash", str(test)], capture_output=True, check=False,
                    env={**os.environ, "DEMO_ROOT": str(root), "ARTIFACT_DIR": str(root),
                         "BAHA": str(binary), "REASON": reason},
                )
                self.assertEqual(42 if reached_exec else 1, result.returncode, result.stderr)
                expected = ["owner", "preflight", "owner", "exec"] if reached_exec else ["owner", "preflight"]
                self.assertEqual(expected, (root / "trace").read_text().splitlines())
                self.assertEqual(compose, (root / "compose.yaml").read_text())

    def test_lifecycle_retries_only_the_selected_managed_plan_read(self):
        test = Path(__file__).parent / "lifecycle/run.sh"
        copier = (test.parent.parent / "backup-restore/copy_stream.py").resolve()
        for cause, resource, mode, succeeds in (
                ("operator_authentication_required", "demo-native/dev", "1", True),
                ("operator_authentication_required", "other/dev", "1", False),
                ("operator_authentication_required", "demo-native/dev", "0", False),
                ("other", "demo-native/dev", "1", False)):
            with self.subTest(cause=cause, resource=resource, mode=mode), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                (root / "tests").mkdir()
                (root / "tests/backup-restore").mkdir()
                (root / "tests/backup-restore/copy_stream.py").symlink_to(copier)
                (root / "baseharbor.yaml").write_text("fixture\n")
                (root / "tests/lib.sh").write_text(
                    'section() { :; }\n'
                    'pass() { :; }\n'
                    'assert_no_secret_leak() { :; }\n'
                    'run_consented() { "$@"; }\n'
                    'reference_managed_owner() { touch "$ARTIFACT_DIR/verified-owner"; }\n'
                    'run_json() {\n'
                    '  if test -f "$ARTIFACT_DIR/first-attempt"; then touch "$ARTIFACT_DIR/second-attempt"; return; fi\n'
                    '  test -f "$ARTIFACT_DIR/verified-owner" || return 42\n'
                    '  touch "$ARTIFACT_DIR/first-attempt"\n'
                    '  printf "%s\\n" "$FAILURE" >"$ARTIFACT_DIR/plan.stderr.txt"\n'
                    '  return 1\n'
                    '}\n')
                (root / "tests/policy").mkdir()
                (root / "tests/policy/operator-test-certificate.sh").write_text(
                    'operator_test_idp_setup() { :; }\noperator_test_idp_cleanup() { :; }\n')
                binary = root / "baha"
                binary.write_text(
                    '#!/bin/sh\n'
                    'case "$*" in\n'
                    '  "app down --yes") printf "%s\\n" "$STOP_RECEIPT";;\n'
                    '  "app status -o json") printf \'{"ready":true}\\n\';;\n'
                    '  *) printf "READY\\n";;\n'
                    'esac\n'
                )
                binary.chmod(0o700)
                result = subprocess.run(
                    ["bash", str(test)], capture_output=True, check=False,
                    env={**os.environ, "CI": "true", "DEMO_ROOT": str(root), "ARTIFACT_DIR": str(root),
                         "BAHA": str(binary), "BASEHARBOR_TARGET": "demo-native",
                         "STOP_RECEIPT": fixture_stop_receipt("demo", "demo-native"),
                         "BASEHARBOR_DEMO_REFERENCE_MANAGED_OWNER": mode,
                         "FAILURE": json.dumps({"contract_version": "v1", "error": {
                             "code": "authentication_failed", "cause": cause, "resource": resource}})},
                )
                self.assertEqual(succeeds, result.returncode == 0, result.stderr)
                self.assertEqual(succeeds, (root / "second-attempt").exists())

    def test_owner_refusal_reports_only_the_controlled_failure_category(self):
        args = ["fixture-baha", "app", "up"]
        env = {"BASEHARBOR_DEMO_REFERENCE_MANAGED_OWNER": "1"}
        prefix = b"Managed Demo operator verification failed before consent.\n"
        phase = b"Managed Demo operator setup failed during verified-operator-mismatch\n"
        for stderr, expected in (
            (phase, prefix + phase),
            (phase + b"private native command output\n", prefix),
        ):
            with self.subTest(stderr=stderr), mock.patch.object(
                subprocess, "run", return_value=subprocess.CompletedProcess([], 1, b"", stderr),
            ) as run:
                result = fixture.execute_with_owner(args, env, Path(__file__).parent.parent)
                self.assertEqual((result.returncode, result.stderr), (78, expected))
                run.assert_called_once()

    def test_confirmed_fixture_action_renews_a_session_that_expired_during_planning(self):
        digest = "d" * 64
        challenge = subprocess.CompletedProcess([], 1, b"", json.dumps({
            "contract_version": "v1",
            "error": {
                "code": "approval_required",
                "cause": "impact-confirmation-required",
                "details": {
                    "version": "baseharbor.provider-impact/v1", "target": "demo-native",
                    "plan_id": "e" * 64, "confirmations_required": 2, "complete": True, "destructive": True,
                },
                "next": (
                    "Review the current concrete provider impact plan and explicitly acknowledge its required stages; "
                    f"data deletion requires separate explicit consent. Candidate: --confirm-candidate {digest}"
                ),
            },
        }).encode())
        refused = subprocess.CompletedProcess([], 41, b"", b"fixture operator session expired")
        passed = subprocess.CompletedProcess([], 0, b"", b"")
        for mode, expected, events in (
            ("managed", 0, ["owner", "plan", "owner", "confirmed"]),
            ("managed-failed", 78, ["owner"]),
            ("managed-confirmation-failed", 78, ["owner", "plan", "owner"]),
            ("atomic", 41, ["plan", "confirmed"]),
            ("bootstrap", 41, ["plan", "confirmed"]),
        ):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                config, data = root / "config", root / "data"
                config.mkdir()
                data.mkdir()
                binary = root / "baha"
                binary.touch()
                (root / "reference-operator.json").touch()
                calls = []

                def run(args, **kwargs):
                    if args[0] == sys.executable:
                        calls.append("owner")
                        self.assertEqual(Path(args[1]), root / "tests/policy/reference-managed-owner.py")
                        self.assertNotIn("BASEHARBOR_PROVIDER_CHANGE_CONSENT", kwargs["env"])
                        if mode == "managed-failed" or (mode == "managed-confirmation-failed" and "plan" in calls):
                            return refused
                        return passed
                    if "--confirm-candidate" not in args:
                        calls.append("plan")
                        return challenge
                    calls.append("confirmed")
                    self.assertEqual(args[args.index("--confirm-candidate") + 1], digest)
                    self.assertEqual(
                        json.loads(kwargs["env"]["BASEHARBOR_PROVIDER_CHANGE_CONSENT"]),
                        {"plan_id": "e" * 64, "first": True, "second": True, "delete_data": True},
                    )
                    return passed if "owner" in calls else refused

                command = ["platform", "local", "up"] if mode == "bootstrap" else ["app", "up"]
                settings = {
                    "BASEHARBOR_DEMO_FIXTURE": str(root),
                    "BASEHARBOR_TARGET": "demo-native",
                    "DEMO_ROOT": str(root),
                    "XDG_DATA_HOME": str(data),
                    "XDG_CONFIG_HOME": str(config),
                    "BAHA": str(binary),
                    "BASEHARBOR_DEMO_REFERENCE_MANAGED_OWNER": "0" if mode == "atomic" else "1",
                }
                with mock.patch.dict(os.environ, settings), mock.patch.object(
                    sys, "argv", ["fixture-consent.py", str(binary), *command, "--yes"],
                ), mock.patch.object(Path, "cwd", return_value=root), mock.patch.object(
                    subprocess, "run", side_effect=run,
                ), contextlib.redirect_stdout(io.TextIOWrapper(io.BytesIO())), contextlib.redirect_stderr(
                    io.TextIOWrapper(io.BytesIO()),
                ):
                    self.assertEqual(fixture.main(), expected)
                self.assertEqual(calls, events)

    def test_managed_owner_refuses_a_cached_session_from_a_different_operator(self):
        with tempfile.TemporaryDirectory(prefix="baseharbor-demo-fixture.") as temporary:
            root = Path(temporary)
            trusted = {"issuer": "https://issuer.localhost/realms/bh-operators-dev", "subject": "first-owner"}
            (root / "reference-operator.json").write_text(json.dumps({
                "username": "demo-owner", "password": "test-private", "identity": trusted,
            }))
            settings = {
                "BASEHARBOR_DEMO_FIXTURE": str(root), "BASEHARBOR_STATE_DIR": "",
                "XDG_DATA_HOME": str(root / "data"), "XDG_CONFIG_HOME": str(root / "config"),
                "BASEHARBOR_TARGET": "demo-native", "BAHA": "fixture-baha",
            }
            with mock.patch.dict(os.environ, settings), mock.patch.object(sys, "argv", ["reference-managed-owner.py"]):
                with mock.patch.object(owner, "verified_managed_identity", return_value=trusted):
                    self.assertIsNone(owner.main())
                with mock.patch.object(owner, "verified_managed_identity", return_value=dict(trusted, subject="other")), \
                        mock.patch.object(owner.pty, "openpty") as open_pty:
                    with self.assertRaisesRegex(owner.EnrollmentError, "^verified-operator-mismatch$"):
                        owner.main()
                    open_pty.assert_not_called()

    def test_owner_refresh_reauthenticates_only_the_pinned_fixture_owner(self):
        with tempfile.TemporaryDirectory(prefix="baseharbor-demo-fixture.") as directory:
            root = Path(directory)
            trusted = {"issuer": "https://issuer.example", "subject": "existing"}
            (root / "reference-operator.json").write_text(json.dumps({
                "username": "demo-owner", "password": "fixture-only", "identity": trusted,
            }))
            env = {"BASEHARBOR_DEMO_FIXTURE": str(root), "BAHA": "fixture-baha",
                   "XDG_DATA_HOME": str(root / "data"), "XDG_CONFIG_HOME": str(root / "config"),
                   "BASEHARBOR_TARGET": "demo-podman"}
            with mock.patch.dict(os.environ, env), \
                 mock.patch.object(sys, "argv", ["reference-managed-owner.py", "--refresh"]), \
                 mock.patch.object(owner, "managed_trust_file", return_value=root / "ca.pem"), \
                 mock.patch.object(owner, "authenticate_fixture_owner") as authenticate:
                with mock.patch.object(owner, "verified_managed_identity", return_value=trusted):
                    owner.main()
                authenticate.assert_called_once()
                self.assertIn("login", authenticate.call_args.args[0])
                self.assertFalse(authenticate.call_args.args[4])
                authenticate.reset_mock()
                with mock.patch.object(owner, "verified_managed_identity",
                                       return_value=dict(trusted, subject="other")):
                    with self.assertRaisesRegex(owner.EnrollmentError, "^verified-operator-mismatch$"):
                        owner.main()
                authenticate.assert_not_called()

    def test_config_matrix_renews_managed_session_before_follow_up_operations(self):
        test = Path(__file__).parent / "config-matrix/run.sh"
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "tests").mkdir()
            trace = root / "trace"
            (root / "tests/lib.sh").write_text(
                'section() { :; }\n'
                'assert_local_core_ready() { :; }\n'
                'reference_managed_owner() { printf "owner %s\\n" "$*" >>"$TRACE"; touch "$TRACE-session"; }\n'
                'run_consented() {\n'
                '  shift; printf "consented %s\\n" "$*" >>"$TRACE"\n'
                '  case "$*" in\n'
                '    "app down --yes") printf "%s\\n" "$STOP_RECEIPT";;\n'
                '    "app setup destroy --yes") [ -f "$TRACE-session" ] || return 42; return 43;;\n'
                '  esac\n'
                '}\n'
                'python3() {\n'
                '  case "$1" in */render*.py) printf "fixture\\n" >"${!#}";; esac\n'
                '}\n'
            )
            binary = root / "baha"
            binary.write_text(
                '#!/bin/sh\n'
                'printf "cli %s\\n" "$*" >>"$TRACE"\n'
                'case "$*" in\n'
                '  "app status -o json") printf \'{"state":"running"}\\n\';;\n'
                '  "app data env --format json") printf \'{}\\n\';;\n'
                '  "app doctor") rm -f "$TRACE-session"; printf "READY\\n";;\n'
                'esac\n'
            )
            binary.chmod(0o700)
            result = subprocess.run(
                ["bash", str(test)], cwd=root, capture_output=True, text=True, timeout=5,
                env=dict(os.environ, TRACE=str(trace), DEMO_ROOT=str(root), RUNNER_TEMP=str(root),
                         ARTIFACT_DIR=str(root), BAHA=str(binary), DEMO_SUITE="",
                         BASEHARBOR_TARGET="demo-native",
                         STOP_RECEIPT=fixture_stop_receipt("matrix-workload-only", "demo-native")),
            )
            self.assertEqual(result.returncode, 43, result.stderr)
            commands = trace.read_text().splitlines()
            start = commands.index("consented app up --yes")
            self.assertEqual(commands[start:start + 3], [
                "consented app up --yes", "owner ", "cli app preflight",
            ])
            self.assertEqual(commands[-3:], ["cli app doctor", "owner ", "consented app setup destroy --yes"])

    def test_managed_owner_reports_safe_browser_failure_phase(self):
        private_url = "https://issuer.localhost/path?code=private-authorization-value"
        client = mock.Mock()
        client.open.side_effect = owner.HTTPError(
            private_url, 503, "internal authorization detail", {}, None,
        )
        with self.assertRaisesRegex(owner.EnrollmentError, "^authorization-page-http-503$"):
            owner.open_flow_page(client, private_url, "authorization-page")
        callback = owner.urlsplit("http://127.0.0.1:18080/callback")
        client.open.side_effect = owner.HTTPError(
            private_url, 503, "internal authorization detail", {}, None,
        )
        with self.assertRaisesRegex(owner.EnrollmentError, "^operator-form-submit-http-503$"):
            owner.open_flow_page(client, private_url, "operator-form-submit", callback)
        client.open.side_effect = owner.HTTPError(
            callback.geturl() + "?error=private-callback-detail", 400, "private callback detail", {}, None,
        )
        with self.assertRaisesRegex(owner.EnrollmentError, "^operator-callback-http-400$"):
            owner.open_flow_page(client, private_url, "operator-form-submit", callback)
        client.open.side_effect = owner.URLError(private_url)
        with self.assertRaisesRegex(owner.EnrollmentError, "^operator-form-submit-unavailable$"):
            owner.open_flow_page(client, private_url, "operator-form-submit")

    def test_headless_browser_delivers_only_the_expected_callback_to_a_private_file(self):
        issuer = owner.urlsplit("https://issuer.localhost/realms/bh-operators-dev")
        callback = owner.urlsplit("http://127.0.0.1:18080/callback")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "callback"
            redirects = owner.LocalRedirects(issuer, callback, path)
            for url in ("http://127.0.0.1:18081/callback", "http://127.0.0.1:18080/foreign"):
                with self.assertRaisesRegex(owner.EnrollmentError, "^verified-redirect-origin$"):
                    redirects.redirect_request(None, io.BytesIO(), 302, "", {}, url)
                self.assertFalse(path.exists())
            callback_url = callback.geturl() + "?state=fixture-state&code=fixture-code"
            with self.assertRaises(owner.CodeFileDelivered):
                redirects.redirect_request(None, io.BytesIO(), 302, "", {}, callback_url)
            self.assertEqual(path.read_text().strip(), callback_url)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_expired_owner_restarts_the_cli_pkce_challenge_after_verified_issuer_rejection(self):
        issuer = "https://issuer.localhost/realms/bh-operators-dev"
        identity = {"issuer": issuer, "subject": "fixture-owner"}
        auth_urls = [
            f"{issuer}/protocol/openid-connect/auth?redirect_uri=http://127.0.0.1:{port}/callback&state={state}"
            for port, state in ((18080, "old"), (18081, "new"))
        ]
        form = b'<form action="/realms/bh-operators-dev/login-actions/authenticate"><input name="password"></form>'

        def response(body, url):
            page = io.BytesIO(body)
            page.url = url
            self.addCleanup(page.close)
            return page

        def failure(url):
            error = owner.HTTPError(url, 400, "Rejected", {}, io.BytesIO(b"Bad Request"))
            self.addCleanup(error.close)
            return error

        for case in ("recover", "repeat-rejection", "callback", "wrong-issuer", "wrong-owner"):
            with self.subTest(case=case), tempfile.TemporaryDirectory(prefix="baseharbor-demo-fixture.") as temporary:
                root = Path(temporary)
                (root / "reference-operator.json").write_text(json.dumps({
                    "username": "fixture-owner", "password": "fixture-private", "identity": identity,
                }))
                settings = {
                    "BASEHARBOR_DEMO_FIXTURE": str(root), "BASEHARBOR_STATE_DIR": "",
                    "XDG_DATA_HOME": str(root / "data"), "XDG_CONFIG_HOME": str(root / "config"),
                    "BASEHARBOR_TARGET": "demo-native", "BAHA": "fixture-baha",
                }
                rejected_url = "http://127.0.0.1:18080/callback" if case == "callback" else (
                    issuer + "/login-actions/authenticate"
                )
                first, second = mock.Mock(), mock.Mock()
                first.open.side_effect = [response(form, auth_urls[0]), failure(rejected_url)]
                second.open.side_effect = [response(form, auth_urls[1]), (
                    failure(rejected_url) if case == "repeat-rejection"
                    else response(b"BaseHarbor login successful", "http://127.0.0.1:18081/callback")
                )]
                first_auth = auth_urls[0]
                if case == "wrong-issuer":
                    first_auth = first_auth.replace("issuer.localhost", "foreign.localhost")
                reported = dict(identity, subject="foreign-owner") if case == "wrong-owner" else identity
                first_cli, second_cli = mock.Mock(), mock.Mock()
                for cli in (first_cli, second_cli):
                    cli.wait.return_value = 0
                first_cli.poll.return_value = None

                def start_cli(*args, **kwargs):
                    if first_cli.terminate.called:
                        return second_cli
                    return first_cli

                with mock.patch.dict(os.environ, settings), mock.patch.object(
                    sys, "argv", ["reference-managed-owner.py"],
                ), mock.patch.object(owner, "verified_managed_identity", side_effect=[None, reported]), mock.patch.object(
                    owner, "get_authorization_url", side_effect=[first_auth, auth_urls[1]],
                ), mock.patch.object(owner, "wait_for"), mock.patch.object(
                    owner.subprocess, "Popen", side_effect=start_cli,
                ) as cli_start, mock.patch.object(
                    owner, "build_opener", side_effect=[first, second],
                ) as browser_start, mock.patch.object(owner.ssl, "create_default_context"):
                    if case == "recover":
                        owner.main()
                    else:
                        reason = {
                            "repeat-rejection": "operator-form-submit-http-400-keycloak-session",
                            "callback": "operator-callback-http-400",
                            "wrong-issuer": "verified-operator-issuer",
                            "wrong-owner": "verified-operator-mismatch",
                        }[case]
                        with self.assertRaisesRegex(owner.EnrollmentError, f"^{reason}$"):
                            owner.main()
                    expected_attempts = 1 if case in ("wrong-issuer", "callback") else 2
                    self.assertEqual(cli_start.call_count, expected_attempts)
                    self.assertEqual(browser_start.call_count, 0 if case == "wrong-issuer" else expected_attempts)
                    if expected_attempts == 2:
                        self.assertEqual(second.open.call_args_list[0].args[0], auth_urls[1])

    def test_only_the_recorded_issuer_login_form_rejection_can_restart_the_cli_challenge(self):
        issuer = "https://issuer.localhost/realms/bh-operators-dev"
        authorization = (
            f"{issuer}/protocol/openid-connect/auth"
            "?redirect_uri=http%3A%2F%2F127.0.0.1%3A18080%2Fcallback&state=private-state"
        )
        login_page = (
            b'<form action="/realms/bh-operators-dev/login-actions/authenticate?session_code=old">'
            b'<input name="username"><input name="password"></form>'
        )
        def response(body):
            page = io.BytesIO(body)
            page.url = authorization
            return page

        def error(url, message):
            return owner.HTTPError(url, 400, "Private error", {}, io.BytesIO(message))

        for case in ("recognized", "generic", "foreign-response", "foreign-form", "callback", "registration"):
            with self.subTest(case=case):
                browser = mock.Mock()
                old_form = issuer + "/login-actions/authenticate"
                recoverable = b"<p>Restart login cookie not found. Private state</p>"
                start = response(login_page)
                if case == "registration":
                    start = response(b'<a href="/login-actions/registration?tab_id=private">Register</a>')
                elif case == "foreign-form":
                    start = response(login_page.replace(b"bh-operators-dev", b"other-realm"))
                post_error = error(
                    {
                        "callback": "http://127.0.0.1:18080/callback",
                        "foreign-response": old_form.replace("bh-operators-dev", "other-realm"),
                    }.get(case, old_form),
                    b"<p>unclassified private error</p>" if case == "generic" else recoverable,
                )
                self.addCleanup(post_error.close)
                browser.open.side_effect = (
                    [start, response(login_page), post_error] if case == "registration" else [start, post_error]
                )
                with mock.patch.object(owner, "build_opener", return_value=browser) as open_browser, \
                        mock.patch.object(owner.ssl, "create_default_context"):
                    reason = {
                        "recognized": "operator-form-submit-http-400-keycloak-session",
                        "generic": "operator-form-submit-http-400-keycloak-session",
                        "foreign-response": "operator-form-submit-http-400",
                        "foreign-form": "verified-operator-form",
                        "callback": "operator-callback-http-400",
                        "registration": "operator-form-submit-http-400",
                    }[case]
                    registration = case == "registration"
                    with self.assertRaisesRegex(owner.EnrollmentError, f"^{reason}$") as failure:
                        owner.complete_web_flow(
                            authorization, Path("fixture-ca"), "owner", "private-password", registration,
                            "" if registration else issuer,
                        )
                    self.assertEqual(isinstance(failure.exception, owner.KeycloakSessionError), case in {"recognized", "generic"})
                    open_browser.assert_called_once()
                    if case == "foreign-form":
                        browser.open.assert_called_once()

    def test_reference_groups_keep_the_managed_operator_and_reenroll_after_reset(self):
        tests = Path(__file__).parent
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            policy = root / "tests/policy"
            policy.mkdir(parents=True)
            (root / "tests/lib.sh").write_text(
                'section() { :; }\n'
                'run_consented() { :; }\n'
                'clean_generated_state() { :; }\n'
                'reference_managed_owner() { printf "managed %s\\n" "$*"; exit 88; }\n'
            )
            (policy / "operator-test-certificate.sh").write_text(
                'operator_test_idp_setup() { printf "test issuer\\n"; exit 91; }\n'
                'operator_test_idp_cleanup() { :; }\n'
            )
            (root / "tests/core-bootstrap.sh").write_text('printf "core ready\\n"\n')
            environment = dict(
                os.environ, CI="true", DEMO_ROOT=str(root), ARTIFACT_DIR=str(root),
                XDG_CONFIG_HOME=str(root / "config"), XDG_DATA_HOME=str(root / "data"),
                BASEHARBOR_TEST_RUNTIME="docker", BASEHARBOR_TARGET="test-docker",
                BASEHARBOR_DEMO_REFERENCE_MANAGED_OWNER="1", BASEHARBOR_SOURCE_REF="a" * 40,
                DEMO_ATOMIC_GATE="0", BAHA="/usr/bin/true",
            )
            for gate in ("policy", "connectivity", "reconciliation", "full-destroy", "backup-restore"):
                with self.subTest(gate=gate):
                    result = subprocess.run(
                        ["bash", str(tests / gate / "run.sh")],
                        cwd=root, env=environment, capture_output=True, text=True, timeout=5,
                    )
                    expected = "core ready\nmanaged --fresh\n" if gate == "backup-restore" else "managed \n"
                    self.assertEqual((result.returncode, result.stdout), (88, expected))
                    if gate != "backup-restore":
                        standalone = subprocess.run(
                            ["bash", str(tests / gate / "run.sh")],
                            cwd=root, env=dict(environment, BASEHARBOR_DEMO_REFERENCE_MANAGED_OWNER="0",
                                               DEMO_ATOMIC_GATE="1"),
                            capture_output=True, text=True, timeout=5,
                        )
                        self.assertEqual((standalone.returncode, standalone.stdout), (91, "test issuer\n"))

    def test_managed_owner_answers_both_tenant_and_provider_prompts(self):
        terminal, cli = socket.socketpair()
        with terminal, cli:
            cli.settimeout(1)
            cli.sendall(
                b"1. Recommended: managed Keycloak, tenant baseharbor\r\nSelection [1]: "
                b"Configure it now? [Y/n]: "
                b"2. External OIDC provider\r\nSelection [1]: "
                b"Operator login authorization URL:\r\nhttps://issuer.localhost/path\r\n"
            )
            self.assertEqual(
                owner.get_authorization_url(terminal.fileno(), bytearray()),
                "https://issuer.localhost/path",
            )
            with cli.makefile("rb") as answers:
                self.assertEqual(answers.read(6), b"1\ny\n1\n")

    def test_managed_owner_uses_only_the_fixture_target_ca(self):
        with tempfile.TemporaryDirectory() as temporary, mock.patch.dict(
            os.environ, BASEHARBOR_TARGET="demo-docker", BASEHARBOR_STATE_DIR=""
        ):
            root = Path(temporary).resolve()
            self.assertEqual(
                owner.managed_trust_file(root),
                root / "data/baseharbor/targets/demo-docker/trust/managed-operator-ca.pem",
            )
            ca_dir = root / "data/baseharbor/targets/demo-docker/trust"
            ca_dir.parent.mkdir(parents=True)
            ca_dir.symlink_to(root.parent, target_is_directory=True)
            with self.assertRaisesRegex(owner.EnrollmentError, "^fixture-trust-path$"):
                owner.managed_trust_file(root)

    def test_backup_restore_binary_capture_preserves_stdout_artifact_and_pipe_status(self):
        tests = Path(__file__).parent
        copier = tests / "backup-restore" / "copy_stream.py"
        runner = (tests / "backup-restore" / "run.sh").read_text()
        self.assertIn('python3 "$DEMO_ROOT/tests/backup-restore/copy_stream.py"', runner)
        self.assertIn('run_consented "$BAHA" --verbose app up --yes 2>&1', runner)
        self.assertNotIn('run_consented "$BAHA" --verbose app up --yes 2>&1 | tee ', runner)
        payload = b"runtime output\x00\xff\r\n"
        with tempfile.TemporaryDirectory() as temporary:
            artifact = Path(temporary) / "capture.bin"
            result = subprocess.run(
                [sys.executable, str(copier), str(artifact)], input=payload,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, payload)
            self.assertEqual(artifact.read_bytes(), payload)

            failed_artifact = Path(temporary) / "failed-capture.bin"
            failed = subprocess.run(
                ["bash", "-c", "set -o pipefail; (printf 'partial'; exit 37) | python3 \"$1\" \"$2\"", "bash",
                 str(copier), str(failed_artifact)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False,
            )
            self.assertEqual(failed.returncode, 37)
            self.assertEqual(failed.stdout, b"partial")
            self.assertEqual(failed_artifact.read_bytes(), b"partial")

    def test_backup_restore_authenticates_before_restore_health_verification(self):
        runner = (Path(__file__).parent / "backup-restore" / "run.sh").read_text()
        restore = runner.index('run_consented "$BAHA" app data restore')
        authenticate = runner.index('operator_test_idp_setup dev')
        renew = runner.index('reference_managed_owner --refresh', restore)
        self.assertLess(authenticate, restore)
        self.assertLess(restore, renew)
        self.assertLess(renew, runner.index('"$BAHA" app doctor', restore))
        self.assertLess(renew, runner.index('"$BAHA" app evidence -o json', restore))

    def test_backup_restore_queries_recovered_logs_with_managed_client_identity(self):
        runner = (Path(__file__).parent / "backup-restore" / "run.sh").read_text()
        start = runner.index('loki_tls="$loki_dir/service-access/runtime"')
        end = runner.index('> "$ARTIFACT_DIR/recovery-logs-after-restore.json"', start)
        query = runner[start:end]
        self.assertIn('--cacert "$loki_tls/ca.pem"', query)
        self.assertIn('--cert "$loki_tls/client-cert.pem"', query)
        self.assertIn('--key "$loki_tls/client-key.pem"', query)
        self.assertIn('--resolve "localhost:$loki_port:127.0.0.1"', query)
        self.assertIn('recovery-marker-v0417', query)

    def test_policy_gate_uses_dev_environment_and_secret_safe_diagnostic(self):
        runner = (Path(__file__).parent / "policy" / "run.sh").read_text()
        test_idp = (Path(__file__).parent / "policy" / "operator-test-certificate.sh").read_text()
        self.assertIn('policy_org="$ARTIFACT_DIR/policy-organization"', runner)
        self.assertIn("policy_environment=dev", runner)
        self.assertIn('operator_test_idp_setup "$policy_environment"', runner)
        self.assertIn("organization: demo-policy", runner)
        self.assertIn("operation: read", runner)
        self.assertIn("operations: [read]", runner)
        self.assertLess(runner.index('"$BAHA" platform organization set'), runner.index('"$BAHA" app policy check -e "$policy_environment"'))
        self.assertIn("set -Eeuo pipefail", runner)
        self.assertIn("trap 'policy_unexpected_err \"$LINENO\" \"$BASH_COMMAND\"' ERR", runner)
        self.assertIn("%s:%s: assertion command failed (exit %s): %q", runner)
        self.assertIn('if [ -n "${CI:-}" ]; then', runner)
        self.assertIn("operator_test_idp_setup", runner)
        self.assertIn("operator_test_idp_cleanup", runner)
        self.assertIn('local operator_runtime="${BASEHARBOR_TEST_RUNTIME:-docker}"', test_idp)
        self.assertIn('operator_test_idp_runtime "$operator_runtime" run --detach --cidfile "$cidfile" --name "$name"', test_idp)
        self.assertIn('--label io.baseharbor.test-fixture=baseharbor-operator-idp', test_idp)
        self.assertIn('--label "io.baseharbor.test-fixture-id=$fixture_id"', test_idp)
        self.assertIn('operator_test_idp_runtime "$operator_runtime" logs "$name"', test_idp)
        self.assertNotIn('docker run --detach', test_idp)
        self.assertIn('operator_test_idp_runtime "$runtime" container rm --force "$owner_id"', test_idp)
        self.assertIn('same-name container has no matching fixture ownership label; leaving it untouched', test_idp)
        self.assertIn('local operator_environment="${1:-dev}"', test_idp)
        self.assertIn('tests/policy/seed-operator-auth.py', test_idp)
        setup_body, login_body = test_idp.split('operator_test_idp_login() {', 1)
        self.assertEqual(test_idp.count('tests/policy/seed-operator-auth.py'), 1)
        self.assertLess(
            setup_body.index('tests/policy/seed-operator-auth.py'),
            setup_body.index('operator_test_idp_login "$operator_environment"'),
        )
        self.assertNotIn('seed-operator-auth.py', login_body)
        self.assertIn('"$BAHA" access login -e "$operator_environment" --no-browser', test_idp)
        self.assertNotIn('"$BAHA" access login -e test --no-browser', test_idp)
        self.assertIn('grep -Fxq "Target: $BASEHARBOR_TARGET"', test_idp)
        self.assertIn('grep -Fxq "Environment: $operator_environment"', test_idp)
        self.assertIn('grep -Fxq "Authenticated operator: $user_id"', test_idp)
        self.assertIn('grep -Fxq "Issuer: $BASEHARBOR_OPERATOR_OIDC_ISSUER"', test_idp)
        self.assertIn('BASEHARBOR_OPERATOR_OIDC_ISSUER="$realm_url"', test_idp)
        self.assertIn("BASEHARBOR_OPERATOR_OIDC_CLIENT_ID=baha-ci-test", test_idp)
        self.assertIn('"$BAHA" access login -e "$operator_environment" --no-browser', test_idp)
        self.assertIn('--cert "$BASEHARBOR_OPERATOR_TEST_CERT_FILE"', test_idp)
        self.assertIn('--key "$BASEHARBOR_OPERATOR_TEST_KEY_FILE"', test_idp)
        self.assertIn('"auth-x509-client-username-form"', test_idp)
        self.assertNotRegex(runner, r"(?m)^\s*(?:env|printenv)(?:\s|$)")
        self.assertNotIn("set -x", runner)

        acceptance = (Path(__file__).parents[1] / "scripts" / "acceptance.sh").read_text()
        self.assertIn('detail="$(head -c 512 "$failure_file")"', acceptance)
        report = (Path(__file__).parents[1] / "scripts" / "report.sh").read_text()
        self.assertIn('"$name" "$status" "$detail"', report)

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            fake_baha = root / "baha"
            fake_baha.write_text(
                "#!/usr/bin/env bash\n"
                'if [[ "$1 $2 $3 $4" == "platform organization set --source" ]]; then\n'
                "  printf '{\\\"organization\\\":\\\"demo-policy\\\"}\\n'\n"
                "  exit 0\n"
                "fi\n"
                "exit 37\n"
            )
            fake_baha.chmod(0o755)
            env = os.environ.copy()
            env.pop("CI", None)
            env.update({
                "DEMO_ROOT": str(Path(__file__).parent.parent),
                "ARTIFACT_DIR": str(root / "artifacts"),
                "BAHA": str(fake_baha),
                "BASEHARBOR_TEST_RUNTIME": "static",
                "DEMO_FAILURE_RECORD": str(root / "policy-failure.txt"),
                "DIAGNOSTIC_TEST_SECRET": "must-not-appear",
            })
            result = subprocess.run(
                ["bash", str(Path(__file__).parent / "policy" / "run.sh")],
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            failure_text = (root / "policy-failure.txt").read_text()

            artifacts = root / "acceptance-report"
            artifacts.mkdir()
            results = artifacts / "results.tsv"
            groups = artifacts / "groups.tsv"
            results.write_text("Policy\tFAIL\toperator setup failed\n")
            groups.write_text("policy\tFAIL\t" + failure_text)
            report_result = subprocess.run(
                ["bash", str(Path(__file__).parents[1] / "scripts" / "report.sh"), str(results)],
                text=True,
                capture_output=True,
                check=False,
            )

        self.assertEqual(result.returncode, 37)
        self.assertRegex(result.stderr, r"policy gate unexpected ERR: .*/tests/policy/run\.sh:\d+: assertion command failed \(exit 37\): python3\\ .*copy_stream\.py")
        self.assertEqual(result.stderr.count("policy gate unexpected ERR:"), 1)
        self.assertNotIn("must-not-appear", result.stdout + result.stderr)
        self.assertRegex(
            failure_text,
            r".*/tests/policy/run\.sh:\d+: assertion command failed \(exit 37\): python3\\ .*copy_stream\.py",
        )
        self.assertEqual(report_result.returncode, 1)
        self.assertIn("Acceptance groups", report_result.stdout)
        self.assertIn(failure_text.strip(), report_result.stdout)

    def test_operator_auth_seed_is_private_exact_and_append_only_for_generated_target(self):
        helper = Path(__file__).parent / "policy" / "seed-operator-auth.py"
        workflow = (Path(__file__).parents[1] / ".github" / "workflows" / "pr-config-matrix.yml").read_text()
        self.assertIn("tests/policy/seed-operator-auth.py) selected[policy]=1", workflow)
        with tempfile.TemporaryDirectory() as temporary:
            fixture_root = Path(temporary) / "fixture"
            config_dir = fixture_root / "config" / "baseharbor"
            data_dir = fixture_root / "data"
            fixture_root.mkdir(mode=0o700)
            config_dir.mkdir(parents=True)
            data_dir.mkdir()
            for path in (fixture_root / "config", config_dir, data_dir):
                path.chmod(0o700)
            config_path = config_dir / "config.yaml"
            original = (
                "version: 1\n"
                "default-target: ci-private-override\n"
                "access:\n"
                "    local-docker:\n"
                "        provider: local\n"
                "        reference: local\n"
                "targets:\n"
                "    ci-private-override:\n"
                "        runtime:\n"
                "            provider: docker\n"
                "        access:\n"
                "            reference: local-docker\n"
                "        scope: default\n"
            )
            config_path.write_text(original)
            config_path.chmod(0o600)
            env = dict(os.environ, XDG_CONFIG_HOME=str(fixture_root / "config"),
                       XDG_DATA_HOME=str(data_dir), BASEHARBOR_TEST_RUNTIME="docker",
                       BASEHARBOR_TARGET="ci-private-override")
            args = [sys.executable, str(helper), str(fixture_root), "ci-private-override", "dev",
                    "https://localhost:24444/realms/demo-operator-test", "baha-ci-test", "36444"]
            result = subprocess.run(args, env=env, capture_output=True, text=True, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            seeded = config_path.read_text()
            self.assertTrue(seeded.startswith(original))
            self.assertIn("        operator-auth:\n            dev:\n                provider: external-oidc\n", seeded)
            self.assertIn("                issuer: https://localhost:24444/realms/demo-operator-test\n", seeded)
            self.assertIn("                callback-port: 36444\n", seeded)

            before = seeded
            negative_env = dict(env, BASEHARBOR_STATE_DIR=str(fixture_root / "foreign-state"))
            negative = subprocess.run(args, env=negative_env, capture_output=True, text=True, check=False)
            self.assertNotEqual(negative.returncode, 0)
            self.assertIn("BASEHARBOR_STATE_DIR selects a different state owner", negative.stderr)
            self.assertEqual(config_path.read_text(), before)

    def test_recovery_atomic_bootstrap_does_not_enable_identity_or_management_ui(self):
        resources = json.loads((Path(__file__).parent / "gate-resources.json").read_text())
        recovery = resources["backup-restore"]
        self.assertEqual(recovery["profile"], "recovery")
        self.assertEqual(recovery["guided_selection"], "1,2,8,9,13")
        self.assertEqual(recovery["management_ui"], "none")
        self.assertNotIn("identity.oidc", recovery["capabilities"])
        self.assertNotIn("identity-management-ui", recovery["capabilities"])

    def test_connectivity_reauthenticates_after_companion_adoption(self):
        runner = (Path(__file__).parent / "connectivity" / "run.sh").read_text()
        self.assertIn('operator_test_idp_setup dev', runner)
        self.assertIn('operator_test_idp_cleanup', runner)
        self.assertIn(
            'run_connectivity_step up "$ARTIFACT_DIR/companion-up.txt" run_consented "$BAHA" app up --yes',
            runner,
        )
        self.assertNotIn('run_connectivity_step up "$ARTIFACT_DIR/companion-up.txt" "$BAHA" app up --yes', runner)
        self.assertIn('(cd "$DEMO_ROOT" && operator_test_idp_login dev)', runner)
        self.assertLess(runner.index('pass "Companion Adoption"'), runner.index('operator_test_idp_login dev'))
        self.assertLess(runner.index('operator_test_idp_login dev'), runner.index('"$BAHA" app connection add demo/demo-app'))
        auth_fixture = (Path(__file__).parent / "policy" / "operator-test-certificate.sh").read_text()
        self.assertIn('operator_test_idp_login() {', auth_fixture)
        self.assertIn('"$BAHA" access login -e "$operator_environment" --no-browser', auth_fixture)
        self.assertIn('grep -Fxq "Target: $BASEHARBOR_TARGET"', auth_fixture)
        self.assertIn('grep -Fxq "Environment: $operator_environment"', auth_fixture)
        self.assertIn('grep -Fxq "Issuer: $BASEHARBOR_OPERATOR_OIDC_ISSUER"', auth_fixture)

    def test_reference_connectivity_refreshes_expired_owner_before_companion_doctor(self):
        runner = Path(__file__).parent / "connectivity" / "run.sh"
        for reject_refresh in (False, True):
            with self.subTest(reject_refresh=reject_refresh), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                trace = root / "trace"
                (root / "tests").mkdir()
                (root / "companion-app").mkdir()
                (root / "companion-app/baseharbor.yaml").write_text("name: companion\n")
                (root / "tests/lib.sh").write_text(
                    'section() { :; }\n'
                    'pass() { :; }\n'
                    'run_consented() { "$@"; }\n'
                    'reference_managed_owner() {\n'
                    '  printf "owner %s\\n" "$*" >>"$TRACE"\n'
                    '  if [ "${1:-}" = --refresh ] && [ "$REJECT_REFRESH" = 1 ]; then return 44; fi\n'
                    '  touch "$TRACE-session"\n'
                    '}\n'
                )
                binary = root / "baha"
                binary.write_text(
                    '#!/bin/sh\n'
                    'printf "cli %s\\n" "$*" >>"$TRACE"\n'
                    'case "$*" in\n'
                    '  "app up --yes") rm "$TRACE-session";;\n'
                    '  "app doctor") [ -f "$TRACE-session" ] || exit 42; printf "READY\\n";;\n'
                    '  "app connection add "*) exit 45;;\n'
                    'esac\n'
                )
                binary.chmod(0o700)
                result = subprocess.run(
                    ["bash", str(runner)], cwd=root, capture_output=True, text=True, timeout=5,
                    env=dict(os.environ, TRACE=str(trace), DEMO_ROOT=str(root), ARTIFACT_DIR=str(root),
                             BAHA=str(binary), CONTAINER_CLI="true", REJECT_REFRESH=str(int(reject_refresh)),
                             BASEHARBOR_DEMO_REFERENCE_MANAGED_OWNER="1"),
                )
                commands = trace.read_text().splitlines()
                self.assertEqual(result.returncode, 44 if reject_refresh else 1, result.stderr)
                after_up = commands.index("cli app up --yes") + 1
                self.assertEqual(commands[after_up], "owner --refresh")
                if reject_refresh:
                    self.assertNotIn("cli app doctor", commands)
                    self.assertFalse(any(command.startswith("cli app connection add ") for command in commands))
                else:
                    self.assertEqual(commands[after_up + 1], "cli app doctor")
                    self.assertIn("cli app connection add demo/demo-app companion/companion-app", commands)

    def test_operator_idp_relogin_without_descriptor_fails_closed(self):
        helper = Path(__file__).parent / "policy" / "operator-test-certificate.sh"
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            login_dir = root / "idp"
            login_dir.mkdir()
            login_log = root / "baha-args.txt"
            fake_baha = root / "baha"
            fake_baha.write_text(
                "#!/usr/bin/env bash\n"
                'printf "%s\\n" "$*" >> "$LOGIN_ARGS_LOG"\n'
                'echo "operator auth descriptor missing" >&2\n'
                "exit 23\n"
            )
            fake_baha.chmod(0o755)
            env = os.environ.copy()
            env.update({
                "BAHA": str(fake_baha),
                "LOGIN_ARGS_LOG": str(login_log),
                "DEMO_ROOT": str(Path(__file__).parent.parent),
                "OPERATOR_TEST_IDP_DIR": str(login_dir),
                "OPERATOR_TEST_IDP_USER_ID": "ci-test-subject",
                "BASEHARBOR_OPERATOR_OIDC_ISSUER": "https://localhost:24443/realms/demo-operator-test",
                "BASEHARBOR_OPERATOR_OIDC_CLIENT_ID": "baha-ci-test",
                "BASEHARBOR_OPERATOR_OIDC_CALLBACK_PORT": "36001",
                "BASEHARBOR_TEST_TARGET": "demo-docker",
                "BASEHARBOR_TARGET": "demo-docker",
                "BASEHARBOR_OPERATOR_TEST_CERT_FILE": str(root / "operator.pem"),
                "BASEHARBOR_OPERATOR_TEST_KEY_FILE": str(root / "operator.key"),
            })
            result = subprocess.run(
                ["bash", "-c", f'source "{helper}"; operator_test_idp_login dev'],
                env=env, capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(login_log.read_text().splitlines(), ["access login -e dev --no-browser"])
            self.assertIn("operator auth descriptor missing", result.stderr)

    def test_reconciliation_apply_steps_use_fixture_consent_wrapper(self):
        runner = (Path(__file__).parent / "reconciliation" / "run.sh").read_text()
        self.assertIn('operator_test_idp_setup dev', runner)
        self.assertIn('operator_test_idp_cleanup', runner)
        self.assertIn('reconcile_transcript="$ARTIFACT_DIR/reconcile-insync.txt"', runner)
        self.assertIn('run_consented "$BAHA" app up demo >"$reconcile_transcript" 2>&1', runner)
        self.assertIn('run_consented "$BAHA" app up demo >"$ARTIFACT_DIR/reconcile-missing.txt" 2>&1', runner)
        self.assertNotIn('  "$BAHA" app up demo >', runner)

    def test_reconciliation_renews_expired_owner_between_lifecycle_phases(self):
        runner = Path(__file__).parent / "reconciliation" / "run.sh"
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "tests").mkdir()
            (root / "artifacts").mkdir()
            (root / "tests/lib.sh").write_text(
                'section() { :; }\n'
                'pass() { printf "%s\\n" "$1"; }\n'
                'reference_managed_owner() { touch "$ARTIFACT_DIR/session"; }\n'
                'run_consented() { "$@"; }\n'
                'remove_managed_service_for_reconcile() { :; }\n'
                'container_id_for_service() { printf "fixture-postgres\\n"; }\n'
                'CONTAINER_CLI="$BAHA"\n')
            baha = root / "baha"
            baha.write_text(
                '#!/usr/bin/env bash\nset -euo pipefail\n'
                'session="$ARTIFACT_DIR/session"\n'
                'degraded="$ARTIFACT_DIR/degraded"\n'
                'case "$*" in\n'
                '  "target -o json") echo \'{"target":{"name":"demo-podman"}}\' ;;\n'
                '  "app up"*) test -f "$session"; rm -f "$session" "$degraded" ;;\n'
                '  "stop fixture-postgres") touch "$degraded"; rm -f "$session" ;;\n'
                '  "app doctor")\n'
                '    test -f "$session" || { echo "expired operator" >&2; exit 78; }\n'
                '    if [ -f "$degraded" ]; then echo DEGRADED; exit 1; fi\n'
                '    printf "READY\\npostgres shared isolation\\n" ;;\n'
                '  *) exit 99 ;;\n'
                'esac\n')
            baha.chmod(0o700)
            env = dict(os.environ, DEMO_ROOT=str(root), ARTIFACT_DIR=str(root / "artifacts"),
                       BAHA=str(baha), BASEHARBOR_DEMO_REFERENCE_MANAGED_OWNER="1")
            result = subprocess.run(["bash", str(runner)], env=env, capture_output=True,
                                    text=True, timeout=15, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("Reconciliation MISSING -> CREATE", result.stdout)
            self.assertIn("Reconciliation DEGRADED -> REPAIR", result.stdout)
            self.assertNotIn("expired operator", result.stderr)

    def test_owned_diagnostics_reauthenticate_only_an_existing_fixture_owner(self):
        launcher = (Path(__file__).parents[1] / "scripts/failure-runtime-diagnostics.sh").read_text()
        owner_function = launcher.split("\nverify_existing_reference_owner() (", 1)[1]
        owner_function = "verify_existing_reference_owner() (" + owner_function.split("\n# Failure diagnostics", 1)[0]
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "tests").mkdir()
            (root / "tests/lib.sh").write_text(
                'reference_managed_owner() { printf "existing-owner\\n"; }\n')
            receipt = root / "reference-operator.json"
            env = dict(os.environ, DEMO_ROOT=str(root), BASEHARBOR_DEMO_FIXTURE=str(root),
                       BASEHARBOR_DEMO_REFERENCE_MANAGED_OWNER="1")
            command = ["bash", "-ec", owner_function + "\nverify_existing_reference_owner"]
            for kind, expected in (("absent", ""), ("symlink", ""), ("file", "existing-owner")):
                with self.subTest(kind=kind):
                    receipt.unlink(missing_ok=True)
                    if kind == "symlink":
                        receipt.symlink_to(root / "tests/lib.sh")
                    elif kind == "file":
                        receipt.write_text("{}")
                    result = subprocess.run(command, env=env, text=True, capture_output=True,
                                            check=True, timeout=5)
                    self.assertEqual(result.stdout.strip(), expected)
        self.assertLess(launcher.index("verify_existing_reference_owner >&2"),
                        launcher.index('python3 - "$gate" "$mode"'))

    def test_full_destroy_uses_exact_owner_labels_and_fails_closed_on_listing_errors(self):
        runner = (Path(__file__).parent / "full-destroy" / "run.sh").read_text()
        self.assertIn('operator_test_idp_setup dev', runner)
        self.assertIn('operator_test_idp_cleanup', runner)
        self.assertIn('deployment_registry="$state_root/targets/$BASEHARBOR_TARGET/deployments"', runner)
        self.assertIn('"$BAHA" app list --all-targets | '
                      'python3 "$DEMO_ROOT/tests/backup-restore/copy_stream.py" '
                      '"$ARTIFACT_DIR/full-destroy-before.txt"', runner)
        self.assertNotIn('"$BAHA" --no-color app list --all-targets', runner)
        self.assertNotIn('Error: target \\"$BASEHARBOR_TARGET\\" is not configured', runner)
        self.assertIn('.destroyed == true and .all == true and .preview == false', runner)
        self.assertIn('.status == "PRESERVED" and .resource == "external recovery file"', runner)
        self.assertIn('if [ -e "$XDG_DATA_HOME/baseharbor" ]; then', runner)
        self.assertIn('if [ -e "$XDG_CONFIG_HOME/baseharbor" ]; then', runner)
        self.assertIn('is_target_compose_project "bh-${target_resource_slug}-west-demo-dev"', runner)
        self.assertIn('target_core_compose_project="bh-${target_resource_slug}-core-shared"', runner)
        self.assertIn('target_demo_compose_project="bh-${target_resource_slug}-demo-dev"', runner)
        self.assertIn('target_dev_gateway_compose_project="bh-${target_resource_slug}-dev-gateway-dev"', runner)
        self.assertIn('is_target_compose_project "$docker_project"', runner)
        self.assertIn('is_target_compose_project "$podman_project"', runner)
        self.assertIn('container_names="$("$BASEHARBOR_TEST_RUNTIME" container ls -a --format', runner)
        self.assertIn('network_names="$("$BASEHARBOR_TEST_RUNTIME" network ls --format', runner)
        self.assertIn('volume_names="$("$BASEHARBOR_TEST_RUNTIME" volume ls --format', runner)
        self.assertEqual(runner.count('full-destroy inventory is unverified'), 6)
        self.assertIn('container inspect --format', runner)
        self.assertIn('network inspect --format', runner)
        self.assertIn('volume inspect --format', runner)

        scope_body = runner.split("is_target_compose_project() {", 1)[1].split("\n}", 1)[0]
        for target_slug in ("atomic-docker-full-destroy", "atomic-podman-full-destroy"):
            script = "\n".join((
                f'target_resource_slug="{target_slug}"',
                'target_compose_project="bh-${target_resource_slug}-shared"',
                'target_core_compose_project="bh-${target_resource_slug}-core-shared"',
                'target_demo_compose_project="bh-${target_resource_slug}-demo-dev"',
                'target_dev_gateway_compose_project="bh-${target_resource_slug}-dev-gateway-dev"',
                "is_target_compose_project() {" + scope_body + "\n}",
                'is_target_compose_project "bh-${target_resource_slug}-shared"',
                'is_target_compose_project "bh-${target_resource_slug}-core-shared"',
                'is_target_compose_project "bh-${target_resource_slug}-demo-dev"',
                'is_target_compose_project "bh-${target_resource_slug}-dev-gateway-dev"',
                '! is_target_compose_project "bh-${target_resource_slug}-west-demo-dev"',
                '! is_target_compose_project "bh-unrelated-target-demo-app"',
            ))
            result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False)
            self.assertEqual(result.returncode, 0, f"{target_slug}: {result.stderr}")

    def test_full_destroy_preserves_the_exact_external_recovery_file_in_all_install_modes(self):
        runner = (Path(__file__).parent / "full-destroy" / "run.sh").read_text()
        receipt_check = "jq -e --arg target" + runner.split("\njq -e --arg target", 1)[1].split(
            "\n# Check the exact Target registry", 1
        )[0]
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            target = "demo-test"
            recovery = root / "baseharbor-recovery" / target / "openbao-recovery.json"
            recovery.parent.mkdir(parents=True)
            original = b"operator-held recovery fixture\n"
            recovery.write_bytes(original)
            preserved = {
                "status": "PRESERVED", "resource": "external recovery file", "target": target,
                "detail": f"{recovery}; operator-held recovery material is retained after installation destroy",
            }
            removed = {"status": "REMOVED", "resource": "deployment"}
            receipt = {
                "destroyed": True, "all": True, "preview": False,
                "results": [preserved, removed],
                "provider_change_plan": {"recovery_files_selected_for_deletion": []},
            }
            env = dict(os.environ, XDG_DATA_HOME=temporary, BASEHARBOR_TARGET=target, ARTIFACT_DIR=temporary,
                       fixture_recovery=str(recovery), fixture_recovery_sha=hashlib.sha256(original).hexdigest())
            env.pop("BASEHARBOR_SOURCE_REF", None)
            env.pop("BASEHARBOR_VERSION", None)

            def validate(candidate, had_recovery=True, **install_mode):
                (root / "full-destroy.txt").write_text(json.dumps(candidate))
                return subprocess.run(
                    ["bash", "-ec", receipt_check],
                    env=dict(env, fixture_had_recovery=json.dumps(had_recovery), **install_mode),
                    capture_output=True, text=True,
                )

            for install_mode in ({}, {"BASEHARBOR_SOURCE_REF": "a" * 40}, {"BASEHARBOR_VERSION": "v0.4.28.1"}):
                with self.subTest(install_mode=install_mode):
                    result = validate(receipt, **install_mode)
                    self.assertEqual(result.returncode, 0, result.stderr)
            missing_row = dict(receipt, results=[removed])
            for label, candidate in {
                "selected for deletion": dict(receipt, provider_change_plan={"recovery_files_selected_for_deletion": [preserved]}),
                "reported removal": dict(receipt, results=[*receipt["results"], {
                    "status": "REMOVED", "resource": "recovery-file", "target": target, "detail": str(recovery),
                }]),
                "deletion status": dict(receipt, results=[dict(preserved, status="DELETE"), removed]),
                "wrong preserved detail": dict(receipt, results=[dict(preserved, detail="wrong recovery path"), removed]),
                "wrong target": dict(receipt, results=[dict(preserved, target="other"), removed]),
                "missing recovery row": missing_row,
                "preview": dict(receipt, preview=True),
            }.items():
                with self.subTest(label):
                    self.assertNotEqual(validate(candidate).returncode, 0)
            recovery.write_bytes(b"modified")
            self.assertNotEqual(validate(receipt).returncode, 0)
            recovery.unlink()
            self.assertNotEqual(validate(receipt).returncode, 0)
            self.assertEqual(validate(missing_row, had_recovery=False).returncode, 0)
            self.assertNotEqual(validate(receipt, had_recovery=False).returncode, 0)
            recovery.symlink_to(root / "absent")
            self.assertNotEqual(validate(receipt).returncode, 0)
            self.assertNotEqual(validate(missing_row, had_recovery=False).returncode, 0)

    def test_operator_idp_cleanup_removes_verified_full_id_and_private_state(self):
        helper = Path(__file__).parent / "policy" / "operator-test-certificate.sh"
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            bindir = root / "bin"
            bindir.mkdir()
            present = root / "container-present"
            present.touch()
            container_id = "a" * 64
            fixture_id = "b" * 32
            container_name = "bh-operator-test-idp-unit"
            runtime_log = root / "runtime.log"
            fake_runtime = bindir / "podman"
            fake_runtime.write_text(
                "#!/usr/bin/env bash\n"
                'printf "%s\\n" "$*" >> "$RUNTIME_LOG"\n'
                'case "$1/$2" in\n'
                '  container/ls) [ ! -e "$RUNTIME_PRESENT" ] || printf "%s|%s\\n" "$RUNTIME_ID" "$RUNTIME_NAME" ;;\n'
                '  container/inspect) printf "%s|baseharbor-operator-idp|%s\\n" "$RUNTIME_ID" "$FIXTURE_ID" ;;\n'
                '  container/rm) [ "$3" = --force ] && [ "$4" = "$RUNTIME_ID" ] || exit 28; [ "${FAIL_RM:-0}" != 1 ] || exit 29; rm -f "$RUNTIME_PRESENT" ;;\n'
                '  *) exit 2 ;;\n'
                'esac\n'
            )
            fake_runtime.chmod(0o755)
            private_state = root / "private-state"
            private_state.mkdir()
            (private_state / "operator.key").write_text("ephemeral")
            env = os.environ.copy()
            env.update({
                "PATH": f"{bindir}:{env['PATH']}",
                "RUNTIME_LOG": str(runtime_log),
                "RUNTIME_PRESENT": str(present),
                "RUNTIME_NAME": container_name,
                "RUNTIME_ID": container_id,
                "FIXTURE_ID": fixture_id,
                "OPERATOR_TEST_IDP_NAME": container_name,
                "OPERATOR_TEST_IDP_RUNTIME": "podman",
                "OPERATOR_TEST_IDP_FIXTURE_ID": fixture_id,
                "OPERATOR_TEST_IDP_CONTAINER_ID": container_id,
                "OPERATOR_TEST_IDP_DIR": str(private_state),
                "BASEHARBOR_TEST_RUNTIME": "podman",
            })
            command = (
                f'source "{helper}"; '
                'export OPERATOR_TEST_IDP_NAME OPERATOR_TEST_IDP_RUNTIME OPERATOR_TEST_IDP_DIR; '
                'operator_test_idp_cleanup'
            )
            result = subprocess.run(["bash", "-c", command], env=env, capture_output=True, text=True, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(present.exists())
            self.assertFalse(private_state.exists())
            lines = runtime_log.read_text().splitlines()
            self.assertEqual(len(lines), 4)
            self.assertIn("container ls -a --no-trunc --format", lines[0])
            self.assertIn("container inspect --format", lines[1])
            self.assertEqual(lines[2], f"container rm --force {container_id}")
            self.assertIn("container ls -a --no-trunc --format", lines[3])

    def test_operator_idp_cleanup_preserves_gate_failure_when_removal_fails(self):
        helper = Path(__file__).parent / "policy" / "operator-test-certificate.sh"
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            bindir = root / "bin"
            bindir.mkdir()
            present = root / "container-present"
            present.touch()
            container_id = "c" * 64
            fixture_id = "d" * 32
            container_name = "bh-operator-test-idp-unit"
            fake_runtime = bindir / "podman"
            fake_runtime.write_text(
                "#!/usr/bin/env bash\n"
                'case "$1/$2" in\n'
                '  container/ls) [ ! -e "$RUNTIME_PRESENT" ] || printf "%s|%s\\n" "$RUNTIME_ID" "$RUNTIME_NAME" ;;\n'
                '  container/inspect) printf "%s|baseharbor-operator-idp|%s\\n" "$RUNTIME_ID" "$FIXTURE_ID" ;;\n'
                '  container/rm) exit 29 ;;\n'
                '  *) exit 2 ;;\n'
                'esac\n'
            )
            fake_runtime.chmod(0o755)
            private_state = root / "private-state"
            private_state.mkdir()
            (private_state / "operator.key").write_text("ephemeral")
            env = os.environ.copy()
            env.update({
                "PATH": f"{bindir}:{env['PATH']}",
                "RUNTIME_PRESENT": str(present),
                "RUNTIME_NAME": container_name,
                "RUNTIME_ID": container_id,
                "FIXTURE_ID": fixture_id,
                "OPERATOR_TEST_IDP_NAME": container_name,
                "OPERATOR_TEST_IDP_RUNTIME": "podman",
                "OPERATOR_TEST_IDP_FIXTURE_ID": fixture_id,
                "OPERATOR_TEST_IDP_CONTAINER_ID": container_id,
                "OPERATOR_TEST_IDP_DIR": str(private_state),
            })
            command = (
                f'source "{helper}"; '
                'export OPERATOR_TEST_IDP_NAME OPERATOR_TEST_IDP_RUNTIME OPERATOR_TEST_IDP_FIXTURE_ID OPERATOR_TEST_IDP_CONTAINER_ID OPERATOR_TEST_IDP_DIR; '
                'trap operator_test_idp_cleanup EXIT; exit 37'
            )
            result = subprocess.run(["bash", "-c", command], env=env, capture_output=True, text=True, check=False)
            self.assertEqual(result.returncode, 37)
            self.assertIn("preserving original acceptance failure (exit 37)", result.stderr)
            self.assertFalse(private_state.exists())

    def test_operator_idp_setup_collision_preserves_foreign_container(self):
        helper = Path(__file__).parent / "policy" / "operator-test-certificate.sh"
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            bindir = root / "bin"
            bindir.mkdir()
            runtime_log = root / "runtime.log"
            runtime_name_file = root / "runtime-name"
            foreign_present = root / "foreign-container-present"
            foreign_present.touch()
            foreign_id = "e" * 64
            fake_runtime = bindir / "podman"
            fake_runtime.write_text(
                "#!/usr/bin/env bash\n"
                'printf "%s\\n" "$*" >> "$RUNTIME_LOG"\n'
                'case "$1/$2" in\n'
                '  run/*)\n'
                '    if [[ -v XDG_CONFIG_HOME || -v XDG_DATA_HOME ]]; then exit 92; fi\n'
                '    while (($#)); do\n'
                '      if [ "$1" = --name ]; then printf "%s\\n" "$2" > "$RUNTIME_NAME_FILE"; fi\n'
                '      shift\n'
                '    done\n'
                '    exit 125 ;;\n'
                '  container/ls) [ ! -e "$FOREIGN_PRESENT" ] || printf "%s|%s\\n" "$FOREIGN_ID" "$(cat "$RUNTIME_NAME_FILE")" ;;\n'
                '  container/inspect) printf "%s|someone-else|not-this-fixture\\n" "$FOREIGN_ID" ;;\n'
                '  container/rm) echo "unexpected removal" >> "$RUNTIME_LOG"; exit 90 ;;\n'
                '  *) exit 2 ;;\n'
                'esac\n'
            )
            fake_runtime.chmod(0o755)
            env = os.environ.copy()
            env.update({
                "PATH": f"{bindir}:{env['PATH']}",
                "RUNTIME_LOG": str(runtime_log),
                "RUNTIME_NAME_FILE": str(runtime_name_file),
                "FOREIGN_PRESENT": str(foreign_present),
                "FOREIGN_ID": foreign_id,
                "BASEHARBOR_TEST_RUNTIME": "podman",
                "RUNNER_TEMP": str(root),
                "BASEHARBOR_TARGET": "demo-podman",
                "XDG_CONFIG_HOME": str(root / "config"),
                "XDG_DATA_HOME": str(root / "data"),
            })
            command = (
                f'source "{helper}"; '
                'trap operator_test_idp_cleanup EXIT; '
                'operator_test_idp_setup dev'
            )
            result = subprocess.run(["bash", "-c", command], env=env, capture_output=True, text=True, check=False)
            self.assertEqual(result.returncode, 125, result.stderr)
            self.assertTrue(foreign_present.exists())
            self.assertNotIn("container/rm", runtime_log.read_text())
            self.assertIn("same-name container has no matching fixture ownership label; leaving it untouched", result.stderr)

    def test_backup_restore_checks_topology_immediately_and_after_recovery(self):
        runner = (Path(__file__).parent / "backup-restore" / "run.sh").read_text()
        self.assertIn("set -Eeuo pipefail", runner)
        self.assertIn('trap \'backup_unexpected_err "$LINENO" "$?" "$BASH_COMMAND"\' ERR', runner)
        self.assertIn("backup-restore gate unexpected ERR: line=%s exit=%s", runner)
        restore = runner.index('run_consented "$BAHA" app data restore')
        immediate = runner.index('--output "$ARTIFACT_DIR/native-topology-immediate-restore.json"')
        doctor = runner.index('"$BAHA" app doctor > "$ARTIFACT_DIR/restore-doctor.txt"')
        evidence = runner.index('"$BAHA" app evidence -o json > "$ARTIFACT_DIR/recovery-evidence-after-restore.json"')
        later = runner.index('--output "$ARTIFACT_DIR/native-topology-after-restore.json"')
        self.assertLess(restore, immediate)
        self.assertLess(immediate, doctor)
        self.assertLess(doctor, evidence)
        self.assertLess(evidence, later)

    def test_guided_checks_the_managed_owner_before_each_authenticated_read(self):
        guided = (Path(__file__).parent / "guided" / "run.sh").read_text()
        self.assertIn('reference_managed_owner >&2 || return', guided)
        for command in ("app status --verbose", "app doctor", "system domain",
                        "system credentials", "app status -o json"):
            with self.subTest(command=command):
                self.assertIn(f"read_guided_state {command}", guided)
                self.assertNotIn(f'"$BAHA" {command}', guided)

    def test_source_only_targets_are_registered_before_managed_core(self):
        tests = Path(__file__).parent
        gates = json.loads((tests / "gates.json").read_text())
        names = [gate["name"] for gate in gates]
        for gate in ("shell-ux", "init", "mcp"):
            with self.subTest(gate=gate):
                self.assertLess(names.index(gate), names.index("config-matrix"))
                self.assertLess(names.index(gate), names.index("guided"))

    def test_full_journey_resets_prior_sql_runtime_before_backup_restore(self):
        tests = Path(__file__).parent
        runner = (tests / "backup-restore" / "run.sh").read_text()
        gates = json.loads((tests / "gates.json").read_text())
        names = [gate["name"] for gate in gates]
        self.assertLess(names.index("data-capabilities"), names.index("backup-restore"))

        guard = 'if [ "${DEMO_ATOMIC_GATE:-0}" != "1" ]; then'
        start = runner.index(guard)
        reset = runner[start:runner.index("\nfi", start)]
        self.assertIn('run_consented "$BAHA" platform destroy --yes', reset)
        self.assertIn('test ! -e "$XDG_DATA_HOME/baseharbor"', reset)
        self.assertIn('"$BAHA" target new "$BASEHARBOR_TARGET"', reset)
        self.assertIn('bash "$DEMO_ROOT/tests/core-bootstrap.sh"', reset)
        self.assertLess(reset.index('run_consented "$BAHA" platform destroy --yes'), reset.index('"$BAHA" target new'))
        self.assertLess(reset.index('"$BAHA" target new'), reset.index('tests/core-bootstrap.sh'))
        self.assertLess(runner.index('bash "$DEMO_ROOT/tests/core-bootstrap.sh"'), runner.index('"$BAHA" app setup init demo'))
        self.assertIn("Atomic gates already receive that isolated setup", runner)

    def test_retained_restore_preserves_deployment_owner_before_restore(self):
        runner = (Path(__file__).parent / "backup-restore" / "run.sh").read_text()
        branch_start = runner.index('if [ "${BASEHARBOR_DEMO_RECOVERY_MODE:-retained}" = fresh-owner ]; then')
        restore = runner.index('run_consented "$BAHA" app data restore', branch_start)
        recovery_setup = runner[branch_start:restore]

        # Only fresh-owner recovery may destroy the deployment owner. In
        # retained mode, app restore's own scoped reset replaces runtime/data
        # while preserving the canonical deployment identity.
        destroy_commands = [
            line.strip()
            for line in recovery_setup.splitlines()
            if 'run_consented "$BAHA" app setup destroy' in line
        ]
        self.assertEqual(destroy_commands, ['run_consented "$BAHA" app setup destroy --yes'])
        self.assertNotIn("\n  else\n", recovery_setup)
        self.assertIn("Restore performs its own scoped reset", runner[restore - 200:restore])

    def test_fixture_cwd_allows_only_registered_core_bootstrap_project(self):
        with tempfile.TemporaryDirectory() as temporary:
            runner_temp = Path(temporary)
            demo = runner_temp / "demo"
            project = runner_temp / "baseharbor-core-bootstrap.123"
            unrelated = runner_temp / "unrelated-project"
            demo.mkdir()
            project.mkdir()
            unrelated.mkdir()
            with mock.patch.dict(os.environ, {
                "RUNNER_TEMP": str(runner_temp),
                "BASEHARBOR_DEMO_ALLOWED_PROJECT_ROOT": str(project),
            }):
                fixture.validate_fixture_cwd(project, demo)
                fixture.validate_fixture_cwd(demo, demo)
                with self.assertRaises(ValueError):
                    fixture.validate_fixture_cwd(unrelated, demo)

    def test_fixture_cwd_rejects_unregistered_or_misplaced_project(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            demo = root / "demo"
            runner_temp = root / "runner"
            project = runner_temp / "not-core-bootstrap.123"
            demo.mkdir()
            runner_temp.mkdir()
            project.mkdir()
            with mock.patch.dict(os.environ, {
                "RUNNER_TEMP": str(runner_temp),
                "BASEHARBOR_DEMO_ALLOWED_PROJECT_ROOT": str(project),
            }):
                with self.assertRaises(ValueError):
                    fixture.validate_fixture_cwd(project, demo)

    def refusal(self):
        return {"contract_version": "v1", "error": {"code": "approval_required", "cause": "impact-confirmation-required", "details": {"scope": {"version": "baseharbor.provider-impact-scope/v1", "plan_id": "a" * 64, "confirmations_required": 2, "complete": False, "destructive": True}}}}

    def test_current_two_stages_with_separate_data_decision(self):
        consent = fixture.current_consent(self.refusal())
        self.assertTrue(consent["first"] and consent["second"] and consent["delete_data"])

    def test_partial_stale_and_other_errors_cannot_be_acknowledged(self):
        for code in ("conflict", "execution_failed", "validation_failed"):
            value = self.refusal()
            value["error"]["code"] = code
            with self.assertRaises(ValueError):
                fixture.current_consent(value)
        value = self.refusal()
        value["error"]["cause"] = "stale-impact-consent"
        with self.assertRaises(ValueError):
            fixture.current_consent(value)

    def test_missing_plan_or_incomplete_single_stage_is_rejected(self):
        for change in ({"plan_id": ""}, {"confirmations_required": 1}, {"complete": "false"}):
            value = self.refusal()
            value["error"]["details"]["scope"].update(change)
            with self.assertRaises(ValueError):
                fixture.current_consent(value)

    def candidate_refusal(self, digest):
        return {
            "contract_version": "v1",
            "error": {
                "code": "validation_failed",
                "message": "candidate submission requires an explicit operator/automation consent (--confirm-candidate); refusing to record deployment state",
                "next": f"Re-run with --confirm-candidate {digest} to acknowledge this exact submission.",
            },
        }

    def test_candidate_consent_accepts_only_documented_exact_digest(self):
        digest = "c" * 64
        self.assertEqual(fixture.candidate_confirmation(self.candidate_refusal(digest)), digest)
        wrapped = self.candidate_refusal(digest)
        direct = wrapped["error"]["message"]
        wrapped["error"]["message"] = "record deployment before mutation: " + direct
        self.assertEqual(fixture.candidate_confirmation(wrapped), digest)
        nested = self.candidate_refusal(digest)
        nested["error"]["message"] = "record deployment before mutation: " + direct + ": " + direct
        self.assertEqual(fixture.candidate_confirmation(nested), digest)
        for change in (
            {"contract_version": "v2"},
            {"error": {"code": "execution_failed"}},
            {"error": {"next": "Re-run --confirm-candidate " + digest}},
        ):
            value = self.candidate_refusal(digest)
            value.update(change)
            with self.assertRaises(ValueError):
                fixture.candidate_confirmation(value)

    def test_candidate_consent_rejects_unrecognized_wrapped_message(self):
        value = self.candidate_refusal("e" * 64)
        value["error"]["message"] = "unexpected preflight: " + value["error"]["message"]
        with self.assertRaises(ValueError):
            fixture.candidate_confirmation(value)

    def test_fixture_retries_only_with_reported_candidate_digest(self):
        digest = "d" * 64
        value = self.candidate_refusal(digest)
        value["error"]["message"] = "record deployment before mutation: " + value["error"]["message"]
        refusal = subprocess.CompletedProcess([], 1, b"", json.dumps(value).encode())
        success = subprocess.CompletedProcess([], 0, b"accepted\n", b"")
        seen_args = []
        replies = iter((refusal, success))

        def run(args, **_kwargs):
            seen_args.append(list(args))
            return next(replies)

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            demo = root / "demo"
            fixture_root = root / "fixture"
            binary = root / "bin" / "baha"
            for path in (demo, fixture_root / "data", fixture_root / "config", binary.parent):
                path.mkdir(parents=True, exist_ok=True)
            binary.write_text("fixture binary")
            original_cwd = Path.cwd()
            os.chdir(demo)
            try:
                with mock.patch.dict(os.environ, {
                    "BASEHARBOR_DEMO_FIXTURE": str(fixture_root),
                    "DEMO_ROOT": str(demo),
                    "XDG_DATA_HOME": str(fixture_root / "data"),
                    "XDG_CONFIG_HOME": str(fixture_root / "config"),
                    "BAHA": str(binary),
                }), mock.patch.object(sys, "argv", [str(root / "tests" / "fixture-consent.py"), str(binary), "up", "--yes"]), \
                     mock.patch.object(subprocess, "run", side_effect=run), \
                     contextlib.redirect_stdout(io.TextIOWrapper(io.BytesIO())), \
                     contextlib.redirect_stderr(io.TextIOWrapper(io.BytesIO())):
                    self.assertEqual(fixture.main(), 0)
            finally:
                os.chdir(original_cwd)
        first, second = seen_args
        self.assertNotIn("--confirm-candidate", first)
        self.assertEqual(second[-2:], ["--confirm-candidate", digest])
        self.assertEqual(second.count("--json"), 1)

    def test_fixture_acknowledges_recomputed_candidate_after_provider_plan(self):
        initial_digest, recomputed_digest = "f" * 64, "9" * 64
        first_candidate = subprocess.CompletedProcess([], 1, b"", json.dumps(self.candidate_refusal(initial_digest)).encode())
        provider_plan = subprocess.CompletedProcess([], 1, b"", json.dumps(self.refusal()).encode())
        refreshed_candidate = subprocess.CompletedProcess([], 1, b"", json.dumps(self.candidate_refusal(recomputed_digest)).encode())
        success = subprocess.CompletedProcess([], 0, b"deployed\n", b"")
        seen = []
        replies = iter((first_candidate, provider_plan, refreshed_candidate, success))

        def run(args, **kwargs):
            seen.append((list(args), kwargs["env"].get("BASEHARBOR_PROVIDER_CHANGE_CONSENT")))
            return next(replies)

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            demo = root / "demo"
            fixture_root = root / "fixture"
            binary = root / "bin" / "baha"
            for path in (demo, fixture_root / "data", fixture_root / "config", binary.parent):
                path.mkdir(parents=True, exist_ok=True)
            binary.write_text("fixture binary")
            original_cwd = Path.cwd()
            os.chdir(demo)
            try:
                with mock.patch.dict(os.environ, {
                    "BASEHARBOR_DEMO_FIXTURE": str(fixture_root),
                    "DEMO_ROOT": str(demo),
                    "XDG_DATA_HOME": str(fixture_root / "data"),
                    "XDG_CONFIG_HOME": str(fixture_root / "config"),
                    "BAHA": str(binary),
                }), mock.patch.object(sys, "argv", [str(root / "tests" / "fixture-consent.py"), str(binary), "up", "--yes"]), \
                     mock.patch.object(subprocess, "run", side_effect=run), \
                     contextlib.redirect_stdout(io.TextIOWrapper(io.BytesIO())), \
                     contextlib.redirect_stderr(io.TextIOWrapper(io.BytesIO())):
                    self.assertEqual(fixture.main(), 0)
            finally:
                os.chdir(original_cwd)

        self.assertEqual(len(seen), 4)
        self.assertEqual(seen[1][0][-2:], ["--confirm-candidate", initial_digest])
        self.assertIsNone(seen[1][1])
        self.assertIsNotNone(seen[2][1])
        self.assertEqual(seen[2][0][-2:], ["--confirm-candidate", initial_digest])
        self.assertEqual(seen[3][0][-2:], ["--confirm-candidate", recomputed_digest])
        self.assertEqual(seen[3][0].count("--confirm-candidate"), 1)
        self.assertIsNotNone(seen[3][1])

    def test_set_candidate_confirmation_replaces_stale_digest(self):
        args = ["baha", "up", "--confirm-candidate", "a" * 64, "--json"]
        self.assertEqual(
            fixture.set_candidate_confirmation(args, "b" * 64),
            ["baha", "up", "--json", "--confirm-candidate", "b" * 64],
        )
        with self.assertRaises(ValueError):
            fixture.set_candidate_confirmation(["baha", "up", "--confirm-candidate"], "b" * 64)

    def test_candidate_confirmation_from_text_is_exact_and_fail_closed(self):
        digest = "b" * 64
        marker = (
            "record deployment before mutation: candidate submission requires an "
            "explicit operator/automation consent (--confirm-candidate); refusing to "
            "record deployment state"
        )
        text = f"{marker}\n  Re-run with --confirm-candidate {digest} to acknowledge this exact submission.\n"
        self.assertEqual(fixture.candidate_confirmation_from_text(text), digest)
        with self.assertRaises(ValueError):
            fixture.candidate_confirmation_from_text(
                f"unrelated failure\n  Re-run with --confirm-candidate {digest} to acknowledge this exact submission.\n"
            )
        with self.assertRaises(ValueError):
            fixture.candidate_confirmation_from_text(
                f"{marker}\nRe-run with --confirm-candidate {digest} to acknowledge this exact submission.\n"
            )

    def test_main_retries_plain_text_refusal_with_reported_digest(self):
        digest = "0" * 64
        marker = (
            "record deployment before mutation: candidate submission requires an "
            "explicit operator/automation consent (--confirm-candidate); refusing to "
            "record deployment state"
        )
        refusal = subprocess.CompletedProcess(
            [], 1, b"", f"{marker}\n  Re-run with --confirm-candidate {digest} to acknowledge this exact submission.\n".encode()
        )
        success = subprocess.CompletedProcess([], 0, b"accepted\n", b"")
        replies = iter((refusal, success))
        seen = []

        def run(args, **_kwargs):
            seen.append(list(args))
            return next(replies)

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            demo = root / "demo"
            fixture_root = root / "fixture"
            binary = root / "bin" / "baha"
            for path in (demo, fixture_root / "data", fixture_root / "config", binary.parent):
                path.mkdir(parents=True, exist_ok=True)
            binary.write_text("fixture binary")
            original_cwd = Path.cwd()
            os.chdir(demo)
            try:
                with mock.patch.dict(os.environ, {
                    "BASEHARBOR_DEMO_FIXTURE": str(fixture_root),
                    "DEMO_ROOT": str(demo),
                    "XDG_DATA_HOME": str(fixture_root / "data"),
                    "XDG_CONFIG_HOME": str(fixture_root / "config"),
                    "BAHA": str(binary),
                }), mock.patch.object(sys, "argv", [str(root / "fixture-consent.py"), str(binary), "up", "--yes"]), \
                     mock.patch.object(subprocess, "run", side_effect=run), \
                     contextlib.redirect_stdout(io.TextIOWrapper(io.BytesIO())), \
                     contextlib.redirect_stderr(io.TextIOWrapper(io.BytesIO())):
                    self.assertEqual(fixture.main(), 0)
            finally:
                os.chdir(original_cwd)
        self.assertEqual(len(seen), 2)
        self.assertNotIn("--confirm-candidate", seen[0])
        self.assertEqual(seen[1][-2:], ["--confirm-candidate", digest])

    def immutability_refusal(self):
        return {
            "contract_version": "v1",
            "error": {
                "code": "internal_error",
                "message": "candidate is already persisted with consent and is immutable; a second identical submission is refused, apply a changed source to record a new candidate",
            },
        }

    def test_candidate_already_immutable_accepts_only_documented_message(self):
        self.assertTrue(fixture.candidate_already_immutable(self.immutability_refusal()))
        # Any other refusal code or message must not be accepted as a no-op.
        # Any other refusal code or message must not be accepted as a no-op,
        # including any near-match that merely contains the documented phrases
        # as a substring (prefix, suffix, or inserted text).
        for change in (
            {"contract_version": "v2"},
            {"error": {"code": "validation_failed"}},
            {"error": {"message": "some other internal failure"}},
            {},
            {"contract_version": "v1", "error": {"code": "internal_error",
                "message": "candidate is already persisted with consent and is immutable; a second identical submission is refused, apply a changed source to record a new candidate X"}},
            {"contract_version": "v1", "error": {"code": "internal_error",
                "message": "X candidate is already persisted with consent and is immutable; a second identical submission is refused, apply a changed source to record a new candidate"}},
            {"contract_version": "v1", "error": {"code": "internal_error",
                "message": "candidate is already persisted with consent and is immutable; a second identical submission is refused, apply a changed source to record a new candidate\n"}},
            {"contract_version": "v1", "error": {"code": "internal_error",
                "message": "candidate is already persisted with consent and is immutable\na second identical submission is refused, apply a changed source to record a new candidate"}},
            {"contract_version": "v1", "error": {"code": "internal_error",
                "message": "candidate is already persisted with consent and is immutable; a second identical submission is refused, apply a changed source to record a new candidate; and more"}},
        ):
            with self.subTest(change=change):
                self.assertFalse(fixture.candidate_already_immutable(change))

    def test_main_treats_immutable_reapply_as_success(self):
        message = self.immutability_refusal()["error"]["message"]
        refusal = subprocess.CompletedProcess([], 1, b"", f"Error\n  {message}\n".encode())
        seen_args = []

        def run(args, **_kwargs):
            seen_args.append(list(args))
            return refusal

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            demo = root / "demo"
            fixture_root = root / "fixture"
            binary = root / "bin" / "baha"
            for path in (demo, fixture_root / "data", fixture_root / "config", binary.parent):
                path.mkdir(parents=True, exist_ok=True)
            binary.write_text("fixture binary")
            original_cwd = Path.cwd()
            os.chdir(demo)
            try:
                with mock.patch.dict(os.environ, {
                    "BASEHARBOR_DEMO_FIXTURE": str(fixture_root),
                    "DEMO_ROOT": str(demo),
                    "XDG_DATA_HOME": str(fixture_root / "data"),
                    "XDG_CONFIG_HOME": str(fixture_root / "config"),
                    "BAHA": str(binary),
                }), mock.patch.object(sys, "argv", [str(root / "tests" / "fixture-consent.py"), str(binary), "app", "up", "demo"]), \
                     mock.patch.object(subprocess, "run", side_effect=run), \
                     contextlib.redirect_stdout(io.TextIOWrapper(io.BytesIO())), \
                     contextlib.redirect_stderr(io.TextIOWrapper(io.BytesIO())):
                    self.assertEqual(fixture.main(), 0)
            finally:
                os.chdir(original_cwd)
        # The fixture recognized the exact Core human error and returned success
        # directly (no re-run needed: a re-run would re-hit the gate).
        self.assertEqual(len(seen_args), 1)
        self.assertEqual(seen_args[0], [str(binary), "app", "up", "demo", "-o", "json"])

    def test_app_up_uses_json_for_bundled_provider_plan_and_candidate(self):
        digest = "4" * 64
        plan = {
            "version": "baseharbor.provider-impact/v1",
            "target": "demo-docker",
            "revision": "6" * 64,
            "plan_id": "5" * 64,
            "complete": False,
            "confirmations_required": 2,
            "destructive": False,
            "attention": "Achtung",
            "impacts": [{"operation": "add"}],
        }
        provider_refusal = subprocess.CompletedProcess([], 1, b"", json.dumps({
            "contract_version": "v1",
            "error": {
                "code": "approval_required",
                "cause": "impact-confirmation-required",
                "details": plan,
                "next": (
                    "Review the current concrete provider impact plan and explicitly acknowledge its required stages; "
                    f"data deletion requires separate explicit consent. Candidate: --confirm-candidate {digest}"
                ),
            },
        }).encode())
        success = subprocess.CompletedProcess([], 0, b'{"ready":true}\n', b"")
        replies = iter((provider_refusal, success))
        seen = []

        def run(args, **kwargs):
            seen.append((list(args), kwargs["env"].get("BASEHARBOR_PROVIDER_CHANGE_CONSENT")))
            return next(replies)

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            demo = root / "demo"
            fixture_root = root / "fixture"
            binary = root / "bin" / "baha"
            for path in (demo, fixture_root / "data", fixture_root / "config", binary.parent):
                path.mkdir(parents=True, exist_ok=True)
            binary.write_text("fixture binary")
            original_cwd = Path.cwd()
            os.chdir(demo)
            try:
                with mock.patch.dict(os.environ, {
                    "BASEHARBOR_DEMO_FIXTURE": str(fixture_root),
                    "DEMO_ROOT": str(demo),
                    "XDG_DATA_HOME": str(fixture_root / "data"),
                    "XDG_CONFIG_HOME": str(fixture_root / "config"),
                    "BAHA": str(binary),
                    "BASEHARBOR_TARGET": "demo-docker",
                }), mock.patch.object(sys, "argv", [str(root / "fixture-consent.py"), str(binary), "app", "up", "demo"]), \
                     mock.patch.object(subprocess, "run", side_effect=run), \
                     contextlib.redirect_stdout(io.TextIOWrapper(io.BytesIO())), \
                     contextlib.redirect_stderr(io.TextIOWrapper(io.BytesIO())):
                    self.assertEqual(fixture.main(), 0)
            finally:
                os.chdir(original_cwd)

        self.assertEqual(len(seen), 2)
        self.assertEqual(seen[0][0], [str(binary), "app", "up", "demo", "-o", "json"])
        self.assertEqual(seen[1][0], [str(binary), "app", "up", "demo", "-o", "json", "--confirm-candidate", digest])
        self.assertIsNone(seen[0][1])
        self.assertEqual(json.loads(seen[1][1]), {
            "plan_id": "5" * 64, "first": True, "second": True, "delete_data": False,
        })

    def test_provider_plan_text_requires_exact_refusal_and_complete_current_frame(self):
        plan = {
            "version": "baseharbor.provider-impact/v1",
            "target": "demo-docker",
            "revision": "6" * 64,
            "plan_id": "5" * 64,
            "complete": False,
            "attention": "Achtung",
            "confirmations_required": 2,
            "destructive": False,
            "impacts": [{"operation": "add"}],
        }
        stdout = "Applying demo\n" + fixture._PROVIDER_PLAN_HEADER + json.dumps(plan, indent=2) + "\n"
        accepted = fixture.provider_plan_from_text(stdout, fixture._PROVIDER_PLAN_REFUSAL, "demo-docker")
        self.assertEqual(accepted, {
            "plan_id": "5" * 64, "first": True, "second": True, "delete_data": False,
        })

        rejected = (
            (stdout, "Error: approval required\n", "demo-docker"),
            ("review\n" + json.dumps(plan) + "\n", fixture._PROVIDER_PLAN_REFUSAL, "demo-docker"),
            (stdout + json.dumps(plan) + "\n", fixture._PROVIDER_PLAN_REFUSAL, "demo-docker"),
            (stdout.replace('"target": "demo-docker"', '"target": "other"'),
             fixture._PROVIDER_PLAN_REFUSAL, "demo-docker"),
            (stdout.replace('"revision": "' + "6" * 64 + '"', '"revision": "stale"'),
             fixture._PROVIDER_PLAN_REFUSAL, "demo-docker"),
            (stdout.replace('"target": "demo-docker"', '"target": "demo-docker",\n  "target": "demo-docker"'),
             fixture._PROVIDER_PLAN_REFUSAL, "demo-docker"),
            (stdout + "Apply these changes? [y/N] y\n", fixture._PROVIDER_PLAN_REFUSAL, "demo-docker"),
        )
        for candidate_stdout, candidate_stderr, target in rejected:
            with self.subTest(stderr=candidate_stderr, stdout=candidate_stdout[-80:]):
                with self.assertRaises(ValueError):
                    fixture.provider_plan_from_text(candidate_stdout, candidate_stderr, target)

    def test_main_does_not_retry_unrelated_failure_with_plan_shaped_stdout(self):
        plan = {
            "version": "baseharbor.provider-impact/v1", "target": "demo-docker",
            "revision": "6" * 64, "plan_id": "5" * 64, "complete": False,
            "attention": "Achtung", "confirmations_required": 2, "destructive": False,
            "impacts": [{"operation": "add"}],
        }
        refusal = subprocess.CompletedProcess(
            [], 37, (fixture._PROVIDER_PLAN_HEADER + json.dumps(plan, indent=2) + "\n").encode(),
            b"Error: unrelated deployment failure\n",
        )
        seen = []

        def run(args, **kwargs):
            seen.append((list(args), kwargs["env"].get("BASEHARBOR_PROVIDER_CHANGE_CONSENT")))
            return refusal

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            demo = root / "demo"
            fixture_root = root / "fixture"
            binary = root / "bin" / "baha"
            for path in (demo, fixture_root / "data", fixture_root / "config", binary.parent):
                path.mkdir(parents=True, exist_ok=True)
            binary.write_text("fixture binary")
            original_cwd = Path.cwd()
            os.chdir(demo)
            try:
                with mock.patch.dict(os.environ, {
                    "BASEHARBOR_DEMO_FIXTURE": str(fixture_root), "DEMO_ROOT": str(demo),
                    "XDG_DATA_HOME": str(fixture_root / "data"), "XDG_CONFIG_HOME": str(fixture_root / "config"),
                    "BAHA": str(binary), "BASEHARBOR_TARGET": "demo-docker",
                }), mock.patch.object(sys, "argv", [str(root / "fixture-consent.py"), str(binary), "app", "up", "demo"]), \
                     mock.patch.object(subprocess, "run", side_effect=run), \
                     contextlib.redirect_stdout(io.TextIOWrapper(io.BytesIO())), \
                     contextlib.redirect_stderr(io.TextIOWrapper(io.BytesIO())):
                    self.assertEqual(fixture.main(), 37)
            finally:
                os.chdir(original_cwd)
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0][0], [str(binary), "app", "up", "demo", "-o", "json"])
        self.assertIsNone(seen[0][1])

    def test_immutable_noop_precedes_plan_text_consent(self):
        message = fixture.candidate_already_immutable_from_text
        self.assertTrue(message("Error\n  candidate is already persisted with consent and is immutable; "
                                "a second identical submission is refused, apply a changed source "
                                "to record a new candidate\n"))
        plan = {
            "version": "baseharbor.provider-impact/v1", "target": "demo-docker",
            "revision": "6" * 64, "plan_id": "5" * 64, "complete": False,
            "attention": "Achtung", "confirmations_required": 2, "destructive": False, "impacts": [],
        }
        no_op = subprocess.CompletedProcess(
            [], 1, (fixture._PROVIDER_PLAN_HEADER + json.dumps(plan, indent=2) + "\n").encode(),
            ("Error\n  candidate is already persisted with consent and is immutable; "
             "a second identical submission is refused, apply a changed source "
             "to record a new candidate\n").encode(),
        )
        seen = []

        def run(args, **kwargs):
            seen.append((list(args), kwargs["env"].get("BASEHARBOR_PROVIDER_CHANGE_CONSENT")))
            return no_op

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            demo = root / "demo"
            fixture_root = root / "fixture"
            binary = root / "bin" / "baha"
            for path in (demo, fixture_root / "data", fixture_root / "config", binary.parent):
                path.mkdir(parents=True, exist_ok=True)
            binary.write_text("fixture binary")
            original_cwd = Path.cwd()
            os.chdir(demo)
            try:
                with mock.patch.dict(os.environ, {
                    "BASEHARBOR_DEMO_FIXTURE": str(fixture_root), "DEMO_ROOT": str(demo),
                    "XDG_DATA_HOME": str(fixture_root / "data"), "XDG_CONFIG_HOME": str(fixture_root / "config"),
                    "BAHA": str(binary), "BASEHARBOR_TARGET": "demo-docker",
                }), mock.patch.object(sys, "argv", [str(root / "fixture-consent.py"), str(binary), "app", "up", "demo"]), \
                     mock.patch.object(subprocess, "run", side_effect=run), \
                     contextlib.redirect_stdout(io.TextIOWrapper(io.BytesIO())), \
                     contextlib.redirect_stderr(io.TextIOWrapper(io.BytesIO())):
                    self.assertEqual(fixture.main(), 0)
            finally:
                os.chdir(original_cwd)
        self.assertEqual(len(seen), 1)
        self.assertIsNone(seen[0][1])

    def test_explicit_installation_remainder_cannot_expand_or_retry_failed_mutation(self):
        first, second = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"
        child = lambda value: {"scope": {"owner": {"subject": value}}}
        previous = {"all": True, "scope": self.refusal()["error"]["details"]["scope"],
                    "application_resets": [child(first), child(second)], "resources": [{"target": "owned", "project": "owned", "kind": "volume", "name": "owned"}],
                    "local_state_selected_for_deletion": [{"reference": "/isolated/state"}]}
        previous["scope"]["owner"] = {"owner": "installation.destroy"}
        current = copy.deepcopy(previous)
        current["scope"]["plan_id"] = "b" * 64
        current["application_resets"] = [child(second)]
        current["continuation"] = {"previous_plan_id": "a" * 64, "completed_deployment_ids": [first]}
        report = {"all": True, "preview": False, "destroyed": False, "results": [{"status": "REMOVED"}]}

        def result(plan=current, progress=report):
            value = self.refusal()
            value["error"]["details"] = plan
            return subprocess.CompletedProcess([], 1, json.dumps(progress).encode(), json.dumps(value).encode())

        self.assertEqual(fixture.installation_remainder(previous, result()), current)
        diagnostic = {"status": "SKIPPED", "diagnostic": "unregistered-deployment-state", "target": "owned", "resource": "deployment orphan", "detail": "No runtime owner inferred; selected local state explicitly disclosed"}
        disclosed_previous = {**previous, "discovery": [diagnostic]}
        disclosed_current = {**current, "discovery": [diagnostic]}
        progress = {**report, "results": report["results"] + [diagnostic]}
        self.assertEqual(fixture.installation_remainder(disclosed_previous, result(disclosed_current, progress)), disclosed_current)
        runtime_diagnostic = {**diagnostic, "diagnostic": "unregistered-target-runtime", "resource": "runtime-provider"}
        runtime_previous = {**previous, "discovery": [runtime_diagnostic]}
        runtime_current = {**current, "discovery": [runtime_diagnostic]}
        runtime_progress = {**report, "results": report["results"] + [runtime_diagnostic]}
        self.assertEqual(fixture.installation_remainder(runtime_previous, result(runtime_current, runtime_progress)), runtime_current)
        for altered in ({**runtime_diagnostic, "diagnostic": "unknown"}, {**runtime_diagnostic, "status": "FAILED"}, {**runtime_diagnostic, "status": "DEFERRED"}):
            with self.assertRaises(ValueError):
                fixture.installation_remainder(runtime_previous, result(runtime_current, {**report, "results": report["results"] + [altered]}))
        with self.assertRaises(ValueError):
            fixture.installation_remainder(previous, result(runtime_current, runtime_progress))
        with self.assertRaises(ValueError):
            fixture.installation_remainder(previous, result(disclosed_current, progress))
        with self.assertRaises(ValueError):
            fixture.installation_remainder(disclosed_previous, result(current, progress))
        with self.assertRaises(ValueError):
            fixture.installation_remainder(disclosed_previous, result(disclosed_current, {**progress, "results": report["results"] + [{**diagnostic, "detail": "changed unknown state"}]}))
        for change in ("missing", "prior", "owner", "resource", "state", "no-progress"):
            altered = copy.deepcopy(current)
            if change == "missing":
                altered.pop("continuation")
            elif change == "prior":
                altered["continuation"]["previous_plan_id"] = "c" * 64
            elif change == "owner":
                altered["application_resets"] = []
            elif change == "resource":
                altered["resources"][0]["name"] = "foreign"
            elif change == "state":
                altered["local_state_selected_for_deletion"] = []
            else:
                altered["scope"]["plan_id"] = "a" * 64
            with self.assertRaises((ValueError, KeyError)):
                fixture.installation_remainder(previous, result(altered))
        for status in ("FAILED", "SKIPPED", "DEFERRED"):
            with self.assertRaises(ValueError):
                fixture.installation_remainder(previous, result(progress={**report, "results": report["results"] + [{"status": status}]}))


if __name__ == "__main__":
    unittest.main()
