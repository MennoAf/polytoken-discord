# Native interaction coverage

This revision handles the seven pending-interrogative kinds represented by the
Polytoken **0.9.11** contracts. Goal approval has a separate native request and
response path from `ask_user_question`. Coverage is measured at three layers:
schema-valid parsing and rendering, bridge/frontend behavior with test doubles,
and selected workflows executed by the real pinned daemon with a local scripted
model. Real Discord delivery and Raspberry Pi execution remain deployment
checks.

## What was wrong in the initial 0.1.0 implementation

Two independently reproduced failures prevented real goal approval from
working:

1. An active goal request appeared in authenticated
   `/state.pending_interrogatives` while `/sync.interrogatives` remained empty.
   The adapter fetched full pending details only when sync already listed an
   interrogative. Consequently, the bridge never discovered this request.
2. Generic native requests use `type: "interrogative"` and identify the actual
   decision in `interrogative_type`. The parser dispatched on `detail.type`,
   producing `Unsupported interaction kind 'interrogative'`. The initial
   synthetic tests supplied convenient request-type strings that skipped this
   real envelope and hid the defect.

The same discriminator failure affected permission, confirmation,
clarification, capability, plan handoff, and goal proposal. Before the fix,
all six tests using their actual generic event envelope failed. The exported
inventory assertion passed, establishing that the failing set came from the
pinned contract rather than a selected list of examples.

The original renderer also omitted decision material: the goal summary, plan
text, clarification choices under their native field name, permission rule
context, and structured-question descriptions. Permission persistence, plan
refusal with feedback, and the native request-cancellation response were
missing from the parser.

## Corrected request path

The adapter now reconciles authenticated `/state` pending identities with
`/sync`, retaining richer sync previews when available and removing requests
no longer present in state. The bridge preserves the native event as the
question detail. A central `interaction_kind()` function interprets the
generic discriminator before either parsing answers or choosing Discord
controls.

The engine stores a local question ID tied to the native session and
interrogative ID. It refreshes pending state before answering, so an answer in
the native TUI, a withdrawal, or a changed request cannot silently receive a
stale Discord decision. Ambiguous acknowledgements retain the same answer and
operation identity for recovery. Question publication is kept available when
assistant-history retrieval fails.

An unknown request remains visible with an explicit unsupported notice and
native-TUI instructions. The bridge does not invent a response for that kind.
The formatter also preserves other pending questions when one kind is unknown.

## Request and response inventory

The inventory comes from `InterrogativeType` in the exported OpenAPI and event
schemas, the separate `ask_user_question` event, and every `oneOf` variant in
`InterrogativeResponse`. The tests validate event fixtures and returned response
bodies with a JSON Schema validator using those retained exports.

| Native request | Native response | Review material shown in Discord | Strongest completed workflow evidence |
| --- | --- | --- | --- |
| `permission` | `permission_answer` with `granted` and optional `persistence_target` | Question, tool name/input, rule and resolved rule, rule scope, available persistence choices, and classifier explanation when supplied | Real daemon: file permission granted and denied. Persistence scopes have schema/fixture coverage. |
| `confirmation` | `confirmation_answer` with `confirmed` | Native question and supplied public extension context | Schema/fixture coverage; no native confirmation workflow has been exercised. |
| `clarification` | `clarification_choice` or `clarification_text` | Question and `clarification_options` keys and labels | Schema/fixture coverage; no native clarification workflow has been exercised. |
| `capability` | `capability_answer` with `granted` | Extension identity, manifest summary, requested capabilities, package digest, signature status, and signer when supplied | Schema/fixture coverage; no native extension-approval workflow has been exercised. |
| `plan_handoff` | `plan_handoff_answer` with a native decision | Title, plan display path, full plan text, target facet, and native action labels | Real daemon: implement in the current context and refuse with feedback. New-context implementation and cancellation have schema/fixture coverage. |
| `goal_proposal` | `goal_proposal_answer` with `accepted` | Title, proposed summary, optional goal file, and accept/reject labels | Real daemon: accept, reject, and accept after engine/database recreation while approval remains pending. |
| `ask_user_question` | `ask_user_question_answers` | Each question's ID, text, context, mode, option IDs, descriptions, justifications, and free-text allowance | Real daemon: single-select answer. Text and multi-select modes also have schema/fixture coverage. |

The ninth response variant is `{"kind":"cancel"}`. It cancels a pending
request through the interrogative response endpoint. Its parsing and schema
shape are covered for the seven recognized request kinds; its runtime effects
have not been exercised for every kind.

### Goal approval is its own native interaction

The real goal fixture produces this event shape:

```json
{
  "type": "interrogative",
  "prompt_id": "<native prompt UUID>",
  "interrogative_id": "<native request UUID>",
  "question": "Accept this goal?",
  "interrogative_type": "goal_proposal",
  "goal_proposal": {
    "proposed_summary": "Verify explicit goal approval reaches the native runtime.",
    "title": "Accept this goal?",
    "action_labels": {
      "accept": "Accept goal",
      "reject": "Reject goal"
    }
  }
}
```

Acceptance becomes `{"kind":"goal_proposal_answer","accepted":true}`.
Rejection uses the same response kind with `accepted:false`. The native test
checks the daemon's resulting `/goal` state as well as the stored bridge
answer. The restart case verifies that the same pending question identity is
recovered without duplicating its already-delivered review message.

## Answering details

Recognized questions can be answered through their controls, the **Answer…**
modal, `/answer question:<id> response:<text>`, or a direct reply to the question
message. Owner and guild checks apply to these entry points. Native response
kind restrictions are enforced when the daemon advertises them.

- **Binary decisions:** `yes` and `no` generate explicit booleans. Strings such
  as `"true"` inside a JSON boolean field and numeric substitutes are rejected.
- **Permission persistence:** ordinary Yes does not select a persistence
  target. An explicit `yes <target>` or canonical JSON response can retain an
  approval using an offered target. The schema defines `session`,
  `project_local`, `project`, `user_local`, and `user`; the current request must
  offer the selected target. The bridge does not persist a denial.
- **Plan decisions:** `implement_current_context`, `implement_new_context`,
  and `cancel` preserve their native meanings. `refuse: <feedback>` generates
  the nested `{"refuse":{"feedback":"..."}}` decision. The native refusal
  test checks that feedback reaches the actual tool-result history.
- **Structured questions:** exact provider question and option IDs are
  retained. The bridge validates selection modes, permitted free text,
  duplicate IDs, and completeness of the submitted batch. Several questions
  use an `answers` array in JSON. Discord's text/modal size limits still apply;
  unusually large answer batches can be completed in the native TUI.
- **Request cancellation:** the Cancel request control sends the canonical
  JSON response. Literal `cancel` remains ordinary clarification or free-text
  answer content; for a plan it remains the plan's cancel decision.
  `/cancel` separately targets the active turn.

The renderer retains complete plan text rather than silently cutting the
review after a fixed prefix. The engine splits the rendered review into
bounded Discord messages. Arbitrary private daemon state is excluded;
explicit public approval fields, including a tool's proposed input, are shown
because they are part of the decision under review.

## Evidence and boundaries

Eight real-daemon interaction cases passed using the pinned 0.9.11 binary,
an isolated temporary home/project, a local scripted model endpoint, the real
engine and SQLite store, and a fake Discord sender:

1. Goal acceptance.
2. Goal rejection.
3. Pending-goal recovery and acceptance after engine/database recreation.
4. A structured single-select question.
5. A file permission grant.
6. A file permission denial.
7. Plan implementation in the current context.
8. Plan refusal with feedback.

The fake sender records the durable Discord outbox contents; it does not send
to Discord. These tests establish native request discovery, the native event
envelope, review content, response submission, and resulting runtime state for
those cases. They do not establish every permission persistence policy,
extension capability, confirmation source, clarification producer, or plan
transition. Schema coverage establishes supported representations; executing a
workflow establishes its runtime behavior.

Model and facet selection are separate session operations, with their own
catalog, state reconciliation, and mutation recovery. They are tested and
documented separately from pending questions. Concrete model/facet switching
is verified; native logical model-group selection remains unsupported because
public state exposes the resolved model without an authoritative current group.
The bridge does not infer it from internal history; see the [model-group
evidence](model-group-limitation.md). The seven-kind inventory does
not encompass every native TUI command or setup surface:

- Provider credentials, provider OAuth/browser sign-in, first-launch legal
  acknowledgements, and installation/update prompts remain local setup work.
- MCP OAuth/browser redirects and plugin installation or trust configuration
  have no complete Discord onboarding workflow. A capability interrogative
  that the daemon emits can be displayed and answered, but this does not prove
  all plugin installation and OAuth flows are supported.
- A goal proposal can be approved or rejected. Goal creation, pause/resume,
  clearing, policy configuration, and every goal status transition are separate
  native operations; this inventory does not imply a Discord command for each.
- Diagnostic events such as classifier failures and goal-control failures are
  outside the pending-question response inventory. Native runtime state and
  logs may still be needed to investigate them.
- Unknown future request kinds require the native TUI until their contracts
  and behavior are implemented and tested.

Real Discord permissions and sends, the chosen cloud provider's authentication,
ARM64 execution, and a full Pi reboot remain live deployment gates. No claim
of complete native UI coverage follows from these tests.

## Reproducible sources

- [Pinned OpenAPI](../contracts/0.9.11/openapi.json): `InterrogativeType`,
  `InterrogativeResponse`, `PersistenceTarget`, `PlanHandoffDecision`, and
  structured-question schemas.
- [Pinned native events](../contracts/0.9.11/event-schema.json): the generic
  `interrogative` event, separate `ask_user_question` event, and withdrawal.
- [Pinned sync events](../contracts/0.9.11/sync-event-schema.json): the bounded
  public preview contract.
- [Formatter and parser](../src/polytoken_discord/formatting.py).
- [Schema-derived coverage tests](../tests/test_interaction_coverage.py) and
  [input-validation tests](../tests/test_config_formatting.py).
- [Runtime reconciliation tests](../tests/test_runtime.py),
  [native interaction tests](../tests/test_live_interactions.py), and
  [Discord dispatch tests](../tests/test_discord_client.py).

To run the formatter and contract checks from the repository:

```bash
PYTHONPATH=src .venv/bin/python -m pytest -q \
  tests/test_config_formatting.py tests/test_interaction_coverage.py
```

The live tests additionally require `POLYTOKEN_TEST_BINARY` to point to the
pinned native executable. Their local scripted provider avoids cloud-model
calls while still exercising the real daemon's tools and interaction state.
