"""Ordinary legacy callers use their real isolated default Herdr endpoint."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import pytest

from _herdr_fixture import ROOT, HerdrClient, wait_until


@pytest.fixture
def native_default(monkeypatch):
    with tempfile.TemporaryDirectory(prefix='r2-default-', dir='/tmp') as directory:
        base = Path(directory).resolve()
        home = base / 'home'
        home.mkdir(mode=0o700)
        stack = base / 'stack'
        stack.mkdir(mode=0o700)
        runtime = stack / 'runtime'
        runtime.mkdir(mode=0o700)
        monkeypatch.setenv('HOME', str(home))
        monkeypatch.setenv('AGENTSTACK_HOME', str(stack))
        monkeypatch.setenv('AGENTSTACK_RUNTIME_DIR', str(runtime))
        monkeypatch.setenv('AGENTSTACK_PYTHON', sys.executable)
        monkeypatch.setenv('AGENTSTACK_LABEL_PREFIX', 'org.agentstack.test.native-legacy')
        monkeypatch.setenv('AGENTSTACK_MCP_URL', 'http://127.0.0.1:9/mcp')
        for key in ('AGENTSTACK_HERDR_SOCKET', 'HERDR_SOCKET_PATH', 'HERDR_PANE_ID',
                    'AGENTSTACK_GLOBAL_SERVER_CONFIG', 'AGENTSTACK_CLIENT_CONFIG'):
            monkeypatch.delenv(key, raising=False)
        client = HerdrClient()
        assert client.path == runtime / 'herdr/herdr.sock'
        try:
            yield client, home, runtime
        finally:
            if client.path.exists():
                client.stop_server()
                wait_until(lambda: not client.path.exists())


def test_actual_legacy_spawn_keeps_provider_argv_on_native_default(native_default, tmp_path, monkeypatch):
    client, home, _ = native_default
    fake = tmp_path / 'fixture-bin'
    fake.mkdir()
    provider = fake / 'claude'
    argv_file = tmp_path / 'provider-argv.json'
    provider.write_text('#!' + sys.executable + '\nimport json,sys,time\n'
                        'from pathlib import Path\n'
                        f'Path({str(argv_file)!r}).write_text(json.dumps(sys.argv[1:]))\n'
                        'print("\\n❯ ",flush=True)\ntime.sleep(90)\n')
    provider.chmod(0o700)
    monkeypatch.setenv('PATH', str(fake) + os.pathsep + os.environ['PATH'])
    monkeypatch.setenv('AGENTSTACK_HOOKS_DIR', str(ROOT / 'hooks'))
    monkeypatch.setenv('AGENTSTACK_REGISTER_LIB', str(ROOT / 'bin/lib/agentstack-register.sh'))
    monkeypatch.setenv('AGENTSTACK_MCP_PROXY', str(tmp_path / 'missing-proxy'))
    monkeypatch.setenv('AGENTSTACK_TERMINAL', 'none')
    monkeypatch.setenv('AGENTSTACK_RUNTIME_MODE', 'legacy')
    monkeypatch.setenv('PARENT_AGENT', 'FixtureParent')
    monkeypatch.setenv('CLAUDE_CONFIG_DIR', str(home / '.claude'))
    token = tmp_path / 'fixture-token'
    token.write_text('fixture-owner-token')
    token.chmod(0o600)
    binding = token.with_name(token.name + '.binding.json')
    binding.write_text(json.dumps({'agent_id': 73, 'agent_name': 'FixtureLegacy', 'project_key': '/fixture/project', 'program': 'claude-code'}))
    binding.chmod(0o600)
    monkeypatch.setenv('AGENTSTACK_PROJECT_KEY', '/fixture/project')
    monkeypatch.setenv('PROJECT_KEY', '/fixture/project')
    task = tmp_path / 'task.md'
    task.write_text('Read this synthetic task without contacting any service.')
    work = tmp_path / 'work'
    work.mkdir()
    assert not client.path.exists()
    result = subprocess.run(['/bin/bash', str(ROOT / 'hooks/spawn_child.sh'), '--pre-registered', 'FixtureLegacy', '--child-token-file', str(token), '--embed-task', '--task-file', str(task), str(work)],
                            env=os.environ.copy(), capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    assert [workspace['label'] for workspace in client.snapshot()['workspaces']] == ['FixtureLegacy']
    argv = json.loads(wait_until(lambda: argv_file.read_text() if argv_file.is_file() else None))
    assert argv[argv.index('--model') + 1] == 'claude-opus-5-5'
    assert argv[-1].endswith(task.read_text())
    assert '--chrome' not in argv


def test_actual_legacy_resume_keeps_native_default_replacement(native_default, tmp_path, monkeypatch):
    from dashboard import server
    client, _, runtime = native_default
    name = 'FixtureResume'
    project = str(tmp_path)
    monkeypatch.setattr(server, 'HOOKS_DIR', str(ROOT / 'hooks'))
    monkeypatch.setattr(server, 'RUNTIME_DIR', str(runtime))
    monkeypatch.setattr(server, '_project_key', lambda: project)
    monkeypatch.setattr(server, 'lookup_agent', lambda *args, **kwargs: {'category': 'finished', 'running': False})
    env = {'AGENTSTACK_PROJECT_KEY': project}
    client.ensure_server()
    original = server._launch_terminal_resume(project, ['/bin/bash', '--noprofile', '--norc', '-i'], env,
                                             title=name, open_terminal=False, include_identity=True)
    assert original['ok'], original
    old = server._terminal_target(name, client)
    reply = server._launch_terminal_resume(project,
        [sys.executable, '-c', 'from pathlib import Path; import time; Path("started").touch(); time.sleep(90)'],
        env, title=name, open_terminal=False, replace_husk=True)
    assert reply['ok'], reply
    wait_until((tmp_path / 'started').is_file)
    assert server._terminal_target(name, client).terminal_id != old.terminal_id
    snapshot = client.snapshot()
    assert [workspace['label'] for workspace in snapshot['workspaces']] == [name]
    assert all(pane['terminal_id'] != old.terminal_id for pane in snapshot['panes'])
