"""Local ORRERY terminal transport over Herdr's public Unix socket API."""

from dataclasses import asdict, dataclass
import errno
import json
import math
import os
from pathlib import Path
import re
import runpy
import shutil
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import time


SUPPORTED_PROTOCOLS = frozenset({20, 22})
_MAX_REQUEST = 1024 * 1024
_MAX_REPLY = 8 * 1024 * 1024
_API_PANE_FIELDS = ("terminal_id", "pane_id", "workspace_id", "tab_id")
_TERMINAL_EXTENSIONS = frozenset({
    "server.terminal_capabilities", "pane.editor_snapshot", "pane.paste_guarded",
    "pane.send_keys_guarded", "pane.attachment_status", "pane.close_when_detached",
})
_PROCESS = runpy.run_path(str(Path(__file__).with_name("process_observation.py")))
_HERDR_ENV = {
    "HERDR_CONFIG_PATH", "HERDR_SESSION", "HERDR_SOCKET_PATH", "HERDR_CLIENT_SOCKET_PATH",
    "HERDR_ENV", "HERDR_WORKSPACE_ID", "HERDR_TAB_ID", "HERDR_PANE_ID", "HERDR_BIN_PATH",
}


class HerdrError(RuntimeError):
    """Machine-readable error; never includes request text or credentials."""

    def __init__(self, code, *, remote_code=None, os_errno=None):
        super().__init__(code)
        self.code = code
        self.remote_code = remote_code
        self.os_errno = os_errno


@dataclass(frozen=True)
class Target:
    terminal_id: str
    pane_id: str
    workspace_id: str
    tab_id: str
    pid: int
    process_start: str
    shell_pid: int
    shell_start: str
    server_pid: int
    server_start: str
    socket_identity: tuple[int, int, int, int]

    def as_dict(self):
        return asdict(self)


@dataclass(frozen=True)
class EditorObservation:
    lines: list[str]
    cursor_x: int
    cursor_y: int
    bracketed_paste: bool
    copy_mode: bool
    foreground_command: str
    foreground_process_group_id: int | None
    revision: int
    alternate_screen: bool
    wheel_routing: str | None
    unwrapped_ansi: str | None = None


def default_socket():
    configured = os.environ.get("AGENTSTACK_HERDR_SOCKET")
    if configured:
        return Path(configured)
    home = Path(os.environ.get("AGENTSTACK_HOME", Path.home() / ".agentstack"))
    runtime_dir = Path(os.environ.get("AGENTSTACK_RUNTIME_DIR", home / "runtime"))
    return runtime_dir / "herdr" / "herdr.sock"


def _private_directory(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise HerdrError("HERDR_SOCKET_UNSAFE") from exc
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o700 or path.resolve() != path):
        raise HerdrError("HERDR_SOCKET_UNSAFE")
    return info


def _validate_socket_path(path):
    try:
        safe = (path.is_absolute() and path.suffix == ".sock" and path.resolve() == path
                and len(os.fsencode(str(path.with_suffix("")) + "-client.sock")) < 104)
    except (OSError, RuntimeError, ValueError):
        safe = False
    if not safe:
        raise HerdrError("HERDR_SOCKET_UNSAFE")
    return path


def _socket_identity(path):
    try:
        directory = _private_directory(path.parent)
        info = path.lstat()
    except FileNotFoundError as exc:
        raise HerdrError("HERDR_SERVER_NOT_RUNNING") from exc
    except OSError as exc:
        raise HerdrError("HERDR_SOCKET_UNSAFE") from exc
    if (not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600):
        raise HerdrError("HERDR_SOCKET_UNSAFE")
    return (directory.st_dev, directory.st_ino, info.st_dev, info.st_ino)


def _owned_socket_permissions_pending(path, original_parent):
    """Observe bind before chmod without admitting the intermediate socket."""
    try:
        parent = _private_directory(path.parent)
        info = path.lstat()
    except (OSError, HerdrError):
        return False
    return ((parent.st_dev, parent.st_ino) == original_parent
            and stat.S_ISSOCK(info.st_mode) and info.st_uid == os.getuid()
            and stat.S_IMODE(info.st_mode) in (0o600, 0o700))


def _peer_pid(connection):
    if sys.platform == "darwin":
        # Darwin: SOL_LOCAL (0), LOCAL_PEERPID (2).
        pid = struct.unpack("i", connection.getsockopt(0, 2, struct.calcsize("i")))[0]
    elif sys.platform.startswith("linux"):
        fmt = "iII"
        pid, uid, _ = struct.unpack(
            fmt, connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize(fmt))
        )
        if uid != os.getuid():
            raise HerdrError("HERDR_SOCKET_UNSAFE")
    else:
        raise HerdrError("HERDR_PLATFORM_UNSUPPORTED")
    if pid <= 1:
        raise HerdrError("HERDR_PEER_UNAVAILABLE")
    return pid


def _process_start(pid, deadline):
    try:
        value = _PROCESS["process_start"](pid, deadline=deadline)
    except _PROCESS["ClientError"] as exc:
        raise HerdrError("HERDR_OBSERVATION_TIMEOUT") from exc
    if value is None:
        raise HerdrError("HERDR_OBSERVATION_UNAVAILABLE")
    if value == "absent":
        raise HerdrError("HERDR_TARGET_UNAVAILABLE")
    return value


def _integer(value):
    return type(value) is int and value > 0


def _unique_members(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate response member")
        result[key] = value
    return result


def _invalid_constant(_):
    raise ValueError("invalid JSON constant")


def _decode(raw):
    try:
        value = json.loads(raw, object_pairs_hook=_unique_members,
                           parse_constant=_invalid_constant)
        if not isinstance(value, dict):
            raise ValueError
        return value
    except (ValueError, TypeError, UnicodeError) as exc:
        raise HerdrError("HERDR_RESPONSE_INVALID") from exc


def _object(envelope, field):
    value = envelope.get(field)
    if not isinstance(value, dict):
        raise HerdrError("HERDR_RESPONSE_INVALID")
    return value


def _id(value, prefix):
    if not isinstance(value, str) or not re.fullmatch(prefix, value) or len(value) > 128:
        raise HerdrError("HERDR_TARGET_INVALID")
    return value


def _terminal_id(value):
    return _id(value, r"term_[A-Za-z0-9_-]+")


def _pane_id(value):
    return _id(value, r"[A-Za-z0-9_-]+:[A-Za-z0-9_-]+")


def _validate_pane(pane):
    _terminal_id(pane.get("terminal_id"))
    _pane_id(pane.get("pane_id"))
    _id(pane.get("workspace_id"), r"[A-Za-z0-9_-]+")
    _pane_id(pane.get("tab_id"))
    return pane


def _create_private_directory(path):
    try:
        path.mkdir(mode=0o700)
    except FileExistsError:
        pass
    _private_directory(path)


def _private_file(path, flags):
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    opened = os.fstat(fd)
    if not stat.S_ISREG(opened.st_mode) or opened.st_uid != os.getuid() or stat.S_IMODE(opened.st_mode) != 0o600:
        os.close(fd)
        raise HerdrError("HERDR_STATE_UNSAFE")
    return fd


def _write_receipt(path, status):
    with tempfile.NamedTemporaryFile(mode="w", prefix=".owner-", dir=path.parent, delete=False) as handle:
        pending = Path(handle.name)
        try:
            json.dump(status, handle, allow_nan=False)
            handle.flush()
            os.fsync(handle.fileno())
            pending.replace(path)
        finally:
            pending.unlink(missing_ok=True)


def _server_paths(socket_path):
    state = socket_path.parent / (socket_path.stem + "-state")
    return state, state / "config.toml", state / "owner.json"


def _read_owner(state, receipt):
    try:
        _private_directory(state)
        with os.fdopen(_private_file(receipt, os.O_RDONLY), "rb") as handle:
            raw = handle.read(8193)
        if len(raw) > 8192:
            raise HerdrError("HERDR_STATE_UNSAFE")
        return _decode(raw)
    except (OSError, HerdrError) as exc:
        raise HerdrError("HERDR_SERVER_OWNER_UNKNOWN") from exc


class HerdrClient:
    """Pin one socket inode and OS process generation per consumer."""

    def __init__(self, socket_path=None, *, timeout=5):
        if sys.platform != "darwin" and not sys.platform.startswith("linux"):
            raise HerdrError("HERDR_PLATFORM_UNSUPPORTED")
        self.path = _validate_socket_path(Path(socket_path) if socket_path is not None else default_socket())
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be positive")
        self.timeout = timeout
        self._epoch = None
        self._protocol = None

    @classmethod
    def from_env(cls, **kwargs):
        return cls(**kwargs)

    @property
    def binary(self):
        configured = os.environ.get("AGENTSTACK_HERDR_BIN")
        binary = configured or shutil.which("herdr")
        if not binary or not Path(binary).is_absolute() or not os.access(binary, os.X_OK):
            raise HerdrError("HERDR_BINARY_UNAVAILABLE")
        return binary

    def _deadline(self, deadline):
        limit = time.monotonic() + self.timeout
        return min(limit, deadline) if deadline is not None else limit

    def _remaining(self, deadline):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise HerdrError("HERDR_OBSERVATION_TIMEOUT")
        return remaining

    def _identity(self, *, pinned):
        try:
            return _socket_identity(self.path)
        except HerdrError as exc:
            if pinned and exc.code == "HERDR_SERVER_NOT_RUNNING":
                raise HerdrError("HERDR_SERVER_CHANGED") from exc
            raise

    def _exchange(self, method, params, *, deadline):
        body = json.dumps({"id": "orrery", "method": method, "params": params},
                          ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode() + b"\n"
        if len(body) > _MAX_REQUEST:
            raise HerdrError("HERDR_REQUEST_TOO_LARGE")
        before = self._identity(pinned=self._epoch is not None)
        if self._epoch is not None and before != self._epoch[0]:
            raise HerdrError("HERDR_SERVER_CHANGED")
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                connection.settimeout(self._remaining(deadline))
                connection.connect(os.fspath(self.path))
                pid = _peer_pid(connection)
                if self._identity(pinned=True) != before:
                    raise HerdrError("HERDR_SERVER_CHANGED")
                if self._epoch is not None and pid != self._epoch[1]:
                    raise HerdrError("HERDR_SERVER_CHANGED")
                start = _process_start(pid, deadline)
                epoch = (before, pid, start)
                if self._epoch is not None and epoch != self._epoch:
                    raise HerdrError("HERDR_SERVER_CHANGED")
                connection.settimeout(self._remaining(deadline))
                connection.sendall(body)
                # Apply an overall deadline as well as the socket timeout, so
                # a peer sending a trickle of data cannot hold a caller open.
                data = bytearray()
                while len(data) <= _MAX_REPLY:
                    connection.settimeout(self._remaining(deadline))
                    chunk = connection.recv(min(65536, _MAX_REPLY + 1 - len(data)))
                    if not chunk:
                        break
                    data.extend(chunk)
                    if b"\n" in chunk:
                        break
                if len(data) > _MAX_REPLY or data.count(b"\n") != 1 or not data.endswith(b"\n"):
                    raise HerdrError("HERDR_RESPONSE_INVALID")
                if self._identity(pinned=True) != before:
                    raise HerdrError("HERDR_SERVER_CHANGED")
            envelope = _decode(data)
        except (TimeoutError, BlockingIOError) as exc:
            raise HerdrError("HERDR_OBSERVATION_TIMEOUT") from exc
        except OSError as exc:
            raise HerdrError("HERDR_SERVER_UNAVAILABLE", os_errno=exc.errno) from exc
        if (envelope.get("id") == "" and method in _TERMINAL_EXTENSIONS and "result" not in envelope):
            error = envelope.get("error")
            if (isinstance(error, dict) and error.get("code") == "invalid_request"
                    and isinstance(error.get("message"), str)
                    and error["message"].startswith(f"invalid request: unknown variant `{method}`,")):
                raise HerdrError("HERDR_API_REFUSED", remote_code="unknown_method")
        if envelope.get("id") != "orrery" or ("result" in envelope) == ("error" in envelope):
            raise HerdrError("HERDR_RESPONSE_INVALID")
        if "error" in envelope:
            error = _object(envelope, "error")
            code = error.get("code")
            if not isinstance(code, str) or not re.fullmatch(r"[a-z_]{1,64}", code):
                raise HerdrError("HERDR_RESPONSE_INVALID")
            missing = {"pane_not_found", "terminal_not_found", "workspace_not_found", "tab_not_found"}
            raise HerdrError("HERDR_TARGET_UNAVAILABLE" if code in missing else "HERDR_API_REFUSED",
                             remote_code=code)
        return epoch, _object(envelope, "result")

    def _handshake(self, deadline):
        if self._epoch is None:
            epoch, response = self._exchange("ping", {}, deadline=deadline)
            if response.get("type") != "pong" or response.get("protocol") not in SUPPORTED_PROTOCOLS:
                raise HerdrError("HERDR_PROTOCOL_UNSUPPORTED")
            self._epoch = epoch
            self._protocol = response["protocol"]
        return self._epoch

    def call(self, method, params=None, *, deadline=None):
        """Call a documented native method using the pinned server."""
        deadline = self._deadline(deadline)
        self._handshake(deadline)
        _, response = self._exchange(method, {} if params is None else params, deadline=deadline)
        return response

    @property
    def epoch(self):
        return self._handshake(self._deadline(None))

    def verify_endpoint(self, *, deadline=None):
        """Recheck that the pinned server still owns the local socket path."""
        epoch = self._handshake(self._deadline(deadline))
        if self._identity(pinned=True) != epoch[0]:
            raise HerdrError("HERDR_SERVER_CHANGED")
        return epoch

    def status(self, *, deadline=None):
        epoch, response = self._exchange("ping", {}, deadline=self._deadline(deadline))
        if response.get("type") != "pong" or response.get("protocol") not in SUPPORTED_PROTOCOLS:
            raise HerdrError("HERDR_PROTOCOL_UNSUPPORTED")
        if self._epoch is not None and (self._epoch != epoch or self._protocol != response["protocol"]):
            raise HerdrError("HERDR_SERVER_CHANGED")
        self._epoch = epoch
        self._protocol = response["protocol"]
        return {"status": "running", "socket_path": str(self.path), "socket_identity": epoch[0],
                "server_pid": epoch[1], "server_start": epoch[2], "protocol": response["protocol"],
                "version": response.get("version")}

    def snapshot(self, *, deadline=None):
        result = self.call("session.snapshot", deadline=deadline)
        snapshot = _object(result, "snapshot")
        if snapshot.get("protocol") != self._protocol or not isinstance(snapshot.get("panes"), list):
            raise HerdrError("HERDR_RESPONSE_INVALID")
        return snapshot

    def pane(self, pane_id, *, deadline=None):
        result = self.call("pane.get", {"pane_id": _pane_id(pane_id)}, deadline=deadline)
        return _validate_pane(_object(result, "pane"))

    def prompt(self, target, text):
        """Submit once to a resolved AI agent. Herdr owns readiness and submission."""
        try:
            result = self.call("agent.prompt", {"target": target.pane_id, "text": text})
        except HerdrError as error:
            if error.remote_code in {"agent_blocked", "agent_not_ready", "agent_not_found"}:
                return "refused"
            return "unknown"
        if (result.get("type") == "agent_prompted"
                and result.get("agent", {}).get("terminal_id") == target.terminal_id):
            return "accepted"
        return "unknown"

    def resolve(self, terminal_id, *, pane_hint=None, deadline=None):
        _terminal_id(terminal_id)
        if pane_hint is not None:
            try:
                hint = self.pane(pane_hint, deadline=deadline)
            except HerdrError as exc:
                if exc.code != "HERDR_TARGET_UNAVAILABLE":
                    raise
            else:
                if hint["terminal_id"] == terminal_id:
                    return hint
        matches = [pane for pane in self.snapshot(deadline=deadline)["panes"]
                   if isinstance(pane, dict) and pane.get("terminal_id") == terminal_id]
        if not matches:
            raise HerdrError("HERDR_TARGET_UNAVAILABLE")
        if len(matches) != 1:
            raise HerdrError("HERDR_RESPONSE_INVALID")
        return _validate_pane(matches[0])

    def process_info(self, pane_id, *, deadline=None):
        result = self.call("pane.process_info", {"pane_id": _pane_id(pane_id)}, deadline=deadline)
        info = _object(result, "process_info")
        if info.get("pane_id") != pane_id:
            raise HerdrError("HERDR_TARGET_CHANGED")
        return info

    def _target(self, pane, *, expected_pid, expected_start, deadline):
        info = self.process_info(pane["pane_id"], deadline=deadline)
        shell_pid = info.get("shell_pid")
        if not _integer(shell_pid):
            raise HerdrError("HERDR_TARGET_UNAVAILABLE")
        shell_start = _process_start(shell_pid, deadline)
        pid = shell_pid if expected_pid is None else expected_pid
        if not _integer(pid):
            raise HerdrError("HERDR_TARGET_INVALID")
        start = shell_start if pid == shell_pid else _process_start(pid, deadline)
        if expected_start is not None and expected_start != start:
            raise HerdrError("HERDR_TARGET_CHANGED")
        if pid != shell_pid:
            try:
                processes = _PROCESS["process_snapshot"](deadline=deadline)
            except _PROCESS["ClientError"] as exc:
                raise HerdrError("HERDR_OBSERVATION_TIMEOUT") from exc
            if processes is None:
                raise HerdrError("HERDR_OBSERVATION_UNAVAILABLE")
            if not _PROCESS["snapshot_belongs_to"](processes, pid, shell_pid, os.getuid()):
                raise HerdrError("HERDR_TARGET_CHANGED")
        actual = self.pane(pane["pane_id"], deadline=deadline)
        if any(pane[k] != actual[k] for k in _API_PANE_FIELDS):
            raise HerdrError("HERDR_TARGET_CHANGED")
        identity, server_pid, server_start = self._handshake(deadline)
        return Target(*(pane[k] for k in _API_PANE_FIELDS), pid, start, shell_pid, shell_start,
                      server_pid, server_start, identity)

    def target(self, terminal_id, *, pane_hint=None, expected_pid=None, expected_start=None,
               deadline=None):
        deadline = self._deadline(deadline)
        pane = self.resolve(terminal_id, pane_hint=pane_hint, deadline=deadline)
        return self._target(pane, expected_pid=expected_pid, expected_start=expected_start,
                            deadline=deadline)

    def current(self, *, expected_pid=None, expected_start=None, deadline=None):
        if (os.environ.get("HERDR_ENV") != "1"
                or os.environ.get("HERDR_SOCKET_PATH") != str(self.path)):
            raise HerdrError("HERDR_TARGET_UNAVAILABLE")
        deadline = self._deadline(deadline)
        pane = self.pane(os.environ.get("HERDR_PANE_ID"), deadline=deadline)
        return self._target(pane, expected_pid=expected_pid, expected_start=expected_start,
                            deadline=deadline)

    def refresh(self, target, *, deadline=None):
        """Re-admit stable terminal and process identity; a move may change the pane ID."""
        deadline = self._deadline(deadline)
        identity = (tuple(target.socket_identity), target.server_pid, target.server_start)
        if self._handshake(deadline) != identity:
            raise HerdrError("HERDR_SERVER_CHANGED")
        current = self.target(target.terminal_id, pane_hint=target.pane_id,
                              expected_pid=target.pid, expected_start=target.process_start,
                              deadline=deadline)
        if (current.shell_pid, current.shell_start) != (target.shell_pid, target.shell_start):
            raise HerdrError("HERDR_TARGET_CHANGED")
        return current

    def read(self, target, *, source="visible", lines=None, ansi=False, deadline=None):
        source = "recent_unwrapped" if source == "recent-unwrapped" else source
        if source not in {"visible", "recent", "recent_unwrapped", "detection"}:
            raise HerdrError("HERDR_INPUT_INVALID")
        if lines is not None and (type(lines) is not int or not 0 <= lines <= (2 ** 32) - 1):
            raise HerdrError("HERDR_INPUT_INVALID")
        deadline = self._deadline(deadline)
        current = self.refresh(target, deadline=deadline)
        params = {"pane_id": current.pane_id, "source": source, "format": "ansi" if ansi else "text",
                  "strip_ansi": not ansi}
        if lines is not None:
            params["lines"] = lines
        reply = _object(self.call("pane.read", params, deadline=deadline), "read")
        if reply.get("pane_id") != current.pane_id or not isinstance(reply.get("text"), str):
            raise HerdrError("HERDR_RESPONSE_INVALID")
        return reply["text"]

    def send_input(self, target, *, text=None, keys=(), deadline=None):
        """Queue ordered native paste/key input; receipt describes writes only."""
        if (text is None and not keys) or (text is not None and not isinstance(text, str)):
            raise HerdrError("HERDR_INPUT_INVALID")
        deadline = self._deadline(deadline)
        current = self.refresh(target, deadline=deadline)
        params = {"pane_id": current.pane_id, "keys": list(keys)}
        if text is not None:
            params["text"] = text
        result = self.call("pane.send_input", params, deadline=deadline)
        if result.get("type") != "ok":
            raise HerdrError("HERDR_RESPONSE_INVALID")
        return result

    def _guarded_target(self, target, deadline):
        current = self.refresh(target, deadline=deadline)
        return {"pane_id": current.pane_id, "terminal_id": current.terminal_id,
                "shell_pid": current.shell_pid}

    def terminal_capabilities(self, *, deadline=None):
        """Capabilities of the connected server generation, independent of CLI version."""
        names = ("editor_snapshot", "guarded_input", "attachment_status", "close_when_detached")
        try:
            result = self.call("server.terminal_capabilities", deadline=deadline)
        except HerdrError as exc:
            if exc.remote_code in {"unknown_method", "invalid_request", "method_not_found"}:
                return dict.fromkeys(names, False)
            raise
        if result.get("type") != "terminal_capabilities" or not all(type(result.get(name)) is bool for name in names):
            raise HerdrError("HERDR_RESPONSE_INVALID")
        return {name: result[name] for name in names}

    def editor_snapshot(self, target, *, unwrap=False, deadline=None):
        deadline = self._deadline(deadline)
        # Herdr checks the terminal and shell together while taking the frame.
        # Only a changed placement needs the extra lookup of the stable ID.
        params = {"pane_id": target.pane_id, "terminal_id": target.terminal_id, "shell_pid": target.shell_pid}
        if self.verify_endpoint(deadline=deadline) != (tuple(target.socket_identity), target.server_pid, target.server_start):
            raise HerdrError("HERDR_SERVER_CHANGED")
        try:
            result = self.call("pane.editor_snapshot", dict(params, unwrap=True) if unwrap else params,
                               deadline=deadline)
        except HerdrError as exc:
            if exc.code != "HERDR_TARGET_UNAVAILABLE" and exc.remote_code != "pane_target_changed":
                raise
            params = self._guarded_target(target, deadline)
            result = self.call("pane.editor_snapshot", dict(params, unwrap=True) if unwrap else params,
                               deadline=deadline)
        editor = _object(result, "editor")
        if (result.get("type") != "pane_editor_snapshot" or any(editor.get(key) != value
                for key, value in params.items())):
            raise HerdrError("HERDR_RESPONSE_INVALID")
        cursor_x, cursor_y = editor.get("cursor_x"), editor.get("cursor_y")
        if cursor_x is None or cursor_y is None:
            return None
        lines, ansi = editor.get("lines"), editor.get("ansi")
        paste, copy_mode = editor.get("bracketed_paste"), editor.get("copy_mode")
        command, pgid = editor.get("foreground_command"), editor.get("foreground_process_group_id")
        revision = editor.get("revision")
        alternate_screen, wheel_routing = editor.get("alternate_screen"), editor.get("wheel_routing")
        unwrapped_ansi = editor.get("unwrapped_ansi")
        if (type(cursor_x) is not int or type(cursor_y) is not int or min(cursor_x, cursor_y) < 0
                or type(revision) is not int or revision < 0 or type(paste) is not bool
                or type(copy_mode) is not bool or command is not None and not isinstance(command, str)
                or pgid is not None and (type(pgid) is not int or pgid < 1)
                or not isinstance(lines, list) or not all(isinstance(line, str) for line in lines)
                or ansi is not None and not isinstance(ansi, str)
                or type(alternate_screen) is not bool
                or wheel_routing not in (None, "mouse", "alternate", "host")
                or unwrap and not isinstance(unwrapped_ansi, str)):
            raise HerdrError("HERDR_RESPONSE_INVALID")
        if ansi is not None:
            styled = ansi.replace("\r\n", "\n").split("\n")
            if styled[-1] == "" and len(styled) == len(lines) + 1:
                styled.pop()
            if len(styled) != len(lines):
                raise HerdrError("HERDR_RESPONSE_INVALID")
            lines = styled
        return EditorObservation(lines=lines, cursor_x=cursor_x, cursor_y=cursor_y, bracketed_paste=paste,
                                 copy_mode=copy_mode, foreground_command=command or "",
                                 foreground_process_group_id=pgid, revision=revision,
                                 alternate_screen=alternate_screen, wheel_routing=wheel_routing,
                                 unwrapped_ansi=unwrapped_ansi if unwrap else None)

    def _editor_effect(self, method, target, payload, revision, foreground_process_group_id, deadline):
        if foreground_process_group_id is None:
            return False
        if self._handshake(deadline) != (tuple(target.socket_identity), target.server_pid, target.server_start):
            raise HerdrError("HERDR_SERVER_CHANGED")
        # Recheck the local owner lifetime and ancestry. Herdr checks terminal
        # identity, screen revision and foreground group in the write itself.
        if target.pid == target.shell_pid:
            if _process_start(target.pid, deadline) != target.process_start:
                raise HerdrError("HERDR_TARGET_CHANGED")
        else:
            try:
                processes = _PROCESS["process_snapshot"](deadline=deadline)
            except _PROCESS["ClientError"] as exc:
                raise HerdrError("HERDR_OBSERVATION_TIMEOUT") from exc
            if processes is None:
                raise HerdrError("HERDR_OBSERVATION_UNAVAILABLE")
            uid = os.getuid()
            if (processes.get(target.pid, ())[1:3] != (uid, target.process_start)
                    or processes.get(target.shell_pid, ())[1:3] != (uid, target.shell_start)
                    or not _PROCESS["snapshot_belongs_to"](processes, target.pid, target.shell_pid, uid)):
                raise HerdrError("HERDR_TARGET_CHANGED")
        params = dict(payload, pane_id=target.pane_id, terminal_id=target.terminal_id,
                      shell_pid=target.shell_pid, foreground_process_group_id=foreground_process_group_id,
                      revision=revision)
        try:
            result = self.call(method, params, deadline=deadline)
        except HerdrError as exc:
            if exc.remote_code == "pane_bracketed_paste_disabled":
                return False
            if exc.remote_code != "pane_target_changed":
                raise
            # The native refusal proves there was no write. A terminal move
            # can change its pane address, but a stale frame cannot be retried.
            pane = self.resolve(target.terminal_id, pane_hint=target.pane_id, deadline=deadline)
            if pane["pane_id"] == target.pane_id:
                return False
            params.update(self._guarded_target(target, deadline))
            try:
                result = self.call(method, params, deadline=deadline)
            except HerdrError as moved_exc:
                if moved_exc.remote_code in {"pane_target_changed", "pane_bracketed_paste_disabled"}:
                    return False
                raise
        if result.get("type") != "ok":
            raise HerdrError("HERDR_RESPONSE_INVALID")
        return True

    def paste_if_bracketed(self, target, text, observation, *, deadline=None):
        if not observation.bracketed_paste or not isinstance(text, str):
            return False
        return self._editor_effect("pane.paste_guarded", target, {"text": text},
                                   observation.revision, observation.foreground_process_group_id,
                                   self._deadline(deadline))

    def send_keys_guarded(self, target, keys, *, revision, foreground_process_group_id, deadline=None):
        return self._editor_effect("pane.send_keys_guarded", target, {"keys": list(keys)},
                                   revision, foreground_process_group_id,
                                   self._deadline(deadline))

    def attachment_status(self, target, *, deadline=None):
        deadline = self._deadline(deadline)
        result = self.call("pane.attachment_status", self._guarded_target(target, deadline), deadline=deadline)
        if result.get("type") != "pane_attachment_status" or type(result.get("attached")) is not bool:
            raise HerdrError("HERDR_RESPONSE_INVALID")
        return result["attached"]

    def close_when_detached(self, target, *, deadline=None):
        deadline = self._deadline(deadline)
        result = self.call("pane.close_when_detached", self._guarded_target(target, deadline), deadline=deadline)
        if result.get("type") != "ok":
            raise HerdrError("HERDR_RESPONSE_INVALID")

    def close(self, target, *, deadline=None):
        """Close a target after the caller has applied its ORRERY lifecycle policy."""
        deadline = self._deadline(deadline)
        current = self.refresh(target, deadline=deadline)
        result = self.call("pane.close", {"pane_id": current.pane_id}, deadline=deadline)
        if result.get("type") != "ok":
            raise HerdrError("HERDR_RESPONSE_INVALID")

    def attach_env(self):
        excluded = _HERDR_ENV | {"TMUX", "TMUX_PANE", "AGENT_NAME", "PARENT_AGENT",
                                 "CHILD_REGISTRATION_TOKEN", "AGENTSTACK_RESERVED_IDENTITY"}
        clean = {key: value for key, value in os.environ.items() if key not in excluded}
        return {**clean, "HERDR_SOCKET_PATH": str(self.path)}

    def attach_argv(self, target, *, takeover=False, read_only=False):
        if read_only:
            return self.stream_argv(target, mode="observe", takeover=takeover)
        current = self.refresh(target)
        return [self.binary, "terminal", "attach", current.terminal_id] + (["--takeover"] if takeover else [])

    def stream_argv(self, target, *, mode="observe", cols=120, rows=40, takeover=False):
        if mode not in {"observe", "control"} or takeover and mode != "control":
            raise HerdrError("HERDR_INPUT_INVALID")
        current = self.refresh(target)
        return [self.binary, "terminal", "session", mode, current.terminal_id,
                "--cols", str(cols), "--rows", str(rows)] + (["--takeover"] if takeover else [])

    def launch(self, name, cwd, argv, env=None, *, deadline=None):
        """Launch exact argv in a new workspace without submitting shell input."""
        deadline = self._deadline(deadline)
        directory = Path(cwd)
        if not directory.is_absolute() or not directory.is_dir() or not isinstance(name, str) or not name.strip():
            raise HerdrError("HERDR_LAUNCH_INVALID")
        if (not isinstance(argv, (list, tuple)) or not argv or not argv[0]
                or any(not isinstance(arg, str) or "\0" in arg for arg in argv)):
            raise HerdrError("HERDR_LAUNCH_INVALID")
        environment = {} if env is None else dict(env)
        if any(not isinstance(k, str) or not k or "=" in k or "\0" in k
               or not isinstance(v, str) or "\0" in v for k, v in environment.items()):
            raise HerdrError("HERDR_LAUNCH_INVALID")
        root = {"type": "pane", "cwd": str(directory), "label": name, "command": list(argv),
                "env": {k: v for k, v in environment.items() if k not in _HERDR_ENV}}
        workspace = self.call("workspace.create", {"cwd": str(directory), "label": name},
                              deadline=deadline)
        bootstrap = _validate_pane(_object(workspace, "root_pane"))
        root["env"]["AGENTSTACK_HERDR_WORKSPACE_ID"] = bootstrap["workspace_id"]
        # layout.apply replaces only the newly created bootstrap tab. It is
        # native argv launch, not typing a shell command into a live editor.
        layout = _object(self.call("layout.apply", {"tab_id": bootstrap["tab_id"], "root": root},
                                   deadline=deadline), "layout")
        pane = self.pane(_object(layout, "root").get("pane_id"), deadline=deadline)
        if pane["workspace_id"] != bootstrap["workspace_id"] or pane["terminal_id"] == bootstrap["terminal_id"]:
            raise HerdrError("HERDR_RESPONSE_INVALID")
        # Native placement can appear before the PTY process observation is
        # ready. Poll that exact terminal; a second layout.apply would spawn twice.
        while True:
            try:
                return self._target(pane, expected_pid=None, expected_start=None, deadline=deadline)
            except HerdrError as exc:
                if exc.code != "HERDR_TARGET_UNAVAILABLE":
                    raise
                time.sleep(min(0.025, self._remaining(deadline)))
                pane = self.resolve(pane["terminal_id"], pane_hint=pane["pane_id"], deadline=deadline)

    def _prepare_server_state(self):
        if self.path == default_socket() and not os.environ.get("AGENTSTACK_HERDR_SOCKET"):
            # The installer owns the runtime root. Do not create a whole
            # install by starting the transport from an unconfigured shell.
            try:
                self.path.parent.parent.lstat()
            except FileNotFoundError as exc:
                raise HerdrError("HERDR_STATE_UNAVAILABLE") from exc
        _create_private_directory(self.path.parent)
        state, config, receipt = _server_paths(self.path)
        _create_private_directory(state)
        return state, config, receipt

    def ensure_server(self):
        """Explicitly start one independent Herdr service at this endpoint."""
        import fcntl

        try:
            return self.status()
        except HerdrError as exc:
            if not self._startable(exc):
                raise
        state, config, receipt = self._prepare_server_state()
        with os.fdopen(_private_file(state / "start.lock", os.O_CREAT | os.O_RDWR), "r+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                return self.status()
            except HerdrError as exc:
                if not self._startable(exc):
                    raise
                if exc.code != "HERDR_SERVER_NOT_RUNNING":
                    self._verify_owned_stale_socket(state, receipt)
            return self._start_server(state, config, receipt)

    def _startable(self, exc):
        return self._epoch is None and (
            exc.code == "HERDR_SERVER_NOT_RUNNING"
            or (exc.code == "HERDR_SERVER_UNAVAILABLE" and exc.os_errno == errno.ECONNREFUSED)
        )

    def _verify_owned_stale_socket(self, state, receipt):
        owner = _read_owner(state, receipt)
        pid = owner.get("server_pid")
        birth = owner.get("server_start")
        if (owner.get("status") != "running" or owner.get("socket_path") != str(self.path)
                or owner.get("socket_identity") != list(_socket_identity(self.path))
                or not _integer(pid) or not isinstance(birth, str) or not birth):
            raise HerdrError("HERDR_SERVER_OWNER_UNKNOWN")
        try:
            current = _PROCESS["process_start"](pid, deadline=self._deadline(None))
        except _PROCESS["ClientError"] as exc:
            raise HerdrError("HERDR_OBSERVATION_TIMEOUT") from exc
        if current is None or current == birth:
            raise HerdrError("HERDR_SERVER_OWNER_UNKNOWN")
        # Herdr itself removes stale socket files, and refuses a socket if a
        # process is listening. The old owner also must have ended before
        # giving Herdr that opportunity.

    def _start_server(self, state, config, receipt):
        parent = _private_directory(self.path.parent)
        original_parent = parent.st_dev, parent.st_ino
        try:
            fd = _private_file(config, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
        except FileExistsError:
            os.close(_private_file(config, os.O_RDONLY))
        else:
            with os.fdopen(fd, "w") as handle:
                handle.write("[session]\nresume_agents_on_restore = false\n")
        # A long-running multiplexer must never inherit the project, owner
        # identity, or provider credentials of the first launcher.
        allowed = {"HOME", "LOGNAME", "USER", "SHELL", "PATH", "TMPDIR", "LANG", "LC_ALL",
                   "LC_CTYPE", "TERM", "TZ", "SSH_AUTH_SOCK", "DISPLAY", "WAYLAND_DISPLAY",
                   "XDG_RUNTIME_DIR"}
        environment = {key: value for key, value in os.environ.items() if key in allowed}
        if not any(environment.get(key) for key in ("LC_ALL", "LC_CTYPE", "LANG")):
            environment["LANG"] = "C.UTF-8"
        environment.update(HERDR_CONFIG_PATH=str(config), HERDR_SOCKET_PATH=str(self.path),
                           XDG_CONFIG_HOME=str(state), XDG_STATE_HOME=str(state), XDG_CACHE_HOME=str(state))
        with os.fdopen(_private_file(state / "server.log", os.O_CREAT | os.O_WRONLY | os.O_APPEND), "ab") as log:
            try:
                server = subprocess.Popen([self.binary, "server"], env=environment, cwd=state,
                                          stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                          start_new_session=True, umask=0o077)
            except OSError as exc:
                raise HerdrError("HERDR_SERVER_START_FAILED") from exc
        deadline = self._deadline(None)
        try:
            while self._remaining(deadline):
                if server.poll() is not None:
                    raise HerdrError("HERDR_SERVER_START_FAILED")
                try:
                    status = self.status()
                except HerdrError as exc:
                    permission_pending = (exc.code == "HERDR_SOCKET_UNSAFE" and server.poll() is None
                                          and _owned_socket_permissions_pending(self.path, original_parent))
                    if not permission_pending and exc.code not in {
                        "HERDR_SERVER_NOT_RUNNING", "HERDR_SERVER_UNAVAILABLE",
                    }:
                        raise
                    time.sleep(min(0.025, self._remaining(deadline)))
                    continue
                if server.pid != status["server_pid"]:
                    raise HerdrError("HERDR_SERVER_CHANGED")
                _write_receipt(receipt, status)
                return status
        except BaseException:
            if server.poll() is None:
                server.terminate()
                try:
                    server.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    server.kill()
                    server.wait(timeout=2)
            raise

    def stop_server(self):
        """Stop only a server started by ensure at this exact live generation."""
        state, _, receipt = _server_paths(self.path)
        status = self.status()
        owner = _read_owner(state, receipt)
        if owner != {**status, "socket_identity": list(status["socket_identity"])}:
            raise HerdrError("HERDR_SERVER_OWNER_UNKNOWN")
        deadline = self._deadline(None)
        if self.call("server.stop", deadline=deadline).get("type") != "ok":
            raise HerdrError("HERDR_RESPONSE_INVALID")
        while self._remaining(deadline):
            try:
                identity = self._identity(pinned=False)
            except HerdrError as exc:
                if exc.code == "HERDR_SERVER_NOT_RUNNING":
                    return
                raise
            if identity != status["socket_identity"]:
                raise HerdrError("HERDR_SERVER_CHANGED")
            time.sleep(min(0.025, self._remaining(deadline)))
