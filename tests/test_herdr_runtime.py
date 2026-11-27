"""Real Herdr proves the transport contract independently of dashboard fixtures."""

from dataclasses import replace
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pytest

from _herdr_fixture import ROOT, HerdrClient, HerdrError, running_herdr, wait_until
import herdr_runtime
from herdr_runtime import default_socket


CLI = ROOT / "bin/agentstack-herdr"


def run_cli(client, *args, input=None, env=None):
    return subprocess.run([str(CLI), "--socket", str(client.path), *args], text=True,
                          input=input, env=env, capture_output=True, timeout=10, check=False)


def test_native_launch_input_close_and_cli_binding():
    with running_herdr() as (root, client):
        marker = root / "launch.json"
        cwd = root / "a workspace"
        cwd.mkdir()
        code = """import json, os, sys
from pathlib import Path
Path(sys.argv[1]).write_text(json.dumps([os.getcwd(), os.environ["HERDR_PANE_ID"],
                                        os.environ["HERDR_SOCKET_PATH"], os.environ["PROBE"],
                                        sys.argv[2]]))
for line in sys.stdin:
    print("observed " + line.strip(), flush=True)
"""
        literal = 'a literal $variable and "quotes"'
        run = run_cli(client, "launch", "--name", "Native terminal", "--cwd", str(cwd), "--env-stdin",
                      "--", sys.executable, "-u", "-c", code, str(marker), literal,
                      input=json.dumps({"PROBE": "native launch environment"}))
        assert run.returncode == 0, run.stderr
        started = json.loads(run.stdout)
        target = client.target(started["terminal_id"], expected_pid=started["pid"],
                               expected_start=started["process_start"], pane_hint=started["pane_id"])
        assert target.server_pid == client.status()["server_pid"]
        assert client.process_info(target.pane_id)["shell_pid"] == target.pid
        observed = wait_until(lambda: marker.is_file() and marker.read_text())
        assert json.loads(observed) == [
            str(cwd), target.pane_id, str(client.path), "native launch environment", literal,
        ]
        with pytest.raises(HerdrError, match="HERDR_TARGET_CHANGED"):
            client.refresh(replace(target, shell_start="different process generation"))

        run = run_cli(client, "input", target.terminal_id, "--text-stdin", "--keys", "enter",
                      "--expected-pid", str(target.pid), "--expected-start", target.process_start,
                      "--server-pid", str(target.server_pid), "--server-start", target.server_start,
                      input="native receiver")
        assert run.returncode == 0, run.stderr
        wait_until(lambda: "observed native receiver" in client.read(target))
        assert "observed native receiver" in client.read(target, source="recent-unwrapped", lines=500,
                                                         ansi=True)

        rejected = run_cli(client, "close", target.terminal_id, "--server-pid", str(target.server_pid + 1))
        assert rejected.returncode == 2 and rejected.stderr.strip() == "HERDR_SERVER_CHANGED"
        assert client.refresh(target).terminal_id == target.terminal_id
        client.close(target)
        with pytest.raises(HerdrError, match="HERDR_TARGET_UNAVAILABLE"):
            client.resolve(target.terminal_id)


def test_terminal_identity_survives_a_herdr_workspace_move():
    with running_herdr() as (root, client):
        target = client.launch("Source", root, ["/bin/cat"])
        dest = client.launch("Destination", root, ["/bin/cat"])
        client.call("pane.move", {
            "pane_id": target.pane_id,
            "destination": {"type": "new_tab", "workspace_id": dest.workspace_id, "label": "Moved"},
        })
        moved = client.refresh(target)
        assert moved.terminal_id == target.terminal_id
        assert moved.workspace_id == dest.workspace_id
        assert moved.pane_id != target.pane_id
        assert (moved.pid, moved.process_start) == (target.pid, target.process_start)
        client.send_input(target, text="after move", keys=("enter",))
        wait_until(lambda: "after move" in client.read(target))
        assert "after move" not in client.read(dest)


def test_native_current_pane_requires_matching_endpoint(monkeypatch):
    with running_herdr() as (root, client):
        target = client.launch("Current", root, ["/bin/cat"])
        monkeypatch.setenv("HERDR_ENV", "1")
        monkeypatch.setenv("HERDR_PANE_ID", target.pane_id)
        monkeypatch.setenv("HERDR_SOCKET_PATH", str(root / "other.sock"))
        with pytest.raises(HerdrError, match="HERDR_TARGET_UNAVAILABLE"):
            client.current()
        monkeypatch.setenv("HERDR_SOCKET_PATH", str(client.path))
        assert client.current(expected_pid=target.pid) == target


def test_socket_permissions_and_epoch_are_fail_closed():
    with running_herdr() as (root, client):
        assert client.epoch[1] == client.status()["server_pid"]
        (root / "alias.sock").symlink_to(client.path)
        with pytest.raises(HerdrError, match="HERDR_SOCKET_UNSAFE"):
            HerdrClient(root / "alias.sock")
        original = os.stat(client.path).st_mode & 0o777
        try:
            client.path.chmod(0o666)
            with pytest.raises(HerdrError, match="HERDR_SOCKET_UNSAFE"):
                client.snapshot()
        finally:
            client.path.chmod(original)
        with running_herdr() as (_, other):
            target = client.launch("First", root, ["/bin/cat"])
            with pytest.raises(HerdrError, match="HERDR_SERVER_CHANGED"):
                other.refresh(target)


def test_unset_socket_uses_install_runtime_path(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENTSTACK_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setenv("AGENTSTACK_HERDR_SOCKET", "")
    assert default_socket() == Path(tmp_path / "herdr/herdr.sock")


def test_explicit_ensure_recovers_an_owned_stale_native_socket():
    with TemporaryDirectory(prefix="ot-herdr-stale-", dir="/tmp") as directory:
        root = Path(directory).resolve()
        with patch.dict(os.environ, {"HOME": str(root)}):
            endpoint = root / "herdr.sock"
            first = HerdrClient(endpoint)
            before = first.ensure_server()
            os.kill(before["server_pid"], signal.SIGKILL)
            os.waitpid(before["server_pid"], 0)
            assert endpoint.is_socket()
            next_client = HerdrClient(endpoint)
            after = next_client.ensure_server()
            try:
                assert after["server_pid"] != before["server_pid"]
                assert next_client.launch("After crash", root, ["/bin/cat"]).server_pid == after["server_pid"]
                with pytest.raises(HerdrError, match="HERDR_SERVER_CHANGED"):
                    first.snapshot()
            finally:
                next_client.stop_server()
                wait_until(lambda: not endpoint.exists())


def test_unowned_stale_socket_cannot_start_or_replace_server():
    with TemporaryDirectory(prefix="ot-herdr-unknown-", dir="/tmp") as directory:
        endpoint = Path(directory).resolve() / "herdr.sock"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.bind(str(endpoint))
        endpoint.chmod(0o600)
        identity = endpoint.stat().st_ino
        with pytest.raises(HerdrError, match="HERDR_SERVER_OWNER_UNKNOWN"):
            HerdrClient(endpoint).ensure_server()
        assert endpoint.stat().st_ino == identity


def test_ensure_waits_for_native_socket_permissions_before_admitting_peer(monkeypatch):
    original_identity = herdr_runtime._socket_identity
    original_pending = herdr_runtime._owned_socket_permissions_pending
    observed = []

    def observe_during_bind(path):
        result = original_identity(path)
        if not observed:
            # Freeze the actual new Herdr socket at its bind-time permissions
            # to exercise the otherwise very short bind/chmod window.
            path.chmod(0o700)
            observed.append("private-bind")
            return original_identity(path)
        return result

    def complete_native_chmod(path, original_parent):
        pending = original_pending(path, original_parent)
        assert pending and (path.stat().st_mode & 0o777) == 0o700
        observed.append("private-wait")
        path.chmod(0o600)
        return pending

    monkeypatch.setattr(herdr_runtime, "_socket_identity", observe_during_bind)
    monkeypatch.setattr(herdr_runtime, "_owned_socket_permissions_pending", complete_native_chmod)
    with running_herdr() as (_, client):
        assert observed == ["private-bind", "private-wait"]
        assert client.status()["status"] == "running"
        assert (client.path.stat().st_mode & 0o777) == 0o600
