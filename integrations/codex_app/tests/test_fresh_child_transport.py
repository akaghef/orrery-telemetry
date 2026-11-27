"""Exercise the fresh App selector against an actual dedicated Herdr server."""

from pathlib import Path
import runpy

import pytest

from agentstack_codex_app import fresh_bridge
from agentstack_mail.storage_origin_contract import B1Error


ROOT = Path(__file__).resolve().parents[3]


def test_child_context_checks_only_explicit_socket(monkeypatch):
    running_herdr = runpy.run_path(str(ROOT / 'tests/_herdr_fixture.py'))['running_herdr']
    routed_client = object()
    settings = {'child_socket': None}

    class ObservedApp:
        root = ROOT

        def __init__(self):
            self.settings = settings

        def resolve(self, session_id, agent_id):
            assert (session_id, agent_id) == ('desktop-session', 'desktop-child')
            return routed_client

    monkeypatch.setattr(fresh_bridge, 'AppContext', ObservedApp)
    with running_herdr() as (private, dedicated):
        # Even a healthy inherited endpoint does not grant App handoff access.
        monkeypatch.setenv('HERDR_SOCKET_PATH', str(dedicated.path))
        monkeypatch.setenv('AGENTSTACK_HERDR_SOCKET', str(dedicated.path))
        selector = (ROOT, 'desktop-session', 'desktop-child')
        assert fresh_bridge.child_context(*selector) == (routed_client, None)
        with pytest.raises(B1Error, match='FRESH_CHILD_TERMINAL_PREPARE_REQUIRED'):
            fresh_bridge.child_context(*selector, need_transport=True)

        settings['child_socket'] = str(private / 'not-running.sock')
        with pytest.raises(B1Error, match='FRESH_CHILD_TERMINAL_PREPARE_REQUIRED'):
            fresh_bridge.child_context(*selector, need_transport=True)

        alias = private / 'alias.sock'
        alias.symlink_to(dedicated.path)
        settings['child_socket'] = str(alias)
        with pytest.raises(B1Error, match='FRESH_CHILD_TERMINAL_PREPARE_REQUIRED'):
            fresh_bridge.child_context(*selector, need_transport=True)

        settings['child_socket'] = str(dedicated.path)
        with pytest.raises(B1Error, match='FRESH_CHILD_TERMINAL_PREPARE_REQUIRED'):
            fresh_bridge.child_context(*selector, need_transport=True)

        monkeypatch.delenv('AGENTSTACK_HERDR_SOCKET')
        client, selected = fresh_bridge.child_context(*selector, need_transport=True)
        assert client is routed_client
        assert selected.path == dedicated.path
        assert selected.epoch == dedicated.epoch
