"""CLI end shares the dashboard exit request; never signal the pane runner."""
import contextlib
import os
import signal
import socket
from tempfile import TemporaryDirectory
from pathlib import Path
import runpy
import time
import types

import pytest

ROOT=Path(__file__).resolve().parents[2]
API=runpy.run_path(str(ROOT/'bin/lib/runtime_client.py'))
HERDR=API['runtime_herdr_api']()
TARGET=runpy.run_path(str(ROOT/'bin/lib/runtime_target.py'))


@pytest.mark.parametrize('provider',['claude','codex','gemini'])
@pytest.mark.parametrize('reused',[False,True])
def test_actual_target_end_uses_existing_provider_exit_request(monkeypatch,provider,reused):
    effects=[];starts={'value':'birth'}
    tty=socket.socket(socket.AF_UNIX)
    with TemporaryDirectory(prefix='r2-end-',dir='/tmp') as private:
        try:
            path=Path(private).resolve()/'herdr.sock'
            tty.bind(str(path));path.chmod(0o600)
            directory,sock=path.parent.stat(),path.stat()
            terminal=types.SimpleNamespace(terminal_id='term_end_fixture',pane_id='w1:p1',workspace_id='w1',tab_id='w1:t1',
                pid=400,shell_pid=400,process_start='birth',server_pid=300,server_start='server-birth',
                socket_identity=(directory.st_dev,directory.st_ino,sock.st_dev,sock.st_ino))
            class Channel:
                draft=''
                revision=1
                epoch=(terminal.socket_identity,terminal.server_pid,terminal.server_start)
                def target(self,*args,**kwargs):return terminal
                def refresh(self,actual,*,deadline=None):
                    assert actual is terminal
                    return actual
                def read(self,*args,**kwargs):return '❯\nctx: 14% used'
                def editor_snapshot(self,actual):
                    assert actual is terminal
                    border='─'*14
                    prefix='› ' if provider=='codex' else '❯ '
                    return types.SimpleNamespace(lines=[border,prefix+self.draft,border],cursor_y=1,
                        cursor_x=len(prefix+self.draft),bracketed_paste=True,copy_mode=False,
                        foreground_command=provider,foreground_process_group_id=400,revision=self.revision)
                def paste_if_bracketed(self,actual,text,observation,**kwargs):
                    assert actual is terminal and observation.bracketed_paste and observation.revision==self.revision==1
                    effects.append(('paste',text));self.draft=text;self.revision+=1
                    return True
                def send_keys_guarded(self,actual,keys,*,revision,foreground_process_group_id,**kwargs):
                    assert actual is terminal and revision==self.revision==2
                    assert foreground_process_group_id==400 and self.draft=='/exit'
                    effects.append(('keys',tuple(keys)));self.draft='';self.revision+=1
                    return True
            channel=Channel();channel.path=path
            obj=object.__new__(TARGET['Targets'])
            obj.deadline=time.monotonic()+5;obj.observations=types.SimpleNamespace(deadline=obj.deadline)
            binding={'expected_server_instance_id':'fixture','candidate_generation':'generation','authority_epoch':'epoch'}
            obj.operator=types.SimpleNamespace(binding=binding)
            client=types.SimpleNamespace(operation_mutex=contextlib.nullcontext)
            obj.api={**API,'RuntimeClient':lambda *a:client,'process_start':lambda *a,**kw:starts['value']}
            obj.herdr={**HERDR,'compact_readiness':lambda *a:{'state':'idle','input_empty':True,'context_used_percent':14},
                       'compact_refusal':lambda *a:None}
            modules=HERDR['module_api']
            obj.herdr['module_api']=lambda name: {'unproven_app':lambda *a:False} if name=='runtime_observation' else modules(name)
            monkeypatch.setitem(HERDR['live_target'].__globals__,'client',lambda *args,**kwargs:channel)
            value={'launch':dict(provider=provider,launch_id='launch',receipt_nonce='nonce',terminal_transport='global-instance'),
                   'context':{},'child':{},'lives':[dict(pid=400,process_start='birth',terminal=HERDR['terminal_ref'](terminal),
                                                        launch_id='launch',receipt_nonce='nonce')]}
            obj.snapshot=lambda *a,**kw:(path.parent,value,'a'*64,dict(agent_id=2,name='Beta',credential_generation=1,retired_at=None))
            obj.principal=lambda *a,**kw:(dict(kind='parent',uid=501,agent_id=1),'b'*64)
            original=TARGET['Targets'].end
            def before_effect(*args,**kw):
                if reused:starts['value']='reused-birth'
                return original(obj,*args,**kw)
            monkeypatch.setattr(obj,'end',before_effect)
            scope=original.__globals__;os_module=scope['os']
            monkeypatch.setitem(scope,'os',types.SimpleNamespace(
                **{**vars(os_module),'kill':lambda pid,sig:effects.append(('signal',pid,int(sig)))}))
            expected=obj.resolve(2)['state_sha256']
            with pytest.raises(HERDR['TargetError']) as refused:
                obj.execute('end',2,expected=expected)
            if reused:
                assert effects==[]
            else:
                assert str(refused.value)=='HERDR_OPERATION_OUTCOME_UNKNOWN'
                if provider=='gemini':
                    assert effects==[('signal',400,2)]
                else:
                    assert effects==[('paste','/exit'),('keys',('enter',))]
        finally:
            tty.close()


@pytest.mark.parametrize('start,expected',[(90,400),(400,400),(310,None)])
def test_sdk_parent_reader_stops_below_runner_and_before_launcher(monkeypatch,start,expected):
    scope=API['provider_ancestor'].__globals__;module_os=scope['os']
    monkeypatch.setitem(scope,'os',types.SimpleNamespace(**{**vars(module_os),'getppid':lambda:start}))
    table={90:'400 /bin/sh',400:'500 /fixture/native-python',500:'310 /fixture/launcher-python',310:'1 python'}
    def ps(args,**kw):
        return types.SimpleNamespace(returncode=0,stdout=table[int(args[2])])
    monkeypatch.setitem(scope,'subprocess',types.SimpleNamespace(run=ps))
    assert API['provider_ancestor'](runner_pid=310)==expected


@pytest.mark.parametrize('probe',['absent','active','denied','changed'])
def test_creation_replaces_only_a_proven_stale_socket(monkeypatch,probe):
    from _herdr_fixture import HerdrClient,HerdrError,running_herdr

    if probe in ('absent','changed'):
        with TemporaryDirectory(prefix='r2-start-',dir='/tmp') as path:
            root=Path(path).resolve();endpoint=root/'herdr.sock'
            monkeypatch.setenv('HOME',str(root))
            first=HerdrClient(endpoint)
            before=first.ensure_server()
            # Kill only the server just launched in this isolated, owned fixture.
            assert first.status()==before and endpoint.is_socket()
            os.kill(before['server_pid'],signal.SIGKILL)
            os.waitpid(before['server_pid'],0)
            assert endpoint.is_socket(),'verify that the terminated server really left a stale endpoint'
            replacement=HerdrClient(endpoint)
            after=replacement.ensure_server()
            try:
                assert after['server_pid']!=before['server_pid']
                assert replacement.epoch!=first.epoch
                if probe=='changed':
                    with pytest.raises(HerdrError,match='^HERDR_SERVER_CHANGED$'):
                        first.ensure_server()
                    assert replacement.status()==after
            finally:
                replacement.stop_server()
        return

    with running_herdr() as (_,owner):
        before=owner.status()
        other=HerdrClient(owner.path)
        if probe=='active':
            assert other.ensure_server()==before
        elif probe=='denied':
            owner.path.chmod(0o666)
            try:
                with pytest.raises(HerdrError,match='^HERDR_SOCKET_UNSAFE$'):
                    other.ensure_server()
            finally:
                owner.path.chmod(0o600)
        assert owner.status()==before,'launch admission may not replace a running Herdr server'
