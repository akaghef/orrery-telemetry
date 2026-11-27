"""Herdr transport and authority bindings for the isolated global runtime."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import shlex
import stat
import socket
import subprocess
import sys
import threading
import time


MODULES = {}
MODULE_LOCK = threading.RLock()
_SETTINGS = {}


def module_api(name):
    with MODULE_LOCK:
        if name not in MODULES:
            path = Path(__file__).with_name(name + '.py')
            if name == 'terminal_state' and not path.is_file():
                path = Path(__file__).resolve().parents[2] / 'dashboard' / 'terminal_state.py'
            MODULES[name] = runpy.run_path(str(path))
        return MODULES[name]


class TargetError(RuntimeError):
    pass


def fresh_host_path(context):
    """Derive a short same-user endpoint; the context remains on the host."""
    path = Path(context)
    if not path.is_absolute() or path.name != 'context.json' or path.resolve() != path:
        raise TargetError('FRESH_CONTEXT_REQUIRED')
    base = Path('/tmp').resolve(strict=True)
    name = hashlib.sha256(os.fsencode(path)).hexdigest()[:24]
    return base / ('orrery-target-%s-%s' % (os.getuid(), name)) / 'host.sock'


def fresh_host_identity(path):
    path = Path(path)
    parent = path.parent.lstat()
    info = path.lstat()
    if (not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.getuid() or parent.st_mode & 0o077
            or not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077):
        raise TargetError('FRESH_HOST_UNSAFE')
    return (parent.st_dev, parent.st_ino, info.st_dev, info.st_ino)


def fresh_host_call(path, payload, *, expected_socket=None):
    raw = json.dumps(payload, separators=(',', ':'), allow_nan=False).encode() + b'\n'
    if len(raw) > 16384:
        raise TargetError('FRESH_TARGET_QUERY_INVALID')
    try:
        identity = fresh_host_identity(path)
        if expected_socket is not None and identity != expected_socket:
            raise TargetError('FRESH_HOST_CHANGED')
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(7)
            conn.connect(os.fspath(path))
            if fresh_host_identity(path) != identity:
                raise TargetError('FRESH_HOST_CHANGED')
            conn.sendall(raw)
            chunks = bytearray()
            while len(chunks) <= 262144 and b'\n' not in chunks:
                chunk = conn.recv(min(8192, 262145-len(chunks)))
                if not chunk:
                    break
                chunks.extend(chunk)
            if len(chunks) > 262144 or not chunks.endswith(b'\n'):
                raise TargetError('FRESH_HOST_RESPONSE_INVALID')
            def unique(pairs):
                value = {}
                for key, item in pairs:
                    if key in value:raise ValueError('duplicate key')
                    value[key] = item
                return value
            value = json.loads(chunks, object_pairs_hook=unique)
            if not isinstance(value, dict) or fresh_host_identity(path) != identity:
                raise TargetError('FRESH_HOST_RESPONSE_INVALID')
            return identity, value
    except (OSError, ValueError, TypeError) as exc:
        raise TargetError('FRESH_HOST_UNAVAILABLE') from exc


def lstat_if_present(path):
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def private_directory(path, *, create=False):
    if create:
        try:
            path.mkdir(mode=0o700)
        except FileExistsError:
            pass
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o700 or path.resolve() != path):
        raise TargetError('HERDR_DIRECTORY_UNSAFE')
    return path


def global_server_root(base=None):
    base = Path('/tmp').resolve(strict=True) if base is None else Path(base)
    return base / ('orrery-herdr-' + str(os.getuid()))


def global_socket(home, mail_instance, *, base=None, create=False):
    """The Mail instance gets a dedicated server address, never the user's default."""
    home = Path(home)
    if not home.is_absolute() or home.resolve() != home:
        raise TargetError('HERDR_CLIENT_HOME_INVALID')
    if not isinstance(mail_instance, str) or not mail_instance:
        raise TargetError('HERDR_INSTANCE_REQUIRED')
    parent = global_server_root(base)
    key = hashlib.sha256(
        json.dumps([str(home), mail_instance], separators=(',', ':')).encode()
    ).hexdigest()[:32]
    directory = parent / key
    result = directory / 'herdr.sock'
    if len(os.fsencode(str(result.with_suffix('')) + '-client.sock')) >= 104:
        raise TargetError('HERDR_SOCKET_PATH_TOO_LONG')
    for component in (parent, directory):
        if create or lstat_if_present(component) is not None:
            private_directory(component, create=create)
    return result


def client(context, *, create=False, deadline=None):
    path = global_socket(context['agentstack_home'], context['expected_server_instance_id'], create=create)
    api = module_api('herdr_runtime')
    try:
        transport = api['HerdrClient'](path, timeout=module_api('process_observation')['remaining'](deadline))
        if create:
            transport.ensure_server()
        return transport
    except api['HerdrError'] as exc:
        raise TargetError(str(exc)) from exc


def launch_for_live(live, launch):
    """An unlaunched standalone slot never inherits another launch's runner."""
    if live.get('launch_id') is None:
        return None
    if launch is None or any(live.get(k) != launch.get(k) for k in ('launch_id', 'receipt_nonce')):
        raise TargetError('HERDR_TARGET_CHANGED')
    return launch


def runner_provider(live, launch, *, api, deadline=None):
    """A known runner is transport evidence, never provider liveness."""
    runner = (launch or {}).get('execution', {}).get('runner')
    if runner is None:
        start = live.get('process_start')
        return start not in (None, 'absent') and api['process_start'](live.get('pid'), deadline=deadline) == start
    provider, pid = live.get('pid'), runner.get('pid')
    if not all(type(value) is int and value > 0 for value in (provider, pid)) or provider == pid:
        return False

    def births():
        return (
            runner.get('process_start') not in (None, 'absent')
            and live.get('process_start') not in (None, 'absent')
            and api['process_start'](pid, deadline=deadline) == runner['process_start']
            and api['process_start'](provider, deadline=deadline) == live['process_start']
        )

    proof = module_api('process_observation')
    return births() and proof['belongs_to'](provider, pid, os.getuid(), deadline=deadline) and births()


def terminal_ref(target):
    return {'terminal_id': target.terminal_id, 'socket_identity': list(target.socket_identity),
            'server_pid': target.server_pid, 'server_start': target.server_start}


def current_terminal(context, expected_pid, *, deadline=None):
    """Match native pane markers against the instance's actual running process."""
    if not os.environ.get('HERDR_PANE_ID'):
        return None
    channel = client(context, deadline=deadline)
    if os.environ.get('HERDR_SOCKET_PATH') != str(channel.path):
        raise TargetError('GLOBAL_HERDR_REQUIRED')
    try:
        target = channel.current(expected_pid=expected_pid,deadline=deadline)
    except module_api('herdr_runtime')['HerdrError'] as exc:
        raise TargetError(str(exc)) from exc
    if target.shell_pid != expected_pid:
        raise TargetError('HERDR_TARGET_CHANGED')
    return terminal_ref(target)


def verify_live_process(live, *, api, deadline=None):
    if api['process_start'](live['pid'], deadline=deadline) != live['process_start']:
        raise TargetError('HERDR_TARGET_CHANGED')


def live_target(live, context, launch=None, *, api=None, deadline=None, transport=None, pane_hint=None):
    """Return the native target only when the recorded process and server still agree."""
    api = module_api('runtime_client') if api is None else api
    if live.get('ended'):
        return None
    launch = launch_for_live(live, launch)
    reference = live.get('terminal')
    if not reference:
        return None
    if (not isinstance(reference, dict) or set(reference) != {'terminal_id', 'socket_identity', 'server_pid', 'server_start'}
            or not isinstance(reference['terminal_id'], str)
            or not reference['terminal_id'].startswith('term_')
            or not isinstance(reference['socket_identity'], list)
            or len(reference['socket_identity']) != 4
            or type(reference['server_pid']) is not int or reference['server_pid'] <= 0
            or not isinstance(reference['server_start'], str) or not reference['server_start']
            or not all(type(value) is int and value >= 0 for value in reference['socket_identity'])):
        raise TargetError('HERDR_TARGET_CHANGED')
    if not runner_provider(live, launch, api=api, deadline=deadline):
        return None
    process = (launch or {}).get('execution', {}).get('runner') or live
    channel = client(context, deadline=deadline) if transport is None else transport
    try:
        epoch=(tuple(reference['socket_identity']),reference['server_pid'],reference['server_start'])
        if channel.epoch != epoch:
            raise TargetError('HERDR_TARGET_CHANGED')
        target = channel.target(reference['terminal_id'], pane_hint=pane_hint,
                                expected_pid=process['pid'], expected_start=process['process_start'],
                                deadline=deadline)
    except module_api('herdr_runtime')['HerdrError'] as exc:
        raise TargetError(str(exc)) from exc
    if (terminal_ref(target) != reference or target.shell_pid != process['pid']
            or not runner_provider(live, launch, api=api, deadline=deadline)):
        raise TargetError('HERDR_TARGET_CHANGED')
    return channel, target


def verify_live_target(previous, live, context, launch=None, *, api=None, deadline=None, transport=None):
    api = module_api('runtime_client') if api is None else api
    if live.get('ended') or live.get('terminal') != terminal_ref(previous):
        return False
    launch = launch_for_live(live, launch)
    channel = client(context, deadline=deadline) if transport is None else transport
    try:
        channel.refresh(previous, deadline=deadline)
    except module_api('herdr_runtime')['HerdrError'] as exc:
        raise TargetError(str(exc)) from exc
    return runner_provider(live, launch, api=api, deadline=deadline)


def recent_rows(channel, target, lines, *, deadline=None):
    # Herdr applies the limit before trimming unused rows at the bottom of
    # the screen. Include a viewport in the request, then limit visible text.
    pane=channel.resolve(target.terminal_id,pane_hint=target.pane_id,deadline=deadline)
    viewport=pane.get('scroll', {}).get('viewport_rows')
    if type(viewport) is not int or not 1 <= viewport <= 10000:
        raise TargetError('HERDR_RESPONSE_INVALID')
    text=channel.read(target,source='recent',lines=lines+viewport,deadline=deadline)
    return text.splitlines()[-lines:]


def installed_hints(home, deadline):
    """Use the existing literal settings reader, without sourcing env.sh."""
    env_file = home / 'env.sh'
    if not env_file.exists() and not env_file.is_symlink():
        return {}
    reader = Path(__file__).resolve().parents[2] / 'hooks/project-context.sh'
    stamps = []
    for path in (reader, env_file):
        info = path.lstat()
        stamps.append((info.st_dev,info.st_ino,info.st_mtime_ns,info.st_ctime_ns,info.st_size,info.st_mode,info.st_uid))
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o022 or path.resolve() != path):
            raise TargetError('GLOBAL_TARGET_OWNERSHIP_UNKNOWN')
    key = (str(env_file),str(reader))
    with MODULE_LOCK:
        cached = _SETTINGS.get(key)
        if cached and cached[0] == stamps:
            return dict(cached[1])
    result = subprocess.run(['/bin/bash', '-c',
        '. "$1"; for key in AGENTSTACK_RUNTIME_MODE AGENTSTACK_GLOBAL_SERVER_CONFIG AGENTSTACK_CLIENT_CONFIG; do '
        'agentstack_installed_env_value "$key" "$2" --shell || exit 2; printf "\\n"; done',
        'runtime-target-settings', str(reader), str(env_file)],
        capture_output=True, text=True, timeout=max(.001, min(5, deadline-time.monotonic())))
    if result.returncode:
        raise TargetError('GLOBAL_TARGET_OWNERSHIP_UNKNOWN')
    values = {}
    for line in result.stdout.splitlines():
        if not line:
            continue
        tokens = shlex.split(line)
        if len(tokens) != 2 or tokens[0] != 'export' or '=' not in tokens[1]:
            raise TargetError('GLOBAL_TARGET_OWNERSHIP_UNKNOWN')
        name, value = tokens[1].split('=', 1)
        values[name] = value
    after = []
    for path in (reader,env_file):
        info = path.lstat()
        after.append((info.st_dev,info.st_ino,info.st_mtime_ns,info.st_ctime_ns,info.st_size,info.st_mode,info.st_uid))
    if stamps != after:
        raise TargetError('GLOBAL_TARGET_OWNERSHIP_UNKNOWN')
    with MODULE_LOCK:
        if len(_SETTINGS) >= 64:
            _SETTINGS.clear()
        _SETTINGS[key] = (stamps,dict(values))
    return values


def global_inventory(client_home, *, api=None, deadline=None):
    """One root reader for admission and repair diagnostics; no new state."""
    if api is None:
        api = module_api('runtime_client')
    deadline = time.monotonic()+5 if deadline is None else deadline
    home = Path(client_home)
    proofs, diagnostics, names = [], [], set()
    homes = {home: None}
    def issue(name=None, instance=None, check='placement'):
        diagnostics.append({'client_name': name, 'mail_instance_id': instance,
            'check': check, 'reason': 'GLOBAL_PLACEMENT_UNAVAILABLE' if check=='placement' else 'GLOBAL_ROOT_UNAVAILABLE'})
    def read_failure(exc, name=None, instance=None, check='placement'):
        # Timeout/programming faults are not evidence of a malformed root.
        # Keep the same helper-unavailable classification as main().
        if (isinstance(exc, (KeyError, TypeError, subprocess.SubprocessError))
                or str(exc) in ('OBSERVATION_INCOMPLETE', 'OBSERVATION_BUSY')):
            raise TargetError('HERDR_HELPER_FAILED') from exc
        issue(name, instance, check)
    try:
        installed = installed_hints(home, deadline)
        configs, contexts = set(), set()
        implicit = home/'runtime-client.json'
        if implicit.exists() or implicit.is_symlink():
            contexts.add(implicit)
        for values in (installed, os.environ):
            if values.get('AGENTSTACK_GLOBAL_SERVER_CONFIG'):
                configs.add(api['absolute'](values['AGENTSTACK_GLOBAL_SERVER_CONFIG']))
            if values.get('AGENTSTACK_CLIENT_CONFIG'):
                contexts.add(api['absolute'](values['AGENTSTACK_CLIENT_CONFIG']))
        for path in contexts:
            context = api['read_json'](path)
            if context.get('kind') != api['KIND'] or context.get('mode') != 'global':
                raise TargetError('GLOBAL_TARGET_OWNERSHIP_UNKNOWN')
            runtime = api['absolute'](context.get('runtime_root'))
            configs.add(runtime/'server-config.json')
        for path in configs:
            operator = module_api('runtime_operator')['RuntimeOperator'](path, api=api)
            homes[operator.clients_parent.parent] = operator.binding['expected_server_instance_id']
        if any(values.get('AGENTSTACK_RUNTIME_MODE','legacy') not in ('','legacy')
               for values in (installed,os.environ)) and not configs and not contexts:
            issue()
        for path in contexts:
            context = api['read_json'](path)
            parent = api['absolute'](context.get('agentstack_home'))/'clients'
            if (parent.parent not in homes or path != parent/context.get('client_name','')/api['CLIENT_LAYOUT']['context']):
                raise TargetError('GLOBAL_TARGET_OWNERSHIP_UNKNOWN')
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        read_failure(exc)
    for current, instance in sorted(homes.items()):
        parent = current/'clients'
        try:
            api['remaining'](deadline)
            if not current.exists() and not current.is_symlink():
                if instance is not None: issue(instance=instance)
                continue
            info = current.lstat()
            if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_mode & 0o022 or current.resolve() != current):
                raise TargetError('GLOBAL_TARGET_OWNERSHIP_UNKNOWN')
            if not parent.exists() and not parent.is_symlink():
                if instance is not None: issue(instance=instance)
                continue
            api['safe_private_directory'](parent)
            roots = sorted(parent.iterdir())
            if not roots and instance is not None: issue(instance=instance)
        except (OSError, ValueError, RuntimeError) as exc:
            read_failure(exc,instance=instance)
            continue
        for root in roots:
            name = root.name if re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,63}', root.name) else None
            check = 'context'
            try:
                api['remaining'](deadline)
                api['validate_client_name'](root.name)
                api['safe_private_directory'](root)
                context = api['read_json'](root/api['CLIENT_LAYOUT']['context'])
                identity = context.get('identity')
                if not isinstance(identity,dict) or not api['integer'](identity.get('agent_id'),1):
                    raise TargetError('GLOBAL_TARGET_OWNERSHIP_UNKNOWN')
                runtime = api['absolute'](context.get('runtime_root'))
                operator = module_api('runtime_operator')['RuntimeOperator'](runtime/'server-config.json',api=api)
                if operator.clients_parent != parent:
                    raise TargetError('GLOBAL_TARGET_OWNERSHIP_UNKNOWN')
                check = 'snapshot'
                snapshot = module_api('runtime_observation')['Observations'](operator,lambda _:None,deadline=deadline)
                value,digest = snapshot.snapshot(root,identity['agent_id'])
                agent_name = value['context']['identity'].get('name')
                if not isinstance(agent_name, str) or not agent_name:
                    raise TargetError('GLOBAL_TARGET_OWNERSHIP_UNKNOWN')
                names.add(agent_name)
                launch = value['launch']
                for live in value['lives']:
                    bound=launch_for_live(live,launch)
                    proofs.append({'live':live,'launch':bound,'digest':digest,'agent_id':identity['agent_id']})
            except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
                read_failure(exc,name,instance,check)
    return {'proofs':proofs,'names':names,'diagnostics':diagnostics,'global_complete':not diagnostics}


def global_proofs(client_home, *, api=None, deadline=None):
    result = global_inventory(client_home,api=api,deadline=deadline)
    if not result['global_complete']:
        raise TargetError('GLOBAL_TARGET_OWNERSHIP_UNKNOWN')
    return result['proofs']


def protected_names(client_home, *, api=None, deadline=None):
    inventory = global_inventory(client_home, api=api, deadline=deadline)
    if not inventory['global_complete']:
        raise TargetError('GLOBAL_TARGET_OWNERSHIP_UNKNOWN')
    return frozenset(inventory['names'])


def compact_readiness(text, provider):
    return module_api('terminal_state')['compact_readiness'](text, provider)


def compact_refusal(readiness):
    return module_api('terminal_state')['compact_refusal'](readiness)


def identity_digest(target, principal, proof):
    """Display placement can change without changing the admitted terminal."""
    identity = {key: value for key, value in target.items() if key not in ('pane_id', 'workspace_id', 'tab_id')}
    return module_api('runtime_delivery')['digest'](
        dict(version=2, target=identity, principal=principal, proof=proof))


def target_digest(target, principal, proof, readiness, screen=None, provider=None):
    suffix = module_api('terminal_state')['prompt_suffix'](screen, provider) if screen is not None else None
    return module_api('runtime_delivery')['digest'](dict(
        version=2, identity_sha256=identity_digest(target, principal, proof),
        readiness=readiness, input_suffix=suffix))


try:
    SPEC = json.loads(Path(__file__).with_name('runtime_herdr_target_contract.json').read_text())
except (OSError, ValueError):
    SPEC = None
CONTRACT = 'orrery-herdr-target-v2'
TARGET_REASONS = {} if SPEC is None else {
    **{name: row['kind'] for name, row in SPEC['reasons'].items()},
    'HERDR_HELPER_FAILED': 'helper',
    'GLOBAL_TARGET_OWNERSHIP_UNKNOWN': 'target',
    'HERDR_TARGET_UNAVAILABLE': 'target',
    'HERDR_TARGET_CHANGED': 'target',
    'HERDR_TARGET_INPUT_INVALID': 'target',
}


def target_result_schema(name):
    if SPEC is None:
        raise TargetError('HERDR_HELPER_FAILED')
    row = SPEC['result_tables'][name]
    atoms = {**SPEC['schema_atoms'], 'reason': {'enum': list(TARGET_REASONS)},
             'failure_kind': {'enum': list(SPEC['kind_exit'])}}
    properties = {key: atoms[row.get('atom_overrides', {}).get(key, key)] for key in row['fields']}
    properties.update({key: {'const': value} for key, value in row.get('constants', {}).items()})
    result = {'type': 'object', 'properties': properties, 'required': row['fields'], 'additionalProperties': False}
    if name == 'error.before_effect':
        return {'anyOf': [{**result, 'properties': {**properties, 'failure_kind': {'const': kind},
            'reason': {'enum': [key for key, val in TARGET_REASONS.items() if val == kind]}}}
            for kind in SPEC['kind_exit'] if kind != 'outcome']}
    return result


def target_reason(exc):
    inputs = {source: key for table in ('reasons', 'inherited_reader_inputs')
              for key, row in SPEC[table].items() for source in row['reader_inputs']}
    if isinstance(exc, (KeyError, TypeError, subprocess.SubprocessError)):
        return 'HERDR_HELPER_FAILED'
    reason = str(exc)
    return inputs.get(reason, reason if reason in TARGET_REASONS else 'HERDR_HELPER_FAILED')


def diagnostic_entry(argv, *, api):
    # These are read-only host diagnostics and must never select a Mail owner.
    if len(argv) != 1:
        print('HERDR_TARGET_INPUT_INVALID', file=sys.stderr)
        return 2
    try:
        if argv[0]=='herdr-capabilities':
            capabilities=['global-target-diagnostics']
            if SPEC is not None:
                capabilities.extend(('global-target-read','global-target-attach','global-terminal-lifecycle'))
            value={'contract':CONTRACT,'capabilities':capabilities}
        else:
            home=Path(os.environ.get('AGENTSTACK_HOME') or Path.home()/'.agentstack')
            inventory=global_inventory(home,api=api)
            value={'contract':CONTRACT,'ok':True,'global_complete':inventory['global_complete'],
                   'diagnostics':inventory['diagnostics']}
        print(json.dumps(value,ensure_ascii=False,allow_nan=False))
        return 0
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError):
        print(json.dumps({'contract':CONTRACT,'ok':False,'allowed':False,
                          'reason':'HERDR_HELPER_FAILED','failure_kind':'helper'}))
        return 70
