"""Persist the watcher handoff before sending bytes to a live editor."""

import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat
import time


class NotificationHandoff:
    def __init__(self, path, identity, key, *, runtime=None):
        self.signal = Path(path)
        self.identity = identity
        self.key = key
        if runtime is None:
            runtime = os.environ.get('AGENTSTACK_RUNTIME_DIR', str(Path.home() / '.agentstack/runtime'))
        self.state = Path(runtime) / 'notify-state.json'

    def current(self):
        try:
            info = self.signal.lstat()
        except FileNotFoundError:
            return False
        return (stat.S_ISREG(info.st_mode)
                and f'{info.st_dev}:{info.st_ino}:{info.st_mtime_ns}:{info.st_size}' == self.identity)

    def claim(self, *, resuming, target_identity=None):
        target_digest = (hashlib.sha256(json.dumps(target_identity, separators=(',', ':')).encode()).hexdigest()
                         if target_identity is not None else None)
        with open(str(self.state) + '.lock', 'a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if not self.current():
                return False
            try:
                state = json.loads(self.state.read_text(encoding='utf-8'))
            except FileNotFoundError:
                state = {}
            if not isinstance(state, dict):
                raise ValueError('invalid watcher state')
            entry = state.setdefault(self.key, {})
            if not isinstance(entry, dict):
                raise ValueError('invalid watcher entry')
            if entry.get('last_result') == 'success' or entry.get('terminal'):
                return False
            if entry.get('editor_handoff_epoch'):
                return resuming and entry.get('editor_handoff_target') == target_digest
            if resuming and target_digest is not None:
                # A matching draft alone cannot prove this watcher wrote it.
                return False
            old_failure = (entry.get('last_result') == 'submit_failed'
                           and entry.get('wait_reason') in {
                               'draft_not_confirmed', 'enter_not_confirmed', 'enter_failed', 'paste_failed',
                           })
            entry['editor_handoff_epoch'] = int(time.time())
            if target_digest is not None:
                entry['editor_handoff_target'] = target_digest
            tmp = self.state.with_suffix('.json.tmp')
            tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding='utf-8')
            tmp.replace(self.state)
            return resuming or not old_failure
