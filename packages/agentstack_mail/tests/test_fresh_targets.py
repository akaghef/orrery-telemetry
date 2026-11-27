"""Current owner/launch/pane controls over real ORM and Handler, mocked OS."""
import asyncio
from contextlib import asynccontextmanager, closing
import json
import os
from pathlib import Path
import runpy
import shutil
import sqlite3
import subprocess
import sys
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agentstack_mail import fresh_delivery as delivery
from agentstack_mail.fresh_client import FreshBoundClient
from agentstack_mail.fresh_launch import identity, record_session
from agentstack_mail.fresh_runtime import _read_private, _write_private
from agentstack_mail.fresh_targets import Targets
from agentstack_mail.storage_origin_contract import B1Error
from dashboard.fresh_backend import Backend
from test_fresh_guard import live
from test_fresh_mail import snapshot
from test_fresh_dashboard import dashboard
from test_fresh_delivery import prepared_route, mocked_os
from test_fresh_launch import prepare as prepare_provider
from test_fresh_notifications import running

ROOT=Path(__file__).resolve().parents[3]


def test_host_target_import_needs_no_mcp_sdk(tmp_path):
    code='''
import importlib.abc,json,sys
class NoSDK(importlib.abc.MetaPathFinder):
    def find_spec(self,fullname,path=None,target=None):
        if fullname.split('.',1)[0] in {'fastmcp','mcp'}:
            raise AssertionError('host target imported an unused MCP SDK')
sys.meta_path.insert(0,NoSDK())
import agentstack_mail.fresh_targets
from agentstack_mail.fresh_client import Client
assert callable(Client)
assert not any(n.split('.',1)[0] in {'fastmcp','mcp'} for n in sys.modules)
print(json.dumps({'host_import_ok':True,'mcp_loaded':False}))
'''
    env=dict(os.environ,PYTHONPATH=str(ROOT/'packages/agentstack_mail/src'),PYTHONDONTWRITEBYTECODE='1')
    result=subprocess.run([sys.executable,'-c',code],cwd=tmp_path,env=env,capture_output=True,text=True,timeout=20)
    assert result.returncode==0,result.stderr
    assert json.loads(result.stdout)=={'host_import_ok':True,'mcp_loaded':False}


def replace(path,value):
    temporary=path.with_name('.fixture-'+uuid4().hex)
    _write_private(temporary,value);os.replace(temporary,path)


async def setup(client,tmp_path,monkeypatch,*,ended=False):
    run,row=await prepared_route(client,tmp_path,monkeypatch)
    intent=_read_private(run/'intent.json');intent['cwd']=str(tmp_path);replace(run/'intent.json',intent)
    commands,transport,processes=mocked_os(monkeypatch)
    if ended:
        _write_private(run/'ended.json',dict(launch_id=row['launch_id'],exit_code=0))
        processes['process_snapshot']=lambda **kw:{}
        monkeypatch.setenv('AGENTSTACK_FRESH_DASHBOARD_SOCKET','/private/tmp/fixture-only.sock')
    return run,row,commands,transport,processes


def native_socket_identity(path):
    parent=path.parent.lstat();socket=path.lstat()
    return [parent.st_dev,parent.st_ino,socket.st_dev,socket.st_ino]


@asynccontextmanager
async def cleanup_fixture(tmp_path,monkeypatch):
    async with live(tmp_path) as (runtime,people,client,_):
        run,row,calls,transport,processes=await setup(client,tmp_path,monkeypatch,ended=True)
        operator=await FreshBoundClient.prepare(runtime.root/'config.json',people[1]['binding_path'],
            client.context['endpoint'],client_id=str(uuid4()))
        socket=tmp_path/'private.sock';socket.touch()
        row=dict(row,socket_path=str(socket),socket_identity=native_socket_identity(socket))
        replace(run/delivery.ROUTE_FILE,row)
        state=dict(present=False,attached=None,epoch_changed=False,provider=False,changed=False,reads_before_failure=None)
        processes['process_snapshot']=lambda **kw:({100:(1,os.getuid(),'wrong' if state['changed'] else 'pane-birth')}
            if state['present'] or state['changed'] else {})|(
            {102:(100,os.getuid(),'provider-birth')} if state['provider'] else {})|{999:(1,os.getuid(),'unrelated')}
        cls=transport['HerdrClient']
        def epoch(self):
            identity=native_socket_identity(self.path)
            if state['epoch_changed']:identity[-1]+=1
            return tuple(identity),90,'server-birth'
        def inventory(self,**kwargs):
            calls.append((('snapshot',),kwargs))
            cap=state['reads_before_failure']
            if cap is not None and len(calls)>cap:raise RuntimeError('fixture observation lost')
            return {'panes':[dict(terminal_id=row['terminal_id'])] if state['present'] else [],
                    'terminal_attachments':{row['terminal_id']:state['attached']} if state['present'] else {}}
        def process_info(self,pane_id,**kwargs):
            return {'foreground_processes':[dict(pid=100,name='zsh')]}
        def attachment_status(self,target,**kwargs):
            return state['attached']
        def close_when_detached(self,target,**kwargs):
            calls.append((('close',target.terminal_id),kwargs))
            assert target.terminal_id==row['terminal_id']
            if state['attached'] is not False:raise RuntimeError('still attached')
            state['present']=False
        monkeypatch.setattr(cls,'epoch',property(epoch))
        monkeypatch.setattr(cls,'snapshot',inventory,raising=False)
        monkeypatch.setattr(cls,'process_info',process_info,raising=False)
        monkeypatch.setattr(cls,'attachment_status',attachment_status,raising=False)
        monkeypatch.setattr(cls,'close_when_detached',close_when_detached,raising=False)
        yield runtime,people,client,operator,run,row,calls,transport,processes,state


@pytest.mark.parametrize('mode',['both','retire','terminal'])
def test_host_cleanup_same_identity_effects_and_exactly_once(tmp_path,monkeypatch,mode):
    async def scenario():
        async with cleanup_fixture(tmp_path,monkeypatch) as (runtime,people,client,operator,run,row,calls,*_):
            target=Targets(operator,ROOT);query=dict(mail_instance_id=runtime.config['instance_id'],mail_agent_id=people[0]['agent_id'])
            result=await target.cleanup(query,mode=mode)
            assert result['ok'] and result['execution']=='completed'
            assert result['effects']['terminal']==('not_requested' if mode=='retire' else 'already_absent')
            assert result['effects']['retire']==('not_requested' if mode=='terminal' else 'retired')
            before=len(calls);assert await target.cleanup(query,mode=mode)==result
            assert len(calls)==before
            if mode!='terminal':
                with pytest.raises(B1Error,match='TARGET_RETIRED'):await target.select(query)
            assert not any(args[0]=='kill-session' for args,kw in calls)
    asyncio.run(scenario())


@pytest.mark.parametrize('damage',['present','provider','changed','not_ended','epoch_changed','own_operator'])
def test_cleanup_rejects_unproven_or_attached_target_before_effect(tmp_path,monkeypatch,damage):
    async def scenario():
        async with cleanup_fixture(tmp_path,monkeypatch) as (runtime,people,client,operator,run,row,calls,tmux,processes,state):
            if damage in state:state[damage]=True
            if damage=='not_ended':(run/'ended.json').unlink()
            if damage=='own_operator':operator=client
            before=await snapshot(runtime)
            if damage=='own_operator':
                assert not (await Targets(operator,ROOT).cleanup(dict(session='Alpha')))['ok']
            else:
                with pytest.raises(B1Error):await Targets(operator,ROOT).cleanup(dict(session='Alpha'))
            assert not any(args[0]=='kill-pane' for args,kw in calls)
            assert await snapshot(runtime)==before
    asyncio.run(scenario())


def test_cleanup_partial_retire_survives_unknown_kill_without_resend(tmp_path,monkeypatch):
    async def scenario():
        async with cleanup_fixture(tmp_path,monkeypatch) as (runtime,people,client,operator,run,row,calls,tmux,processes,state):
            state['reads_before_failure']=2;targets=Targets(operator,ROOT)
            result=await targets.cleanup(dict(session='Alpha'))
            assert not result['ok'] and result['effects']==dict(retire='retired',terminal='not_attempted')
            count=len(calls);assert await targets.cleanup(dict(session='Alpha'))==result
            assert len(calls)==count
            assert sum(a[0]=='snapshot' for a,k in calls)==3
            with pytest.raises(B1Error,match='TARGET_RETIRED'):await targets.select(dict(session='Alpha'))
    asyncio.run(scenario())


@pytest.mark.parametrize('attach_race',[False,True])
def test_cleanup_calls_native_fenced_close_only_for_detached_shell(tmp_path,monkeypatch,attach_race):
    async def scenario():
        async with cleanup_fixture(tmp_path,monkeypatch) as (runtime,people,client,operator,run,row,calls,herdr,processes,state):
            state.update(present=True,attached=False)
            if attach_race:
                close=herdr['HerdrClient'].close_when_detached
                def attached_during_close(self,target,**kw):
                    state['attached']=True
                    return close(self,target,**kw)
                monkeypatch.setattr(herdr['HerdrClient'],'close_when_detached',attached_during_close)
            targets=Targets(operator,ROOT);query=dict(session='Alpha')
            result=await targets.cleanup(query)
            assert result['effects']['retire']=='retired'
            assert result['ok'] is not attach_race and state['present'] is attach_race
            assert result['effects']['terminal']==('unknown' if attach_race else 'closed')
            assert sum(args[0]=='close' for args,_ in calls)==1
            assert await targets.cleanup(query)==result
            assert sum(args[0]=='close' for args,_ in calls)==1
    asyncio.run(scenario())


def test_real_herdr_fresh_cleanup_closes_only_the_recorded_detached_shell(tmp_path,monkeypatch):
    """The Mail authority is real and the terminal effect uses native Herdr."""
    from test_fresh_child import private_herdr

    async def scenario():
        async with live(tmp_path) as (runtime,people,client,_):
            run,route=await prepared_route(client,tmp_path,monkeypatch)
            operator=await FreshBoundClient.prepare(runtime.root/'config.json',people[1]['binding_path'],
                client.context['endpoint'],client_id=str(uuid4()))
            with private_herdr() as herdr:
                old=herdr.launch('ended fixture shell',tmp_path,['/bin/bash','--noprofile','--norc','-i'])
                neighbor=herdr.launch('neighbor shell',tmp_path,['/bin/bash','--noprofile','--norc','-i'])
                # Two disposable provider job roles are already gone when
                # cleanup begins. The surviving target is the exact idle shell.
                with subprocess.Popen(['/usr/bin/true']) as runner:
                    runner.wait(timeout=5)
                with subprocess.Popen(['/usr/bin/true']) as provider:
                    provider.wait(timeout=5)
                route.update(socket_path=str(herdr.path),socket_identity=list(old.socket_identity),
                    server_pid=old.server_pid,server_start=old.server_start,terminal_id=old.terminal_id,
                    pane=dict(pid=old.pid),pane_process_start=old.process_start,
                    runner=dict(pid=runner.pid,process_start='fixture-ended-runner'),
                    provider=dict(pid=provider.pid,process_start='fixture-ended-provider'))
                replace(run/delivery.ROUTE_FILE,route)
                _write_private(run/'ended.json',dict(launch_id=run.name,exit_code=0))
                targets=Targets(operator,ROOT)
                selected=await targets.select_managed(dict(session='Alpha'))
                display=targets.display_snapshot([selected],deadline=time.monotonic()+5)
                assert display[client.context['mail_agent_id']]==dict(category='finished',running=False,attached=False)
                result=await targets.cleanup(dict(session='Alpha'),mode='terminal')
                assert result['ok'] and result['effects']['terminal']=='closed',result
                terminals={pane['terminal_id'] for pane in herdr.snapshot()['panes']}
                assert old.terminal_id not in terminals and neighbor.terminal_id in terminals
    asyncio.run(scenario())


def test_real_handler_cleanup_and_existing_pc_predicates(tmp_path,monkeypatch):
    async def scenario():
        async with cleanup_fixture(tmp_path,monkeypatch) as (runtime,people,client,operator,run,row,calls,tmux,processes,state):
            backend=Backend(operator.path,ROOT)
            with dashboard(operator,backend,monkeypatch,tmp_path) as (_,request):
                code,roster=await asyncio.to_thread(request,'/api/agents')
                a=next(a for a in roster['agents'] if a['name']=='Alpha')
                assert code==200 and a['category']=='gone' and a['attached'] is False
                page=(ROOT/'dashboard/index.html').read_text()
                start=page.index('function canKill(');end=page.index('\n',start)
                script=page[start:end]+'\nconst a='+json.dumps(a)+';if(!canKill(a)||a.running)process.exit(1);'
                node=shutil.which('node');assert node, 'node is required to check the dashboard predicate'
                checked=await asyncio.to_thread(subprocess.run,[node,'-e',script],capture_output=True,text=True,timeout=15)
                assert checked.returncode==0,checked.stderr
                state['present']=True
                code,rejected=await asyncio.to_thread(request,'/api/kill',dict(session='Alpha'))
                assert code==409 and rejected['error_code']=='FRESH_CLEANUP_ATTACHMENT_UNKNOWN'
                state['present']=False
                code,result=await asyncio.to_thread(request,'/api/kill',dict(session='Alpha'))
                assert code==200 and result['ok']
    asyncio.run(scenario())


def test_display_batch_limits_sockets_and_snapshots_and_never_grants_cleanup(tmp_path,monkeypatch):
    async def scenario():
        from dataclasses import replace as selected_copy
        import time
        async with cleanup_fixture(tmp_path,monkeypatch) as (runtime,people,client,operator,run,row,calls,tmux,processes,state):
            target=Targets(operator,ROOT);selected=await target.select_managed(dict(session='Alpha'))
            observed=[];original=processes['process_snapshot']
            processes['process_snapshot']=lambda **kw:observed.append(kw) or original(**kw)
            chosen=[]
            for index in range(128):
                path=tmp_path/('batch-'+str(index%3)+'.sock');path.touch(exist_ok=True)
                chosen.append(selected_copy(selected,client=SimpleNamespace(context=dict(mail_agent_id=index+1)),
                    route=dict(row,socket_path=str(path),socket_identity=native_socket_identity(path))))
            facts=target.display_snapshot(chosen,deadline=time.monotonic()+1)
            assert len(observed)==2
            assert sum(a[0]=='snapshot' for a,k in calls)==2
            assert facts and all(v['category']=='gone' for v in facts.values())
            assert 3 not in facts  # Third socket remains explicitly unobserved.
            count=(len(observed),len(calls))
            assert target.display_snapshot(chosen,deadline=time.monotonic()-1)=={}
            assert count==(len(observed),len(calls))
            state['present']=True
            with pytest.raises(B1Error,match='FRESH_CLEANUP_ATTACHMENT_UNKNOWN'):
                await target.cleanup(dict(session='Alpha'))
            assert not any(a[0]=='kill-pane' for a,k in calls)
    asyncio.run(scenario())


@pytest.mark.parametrize('damage',['deadline','malformed','socket_after','uid','ps_unavailable'])
def test_display_budget_and_failed_observations_stay_unknown(tmp_path,monkeypatch,damage):
    async def scenario():
        import agentstack_mail.fresh_targets as module
        import time
        async with cleanup_fixture(tmp_path,monkeypatch) as (runtime,people,client,operator,run,row,calls,tmux,processes,state):
            target=Targets(operator,ROOT);selected=await target.select_managed(dict(session='Alpha'))
            clock=[10.0];snapshots=[];original_snapshot=processes['process_snapshot']
            def snapshot(**kw):
                snapshots.append(kw)
                if damage=='ps_unavailable':return None
                value=original_snapshot(**kw)
                if damage=='uid':value[100]=(1,os.getuid()+1,'pane-birth')
                return value
            processes['process_snapshot']=snapshot
            original=tmux['HerdrClient'].snapshot
            def observed(self,**kw):
                result=original(self,**kw)
                if damage=='deadline':clock[0]+=.3
                if damage=='malformed':result['panes']='unparseable terminal'
                if damage=='socket_after':Path(row['socket_path']).unlink()
                return result
            monkeypatch.setattr(tmux['HerdrClient'],'snapshot',observed)
            monkeypatch.setattr(module,'time',SimpleNamespace(monotonic=lambda:clock[0]))
            started=time.monotonic();assert target.display_snapshot([selected],deadline=10.25)=={}
            elapsed=time.monotonic()-started
            assert len(snapshots)<=2 and len(calls)<=2
            if damage=='deadline':assert len(snapshots)==1 and len(calls)==1
            if damage=='ps_unavailable':assert not calls
            (tmp_path/'display-budget-proof.json').write_text(json.dumps(dict(synthetic_os=True,case=damage,
                snapshots=len(snapshots),terminal_calls=len(calls),elapsed_ms=elapsed*1000,unknown=True)))
    asyncio.run(scenario())


def test_borrowed_runtime_rechecks_target_without_closing_owner(tmp_path,monkeypatch):
    async def run():
        async with live(tmp_path) as (runtime,people,client,_):
            await setup(client,tmp_path,monkeypatch)
            resident=Targets(client,ROOT,runtime=runtime)
            ordinary=Targets(client,ROOT)
            first=await resident.inspect({'session':'Alpha'})
            second=await ordinary.inspect({'session':'Alpha'})
            assert first == second
            assert (await resident.catalog())['agents'][0]['mail_agent_id']==people[0]['agent_id']
            assert (await runtime.core.health(runtime.config['instance_id']))['mail_instance_id']==runtime.config['instance_id']
    asyncio.run(run())


def test_existing_draft_allows_interaction_but_refuses_new_input(tmp_path,monkeypatch):
    async def scenario():
        async with live(tmp_path) as (runtime,_,client,_):
            run,route=await prepared_route(client,tmp_path,monkeypatch)
            _,transport,processes=mocked_os(monkeypatch,screen='❯ existing draft')
            implementation=transport['HerdrClient']
            native_target=implementation.target
            process_snapshot=processes['process_snapshot']
            observed=[]
            snapshots=[]

            def observe(self, *args, **kwargs):
                target=native_target(self,*args,**kwargs)
                observed.append(target)
                return target

            def observe_processes(**kwargs):
                snapshot=process_snapshot(**kwargs)
                snapshots.append(snapshot)
                return snapshot

            monkeypatch.setattr(implementation,'target',observe)
            monkeypatch.setitem(processes,'process_snapshot',observe_processes)
            targets=Targets(client,ROOT,runtime=runtime)
            query={'session':'Alpha'}
            with pytest.raises(B1Error,match='FRESH_TERMINAL_TARGET_NOT_READY'):
                await targets.inspect(query,purpose='input')
            observed.clear()
            snapshots.clear()
            proof=await targets.inspect(query,purpose='interaction')
            assert len(observed)==1 and observed[0].terminal_id==route['terminal_id']
            assert len(snapshots)==1 and set(snapshots[0]) >= {100,101,102}
            assert proof['terminal']==dict(backend='herdr',**observed[0].as_dict())
            assert await targets.inspect(query,purpose='interaction',expected=proof['revision'])==proof
            _write_private(run/'ended.json',dict(launch_id=run.name,exit_code=0))
            with pytest.raises(B1Error,match='FRESH_TERMINAL_TARGET_ENDED'):
                await targets.inspect(query,purpose='interaction')
    asyncio.run(scenario())


def test_real_handler_capture_history_jump_exit_are_current_and_finite(tmp_path,monkeypatch):
    async def run_test():
        async with live(tmp_path) as (runtime,people,parent,_):
            run,row,commands,tmux,_=await setup(parent,tmp_path,monkeypatch)
            mock_exit_composer(monkeypatch)
            receipt=_read_private(run/'session.json');transcript=Path(receipt['transcript_path'])
            binding=_read_private(Path(parent.context['binding_path']))
            transcript.write_text(json.dumps(dict(type='assistant',message=dict(role='assistant',content=[
                dict(type='text',text='Visible text '+binding['registration_token']+' '+str(parent.path)),
                dict(type='tool_use',name='private-tool',input=dict(secret='TOOL-PRIVATE')),
                dict(type='tool_result',content='TOOL-RESULT-PRIVATE')]),timestamp='fixture'))+'\n')
            before=await snapshot(runtime);backend=Backend(parent.path,ROOT)
            opened=[]
            with dashboard(parent,backend,monkeypatch,tmp_path) as (module,request):
                monkeypatch.setattr(module,'_open_terminal',lambda argv,title:opened.append((argv,title)) or dict(ok=True))
                code,term=await asyncio.to_thread(request,'/api/term?session=Alpha&lines=1')
                assert code==200 and term['content']=='❯ ' and term['mail_agent_id']==people[0]['agent_id']
                assert commands[-1]==(('read',),dict(source='recent-unwrapped',lines=40,ansi=True))
                code,history=await asyncio.to_thread(request,'/api/history?session=Alpha&limit=2')
                assert code==200 and history['shown']==1 and history['events'][0]['text'].startswith('Visible text [private]')
                assert 'TOOL-' not in json.dumps(history) and str(parent.path) not in json.dumps(history)
                assert binding['registration_token'] not in json.dumps(history)
                code,focused=await asyncio.to_thread(request,'/api/jump',dict(session='Alpha',open=True))
                assert code==200 and focused['execution']=='active' and len(opened)==1
                assert opened[0][0][0]=='env' and 'target-json' in opened[0][0]
                assert not any(c[0][0]=='launch' for c in commands)
                code,exited=await asyncio.to_thread(request,'/api/exit',dict(session='Alpha'))
                assert code==200 and exited['execution']=='accepted'
                sent=sum(c[0][0]=='enter' for c in commands)
                code,repeated=await asyncio.to_thread(request,'/api/exit',dict(session='Alpha'))
                assert code==409 and repeated['execution']=='unknown'
                assert sum(c[0][0]=='enter' for c in commands)==sent==1
                for payload in (dict(session='Alpha',socket_path='/other'),dict(session='Alpha',open='true'),
                                dict(session='Alpha',mail_instance_id='0'*32,mail_agent_id=people[0]['agent_id'])):
                    code,error=await asyncio.to_thread(request,'/api/jump',payload)
                    assert code==409 and not error['ok']
                assert await snapshot(runtime)==before
                wire=json.dumps([term,history,focused,exited,repeated])
                assert not any(v in wire for v in ('registration_token','context_digest','binding_path','socket_path','transcript_path'))
    asyncio.run(run_test())


async def hermes_target(client, tmp_path, monkeypatch, *, provider='hermes', sid='fixture-tui'):
    event = running(client, tmp_path, monkeypatch)
    base = client.path.parent / 'launch'
    run = base / 'runs' / _read_private(base / 'current.json')['launch_id']
    intent = _read_private(run / 'intent.json')
    replace(run / 'intent.json', dict(intent, provider=provider))
    sidecar = run / 'managed/native-session.json'
    sidecar.parent.mkdir(mode=0o700)
    _write_private(sidecar, dict(harness=provider, native_session_id=sid))
    monkeypatch.setenv('AGENTSTACK_NATIVE_SESSION_FILE', str(sidecar))
    await record_session(client, dict(event, session_id=sid))
    database = client.path.parent / 'providers/hermes/state.db'
    database.parent.mkdir(mode=0o700)
    return run, database


def hermes_schema(con):
    con.executescript('''
        CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT NOT NULL);
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY, session_id TEXT NOT NULL REFERENCES sessions(id),
            role TEXT NOT NULL, content TEXT, tool_call_id TEXT, tool_calls TEXT,
            tool_name TEXT, timestamp REAL NOT NULL
        );
        CREATE INDEX idx_messages_session_id ON messages (session_id, id);
    ''')


def test_hermes_history_projects_current_tui_wal_and_successful_telegram_replies(tmp_path, monkeypatch):
    def call(call_id, text):
        return dict(id=call_id, type='function', function=dict(name='telegram_reply',
                    arguments=json.dumps(dict(chat_id=123, text=text, reply_to=52))))

    async def scenario():
        async with live(tmp_path) as (runtime, people, client, _):
            _, database = await hermes_target(client, tmp_path, monkeypatch)
            with closing(sqlite3.connect(database)) as writer:
                writer.execute('PRAGMA journal_mode=WAL')
                writer.execute('PRAGMA wal_autocheckpoint=0')
                hermes_schema(writer)
                writer.executemany('INSERT INTO sessions VALUES (?, ?)',
                                   [('fixture-tui', 'tui'), ('other-tui', 'tui'), ('gateway', 'telegram')])
                writer.executemany('INSERT INTO messages VALUES (NULL, ?, ?, ?, ?, ?, ?, ?)', [
                    ('fixture-tui', 'user', '\x00json:' + json.dumps([
                        dict(type='text', text='Question'), dict(type='image_url', image_url='PRIVATE-IMAGE')]),
                     None, None, None, 4),
                    ('fixture-tui', 'assistant', None, None, json.dumps([
                        call('sent', 'Sent to Telegram'), call('failed', 'PRIVATE-FAILED'),
                        call('duplicated', 'Also in transcript'), call('missing', 'PRIVATE-CROSS-SESSION')]), None, 3),
                    ('fixture-tui', 'tool', '{"ok":true,"message_ids":[53]}', 'sent', None, 'telegram_reply', 2),
                    ('fixture-tui', 'tool', '{"ok":false}', 'failed', None, 'telegram_reply', 2),
                    ('fixture-tui', 'tool', '{"ok":true}', 'duplicated', None, 'telegram_reply', 2),
                    ('fixture-tui', 'tool', '{"ok":true}', 'missing', None, 'other_tool', 2),
                    ('other-tui', 'tool', '{"ok":true}', 'missing', None, 'telegram_reply', 2),
                    ('fixture-tui', 'tool', '{"ok":true}', 'unmatched', None, 'telegram_reply', 2),
                    ('fixture-tui', 'assistant', 'Also in transcript', None, None, None, 1),
                    ('fixture-tui', 'assistant', str(database), None, None, None, 1),
                    ('other-tui', 'assistant', 'PRIVATE-OTHER-RUN', None, None, None, 1),
                    ('gateway', 'assistant', 'PRIVATE-GATEWAY', None, None, None, 1),
                ])
                writer.commit()
                wal = database.with_name('state.db-wal')
                before = database.read_bytes(), wal.read_bytes(), await snapshot(runtime)
                with dashboard(client, Backend(client.path, ROOT), monkeypatch, tmp_path) as (_, request):
                    query = ('/api/history?session=Alpha&mail_instance_id=' + runtime.config['instance_id']
                             + '&mail_agent_id=' + str(people[0]['agent_id']))
                    code, history = await asyncio.to_thread(request, query)
                    assert code == 200 and history['source'] == 'hermes' and history['history_binding'] == 'bound'
                    assert [(e['role'], e['kind'], e['text']) for e in history['events']] == [
                        ('user', 'text', 'Question'), ('assistant', 'text', 'Sent to Telegram'),
                        ('assistant', 'text', 'Also in transcript'), ('assistant', 'text', '[private]')]
                    assert history['events'][1]['ts'] == '1970-01-01T00:00:02+00:00'
                    assert history['shown'] == history['total'] == 4 and not history['has_more']
                    assert 'PRIVATE-' not in json.dumps(history) and str(database) not in json.dumps(history)
                    code, tail = await asyncio.to_thread(request, query + '&limit=0')
                    assert code == 200 and tail['events'] == history['events'][-1:] and tail['has_more']
                    assert (database.read_bytes(), wal.read_bytes()) == before[:2]
                    writer.executemany('INSERT INTO messages VALUES (NULL, ?, ?, ?, NULL, NULL, NULL, 6)',
                                       [('fixture-tui', 'user', f'Tail {i}') for i in range(210)])
                    writer.commit()
                    code, tail = await asyncio.to_thread(request, query + '&limit=999')
                    assert code == 200 and tail['shown'] == 200 and tail['has_more']
                    assert [e['text'] for e in tail['events']] == [f'Tail {i}' for i in range(10, 210)]
                    writer.execute('INSERT INTO messages VALUES (NULL, ?, ?, ?, NULL, NULL, NULL, 6)',
                                   ('fixture-tui', 'assistant', '文' * 100_000))
                    writer.commit()
                    code, tail = await asyncio.to_thread(request, query + '&limit=1')
                    assert code == 200 and tail['truncated'] and tail['has_more']
                    assert tail['events'][0]['text'] == '文' * (65536 // 3)
                # Only the fixture writer appended to the WAL.
                assert (database.read_bytes(), await snapshot(runtime)) == (before[0], before[2])
                assert wal.read_bytes().startswith(before[1])
    asyncio.run(scenario())


@pytest.mark.parametrize('case', ['other_native_id', 'not_tui', 'no_receipt', 'corrupt', 'redirect', 'dsh'])
def test_hermes_history_refuses_unverified_targets(tmp_path, monkeypatch, case):
    async def scenario():
        async with live(tmp_path) as (_, _, client, _):
            run, database = await hermes_target(client, tmp_path, monkeypatch,
                                                provider='dsh' if case == 'dsh' else 'hermes')
            with closing(sqlite3.connect(database)) as writer:
                hermes_schema(writer)
                writer.execute('INSERT INTO sessions VALUES (?, ?)',
                               ('other-tui' if case == 'other_native_id' else 'fixture-tui',
                                'telegram' if case == 'not_tui' else 'tui'))
                writer.execute("INSERT INTO messages VALUES (NULL, 'other-tui', 'user', 'Other', NULL, NULL, NULL, 1)")
                writer.commit()
            expected = 'FRESH_NATIVE_SESSION_MISMATCH'
            if case == 'no_receipt':
                (run / 'session.json').unlink()
                expected = 'FRESH_PRIVATE_FILE_UNAVAILABLE'
            elif case == 'corrupt':
                database.write_bytes(b'invalid SQLite file')
            elif case == 'redirect':
                destination = tmp_path / 'other-state.db'
                database.rename(destination)
                database.symlink_to(destination)
            elif case == 'dsh':
                expected = 'FRESH_HISTORY_PROVIDER_UNAVAILABLE'
            with dashboard(client, Backend(client.path, ROOT), monkeypatch, tmp_path) as (_, request):
                code, history = await asyncio.to_thread(request, '/api/history?session=Alpha')
            assert code == 409 and history == dict(ok=False, error=expected, error_code=expected)
    asyncio.run(scenario())


@pytest.mark.parametrize('changed',['current','native','generation','pane','socket','birth','owner'])
def test_changed_current_identity_or_os_facts_refuse_before_capture(tmp_path,monkeypatch,changed):
    async def run_test():
        async with live(tmp_path) as (runtime,people,parent,_):
            client=parent
            if changed=='generation':
                client=await FreshBoundClient.prepare(runtime.root/'config.json',people[1]['binding_path'],
                    parent.context['endpoint'],client_id=str(uuid4()))
            run,row,commands,tmux,processes=await setup(client,tmp_path,monkeypatch)
            targets=Targets(parent,ROOT)
            selected=await targets.select(dict(session='Beta' if changed=='generation' else 'Alpha'))
            if changed=='current':
                replace(run.parent.parent/'current.json',dict(launch_id=str(uuid4())))
            elif changed=='native':
                receipt=_read_private(run/'session.json');receipt['native_session_id']=str(uuid4());replace(run/'session.json',receipt)
            elif changed in {'generation','owner'}:
                actor=people[1] if changed=='generation' else people[0]
                await runtime.core.recover(actor['agent_id'],expected_generation=actor['credential_generation'],
                                           new_token='private-target-generation-recovery')
            elif changed=='pane':
                def gone(*_args,**_kw):raise RuntimeError('replacement terminal')
                tmux['HerdrClient'].target=gone
            elif changed=='socket':tmux['HerdrClient'].epoch=((7,8,33,44),90,'server-birth')
            elif changed=='birth':processes['process_snapshot']=lambda **kw:{100:(1,os.getuid(),'reused')}
            with pytest.raises(B1Error):
                await targets.again(selected);targets.pane(selected)
            assert not any(c[0][0] in {'read','prepare','paste','enter','launch'} for c in commands)
    asyncio.run(run_test())


def test_ended_terminal_refuses_effects_and_resumes_exact_history_once(tmp_path,monkeypatch):
    async def run_test():
        async with live(tmp_path) as (_,_,parent,_):
            run,row,commands,_,_=await setup(parent,tmp_path,monkeypatch,ended=True)
            _,binary=prepare_provider(parent,'claude',tmp_path)
            monkeypatch.setenv('AGENTSTACK_CLAUDE_BIN',str(binary))
            with pytest.raises(B1Error,match='ENDED'):delivery.target(parent,ROOT)
            targets=Targets(parent,ROOT)
            with pytest.raises(B1Error,match='ENDED'):await targets.capture(dict(session='Alpha'))
            history=await targets.inspect(dict(session='Alpha'),purpose='history')
            assert history['ended'] and history['route'] is None and history['terminal'] is None
            assert history['native_session_id']==_read_private(run/'session.json')['native_session_id']
            assert await targets.inspect(dict(session='Alpha'),purpose='history',expected=history['revision'])==history
            result=await targets.jump(dict(session='Alpha'),open_terminal=False)
            assert result['ok'] and result['execution']=='unknown' and not result['native_ready']
            launched=[c for c in commands if c[0][0]=='launch']
            assert len(launched)==1
            argv=launched[0][0][-1]
            assert argv[-4:]==['--session-id',_read_private(run/'session.json')['native_session_id'],
                              '--from-launch',row['launch_id']]
            repeated=await targets.jump(dict(session='Alpha'),open_terminal=False)
            assert repeated['execution']=='unknown' and not repeated['ok']
            assert sum(c[0][0]=='launch' for c in commands)==1
    asyncio.run(run_test())


def mock_exit_composer(monkeypatch, when=None):
    from dataclasses import replace as frame_replace
    submit=delivery.submission(ROOT)
    base=submit['HerdrEditor']
    class Editor(base):
        def capture(self):
            view=super().capture()
            if when=='before' or when=='after-paste' and view.draft:
                return frame_replace(view,draft=None,waiting=True)
            return frame_replace(view,slash_picker=True,
                                 selected_command='/exit' if view.draft=='/exit' else None)
    monkeypatch.setattr(delivery,'submission',lambda root:dict(submit,HerdrEditor=Editor))


@pytest.mark.parametrize("when", ["before", "after-paste"])
def test_exit_on_approval_never_sends_enter(tmp_path,monkeypatch,when):
    async def run_test():
        async with live(tmp_path) as (_,_,parent,_):
            run,_,commands,_,_=await setup(parent,tmp_path,monkeypatch)
            mock_exit_composer(monkeypatch,when)
            result=await Targets(parent,ROOT).exit(dict(session='Alpha'))
            assert not result['ok'] and result['execution']==('refused' if when=='before' else 'unknown')
            assert (run/'pc-exit.json').exists() is (when=='after-paste')
            assert not any(args[0]=='enter' for args,_ in commands)
    asyncio.run(run_test())


def test_capture_rechecks_after_os_command_and_missing_terminal_is_not_an_app_template(tmp_path,monkeypatch):
    async def run_test():
        async with live(tmp_path) as (_,_,parent,_):
            run,row,commands,herdr,_=await setup(parent,tmp_path,monkeypatch)
            original=herdr['HerdrClient'].read
            def read(self,*args,**kwargs):
                content=original(self,*args,**kwargs)
                replace(run.parent.parent/'current.json',dict(launch_id=str(uuid4())))
                return content
            monkeypatch.setattr(herdr['HerdrClient'],'read',read)
            with pytest.raises(B1Error):await Targets(parent,ROOT).capture(dict(session='Alpha'))
            replace(run.parent.parent/'current.json',dict(launch_id=row['launch_id']))
            (run/delivery.ROUTE_FILE).unlink()
            with pytest.raises(B1Error,match='HAS_NO_PANE'):await Targets(parent,ROOT).capture(dict(session='Alpha'))
    asyncio.run(run_test())


def test_resume_ack_before_native_startup_and_attach_requires_same_saved_session(tmp_path,monkeypatch):
    async def run_test():
        from agentstack_mail import fresh_targets
        async with live(tmp_path) as (_,_,parent,_):
            old,row,commands,herdr,processes=await setup(parent,tmp_path,monkeypatch,ended=True)
            _,binary=prepare_provider(parent,'claude',tmp_path)
            monkeypatch.setenv('AGENTSTACK_CLAUDE_BIN',str(binary))
            targets=Targets(parent,ROOT);selected=await targets.select(dict(session='Alpha'))
            launch_id=str(uuid4());new=old.parent/launch_id;new.mkdir(mode=0o700)
            intent=dict(selected.intent,launch_id=launch_id,resume_session_id=selected.receipt['native_session_id'])
            response=await targets.jump(dict(session='Alpha'),open_terminal=False)
            assert response['ok'] and response['execution']=='unknown' and not response['native_ready']
            assert not (new/'session.json').exists()
            # Synthetic provider callback, exercising the production attach precondition.
            _write_private(new/'intent.json',intent)
            replace(old.parent.parent/'current.json',dict(launch_id=launch_id))
            _write_private(new/'session.json',dict(selected.receipt,launch_id=launch_id))
            _write_private(new/delivery.ROUTE_FILE,dict(row,launch_id=launch_id))
            processes['process_snapshot']=lambda **kw:{100:(1,os.getuid(),'pane-birth'),
                101:(100,os.getuid(),'runner-birth'),102:(101,os.getuid(),'provider-birth')}
            request=dict(operation='attach-resumed',resume_from=old.name,expected=selected.signature,**selected.public())
            attached=[]
            class ExecReached(Exception):pass
            def attach(binary,argv,env):
                attached.append((argv,env));raise ExecReached
            monkeypatch.setattr(fresh_targets.os,'execve',attach)
            with pytest.raises(ExecReached):
                await fresh_targets.execute(SimpleNamespace(context=parent.path,wrapper_root=ROOT),request)
            assert len(attached)==1 and attached[0][0][-3:]==['terminal','attach',row['terminal_id']]
            assert attached[0][1]=={'HERDR_SOCKET_PATH':row['socket_path']}
            replace(new/'intent.json',dict(intent,resume_session_id=str(uuid4())))
            with pytest.raises(B1Error,match='TARGET_CHANGED'):
                await fresh_targets.execute(SimpleNamespace(context=parent.path,wrapper_root=ROOT),request)
            assert len(attached)==1 and sum(c[0][0]=='launch' for c in commands)==1
    asyncio.run(run_test())


@pytest.mark.parametrize('failure',['none','dispatch-exception','changed-before-dispatch'])
def test_resume_writes_attempt_before_native_launch_and_does_not_retry_unknown(tmp_path,monkeypatch,failure):
    async def run_test():
        from agentstack_mail.fresh_launch import operation
        async with live(tmp_path) as (_,_,parent,_):
            run,row,commands,herdr,_=await setup(parent,tmp_path,monkeypatch,ended=True)
            targets=Targets(parent,ROOT);base=run.parent.parent
            _,binary=prepare_provider(parent,'claude',tmp_path)
            monkeypatch.setenv('AGENTSTACK_CLAUDE_BIN',str(binary))
            previous_again=targets.again
            async def final_check(selected):
                result=await previous_again(selected)
                if failure=='changed-before-dispatch' and (run/'pc-resume.json').exists():
                    raise B1Error('FRESH_TERMINAL_TARGET_CHANGED')
                return result
            monkeypatch.setattr(targets,'again',final_check)
            previous_launch=herdr['HerdrClient'].launch
            def command(self,name,cwd,argv,*,env):
                # Native launch can enter the same mutex. It receives an exact
                # prior launch precondition rather than an unsafe gate signal.
                with operation(base):
                    assert _read_private(base/'current.json')==dict(launch_id=row['launch_id'])
                    assert _read_private(run/'pc-resume.json')['execution']=='unknown'
                previous_launch(self,name,cwd,argv,env=env)
                if failure=='dispatch-exception':raise RuntimeError('fixture lost dispatch ACK')
            monkeypatch.setattr(herdr['HerdrClient'],'launch',command)
            if failure=='none':
                response=await targets.jump(dict(session='Alpha'),open_terminal=False)
                assert response['ok'] and response['execution']=='unknown' and not response['native_ready']
            else:
                error='FRESH_TERMINAL_TARGET_CHANGED' if failure=='changed-before-dispatch' else 'FRESH_RESUME_OUTCOME_UNKNOWN'
                with pytest.raises(B1Error,match=error):
                    await targets.jump(dict(session='Alpha'),open_terminal=False)
            marker=_read_private(run/'pc-resume.json');assert marker['execution']=='unknown'
            monkeypatch.setattr(targets,'again',previous_again)
            count=len(commands)
            response=await targets.jump(dict(session='Alpha'),open_terminal=False)
            assert not response['ok'] and response['execution']=='unknown'
            assert len(commands)==count and sum(c[0][0]=='launch' for c in commands)==int(failure!='changed-before-dispatch')
    asyncio.run(run_test())


@pytest.mark.parametrize('damage',['none','current','birth'])
def test_attach_uses_stable_terminal_and_refuses_changed_target(tmp_path,monkeypatch,damage):
    async def run_test():
        from agentstack_mail import fresh_targets
        async with live(tmp_path) as (_,_,parent,_):
            run,row,commands,herdr,processes=await setup(parent,tmp_path,monkeypatch)
            selected=await Targets(parent,ROOT).select(dict(session='Alpha'))
            original=herdr['HerdrClient'].attach_argv
            def prepare(self,target):
                result=original(self,target)
                assert target.terminal_id==row['terminal_id']
                if damage=='current':replace(run.parent.parent/'current.json',dict(launch_id=str(uuid4())))
                if damage=='birth':processes['process_snapshot']=lambda **kw:{100:(1,os.getuid(),'reused')}
                return result
            monkeypatch.setattr(herdr['HerdrClient'],'attach_argv',prepare)
            attached=[]
            class ExecReached(Exception):pass
            def attach(binary,argv,env):
                assert argv==['/fixture/herdr','terminal','attach',row['terminal_id']]
                assert env['HERDR_SOCKET_PATH']==row['socket_path']
                attached.append(argv);raise ExecReached
            monkeypatch.setattr(fresh_targets.os,'execve',attach)
            request=dict(operation='attach',expected=selected.signature,**selected.public())
            if damage=='none':
                with pytest.raises(ExecReached):
                    await fresh_targets.execute(SimpleNamespace(context=parent.path,wrapper_root=ROOT),request)
                assert len(attached)==1
            else:
                with pytest.raises(B1Error):
                    await fresh_targets.execute(SimpleNamespace(context=parent.path,wrapper_root=ROOT),request)
                assert not attached
    asyncio.run(run_test())


def test_target_names_count_retired_candidates_and_explicit_ids_keep_owner(tmp_path,monkeypatch):
    async def run_test():
        async with live(tmp_path) as (runtime,people,parent,_):
            await setup(parent,tmp_path,monkeypatch)
            alias=await runtime.register_local(request_id=str(uuid4()),name='ALPHA',program='fixture',model='fixture')
            await runtime.core.retire(alias['agent_id'])
            targets=Targets(parent,ROOT);before=await snapshot(runtime)
            with pytest.raises(B1Error,match='TARGET_NAME_AMBIGUOUS'):
                await targets.capture(dict(session='Alpha'))
            selected=await targets.select(dict(mail_instance_id=runtime.config['instance_id'],mail_agent_id=people[0]['agent_id']))
            assert selected.public()['mail_agent_id']==people[0]['agent_id']
            with pytest.raises(B1Error,match='TARGET_RETIRED'):
                await targets.select(dict(mail_instance_id=runtime.config['instance_id'],mail_agent_id=alias['agent_id']))
            assert await snapshot(runtime)==before
    asyncio.run(run_test())


def test_host_wrapper_is_explicit_fresh_and_not_a_model_tool(tmp_path,monkeypatch):
    from agentstack_mail.fresh_proxy import PUBLISHED
    assert {'target-json','inspect','capture','jump','exit'}.isdisjoint(PUBLISHED)
    # A missing explicit context is refused by the real wrapper, before Python.
    env=dict(os.environ,AGENTSTACK_RUNTIME_MODE='fresh')
    env.pop('AGENTSTACK_FRESH_CLIENT_CONTEXT',None)
    result=subprocess.run(['/bin/bash',str(ROOT/'bin/agentstack-runtime-client'),'target-json'],
                          input='{}',text=True,capture_output=True,env=env,cwd=tmp_path,timeout=10)
    assert result.returncode==2 and result.stderr.strip()=='FRESH_CONTEXT_REQUIRED'

    async def run_test():
        async with live(tmp_path) as (_,_,parent,_):
            env.update(AGENTSTACK_FRESH_CLIENT_CONTEXT=str(parent.path),AGENTSTACK_PYTHON=sys.executable)
            for query,error in [(dict(operation='inspect',session='Alpha',endpoint='http://evil.invalid'),'FRESH_TARGET_QUERY_INVALID'),
                                (dict(operation='inspect',session='Alpha'),'FRESH_TARGET_UNAVAILABLE')]:
                done=await asyncio.to_thread(subprocess.run,
                    ['/bin/bash',str(ROOT/'bin/agentstack-runtime-client'),'target-json'],input=json.dumps(query),
                    text=True,capture_output=True,env=env,cwd=tmp_path,timeout=30)
                assert done.returncode==2 and json.loads(done.stdout)['error']==error
                assert 'registration_token' not in done.stdout
    asyncio.run(run_test())


def test_catalog_and_use_specific_inspection_keep_current_owner_and_bounded_public_rows(tmp_path,monkeypatch):
    async def run_test():
        from agentstack_mail.fresh_targets import execute
        async with live(tmp_path) as (runtime,people,parent,_):
            await setup(parent,tmp_path,monkeypatch)
            args=SimpleNamespace(context=parent.path,wrapper_root=ROOT)
            catalog=await execute(args,dict(operation='catalog'))
            assert set(catalog)=={'ok','mail_instance_id','agents','truncated'} and len(catalog['agents'])==3
            assert not catalog['truncated'] and catalog['agents'][0]==dict(session='Alpha',
                mail_instance_id=runtime.config['instance_id'],mail_agent_id=people[0]['agent_id'])
            assert all(set(row)=={'session','mail_instance_id','mail_agent_id'} for row in catalog['agents'])
            proof=await execute(args,dict(operation='inspect',session='Alpha',purpose='input'))
            assert (await execute(args,dict(operation='inspect',session='Alpha',purpose='capture',expected=proof['revision'])))==proof
            for payload,error in [(dict(operation='inspect',session='Alpha',purpose='kill'),'QUERY_INVALID'),
                    (dict(operation='inspect',session='Alpha',expected='0'*64),'TARGET_CHANGED'),
                    (dict(operation='catalog',session='Alpha'),'QUERY_INVALID')]:
                with pytest.raises(B1Error,match=error):await execute(args,payload)
            await runtime.core.retire(people[2]['agent_id'])
            assert len((await execute(args,dict(operation='catalog')))['agents'])==2
            await runtime.core.recover(people[0]['agent_id'],expected_generation=people[0]['credential_generation'],
                                       new_token='private-catalog-recovery')
            with pytest.raises(B1Error):await execute(args,dict(operation='catalog'))
    asyncio.run(run_test())



@pytest.mark.parametrize('damage',['none','terminal-present','pid-reuse','runner','provider','malformed'])
def test_terminal_inventory_keeps_recorded_process_and_identity_checks(damage):
    import time
    class Transport:
        def snapshot(self,**kwargs):
            if damage=='malformed':return {'panes':['unexpected']}
            return {'panes':[dict(terminal_id='term-fixture')] if damage=='terminal-present' else []}
    route=dict(terminal_id='term-fixture',pane=dict(pid=100),pane_process_start='pane-birth',
        runner=dict(pid=101,process_start='runner-birth'),provider=dict(pid=102,process_start='provider-birth'))
    selected=SimpleNamespace(route=route,ended=object())
    rows={999:(1,os.getuid(),'other')}
    if damage=='pid-reuse':rows[100]=(1,os.getuid(),'reused-birth')
    if damage=='terminal-present':rows[100]=(1,os.getuid(),'pane-birth')
    if damage in {'runner','provider'}:
        member=route[damage];rows[member['pid']]=(1,os.getuid(),member['process_start'])
    if damage in {'none','terminal-present'}:
        inventory=Targets._inventory(Transport(),time.monotonic()+5)
        expected=dict(category='finished',running=False,attached=None) if damage=='terminal-present' else (
            dict(category='gone',running=False,attached=False))
        assert Targets._ended_view(selected,rows,inventory)==expected
    else:
        with pytest.raises(B1Error):
            inventory=Targets._inventory(Transport(),time.monotonic()+5)
            Targets._ended_view(selected,rows,inventory)


@pytest.mark.parametrize('kind',['normal','resolved'])
@pytest.mark.parametrize('reused',[False,True])
def test_gone_terminal_display_and_cleanup_after_real_end_reader(tmp_path,monkeypatch,kind,reused):
    from agentstack_mail import fresh_end
    import time
    async def check():
        async with cleanup_fixture(tmp_path,monkeypatch) as (runtime,people,client,operator,run,row,calls,herdr,processes,state):
            uid=os.getuid()
            capture={100:(1,uid,'pane-birth',100),101:(100,uid,'runner-birth',101),102:(101,uid,'provider-birth',101)}
            row['process_observation']=fresh_end.capture_groups(dict(process_snapshot=lambda **_:capture),row)
            replace(run/delivery.ROUTE_FILE,row)
            observed={999:(1,uid,'other-birth',999)}
            processes['process_snapshot']=lambda **kwargs:(dict(observed) if kwargs.get('include_groups') else
                {pid:value[:3] for pid,value in observed.items()})
            processes['process_start']=lambda pid,**_:observed[pid][2] if pid in observed else 'absent'
            if kind=='resolved':
                (run/'ended.json').rename(run/'fixture-observed-ended.json')
                result=await asyncio.to_thread(fresh_end.resolve_ended,client,ROOT,run.name,confirm_ended=True)
                assert result['end_kind']=='resolved'
            targets=Targets(operator,ROOT);query=dict(session='Alpha')
            selected=await targets.select(query);assert selected.ended.kind==kind
            if reused:
                observed[100]=(1,uid,'different-pane-birth',100)
                with pytest.raises(B1Error):await targets.cleanup(query,mode='terminal')
                assert not any(args[0]=='close' for args,_ in calls)
            else:
                facts=targets.display_snapshot([selected],deadline=time.monotonic()+5)
                assert facts[client.context['mail_agent_id']]==dict(category='gone',running=False,attached=False)
                result=await targets.cleanup(query,mode='terminal')
                assert result['ok'] and result['effects']['terminal']=='already_absent'
                assert not any(args[0]=='close' for args,_ in calls)
    asyncio.run(check())
