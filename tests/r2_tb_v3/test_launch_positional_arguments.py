"""Generated launch argv round-trips through the actual native wrapper and parser.

The final provider dispatcher is a controlled witness so the tests never
launch a real AI CLI or mutate a Mail identity.
"""
from contextlib import nullcontext
import json
from pathlib import Path
import runpy
import sys
from types import SimpleNamespace

import pytest

from _herdr_fixture import running_herdr, wait_until


ROOT = Path(__file__).resolve().parents[2]


WITNESS = """
import json
import os
from pathlib import Path
import runpy
import sys
import time
from types import SimpleNamespace

receipt, context, executable, cli, *argv = sys.argv[1:]
assert executable == sys.executable
api = runpy.run_path(cli)
dispatched = []
client = object()

def configured(path, *, recovery, selection):
    assert path == context
    assert selection['context'] == Path(context) and selection['mode'] == 'global'
    return client

def dispatch(*args):
    dispatched.append(args)
    return 0

api['main'].__globals__['configured'] = configured
api['main'].__globals__['runtime_delivery'] = lambda value: SimpleNamespace(execute=dispatch)
status = api['main'](argv)
path = Path(receipt)
pending = path.with_suffix('.tmp')
pending.write_text(json.dumps({'status': status, 'dispatched': dispatched,
    'cwd': os.getcwd(), 'tty': os.isatty(0) and os.isatty(1),
    'server': os.environ.get('HERDR_SOCKET_PATH')}))
pending.replace(path)
# Keep the native terminal present for the launcher acknowledgement.
time.sleep(60)
"""


@pytest.mark.parametrize('boundary', ['execute-launch', 'provider-exec'])
@pytest.mark.parametrize('nonce', ['A' * 43, '-' + 'A' * 42, '--' + 'A' * 41],
                         ids=['ordinary', 'leading-dash', 'leading-double-dash'])
@pytest.mark.parametrize('session_id', [None, '-saved-provider-session'],
                         ids=['startup', 'resume'])
def test_generated_launch_arguments_reach_real_main_unchanged(
        tmp_path, monkeypatch, boundary, nonce, session_id):
    api = runpy.run_path(str(ROOT / 'bin/lib/runtime_client.py'))
    context = tmp_path / 'runtime-client.json'
    # Real selector reads this private fixture context; only configured owner
    # construction is replaced, since this unit test makes no authenticated RPC.
    api['atomic_json'](context, {'kind': api['KIND'], 'mode': 'global'})
    client = SimpleNamespace(path=context, runtime_dir=tmp_path / 'runtime',
        profile_path=tmp_path / 'profile.json', outputs={'launch': tmp_path / 'launch.json'},
        identity={'name': 'ArgumentFixture', 'agent_id': 1},
        config={'wrapper_root': str(ROOT)}, endpoint='http://127.0.0.1:1/mcp',
        operation_mutex=nullcontext, observe=lambda: None)
    delivery = api['runtime_delivery'](client)
    row = {'launch_id': '00000000-0000-4000-8000-000000000001',
           'receipt_nonce': nonce, 'phase': 'gated', 'provider': 'claude',
           'cwd': str(tmp_path)}
    generated = []

    if boundary == 'execute-launch':
        client.config['agentstack_home']=str(tmp_path)
        client.binding={'expected_server_instance_id':'argument-fixture'}
        receipt = tmp_path / 'native-argv.json'
        native = api['runtime_herdr_api']()
        with running_herdr() as (_, transport):
            monkeypatch.setitem(native, 'global_socket', lambda *args, **kwargs: transport.path)
            monkeypatch.setattr(delivery, 'launch', lambda: row)

            def launch(name, cwd, argv, *, env):
                assert name == 'ArgumentFixture' and cwd == str(tmp_path)
                assert argv[:2] == [sys.executable, str(ROOT / 'bin/lib/runtime_client.py')]
                generated.append(argv)
                transport.launch(name, cwd, [sys.executable, '-c', WITNESS, str(receipt),
                                              str(context), *argv], env=env)

            client_transport = SimpleNamespace(launch=launch, snapshot=transport.snapshot)
            monkeypatch.setattr(delivery, 'terminal_transport', lambda **kwargs: client_transport)
            delivery.create_wrapper(row, session_id)
            observed = json.loads(wait_until(lambda: receipt.read_text() if receipt.is_file() else None,
                                             timeout=10))
            expected = [row['launch_id'], nonce]
            if session_id is not None:
                expected.append(session_id)
            assert observed == {'status': 0, 'dispatched': [expected], 'cwd': str(tmp_path),
                                'tty': True, 'server': str(transport.path)}
    else:
        dispatched = []

        def dispatch(*args):
            dispatched.append(args)

        def configured(path, *, recovery, selection):
            assert path == str(context)
            assert selection['context'] == context and selection['mode'] == 'global'
            return client

        sink = SimpleNamespace(exec_provider=dispatch)
        monkeypatch.setitem(api['main'].__globals__, 'configured', configured)
        monkeypatch.setitem(api['main'].__globals__, 'runtime_delivery', lambda value: sink)
        monkeypatch.setattr(delivery, 'launch', lambda: row)
        monkeypatch.setattr(delivery, 'save', lambda *args: None)
        monkeypatch.setattr(delivery, 'launch_task', lambda *args, **kwargs: '')
        monkeypatch.setattr(delivery, 'provider_command', lambda *args: ['/usr/bin/true'])
        monkeypatch.setattr(delivery, 'live_rows', lambda *args: [])
        ended = []
        monkeypatch.setattr(delivery, 'end_launch', lambda payload: ended.append(payload))
        monkeypatch.setitem(delivery.api, 'process_start', lambda pid: 'fixture-birth')
        def popen(command, *, cwd, env):
            assert cwd == str(tmp_path)
            assert env['AGENTSTACK_LAUNCH_NONCE'] == nonce
            assert command[:2] == [sys.executable, str(ROOT / 'bin/lib/runtime_client.py')]
            generated.append(command)
            assert api['main'](command[2:]) == 0
            assert dispatched == [(row['launch_id'], nonce, session_id)]
            return SimpleNamespace(pid=123456, wait=lambda **kwargs: 0)
        # Namespace substitution does not alter shared subprocess.Popen.
        module = delivery.execute.__globals__
        monkeypatch.setitem(module, 'subprocess', SimpleNamespace(
            **{**vars(module['subprocess']), 'Popen': popen}))
        assert delivery.execute(row['launch_id'], nonce, session_id) == 0
        assert ended == [{'session_id': None}]
    assert len(generated) == 1
