"""Notification lifecycle with an isolated Mail home and a private Herdr server."""
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import time
from contextlib import contextmanager

import pytest
from _herdr_fixture import running_herdr, wait_until
from _installed_client_payload import copy_client_library
from test_global_runtime_client_s2a import api as global_api, context
from test_global_runtime_delivery import server

ROOT=Path(__file__).resolve().parents[1]
SOURCE=(ROOT/'hooks/watch_agent_mail_signals.sh').read_text()
sys.path.insert(0, str(ROOT / 'bin/lib'))
from herdr_agent_bindings import AgentBindings
from legacy_herdr_targets import LegacyTargets
from runtime_herdr import global_inventory, terminal_ref


def function(name):
    match=re.search(rf'^{name}\(\) \{{\n.*?^\}}\n',SOURCE,re.M|re.S)
    assert match,name
    return match.group()


class Watcher:
    def __init__(self, home, runtime, runner, client):
        self.runtime = runtime
        self.runner = runner
        self.client = client
        self.bindings = AgentBindings(runtime, client)
        self.agents = runtime.parent / 'mail/signals/projects/fixture/agents'
        self.env = {
            **os.environ, 'HOME': str(home), 'AGENTSTACK_HOME': str(runtime.parent),
            'AGENTSTACK_LABEL_PREFIX': 'org.agentstack.test.watcher-stale',
            'AGENTSTACK_MAIL_HOME': str(runtime.parent / 'mail'),
            'AGENTSTACK_SIGNALS_DIR': str(self.agents.parents[2]),
            'AGENTSTACK_RUNTIME_DIR': str(runtime), 'AGENTSTACK_RUNTIME_MODE': 'legacy',
            'AGENTSTACK_HERDR_SOCKET': str(client.path),
            'AGENTSTACK_PERSISTENT_DELIVER': str(home / 'no-headless-helper'),
        }

    def signal(self, agent, number, legacy=False):
        path = self.agents / (agent + '.signal') if legacy else self.agents / agent / (str(number) + '.signal')
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({'message': {'id': number, 'from': 'FixtureSender', 'subject': 'fixture'}}))
        return path

    def run(self, *, endpoint=None):
        env = self.env if endpoint is None else {**self.env, 'AGENTSTACK_HERDR_SOCKET': str(endpoint)}
        result = subprocess.run(['/bin/bash', str(self.runner)], env=env, capture_output=True, text=True, timeout=60)
        assert result.returncode == 0, result.stdout + result.stderr
        return result

    def state(self):
        return json.loads((self.runtime / 'notify-state.json').read_text())

    def launch(self, name, worker, *args, **flags):
        env = {**self.env, **flags, 'AGENTSTACK_PROJECT_KEY': 'fixture'}
        binding_helper = self.runtime.parent / 'bin/lib/herdr_agent_bindings.py'
        argv = [
            '/bin/bash', '-c', '"$1" "$2" bind-current "$3" --owner-pid "$$" || exit; shift 3; exec "$@"',
            'fixture', sys.executable, str(binding_helper), name, sys.executable, str(worker), *args,
        ]
        return self.client.launch(name, self.runtime, argv, env=env)


@contextmanager
def installed_watcher(home, *, install=None):
    install = home / '.agentstack' if install is None else install
    runtime = install / 'runtime'
    home.mkdir(parents=True, exist_ok=True)
    runtime.mkdir(parents=True, exist_ok=True)
    copy_client_library(install)
    shutil.copy2(ROOT / 'bin/agentstack-herdr-notify', install / 'bin')
    runner = install / 'hooks/watch-once.sh'
    runner.write_text(SOURCE[:SOURCE.index('if command -v fswatch &>/dev/null; then')]
                      + '\nprocess_existing_signals\nwait\n')
    with running_herdr() as (_, client):
        yield Watcher(home, runtime, runner, client)


@pytest.fixture
def watcher(tmp_path):
    with installed_watcher(tmp_path / 'home') as deployment:
        yield deployment


def test_absent_signals_are_discarded_once_and_live_delivery_continues(watcher):
    signal, run, runtime = watcher.signal, watcher.run, watcher.runtime
    paths=[signal('Absent',number) for number in range(1,25)]
    worker=runtime.parent/'synthetic-notification-editor.py'
    worker.write_text(r"""
import os,tty
tty.setraw(0)
os.write(1,b'\x1b[?2004h'+'Claude\r\n❯ '.encode())
raw=b''
while not raw.endswith(b'\x1b[201~'):
    raw+=os.read(0,1)
draft=raw.removeprefix(b'\x1b[200~').removesuffix(b'\x1b[201~')
os.write(1,draft.replace(b'\n',b'\r\n'))
assert os.read(0,1)==b'\r'
os.write(1,'\r\n❯ '.encode())
import time;time.sleep(30)
""")
    target = watcher.launch('Living', worker)
    deadline = time.monotonic() + 10
    while '❯' not in watcher.client.read(target):
        assert time.monotonic() < deadline
        time.sleep(.03)
    live=signal('Living',100)
    first=run();state=json.loads((runtime/'notify-state.json').read_text())
    assert all(not path.exists() for path in paths)
    assert not live.exists(),(state.get('Living:100'),first.stdout,first.stderr)
    assert all(state[f'Absent:{number}']['terminal'] is True for number in range(1,25))
    assert state['Living:100']['last_result']=='success'
    assert first.stdout.count('Signal:')==25
    # Even an old saved result without the terminal marker is consumed once.
    old=signal('Absent',200);state['Absent:200']={'last_result':'session_not_found','last_attempt_epoch':0}
    (runtime/'notify-state.json').write_text(json.dumps(state))
    assert run().stdout.count('Signal:')==1 and not old.exists()
    assert 'Signal:' not in run().stdout
    assert not list((runtime/'notify-locks').glob('*.lock'))


@pytest.mark.parametrize("initial_mode", ["", "auto · "], ids=["model-only", "mode-then-model-only"])
def test_interactive_antigravity_notification_with_model_only_footer(watcher, initial_mode):
    signal, run, runtime = watcher.signal, watcher.run, watcher.runtime
    hooks = runtime.parent / "hooks"
    for name in ("gemini_interactive.py", "child_resume.py", "child_tools.py"):
        shutil.copy2(ROOT / "hooks" / name, hooks / name)
    worker = runtime.parent / "antigravity-editor.py"
    received = runtime.parent / "submitted.jsonl"
    worker.write_text(r"""
import json, os, sys, textwrap, tty
from pathlib import Path

received, mode = sys.argv[1:]
border = "─" * 80
model = "Gemini 4 Neon (Low) · low"
hint = "Auto mode: edits & safe commands auto-approved (shift+tab to cycle)"
begin, end = b"\x1b[200~", b"\x1b[201~"
tty.setraw(0)
os.write(1, b"\x1b[?2004h")

def draw(text, footer, *, draft=False):
    lines = textwrap.wrap(text, width=76)
    screen = [border, "> " + lines[0], *["  " + line for line in lines[1:]], border, footer]
    column = 2 + len(lines[-1]) if draft else 2
    os.write(1, ("\x1b[2J\x1b[H" + "\r\n".join(screen) + f"\x1b[2A\r\x1b[{column}C").encode())

draw(hint, mode + model)
while True:
    raw = bytearray()
    while end not in raw:
        raw.extend(os.read(0, 4096))
    pasted, _, early = raw.partition(end)
    assert pasted.startswith(begin) and not early, "Enter must wait for the visible draft"
    text = pasted[len(begin):].decode()
    draw(text, mode + model, draft=True)
    assert os.read(0, 1) == b"\r"
    with Path(received).open("a", encoding="utf-8") as output:
        output.write(json.dumps(text) + "\n")
    draw(hint, model)
""", encoding="utf-8")
    agent = "FixtureAgy"
    target = watcher.launch(agent, worker, str(received), initial_mode,
                            AGENTSTACK_GEMINI_INTERACTIVE='1')
    deadline = time.monotonic() + 10
    while initial_mode + "Gemini 4 Neon (Low) · low" not in watcher.client.read(target):
        assert time.monotonic() < deadline
        time.sleep(.03)
    bound = watcher.bindings.resolve(agent)
    terminal_identity = f"{agent}|{target.terminal_id}|{int(bound['created_at'])}|{target.pid}"
    child_state = runtime / "child-agents"
    child_state.mkdir(parents=True)
    status = child_state / f"{agent}.agy-status.json"
    status.write_text(json.dumps({"terminal": terminal_identity, "activity": "wait"}))
    status.chmod(0o600)

    pending = signal(agent, 100)
    result = run()
    state = json.loads((runtime / "notify-state.json").read_text())
    assert state[f"{agent}:100"]["last_result"] == "success", (state, result.stdout)
    assert not pending.exists()
    signal(agent, 100)
    assert "Signal:" not in run().stdout
    assert [json.loads(line) for line in received.read_text().splitlines()] == [
        "ORRERY Mail notification: message from FixtureSender [normal]: fixture. "
        "Please call fetch_inbox to read it."
    ]


@pytest.mark.parametrize('mode', ['unsafe_socket', 'unreachable_server'])
def test_uncertain_session_lookup_retains_signal_and_can_retry(watcher, mode):
    path = watcher.signal('Absent', 1)
    endpoint = watcher.client.path.parent / 'unreachable.sock'
    listener = socket.socket(socket.AF_UNIX)
    try:
        if mode == 'unsafe_socket':
            listener.bind(str(endpoint))
            endpoint.chmod(0o666)
        watcher.run(endpoint=endpoint)
    finally:
        listener.close()
    state = watcher.state()
    assert path.exists() and state['Absent:1']['last_result'] == 'session_lookup_failed'
    assert not state['Absent:1'].get('terminal')
    state['Absent:1']['last_attempt_epoch'] = 0
    (watcher.runtime / 'notify-state.json').write_text(json.dumps(state))
    watcher.run()
    assert not path.exists()


def test_new_legacy_message_is_not_blocked_by_a_previous_absent_result(watcher):
    signal, run, runtime = watcher.signal, watcher.run, watcher.runtime
    path=signal('Absent',1,legacy=True);run();assert not path.exists()
    path=signal('Absent',2,legacy=True);run();assert not path.exists()
    state=json.loads((runtime/'notify-state.json').read_text())
    assert state['Absent:1']['terminal'] and state['Absent:2']['terminal']


def test_headless_manifest_is_retained_when_its_helper_is_missing(watcher):
    signal, run, runtime = watcher.signal, watcher.run, watcher.runtime
    manifest=runtime/'persistent/Absent.json';manifest.parent.mkdir(parents=True)
    manifest.write_text('{}');path=signal('Absent',1)
    run();state=json.loads((runtime/'notify-state.json').read_text())
    assert path.exists() and state['Absent:1']['last_result']=='headless_reply_failed'
    assert not state['Absent:1'].get('terminal')


def test_refreshed_legacy_signal_is_preserved(tmp_path):
    path=tmp_path/'legacy.signal';path.write_text('first')
    st=path.stat();identity=f'{st.st_dev}:{st.st_ino}:{st.st_mtime_ns}:{st.st_size}'
    path.write_text('a new notification')
    script=function('discard_absent_signal')+'\ndiscard_absent_signal "$1" "$2"\n'
    result=subprocess.run(['/bin/bash','-c',script,'fixture',str(path),identity],capture_output=True,text=True,timeout=10)
    assert result.returncode==0,result.stderr
    assert path.read_text()=='a new notification'


def test_guard_file_count_is_bounded_and_leases_are_released(tmp_path):
    script='set -euo pipefail\n'+function('acquire_delivery_lease')+function('release_delivery_lease')+'''
LEASE_DIR="$1";LEASE_TTL=330;mkdir -p "$LEASE_DIR"
for number in $(seq 1 270); do
 owner=$(acquire_delivery_lease FixtureAgent "$number")
 release_delivery_lease FixtureAgent "$number" "$owner"
done
'''
    result=subprocess.run(['/bin/bash','-c',script,'fixture',str(tmp_path/'leases')],
                          capture_output=True,text=True,timeout=180)
    assert result.returncode==0,result.stderr
    files=list((tmp_path/'leases').iterdir())
    assert 0<len(files)<=256
    assert all(re.fullmatch(r'bucket-[0-9a-f]{2}\.guard',p.name) for p in files)


@pytest.mark.parametrize('append',[False,True])
def test_log_copy_truncate_keeps_service_descriptors_and_bounds_backup(tmp_path,append):
    logfile=tmp_path/'mail-watcher.log';logfile.write_bytes(b'x'*(6*1024*1024))
    script='STATE_DIR="$1"\n'+function('bound_watcher_log')+'''\n
bound_watcher_log
printf 'stdout after rotation\n'
printf 'stderr after rotation\n' >&2
'''
    with logfile.open('ab' if append else 'r+b') as output:
        output.seek(0,os.SEEK_END)
        result=subprocess.run(['/bin/bash','-c',script,'fixture',str(tmp_path)],
                              stdout=output,stderr=output,timeout=10)
    assert result.returncode==0
    assert logfile.read_text()=='stdout after rotation\nstderr after rotation\n'
    assert logfile.with_suffix('.log.1').stat().st_size==5*1024*1024


def test_global_signal_stays_pending_while_legacy_terminal_receives_its_notice(server, tmp_path):
    global_context = context(server, window=False)
    global_context.save_metadata('claude-code', 'fixture-model')
    install = Path(global_context.config['agentstack_home'])
    with running_herdr() as (_, protected), installed_watcher(tmp_path / 'home', install=install) as watcher:
        protected_target = protected.launch('Beta', tmp_path, ['/bin/sleep', '60'])
        live = {
            'kind': 'orrery-global-live-session-v1', **global_context.binding,
            'agent_id': 2, 'session_id': 'fixture-session', 'pid': protected_target.pid,
            'process_start': protected_target.process_start, 'terminal': terminal_ref(protected_target),
        }
        live_directory = global_context.runtime_dir / 'live-sessions'
        live_directory.mkdir(mode=0o700)
        global_api['atomic_json'](live_directory / 'fixture-session.json', live)
        worker = tmp_path / 'editor.py'
        received = tmp_path / 'notice.txt'
        worker.write_text(r"""
import os, sys, time, tty
from pathlib import Path
tty.setraw(0)
os.write(1, b'\x1b[?2004h' + 'Claude\r\n❯ '.encode())
raw = b''
while not raw.endswith(b'\x1b[201~'):
    raw += os.read(0, 1)
draft = raw.removeprefix(b'\x1b[200~').removesuffix(b'\x1b[201~')
os.write(1, draft)
assert os.read(0, 1) == b'\r'
Path(sys.argv[1]).write_bytes(draft)
os.write(1, '\r\n❯ '.encode())
time.sleep(30)
""")
        local = watcher.launch('Gamma', worker, str(received))
        wait_until(lambda: '❯' in watcher.client.read(local))
        global_notice = watcher.signal('Beta', 1)
        legacy_notice = watcher.signal('Gamma', 2)
        watcher.run()
        assert global_notice.exists()
        assert 'ORRERY Mail notification' not in protected.read(protected_target)
        assert received.read_text().startswith('ORRERY Mail notification: message from FixtureSender')
        assert not legacy_notice.exists()
        results = watcher.state()
        assert results['Gamma:2']['last_result'] == 'success'
        assert results['Beta:1']['last_result'] != 'success'


def test_legacy_admission_with_current_global_registry_records_cost(server, watcher, tmp_path, monkeypatch, record_property):
    context(server, window=False).save_metadata('claude-code', 'fixture-model')
    monkeypatch.setenv('AGENTSTACK_HOME', str(watcher.runtime.parent))
    monkeypatch.setenv('AGENTSTACK_GLOBAL_SERVER_CONFIG', str(server['config_path']))
    worker = tmp_path / 'waiting.py'
    worker.write_text('import time;time.sleep(60)\n')
    launched = watcher.launch('Gamma', worker)
    wait_until(lambda: watcher.bindings.status('Gamma') == 'live')
    targets = LegacyTargets(watcher.client, runtime=watcher.runtime)
    started = time.monotonic()
    target = targets.lookup('Gamma')
    elapsed = time.monotonic() - started
    assert target.target.terminal_id == launched.terminal_id
    inventory = global_inventory(targets.client_home)
    assert inventory['global_complete'], inventory['diagnostics']
    assert not targets.proven_absent('Beta')
    record_property('global_root_admission_seconds', round(elapsed, 6))
