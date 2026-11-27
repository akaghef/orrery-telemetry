#!/usr/bin/env bash
# Shared helpers for the agent-start / agent-start-codex launchers.
# SOURCE this file ( . agentstack-launch.sh ); it is not meant to be executed.
#
# Provides:
#   ags_load_env            source the installer-written env.sh (AGENTSTACK_*)
#   ags_die MSG             print error (prefixed with $AGS_PROG) and exit 1
#   ags_herdr_start        launch a verified process in the ORRERY Herdr server
#   ags_abspath DIR         print the absolute path of DIR
#   ags_choose_dir [DIR]    resolve the working dir (arg / fzf picker / cwd)
#
# Env it honours:
#   AGENTSTACK_HOME       install dir (default ~/.agentstack); env.sh lives here
#   AGENTSTACK_BASE_DIR   root the fzf picker browses (default $HOME)

AGS_PROG="${AGS_PROG:-agentstack}"

ags_die() { printf '%s: %s\n' "$AGS_PROG" "$*" >&2; exit 1; }

# Pull in installer-written AGENTSTACK_* values without letting them replace a
# setting chosen for this command: an explicit value wins over env.sh, which
# wins over the defaults below (issue #33). The order lives in
# hooks/project-context.sh so the installer and the launchers share it.
if [ -n "${BASH_SOURCE:-}" ]; then
  _ags_launch_source="${BASH_SOURCE[0]}"
else
  _ags_launch_source="$0"
fi
AGS_LIB_DIR="$(cd "$(dirname "$_ags_launch_source")" && pwd)"
unset _ags_launch_source
ags_load_env() {
  local envf="${AGENTSTACK_HOME:-$HOME/.agentstack}/env.sh"
  local ctx="$AGS_LIB_DIR/../../hooks/project-context.sh"
  [[ -f "$ctx" ]] || ctx="${AGENTSTACK_HOME:-$HOME/.agentstack}/hooks/project-context.sh"
  [[ -f "$ctx" ]] || ags_die "missing hooks/project-context.sh next to $AGS_LIB_DIR; re-run install.sh"
  # shellcheck source=../../hooks/project-context.sh
  . "$ctx"
  AGS_PROJECT_CONTEXT_HELPER="$ctx"
  agentstack_load_top_level_env "$envf" "$@"
}

# WSL: reserve this launch with the dashboard's anchor (dashboard/wsl_anchor.py)
# and wait until WSL is held for it, so closing the window that started it does
# not stop the agent. The reservation is made under the same lock as the
# anchor's decisions and expires by itself after a few minutes; by then the
# running agent is what holds. When the hold cannot be established the reason
# is printed and the launch goes on: the window keeps WSL up meanwhile.
# No-op outside WSL or when the anchor is off.
AGS_WSL_PROC_VERSION="${AGS_WSL_PROC_VERSION:-/proc/version}"
ags_wsl_reserve_launch() {
  [[ -r "$AGS_WSL_PROC_VERSION" ]] && grep -qi microsoft "$AGS_WSL_PROC_VERSION" 2>/dev/null || return 0
  [[ "${AGENTSTACK_WSL_ANCHOR:-1}" != "0" ]] || return 0
  local home="${AGENTSTACK_HOME:-$HOME/.agentstack}"
  local state="${AGENTSTACK_RUNTIME_DIR:-$home/runtime}/wsl-anchor"
  local helper="${AGENTSTACK_WSL_ANCHOR_HELPER:-$home/dashboard/wsl_anchor.py}"
  local python="${AGENTSTACK_PYTHON:-python3}"
  if [[ ! -f "$helper" ]]; then
    printf '%s: WSL hold: %s is missing; keep this window open while the agent works\n' "$AGS_PROG" "$helper" >&2
    return 0
  fi
  "$python" "$helper" reserve "$state" "$1-$$" --wait "${AGS_WSL_RESERVE_WAIT:-40}" || \
    printf '%s: continuing without a WSL hold\n' "$AGS_PROG" >&2
  return 0
}

ags_abspath() { (cd "$1" 2>/dev/null && pwd) || return 1; }

# fzf one-level directory navigator rooted at $AGENTSTACK_BASE_DIR.
#   Right: descend   Left: parent (stops at base)   Enter: select   Esc: cancel
ags_pick_dir() {
  local base current pick key sel children parent
  base="${AGENTSTACK_BASE_DIR:-$HOME}"
  base="$(ags_abspath "$base")" || ags_die "AGENTSTACK_BASE_DIR is not a directory: ${AGENTSTACK_BASE_DIR:-$HOME}"
  current="$base"
  while true; do
    pick="$(find "$current" -maxdepth 1 -type d -not -name '.*' | sort \
      | fzf --height 50% --reverse \
            --prompt="${current/#$HOME/\~}/ > " \
            --header="<-:parent  ->:enter  Enter:select  Esc:cancel" \
            --expect="right,left" --no-multi)" || true
    key="$(printf '%s\n' "$pick" | sed -n '1p')"
    sel="$(printf '%s\n' "$pick" | sed -n '2p')"
    [[ -z "$key" && -z "$sel" ]] && return 1   # Esc / empty -> cancel
    case "$key" in
      right)
        if [[ -n "$sel" && -d "$sel" ]]; then
          children="$(find "$sel" -maxdepth 1 -type d -not -name '.*' -not -path "$sel" 2>/dev/null | head -1)"
          [[ -n "$children" ]] && current="$sel"
        fi ;;
      left)
        parent="$(dirname "$current")"
        [[ "$current" != "$base" ]] && current="$parent" ;;
      *)
        [[ -n "$sel" ]] && { printf '%s\n' "$sel"; return 0; } ;;
    esac
  done
}

# Resolve the working directory: explicit arg > fzf picker > current dir.
# Prints the chosen absolute path on stdout. Returns nonzero only on cancel.
ags_choose_dir() {
  if [[ $# -gt 0 && -n "$1" ]]; then
    [[ -d "$1" ]] || ags_die "directory not found: $1"
    ags_abspath "$1"; return 0
  fi
  if command -v fzf >/dev/null 2>&1; then
    ags_pick_dir; return $?
  fi
  printf '%s\n' "$PWD"
  echo "$AGS_PROG: fzf not installed; using current directory ($PWD)" >&2
  echo "          pass a path ($AGS_PROG DIR) or install fzf to browse a vault" >&2
  return 0
}

# Keep launch-root resolution shared with child and resume boundaries.
ags_prepare_top_level_context() {
  if ! command -v agentstack_apply_workspace_context >/dev/null 2>&1; then
    # shellcheck source=../../hooks/project-context.sh
    . "${AGS_PROJECT_CONTEXT_HELPER:-$AGS_LIB_DIR/../../hooks/project-context.sh}" || return 1
  fi
  agentstack_apply_workspace_context "$1" "${2:-}"
}

# Run commands through the native Herdr endpoint. The underlying transport
# owns socket selection and exact terminal admission.
ags_herdr() {
  "${AGENTSTACK_PYTHON:-python3}" "$AGS_LIB_DIR/../agentstack-herdr" "$@"
}

ags_herdr_bindings() {
  "${AGENTSTACK_PYTHON:-python3}" "$AGS_LIB_DIR/herdr_agent_bindings.py" "$@"
}

ags_herdr_start() {
  local name="$1" cwd="$2"
  shift 2
  local variable target
  local home="${AGENTSTACK_HOME:-$HOME/.agentstack}"
  local environment=("AGENTSTACK_HOME=$home"
    "AGENTSTACK_RUNTIME_DIR=${AGENTSTACK_RUNTIME_DIR:-$home/runtime}"
    "AGENTSTACK_HERDR_SOCKET=${AGENTSTACK_HERDR_SOCKET:-}"
    AGENTSTACK_HERDR_RETAIN_TERMINAL=1)
  # A resident server may have a different launch environment. Pass this
  # invocation's explicit scope and runtime settings as per-pane overrides.
  # Provider credentials and owner tokens stay out of Herdr request arguments.
  for variable in PATH AGENTSTACK_PYTHON AGENTSTACK_HOOKS_DIR \
    AGENTSTACK_PROJECT_KEY PROJECT_KEY AGENTSTACK_PROJECT_REPOSITORY AGENTSTACK_PROJECT_WORK_DIR \
    AGENTSTACK_PROJECT_WORKTREE_ROOT AGENTSTACK_PROTECTED_ROOTS AGENTSTACK_EXTRA_PROTECTED_ROOTS \
    AGENTSTACK_PROTECTION_CONTEXT AGENTSTACK_RUNTIME_MODE AGENTSTACK_GLOBAL_SERVER_CONFIG \
    AGENTSTACK_CLIENT_CONFIG AGENTSTACK_MCP_URL AGENTSTACK_MAIL_ENV AGENTSTACK_MAIL_HTTP_BEARER_MODE \
    AGENTSTACK_MANAGED_AGENTS_FILE AGENTSTACK_CLAUDE_BIN AGENTSTACK_CLAUDE_MODEL \
    AGENTSTACK_CODEX_BIN AGENTSTACK_CODEX_MODEL AGENTSTACK_CODEX_SANDBOX AGENTSTACK_CODEX_APPROVAL \
    AGENTSTACK_GEMINI_BIN AGENTSTACK_GEMINI_MODEL AGENTSTACK_GEMINI_EFFORT AGENTSTACK_VAULT; do
    environment+=("$variable=${!variable:-}")
  done
  for variable in AGENT_NAME PARENT_AGENT CHILD_REGISTRATION_TOKEN AGENTSTACK_RESERVED_IDENTITY \
    AGENTSTACK_PROJECT_CONTEXT AGENTSTACK_LOOKUP_PROJECT_KEY AGENTSTACK_CODEX_LAUNCH_BINDING \
    AGENTSTACK_CODEX_LAUNCH_ID AGENTSTACK_CODEX_LAUNCH_KIND GIT_DIR GIT_WORK_TREE GIT_COMMON_DIR; do
    environment+=("$variable=")
  done
  ags_herdr ensure >/dev/null || return $?
  # Preserve the interactive terminal when the provider exits. The binding
  # pins the child runner, so the resulting shell cannot receive its Mail.
  target="$(printf '%s\0' "${environment[@]}" | ags_launch_environment |
    ags_herdr launch --name "$name" --cwd "$cwd" --env-stdin -- \
      /bin/bash -c '"$@"; exec "${SHELL:-/bin/sh}" -l' _ "$@")" || return
  # GUI callers and non-interactive invocations get a detached terminal.
  [[ -t 0 && -t 1 ]] || return 0
  ags_pinned_terminal attach "$target"
}

# Resolve proof immediately before native terminal operations. The CLI pins
# the same terminal, pane process and server epoch again before acting.
ags_bound_terminal() {
  local operation="$1" name="$2" binding
  shift 2
  if [[ "$operation" == read ]]; then
    ags_herdr_bindings read "$name" "$@"
    return $?
  fi
  binding="$(ags_herdr_bindings resolve "$name")" || return $?
  ags_pinned_terminal "$operation" "$binding" "$@"
}

ags_pinned_terminal() {
  local operation="$1" target="$2"
  shift 2
  local argv=()
  local value
  while IFS= read -r value; do
    argv+=("$value")
  done < <(printf '%s' "$target" | "${AGENTSTACK_PYTHON:-python3}" -c '
import json, sys
row = json.load(sys.stdin)
target = row.get("target", row)
print(target["terminal_id"])
for flag, key in (("--expected-pid", "pid"), ("--expected-start", "process_start"),
                  ("--server-pid", "server_pid"), ("--server-start", "server_start"),
                  ("--socket-identity", "socket_identity"), ("--pane-hint", "pane_id")):
    value = target[key]
    print(flag)
    print(":".join(map(str, value)) if isinstance(value, list) else value)
')
  [[ "${#argv[@]}" -eq 13 ]] || return 2
  ags_herdr "$operation" "${argv[@]}" "$@"
}

ags_current_agent_name() {
  [[ -n "${HERDR_PANE_ID:-}" ]] || return 1
  ags_herdr_bindings current-name
}

ags_child_terminal_exists() {
  local state
  state="$(ags_herdr_bindings status "$1")" || return 2
  case "$state" in
    live) return 0 ;;
    replaced|absent) return 1 ;;
    *) return 2 ;;
  esac
}

# Serialize scoped launch settings through stdin, including values containing
# shell metacharacters. The native server supplies its normal default socket.
ags_launch_environment() {
  "${AGENTSTACK_PYTHON:-python3}" -c '
import sys, json
assignments = sys.stdin.buffer.read().rstrip(b"\x00").decode().split("\x00")
environment = dict(row.split("=", 1) for row in assignments)
if not environment["AGENTSTACK_HERDR_SOCKET"]:
    del environment["AGENTSTACK_HERDR_SOCKET"]
json.dump(environment, sys.stdout)
'
}

# Run the installed provider command in a real Herdr PTY and publish its
# owner before the inner provider shell starts. Keep environment values out
# of the Herdr CLI's process arguments.
ags_child_terminal_launch() {
  local name="$1" cwd="$2"
  shift 2
  local assignments=() command
  while [[ "$#" -gt 1 ]]; do
    if [[ "$1" != --env ]]; then
      printf '%s\n' "Invalid environment option for the Herdr child terminal." >&2
      return 2
    fi
    assignments+=("$2")
    shift 2
  done
  [[ "$#" -eq 1 ]] || return 2
  command="$1"
  local run='
. "$1"
export AGENT_NAME="$2"
ags_herdr_bindings bind-current --owner-pid "$$" "$AGENT_NAME" || exit 1
exec /bin/bash -c "$3"
'
  local target terminal
  ags_herdr ensure >/dev/null || return $?
  target="$(
    printf '%s\0' "AGENTSTACK_RUNTIME_DIR=${AGENTSTACK_RUNTIME_DIR:-${RUNTIME_DIR:-${AGENTSTACK_HOME:-$HOME/.agentstack}/runtime}}" \
      "AGENTSTACK_HERDR_SOCKET=${AGENTSTACK_HERDR_SOCKET:-}" \
      "AGENTSTACK_PYTHON=${AGENTSTACK_PYTHON:-python3}" "PATH=$PATH" \
      AGENT_NAME= PARENT_AGENT= CHILD_REGISTRATION_TOKEN= AGENTSTACK_RESERVED_IDENTITY= \
      GIT_DIR= GIT_WORK_TREE= GIT_COMMON_DIR= ${assignments[@]+"${assignments[@]}"} |
      ags_launch_environment | ags_herdr launch --name "$name" --cwd "$cwd" --env-stdin -- /bin/bash -c "$run" _ \
         "$AGS_LIB_DIR/agentstack-launch.sh" "$name" "$command"
  )" || return $?
  terminal="$(printf '%s' "$target" | "${AGENTSTACK_PYTHON:-python3}" -c 'import json,sys; print(json.load(sys.stdin)["terminal_id"])')" || return 2
  # A positive launch ACK alone does not establish which name the child owns.
  # Its in-pane binding is the launch acknowledgment consumed by callers.
  ags_herdr_bindings wait-for-launch "$name" "$terminal"
}
