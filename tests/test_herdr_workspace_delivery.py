"""Check the request made at the Herdr socket boundary for a resolved child."""
import runpy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from _herdr_fixture import ROOT, HerdrClient, HerdrError
from herdr_agent_bindings import AgentBindings
from herdr_runtime import Target
from legacy_herdr_targets import LegacyTarget


deliver = runpy.run_path(str(ROOT / "bin/agentstack-herdr-notify"))["deliver"]


@pytest.fixture
def route():
    client = HerdrClient(Path("/tmp/orrery-unit/herdr.sock").resolve())
    client.call = Mock(return_value={"type": "agent_prompted", "agent": {"terminal_id": "child"}})
    target = Target("child", "w3:p2", "w3", "w3:t1", 1, "a", 1, "a", 2, "b", (1, 2, 3, 4))
    binding = dict(name="Child", project_key="project", owner_pid=1, owner_process_start="a",
                   created_at=1, target=target.as_dict(), pane_hint=target.pane_id,
                   launch_env={"AGENTSTACK_RESERVED_IDENTITY": "1", "AGENTSTACK_HERDR_WORKSPACE_ID": "w3"})
    pinned = LegacyTarget(target, binding)
    return SimpleNamespace(client=client, lookup=lambda name, notice: pinned), binding, Mock()


def test_single_native_operation_for_mail_and_task(route, tmp_path):
    targets, binding, notice = route
    assert deliver(targets, "Child", "通知", notice) == 0
    targets.client.call.assert_called_once_with("agent.prompt", {"target": "w3:p2", "text": "通知"})
    targets.client.call.reset_mock()
    bindings = AgentBindings(tmp_path, targets.client)
    bindings.resolve = lambda name: binding
    assert bindings.submit_prompt("Child", "依頼") == "accepted"
    targets.client.call.assert_called_once_with("agent.prompt", {"target": "w3:p2", "text": "依頼"})


@pytest.mark.parametrize("env", [
    {},
    {"AGENTSTACK_HERDR_WORKSPACE_ID": "w3", "AGENTSTACK_HERDR_RETAIN_TERMINAL": "1"},
    {"AGENTSTACK_HERDR_WORKSPACE_ID": "w1", "AGENTSTACK_RESERVED_IDENTITY": "1"},
])
def test_human_and_moved_terminals_receive_no_input(route, env):
    targets, binding, notice = route
    binding["launch_env"] = env
    assert deliver(targets, "Child", "通知", notice) == 3
    notice.claim.assert_not_called()
    targets.client.call.assert_not_called()


@pytest.mark.parametrize("error, code", [("agent_blocked", 3), ("agent_prompt_failed", 4)])
def test_no_terminal_fallback_after_native_error(route, error, code):
    targets, binding, notice = route
    del binding["launch_env"]["AGENTSTACK_HERDR_WORKSPACE_ID"]
    targets.client.call.side_effect = HerdrError("HERDR_API_REFUSED", remote_code=error)
    assert deliver(targets, "Child", "通知", notice) == code
    targets.client.call.assert_called_once_with("agent.prompt", {"target": "w3:p2", "text": "通知"})


def test_notice_uses_one_live_pane_and_bound_processes(route, tmp_path, monkeypatch):
    import os
    targets, row, _ = route
    bindings = AgentBindings(tmp_path, targets.client)
    bindings._get = lambda name: row
    targets.client._epoch = ((1, 2, 3, 4), 2, "b")
    row["target"]["socket_identity"] = [1, 2, 3, 4]
    targets.client.resolve = Mock(return_value=dict(terminal_id="child", pane_id="w3:p2",
                                                     workspace_id="w3", tab_id="w3:t1"))
    monkeypatch.setattr("herdr_agent_bindings._ancestry_processes",
                        lambda *args: {1: (0, os.getuid(), "a")})
    assert bindings.resolve_notice("Child")["target"]["pane_id"] == "w3:p2"
    targets.client.resolve.assert_called_once_with("child", pane_hint="w3:p2")
    targets.client.call.assert_not_called()
    row["owner_process_start"] = "replaced"
    assert bindings.resolve_notice("Child") is None
