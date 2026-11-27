"""Real Herdr fixture scoped to a temporary global Mail identity."""
import time
from pathlib import Path
from contextlib import contextmanager


@contextmanager
def instance(api, client):
    herdr = api['runtime_herdr_api']()
    transport = herdr['client'](client.config, create=True)
    try:
        yield transport
    finally:
        transport.stop_server()


def live_evidence(api, client, terminal, session, **extra):
    herdr = api['runtime_herdr_api']()
    return dict(kind='orrery-global-live-session-v1', **client.binding,
                agent_id=client.identity['agent_id'], session_id=session, pid=terminal.pid,
                process_start=terminal.process_start, terminal=herdr['terminal_ref'](terminal), **extra)


def wait_for_screen(transport, target, predicate):
    deadline = time.monotonic() + 10
    screen = ''
    while time.monotonic() < deadline:
        screen = transport.read(target, deadline=deadline)
        if predicate(screen):
            return screen
        time.sleep(.03)
    raise AssertionError(f'Terminal screen did not reach fixture state: {screen!r}')

def stop_fixture_instance(api, state):
    """Resolve only the endpoint derived from this test's live Mail fixture."""
    config=state['config']
    home=Path(state['root'])/'agentstack'
    herdr=api['runtime_herdr_api']()
    path=herdr['global_socket'](home,config['mail_instance_id'])
    if path.is_socket():
        herdr['module_api']('herdr_runtime')['HerdrClient'](path).stop_server()
