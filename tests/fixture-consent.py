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


def candidate_confirmation(value):
    """Return only the exact source digest from the documented candidate refusal."""
    error = value.get("error", {})
    prefix = "candidate submission requires an explicit operator/automation consent (--confirm-candidate)"
    message = error.get("message", "")
    direct_message = prefix + "; refusing to record deployment state"
    # `baha up` reports the same fail-closed candidate refusal through two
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


# The candidate-source consent refusal that carries the digest is always
# emitted through the two nested pre-mutation boundaries of `baha up`
# ("record deployment before mutation: <direct>: <direct>"). The digest
# sentence never floats freely in unrelated stderr: it is preceded by that
# wrapped marker and indented under a `Next:` label. Requiring BOTH keeps an
# unrelated failure that merely mentions `--confirm-candidate` from ever being
# retried with a fabricated digest (the w136 defect: an unanchored digest
# search applied to ANY non-JSON failure).
_CANDIDATE_CONSENT_MARKER = (
    "record deployment before mutation: candidate submission requires an "
    "explicit operator/automation consent (--confirm-candidate); refusing to "
    "record deployment state"
)
# One canonical `Next:`-wrapped digest sentence, at its real indentation:
# "  Re-run with --confirm-candidate <64hex> to acknowledge this exact submission."
_DIGEST_SENTENCE = (
    r"^\s+Re-run with --confirm-candidate ([0-9a-f]{64}) "
    r"to acknowledge this exact submission\.\s*$"
)


def require_candidate_consent_marker(stderr_text):
    """Fail closed unless the REAL candidate-source consent marker is present.

    The digest sentence is only meaningful when preceded by the exact nested
    `record deployment before mutation: ...` marker. Any other stderr that
    merely contains a `--confirm-candidate`-like line is NOT a candidate
    consent refusal and must not trigger a retry.
    """
    if _CANDIDATE_CONSENT_MARKER not in stderr_text:
        raise ValueError("plain-text stream does not carry the candidate-consent marker")


def candidate_digest_from_text(stderr_text):
    """Extract the exact --confirm-candidate digest from the REAL plain-text
    `baha up` refusal.

    The hosted Demo CI light gate emits the nested candidate-source consent
    refusal as PLAIN TEXT (not JSON): the digest refusal is wrapped behind two
    pre-mutation boundaries ("record deployment before mutation: <direct>:
    <direct>") and carries the exact source digest once in a `Next:` line of
    the form (indented, as emitted under the `Next:` label)

        Re-run with --confirm-candidate <64hex> to acknowledge this exact submission.

    Two gates keep this fail-closed: the exact documented candidate-consent
    marker must be present first (require_candidate_consent_marker), and the
    digest sentence must be anchored to its `Next:` indentation (the regex is
    anchored with ^...$ and requires leading whitespace, so a prefix/suffix
    near-miss or an unindented stray line does not match). Any other line is
    rejected so fail-closed enforcement is never bypassed. This is the shape
    the JSON-v1 ``candidate_confirmation`` branch never sees (it requires
    valid JSON).
    """
    require_candidate_consent_marker(stderr_text)
    matches = re.findall(_DIGEST_SENTENCE, stderr_text, re.MULTILINE)
    if not matches:
        raise ValueError("plain-text refusal does not carry one exact source digest")
    digest = matches[0]
    # Repeated prompts (the digest is carried through BOTH nested boundaries)
    # must all carry the SAME digest. A differing digest at any boundary is a
    # different source and must fail closed, never fabricate a merge.
    for got in matches[1:]:
        if got != digest:
            raise ValueError("candidate consent carries differing digests across boundaries")
    return digest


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
    if "--json" not in args:
        args.append("--json")
    env = dict(os.environ)
    env.pop("BASEHARBOR_PROVIDER_CHANGE_CONSENT", None)
    result = subprocess.run(args, env=env, capture_output=True, timeout=900)
    return drive(args, env, result)


def drive(args, env, result, max_rounds=64):
    """Acknowledge one or more real Core refusals and re-run until success.

    The first Core refusal drives the loop; every subsequent Core refusal is
    folded in through its own env update. The loop stops on success, on a
    non-candidate refusal, or after the documented immutability no-op.
    """
    previous_plan = None
    consent = None
    for _ in range(max_rounds):
        if not result.returncode:
            break
        digest = ""
        plain_digest = ""
        parsed = None
        try:
            parsed = json.loads(result.stderr)
        except (ValueError, TypeError, AttributeError):
            # The real hosted light-gate refusal is PLAIN TEXT, not JSON, so the
            # JSON parse fails. Extract the exact digest from the plain-text
            # `Next:` line instead of breaking (which previously left the digest
            # unextracted and the gate failed at record-deployment).
            try:
                plain_digest = candidate_digest_from_text(
                    result.stderr.decode("utf-8", "replace")
                )
            except (ValueError, TypeError, AttributeError):
                plain_digest = ""

        if plain_digest:
            digest = plain_digest
        elif parsed is not None:
            try:
                digest = candidate_confirmation(parsed)
            except (ValueError, TypeError, AttributeError):
                digest = ""
        if digest:
            args = set_candidate_confirmation(args, digest)
            print("isolated-demo-fixture: acknowledge the exact current application source candidate", file=sys.stderr)
        elif parsed is not None and candidate_already_immutable(parsed):
            # No-op re-apply over an already-ready, already-consented deployment:
            # Core's immutability gate is not a consent refusal. The deployment is
            # already in the desired state, so the fixture returns success
            # directly without re-running (a re-run would re-hit the gate).
            print("isolated-demo-fixture: re-apply over already-ready candidate is a no-op; prior consent preserved", file=sys.stderr)
            return 0
        else:
            try:
                next_consent = current_consent(parsed)
            except (ValueError, TypeError, AttributeError):
                break
            if previous_plan is None:
                previous_plan = parsed["error"]["details"]
                print("isolated-demo-fixture: explicit current-plan stages and separate owned-data consent", file=sys.stderr)
            else:
                try:
                    previous_plan = installation_remainder(previous_plan, result)
                except (ValueError, TypeError, AttributeError, KeyError):
                    break
                print("isolated-demo-fixture: confirm explicit current installation remainder after verified progress", file=sys.stderr)
            consent = next_consent
            env["BASEHARBOR_PROVIDER_CHANGE_CONSENT"] = json.dumps(consent)

        result = subprocess.run(args, env=env, capture_output=True, timeout=900)
    sys.stdout.buffer.write(result.stdout)
    sys.stderr.buffer.write(result.stderr)
    return result.returncode


if __name__ == "__main__":
    sys.exit(main())
