"""Probe the installed Herdr command without touching a running server."""

import json
from pathlib import Path
import runpy
import subprocess
import sys


REQUIRED_METHODS = {
    "agent.prompt", "events.subscribe", "layout.apply", "pane.close",
    "pane.attachment_status", "pane.close_when_detached", "pane.editor_snapshot", "pane.get",
    "pane.paste_guarded", "pane.process_info", "pane.read", "pane.send_input",
    "pane.send_keys_guarded", "ping",
    "server.stop", "server.terminal_capabilities", "session.snapshot", "tab.close", "tab.create", "workspace.close",
    "workspace.create",
}


def runtime():
    transport = Path(__file__).with_name("herdr_runtime.py")
    if not transport.is_file():
        transport = Path(__file__).resolve().parents[2] / "bin/lib/herdr_runtime.py"
    return runpy.run_path(str(transport))


def probe(executable):
    protocols = runtime()["SUPPORTED_PROTOCOLS"]
    try:
        schema = subprocess.run(
            [executable, "api", "schema", "--json"],
            capture_output=True, check=True, text=True, timeout=5,
        )
        schema = json.loads(schema.stdout)
        protocol = schema["protocol"]
        if type(protocol) is not int:
            return "invalid socket protocol in the schema"
        if protocol not in protocols:
            supported = ", ".join(map(str, sorted(protocols)))
            return f"unsupported socket protocol {protocol}, expected one of: {supported}"
        requests = schema["schemas"]["request"]
        methods = {variant["properties"]["method"]["const"]: variant["properties"]
                   for variant in requests["oneOf"]}
        missing = REQUIRED_METHODS.difference(methods)
        if missing:
            return "missing socket API methods: " + ", ".join(sorted(missing))
        definitions = schema["schemas"]["success_response"]["$defs"]
        editor = definitions["PaneEditorSnapshot"]
        fields = editor["properties"]
        if (not {"alternate_screen", "wheel_routing"}.issubset(editor["required"])
                or fields.get("alternate_screen", {}).get("type") != "boolean"
                or fields.get("wheel_routing", {}).get("$ref") !=
                "#/schemas/success_response/$defs/PaneWheelRouting"
                or set(definitions["PaneWheelRouting"]["enum"]) != {"mouse", "alternate", "host"}):
            return "editor snapshots lack alternate-screen or wheel-routing evidence"
        params_ref = methods["pane.editor_snapshot"]["params"]["$ref"].rsplit("/", 1)[-1]
        params = requests["$defs"][params_ref]
        unwrap = params["properties"].get("unwrap", {})
        response_type = fields.get("unwrapped_ansi", {}).get("type")
        if (unwrap.get("type") != "boolean" or unwrap.get("default", False) is not False
                or "unwrap" in params.get("required", [])
                or response_type not in ("string", ["string", "null"], ["null", "string"])
                or "unwrapped_ansi" in editor["required"]):
            return "editor snapshots lack optional unwrapped ANSI evidence"
        attach_help = subprocess.run(
            [executable, "terminal", "attach", "--help"],
            capture_output=True, check=True, text=True, timeout=5,
        )
        if "<TERMINAL_ID>" not in attach_help.stdout:
            return "the direct terminal attach command is unavailable"
    except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError):
        return "could not read the socket API schema or verify terminal attach"
    return None


def socket_problem(path):
    transport = runtime()
    try:
        transport["HerdrClient"](path)
    except transport["HerdrError"] as error:
        return error.code
    return None


if __name__ == "__main__":
    problem = socket_problem(sys.argv[2]) if sys.argv[1] == "--socket" else probe(sys.argv[1])
    if problem:
        print(problem)
        raise SystemExit(1)
