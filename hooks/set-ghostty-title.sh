#!/bin/bash
# Maintain the managed name for this terminal's established ORRERY identity.
set -e
name="${1:-${AGENT_NAME:-}}"
[[ -n "$name" ]] || exit 0
lib="$(cd "$(dirname "${BASH_SOURCE[0]}")/../bin/lib" && pwd)"
. "$lib/agentstack-launch.sh"

if [[ -n "${HERDR_PANE_ID:-}" ]]; then
    if [[ "${2:-}" == --registered ]]; then
        ags_herdr_bindings bind-hook "$name"
    else
        [[ "$(ags_current_agent_name)" == "$name" ]] || exit 0
    fi
fi

runtime="${AGENTSTACK_RUNTIME_DIR:-${AGENTSTACK_HOME:-$HOME/.agentstack}/runtime}"
managed="${AGENTSTACK_MANAGED_AGENTS_FILE:-$runtime/managed_agents.txt}"
if ! grep -qxF "$name" "$managed" 2>/dev/null; then
    mkdir -p "$(dirname "$managed")"
    printf '%s\n' "$name" >> "$managed"
fi
