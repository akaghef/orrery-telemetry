"""Native Herdr diagnostics and protected global ownership."""
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile
import time

import pytest

from _herdr_fixture import ROOT, HerdrClient, HerdrError, running_herdr
from _installed_client_payload import copy_client_library


API=runpy.run_path(str(ROOT/'bin/lib/runtime_herdr.py'))


def cli(argv, *, env=None):
    return subprocess.run([sys.executable,str(ROOT/'bin/lib/runtime_client.py'),*argv],
                          env=env,capture_output=True,text=True,timeout=15)


def test_global_endpoint_is_stable_across_epoch_and_deep_home(tmp_path):
    home=tmp_path/('a'*100)/('b'*100)
    with tempfile.TemporaryDirectory(prefix='r2g-',dir=Path('/tmp').resolve()) as value:
        base=Path(value)
        path=API['global_socket'](home,'instance',base=base)
        assert path==API['global_socket'](home,'instance',base=base)
        assert len(os.fsencode(str(path.with_suffix(''))+'-client.sock'))<104
        assert path!=API['global_socket'](home,'other-instance',base=base)
        assert not list(base.iterdir()), 'observation must not provision runtime directories'


def test_pure_legacy_home_needs_no_global_config_or_mutex(tmp_path,monkeypatch):
    for key in ('AGENTSTACK_CLIENT_CONFIG','AGENTSTACK_GLOBAL_SERVER_CONFIG','AGENTSTACK_RUNTIME_MODE'):
        monkeypatch.delenv(key,raising=False)
    home=tmp_path/'absent'
    assert API['protected_names'](home)==frozenset()
    assert not home.exists()
    home.mkdir(mode=0o755)
    assert API['protected_names'](home)==frozenset()
    assert not list(home.iterdir())


def test_partial_global_root_is_not_proof_of_absence(tmp_path):
    home=tmp_path/'home'
    partial=home/'clients'/'partial'
    home.mkdir(mode=0o700)
    partial.parent.mkdir(mode=0o700)
    partial.mkdir(mode=0o700)
    before=set(home.rglob('*'))
    with pytest.raises(API['TargetError'],match='GLOBAL_TARGET_OWNERSHIP_UNKNOWN'):
        API['protected_names'](home)
    assert set(home.rglob('*'))==before


def test_capability_cli_does_not_select_an_owner_or_echo_secrets(monkeypatch):
    monkeypatch.setenv('CHILD_REGISTRATION_TOKEN','not-public')
    monkeypatch.setenv('AGENTSTACK_CLIENT_CONFIG','/does-not-exist')
    response=cli(['herdr-capabilities'])
    assert response.returncode==0,response.stderr
    value=json.loads(response.stdout)
    assert value=={'contract':'orrery-herdr-target-v2','capabilities':[
        'global-target-diagnostics','global-target-read','global-target-attach','global-terminal-lifecycle']}
    assert 'not-public' not in response.stdout+response.stderr


def test_diagnostic_cli_identifies_partial_global_root_without_echoing_credentials(tmp_path,monkeypatch):
    home=tmp_path/'home'
    home.mkdir(mode=0o700)
    (home/'clients').mkdir(mode=0o700)
    partial=home/'clients'/'partial'
    partial.mkdir(mode=0o700)
    monkeypatch.setenv('AGENTSTACK_HOME',str(home))
    monkeypatch.setenv('CHILD_REGISTRATION_TOKEN','not-public')
    response=cli(['herdr-diagnostics'])
    assert response.returncode==0,response.stdout+response.stderr
    assert json.loads(response.stdout)=={'contract':'orrery-herdr-target-v2','ok':True,
        'global_complete':False,'diagnostics':[
        {'client_name':'partial','mail_instance_id':None,'check':'context','reason':'GLOBAL_ROOT_UNAVAILABLE'}]}
    assert 'not-public' not in response.stdout+response.stderr
    assert not list(partial.iterdir())


@pytest.mark.parametrize('failure',[subprocess.TimeoutExpired('settings',5),KeyError('fixture'),
                                   TypeError('fixture'),RuntimeError('OBSERVATION_INCOMPLETE'),
                                   RuntimeError('OBSERVATION_BUSY')])
def test_inventory_read_fault_is_helper_unavailable_not_a_root_diagnostic(monkeypatch,capsys,failure):
    def broken(*args,**kwargs):
        raise failure
    monkeypatch.setitem(API['global_inventory'].__globals__,'installed_hints',broken)
    assert API['diagnostic_entry'](['herdr-diagnostics'],api={})==70
    assert json.loads(capsys.readouterr().out)=={'contract':'orrery-herdr-target-v2','ok':False,
        'allowed':False,'reason':'HERDR_HELPER_FAILED','failure_kind':'helper'}


def test_repeated_inventory_loads_code_once_but_observes_new_roots(tmp_path,monkeypatch):
    api=runpy.run_path(str(ROOT/'bin/lib/runtime_herdr.py'))
    original=runpy.run_path
    loads=[]
    def load(path,*args,**kwargs):
        loads.append(Path(path).name)
        return original(path,*args,**kwargs)
    monkeypatch.setattr(runpy,'run_path',load)
    home=tmp_path/'home'
    home.mkdir(mode=0o700)
    assert api['global_inventory'](home)['global_complete'] is True
    parent=home/'clients'
    parent.mkdir(mode=0o700)
    (parent/'partial').mkdir(mode=0o700)
    assert api['global_inventory'](home)['global_complete'] is False
    assert loads.count('runtime_client.py')==1
    for name in ('runtime_operator','runtime_observation'):
        assert loads.count(name+'.py')==0
        api['module_api'](name)
        api['module_api'](name)
        assert loads.count(name+'.py')==1


def test_installed_hint_cache_rechecks_metadata_and_content(tmp_path,monkeypatch):
    api=runpy.run_path(str(ROOT/'bin/lib/runtime_herdr.py'))
    home=tmp_path/'home'
    home.mkdir(mode=0o700)
    path=home/'env.sh'
    calls=[]
    path.write_text('legacy')
    def read(_argv,**_kwargs):
        calls.append(1)
        return subprocess.CompletedProcess([],0,'export AGENTSTACK_RUNTIME_MODE='+path.read_text()+'\n','')
    monkeypatch.setattr(subprocess,'run',read)
    assert api['installed_hints'](home,time.monotonic()+5)['AGENTSTACK_RUNTIME_MODE']=='legacy'
    assert api['installed_hints'](home,time.monotonic()+5)['AGENTSTACK_RUNTIME_MODE']=='legacy'
    assert len(calls)==1
    path.write_text('global')
    assert api['installed_hints'](home,time.monotonic()+5)['AGENTSTACK_RUNTIME_MODE']=='global'
    assert len(calls)==2
    path.chmod(0o666)
    with pytest.raises(api['TargetError'],match='GLOBAL_TARGET_OWNERSHIP_UNKNOWN'):
        api['installed_hints'](home,time.monotonic()+5)


def test_installed_native_cli_preserves_socket_proof_and_utf8_under_c_locale(monkeypatch):
    with running_herdr() as (root,transport):
        installed=root/'installed'
        copy_client_library(installed)
        entry=installed/'bin'/'agentstack-herdr'
        shutil.copy2(ROOT/'bin'/'agentstack-herdr',entry)
        terminal=transport.launch('名前 | gamma',root,['/bin/sleep','60'])
        monkeypatch.setenv('LC_ALL','C')
        env={**os.environ,'CHILD_REGISTRATION_TOKEN':'not-public'}
        prefix=[sys.executable,str(entry),'--socket',str(transport.path)]
        live=subprocess.run([*prefix,'resolve',terminal.terminal_id],capture_output=True,text=True,
                            encoding='utf-8',timeout=10,env=env)
        assert live.returncode==0,live.stderr
        value=json.loads(live.stdout)
        assert value['terminal_id']==terminal.terminal_id and value['pane_id']==terminal.pane_id
        assert value['server_pid']==terminal.server_pid and value['socket_identity']==list(terminal.socket_identity)
        assert value['pid']==terminal.pid and value['process_start']==terminal.process_start
        assert 'not-public' not in live.stdout+live.stderr
        snapshot=subprocess.run([*prefix,'snapshot'],capture_output=True,text=True,
                                 encoding='utf-8',timeout=10,env=env,check=True)
        assert any(row['label']=='名前 | gamma' for row in json.loads(snapshot.stdout)['workspaces'])
        assert os.environ['LC_ALL']=='C'


def test_query_without_server_neither_creates_nor_adopts_another_endpoint():
    with tempfile.TemporaryDirectory(prefix='r2-empty-',dir=Path('/tmp').resolve()) as directory:
        target=Path(directory)/'runtime'/'herdr.sock'
        client=HerdrClient(target)
        with pytest.raises(HerdrError,match='HERDR_SERVER_NOT_RUNNING'):
            client.status()
        assert not target.parent.exists()
