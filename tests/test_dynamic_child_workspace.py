"""Covered child launcher and rendered runner paths derive protection from their target.

Dashboard resume, persistent launch, and warm-pool reclaims are out of scope.
The tests use temporary repositories, private Herdr endpoints and no live Mail.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
from tempfile import TemporaryDirectory

import pytest

from _herdr_fixture import running_herdr, wait_until
from test_spawn_child_embed_task import _codex_handoff, _executable, _fake_launch_env


ROOT = Path(__file__).resolve().parents[1]
CONTEXT = ROOT / "hooks" / "project-context.sh"
FIELDS = ("PROJECT_KEY", "AGENTSTACK_PROJECT_KEY", "AGENTSTACK_PROJECT_REPOSITORY",
          "AGENTSTACK_PROJECT_WORK_DIR", "AGENTSTACK_PROJECT_WORKTREE_ROOT",
          "AGENTSTACK_PROTECTED_ROOTS", "AGENTSTACK_EXTRA_PROTECTED_ROOTS",
          "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR")
DUMP = shlex.join([sys.executable, "-c", "import json,os; print(json.dumps({k:os.environ.get(k) for k in " + repr(FIELDS) + "}))"])


def git(*args):
    subprocess.run(["git", *map(str, args)], check=True, capture_output=True, text=True)


def repository(path):
    path.mkdir()
    git("init", path)
    git("-C", path, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "--allow-empty", "-m", "fixture")
    return path


def environment(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    return {"PATH": os.environ["PATH"], "HOME": str(home), "AGENTSTACK_HOME": str(home / ".agentstack"),
            "AGENTSTACK_LABEL_PREFIX": "org.agentstack.test.dynamic-child",
            "AGENTSTACK_PROTECTED_ROOTS": "/old/runtime/root", "GIT_DIR": "/old/.git",
            "GIT_WORK_TREE": "/old", "GIT_COMMON_DIR": "/old/.git"}


def test_child_target_replaces_parent_and_recomputes_worktree_before_forwarding(tmp_path):
    source = repository(tmp_path / "source")
    linked = tmp_path / "child-worktree"
    git("-C", source, "worktree", "add", "-b", "child", linked)
    vault = linked / "vault"
    vault.mkdir()
    text = (ROOT / "hooks" / "spawn_child.sh").read_text()
    functions = ""
    for name in ("prepare_child_workspace_context", "append_child_workspace_environment"):
        start = text.index(name + "() {")
        functions += text[start:text.index("\n}\n", start) + 3]
    command = (f"source {shlex.quote(str(CONTEXT))}; " + functions +
               f"PROJECT_KEY=shared-mail; WORK_DIR={shlex.quote(str(source))}; "
               "prepare_child_workspace_context || exit $?; "
               f"WORK_DIR={shlex.quote(str(vault))}; "
               "prepare_child_workspace_context || exit $?; "
               "HERDR_ENV_ARGS=(); append_child_workspace_environment; " + DUMP +
               "; printf '%s\\n' \"${HERDR_ENV_ARGS[@]}\"")
    env = environment(tmp_path)
    env["AGENTSTACK_EXTRA_PROTECTED_ROOTS"] = str(vault)
    result = subprocess.run(["bash", "-c", command], env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()
    context = json.loads(lines[0])
    assert context["PROJECT_KEY"] == "shared-mail"
    assert context["AGENTSTACK_PROJECT_REPOSITORY"] == str(source)
    assert context["AGENTSTACK_PROJECT_WORK_DIR"] == str(vault)
    assert context["AGENTSTACK_PROJECT_WORKTREE_ROOT"] == str(linked)
    assert context["AGENTSTACK_PROTECTED_ROOTS"] == str(vault)
    assert all(context[key] is None for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR"))
    assert f"AGENTSTACK_PROTECTED_ROOTS={vault}" in lines
    assert f"AGENTSTACK_EXTRA_PROTECTED_ROOTS={vault}" in lines
    assert "/old/runtime/root" not in result.stdout


def spawn_fixture(tmp_path, env, workdir, *, codex):
    name = "WorkspaceChild"
    handoff = _codex_handoff(tmp_path, name)
    if not codex:
        binding = handoff.with_name(handoff.name + ".binding.json")
        row = json.loads(binding.read_text())
        row["program"] = "claude-code"
        binding.write_text(json.dumps(row))
    command = ["/bin/bash", str(ROOT / "hooks/spawn_child.sh"), "--pre-registered", name,
               "--child-token-file", str(handoff)]
    if codex:
        command.append("--codex")
    return subprocess.run([*command, "mail task", str(workdir)], cwd=ROOT, env=env, text=True,
                          capture_output=True, timeout=60)


@pytest.mark.parametrize("codex", [False, True], ids=["claude", "codex"])
@pytest.mark.parametrize("source", ["workspace", "extra"])
@pytest.mark.parametrize("marker,name", [("[", "folder[ab]"), ("*", "folder*"), ("?", "folder?"), ("\\", "folder\\child")])
def test_child_unsupported_roots_stop_before_runtime_writes_or_herdr(tmp_path, codex, source, marker, name):
    env, target = _fake_launch_env(tmp_path, codex=codex)
    root = tmp_path / name
    root.mkdir()
    if source == "workspace":
        target = root
    else:
        env["AGENTSTACK_EXTRA_PROTECTED_ROOTS"] = str(root)
    with TemporaryDirectory(prefix="ot-context-", dir="/tmp") as folder:
        endpoint = Path(folder).resolve() / "herdr.sock"
        env["AGENTSTACK_HERDR_SOCKET"] = str(endpoint)
        result = spawn_fixture(tmp_path, env, target, codex=codex)
        assert result.returncode != 0
        assert "characters unsupported by ORRERY Mail " + repr(marker) in result.stderr
        assert str(root) in result.stderr
        assert not Path(env["AGENTSTACK_RUNTIME_DIR"]).exists()
        assert not endpoint.exists()


@pytest.mark.parametrize("codex", [False, True], ids=["claude", "codex"])
def test_child_provider_receives_pinned_target_after_login_defaults(tmp_path, codex):
    env, _ = _fake_launch_env(tmp_path, codex=codex)
    env["AGENTSTACK_PYTHON"] = sys.executable
    env["AGENTSTACK_RUNTIME_DIR"] = str(tmp_path / "child's runtime")
    custom_hooks = tmp_path / "custom-hooks"
    custom_hooks.mkdir()
    for entry in (ROOT / "hooks").iterdir():
        if entry.name not in {"project-context.sh", "cleanup-child-agent.sh"}:
            (custom_hooks / entry.name).symlink_to(entry)
    (custom_hooks / "cleanup-child-agent.sh").write_text("exit 0\n")
    env["AGENTSTACK_HOOKS_DIR"] = str(custom_hooks)

    target = repository(tmp_path / "approved")
    nested = target / "nested"
    nested.mkdir()
    vault = target / "shared vault"
    vault.mkdir()
    env["AGENTSTACK_EXTRA_PROTECTED_ROOTS"] = str(vault)
    env["AGENTSTACK_PROTECTED_ROOTS"] = "/previous/agent/root"
    dump = tmp_path / "provider-env.json"
    invoked_login = tmp_path / "login-hook-ran"
    shell = tmp_path / "stale-login-shell"
    _executable(shell, f"""#!/bin/bash
if [[ -n "${{HERDR_PANE_ID:-}}" && "$1" == '-lc' ]]; then
  test -f "$AGENTSTACK_LAUNCH_CONTEXT_HELPER" || exit 23
  test "$AGENTSTACK_LAUNCH_CONTEXT_HELPER" = {shlex.quote(str(CONTEXT))} || exit 24
  touch {shlex.quote(str(invoked_login))}
  cd {shlex.quote(str(tmp_path))}
  export PROJECT_KEY=stale-login AGENTSTACK_PROJECT_KEY=stale-login
  export AGENTSTACK_RUNTIME_DIR=/stale/runtime AGENTSTACK_MCP_URL=http://127.0.0.1:8/mcp
  export AGENTSTACK_EXTRA_PROTECTED_ROOTS=/stale/login/extra AGENTSTACK_PROTECTED_ROOTS=/stale/login/root
  export GIT_DIR=/stale/.git AGENTSTACK_MAIL_DISABLED=1
fi
exec /bin/bash "$@"
""")
    env["AGENTSTACK_CHILD_SHELL"] = str(shell)
    provider = "codex" if codex else "claude"
    cli = Path(env[f"AGENTSTACK_{provider.upper()}_BIN"])
    screen = "gpt-5.5 xhigh · ~/workspace\n• Working (1s • esc to interrupt)" if codex else "❯ "
    _executable(cli, f"""#!{sys.executable}
import json,os,pathlib,sys,time
if '--help' in sys.argv:
    print('--ask-for-approval <POLICY>')
    raise SystemExit(0)
if '--version' in sys.argv:
    print({("codex-cli 0.160.0" if codex else "2.1.300 (Claude Code)")!r})
    raise SystemExit(0)
out=pathlib.Path({str(dump)!r})
temporary=out.with_suffix('.tmp')
names={FIELDS + ("AGENTSTACK_RUNTIME_DIR", "AGENTSTACK_MCP_URL", "AGENTSTACK_PROTECTION_CONTEXT",
                 "AGENTSTACK_LAUNCH_WORK_DIR", "HERDR_PANE_ID", "HERDR_SOCKET_PATH")!r}
temporary.write_text(json.dumps({{"cwd":os.getcwd(),"env":{{key:os.environ[key] for key in names if key in os.environ}}}}))
temporary.replace(out)
print({screen!r},flush=True)
time.sleep(60)
""")
    with running_herdr() as (_, herdr):
        env["AGENTSTACK_HERDR_SOCKET"] = str(herdr.path)
        result = spawn_fixture(tmp_path, env, nested, codex=codex)
        assert result.returncode == 0, result.stderr
        wait_until(dump.is_file)
        assert invoked_login.exists()
        seen = json.loads(dump.read_text())
        assert seen["cwd"] == str(nested)
        assert seen["env"]["PROJECT_KEY"] == "/shared/project"
        if codex:
            for key in ("AGENTSTACK_RUNTIME_DIR", "AGENTSTACK_PROJECT_KEY", "AGENTSTACK_MCP_URL"):
                assert seen["env"][key] == env[key]
        assert seen["env"]["AGENTSTACK_PROTECTED_ROOTS"] == f"{vault}:{nested}"
        assert seen["env"]["AGENTSTACK_EXTRA_PROTECTED_ROOTS"] == str(vault)
        assert seen["env"]["AGENTSTACK_PROTECTION_CONTEXT"] == "workspace-v1"
        assert "GIT_DIR" not in seen["env"]
        assert "AGENTSTACK_LAUNCH_WORK_DIR" not in seen["env"]
        assert seen["env"]["HERDR_SOCKET_PATH"] == str(herdr.path)
        assert herdr.pane(seen["env"]["HERDR_PANE_ID"])["cwd"] == str(nested)


@pytest.mark.parametrize("launcher", ["spawn_gemini_child.sh", "spawn_gemini_preregistered.sh"])
def test_gemini_runner_recomputes_its_isolated_worktree_context(tmp_path, launcher):
    source = repository(tmp_path / "source")
    linked = tmp_path / "child worktree"
    git("-C", source, "worktree", "add", "-b", "child", linked)
    vault = tmp_path / "extra root"
    vault.mkdir()
    script = (ROOT / "hooks" / launcher).read_text()
    # Exercise the real generated runner prefix; Mail/provider processes are
    # outside this test. Its target and explicit extras are pinned at render.
    prefix = script.split('cat > "$RUNNER_FILE" <<EOF\n', 1)[1].split('git_excludes_file=', 1)[0]
    if launcher == "spawn_gemini_child.sh":
        prefix = prefix.split('RESOURCES=', 1)[0]
    runner = tmp_path / "runner.sh"
    render_env = environment(tmp_path)
    render_env.update({
        "WORKTREE_DIR": str(linked), "WORKSPACE_DIR": str(linked), "CHILD_NAME": "WorkspaceGemini", "PARENT_NAME": "Parent",
        "PARENT_AGENT": "Parent", "PROJECT_KEY": "shared-namespace", "AGENTSTACK_HOME_DIR": str(tmp_path),
        "HOOKS_DIR": str(ROOT / "hooks"), "PROJECT_CONTEXT_HELPER": str(CONTEXT),
        "RUNTIME_DIR": str(tmp_path / "runtime"), "MCP_URL": "http://127.0.0.1:9/mcp",
        "MAIL_ENV": str(tmp_path / "mail.env"), "HTTP_BEARER_MODE": "disabled",
        "PYTHON_BIN": sys.executable, "AGENTSTACK_EXTRA_PROTECTED_ROOTS": str(vault),
    })
    rendered = subprocess.run(["bash", "-c", "cat <<EOF\n" + prefix + "EOF\n"],
                              env=render_env, capture_output=True, text=True)
    assert rendered.returncode == 0, rendered.stderr
    runner.write_text(rendered.stdout + DUMP + "\n")
    stale = {**render_env, "AGENTSTACK_PROJECT_KEY": "wrong-terminal-namespace",
             "AGENTSTACK_EXTRA_PROTECTED_ROOTS": "/old/terminal/extra", "AGENTSTACK_PROTECTED_ROOTS": "/old/root"}
    launched = subprocess.run(["bash", str(runner)], env=stale, cwd=source,
                              capture_output=True, text=True)
    assert launched.returncode == 0, launched.stderr
    context = json.loads(launched.stdout)
    assert context["AGENTSTACK_PROJECT_KEY"] == "shared-namespace"
    assert context["AGENTSTACK_PROJECT_REPOSITORY"] == str(source)
    assert context["AGENTSTACK_PROJECT_WORK_DIR"] == str(linked)
    assert context["AGENTSTACK_PROJECT_WORKTREE_ROOT"] == str(linked)
    assert context["AGENTSTACK_PROTECTED_ROOTS"] == f"{vault}:{linked}"
    assert context["AGENTSTACK_EXTRA_PROTECTED_ROOTS"] == str(vault)
    assert all(context[key] is None for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR"))
