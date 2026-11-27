"""Exercise the real Herdr startup path for a fresh-directory Claude trust gate."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from service_teardown import TEST_LABEL_PREFIX


ROOT = Path(__file__).resolve().parents[1]
SPAWN = ROOT / "hooks/spawn_child.sh"


def test_fresh_workdir_trust_prompt_is_accepted_without_resubmitting_first_task(tmp_path):
    assert shutil.which("herdr"), "Claude child readiness requires real Herdr"
    bindir = tmp_path / "bin"
    bindir.mkdir()
    workdir = tmp_path / "code" / "test-project"
    workdir.mkdir(parents=True)
    home = tmp_path / "home"
    home.mkdir()
    claude = bindir / "claude"
    claude.write_text(
        '#!/bin/bash\n'
        '[[ "${1:-}" != --help ]] || exit 0\n'
        'printf "Do you trust the files in this folder?\\n  Yes\\n  No\\n"\n'
        'IFS= read -r answer || exit 1\n'
        '[[ -z "$answer" ]] || exit 2\n'
        'printf "accepted\\n" > trust.accepted\n'
        'printf "\\r\\033[2J\\033[H❯ \\n"\n'
        'if IFS= read -r -t 12 second; then printf "%s\\n" "$second" > duplicate.input; fi\n'
        'sleep 120\n',
        encoding="utf-8",
    )
    claude.chmod(0o700)
    codex = bindir / "codex"
    codex.write_text('#!/bin/bash\nprintf "%s\\n" "  --ask-for-approval <POLICY>"\n', encoding="utf-8")
    codex.chmod(0o700)
    handoff = tmp_path / "child-token"
    handoff.write_text("fixture-owner-token", encoding="utf-8")
    handoff.chmod(0o600)
    binding = handoff.with_name(handoff.name + ".binding.json")
    binding.write_text(json.dumps({"agent_id": 73, "agent_name": "Fresh-Curie",
                                   "project_key": "/shared/project", "program": "claude-code"}), encoding="utf-8")
    binding.chmod(0o600)

    with tempfile.TemporaryDirectory(prefix="ot-start-", dir=Path("/tmp").resolve()) as directory:
        env = {**os.environ,
               "PATH": f"{bindir}:{os.environ['PATH']}",
               "HOME": str(home), "SHELL": "/bin/bash",
               "PARENT_AGENT": "ParentAgent",
               "PROJECT_KEY": "/shared/project",
               "AGENTSTACK_PROJECT_KEY": "/shared/project",
               "AGENTSTACK_RUNTIME_DIR": str(tmp_path / "runtime"),
               "AGENTSTACK_HERDR_SOCKET": str(Path(directory) / "herdr.sock"),
               "AGENTSTACK_CLAUDE_BIN": str(claude),
               "AGENTSTACK_HOOKS_DIR": str(ROOT / "hooks"),
               "AGENTSTACK_HOME": str(tmp_path / "agentstack"),
               "AGENTSTACK_LABEL_PREFIX": TEST_LABEL_PREFIX,
               "AGENTSTACK_REGISTER_LIB": str(ROOT / "bin/lib/agentstack-register.sh"),
               "AGENTSTACK_MCP_PROXY": str(tmp_path / "missing-proxy"),
               "AGENTSTACK_MCP_URL": "http://127.0.0.1:9/mcp",
               "AGENTSTACK_CHILD_START_CHECK": "0",
               "AGENTSTACK_TERMINAL": "none"}
        try:
            result = subprocess.run(
                ["/bin/bash", str(SPAWN), "--pre-registered", "Fresh-Curie",
                 "--child-token-file", str(handoff), "--model", "sonnet",
                 "read the inbox", str(workdir)],
                cwd=ROOT, env=env, text=True, capture_output=True, timeout=60,
            )
            assert result.returncode == 0, result.stderr
            assert result.stdout.strip() == "Fresh-Curie"
            assert "Claude trust dialog detected" in result.stderr
            assert (workdir / "trust.accepted").read_text() == "accepted\n"
            assert not (workdir / "duplicate.input").exists()
        finally:
            subprocess.run([sys.executable, str(ROOT / "bin/agentstack-herdr"), "stop-server"],
                           env=env, timeout=10, capture_output=True)
