#!/usr/bin/env python3
"""EXIT must reach the agent even when a shell wrapper is the pane's leader.

`#{pane_current_command}` names the foreground process-group leader. Under a
`bash -lc '… codex …'` wrapper (Linux / WSL2, no job control) that leader is
"bash" while Codex is alive, and do_exit took its zombie-shell branch: it typed
a bare `exit` into Codex, which ignored it (SandyTuring, WSL2, 2026-09-07). The
fix walks the pane's descendants; these pin both the walk and the branch.
"""
from __future__ import annotations

import importlib.util
import os
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
SERVER = ROOT / "dashboard" / "server.py"


def _load_server():
    backup = dict(os.environ)
    os.environ.setdefault("AGENTSTACK_TERMINAL", "none")
    try:
        spec = importlib.util.spec_from_file_location(
            f"agentstack_server_exit_test_{id(SERVER)}", SERVER
        )
        module = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        module_name = spec.name
        previous = sys.modules.get(module_name)
        sys.modules[module_name] = module
        try:
            spec.loader.exec_module(module)
            return module
        finally:
            if previous is None:
                sys.modules.pop(module_name, None)
            else:
                sys.modules[module_name] = previous
    finally:
        os.environ.clear()
        os.environ.update(backup)


# pane pid 4237 is a bash wrapper; node (codex) is its child, codex a grandchild.
_WSL_TREE = (
    "4237 913 bash\n"
    "4249 4237 node\n"
    "4263 4249 codex\n"
    "5000 1 unrelated\n"
)
_ZOMBIE_TREE = (
    "4237 913 bash\n"
    "5000 1 node\n"      # a node that is NOT under the pane must not count
)
_MAC_TREE = (
    "800 1 zsh\n"
    "801 800 /Applications/Claude.app/Contents/MacOS/claude\n"
)


def test_descendant_walk_finds_the_agent_under_a_wrapper_shell():
    server = _load_server()
    assert server._pane_agent_process("x", ps_output=_WSL_TREE) == "node"
    assert server._pane_agent_process("x", ps_output=_MAC_TREE) == "claude"
    assert server._pane_agent_process("x", ps_output=_ZOMBIE_TREE) == ""


def _run_exit(monkeypatch, server, pane_cmd, tree, category, **terminal_options):
    from _exit_terminal import ExitTerminal
    terminal = ExitTerminal(monkeypatch, server, "SandyTuring", pane_command=pane_cmd, **terminal_options)
    original = server._pane_agent_process
    monkeypatch.setattr(server, "_pane_agent_process", lambda pane: original(pane, tree))
    monkeypatch.setattr(server, "lookup_agent", lambda *args, **kwargs: {"category": category, "attached": False})
    return server.do_exit("SandyTuring"), terminal.mutations


def test_exit_sends_slash_exit_to_codex_behind_a_bash_wrapper(monkeypatch):
    server = _load_server()
    result, sent = _run_exit(monkeypatch, server, "bash", _WSL_TREE, "agent")
    assert result["ok"], result
    assert "exit-sent" in result["actions"] and "shell-exit-sent" not in result["actions"], result
    assert sent == [("paste", "/exit"), ("key", "enter")]


def test_exit_keeps_slash_exit_for_a_live_agent_the_classifier_called_finished(monkeypatch):
    # #19 made the "finished" category authoritative for Codex, but Claude is
    # still classified from pane_current_command + title glyph, and every
    # Claude session on macOS is `zsh > claude`. A glyph-less live Claude
    # reaches do_exit as "finished"; the descendant walk must still see the
    # agent below the shell and send /exit instead of typing `exit` into it.
    server = _load_server()
    live_mac_tree = "4237 913 zsh\n4250 4237 claude\n5000 1 unrelated\n"
    result, sent = _run_exit(monkeypatch, server, "zsh", live_mac_tree, "finished", editor="claude")
    assert result["ok"], result
    assert "wrapper-shell:zsh>claude" in result["actions"], result
    assert "exit-sent" in result["actions"] and "shell-exit-sent" not in result["actions"], result
    assert sent == [("paste", "/exit"), ("key", "enter")]


def test_exit_leaves_a_finished_shell_for_the_operator(monkeypatch):
    server = _load_server()
    result, sent = _run_exit(monkeypatch, server, "bash", _ZOMBIE_TREE, "finished")
    assert result["ok"] is False
    assert "remaining shell" in result["error"]
    assert not sent


@pytest.mark.parametrize("screen", ["model", "approval", "composer"])
def test_exit_keys_on_a_private_herdr_server(monkeypatch, tmp_path, screen):
    from _herdr_fixture import running_herdr, wait_until

    server = _load_server()
    received = tmp_path / "input"
    tui = r"""
import os, pathlib, sys, tty
capture, screen = pathlib.Path(sys.argv[1]), sys.argv[2]
tty.setraw(0)
options = {
    "model": "Select a model\r\n> 1. Gemini 4 Neon\r\n  2. Gemini 4 Flash\r\nEnter to select · Esc to cancel",
    "approval": "Do you want to make this edit to demo.txt?\r\n❯ 1. Yes\r\n  2. No\r\nEsc to cancel",
    "composer": "› ",
}
os.write(1, b"\x1b[?2004h" + options[screen].encode())
if screen == "composer":
    os.write(1, b"\r\n? for shortcuts\x1b[1;3H")
capture.touch()
while True:
    data = os.read(0, 4096)
    if not data:
        break
    with capture.open("ab") as output:
        output.write(data)
    if screen == "composer":
        if b"\r" in data:
            os.write(1, b"\x1b[1;3H\x1b[K")
        else:
            os.write(1, data.replace(b"\x1b[200~", b"").replace(b"\x1b[201~", b""))
"""
    with running_herdr() as (directory, client):
        runtime = directory / "rt"
        runtime.mkdir(mode=0o700)
        project = "/fixtures/exit"
        monkeypatch.setenv("AGENTSTACK_HERDR_SOCKET", str(client.path))
        monkeypatch.setenv("AGENTSTACK_RUNTIME_DIR", str(runtime))
        monkeypatch.setattr(server, "RUNTIME_DIR", str(runtime))
        monkeypatch.setattr(server, "HOOKS_DIR", str(ROOT / "hooks"))
        monkeypatch.setattr(server, "PROJECT_KEY", project)
        monkeypatch.setattr(server, "lookup_agent", lambda *args, **kwargs: {
            "category": "agent", "program": "codex", "attached": False,
        })
        launch = server._launch_terminal_resume(
            str(directory), [sys.executable, "-I", "-c", tui, str(received), screen],
            {"AGENTSTACK_PROJECT_KEY": project, "LC_CTYPE": "C.UTF-8"},
            title="ExitProbe", open_terminal=False,
        )
        assert launch["ok"], launch
        wait_until(received.exists)
        result = server.do_exit("ExitProbe")
        if screen == "composer":
            assert result["ok"], result
            assert received.read_bytes() == b"\x1b[200~/exit\x1b[201~\r"
        else:
            assert "Close any selection or approval" in result["error"], result
            assert received.read_bytes() == b""
