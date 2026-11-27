"""Reuse of verified terminal lineage and graph observations."""
from __future__ import annotations

import json
import threading
import urllib.request
from http.server import ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from dashboard import graph_data, server


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.setattr(server, "_parent_env_memo", {})
    monkeypatch.setattr(graph_data, "_LIVE_PARENT_CACHE", {"ts": 0.0, "value": None})


def test_stall_sampler_reads_a_sessions_parent_once_per_generation(monkeypatch):
    asked = []
    monkeypatch.setattr(server, "_terminal_session_env", lambda *args: asked.append(args) or "Boss")
    assert server._stall_parent("Kid", "g1") == "Boss"
    assert server._stall_parent("Kid", "g1") == "Boss"
    assert len(asked) == 1 and asked[0][-1] == "PARENT_AGENT"
    assert server._stall_parent("Kid", "g2") == "Boss"  # a new generation is a new session
    assert len(asked) == 2


def test_stall_sampler_never_keeps_an_empty_or_failed_answer(monkeypatch):
    """The monitor settles "no parent" on its second capture and never retries,
    so a parent that shows up late must be seen on the very next sample."""
    answers = iter(["", "", "Boss", "Boss"])
    asked = []
    monkeypatch.setattr(server, "_terminal_session_env", lambda *args: asked.append(args) or next(answers))
    assert [server._stall_parent("Kid", "g1") for _ in range(4)] == ["", "", "Boss", "Boss"]
    assert len(asked) == 3  # the parent, once found, is kept


def test_a_post_drops_the_remembered_parents(monkeypatch):
    monkeypatch.setattr(server, "_terminal_session_env", lambda *args: "Boss")
    server._stall_parent("Kid", "g1")
    graph_data._LIVE_PARENT_CACHE.update(ts=100, value={"Kid": "Boss"})
    server.invalidate_display_reuse()
    assert server._parent_env_memo == {}
    assert graph_data._LIVE_PARENT_CACHE["value"] is None


def _install_observer(monkeypatch, rows):
    calls = []
    monkeypatch.setattr(graph_data, "PROJECT_HUMAN_KEY", "/fixtures")

    inventory = {"panes": []}

    def snapshot():
        calls.append(True)
        return inventory

    def bindings(*, project_key, exclude_prefix, snapshot):
        assert project_key == "/fixtures"
        assert exclude_prefix == "pending-orrery-resume-"
        assert snapshot is inventory
        return [
            {"name": name, "project_key": "/fixtures", "target": target,
             "launch_env": {"PARENT_AGENT": parent} if parent else {}}
            for name, target, parent in rows
        ]

    monkeypatch.setattr(graph_data.herdr_state, "client", lambda: SimpleNamespace(snapshot=snapshot))
    monkeypatch.setattr(graph_data.herdr_state, "configured_bindings",
                        lambda client: SimpleNamespace(list=bindings))
    return calls


def test_lineage_reads_one_binding_inventory_per_refresh(monkeypatch):
    calls = _install_observer(monkeypatch, [
        ("Kid", {"terminal_id": "term_kid"}, "Boss"),
        ("Loner", {"terminal_id": "term_loner"}, None),
    ])
    now = [100.0]
    monkeypatch.setattr(graph_data.time, "monotonic", lambda: now[0])
    assert graph_data._live_parents() == {"Kid": "Boss"}
    now[0] += 9.0
    assert graph_data._live_parents() == {"Kid": "Boss"}
    assert len(calls) == 1
    now[0] += 2.0
    assert graph_data._live_parents() == {"Kid": "Boss"}
    assert len(calls) == 2


@pytest.mark.parametrize("terminal_id, server_pid", [("term_replacement", 100), ("term_first", 200)])
def test_lineage_reads_changed_parent_after_terminal_replacement(monkeypatch, terminal_id, server_pid):
    rows = [("Kid", {"terminal_id": "term_first", "server_pid": 100}, "Boss")]
    calls = _install_observer(monkeypatch, rows)
    assert graph_data._live_parents() == {"Kid": "Boss"}
    rows[:] = [("Kid", {"terminal_id": terminal_id, "server_pid": server_pid}, "Other")]
    graph_data._LIVE_PARENT_CACHE.update(ts=0.0)
    assert graph_data._live_parents() == {"Kid": "Other"}
    assert len(calls) == 2


def test_lineage_notices_a_parent_set_again_after_refresh(monkeypatch):
    rows = [("Kid", {"terminal_id": "term_kid"}, "Boss")]
    calls = _install_observer(monkeypatch, rows)
    assert graph_data._live_parents() == {"Kid": "Boss"}
    rows[:] = [("Kid", {"terminal_id": "term_kid"}, "Other")]
    assert graph_data._live_parents() == {"Kid": "Boss"}
    graph_data._LIVE_PARENT_CACHE.update(ts=0.0)
    assert graph_data._live_parents() == {"Kid": "Other"}
    assert len(calls) == 2


def test_lineage_forgets_a_session_that_is_gone(monkeypatch):
    rows = [("Kid", {"terminal_id": "term_kid"}, "Boss")]
    _install_observer(monkeypatch, rows)
    assert graph_data._live_parents() == {"Kid": "Boss"}
    rows[:] = [("Other", {"terminal_id": "term_other"}, "Boss")]
    graph_data._LIVE_PARENT_CACHE.update(ts=0.0)
    assert graph_data._live_parents() == {"Other": "Boss"}


@pytest.fixture
def graph_http(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(server, "_GRAPH_REUSE", server._TimedReuse(4.0, lambda: now[0]))
    calls = []
    monkeypatch.setattr(server, "_graph_response",
                        lambda days, show_all, spawn_only: calls.append((days, show_all, spawn_only)) or {"n": len(calls)})
    server._HTTP_SINGLE_FLIGHT.clear()
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_port}"

    def get(path):
        return json.loads(urllib.request.urlopen(base + path, timeout=30).read())

    def post(path):
        request = urllib.request.Request(base + path, data=b"{}", method="POST",
                                         headers={"Content-Type": "application/json"})
        try:
            urllib.request.urlopen(request, timeout=30)
        except Exception:
            pass

    try:
        yield get, post, calls, now
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_graph_is_reused_within_the_window_and_per_query(graph_http):
    get, _, calls, now = graph_http
    get("/api/graph?all=1")
    now[0] += 3.9
    assert get("/api/graph?all=1") == {"n": 1}
    get("/api/graph?all=1&spawn_only=1")
    assert len(calls) == 2  # a different query is its own answer
    now[0] += 0.2
    assert get("/api/graph?all=1") == {"n": 3}


def test_a_post_drops_the_graph_answer(graph_http):
    get, post, calls, _ = graph_http
    get("/api/graph")
    post("/api/kill")
    get("/api/graph")
    assert len(calls) == 2


def test_the_stall_monitor_samples_every_ten_seconds_by_default():
    import inspect

    from dashboard import provider_stalls

    assert inspect.signature(provider_stalls.Monitor.run).parameters["interval"].default == 10


def test_a_clear_during_snapshot_refresh_does_not_break_lineage(monkeypatch):
    monkeypatch.setattr(graph_data, "PROJECT_HUMAN_KEY", "/fixtures")

    def bindings(**_):
        graph_data.forget_parents()  # A mutation invalidates the UI cache during observation.
        return [{"name": "Keep", "project_key": "/fixtures", "launch_env": {"PARENT_AGENT": "Boss"}}]

    monkeypatch.setattr(graph_data.herdr_state, "client", lambda: SimpleNamespace(snapshot=lambda: {"panes": []}))
    monkeypatch.setattr(graph_data.herdr_state, "configured_bindings",
                        lambda client: SimpleNamespace(list=bindings))
    assert graph_data._live_parents() == {"Keep": "Boss"}
