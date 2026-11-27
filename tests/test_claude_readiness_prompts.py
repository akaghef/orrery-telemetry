"""Claude readiness: screens the launcher must not answer, and failure records.

Claude Code asks some questions once, for the user. The known Chrome choice
stays open without launcher input. Unrecognized choices, timeouts, and dead
sessions retain their existing failure diagnostics.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
import json
import pathlib
import stat
import subprocess
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from service_teardown import TEST_LABEL_PREFIX  # noqa: E402
from _herdr_fixture import running_herdr, wait_until
from herdr_agent_bindings import AgentBindings


ROOT = pathlib.Path(__file__).resolve().parent.parent
SPAWN = ROOT / "hooks" / "spawn_child.sh"

# As captured on WSL (Claude Code 2.1.284), 2026-09-29.
CHROME_PROMPT = """\
  Claude in Chrome extension detected
  Claude will use your Chrome browser by default — navigating sites, filling
  forms, and capturing screenshots in your existing session.
  This session is in Auto mode, so an AI classifier approves routine browser
  actions — you are only prompted when it is unsure. Turn browser tools off
  for future sessions with /chrome.
  ❯ No, keep browser tools off
    Yes, use my browser
  Enter to confirm · Esc to keep browser tools off
"""
INCOMPLETE_CHROME_PROMPT = CHROME_PROMPT[:CHROME_PROMPT.index("  Enter to confirm")]
CHROME_NOTICE = """\
  Claude in Chrome
  Claude can use Chrome through its extension: open sites, fill forms, take
  screenshots, record GIFs, and read console logs and network requests.
  Requires the Chrome extension. Get started at https://claude.ai/chrome
  Claude Code asks before Claude browses, clicks, or types on a site, unless
  your permission mode or a rule in /permissions answers for you. Sites you
  approved in the extension don't carry over.
  For more info, use /chrome or visit https://code.claude.com/docs/en/chrome
  Enter to continue · Esc to close
"""
# Claude Code 2.1.289's first-run setup, captured 2026-10-04 in a HOME whose
# ~/.claude.json has no hasCompletedOnboarding (theme already in settings.json).
ONBOARDING_THEME = """\
 Let's get started.
 Choose the text style that looks best with your terminal
 To change this later, run /theme
     Auto (match terminal)
 ❯ ✔ Dark mode
     Light mode
     Dark mode (colorblind-friendly)
     Light mode (colorblind-friendly)
     Dark mode (ANSI colors only)
     Light mode (ANSI colors only)
 ╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌
  1  function greet() {
  2 -  console.log("Hello, World!");
  2 +  console.log("Hello, Claude!");
  3  }
 ╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌
  Syntax theme: Monokai Extended (ctrl+t to disable)
"""
ONBOARDING_LOGIN = """\
 Claude Code can be used with your Claude subscription or billed based on API usage through your Console account.
 Select login method:
 ❯ 1. Claude account with subscription · Pro, Max, Team, or Enterprise
   2. Anthropic Console account · API usage billing
   3. 3rd-party platform · Amazon Bedrock, Microsoft Foundry, Google Vertex AI
"""
# The two screens after login, as reported from a 2.1.289 run on a fresh WSL
# (2026-10-04); the launcher keys on "Press Enter to continue" plus the heading.
ONBOARDING_LOGIN_DONE = " Login successful. Press Enter to continue…\n"
ONBOARDING_SECURITY = """\
 Security notes:
 1. Claude can make mistakes
    You should always review Claude's responses, especially when
    running code.
 2. Due to prompt injection risks, only use it with code you trust
 Press Enter to continue…
"""
FIRST_RUN_REASON = (
    "Claude Code's first-run setup is not finished on this machine. Run 'claude' "
    "once in a terminal and go through text style, login, Security notes and "
    "trusting the folder until the normal input prompt appears, then /exit (if a "
    "'claude' window is still on those screens, finish it there). Then launch the "
    "child again."
)
TRUST_OLD = "Do you trust the files in this folder?\n  Yes\n  No\n"
READY = "\n❯ \n"
TRUST_NEW_UNSELECTED = "Quick safety check\n  \u276f No, exit\n    Yes, I trust this folder\n"
TRUST_NEW_SELECTED = "Quick safety check\n    No, exit\n  \u276f Yes, I trust this folder\n"
UNKNOWN_CHOICE = """\
  Something new to decide
  ❯ 1. Option A
    2. Option B
  Enter to confirm
"""
LOADING = "Starting Claude Code…\n  loading plugins\n"
# Tests advance the scripted provider on the next actual visible-screen read.
# The provider publishes an OSC title after the screen bytes, so the reader
# waits for Herdr to observe that frame without inserting fixture text in it.
_PROVIDER = r"""
import json
import os
from pathlib import Path
import select
import sys
import tty

root = Path(ROOT)
if sys.argv[1:] == ["--version"]:
    print("2.1.300 (Claude Code)")
    raise SystemExit(0)
screens = json.loads((root / "screens.json").read_text())
requested = root / "polls"
die_after = int((root / "die-after").read_text())
tty.setraw(0)
frame = 0
while True:
    step = int(requested.read_text()) if requested.exists() else 1
    if die_after and step >= die_after:
        raise SystemExit(0)
    if step != frame:
        frame = step
        if frame <= len(screens):
            screen = screens[frame - 1].replace("\n", "\r\n")
            os.write(1, ("\x1b[2J\x1b[H" + screen + f"\x1b]2;readiness-frame-{frame}\x07").encode())
    if select.select([0], [], [], 0.01)[0]:
        data = os.read(0, 65536)
        if not data:
            break
        name = {b"\r": "enter", b"\x1b[B": "down"}.get(data, data.hex())
        with (root / "keys.jsonl").open("a") as keys:
            keys.write(json.dumps([frame, name]) + "\n")
"""

_CAPTURE_DRIVER = r"""
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import traceback

fixture = Path(ROOT)
argv = sys.argv[1:]

def errors(kind, value, frames):
    with (fixture / "driver-errors").open("a") as stream:
        traceback.print_exception(kind, value, frames, file=stream)
    sys.__excepthook__(kind, value, frames)

sys.excepthook = errors
if (len(argv) > 2 and Path(argv[0]).name == "herdr_agent_bindings.py" and argv[1] == "read"
        and "--source" in argv and argv[argv.index("--source") + 1] == "visible"):
    polls = fixture / "polls"
    step = int(polls.read_text()) + 1 if polls.exists() else 1
    pending = polls.with_suffix(".tmp")
    pending.write_text(str(step))
    pending.replace(polls)
    die_after = int((fixture / "die-after").read_text())
    frames = len(json.loads((fixture / "screens.json").read_text()))
    if step <= frames or die_after:
        sys.path.insert(0, str(Path(argv[0]).parent))
        from herdr_runtime import HerdrClient
        from herdr_agent_bindings import AgentBindings, configured_runtime_dir
        client = HerdrClient.from_env()
        registry = AgentBindings(configured_runtime_dir(), client)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            row = registry.resolve(argv[2])
            if row is None and die_after and step >= die_after:
                break
            if row is not None:
                panes = client.snapshot(deadline=deadline)["panes"]
                if any(pane["terminal_id"] == row["target"]["terminal_id"]
                       and pane.get("terminal_title") == f"readiness-frame-{step}" for pane in panes):
                    break
            time.sleep(0.01)
        else:
            raise RuntimeError(f"Herdr did not observe scripted frame {step}")
elif len(argv) > 2 and Path(argv[0]).name == "agentstack-herdr" and argv[1] == "input":
    keys = fixture / "keys.jsonl"
    previous = len(keys.read_bytes()) if keys.exists() else 0
    result = subprocess.run([sys.executable, *argv])
    if result.returncode == 0:
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if keys.exists() and len(keys.read_bytes()) > previous:
                break
            time.sleep(0.01)
        else:
            raise RuntimeError("Native input did not reach the provider's PTY")
    raise SystemExit(result.returncode)
os.execv(sys.executable, [sys.executable, *argv])
"""


@dataclass
class TerminalObservation:
    keys: list[tuple[int, str]]
    alive: bool


def _executable(path: pathlib.Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def _launch(tmp_path, screens, *, die_after=0):
    """Launch a pre-registered Claude fixture on a real Herdr terminal."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (tmp_path / "screens.json").write_text(json.dumps(screens), encoding="utf-8")
    (tmp_path / "die-after").write_text(str(die_after), encoding="utf-8")
    runtime = tmp_path / "runtime"
    runtime.mkdir(mode=0o700)
    workdir = tmp_path / "work"
    workdir.mkdir()
    shebang = f"#!{sys.executable}\n"
    fixture_root = f"ROOT = {str(tmp_path)!r}\n"
    _executable(bindir / "claude", shebang + fixture_root + _PROVIDER)
    _executable(bindir / "readiness-python", shebang + fixture_root + _CAPTURE_DRIVER)
    # The launcher counts its real 2s polling intervals. The fixture skips
    # their wall-clock sleep and synchronizes screen production with each read.
    _executable(bindir / "sleep", "#!/bin/bash\nexit 0\n")

    handoff = tmp_path / "child-token"
    handoff.write_text("child-owner-token", encoding="utf-8")
    handoff.chmod(0o600)
    binding = handoff.with_name(handoff.name + ".binding.json")
    binding.write_text(json.dumps({"agent_id": 73, "agent_name": "Probe-Curie",
                                   "project_key": "/shared/project", "program": "claude-code"}), encoding="utf-8")
    binding.chmod(0o600)

    home = tmp_path / "home"
    home.mkdir()
    with running_herdr(headless_geometry=(120, 100)) as (_, client):
        env = {**os.environ,
            "PATH": f"{bindir}:{os.environ['PATH']}",
            "HOME": str(home),
            "PARENT_AGENT": "ParentAgent",
            "PROJECT_KEY": "/shared/project",
            "AGENTSTACK_PROJECT_KEY": "/shared/project",
            "AGENTSTACK_RUNTIME_DIR": str(runtime),
            "AGENTSTACK_HERDR_SOCKET": str(client.path),
            "AGENTSTACK_HOOKS_DIR": str(ROOT / "hooks"),
            "AGENTSTACK_HOME": str(tmp_path / "agentstack"),
            "AGENTSTACK_LABEL_PREFIX": TEST_LABEL_PREFIX,
            "AGENTSTACK_REGISTER_LIB": str(ROOT / "bin/lib/agentstack-register.sh"),
            "AGENTSTACK_CLAUDE_BIN": str(bindir / "claude"),
            "AGENTSTACK_PYTHON": str(bindir / "readiness-python"),
            "AGENTSTACK_MCP_PROXY": str(tmp_path / "missing-proxy"),
            "AGENTSTACK_MCP_URL": "http://127.0.0.1:9/mcp",
            "AGENTSTACK_TERMINAL": "none",
        }
        env.pop("AGENTSTACK_SPAWN_INCIDENT_LOG", None)
        result = subprocess.run(
            ["/bin/bash", str(SPAWN), "--pre-registered", "Probe-Curie",
             "--child-token-file", str(handoff), "task", str(workdir)],
            cwd=ROOT, env=env, text=True, capture_output=True, timeout=60, check=False,
        )
        driver_errors = tmp_path / "driver-errors"
        if driver_errors.is_file():
            pytest.fail(driver_errors.read_text(encoding="utf-8"))
        registry = AgentBindings(runtime, client)
        if result.returncode != 0:
            wait_until(lambda: registry.status("Probe-Curie") != "live")
        alive = registry.status("Probe-Curie") == "live"
    keys = tmp_path / "keys.jsonl"
    events = [tuple(json.loads(line)) for line in keys.read_text().splitlines()] if keys.exists() else []
    polls_file = tmp_path / "polls"
    polls = int(polls_file.read_text()) if polls_file.exists() else 0
    incidents = runtime / "spawn_incidents.log"
    return result, TerminalObservation(events, alive), polls, incidents.read_text() if incidents.exists() else ""


def _keys(calls):
    return calls.keys


def test_chrome_question_leaves_the_child_alive_without_any_key(tmp_path):
    result, calls, polls, incidents = _launch(tmp_path, [CHROME_PROMPT])
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "Probe-Curie"
    assert _keys(calls) == []
    assert calls.alive
    assert polls == 1
    assert "Waiting for your Claude in Chrome choice" in result.stderr
    assert "No key was sent" in result.stderr
    assert not incidents


@pytest.mark.parametrize("screen", [ONBOARDING_THEME, ONBOARDING_LOGIN, ONBOARDING_LOGIN_DONE, ONBOARDING_SECURITY],
                         ids=["theme", "login", "login-done", "security-notes"])
def test_first_run_setup_stops_at_once_with_a_reason_and_no_key(tmp_path, screen):
    """Before the fix the theme screen read as no choice at all, so the child
    sat out the 60s timeout and the cockpit said only that it closed."""
    result, calls, polls, incidents = _launch(tmp_path, [screen])
    assert result.returncode != 0
    assert _keys(calls) == []
    assert polls == 1
    assert "readiness timeout" not in result.stderr
    assert "first-run setup (text style, login or Security notes). No key was sent" in result.stderr
    assert "first-run setup is not finished; not answered by the launcher (Probe-Curie)" in incidents
    reasons = [line for line in result.stderr.splitlines()
               if line.startswith("[spawn_child] reason: ")]
    assert reasons == [
        "[spawn_child] reason: " + FIRST_RUN_REASON
    ]
    assert not calls.alive


def test_incomplete_chrome_question_still_leaves_a_reason_line(tmp_path):
    result, calls, polls, incidents = _launch(tmp_path, [INCOMPLETE_CHROME_PROMPT])
    assert result.returncode != 0
    assert _keys(calls) == []
    assert "[spawn_child] reason: Claude Code is asking a one-time question about Claude in Chrome." in result.stderr


@pytest.mark.parametrize("screen,title", [
    (CHROME_NOTICE, "Claude in Chrome"),
    (CHROME_NOTICE.replace(" · ", "\u00a0·\u00a0"), "Claude in Chrome"),
    (UNKNOWN_CHOICE.replace("Enter to confirm", "Enter to confirm · Esc to cancel"),
     "Something new to decide"),
], ids=["chrome-notice", "nonbreaking-spaces", "another-confirm-dialog"])
def test_active_notice_footer_reports_the_heading_without_sending_a_key(tmp_path, screen, title):
    result, calls, polls, incidents = _launch(tmp_path, [screen])
    assert result.returncode != 0
    assert polls == 1
    assert _keys(calls) == []
    assert f"one-time question ({title}); not answered by the launcher" in incidents
    assert (
        f"[spawn_child] reason: Claude Code is asking a one-time question ({title}). "
        "Run 'claude' once in a terminal and answer it, then launch the child again."
    ) in result.stderr


def test_old_notice_footer_above_the_ready_prompt_is_not_active(tmp_path):
    result, _, _, _ = _launch(tmp_path, [CHROME_NOTICE + READY])
    assert result.returncode == 0, result.stderr
    assert "one-time question" not in result.stderr


def test_the_theme_screen_alone_is_not_mistaken_for_first_run_setup(tmp_path):
    """/theme opened by a user shows the same list but not the first-run
    heading; two cues are required."""
    later = ONBOARDING_THEME.replace("Choose the text style that looks best with your terminal", "Theme")
    result, calls, polls, incidents = _launch(tmp_path, [later, READY])
    assert "first-run setup" not in result.stderr


def test_chrome_question_replacing_the_trust_dialog_gets_no_key(tmp_path):
    """The wait loop saw the trust dialog, but by the time the trust helper
    captured again the Chrome question was up: no key may be sent."""
    result, calls, polls, incidents = _launch(tmp_path, [TRUST_OLD, CHROME_PROMPT])
    assert result.returncode == 0, result.stderr
    assert _keys(calls) == []
    assert "trust dialog is no longer on screen; not pressing a key" in result.stderr
    assert "Waiting for your Claude in Chrome choice" in result.stderr
    assert not incidents


@pytest.mark.parametrize("trust", ["old", "new"])
def test_trust_keys_land_only_on_trust_screens(tmp_path, trust):
    # Poll 1 and the helper's own capture (2) show the trust dialog; then the
    # Chrome question. Every key must be sent while screen 2 is up.
    screen = TRUST_OLD if trust == "old" else TRUST_NEW_SELECTED
    result, calls, polls, incidents = _launch(tmp_path, [screen, screen, CHROME_PROMPT])
    assert result.returncode == 0, result.stderr
    assert _keys(calls) == [(2, "enter")]
    assert "Waiting for your Claude in Chrome choice" in result.stderr


def test_new_trust_dialog_that_turns_into_the_question_after_down_gets_no_enter(tmp_path):
    # The Yes row is not selected: Down goes to the trust screen (2); the
    # capture after it shows the Chrome question (3), so Enter is not sent.
    result, calls, polls, incidents = _launch(
        tmp_path, [TRUST_NEW_UNSELECTED, TRUST_NEW_UNSELECTED, CHROME_PROMPT])
    assert result.returncode == 0, result.stderr
    assert _keys(calls) == [(2, "down")]
    assert "Yes row is not selected; not pressing Enter" in result.stderr


def test_a_leftover_trust_line_does_not_make_an_unknown_choice_a_trust_dialog(tmp_path):
    """A trust line still visible higher up, an unknown No/Yes choice below:
    the choice screen wins, no key is sent, and it stops after 10s."""
    screen = ("Do you trust the files in this folder?\n"
              "  (accepted)\n\n"
              "  Something new to decide\n"
              "  \u276f No\n"
              "    Yes\n"
              "  Enter to confirm\n")
    result, calls, polls, incidents = _launch(tmp_path, [screen])
    assert result.returncode != 0
    assert _keys(calls) == []
    assert "choice screen ORRERY does not recognise for 10s" in result.stderr
    assert "trust dialog persisted" not in result.stderr


# PinkMendeleev's probes on 0f04cdb: an earlier trust dialog (old or new
# wording) is still visible, and a different choice is the active one below it.
OTHER_CHOICE = "Settings prompt\n  \u276f Allow\n    Deny\n  Enter to confirm\n"
STALE_NEW_TRUST = ("Previous screen (accepted):\nQuick safety check\n    No, exit\n"
                   "  \u276f Yes, I trust this folder\n\n" + OTHER_CHOICE)
STALE_OLD_TRUST = "Previous: Do you trust the files in this folder?\n" + OTHER_CHOICE


@pytest.mark.parametrize("screens", [
    [STALE_NEW_TRUST],
    [STALE_OLD_TRUST],
    # The poll saw the real trust dialog; the helper's own capture already
    # shows the stale dialog with the new choice below it.
    [TRUST_NEW_SELECTED, STALE_NEW_TRUST],
], ids=["new-trust-remnant", "old-trust-remnant", "after-recapture"])
def test_only_the_active_choice_decides_and_a_trust_remnant_gets_no_key(tmp_path, screens):
    result, calls, polls, incidents = _launch(tmp_path, screens)
    assert result.returncode != 0
    assert _keys(calls) == []
    assert "choice screen ORRERY does not recognise for 10s" in result.stderr
    assert "|   \u276f Allow" in incidents


# MintHooke / Pink on 059a84f: an earlier dialog with "Yes" selected is still
# visible above the current one, where "No, exit" is selected.
OLD_YES_ABOVE = "Quick safety check\n    No, exit\n  \u276f Yes, I trust this folder\n\n"
CURRENT_NO = OLD_YES_ABOVE + TRUST_NEW_UNSELECTED + "  Enter to confirm \u00b7 Esc to exit\n"
CURRENT_YES = OLD_YES_ABOVE + TRUST_NEW_SELECTED + "  Enter to confirm \u00b7 Esc to exit\n"


def test_the_selected_row_is_read_from_the_active_dialog_only(tmp_path):
    # Poll (1) and the helper (2) see "No" selected below an old selected
    # "Yes": the helper must press Down, and Enter only once the capture after
    # it (3) shows "Yes" selected in the active dialog.
    result, calls, polls, incidents = _launch(tmp_path, [CURRENT_NO, CURRENT_NO, CURRENT_YES, READY])
    assert result.returncode == 0, result.stderr
    assert _keys(calls)[:2] == [
        (2, "down"), (3, "enter")]


def test_no_enter_while_the_active_dialog_still_has_no_selected(tmp_path):
    result, calls, polls, incidents = _launch(tmp_path, [CURRENT_NO])
    assert result.returncode != 0
    keys = _keys(calls)
    assert keys and all(key == "down" for _frame, key in keys), keys
    assert "Yes row is not selected; not pressing Enter" in result.stderr
    assert "selecting 'Yes, I trust this folder'" not in result.stderr


def test_a_trust_dialog_with_a_confirm_footer_is_still_accepted(tmp_path):
    trust = ("Quick safety check\n"
             "    No, exit\n"
             "  \u276f Yes, I trust this folder\n"
             "  Enter to confirm \u00b7 Esc to exit\n")
    result, calls, polls, incidents = _launch(tmp_path, [trust, trust, READY])
    assert result.returncode == 0, result.stderr
    assert _keys(calls)[0] == (2, "enter")


def test_chrome_question_is_recognised_by_its_options_alone(tmp_path):
    options_only = CHROME_PROMPT.replace("Claude in Chrome extension detected", "Browser tools")
    result, calls, _polls, _incidents = _launch(tmp_path, [options_only])
    assert result.returncode == 0, result.stderr
    assert _keys(calls) == []
    assert "Waiting for your Claude in Chrome choice" in result.stderr


@pytest.mark.parametrize("screen", [
    CHROME_PROMPT,
    CHROME_PROMPT.replace("❯ No", "  No").replace("  Yes", "❯ Yes"),
    CHROME_PROMPT.replace("Enter to confirm · Esc to keep", "Enter to confirm ·\n  Esc to keep"),
])
def test_chrome_question_appears_in_need_you_until_it_is_answered(screen):
    from dashboard.server import _parse_runtime

    assert _parse_runtime(screen)["act_state"] == "ask"
    assert _parse_runtime(screen + READY + "\n  ? for shortcuts\n")["act_state"] == "wait"


def test_unrecognised_choice_screen_stops_after_ten_seconds(tmp_path):
    result, calls, polls, incidents = _launch(tmp_path, [UNKNOWN_CHOICE])
    assert result.returncode != 0
    assert _keys(calls) == []
    # 2s per poll: first seen at 2s, stopped once it has stayed 10s.
    assert polls == 6
    assert "choice screen ORRERY does not recognise for 10s" in result.stderr
    assert "unrecognised choice screen; not answered by the launcher" in incidents
    assert "|   ❯ 1. Option A" in incidents


@pytest.mark.parametrize("ready_cue", ["\u276f \n", "? for shortcuts\n"])
def test_choice_screen_wins_over_ready_cues_left_on_screen(tmp_path, ready_cue):
    """A dialog with the empty input row or the shortcuts footer still visible
    is a choice screen: no task is pasted and nothing is confirmed."""
    result, calls, polls, incidents = _launch(tmp_path, [UNKNOWN_CHOICE + ready_cue])
    assert result.returncode != 0
    assert _keys(calls) == []
    assert "choice screen ORRERY does not recognise for 10s" in result.stderr


def test_failure_record_drops_interior_blank_lines(tmp_path):
    screen = "IMPORTANT HEADING\n" + "\n" * 45 + "last detail\n"
    result, calls, polls, incidents = _launch(tmp_path, [screen])
    assert result.returncode != 0
    assert "| IMPORTANT HEADING" in incidents
    assert "| last detail" in incidents
    assert "\n    | \n" not in incidents
    assert "IMPORTANT HEADING" in result.stderr


def test_timeout_records_the_screen_and_reports_progress(tmp_path):
    result, calls, polls, incidents = _launch(tmp_path, [LOADING])
    assert result.returncode != 0
    assert _keys(calls) == []
    assert polls == 30
    assert "Claude readiness timeout (60s)" in result.stderr
    for second in (10, 20, 30, 40, 50):
        assert f"Waiting for Claude ({second}s): starting; last line:   loading plugins" in result.stderr
    # The padded capture no longer hides the screen.
    assert "Starting Claude Code" in result.stderr
    assert "Claude readiness timeout (60s) (Probe-Curie)" in incidents
    assert "|   loading plugins" in incidents


def test_dead_session_records_its_last_screen(tmp_path):
    # Poll 1 sees the screen; from poll 2 the session is gone and every
    # capture fails, so the record must fall back to the last screen seen.
    result, calls, _polls, incidents = _launch(tmp_path, [LOADING], die_after=2)
    assert result.returncode != 0
    assert "died after" in result.stderr
    assert "Aborting: Claude terminated before readiness." in result.stderr
    assert "Claude terminated before readiness (Probe-Curie)" in incidents
    assert "|   loading plugins" in incidents


@pytest.mark.parametrize("screen, guidance", [
    (INCOMPLETE_CHROME_PROMPT, "answer it yourself (or choose with /chrome), then launch the child again."),
    (UNKNOWN_CHOICE, "answer it once in a normal 'claude' session, then launch the child again."),
    (LOADING, "refusing to inject the task into an unknown screen state."),
])
def test_guidance_survives_the_dashboard_tail(tmp_path, screen, guidance):
    """The dashboard shows the last 1000 characters of the launcher's output
    (dashboard/server.py); the long screen record must not push the reason
    and what to do out of it."""
    context = "".join(f"  startup context line {i:02d} with some width to it\n" for i in range(40))
    result, calls, polls, incidents = _launch(tmp_path, [context + screen])
    assert result.returncode != 0
    assert guidance in result.stderr[-1000:]


def test_ready_screen_is_still_ready(tmp_path):
    result, calls, polls, incidents = _launch(tmp_path, [LOADING, READY])
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "Probe-Curie"
    assert "not answered by the launcher" not in incidents


def test_choice_screen_that_resolves_itself_does_not_stop_the_launch(tmp_path):
    result, calls, _polls, _incidents = _launch(
        tmp_path, [UNKNOWN_CHOICE, UNKNOWN_CHOICE, LOADING, READY])
    assert result.returncode == 0, result.stderr
    # No key at all: the choice resolved itself, and the task is the launch
    # argument rather than a paste followed by Enter.
    assert _keys(calls) == []


@pytest.mark.parametrize("prefix", ["spawn_child/pre-reg", "spawn_child"])
def test_both_claude_launch_paths_use_the_shared_wait(prefix):
    text = SPAWN.read_text(encoding="utf-8")
    assert f'wait_for_claude_ready "$CHILD_NAME" "{prefix}"' in text
    # The copied per-path loops are gone.
    assert "while [[ $WAITED -lt 60 ]]" not in text
    assert "\n    WAIT_MAX=60" not in text


# As captured on macOS (Sonnet 5), 2026-10-01: a child started with its first
# prompt as the `claude [prompt]` argument shows that prompt at once after the
# cursor glyph and starts working. The echoed prompt row is not a choice; the
# launcher took it for one and stopped a child that was already working.
WORKING_ON_ARGV_PROMPT = """\
❯ Child agent startup. AGENT_NAME=Probe-Curie; parent=ParentAgent. Follow the
  child-agent startup procedure in CLAUDE.md and start the task immediately.
· Wandering… (11s · thinking with medium effort)
  tmux focus-events off · add 'set -g focus-events on' to ~/.tmux.conf and re…
────────────────────────────────────────────────────────────────────────────────
❯ 
────────────────────────────────────────────────────────────────────────────────
  work | Sonnet 5
  ⏵⏵ auto mode on (shift+tab to cycle) · ← for agents
"""


def test_the_echo_of_the_launch_prompt_is_not_a_choice_screen(tmp_path):
    result, calls, polls, incidents = _launch(tmp_path, [LOADING, WORKING_ON_ARGV_PROMPT])
    assert result.returncode == 0, result.stderr
    assert "unrecognised choice screen" not in incidents
    assert _keys(calls) == []
    assert polls <= 3


def test_a_real_choice_below_the_echoed_prompt_still_stops_the_launch(tmp_path):
    """Ignoring the echo must not hide a dialog shown after it."""
    screen = WORKING_ON_ARGV_PROMPT.split("────")[0] + UNKNOWN_CHOICE
    result, calls, _polls, incidents = _launch(tmp_path, [screen])
    assert result.returncode != 0
    assert "unrecognised choice screen" in incidents
    assert _keys(calls) == []


# From the incident log of a fresh Windows/WSL machine, 2.1.289 (2026-10-04):
# the child answered its launch prompt, then Claude offered the new renderer.
# WSL draws the reply row with "●"; macOS draws "⏺".
RENDERER_QUESTION = """\
────────────────────────────────────────────────────────────────────────────────
  Try the new fullscreen renderer?
  · Flicker-free output — fixes the flashing you see during long responses
  · Mouse support — click to move your cursor or expand results
  · Selected text auto-copies to your clipboard
  ❯ 1. Yes, try it
    2. Not now
  Enter to confirm · Esc to cancel
"""
ANSWERED_ARGV_PROMPT = """\
❯ Child agent startup. AGENT_NAME=Probe-Curie; parent=ParentAgent. Follow the
  child-agent startup procedure in CLAUDE.md and start the task immediately.
● Hello from Probe-Curie. Starting on the task now.
✻ Cogitated for 2s · done 9:21 AM
"""


@pytest.mark.parametrize("glyph", ["●", "⏺"])
@pytest.mark.parametrize("notice", [RENDERER_QUESTION, CHROME_NOTICE], ids=["renderer", "chrome"])
def test_a_question_after_the_child_answered_its_prompt_does_not_remove_it(tmp_path, glyph, notice):
    answered = ANSWERED_ARGV_PROMPT.replace("● ", glyph + " ")
    result, calls, polls, incidents = _launch(tmp_path, [answered + notice])
    assert result.returncode == 0, result.stderr
    assert _keys(calls) == []
    assert calls.alive
    assert "unrecognised choice screen" not in incidents
    assert "has answered its first prompt and is now showing a question for you" in result.stderr


def test_an_unknown_choice_after_the_answer_is_also_left_to_the_user(tmp_path):
    result, calls, polls, incidents = _launch(tmp_path, [ANSWERED_ARGV_PROMPT + UNKNOWN_CHOICE])
    assert result.returncode == 0, result.stderr
    assert _keys(calls) == []
    assert "unrecognised choice screen" not in incidents


def test_the_renderer_question_before_any_answer_stops_with_a_reason(tmp_path):
    result, calls, polls, incidents = _launch(tmp_path, [RENDERER_QUESTION])
    assert result.returncode != 0
    assert _keys(calls) == []
    assert polls == 1
    assert "one-time question (Try the new fullscreen renderer?); not answered by the launcher (Probe-Curie)" in incidents
    assert ("[spawn_child] reason: Claude Code is asking a one-time question (Try the new "
            "fullscreen renderer?). Run 'claude' once in a terminal and answer it, then "
            "launch the child again.") in result.stderr


def test_an_echo_without_a_reply_does_not_count_as_answered(tmp_path):
    """The echo alone is not an answer: a choice below it still stops (see
    test_a_real_choice_below_the_echoed_prompt_still_stops_the_launch)."""
    echo_only = ANSWERED_ARGV_PROMPT.replace("● Hello from Probe-Curie. Starting on the task now.\n", "")
    result, calls, _polls, incidents = _launch(tmp_path, [echo_only + UNKNOWN_CHOICE])
    assert result.returncode != 0
    assert "unrecognised choice screen" in incidents


@pytest.mark.parametrize("glyph", ["●", "⏺"])
def test_a_bullet_inside_the_echoed_prompt_is_not_an_answer(tmp_path, glyph):
    """Review of #194: the prompt's own text can hold a bullet; its echo rows
    are indented, Claude's reply rows are not."""
    echoed = ANSWERED_ARGV_PROMPT.replace(
        "● Hello from Probe-Curie. Starting on the task now.\n",
        f"  {glyph} This is an echoed instruction, not an answer.\n")
    result, calls, polls, incidents = _launch(tmp_path, [echoed + RENDERER_QUESTION])
    assert result.returncode != 0
    assert _keys(calls) == []
    assert "has answered its first prompt" not in result.stderr
    assert "one-time question (Try the new fullscreen renderer?); not answered by the launcher" in incidents
