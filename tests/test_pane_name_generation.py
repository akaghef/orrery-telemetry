"""Only a verified binding in the live Herdr generation corroborates identity."""
import json
import sys

import pytest

from test_unmanaged_session_policy import (
    BASE_ENV, REGISTRATION_GUARD, REPO_ROOT, RESERVATION_GUARD, UNREACHABLE,
    _edit_payload, _record_registration, _registration_payload, _run, _terminal,
)


def _current_terminal(run):
    result = run([sys.executable, str(REPO_ROOT / "bin/agentstack-herdr"), "current"], env=BASE_ENV)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


@pytest.mark.parametrize("legacy", [False, True], ids=["recorded-generation", "legacy-marker"])
def test_replaced_server_reuses_pane_placement_without_reusing_identity(tmp_path, legacy):
    runtime = tmp_path / "runtime"
    with _terminal(tmp_path, None if legacy else "PreviousAgent", label="PreviousAgent") as run:
        before = _current_terminal(run)
    if legacy:
        (runtime / "agent_name__0").write_text("PreviousAgent")
    else:
        assert list((runtime / "herdr-agent-bindings").glob("*.json"))

    with _terminal(tmp_path, None, label="CurrentAgent") as run:
        after = _current_terminal(run)
        assert after["pane_id"] == before["pane_id"]
        assert after["terminal_id"] != before["terminal_id"]
        assert (after["server_pid"], after["server_start"]) != (before["server_pid"], before["server_start"])

        target = tmp_path / "note.md"
        target.touch()
        for guard, payload in (
            (REGISTRATION_GUARD, _registration_payload("new-herdr-generation")),
            (RESERVATION_GUARD, _edit_payload("new-herdr-generation", target)),
        ):
            result = _run(guard, payload, tmp_path, terminal=run, AGENT_NAME="CurrentAgent",
                          AGENTSTACK_MCP_URL=UNREACHABLE, AGENTSTACK_PROTECTED_ROOTS=str(tmp_path))
            assert result.returncode == 0, result.stdout + result.stderr


def test_current_binding_still_counts_as_a_conflicting_claim(tmp_path):
    session = "live-herdr-generation"
    _record_registration(tmp_path, session, 41, "CurrentAgent", str(tmp_path))
    target = tmp_path / "note.md"
    target.touch()
    with _terminal(tmp_path, "OtherAgent", label="CurrentAgent") as run:
        for guard, payload in (
            (REGISTRATION_GUARD, _registration_payload(session)),
            (RESERVATION_GUARD, _edit_payload(session, target)),
        ):
            result = _run(guard, payload, tmp_path, terminal=run, AGENT_NAME="CurrentAgent",
                          AGENTSTACK_PROJECT_KEY=str(tmp_path), AGENTSTACK_MCP_URL=UNREACHABLE)
            assert result.returncode == 2 and "AGENT IDENTITY CONFLICT" in result.stderr
        assert list((tmp_path / "runtime" / "herdr-agent-bindings").glob("*.json"))
