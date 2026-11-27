"""Deliver Mail over the verified Herdr terminal of the current fresh launch."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from functools import lru_cache
import os
from pathlib import Path
import re
import runpy
import sys
from uuid import uuid4

from .fresh_launch import identity, layout, native_id, pinned, root_path
from .fresh_notifications import IMPORTANCE, consumer_lock
from .fresh_runtime import _directory, _read_private, _write_private, read_config
from .fresh_proxy import verified_owner
from .storage_origin_contract import B1Error
from .fresh_end import capture_groups, read_run_end

ROUTE_FILE = 'terminal.json'
ROUTE_KIND = 'orrery-fresh-herdr-route-v1'

@lru_cache(maxsize=4)
def helpers(root):
    return (runpy.run_path(str(root / 'bin/lib/herdr_runtime.py')),
            runpy.run_path(str(root / 'bin/lib/process_observation.py')),
            runpy.run_path(str(root / 'bin/lib/runtime_delivery.py')))


@lru_cache(maxsize=4)
def terminal_state(root):
    installed = root / 'bin/lib/terminal_state.py'
    return runpy.run_path(str(installed if installed.is_file() else root / 'dashboard/terminal_state.py'))


@lru_cache(maxsize=4)
def submission(root):
    return runpy.run_path(str(root/'bin/lib/pane_submission.py'))


def require_birth(api, pid):
    value = api['process_start'](pid)
    if value in (None, 'absent'):raise B1Error('FRESH_TERMINAL_PROCESS_UNAVAILABLE')
    return value


def terminal_client(wrapper_root, path, *, deadline=None):
    """Open the exact dedicated endpoint, distinct from legacy coordination."""
    herdr, _, _ = helpers(wrapper_root)
    path = Path(path)
    home = Path(os.environ.get('AGENTSTACK_HOME',Path.home()/'.agentstack'))
    legacy_default = home/'runtime'/'herdr'/'herdr.sock'
    if path.resolve() in {legacy_default.resolve(),herdr['default_socket']().resolve()}:
        raise B1Error('FRESH_LEGACY_TERMINAL_REFUSED')
    transport=herdr['HerdrClient'](path)
    transport.status(deadline=deadline)
    return transport


def validate_route(row):
    from .fresh_end import process_record
    try:
        if (row['kind']!=ROUTE_KIND or not Path(row['socket_path']).is_absolute()
                or type(row['socket_identity']) is not list or len(row['socket_identity'])!=4
                or any(type(value) is not int or value<0 for value in row['socket_identity'])
                or type(row['server_pid']) is not int or row['server_pid']<2
                or not isinstance(row['server_start'],str) or not row['server_start']
                or not isinstance(row['terminal_id'],str) or not row['terminal_id']
                or set(row['pane'])!={'pid'}
                or not process_record(dict(pid=row['pane']['pid'],process_start=row['pane_process_start']))
                or not all(process_record(row[role]) for role in ('runner','provider'))):
            raise ValueError
    except (KeyError,TypeError,ValueError):
        raise B1Error('FRESH_TERMINAL_TARGET_CHANGED') from None


def capture(client, wrapper_root, launch_id):
    """Observe only the host-selected endpoint; never search default sockets."""
    pane = os.environ.get('HERDR_PANE_ID')
    if pane is None:return None
    endpoint = os.environ.get('HERDR_SOCKET_PATH')
    if not endpoint or not pane:raise B1Error('FRESH_TERMINAL_CONTEXT_REQUIRED')
    _, processes, _ = helpers(wrapper_root)
    try:
        transport = terminal_client(wrapper_root,endpoint)
        row = transport.current()
        runner = dict(pid=os.getpid(), process_start=require_birth(processes, os.getpid()))
        if not processes['belongs_to'](runner['pid'], row.pid, os.getuid()):
            raise B1Error('FRESH_TERMINAL_TARGET_CHANGED')
        return dict(kind=ROUTE_KIND, context_digest=client.context_digest,
            launch_id=launch_id, socket_path=str(transport.path), socket_identity=list(row.socket_identity),
            server_pid=row.server_pid, server_start=row.server_start,
            terminal_id=row.terminal_id, pane={'pid':row.pid},
            pane_process_start=row.process_start, runner=runner, **identity(client))
    except B1Error:raise
    except (OSError, RuntimeError, KeyError, TypeError, ValueError):
        raise B1Error('FRESH_TERMINAL_TARGET_CHANGED') from None


def publish(run, captured, process, wrapper_root):
    if captured is None:return
    _, processes, _ = helpers(wrapper_root)
    provider = dict(pid=process.pid, process_start=require_birth(processes, process.pid))
    if not processes['belongs_to'](process.pid, captured['runner']['pid'], os.getuid()):
        raise B1Error('FRESH_TERMINAL_TARGET_CHANGED')
    row = dict(captured, provider=provider)
    row['process_observation'] = capture_groups(processes, row)
    _write_private(run / ROUTE_FILE, row)


def route(client):
    """Read a single current run, never the newest name/ID or another context."""
    base = layout(client)
    current = _read_private(base / 'current.json')
    if set(current) != {'launch_id'}:raise B1Error('FRESH_TERMINAL_TARGET_CHANGED')
    run = base / 'runs' / native_id(current['launch_id']);_directory(run)
    if read_run_end(client, run) is not None:raise B1Error('FRESH_TERMINAL_TARGET_ENDED')
    if (run / 'restart-required.json').exists():raise B1Error('FRESH_BOT_RESTART_REQUIRED')
    intent, observed, row = (_read_private(run / name) for name in ('intent.json','session.json',ROUTE_FILE))
    for value in (intent, observed, row):pinned(client, value)
    if (row.get('kind') != ROUTE_KIND
            or any(value.get('launch_id') != current['launch_id'] for value in (intent,observed,row))
            or observed.get('provider') != intent.get('provider')):
        raise B1Error('FRESH_TERMINAL_TARGET_CHANGED')
    if intent.get('provider') in {'dsh','hermes'}:
        from .fresh_harness import native_session_id
        session = native_session_id(observed.get('native_session_id'))
    else:session = native_id(observed.get('native_session_id'))
    saved = _read_private(base / 'sessions' / (session + '.json'))
    if observed != dict(saved, launch_id=current['launch_id']):raise B1Error('FRESH_NATIVE_SESSION_MISMATCH')
    return row, intent


def open_terminal(wrapper_root, row, *, deadline=None):
    validate_route(row)
    try:
        transport=terminal_client(wrapper_root,row['socket_path'],deadline=deadline)
        if transport.epoch != (tuple(row['socket_identity']),row['server_pid'],row['server_start']):
            raise B1Error('FRESH_TERMINAL_TARGET_CHANGED')
        return transport
    except B1Error:raise
    except (OSError, RuntimeError, KeyError, TypeError, ValueError):
        raise B1Error('FRESH_TERMINAL_TARGET_CHANGED') from None


def observed_terminal(transport, row):
    try:
        return transport.target(row['terminal_id'], expected_pid=row['pane']['pid'],
                                expected_start=row['pane_process_start'])
    except (OSError, RuntimeError, KeyError, TypeError, ValueError):
        raise B1Error('FRESH_TERMINAL_TARGET_CHANGED') from None


def process_binding(processes,row):
    snapshot=processes['process_snapshot']()
    if snapshot is None:return False
    expected=[(row['pane']['pid'],row['pane_process_start'])]+[
        (row[role]['pid'],row[role]['process_start']) for role in ('runner','provider')]
    uid=os.getuid()
    return (all(pid in snapshot and snapshot[pid][1:3]==(uid,birth) for pid,birth in expected)
        and processes['snapshot_belongs_to'](snapshot,row['runner']['pid'],row['pane']['pid'],uid)
        and processes['snapshot_belongs_to'](snapshot,row['provider']['pid'],row['runner']['pid'],uid))


def verify_current(client, wrapper_root, expected):
    """Recheck the Mail binding while Herdr independently fences the PTY effect."""
    _,processes,_=helpers(wrapper_root)
    if (route(client)[0]!=expected or not process_binding(processes,expected)
            or route(client)[0]!=expected):
        raise B1Error('FRESH_TERMINAL_TARGET_CHANGED')


def target(client, wrapper_root, expected=None, *, readiness=True):
    row, intent = route(client)
    if expected is not None and row != expected:raise B1Error('FRESH_TERMINAL_TARGET_CHANGED')
    _, processes, _ = helpers(wrapper_root)
    try:
        transport = open_terminal(wrapper_root, row)
        live = observed_terminal(transport, row)
        if readiness:
            if not process_binding(processes,row):raise B1Error('FRESH_TERMINAL_TARGET_CHANGED')
            # Herdr's visible row limit takes the bottom rows, which can omit
            # the active composer on tall viewports with blank space below it.
            screen = transport.read(live).rstrip()
            if intent['provider'] in {'dsh','hermes'}:
                from .fresh_harness import readiness as managed_readiness
                state = managed_readiness(wrapper_root, screen, intent['provider'])
            else:state = terminal_state(wrapper_root)['compact_readiness'](screen, intent['provider'])
            # Work is allowed: existing native CLIs queue input while working.
            # Bare/unknown/approval screens and preexisting input are not targets.
            if state['state'] not in {'idle','work'} or state['input_empty'] is not True:
                raise B1Error('FRESH_TERMINAL_TARGET_NOT_READY')
        if not process_binding(processes,row) or route(client)[0] != row:raise B1Error('FRESH_TERMINAL_TARGET_CHANGED')
        return transport, row, live
    except B1Error:raise
    except (OSError, RuntimeError, KeyError, TypeError, ValueError):
        raise B1Error('FRESH_TERMINAL_TARGET_CHANGED') from None


def attempt_path(client, mid):
    # Retain pending retry fences created before the terminal backend migrated.
    folder = Path(client.context['root']) / 'notification-consumers' / str(client.context['mail_agent_id']) / 'tmux-attempts'
    folder.mkdir(mode=0o700, exist_ok=True);_directory(folder)
    return folder / (str(mid) + '.json')


def save_attempt(path, value):
    temporary = path.parent / ('.attempt-' + str(uuid4()))
    _write_private(temporary, value)
    os.replace(temporary, path)


async def deliver(client, wrapper_root):
    await verified_owner(client)
    with consumer_lock(client) as acquired:
        if not acquired:return {'status':'busy','completed':0}
        if os.environ.get('AGENTSTACK_MAIL_DISABLED') == '1':return {'status':'disabled','completed':0}
        _, captured, _ = target(client, wrapper_root)
        _, _, api = helpers(wrapper_root)
        minimum = os.environ.get('AGENTSTACK_MAIL_NOTIFY_MIN_IMPORTANCE','low').lower()
        if minimum not in IMPORTANCE:minimum = 'normal'
        batch = await client.call('notification_pending', {'min_importance':minimum})
        if any(batch.get(k) != value for k,value in identity(client).items()):
            raise B1Error('FRESH_PROXY_BINDING_MISMATCH')
        count = 0
        for message in batch['messages']:
            mid = message['id'];path = attempt_path(client, mid)
            stamp = datetime.now(timezone.utc)
            if path.exists() or path.is_symlink():
                previous = _read_private(path)
                if previous.get('message_id') != mid or any(previous.get(k) != v for k,v in identity(client).items()):
                    raise B1Error('FRESH_DELIVERY_ATTEMPT_CHANGED')
                if stamp < datetime.fromisoformat(previous['not_before']):continue
            exact = await client.call('notification_pending', {'message_id':mid,'limit':1,'min_importance':minimum})
            if any(exact.get(k) != v for k,v in identity(client).items()):raise B1Error('FRESH_PROXY_BINDING_MISMATCH')
            if not exact['messages']:
                if path.exists():path.unlink()
                continue
            transport, _, live = target(client, wrapper_root, captured)
            selected = api['policy']('herdr')
            attempt = dict(message_id=mid, launch_id=captured['launch_id'], attempt_id=str(uuid4()),
                not_before=(stamp+timedelta(seconds=max(selected['lease'],selected['backoff'](1)))).isoformat(),
                **identity(client))

            def admit():
                try:verify_current(client,wrapper_root,captured)
                except B1Error:return False
                return True

            def claim(*, resuming):
                save_attempt(path,attempt)  # Retry bound, never a delivery-success cache.
                return True

            submit=submission(wrapper_root)
            editor=submit['HerdrEditor'](transport, live, admit=admit)
            reasons=[]
            status=await asyncio.to_thread(submit['submit_terminal'],editor,admit,
                api['format_notification'](exact['messages'][0]),claim_handoff=claim,on_wait=reasons.append)
            if status!='accepted':
                if status=='refused' and reasons==['terminal_unavailable']:
                    raise B1Error('FRESH_TERMINAL_EDITOR_UNAVAILABLE')
                if status=='refused':raise B1Error('FRESH_TERMINAL_TARGET_NOT_READY')
                raise B1Error('FRESH_TERMINAL_SUBMIT_UNKNOWN',submission_reason=reasons[-1] if reasons else 'unobserved')
            verify_current(client,wrapper_root,captured)
            await client.call('notification_complete', {'message_id':mid})
            path.unlink();count += 1
        return {'status':'ok','completed':count}


def config(path):
    return read_config(path)


async def watch_once(config_path, wrapper_root):
    from .fresh_client import FreshBoundClient
    root, original = config(config_path)
    parent = root/'clients'
    if not parent.exists():return {'ok':True,'routes':[]}
    _directory(parent)
    folders = list(parent.iterdir())
    if len(folders) > 1000:raise B1Error('FRESH_DELIVERY_ROUTE_LIMIT')
    groups, results = {}, []
    for folder in sorted(folders):
        if re.fullmatch(r'[0-9a-f-]{36}',folder.name) is None:continue
        try:
            _directory(folder)
            client = FreshBoundClient(folder/'context.json')
            if client.context['mail_instance_id'] != original['instance_id']:raise B1Error('INSTANCE_MISMATCH')
            base = folder/'launch'
            if not (base/'current.json').exists():continue
            current = _read_private(base/'current.json')
            run = base/'runs'/native_id(current.get('launch_id'))
            if read_run_end(client, run) is not None:continue
            if not (run/ROUTE_FILE).exists():
                if (run/'tmux.json').exists():raise B1Error('FRESH_HISTORICAL_TERMINAL_RESTART_REQUIRED')
                continue
            row, _ = route(client)
            groups.setdefault(client.context['mail_agent_id'],[]).append(client)
        except (B1Error,OSError,ValueError,TypeError,KeyError) as error:
            results.append({'client_id':folder.name,'reason':error.code if isinstance(error,B1Error) else 'FRESH_ROUTE_UNAVAILABLE'})
    for aid, clients in groups.items():
        if config(config_path)[1] != original:raise B1Error('FRESH_WATCH_CONFIG_CHANGED')
        if len(clients) != 1:
            results.append({'mail_agent_id':aid,'reason':'FRESH_DELIVERY_ROUTE_AMBIGUOUS'});continue
        try:
            result = await deliver(clients[0], wrapper_root)
            results.append(dict(result, mail_agent_id=aid))
        except (B1Error,OSError,ValueError,TypeError,KeyError,RuntimeError) as error:
            failure={'mail_agent_id':aid,'reason':error.code if isinstance(error,B1Error) else 'FRESH_ROUTE_UNAVAILABLE'}
            if isinstance(error,B1Error) and error.code=='FRESH_TERMINAL_SUBMIT_UNKNOWN':
                failure['submission_reason']=error.details.get('submission_reason','unobserved')
            results.append(failure)
    return {'ok':not any(item.get('reason') for item in results),'routes':results}


def watch_service(config_path, wrapper_root, *, once=False):
    wrapper_root = root_path(wrapper_root)
    root, original = config(config_path)
    if once:return asyncio.run(watch_once(config_path, wrapper_root))
    _, _, api = helpers(wrapper_root)
    def tick():
        if config(config_path)[1] != original:raise B1Error('FRESH_WATCH_CONFIG_CHANGED')
        result = asyncio.run(watch_once(config_path, wrapper_root))
        for item in result['routes']:
            if item.get('reason'):print('fresh-mail-watcher: '+item['reason'],file=sys.stderr)
    tick()
    api['watch_loop'](root/'signals', {'safe_private_directory':_directory}, tick)
