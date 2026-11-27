"""Disposable real Herdr service for terminal integration tests."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bin/lib"))
from herdr_runtime import HerdrClient, HerdrError, _server_paths


def wait_until(probe, *, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = probe()
        if value:
            return value
        time.sleep(0.02)
    raise AssertionError("Herdr integration observation timed out")


@contextmanager
def running_herdr(*, binary=None, headless_geometry=None):
    # macOS sockaddr_un caps endpoint length at 103 encoded bytes. The
    # default pytest temporary directory may already take up most of that.
    with TemporaryDirectory(prefix="ot-herdr-", dir="/tmp") as directory:
        root = Path(directory).resolve()
        client = HerdrClient(root / "herdr.sock")
        if headless_geometry is not None:
            cols, rows = headless_geometry
            state, config, _ = _server_paths(client.path)
            state.mkdir(mode=0o700)
            config.write_text(
                f"[server]\nheadless_cols = {cols}\nheadless_rows = {rows}\n"
                "[session]\nresume_agents_on_restore = false\n",
                encoding="utf-8",
            )
            config.chmod(0o600)
        environment = {"HOME": str(root)}
        if binary is not None:
            environment["AGENTSTACK_HERDR_BIN"] = os.fspath(binary)
        with patch.dict(os.environ, environment):
            client.ensure_server()
        try:
            yield root, client
        finally:
            client.stop_server()
            wait_until(lambda: not client.path.exists())


_BOUND_HOOK_RUNNER = """
import json
import os
from pathlib import Path
import subprocess
import sys
import time

sys.path.insert(0, sys.argv[1])
from herdr_agent_bindings import AgentBindings
from herdr_runtime import HerdrClient

queue = Path(sys.argv[2])
if sys.argv[3]:
    AgentBindings(Path(os.environ["AGENTSTACK_RUNTIME_DIR"]), HerdrClient.from_env()).bind_current(
        sys.argv[3], os.getpid())
(queue / "ready").touch()
native = {name: value for name, value in os.environ.items()
          if name.startswith("HERDR_") or name == "AGENTSTACK_HERDR_SOCKET"}
while True:
    request = queue / "request.json"
    if not request.exists():
        time.sleep(0.02)
        continue
    command = json.loads(request.read_text())
    request.unlink()
    environment = {key: value for key, value in command["env"].items()
                   if not key.startswith("HERDR_")}
    result = subprocess.run(command["argv"], input=command["input"], text=True,
                            capture_output=True, env={**environment, **native},
                            timeout=command["timeout"])
    reply = queue / "reply.tmp"
    reply.write_text(json.dumps([result.returncode, result.stdout, result.stderr]))
    reply.replace(queue / "reply.json")
"""


@contextmanager
def bound_hook_terminal(name, *, cwd, env, terminal_label="Fixture hook host"):
    """Invoke hooks from a real terminal, with a verified owner when named."""
    with running_herdr() as (root, client):
        client.launch(
            terminal_label, str(cwd), [sys.executable, "-c", _BOUND_HOOK_RUNNER, str(ROOT / "bin/lib"),
                             str(root), name or ""],
            {"AGENTSTACK_PROJECT_KEY": env["AGENTSTACK_PROJECT_KEY"],
             "AGENTSTACK_RUNTIME_DIR": env["AGENTSTACK_RUNTIME_DIR"],
             "AGENTSTACK_HERDR_SOCKET": str(client.path)},
        )
        wait_until((root / "ready").is_file)

        def run(argv, *, env, input="", timeout=30):
            request = root / "request.tmp"
            request.write_text(json.dumps({"argv": argv, "env": env, "input": input, "timeout": timeout}))
            request.replace(root / "request.json")
            reply = root / "reply.json"
            wait_until(reply.is_file, timeout=timeout + 1)
            code, stdout, stderr = json.loads(reply.read_text())
            reply.unlink()
            return subprocess.CompletedProcess(argv, code, stdout, stderr)

        yield run
