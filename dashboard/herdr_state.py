"""Observe the Herdr terminals registered by the ORRERY launchers."""
from __future__ import annotations

import importlib
import os
from pathlib import Path
import sys

_LIB = Path(__file__).resolve().parents[1] / "bin" / "lib"


def _import_runtime(name):
    if str(_LIB) not in sys.path:
        sys.path.insert(0, str(_LIB))
    return importlib.import_module(name)


def client(**options):
    if os.name != "posix":
        raise OSError("Herdr control is available on macOS and Linux, including WSL")
    return _import_runtime("herdr_runtime").HerdrClient.from_env(**options)


def bindings(runtime_dir, herdr=None):
    herdr = client() if herdr is None else herdr
    return _import_runtime("herdr_agent_bindings").AgentBindings(Path(runtime_dir), herdr)


def configured_bindings(herdr=None):
    herdr = client() if herdr is None else herdr
    module = _import_runtime("herdr_agent_bindings")
    return bindings(module.configured_runtime_dir(), herdr)


def terminal_capabilities(herdr):
    capabilities = getattr(herdr, "terminal_capabilities", None)
    try:
        return capabilities() if callable(capabilities) else {}
    except (OSError, RuntimeError, ValueError):
        return {}


def bound_target(record):
    return _import_runtime("herdr_runtime").Target(**record["target"])


def observe(runtime_dir, project, herdr=None):
    """Return rows only for validated ORRERY launches, plus their live pane data."""
    herdr = client() if herdr is None else herdr
    inventory = herdr.snapshot()
    attachments = inventory.get("terminal_attachments") or {}
    panes = {pane["terminal_id"]: pane for pane in inventory["panes"]}
    sessions = {}
    records = bindings(runtime_dir, herdr).list(include_finished=True, project_key=project,
        exclude_prefix="pending-orrery-resume-", snapshot=inventory)
    for record in records:
        target = record["target"]
        name, terminal_id = record["name"], target["terminal_id"]
        pane = panes[terminal_id]
        environment = record["launch_env"]
        cwd = pane.get("foreground_cwd") or pane.get("cwd")
        attached = attachments.get(terminal_id)
        sessions[name] = {
            "name": name, "session_id": terminal_id, "pane_id": pane["pane_id"],
            "created": int(record["created_at"]), "activity": int(record["created_at"]),
            "server_pid": target["server_pid"], "process_start": target["process_start"],
            "pane_pid": target["shell_pid"], "identity_pid": target["pid"],
            "owner_pid": record["owner_pid"],
            "owner_process_start": record["owner_process_start"],
            "mail_disabled": environment.get("AGENTSTACK_MAIL_DISABLED", ""),
            "mail_disabled_reason": environment.get("AGENTSTACK_MAIL_DISABLED_REASON", ""),
            "parent_agent": environment.get("PARENT_AGENT", ""),
            "codex_launch_id": environment.get("AGENTSTACK_CODEX_LAUNCH_ID", ""),
            "claude_conversation_receipt": environment.get("AGENTSTACK_CLAUDE_CONVERSATION_RECEIPT", ""),
            "claude_conversation_tools": environment.get("AGENTSTACK_CLAUDE_CONVERSATION_TOOLS", ""),
            "cwd": cwd if cwd and os.path.isabs(cwd) else None,
            "cmd": pane.get("agent") or "", "title": pane.get("terminal_title") or "",
            "attached": attached if type(attached) is bool else None,
            "client_tty": None, "environment": environment,
            "finished": record.get("finished") is True,
        }
    return sessions


def read_observed(herdr, row, *, source, lines, ansi, deadline=None):
    """Read only a terminal observed in this request's pinned server snapshot."""
    pane_id = row["pane_id"]
    options = {} if deadline is None else {"deadline": deadline}
    if herdr.pane(pane_id, **options)["terminal_id"] != row["session_id"]:
        raise RuntimeError("Herdr terminal changed during observation")
    params = {"pane_id": pane_id, "source": source.replace("-", "_"),
              "format": "ansi" if ansi else "text", "strip_ansi": not ansi}
    if lines is not None:
        params["lines"] = lines
    reply = herdr.call("pane.read", params, **options).get("read")
    if (not isinstance(reply, dict) or reply.get("pane_id") != pane_id
            or not isinstance(reply.get("text"), str)):
        raise RuntimeError("Herdr terminal changed during observation")
    return reply["text"]


def target_for(name, runtime_dir, project, *, herdr=None, terminal_id=None, allow_finished=False):
    """Resolve an exact launch; a changed or unproved name is an error."""
    herdr = client() if herdr is None else herdr
    registry = bindings(runtime_dir, herdr)
    record = registry.resolve(name)
    if record is None and allow_finished:
        record = registry.retained_terminal(name)
    if not record or record["project_key"] != project:
        raise RuntimeError("ORRERY terminal is unavailable or its launch has changed")
    saved = record["target"]
    if terminal_id is not None and saved["terminal_id"] != terminal_id:
        raise RuntimeError("ORRERY terminal launch has changed")
    return herdr.target(saved["terminal_id"], pane_hint=saved["pane_id"], expected_pid=saved["pid"],
                        expected_start=saved["process_start"])
