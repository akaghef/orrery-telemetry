"""A resumed Claude leaves its Mail row as it found it (#143).

The login shell launched by do_resume is exercised in Herdr with a
synthetic CLI and a local Mail stand-in, so the assertions are about what the
real command does after the conversation ends, not about its text.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory

import pytest

from dashboard import server
from claude_resume_harness import bind_terminal, mail, run_resumed
from _herdr_fixture import running_herdr, wait_until
from herdr_agent_bindings import AgentBindings
from test_claude_resume_mail import NAME, ROOT, TOKEN, resume


@pytest.mark.parametrize("status", [0, 3])
def test_token_only_exit_retires_the_row_resume_unretired(resume, mail, tmp_path, status):
    """#143: without child state nothing re-retired the row after `/exit`."""
    runtime, registration, launches, calls = resume
    token = runtime / f"agent_token_{NAME}"
    before = (token.read_bytes(), token.stat().st_mode)
    result = server.do_resume(NAME, open_terminal=False)
    assert result["ok"], result
    assert [method for method, _ in calls] == ["register_agent", "unretire_agent"]
    process = run_resumed(launches, tmp_path, f"exit {status}\n")
    assert process.returncode == status, process.stderr
    retires = [arguments for method, arguments in mail if method == "retire_agent"]
    assert retires == [{"project_key": registration["project_key"], "agent_name": NAME,
                        "registration_token": TOKEN}], mail
    # Exit restores the retirement only: the owner credential stays for the next resume.
    assert (token.read_bytes(), token.stat().st_mode) == before
    assert not (runtime / "child-agents" / f"{NAME}.json").exists()
    assert TOKEN not in process.stdout + process.stderr + json.dumps(launches)


def test_token_only_exit_leaves_a_row_that_was_active_before_resume(resume, mail, tmp_path):
    runtime, registration, launches, calls = resume
    registration["retired_at"] = None
    result = server.do_resume(NAME, open_terminal=False)
    assert result["ok"], result
    process = run_resumed(launches, tmp_path, "exit 0\n")
    assert process.returncode == 0, process.stderr
    assert "retire_agent" not in [method for method, _ in mail]
    assert (runtime / f"agent_token_{NAME}").read_text() == TOKEN


def exit_calls(mail):
    return [method for method, _ in mail if method in {"release_file_reservations", "retire_agent"}]


@pytest.mark.parametrize("case", ["live_terminal", "live_lease", "herdr_unreadable"])
def test_exit_leaves_mail_alone_while_the_identity_lives_elsewhere(resume, mail, tmp_path, case):
    """An exiting copy must preserve another live copy's Mail and reservations."""
    runtime, registration, launches, _ = resume
    assert server.do_resume(NAME, open_terminal=False)["ok"]
    with running_herdr() as (root, herdr):
        sleeper = None
        try:
            cleanup_endpoint = None
            own_binding = case == "live_lease"
            if case in {"live_terminal", "herdr_unreadable"}:
                bind_terminal(herdr, tmp_path, runtime, NAME, registration["project_key"])
            if case == "herdr_unreadable":
                cleanup_endpoint = root / "unsafe.sock"
                with socket.socket(socket.AF_UNIX) as stream:
                    stream.bind(str(cleanup_endpoint))
                cleanup_endpoint.chmod(0o666)
            elif case == "live_lease":
                sleeper = subprocess.Popen(["/bin/sleep", "60"])
                lease = runtime / "live-sessions" / NAME / str(sleeper.pid)
                lease.parent.mkdir(parents=True)
                lease.write_text("")
            process = run_resumed(launches, tmp_path, "exit 0\n", herdr=herdr,
                                  bind_current=own_binding, cleanup_endpoint=cleanup_endpoint)
        finally:
            if sleeper:
                sleeper.kill()
                sleeper.wait()
    assert process.returncode == 0, process.stderr
    assert exit_calls(mail) == [], mail
    assert NAME in process.stderr
    assert (runtime / f"agent_token_{NAME}").read_text() == TOKEN


@pytest.mark.parametrize("case", ["own_terminal", "closed_terminal", "dead_lease", "empty_inventory"])
def test_exit_retires_when_no_other_copy_is_alive(resume, mail, tmp_path, case):
    runtime, registration, launches, _ = resume
    assert server.do_resume(NAME, open_terminal=False)["ok"]
    with running_herdr() as (_, herdr):
        if case == "closed_terminal":
            target = bind_terminal(herdr, tmp_path, runtime, NAME, registration["project_key"])
            herdr.close(target)
            wait_until(lambda: AgentBindings(runtime, herdr).proven_terminal_absent(NAME))
        elif case == "dead_lease":
            lease = runtime / "live-sessions" / NAME / "999999"
            lease.parent.mkdir(parents=True)
            lease.write_text("")
        process = run_resumed(launches, tmp_path, "exit 0\n", herdr=herdr,
                              bind_current=case in {"own_terminal", "dead_lease"})
    assert process.returncode == 0, process.stderr
    # Reservations are released by the SessionEnd hook.
    assert exit_calls(mail) == ["retire_agent"], mail


def plain_cleanup(tmp_path, runtime, registration, socket_path):
    env = {**os.environ, "AGENTSTACK_HERDR_SOCKET": str(socket_path),
           "AGENTSTACK_PYTHON": sys.executable, "AGENTSTACK_RUNTIME_DIR": str(runtime),
           "AGENTSTACK_HOOKS_DIR": str(ROOT / "hooks"), "AGENTSTACK_RUNTIME_MODE": "legacy",
           "AGENTSTACK_MAIL_HTTP_BEARER_MODE": "disabled", "AGENTSTACK_CLEANUP_RETIRE_ONLY": "1",
           "PROJECT_KEY": registration["project_key"]}
    env.pop("HERDR_SOCKET_PATH", None)
    env.pop("HERDR_PANE_ID", None)
    return subprocess.run(["/bin/bash", str(ROOT / "hooks/cleanup-child-agent.sh"), NAME],
                          env=env, cwd=tmp_path, capture_output=True, text=True, timeout=30)


@pytest.mark.parametrize("endpoint,retired", [("absent", True), ("stale", True), ("unsafe", False)])
def test_plain_terminal_exit_classifies_actual_herdr_endpoint(resume, mail, tmp_path, endpoint, retired):
    """Known absence retires. Unreadable evidence of a live owner preserves Mail."""
    runtime, registration, _, _ = resume
    with running_herdr() as (_, herdr):
        target = bind_terminal(herdr, tmp_path, runtime, NAME, registration["project_key"])
        if endpoint == "unsafe":
            mode = herdr.path.stat().st_mode & 0o777
            herdr.path.chmod(0o666)
            try:
                result = plain_cleanup(tmp_path, runtime, registration, herdr.path)
            finally:
                herdr.path.chmod(mode)
        else:
            herdr.close(target)
            wait_until(lambda: AgentBindings(runtime, herdr).proven_terminal_absent(NAME))
            with TemporaryDirectory(prefix="ot-cleanup-", dir="/tmp") as raw:
                absent = Path(raw).resolve() / "herdr.sock"
                if endpoint == "stale":
                    with socket.socket(socket.AF_UNIX) as stream:
                        stream.bind(str(absent))
                    absent.chmod(0o600)
                result = plain_cleanup(tmp_path, runtime, registration, absent)
    assert result.returncode == 0, result.stderr
    assert exit_calls(mail) == (["retire_agent"] if retired else []), (result.stderr, mail)
    assert (runtime / f"agent_token_{NAME}").read_text() == TOKEN


def test_permission_denied_endpoint_retains_identity_and_signal_inventory(resume, mail, tmp_path, monkeypatch):
    """A real EACCES is unknown for both cleanup and signal pruning."""
    from dashboard import mail_signals

    runtime, registration, _, _ = resume
    token = runtime / f"agent_token_{NAME}"
    before = token.read_bytes()
    with running_herdr() as (root, herdr):
        bind_terminal(herdr, tmp_path, runtime, NAME, registration["project_key"])
        monkeypatch.setenv("AGENTSTACK_HERDR_SOCKET", str(herdr.path))
        monkeypatch.setenv("AGENTSTACK_RUNTIME_DIR", str(runtime))
        root.chmod(0o000)
        try:
            with pytest.raises(PermissionError):
                herdr.path.lstat()
            sessions = mail_signals.session_names()
            result = plain_cleanup(tmp_path, runtime, registration, herdr.path)
            assert result.returncode == 0, result.stderr
            assert (sessions, exit_calls(mail), token.read_bytes()) == (None, [], before), (sessions, mail, result.stderr)
        finally:
            root.chmod(0o700)
