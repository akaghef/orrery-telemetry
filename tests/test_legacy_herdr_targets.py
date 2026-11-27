"""A native Herdr terminal is usable only through its current ORRERY owner."""

import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pytest

from _herdr_fixture import ROOT, HerdrClient, HerdrError, running_herdr, wait_until
from herdr_agent_bindings import BindingError
import herdr_runtime
from legacy_herdr_targets import LegacyTargets


def start_owner(root, client, name="Alpha", *, leave_shell=False):
    ready = root / f"{name}.ready"
    # The fixture is an ordinary real process in a real Herdr terminal.
    # Register from that process so the registry must verify native ancestry.
    program = """
import os
from pathlib import Path
import sys
sys.path.insert(0, sys.argv[1])
from herdr_agent_bindings import AgentBindings
from herdr_runtime import HerdrClient
AgentBindings(Path(sys.argv[2]), HerdrClient()).bind_current(sys.argv[3], os.getpid())
Path(sys.argv[4]).touch()
for line in sys.stdin:
    if line.strip() == "finish owner":
        break
    print("owner observed: " + line.strip(), flush=True)
"""
    argv = [sys.executable, "-u", "-c", program, str(ROOT / "bin/lib"), str(root), name, str(ready)]
    if leave_shell:
        argv = ["/bin/sh", "-c", '"$@"; exec /bin/cat', "fixture", *argv]
    target = client.launch(name, root, argv, {"AGENTSTACK_HERDR_SOCKET": str(client.path),
                                             "AGENTSTACK_PROJECT_KEY": "Fixture project"})
    wait_until(ready.exists)
    return target


def test_live_name_matches_exact_owner_and_survives_pane_move():
    with running_herdr() as (root, client):
        start_owner(root, client)
        targets = LegacyTargets(client, runtime=root)
        pinned = targets.lookup("Alpha")
        assert pinned is not None and pinned.binding["project_key"] == "Fixture project"
        assert targets.lookup("alpha") is None and targets.lookup("AlphaX") is None
        unrelated = client.launch("Alpha", root, ["/bin/cat"])
        assert targets.lookup("Alpha", terminal_id=unrelated.terminal_id) is None
        client.call("pane.move", {
            "pane_id": pinned.target.pane_id,
            "destination": {"type": "new_tab", "workspace_id": unrelated.workspace_id, "label": "Moved"},
        })
        assert targets.still_current(pinned)
        client.send_input(pinned.target, text="correct recipient", keys=("enter",))
        wait_until(lambda: "owner observed: correct recipient" in client.read(pinned.target))
        assert "correct recipient" not in client.read(unrelated)


@pytest.mark.parametrize("effect", ["send", "close", "attach"])
def test_replacement_after_read_refuses_effect_in_still_live_terminal(effect):
    with running_herdr() as (root, client):
        original = start_owner(root, client, leave_shell=True)
        targets = LegacyTargets(client, runtime=root)
        pinned = targets.lookup("Alpha")
        assert pinned is not None and pinned.target.pid != original.pid
        client.read(pinned.target)
        client.send_input(original, text="finish owner", keys=("enter",))
        wait_until(lambda: not targets.still_current(pinned))
        # The PTY root and visible terminal survive its registered AI owner.
        assert client.refresh(original).terminal_id == pinned.target.terminal_id
        assert targets.lookup("Alpha") is None
        assert not targets.proven_absent("Alpha"), "a replaced owner is distinct from no receipt"
        with pytest.raises(HerdrError, match="HERDR_TARGET_(UNAVAILABLE|CHANGED)"):
            if effect == "send":
                client.send_input(pinned.target, text="must not reach new occupant", keys=("enter",))
            elif effect == "close":
                client.close(pinned.target)
            else:
                client.attach_argv(pinned.target)
        assert "must not reach new occupant" not in client.read(original)


def test_legacy_scope_rejects_protected_runtime_endpoint(monkeypatch):
    with running_herdr() as (root, client):
        monkeypatch.setattr("legacy_herdr_targets.global_server_root", lambda: root)
        with pytest.raises(BindingError, match="protected Herdr endpoint"):
            LegacyTargets(client, runtime=root)
        assert client.status()["status"] == "running"


def test_process_group_with_shell_outside_agent_owner_is_never_signaled(monkeypatch):
    with running_herdr() as (root, client):
        original = start_owner(root, client, leave_shell=True)
        targets = LegacyTargets(client, runtime=root)
        owner = targets.lookup("Alpha")
        assert owner is not None and owner.target.pid != original.pid
        assert os.getpgid(owner.target.pid) == os.getpgid(original.pid)

        def unexpected_signal(*_):
            pytest.fail("process group signal targeted a different owner")

        monkeypatch.setattr(os, "killpg", unexpected_signal)
        with pytest.raises(BindingError, match="process group contains a process outside"):
            targets.bindings.stop_group("Alpha")
        assert targets.still_current(owner)


def test_confirmed_empty_catalog_distinguishes_missing_server():
    with TemporaryDirectory(prefix="ot-herdr-absent-", dir="/tmp") as directory:
        root = Path(directory).resolve()
        endpoint = root / "not-created" / "herdr.sock"
        targets = LegacyTargets(HerdrClient(endpoint), runtime=root)
        with pytest.raises(HerdrError, match="HERDR_SERVER_NOT_RUNNING"):
            targets.proven_absent("Alpha")
        assert not endpoint.parent.exists()
    with running_herdr() as (root, client):
        assert LegacyTargets(client, runtime=root).proven_absent("Alpha")


def test_failed_process_observation_does_not_prove_absence_or_send(monkeypatch):
    with running_herdr() as (root, client):
        target = start_owner(root, client)
        targets = LegacyTargets(client, runtime=root)
        owner = targets.lookup("Alpha")
        assert owner is not None
        probe = herdr_runtime._PROCESS["process_start"]

        def fail_observation(pid, **kwargs):
            return None if pid == target.pid else probe(pid, **kwargs)

        with monkeypatch.context() as local:
            local.setitem(herdr_runtime._PROCESS, "process_start", fail_observation)
            with pytest.raises(BindingError, match="cannot verify"):
                targets.lookup("Alpha")
            assert not targets.proven_absent("Alpha")
            with pytest.raises(HerdrError, match="HERDR_OBSERVATION_UNAVAILABLE"):
                client.send_input(owner.target, text="must not reach unverified owner", keys=("enter",))
        assert "must not reach unverified owner" not in client.read(target)


def test_changed_native_peer_is_refused_at_delayed_cli_attach():
    with TemporaryDirectory(prefix="ot-herdr-attach-", dir="/tmp") as directory:
        root = Path(directory).resolve()
        endpoint = root / "herdr.sock"
        with patch.dict(os.environ, {"HOME": str(root)}):
            first = HerdrClient(endpoint)
            first.ensure_server()
            try:
                target = first.launch("Old endpoint", root, ["/bin/cat"])
            finally:
                first.stop_server()
                wait_until(lambda: not endpoint.exists())
            second = HerdrClient(endpoint)
            second.ensure_server()
            try:
                current = second.launch("New endpoint", root, ["/bin/cat"])
                with pytest.raises(HerdrError, match="HERDR_SERVER_CHANGED"):
                    first.snapshot()
                # Run the actual delayed attach boundary, using a real
                # resident terminal but the admission from the replaced peer.
                rejected = subprocess.run(
                    [str(ROOT / "bin/agentstack-herdr"), "--socket", str(endpoint), "attach",
                     current.terminal_id, "--server-pid", str(target.server_pid),
                     "--server-start", target.server_start],
                    capture_output=True, text=True, timeout=10, check=False,
                )
                assert rejected.returncode == 2 and rejected.stderr.strip() == "HERDR_SERVER_CHANGED"
                assert second.refresh(current).terminal_id == current.terminal_id
            finally:
                second.stop_server()
                wait_until(lambda: not endpoint.exists())
