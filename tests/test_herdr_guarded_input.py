"""Verify the guarded operations through the actual patched Herdr server and PTY."""

import json
from pathlib import Path
import select
import subprocess
import sys

import pytest

from _herdr_fixture import HerdrError, running_herdr, wait_until


LIBRARY = Path(__file__).resolve().parents[1] / 'bin/lib'
sys.path.insert(0, str(LIBRARY))
from pane_submission import HerdrEditor, submit_terminal


EDITOR = r'''
import json
import os
from pathlib import Path
import sys
import tty

events = Path(sys.argv[1])
tty.setraw(0)
enabled = True
draft = b''

def draw():
    line = '─'*56
    mode = '\x1b[?2004h' if enabled else '\x1b[?2004l'
    text = (mode + '\x1b[2J\x1b[H' + line + '\r\n❯ ' + draft.decode()
            + '\r\n' + line + '\r\n' + ('enabled' if enabled else 'disabled')
            + '\x1b[2;' + str(3+len(draft)) + 'H')
    os.write(1, text.encode())

def record(event, value):
    with events.open('a') as output:
        output.write(json.dumps([event, value]) + '\n')

draw()
while True:
    key = os.read(0, 1)
    if key == b'\x14':
        enabled = not enabled
        record('mode', enabled)
        draw()
    elif key == b'\x1b':
        start = key
        while len(start) < 6:
            start += os.read(0, 1)
        assert start == b'\x1b[200~'
        payload = b''
        while not payload.endswith(b'\x1b[201~'):
            payload += os.read(0, 1)
        draft = payload[:-6]
        record('paste', draft.decode())
        draw()
    elif key == b'\r':
        record('submitted', draft.decode())
        draft = b''
        draw()
    else:
        record('raw', key.hex())
'''


def test_guarded_paste_writes_nothing_after_mode_changes_and_submits_once(tmp_path):
    editor_script = tmp_path / 'editor.py'
    editor_script.write_text(EDITOR)
    received = tmp_path / 'received.jsonl'
    with running_herdr() as (root, client):
        assert all(client.terminal_capabilities().values())
        target = client.launch('Guarded editor', root, [sys.executable, str(editor_script), str(received)])
        wait_until(lambda: 'enabled' in client.read(target))
        before = client.editor_snapshot(target)
        assert before.bracketed_paste and (before.cursor_y, before.cursor_x) == (1, 2)

        client.send_input(target, keys=('ctrl+t',))
        wait_until(lambda: 'disabled' in client.read(target))
        disabled = client.editor_snapshot(target)
        assert not disabled.bracketed_paste
        assert not client.paste_if_bracketed(target, 'this must never be sent', before)
        assert [json.loads(line) for line in received.read_text().splitlines()] == [['mode', False]]

        client.send_input(target, keys=('ctrl+t',))
        wait_until(lambda: 'enabled' in client.read(target))
        guard = lambda: client.refresh(target).terminal_id == target.terminal_id
        editor = HerdrEditor(client, target, admit=guard)
        notice = 'ORRERY Mail notification: fixture'
        reasons = []
        assert submit_terminal(editor, guard, notice, on_wait=reasons.append) == 'accepted', reasons
        assert [json.loads(line) for line in received.read_text().splitlines()] == [
            ['mode', False], ['mode', True], ['paste', notice], ['submitted', notice],
        ]


def test_attached_terminal_cannot_be_closed_until_observer_leaves():
    with running_herdr() as (root, client):
        target = client.launch('Close fixture', root, ['/bin/sleep', '60'])
        assert not client.attachment_status(target)
        attach = subprocess.Popen(client.stream_argv(target), env=client.attach_env(),
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            assert select.select([attach.stdout], [], [], 5)[0]
            assert json.loads(attach.stdout.readline())['type'] == 'terminal.frame'
            assert client.attachment_status(target)
            with pytest.raises(HerdrError) as denied:
                client.close_when_detached(target)
            assert denied.value.remote_code == 'pane_attached'
            assert client.refresh(target).pid == target.pid
        finally:
            attach.terminate()
            attach.communicate(timeout=5)
        wait_until(lambda: not client.attachment_status(target))
        client.close_when_detached(target)
        with pytest.raises(HerdrError, match='HERDR_TARGET_UNAVAILABLE'):
            client.refresh(target)
