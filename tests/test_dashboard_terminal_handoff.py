"""Native dashboard handoff preserves exact admission at effect time."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from _herdr_fixture import running_herdr
from dashboard import mail_signals, server
from test_dashboard_herdr_endpoints import configure, launch

ROOT = Path(__file__).resolve().parents[1]


def test_terminal_caller_defers_to_exact_effect_time_admission(monkeypatch):
    with running_herdr() as (root, client):
        configure(monkeypatch, root / "rt", client.path)
        target = launch("Beta", root)
        handed = []

        def open_window(argv, title):
            handed.append((argv, title))
            return {"ok": True, "adapter": "fixture"}

        monkeypatch.setattr(server, "_open_terminal", open_window)
        result = server._attach_terminal("Beta")
        assert result["ok"] is True
        (argv, title), = handed
        assert title == "Beta"
        assert argv == [
            sys.executable, str(ROOT / "bin/agentstack-herdr"), "--socket", str(client.path),
            "attach", target.terminal_id, "--expected-pid", str(target.pid),
            "--expected-start", target.process_start, "--server-pid", str(target.server_pid),
            "--server-start", target.server_start,
            "--socket-identity", ":".join(map(str, target.socket_identity)),
            "--pane-hint", target.pane_id,
        ]

        # Running the real deferred caller after replacement must refuse. The
        # selected display name is deliberately reused in the same server.
        client.close(target)
        replacement = launch("Beta", root)
        assert replacement.terminal_id != target.terminal_id
        result = subprocess.run(argv, capture_output=True, text=True, timeout=6)
        assert result.returncode != 0
        assert "HERDR_TARGET_UNAVAILABLE" in result.stderr
        assert server._terminal_target("Beta").terminal_id == replacement.terminal_id


@pytest.mark.parametrize("inside_herdr", [False, True])
@pytest.mark.parametrize("observation,retire", [("unknown", False), ("other", False), ("dead", True)])
def test_actual_retire_only_cleanup_keeps_unknown_identity(tmp_path, inside_herdr, observation, retire):
    source = (ROOT / "hooks/cleanup-child-agent.sh").read_text()
    start = source.index("identity_live_elsewhere() {")
    end = source.index("\n# Reservations of a retire-only exit", start)
    chunk = source[start:end]
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    helper = tmp_path / "lease.py"
    helper.write_text("raise SystemExit(1)\n")
    reply = {"unknown": "return 2", "other": "return 0", "dead": "return 1"}[observation]
    script = "\n".join([
        "ags_child_terminal_exists() { " + reply + "; }",
        "ags_current_agent_name() { printf '%s\\n' Other; }",
        chunk, "printf 'retire-effect\\n'",
    ])
    env = {k: v for k, v in os.environ.items() if not k.startswith(
        ("AGENTSTACK_", "MCP_AGENT_", "HERDR_", "TMUX"))}
    env.update(
        RUNTIME_DIR=str(runtime), HOOKS_DIR=str(tmp_path), AGENT_NAME="Beta",
        AGENTSTACK_CLEANUP_RETIRE_ONLY="1", AGENTSTACK_CHILD_RESUME_HELPER=str(helper),
        AGENTSTACK_PYTHON=sys.executable,
    )
    if inside_herdr:
        env["HERDR_PANE_ID"] = "p_fixture"
    result = subprocess.run(["/bin/bash", "-c", script], env=env, text=True, capture_output=True, timeout=5)
    assert result.returncode == 0, result.stderr
    assert ("retire-effect" in result.stdout) is retire


def test_actual_detached_resume_proves_existing_binding_before_launch(tmp_path, monkeypatch):
    monkeypatch.setattr(server.herdr_state, "client", lambda: SimpleNamespace(
        launch=lambda *args, **kwargs: pytest.fail("unverified resume must never start a terminal"),
    ))
    monkeypatch.setattr(server, "_terminal_bindings", lambda *_: SimpleNamespace(
        resolve=lambda name: {"project_key": "/wrong/project"},
    ))
    monkeypatch.setattr(server, "PROJECT_KEY", "/expected/project")
    result = server._launch_terminal_resume(str(tmp_path), ["/bin/false"], {}, title="Beta", open_terminal=False)
    assert result["ok"] is False and "another project" in result["error"]


def test_signal_measurement_failure_does_not_borrow_ambient_herdr(monkeypatch):
    with running_herdr() as (root, client):
        runtime = root / "rt"
        configure(monkeypatch, runtime, client.path)
        launch("Beta", root)
        assert mail_signals.session_names() == {"Beta"}
        monkeypatch.setenv("HERDR_SOCKET_PATH", str(client.path))
        # A symlink is deliberately an unsafe endpoint, not positive absence.
        alias = root / "unsafe.sock"
        alias.symlink_to(client.path)
        configure(monkeypatch, runtime, alias)
        assert mail_signals.session_names() is None
