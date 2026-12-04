#!/usr/bin/env python3
"""Add the CI OIDC descriptor to acceptance.sh's private generated Target."""

import os
import re
import sys
import tempfile
from pathlib import Path


def fail(message):
    raise SystemExit(f"operator-auth fixture setup refused: {message}")


def main(argv):
    if len(argv) != 7:
        fail("expected fixture root, target, environment, issuer, client ID, and callback port")
    fixture_arg, target, environment, issuer, client_id, callback_port = argv[1:]
    fixture = Path(fixture_arg).resolve(strict=True)
    config_home = os.environ.get("XDG_CONFIG_HOME", "")
    data_home = os.environ.get("XDG_DATA_HOME", "")
    if os.environ.get("BASEHARBOR_STATE_DIR"):
        fail("BASEHARBOR_STATE_DIR selects a different state owner")
    if Path(config_home).resolve(strict=True) != fixture / "config":
        fail("XDG_CONFIG_HOME is outside the private acceptance fixture")
    if Path(data_home).resolve(strict=True) != fixture / "data":
        fail("XDG_DATA_HOME is outside the private acceptance fixture")
    runtime = os.environ.get("BASEHARBOR_TEST_RUNTIME", "")
    if runtime not in ("docker", "podman") or not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", target):
        fail("selected Target or acceptance runtime is invalid")
    if os.environ.get("BASEHARBOR_TARGET") != target:
        fail("BASEHARBOR_TARGET does not match the generated Target")
    if environment not in ("dev", "test"):
        fail("unsupported managed operator environment")
    issuer_match = re.fullmatch(r"https://localhost:([0-9]{1,5})/realms/demo-operator-test", issuer)
    if not issuer_match or not 1 <= int(issuer_match.group(1)) <= 65535:
        fail("issuer is not the local ephemeral operator-test realm")
    if client_id != "baha-ci-test" or not callback_port.isdigit() or not 1 <= int(callback_port) <= 65535:
        fail("OIDC client or generated callback port is invalid")

    config_dir = fixture / "config" / "baseharbor"
    config_path = config_dir / "config.yaml"
    if config_dir.is_symlink() or config_path.is_symlink() or not config_path.is_file():
        fail("owner-generated config.yaml is missing or not a regular file")
    if config_path.resolve(strict=True) != config_path:
        fail("config.yaml resolves outside the private fixture")
    private_dirs = (fixture, fixture / "config", fixture / "data", config_dir)
    for path in private_dirs:
        info = path.stat()
        if info.st_uid != os.getuid() or info.st_mode & 0o777 != 0o700:
            fail(f"fixture directory is not privately owned: {path.name}")
    file_info = config_path.stat()
    if file_info.st_uid != os.getuid() or file_info.st_mode & 0o777 != 0o600:
        fail("owner-generated config.yaml is not owned by this user with private permissions")
    raw = config_path.read_text(encoding="utf-8")
    if "\t" in raw or not raw.endswith("\n"):
        fail("owner-generated YAML has an unexpected encoding/layout")
    lines = raw.splitlines()
    targets_index = next((i for i, line in enumerate(lines) if line == "targets:"), None)
    default_match = re.search(r"(?m)^default-target:\s*([^\s#]+)\s*$", raw)
    if targets_index is None or not default_match or default_match.group(1) != target:
        fail("config.yaml default Target does not match BASEHARBOR_TARGET")
    target_pattern = re.compile(r"^( +)" + re.escape(target) + r":\s*$")
    target_matches = [target_pattern.fullmatch(line) for line in lines[targets_index + 1:]]
    target_matches = [(index + targets_index + 1, match) for index, match in enumerate(target_matches) if match]
    if len(target_matches) != 1:
        fail("config.yaml does not contain exactly the expected generated Target")
    target_start, target_match = target_matches[0]
    target_indent = len(target_match.group(1))
    if target_indent == 0:
        fail("generated Target has invalid YAML indentation")
    target_lines = []
    for line in lines[targets_index + 1:]:
        if line and not line.startswith(" "):
            break
        match = re.fullmatch(r"( +)([a-z0-9][a-z0-9.-]*):\s*", line)
        if match and len(match.group(1)) == target_indent:
            target_lines.append((match.group(1), match.group(2)))
    if len(target_lines) != 1 or target_lines[0][1] != target or len(target_matches) != 1:
        fail("config.yaml does not contain exactly the expected generated Target")
    target_body = lines[target_start + 1:]
    if any(line and not line.startswith(" ") for line in target_body):
        fail("generated Target is not the final top-level config entry")
    step = None
    runtime_indent = None
    observed_runtime = None
    target_access_reference = None
    access_indent = None
    for index, line in enumerate(target_body):
        runtime_header = re.fullmatch(r"( +)runtime:\s*", line)
        access_header = re.fullmatch(r"( +)access:\s*", line)
        if runtime_header and len(runtime_header.group(1)) > target_indent:
            runtime_indent = len(runtime_header.group(1))
            step = runtime_indent - target_indent
            if index + 1 < len(target_body):
                provider = re.fullmatch(r"( +)provider:\s*(docker|podman)\s*", target_body[index + 1])
                if provider and len(provider.group(1)) == runtime_indent + step:
                    observed_runtime = provider.group(2)
        if access_header and len(access_header.group(1)) > target_indent:
            access_indent = len(access_header.group(1))
            if index + 1 < len(target_body):
                reference = re.fullmatch(r"( +)reference:\s*([a-z0-9][a-z0-9.-]*)\s*", target_body[index + 1])
                if reference and len(reference.group(1)) == access_indent + (step or access_indent - target_indent):
                    target_access_reference = reference.group(2)
    if step is None or access_indent != runtime_indent or observed_runtime != runtime or not target_access_reference:
        fail("owner-generated Target runtime/access mapping does not match the selected runtime")
    access_index = next((i for i, line in enumerate(lines[:targets_index]) if line == "access:"), None)
    if access_index is None:
        fail("owner-generated config lacks the referenced Target access entry")
    top_access = {}
    for index in range(access_index + 1, targets_index):
        name_match = re.fullmatch(r"( +)([a-z0-9][a-z0-9.-]*):\s*", lines[index])
        if not name_match:
            continue
        name_indent = len(name_match.group(1))
        if name_indent != target_indent:
            continue
        entry = {}
        for field_line in lines[index + 1:targets_index]:
            if field_line and not field_line.startswith(" "):
                break
            child_header = re.fullmatch(r"( +)[a-z0-9][a-z0-9.-]*:\s*", field_line)
            if child_header and len(child_header.group(1)) == name_indent:
                break
            field_match = re.fullmatch(r"( +)(provider|reference):\s*([a-z0-9][a-z0-9.-]*)\s*", field_line)
            if field_match:
                if len(field_match.group(1)) == name_indent + step:
                    entry[field_match.group(2)] = field_match.group(3)
        top_access[name_match.group(2)] = entry
    if top_access != {target_access_reference: {"provider": "local", "reference": "local"}}:
        fail("owner-generated Target access reference is not its local access record")
    if any(line == " " * runtime_indent + "operator-auth:" for line in target_body):
        fail("generated Target already has an operator-auth descriptor")
    child_indent = " " * runtime_indent
    env_indent = " " * (runtime_indent + step)
    field_indent = " " * (runtime_indent + 2 * step)
    updated = (
        raw
        + f"{child_indent}operator-auth:\n"
        + f"{env_indent}{environment}:\n"
        + f"{field_indent}provider: external-oidc\n"
        + f"{field_indent}issuer: {issuer}\n"
        + f"{field_indent}client-id: {client_id}\n"
        + f"{field_indent}scopes: [openid, profile, email]\n"
        + f"{field_indent}callback-port: {int(callback_port)}\n"
    )
    temporary_path = None
    try:
        fd, temporary_name = tempfile.mkstemp(prefix=".config-", dir=config_dir)
        temporary_path = Path(temporary_name)
        os.fchmod(fd, file_info.st_mode & 0o777)
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            output.write(updated)
            output.flush()
            os.fsync(output.fileno())
        current = config_path.stat()
        if current.st_ino != file_info.st_ino or current.st_size != file_info.st_size or current.st_mtime_ns != file_info.st_mtime_ns:
            fail("owner-generated config.yaml changed during fixture setup")
        os.replace(temporary_path, config_path)
        temporary_path = None
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


if __name__ == "__main__":
    main(sys.argv)
