"""ORRERY agent names bound to exact Herdr terminals and local process owners."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from dataclasses import asdict, is_dataclass
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import stat
import sys
import tempfile
import time

from herdr_runtime import HerdrClient, HerdrError, Target
from process_observation import process_snapshot, snapshot_belongs_to


ADDRESS_FIELDS = ("terminal_id", "pid", "process_start", "socket_identity", "server_pid", "server_start")
VISIBLE_ENV = (
    "PARENT_AGENT",
    "AGENTSTACK_MAIL_DISABLED",
    "AGENTSTACK_MAIL_DISABLED_REASON",
    "AGENTSTACK_GEMINI_INTERACTIVE",
    "AGENTSTACK_CLAUDE_CONVERSATION_TOOLS",
    "AGENTSTACK_CODEX_LAUNCH_ID",
    "AGENTSTACK_CLAUDE_LAUNCH_ID",
    "AGENTSTACK_CLAUDE_CONVERSATION_RECEIPT",
    "AGENTSTACK_RESERVED_IDENTITY",
    "AGENTSTACK_HERDR_WORKSPACE_ID",
    "AGENTSTACK_HERDR_RETAIN_TERMINAL",
)


class BindingError(RuntimeError):
    pass


def automatic_input_route(binding):
    """Only ORRERY-created workspaces receive input. Interactive launchers retain the terminal."""
    env = binding["launch_env"]
    if env.get("AGENTSTACK_HERDR_RETAIN_TERMINAL") == "1":
        return None
    workspace = env.get("AGENTSTACK_HERDR_WORKSPACE_ID")
    child = env.get("AGENTSTACK_RESERVED_IDENTITY") == "1"
    if child and not workspace:
        # Children launched before workspace IDs were recorded have a workspace-qualified pane.
        workspace = binding.get("pane_hint", "").partition(":")[0]
    if not workspace or workspace != binding["target"]["workspace_id"]:
        return None
    return "agent" if child else "terminal"


def _target(result):
    if result is None:
        return None
    return asdict(result) if is_dataclass(result) else result


def _address(target):
    address = {key: target[key] for key in ADDRESS_FIELDS}
    address["pid"] = target.get("shell_pid", address["pid"])
    address["process_start"] = target.get("shell_start", address["process_start"])
    address["socket_identity"] = list(address["socket_identity"])
    return address


def _retained_names(records, processes):
    """Select at most one ended receipt for each retained terminal address."""
    groups = {}
    for row in records:
        address = row["target"]
        key = (address["terminal_id"], address["pid"], address["process_start"],
               tuple(address["socket_identity"]), address["server_pid"], address["server_start"])
        groups.setdefault(key, []).append(row)

    uid = os.getuid()
    selected = set()
    for rows in groups.values():
        if any(processes.get(row["owner_pid"], ())[1:3] == (uid, row["owner_process_start"]) for row in rows):
            continue
        newest = max(row["created_at"] for row in rows)
        current = [row for row in rows if row["created_at"] == newest]
        if len(current) == 1 and current[0]["launch_env"].get("AGENTSTACK_HERDR_RETAIN_TERMINAL") == "1":
            selected.add(current[0]["name"])
    return selected


def _validate_name(name):
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", name) or name in {".", ".."}:
        raise BindingError("invalid ORRERY agent name")


def _read(path: Path):
    try:
        with open(path, "r", encoding="utf-8", opener=lambda p, flags: os.open(
            p, flags | os.O_NOFOLLOW | os.O_NONBLOCK
        )) as stream:
            mode = os.fstat(stream.fileno())
            if (not stat.S_ISREG(mode.st_mode) or mode.st_uid != os.getuid()
                    or mode.st_mode & 0o077 or mode.st_size > 64 * 1024):
                raise BindingError("unsafe Herdr binding file")
            row = json.loads(stream.read())
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as error:
        raise BindingError("cannot read Herdr binding") from error
    if (not isinstance(row, dict) or row.get("version") != 1 or not isinstance(row.get("name"), str)
            or not isinstance(row.get("target"), dict) or not all(k in row["target"] for k in ADDRESS_FIELDS)
            or type(row.get("owner_pid")) is not int or not isinstance(row.get("owner_process_start"), str)
            or not isinstance(row.get("launch_env"), dict) or not isinstance(row.get("project_key"), str)
            or not isinstance(row.get("created_at"), (int, float))):
        raise BindingError("invalid Herdr binding file")
    return row


def _ancestry_processes(*chain):
    """Observe direct parents cheaply, with full ancestry for nested runners."""
    processes = process_snapshot(pids=chain)
    if processes is None or any(pid not in processes for pid in chain):
        return processes
    if any(child != parent and processes[child][0] != parent
           for child, parent in zip(chain, chain[1:])):
        return process_snapshot()
    return processes


def configured_runtime_dir() -> Path:
    home = Path(os.environ.get("AGENTSTACK_HOME") or Path.home() / ".agentstack")
    return Path(os.environ.get("AGENTSTACK_RUNTIME_DIR") or home / "runtime")


class AgentBindings:
    """Keep terminal names separate from mutable UI labels and pane identifiers."""

    def __init__(self, runtime_dir: Path, client: HerdrClient):
        self.directory = Path(runtime_dir) / "herdr-agent-bindings"
        self.client = client

    def _check_directory(self):
        info = self.directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise BindingError("unsafe Herdr binding directory")

    def _path(self, name):
        _validate_name(name)
        return self.directory / (hashlib.sha256(name.encode()).hexdigest() + ".json")

    def _get(self, name):
        path = self._path(name)
        try:
            self._check_directory()
        except FileNotFoundError:
            return None
        row = _read(path)
        if row and row["name"] != name:
            raise BindingError("Herdr binding name differs from the requested name")
        return row

    def _records(self):
        try:
            self._check_directory()
        except FileNotFoundError:
            return []
        records = []
        for path in self.directory.glob("*.json"):
            row = _read(path)
            if row is None:  # renamed/removed concurrently
                continue
            if path != self._path(row["name"]):
                raise BindingError("Herdr binding name differs from its filename")
            records.append(row)
        return records

    @contextmanager
    def _write_lock(self):
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._check_directory()
        flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(self.directory / ".lock", flags, 0o600), "r+") as lock:
            info = os.fstat(lock.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise BindingError("unsafe Herdr binding lock")
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            yield

    def _store(self, row):
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=self.directory, delete=False) as stream:
            tmp = Path(stream.name)
            try:
                json.dump(row, stream, ensure_ascii=False)
                stream.close()
                os.replace(tmp, self._path(row["name"]))
            finally:
                tmp.unlink(missing_ok=True)

    def _verify(self, row, processes=None, current_target=None):
        owner_pid = row["owner_pid"]
        if processes is None:
            processes = (_ancestry_processes(owner_pid, current_target["shell_pid"])
                         if current_target else process_snapshot(pids=(owner_pid,)))
        if processes is None:
            return "unavailable", None
        owner = processes.get(owner_pid)
        if not owner or owner[1:3] != (os.getuid(), row["owner_process_start"]):
            return "replaced", None
        try:
            current = current_target or _target(self.client.target(
                row["target"]["terminal_id"], pane_hint=row.get("pane_hint"), expected_pid=owner_pid,
                expected_start=row["owner_process_start"],
            ))
        except HerdrError as error:
            if error.code in {"HERDR_TARGET_UNAVAILABLE", "HERDR_TARGET_CHANGED", "HERDR_SERVER_CHANGED"}:
                return "replaced", None
            return "unavailable", None
        if current is None:
            return "replaced", None
        if _address(current) != row["target"]:
            return "replaced", None
        # client.target checks ancestry itself. Callers supplying a current
        # shell already observed the terminal, so check their process chain.
        if current_target and not snapshot_belongs_to(processes, owner_pid, current["shell_pid"], os.getuid()):
            return "replaced", None
        current = {**current, "pid": owner_pid, "process_start": row["owner_process_start"]}
        return "live", {**row, "target": current}

    def status(self, name):
        """Return one of live, absent, replaced or unavailable."""
        row = self._get(name)
        return self._verify(row)[0] if row else "absent"

    def resolve_notice(self, name):
        """Join the live pane to the registered shell and its child once per notice."""
        row = self._get(name)
        if not row:
            return None
        if row["launch_env"].get("AGENTSTACK_RESERVED_IDENTITY") != "1":
            return self.resolve(name)
        address = row["target"]
        processes = _ancestry_processes(row["owner_pid"], address["pid"])
        if processes is None:
            raise BindingError("cannot verify the ORRERY agent processes")
        pane = self.client.resolve(address["terminal_id"], pane_hint=row.get("pane_hint"))
        matches = self._observed_bindings([row], processes, {"panes": [pane]}, set())
        return matches[0] if matches else None

    def resolve(self, name):
        """Return the exact current binding or None for a proven absence."""
        row = self._get(name)
        if not row:
            return None
        status, binding = self._verify(row)
        if status == "unavailable":
            raise BindingError("cannot verify the ORRERY agent terminal")
        return binding

    def _finished(self, row, processes):
        if row["launch_env"].get("AGENTSTACK_HERDR_RETAIN_TERMINAL") != "1":
            return None
        owner = processes.get(row["owner_pid"])
        if owner and owner[1:3] == (os.getuid(), row["owner_process_start"]):
            return None
        try:
            terminal = _target(self.client.target(row["target"]["terminal_id"], pane_hint=row.get("pane_hint")))
        except HerdrError as error:
            if error.code in {"HERDR_TARGET_UNAVAILABLE", "HERDR_TARGET_CHANGED", "HERDR_SERVER_CHANGED"}:
                return None
            raise BindingError("cannot verify the retained Herdr terminal") from error
        if not terminal or _address(terminal) != row["target"]:
            return None
        return {**row, "target": terminal, "finished": True}

    def same_owner(self, binding):
        """Recheck registry and process ownership before a guarded native effect.

        The caller still admits the exact native terminal and process group in
        Herdr. This avoids a duplicate pane lookup at every editor boundary.
        """
        row = self._get(binding["name"])
        if not row or any(row[key] != binding[key] for key in
                          ("project_key", "created_at", "owner_pid", "owner_process_start")):
            return False
        address = row["target"]
        if address != _address(binding["target"]):
            return False
        processes = _ancestry_processes(row["owner_pid"], address["pid"])
        if processes is None:
            return False
        uid = os.getuid()
        shell = processes.get(address["pid"])
        owner = processes.get(row["owner_pid"])
        return bool(shell and shell[1:3] == (uid, address["process_start"])
                    and owner and owner[1:3] == (uid, row["owner_process_start"])
                    and snapshot_belongs_to(processes, row["owner_pid"], address["pid"], uid))

    def proven_terminal_absent(self, name):
        """Distinguish an ended owner from an absent, same-generation terminal."""
        row = self._get(name)
        if not row:
            return True
        processes = process_snapshot(pids=(row["owner_pid"],))
        if processes is None:
            return False
        owner = processes.get(row["owner_pid"])
        if owner and owner[1:3] == (os.getuid(), row["owner_process_start"]):
            return False
        target = row["target"]
        server = self.client.status()
        if (list(server["socket_identity"]) != target["socket_identity"]
                or server["server_pid"] != target["server_pid"]
                or server["server_start"] != target["server_start"]):
            return False
        try:
            self.client.resolve(target["terminal_id"], pane_hint=row.get("pane_hint"))
        except HerdrError as error:
            if error.code == "HERDR_TARGET_UNAVAILABLE":
                return True
            raise
        return False

    def retained_terminal(self, name):
        """Observe the exact terminal left after a top-level provider exits."""
        row = self._get(name)
        if not row or row["launch_env"].get("AGENTSTACK_HERDR_RETAIN_TERMINAL") != "1":
            return None
        receipts = [other for other in self._records() if other["target"] == row["target"]]
        current = next((other for other in receipts if other["name"] == name), None)
        if current != row:
            return None
        processes = process_snapshot(pids=tuple({other["owner_pid"] for other in receipts}))
        if processes is None:
            raise BindingError("cannot verify the ORRERY agent processes")
        if name not in _retained_names(receipts, processes):
            return None
        return self._finished(row, processes)

    def list(self, *, include_finished=False, project_key=None, exclude_prefix=None, snapshot=None):
        """Return live bindings. A supplied pinned snapshot is for display only."""
        all_rows = self._records()
        rows = [row for row in all_rows
                if (project_key is None or row["project_key"] == project_key)
                and (exclude_prefix is None or not row["name"].startswith(exclude_prefix))]
        if not rows:
            return []
        processes = process_snapshot()
        if processes is None:
            raise BindingError("cannot verify the ORRERY agent processes")
        retained = _retained_names(all_rows, processes) if include_finished else set()
        if snapshot is not None:
            return self._observed_bindings(rows, processes, snapshot, retained)
        bindings = []
        for row in rows:
            status, binding = self._verify(row, processes)
            if status == "unavailable":
                raise BindingError("cannot verify the ORRERY agent terminal")
            if row["name"] in retained and status == "replaced":
                binding = self._finished(row, processes)
            if binding:
                bindings.append(binding)
        return bindings

    def _observed_bindings(self, rows, processes, snapshot, retained):
        """Join one Herdr generation to a single process inventory."""
        socket, server_pid, server_start = self.client.epoch
        socket = list(socket)
        uid = os.getuid()
        panes = {}
        for pane in snapshot["panes"]:
            name = pane.get("terminal_id")
            if not isinstance(name, str) or name in panes:
                raise BindingError("cannot verify the Herdr terminal inventory")
            panes[name] = pane
        matches = []
        for row in rows:
            address = row["target"]
            if (address["socket_identity"], address["server_pid"], address["server_start"]) != (
                    socket, server_pid, server_start):
                continue
            terminal_id = address["terminal_id"]
            pane = panes.get(terminal_id)
            if not pane:
                continue
            shell_pid, shell_start = address["pid"], address["process_start"]
            shell = processes.get(shell_pid)
            if not shell or shell[1:3] != (uid, shell_start):
                continue
            owner_pid, owner_start = row["owner_pid"], row["owner_process_start"]
            owner = processes.get(owner_pid)
            owner_alive = bool(owner and owner[1:3] == (uid, owner_start))
            if owner_alive and not snapshot_belongs_to(processes, owner_pid, shell_pid, uid):
                continue
            finished = not owner_alive and row["name"] in retained
            if not owner_alive and not finished:
                continue
            target = Target(terminal_id, pane["pane_id"], pane["workspace_id"], pane["tab_id"],
                            shell_pid if finished else owner_pid, shell_start if finished else owner_start,
                            shell_pid, shell_start, server_pid, server_start, tuple(socket))
            matches.append({**row, "target": target.as_dict(), "finished": finished})
        return matches

    def claimed_terminal_ids(self):
        """Return terminals reserved by receipts in the current server epoch.

        A stale owner still reserves the terminal until the server generation
        changes. A manual writer must not bypass ORRERY target admission by
        treating a reused or staged OFFLINE owner's terminal as unclaimed.
        """
        rows = self._records()
        if not rows:
            return frozenset()
        server = self.client.status()
        socket = list(server["socket_identity"])
        return frozenset(
            target["terminal_id"]
            for row in rows
            for target in (row["target"],)
            if (target["socket_identity"] == socket
                and target["server_pid"] == server["server_pid"]
                and target["server_start"] == server["server_start"])
        )

    def current_available(self):
        """Verify that a launch can reuse this pane without replacing a live owner."""
        if (not os.environ.get("HERDR_PANE_ID")
                or os.environ.get("HERDR_SOCKET_PATH") != str(self.client.path)):
            return False
        target = _target(self.client.current())
        for row in self._records():
            if row["target"]["terminal_id"] != target["terminal_id"]:
                continue
            status, _ = self._verify(row, current_target=target)
            if status == "live":
                return False
            if status == "unavailable":
                raise BindingError("cannot verify the current Herdr terminal's owner")
        return True

    def current(self, *, strict_context=False):
        if not os.environ.get("HERDR_PANE_ID"):
            return None
        if os.environ.get("HERDR_SOCKET_PATH") != str(self.client.path):
            if strict_context:
                raise BindingError("cannot verify the claimed Herdr terminal endpoint")
            return None
        target = _target(self.client.current())
        records = [row for row in self._records() if row["target"]["terminal_id"] == target["terminal_id"]]
        if not records:
            return None
        for row in records:
            processes = _ancestry_processes(os.getpid(), row["owner_pid"], target["shell_pid"])
            if processes is None:
                raise BindingError("cannot verify the current ORRERY agent process")
            _, binding = self._verify(row, processes, target)
            if binding and snapshot_belongs_to(processes, os.getpid(), row["owner_pid"], os.getuid()):
                return binding
        return None

    def update_label(self, binding, *, display_name=None):
        """Publish a human name, including while a resume uses a private name."""
        observed = self.client.refresh(Target(**binding["target"]))
        self.client.call("pane.rename", {
            "pane_id": observed.pane_id,
            "label": display_name or binding["name"],
        })

    def check_current_name(self, name):
        existing = self.resolve(name)
        if not existing:
            return
        target = _target(self.client.current())
        if _address(target) != _address(existing["target"]):
            raise BindingError("ORRERY agent name already binds another live terminal")
        processes = _ancestry_processes(os.getpid(), existing["owner_pid"])
        if not snapshot_belongs_to(processes, os.getpid(), existing["owner_pid"], os.getuid()):
            raise BindingError("ORRERY agent name already binds another live process")

    def bind_hook(self, name):
        """Bind an authenticated registration hook to its actual terminal runner."""
        already = self.current()
        if already:
            if already["name"] != name:
                raise BindingError("current ORRERY agent already has a different identity")
            return already
        target = _target(self.client.current())
        processes = process_snapshot()
        uid = os.getuid()
        if not snapshot_belongs_to(processes, os.getpid(), target["pid"], uid):
            raise BindingError("registration did not run from the claimed Herdr terminal")
        owner_pid = os.getpid()
        while processes[owner_pid][0] != target["pid"]:
            owner_pid = processes[owner_pid][0]
        return self.bind_current(name, owner_pid)

    def submit_prompt(self, name, prompt):
        """Send a task to a running child in its own workspace."""
        binding = self.resolve(name)
        if not binding:
            raise BindingError("the ORRERY agent has no live Herdr terminal")
        if automatic_input_route(binding) != "agent":
            return "refused"
        return self.client.prompt(Target(**binding["target"]), prompt)

    def stop_group(self, name):
        """Freeze only a process group confined to the verified AI agent."""
        binding = self.resolve(name)
        if not binding:
            raise BindingError("the ORRERY agent has no live Herdr terminal")
        processes = process_snapshot(include_groups=True)
        owner_pid = binding["owner_pid"]
        if not processes or owner_pid not in processes:
            raise BindingError("cannot observe the ORRERY agent process group")
        group = processes[owner_pid][3]
        if group < 2 or group == os.getpgrp():
            raise BindingError("unsafe ORRERY agent process group")
        members = [pid for pid, row in processes.items() if row[3] == group]
        # Never freeze the Herdr server, the human's shell, or an unrelated
        # process that happens to be in the same process group.
        if not all(snapshot_belongs_to(processes, pid, owner_pid, os.getuid()) for pid in members):
            raise BindingError("process group contains a process outside the ORRERY owner")
        final = self.resolve(name)
        if not final or final["owner_pid"] != owner_pid or final["owner_process_start"] != binding["owner_process_start"]:
            raise BindingError("the ORRERY agent changed before the stop")
        if os.getpgid(owner_pid) != group:
            raise BindingError("the ORRERY agent process group changed before the stop")
        os.killpg(group, signal.SIGSTOP)

    def publish_staged(self, staged_name, final_name, expected_staged_target,
                       expected_previous_target=None, metadata=None):
        """Promote an exact staged binding after the caller's handoff checks."""
        if staged_name == final_name:
            raise BindingError("staged and final ORRERY agent names must differ")
        if metadata and not set(metadata) <= set(VISIBLE_ENV):
            raise BindingError("unsupported Herdr launch metadata")
        with self._write_lock():
            staged = self.resolve(staged_name)
            current = self.resolve(final_name)
            if current is None and expected_previous_target is not None:
                current = self.retained_terminal(final_name)
            if not staged or _address(staged["target"]) != _address(expected_staged_target):
                raise BindingError("staged Herdr target changed before publication")
            if expected_previous_target is None:
                if current is not None:
                    raise BindingError("another Herdr target owns the final name")
            elif not current or _address(current["target"]) != _address(expected_previous_target):
                raise BindingError("the previous Herdr target changed before publication")
            row = {
                **staged, "name": final_name, "target": _address(staged["target"]),
                "pane_hint": staged["target"]["pane_id"],
                "launch_env": {**staged["launch_env"], **(metadata or {})},
            }
            self._store(row)
            self._path(staged_name).unlink()
            return current

    def rollback_publication(self, final_name, expected_new_target, previous):
        """Undo the exact publication before the provider's launch gate opens."""
        with self._write_lock():
            current = self.resolve(final_name)
            if (not current or _address(current["target"]) != _address(expected_new_target)
                    or current["owner_pid"] != expected_new_target["pid"]
                    or current["owner_process_start"] != expected_new_target["process_start"]):
                raise BindingError("the newly published Herdr target changed before rollback")
            if previous is None:
                self._path(final_name).unlink()
                return
            if (previous["name"] != final_name or previous["project_key"] != current["project_key"]):
                raise BindingError("the preceding Herdr binding belongs to another identity")
            record = {**previous, "target": _address(previous["target"]),
                      "pane_hint": previous["target"]["pane_id"]}
            if record.pop("finished", False):
                processes = process_snapshot()
                verified = processes is not None and self._finished(record, processes)
            else:
                status, _ = self._verify(record)
                verified = status == "live"
            if not verified:
                raise BindingError("the preceding Herdr target cannot be restored")
            self._store(record)

    def bind_current(self, name, owner_pid, *, previous=None):
        _validate_name(name)
        if not os.environ.get("HERDR_PANE_ID"):
            raise BindingError("the binding must be published from the Herdr terminal")
        with self._write_lock():
            current = _target(self.client.current())
            processes = _ancestry_processes(os.getpid(), owner_pid, current["shell_pid"])
            uid = os.getuid()
            if (not snapshot_belongs_to(processes, os.getpid(), owner_pid, uid)
                    or not snapshot_belongs_to(processes, owner_pid, current["pid"], uid)):
                raise BindingError("binding process does not own the current Herdr terminal")
            epoch = processes[owner_pid][2]
            address = _address(current)
            stamp = time.time()
            prior = None
            for candidate in self._records():
                if candidate["name"] not in {name, previous} and candidate["target"] != address:
                    continue
                is_same_address = candidate["target"] == address
                known = processes if is_same_address and candidate["owner_pid"] == owner_pid else None
                status, _ = self._verify(candidate, known, current if is_same_address else None)
                if status == "unavailable":
                    raise BindingError("cannot verify a previously bound ORRERY agent terminal")
                if status != "live":
                    continue
                if (not is_same_address or candidate["owner_pid"] != owner_pid
                        or candidate["owner_process_start"] != epoch
                        or candidate["name"] not in {name, previous}):
                    raise BindingError("a live ORRERY agent already owns this name or terminal")
                stamp = candidate["created_at"]
                if candidate["name"] != name:
                    prior = candidate["name"]
            row = {
                "version": 1,
                "name": name,
                "project_key": os.environ.get("AGENTSTACK_PROJECT_KEY") or os.environ.get("PROJECT_KEY", ""),
                "target": address,
                "pane_hint": current["pane_id"],
                "owner_pid": owner_pid,
                "owner_process_start": epoch,
                "created_at": stamp,
                "launch_env": {key: os.environ[key] for key in VISIBLE_ENV if key in os.environ},
            }
            self._store(row)
            if prior:
                self._path(prior).unlink()
            return {**row, "target": {**current, "pid": owner_pid, "process_start": epoch}}


def binding_identity(binding):
    return f'{binding["name"]}|{binding["target"]["terminal_id"]}|{int(binding["created_at"])}|{binding["owner_pid"]}'


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime-dir", type=Path, default=configured_runtime_dir())
    commands = parser.add_subparsers(dest="operation", required=True)
    for operation in ("list", "current", "current-identity", "current-available"):
        commands.add_parser(operation)
    current_name = commands.add_parser("current-name")
    current_name.add_argument("--report-unbound", action="store_true", help="exit 3 for a verified unbound caller")
    for operation in ("resolve", "status", "check-current-name", "name-identity", "bind-hook", "stop-group", "submit-prompt"):
        commands.add_parser(operation).add_argument("name")
    read = commands.add_parser("read")
    read.add_argument("name")
    read.add_argument("--source", choices=("visible", "recent", "recent-unwrapped", "detection"),
                      default="visible")
    read.add_argument("--lines", type=int)
    read.add_argument("--ansi", action="store_true")
    ready = commands.add_parser("wait-for-launch")
    ready.add_argument("name")
    ready.add_argument("terminal_id")
    bind = commands.add_parser("bind-current")
    bind.add_argument("name")
    bind.add_argument("--owner-pid", required=True, type=int)
    bind.add_argument("--previous")
    bind.add_argument("--display-name")
    args = parser.parse_args(argv)
    bindings = AgentBindings(args.runtime_dir, HerdrClient.from_env())
    if args.operation in {"bind-current", "bind-hook"}:
        if args.operation == "bind-current":
            row = bindings.bind_current(args.name, args.owner_pid, previous=args.previous)
        else:
            row = bindings.bind_hook(args.name)
        try:
            bindings.update_label(row, display_name=getattr(args, "display_name", None))
        except HerdrError:
            # The verified binding remains valid even when presentation lags.
            print("ORRERY Herdr binding: pane label update unavailable", file=sys.stderr)
        return 0
    if args.operation == "submit-prompt":
        prompt = sys.stdin.buffer.read(262145)
        if not prompt or len(prompt) > 262144:
            raise BindingError("invalid prompt size")
        answer = bindings.submit_prompt(args.name, prompt.decode())
        return {"accepted": 0, "refused": 3, "unknown": 4}[answer]
    if args.operation == "stop-group":
        bindings.stop_group(args.name)
        return 0
    if args.operation == "check-current-name":
        bindings.check_current_name(args.name)
        return 0
    if args.operation == "wait-for-launch":
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            row = bindings.resolve(args.name)
            if row:
                if row["target"]["terminal_id"] != args.terminal_id:
                    raise BindingError("the name was bound to a different Herdr terminal")
                return 0
            time.sleep(0.1)
        raise BindingError("the new Herdr terminal did not confirm its ORRERY identity")
    if args.operation == "current-available":
        return 0 if bindings.current_available() else 1
    if args.operation == "list":
        print(json.dumps(bindings.list()))
        return 0
    if args.operation == "status":
        print(bindings.status(args.name))
        return 0
    report_unbound = args.operation == "current-name" and args.report_unbound
    binding = (bindings.current(strict_context=report_unbound) if args.operation.startswith("current")
               else bindings.resolve(args.name))
    if not binding:
        return 3 if report_unbound else 1
    if args.operation == "read":
        output = bindings.client.read(Target(**binding["target"]),
                                      source=args.source, lines=args.lines, ansi=args.ansi)
        sys.stdout.write(output)
    elif args.operation == "current-name":
        print(binding["name"])
    elif args.operation.endswith("-identity"):
        print(binding_identity(binding))
    else:
        print(json.dumps(binding))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main(sys.argv[1:]))
    except (BindingError, HerdrError, OSError, ValueError) as exc:
        print(f"ORRERY Herdr binding: {exc}", file=sys.stderr)
        raise SystemExit(2)
