"""Authorize terminal operations using the live ORRERY legacy binding."""

from dataclasses import dataclass
import os
from pathlib import Path

from herdr_agent_bindings import AgentBindings, BindingError, binding_identity, configured_runtime_dir
from herdr_runtime import HerdrClient, Target
from runtime_herdr import global_server_root, protected_names


def _socket_parts(identity):
    # The registry is JSON and socket identities from the client may use tuples.
    if isinstance(identity, (list, tuple)):
        return tuple(_socket_parts(value) for value in identity)
    return identity


@dataclass(frozen=True)
class LegacyTarget:
    target: Target
    binding: dict

    @property
    def identity(self):
        return (self.binding['name'], self.binding['project_key'], self.binding['owner_pid'],
                self.binding['owner_process_start'], self.binding['created_at'],
                self.target.terminal_id, self.target.pid, self.target.process_start,
                self.target.server_pid, self.target.server_start, _socket_parts(self.target.socket_identity))

    @property
    def mail_disabled(self):
        return self.binding['launch_env'].get('AGENTSTACK_MAIL_DISABLED') == '1'

    @property
    def gemini_wake_identity(self):
        if self.binding['launch_env'].get('AGENTSTACK_GEMINI_INTERACTIVE') != '1':
            return None
        return binding_identity(self.binding)


class LegacyTargets:
    def __init__(self, client=None, *, runtime=None):
        if (os.environ.get('AGENTSTACK_RUNTIME_MODE', 'legacy') != 'legacy'
                or 'AGENTSTACK_FRESH_CLIENT_CONTEXT' in os.environ):
            raise BindingError('legacy terminal operations require a legacy runtime')
        self.client = HerdrClient.from_env() if client is None else client
        path = self.client.path.resolve()
        protected = (os.environ.get('AGENTSTACK_FRESH_DASHBOARD_SOCKET'),
                     os.environ.get('AGENTSTACK_CODEX_APP_CHILD_SOCKET'))
        if (path.is_relative_to(global_server_root())
                or any(value and path == Path(value).resolve() for value in protected)):
            raise BindingError('protected Herdr endpoint cannot be used for legacy terminal operations')
        self.runtime = configured_runtime_dir() if runtime is None else Path(runtime)
        self.client_home = Path(os.environ.get('AGENTSTACK_HOME') or Path.home() / '.agentstack')
        self.bindings = AgentBindings(self.runtime, self.client)

    def catalog(self):
        return self.bindings.list()

    def lookup(self, name, *, terminal_id=None, notice=False):
        row = self.bindings.resolve_notice(name) if notice else self.bindings.resolve(name)
        if row is None or (terminal_id is not None and terminal_id != row['target']['terminal_id']):
            return None
        stored = row['target']
        target = Target(**{**stored, 'socket_identity': tuple(stored['socket_identity'])})
        return LegacyTarget(target, row)

    def proven_absent(self, name):
        # A stopped/unreachable server is not proof of an empty live inventory.
        self.client.status()
        try:
            protected = protected_names(self.client_home)
        except (OSError, RuntimeError, ValueError) as exc:
            raise BindingError('could not prove that the agent is absent') from exc
        return name not in protected and self.bindings.proven_terminal_absent(name)

    def still_current(self, pinned):
        current = self.lookup(pinned.binding['name'], terminal_id=pinned.target.terminal_id)
        return current is not None and current.identity == pinned.identity

    def same_owner(self, pinned):
        """Check ORRERY ownership for a caller that fences the terminal in Herdr."""
        return self.bindings.same_owner(pinned.binding)
