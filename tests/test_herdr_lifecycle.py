"""Exercise launcher identity and process reuse against an isolated real Herdr server."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bin/lib"))
from herdr_agent_bindings import AgentBindings, binding_identity
from herdr_runtime import HerdrClient, Target


def wait_for(read, expected=bool, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = read()
        if expected(value):
            return value
        time.sleep(0.05)
    pytest.fail(f"no matching observed state before the deadline: {value!r}")


@pytest.fixture
def herdr_lifecycle(monkeypatch):
    assert shutil.which("herdr"), "real Herdr is required for terminal lifecycle tests"
    with tempfile.TemporaryDirectory(prefix="orrery-life-", dir=Path("/tmp").resolve()) as raw:
        root = Path(raw)
        runtime = root / "runtime"
        runtime.mkdir(mode=0o700)
        socket = root / "herdr.sock"
        home = root / "home"
        home.mkdir(mode=0o700)
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("SHELL", "/bin/bash")
        monkeypatch.setenv("AGENTSTACK_HOME", str(root))
        monkeypatch.setenv("AGENTSTACK_RUNTIME_DIR", str(runtime))
        monkeypatch.setenv("AGENTSTACK_HERDR_SOCKET", str(socket))
        monkeypatch.setenv("AGENTSTACK_PYTHON", sys.executable)
        client = HerdrClient(socket)
        server = client.ensure_server()
        try:
            yield root, client, AgentBindings(runtime, client)
        finally:
            client.stop_server()
            def stopped():
                process = subprocess.run(
                    ["/bin/ps", "-p", str(server["server_pid"]), "-o", "stat="],
                    capture_output=True, text=True, check=False, timeout=4,
                )
                return process.returncode == 1 or process.stdout.strip().startswith("Z")
            wait_for(stopped)



def test_delegated_launch_uses_native_herdr_binding_for_reads_and_close(herdr_lifecycle):
    root, client, registry = herdr_lifecycle
    script = '''
set -euo pipefail
. "$1"
ags_child_terminal_launch FixtureAgent "$2" --env AGENTSTACK_PROJECT_KEY=fixture-project \
  --env PARENT_AGENT=FixtureParent 'echo Herdr lifecycle ready; sleep 120'
ags_bound_terminal read FixtureAgent --source visible
'''
    result = subprocess.run(["/bin/bash", "-c", script, "_",
                             str(ROOT / "bin/lib/agentstack-launch.sh"), str(root)],
                            capture_output=True, text=True, check=True, timeout=20)
    assert "Herdr lifecycle ready" in result.stdout
    row = registry.resolve("FixtureAgent")
    assert row["project_key"] == "fixture-project"
    assert row["launch_env"]["PARENT_AGENT"] == "FixtureParent"
    assert registry.claimed_terminal_ids() == frozenset({row["target"]["terminal_id"]})
    assert registry.proven_terminal_absent("UnregisteredFixture")
    assert not registry.proven_terminal_absent("FixtureAgent")
    assert binding_identity(row).startswith(f'FixtureAgent|{row["target"]["terminal_id"]}|')
    assert client.read(Target(**row["target"])).strip() == "Herdr lifecycle ready"
    old_pane = row["target"]["pane_id"]
    client.call("pane.move", {
        "pane_id": old_pane,
        "destination": {"type": "new_workspace", "label": "Moved launch"},
    })
    moved = registry.resolve("FixtureAgent")
    assert moved["target"]["pane_id"] != old_pane
    assert moved["target"]["terminal_id"] == row["target"]["terminal_id"]
    assert binding_identity(moved) == binding_identity(row)
    result = subprocess.run(
        ["/bin/bash", "-c", '. "$1"; ags_bound_terminal close FixtureAgent',
         "_", str(ROOT / "bin/lib/agentstack-launch.sh")],
        capture_output=True, check=True, timeout=10,
    )
    assert not result.stderr
    wait_for(lambda: registry.status("FixtureAgent"), lambda status: status == "replaced")
    wait_for(lambda: registry.proven_terminal_absent("FixtureAgent"))


def test_finished_owner_cannot_be_reused_when_same_herdr_terminal_stays_live(herdr_lifecycle):
    root, client, registry = herdr_lifecycle
    quit_owner = root / "stop-first-owner"
    command = '''
/bin/bash -c '
  "$1" "$2" current-available || exit 2
  "$1" "$2" bind-current --owner-pid "$$" OldAgent || exit 2
  status=0
  "$1" "$2" current-available || status=$?
  echo "occupied: $status"
  while [[ ! -f "$3" ]]; do sleep 0.1; done
' _ "$1" "$2" "$3" || exit
status=0
"$1" "$2" current-available || status=$?
echo "second occupant: $status"
sleep 120
'''
    launched = client.launch("Persistent terminal", root,
        ["/bin/bash", "-c", command, "_", sys.executable,
         str(ROOT / "bin/lib/herdr_agent_bindings.py"), str(quit_owner)],
        env={"AGENTSTACK_HERDR_SOCKET": str(client.path),
             "AGENTSTACK_RUNTIME_DIR": str(registry.directory.parent)})
    original = wait_for(lambda: registry.resolve("OldAgent"))
    assert original["target"]["terminal_id"] == launched.terminal_id
    assert original["owner_pid"] != launched.shell_pid
    wait_for(lambda: client.read(launched), lambda screen: "occupied: 1" in screen)
    quit_owner.touch()
    wait_for(lambda: client.read(launched), lambda screen: "second occupant: 0" in screen)
    assert registry.status("OldAgent") == "replaced"
    assert registry.resolve("OldAgent") is None
    assert not registry.proven_terminal_absent("OldAgent")
    assert registry.claimed_terminal_ids() == frozenset({launched.terminal_id})


@pytest.mark.parametrize("provider,entry", [
    ("claude", "agent-start"), ("codex", "agent-start-codex"), ("gemini", "agent-start-gemini"),
])
def test_top_level_launcher_preserves_provider_context_and_retained_shell(
    herdr_lifecycle, monkeypatch, provider, entry,
):
    root, client, registry = herdr_lifecycle
    target = root / "project with spaces"
    target.mkdir()
    executable = root / f"{provider}-fixture"
    executable.write_text(
        f"#!{sys.executable}\n"
        "import json, os, pathlib, sys, time\n"
        "state = {'cwd': os.getcwd(), 'name': os.environ.get('AGENT_NAME'), "
        "'agent': os.environ.get('CLAUDECODE'), 'git_dir': os.environ.get('GIT_DIR'), "
        "'parent': os.environ.get('PARENT_AGENT'), 'token': os.environ.get('CHILD_REGISTRATION_TOKEN'), "
        "'args': sys.argv[1:]}\n"
        "temp = pathlib.Path('provider.tmp')\n"
        "temp.write_text(json.dumps(state))\n"
        "temp.rename('provider.json')\n"
        "while not pathlib.Path('provider-quit').exists(): time.sleep(0.05)\n",
        encoding="utf-8")
    executable.chmod(0o700)
    monkeypatch.setenv(f"AGENTSTACK_{provider.upper()}_BIN", str(executable))
    monkeypatch.setenv("AGENTSTACK_PROJECT_KEY", "")
    monkeypatch.setenv("AGENTSTACK_MCP_URL", "http://127.0.0.1:9/mcp")
    monkeypatch.setenv("AGENTSTACK_MAIL_ENV", str(root / "unconfigured-mail"))
    monkeypatch.setenv("PARENT_AGENT", "WrongParent")
    monkeypatch.setenv("CHILD_REGISTRATION_TOKEN", "not-a-live-credential")
    monkeypatch.setenv("GIT_DIR", "/stale/project/.git")
    result = subprocess.run([str(ROOT / "bin" / entry), str(target)], capture_output=True,
                            text=True, check=True, timeout=20)
    assert "in Herdr" in result.stdout
    receipt = target / "provider.json"
    def read_receipt():
        return receipt.read_text() if receipt.is_file() else None

    try:
        record = json.loads(wait_for(read_receipt))
    except pytest.fail.Exception:
        panes = client.snapshot()["panes"]
        pytest.fail(repr([client.read(client.target(pane["terminal_id"]), source="recent",
                                      lines=50) for pane in panes]))

    assert record["cwd"] == str(target)
    assert record["name"]
    assert not record["git_dir"] and not record["parent"] and not record["token"]
    if provider == "gemini":
        assert record["args"] == ["--model", "gemini-3.8-flash-high", "--effort", "high"]
    else:
        assert record["agent"] == "1"
        if provider == "codex":
            assert "check_for_update_on_startup=false" in record["args"]
    row = registry.resolve(record["name"])
    assert row["owner_pid"] == row["target"]["pid"]
    assert client.target(row["target"]["terminal_id"]).terminal_id == row["target"]["terminal_id"]
    (target / "provider-quit").touch()
    retained = wait_for(lambda: registry.retained_terminal(record["name"]))
    assert retained["target"]["terminal_id"] == row["target"]["terminal_id"]
    assert retained["target"]["pid"] != row["target"]["pid"]
    assert registry.resolve(record["name"]) is None
