#!/usr/bin/env bash
set -euo pipefail
source "$DEMO_ROOT/tests/lib.sh"

section "MCP"
if [[ "${GATE:-}" == "mcp" ]]; then
  export BASEHARBOR_DEMO_OPERATOR_GATE=mcp
  export DEMO_ATOMIC_GATE=1
fi
python3 - "$BAHA" "$DEMO_ROOT" "$ARTIFACT_DIR/mcp.json" <<'PY'
import json, subprocess, sys, time
baha, cwd, output = sys.argv[1:]
p = subprocess.Popen([baha, "system", "mcp", "serve"], cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1)
try:
    def call(msg):
        p.stdin.write(json.dumps(msg) + "\n")
        p.stdin.flush()
        deadline = time.time() + 5
        while time.time() < deadline:
            line = p.stdout.readline()
            if line:
                return json.loads(line)
        raise RuntimeError("MCP response timeout")

    init = call({"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2026-07-28","capabilities":{},"clientInfo":{"name":"baseharbor-demo","version":"1"}}})
    p.stdin.write(json.dumps({"jsonrpc":"2.0","method":"notifications/initialized","params":{}}) + "\n")
    p.stdin.flush()
    tools = call({"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}})
    data = {"initialize":init,"tools":tools}
    open(output, "w").write(json.dumps(data, indent=2))
    entries = tools["result"]["tools"]
    names = {t["name"] for t in entries}
    if len(names) != len(entries):
        raise RuntimeError("duplicate MCP tool names")
    expected = {
        "baseharbor.platform.destroy",
        "baseharbor.system.release.check",
        "baseharbor.platform.local.status",
        "baseharbor.platform.local.doctor",
        "baseharbor.platform.local.up",
        "baseharbor.platform.local.down",
        "baseharbor.platform.local.repair",
        "baseharbor.platform.local.destroy",
        "baseharbor.platform.secrets.status",
        "baseharbor.platform.secrets.bootstrap",
        "baseharbor.platform.secrets.unseal",
        "baseharbor.platform.secrets.rotate",
        "baseharbor.system.domain",
        "baseharbor.system.credentials",
        "baseharbor.app.data.env",
        "baseharbor.app.data.services",
        "baseharbor.app.connection.list",
        "baseharbor.app.connection.add",
        "baseharbor.app.connection.remove",
        "baseharbor.access.whoami",
        "baseharbor.platform.provider.author.init",
        "baseharbor.platform.provider.author.test",
        "baseharbor.app.source.list",
        "baseharbor.app.show",
        "baseharbor.app.setup.register",
        "baseharbor.app.setup.init",
        "baseharbor.app.setup.configure",
        "baseharbor.app.data.secrets.identity.rotate",
        "baseharbor.app.data.secrets.identity.revoke",
        "baseharbor.app.data.tls.update",
        "baseharbor.system.trust.status",
        "baseharbor.system.trust.export",
        "baseharbor.system.trust.install",
        "baseharbor.system.trust.uninstall",
        "baseharbor.platform.node.add",
        "baseharbor.platform.node.connect",
        "baseharbor.platform.node.disconnect",
        "baseharbor.platform.node.list",
        "baseharbor.platform.node.status",
        "baseharbor.app.down",
        "baseharbor.app.preflight",
        "baseharbor.env.destroy",
        "baseharbor.app.data.secrets.list",
        "baseharbor.app.data.secrets.set",
        "baseharbor.app.data.secrets.delete",
        "baseharbor.app.data.secrets.tls-set",
        "baseharbor.target.new",
        "baseharbor.target.remove",
        "baseharbor.platform.stack.list",
        "baseharbor.platform.stack.show",
        "baseharbor.platform.stack.new",
        "baseharbor.app.source.init",
        "baseharbor.app.source.map",
        "baseharbor.target.current",
        "baseharbor.target.list",
        "baseharbor.platform.runtime.capabilities",
        "baseharbor.platform.runtime.list",
        "baseharbor.platform.runtime.inspect",
        "baseharbor.platform.runtime.metrics",
        "baseharbor.platform.runtime.start",
        "baseharbor.platform.runtime.stop",
        "baseharbor.platform.runtime.restart",
        "baseharbor.app.list",
        "baseharbor.app.pull",
        "baseharbor.app.setup.inspect",
        "baseharbor.app.source.inventory",
        "baseharbor.app.source.resolve",
        "baseharbor.app.source.status",
        "baseharbor.app.source.update",
        "baseharbor.app.setup.new",
        "baseharbor.app.setup.edit",
        "baseharbor.app.footprint.show",
        "baseharbor.app.perses.status",
        "baseharbor.app.perses.enable",
        "baseharbor.app.perses.disable",
        "baseharbor.app.perses.remove",
        "baseharbor.app.setup.prune",
        "baseharbor.app.versions",
        "baseharbor.app.pull",
        "baseharbor.app.plan",
        "baseharbor.app.up",
        "baseharbor.app.status",
        "baseharbor.app.doctor",
        "baseharbor.app.observe",
        "baseharbor.app.evidence",
        "baseharbor.app.update",
        "baseharbor.app.repair",
        "baseharbor.app.data.backup",
        "baseharbor.app.data.restore",
        "baseharbor.app.setup.destroy",
        "baseharbor.app.policy.check",
        "baseharbor.platform.provider.list",
        "baseharbor.platform.provider.show",
        "baseharbor.platform.provider.verify",
        "baseharbor.platform.provider.add",
        "baseharbor.platform.provider.remove",
        "baseharbor.platform.organization.inspect",
        "baseharbor.platform.organization.check",
        "baseharbor.platform.organization.set",
        "baseharbor.platform.organization.update",
        "baseharbor.app.policy.explain",
    }
    if names != expected:
        raise RuntimeError(f"MCP contract mismatch: missing={sorted(expected - names)} unexpected={sorted(names - expected)}")
    read_only = {
        "baseharbor.app.footprint.show",
        "baseharbor.app.perses.status",
        "baseharbor.app.versions",
        "baseharbor.system.release.check",
        "baseharbor.platform.local.status",
        "baseharbor.platform.local.doctor",
        "baseharbor.platform.secrets.status",
        "baseharbor.app.data.env",
        "baseharbor.app.data.services",
        "baseharbor.app.connection.list",
        "baseharbor.access.whoami",
        "baseharbor.platform.provider.author.test",
        "baseharbor.app.source.list",
        "baseharbor.app.show",
        "baseharbor.system.trust.status",
        "baseharbor.platform.node.list",
        "baseharbor.platform.node.status",
        "baseharbor.app.preflight",
        "baseharbor.app.data.secrets.list",
        "baseharbor.platform.stack.list",
        "baseharbor.platform.stack.show",
        "baseharbor.target.current",
        "baseharbor.target.list",
        "baseharbor.platform.runtime.capabilities",
        "baseharbor.platform.runtime.list",
        "baseharbor.platform.runtime.inspect",
        "baseharbor.platform.runtime.metrics",
        "baseharbor.app.list",
        "baseharbor.app.setup.inspect",
        "baseharbor.app.source.inventory",
        "baseharbor.app.source.resolve",
        "baseharbor.app.source.status",
        "baseharbor.app.plan",
        "baseharbor.app.status",
        "baseharbor.app.doctor",
        "baseharbor.app.observe",
        "baseharbor.app.evidence",
        "baseharbor.app.policy.check",
        "baseharbor.platform.provider.list",
        "baseharbor.platform.provider.show",
        "baseharbor.platform.provider.verify",
        "baseharbor.platform.organization.inspect",
        "baseharbor.platform.organization.check",
        "baseharbor.app.policy.explain",
    }
    destructive = {
        "baseharbor.env.destroy",
        "baseharbor.platform.destroy",
        "baseharbor.platform.node.disconnect",
        "baseharbor.platform.local.destroy",
        "baseharbor.app.data.secrets.identity.revoke",
        "baseharbor.app.data.secrets.delete",
        "baseharbor.app.perses.remove",
        "baseharbor.app.setup.prune",
        "baseharbor.app.setup.destroy",
        "baseharbor.platform.provider.remove",
    }
    for tool in entries:
        name = tool["name"]
        schema = tool.get("inputSchema", {})
        if schema.get("type") != "object" or schema.get("additionalProperties") is not False:
            raise RuntimeError(f"unbounded MCP input schema: {name}")
        annotations = tool.get("annotations", {})
        if annotations.get("readOnlyHint") is not (name in read_only) or annotations.get("destructiveHint") is not (name in destructive):
            raise RuntimeError(f"incorrect MCP safety annotations: {name}")
finally:
    p.terminate()
    try: p.wait(timeout=2)
    except subprocess.TimeoutExpired: p.kill()
PY
python3 "$DEMO_ROOT/tests/mcp/new-edit-static.py" "$BAHA" "$ARTIFACT_DIR/mcp-new-edit-static.json"
assert_no_secret_leak "$ARTIFACT_DIR/mcp-new-edit-static.json"
assert_no_secret_leak "$ARTIFACT_DIR/mcp.json"
pass "MCP" "bounded semantic lifecycle stdio surface"
