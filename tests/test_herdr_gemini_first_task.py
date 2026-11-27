"""Drive the real Antigravity startup relay through a guarded Herdr PTY fixture."""
from __future__ import annotations

import json
from pathlib import Path
import sys

from _herdr_fixture import running_herdr, wait_until


ROOT = Path(__file__).resolve().parents[1]

EDITOR = r'''
import json
import os
from pathlib import Path
import sys
import time
import tty

output = Path(sys.argv[1])
startup = Path(os.environ["AGENTSTACK_AGY_FIRST_TASK_DIR"])
trigger = os.environ["AGENTSTACK_AGY_FIRST_TASK_TRIGGER"].encode()
tty.setraw(0)
draft = b""
menu = False

def draw():
    line = "─" * 55
    if menu:
        frame = (
            "MCP Servers\r\n✓ orrery-mail  Tools: send_message\r\n"
            "✓ chrome-devtools  Tools: new_page\r\n"
            "Keyboard: ↑/↓ Navigate  enter Actions  esc Exit\r\n"
            "auto · Gemini 4 Neon · high\x1b[5;2H"
        )
    else:
        frame = (line + "\r\n> " + draft.decode() + "\r\n" + line
                 + "\r\nauto · Gemini 4 Neon · high\x1b[2;" + str(3 + len(draft)) + "H")
    os.write(1, ("\x1b[?2004h\x1b[2J\x1b[H" + frame).encode())

def record(event, value):
    with output.open("a") as stream:
        stream.write(json.dumps([event, value]) + "\n")

draw()
while True:
    key = os.read(0, 1)
    if key == b"\x1b" and menu:
        assert not draft
        record("close menu", "")
        menu = False
        draw()
    elif key == b"\x1b":
        while len(key) < 6:
            key += os.read(0, 1)
        assert key == b"\x1b[200~"
        while not draft.endswith(b"\x1b[201~"):
            draft += os.read(0, 1)
        draft = draft[:-6]
        record("paste", "/mcp" if draft == b"/mcp" else "<trigger>")
        draw()
    elif key == b"\r":
        if draft == b"/mcp":
            record("submit", "/mcp")
            draft = b""
            menu = True
            draw()
        elif draft == trigger:
            record("submit", (startup / "payload").read_text())
            draft = b""
            draw()
            (startup / "acknowledged").touch()
            time.sleep(1)
            raise SystemExit(0)
        else:
            raise AssertionError("unexpected submission")
    else:
        raise AssertionError("input did not use bracketed paste")
'''

DRIVER = r'''
import os
from pathlib import Path
import subprocess
import sys

root, runtime, editor, events, outcome = map(Path, sys.argv[1:])
sys.path.insert(0, str(root))
from hooks.gemini_interactive import _run_first_task
from herdr_agent_bindings import AgentBindings, binding_identity
from herdr_runtime import HerdrClient

name = "FixtureAntigravity"
subprocess.run([sys.executable, str(root / "bin/lib/herdr_agent_bindings.py"),
                "bind-current", name, "--owner-pid", str(os.getpid())], check=True)
bindings = AgentBindings(runtime, HerdrClient.from_env())
identity = binding_identity(bindings.current())
try:
    answer = _run_first_task([sys.executable, str(editor), str(events), "-i", "Fixture task body."],
                             env=os.environ, runtime=runtime, name=name, identity=identity,
                             servers=("orrery-mail", "chrome-devtools"), bindings=bindings)
except Exception as error:
    outcome.write_text(str(error))
    raise
else:
    outcome.write_text(str(answer))
'''

def test_antigravity_mcp_menu_and_first_task_use_native_guarded_input(tmp_path):
    editor = tmp_path / "editor.py"
    driver = tmp_path / "driver.py"
    editor.write_text(EDITOR, encoding="utf-8")
    driver.write_text(DRIVER, encoding="utf-8")
    outcome = tmp_path / "outcome"
    events = tmp_path / "events.jsonl"
    runtime = tmp_path / "runtime"
    runtime.mkdir(mode=0o700)
    with running_herdr() as (root, client):
        assert client.terminal_capabilities()["guarded_input"]
        client.launch("Antigravity startup fixture", root,
                      [sys.executable, str(driver), str(ROOT), str(runtime), str(editor),
                       str(events), str(outcome)],
                      env={"AGENTSTACK_HERDR_SOCKET": str(client.path),
                           "AGENTSTACK_RUNTIME_DIR": str(runtime),
                           "AGENTSTACK_PROJECT_KEY": "fixture-project"})
        assert wait_until(lambda: outcome.read_text() if outcome.is_file() else None,
                          timeout=30) == "0"
        assert [json.loads(line) for line in events.read_text().splitlines()] == [
            ["paste", "/mcp"], ["submit", "/mcp"], ["close menu", ""],
            ["paste", "<trigger>"], ["submit", "Fixture task body."],
        ]
