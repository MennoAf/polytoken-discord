# Model groups in Polytoken 0.9.11

The gateway currently exposes **concrete models** through `/model`. Native
model-group selectors such as `@mg:research` are not offered or accepted by the
Engine's catalog validation. This is a gateway limitation, not a claim that
Polytoken lacks model groups.

## Verified native behavior

These checks used the actual pinned 0.9.11 executable with an isolated temporary
configuration and a loopback provider. They did not use provider credentials or
change a user's sessions.

| Source or operation | Observed result |
| --- | --- |
| `GET /daemon-state` | Lists concrete models and facets; does not include model groups. |
| `GET /state` | Publishes `model_groups`, including group names and ordered concrete candidates. `active_model` identifies the resolved concrete model. |
| `GET /sync` | `selections.model` also identifies the resolved concrete model. |
| `POST /model` with the bare group name `polytoken:default_model_full` | Returns HTTP 400, `invalid_model_reference`. |
| `POST /model` with `@mg:selection-probe`, configured to resolve to `smoke-alternate` | Succeeds; `active_model` changes from `smoke` to `smoke-alternate`. |
| A second group with the same resolved candidate | Returns HTTP 409, `no_change`; this does not confirm that the logical group changed. |
| Immutable public history (`GET /history?checkpoint=fresh`) | Records the concrete model switch; omits the routing audit record. |
| Internal history (`GET /history` without a checkpoint) | Includes `model_routing_v1.snapshot.route.target`, which records the selected group at that point in the audit trail. |

The exported `ModelRequest` documentation describes only concrete registry keys;
the actual executable also recognizes `@mg:` syntax. The observation above takes
precedence over assuming the narrower prose describes every supported input.

## Why the gateway does not infer the current group

After the successful group change, a later direct `POST /model` back to `smoke`
appended a `model_switch_v2` record without a new routing record. The older group
record therefore remained the last `model_routing_v1` entry. Reading only that
entry would falsely present it as current.

Treating later events as invalidations would require verified precedence and
replay rules for every relevant native mutation, including facet transitions,
local TUI changes, reloads, fallback routing, rewinds, and context changes. The
gateway does not implement those inferred rules. Matching a requested group to
its resolved candidate also cannot distinguish two groups sharing that candidate.

The gateway continues to confirm concrete models and facets from the latest
authenticated `/state` response. It retains the verified `/state` fallback for
pending native interactions that 0.9.11 can omit from `/sync`.

## Upstream capability needed

Reliable group switching needs an authoritative current logical selection in a
snapshot, for example a typed target that distinguishes a concrete selector from
a group identity, alongside the resolved model. That target must update across
all native selection paths and carry an epoch/revision that lets clients detect
stale observations. A successful mutation must be confirmable against that exact
logical target, rather than only the resolved candidate or an older audit entry.

Relevant pinned contracts are `ModelRequest`, `SessionStateSnapshot`,
`PublicSelectionsV1`, `ModelGroupCatalogV1`, `SelectionTargetV1`, and
`SelectionRoutingSnapshotV1` in `contracts/0.9.11/openapi.json`.
