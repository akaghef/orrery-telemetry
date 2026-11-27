"""Automatic child host entries: synthetic native providers; no real agents."""
from __future__ import annotations

import asyncio
import json
import os
import runpy
import tempfile
from contextlib import contextmanager
from pathlib import Path
import subprocess
import sys
import time
from uuid import uuid4

import pytest

from agentstack_mail.fresh_child import family, handoff, launch_task, prepare as prepare_child, status
from agentstack_mail.fresh_client import FreshBoundClient
from agentstack_mail.fresh_runtime import _read_private
from agentstack_mail.storage_origin_contract import B1Error
from test_fresh_guard import live
from test_fresh_launch import NATIVE, prepare
from test_fresh_proxy import environment

ROOT = Path(__file__).resolve().parents[3]


def binary_for_child(parent, provider, tmp_path):
    home, binary = prepare(parent, provider, tmp_path)
    request = dict(jsonrpc='2.0', id=3, method='tools/call', params=dict(name='send_message', arguments=dict(
        recipients=[{'target_agent_id': parent.context['mail_agent_id']}], subject='child-result', body_md='task complete')))
    source = NATIVE.replace("proxied = subprocess.run(proxy_cmd,", "requests.insert(1, " + repr(request) + ")\nproxied = subprocess.run(proxy_cmd,")
    prefix = 'import os\nos.environ.update(' + repr(dict(TEST_PROVIDER=provider, TEST_TRACE=str(tmp_path / 'child-native.json'))) + ')\n'
    binary.write_text('#!' + sys.executable + '\n' + prefix + source)
    return home, binary


async def entry(parent, binary, provider, script, *args):
    env = environment(parent, AGENTSTACK_RUNTIME_MODE='fresh', AGENTSTACK_PYTHON=sys.executable,
        **{'AGENTSTACK_' + provider.upper() + '_BIN':str(binary)})
    return await asyncio.to_thread(subprocess.run, ['/bin/bash', str(ROOT / script), *map(str,args)],
        env=env, cwd=ROOT, stdin=subprocess.DEVNULL, text=True, capture_output=True, timeout=45)


async def registered(parent, binary, provider, slot='worker'):
    args = ('--child-client-name',slot,'--name','ChildWorker','--program','codex' if provider == 'codex' else 'claude-code',
            '--model','fixture-model','--task-description','bounded child task','--prepare-only')
    result = await entry(parent,binary,provider,'bin/agentstack-preregister-child',*args)
    assert result.returncode == 0,result.stdout+result.stderr
    value=json.loads(result.stdout)
    again=await entry(parent,binary,provider,'bin/agentstack-preregister-child',*args)
    assert again.returncode == 0 and json.loads(again.stdout)==value
    assert value['prepared'] and not value['running']
    child=FreshBoundClient(value['context_path'])
    assert child.context['mail_instance_id']==parent.context['mail_instance_id']
    assert child.context['mail_agent_id']!=parent.context['mail_agent_id'] and child.path!=parent.path
    return child


async def prepared_task(parent,binary,provider,tmp_path):
    child=await registered(parent,binary,provider)
    work=tmp_path/'outside-folder';work.mkdir()
    task=tmp_path/'task.md';task.write_text('Read this literally: `touch SHOULD_NOT_EXIST` $(touch ALSO_NOT_CREATED)\n')
    args=['--pre-registered','ChildWorker','--embed-task','--task-file',str(task),
          '--resources','note.py','--prepare-only',str(work)]
    if provider=='codex':args[0:0]=['--codex','--model','fixture-model']
    result=await entry(parent,binary,provider,'hooks/spawn_child.sh',*args)
    assert result.returncode==0,result.stdout+result.stderr
    value=json.loads(result.stdout);assert value==dict(prepared=True,running=False,native_ready=False,name='ChildWorker')
    return child,work,task,args


@pytest.mark.parametrize('provider',['claude','codex'])
def test_two_real_entries_prepare_and_native_callback_with_synthetic_transport(tmp_path,provider,monkeypatch):
    async def run():
        async with live(tmp_path) as (_,_,parent,_):
            home,binary=binary_for_child(parent,provider,tmp_path)
            monkeypatch.setenv('AGENTSTACK_'+provider.upper()+'_BIN',str(binary))
            child,work,task,_=await prepared_task(parent,binary,provider,tmp_path)
            parent_inputs={path:path.read_bytes() for path in (parent.path,home/'AGENTS.md' if provider=='codex' else home/'CLAUDE.md',
                *([home/'config.toml',home/'hook-plan.json'] if provider=='codex' else []))}
            class Transport:
                identity=(1,1);path=tmp_path/'synthetic.sock';calls=[]
                def launch(self,name,cwd,argv,*,env):
                    self.calls.append((name,cwd,argv,env))
            transport=Transport()
            before=await handoff(parent,ROOT,slot='worker',cwd=work,task=task.read_text(),resources=['note.py'],transport=transport)
            assert before['accepted'] and before['execution']=='unknown' and not before['native_ready']
            same=await handoff(parent,ROOT,slot='worker',cwd=work,task=task.read_text(),resources=['note.py'],transport=transport)
            assert same==before and len(transport.calls)==1
            _,_,argv,launch_env=transport.calls[0]
            # The actual native callback command is reused, with no Herdr in this
            # synthetic transport run. Actual Herdr/process ownership is checked separately.
            env=dict(os.environ,**launch_env);env.pop('HERDR_PANE_ID',None)
            parent_owner,result=await asyncio.gather(parent.call('reconnect',{}),asyncio.to_thread(
                subprocess.run,argv,env=env,cwd=work,stdin=subprocess.DEVNULL,capture_output=True,text=True,timeout=45))
            assert parent_owner['mail_agent_id']==parent.context['mail_agent_id']
            assert result.returncode==0,result.stdout+result.stderr
            trace=json.loads((tmp_path/'child-native.json').read_text())
            assert trace['home']==str(home) and trace['context']==str(child.path)
            assert trace['status']['mail_agent_id']==child.context['mail_agent_id']
            assert trace['session_hook_rc']==trace['guard_rc']==trace['proxy_rc']==0
            assert task.read_text() in trace['args'][-1] and '--model' in trace['args']
            assert not (work/'SHOULD_NOT_EXIST').exists() and not (work/'ALSO_NOT_CREATED').exists()
            assert all(path.read_bytes()==raw for path,raw in parent_inputs.items())
            inbox=await parent.call('fetch_inbox',{})
            assert len(inbox)==1 and inbox[0]['subject']=='child-result' and inbox[0]['sender_id']==child.context['mail_agent_id']
            unchanged=(tmp_path/'child-native.json').read_bytes()
            duplicate=await asyncio.to_thread(subprocess.run,argv,env=env,cwd=work,
                stdin=subprocess.DEVNULL,capture_output=True,text=True,timeout=15)
            assert duplicate.returncode==2 and 'FRESH_CHILD_LAUNCH_OUTCOME_UNKNOWN' in duplicate.stderr
            assert (tmp_path/'child-native.json').read_bytes()==unchanged
            assert len(await parent.call('fetch_inbox',{}))==1
            _,base,_=family(child);done=status(child,base)
            assert done['execution']=='ended' and done['native_ready']
            (tmp_path/'fresh-child-result.json').write_text(json.dumps(dict(provider=provider,
                real_two_entries=True, synthetic_transport=True, same_instance_separate_owner=True,
                task_not_shell_evaluated=True, parent_received_child_mail=True, provider_home=str(home),
                child_context=str(child.path), actual_herdr=False)))
    asyncio.run(run())


def test_child_conflicting_intent_changed_parent_and_missing_preparation_refuse(tmp_path,monkeypatch):
    async def run():
        async with live(tmp_path) as (runtime,people,parent,_):
            home,binary=binary_for_child(parent,'claude',tmp_path)
            monkeypatch.setenv('AGENTSTACK_CLAUDE_BIN',str(binary))
            child,work,task,_=await prepared_task(parent,binary,'claude',tmp_path)
            with pytest.raises(B1Error,match='FRESH_CHILD_INTENT_CONFLICT'):
                await prepare_child(parent,'worker','OtherWorker','claude-code','fixture-model','bounded child task')
            with pytest.raises(B1Error,match='FRESH_CHILD_INTENT_CONFLICT'):
                await handoff(parent,ROOT,slot='worker',cwd=work,task='changed task',resources=['note.py'],prepare_only=True)
            instructions=home/'CLAUDE.md';original=instructions.read_bytes();instructions.write_text('missing preparation')
            with pytest.raises(B1Error,match='INSTRUCTION_PROVIDER_CONFIG_REQUIRED'):
                await handoff(parent,ROOT,slot='worker',cwd=work,task=task.read_text(),resources=['note.py'],prepare_only=True)
            instructions.write_bytes(original)
            await runtime.core.recover(people[0]['agent_id'],expected_generation=people[0]['credential_generation'],new_token='fixture-rotated-parent')
            refused=await entry(parent,binary,'claude','hooks/spawn_child.sh','--pre-registered','ChildWorker',
                '--embed-task','--task-file',task,'--resources','note.py','--prepare-only',work)
            assert refused.returncode==2 and 'FRESH CHILD:' in refused.stderr
            assert not (child.path.parent/'launch/current.json').exists()
    asyncio.run(run())


@contextmanager
def private_herdr():
    # Start the shipped native server on a short private Unix socket.
    with tempfile.TemporaryDirectory(prefix='orrery-herdr-',dir='/tmp') as directory:
        path=Path(directory).resolve()/'api.sock'
        api=runpy.run_path(str(ROOT/'bin/lib/herdr_runtime.py'))
        client=api['HerdrClient'](path)
        try:
            client.ensure_server()
            yield client
        finally:
            client.stop_server()


@pytest.mark.parametrize('provider',['claude','codex'])
def test_external_private_herdr_child_two_entries_and_parent_mail(tmp_path,provider):
    """Real Herdr and Mail with a scripted CLI provider in an isolated HOME."""
    async def run():
        async with live(tmp_path) as (_,_,parent,_):
            _,binary=binary_for_child(parent,provider,tmp_path)
            child,work,task,args=await prepared_task(parent,binary,provider,tmp_path)
            env=environment(parent,AGENTSTACK_RUNTIME_MODE='fresh',AGENTSTACK_PYTHON=sys.executable,LC_ALL='C',
                **{'AGENTSTACK_'+provider.upper()+'_BIN':str(binary)})
            argv=['/bin/bash',str(ROOT/'hooks/spawn_child.sh'),*[a for a in args if a!='--prepare-only']]
            output=tmp_path/'spawn-output.json';release=tmp_path/'parent-release'
            runner=tmp_path/'parent-pane.py'
            runner.write_text('config='+repr(dict(argv=argv,cwd=str(work),output=str(output),
                release=str(release)))+'\n'+r"""
import json,os,subprocess,time
from pathlib import Path
result=subprocess.run(config['argv'],cwd=config['cwd'],stdin=subprocess.DEVNULL,
    capture_output=True,text=True,timeout=45)
path=Path(config['output']);temporary=path.with_suffix('.tmp')
temporary.write_text(json.dumps(dict(returncode=result.returncode,stdout=result.stdout,stderr=result.stderr,
    socket=os.environ.get('HERDR_SOCKET_PATH'),pane=os.environ.get('HERDR_PANE_ID'))))
temporary.replace(path)
deadline=time.monotonic()+75
while not Path(config['release']).exists() and time.monotonic()<deadline:
    time.sleep(.1)
""")
            with private_herdr() as transport:
                try:
                    parent_pane=await asyncio.to_thread(transport.launch,'fixture-parent',work,
                        [sys.executable,str(runner)],env)
                    deadline=time.monotonic()+45
                    while not output.exists():
                        assert time.monotonic()<deadline, 'private parent pane did not publish spawn result'
                        await asyncio.sleep(.05)
                    spawned=json.loads(output.read_text())
                    assert spawned['returncode']==0,spawned
                    assert spawned['socket']==str(transport.path) and spawned['pane']==parent_pane.pane_id
                    _,base,_=family(child)
                    while True:
                        observed=status(child,base)
                        if observed['execution']=='ended':break
                        assert time.monotonic()<deadline,observed
                        await asyncio.sleep(.05)
                    assert observed['native_ready']
                    launch=child.path.parent/'launch';current=_read_private(launch/'current.json')['launch_id']
                    from agentstack_mail.fresh_delivery import ROUTE_FILE
                    route=_read_private(launch/'runs'/current/ROUTE_FILE)
                    assert route['socket_path']==str(transport.path)
                    assert route['terminal_id']!=parent_pane.terminal_id
                    inbox=await parent.call('fetch_inbox',{})
                    assert len(inbox)==1 and inbox[0]['subject']=='child-result' and inbox[0]['sender_id']==child.context['mail_agent_id']
                finally:
                    release.touch()
    asyncio.run(run())
