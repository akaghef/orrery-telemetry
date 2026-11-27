"""Minimal terminal prompt for tests that exercise real Herdr input."""

import json
import os
from pathlib import Path
import sys


def editor(received, *, framed=False, provider="claude", record_events=False):
    import tty

    begin, end = b'\x1b[200~', b'\x1b[201~'
    prompt = b'\x1b[2J\x1b[H' + '❯ '.encode()
    tty.setraw(0)

    def record(value):
        with received.open('a', encoding='utf-8') as output:
            output.write(json.dumps(value) + '\n')

    def render(draft=''):
        if provider == 'codex':
            screen=f'\x1b[2J\x1b[H› {draft}\r\ngpt-fixture default · Context 86% left'
            os.write(1,(screen+f'\x1b[1;{len(draft)+3}H').encode())
        elif framed:
            border='──────────────'
            screen=f'\x1b[2J\x1b[H{border}\r\n❯ {draft}\r\n{border}\r\nctx: 14% used'
            os.write(1,(screen+f'\x1b[2;{len(draft)+3}H').encode())
        elif draft:
            os.write(1,draft.replace('\n','\r\n').encode())
        else:
            os.write(1,prompt)
    os.write(1,b'\x1b[?2004h')
    render()
    while True:
        raw = bytearray()
        while end not in raw:
            chunk = os.read(0, 4096)
            if not chunk:
                return
            raw.extend(chunk)
        pasted, _, early = raw.partition(end)
        assert pasted.startswith(begin) and not early, 'Enter must wait for the visible draft'
        text = pasted[len(begin):].decode()
        if record_events:
            record(['paste', text])
        render(text)
        assert os.read(0, 1) == b'\r', 'Expected Enter after the completed paste'
        record(['submitted', text] if record_events else text)
        render()


if __name__ == '__main__':
    editor(Path(sys.argv[1]),framed=sys.argv[2:]==['--framed'])
