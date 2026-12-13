# Polytoken Discord 0.2.0 — validation and delivery notes

## Status

Version **0.2.0** replaces the initial 0.1.0 source delivery. It corrects real
native interaction failures, adds concrete-model and facet switching, and
implements folder discovery followed by dedicated Discord channel creation.
It has not been connected to the user's Discord application or deployed to the
user's Raspberry Pi. The intended host is a Raspberry Pi 4 with 8 GB RAM,
64-bit Raspberry Pi OS Lite, and cloud model access.

The deployment dependency lock targets Python **3.12**. The runtime adapter
accepts the Polytoken **0.10 contract series** (pinned at 0.10.3) plus the
historical 0.9 series; patch releases inside a series are accepted
automatically. Supporting a new minor series requires rerunning and, where
necessary, updating the compatibility tests via `scripts/check-contracts.sh`.
Editing the expected version alone does not establish compatibility with a
different daemon.

## Corrections to the previous validation claim

The initial suite's 149 passing tests did not establish real approval behavior.
Its two native cases covered ordinary prompts and history recovery, while
synthetic approval fixtures omitted the native generic event wrapper. The
expanded tests reproduced two separate defects before they were corrected:

1. A real goal proposal appeared in `/state.pending_interrogatives` while
   `/sync.interrogatives` remained empty. The original adapter requested full
   pending state only after sync advertised a request, so the question never
   reached the engine or Discord outbox.
2. Generic native events use `type: "interrogative"` and a separate
   `interrogative_type`. The original formatter dispatched on `type`, rejecting
   the actual goal, permission, confirmation, clarification, capability, and
   plan-handoff envelopes as unsupported.

The adapter now reconciles authoritative pending identities from authenticated
`/state` with available public sync previews. The shared interaction parser
normalizes the real discriminator. Rich decision context is retained, including
goal summaries, full plan text, clarification choices, tool inputs and rule
context, and structured-question option descriptions. Native state is also
used for current model/facet selections because sync can retain an older facet
after a plan transition. Full private daemon state is not stored or published.

The old `/pin` implementation missed the requested workflow: it required manual
project aliases and bound the current channel. In 0.2.0, `/pin` refreshes
configured code roots, displays a paged folder picker, and creates or reuses a
dedicated private channel. The previous current-channel action is `/bind`.

## Implemented behavior

- Configured code roots refresh every 30 seconds by default. Immediate child
  directories are projects; depth 1–3 is configurable, and Git metadata is not
  required. Optional explicit project aliases remain supported.
- Discovery is bounded, excludes hidden/dependency directories and directory
  symlinks, reports partial scans, and validates paths again before channel
  creation and native session launch/resumption. Stable path-derived IDs do
  not depend on picker ordering.
- `/pin` creates or reuses a remembered private project channel. Concurrent
  selections share a per-project creation lock. Channel mappings survive a
  bridge restart. A deleted remembered channel can be replaced; an access
  failure is surfaced rather than treated as deletion.
- `/unpin` disables new prompts while retaining the channel, session, accepted
  work, and correlated answers. Selecting the project again restores routing.
- `/project create` provides explicit channel naming. `/bind` attaches an
  existing channel or thread without changing its audience. `/thread` opens a
  separate conversation for the same project.
- `/model` and `/facet` use the native catalog and mutate the same conversation.
  Current selections are refreshed from the daemon; active work and pending
  questions prevent changes. An uncertain mutation holds later prompts, is not
  blindly repeated, and can be resolved with `/selection-recover`.
- All seven exported pending-request kinds are rendered and parsed. Goal
  proposals have their own accept/reject controls and native response. Plans
  support current/new context, cancellation, and refusal with feedback.
  Permission persistence must be explicitly selected from a scope offered by
  the request. Unknown future kinds remain visible with native-TUI instructions.
- Buttons, modals, direct replies, and `/answer` target a particular pending
  request. A fresh native check rejects stale answers. Pending questions remain
  publishable when public assistant-history retrieval fails.
- SQLite retains project/channel bindings, conversation identities, ordered
  input, operation contexts, pending selections/questions, and the delivery
  outbox. Native prompt uncertainty blocks later prompts until recovery.
- Session retirement, rotation, and rebinding inspect current native work,
  questions, background jobs, and the native attached-TUI guard.
- Guild/operator allowlists apply to messages, commands, buttons, and modals.
  Bot/webhook messages and direct messages do not submit work. Incoming
  attachments are saved privately and referenced in prompts.

## Verification performed

The final environment was Linux x86-64, Python **3.12.16**, discord.py **2.7.1**,
and the official Polytoken **0.9.11** executable.

**Full suite: 366 passed in 77.51 seconds, with the native cases enabled.**
One dependency deprecation warning concerns Python's `audioop`; the bridge does
not use Discord voice functionality. The runtime lock targets Python 3.12.

| Layer | What it establishes |
| --- | --- |
| Exported-contract validation | Fixtures and reply bodies cover all seven request kinds, nine response variants, permission persistence scopes, plan decisions, and structured-question modes using the pinned JSON Schemas. |
| Runtime/engine/storage tests | Correlation, state reconciliation, queues, stale controls, uncertain mutation recovery, replay behavior, and restart persistence with controlled failures. |
| Real discord.py dispatch with mocked network edges | Command registration, authorization, picker paging, selection races, controls, channel creation/reuse, and thread routing. |
| Real pinned daemon with a loopback scripted model | Native prompt/history behavior, selected tool-generated interactions, model/facet mutations, and resulting native state. |

Eight native interaction cases exercise the real engine, SQLite store, runtime
adapter, and daemon, with a fake Discord sender:

1. Goal acceptance.
2. Goal rejection.
3. Goal approval after engine/database recreation while the request is pending.
4. A structured single-select question.
5. A file-read permission grant.
6. A file-read permission denial.
7. Plan implementation in the current context.
8. Plan refusal with feedback.

Additional native cases verify two ordered prompts and history recovery,
authenticated native operation replay, same-conversation model/facet switching,
and native busy-state rejection of selection mutations. Goal assertions inspect
native `/goal`, and plan assertions verify the resulting facet and native tool
result, rather than relying only on a successful HTTP response.

The official Linux AMD64 executable used in these checks has SHA-256:

```text
014e1c408c6bc885d2f86e7738061d59214fd6c73ef82274eb2d2ee7a71aa947
```

Other release checks include Ruff lint/formatting, wheel and source-distribution
builds, installation and CLI execution from the built wheel, `doctor` using a
temporary root-discovery configuration, and TOML/shell syntax checks. The
unchanged runtime lock previously resolved all 12 dependencies as hash-checked
Python 3.12 Linux ARM64 or platform-independent wheels. That resolution does
not establish ARM64 execution.

The exported contracts are included under `contracts/0.9.11/`. The source
archive excludes executables, credentials, virtual environments, daemon state,
databases, and test outputs. Its `MANIFEST.sha256` records the included files.

## What remains unverified or unsupported

1. **Live Discord delivery.** Real login, the installed app's scopes/intents,
   server permissions, actual channel creation and notification delivery, and
   phone interactions require a check in the user's guild. No test sent a
   message to a real guild.
2. **Every native interaction producer.** Confirmation, clarification, and
   extension-capability requests have schema/fixture coverage but have not been
   induced through a real model/tool workflow. New-context plan implementation,
   plan cancellation, permission persistence effects, and every structured
   question mode are not all native end-to-end tests. See the detailed
   [interaction coverage report](docs/interaction-coverage.md).
3. **Logical model groups.** Concrete model and facet switching works. Native
   `@mg:...` groups are not exposed by the bridge because the pinned public
   snapshot does not identify the authoritative current logical group. Internal
   audit history is insufficient as current-state authority; the bridge does
   not infer selection success from it. See [the native observations](docs/model-group-limitation.md).
4. **Provider/setup UI.** Provider credentials and OAuth, first-launch license
   acknowledgement, MCP OAuth, plugin onboarding, and arbitrary plugin-owned
   surfaces are not complete Discord workflows. Goal proposal approval is
   implemented; every goal lifecycle command is not.
5. **High-level native launch after onboarding.** The live fixture launches an
   isolated daemon directly. `new --no-attach` and `continue --no-attach` have
   adapter coverage, but need a live smoke test after provider setup and any
   first-run acknowledgement. Tests do not accept license terms.
6. **ARM64, hardware, and full reboot.** The real native tests ran on x86-64.
   Pi memory/temperature/storage behavior, systemd boot, full daemon recreation,
   and a complete Pi reboot remain deployment checks. Engine/database
   recreation while a daemon remains alive is a narrower restart test.
7. **Simultaneous terminal use.** The bridge uses native attachable sessions and
   the daemon's attached-TUI guard. A live Herdr/Zellij or plain terminal session
   alongside Discord still needs an interactive deployment test.

Discovery scans the bridge host's filesystem. A bridge running on the Pi sees
the Pi's configured roots, not repositories stored only on a Mac. Clone or sync
the projects to the Pi, or run the bridge and runtime on the Mac instead.

## Operational limits

Output consists of committed public assistant text, refreshed about every two
seconds. Token-level streaming, rich tool-activity cards, and automatic
outgoing artifact uploads are not implemented. Bounded native public text is
identified as truncated so the full local session can be consulted. Very large
structured answer batches can exceed Discord modal/message limits and require
the native TUI.

The gateway uses snapshots and public history for recovery. The pinned binary's
SSE IDs are bare record revisions while replay requires a signed cursor; the
adapter does not treat one as the other.

The live-session cap does not evict sessions automatically. Stop an idle
session to free a slot. A service stop/restart terminates the bridge's child
process group, and graceful shutdown also requests termination of adopted
connections. Conversation history persists; in-flight processes do not.

Discord output is at-least-once. A crash after Discord accepts a message but
before its ID is recorded locally can duplicate delivery. The bridge does not
claim exactly-once sends.

## Reproducing the tests

From the source folder, create a Python 3.12 environment and install the
development dependencies. The deployment lock intentionally excludes them.

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python --require-hashes -r requirements.lock
uv pip install --python .venv/bin/python -e '.[dev]'
PYTHONPATH=src .venv/bin/python -m pytest -q

POLYTOKEN_TEST_BINARY=/absolute/path/to/polytoken-0.9.11 \
  PYTHONPATH=src .venv/bin/python -m pytest -q

.venv/bin/ruff check src tests
.venv/bin/ruff format --check src tests
.venv/bin/python -m build
```

Without `POLYTOKEN_TEST_BINARY`, native cases are skipped. The scripted provider
runs on loopback and uses no external provider credentials. See
[the Pi setup guide](docs/pi-setup.md) for deployment and
[the architecture guide](docs/architecture.md) for failure handling.
