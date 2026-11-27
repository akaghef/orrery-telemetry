"""Actual S2c management socket and isolated Herdr; shell fixtures only."""
import json
import os
from pathlib import Path
import runpy
import select
import signal
import subprocess
import sys
import tempfile
import pytest
from test_global_runtime_client_s2a import api,context
from test_global_runtime_delivery import server
from _herdr_global import instance, live_evidence, wait_for_screen

ROOT=Path(__file__).resolve().parents[1]
HERDR=api['runtime_herdr_api']()
TARGET=runpy.run_path(str(ROOT/'bin/lib/runtime_target.py'))

@pytest.fixture
def target(server,monkeypatch,request,tmp_path):
    client=context(server,window=False)
    client.save_metadata('claude-code','fixture-model')
    has_editor=getattr(request,'param',False)
    received=tmp_path/'target-submissions.jsonl'
    prompt_editor=Path(__file__).with_name('_herdr_prompt_editor.py')
    framed=['--framed'] if has_editor=='framed' else []
    argv=([sys.executable,str(prompt_editor),str(received),*framed] if has_editor else
          [sys.executable,'-c','import time; print("fixture first"); print("fixture second",flush=True); time.sleep(60)'])
    with instance(api,client) as transport:
        terminal=transport.launch('Beta',client.isolation,argv)
        live=publish_live(client,terminal,'fixture-session')
        operator=HERDR['module_api']('runtime_operator')['RuntimeOperator'](server['config_path'],api=api)
        targets=TARGET['Targets'](operator,api=dict(api),transport_api=HERDR)
        expected='❯' if has_editor else 'fixture second'
        wait_for_screen(transport,terminal,lambda screen:expected in screen)
        yield dict(client=client,targets=targets,transport=transport,terminal=terminal,
                   live=live,server=server,pane=terminal.pane_id,received=received)


def publish_live(client, terminal, session, **extra):
    directory=client.runtime_dir/'live-sessions'
    directory.mkdir(mode=0o700,exist_ok=True)
    live=live_evidence(api,client,terminal,session,**extra)
    api['atomic_json'](directory/(session+'.json'),live)
    return live


def mutable_capture(monkeypatch,target,get_text):
    """Inject display/fault evidence only at the terminal read."""
    monkeypatch.setattr(type(target['transport']),'read',lambda *_args,**_kwargs:get_text())


def record_submission(monkeypatch, *, fail_key=lambda:False):
    """Capture the asked-for input effects, with real admission and locks."""
    submission=HERDR['module_api']('pane_submission')
    frame_type=submission['Frame']
    effects=[]

    class Editor:
        def __init__(self,channel,terminal,*,admit):
            self.channel=channel
            self.terminal=terminal
            self.admit=admit
            self.draft=''

        def capture(self):
            terminal=self.terminal
            return frame_type(self.channel.path,terminal.server_pid,terminal.pane_id,
                terminal.pid,self.draft,False,selected=bool(self.draft),editor='claude',
                bracketed=True,selected_command=self.draft or None,
                terminal_id=terminal.terminal_id,process_start=terminal.process_start,
                socket_epoch=terminal.socket_identity,server_start=terminal.server_start)

        def prepare(self,text):
            return True

        def paste(self,text):
            if not self.admit():
                return False
            self.draft=text
            effects.append(('paste',self.terminal.pane_id,text))
            return True

        def press_key(self,key):
            if not self.admit():
                return False
            effects.append(('key',self.terminal.pane_id,key))
            if fail_key():
                return False
            self.draft=''
            return True

        def discard(self):
            pass

    monkeypatch.setitem(submission,'HerdrEditor',Editor)
    return effects


def root_bytes(client):
    return {str(p.relative_to(client.client_root)):p.read_bytes() for p in client.client_root.rglob('*') if p.is_file()}


def test_operator_standalone_actual_socket_is_readonly_and_owner_attach_is_refused(target):
    before=root_bytes(target['client'])
    value,name=target['targets'].execute('target',2,operator=True)
    assert name=='target.success'
    assert value['target']['socket_path']==str(target['transport'].path)
    assert value['target']['agent_name']=='Beta' and value['target']['launch'] is None
    assert value['target']['kind']=='standalone-herdr'
    assert root_bytes(target['client'])==before
    target['targets'].emit(value,name)
    with pytest.raises(HERDR['TargetError'],match='^OPERATOR_CONFIRMATION_REQUIRED$'):
        target['targets'].execute('attach',2,context=target['client'].path,print_only=True)


def test_capture_limit_boundaries_and_truncation_are_literal(target):
    with pytest.raises(HERDR['TargetError'],match='^HERDR_TARGET_INPUT_INVALID$'):
        target['targets'].execute('capture',2,operator=True,lines=1001)
    value,name=target['targets'].execute('capture',2,operator=True,lines=1)
    assert name=='capture.success' and value['capture']['max_lines']==1
    assert value['capture']['truncated'] is True and len(value['capture']['text'].splitlines())<=1
    target['targets'].emit(value,name)


def test_owner_target_requires_existing_same_token_and_parent_proof(target):
    value,name=target['targets'].execute('target',2,context=target['client'].path)
    assert value['principal']['kind']=='owner' and 'attach' not in value['next_operations']
    assert 'fixture-owner-two' not in json.dumps(value)
    with pytest.raises(HERDR['TargetError'],match='^HERDR_TARGET_NOT_IDLE$'):
        target['targets'].execute('send-compact',2,context=target['client'].path,expected=value['state_sha256'])


def test_missing_and_busy_operation_mutex_never_creates_a_replacement(target):
    lock=target['client'].outputs['operation_lock'];lock.unlink()
    with pytest.raises(api['ClientError'],match='^OBSERVATION_MUTEX_UNAVAILABLE$'):
        target['targets'].execute('target',2,operator=True)
    assert not lock.exists()


def test_duplicate_identity_roots_are_not_selected_by_name(target):
    client=target['client'];other=client.client_root.with_name('second');other.mkdir(mode=0o700)
    api['atomic_json'](other/'runtime-client.json',client.config)
    with pytest.raises(HERDR['TargetError'],match='^GLOBAL_TARGET_OWNERSHIP_UNKNOWN$'):
        target['targets'].execute('target',2,operator=True)


def test_attach_print_matches_exec_and_stderr_admission(target,capsys):
    value,name=target['targets'].execute('attach',2,operator=True,read_only=True,print_only=True)
    assert value['target']['argv'][1:5]==['terminal','session','observe',target['terminal'].terminal_id]
    calls=[]
    target['targets'].execute('attach',2,operator=True,read_only=True,exec_fn=lambda *args:calls.append(args))
    output=capsys.readouterr()
    assert output.out==''
    assert json.loads(output.err)['phase']=='admitted'
    assert calls[0][1]==value['target']['argv']
    assert calls[0][2]['HERDR_SOCKET_PATH']==str(target['transport'].path)


def test_cli_read_only_attach_renders_real_native_stream(target):
    command=[sys.executable,str(ROOT/'bin/lib/runtime_client.py'),'attach',
             '--operator','--runtime-mode','global','--server-config',
             str(target['server']['config_path']),'--agent-id','2','--read-only']
    with subprocess.Popen(command,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.PIPE) as process:
        try:
            ready,_,_=select.select([process.stdout],[],[],15)
            assert ready,'native read-only attach produced no terminal frames'
            output=os.read(process.stdout.fileno(),65536)
            assert b'fixture second' in output
            assert b'\x1b[' in output
            assert b'"type":"terminal.frame"' not in output
        finally:
            if process.poll() is None:
                process.send_signal(signal.SIGINT)
            _,err=process.communicate(timeout=10)
        assert process.returncode==130,err.decode(errors='replace')


def test_same_pane_number_from_wrong_endpoint_is_a_negative_control(target,monkeypatch):
    resolver=target['targets']
    with tempfile.TemporaryDirectory(prefix='r2-other-',dir=Path('/tmp').resolve()) as root:
        wrong=type(target['transport'])(Path(root)/'herdr.sock')
        wrong.ensure_server()
        try:
            pane=wrong.launch('Beta',target['client'].isolation,['/bin/sleep','60'])
            assert pane.pane_id==target['terminal'].pane_id
            with monkeypatch.context() as patch:
                patch.setitem(HERDR['live_target'].__globals__,'client',lambda *args,**kw:wrong)
                with pytest.raises(HERDR['TargetError'],match='^HERDR_TARGET_CHANGED$'):
                    resolver.execute('target',2,operator=True)
            result,_=resolver.execute('target',2,operator=True)
            assert result['target']['terminal_id']==target['terminal'].terminal_id
        finally:
            wrong.stop_server()


@pytest.mark.parametrize('text,reason',[
 ('✻ Worked for 6s · done 6:39 PM\n❯\nctx: 14% used',None),
 ('✳ Stewing… (18s · ↓ 1.1k tokens)\n❯\nctx: 33% used','HERDR_TARGET_NOT_IDLE'),
 ('❯ synthetic suggestion\nctx: 21% used','HERDR_TARGET_INPUT_NOT_EMPTY'),
 ('❯ Try "fix lint errors"','HERDR_TARGET_INPUT_NOT_EMPTY'),
 ('Do you want to run this command?\n❯ 1. Yes','HERDR_TARGET_NOT_IDLE'),
])
def test_parent_actual_management_proof_compact_waits_for_empty_idle(target,monkeypatch,text,reason):
    parent=target['client'];prepared=parent.prepare_child(dict(child_client_name='child',name='ChildAlpha',program='claude-code',model='fixture-model',workdir=str(target['server']['root'])))
    child=api['RuntimeClient'](parent.clients_parent/'child'/api['CLIENT_LAYOUT']['context'])
    terminal=target['transport'].launch('ChildAlpha',child.isolation,['/bin/sleep','60'])
    child.save_metadata('claude-code','fixture-model')
    publish_live(child,terminal,'child-session')
    mutable_capture(monkeypatch,target,lambda:text)
    commands=record_submission(monkeypatch)
    targets=target['targets'];aid=child.identity['agent_id']
    first=targets.resolve(aid,context=parent.path)
    assert first['principal']['kind']=='parent'
    if reason:
        with pytest.raises(HERDR['TargetError'],match='^'+reason+'$'):
            targets.execute('send-compact',aid,context=parent.path,expected=first['state_sha256'])
        assert commands==[]
    else:
        result,name=targets.execute('send-compact',aid,context=parent.path,expected=first['state_sha256'])
        assert name=='compact.submitted' and result['phase']=='submitted'
        assert commands==[('paste',terminal.pane_id,'/compact'),('key',terminal.pane_id,'enter')]
        targets.emit(result,name)


@pytest.mark.parametrize('target',['framed'],indirect=True)
def test_global_compact_submits_guarded_slash_through_a_real_herdr_editor(target):
    resolver=target['targets']
    first=resolver.resolve(2,operator=True)
    assert first['compact_readiness']=={'state':'idle','input_empty':True,'context_used_percent':14}
    result,name=resolver.execute('send-compact',2,operator=True,confirm=lambda:True,expected=first['state_sha256'])
    assert name=='compact.submitted' and result['phase']=='submitted'
    assert [json.loads(line) for line in target['received'].read_text().splitlines()]==['/compact']


def test_explicit_dedicated_proof_never_borrows_same_named_default_workspace(target,monkeypatch):
    import uuid
    client=target['client']
    launch=dict(kind='orrery-global-launch-intent-v1',launch_id=str(uuid.uuid4()),receipt_nonce=str(uuid.uuid4()),
        phase='running',provider='claude',launch_kind='startup',cwd=str(client.isolation),
        task_sha256='0'*64,error=None,operator_resolution=None,terminal_transport='global-instance')
    api['atomic_json'](client.outputs['launch'],launch)
    publish_live(client,target['terminal'],'fixture-session',launch_id=launch['launch_id'],receipt_nonce=launch['receipt_nonce'])
    with tempfile.TemporaryDirectory(prefix='r2-clone-',dir=Path('/tmp').resolve()) as root:
        default=type(target['transport'])(Path(root)/'herdr.sock')
        default.ensure_server()
        try:
            default.launch('Beta',client.isolation,['/bin/sleep','60'])
            monkeypatch.setenv('AGENTSTACK_HERDR_SOCKET',str(default.path))
            value,_=target['targets'].execute('target',2,operator=True)
            assert value['target']['transport']=='global-instance' and value['target']['socket_path']==str(target['transport'].path)
            assert value['target']['agent_name']=='Beta' and value['target']['terminal_id']==target['terminal'].terminal_id
        finally:
            default.stop_server()


def test_same_target_with_two_authorized_principals_invalidates_old_digest(target):
    resolver=target['targets'];client=target['client']
    owner=resolver.resolve(2,context=client.path);operator=resolver.resolve(2,operator=True)
    assert owner['target']==operator['target']
    assert owner['state_sha256']!=operator['state_sha256']


def test_retired_owner_effect_refused_but_current_operator_proof_is_readable(target):
    client=target['client'];client.call('retire_agent',{})
    value,_=target['targets'].execute('target',2,operator=True)
    assert value['target']['agent_id']==2 and 'send-compact' not in value['next_operations']
    with pytest.raises(HERDR['TargetError'],match='^OWNER_REQUIRED$'):
        target['targets'].execute('target',2,context=client.path)
    with pytest.raises(HERDR['TargetError'],match='^TARGET_UNAVAILABLE$'):
        target['targets'].execute('send-compact',2,operator=True,expected=value['state_sha256'],confirm=lambda:True)


def test_non_herdr_standalone_has_no_invented_launch_or_capture_argv(target):
    path=target['client'].runtime_dir/'live-sessions/fixture-session.json'
    api['atomic_json'](path,{**target['live'],'terminal':None})
    value,_=target['targets'].execute('target',2,operator=True)
    assert value['target']['kind']=='standalone-process'
    assert value['target']['argv']==[] and value['target']['socket_path'] is None
    with pytest.raises(HERDR['TargetError'],match='^HERDR_TARGET_UNAVAILABLE$'):
        target['targets'].execute('capture',2,operator=True)


def test_old_terminal_receipt_cannot_adopt_a_new_native_terminal(target):
    path=target['client'].runtime_dir/'live-sessions/fixture-session.json'
    old={**target['live'],'pane_id':'%1'}
    old.pop('terminal')
    api['atomic_json'](path,old)
    with pytest.raises(HERDR['TargetError'],match='^GLOBAL_TARGET_OWNERSHIP_UNKNOWN$'):
        target['targets'].execute('capture',2,operator=True)
    assert api['read_json'](path)==old
    assert target['transport'].refresh(target['terminal']).terminal_id==target['terminal'].terminal_id


def test_app_desktop_metadata_is_not_current_provider_proof(target):
    path=target['client'].runtime_dir/'live-sessions/fixture-session.json'
    api['atomic_json'](path,{**target['live'],'app_state':'working','app_subagent':False})
    with pytest.raises(HERDR['TargetError'],match='^HERDR_TARGET_UNAVAILABLE$'):
        target['targets'].execute('target',2,operator=True)


def test_changed_prose_keeps_compact_digest_but_changed_context_invalidates(target,monkeypatch):
    screen={'text':'first reply\n❯\nctx: 14% used'}
    mutable_capture(monkeypatch,target,lambda:screen['text'])
    resolver=target['targets']
    before=resolver.resolve(2,operator=True)
    screen['text']='different reply\n❯\nctx: 14% used'
    after=resolver.resolve(2,operator=True)
    assert after['compact_readiness']==before['compact_readiness']
    assert after['state_sha256']==before['state_sha256']
    screen['text']='different reply\n❯\nctx: 15% used'
    with pytest.raises(HERDR['TargetError'],match='^RESOLUTION_DIGEST_MISMATCH$'):
        resolver.execute('send-compact',2,operator=True,confirm=lambda:True,expected=before['state_sha256'])


def test_unknown_compact_submission_does_not_retry_or_write_a_journal(target,monkeypatch):
    mutable_capture(monkeypatch,target,lambda:'❯\nctx: 14% used')
    commands=record_submission(monkeypatch,fail_key=lambda:True)
    resolver=target['targets'];before=root_bytes(target['client']);value=resolver.resolve(2,operator=True)
    with pytest.raises(HERDR['TargetError'],match='^HERDR_OPERATION_OUTCOME_UNKNOWN$'):
        resolver.execute('send-compact',2,operator=True,confirm=lambda:True,expected=value['state_sha256'])
    assert commands==[('paste',target['pane'],'/compact'),('key',target['pane'],'enter')]
    assert root_bytes(target['client'])==before
    # Readback is permitted; it does not retry the submitted bytes.
    resolver.execute('target',2,operator=True)
    assert len(commands)==2


@pytest.mark.parametrize('operation',['capture','attach'])
def test_moving_terminal_prose_preserves_actual_capture_attach(target,monkeypatch,operation):
    count=iter(range(50))
    mutable_capture(monkeypatch,target,lambda:f'* Stewing ({next(count)}s)\n❯\nctx: 14% used')
    calls=[]
    result=target['targets'].execute(operation,2,operator=True,exec_fn=lambda *args:calls.append(args))
    if operation=='capture':assert result[1]=='capture.success'
    else:assert len(calls)==1


def test_actual_compact_rejects_pid_reuse_during_last_capture_before_send(target,monkeypatch):
    live=target['terminal']
    state={'start':live.process_start,'captures':0}
    target['targets'].api['process_start']=lambda *_args,**_kw:state['start']
    def changed():
        state['captures']+=1
        if state['captures']==3:
            state['start']='replacement-start'
        return '❯\nctx: 14% used'
    mutable_capture(monkeypatch,target,changed)
    effects=record_submission(monkeypatch)
    first=target['targets'].resolve(2,operator=True)
    with pytest.raises(HERDR['TargetError'],match='^HERDR_TARGET_CHANGED$'):
        target['targets'].execute('send-compact',2,operator=True,confirm=lambda:True,expected=first['state_sha256'])
    assert effects==[]



def test_actual_global_resume_open_accepts_changing_display(target,monkeypatch):
    from dashboard.global_backend import Backend
    from types import SimpleNamespace
    opened=[]
    count=iter(range(50))
    mutable_capture(monkeypatch,target,lambda:f'* Stewing ({next(count)}s)\n❯\nctx: 14% used')
    old=HERDR['module_api']
    monkeypatch.setitem(HERDR,'module_api',lambda name: {'Targets':lambda *args,**kw:target['targets']} if name=='runtime_target' else old(name))
    backend=object.__new__(Backend)
    backend.operator=SimpleNamespace(api={**api,'runtime_herdr_api':lambda:HERDR},path=target['server']['config_path'],
        resume=lambda *args,**kw:dict(agent_id=2,launch_status=dict(phase='running',operator_required=False)))
    result=backend.post('/api/global/resume',dict(client_name='fixture',open=True),lambda p:p,
        lambda argv,**kw:opened.append(argv) or {'ok':True})
    assert result['agent_id']==2 and len(opened)==1
    assert 'attach' in opened[0] and '--operator' in opened[0]


def test_actual_global_resume_maps_unavailable_target_without_undoing_resume(target,monkeypatch):
    from dashboard.global_backend import Backend,BackendError
    from types import SimpleNamespace
    old=HERDR['module_api'];events=[]
    def unavailable(*args,**kwargs):raise HERDR['TargetError']('HERDR_TARGET_UNAVAILABLE')
    monkeypatch.setitem(HERDR,'module_api',lambda name: {'Targets':lambda *args,**kw:SimpleNamespace(execute=unavailable)} if name=='runtime_target' else old(name))
    backend=object.__new__(Backend)
    backend.operator=SimpleNamespace(api={**api,'runtime_herdr_api':lambda:HERDR},path=target['server']['config_path'],
        resume=lambda *args,**kw:events.append('resumed') or dict(agent_id=2,launch_status=dict(phase='gated',operator_required=False)))
    with pytest.raises(BackendError,match='^TERMINAL_OPEN_FAILED$'):
        backend.post('/api/global/resume',dict(client_name='fixture',open=True),lambda p:p,
            lambda *args,**kw:events.append('terminal') or {'ok':True})
    assert events==['resumed']


@pytest.mark.parametrize('scope',['self','child'])
@pytest.mark.parametrize('print_only',[False,True])
@pytest.mark.parametrize('read_only',[False,True])
def test_real_global_cli_owner_cannot_attach_any_target_variant(target,capsys,scope,print_only,read_only):
    aid=2 if scope=='self' else target['client'].prepare_child(dict(child_client_name='attach-child',name='AttachChild',program='claude-code',model='fixture-model'))['agent_id']
    argv=['attach','--agent-id',str(aid),'--context',str(target['client'].path)]
    if print_only:argv.append('--print')
    if read_only:argv.append('--read-only')
    code=TARGET['main'](argv,api=target['targets'].api)
    streams=capsys.readouterr();value=json.loads(streams.out)
    assert code==2 and value['reason']=='OPERATOR_CONFIRMATION_REQUIRED'
    assert value['effects']=='none'
    assert 'fixture-owner-two' not in streams.out+streams.err


@pytest.mark.parametrize('flag',['--socket','--root','--session','--argv'])
def test_real_target_cli_rejects_arbitrary_target_fields_before_resolution(capsys,flag):
    code=TARGET['main'](['target','--agent-id','2',flag,'/arbitrary'])
    value=json.loads(capsys.readouterr().out)
    assert code==2 and value['reason']=='HERDR_TARGET_INPUT_INVALID'
    assert value['effects']=='none'


@pytest.mark.parametrize('lines',[0,1000])
def test_actual_capture_line_boundary_zero_and_thousand(target,lines):
    if lines==0:
        with pytest.raises(HERDR['TargetError'],match='^HERDR_TARGET_INPUT_INVALID$'):
            target['targets'].execute('capture',2,operator=True,lines=lines)
    else:
        value,name=target['targets'].execute('capture',2,operator=True,lines=lines)
        assert name=='capture.success' and value['capture']['max_lines']==1000



def test_actual_confirmation_wait_gets_fresh_budget_and_same_digest(target,monkeypatch):
    import time
    mutable_capture(monkeypatch,target,lambda:'❯\nctx: 14% used')
    effects=record_submission(monkeypatch)
    resolver=target['targets'];first=resolver.resolve(2,operator=True)
    def human_wait():
        resolver.deadline=time.monotonic()-1
        resolver.observations.deadline=resolver.deadline
        return True
    value,name=resolver.execute('send-compact',2,operator=True,expected=first['state_sha256'],confirm=human_wait)
    assert name=='compact.submitted' and len(effects)==2


@pytest.mark.parametrize('tty,answer',[(False,'yes'),(True,'no')])
def test_real_operator_cli_requires_actual_yes_after_target_proof(target,monkeypatch,capsys,tty,answer):
    import sys
    from types import SimpleNamespace
    first=target['targets'].resolve(2,operator=True)
    monkeypatch.setattr(sys,'stdin',SimpleNamespace(isatty=lambda:tty))
    monkeypatch.setattr('builtins.input',lambda _:answer)
    code=TARGET['main'](['send-compact','--operator','--runtime-mode','global','--server-config',str(target['server']['config_path']),
        '--agent-id','2','--confirm-state-digest',first['state_sha256']],api=target['targets'].api)
    streams=capsys.readouterr();value=json.loads(streams.out)
    assert code==2 and value['reason']=='OPERATOR_CONFIRMATION_REQUIRED'
    assert value['effects']=='none'
    assert 'fixture-owner-two' not in streams.out+streams.err



@pytest.mark.parametrize('relation',['sibling','missing-child','stale-parent'])
def test_actual_global_parent_permission_negative_has_valid_digest(target,monkeypatch,relation):
    parent=target['client']
    first=parent.prepare_child(dict(child_client_name='first',name='FirstChild',program='claude-code',model='fixture-model'))
    second=parent.prepare_child(dict(child_client_name='second',name='SecondChild',program='claude-code',model='fixture-model'))
    sibling=api['RuntimeClient'](parent.clients_parent/'first'/api['CLIENT_LAYOUT']['context'])
    child=api['RuntimeClient'](parent.clients_parent/'second'/api['CLIENT_LAYOUT']['context'])
    child.save_metadata('claude-code','fixture-model')
    terminal=target['transport'].launch('SecondChild',child.isolation,['/bin/sleep','60'])
    publish_live(child,terminal,'second')
    mutable_capture(monkeypatch,target,lambda:'❯\nctx: 14% used')
    effects=record_submission(monkeypatch)
    resolver=target['targets'];aid=child.identity['agent_id']
    digest=resolver.resolve(aid,operator=True)['state_sha256']
    context=sibling.path if relation=='sibling' else parent.path
    state=child.outputs['child']
    if relation=='missing-child':state.unlink()
    if relation=='stale-parent':
        value=api['read_json'](state);value['parent']['server_instance_id']='different-instance';api['atomic_json'](state,value)
    with pytest.raises(HERDR['TargetError'],match='^OWNER_REQUIRED$'):
        resolver.execute('send-compact',aid,context=context,expected=digest)
    assert effects==[]


@pytest.mark.parametrize('next_screen,reason',[
    ('✳ Stewing… (18s · ↓ 1.1k tokens)\n❯\nctx: 14% used','HERDR_TARGET_NOT_IDLE'),
    ('❯ draft\nctx: 14% used','HERDR_TARGET_INPUT_NOT_EMPTY'),
    ('❯\nctx: 15% used','RESOLUTION_DIGEST_MISMATCH'),
    ('❯\nctx: 14% used',None),
])
def test_actual_cli_unknown_is_exit_three_then_explicit_retry_rechecks(target,monkeypatch,capsys,next_screen,reason):
    import sys
    from types import SimpleNamespace
    screen={'text':'❯\nctx: 14% used','fail':True}
    mutable_capture(monkeypatch,target,lambda:screen['text'])
    effects=record_submission(monkeypatch,fail_key=lambda:screen['fail'])
    monkeypatch.setitem(TARGET['main'].__globals__,'herdr_api',lambda:HERDR)
    monkeypatch.setattr(sys,'stdin',SimpleNamespace(isatty=lambda:True))
    monkeypatch.setattr('builtins.input',lambda _:'yes')
    before=root_bytes(target['client']);digest=target['targets'].resolve(2,operator=True)['state_sha256']
    argv=['send-compact','--operator','--runtime-mode','global','--server-config',str(target['server']['config_path']),
        '--agent-id','2','--confirm-state-digest',digest]
    assert TARGET['main'](argv,api=target['targets'].api)==3
    streams=capsys.readouterr();unknown=json.loads(streams.out)
    assert unknown['reason']=='HERDR_OPERATION_OUTCOME_UNKNOWN' and unknown['effects']=='unknown'
    assert len(effects)==2 and root_bytes(target['client'])==before
    screen.update(text=next_screen,fail=False)
    code=TARGET['main'](argv,api=target['targets'].api)
    streams=capsys.readouterr();result=json.loads(streams.out)
    assert 'fixture-owner-two' not in streams.out+streams.err
    if reason:
        assert code==2 and result['reason']==reason and len(effects)==2
    else:
        assert code==0 and result['phase']=='submitted' and len(effects)==4
    assert root_bytes(target['client'])==before
