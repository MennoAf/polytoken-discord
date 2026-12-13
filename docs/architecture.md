# Architecture and recovery

## Ownership boundaries

Discord supplies the interface. The bridge authenticates operators, maps
channels and threads to configured projects, retains conversation bindings,
discovers folders inside configured code roots, and translates messages into
daemon requests. Polytoken owns model access,
tool execution, permissions, conversation history, and the agent's runtime.

```mermaid
flowchart TD
    D["Discord channel or thread"] --> B["Bridge service"]
    B --> S["Binding and recovery database"]
    B --> P["Authenticated Polytoken daemon"]
    T["Local Polytoken TUI"] --> P
    P --> W["Project files and tools"]
```

The integration uses native daemon requests, snapshots, and public history.
Terminal text, key sequences, pane titles, and multiplexer state are outside the
bridge's control protocol. Herdr can host the local TUI without becoming a
bridge dependency.

## Snapshot and output loop

An active session worker polls its daemon snapshot about every two seconds.
Public history is refreshed when its checkpoint changes and periodically to
detect revisions that retain the same item count. The renderer selects
committed assistant text blocks and queues bounded Discord messages with
durable identities. It does not consume SSE deltas for output or render each
generated token.

The adapter reconciles authenticated `/state` with `/sync` for current turn,
selection, and pending-interrogative state. In native 0.9.11, sync can omit a
pending goal request or retain stale model/facet selection information. The
adapter therefore reads state even when sync lists no questions, merges
pending identities, retains richer public previews, and drops withdrawn IDs.

A question's durable local identity connects its Discord message, buttons,
text-entry dialog, and explicit `/answer` command to the upstream request.
Persistent views are registered on bridge startup. Before sending an answer,
the engine refreshes the session and checks that the same question is pending.
History-refresh errors do not suppress available pending questions.

Native generic requests carry `type=interrogative` plus `interrogative_type`;
`ask_user_question` is a separate event. The formatter and Discord controls use
the same normalized discriminator. Supported response kinds are constrained by
the pinned contract and any advertised native response vocabulary. See
[interaction coverage](interaction-coverage.md) for the initial 0.1.0 failures,
the seven request types, nine response variants, and evidence for each path.

Incoming Discord attachments are saved under the bridge state directory with
private file permissions and sanitized names, then referenced by local path in
the prompt. The default aggregate limit is 20 MiB per incoming message. The
output path currently delivers committed assistant text, without automatic
uploads of generated project files.

## Project and conversation identity

A bridge-owned scanner discovers immediate child directories of configured
code roots. It refreshes in a worker thread every 30 seconds by default, plus
explicit picker or `/projects` refreshes. Configurable depth is limited to
three; hidden, build/vendor, and symlink directories are excluded. Directory
descriptors and no-follow opens keep traversal within the selected directory
tree. Entry and project budgets bound each scan, with unavailable roots and
truncation exposed as partial-result warnings.

A discovered project's identity is derived from its canonical absolute path;
its display label uses the root name and relative path. This keeps picker
selection stable across refresh/reordering. Manual aliases remain explicit
allowlist entries and can point outside discovered roots. They take display
precedence when the same path appears through both mechanisms.

`/pin` refreshes a paged project picker and creates or reuses a dedicated
private channel for the chosen directory. Channel creation is serialized per
guild/path, and the choice is revalidated inside that lock. `/project create`
provides an explicit custom channel name. `/bind` selects an existing channel
or thread. Bindings retain the Discord destination, project identity/path,
and Polytoken session identity; a thread has its own conversation. `/unpin`
disables routing while preserving the channel and resumable session, so a
later pin can reuse them.

The engine revalidates projects before native start/resume. A known bound path
omitted by a truncated scan can be recovered only if its absolute-path hash
matches the recorded project ID and the current root/depth/exclusion and
symlink checks still pass. A changed manual alias cannot silently redirect an
existing binding. A running daemon is not abandoned merely because a project
falls outside the next bounded picker snapshot.

The Discord guild and owner allowlist apply at each message and command entry
point, including answers to pending questions. New project channels install
permission overwrites for the bot and configured owners and deny channel
visibility to `@everyone`. `/bind` changes routing without changing the existing
channel's Discord permissions.

The runtime account needs access to each configured project. It should have no
administrative privileges. The bridge's project aliases constrain routing;
Polytoken's permission policy controls what an agent may do after launch.

## Runtime lifecycle

The CLI starts a daemon with `new --no-attach` and resumes an existing identity
with `continue SESSION_ID --no-attach`. This lets Polytoken manage its private
daemon credential files. The live session listing uses `sessions --format json`;
the human-readable table is not the discovery contract.

The bridge reads daemon credentials locally and authenticates API requests.
Credentials belong to the runtime account and must not enter Discord output or
logs. The CLI's launch result contains `session_id=... port=...`; it is not JSON.

An existing live daemon can also have a local Polytoken TUI. Use the recorded
session ID to attach. Detaching the TUI leaves the daemon available to Discord;
quitting the daemon ends both interfaces' live access. A terminal multiplexer
may preserve the TUI process across an SSH disconnect, but Polytoken itself
owns the resumable session.

`/stop`, `/new`, and a `/bind` that changes the current project retire the previous
daemon only after checking the bridge's persisted queue and a fresh native
snapshot. Active turns, queued work, unresolved submissions, pending questions,
and unfinished background jobs block retirement. The daemon receives an atomic
`only_if_unattached` stop request, so the operator must detach any local TUI
first. A snapshot that merely says the assistant turn has ended is insufficient.

## Native model and facet selection

`/model` and `/facet` obtain their catalogs from the native runtime and display
paged selections for the current conversation. A choice uses the native
selection endpoint on the existing session; it does not rotate conversation
identity. The engine checks the same conversation identity, native switching
availability, and pending questions before sending the change.

Selection changes have a durable pending record. If the outcome is uncertain,
new prompts wait while fresh native state is inspected. Observing the intended
selection confirms the operation. `/selection-recover` explicitly accepts the
observed state after operator inspection; it does not resend a possibly applied
change. This recovery path is separate from prompt retry and question-answer
correlation.

The model picker exposes concrete models. Native logical model groups are
outside this implementation because state and public sync expose a resolved
model without an authoritative current logical group. An old internal routing
record cannot establish the current group after subsequent mutations. The
bridge performs no internal-history inference; see the [native evidence and
required upstream capability](model-group-limitation.md).

## Recovery rules

Persisted bindings, a live daemon, and a delivered Discord message are separate
facts. Recovery must reconcile them instead of treating any one as proof of
the others.

- Reconnect to a live session before deciding to launch another daemon.
- Retain session identity when a daemon stops so its history can be resumed.
- Refresh pending questions after reconnecting. An answer may already have
  been supplied in the TUI or another Discord interaction.
- Do not blindly retry a prompt after an ambiguous transport failure. The
  daemon may have accepted it before the response was lost.
- Treat replay gaps or changed daemon identity as a reason to reconcile state,
  rather than labeling incomplete output as a completed turn.

These rules avoid promising exactly-once delivery across the daemon, SQLite,
and Discord. Discord posting and local persistence are separate operations;
diagnostics must make an uncertain outcome visible.

`/recover` makes the operator's decision explicit. Acknowledging records that
the queue can move on without resubmitting; it does not cancel native work.
Retrying a failed or uncertain submission archives the original operation ID,
context, result, and state, then creates a fresh operation ID for another
execution. That deliberate retry can repeat effects if the original request
ran. An accepted submission cannot be retried through this action.

## Work, questions, and goals

A finished assistant turn does not always mean that all work has finished.
Polytoken can have pending or running subagents and shell jobs. A permission
request, structured question, plan review, or goal approval can require an
operator while other work is still live. Long-running service jobs have a
different lifecycle from finite jobs.

Goal mode is a Polytoken feature. It can continue work automatically, and its
absence/presence policy can guide the model to answer its own structured
question after the operator has been absent. The bridge must not silently
enable a broad permission bypass to make unattended operation appear smooth.
Configure goals and permissions in Polytoken, and keep pending requests visible
when the daemon exposes them.

The goal-proposal approval path is implemented separately from structured user
questions. Native tests exercise accepting and rejecting a proposal, including
recovery while it remains pending. Goal-management commands, provider/browser
authentication, MCP OAuth, plugin onboarding, and full native-TUI coverage are
outside this bridge's current interface. A recognized capability question can
be rendered without implying that every extension workflow has been tested.

Harness type and orchestrator metadata are recorded session context. Changing
them can change templated prompts and invalidate prompt-prefix caching.
Interface reconnection should not repeatedly overwrite client context just to
advertise that the bridge is still connected.

## Process supervision

The user unit runs the installed virtual-environment executable directly.
Runtime dependencies are installed from the hash-checked `requirements.lock`
for Python 3.12, followed by the bridge package with dependency resolution
disabled. A different Python version requires a regenerated and tested lock.
Dependency resolution does not occur at boot. The unit loads an explicit
environment file, sets a restrictive umask, and supplies PATH for Polytoken and
project tools.

`KillMode=control-group` deliberately couples service shutdown to the Polytoken
children launched inside its cgroup. Stopping the unit is a way to stop those
processes, not a transparent handoff of their in-flight turns. On startup,
recorded session IDs provide the basis for reconciliation and resumption.
Graceful bridge shutdown also requests that its connected sessions stop,
including sessions it adopted after a local resume. A separately launched
daemon is outside the unit's cgroup, but adoption by the bridge still puts it
under the bridge's explicit shutdown handling.

The idle and unattached safeguards on the Discord commands do not turn service
shutdown into a handoff. Finish work and detach local clients before planned
maintenance; restarting the service can interrupt its connected sessions.

`runtime.max_sessions` bounds live bridge connections. It does not automatically
evict an idle daemon, which may still have a local TUI attached. An explicit
`/stop` of an idle, unattached session frees a slot, and its recorded session ID
permits later resumption. If the cap is reached, queued work waits. A saved
conversation without a running connection does not reserve a slot.

User lingering starts the account's service manager at boot and keeps it after
logout. It grants no sudo access. The administrator manages the account and
lingering; the runtime account installs and operates the user service.

## Compatibility and release discipline

The compatibility target is the Polytoken 0.10 contract series, pinned at
0.10.3, with the historical 0.9 exports bundled for reference. Patch releases
inside the series are accepted automatically. When a new minor series ships,
run `scripts/check-contracts.sh <candidate-binary>`, review the diff, export
its contracts under `contracts/<version>/`, and add the series to
`SUPPORTED_CONTRACT_SERIES` before changing `expected_version`.

An update needs three distinct checks: local bridge tests, contract validation
against the candidate binary, and a real session exercise. The real exercise
should cover launch, prompt delivery, committed output, a question or permission
decision, cancellation, stop/resume, and TUI coexistence. Mock responses test
bridge behavior; they do not establish the current external runtime's behavior.

Keep the previous bridge artifact and tested Polytoken binary until that
exercise succeeds. Changing `expected_version` alone is not a compatibility
upgrade.

Local validation includes the native pinned runtime with a loopback model
fixture, and resolution of the locked dependencies as ARM64 wheels. It does
not establish real Discord delivery, provider authentication, execution on the
Pi's ARM64 hardware, or recovery after a full Pi reboot. Those remain live
acceptance checks before unattended use.

## Primary references

- [Daemon authentication](https://docs.polytoken.dev/reference/daemon-auth/)
- [Client protocol](https://docs.polytoken.dev/reference/client-protocol/)
- [Session lifecycle](https://docs.polytoken.dev/using-polytoken/sessions/)
- [Work, jobs, and goals](https://docs.polytoken.dev/using-polytoken/managing-work/)
- [TUI orchestrator context](https://docs.polytoken.dev/using-polytoken/tui-orchestrators/)
