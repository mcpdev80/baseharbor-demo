#!/usr/bin/env python3
"""Authenticate the disposable native reference fixture through managed OIDC."""
import argparse
import json
import os
import pty
import re
import secrets
import select
import socket
import ssl
import subprocess
import time
from html.parser import HTMLParser
from http.cookiejar import CookieJar
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit
from urllib.request import build_opener, HTTPCookieProcessor, HTTPRedirectHandler, HTTPSHandler, ProxyHandler, Request


class LoginPage(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []
        self.forms = []
        self.fields = None

    def handle_starttag(self, name, values):
        attrs = dict(values)
        if name == "a" and attrs.get("href"):
            self.links.append(attrs["href"])
        if name == "form" and attrs.get("action"):
            self.fields = {}
            self.forms.append((attrs["action"], self.fields))
        if name == "input" and self.fields is not None and attrs.get("name"):
            self.fields[attrs["name"]] = attrs.get("value") or ""

    def handle_endtag(self, name):
        if name == "form":
            self.fields = None


class LocalRedirects(HTTPRedirectHandler):
    def __init__(self, issuer, callback):
        self.issuer = issuer
        self.callback = callback

    def redirect_request(self, req, fp, code, msg, headers, new_url):
        target = urlsplit(new_url)
        if (target.scheme, target.netloc) != (self.issuer.scheme, self.issuer.netloc) and (
            target.scheme, target.netloc, target.path
        ) != (self.callback.scheme, self.callback.netloc, self.callback.path):
            raise EnrollmentError("verified-redirect-origin")
        return super().redirect_request(req, fp, code, msg, headers, new_url)


PROMPT_TIMEOUT = 15
# Core can wait four minutes for Keycloak readiness, then still needs to
# configure the realm and discover OIDC before printing the authorization URL.
PROVIDER_TIMEOUT = 360
AUTHORIZATION_URL = rb"authorization URL:\s*(https://[^\s]+)\s"
CONFIGURE_PROMPT = rb"Configure it now\?"
TENANT_PROMPT = rb"Recommended: managed Keycloak[^\r\n]*[\s\S]*?Selection[^:\r\n]*:"


class EnrollmentError(RuntimeError):
    """Report a fixed phase without logging terminal output or OAuth values."""


class KeycloakSessionError(EnrollmentError):
    """The verified issuer rejected the fixture owner's authentication form."""


def wait_for(master, buffer, pattern, phase, seconds=PROMPT_TIMEOUT):
    limit = time.monotonic() + seconds
    while time.monotonic() < limit:
        match = re.search(pattern, bytes(buffer))
        if match:
            del buffer[:match.end()]
            return match
        if select.select([master], [], [], 0.3)[0]:
            try:
                part = os.read(master, 8192)
            except OSError:
                break
            if not part:
                break
            buffer.extend(part)
    raise EnrollmentError(phase)


def get_authorization_url(master, output):
    options = AUTHORIZATION_URL + b"|" + CONFIGURE_PROMPT
    step = wait_for(master, output, options + b"|" + TENANT_PROMPT, "initial-prompt")
    if step.group().startswith(b"Recommended"):
        os.write(master, b"1\n")
        step = wait_for(master, output, options, "operator-configuration")
    if step.group().startswith(b"Configure"):
        os.write(master, b"y\n")
        wait_for(master, output, rb"2\. External OIDC provider[\s\S]*?Selection[^:\r\n]*:", "provider-selection")
        os.write(master, b"1\n")
        step = wait_for(master, output, AUTHORIZATION_URL, "managed-provider-readiness", PROVIDER_TIMEOUT)
    return step.group(1).decode()


def managed_trust_file(fixture):
    target = os.environ["BASEHARBOR_TARGET"]
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", target):
        raise EnrollmentError("fixture-target")
    state_override = os.environ.get("BASEHARBOR_STATE_DIR", "").strip()
    root = Path(state_override).resolve() if state_override else fixture / "data/baseharbor/targets" / target
    trust = root / "trust/managed-operator-ca.pem"
    if not trust.resolve().is_relative_to(fixture):
        raise EnrollmentError("fixture-trust-path")
    return trust


def parse_page(response):
    page = LoginPage()
    page.feed(response.read().decode("utf-8", "replace"))
    return page


def open_flow_page(client, request, phase, callback=None, *, renewal_form=""):
    try:
        return client.open(request, timeout=25)
    except HTTPError as exc:
        with exc:
            response_url = urlsplit(exc.geturl())
            if callback is not None and (response_url.scheme, response_url.netloc, response_url.path) == (
                callback.scheme, callback.netloc, callback.path
            ):
                phase = "operator-callback"
            elif renewal_form and exc.code == 400:
                form = urlsplit(request.full_url)
                if (response_url.scheme, response_url.netloc, response_url.path) == (
                    form.scheme, form.netloc, renewal_form
                ):
                    raise KeycloakSessionError(f"{phase}-http-400-keycloak-session") from exc
        raise EnrollmentError(f"{phase}-http-{exc.code}") from exc
    except (URLError, TimeoutError) as exc:
        raise EnrollmentError(f"{phase}-unavailable") from exc


def submit_web_flow(client, url, origin, callback, username, password, register, renewal_form):
    def issuer_url(page_url, link):
        resolved = urljoin(page_url, link)
        destination = urlsplit(resolved)
        if (destination.scheme, destination.netloc) != (origin.scheme, origin.netloc):
            raise EnrollmentError("verified-form-origin")
        return resolved

    with open_flow_page(client, url, "authorization-page") as login:
        page = parse_page(login)
        page_url = login.url
    if register:
        link = next((href for href in page.links if "/registrations?" in href or "/registration?" in href), None)
        if link is None:
            raise EnrollmentError("registration-link")
        with open_flow_page(client, issuer_url(page_url, link), "registration-page") as registration:
            page = parse_page(registration)
            page_url = registration.url
    form = next(((action, data) for action, data in page.forms if "password" in data), None)
    if form is None:
        raise EnrollmentError("operator-login-form")
    action, fields = form
    fields.update(username=username, password=password)
    if register:
        fields.update(firstName="Demo", lastName="Fixture", email=username + "@example.invalid",
                      **{"password-confirm": password})
    form_url = issuer_url(page_url, action)
    if renewal_form and urlsplit(form_url).path != renewal_form:
        raise EnrollmentError("verified-operator-form")
    request = Request(form_url, urlencode(fields).encode(), method="POST")
    with open_flow_page(client, request, "operator-form-submit", callback, renewal_form=renewal_form) as result:
        if b"BaseHarbor login successful" not in result.read():
            raise EnrollmentError("operator-callback-missing")


def complete_web_flow(url, trust, username, password, register, expected_issuer=""):
    origin = urlsplit(url)
    callback = urlsplit(parse_qs(origin.query)["redirect_uri"][0])
    if origin.scheme != "https" or not origin.hostname.endswith(".localhost"):
        raise EnrollmentError("verified-issuer-origin")
    if callback.scheme != "http" or callback.hostname != "127.0.0.1" or callback.path != "/callback":
        raise EnrollmentError("verified-callback-origin")
    renewal_form = ""
    if expected_issuer:
        issuer = urlsplit(expected_issuer)
        if (origin.scheme, origin.netloc, origin.path) != (
            issuer.scheme, issuer.netloc, issuer.path + "/protocol/openid-connect/auth"
        ):
            raise EnrollmentError("verified-operator-issuer")
        renewal_form = issuer.path + "/login-actions/authenticate"

    resolve = socket.getaddrinfo

    def resolve_fixture_host(host, *args, **kwargs):
        return resolve("127.0.0.1" if host == origin.hostname else host, *args, **kwargs)

    socket.getaddrinfo = resolve_fixture_host
    try:
        tls = ssl.create_default_context(cafile=str(trust))
        client = build_opener(
            ProxyHandler({}), HTTPCookieProcessor(CookieJar()), LocalRedirects(origin, callback),
            HTTPSHandler(context=tls),
        )
        submit_web_flow(client, url, origin, callback, username, password, register, renewal_form)
    finally:
        socket.getaddrinfo = resolve


def verified_managed_identity(binary, target):
    result = subprocess.run(
        [binary, "access", "whoami", "-e", "dev", "--no-input", "--json"],
        stdin=subprocess.DEVNULL, capture_output=True, timeout=12,
    )
    if result.returncode:
        return None
    observation = json.loads(result.stdout)
    actor = observation.get("actor", {})
    issuer, subject = actor.get("issuer", ""), actor.get("subject", "")
    origin = urlsplit(issuer)
    if (
        observation.get("target") != target
        or observation.get("environment") != "dev"
        or actor.get("mode") != "authenticated"
        or origin.scheme != "https"
        or not (origin.hostname or "").endswith(".localhost")
        or origin.path != "/realms/bh-operators-dev"
        or not subject
    ):
        raise EnrollmentError("verified-operator-identity")
    return {"issuer": issuer, "subject": subject}


def authenticate_owner(command, trust, username, password, register, expected_issuer):
    master, slave = pty.openpty()
    try:
        try:
            process = subprocess.Popen(command, stdin=slave, stdout=slave, stderr=slave, env=dict(os.environ, TERM="dumb"))
        finally:
            os.close(slave)

        try:
            output = bytearray()
            url = get_authorization_url(master, output)
            try:
                complete_web_flow(url, trust, username, password, register, expected_issuer)
            except EnrollmentError:
                raise
            except Exception as exc:
                raise EnrollmentError("verified-browser-flow") from exc
            if register:
                wait_for(master, output, rb"Initial tenant: [^\r\n]+\(created=true\)", "initial-tenant")
            wait_for(master, output, rb"Authenticated operator:", "verified-operator")
            if process.wait(timeout=12) != 0:
                raise EnrollmentError("session-persistence")
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
    finally:
        os.close(master)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--fresh", action="store_true")
    args = parser.parse_args()
    fixture = Path(os.environ["BASEHARBOR_DEMO_FIXTURE"]).resolve()
    data = fixture / "data"
    if (
        Path(os.environ["XDG_DATA_HOME"]).resolve() != data
        or Path(os.environ["XDG_CONFIG_HOME"]).resolve() != fixture / "config"
        or not fixture.name.startswith("baseharbor-demo-fixture.")
    ):
        raise ValueError("operator enrollment requires the isolated Demo fixture")
    trust = managed_trust_file(fixture)
    binary = os.environ["BAHA"]
    target = os.environ["BASEHARBOR_TARGET"]
    credentials = fixture / "reference-operator.json"
    expected_identity = None
    if args.fresh:
        username = "demo-owner-" + secrets.token_hex(4)
        password = secrets.token_urlsafe(27) + "!Aa3"
        command = [binary, "access", "tenant", "init", "-e", "dev", "--no-browser"]
    else:
        account = json.loads(credentials.read_text())
        expected_identity = account["identity"]
        identity = verified_managed_identity(binary, target)
        if identity is not None:
            if identity != expected_identity:
                raise EnrollmentError("verified-operator-mismatch")
            return
        username, password = account["username"], account["password"]
        command = [binary, "access", "login", "-e", "dev", "--no-browser"]

    expected_issuer = expected_identity["issuer"] if expected_identity else ""
    try:
        authenticate_owner(command, trust, username, password, args.fresh, expected_issuer)
    except KeycloakSessionError:
        if args.fresh:
            raise
        print("Restarting managed Demo login with a new CLI challenge after the verified issuer rejected the form", flush=True)
        authenticate_owner(command, trust, username, password, False, expected_issuer)
    identity = verified_managed_identity(binary, target)
    if identity is None or (expected_identity is not None and identity != expected_identity):
        raise EnrollmentError("verified-operator-mismatch")
    if args.fresh:
        pending = credentials.with_suffix(".tmp")
        with os.fdopen(os.open(pending, os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600), "w") as stream:
            json.dump({"username": username, "password": password, "identity": identity}, stream)
        pending.replace(credentials)
    print("Verified the managed Demo operator")


if __name__ == "__main__":
    try:
        main()
    except EnrollmentError as exc:
        raise SystemExit(f"Managed Demo operator setup failed during {exc}") from None
    except Exception as exc:
        # Never put credentials, login URLs, authorization codes or tokens in
        # workflow logs or attached gate artifacts.
        raise SystemExit(f"Managed Demo operator setup failed ({type(exc).__name__})") from None
