# Polytoken Discord

A Discord interface for native Polytoken sessions on a Linux host. Version
**0.2.0** discovers project folders inside your configured code roots. Run
`/pin`, choose a folder, and the bridge creates or reopens its dedicated private
Discord channel. Threads can hold separate conversations in the same project.
The bridge talks to Polytoken's authenticated daemon API, and you can attach
Polytoken's own TUI to that same session over SSH.

The bridge polls session snapshots about every two seconds and delivers
committed assistant text blocks from public history. Output appears when
Polytoken commits a block; it is not a token-by-token display. Pending questions
and permissions appear as durable Discord controls.

The runtime target is the **Polytoken 0.10 contract series** (pinned at
**0.10.3**) with **Python 3.12** for the locked deployment. The package accepts
Python 3.12 or newer, but a newer Python version needs a regenerated and tested
dependency lock. Patch releases inside a supported series are accepted
automatically; a new minor series must pass `scripts/check-contracts.sh` before
it is supported. Linux ARM64 binaries are available for the Raspberry Pi.

## Setup

Follow [the Pi setup guide](docs/pi-setup.md) from Raspberry Pi OS Lite, OpenSSH,
and Tailscale through the dedicated `polybot` account, provider configuration,
Discord application, virtual environment, and systemd user service. Skip its
initial OS section if the Pi already has working 64-bit Raspberry Pi OS and
remote access.

### macOS (fork addition)

This fork adds a launchd path for running the bridge on a Mac:

```bash
scripts/install-macos-service.sh           # install; prints the load command
scripts/install-macos-service.sh --start   # install and load
scripts/install-macos-service.sh --unload  # defeat KeepAlive for maintenance
```

It expects the bridge virtual environment at
`~/.local/share/polytoken-discord/venv`, configuration at
`~/.config/polytoken-discord/config.toml`, and variables (including the
Discord token) in `~/.config/polytoken-discord/environment`. The generated
agent is `~/Library/LaunchAgents/local.polytoken-discord.plist` with logs at
`~/Library/Logs/polytoken-discord.log`. The installer never loads the agent
on its own.

The bridge configuration is [config.example.toml](config.example.toml). It names
the allowed guild and operators, the Polytoken executable and version, the
session limit, and the roots containing your project folders. Explicit project
aliases remain optional. Configure provider credentials and the available
models/facets in Polytoken; `/model` and `/facet` select them for a conversation.
The Discord token is supplied through the environment variable named by
`discord.token_env`.

The service installation uses these paths:

| Item | Path |
| --- | --- |
| Bridge executable | `~/.local/share/polytoken-discord/venv/bin/polytoken-discord` |
| Bridge configuration | `~/.config/polytoken-discord/config.toml` |
| Service environment | `~/.config/polytoken-discord/environment` |
| Conversation bindings and recovery state | `~/.local/state/polytoken-discord/state.db` |
| User service | `~/.config/systemd/user/polytoken-discord.service` |

After configuring the account, run the checks and foreground server with the
same environment the service will use:

```bash
set -a
. "$HOME/.config/polytoken-discord/environment"
set +a

"$HOME/.local/share/polytoken-discord/venv/bin/polytoken-discord" \
  --config "$HOME/.config/polytoken-discord/config.toml" doctor

"$HOME/.local/share/polytoken-discord/venv/bin/polytoken-discord" \
  --config "$HOME/.config/polytoken-discord/config.toml" serve
```

## Discord workflow

Only configured owner IDs in the configured guild can operate the bridge.
The usual flow is `/pin` with no arguments, followed by selecting a folder from
the refreshed, paged picker. A new channel grants visibility to the bot and
configured owners and denies `@everyone`. Selecting that project again reuses
its remembered channel. `/unpin` retains the channel and conversation; selecting
it again restores routing.

`/bind` is the explicit alternative for an existing channel or thread. It
preserves that channel's permissions, so check its audience before routing
project work there. The 0.1.0 bind-current behavior of `/pin` moved to `/bind`.

| Command | Purpose |
| --- | --- |
| `/projects` | Refresh discovered folders and list their channel bindings and any scan warnings. |
| `/pin` | Open a refreshed, paged folder picker; create or reuse the selected project's dedicated private channel. Optional project/category parameters provide a direct selection. |
| `/project create name:<name> project:<project>` | Create an additional private project channel with an explicit custom name; an optional `category` selects its category. |
| `/bind project:<project>` | Bind the current channel or thread to an available project. Changing its project requires the current session to be idle and its local TUI detached. |
| `/unpin` | Disable new message routing while retaining the channel and session; ongoing work and correlated answers continue. |
| `/new` | Prepare a fresh conversation after the current session is idle and its local TUI is detached. Queued work, unresolved submissions, pending questions, and background jobs must be resolved first. |
| `/thread title:<title>` | Create a separate conversation thread for the same project. |
| `/ask prompt:<text>` | Send a prompt explicitly; ordinary messages in a bound conversation also work. |
| `/status` | Inspect the current conversation and session identity. |
| `/model` | Show a paged picker of concrete native models and the current resolved selection. Optional `name` and `effort` switch the same session directly. |
| `/facet` | Show a paged native facet picker. An optional `name` selects a facet in the same session. |
| `/selection-recover` | Explicitly retain the observed native model/facet after an uncertain selection change. |
| `/queue` | List queued or unresolved Discord message IDs and their states. |
| `/cancel` | Cancel the current turn while keeping the conversation. |
| `/stop` | Stop an idle daemon while retaining history. Detach its local TUI first. Use `/cancel` for an active turn; resolve its queue, questions, and background jobs before stopping. |
| `/resume` | Reconnect to or resume the recorded session. |
| `/answer question:<id> response:<text>` | Answer a pending permission request or question using its displayed ID. |
| `/recover message_id:<id> action:<choice>` | Acknowledge an inspected outcome without resubmitting, or explicitly retry a failed or uncertain prompt. |

### Project discovery

The example configuration scans `~/projects` every 30 seconds. Immediate child
directories are projects, including empty folders; Git metadata is not
required. Add or clone another project there and it becomes available on the
next scan, or use the picker's Refresh control or `/projects` immediately.

Discovery belongs to the bridge. It scans only named roots you configured,
with a maximum depth of three, and skips hidden directories, build/vendor
dependencies, and all directory symlinks. The default limits are 200 projects
and 5,000 inspected directory entries. An unavailable root or scan limit is
reported as a partial result. The chosen path is validated again before channel
creation and before a native session is started or resumed. Stable path IDs
survive list reordering; no arbitrary filesystem path can be supplied through
Discord. Optional `[projects.NAME]` entries explicitly allow additional paths.
Changes to the configured roots require a service restart; adding or removing
folders inside an existing root is picked up by the regular refresh.

### Session lifecycle and choices

The first prompt launches a session on demand. Each conversation has its own
Polytoken session ID. `runtime.max_sessions` limits concurrent daemon
connections, not the number of saved conversations. Use `/stop` on an idle
session to free a slot, then `/resume` when you need it again. When the cap is
reached, new work waits; the bridge does not evict a session that may have a
local TUI attached.

Model and facet changes use the daemon's catalog and mutate the existing native
session. Pickers show the current model, reasoning effort, and facet, and are
bound to the conversation that opened them. Changes wait for a state in which
the daemon permits switching. An uncertain change holds subsequent prompts
until the intended selection is observed or you inspect it and use
`/selection-recover`; the bridge does not blindly repeat the mutation.

Native logical model-group selectors such as `@mg:research` are currently
unsupported by the bridge. Polytoken's public snapshots expose the resolved
concrete model without an authoritative current logical group, so the bridge
cannot confirm a group selection safely. It does not reconstruct that state
from internal history. See [the verified model-group boundary](docs/model-group-limitation.md).

Before `/stop`, `/new`, or rebinding a channel to another project, the bridge
checks both its durable queue and a fresh native snapshot. Background jobs
also prevent retirement after a turn has ended. Its stop request uses the
daemon's atomic `only_if_unattached` check, so a local TUI must detach first.

Ordinary Discord messages can include incoming file attachments. The bridge
saves them privately on the host and passes their local paths to Polytoken;
the default total attachment limit is 20 MiB per message. Outgoing delivery
currently contains committed assistant text. Generated artifacts are not
automatically uploaded to Discord; retrieve them from the project over SSH or
SCP.

### Questions and approvals

Questions and approvals belong to a specific session and pending request.
The recognized kinds are permission, confirmation, clarification, capability,
plan handoff, goal proposal, and structured `ask_user_question`. Goal approval
uses its own **Accept goal / Reject goal** controls and native response.
Permission, confirmation, and capability questions use approval controls;
plans expose their implementation choices and full review text. **Answer…**,
`/answer`, and direct replies handle text, structured selections, plan refusal
with feedback, and explicit permission persistence. **Cancel request** targets
the question, while `/cancel` targets the active turn.

Controls are registered again after a bridge restart, and the runtime is
checked before an answer is submitted.
Correlated answers remain available after `/unpin` while new prompt routing is
disabled.

Version 0.2.0 fixes two reproduced goal-approval failures in the initial
implementation: a request present only in `/state` was never discovered, and
the parser misread the generic `interrogative` wrapper. Discovery now reconciles
native state and sync previews; parsing uses `interrogative_type` and preserves
the goal/plan review details. See the [interaction coverage report](docs/interaction-coverage.md)
for the complete schema inventory and the eight workflows exercised with the
real pinned daemon. Unknown kinds remain visible with native-TUI instructions.

If a request's outcome is uncertain after a disconnect, later messages wait.
Use `/queue` to obtain its message ID, inspect `/status` and the local session,
then use `/recover`. **Acknowledge without resubmitting** records your decision
to move on; it does not cancel running work. **Explicitly retry the prompt**
queues another attempt and can repeat external effects if the original attempt
actually ran. A lost HTTP response does not establish that the daemon rejected
the command. An already acknowledged runtime submission cannot be retried with
the retry action. Retrying a failed or uncertain submission archives the prior
attempt and assigns a new operation ID, so the new execution remains distinct
from transport recovery of the original request.

## Use the same session locally

Log in as the runtime account, obtain the session ID from `/status`, then run:

```bash
polytoken attach SESSION_ID
```

Use `/detach` or Ctrl+D to leave the TUI while the daemon keeps working.
Confirming Polytoken's quit dialog stops that daemon. To resume a stopped
session from the terminal, use `polytoken continue SESSION_ID`.

[Herdr](https://github.com/herdrdev/herdr) is an optional terminal workspace.
Run the same `polytoken attach SESSION_ID` command in a Herdr pane. Polytoken
supplies native pane-status reporting, and Herdr 0.9.2 or later can restore its
session command. The Discord bridge operates independently of Herdr.

## Service operations

```bash
systemctl --user status polytoken-discord.service
journalctl --user -u polytoken-discord.service -f
systemctl --user restart polytoken-discord.service
systemctl --user stop polytoken-discord.service
```

The supplied unit uses `KillMode=control-group`. Stopping or restarting the
service also terminates the child Polytoken processes it launched. Durable
conversation IDs support reconciliation and resumption; a process restart
does not preserve in-flight execution. Graceful shutdown also requests a stop
for connected sessions the bridge adopted, including ones resumed from a local
terminal.

See [architecture and recovery](docs/architecture.md) for the boundaries between
Discord, the bridge, and Polytoken, and [updates and backups](docs/pi-setup.md#updates-and-backups)
for the deployment procedure.

## Validation status

Automated validation includes bridge tests, filesystem discovery and channel
workflow checks, and native Polytoken 0.10.3 interaction/lifecycle exercises
using a local model stub. The
Python 3.12 runtime lock also resolves hash-checked ARM64 wheels. Real Discord
sends, your provider login, ARM64 execution, and a full Pi reboot remain live
deployment checks; those have not been established by the local test results.

Provider/browser authentication, MCP OAuth, plugin onboarding, and every goal
management or native TUI command are outside the implemented Discord workflow.
Capability questions that the daemon emits are supported at the schema layer;
that does not establish a complete plugin installation flow. The coverage
report distinguishes schema fixtures, native executions, and remaining live
checks.

For a development installation with Python 3.12 or newer:

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -e '.[dev]'
.venv/bin/python -m pytest
```

Exported contracts are bundled under `contracts/0.10.3` (with the historical
`0.9.11` set retained); `scripts/check-contracts.sh <binary>` re-validates a
candidate binary against them before any series bump.
Discord output uses an outbox with retries. A lost send acknowledgement can
produce a duplicate Discord message; the bridge does not claim exactly-once
delivery across Discord and the local database.

## Credits

This bridge's design is inspired by [claude-discord-bridge](https://github.com/claude-discord-bridge/claude-discord-bridge) and its predecessor [cc-discord](https://github.com/haileyok/cc-discord) by Hailey Elizabeth (both MIT-licensed). The implementation here is original: it talks to Polytoken's authenticated daemon API directly rather than driving terminal sessions, and shares no source code with those projects.

## Upstream references

- [Polytoken installation and version pinning](https://docs.polytoken.dev/installation/)
- [Polytoken daemon authentication](https://docs.polytoken.dev/reference/daemon-auth/)
- [Polytoken CLI reference](https://docs.polytoken.dev/reference/cli/)
- [Polytoken client protocol](https://docs.polytoken.dev/reference/client-protocol/)
- [Polytoken sessions and TUI attachment](https://docs.polytoken.dev/using-polytoken/sessions/)
- [Polytoken's Herdr integration](https://docs.polytoken.dev/using-polytoken/tui-orchestrators/)

The upstream documentation tracks current releases. The installed pinned
binary's exported schemas determine the API used by this bridge.
