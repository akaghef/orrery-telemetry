"""A local Mail stand-in and a runner for the login-shell body do_resume builds.

The tests execute the generated login-shell command in a real Herdr PTY with a synthetic Claude CLI,
so their assertions are about what it does, not about its text.
"""
from __future__ import annotations

from contextlib import nullcontext
import http.server
import json
import os
from pathlib import Path
import subprocess
import sys
import threading

import pytest

from dashboard import server
from _cleanup_mail import cleanup_mail_server
from _herdr_fixture import ROOT, running_herdr, wait_until
from _herdr_resume_pty import ResumePty
from herdr_agent_bindings import AgentBindings


class StandInMail(http.server.BaseHTTPRequestHandler):
    calls: list[tuple[str, dict]] = []
    # What register_agent reports as the row's retirement (None: active).
    retired_at: str | None = None
    # Model reported by the verified profile (None: model unknown).
    registered_model: str | None = None

    def do_POST(self) -> None:  # noqa: N802
        request = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        params = request.get("params") or {}
        name, arguments = params.get("name"), params.get("arguments") or {}
        StandInMail.calls.append((name, dict(arguments)))
        if name == "health_check":
            result = {"structuredContent": {"status": "ok"}}
        elif name == "ensure_project":
            result = {"structuredContent": {"id": 1}}
        elif name == "register_agent":
            result = {"structuredContent": {"id": 73, "name": arguments.get("name"),
                                            "registration_token": arguments.get("registration_token", ""),
                                            "retired_at": StandInMail.retired_at}}
        elif name == "release_file_reservations":
            result = {"structuredContent": {"released": 0}}
        elif name == "whois":
            result = {"structuredContent": {"name": arguments.get("agent_name"),
                                             "program": "claude-code",
                                             "retired_at": StandInMail.retired_at,
                                             "model": StandInMail.registered_model}}
        elif name in {"retire_agent", "unretire_agent"}:
            StandInMail.retired_at = "2026-01-01T00:00:00+00:00" if name == "retire_agent" else None
            result = {"structuredContent": {
                "status": "retired" if name == "retire_agent" else "active",
                "agent_name": arguments.get("agent_name"), "project_key": arguments.get("project_key")}}
        else:
            result = {"structuredContent": {}}
        body = json.dumps({"jsonrpc": "2.0", "id": request.get("id"), "result": result}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args: object) -> None:
        return


@pytest.fixture
def mail(monkeypatch):
    StandInMail.calls = []
    StandInMail.retired_at = None
    StandInMail.registered_model = None
    httpd = http.server.HTTPServer(("127.0.0.1", 0), StandInMail)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    host, port = httpd.server_address[:2]
    monkeypatch.setenv("AGENTSTACK_MCP_URL", f"http://{host}:{port}/mcp")
    monkeypatch.setattr(server, "MAIL_HTTP_BEARER_MODE", "disabled")
    try:
        yield StandInMail.calls
    finally:
        httpd.shutdown()
        httpd.server_close()


def bind_terminal(herdr, cwd, runtime, name, project):
    target = herdr.launch(
        "Existing test agent", cwd,
        ["/bin/bash", "-c", '"$1" "$2" bind-current "$3" --owner-pid "$$" && exec /bin/sleep 60',
         "existing", sys.executable, str(ROOT / "bin/lib/herdr_agent_bindings.py"), name],
        {"AGENTSTACK_HERDR_SOCKET": str(herdr.path), "AGENTSTACK_RUNTIME_DIR": str(runtime),
         "AGENTSTACK_PROJECT_KEY": project},
    )
    wait_until(lambda: AgentBindings(runtime, herdr).resolve(name))
    return target


def run_resumed(launches, tmp_path, cli_body, *, herdr=None, bind_current=True, cleanup_endpoint=None):
    """Execute the produced login shell and collect the real provider exit status."""
    cli = Path(server.ABS_CLAUDE)
    cli.write_text("#!/bin/bash\n" + cli_body, encoding="utf-8")
    cli.chmod(0o700)
    environment = {"HOME": os.environ["HOME"], "PATH": os.environ["PATH"],
                   "CLAUDE_CHILD_MODEL": "ambient-child-model", "AGENTSTACK_CLAUDE_MODEL": "ambient-model",
                   "AGENTSTACK_PYTHON": sys.executable}
    Path(environment["HOME"]).mkdir(exist_ok=True)
    arguments = iter(launches[-1])
    for argument in arguments:
        if argument != "-e":
            argv = [argument, *arguments]
            break
        key, value = next(arguments).split("=", 1)
        environment[key] = value
    else:
        raise AssertionError("expected generated login-shell argv")
    stdout, stderr, completion = (tmp_path / name for name in ("resume.stdout", "resume.stderr", "resume.exit"))
    wrapper = """
stdout="$1"; stderr="$2"; mode="$3"; python="$4"; bindings="$5"; endpoint="$6"
shift 6
if [[ "$mode" == "yes" ]]; then
  "$python" "$bindings" bind-current "$AGENT_NAME" --owner-pid "$$" || exit 1
fi
if [[ -n "$endpoint" ]]; then export AGENTSTACK_HERDR_SOCKET="$endpoint"; fi
exec "$@" >"$stdout" 2>"$stderr"
"""
    with (running_herdr() if herdr is None else nullcontext((None, herdr))) as (_, client):
        pty = ResumePty(client)
        target = pty.launch(
            tmp_path,
            ["/bin/bash", "-c", wrapper, "resume", str(stdout), str(stderr),
             "yes" if bind_current else "no", sys.executable, str(ROOT / "bin/lib/herdr_agent_bindings.py"),
             str(cleanup_endpoint or ""), *argv],
            environment, completion,
        )
        status = pty.exit_status(target, completion, timeout=60)
        return subprocess.CompletedProcess(
            argv, status, stdout.read_text() if stdout.exists() else "", stderr.read_text() if stderr.exists() else "",
        )


@pytest.fixture
def cleanup_mail():
    """Synthetic successful RPCs for retention tests, not a delivery proof."""
    with cleanup_mail_server() as url:
        yield url
