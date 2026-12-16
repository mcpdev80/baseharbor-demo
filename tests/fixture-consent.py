#!/usr/bin/env python3
"""Acknowledge one actual current Core refusal in an isolated positive fixture."""
import json
import os
import re
import subprocess
import sys
from pathlib import Path


def current_consent(value):
    error = value.get("error", {})
    if (value.get("contract_version"), error.get("code"), error.get("cause")) != (
        "v1", "approval_required", "impact-confirmation-required"
    ):
        raise ValueError("not a current provider-plan refusal")
    details = error.get("details", {})
    plan = details.get("scope", details)
    return consent_for_plan(plan)


def consent_for_plan(plan):
    """Validate the immutable provider-impact plan before acknowledging it."""
    if plan.get("version") not in {"baseharbor.provider-impact/v1", "baseharbor.provider-impact-scope/v1"}:
        raise ValueError("unsupported impact contract")
    if not re.fullmatch(r"[0-9a-f]{64}", plan.get("plan_id", "")):
        raise ValueError("missing immutable plan ID")
    count = plan.get("confirmations_required")
    if type(count) is not int or count not in (1, 2):
        raise ValueError("invalid acknowledgement stages")
    if any(type(plan.get(key)) is not bool for key in ("destructive", "complete")):
        raise ValueError("untyped consequence flags")
    if (plan["destructive"] or not plan["complete"] or plan.get("attention")) and count != 2:
        raise ValueError("incomplete consequence needs two stages")
    return {"plan_id": plan["plan_id"], "first": True, "second": count == 2, "delete_data": plan["destructive"]}


_PROVIDER_PLAN_HEADER = "Achtung: review the concrete consequences and required acknowledgements below.\n"
_PROVIDER_PLAN_REFUSAL = (
    "Error\n"
    "  provider change: impact-confirmation-required\n"
    "\n"
    "What to do\n"
    "  Review the current concrete provider impact plan and explicitly acknowledge its required stages; data deletion requires separate explicit consent.\n"
)


def provider_plan_from_text(stdout_text, stderr_text, expected_target):
    """Read one current Core plan only alongside its exact human consent refusal."""
    if stderr_text != _PROVIDER_PLAN_REFUSAL:
        raise ValueError("stderr is not Core's exact provider-consent refusal")
    if stdout_text.count(_PROVIDER_PLAN_HEADER) != 1:
        raise ValueError("stdout does not contain one framed provider-impact plan")
    _, framed = stdout_text.split(_PROVIDER_PLAN_HEADER, 1)
    if not framed.startswith("{"):
        raise ValueError("provider-impact frame has no JSON object")
    def reject_duplicate_keys(pairs):
        value = {}
        for key, item in pairs:
            if key in value:
                raise ValueError(f"duplicate provider-plan field: {key}")
            value[key] = item
        return value

    decoder = json.JSONDecoder(object_pairs_hook=reject_duplicate_keys)
    plan, end = decoder.raw_decode(framed)
    if framed[end:].strip():
        raise ValueError("provider-impact frame contains trailing output")
    if not isinstance(plan, dict):
        raise ValueError("provider-impact frame is not an object")
    if plan.get("version") != "baseharbor.provider-impact/v1":
        raise ValueError("unsupported human provider-impact contract")
    if plan.get("target") != expected_target:
        raise ValueError("provider-impact target is not the selected fixture target")
    if not re.fullmatch(r"[0-9a-f]{64}", plan.get("revision", "")):
        raise ValueError("provider-impact plan has no current revision")
    if not isinstance(plan.get("attention"), str) or not plan["attention"].strip():
        raise ValueError("provider-impact frame is missing its attention marker")
    if not isinstance(plan.get("impacts"), list) or not plan["impacts"]:
        raise ValueError("provider-impact frame is missing its impact list")
    return consent_for_plan(plan)


def candidate_confirmation(value):
    """Return only the exact source digest from the documented candidate refusal."""
    error = value.get("error", {})
    prefix = "candidate submission requires an explicit operator/automation consent (--confirm-candidate)"
    message = error.get("message", "")
    direct_message = prefix + "; refusing to record deployment state"
    # `baha app up` reports the same fail-closed candidate refusal through two
    # nested pre-mutation boundaries. Accept that exact wrapper as well as the
    # direct `app apply` form; do not accept arbitrary messages that merely
    # contain the candidate-consent phrase.
    wrapped_message = "record deployment before mutation: " + direct_message
    nested_wrapped_message = wrapped_message + ": " + direct_message
    if (value.get("contract_version") != "v1" or error.get("code") != "validation_failed"
            or message not in {direct_message, wrapped_message, nested_wrapped_message}):
        raise ValueError("not a candidate-source consent refusal")
    match = re.fullmatch(
        r"Re-run with --confirm-candidate ([0-9a-f]{64}) to acknowledge this exact submission\.",
        error.get("next", ""),
    )
    if not match:
        raise ValueError("candidate refusal does not carry one exact source digest")
    return match.group(1)


_PLAIN_CANDIDATE_MARKER = (
    "record deployment before mutation: candidate submission requires an "
    "explicit operator/automation consent (--confirm-candidate); refusing to "
    "record deployment state"
)
_PLAIN_CANDIDATE_DIGEST = re.compile(
    r"^\s+Re-run with --confirm-candidate ([0-9a-f]{64}) "
    r"to acknowledge this exact submission\.\s*$",
    re.MULTILINE,
)


def candidate_confirmation_from_text(stderr_text):
    """Extract the digest only from Core's exact plain-text consent refusal."""
    if _PLAIN_CANDIDATE_MARKER not in stderr_text:
        raise ValueError("plain-text stream does not carry the candidate-consent marker")
    matches = _PLAIN_CANDIDATE_DIGEST.findall(stderr_text)
    if not matches or any(digest != matches[0] for digest in matches[1:]):
        raise ValueError("plain-text refusal does not carry one exact source digest")
    return matches[0]


def candidate_already_immutable(value):
    """Return True when the Core reports a no-op re-apply of a bound candidate.

    A repository-owned ``app apply`` over an already-ready, already-consented
    deployment hits Core's immutability gate (never a consent refusal): a second
    identical submission (same app/target/source identity and digest) is refused
    with the explicit cause "candidate is already persisted with consent and is
    immutable; a second identical submission is refused, apply a changed source
    to record a new candidate". This is a successful no-op for a positive test
    fixture: the deployment is already in the desired state, so the fixture must
    not treat it as a failure. It is NOT a consent/auth relaxation — the prior
    consent is preserved and only the exact documented immutability message is
    accepted; any other refusal still propagates.
    """
    # Accept only the single documented immutability refusal. Compare the complete
    # error.message to the exact documented string (not substring membership):
    # a prefix, suffix, or inserted text is a different Core refusal and must not
    # be treated as a successful no-op.
    message = value.get("error", {}).get("message", "")
    return (
        value.get("contract_version") == "v1"
        and value.get("error", {}).get("code") == "internal_error"
        and message == (
            "candidate is already persisted with consent and is immutable; "
            "a second identical submission is refused, apply a changed source "
            "to record a new candidate"
        )
    )


def candidate_already_immutable_from_text(stderr_text):
    """Accept only Core's exact human-rendered immutable-candidate no-op."""
    message = (
        "candidate is already persisted with consent and is immutable; "
        "a second identical submission is refused, apply a changed source "
        "to record a new candidate"
    )
    return stderr_text.strip() == "Error\n  " + message


def set_candidate_confirmation(args, digest):
    """Replace a stale exact-source acknowledgement with the current one."""
    updated = []
    skip_value = False
    for arg in args:
        if skip_value:
            skip_value = False
            continue
        if arg == "--confirm-candidate":
            skip_value = True
            continue
        if arg.startswith("--confirm-candidate="):
            continue
        updated.append(arg)
    if skip_value:
        raise ValueError("candidate confirmation flag has no digest")
    updated.extend(("--confirm-candidate", digest))
    return updated


def validate_fixture_cwd(cwd, root):
    """Allow Demo source plus the one registered isolated Core bootstrap project."""
    if cwd == root or root in cwd.parents:
        return

    allowed_project_value = os.environ.get("BASEHARBOR_DEMO_ALLOWED_PROJECT_ROOT", "")
    if allowed_project_value:
        allowed_project = Path(allowed_project_value).resolve(strict=True)
        runner_temp = Path(os.environ["RUNNER_TEMP"]).resolve(strict=True)
        if (allowed_project.parent == runner_temp
                and allowed_project.name.startswith("baseharbor-core-bootstrap.")
                and cwd == allowed_project):
            return

    raise ValueError("fixture command outside selected Demo source or registered Core bootstrap project")


def installation_remainder(previous, result):
    value = json.loads(result.stderr)
    current_consent(value)
    next_plan = value["error"]["details"]
    report = json.loads(result.stdout)

    def require(condition):
        if not condition:
            raise ValueError("not a bounded verified installation remainder")

    require(all(plan.get("all") is True and plan["scope"]["owner"]["owner"] == "installation.destroy"
                for plan in (previous, next_plan)))
    require(report.get("all") is True and report.get("preview") is False and report.get("destroyed") is False)
    rows = report["results"]
    require(any(row["status"] == "REMOVED" for row in rows))
    disclosed = previous.get("discovery", [])
    require(next_plan.get("discovery", []) == disclosed)
    for row in rows:
        require(row["status"] not in {"FAILED", "DEFERRED"})
        if row["status"] == "SKIPPED":
            require(row.get("diagnostic") in {"unregistered-deployment-state", "unregistered-target-runtime"} and row in disclosed)
    progress = next_plan["continuation"]
    require(progress["previous_plan_id"] == previous["scope"]["plan_id"])
    require(next_plan["scope"]["plan_id"] != previous["scope"]["plan_id"])
    completed = progress["completed_deployment_ids"]
    require(isinstance(completed, list) and len(completed) == 1)
    require(re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}", completed[0]))
    before = sorted(child["scope"]["owner"]["subject"] for child in previous["application_resets"])
    after = sorted(child["scope"]["owner"]["subject"] for child in next_plan["application_resets"])
    require(1 < len(before) <= 64 and len(set(before)) == len(before) and completed[0] in before)
    require(after == [item for item in before if item != completed[0]])
    resource = lambda row: tuple(row[key] for key in ("target", "project", "kind", "name"))
    require({resource(row) for row in next_plan["resources"]} <= {resource(row) for row in previous["resources"]})
    require(next_plan["local_state_selected_for_deletion"] == previous["local_state_selected_for_deletion"])
    return next_plan


def execute_with_owner(args, env, root):
    if env.get("BASEHARBOR_DEMO_REFERENCE_MANAGED_OWNER") == "1" and args[1:4] != ["platform", "local", "up"]:
        # Long native checks can outlast the fixture session. Before reading
        # the plan or acting on a consent, verify the same managed principal.
        owner_env = dict(env)
        owner_env.pop("BASEHARBOR_PROVIDER_CHANGE_CONSENT", None)
        owner = root / "tests/policy/reference-managed-owner.py"
        try:
            session = subprocess.run(
                [sys.executable, str(owner)], env=owner_env, capture_output=True, timeout=120,
            )
        except subprocess.TimeoutExpired:
            return subprocess.CompletedProcess(args, 78, b"", b"Managed Demo operator renewal timed out before consent.\n")
        if session.returncode:
            message = b"Managed Demo operator verification failed before consent.\n"
            # The owner helper emits a single controlled phase or exception class.
            # Keep raw command output out of the acceptance transcript.
            category = re.fullmatch(
                rb"Managed Demo operator setup failed (?:during [a-z0-9-]{1,60}|\([A-Za-z]{1,60}\))\n",
                session.stderr,
            )
            if category:
                message += category[0]
            return subprocess.CompletedProcess(args, 78, b"", message)
    return subprocess.run(args, env=env, capture_output=True, timeout=900)


def main():
    fixture = Path(os.environ["BASEHARBOR_DEMO_FIXTURE"]).resolve(strict=True)
    root = Path(os.environ["DEMO_ROOT"]).resolve(strict=True)
    cwd = Path.cwd().resolve(strict=True)
    validate_fixture_cwd(cwd, root)
    for key in ("XDG_DATA_HOME", "XDG_CONFIG_HOME"):
        if fixture not in Path(os.environ[key]).resolve().parents:
            raise ValueError("provider owner outside isolated fixture")
    args = sys.argv[1:]
    if not args or Path(args[0]).resolve() != Path(os.environ["BAHA"]).resolve():
        raise ValueError("only selected Core binary may acknowledge fixture plans")
    # The human renderer summarizes the plan. JSON carries the exact typed
    # challenge needed for a positive fixture to acknowledge its consequences.
    app_up = args[1:3] == ["app", "up"]
    if app_up:
        if "--json" not in args and "-o" not in args:
            args.extend(["-o", "json"])
    elif "--json" not in args:
        args.append("--json")
    env = dict(os.environ)
    env.pop("BASEHARBOR_PROVIDER_CHANGE_CONSENT", None)
    # An early bootstrap failure may leave no enrolled operator. Preserve its
    # original cleanup/diagnostic path when there is no fixture session yet.
    if (fixture / "reference-operator.json").is_file():
        result = execute_with_owner(args, env, root)
    else:
        result = subprocess.run(args, env=env, capture_output=True, timeout=900)
    previous_plan = None
    consent = None
    for _ in range(64):
        if not result.returncode:
            break
        try:
            value = json.loads(result.stderr)
        except (ValueError, TypeError, AttributeError):
            # Core may emit the same candidate refusal as human-readable
            # stderr instead of the JSON-v1 error envelope. Retry only when
            # both the exact refusal marker and its exact digest hint exist.
            try:
                digest = candidate_confirmation_from_text(
                    result.stderr.decode("utf-8", "replace")
                )
            except (ValueError, TypeError, AttributeError):
                stderr_text = result.stderr.decode("utf-8", "replace")
                if candidate_already_immutable_from_text(stderr_text):
                    print("isolated-demo-fixture: re-apply over already-ready candidate is a no-op; prior consent preserved", file=sys.stderr)
                    return 0
                try:
                    consent = provider_plan_from_text(
                        result.stdout.decode("utf-8", "replace"), stderr_text,
                        os.environ["BASEHARBOR_TARGET"],
                    )
                except (ValueError, TypeError, AttributeError):
                    break
                env["BASEHARBOR_PROVIDER_CHANGE_CONSENT"] = json.dumps(consent)
                print("isolated-demo-fixture: acknowledge the exact current provider-impact plan", file=sys.stderr)
                result = execute_with_owner(args, env, root)
                continue
            args = set_candidate_confirmation(args, digest)
            print("isolated-demo-fixture: acknowledge the exact current application source candidate", file=sys.stderr)
            result = execute_with_owner(args, env, root)
            continue

        try:
            digest = candidate_confirmation(value)
        except (ValueError, TypeError, AttributeError):
            digest = ""
        if digest:
            args = set_candidate_confirmation(args, digest)
            print("isolated-demo-fixture: acknowledge the exact current application source candidate", file=sys.stderr)
        elif candidate_already_immutable(value):
            # No-op re-apply over an already-ready, already-consented deployment:
            # Core's immutability gate is not a consent refusal. The deployment is
            # already in the desired state, so the fixture returns success
            # directly without re-running (a re-run would re-hit the gate).
            print("isolated-demo-fixture: re-apply over already-ready candidate is a no-op; prior consent preserved", file=sys.stderr)
            return 0
        else:
            try:
                next_consent = current_consent(value)
            except (ValueError, TypeError, AttributeError):
                break
            if previous_plan is None:
                previous_plan = value["error"]["details"]
                if app_up and previous_plan.get("target") != os.environ["BASEHARBOR_TARGET"]:
                    break
                print("isolated-demo-fixture: explicit current-plan stages and separate owned-data consent", file=sys.stderr)
            else:
                try:
                    previous_plan = installation_remainder(previous_plan, result)
                except (ValueError, TypeError, AttributeError, KeyError):
                    break
                print("isolated-demo-fixture: confirm explicit current installation remainder after verified progress", file=sys.stderr)
            consent = next_consent
            env["BASEHARBOR_PROVIDER_CHANGE_CONSENT"] = json.dumps(consent)
            bundled = re.fullmatch(
                r"Review the current concrete provider impact plan and explicitly acknowledge "
                r"its required stages; data deletion requires separate explicit consent\. "
                r"Candidate: --confirm-candidate ([0-9a-f]{64})",
                value["error"].get("next", ""),
            )
            if bundled:
                args = set_candidate_confirmation(args, bundled.group(1))

        result = execute_with_owner(args, env, root)
    sys.stdout.buffer.write(result.stdout)
    sys.stderr.buffer.write(result.stderr)
    return result.returncode


if __name__ == "__main__":
    sys.exit(main())
