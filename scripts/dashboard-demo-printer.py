#!/usr/bin/env python3
"""Render a deterministic demo-agent screen inside an isolated Herdr terminal."""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path


_STOP = False


def _stop(_signum: int, _frame: object) -> None:
    global _STOP
    _STOP = True


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-file", required=True, type=Path)
    parser.add_argument("--agent", required=True)
    parser.add_argument("--fixture-process", type=Path)
    parser.add_argument("--fixture-process-name", choices=("claude", "codex"))
    return parser


def _paint(title: str, text: str) -> None:
    lines = text.rstrip().splitlines()
    try:
        pane_rows = os.get_terminal_size(sys.stdout.fileno()).lines
    except OSError:
        pane_rows = 24
    # Keep the current prompt near the bottom and erase history from prior frames.
    lead = "\n" * max(0, pane_rows - len(lines) - 1)
    sys.stdout.write(f"\033]2;{title}\a\033[3J\033[H\033[2J" + lead + "\n".join(lines) + "\n")
    sys.stdout.flush()


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if os.environ.get("CLAUDECODE") != "1":
        raise RuntimeError("demo terminal safety environment is unavailable")
    runtime = Path(os.environ["AGENTSTACK_RUNTIME_DIR"])
    root = runtime.parent
    sys.path.insert(0, str(root / "payload" / "bin" / "lib"))
    from herdr_agent_bindings import AgentBindings
    from herdr_runtime import HerdrClient

    for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(signum, _stop)
    bindings = AgentBindings(runtime, HerdrClient.from_env())
    fixture = None
    if args.fixture_process:
        fixture = subprocess.Popen(
            [args.fixture_process_name, "86400"], executable=args.fixture_process,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    previous_name = None
    previous_screen = None
    try:
        while not _STOP:
            state = json.loads(args.state_file.read_text(encoding="utf-8"))
            title, text = state["title"], state["capture"]
            screen = (title, text)
            if screen != previous_screen:
                _paint(title, text)
                previous_screen = screen
            # The ordinary staging prefix keeps idle printers outside the roster.
            name = args.agent if state["active"] else f"pending-orrery-resume-demo-{args.agent}"
            if name != previous_name:
                bindings.bind_current(name, os.getpid(), previous=previous_name)
                previous_name = name
            if fixture is not None and fixture.poll() is not None:
                raise RuntimeError("demo fixture process exited")
            time.sleep(0.10)
    finally:
        if fixture is not None and fixture.poll() is None:
            fixture.terminate()
            fixture.wait(timeout=2)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
