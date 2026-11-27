"""Shared live_target, using only an external endpoint/OS fixture boundary."""
import json
from pathlib import Path
import runpy
import subprocess
import types
import os

import pytest

ROOT=Path(__file__).resolve().parents[2]
HERDR=runpy.run_path(str(ROOT/'bin/lib/runtime_herdr.py'))
CLIENT=runpy.run_path(str(ROOT/'bin/lib/runtime_client.py'))
SPEC=json.loads((ROOT/'tests/fixtures/r2-tb-lifecycle-v3.json').read_text())


@pytest.mark.parametrize('case',SPEC['role_cases'],ids=lambda c:c['id'])
def test_F4_07_shared_reader_separates_runner_and_provider(monkeypatch,case):
    terminal=dict(terminal_id='term_role_fixture',socket_identity=[1,2,3,4],server_pid=300,server_start='server-birth')
    live={'pid':400,'process_start':'provider-birth','terminal':terminal,'session_id':'sdk',
          'launch_id':'launch','receipt_nonce':'nonce'}
    launch={'launch_id':'launch','receipt_nonce':'nonce','terminal_transport':'global-instance',
            'execution':{'runner':{'pid':310,'process_start':'runner-birth'},'outcome':{'state':'pending','returncode':None}}}
    context={'agentstack_home':'/synthetic/client-home','expected_server_instance_id':'fixture-instance',
             'identity':{'name':'Alpha'}}
    calls=[]
    class Peer:
        epoch=((1,2,3,4),300,'server-birth')
        def target(self,terminal_id,*,expected_pid,expected_start,pane_hint=None,deadline=None):
            calls.append((terminal_id,expected_pid,expected_start))
            return types.SimpleNamespace(**terminal,shell_pid=999 if case['id']=='different-pane' else 310)
    peer=Peer()
    def birth(pid,**kw):
        role='runner' if pid==310 else 'provider'
        state=case[role]
        return ('absent' if state=='absent' else 'reused-birth' if state=='reused' else role+'-birth')
    def ps(argv, **kw):
        assert argv[0]=='ps'
        parent=310 if case['valid_parentage'] else 999
        include_uid=any('uid' in str(a) for a in argv)
        uid=(' '+str(os.getuid())) if include_uid else ''
        text='310 1'+uid+' python\n400 '+str(parent)+uid+' claude\n'
        return subprocess.CompletedProcess(argv,0,text,'')
    process_api=HERDR['module_api']('process_observation')
    monkeypatch.setitem(process_api['process_start'].__globals__,'subprocess',types.SimpleNamespace(run=ps))
    api={**CLIENT,'process_start':birth}
    found=HERDR['live_target'](live,context,launch,api=api,transport=peer)
    if case['purpose']=='runtime':
        assert found is not None,'a live provider below a live pane runner is the same launch'
        assert calls==[(terminal['terminal_id'],310,'runner-birth')]
    else:
        assert found is None, 'invalid/ended provider must not become a runtime target'

        assert calls==[],'unproven OS roles may not authorize a terminal target'


def test_live_roles_cannot_replace_the_recorded_runner_in_herdr(monkeypatch):
    terminal=dict(terminal_id='term_role_fixture',socket_identity=[1,2,3,4],
                  server_pid=300,server_start='server-birth')
    live=dict(pid=400,process_start='provider-birth',terminal=terminal,launch_id='launch',receipt_nonce='nonce')
    launch=dict(launch_id='launch',receipt_nonce='nonce',
        execution={'runner':{'pid':310,'process_start':'runner-birth'},'outcome':{'state':'pending','returncode':None}})
    process=HERDR['module_api']('process_observation')
    monkeypatch.setitem(process,'belongs_to',lambda pid,runner,uid,**kw:(pid,runner)==(400,310))
    api={**CLIENT,'process_start':lambda pid,**kw:{310:'runner-birth',400:'provider-birth'}[pid]}
    wrong=types.SimpleNamespace(epoch=((1,2,3,4),300,'server-birth'),
                               target=lambda *args,**kwargs:types.SimpleNamespace(**terminal,shell_pid=999))
    with pytest.raises(HERDR['TargetError'],match='^HERDR_TARGET_CHANGED$'):
        HERDR['live_target'](live,{},launch,api=api,transport=wrong)
