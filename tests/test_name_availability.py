#!/usr/bin/env python3
"""Regression tests for fail-closed name availability and Herdr terminal identity collisions.

Covers the 2026-07-24 tester report:
  - defect A, section 4.4: whois errors were read as "name is free"
  - defect B, section 5.4: a name collision displaced an existing terminal owner

Requires a local Herdr executable. Run either way:
    python3 tests/test_name_availability.py
    pytest tests/test_name_availability.py
"""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile

_ROOT = pathlib.Path(__file__).resolve().parent.parent
_LIB = _ROOT / "bin" / "lib" / "agentstack-register.sh"

# Real responses measured against mcp-agent-mail (stock whois reports a missing
# agent through the error channel, so the error text is what disambiguates).
_FOUND = (
    '{"jsonrpc":"2.0","id":"1","result":{"content":[{"type":"text",'
    '"text":"{\\"id\\":323,\\"name\\":\\"Live-Bohr\\",\\"program\\":\\"claude-code\\"}"}]}}'
)
_NOT_FOUND = (
    '{"jsonrpc":"2.0","id":"1","result":{"content":[{"type":"text",'
    "\"text\":\"Error calling tool 'whois': Agent 'Free-Bohr' not found in project '/p'.\"}],"
    '"isError":true}}'
)
_AUTH_WALL = (
    '{"jsonrpc":"2.0","id":"1","result":{"content":[{"type":"text",'
    "\"text\":\"Error calling tool 'whois': whois requires registration_token for agent "
    "'Live-Bohr', unless this MCP session has already authenticated as that agent.\"}],"
    '"isError":true}}'
)
_SERVER_ERROR = (
    '{"jsonrpc":"2.0","id":"1","result":{"content":[{"type":"text",'
    "\"text\":\"Error calling tool 'whois': internal server error\"}],\"isError\":true}}"
)


def _run_bash(script: str, env: dict[str, str] | None = None,
              check: bool = True) -> subprocess.CompletedProcess[str]:
    run_env = os.environ.copy()
    if env:
        run_env.update(env)
    return subprocess.run(
        ["bash", "-c", script],
        cwd=_ROOT,
        env=run_env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=check,
    )


# The stubbed response travels through the environment: embedding a JSON blob
# containing single quotes into a bash -c string is a quoting minefield.
_STUB = 'ags_mcp_call() { printf \'%s\' "$STUB_RESPONSE"; }; '


def _status(response: str) -> str:
    """Classify one stubbed whois response via the shipped helper."""
    script = (
        f'source "{_LIB}" >/dev/null 2>&1; '
        + _STUB +
        'ags_agent_name_status "/p" "Some-Bohr"'
    )
    return _run_bash(script, {"STUB_RESPONSE": response}).stdout.strip()


def test_status_classifies_every_whois_outcome():
    assert _status(_FOUND) == "occupied"
    assert _status(_NOT_FOUND) == "available"
    # The token-strict server refusing an unauthenticated read PROVES the agent
    # exists. This is the case that used to read as "free".
    assert _status(_AUTH_WALL) == "occupied"
    # Anything we cannot classify is unknown, never available.
    assert _status(_SERVER_ERROR) == "unknown"
    assert _status("") == "unknown"


def test_status_normalizes_name_before_whois_for_older_mail():
    with tempfile.TemporaryDirectory() as tmp:
        call_log = pathlib.Path(tmp) / "call.log"
        script = (
            f'source "{_LIB}" >/dev/null 2>&1; '
            'ags_mcp_call() { printf \'%s\\n\' "$*" >> "$CALL_LOG"; '
            'case "$*" in *agent_name=Brave-Hubble*) '
            'printf \'%s\' "$NOT_FOUND_RESPONSE" ;; *) '
            'printf \'%s\' "$FOUND_RESPONSE" ;; esac; }; '
            'ags_agent_name_status "/p" "Brave-Hubble"'
        )
        result = _run_bash(
            script,
            {
                "CALL_LOG": str(call_log),
                "NOT_FOUND_RESPONSE": _NOT_FOUND,
                "FOUND_RESPONSE": _FOUND,
            },
        )

        assert result.stdout.strip() == "occupied"
        assert call_log.read_text(encoding="utf-8").splitlines() == [
            "whois project_key=/p agent_name=Brave-Hubble",
            "whois project_key=/p agent_name=BraveHubble",
        ]


def test_status_prefers_exact_legacy_name_before_normalized_fallback():
    with tempfile.TemporaryDirectory() as tmp:
        call_log = pathlib.Path(tmp) / "call.log"
        script = (
            f'source "{_LIB}" >/dev/null 2>&1; '
            'ags_mcp_call() { printf \'%s\\n\' "$*" >> "$CALL_LOG"; '
            'printf \'%s\' "$STUB_RESPONSE"; }; '
            'ags_agent_name_status "/p" "Zesty-Einstein"'
        )
        result = _run_bash(
            script,
            {"CALL_LOG": str(call_log), "STUB_RESPONSE": _FOUND},
        )

        assert result.stdout.strip() == "occupied"
        assert call_log.read_text(encoding="utf-8").strip() == (
            "whois project_key=/p agent_name=Zesty-Einstein"
        )


def test_picker_refuses_to_hand_out_an_unverifiable_name():
    """Repeated 'unknown' must abort instead of claiming a possibly-live name."""
    script = (
        f'source "{_LIB}" >/dev/null 2>&1; '
        + _STUB +
        'ags_pick_available_agent_name "/p" "" && echo UNEXPECTED_SUCCESS'
    )
    result = _run_bash(
        script,
        {"STUB_RESPONSE": _SERVER_ERROR, "AGENTSTACK_NAME_UNKNOWN_LIMIT": "3"},
        check=False,
    )
    assert result.returncode != 0, result.stdout
    assert "UNEXPECTED_SUCCESS" not in result.stdout
    assert "refusing to pick a name" in result.stderr

    # A preferred name that cannot be verified is likewise not claimed.
    preferred = (
        f'source "{_LIB}" >/dev/null 2>&1; '
        + _STUB +
        'ags_pick_available_agent_name "/p" "" "Live-Bohr" && echo UNEXPECTED_SUCCESS'
    )
    result = _run_bash(preferred, {"STUB_RESPONSE": _SERVER_ERROR}, check=False)
    assert result.returncode != 0
    assert "Live-Bohr" not in result.stdout
    assert "refusing to claim it" in result.stderr


def test_picker_still_returns_a_name_when_the_server_answers():
    """Fail-closed must not brick the normal path: 'not found' means free."""
    script = (
        f'source "{_LIB}" >/dev/null 2>&1; '
        + _STUB +
        'ags_pick_available_agent_name "/p" ""'
    )
    name = _run_bash(script, {"STUB_RESPONSE": _NOT_FOUND}).stdout.strip()
    adjective, separator, scientist = name.partition("-")
    assert separator == "-" and adjective.isalpha() and scientist.isalpha(), name


_TITLE_CALLER = """
import json
from pathlib import Path
import subprocess
import sys
import time

hook, name, reply = sys.argv[1:]
result = subprocess.run([hook, name, '--registered'], capture_output=True, text=True, timeout=10)
pending = Path(reply + '.tmp')
pending.write_text(json.dumps([result.returncode, result.stdout, result.stderr]))
pending.replace(reply)
time.sleep(120)
"""


def _run_title_hook(client, root, *, label, name, reply_name):
    from _herdr_fixture import wait_until

    # The provider remains the child of the pane's shell after the hook ends,
    # as in a live SessionStart. Neither the hook's title nor PID is the owner.
    hold = root / reply_name
    hook = _ROOT / "hooks" / "set-ghostty-title.sh"
    target = client.launch(label, root, ["/bin/bash", "-c", '"$@" & wait', "fixture",
        sys.executable, "-c", _TITLE_CALLER, str(hook), name, str(hold)], {
        "AGENTSTACK_HERDR_SOCKET": str(client.path),
        "AGENTSTACK_RUNTIME_DIR": str(root / "runtime"),
        "AGENTSTACK_MANAGED_AGENTS_FILE": str(root / "managed.txt"),
        "AGENTSTACK_PROJECT_KEY": "/fixture/name-availability",
        "AGENTSTACK_PYTHON": sys.executable,
    })
    wait_until(hold.is_file, timeout=12)
    return target, json.loads(hold.read_text())


def test_herdr_name_collision_never_displaces_the_existing_owner():
    from _herdr_fixture import running_herdr
    from herdr_agent_bindings import AgentBindings

    with running_herdr() as (root, client):
        existing, accepted = _run_title_hook(client, root, label="Original", name="Live-Bohr", reply_name="first")
        assert accepted[0] == 0, accepted
        registry = AgentBindings(root / "runtime", client)
        original = registry.resolve("Live-Bohr")
        assert original["target"]["terminal_id"] == existing.terminal_id
        candidate, refused = _run_title_hook(client, root, label="Candidate", name="Live-Bohr", reply_name="second")
        assert refused[0] != 0 and "already owns this name" in refused[2], refused
        assert registry.resolve("Live-Bohr") == original
        assert client.resolve(existing.terminal_id)["label"] == "Live-Bohr"
        assert client.resolve(candidate.terminal_id)["label"] == "Candidate"
        assert (root / "managed.txt").read_text().splitlines() == ["Live-Bohr"]


def test_successful_herdr_title_hook_binds_its_stable_terminal():
    from _herdr_fixture import running_herdr
    from herdr_agent_bindings import AgentBindings

    with running_herdr() as (root, client):
        target, result = _run_title_hook(client, root, label="Unbound", name="Fresh-Bohr", reply_name="reply")
        assert result[0] == 0, result
        bound = AgentBindings(root / "runtime", client).resolve("Fresh-Bohr")
        assert bound["target"]["terminal_id"] == target.terminal_id
        assert bound["project_key"] == "/fixture/name-availability"
        assert client.resolve(target.terminal_id)["label"] == "Fresh-Bohr"
        assert (root / "managed.txt").read_text().splitlines() == ["Fresh-Bohr"]


def _main() -> int:
    failures = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"PASS {name}")
            except AssertionError as exc:
                failures += 1
                print(f"FAIL {name}: {exc}")
    print("\n" + ("ALL PASSED" if not failures else f"{failures} FAILED"))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(_main())
