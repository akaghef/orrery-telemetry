"""Scripted editor unit cases and real Herdr/PTY integration fixtures."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import runpy
import shlex
import subprocess
import sys
from types import SimpleNamespace
import time
from uuid import uuid4

import pytest

from agentstack_mail import fresh_delivery as delivery
from agentstack_mail import fresh_notifications as notifications
from agentstack_mail.fresh_client import FreshBoundClient
from agentstack_mail.fresh_launch import identity, layout
from agentstack_mail.fresh_runtime import _write_private
from agentstack_mail.storage_origin_contract import B1Error, canonical
from test_fresh_guard import live
from test_fresh_launch import CODEX_APP_SERVER, prepare
from test_fresh_mail import send_args, snapshot
from test_fresh_notifications import rows, running
from test_fresh_proxy import environment

ROOT = Path(__file__).resolve().parents[3]
WATCHER = ROOT/'hooks/watch_agent_mail_signals.sh'


async def prepared_route(client, tmp_path, monkeypatch):
    event = running(client, tmp_path, monkeypatch)
    from agentstack_mail.fresh_launch import record_session
    await record_session(client, event)
    base = layout(client);launch_id = json.loads((base/'current.json').read_text())['launch_id']
    run = base/'runs'/launch_id
    value = dict(kind=delivery.ROUTE_KIND,context_digest=client.context_digest,
        launch_id=launch_id,socket_path='/private/tmp/fixture-only.sock',socket_identity=[7,8,11,22],server_pid=90,server_start='server-birth',
        terminal_id='term-fixture',pane=dict(pid=100),pane_process_start='pane-birth',
        runner=dict(pid=101,process_start='runner-birth'),provider=dict(pid=102,process_start='provider-birth'),
        **identity(client))
    _write_private(run/delivery.ROUTE_FILE,value)
    return run,value


def mocked_os(monkeypatch, *, phase=None, change=None, screen='❯ '):
    commands=[]
    api=runpy.run_path(str(ROOT/'bin/lib/runtime_delivery.py'))
    class Refused(RuntimeError):pass
    class Target(SimpleNamespace):
        def as_dict(self):
            return vars(self).copy()
    class Transport:
        epoch=((7,8,11,22),90,'server-birth')
        def __init__(self,path):self.path=Path(path)
        def status(self, **kwargs):
            return dict(status='running')
        def call(self,method,**kwargs):
            assert method=='ping'
        def target(self,terminal_id,*,expected_pid=None,expected_start=None,**kwargs):
            if (terminal_id,expected_pid,expected_start)!=('term-fixture',100,'pane-birth'):
                raise Refused()
            return Target(terminal_id=terminal_id,pane_id='w1:p2',workspace_id='w1',tab_id='w1:t1',
                pid=100,process_start='pane-birth',shell_pid=100,shell_start='pane-birth',
                server_pid=90,server_start='server-birth',socket_identity=self.epoch[0])
        def read(self,target,**kwargs):
            commands.append((('read',),kwargs))
            return screen
        def attach_argv(self,target):
            commands.append((('attach',target.terminal_id),{}))
            return ['/fixture/herdr','terminal','attach',target.terminal_id]
        def attach_env(self):
            return {'HERDR_SOCKET_PATH':str(self.path)}
        def launch(self,name,cwd,argv,*,env):
            commands.append((('launch',name,cwd,argv),{'env':env}))

    shared=runpy.run_path(str(ROOT/'bin/lib/pane_submission.py'))
    submit=shared['submit_terminal']
    frame=shared['Frame']
    # This is a staged unit fixture. Herdr byte transmission and provider
    # rendering are independent integration checks.
    monkeypatch.setitem(submit.__globals__,'try_lock',lambda _:os.open(os.devnull,os.O_RDWR))
    class Editor:
        def __init__(self,transport,target,*,admit):
            self.draft=''
        def capture(self):
            return frame(Path('/private/tmp/fixture-only.sock'),90,'w1:p2',100,self.draft,
                False,bracketed=True,foreground_command='claude',editor='claude')
        def prepare(self,text):
            commands.append((('prepare',),{}))
            if change:change()
            return phase!='prepare'
        def paste(self,text):
            commands.append((('paste',),{}))
            if phase=='paste':return False
            self.draft=text
            return True
        def press_key(self,key):
            commands.append(((key,),{}))
            if phase=='enter':return False
            self.draft=''
            return True
        def discard(self):
            pass
    monkeypatch.setattr(delivery,'submission',lambda root:{'HerdrEditor':Editor,'submit_terminal':submit})
    processes=dict(process_start=lambda pid,**kw:{100:'pane-birth',101:'runner-birth',102:'provider-birth'}.get(pid),
                   belongs_to=lambda child,parent,uid,**kw:(child,parent) in {(101,100),(102,101)})
    processes['process_snapshot']=lambda **kw:{100:(1,os.getuid(),'pane-birth'),101:(100,os.getuid(),'runner-birth'),102:(101,os.getuid(),'provider-birth')}
    processes['snapshot_belongs_to']=runpy.run_path(str(ROOT/'bin/lib/process_observation.py'))['snapshot_belongs_to']
    transport=dict(HerdrClient=Transport,default_socket=lambda:Path('/private/tmp/legacy-only.sock'))
    monkeypatch.setattr(delivery,'helpers',lambda root:(transport,processes,api))
    return commands,transport,processes



@pytest.mark.parametrize('explicit',[False,True])
def test_fresh_terminal_refuses_legacy_endpoint_before_opening(tmp_path,monkeypatch,explicit):
    home=tmp_path/'install'
    monkeypatch.setenv('AGENTSTACK_HOME',str(home))
    monkeypatch.delenv('AGENTSTACK_RUNTIME_DIR',raising=False)
    if explicit:
        socket=tmp_path/'legacy.sock'
        monkeypatch.setenv('AGENTSTACK_HERDR_SOCKET',str(socket))
    else:
        monkeypatch.delenv('AGENTSTACK_HERDR_SOCKET',raising=False)
        socket=home/'runtime/herdr/herdr.sock'
    with pytest.raises(B1Error,match='FRESH_LEGACY_TERMINAL_REFUSED'):
        delivery.terminal_client(ROOT,socket)


def test_process_snapshot_checks_births_and_same_uid_ancestry(monkeypatch):
    api = runpy.run_path(str(ROOT/'bin/lib/process_observation.py'))
    observe = api['process_snapshot']
    uid = os.getuid()
    output = f'100 1 {uid} Mon Oct 26 10:00:00 2026\n101 100 {uid} Mon Oct 26 10:00:01 2026\n102 101 {uid} Mon Oct 26 10:00:02 2026\n'
    monkeypatch.setitem(observe.__globals__, 'subprocess', type('Fake', (), {
        'run': staticmethod(lambda *a, **k: subprocess.CompletedProcess(a, 0, output, '')),
        'TimeoutExpired': subprocess.TimeoutExpired,
    }))
    rows = observe()
    assert rows[102][2] == 'Mon Oct 26 10:00:02 2026'
    assert api['snapshot_belongs_to'](rows, 102, 100, uid)
    assert not api['snapshot_belongs_to'](rows, 102, 100, uid + 1)
    assert not api['snapshot_belongs_to'](rows, 102, 999, uid)
    output += 'malformed process row\n'
    assert observe() is None


def test_changed_birth_between_observations_refuses_target(tmp_path, monkeypatch):
    async def run():
        async with live(tmp_path) as (runtime, people, client, _):
            await prepared_route(client, tmp_path, monkeypatch)
            _, _, processes = mocked_os(monkeypatch)
            original = processes['process_snapshot']
            calls = []
            def changed():
                calls.append(True)
                rows = original()
                if len(calls) >= 2:
                    rows[102] = (101, os.getuid(), 'replacement-birth')
                return rows
            processes['process_snapshot'] = changed
            with pytest.raises(B1Error, match='FRESH_TERMINAL_TARGET_CHANGED'):
                delivery.target(client, ROOT)
            assert len(calls) == 2
    asyncio.run(run())


def test_mocked_os_delivery_completes_only_after_submit_and_does_not_set_read_ack(tmp_path,monkeypatch):
    async def run():
        async with live(tmp_path) as (runtime,people,client,_):
            await prepared_route(client,tmp_path,monkeypatch)
            commands,_,_=mocked_os(monkeypatch,screen='✳ Working…\n❯ ')
            sent=await runtime.core.write_message('send',**send_args(runtime,people,
                auth=people[1]['auth'],recipients=[{'target_name':'Alpha'}]))
            assert (await delivery.deliver(client,ROOT))['completed']==1
            names=[args[0] for args,kw in commands]
            assert names.index('prepare')<names.index('paste')<names.index('enter')
            assert await delivery.deliver(client,ROOT)==dict(status='ok',completed=0)
            facts,pairs=await rows(runtime)
            assert facts[0]['completed_ts'] and pairs==[(sent['message_id'],people[0]['agent_id'],None,None)]
    asyncio.run(run())


@pytest.mark.parametrize('admission', ['idle','work','not-ready','busy','disabled'])
def test_resume_keeps_pending_for_normal_watch_once_admission_and_wake(tmp_path, monkeypatch, admission):
    async def run():
        async with live(tmp_path) as (runtime,people,client,_):
            monkeypatch.delenv('AGENTSTACK_MAIL_DISABLED', raising=False)
            run_path,_ = await prepared_route(client,tmp_path,monkeypatch)
            receipt = json.loads((run_path/'session.json').read_text())
            event = dict(hook_event_name='SessionStart',source='resume',
                session_id=receipt['native_session_id'],transcript_path=receipt['transcript_path'])
            screen = '$ ' if admission == 'not-ready' else ('✳ Working…\n❯ ' if admission == 'work' else '❯ ')
            commands,_,_ = mocked_os(monkeypatch,screen=screen)
            sent = await runtime.core.write_message('send',**send_args(runtime,people,
                auth=people[1]['auth'],recipients=[{'target_name':'Alpha'}],subject='resume-to-watcher'))
            from io import StringIO
            output = StringIO();before = await rows(runtime)
            saved = (run_path/'session.json').read_bytes()
            await notifications.hook(client,event,ROOT,output=output)
            assert output.getvalue() == '' and commands == [] and await rows(runtime) == before
            assert (run_path/'session.json').read_bytes() == saved
            if admission == 'busy':
                with notifications.consumer_lock(client) as acquired:
                    assert acquired
                    result = await delivery.watch_once(runtime.root/'config.json',ROOT)
            else:
                if admission == 'disabled':monkeypatch.setenv('AGENTSTACK_MAIL_DISABLED','1')
                result = await delivery.watch_once(runtime.root/'config.json',ROOT)
            aid = people[0]['agent_id']
            if admission in {'idle','work'}:
                assert result == dict(ok=True,routes=[dict(status='ok',completed=1,mail_agent_id=aid)])
                names = [args[0] for args,_ in commands]
                assert names.index('prepare') < names.index('paste') < names.index('enter')
                assert sum(name == 'enter' for name in names) == 1
                again = await delivery.watch_once(runtime.root/'config.json',ROOT)
                assert again == dict(ok=True,routes=[dict(status='ok',completed=0,mail_agent_id=aid)])
                assert sum(args[0] == 'enter' for args,_ in commands) == 1
                facts,pairs = await rows(runtime)
                assert facts[0]['completed_ts'] and pairs == [(sent['message_id'],aid,None,None)]
            else:
                if admission == 'not-ready':
                    assert result == dict(ok=False,routes=[dict(mail_agent_id=aid,reason='FRESH_TERMINAL_TARGET_NOT_READY')])
                else:
                    assert result == dict(ok=True,routes=[dict(status=admission,completed=0,mail_agent_id=aid)])
                assert await rows(runtime) == before
                assert not any(args[0] in {'prepare','paste','enter'} for args,_ in commands)
                assert (runtime.root/'signals/agents'/str(aid)/(str(sent['message_id'])+'.signal')).is_file()
    asyncio.run(run())


@pytest.mark.parametrize('order', ['post-first','watcher-first'])
def test_resume_post_and_normal_watcher_share_one_notification_handoff(tmp_path, monkeypatch, order):
    async def run():
        async with live(tmp_path) as (runtime,people,client,_):
            monkeypatch.delenv('AGENTSTACK_MAIL_DISABLED', raising=False)
            run_path,_ = await prepared_route(client,tmp_path,monkeypatch)
            receipt = json.loads((run_path/'session.json').read_text())
            event = dict(hook_event_name='SessionStart',source='resume',
                session_id=receipt['native_session_id'],transcript_path=receipt['transcript_path'])
            commands,_,_ = mocked_os(monkeypatch)
            await runtime.core.write_message('send',**send_args(runtime,people,
                auth=people[1]['auth'],recipients=[{'target_name':'Alpha'}]))
            from io import StringIO
            resumed,post = StringIO(),StringIO()
            callbacks = [notifications.hook(client,dict(event,hook_event_name='PostToolUse'),ROOT,output=post),
                delivery.watch_once(runtime.root/'config.json',ROOT)]
            if order == 'watcher-first':callbacks.reverse()
            await asyncio.gather(notifications.hook(client,event,ROOT,output=resumed),*callbacks)
            assert resumed.getvalue() == ''
            assert int(bool(post.getvalue())) + sum(args[0] == 'enter' for args,_ in commands) == 1
            facts,pairs = await rows(runtime)
            assert facts[0]['completed_ts'] and pairs[0][2:] == (None,None)
            again = await delivery.watch_once(runtime.root/'config.json',ROOT)
            assert again['routes'] == [dict(status='ok',completed=0,mail_agent_id=people[0]['agent_id'])]
            assert int(bool(post.getvalue())) + sum(args[0] == 'enter' for args,_ in commands) == 1
    asyncio.run(run())


@pytest.mark.parametrize('phase',['prepare','paste','enter'])
def test_mocked_os_external_failure_keeps_pending_and_retries_wait_for_existing_policy(tmp_path,monkeypatch,phase):
    async def run():
        async with live(tmp_path) as (runtime,people,client,_):
            await prepared_route(client,tmp_path,monkeypatch)
            commands,_,_=mocked_os(monkeypatch,phase=phase)
            await runtime.core.write_message('send',**send_args(runtime,people,
                auth=people[1]['auth'],recipients=[{'target_name':'Alpha'}]))
            with pytest.raises(B1Error):await delivery.deliver(client,ROOT)
            facts,pairs=await rows(runtime)
            assert facts[0]['completed_ts'] is None and pairs[0][2:]==(None,None)
            before=len([row for row in commands if row[0][0]=='prepare'])
            if phase=='prepare':
                with pytest.raises(B1Error):await delivery.deliver(client,ROOT)
                assert len([row for row in commands if row[0][0]=='prepare'])==before+1
                assert not any(row[0][0]=='paste' for row in commands)
            else:
                assert (await delivery.deliver(client,ROOT))['completed']==0
                assert len([row for row in commands if row[0][0]=='prepare'])==before
    asyncio.run(run())


@pytest.mark.parametrize('damage',['I','A','g','native','provider-birth','pane-birth','pane','socket','ended','bare-shell'])
def test_mocked_os_changed_proof_never_hands_off_or_consumes(tmp_path,monkeypatch,damage):
    async def run():
        async with live(tmp_path) as (runtime,people,client,_):
            run_path,original=await prepared_route(client,tmp_path,monkeypatch)
            commands,tmux,processes=mocked_os(monkeypatch,screen='$ ' if damage=='bare-shell' else '❯ ')
            await runtime.core.write_message('send',**send_args(runtime,people,
                auth=people[1]['auth'],recipients=[{'target_name':'Alpha'}]))
            row=dict(original)
            if damage in {'I','A','g'}:
                key={'I':'mail_instance_id','A':'mail_agent_id','g':'credential_generation'}[damage]
                row[key]='foreign' if damage=='I' else 999
            elif damage=='native':
                p=run_path/'session.json';v=json.loads(p.read_text());v['native_session_id']=str(uuid4());p.write_text(canonical(v))
            elif damage=='provider-birth':row['provider']=dict(row['provider'],process_start='other')
            elif damage=='pane-birth':row['pane_process_start']='other'
            elif damage=='pane':row['terminal_id']='term-replacement'
            elif damage=='socket':row['socket_identity']=[99,99]
            elif damage=='ended':_write_private(run_path/'ended.json',dict(exit_code=0,launch_id=original['launch_id']))
            (run_path/delivery.ROUTE_FILE).write_text(canonical(row))
            before=await snapshot(runtime)
            with pytest.raises(B1Error):await delivery.deliver(client,ROOT)
            assert not any(args[0] in {'prepare','paste','enter'} for args,kw in commands)
            assert await snapshot(runtime)==before
    asyncio.run(run())


def test_mocked_os_changed_target_after_load_never_pastes(tmp_path,monkeypatch):
    async def run():
        async with live(tmp_path) as (runtime,people,client,_):
            run_path,original=await prepared_route(client,tmp_path,monkeypatch)
            def change():
                p=run_path/delivery.ROUTE_FILE;v=json.loads(p.read_text());v['terminal_id']='term-replacement';p.write_text(canonical(v))
            commands,_,_=mocked_os(monkeypatch,change=change)
            await runtime.core.write_message('send',**send_args(runtime,people,
                auth=people[1]['auth'],recipients=[{'target_name':'Alpha'}]))
            with pytest.raises(B1Error):await delivery.deliver(client,ROOT)
            assert not any(args[0] in {'paste','enter'} for args,kw in commands)
            assert (await rows(runtime))[0][0]['completed_ts'] is None
    asyncio.run(run())


def test_mocked_os_two_active_contexts_for_same_owner_do_not_choose_one(tmp_path,monkeypatch):
    async def run():
        async with live(tmp_path) as (runtime,people,client,_):
            await prepared_route(client,tmp_path,monkeypatch)
            second=await FreshBoundClient.prepare(runtime.root/'config.json',people[0]['binding_path'],
                client.context['endpoint'],client_id=str(uuid4()))
            await prepared_route(second,tmp_path,monkeypatch)
            commands,_,_=mocked_os(monkeypatch)
            result=await delivery.watch_once(runtime.root/'config.json',ROOT)
            assert result['ok'] is False and result['routes']==[
                dict(mail_agent_id=people[0]['agent_id'],reason='FRESH_DELIVERY_ROUTE_AMBIGUOUS')]
            assert commands==[]
    asyncio.run(run())


def test_watcher_explicit_fresh_does_not_fall_back_to_legacy_on_missing_or_mixed_context(tmp_path):
    cases=[(['--fresh-config'],{'AGENTSTACK_RUNTIME_MODE':'fresh'}),
           ([],{'AGENTSTACK_RUNTIME_MODE':'fresh'}),
           (['--fresh-config',str(tmp_path/'config.json'),'--once'],{'AGENTSTACK_FRESH_CLIENT_CONTEXT':'foreign'})]
    for args,changes in cases:
        env=dict(os.environ,AGENTSTACK_PYTHON=sys.executable,**changes)
        result=subprocess.run(['/bin/bash',str(WATCHER),*args],env=env,capture_output=True,text=True,timeout=15)
        assert result.returncode==2 and 'FRESH_' in result.stderr and result.stdout==''


NATIVE=r'''
import json,os,pathlib,select,subprocess,sys,termios,time,tty,uuid
provider=os.environ['TEST_PROVIDER'];args=sys.argv[1:]
home=pathlib.Path(os.environ['CODEX_HOME' if provider=='codex' else 'CLAUDE_CONFIG_DIR'])
''' + CODEX_APP_SERVER + r'''
session=str(uuid.uuid4());transcript=home/(session+'.jsonl')
transcript.write_text(json.dumps(dict(type='session_meta',payload=dict(id=session)))+'\n')
event=dict(hook_event_name='SessionStart',source='startup',session_id=session,transcript_path=str(transcript))
if provider=='codex':
 plan=json.loads((home/'hook-plan.json').read_text());command=['/bin/bash',str(pathlib.Path(plan['plugin_root'])/'scripts/run-hook.sh')]
else:
 settings=json.loads(pathlib.Path(args[args.index('--settings')+1]).read_text())
 command=['/bin/bash','-c',settings['hooks']['SessionStart'][0]['hooks'][0]['command']]
result=subprocess.run(command,input=json.dumps(event),capture_output=True,text=True,timeout=30)
trace=pathlib.Path(os.environ['TEST_TRACE'])
trace.write_text(json.dumps(dict(session=session,returncode=result.returncode,stdout=result.stdout,stderr=result.stderr)))
if result.returncode:sys.exit(17)
program=provider
default_style='busy'

'''


# On the real PTY, render a draft only after a complete bracketed paste and
# record submission only after a distinct Enter outside the paste.
TTY_EDITOR=r'''
import select,termios,tty
tty.setraw(0)
control=pathlib.Path(os.environ['TEST_CONTROL'])
received=pathlib.Path(os.environ['TEST_RECEIVED'])
raw=b'';draft=None;last=None

def redraw(style):
    import unicodedata
    if style in ('bare','unknown'):
        lines=['$ '];cursor=1
    else:
        border='────────────'
        if program=='claude':
            lines=(['✳ Working…'] if style=='busy' else [])+[border,'❯ '+('[Pasted text #1]' if draft else ''),border]
            cursor=len(lines)-1
        elif program=='codex':
            shown=f'\x1b[36m[PastedContent{len(draft)}chars]\x1b[39m' if draft else ''
            lines=(['• Working (1 s)'] if style=='busy' else [])+['› '+shown,'? for shortcuts']
            cursor=len(lines)-1
        elif program=='dsh':
            shown=f'▸ 1 lines・{len(draft.encode("utf-16-le"))//2} chars・{draft[:20]}…・hover to peek' if draft else ''
            lines=['╭────────────╮','⌸ ❯ '+('typed' if style=='typed' else shown)+' ⛶',
                   '╰────────────╯','ctx 19.5% (12.5k/64k)','? for shortcuts']
            cursor=2
        else:
            shown='[Pasted text #1: 1 lines → /tmp/fixture/pastes/paste_1_000001.txt]' if draft else ''
            lines=['☤ fixture',border,'❯ '+('typed' if style=='typed' else shown),border]
            cursor=3
    visible=lines[cursor-1].split('\x1b[39m')[0].replace('\x1b[36m','').removesuffix(' ⛶')
    column=1+sum(2 if unicodedata.east_asian_width(c) in ('W','F') else 1 for c in visible)
    sys.stdout.write('\x1b[?2004h\x1b[2J\x1b[H'+'\r\n'.join(lines)+f'\x1b[{cursor};{column}H')
    sys.stdout.flush()

style=control.read_text() if control.exists() else default_style
redraw(style);last=(style,draft)
pathlib.Path(os.environ['TEST_READY']).write_text(session)
while True:
    style=control.read_text() if control.exists() else default_style
    if style=='stop':break
    if (style,draft)!=last:
        redraw(style);last=(style,draft)
    if not select.select([sys.stdin],[],[],.05)[0]:continue
    raw+=os.read(0,65536)
    if raw.startswith(b'\x1b[200~'):
        end=raw.find(b'\x1b[201~',6)
        if end<0:continue
        draft=raw[6:end].decode('utf-8',errors='strict')
        raw=raw[end+6:]
    if draft is not None and raw.startswith((b'\r',b'\n')):
        with received.open('a') as stream:
            stream.write(json.dumps(dict(session=session,text=draft))+'\n')
        draft=None;raw=raw[1:]
'''
NATIVE += TTY_EDITOR


def delivery_launch_command(entry, cwd, provider, binary, context):
    return 'exec '+shlex.join(['/usr/bin/env','AGENTSTACK_PYTHON='+sys.executable,
                              'AGENTSTACK_'+provider.upper()+'_BIN='+str(binary),
                              'AGENTSTACK_RUNTIME_MODE=fresh','AGENTSTACK_FRESH_CLIENT_CONTEXT='+str(context),
                              '/bin/bash',str(entry),str(cwd)])


@pytest.mark.parametrize('provider', ['claude','codex'])
def test_delivery_entry_restores_fixture_selection_after_login_shell(tmp_path, provider):
    entry = tmp_path/'entry.sh'
    key = 'AGENTSTACK_'+provider.upper()+'_BIN'
    entry.write_text('#!/bin/bash\nprintf "%s\\n" "$AGENTSTACK_PYTHON" "${'+key+'}" "$AGENTSTACK_RUNTIME_MODE" "$AGENTSTACK_FRESH_CLIENT_CONTEXT"\n')
    binary, context = tmp_path/'selected-provider', tmp_path/'selected-context'
    login = tmp_path/'login-shell'
    login.write_text('#!/bin/bash\nexport AGENTSTACK_PYTHON=/wrong-python '+key+'=/wrong-provider AGENTSTACK_RUNTIME_MODE=legacy AGENTSTACK_FRESH_CLIENT_CONTEXT=/wrong-context\nexec /bin/bash -c "$2"\n')
    result = subprocess.run(['/bin/bash',str(login),'-lc',delivery_launch_command(entry,tmp_path,provider,binary,context)],
        capture_output=True,text=True,timeout=10)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [sys.executable,str(binary),'fresh',str(context)]


def test_delivery_codex_preflight_does_not_run_session_start(tmp_path):
    """The delivery fake must serve preflight before a launch receipt exists."""
    from types import SimpleNamespace
    client_dir = tmp_path / 'client'
    client_dir.mkdir(mode=0o700)
    client = SimpleNamespace(path=client_dir / 'context.json',
                             context={'root': str(tmp_path)})
    home, binary = prepare(client, 'codex', tmp_path)
    binary.write_text('#!' + sys.executable + '\n' + NATIVE)
    trace = tmp_path / 'unexpected-session.json'
    env = environment(client, AGENTSTACK_RUNTIME_MODE='fresh', TEST_PROVIDER='codex',
                      CODEX_HOME=str(home), TEST_TRACE=str(trace))
    trust = runpy.run_path(str(ROOT / 'scripts/codex_plugin_trust.py'))
    with trust['AppServer'](str(binary), home, tmp_path, environment=env) as server:
        config = server.request('config/read', {'includeLayers': False, 'cwd': str(tmp_path)})
        assert config['config']['skills'] is None
        hooks = server.request('hooks/list', {'cwds': [str(tmp_path)]})
        assert hooks['data'][0]['cwd'] == str(tmp_path)
        assert hooks['data'][0]['hooks']
        assert all(h['enabled'] is True and h['trustStatus'] == 'trusted'
                   for h in hooks['data'][0]['hooks'])
    assert not trace.exists(), 'preflight incorrectly invoked the SessionStart callback'
    assert not list(home.glob('*.jsonl')), 'preflight incorrectly created a native transcript'


@pytest.mark.parametrize('provider',['claude','codex'])
def test_real_herdr_watcher_uses_only_bound_native_and_rejects_replacement(tmp_path,provider):
    """Real Herdr/PTY/events, real fresh entry/watcher, scripted native provider."""
    from test_fresh_child import private_herdr
    async def run():
        async with live(tmp_path) as (runtime,people,client,_):
            _,binary=prepare(client,provider,tmp_path)
            binary.write_text('#!'+sys.executable+'\n'+NATIVE)
            control=tmp_path/'control';control.write_text('busy')
            received,ready=tmp_path/'received.jsonl',tmp_path/'native.ready'
            env=environment(client,AGENTSTACK_RUNTIME_MODE='fresh',AGENTSTACK_PYTHON=sys.executable,
                **{'AGENTSTACK_'+provider.upper()+'_BIN':str(binary)},
                TEST_PROVIDER=provider,TEST_TRACE=str(tmp_path/'native-trace.json'),TEST_CONTROL=str(control),
                TEST_RECEIVED=str(received),TEST_READY=str(ready),LC_ALL='en_US.UTF-8')
            with private_herdr() as transport:
                entry=ROOT/('bin/agent-start-codex' if provider=='codex' else 'bin/agent-start')
                pane=await asyncio.to_thread(transport.launch,'fresh-watcher-owner',tmp_path,
                    ['/bin/bash',str(entry),str(tmp_path)],env)
                other=await asyncio.to_thread(transport.launch,'fresh-watcher-neighbor',tmp_path,['/bin/cat'])
                deadline=time.monotonic()+40
                while not ready.exists():
                    assert time.monotonic()<deadline, (tmp_path/'native-trace.json').read_text() if (tmp_path/'native-trace.json').exists() else transport.read(pane)
                    await asyncio.sleep(.1)
                base=client.path.parent/'launch'
                current=json.loads((base/'current.json').read_text())['launch_id']
                run_path=base/'runs'/current
                while not (run_path/delivery.ROUTE_FILE).exists():
                    assert time.monotonic()<deadline;await asyncio.sleep(.05)
                native=json.loads((run_path/'session.json').read_text())
                observed=json.loads((run_path/delivery.ROUTE_FILE).read_text())
                assert native['native_session_id']==ready.read_text() and observed['terminal_id']==pane.terminal_id
                await runtime.core.write_message('send',**send_args(runtime,people,
                    auth=people[1]['auth'],recipients=[{'target_name':'Alpha'}],subject='owned-pane-only'))
                async def once():
                    watcher_env=dict(env)
                    watcher_env.pop('AGENTSTACK_FRESH_CLIENT_CONTEXT',None)
                    return await asyncio.to_thread(subprocess.run,['/bin/bash',str(WATCHER),'--fresh-config',
                        str(runtime.root/'config.json'),'--once'],env=watcher_env,capture_output=True,text=True,timeout=60)
                first=await once()
                assert first.returncode==0,(first.stdout,repr(transport.read(pane)))
                assert json.loads(first.stdout)['routes']==[dict(status='ok',completed=1,mail_agent_id=people[0]['agent_id'])]
                while not received.exists():
                    assert time.monotonic()<deadline;await asyncio.sleep(.05)
                messages=[json.loads(s) for s in received.read_text().splitlines()]
                assert len(messages)==1 and 'owned-pane-only' in messages[0]['text'] and messages[0]['session']==native['native_session_id']
                assert 'owned-pane-only' not in transport.read(other)
                again=await once();assert again.returncode==0 and json.loads(again.stdout)['routes'][0]['completed']==0
                facts,pairs=await rows(runtime)
                assert facts[0]['completed_ts'] and pairs[0][2:]==(None,None)
                await runtime.core.write_message('send',**send_args(runtime,people,request_id='second',
                    auth=people[1]['auth'],recipients=[{'target_name':'Alpha'}],subject='must-stay-pending'))
                control.write_text('bare');await asyncio.sleep(.2)
                bare=await once();assert bare.returncode==1 and 'FRESH_TERMINAL_TARGET_NOT_READY' in bare.stdout
                assert len(received.read_text().splitlines())==1
                await asyncio.to_thread(transport.close,pane)
                replacement=await asyncio.to_thread(transport.launch,'fresh-watcher-owner',tmp_path,['/bin/cat'])
                assert replacement.terminal_id != pane.terminal_id
                stale=await once();assert stale.returncode in (0,1)
                assert not any(row.get('completed') for row in json.loads(stale.stdout)['routes'])
                assert 'must-stay-pending' not in transport.read(replacement)
                facts,pairs=await rows(runtime)
                assert facts[1]['completed_ts'] is None and all(r[2:] == (None,None) for r in pairs)
    asyncio.run(run())
