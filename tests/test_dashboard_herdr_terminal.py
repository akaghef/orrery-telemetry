"""Exercise the dashboard's read path against a disposable real Herdr server."""
from __future__ import annotations

import json
from pathlib import Path
import select
import sqlite3
import subprocess
import tempfile
import threading
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from _dashboard_http_fixture import dashboard_http_fixture
from dashboard import server


def _request(http, path, payload=None):
    request = Request(f"http://127.0.0.1:{http.server_port}{path}",
                      data=None if payload is None else json.dumps(payload).encode(),
                      headers={"Content-Type": "application/json"})
    try:
        with urlopen(request, timeout=6) as response:
            return response.status, json.load(response)
    except HTTPError as error:
        with error:
            return error.code, json.load(error)


def _mail_registration(monkeypatch, directory, project):
    database = directory / "mail.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.executescript("""
            CREATE TABLE projects (id INTEGER PRIMARY KEY, human_key TEXT);
            CREATE TABLE agents (id INTEGER PRIMARY KEY, project_id INTEGER, name TEXT,
                                 model TEXT, program TEXT, task_description TEXT,
                                 last_active_ts TEXT, retired_at TEXT);
            CREATE TABLE messages (id INTEGER PRIMARY KEY, sender_id INTEGER, subject TEXT,
                                   created_ts TEXT, importance TEXT);
            CREATE TABLE message_recipients (message_id INTEGER, agent_id INTEGER, kind TEXT);
        """)
        connection.execute("INSERT INTO projects VALUES (1, ?)", (project,))
        connection.execute("INSERT INTO agents VALUES (1, 1, 'StoppedShell', 'model', "
                           "'codex-cli', '', '2026-01-01T00:00:00', NULL)")
    monkeypatch.setattr(server, "DB_PATH", str(database))


def _assert_detached_close(http, herdr, directory, project):
    launch = server._launch_terminal_resume(
        str(directory), ["/bin/bash", "--noprofile", "--norc", "-i"],
        {"AGENTSTACK_PROJECT_KEY": project}, title="StoppedShell", open_terminal=False,
    )
    assert launch.get("ok"), launch
    target = server._terminal_target("StoppedShell", herdr)
    assert server.terminal_sessions()["StoppedShell"]["attached"] is False
    with subprocess.Popen(herdr.stream_argv(target, mode="control"), env=herdr.attach_env(),
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as controller:
        try:
            assert select.select([controller.stdout], [], [], 5)[0], "no frame from native Herdr controller"
            assert json.loads(controller.stdout.readline())["type"] == "terminal.frame"
            assert server.terminal_sessions()["StoppedShell"]["attached"] is True
            status, result = _request(http, "/api/kill", {"session": "StoppedShell", "mode": "terminal"})
            assert status == 400 and "attached terminal client" in result["error"]
        finally:
            controller.stdin.close()
            try:
                controller.wait(timeout=5)
            except subprocess.TimeoutExpired:
                controller.kill()
                raise
    status, result = _request(http, "/api/kill", {"session": "StoppedShell", "mode": "terminal"})
    assert status == 200 and result["actions"] == ["terminal-closed"]
    assert _request(http, "/api/term?session=StoppedShell")[0] == 400


def _assert_mismatched_jump_cannot_attach(monkeypatch):
    handed_off = []

    def open_window(argv, title):
        handed_off.append(argv)
        return {"ok": True, "adapter": "fixture"}

    monkeypatch.setattr(server, "_open_terminal", open_window)
    assert server._attach_terminal("TestTerminal", takeover=True)["ok"] is True
    argv, = handed_off
    # The terminal still exists. Deny takeover because its ORRERY binding
    # cannot authenticate the requesting project at the deferred entry point.
    argv[argv.index("--registered-project") + 1] = "/other/project"
    result = subprocess.run(argv, capture_output=True, text=True, timeout=8)
    assert result.returncode == 2
    assert result.stderr.strip() == "HERDR_REGISTRY_TARGET_CHANGED"


def test_api_reads_only_the_current_registered_herdr_terminal(monkeypatch):
    with tempfile.TemporaryDirectory(prefix="oh-", dir="/tmp") as temporary:
        directory = Path(temporary).resolve()
        runtime = directory / "rt"
        runtime.mkdir(mode=0o700)
        socket = directory / "h" / "api.sock"
        project = str(directory / "project")
        monkeypatch.setenv("AGENTSTACK_HERDR_SOCKET", str(socket))
        monkeypatch.setenv("AGENTSTACK_RUNTIME_DIR", str(runtime))
        monkeypatch.setattr(server, "RUNTIME_DIR", str(runtime))
        monkeypatch.setattr(server, "PROJECT_KEY", project)
        monkeypatch.setattr(server, "VAULT", "")
        _mail_registration(monkeypatch, directory, project)
        herdr = server.herdr_state.client()

        with dashboard_http_fixture(server) as http:
            worker = threading.Thread(target=http.serve_forever, daemon=True)
            worker.start()
            try:
                path = "/api/term?session=TestTerminal"
                version = _request(http, "/api/version")[1]
                assert version["api"] == 59
                assert version["terminal_backend"] == {
                    "name": "herdr", "available": False, "editor_input": False,
                    "detached_close": False,
                }

                herdr.ensure_server()
                extension = "terminal_attachments" in herdr.snapshot()
                assert _request(http, "/api/version")[1]["terminal_backend"] == {
                    "name": "herdr", "available": True, "editor_input": extension,
                    "detached_close": extension,
                }
                launch = server._launch_terminal_resume(
                    str(directory),
                    ["/bin/sh", "-c", "printf 'observable real Herdr terminal\\n'; exec sleep 120"],
                    {"AGENTSTACK_PROJECT_KEY": project, "PARENT_AGENT": "TestParent"},
                    title="TestTerminal", open_terminal=False, include_identity=True,
                )
                assert launch.get("ok"), launch
                sessions = server.terminal_sessions()
                assert list(sessions) == ["TestTerminal"]
                assert sessions["TestTerminal"]["parent_agent"] == "TestParent"
                assert sessions["TestTerminal"]["attached"] is (False if extension else None)

                target = server._terminal_target("TestTerminal", herdr)
                submission = server.herdr_state._import_runtime("pane_submission")
                errors = []
                editor = submission.HerdrEditor(herdr, target, admit=lambda: True)
                outcome = submission.submit_terminal(editor, lambda: True, "/exit", on_wait=errors.append)
                assert outcome == "refused"
                if not extension:
                    assert errors == ["herdr_editor_unavailable"]
                else:
                    # Native guarded input cannot submit to a plain shell.
                    assert errors and "herdr_editor_unavailable" not in errors

                deadline = time.monotonic() + 5
                while True:
                    status, capture = _request(http, path)
                    if status == 200 and "observable real Herdr terminal" in capture.get("content", ""):
                        break
                    assert time.monotonic() < deadline, (status, capture)
                    time.sleep(0.05)

                moved = herdr.call("pane.move", {
                    "pane_id": target.pane_id,
                    "destination": {"type": "new_workspace", "label": "Moved terminal"},
                })["move_result"]["pane"]
                assert moved["pane_id"] != target.pane_id
                assert moved["terminal_id"] == target.terminal_id
                status, moved_capture = _request(http, path)
                assert status == 200
                assert "observable real Herdr terminal" in moved_capture["content"]
                _assert_mismatched_jump_cannot_attach(monkeypatch)

                herdr.close(target)
                # Labels can be reused by humans. Only a new verified launch
                # could authorize a different terminal to answer this request.
                other = herdr.launch("TestTerminal", directory, ["/bin/sleep", "120"])
                assert other.terminal_id != sessions["TestTerminal"]["session_id"]
                status, broken = _request(http, path)
                assert status != 200 or broken.get("ok") is False
                if extension:
                    _assert_detached_close(http, herdr, directory, project)
            finally:
                if socket.exists():
                    herdr.stop_server()
                http.shutdown()
                worker.join(timeout=6)
