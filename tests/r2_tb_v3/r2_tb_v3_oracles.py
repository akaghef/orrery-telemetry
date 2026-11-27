"""Acceptance oracles only; never a runtime resolver or policy implementation."""
import json
from pathlib import Path

SPEC=json.loads((Path(__file__).resolve().parents[2]/'tests/fixtures/r2-tb-lifecycle-v3.json').read_text())


NATIVE_REASONS = {
    'TMUX_SESSION_NAME_CONFLICT': 'HERDR_SESSION_NAME_CONFLICT',
    'TMUX_TARGET_CHANGED': 'HERDR_TARGET_CHANGED',
}
TERMINAL_FIELDS = ('socket_path', 'server_pid', 'server_start', 'socket_identity',
                   'terminal_id', 'workspace_id', 'tab_id', 'pane_id')


def assert_detached(call, socket, name):
    assert call['method'] == 'launch'
    assert call['socket'] == str(socket)
    assert call['name'] == name
    assert call['mode'] == 'independent-workspace'
    assert 'attach' not in call


def assert_retry(trace, case, socket, name, launch_id, nonce):
    expected=SPEC['retry_cases'][case]
    assert_retry_identity(trace,launch_id,nonce)
    assert trace['reason']==NATIVE_REASONS.get(expected['reason'],expected['reason'])
    assert trace['phase']==expected['phase']
    assert trace['created']==expected['created']
    assert trace['gate_submissions']==expected['gate_submissions']
    assert trace['provider_execs']==0
    assert trace['foreign_effects']==0
    commands=trace['commands']
    assert commands, 'status-only/no-op retry is not target admission'
    for call in commands:
        assert call['socket']==str(socket)
        method=call['method']
        assert method in ('snapshot','target','launch')
        if method=='target':
            assert call['terminal_id']=='term_retry_fixture'
            assert call['expected_pid']==310
            assert call['expected_start']=='runner-birth'
        if method=='launch':
            assert_detached(call,socket,name)
            wrapper=call['argv']
            index=wrapper.index('execute-launch')
            assert wrapper[index+1:index+3]==[launch_id,nonce]
    if case=='owned':
        assert trace['wrapper_proofs']==1, 'name alone is not launch/nonce/PID evidence'


def assert_role_projection(actual, case):
    assert actual['purpose']==case['purpose']
    assert actual['signal_pid']==case['signal_pid']
    assert actual['runner_signals']==0
    assert actual['cleanup_while_provider_live']==0


def observe_retry(delivery, request):
    """Observe the real saved record AFTER the caller, including refusal paths."""
    path=delivery.client.outputs['launch']
    before=path.read_bytes()
    result=None;reason=None
    try:result=delivery.operator('launch-retry',request)
    except RuntimeError as exc:reason=str(exc)
    after=delivery.launch()
    return {'launch_id':after['launch_id'],'nonce':after['receipt_nonce'],'phase':after['phase'],
            'reason':reason,'returned':result,'before_bytes':before,'after_bytes':path.read_bytes()}


def assert_retry_identity(trace, launch_id, nonce):
    assert trace['launch_id']==launch_id and trace['nonce']==nonce
    if trace['reason'] is not None:
        assert trace['before_bytes']==trace['after_bytes'], 'refusal changed saved launch'
    else:
        result=trace['returned']
        assert result['launch_id']==launch_id
        assert result['phase']==trace['phase']
        if 'receipt_nonce' in result:assert result['receipt_nonce']==nonce


def target_schema(name='target.lifecycle.success'):
    """Apply independent lifecycle expectations to the public native runtime shape."""
    import copy
    import runpy
    import types
    root=Path(__file__).resolve().parents[2]
    api=runpy.run_path(str(root/'bin/lib/runtime_herdr.py'))
    contract=copy.deepcopy(api['SPEC'])
    if name=='target.lifecycle.success':
        delta=SPEC['target_contract_delta']
        atoms=contract['schema_atoms']
        kinds={row['properties']['kind']['const']:row for row in atoms['target']['anyOf']}
        variants=[]
        for name_kind,launch in [('launch-lifecycle',kinds['launched-herdr']['properties']['launch']),
                                 ('standalone-lifecycle',{'const':None})]:
            row=copy.deepcopy(kinds['standalone-process'])
            properties=row['properties']
            properties.update({key:{'const':None} for key in ('pid','process_start','transport',*TERMINAL_FIELDS)})
            properties.update(kind={'const':name_kind},launch=copy.deepcopy(launch))
            variants.append(row)
        atoms.update(copy.deepcopy(delta['schema_atom_additions']))
        atoms['lifecycle_target']={'anyOf':variants}
        spec=delta['result_additions'][name]
        row=copy.deepcopy(contract['result_tables'][spec['inherit_result']])
        row['fields']+=spec['append_fields']
        row['atom_overrides']=dict(spec['atom_overrides'])
        contract['result_tables'][name]=row
    fn=api['target_result_schema']
    # Reuse canonical schema derivation against independent lifecycle expectations.
    fn=types.FunctionType(fn.__code__,{**fn.__globals__,'SPEC':contract})
    return fn(name)
