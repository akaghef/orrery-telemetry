# Herdr terminal runtime and target verification

[日本語](runtime-herdr.md) · [Developer docs](README.en.md)

Herdr owns the terminals and their processes. Orrery Telemetry owns ORRERY Mail registration, reservations, notifications, and conversation bindings. Opening, writing to, or closing a terminal verifies its current association with the ORRERY Mail identity. The display label in Herdr does not establish that association.

## Install

Build the pinned Herdr source with [`scripts/build-herdr.sh`](../scripts/build-herdr.sh) on macOS or inside the target WSL distribution. Set `AGENTSTACK_HERDR_BIN` to the resulting absolute executable path. The installer checks the socket API schema and the direct attach entry point, then records that path for its services. The terminal API must expose editor and attachment verification.

From the Telemetry checkout, use Rust/Cargo 1.96.1, Git, Python 3.11+, and [Zig 0.16.0](https://ziglang.org/download/#release-0.16.0). Set `ZIG` to the Zig executable if it is outside `PATH`. The build command requires a destination that does not exist.

```sh
herdr_bin="$HOME/.local/bin/orrery-herdr"
./scripts/build-herdr.sh "$herdr_bin"
AGENTSTACK_HERDR_BIN="$herdr_bin" ./scripts/install.sh --project-key /absolute/project/path --dry-run
```

The ordinary ORRERY socket is `herdr/herdr.sock` inside `AGENTSTACK_RUNTIME_DIR`. An explicit `AGENTSTACK_HERDR_SOCKET` should be a short absolute path reserved for this ORRERY environment. The parent directory must be private to its owner, and the socket and its server generation must be verifiable. `agentstack-doctor` reports an invalid endpoint, including an overlong path. Orrery Telemetry starts the server when it needs its terminal runtime.

The protected global runtime derives its own endpoint from the canonical AgentStack home and Mail instance. The protected fresh runtime uses its dedicated endpoint. The ordinary `AGENTSTACK_HERDR_SOCKET` setting applies only to legacy runtime launches.

## Cutover

Existing terminal sessions stay on their original terminal server. Finish or save their work, review `install.sh --dry-run`, then resume using the normal launcher after installing. ORRERY Mail keeps its existing state location and the providers keep their conversation history. If the installer reports a standalone watcher, stop that watcher before retrying.

`uninstall.sh --purge-data` requires the recorded Herdr endpoints to be stopped. After finishing terminal work, run `agentstack-herdr stop-server` for the ordinary server started by this installation. Stop a separately managed fresh server through its service manager.

`agentstack-doctor` reports executable and API compatibility and the current connection status. The managed server may be absent before the first launch.

## Workspace separation

The ordinary ORRERY launcher creates a dedicated workspace for each child, separate from human input. Notifications and tasks for that child use a single Herdr `agent.prompt` call. No draft inspection or separate Enter operation is needed. Automatic input stops if the terminal moves to another workspace. Herdr accepting input and the AI agent receiving or processing Mail are separate events.
