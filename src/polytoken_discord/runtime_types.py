"""Stable application-facing types for the native Polytoken adapter."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

JsonObject = dict[str, Any]


class PolytokenError(Exception):
    """A runtime failure with an explicit retry/reconciliation category."""

    category = "rejected"

    def __init__(
        self,
        message: str,
        *,
        code: str = "runtime_error",
        status: int | None = None,
        detail: Any = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status = status
        self.detail = detail


class RuntimeRejected(PolytokenError):
    """The runtime explicitly rejected an operation."""

    category = "rejected"


class RuntimeTransient(PolytokenError):
    """A read or pre-admission operation may be retried with backoff."""

    category = "transient"


class RuntimeAmbiguous(PolytokenError):
    """A mutation may have executed; retain its original operation context."""

    category = "ambiguous"


class RuntimeStateReset(PolytokenError):
    """A fresh authenticated snapshot is required before continuing."""

    category = "state_reset"


class RuntimeIncompatible(RuntimeRejected):
    """The binary or wire contract is outside the supported release."""

    category = "incompatible"


@dataclass(frozen=True, slots=True)
class Session:
    """A discovered native session; credentials remain local to the adapter."""

    session_id: str
    project_dir: Path
    port: int | None = None
    pid: int | None = None
    credential_file: Path | None = None
    title: str = ""
    running: bool = False
    raw: JsonObject = field(default_factory=dict, repr=False)


@dataclass(frozen=True, slots=True)
class CompactionStart:
    """One accepted POST /compact; the daemon owns the async job from here."""

    compaction_id: str
    resulting_cursor: str | None
    target_revision: str | None


@dataclass(frozen=True, slots=True)
class OperationWindow:
    """Server-issued finite retention window for correlated mutations."""

    window_id: str
    token: str = field(repr=False)
    expires_at: str


@dataclass(frozen=True, slots=True)
class OperationContext:
    """Caller-persisted immutable identity for one mutation and its retries."""

    daemon_epoch: str
    window: str = field(repr=False)
    operation: str

    def to_dict(self) -> JsonObject:
        return {
            "daemon_epoch": self.daemon_epoch,
            "window": self.window,
            "operation": self.operation,
        }


@dataclass(frozen=True, slots=True)
class TurnTarget:
    """A specific turn generation, never an implicit later active turn."""

    generation: int
    prompt_id: str | None = None
    phase: str = ""
    cancel_requested: bool = False


@dataclass(frozen=True, slots=True)
class PendingInterrogative:
    """An actionable pending request with provider-authored choices."""

    id: str
    kind: str
    display: str
    allowed_responses: tuple[str, ...] = ()
    persistence_choices: tuple[str, ...] = ()
    detail: JsonObject = field(default_factory=dict)
    raw: JsonObject = field(default_factory=dict, repr=False)
    extension_context: JsonObject | None = field(default=None, repr=False)

    @property
    def interrogative_id(self) -> str:
        return self.id


@dataclass(frozen=True, slots=True)
class ModelOption:
    """A concrete registry key and its sanitized daemon catalog metadata."""

    name: str
    label: str
    provider: str
    api_type: str
    reasoning_kind: str = "unknown"
    reasoning_levels: tuple[str, ...] = ()
    default_reasoning_effort: str | None = None
    can_disable_reasoning: bool = False


@dataclass(frozen=True, slots=True)
class FacetOption:
    """A native facet; its model pin and transitions remain daemon-owned."""

    name: str
    description: str | None = None
    model: str | None = None
    transitions: dict[str, bool] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class SelectionCatalog:
    """One versioned, public-safe native model/facet catalog."""

    epoch: str
    revision: str
    models: tuple[ModelOption, ...]
    facets: tuple[FacetOption, ...]


@dataclass(frozen=True, slots=True)
class ActiveSelections:
    """The active native selection, including facet-induced model changes."""

    model: str | None
    facet: str
    effort: str | None = None


@dataclass(frozen=True, slots=True)
class SelectionChange:
    """Acknowledged uncorrelated selection mutation; refresh state to confirm.

    Polytoken 0.9.11 model/facet routes do not accept operation_context and do
    not return an operation_result. These revisions are not replay tokens.
    """

    resulting_cursor: str | None = None
    target_revision: str | None = None


@dataclass(frozen=True, slots=True)
class Snapshot:
    """Authority snapshot plus the structured pending-request details."""

    session_id: str
    epoch: str
    cursor: str
    features: frozenset[str]
    operation_window: OperationWindow | None
    turn: TurnTarget | None
    pending_interrogatives: tuple[PendingInterrogative, ...]
    raw: JsonObject = field(repr=False)
    state_selections: ActiveSelections | None = field(default=None, repr=False)
    state_turn_in_flight: bool | None = field(default=None, repr=False)

    @property
    def busy(self) -> bool:
        return self.turn is not None and self.turn.phase != "idle"

    @property
    def current_turn(self) -> TurnTarget | None:
        return self.turn

    @property
    def selections(self) -> ActiveSelections | None:
        if self.state_selections is not None:
            return self.state_selections
        value = self.raw.get("selections")
        if value is None:
            return None
        if (
            not isinstance(value, dict)
            or not isinstance(value.get("model"), str)
            or not isinstance(value.get("facet"), str)
            or (
                value.get("effort") is not None and not isinstance(value["effort"], str)
            )
        ):
            raise RuntimeIncompatible(
                "Invalid native selections.", code="invalid_response"
            )
        return ActiveSelections(value["model"], value["facet"], value.get("effort"))

    @property
    def can_switch_selection(self) -> bool:
        """Require native permission and reject any independently known busy state.

        Native 0.9.11 can publish a stale true action flag while a new turn is
        starting. An idle turn alone never grants permission to switch.
        """
        actions = self.raw.get("actions")
        return (
            isinstance(actions, dict)
            and actions.get("can_switch_selection") is True
            and not self.busy
            and self.state_turn_in_flight is not True
            and not self.pending_interrogatives
        )


@dataclass(frozen=True, slots=True)
class RuntimeEvent:
    """One sync record; its revision is NOT a resumable 0.9.11 cursor.

    ``cursor`` is the record revision used for durable event deduplication.
    ``replay_anchor`` is the original signed snapshot cursor accepted by
    ``GET /events?after=...``. Replaying the anchor can repeat records.
    """

    session_id: str
    epoch: str
    cursor: str
    kind: str
    data: JsonObject
    raw: JsonObject = field(repr=False)
    replay_anchor: str = field(default="", repr=False)

    @property
    def revision(self) -> str:
        return self.cursor


@dataclass(frozen=True, slots=True)
class MutationResult:
    """An HTTP result and its authoritative correlated operation outcome."""

    status: str
    prompt_id: str | None
    operation_result: JsonObject | None
    raw: JsonObject = field(repr=False)
