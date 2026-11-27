"""Managed readiness and existing watcher over an isolated Herdr runtime."""
import asyncio
from contextlib import ExitStack
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

from agentstack_mail import fresh_delivery as delivery
from agentstack_mail.fresh_client import FreshBoundClient
from agentstack_mail.fresh_harness import readiness
from agentstack_mail.fresh_runtime import _read_private
from agentstack_mail.storage_origin_contract import B1Error
from test_fresh_delivery import TTY_EDITOR, mocked_os, prepared_route
from test_fresh_guard import live
from test_fresh_harness import fixture, entry
from test_fresh_mail import send_args
from test_fresh_notifications import rows
from test_fresh_proxy import environment

ROOT=Path(__file__).resolve().parents[3]
pytestmark = pytest.mark.usefixtures('isolated_managed_harness_home')
DSH='╭────────────╮\n⌸ ❯  ⛶\n╰────────────╯\nctx 19.5% (12.5k/64k)\n? for shortcuts'
HERMES='────────────\n❯\n────────────'


@pytest.mark.parametrize('program,text,state,empty',[
    ('dsh',DSH,'idle',True),('dsh',DSH.replace('? for shortcuts','esc to interrupt'),'work',True),
    ('dsh',DSH.replace('❯  ','❯ typed '),'idle',False),
    ('dsh','❯','unknown',False),('dsh',DSH.replace('ctx 19.5% (12.5k/64k)','unknown footer'),'unknown',True),
    ('hermes',HERMES,'idle',True),('hermes',HERMES.replace('❯','☤'),'work',True),
    ('hermes',HERMES.replace('❯','profile ❯'),'idle',True),
    ('hermes',HERMES.replace('❯','❯ typed'),'idle',False),
    ('hermes',HERMES.replace('❯','☤ typed'),'work',False),
    ('hermes',HERMES.replace('❯','⚠ ❯'),'unknown',False),('hermes','❯','unknown',False),
])
def test_native_readiness_requires_activity_and_empty_current_frame(program,text,state,empty):
    assert readiness(ROOT,text,program)==dict(state=state,input_empty=empty)


async def managed_route(client,tmp_path,monkeypatch,program):
    run,value=await prepared_route(client,tmp_path,monkeypatch)
    # A native opaque ID is valid for managed CLIs, not required to be a UUID.
    session='native-managed-'+program
    for name in ('intent.json','session.json'):
        path=run/name;row=json.loads(path.read_text());row['provider']=program
        if name=='session.json':
            old=row['native_session_id'];row['native_session_id']=session
        path.write_text(json.dumps(row))
    path=run.parent.parent/'sessions'/(old+'.json')
    row=json.loads(path.read_text());row.update(provider=program,native_session_id=session)
    path.rename(path.with_name(session+'.json'));path.with_name(session+'.json').write_text(json.dumps(row))
    return run,value


@pytest.mark.parametrize('program',['dsh','hermes'])
def test_managed_current_recipient_completion_read_ack_and_refusal(tmp_path,monkeypatch,program):
    async def run():
        async with live(tmp_path) as (runtime,people,client,_):
            saved,_=await managed_route(client,tmp_path,monkeypatch,program)
            screen=DSH if program=='dsh' else HERMES
            commands,_,_=mocked_os(monkeypatch,screen=screen)
            sent=await runtime.core.write_message('send',**send_args(runtime,people,
                auth=people[1]['auth'],recipients=[{'target_name':'Alpha'}],subject='managed-only'))
            assert (await delivery.deliver(client,ROOT))['completed']==1
            assert any(args[0]=='enter' for args,_ in commands)
            facts,pairs=await rows(runtime)
            assert facts[0]['completed_ts'] and pairs==[(sent['message_id'],people[0]['agent_id'],None,None)]
            assert (await delivery.deliver(client,ROOT))['completed']==0
            await runtime.core.write_message('send',**send_args(runtime,people,request_id='pending-second',
                auth=people[1]['auth'],recipients=[{'target_name':'Alpha'}],subject='stay-pending'))
            for invalid in (screen.replace('❯','❯ typed'), 'unrecognized screen'):
                rejected,_,_=mocked_os(monkeypatch,screen=invalid)
                with pytest.raises(B1Error,match='FRESH_TERMINAL_TARGET_NOT_READY'):await delivery.deliver(client,ROOT)
                assert not any(args[0]=='prepare' for args,_ in rejected)
            from agentstack_mail.fresh_runtime import _write_private
            _write_private(saved/'ended.json',dict(launch_id=saved.name,exit_code=0))
            with pytest.raises(B1Error,match='FRESH_TERMINAL_TARGET_ENDED'):await delivery.deliver(client,ROOT)
            facts,pairs=await rows(runtime)
            assert facts[1]['completed_ts'] is None and all(pair[2:]==(None,None) for pair in pairs)
    asyncio.run(run())


@pytest.mark.parametrize('program',['dsh','hermes'])
def test_external_managed_child_existing_watcher_private_herdr(tmp_path,program):
    """Real child launcher, native hook plugins, Herdr and Mail watcher."""
    from test_fresh_child import private_herdr
    async def run():
        async with live(tmp_path) as (runtime,people,parent,_):
            root,manifest,model,cleanup=fixture(program,tmp_path,parent.context['mail_agent_id'])
            stack=ExitStack()
            try:
                terminal=stack.enter_context(private_herdr())
                control=tmp_path/'control';control.write_text('ready')
                ready=tmp_path/'ready';received=tmp_path/'received.jsonl'
                # Only the fixture's synthetic native is replaced; receipts stay tied to its bytes.
                template=json.loads(Path(json.loads(manifest.read_text())['harnesses'][program]['config_file']).read_text())
                binary=Path(template['node' if program=='dsh' else 'hermes_executable'])
                native=binary.read_text().replace('session=str(uuid.uuid4())','session='+repr('native-managed-'+program))
                paths=dict(TEST_CONTROL=str(control),TEST_READY=str(ready),TEST_RECEIVED=str(received))
                native+='\n'+f'program={program!r};default_style="ready"\nos.environ.update({paths!r})\n'+TTY_EDITOR
                binary.write_text(native)
                if program=='dsh':
                    evidence=Path(template['runtime']).parent/'evidence/node-runtime.json'
                    value=json.loads(evidence.read_text())
                    import hashlib
                    value['sha256']=hashlib.sha256(binary.read_bytes()).hexdigest();evidence.write_text(json.dumps(value))
                result=await entry(parent,root,'bin/agentstack-preregister-child',
                    '--child-client-name','worker','--name','ManagedChild','--program',program,'--model',model,
                    '--task-description','managed notification','--manifest',manifest,'--backend','strata','--prepare-only')
                assert result.returncode==0,result.stdout+result.stderr
                child=FreshBoundClient(json.loads(result.stdout)['context_path'])
                work=tmp_path/'work';work.mkdir();task=tmp_path/'task.md';task.write_text('literal managed notification task')
                env=environment(parent,AGENTSTACK_RUNTIME_MODE='fresh',AGENTSTACK_PYTHON=sys.executable,LC_ALL='C')
                argv=['/bin/bash',str(root/'hooks/spawn_child.sh'),'--child-client-name','worker','--embed-task',
                    '--task-file',str(task),'--harness',program,'--backend','strata','--resources','note.py',str(work)]
                driver=tmp_path/'parent.py'
                driver.write_text('import json,pathlib,subprocess,time\nr=subprocess.run('+repr(argv)+',capture_output=True,text=True,timeout=60)\n'
                    +'pathlib.Path('+repr(str(tmp_path/'spawn.json'))+').write_text(json.dumps(dict(returncode=r.returncode,stdout=r.stdout,stderr=r.stderr)))\ntime.sleep(180)\n')
                await asyncio.to_thread(terminal.launch,'parent',work,[sys.executable,str(driver)],env)
                other=await asyncio.to_thread(terminal.launch,'neighbor',work,['/bin/cat'])
                deadline=time.monotonic()+75
                while not ready.exists():
                    assert not list((child.path.parent/'launch/runs').glob('*/ended.json')), 'fixture provider ended before opening its editor'
                    assert time.monotonic()<deadline,(tmp_path/'spawn.json').read_text() if (tmp_path/'spawn.json').exists() else terminal.snapshot()
                    await asyncio.sleep(.1)
                base=child.path.parent/'launch';current=_read_private(base/'current.json')['launch_id'];run=base/'runs'/current
                while not (run/delivery.ROUTE_FILE).exists():
                    assert time.monotonic()<deadline;await asyncio.sleep(.05)
                observed=_read_private(run/delivery.ROUTE_FILE);native_receipt=_read_private(run/'session.json')
                assert native_receipt['native_session_id']=='native-managed-'+program
                async def once():
                    watcher=dict(env);watcher.pop('AGENTSTACK_FRESH_CLIENT_CONTEXT',None)
                    done=await asyncio.to_thread(subprocess.run,['/bin/bash',str(root/'hooks/watch_agent_mail_signals.sh'),
                        '--fresh-config',str(runtime.root/'config.json'),'--once'],env=watcher,capture_output=True,text=True,timeout=60)
                    with (tmp_path/'watcher.jsonl').open('a') as output:
                        output.write(json.dumps(dict(returncode=done.returncode,stdout=done.stdout,stderr=done.stderr))+'\n')
                    return done
                await parent.call('send_message',dict(recipients=[{'target_agent_id':child.context['mail_agent_id']}],subject='managed-pane-only',body_md='Private fixture notification.'))
                first=await once()
                assert first.returncode==0,(first.stdout,repr(terminal.read(delivery.observed_terminal(terminal,observed))))
                assert any(row.get('completed')==1 and row['mail_agent_id']==child.context['mail_agent_id'] for row in json.loads(first.stdout)['routes'])
                while not received.exists():
                    assert time.monotonic()<deadline;await asyncio.sleep(.05)
                messages=[json.loads(line) for line in received.read_text().splitlines()]
                assert len(messages)==1 and 'managed-pane-only' in messages[0]['text']
                assert messages[0]['session']==native_receipt['native_session_id']
                assert 'managed-pane-only' not in terminal.read(other)
                again=await once();assert again.returncode==0
                assert not any(row.get('completed') for row in json.loads(again.stdout)['routes'])
                await parent.call('send_message',dict(recipients=[{'target_agent_id':child.context['mail_agent_id']}],subject='stay-pending',body_md='Private fixture pending notification.'))
                for mode in ('typed','unknown'):
                    control.write_text(mode);await asyncio.sleep(.3)
                    rejected=await once();assert rejected.returncode==1 and 'FRESH_TERMINAL_TARGET_NOT_READY' in rejected.stdout
                    assert len(received.read_text().splitlines())==1
                facts,pairs=await rows(runtime)
                own=[row for row in facts if row['agent_id']==child.context['mail_agent_id']]
                assert len(own)==2 and own[0]['completed_ts'] and own[1]['completed_ts'] is None
                assert all(pair[2:]==(None,None) for pair in pairs)
                live_terminal=delivery.observed_terminal(terminal,observed)
                await asyncio.to_thread(terminal.close,live_terminal)
                stale=await once();assert not any(row.get('completed') for row in json.loads(stale.stdout)['routes'])
            finally:
                stack.close()
                cleanup()
    asyncio.run(run())
