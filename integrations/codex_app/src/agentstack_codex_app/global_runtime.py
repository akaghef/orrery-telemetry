"""Load the installed common client; never keep another owner credential."""
from pathlib import Path
import os
import runpy
import subprocess


def _git_for_windows():
    import winreg

    for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        try:
            with winreg.OpenKey(hive, r'SOFTWARE\GitForWindows') as key:
                return Path(winreg.QueryValueEx(key, 'InstallPath')[0])
        except FileNotFoundError:
            continue
    raise RuntimeError('GLOBAL_ENTRY_UNAVAILABLE: Git for Windows is required')


def selected_client():
    library = Path(__file__).resolve().parents[4] / 'bin/lib/runtime_client.py'
    if not library.exists():
        library = Path(os.environ.get('AGENTSTACK_HOME', str(Path.home()/'.agentstack'))) / 'bin/lib/runtime_client.py'
    loader = library.with_name('global-client-loader.sh')
    if not loader.is_file():
        loader = Path(__file__).with_name('_global-client-loader.sh')
    if not loader.is_file():
        raise RuntimeError('GLOBAL_ENTRY_UNAVAILABLE')
    shell = '/bin/bash'
    root = str(library.parents[2])
    if os.name == 'nt':
        git = _git_for_windows()
        shell = str(git / 'bin/bash.exe')
        root = subprocess.check_output([str(git / 'usr/bin/cygpath.exe'), '-u', root],
                                       text=True, timeout=10).strip()
    result = subprocess.run([shell, str(loader), 'admit', '--root', root],
                            capture_output=True, text=True, timeout=10)
    if result.stdout.strip() != 'orrery-client-admission-v1' or result.returncode not in (0,125):
        raise RuntimeError('GLOBAL_ENTRY_UNAVAILABLE')
    if result.returncode == 125:
        return None
    if not library.is_file():
        raise RuntimeError('GLOBAL_ENTRY_UNAVAILABLE')
    api = runpy.run_path(str(library))
    choice = api['selected']([])
    client = api['configured'](selection=choice)
    return (api, client) if client is not None else None
