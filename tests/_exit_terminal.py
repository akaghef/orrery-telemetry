"""Synthetic terminal observations for the actual exit submission protocol."""
import os
from pathlib import Path
from types import SimpleNamespace


class ExitTerminal:
    def __init__(self, monkeypatch, server, name, *, editor="codex", pane_command=None,
                 screen=None, after_paste=None, after_interrupt=None, created=17, pid=19):
        self.name = name
        self.editor = editor
        self.pane_command = pane_command or editor
        self.input = ""
        self.screen = screen
        self.after_paste = after_paste
        self.after_interrupt = after_interrupt
        self.created = created
        self.pid = pid
        self.mutations = []
        self.probes = []
        self.revision = 1
        self.path = Path("/tmp/synthetic-herdr")
        self.target = SimpleNamespace(terminal_id="term_exit_fixture", pane_id="p_exit_fixture",
                                      pid=400, process_start="process start", server_pid=pid,
                                      server_start="server start", socket_identity=(1, 2, 3, 4))
        self.state = {
            **server.terminal_sessions().get(name, {}),
            "session_id": self.target.terminal_id, "created": created, "server_pid": pid,
            "identity_pid": self.target.pid, "process_start": self.target.process_start,
            "cmd": self.pane_command, "environment": {},
        }
        submission = server.herdr_state._import_runtime("pane_submission")
        monkeypatch.setattr(submission, "try_lock", lambda _: os.open(os.devnull, os.O_RDONLY))
        monkeypatch.setattr(server, "_has_session", lambda value: value == name)
        monkeypatch.setattr(server, "terminal_sessions", lambda: {name: self.state})
        monkeypatch.setattr(server, "_terminal_target", self.lookup)
        monkeypatch.setattr(server, "_current_terminal_identity", self.identity)
        monkeypatch.setattr(server.herdr_state, "client", lambda **kwargs: self)

    def lookup(self, name, herdr=None, *, terminal_id=None, **kwargs):
        self.probes.append((name, terminal_id))
        assert name == self.name
        assert terminal_id is None or terminal_id == self.target.terminal_id
        return self.target

    def identity(self, name):
        assert name == self.name
        return f"{self.target.terminal_id}|{self.created}|{self.target.pid}"

    def render(self):
        if self.screen is not None:
            return self.screen
        draft = self.input
        border = "─" * 44
        if self.editor == "agy":
            return f"{border}\n> {draft}\n{border}\nauto · Gemini 4 Neon · high\n", 1, 2 + len(draft)
        if self.editor == "claude":
            return f"{border}\n❯ {draft}\n{border}\n", 1, 2 + len(draft)
        if self.editor == "dsh":
            return f"  ╭{border}╮\n  ⌸ ❯ {draft}\n  ╰{border}╯\n", 1, 6 + len(draft)
        if self.editor == "hermes":
            return f"☤ Hermes\n{border}\nHermes ❯ {draft}\n{border}\n", 2, 9 + len(draft)
        return f"› {draft}\n? for shortcuts\n", 0, 2 + len(draft)

    def editor_snapshot(self, target):
        assert target is self.target
        screen, row, col = self.render()
        return SimpleNamespace(lines=screen.splitlines(), cursor_y=row, cursor_x=col,
                               foreground_command=self.pane_command, copy_mode=False,
                               bracketed_paste=True, revision=self.revision,
                               foreground_process_group_id=self.target.pid)

    def paste_if_bracketed(self, target, text, observation):
        assert target is self.target and observation.revision == self.revision
        self.revision += 1
        self.input = text
        self.screen = self.after_paste
        self.mutations.append(("paste", text))
        return True

    def send_keys_guarded(self, target, keys, *, revision, foreground_process_group_id):
        assert target is self.target and revision == self.revision
        assert foreground_process_group_id == target.pid
        self.revision += 1
        key, = keys
        self.mutations.append(("key", key))
        if key == "enter":
            self.input = ""
        elif key in {"ctrl+c", "esc"}:
            self.screen = self.after_interrupt
        else:
            raise AssertionError(key)
        return True
