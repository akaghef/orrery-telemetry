"""Actual terminal clients keep the original authority when their observation changes."""
from pathlib import Path
import subprocess
import sys

import pytest

from _herdr_fixture import running_herdr
from test_runtime_target_http import target, server

ROOT = Path(__file__).resolve().parents[1]


def test_attach_to_an_absent_endpoint_does_not_create_a_server():
    with running_herdr() as (root, client):
        target = client.launch('Fixture', root, ['/bin/sleep', '60'])
        absent = root / 'missing' / 'herdr.sock'
        result = subprocess.run(
            [sys.executable, str(ROOT / 'bin/agentstack-herdr'), '--socket', str(absent),
             'attach', target.terminal_id, '--expected-pid', str(target.pid),
             '--expected-start', target.process_start, '--server-pid', str(target.server_pid),
             '--server-start', target.server_start],
            capture_output=True, text=True, timeout=5,
        )
        assert (result.returncode, result.stdout, result.stderr.strip()) == (2, '', 'HERDR_SERVER_NOT_RUNNING')
        assert not absent.parent.exists()
        assert client.target(target.terminal_id).pid == target.pid


@pytest.mark.parametrize('changed', [False, True])
def test_capture_rechecks_pid_start_after_reading_returned_text(target, monkeypatch, changed):
    from test_runtime_target_http import HERDR, mutable_capture

    state={'start':target['terminal'].process_start,'captures':0}
    observed=[]
    def process_start(*_args, **_kwargs):
        observed.append(state['start'])
        return state['start']

    def capture():
        state['captures']+=1
        if state['captures']==3:
            if changed:
                state['start']='replacement-start'
            return 'LATEST TEXT\n❯\nctx: 14% used'
        return '❯\nctx: 14% used'

    mutable_capture(monkeypatch,target,capture)
    resolver=target['targets']
    resolver.api['process_start']=process_start
    if changed:
        with pytest.raises(HERDR['TargetError'],match='^HERDR_TARGET_CHANGED$'):
            resolver.execute('capture',2,operator=True,lines=40)
        assert observed[-1]=='replacement-start'
    else:
        result,schema=resolver.execute('capture',2,operator=True,lines=40)
        assert schema=='capture.success'
        assert result['capture']['text']=='LATEST TEXT\n❯\nctx: 14% used'
        assert result['target']['process_start']==state['start']
    assert state['captures']==3
