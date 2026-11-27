"""Normal (not preregistered) spawn failures on isolated Mail and Herdr.

No installed service, real registration or native CLI is used. The synthetic
Mail transport can disappear independently at release, retire or whois.
"""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shlex
import socket
import subprocess
import sys
import threading

import pytest

from _herdr_fixture import running_herdr, wait_until
from herdr_agent_bindings import AgentBindings
from herdr_runtime import HerdrError, Target
from test_spawn_child_embed_task import _fake_launch_env

ROOT = Path(__file__).resolve().parents[1]
NAME = "FailureFixture"


@contextmanager
def mail_fixture(fail_method):
    state = {"calls": [], "registered": False, "retired": False}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            method = request["params"]["name"]
            args = request["params"]["arguments"]
            state["calls"].append(method)
            if state["registered"] and method == fail_method:
                self.connection.shutdown(socket.SHUT_RDWR)
                self.connection.close()
                return
            if method == "register_agent":
                state.update(registered=True, token=args["registration_token"], program=args["program"])
                data = {"id": 73, "name": NAME, "project_id": 1,
                        "registration_token": state["token"]}
            elif method == "whois":
                if not state["registered"]:
                    self.reply(request, error={"code": -32000, "message": "Agent not found"})
                    return
                data = {"name": NAME, "retired_at": "2026-01-01T00:00:00Z" if state["retired"] else None}
            elif method == "file_reservation_paths":
                data = {"granted": [{"path_pattern": "src/trial.txt", "expires_ts": "2099-01-01"}], "conflicts": []}
            elif method == "release_file_reservations":
                data = {"released": 1}
            elif method == "retire_agent":
                assert args["registration_token"] == state["token"]
                state["retired"] = True
                data = {"status": "retired", "agent_name": NAME, "project_key": "/shared/project"}
            elif method == "ensure_project":
                data = {"id": 1, "human_key": args["human_key"]}
            elif method in {"health_check", "send_message", "set_contact_policy"}:
                data = {"status": "ok"}
            else:
                self.reply(request, error={"code": -32601, "message": "Unexpected fixture method"})
                return
            self.reply(request, result={"structuredContent": data,
                       "content": [{"type": "text", "text": json.dumps(data)}]})

        def reply(self, request, **response):
            body = json.dumps({"jsonrpc": "2.0", "id": request["id"], **response}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_port}/mcp", state
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def _launch_fault(tmp_path, creation):
    """Lose a launcher receipt on either side of a real native launch request."""
    shim = tmp_path / "launch-fault-python"
    shim.write_text(f"""#!{sys.executable}
import json
import os
from pathlib import Path
import subprocess
import sys

args = sys.argv[1:]
operation = tuple(args[:2])
entry = Path(operation[0]).name if operation else ""
action = operation[1] if len(operation) > 1 else ""
mode = {creation!r}
root = Path({str(tmp_path)!r})
receipts = root / "launch-receipt.json"
if entry == "agentstack-herdr" and action == "launch":
    (root / "launch-requested").touch()
    if mode == "uncreated-unconfirmed":
        raise SystemExit(1)
    result = subprocess.run([sys.executable, *args], capture_output=True, input=sys.stdin.buffer.read())
    if result.returncode == 0:
        receipts.write_bytes(result.stdout)
        if mode == "created-unconfirmed":
            raise SystemExit(1)
    sys.stdout.buffer.write(result.stdout)
    sys.stderr.buffer.write(result.stderr)
    raise SystemExit(result.returncode)

if entry == "herdr_agent_bindings.py" and action == "wait-for-launch":
    result = subprocess.run([sys.executable, *args])
    if result.returncode == 0 and mode == "ack-exited":
        # The launch was positively bound. End that exact terminal before the
        # parent checks its provider's first screen.
        sys.path.insert(0, {str(ROOT / "bin/lib")!r})
        from herdr_runtime import HerdrClient, Target
        HerdrClient.from_env().close(Target(**json.loads(receipts.read_text())))
        (root / "acknowledged-and-ended").touch()
    raise SystemExit(result.returncode)

if entry == "agentstack-herdr" and action == "close":
    (root / "cleanup-close-attempt").touch()
os.execv(sys.executable, [sys.executable, *args])
""")
    shim.chmod(0o700)
    return shim


def fail_after_registration(tmp_path, program, fail_method, *, creation="ack-exited", retention=None):
    env, work = _fake_launch_env(tmp_path, codex=program == "codex")
    runtime = Path(env["AGENTSTACK_RUNTIME_DIR"])
    env.update(AGENTSTACK_PYTHON=str(_launch_fault(tmp_path, creation)), AGENTSTACK_CHILD_SHELL="/bin/bash",
               AGENTSTACK_MAIL_HTTP_BEARER_MODE="disabled")
    env.pop("AGENTSTACK_CHILD_RESUME_RETENTION_DAYS", None)
    if retention is not None:
        env["AGENTSTACK_CHILD_RESUME_RETENTION_DAYS"] = retention
    args = ["/bin/bash", str(ROOT / "hooks/spawn_child.sh")]
    if program == "codex":
        args += ["--codex", "--model", "gpt-5.5"]
    else:
        args += ["--model", "claude-sonnet-4-6"]
    args += ["--resources", "src/trial.txt", "Synthetic failure task", str(work)]

    with running_herdr() as (_, client), mail_fixture(fail_method) as (url, state):
        env.update(AGENTSTACK_MCP_URL=url, AGENTSTACK_HERDR_SOCKET=str(client.path),
                   AGENTSTACK_HERDR_BIN=client.binary)
        result = subprocess.run(args, env=env, cwd=ROOT, capture_output=True, text=True, timeout=45)
        assert state["registered"], result.stderr
        assert (tmp_path / "launch-requested").exists(), result.stderr
        assert result.returncode != 0
        assert state["token"] not in result.stdout + result.stderr
        bindings = AgentBindings(runtime, client)
        receipt = tmp_path / "launch-receipt.json"
        if creation == "ack-exited":
            if not (tmp_path / "acknowledged-and-ended").exists():
                target = Target(**json.loads(receipt.read_text()))
                try:
                    screen = client.read(target, source="recent-unwrapped")
                except HerdrError as exc:
                    screen = exc.code
                pytest.fail(f"fixture terminal did not acknowledge its launch ({bindings.status(NAME)}): "
                            f"{screen}\n{result.stderr}")
            assert bindings.status(NAME) == "replaced"
            assert not client.snapshot()["panes"]
        elif creation == "created-unconfirmed":
            binding = wait_until(lambda: bindings.resolve(NAME))
            assert binding["target"]["terminal_id"] == json.loads(receipt.read_text())["terminal_id"]
        else:
            assert not receipt.exists()
            assert not client.snapshot()["panes"]
    return result, state, runtime


@pytest.mark.parametrize("program", ["claude", "codex"])
@pytest.mark.parametrize("fail_method", ["release_file_reservations", "retire_agent", "whois"])
def test_failed_spawn_rpc_disconnect_keeps_recovery_material(tmp_path, program, fail_method):
    result, state, runtime = fail_after_registration(tmp_path, program, fail_method)
    token = runtime / ("agent_token_" + NAME)
    child = runtime / "child-agents" / (NAME + ".json")
    assert token.is_file(), result.stderr
    assert token.read_text().strip() == state["token"]
    assert child.is_file(), result.stderr
    assert json.loads(child.read_text())["registration_token"] == state["token"]
    assert fail_method in state["calls"]


@pytest.mark.parametrize("program", ["claude", "codex"])
@pytest.mark.parametrize("retention", [None, "30"])
def test_confirmed_failed_spawn_cleanup_deletes_without_resume_retention(tmp_path, program, retention):
    _result, state, runtime = fail_after_registration(tmp_path, program, None, retention=retention)
    assert state["retired"]
    assert state["calls"][-3:] == ["release_file_reservations", "retire_agent", "whois"]
    assert not (runtime / ("agent_token_" + NAME)).exists()
    assert not (runtime / "child-agents" / (NAME + ".json")).exists()


@pytest.mark.parametrize("program", ["claude", "codex"])
@pytest.mark.parametrize("creation", ["uncreated-unconfirmed", "created-unconfirmed"])
def test_unconfirmed_creation_keeps_identity_without_killing_or_retiring(tmp_path, program, creation):
    result, state, runtime = fail_after_registration(tmp_path, program, None, creation=creation)
    assert "creation unconfirmed" in result.stderr
    assert (runtime / ("agent_token_" + NAME)).is_file()
    assert (runtime / "child-agents" / (NAME + ".json")).is_file()
    assert not {"release_file_reservations", "retire_agent"}.intersection(state["calls"])
    assert not (tmp_path / "cleanup-close-attempt").exists()
    assert (tmp_path / "launch-receipt.json").exists() == (creation == "created-unconfirmed")


@pytest.mark.parametrize("scenario", ["pending", "unreachable", "kill_failed", "still_alive", "updating", "stopped"])
def test_started_child_cleanup_requires_stop_confirmation(tmp_path, scenario):
    """Require proven absence before either Mail cleanup or local deletion."""
    source = (ROOT / "hooks/spawn_child.sh").read_text()
    begin = source.index("cleanup_on_failure() {")
    body = source[begin:source.index("\n}\n", begin) + 3]
    recovery = tmp_path / "recovery"
    recovery.mkdir()
    for name in ("token", "state", "worktree"):
        (recovery / name).write_text("synthetic material")
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    (hooks / "cleanup-child-agent.sh").write_text(
        'echo cleanup >> "$TEST_ROOT/calls"\nrm -rf "$TEST_ROOT/recovery"\n')
    script = r'''
export TEST_ROOT=ROOT_VALUE
HOOKS_DIR="$TEST_ROOT/hooks"
SPAWN_COMPLETED=false
CHILD_SESSION_STARTED=true
CHILD_NAME=SyntheticChild
USE_CODEX=true
SCENARIO=SCENARIO_VALUE
CHILD_SESSION_START_PENDING=false
if [[ "$SCENARIO" == pending ]]; then CHILD_SESSION_START_PENDING=true; CHILD_SESSION_STARTED=false; fi
warn_if_uninjected() { :; }
codex_self_update_on_screen() { [[ "$SCENARIO" == updating ]]; }
leave_updating_codex_child() { echo "updater:$*" >> "$TEST_ROOT/calls"; }
cleanup_worktree() { echo worktree >> "$TEST_ROOT/calls"; }
discard_claude_launch_record() { echo discard >> "$TEST_ROOT/calls"; }
ags_child_terminal_exists() {
    [[ "$1" == SyntheticChild ]] || return 2
    echo observe >> "$TEST_ROOT/calls"
    [[ "$SCENARIO" != unreachable ]] || return 2
    [[ ! -f "$TEST_ROOT/closed" ]]
}
ags_bound_terminal() {
    [[ "$1" == close && "$2" == SyntheticChild ]] || return 2
    echo close >> "$TEST_ROOT/calls"
    [[ "$SCENARIO" != kill_failed ]] || return 1
    [[ "$SCENARIO" == still_alive ]] || touch "$TEST_ROOT/closed"
}
'''.replace("ROOT_VALUE", shlex.quote(str(tmp_path))).replace("SCENARIO_VALUE", scenario)
    result = subprocess.run(["/bin/bash", "-c", script + body + "\ncleanup_on_failure\n"],
                            capture_output=True, text=True, timeout=5)
    calls = (tmp_path / "calls").read_text().splitlines() if (tmp_path / "calls").exists() else []
    if scenario == "stopped":
        assert result.returncode == 0, result.stderr
        assert calls == ["observe", "close", "observe", "cleanup", "worktree", "discard"]
        assert not recovery.exists()
    else:
        assert result.returncode != 0
        assert calls == {
            "pending": [],
            "unreachable": ["observe"],
            "kill_failed": ["observe", "close"],
            "still_alive": ["observe", "close", "observe"],
            "updating": ["updater:SyntheticChild true"],
        }[scenario]
        assert "cleanup" not in calls
        assert "worktree" not in calls
        assert "discard" not in calls
        assert sorted(p.name for p in recovery.iterdir()) == ["state", "token", "worktree"]


@pytest.mark.parametrize("fail_method", [None, "release_file_reservations", "retire_agent", "whois"])
def test_direct_update_watch_confirms_mail_cleanup_before_removing_worktree(tmp_path, fail_method):
    """The actual shared cleanup receives the retained identity after updater stop."""
    runtime = tmp_path / "runtime"
    child_dir = runtime / "child-agents"
    child_dir.mkdir(parents=True)
    token = runtime / ("agent_token_" + NAME)
    token.write_text("synthetic-watch-token")
    child = child_dir / (NAME + ".json")
    child.write_text(json.dumps({"project_key": "/shared/project", "registration_token": token.read_text()}))
    repo = tmp_path / "source"
    repo.mkdir()
    worktree = tmp_path / "worktree"
    branch = f"exp/{NAME}"
    home = tmp_path / "home"
    home.mkdir()
    env = {key: value for key, value in os.environ.items()
           if key not in {"AGENTSTACK_CHILD_RESUME_RETENTION_DAYS", "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"}}
    env.update(HOME=str(home), HOOKS_DIR=str(ROOT / "hooks"), AGENTSTACK_HOOKS_DIR=str(ROOT / "hooks"),
               AGENTSTACK_RUNTIME_DIR=str(runtime), AGENTSTACK_PYTHON=sys.executable,
               AGENTSTACK_PROJECT_KEY="/shared/project", AGENTSTACK_MAIL_HTTP_BEARER_MODE="disabled",
               AGENTSTACK_REGISTER_LIB=str(ROOT / "bin/lib/agentstack-register.sh"),
               GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1")

    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo), *args], text=True, env=env)

    git("init", "-q")
    git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "--allow-empty", "-qm", "Initial fixture")
    git("worktree", "add", "-q", "-b", branch, str(worktree))
    (worktree / "kept.txt").write_text("synthetic work")

    source = (ROOT / "hooks/spawn_child.sh").read_text()
    start = source.index("codex_update_watch() {")
    body = source[start:source.index("\n}\n", start) + 3]
    script = ('SPAWN_INCIDENT_LOG="$1"\n. "$2"\n' + body
              + '\ncodex_update_watch "$3" "$4" "$5" "$3" 30 5 true\n')
    writer = """import os, pathlib, sys, time
sys.path.insert(0, sys.argv[1])
from herdr_agent_bindings import AgentBindings
from herdr_runtime import HerdrClient
AgentBindings(pathlib.Path(os.environ["AGENTSTACK_RUNTIME_DIR"]), HerdrClient.from_env()).bind_current(
    sys.argv[2], os.getpid())
print("fixture update finished", flush=True)
time.sleep(120)
"""
    with running_herdr() as (_, client), mail_fixture(fail_method) as (url, state):
        state.update(registered=True, token=token.read_text())
        env.update(AGENTSTACK_MCP_URL=url, AGENTSTACK_HERDR_SOCKET=str(client.path),
                   AGENTSTACK_HERDR_BIN=client.binary)
        target = client.launch(
            "Fixture update host", str(worktree), [sys.executable, "-c", writer, str(ROOT / "bin/lib"), NAME],
            {key: env[key] for key in ("AGENTSTACK_RUNTIME_DIR", "AGENTSTACK_PROJECT_KEY", "AGENTSTACK_HERDR_SOCKET")},
        )
        wait_until(lambda: "fixture update finished" in client.read(target))
        result = subprocess.run(
            ["/bin/bash", "-c", script, "watch", str(tmp_path / "incidents"),
             str(ROOT / "bin/lib/agentstack-launch.sh"), NAME, str(worktree), str(repo)],
            env=env, capture_output=True, text=True, timeout=20,
        )
        assert not client.snapshot()["panes"], result.stderr
    notes = (tmp_path / "incidents").read_text()
    assert "registration was rolled back" not in notes
    retained_branch = git("for-each-ref", "--format=%(refname:short)", f"refs/heads/{branch}").strip()
    if fail_method is None:
        assert result.returncode == 0, result.stderr
        assert state["calls"] == ["release_file_reservations", "retire_agent", "whois"]
        assert "retirement confirmed" in notes
        assert not token.exists() and not child.exists() and not worktree.exists()
        assert not retained_branch
    else:
        assert result.returncode != 0
        assert "Mail cleanup unknown" in notes
        assert "retirement confirmed" not in notes
        assert token.exists() and child.exists() and worktree.exists()
        assert retained_branch == branch
