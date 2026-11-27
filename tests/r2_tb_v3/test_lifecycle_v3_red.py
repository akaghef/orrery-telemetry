"""Tb lifecycle entrypoints exercised with a controlled native Herdr API boundary."""
import json
import subprocess
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'tests'))
import test_global_runtime_delivery as fixtures

server = fixtures.server
api = fixtures.api


from r2_tb_v3_oracles import assert_detached, assert_retry, observe_retry, assert_retry_identity, NATIVE_REASONS, SPEC


class TerminalProbe:
    """Observe launch/target calls at the transport boundary, without a provider."""

    def __init__(self,path):
        self.path=path
        self.epoch=((1,2,3,4),300,'server-birth')
        self.calls=[]
        self.occupied=[]
        self.resolve_target=None

    def record(self,method,**kwargs):
        self.calls.append(dict(method=method,socket=str(self.path),**kwargs))

    def snapshot(self):
        self.record('snapshot')
        return {'workspaces':[{'label':label} for label in self.occupied]}

    def launch(self,name,cwd,argv,*,env):
        self.record('launch',name=name,cwd=cwd,argv=list(argv),mode='independent-workspace')

    def target(self,terminal_id,*,expected_pid,expected_start,pane_hint=None,deadline=None):
        self.record('target',terminal_id=terminal_id,expected_pid=expected_pid,expected_start=expected_start)
        return self.resolve_target()


@pytest.fixture
def launch_probe(server, monkeypatch):
    client = fixtures.context(server, window=False)
    delivery = api['runtime_delivery'](client)
    monkeypatch.setenv('AGENTSTACK_CLAUDE_BIN', '/usr/bin/true')
    monkeypatch.delenv('HERDR_PANE_ID', raising=False)
    monkeypatch.delenv('HERDR_SOCKET_PATH', raising=False)
    native = api['runtime_herdr_api']()
    socket_builder = native['global_socket']
    transport_dir = client.isolation / 't'
    transport_dir.mkdir(mode=0o700)
    def socket(home,instance,**kw):
        return socket_builder(home,instance,base=transport_dir,**{k:v for k,v in kw.items() if k!='base'})
    expected_socket=socket(client.config['agentstack_home'],client.binding['expected_server_instance_id'])
    assert len(__import__('os').fsencode(expected_socket))<104,'fixture socket itself must be admissible'
    transport=TerminalProbe(expected_socket)
    monkeypatch.setitem(native,'global_socket',socket)
    monkeypatch.setitem(native,'lstat_if_present',lambda path: object() if transport.occupied else None)
    monkeypatch.setitem(native['live_target'].__globals__,'client',lambda *a,**kw:transport)
    monkeypatch.setattr(delivery,'terminal_transport',lambda **kw:transport)
    return client,delivery,transport.calls,transport.occupied,transport


def test_F4_01_detached_start_uses_canonical_name_and_dedicated_socket(launch_probe):
    client,delivery,calls,_,transport=launch_probe
    delivery.start('claude',client.isolation,detached=True)
    created=next(call for call in calls if call['method']=='launch')
    assert_detached(created,transport.path,client.identity['name'])
    assert delivery.launch()['terminal_transport']=='global-instance'


@pytest.mark.parametrize('spelling',['exact','case-alias'])
def test_F4_02_foreign_name_conflict_precedes_bind(launch_probe,monkeypatch,spelling):
    client,delivery,calls,occupied,transport=launch_probe
    occupied.append(client.identity['name'] if spelling=='exact' else client.identity['name'].swapcase())
    bindings=[]
    rpc=client.rpc
    def counted(method,params):
        if params.get('name')=='bind_window_identity':bindings.append(params)
        return rpc(method,params)
    monkeypatch.setattr(client,'rpc',counted)
    reason=SPEC['reason_delta']['canonical_name_conflict']['reason']
    with pytest.raises(RuntimeError,match='^'+NATIVE_REASONS[reason]+'$'):
        delivery.start('claude',client.isolation,detached=True)
    assert {'method':'snapshot','socket':str(transport.path)} in calls,'collision must consult the selected socket'
    assert bindings==[],'foreign canonical name must be rejected before bind'
    assert not any(call['method']=='launch' for call in calls)


@pytest.mark.parametrize('case',list(SPEC['retry_cases']))
def test_F4_03_retry_validates_actual_socket_target_and_wrapper(launch_probe,monkeypatch,case):
    client,delivery,calls,occupied,transport=launch_probe
    row=delivery.prepare_launch('claude',cwd=client.isolation)
    state={'birth_reads':0,'provider_calls':[],'foreign_calls':[]}
    terminal='term_retry_fixture'
    reference={'terminal_id':terminal,'socket_identity':[1,2,3,4],'server_pid':300,'server_start':'server-birth'}
    if case!='absent':
        occupied.append(client.identity['name'])
        execution={'runner':{'pid':310,'process_start':'runner-birth'},
                   'outcome':{'state':'pending','returncode':None}}
        api['wire_contract']()['validate_schema'](execution,SPEC['record_deltas']['launch_execution'])
        row.update(phase='running' if case=='owned' else 'gated',terminal_transport='global-instance',execution=execution)
        api['atomic_json'](client.outputs['launch'],row)
        if case!='foreign':
            live={'kind':'orrery-global-live-session-v1',**client.binding,'agent_id':client.identity['agent_id'],
                  'session_id':'retry-provider','pid':400,'process_start':'provider-birth','terminal':reference,
                  'launch_id':row['launch_id'],'receipt_nonce':row['receipt_nonce'] if case!='nonce-change' else 'different-nonce'}
            (client.runtime_dir/'live-sessions').mkdir(mode=0o700)
            api['atomic_json'](client.runtime_dir/'live-sessions/retry-provider.json',live)
    def birth(pid,**kwargs):
        state['birth_reads']+=1
        if case=='pid-change' and pid==310:
            return 'different-birth'
        return 'runner-birth' if pid==310 else 'provider-birth'
    monkeypatch.setitem(delivery.api,'process_start',birth)
    native=api['runtime_herdr_api']()
    process=native['module_api']('process_observation')
    monkeypatch.setitem(process,'belongs_to',lambda pid,runner,uid,**kw:(pid,runner)==(400,310))
    transport.resolve_target=lambda:types.SimpleNamespace(
        terminal_id=terminal,socket_identity=(1,2,3,4),server_pid=300,server_start='server-birth',shell_pid=310)
    def no_provider(*args,**kwargs):
        state['provider_calls'].append(args)
        raise AssertionError('retry must not execute a second provider')
    scope=delivery.execute.__globals__
    monkeypatch.setitem(scope,'subprocess',types.SimpleNamespace(**{**vars(subprocess),'Popen':no_provider}))
    original_os=scope['os']
    def no_signal(*args,**kwargs):state['foreign_calls'].append(args)
    monkeypatch.setitem(scope,'os',types.SimpleNamespace(
        **{**vars(original_os),'kill':no_signal,'killpg':no_signal,'execvpe':no_provider}))
    status=delivery.status(row['launch_id'])
    observed=observe_retry(delivery,{'launch_id':row['launch_id'],'expected_state_sha256':status['state_sha256']})
    assert_retry({**observed,'commands':calls,'created':sum(call['method']=='launch' for call in calls),
        'gate_submissions':sum(call['method']=='send_input' for call in calls),'provider_execs':len(state['provider_calls']),
        'foreign_effects':len(state['foreign_calls']),
        'wrapper_proofs':int(any(call['method']=='target' for call in calls) and state['birth_reads']>=2)},
        case,transport.path,client.identity['name'],row['launch_id'],row['receipt_nonce'])


@pytest.fixture
def ending_child(server, monkeypatch):
    parent = fixtures.context(server, window=False)
    # The isolated receiver explicitly accepts reports; CONTACT_BLOCKED must
    # not masquerade as the lost-success-response lifecycle under test.
    parent.call('set_contact_policy', {'policy':'open'})
    prepared = parent.prepare_child({'child_client_name':'child_01', 'name':'ChildAlpha',
                                    'prepare_only':True, 'program':'claude-code', 'model':'fixture'})
    child = api['RuntimeClient'](prepared['client_config'])
    monkeypatch.setenv('AGENTSTACK_CLAUDE_BIN', '/usr/bin/true')
    monkeypatch.delenv('HERDR_SOCKET_PATH', raising=False)
    monkeypatch.delenv('HERDR_PANE_ID', raising=False)
    monkeypatch.setitem(api['RuntimeClient'].record_live.__globals__, 'process_start', lambda *a, **kw:'fixture-birth')
    delivery = api['runtime_delivery'](child)
    row = delivery.prepare_launch('claude', cwd=child.isolation)
    delivery.bind_window()
    row['phase'] = 'exec-unknown'
    delivery.save(child.outputs['launch'], row, 'launch_intent')
    transcript = child.isolation / 'terminal-transcript.jsonl'
    transcript.write_text(json.dumps({'type':'user','message':{'role':'user','content':'Delegated child agent'}})+'\n'+
        json.dumps({'type':'assistant','message':{'role':'assistant','content':[{'type':'text','text':'Unable to proceed.'}], 'stop_reason':'end_turn'}})+'\n')
    payload = {'session_id':'tb-ended', 'provider_pid':123, 'cwd':str(child.isolation), 'transcript_path':str(transcript)}
    delivery.session_start(payload, trusted_receipt=(row['launch_id'], row['receipt_nonce']))
    return parent, child, delivery, payload


@pytest.mark.parametrize('loss', ['before-http', 'after-commit'])
def test_F5_01_unknown_report_never_retires_child(ending_child, monkeypatch, loss):
    parent, child, delivery, payload = ending_child
    rpc = child.rpc
    def lose(method, params):
        if params.get('name') == 'send_message':
            if loss == 'after-commit':
                committed=api['result_value'](rpc(method, params))
                assert committed['message_id']>0
            raise api['ClientError']('TRANSPORT_FAILED')
        return rpc(method, params)
    monkeypatch.setattr(child, 'rpc', lose)
    try:child.end_session(payload)
    except api['ClientError']:pass
    current = child.management('inspect', agent_id=child.identity['agent_id'])
    assert current['retired_at'] is None, 'unconfirmed terminal report must preserve active owner'
    assert child.outputs['mutation'].exists(), 'report bytes must survive for same-intent replay'
    assert not api['read_json'](child.runtime_dir/'live-sessions/tb-ended.json')['ended']


def test_F5_02_double_end_has_one_parent_report(ending_child):
    parent, child, delivery, payload = ending_child
    child.end_session(payload)
    child.end_session(payload)
    rows = parent.call('fetch_inbox', {'include_bodies':True, 'limit':100})
    terminal = [row for row in rows if row.get('sender', {}).get('agent_id') == child.identity['agent_id']]
    assert len(terminal) == 1, 'hook and runner must share one terminal report intent'


def test_F5_03_end_cli_is_discoverable_without_side_effects():
    with pytest.raises(SystemExit) as caught:
        api['main'](['end', '--help'])
    assert caught.value.code == 0


def test_instrument_rejects_wrong_socket_name_and_attach_adoption():
    socket = Path('/synthetic/instance.sock')
    correct=dict(method='launch',socket=str(socket),mode='independent-workspace',name='Alpha')
    assert_detached(correct,socket,'Alpha')
    mutants=[{**correct,'socket':'/foreign/socket'},{**correct,'name':'orrery-old-uuid'},
             {**correct,'attach':True},{**correct,'mode':'existing-workspace'}]
    for mutant in mutants:
        with pytest.raises(AssertionError):assert_detached(mutant,socket,'Alpha')


@pytest.mark.parametrize('mutant',['saved-uuid','saved-nonce','returned-uuid','returned-phase'])
def test_F4_03_caller_observes_saved_and_returned_mutations(launch_probe,monkeypatch,mutant):
    client,delivery,*_=launch_probe
    row=delivery.prepare_launch('claude',cwd=client.isolation)
    original=dict(row)
    def changed(operation,request):
        saved=dict(original)
        reply={'launch_id':original['launch_id'],'phase':original['phase']}
        if mutant=='saved-uuid':saved['launch_id']='11111111-2222-4333-8444-555555555555'
        if mutant=='saved-nonce':saved['receipt_nonce']='e'*64
        if mutant=='returned-uuid':reply['launch_id']='11111111-2222-4333-8444-555555555555'
        if mutant=='returned-phase':reply['phase']='ended'
        api['atomic_json'](client.outputs['launch'],saved)
        return reply
    monkeypatch.setattr(delivery,'operator',changed)
    observed=observe_retry(delivery,{})
    with pytest.raises(AssertionError):assert_retry_identity(observed,original['launch_id'],original['receipt_nonce'])
