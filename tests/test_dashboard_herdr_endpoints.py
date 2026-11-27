"""Dashboard observations stay within the exact selected Herdr endpoint."""
from __future__ import annotations

from pathlib import Path
import socket

import pytest

from _herdr_fixture import HerdrClient, HerdrError, running_herdr, wait_until
from dashboard import server


PROJECT = "/fixtures/dashboard"


def configure(monkeypatch, runtime, endpoint):
    runtime.mkdir(mode=0o700, exist_ok=True)
    monkeypatch.setenv("AGENTSTACK_HERDR_SOCKET", str(endpoint))
    monkeypatch.setenv("AGENTSTACK_RUNTIME_DIR", str(runtime))
    monkeypatch.setattr(server, "RUNTIME_DIR", str(runtime))
    monkeypatch.setattr(server, "PROJECT_KEY", PROJECT)


def launch(name, root, *, marker=None):
    marker = marker or name
    result = server._launch_terminal_resume(
        str(root), ["/bin/sh", "-c", 'printf "%s\\n" "$1"; exec /bin/sleep 120', "fixture", marker],
        {"AGENTSTACK_PROJECT_KEY": PROJECT}, title=name, open_terminal=False,
    )
    assert result["ok"], result
    return server._terminal_target(name)


def test_capture_revalidates_each_request_and_retains_one_active_inventory(monkeypatch):
    with running_herdr() as (root, client):
        configure(monkeypatch, root / "rt", client.path)
        target = launch("Alpha", root)
        wait_until(lambda: "Alpha" in server._terminal_capture("Alpha"))
        queries = []
        actual = server.herdr_state.target_for

        def measured(name, *args, **kwargs):
            queries.append(name)
            return actual(name, *args, **kwargs)

        monkeypatch.setattr(server.herdr_state, "target_for", measured)
        for _ in range(3):
            assert "Alpha" in server._terminal_capture("Alpha")
            assert list(server.terminal_sessions()) == ["Alpha"]
        assert queries == ["Alpha"] * 3

        client.close(target)
        wait_until(lambda: not server.terminal_sessions())
        with pytest.raises(RuntimeError, match="unavailable|changed"):
            server._terminal_capture("Alpha")
        assert queries == ["Alpha"] * 4


@pytest.mark.parametrize("variant", ["additional-root", "nested-sibling", "socket-sibling"])
def test_a_different_socket_never_reuses_an_old_dashboard_target(monkeypatch, variant):
    with running_herdr() as (root, client):
        runtime = root / "rt"
        configure(monkeypatch, runtime, client.path)
        target = launch("Alpha", root)
        assert list(server.terminal_sessions()) == ["Alpha"]

        if variant == "additional-root":
            alternate = root / "outside" / "other.sock"
        elif variant == "nested-sibling":
            alternate = root / "inside" / "deeper" / "other.sock"
        else:
            alternate = root / "other.sock"
        # Ensure the sibling or nested socket is actually a separate server.
        alternate.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        other = HerdrClient(alternate)
        other.ensure_server()
        try:
            configure(monkeypatch, runtime, other.path)
            launch("Beta", root)
            assert list(server.terminal_sessions()) == ["Beta"]
            with pytest.raises(RuntimeError):
                server._terminal_capture("Alpha", terminal_id=target.terminal_id)
            assert "Beta" in wait_until(lambda: server._terminal_capture("Beta"))

            configure(monkeypatch, runtime, client.path)
            assert list(server.terminal_sessions()) == ["Alpha"]
            assert "Alpha" in server._terminal_capture("Alpha")
        finally:
            other.stop_server()
            wait_until(lambda: not other.path.exists())


def test_restart_at_same_endpoint_invalidates_old_target_before_using_new_process(tmp_path, monkeypatch):
    import tempfile

    with tempfile.TemporaryDirectory(prefix="dash-herdr-", dir="/tmp") as directory:
        root = Path(directory).resolve()
        endpoint = root / "herdr.sock"
        old = HerdrClient(endpoint)
        old.ensure_server()
        new = None
        try:
            configure(monkeypatch, root / "rt", endpoint)
            target = launch("Alpha", root)
            old.stop_server()
            wait_until(lambda: not endpoint.exists())
            assert server.terminal_sessions() == {}

            new = HerdrClient(endpoint)
            new.ensure_server()
            replacement = launch("Alpha", root, marker="replacement")
            assert (replacement.server_pid, replacement.server_start) != (target.server_pid, target.server_start)
            assert replacement.terminal_id != target.terminal_id
            with pytest.raises(RuntimeError, match="unavailable|changed"):
                server._terminal_capture("Alpha", terminal_id=target.terminal_id)
            assert "replacement" in wait_until(lambda: server._terminal_capture("Alpha"))
        finally:
            if new is not None:
                new.stop_server()
            elif endpoint.exists():
                old.stop_server()


def test_alias_retarget_and_socket_without_peer_do_not_borrow_any_real_server(monkeypatch):
    with running_herdr() as (root, client), running_herdr() as (other_root, other):
        runtime = root / "rt"
        configure(monkeypatch, runtime, client.path)
        launch("Alpha", root)
        configure(monkeypatch, runtime, other.path)
        launch("Beta", other_root)

        alias = root / "alias"
        alias.symlink_to(root, target_is_directory=True)
        configure(monkeypatch, runtime, alias / client.path.name)
        assert server.terminal_sessions() == {}
        alias.unlink()
        alias.symlink_to(other_root, target_is_directory=True)
        assert server.terminal_sessions() == {}

        stale = root / "stale.sock"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.bind(str(stale))
        stale.chmod(0o600)
        monkeypatch.setenv("HERDR_SOCKET_PATH", str(other.path))
        configure(monkeypatch, runtime, stale)
        assert server.terminal_sessions() == {}
        with pytest.raises((HerdrError, RuntimeError)):
            server._terminal_capture("Beta")
