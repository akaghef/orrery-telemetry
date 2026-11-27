"""CLI end shares the dashboard exit request; never signal the pane runner."""
import contextlib
import json
import os
import signal
from pathlib import Path
from tempfile import TemporaryDirectory
import runpy
import sys
import types

import pytest

from _herdr_fixture import HerdrClient, HerdrError, running_herdr, wait_until

ROOT=Path(__file__).resolve().parents[2]
API=runpy.run_path(str(ROOT/'bin/lib/runtime_client.py'))
HERDR=API['runtime_herdr_api']()
TARGET=runpy.run_path(str(ROOT/'bin/lib/runtime_target.py'))


RUNNER = """
from pathlib import Path
import signal
import subprocess
import sys
import time

provider_pid, runner_signal, *provider = sys.argv[1:]
signal.signal(signal.SIGINT, lambda signum, frame: Path(runner_signal).write_text(str(signum)))
child = subprocess.Popen(provider)
Path(provider_pid).write_text(str(child.pid))
try:
    child.wait()
finally:
    if child.poll() is None:
        child.terminate()
# Keep the native terminal alive for the independent outcome verification.
time.sleep(60)
"""

EDITOR = """
import sys
from pathlib import Path
sys.path.insert(0,sys.argv[1])
from _herdr_prompt_editor import editor
editor(Path(sys.argv[2]), framed=True, provider=sys.argv[3], record_events=True)
"""

STREAM = r"""
import json
from pathlib import Path
import signal
import sys
import time

events = Path(sys.argv[1])
def receive(signum, frame):
    with events.open('a', encoding='utf-8') as output:
        output.write(json.dumps(['signal', signum]) + '\n')

signal.signal(signal.SIGINT, receive)
print('Gemini stream fixture ready', flush=True)
time.sleep(60)
"""


@pytest.mark.parametrize('provider', ['claude', 'codex', 'gemini'])
@pytest.mark.parametrize('reused', [False, True])
def test_actual_target_end_uses_existing_provider_exit_request(monkeypatch, provider, reused):
    with running_herdr() as (root, channel):
        events = root / 'effects.jsonl'
        provider_pid = root / 'provider.pid'
        runner_signal = root / 'runner.signal'
        provider_argv = ([sys.executable, '-c', STREAM, str(events)] if provider == 'gemini' else
                         [sys.executable, '-c', EDITOR, str(ROOT / 'tests'), str(events), provider])
        terminal = channel.launch('Beta', root, [sys.executable, '-c', RUNNER, str(provider_pid),
                                                str(runner_signal), *provider_argv])
        pid = int(wait_until(lambda: provider_pid.read_text() if provider_pid.is_file() else None))
        birth = API['process_start'](pid)
        assert pid != terminal.pid and birth not in {None, 'absent'}
        ready = {'claude': '❯', 'codex': '›', 'gemini': 'Gemini stream fixture ready'}[provider]
        wait_until(lambda: ready in channel.read(terminal), timeout=8)
        if provider != 'gemini':
            observed = channel.editor_snapshot(terminal)
            assert observed is not None and observed.bracketed_paste

        binding = {'expected_server_instance_id': 'fixture', 'candidate_generation': 'generation',
                   'authority_epoch': 'epoch'}
        started = True
        def process_start(process, *, deadline=None):
            if process == pid and not started:
                return 'different provider birth'
            return API['process_start'](process, deadline=deadline)

        holder = types.SimpleNamespace(operation_mutex=contextlib.nullcontext)
        api = {**API, 'RuntimeClient': lambda *args: holder, 'process_start': process_start}
        operator = types.SimpleNamespace(binding=binding, api=api)
        obj = TARGET['Targets'](operator, api=api, transport_api=HERDR)
        monkeypatch.setitem(HERDR['live_target'].__globals__, 'client', lambda *args, **kwargs: channel)
        launch = dict(provider=provider, launch_id='launch', receipt_nonce='nonce',
                      terminal_transport='global-instance', execution={
                          'runner': {'pid': terminal.pid, 'process_start': terminal.process_start}})
        live = dict(pid=pid, process_start=birth, terminal=HERDR['terminal_ref'](terminal),
                    launch_id='launch', receipt_nonce='nonce')
        value = dict(launch=launch, context={}, child={}, lives=[live])
        obj.snapshot = lambda *a, **kw: (root, value, 'a' * 64,
            dict(agent_id=2, name='Beta', credential_generation=1, retired_at=None))
        obj.principal = lambda *a, **kw: (dict(kind='parent', uid=os.getuid(), agent_id=1), 'b' * 64)
        original = obj.end
        def before_effect(*args, **kwargs):
            nonlocal started
            if reused:
                started = False
            return original(*args, **kwargs)
        monkeypatch.setattr(obj, 'end', before_effect)

        expected = obj.resolve(2)['state_sha256']
        with pytest.raises(HERDR['TargetError']) as refused:
            obj.execute('end', 2, expected=expected)
        if reused:
            assert str(refused.value) == 'GLOBAL_TARGET_OWNERSHIP_UNKNOWN'
        else:
            assert str(refused.value) == 'HERDR_OPERATION_OUTCOME_UNKNOWN'
            receipt = wait_until(lambda: events.read_text() if events.is_file() else None)
            expected_effects = ([['signal', int(signal.SIGINT)]] if provider == 'gemini' else
                                [['paste', '/exit'], ['submitted', '/exit']])
            assert [json.loads(line) for line in receipt.splitlines()] == expected_effects
        assert channel.refresh(terminal) == terminal
        assert API['process_start'](pid) == birth
        assert not runner_signal.exists()
        if reused:
            assert not events.exists()


@pytest.mark.parametrize('start,expected',[(90,400),(400,400),(310,None)])
def test_sdk_parent_reader_stops_below_runner_and_before_launcher(monkeypatch,start,expected):
    scope=API['provider_ancestor'].__globals__;module_os=scope['os']
    monkeypatch.setitem(scope,'os',types.SimpleNamespace(**{**vars(module_os),'getppid':lambda:start}))
    table={90:'400 /bin/sh',400:'500 /fixture/native-python',500:'310 /fixture/launcher-python',310:'1 python'}
    def ps(args,**kw):
        return types.SimpleNamespace(returncode=0,stdout=table[int(args[2])])
    monkeypatch.setitem(scope,'subprocess',types.SimpleNamespace(run=ps))
    assert API['provider_ancestor'](runner_pid=310)==expected


@pytest.mark.parametrize('probe',['absent','active','denied','changed'])
def test_creation_replaces_only_a_proven_stale_socket(monkeypatch,probe):
    if probe in ('absent','changed'):
        with TemporaryDirectory(prefix='r2-start-',dir='/tmp') as path:
            root=Path(path).resolve();endpoint=root/'herdr.sock'
            monkeypatch.setenv('HOME',str(root))
            first=HerdrClient(endpoint)
            before=first.ensure_server()
            # Kill only the server just launched in this isolated, owned fixture.
            assert first.status()==before and endpoint.is_socket()
            os.kill(before['server_pid'],signal.SIGKILL)
            os.waitpid(before['server_pid'],0)
            assert endpoint.is_socket(),'verify that the terminated server really left a stale endpoint'
            replacement=HerdrClient(endpoint)
            after=replacement.ensure_server()
            try:
                assert after['server_pid']!=before['server_pid']
                assert replacement.epoch!=first.epoch
                if probe=='changed':
                    with pytest.raises(HerdrError,match='^HERDR_SERVER_CHANGED$'):
                        first.ensure_server()
                    assert replacement.status()==after
            finally:
                replacement.stop_server()
        return

    with running_herdr() as (_,owner):
        before=owner.status()
        other=HerdrClient(owner.path)
        if probe=='active':
            assert other.ensure_server()==before
        elif probe=='denied':
            owner.path.chmod(0o666)
            try:
                with pytest.raises(HerdrError,match='^HERDR_SOCKET_UNSAFE$'):
                    other.ensure_server()
            finally:
                owner.path.chmod(0o600)
        assert owner.status()==before,'launch admission may not replace a running Herdr server'
