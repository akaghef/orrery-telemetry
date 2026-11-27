"""Explicit target resolution over existing roots, credentials and live evidence."""
import argparse
import base64
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time


def herdr_api():
    import runpy
    return runpy.run_path(str(Path(__file__).with_name('runtime_herdr.py')))


def observe_terminal(argv, env):
    """Render native Herdr output through the read-only observer."""
    with subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE) as process:
        try:
            for raw in process.stdout:
                row=json.loads(raw)
                if row.get('type')=='terminal.closed':
                    break
                if row.get('type')!='terminal.frame' or row.get('encoding')!='ansi':
                    raise ValueError('Unexpected Herdr terminal event')
                output=base64.b64decode(row['bytes'], validate=True)
                sys.stdout.buffer.write(output)
                sys.stdout.buffer.flush()
        except KeyboardInterrupt:
            if process.poll() is None:
                process.terminate()
            return 130
        except (OSError, ValueError, KeyError):
            if process.poll() is None:
                process.terminate()
            raise
        status=process.wait()
        return status if status >= 0 else 128-status


class Targets:
    def __init__(self, operator, *, api=None, transport_api=None, deadline=None):
        self.operator=operator
        self.api=operator.api if api is None else api
        self.herdr=herdr_api() if transport_api is None else transport_api
        if self.herdr['SPEC'] is None:
            self.fail('HERDR_HELPER_FAILED')
        self.request_deadline=deadline
        self.deadline=deadline
        self.observations=self.herdr['module_api']('runtime_observation')['Observations'](operator,lambda _:None,deadline=deadline)

    def fail(self,reason):raise self.herdr['TargetError'](reason)

    def begin_observation(self, deadline=None):
        self.deadline=time.monotonic()+5 if deadline is None else deadline
        self.observations.deadline=self.deadline

    def root(self,aid):
        matches=[]
        parent=self.operator.clients_parent
        if not parent.exists():self.fail('TARGET_UNAVAILABLE')
        self.api['safe_private_directory'](parent)
        for root in sorted(parent.iterdir()):
            self.api['remaining'](self.deadline)
            self.api['validate_client_name'](root.name)
            self.api['safe_private_directory'](root)
            value=self.api['read_json'](root/self.api['CLIENT_LAYOUT']['context'])
            identity=value.get('identity')
            if isinstance(identity,dict) and identity.get('agent_id')==aid:matches.append(root)
        if len(matches)!=1:self.fail('GLOBAL_TARGET_OWNERSHIP_UNKNOWN' if matches else 'TARGET_UNAVAILABLE')
        return matches[0]

    def snapshot(self,aid, *, held_root=None):
        root=self.root(aid)
        value,digest=self.observations.snapshot(root,aid,lock_held=root==held_root)
        self.operator.read({'kind':'health'},deadline=self.deadline)
        reply=self.api['management_exchange'](self.operator.config,{'version':1,'action':'inspect',**self.operator.binding,'agent_id':aid},deadline=self.deadline)
        row=self.api['validate_owner_receipt'](reply,value['context']['identity'],value['credential'].get('registration_token'),self.operator.binding)
        return root,value,digest,row

    def principal(self,aid,target,context,operator,held_root=None):
        if operator:return dict(kind='operator',uid=os.getuid(),agent_id=None),None
        if context is None:self.fail('OWNER_REQUIRED')
        document=self.api['read_json'](context)
        caller=(document.get('identity') or {}).get('agent_id')
        if not self.api['integer'](caller,1):self.fail('OWNER_REQUIRED')
        root,value,digest,row=self.snapshot(caller,held_root=held_root)
        if root/self.api['CLIENT_LAYOUT']['context'] != context or row.get('retired_at'):self.fail('OWNER_REQUIRED')
        if caller==aid:return dict(kind='owner',uid=os.getuid(),agent_id=caller),digest
        parent=(target.get('child') or {}).get('parent')
        if parent!={'client_name':root.name,'server_instance_id':self.operator.binding['expected_server_instance_id'],'agent_id':caller}:self.fail('OWNER_REQUIRED')
        return dict(kind='parent',uid=os.getuid(),agent_id=caller),digest

    def standalone_sessions(self,value):
        """Ignore completed launch history, but never bypass pending cleanup."""
        launch=value['launch']
        if value.get('child'):return []
        if launch:
            if launch.get('phase') not in ('ended','cancelled'):return []
            if (launch.get('execution') or launch.get('termination')) and (launch.get('termination') or {}).get('phase')!='ended':return []
            if any(not x.get('ended') and x.get('launch_id')==launch['launch_id'] for x in value['lives']):return []
        return [x for x in value['lives'] if x.get('launch_id') is None]

    def lifecycle(self,root,value,digest,row,principal,parent_digest):
        launch=value['launch'];pending=value.get('mutation');retired=bool(row.get('retired_at'))
        standalone=self.standalone_sessions(value)
        session=None
        if standalone:
            # Saved slots identify the owner/session, never a current PID.
            # Completed slots identify history only, including for operators.
            # Every unresolved live or unreadable process keeps cleanup unavailable.
            absent=all(self.api['process_start'](x.get('pid'),deadline=self.deadline)=='absent'
                for x in value['lives'] if not x.get('ended'))
            session=next((x['session_id'] for x in standalone if not x.get('ended')),standalone[0]['session_id'])
            phase='ended' if all(x.get('ended') for x in standalone) and pending is None else 'cleanup-pending'
            outcome='exited' if absent else 'unknown'
            operations=['target']
            if pending is not None and pending.get('tool')!='release_file_reservations':operations.append('resolve-mutation')
            elif absent and phase!='ended':operations.append('replay-end')
            if not absent:phase='unknown'
            kind='standalone-lifecycle';reference=None
        else:
            if not launch:self.fail('HERDR_TARGET_UNAVAILABLE')
            term=launch.get('termination') or {};phase=term.get('phase','unknown')
            outcome=launch.get('execution',{}).get('outcome',{}).get('state','unknown')
            other=[x for x in value['lives'] if not x.get('ended') and x.get('launch_id')!=launch['launch_id']]
            if any(x.get('receipt_nonce')!=launch['receipt_nonce'] for x in value['lives'] if x.get('launch_id')==launch['launch_id']):self.fail('LAUNCH_RECEIPT_MISMATCH')
            if other:phase='unknown'
            if retired and pending is not None and phase in ('report-pending','report-required'):operations=['target','resolve-mutation']
            elif not other and (outcome in ('exited','not-started') or (launch.get('operator_resolution') or {}).get('action')=='confirmed-ended'):
                operations=['target']+([] if phase=='ended' else ['replay-end'])
            else:operations=['target','launch-resolve']
            kind='launch-lifecycle';reference={k:launch[k] for k in ('launch_id','receipt_nonce')}
        target=dict(agent_id=row['agent_id'],agent_name=row['name'],credential_generation=row['credential_generation'],binding=dict(self.operator.binding),
            pid=None,process_start=None,transport=None,socket_path=None,server_pid=None,server_start=None,
            socket_identity=None,terminal_id=None,workspace_id=None,tab_id=None,pane_id=None,argv=[],kind=kind,launch=reference)
        readiness=dict(state='unknown',input_empty=None,context_used_percent=None)
        state=self.herdr['target_digest'](target,principal,{'target':digest,'parent':parent_digest},readiness)
        return dict(root=root,target=target,principal=principal,identity_sha256=state,state_sha256=state,
            compact_readiness=readiness,next_operations=operations,transport=None,retired=retired,
            lifecycle={'phase':phase,'provider_outcome':outcome,'pending_sha256':value.get('mutation_sha256')},snapshot=value,lifecycle_session=session)

    def resolve(self,aid,*,context=None,operator=False,held_root=None):
        self.begin_observation(self.request_deadline)
        return self._resolve(aid,context=context,operator=operator,held_root=held_root)

    def _resolve(self,aid,*,context=None,operator=False,held_root=None):
        root,value,digest,row=self.snapshot(aid,held_root=held_root)
        principal,parent_digest=self.principal(aid,value,context,operator,held_root)
        launch=value['launch'];matches=[];uncertain=False;observed_live=False
        standalone=(any(not live.get('ended') and live.get('launch_id') is None for live in value['lives'])
            or bool(self.standalone_sessions(value)))
        if launch and not standalone and ((launch.get('execution') or {}).get('outcome',{}).get('state') in ('exited','not-started','unknown') or (launch.get('termination') or {}).get('phase') in ('cleanup-pending','ended')):
            return self.lifecycle(root,value,digest,row,principal,parent_digest)
        metadata_path=root/self.api['CLIENT_LAYOUT']['metadata']
        metadata=self.api['read_json'](metadata_path) if metadata_path.is_file() else value['context'].get('registration_metadata',{})
        if self.herdr['module_api']('runtime_observation')['unproven_app'](value,metadata):self.fail('HERDR_TARGET_UNAVAILABLE')
        for live in value['lives']:
            if live.get('ended'):continue
            start=self.api['process_start'](live.get('pid'),deadline=self.deadline)
            if start=='absent':continue
            if not start or start!=live.get('process_start'):uncertain=True;continue
            observed_live=True
            live_launch=self.herdr['launch_for_live'](live,launch)
            if not live.get('terminal'):
                if live.get('pane_id'):
                    # A previous runtime's active terminal receipt is not
                    # authority to reach a Herdr terminal.
                    uncertain=True
                else:
                    matches.append((live,None,None,live_launch))
                continue
            found=self.herdr['live_target'](live,value['context'],live_launch,api=self.api,deadline=self.deadline)
            if found:
                matches.append((live,found[0],found[1],live_launch))
        if uncertain or len(matches)>1:self.fail('GLOBAL_TARGET_OWNERSHIP_UNKNOWN')
        if not matches:
            if observed_live:self.fail('HERDR_TARGET_UNAVAILABLE')
            return self.lifecycle(root,value,digest,row,principal,parent_digest)
        live,transport,actual,launch=matches[0]
        target=dict(agent_id=aid, agent_name=row['name'], credential_generation=row['credential_generation'],
            binding=dict(self.operator.binding), pid=live['pid'], process_start=live['process_start'],
            transport=None, socket_path=None, socket_identity=None, server_pid=None, server_start=None,
            terminal_id=None, workspace_id=None, tab_id=None, pane_id=None, argv=[],
            kind='standalone-process', launch=None)
        text=None
        provider=launch.get('provider') if launch else None
        if transport:
            text=transport.read(actual,source='visible',deadline=self.deadline)
            target.update(transport='global-instance', socket_path=str(transport.path),
                socket_identity=list(actual.socket_identity), server_pid=actual.server_pid,
                server_start=actual.server_start, terminal_id=actual.terminal_id,
                workspace_id=actual.workspace_id, tab_id=actual.tab_id, pane_id=actual.pane_id,
                kind='launched-herdr' if launch else 'standalone-herdr',
                launch={'launch_id': launch['launch_id'], 'receipt_nonce': launch['receipt_nonce']} if launch else None)
            if provider is None:
                # Registration metadata establishes the process kind without
                # guessing from terminal prose.
                provider={'claude-code':'claude','codex':'codex','codex-cli':'codex'}.get(metadata.get('program'))
            if not self.herdr['verify_live_target'](actual,live,value['context'],launch,api=self.api,
                                                    deadline=self.deadline,transport=transport):
                self.fail('HERDR_TARGET_CHANGED')
        else:
            self.herdr['verify_live_process'](live,api=self.api,deadline=self.deadline)
        readiness=self.herdr['compact_readiness'](text or '',provider)
        operations=['target']+(['capture'] if transport else [])
        if transport and operator and not row.get('retired_at'):operations.append('attach')
        if transport and not row.get('retired_at') and principal['kind']!='owner' and not self.herdr['compact_refusal'](readiness):operations.append('send-compact')
        if not row.get('retired_at') and (transport or provider=='gemini'):operations.append('end')
        identity=self.herdr['identity_digest'](target,principal,{'target':digest,'parent':parent_digest})
        state=self.herdr['target_digest'](target,principal,{'target':digest,'parent':parent_digest},readiness,screen=text,provider=provider)
        return dict(root=root,target=target,principal=principal,identity_sha256=identity,state_sha256=state,compact_readiness=readiness,next_operations=operations,transport=transport,retired=bool(row.get('retired_at')),snapshot=value,live=live,pane=actual,launch=launch)

    def response(self,resolved,operation,**extra):
        keys=('principal','target','state_sha256','next_operations') + (() if operation=='attach' else ('compact_readiness',))
        value={key:resolved[key] for key in keys}
        if operation in ('capture','attach'):
            value['state_sha256']=resolved['identity_sha256']
        if 'lifecycle' in resolved:value['lifecycle']=resolved['lifecycle']
        return dict(contract=self.herdr['CONTRACT'],ok=True,allowed=True,operation=operation,**value,**extra)

    def execute(self,operation,aid,*,context=None,operator=False,lines=40,read_only=False,print_only=False,expected=None,confirm=None,exec_fn=None,expected_intent=None):
        if operation=='attach' and not operator:self.fail('OPERATOR_CONFIRMATION_REQUIRED')
        if operation=='capture' and (not self.api['integer'](lines,1) or lines>1000):
            self.fail('HERDR_TARGET_INPUT_INVALID')
        resolved=self.resolve(aid,context=context,operator=operator)
        if operation=='target':return self.response(resolved,operation),'target.lifecycle.success' if 'lifecycle' in resolved else 'target.success'
        if operation in ('end','replay-end'):return self.end(resolved,operation,aid,context,operator,expected,confirm,expected_intent)
        transport=resolved['transport']
        if transport is None:self.fail('HERDR_TARGET_UNAVAILABLE')
        if operation=='capture':
            # An extra line is evidence for truncation, never silently returned.
            again=self._resolve(aid,context=context,operator=operator)
            if again['identity_sha256']!=resolved['identity_sha256']:self.fail('HERDR_TARGET_CHANGED')
            rows=self.herdr['recent_rows'](again['transport'],again['pane'],lines+1,
                                           deadline=self.deadline)
            if not self.herdr['verify_live_target'](again['pane'],again['live'],again['snapshot']['context'],
                    again.get('launch'),api=self.api,deadline=self.deadline,transport=again['transport']):
                self.fail('HERDR_TARGET_CHANGED')
            return self.response(resolved,operation,capture=dict(
                text='\n'.join(rows[-lines:]),truncated=len(rows)>lines,max_lines=lines)),'capture.success'
        if operation=='attach':
            if resolved['retired']:self.fail('TARGET_UNAVAILABLE')
            argv=transport.attach_argv(resolved['pane'], read_only=read_only)
            resolved['target']={**resolved['target'],'argv':argv}
            reply=self.response(resolved,operation,phase='admitted')
            if print_only:return reply,'attach.admission'
            # No mutex is held during a terminal lifetime.
            current=self._resolve(aid,context=context,operator=operator)
            if current['retired']:self.fail('TARGET_UNAVAILABLE')
            if current['identity_sha256']!=resolved['identity_sha256']:self.fail('HERDR_TARGET_CHANGED')
            self.emit(reply,'attach.admission',stream=sys.stderr)
            env=current['transport'].attach_env()
            if read_only and exec_fn is None:
                raise SystemExit(observe_terminal(argv,env))
            (os.execvpe if exec_fn is None else exec_fn)(argv[0],argv,env)
            return None,None
        if resolved['retired']:self.fail('TARGET_UNAVAILABLE')
        if resolved['principal']['kind']=='owner':self.fail('HERDR_TARGET_NOT_IDLE')
        if operator and (confirm is None or not confirm()):self.fail('OPERATOR_CONFIRMATION_REQUIRED')
        # Human confirmation is outside the observation budget and mutex.
        self.begin_observation()
        with self.api['observation_inode'](resolved['root']/'runtime/child.lock',exclusive=True):
            current=self._resolve(aid,context=context,operator=operator,held_root=resolved['root'])
            if current['retired']:self.fail('TARGET_UNAVAILABLE')
            refusal=self.herdr['compact_refusal'](current['compact_readiness'])
            if refusal:self.fail(refusal)
            if current['state_sha256']!=expected:self.fail('RESOLUTION_DIGEST_MISMATCH')
            self.submit(current,'/compact')
            return self.response(current,operation,phase='submitted'),'compact.submitted'

    def submit(self, current, text):
        transport=current['transport']
        actual=current['pane']
        submission=self.herdr['module_api']('pane_submission')
        def admitted():
            # The caller holds the client operation lock. Recheck provider
            # birth here; HerdrEditor independently fences the live terminal
            # and editor revision in each native guarded write.
            return self.herdr['runner_provider'](current['live'],current.get('launch'),
                api=self.api,deadline=self.deadline)

        editor=submission['HerdrEditor'](transport,actual,admit=admitted)
        diagnostics=[]
        result=submission['submit_terminal'](editor,admitted,text,deadline=self.deadline,
                                             on_wait=diagnostics.append,operator=True)
        if result=='refused' and diagnostics==['herdr_editor_unavailable']:
            self.fail('HERDR_EDITOR_UNAVAILABLE')
        if result=='refused':
            self.fail('HERDR_TARGET_NOT_IDLE')
        if result!='accepted':
            self.fail('HERDR_OPERATION_OUTCOME_UNKNOWN')

    def end(self,resolved,operation,aid,context,operator,expected,confirm,expected_intent):
        if operator and (confirm is None or not confirm()):self.fail('OPERATOR_CONFIRMATION_REQUIRED')
        self.begin_observation()
        client=self.api['RuntimeClient'](resolved['root']/self.api['CLIENT_LAYOUT']['context'])
        with client.operation_mutex():
            current=self._resolve(aid,context=context,operator=operator,held_root=resolved['root'])
            if current['state_sha256']!=expected:self.fail('RESOLUTION_DIGEST_MISMATCH')
            if operation=='replay-end':
                if 'lifecycle' not in current or operation not in current['next_operations']:self.fail('HERDR_TARGET_UNAVAILABLE')
                if current['lifecycle']['pending_sha256']!=expected_intent:self.fail('MUTATION_PENDING_CONFLICT')
                lives=current['snapshot']['lives']
                session=current.get('lifecycle_session') or next((x['session_id'] for x in lives if not x.get('ended')),None)
                client._lifecycle_principal=current['principal']
                try:client.end_session({'session_id':session})
                except (RuntimeError,OSError):self.fail('HERDR_OPERATION_OUTCOME_UNKNOWN')
            else:
                if 'lifecycle' in current:self.fail('HERDR_TARGET_UNAVAILABLE')
                # Signal only the birth/UID-proven provider. Never its runner or
                # a process group with unrelated descendants.
                live=current['live']
                if not self.herdr['runner_provider'](live,current.get('launch'),api=self.api,deadline=self.deadline):self.fail('HERDR_TARGET_CHANGED')
                stream=(current.get('launch') or {}).get('provider')=='gemini'
                channel=current['transport']
                if not stream and channel is None:self.fail('HERDR_TARGET_UNAVAILABLE')
                if stream:
                    try:
                        self.api['request_provider_exit'](send=lambda *_: None,
                            interrupt=lambda signum:os.kill(live['pid'],signum),delegated_antigravity=True)
                    except OSError as exc:
                        raise self.herdr['TargetError']('HERDR_OPERATION_OUTCOME_UNKNOWN') from exc
                else:
                    self.submit(current,'/exit')
                self.fail('HERDR_OPERATION_OUTCOME_UNKNOWN')
            self.begin_observation()
            try:
                # A previously authorized owner may retire itself in this very
                # operation. Return that operation's verified completion, without
                # granting a retired owner a new target/read admission.
                final=None
                if current['principal']['kind']=='owner' and operation=='replay-end':
                    root,value,digest,row=self.snapshot(aid,held_root=resolved['root'])
                    launch=value['launch']
                    expected_launch=current['target'].get('launch')
                    if (row.get('retired_at') and launch and expected_launch
                            and all(launch.get(key)==expected_launch[key] for key in ('launch_id','receipt_nonce'))
                            and (launch.get('termination') or {}).get('phase')=='ended'):
                        final=self.lifecycle(root,value,digest,row,current['principal'],digest)
                        final['next_operations']=[]
                if final is None:final=self._resolve(aid,context=context,operator=operator,held_root=resolved['root'])
            except (RuntimeError,OSError,ValueError,KeyError,TypeError):self.fail('HERDR_OPERATION_OUTCOME_UNKNOWN')
            return self.response(final,operation),operation+'.success'

    def emit(self,value,name,stream=None):
        self.api['wire_contract']()['validate_schema'](value,self.herdr['target_result_schema'](name))
        print(json.dumps(value,ensure_ascii=False),file=sys.stdout if stream is None else stream,flush=True)


def main(argv,*,api=None):
    herdr=herdr_api();operation=argv[0] if argv else 'target'
    if herdr['SPEC'] is None:
        print('HERDR_HELPER_FAILED',file=sys.stderr)
        return 70
    try:
        class Parser(argparse.ArgumentParser):
            def error(self,message):raise herdr['TargetError']('HERDR_TARGET_INPUT_INVALID')
        parser=Parser()
        parser.add_argument('operation',choices=['target','capture','attach','send-compact','end','replay-end'])
        parser.add_argument('--agent-id',type=int,required=True)
        parser.add_argument('--operator',action='store_true')
        parser.add_argument('--context');parser.add_argument('--runtime-mode');parser.add_argument('--server-config')
        parser.add_argument('--print',dest='print_only',action='store_true')
        parser.add_argument('--read-only',action='store_true');parser.add_argument('--lines',type=int,default=40)
        parser.add_argument('--confirm-state-digest')
        parser.add_argument('--expected-intent-sha256')
        args=parser.parse_args(argv)
        if args.agent_id<1 or not 1<=args.lines<=1000 or (args.operation=='send-compact' and (args.confirm_state_digest is None or re.fullmatch(r'[a-f0-9]{64}',args.confirm_state_digest) is None)):raise herdr['TargetError']('HERDR_TARGET_INPUT_INVALID')
        api=herdr['module_api']('runtime_client') if api is None else api
        request={'entry':args.operation,'agent_id':args.agent_id}
        if args.operation in ('target','attach'):request['print']=args.print_only
        if args.operation=='capture':request['lines']=args.lines
        if args.operation=='attach':request['read_only']=args.read_only
        if args.operation=='send-compact':request['confirm_state_digest']=args.confirm_state_digest
        if args.operation in ('end','replay-end'):request['confirm_state_digest']=args.confirm_state_digest
        if args.operation=='replay-end':request['expected_intent_sha256']=None if args.expected_intent_sha256=='null' else args.expected_intent_sha256
        if (args.read_only and args.operation!='attach') or (args.print_only and args.operation not in ('target','attach')):
            raise herdr['TargetError']('HERDR_TARGET_INPUT_INVALID')
        api['wire_contract']()['validate_schema'](request,herdr['SPEC']['input_schemas'][args.operation],'HERDR_TARGET_INPUT_INVALID')
        if args.operator:
            api['wire_contract']()['validate_schema']({'operator':True,'runtime_mode':args.runtime_mode,'server_config':args.server_config},herdr['SPEC']['input_schemas']['operator_admission'],'HERDR_TARGET_INPUT_INVALID')
        choice=api['selected'](argv)
        if choice['mode']!='global':raise herdr['TargetError']('OWNER_REQUIRED')
        context=choice['context']
        config=choice['server_config']
        if config is None and context is not None:config=api['absolute'](api['read_json'](context)['runtime_root'])/'server-config.json'
        if config is None:raise herdr['TargetError']('OWNER_REQUIRED')
        operator=herdr['module_api']('runtime_operator')['RuntimeOperator'](config,api=api)
        targets=Targets(operator,api=api,transport_api=herdr)
        def confirm():
            prompt={'end':'Request this provider to exit? Type yes: ',
                    'replay-end':'Finish this saved terminal report and cleanup? Type yes: '}.get(args.operation,'Submit fixed /compact to this target? Type yes: ')
            if not sys.stdin.isatty():return False
            print(prompt,end='',file=sys.stderr,flush=True)
            return input('').strip()=='yes'
        value,name=targets.execute(args.operation,args.agent_id,context=context,operator=args.operator,lines=args.lines,read_only=args.read_only,print_only=args.print_only,expected=args.confirm_state_digest,confirm=confirm,expected_intent=None if args.expected_intent_sha256=='null' else args.expected_intent_sha256)
        if value is not None:targets.emit(value,name)
        return 0
    except (RuntimeError,OSError,ValueError,KeyError,TypeError) as exc:
        reason=herdr['target_reason'](exc);kind=herdr['TARGET_REASONS'][reason]
        value=dict(contract=herdr['CONTRACT'],ok=False,allowed=False,operation=operation,failure_kind=kind,reason=reason,effects='unknown' if kind=='outcome' else 'none',next_operations=(['target'] if operation in ('end','replay-end') else ['target','capture']) if kind=='outcome' else [])
        validator=herdr['module_api']('runtime_client')['wire_contract']()['validate_schema']
        schema='error.lifecycle_outcome_unknown' if kind=='outcome' and operation in ('end','replay-end') else 'error.outcome_unknown' if kind=='outcome' else 'error.before_effect'
        validator(value,herdr['target_result_schema'](schema))
        print(json.dumps(value),flush=True)
        return herdr['SPEC']['kind_exit'][kind]
