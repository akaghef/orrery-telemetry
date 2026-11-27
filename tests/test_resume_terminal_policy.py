"""Resume can create a detached Herdr terminal without an OS window (issue #138)."""
from __future__ import annotations

import json
from http.server import ThreadingHTTPServer
import threading
import urllib.error
import urllib.request

import pytest
from dashboard import server
from test_claude_resume_mail import resume, NAME
from test_codex_resume_flags import policy_env, _seed_child_identity, _invoke_resume_entry


def _capture_launches(monkeypatch):
    launches = []

    def launch(cwd, argv, env, **options):
        opens = server._resume_opens_terminal(options.get("open_terminal"))
        launches.append((cwd, argv, env, options, opens))
        return {"ok": True, "adapter": "fixture" if opens else "detached"}

    monkeypatch.setattr(server, "_launch_terminal_resume", launch)
    return launches


@pytest.mark.parametrize("setting,explicit,opens", [(None, None, True), ("1", None, True),
    ("0", None, False), ("0", True, True), ("1", False, False)])
def test_claude_resume_terminal_preference_preserves_mail_order(resume, monkeypatch, setting, explicit, opens):
    _, registration, _, calls = resume
    launches = _capture_launches(monkeypatch)
    monkeypatch.delenv("AGENTSTACK_AUTO_OPEN_CHILD", raising=False)
    if setting is not None:
        monkeypatch.setenv("AGENTSTACK_AUTO_OPEN_CHILD", setting)
    result = server.do_resume(NAME, open_terminal=explicit)
    assert result["ok"], result
    cwd, argv, env, options, observed = launches[0]
    assert cwd == registration["project_key"]
    assert "--resume" in argv[-1] and env["AGENT_NAME"] == NAME
    assert options["open_terminal"] is explicit and observed is opens
    assert [method for method, _ in calls] == ["register_agent", "unretire_agent"]
    assert result["terminal"] == ("fixture" if opens else "detached")


def test_detached_failure_cancels_child_resume_marker(resume, monkeypatch):
    from test_claude_resume_mail import child
    from hooks import child_resume
    runtime, registration, windows, _ = resume
    child(runtime, registration)
    monkeypatch.setenv("AGENTSTACK_AUTO_OPEN_CHILD", "0")
    monkeypatch.setattr(server, "_launch_terminal_resume", lambda *a, **k: {"ok": False, "error": "duplicate session"})
    result = server.do_resume(NAME)
    assert not result["ok"] and "duplicate session" in result["error"]
    assert not windows
    assert child_resume.inspect_retained(runtime, NAME, agent_id=73, project_key=registration["project_key"], program="claude-code")


@pytest.mark.parametrize("setting,explicit,opens", [("0", None, False), ("1", None, True), ("0", True, True), ("1", False, False)])
def test_codex_resume_uses_the_same_terminal_preference(policy_env, monkeypatch, setting, explicit, opens):
    tmp_path, project = policy_env
    runtime = tmp_path / "runtime"
    _seed_child_identity(runtime, project)
    _invoke_resume_entry(monkeypatch, tmp_path, project, runtime)
    launches = _capture_launches(monkeypatch)
    monkeypatch.setenv("AGENTSTACK_AUTO_OPEN_CHILD", setting)
    result = server._do_resume_codex("BoundCodex", open_terminal=explicit)
    assert result["ok"], result
    cwd, argv, _, options, observed = launches[0]
    assert cwd == str(project)
    assert options["open_terminal"] is explicit and observed is opens
    assert "source " in argv[-1] and "codex resume" in argv[-1]
    assert result["terminal"] == ("fixture" if opens else "detached")


@pytest.mark.parametrize("body,status,preference", [({"session": NAME}, 200, None),
    ({"session": NAME, "open": False}, 200, False), ({"session": NAME, "open": True}, 200, True),
    ({"session": NAME, "open": "false"}, 400, None), ({"session": NAME, "open": 0}, 400, None),
    ({"session": NAME, "open": None}, 400, None)])
def test_jump_http_open_is_strict_boolean(monkeypatch, body, status, preference):
    calls = []
    monkeypatch.setattr(server, "do_jump", lambda name, **kw: calls.append((name, kw)) or {"ok": True})
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        request = urllib.request.Request(f"http://127.0.0.1:{httpd.server_port}/api/jump",
            data=json.dumps(body).encode(), headers={"Content-Type": "application/json"}, method="POST")
        try:
            response = urllib.request.urlopen(request, timeout=5)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            assert response.status == status
        if status == 200:
            assert calls == [(NAME, {} if "open" not in body else {"open_terminal": preference})]
        else:
            assert not calls
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def test_explicit_detached_jump_bypasses_terminal_adapter_and_rechecks_material(resume, monkeypatch):
    _, _, _, calls = resume
    launches = _capture_launches(monkeypatch)
    monkeypatch.setattr(server, "_terminal_status", lambda name, **kwargs: "absent")
    monkeypatch.setenv("AGENTSTACK_AUTO_OPEN_CHILD", "1")
    monkeypatch.setattr(server, "_terminal_adapter", lambda: "none")
    result = server.do_jump(NAME, open_terminal=False)
    assert result["ok"], result
    assert len(launches) == 1 and launches[0][-1] is False
    assert [method for method, _ in calls] == ["register_agent", "unretire_agent"]
