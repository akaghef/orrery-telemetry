"""Literal Herdr target and compact safety cases before contacting a live server."""
import json
import os
from pathlib import Path
import runpy
import pytest

ROOT=Path(__file__).resolve().parents[1]
API=runpy.run_path(str(ROOT/'bin/lib/runtime_herdr.py'))

@pytest.mark.parametrize('provider,text,state,empty,ctx,reason',[
 ('claude','✳ Stewing… (18s · ↓ 1.1k tokens)\n❯\u00a0\nfixture | Opus 5 | ctx: 33% used','work',True,33,'HERDR_TARGET_NOT_IDLE'),
 ('claude','✽ Inspecting files…\n❯\nctx: 33% used','work',True,33,'HERDR_TARGET_NOT_IDLE'),
 ('claude','✽\n Inspecting files…\n❯\nctx: 33% used','work',True,33,'HERDR_TARGET_NOT_IDLE'),
 ('claude','✻ Worked for 6s · done 6:39 PM\n❯\u00a0\nfixture | Opus 5 | ctx: 14% used','idle',True,14,None),
 ('claude','✻ Baked for 2s · done 1:07 PM\n❯ synthetic draft\nctx: 21% used','idle',False,21,'HERDR_TARGET_INPUT_NOT_EMPTY'),
 ('claude','❯ Try "fix lint errors"\nfixture | Opus 5','idle',False,None,'HERDR_TARGET_INPUT_NOT_EMPTY'),
 ('claude','Do you want to run this command?\n❯ 1. Yes\n  2. No','unknown',False,None,'HERDR_TARGET_NOT_IDLE'),
 ('claude','Enter to select · Esc to cancel\n❯ 1. Option','unknown',False,None,'HERDR_TARGET_NOT_IDLE'),
 ('codex','• Working (1s • esc to interrupt)\n›\ngpt-model medium · Context 70% left','work',True,30,'HERDR_TARGET_NOT_IDLE'),
 ('codex','›\ngpt-model medium · Context 70% left','idle',True,30,None),
 ('codex','› draft\ngpt-model medium · Context 70% used','idle',False,70,'HERDR_TARGET_INPUT_NOT_EMPTY'),
 ('codex','■ Selected model is at capacity. Please try a different model.\n›','unknown',True,None,'HERDR_TARGET_NOT_IDLE'),
 ('claude','? for shortcuts','unknown',None,None,'HERDR_TARGET_NOT_IDLE'),
 ('gemini','❯','unknown',None,None,'HERDR_TARGET_NOT_IDLE'),
])
def test_current_prompt_evidence_has_literal_provider_results(provider,text,state,empty,ctx,reason):
    reader=API['compact_readiness']
    value=reader(text,provider)
    assert value==dict(state=state,input_empty=empty,context_used_percent=ctx)
    assert API['compact_refusal'](value)==reason


def test_old_context_digest_cannot_be_reused_after_compact_and_principal_change():
    digest=API['target_digest']
    target=dict(agent_id=2,pid=101,process_start='fixture-start',socket_path='/fixture/socket')
    principal=dict(kind='parent',agent_id=1,uid=501)
    proof='a'*64
    before=dict(state='idle',input_empty=True,context_used_percent=90)
    same=digest(target,principal,proof,before)
    assert same==digest(target,dict(principal),proof,dict(before))
    assert same!=digest(target,principal,proof,{**before,'context_used_percent':10})
    assert same!=digest(target,{**principal,'kind':'operator','agent_id':None},proof,before)


def test_all_new_result_schemas_use_existing_definition_validator():
    api=runpy.run_path(str(ROOT/'packages/agentstack_mail/src/agentstack_mail/schema_contract.py'))
    for name in ('target.success','capture.success','attach.admission','compact.submitted','error.before_effect','error.outcome_unknown'):
        api['validate_schema_definition'](API['target_result_schema'](name))
    good=dict(contract='orrery-herdr-target-v2',ok=False,allowed=False,operation='send-compact',
              failure_kind='target',reason='OWNER_REQUIRED',effects='none',next_operations=[])
    api['validate_schema'](good,API['target_result_schema']('error.before_effect'))
    with pytest.raises(ValueError):
        api['validate_schema']({**good,'failure_kind':'helper'},API['target_result_schema']('error.before_effect'))


def test_shared_global_error_schema_has_one_authored_reason_table():
    spec=API['SPEC']
    result=API['target_result_schema']('error.before_effect')
    expected=set(API['TARGET_REASONS'])-{reason for reason,kind in API['TARGET_REASONS'].items() if kind=='outcome'}
    assert set().union(*(set(shape['properties']['reason']['enum']) for shape in result['anyOf']))==expected
    assert not set(spec['reasons']) & set(spec['inherited_reader_inputs'])


def test_codex_only_faulty_reader_is_detected_by_claude_empty_work_literal():
    stalls=runpy.run_path(str(ROOT/'dashboard/provider_stalls.py'))
    text='✳ Stewing… (18s · ↓ 1.1k tokens)\n❯\nctx: 33% used'
    # A reader with only the old Codex work predicate cannot establish Claude idle.
    assert stalls['classify'](text)['state']!='work'
    assert API['compact_refusal'](API['compact_readiness'](text,'claude'))=='HERDR_TARGET_NOT_IDLE'


def test_real_cli_permission_negative_includes_valid_digest_before_owner_check(capsys):
    client=runpy.run_path(str(ROOT/'bin/lib/runtime_client.py'))
    code=client['main'](['send-compact','--agent-id','2','--runtime-mode','legacy','--confirm-state-digest','0'*64])
    value=json.loads(capsys.readouterr().out)
    assert code==2 and value['reason']=='OWNER_REQUIRED'
    assert value['effects']=='none'
    code=client['main'](['send-compact','--agent-id','2','--runtime-mode','legacy'])
    value=json.loads(capsys.readouterr().out)
    assert code==2 and value['reason']=='HERDR_TARGET_INPUT_INVALID'


def test_partial_install_missing_global_contract_keeps_endpoint_readers(tmp_path):
    import shutil
    library=tmp_path/'lib'
    library.mkdir()
    shutil.copy2(ROOT/'bin/lib/runtime_herdr.py',library/'runtime_herdr.py')
    # Diagnostics can still derive the dedicated endpoint without exposing
    # any global target operation from a partial installation.
    api=runpy.run_path(str(library/'runtime_herdr.py'))
    assert api['SPEC'] is None
    assert api['global_socket'](tmp_path,'fixture').is_absolute()
    with pytest.raises(api['TargetError'],match='^HERDR_HELPER_FAILED$'):
        api['target_result_schema']('target.success')


def test_generation_zero_and_nullable_readiness_are_valid_shared_schema():
    validator=runpy.run_path(str(ROOT/'packages/agentstack_mail/src/agentstack_mail/schema_contract.py'))
    value=dict(agent_id=2,agent_name='Beta',credential_generation=0,binding=dict(expected_server_instance_id='fixture',candidate_generation='fixture',authority_epoch='fixture'),pid=100,process_start='fixture-start',transport=None,socket_path=None,server_pid=None,server_start=None,terminal_id=None,socket_identity=None,workspace_id=None,tab_id=None,pane_id=None,argv=[],kind='standalone-process',launch=None)
    reply=dict(contract='orrery-herdr-target-v2',ok=True,allowed=True,operation='target',principal=dict(kind='operator',uid=os.getuid(),agent_id=None),target=value,state_sha256='0'*64,next_operations=['target'],compact_readiness=dict(state='unknown',input_empty=None,context_used_percent=None))
    validator['validate_schema'](reply,API['target_result_schema']('target.success'))
    for invalid in (False,-1):
        with pytest.raises(ValueError):validator['validate_schema']({**reply,'target':{**value,'credential_generation':invalid}},API['target_result_schema']('target.success'))



def test_all_public_input_branches_use_shared_validator_and_old_type_array_is_invalid():
    api=runpy.run_path(str(ROOT/'packages/agentstack_mail/src/agentstack_mail/schema_contract.py'))
    for schema in API['SPEC']['input_schemas'].values():
        api['validate_schema_definition'](schema)
    with pytest.raises((ValueError,TypeError)):
        api['validate_schema_definition']({'type':['boolean','null']})
