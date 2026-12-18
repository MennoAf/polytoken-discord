"""Native, authenticated Polytoken 0.9.11 CLI/HTTP adapter.

The daemon contract is pinned and exported under ``contracts/0.9.11``.
Mutations never create operation IDs or silently retry. The caller must save
the complete operation context and payload before dispatching a mutation.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import os
import re
import stat
import uuid
from collections.abc import AsyncIterator, Mapping
from .config import (
    ConfigurationError,
    DEFAULT_EXPECTED_VERSION,
    SUPPORTED_CONTRACT_SERIES,
    contract_series,
)
from .contracts import verify_cli_contract, verify_openapi_contract
from .runtime_types import CompactionStart
from pathlib import Path
from urllib.parse import quote, urlencode
from typing import Any
from urllib.parse import quote

import aiohttp

log = logging.getLogger(__name__)

from .runtime_types import (
    ActiveSelections,
    FacetOption,
    JsonObject,
    ModelOption,
    MutationResult,
    OperationContext,
    OperationWindow,
    PendingInterrogative,
    PolytokenError,
    RuntimeAmbiguous,
    RuntimeEvent,
    RuntimeIncompatible,
    RuntimeRejected,
    RuntimeStateReset,
    RuntimeTransient,
    SelectionCatalog,
    SelectionChange,
    Session,
    Snapshot,
    TurnTarget,
)

SESSION_ID_RE = re.compile(
    r"^[0-9abcdefghjkmnpqrstvwxyz]{6}-[a-z][a-z0-9_]*"
    r"(?:-[a-z][a-z0-9_]*)?$"
)
START_RESULT_RE = re.compile(r"\bsession_id=(\S+)\s+port=(\d+)\b")
REQUIRED_FEATURES = frozenset(
    {
        "session.sync.v1",
        "session.history.v1",
        "session.targeted-mutations.v1",
    }
)
RESET_CODES = frozenset(
    {
        "epoch_mismatch",
        "reset_required",
        "cursor_too_old",
        "invalid_cursor",
        "cursor_wrong_session",
        "checkpoint_expired",
        "snapshot_expired",
        "history_source_changed",
        "invalid_checkpoint",
    }
)
RESPONSE_KINDS = frozenset(
    {
        "cancel",
        "permission_answer",
        "confirmation_answer",
        "clarification_choice",
        "clarification_text",
        "capability_answer",
        "plan_handoff_answer",
        "goal_proposal_answer",
        "ask_user_question_answers",
    }
)


def validate_session_id(value: str) -> str:
    """Validate the native session ID before passing it to the CLI."""
    if not isinstance(value, str) or not SESSION_ID_RE.fullmatch(value):
        raise RuntimeRejected("Invalid Polytoken session ID.", code="session_id")
    return value


def _resolve_project(path: str | Path) -> Path:
    project = Path(path).expanduser().resolve(strict=True)
    if not project.is_dir():
        raise RuntimeRejected("Project path is not a directory.", code="project_path")
    return project


def _string(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value:
        raise RuntimeIncompatible(
            f"Polytoken returned an invalid {field}.",
            code="invalid_response",
        )
    return value


def _object(value: Any, field: str) -> JsonObject:
    if not isinstance(value, dict):
        raise RuntimeIncompatible(
            f"Polytoken returned an invalid {field}.",
            code="invalid_response",
        )
    return value


def _string_tuple(value: Any, field: str) -> tuple[str, ...]:
    if not isinstance(value, list) or any(not isinstance(x, str) for x in value):
        raise RuntimeIncompatible(
            f"Polytoken returned an invalid {field}.",
            code="invalid_response",
        )
    return tuple(value)


def _optional_string(value: Any, field: str) -> str | None:
    if value is not None and not isinstance(value, str):
        raise RuntimeIncompatible(
            f"Polytoken returned an invalid {field}.", code="invalid_response"
        )
    return value


def parse_selection_catalog(raw: JsonObject) -> SelectionCatalog:
    """Read only sanitized model/facet fields from the native daemon catalog."""
    if raw.get("version") != 1:
        raise RuntimeIncompatible(
            "Unsupported daemon catalog version.", code="catalog_version"
        )
    raw_models, raw_facets = raw.get("models", []), raw.get("facets", [])
    if not isinstance(raw_models, list) or not isinstance(raw_facets, list):
        raise RuntimeIncompatible(
            "Invalid selection catalog lists.", code="invalid_response"
        )
    models = []
    facets = []
    for value in raw_models:
        item = _object(value, "model catalog entry")
        reasoning = item.get("reasoning_capability")
        reasoning = (
            {} if reasoning is None else _object(reasoning, "reasoning capability")
        )
        can_disable = reasoning.get("can_disable", False)
        if not isinstance(can_disable, bool):
            raise RuntimeIncompatible(
                "Invalid reasoning capability.", code="invalid_response"
            )
        models.append(
            ModelOption(
                name=_string(item.get("name"), "model registry key"),
                label=_string(item.get("label"), "model label"),
                provider=_string(item.get("provider"), "model provider"),
                api_type=_string(item.get("api_type"), "model API type"),
                reasoning_kind=_string(
                    reasoning.get("type", "unknown"), "reasoning kind"
                ),
                reasoning_levels=_string_tuple(
                    reasoning.get("levels", []), "reasoning levels"
                ),
                default_reasoning_effort=_optional_string(
                    reasoning.get("default_level"), "default reasoning effort"
                ),
                can_disable_reasoning=can_disable,
            )
        )
    for value in raw_facets:
        item = _object(value, "facet catalog entry")
        transitions = _object(item.get("transitions", {}), "facet transitions")
        if any(
            not isinstance(key, str) or not isinstance(value, bool)
            for key, value in transitions.items()
        ):
            raise RuntimeIncompatible(
                "Invalid facet transitions.", code="invalid_response"
            )
        facets.append(
            FacetOption(
                name=_string(item.get("name"), "facet name"),
                description=_optional_string(
                    item.get("description"), "facet description"
                ),
                model=_optional_string(item.get("model"), "facet model pin"),
                transitions=dict(transitions),
            )
        )
    if len({item.name for item in models}) != len(models) or len(
        {item.name for item in facets}
    ) != len(facets):
        raise RuntimeIncompatible(
            "Duplicate selection catalog identities.", code="invalid_response"
        )
    return SelectionCatalog(
        epoch=_string(raw.get("daemon_epoch"), "catalog daemon epoch"),
        revision=_string(raw.get("catalog_revision"), "catalog revision"),
        models=tuple(models),
        facets=tuple(facets),
    )


def read_credential(path: Path | None) -> str:
    """Read a current, private credential file without a symlink fallback."""
    if path is None or not path.is_absolute():
        raise RuntimeRejected(
            "The session has no absolute daemon credential path.",
            code="credential_missing",
        )
    try:
        parent = path.parent.lstat()
        if (
            not stat.S_ISDIR(parent.st_mode)
            or parent.st_uid != os.getuid()
            or stat.S_IMODE(parent.st_mode) & 0o077
        ):
            raise RuntimeRejected(
                "The credential directory must be private and user-owned.",
                code="credential_permissions",
            )
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(descriptor, "rb") as handle:
            info = os.fstat(handle.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600
            ):
                raise RuntimeRejected(
                    "The daemon credential must be a user-owned 0600 file.",
                    code="credential_permissions",
                )
            payload = handle.read(16_385)
        if len(payload) > 16_384:
            raise ValueError("credential is too large")
        data = json.loads(payload)
        token = data.get("token") if isinstance(data, dict) else None
        if (
            not isinstance(data, dict)
            or data.get("version") != 1
            or data.get("kind") != "polytoken-daemon-credential"
            or not isinstance(token, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]+={0,2}", token)
        ):
            raise ValueError("credential shape is invalid")
        decoded = base64.b64decode(
            token + "=" * (-len(token) % 4),
            altchars=b"-_",
            validate=True,
        )
        if len(decoded) < 32:
            raise ValueError("credential entropy size is too small")
        return token
    except PolytokenError:
        raise
    except (OSError, ValueError, TypeError, binascii.Error) as exc:
        raise RuntimeRejected(
            "Cannot read a valid private daemon credential; rediscover the session.",
            code="credential_unavailable",
        ) from exc


def _operation_dict(context: OperationContext | Mapping[str, Any]) -> JsonObject:
    """Copy the caller's persisted context; never replace its window or UUID."""
    data = context.to_dict() if isinstance(context, OperationContext) else dict(context)
    if set(data) != {"daemon_epoch", "window", "operation"}:
        raise RuntimeRejected(
            "A complete persisted operation context is required.",
            code="operation_context_required",
        )
    if any(not isinstance(value, str) or not value for value in data.values()):
        raise RuntimeRejected(
            "Operation context values must be nonempty strings.",
            code="operation_context_required",
        )
    try:
        uuid.UUID(data["operation"])
    except (ValueError, AttributeError) as exc:
        raise RuntimeRejected(
            "The operation ID must be a UUID.",
            code="operation_id",
        ) from exc
    return data


def _pending_preview(detail: JsonObject) -> JsonObject:
    """Project a native pending event when 0.9.11 omits its sync preview.

    Generic native requests use ``type=interrogative`` plus an
    ``interrogative_type``. AskUserQuestion has its own event variant. The
    fallback does not invent an advertised response vocabulary: the formatter
    must apply the verified per-kind response schema when that list is empty.
    """
    event_type = _string(detail.get("type"), "pending event type")
    kind = _string(
        detail.get("interrogative_type")
        if event_type == "interrogative"
        else event_type,
        "interrogative kind",
    )
    display = detail.get("question")
    if not isinstance(display, str):
        display = "The agent needs your input."
    preview: JsonObject = {
        "kind": kind,
        "display": display,
        "allowed_responses": [],
        "persistence_choices": [],
    }
    candidate = detail.get("permission_candidate_rule")
    if candidate is not None:
        candidate = _object(candidate, "permission candidate rule")
        preview["persistence_choices"] = list(
            _string_tuple(
                candidate.get("keep_targets", []), "permission persistence choices"
            )
        )
    extension = detail.get("extension_context")
    if extension is not None:
        preview["extension_context"] = _object(extension, "extension context")
    return preview


def parse_snapshot(
    session_id: str,
    raw: JsonObject,
    pending_details: Mapping[str, JsonObject] | None = None,
    *,
    state_selections: ActiveSelections | None = None,
    state_turn_in_flight: bool | None = None,
) -> Snapshot:
    """Project sync state and the latest complete native pending-request map.

    When provided, ``pending_details`` comes from the later authenticated
    /state read. Its identities are authoritative, preventing an older /sync
    preview from resurrecting an already withdrawn request. Snapshot.raw stays
    the original public /sync payload; other /state fields are never retained.
    """
    if raw.get("version") != 1:
        raise RuntimeIncompatible(
            f"Unsupported Polytoken synchronization version: {raw.get('version')!r} (expected 1).",
            code="sync_version",
        )
    features = frozenset(_string_tuple(raw.get("features", []), "features"))
    missing = REQUIRED_FEATURES - features
    if missing:
        raise RuntimeIncompatible(
            "The daemon lacks required client protocol features: "
            + ", ".join(sorted(missing)),
            code="missing_features",
        )
    window_data = raw.get("operation_window")
    window = None
    if window_data is not None:
        window_data = _object(window_data, "operation window")
        window = OperationWindow(
            window_id=_string(window_data.get("window_id"), "operation window ID"),
            token=_string(window_data.get("token"), "operation window token"),
            expires_at=_string(window_data.get("expires_at"), "operation expiry"),
        )
    turn_data = raw.get("turn")
    turn = None
    if turn_data is not None:
        turn_data = _object(turn_data, "turn")
        generation = turn_data.get("generation")
        if type(generation) is not int or generation < 0:
            raise RuntimeIncompatible(
                "Invalid turn generation.", code="invalid_response"
            )
        turn = TurnTarget(
            generation=generation,
            prompt_id=turn_data.get("prompt_id"),
            phase=_string(turn_data.get("phase"), "turn phase"),
            cancel_requested=bool(turn_data.get("cancel_requested", False)),
        )
    raw_pending = raw.get("interrogatives", [])
    if not isinstance(raw_pending, list):
        raise RuntimeIncompatible("Invalid pending requests.", code="invalid_response")
    sync_pending: dict[str, JsonObject] = {}
    for item in raw_pending:
        item = _object(item, "pending request")
        identifier = _string(item.get("interrogative_id"), "request ID")
        sync_pending[identifier] = item
    identities = sync_pending if pending_details is None else pending_details
    pending = []
    for identifier in identities:
        detail = dict((pending_details or {}).get(identifier, {}))
        item = sync_pending.get(identifier)
        if item is None:
            item = {
                "interrogative_id": identifier,
                "preview": _pending_preview(detail),
            }
        preview = _object(item.get("preview"), "request preview")
        display = preview.get("display")
        if not isinstance(display, str):
            raise RuntimeIncompatible(
                "Invalid request display.", code="invalid_response"
            )
        extension = preview.get("extension_context", detail.get("extension_context"))
        if extension is not None:
            extension = dict(_object(extension, "extension context"))
        pending.append(
            PendingInterrogative(
                id=identifier,
                kind=_string(preview.get("kind"), "request kind"),
                display=display,
                allowed_responses=_string_tuple(
                    preview.get("allowed_responses", []),
                    "allowed responses",
                ),
                persistence_choices=_string_tuple(
                    preview.get("persistence_choices", []),
                    "persistence choices",
                ),
                detail=detail,
                raw=item,
                extension_context=extension,
            )
        )
    return Snapshot(
        session_id=session_id,
        epoch=_string(raw.get("daemon_epoch"), "daemon epoch"),
        cursor=_string(raw.get("cursor"), "snapshot cursor"),
        features=features,
        operation_window=window,
        turn=turn,
        pending_interrogatives=tuple(pending),
        raw=raw,
        state_selections=state_selections,
        state_turn_in_flight=state_turn_in_flight,
    )


async def iter_sse_json(
    chunks: AsyncIterator[bytes],
    *,
    max_event_bytes: int,
) -> AsyncIterator[JsonObject]:
    """Read bounded SSE frames, including fragmented and multiline JSON data."""
    buffer = bytearray()
    data_lines: list[bytes] = []
    frame_bytes = 0
    first_line = True
    async for chunk in chunks:
        buffer.extend(chunk)
        while b"\n" in buffer:
            line, _, remainder = buffer.partition(b"\n")
            buffer = bytearray(remainder)
            line = line.rstrip(b"\r")
            if first_line:
                line = line.removeprefix(b"\xef\xbb\xbf")
                first_line = False
            frame_bytes += len(line) + 1
            if frame_bytes > max_event_bytes:
                raise RuntimeStateReset(
                    "The daemon event exceeded the configured byte limit.",
                    code="event_too_large",
                )
            if not line:
                if data_lines:
                    try:
                        value = json.loads(b"\n".join(data_lines))
                    except (ValueError, UnicodeError) as exc:
                        raise RuntimeStateReset(
                            "The daemon sent invalid event JSON.",
                            code="invalid_event",
                        ) from exc
                    yield _object(value, "event envelope")
                data_lines = []
                frame_bytes = 0
            elif line.startswith(b"data:"):
                data_lines.append(line[5:].removeprefix(b" "))
        if len(buffer) + frame_bytes > max_event_bytes:
            raise RuntimeStateReset(
                "The daemon event exceeded the configured byte limit.",
                code="event_too_large",
            )
    if buffer or data_lines:
        raise RuntimeTransient(
            "The event stream ended inside a frame.",
            code="event_stream_incomplete",
        )


class PolytokenRuntime:
    """Use one installed native release and loopback-only session daemons."""

    def __init__(
        self,
        binary: str | Path,
        *,
        expected_version: str = DEFAULT_EXPECTED_VERSION,
        config_dir: str | Path | None = None,
        cli_timeout: float = 180,
        http_timeout: float = 30,
        max_event_bytes: int = 2 * 1024 * 1024,
        max_response_bytes: int = 16 * 1024 * 1024,
        max_history_bytes: int = 64 * 1024 * 1024,
        environment: Mapping[str, str] | None = None,
    ) -> None:
        try:
            series = contract_series(expected_version)
        except ConfigurationError as exc:
            raise RuntimeIncompatible(
                f"Invalid expected_version {expected_version!r}: {exc}",
                code="invalid_version",
            ) from exc
        self._contract_series = series
        if (
            min(
                cli_timeout,
                http_timeout,
                max_event_bytes,
                max_response_bytes,
                max_history_bytes,
            )
            <= 0
        ):
            raise ValueError("Runtime timeouts and byte limits must be positive.")
        self.binary = str(binary)
        self.expected_version = expected_version
        self.config_dir = Path(config_dir) if config_dir is not None else None
        self.cli_timeout = cli_timeout
        self.http_timeout = http_timeout
        self.max_event_bytes = max_event_bytes
        self.max_response_bytes = max_response_bytes
        self.max_history_bytes = max_history_bytes
        # None inherits this process's full environment, including any Discord
        # token variable. Production callers must pass a curated mapping
        # (Settings.child_environment); test stubs may rely on inheritance.
        self._environment = dict(environment) if environment is not None else None
        self._http: aiohttp.ClientSession | None = None
        self._version_checked = False
        self._version_lock = asyncio.Lock()
        self._checked_epochs: set[tuple[str, str]] = set()
        self.detected_cli_version: str | None = None
        self.detected_daemon_versions: dict[str, str] = {}
        self._warned_versions: set[str] = set()

    def _note_unvalidated_version(
        self, source: str, version: str, series: str
    ) -> None:
        """Log a one-time warning when running on an unvalidated minor series."""
        if series in SUPPORTED_CONTRACT_SERIES:
            return
        key = f"{source}:{version}"
        if key in self._warned_versions:
            return
        self._warned_versions.add(key)
        log.warning(
            "Polytoken %s %s (series %s) is outside validated contract series (%s); "
            "continuing via /sync protocol v1 capability checks. Run "
            "scripts/check-contracts.sh to validate this release.",
            source,
            version,
            series,
            ", ".join(SUPPORTED_CONTRACT_SERIES),
        )

    async def __aenter__(self) -> PolytokenRuntime:
        return self

    async def __aexit__(self, *args: Any) -> None:
        await self.close()

    async def close(self) -> None:
        """Close client connections; leave native session daemons running."""
        if self._http is not None:
            await self._http.close()
            self._http = None

    async def _client(self) -> aiohttp.ClientSession:
        if self._http is None or self._http.closed:
            self._http = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self.http_timeout),
                connector=aiohttp.TCPConnector(limit=16, limit_per_host=4),
                trust_env=False,
            )
        return self._http

    async def _run_cli(
        self,
        *arguments: str,
        mutation: bool = False,
    ) -> str:
        command = [self.binary]
        if self.config_dir is not None:
            command.extend(["--config-dir", str(self.config_dir)])
        command.extend(arguments)
        try:
            process = await asyncio.create_subprocess_exec(
                *command,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=self._environment,
            )
        except OSError as exc:
            raise RuntimeRejected(
                "Cannot execute the configured Polytoken binary.",
                code="binary_unavailable",
            ) from exc

        async def read_pipe(pipe: asyncio.StreamReader) -> bytes:
            data = bytearray()
            while chunk := await pipe.read(65_536):
                data.extend(chunk)
                if len(data) > 1024 * 1024:
                    raise RuntimeIncompatible(
                        "Polytoken command output exceeded one MiB.",
                        code="cli_output_limit",
                    )
            return bytes(data)

        assert process.stdout is not None and process.stderr is not None
        readers = asyncio.gather(
            read_pipe(process.stdout),
            read_pipe(process.stderr),
            process.wait(),
        )
        try:
            stdout, stderr, returncode = await asyncio.wait_for(
                readers,
                timeout=self.cli_timeout,
            )
        except BaseException as exc:
            if process.returncode is None:
                process.kill()
            await process.wait()
            readers.cancel()
            await asyncio.gather(readers, return_exceptions=True)
            if isinstance(exc, TimeoutError):
                error = RuntimeAmbiguous if mutation else RuntimeTransient
                raise error(
                    "Polytoken command timed out; inspect sessions before retrying a launch.",
                    code="cli_timeout",
                ) from exc
            raise
        if returncode != 0:
            diagnostic = stderr.decode("utf-8", errors="replace").lower()
            if "license" in diagnostic or "acceptance" in diagnostic:
                raise RuntimeRejected(
                    "Complete Polytoken's first-run setup locally, then retry.",
                    code="license_acceptance_required",
                )
            raise RuntimeRejected(
                f"Polytoken exited with status {returncode}; inspect its local logs.",
                code="cli_failed",
                detail={"exit_code": returncode},
            )
        try:
            return stdout.decode("utf-8")
        except UnicodeError as exc:
            raise RuntimeIncompatible(
                "Polytoken returned non-UTF-8 command output.",
                code="invalid_cli_output",
            ) from exc

    async def check_version(self) -> str:
        """Verify the installed Polytoken binary reports a valid semantic version."""
        async with self._version_lock:
            if not self._version_checked:
                value = (await self._run_cli("--version")).strip()
                if not value.startswith("polytoken "):
                    raise RuntimeIncompatible(
                        f"The configured binary returned an unexpected version string: {value!r}.",
                        code="binary_version",
                    )
                cli_version = value.removeprefix("polytoken ").strip()
                try:
                    cli_series = contract_series(cli_version)
                except ConfigurationError as exc:
                    raise RuntimeIncompatible(
                        f"The configured binary returned an unexpected version string: {value!r}.",
                        code="binary_version",
                    ) from exc
                self.detected_cli_version = cli_version
                self._note_unvalidated_version("cli", cli_version, cli_series)
                self._version_checked = True
        assert self.detected_cli_version is not None
        return self.detected_cli_version

    async def check_contracts(self) -> list[str]:
        """Verify the live binary still exposes all required CLI and HTTP surfaces."""
        commands_raw = await self._run_cli("print", "commands")
        openapi_raw = await self._run_cli("print", "openapi")
        try:
            commands_doc = json.loads(commands_raw)
            openapi_doc = json.loads(openapi_raw)
        except ValueError as exc:
            raise RuntimeIncompatible(
                "Polytoken returned invalid JSON while exporting contracts.",
                code="invalid_cli_output",
            ) from exc
        return verify_cli_contract(commands_doc) + verify_openapi_contract(openapi_doc)

    @staticmethod
    def _session_from_record(record: Any) -> Session:
        record = _object(record, "session record")
        identifier = validate_session_id(record.get("session_id"))
        project = _string(record.get("project_path"), "project path")
        port = record.get("port")
        pid = record.get("pid")
        if port is not None and (type(port) is not int or not 0 < port < 65_536):
            raise RuntimeIncompatible("Invalid daemon port.", code="invalid_record")
        credential = record.get("credential_file_path")
        if credential is not None and not isinstance(credential, str):
            raise RuntimeIncompatible("Invalid credential path.", code="invalid_record")
        return Session(
            session_id=identifier,
            project_dir=Path(project),
            port=port,
            pid=pid if type(pid) is int else None,
            credential_file=Path(credential) if credential else None,
            title=str(record.get("session_title", "")),
            running=port is not None,
            raw=record,
        )

    async def list_sessions(self, *, include_stopped: bool = False) -> list[Session]:
        await self.check_version()
        output = await self._run_cli("sessions", "--format", "json")
        try:
            records = json.loads(output)
        except ValueError as exc:
            raise RuntimeIncompatible(
                "Invalid session listing.", code="invalid_cli_output"
            ) from exc
        if not isinstance(records, list):
            raise RuntimeIncompatible(
                "Invalid session listing.", code="invalid_cli_output"
            )
        live = {
            item.session_id: item for item in map(self._session_from_record, records)
        }
        if include_stopped:
            output = await self._run_cli("sessions", "--all", "--format", "json")
            try:
                records = json.loads(output)
            except ValueError as exc:
                raise RuntimeIncompatible(
                    "Invalid session history listing.", code="invalid_cli_output"
                ) from exc
            if not isinstance(records, list):
                raise RuntimeIncompatible(
                    "Invalid historical listing.", code="invalid_cli_output"
                )
            for record in records:
                item = self._session_from_record(record)
                live.setdefault(item.session_id, item)
        return list(live.values())

    async def discover(self, session_id: str) -> Session:
        """Read the current registry, including a changed port/credential path."""
        validate_session_id(session_id)
        for session in await self.list_sessions():
            if session.session_id == session_id:
                return session
        raise RuntimeTransient(
            "The native session is not currently running.",
            code="session_not_running",
        )

    def _validate_daemon_version(
        self, version_payload: JsonObject, *, session_id: str | None = None
    ) -> str:
        """Verify the running daemon reports a valid version; warn if unvalidated."""
        raw_version = version_payload.get("version")
        daemon_version = raw_version.strip() if isinstance(raw_version, str) else ""
        try:
            daemon_series = contract_series(daemon_version)
        except ConfigurationError as exc:
            raise RuntimeIncompatible(
                f"The running daemon reported an invalid version ({daemon_version or 'unknown'}).",
                code="daemon_version",
            ) from exc
        if session_id is not None:
            self.detected_daemon_versions[session_id] = daemon_version
        self._note_unvalidated_version("daemon", daemon_version, daemon_series)
        return daemon_version

    async def _ready(self, session_id: str) -> Session:
        deadline = asyncio.get_running_loop().time() + self.cli_timeout
        while True:
            try:
                session = await self.discover(session_id)
                health = await self._request_json(session, "GET", "/health")
                if health.get("session_id") != session_id:
                    raise RuntimeRejected(
                        "The daemon port belongs to a different session.",
                        code="session_identity_mismatch",
                    )
                version = await self._request_json(session, "GET", "/version")
                self._validate_daemon_version(version, session_id=session_id)
                return session
            except RuntimeTransient as exc:
                if asyncio.get_running_loop().time() >= deadline:
                    raise RuntimeAmbiguous(
                        "The session was launched but authenticated readiness timed out.",
                        code="readiness_timeout",
                        detail={"session_id": session_id},
                    ) from exc
                await asyncio.sleep(0.25)

    async def start(self, project_dir: str | Path) -> Session:
        try:
            project = await asyncio.to_thread(_resolve_project, project_dir)
        except OSError as exc:
            raise RuntimeRejected(
                "Project directory does not exist or cannot be accessed.",
                code="project_path",
            ) from exc
        await self.check_version()
        output = await self._run_cli(
            "--working-dir",
            str(project),
            "new",
            "--no-attach",
            mutation=True,
        )
        match = START_RESULT_RE.search(output)
        if match is None:
            raise RuntimeAmbiguous(
                "Launch returned no session identity; inspect native sessions before retrying.",
                code="launch_identity_missing",
            )
        return await self._finish_launch(validate_session_id(match.group(1)))

    async def resume(self, session_id: str) -> Session:
        validate_session_id(session_id)
        await self.check_version()
        output = await self._run_cli(
            "continue",
            session_id,
            "--no-attach",
            mutation=True,
        )
        match = START_RESULT_RE.search(output)
        if match is None or match.group(1) != session_id:
            raise RuntimeAmbiguous(
                "Resume returned an unexpected session identity.",
                code="resume_identity_mismatch",
                detail={"session_id": session_id},
            )
        return await self._finish_launch(session_id)

    async def _finish_launch(self, session_id: str) -> Session:
        """Retain a known launch identity through any initialization failure."""
        try:
            session = await self._ready(session_id)
            await self._set_client_context(session)
            return session
        except PolytokenError as exc:
            detail = dict(exc.detail) if isinstance(exc.detail, Mapping) else {}
            detail["session_id"] = session_id
            exc.detail = detail
            raise
        except (OSError, TimeoutError) as exc:
            raise RuntimeAmbiguous(
                "The session was created but client initialization failed.",
                code="launch_initialization_failed",
                detail={"session_id": session_id},
            ) from exc

    async def _set_client_context(self, session: Session) -> None:
        await self._request_json(
            session,
            "POST",
            "/client-context",
            body={"harness_type": "discord", "orchestrators": []},
        )

    @staticmethod
    def _base_url(session: Session) -> str:
        if type(session.port) is not int or not 0 < session.port < 65_536:
            raise RuntimeRejected(
                "Session has no live daemon port.", code="session_not_running"
            )
        return f"http://127.0.0.1:{session.port}"

    async def _response_bytes(self, response: aiohttp.ClientResponse) -> bytes:
        body = bytearray()
        async for chunk in response.content.iter_chunked(65_536):
            body.extend(chunk)
            if len(body) > self.max_response_bytes:
                raise RuntimeIncompatible(
                    "The daemon response exceeded the configured byte limit.",
                    code="response_too_large",
                )
        return bytes(body)

    @staticmethod
    def _raise_http(status: int, body: Any, *, mutation: bool) -> None:
        payload = body if isinstance(body, dict) else {}
        code = payload.get("code")
        code = code if isinstance(code, str) else f"http_{status}"
        if code in RESET_CODES:
            error = RuntimeStateReset
        elif code == "operation_expired":
            error = RuntimeAmbiguous
        elif status == 429:
            error = RuntimeTransient
        elif status >= 500:
            error = RuntimeAmbiguous if mutation else RuntimeTransient
        else:
            error = RuntimeRejected
        raise error(
            f"Polytoken rejected the request ({code}, HTTP {status}).",
            code=code,
            status=status,
            detail=payload,
        )

    async def _request_json(
        self,
        session: Session,
        method: str,
        path: str,
        *,
        body: JsonObject | None = None,
        params: Mapping[str, str | int] | None = None,
    ) -> JsonObject:
        token = read_credential(session.credential_file)
        client = await self._client()
        mutation = method != "GET"
        try:
            async with client.request(
                method,
                self._base_url(session) + path,
                headers={"Authorization": f"Bearer {token}"},
                json=body,
                params=params,
                allow_redirects=False,
            ) as response:
                content = await self._response_bytes(response)
                try:
                    decoded = json.loads(content)
                except (ValueError, UnicodeError):
                    decoded = None
                if not 200 <= response.status < 300:
                    self._raise_http(response.status, decoded, mutation=mutation)
                if not content and mutation:
                    # Bare-success mutations (POST /clear, POST /terminate)
                    # return an empty 200; the status line is the whole
                    # acknowledgment. Non-empty garbage still fails below.
                    return {}
                if not isinstance(decoded, dict):
                    error = RuntimeAmbiguous if mutation else RuntimeIncompatible
                    raise error(
                        "Polytoken returned invalid JSON for a successful request.",
                        code="invalid_response",
                    )
                return decoded
        except RuntimeIncompatible as exc:
            if mutation:
                raise RuntimeAmbiguous(
                    "The mutation response could not be verified.",
                    code=exc.code,
                ) from exc
            raise
        except PolytokenError:
            raise
        except (aiohttp.ClientError, TimeoutError, OSError) as exc:
            error = RuntimeAmbiguous if mutation else RuntimeTransient
            raise error(
                "The daemon connection failed; reconcile uncertain mutations before retrying.",
                code="daemon_connection",
            ) from exc

    async def snapshot(self, session: Session) -> Snapshot:
        raw = await self._request_json(session, "GET", "/sync")
        epoch = _string(raw.get("daemon_epoch"), "daemon epoch")
        key = (session.session_id, epoch)
        if key not in self._checked_epochs:
            version = await self._request_json(session, "GET", "/version")
            self._validate_daemon_version(version, session_id=session.session_id)
            self._checked_epochs.add(key)
        # Native 0.9.11 can leave generic interrogatives out of /sync even
        # while /state reports a blocking request. Always read the bounded,
        # authenticated detail endpoint; never interpret a failed read as an
        # empty pending list. Keep only pending events, not env/plugin config.
        state = await self._request_json(session, "GET", "/state")
        pending = state.get("pending_interrogatives", [])
        if not isinstance(pending, list):
            raise RuntimeIncompatible(
                "Invalid pending details.", code="invalid_response"
            )
        details: dict[str, JsonObject] = {}
        for event in pending:
            event = _object(event, "pending event")
            identifier = _string(event.get("interrogative_id"), "request ID")
            details[identifier] = event
        selections = None
        if "active_facet" in state or "active_model" in state:
            selections = ActiveSelections(
                model=_optional_string(state.get("active_model"), "active model"),
                facet=_string(state.get("active_facet"), "active facet"),
                effort=_optional_string(
                    state.get("active_reasoning_effort"), "active reasoning effort"
                ),
            )
        turn_in_flight = state.get("turn_in_flight")
        if turn_in_flight is not None and not isinstance(turn_in_flight, bool):
            raise RuntimeIncompatible(
                "Invalid native turn availability.", code="invalid_response"
            )
        return parse_snapshot(
            session.session_id,
            raw,
            details,
            state_selections=selections,
            state_turn_in_flight=turn_in_flight,
        )

    async def selection_catalog(self, session: Session) -> SelectionCatalog:
        """Return registry model keys and native facets, without loading config."""
        raw = await self._request_json(session, "GET", "/daemon-state")
        return parse_selection_catalog(raw)

    async def compact(
        self, session: Session, *, guidance: str | None = None
    ) -> CompactionStart:
        """Queue one daemon-side compaction; never retries, like every mutation."""
        raw = await self._request_json(
            session,
            "POST",
            "/compact",
            body={"guidance": guidance, "queue_if_busy": False},
        )
        values = (
            raw.get("compaction_id"),
            raw.get("resulting_cursor"),
            raw.get("target_revision"),
        )
        if (
            not isinstance(values[0], str)
            or not values[0]
            or any(value is not None and not isinstance(value, str) for value in values)
        ):
            raise RuntimeIncompatible(
                "Invalid native compaction response.",
                code="invalid_compaction_response",
            )
        return CompactionStart(*values)

    async def clear_context(self, session: Session) -> None:
        await self._request_json(session, "POST", "/clear", body={})

    async def rewind(
        self,
        session: Session,
        *,
        to_message_index: int | None = None,
        to_prompt_id: str | None = None,
    ) -> None:
        body: dict[str, Any] = {"domains": ["conversation"]}
        if to_message_index is not None:
            body["to_message_index"] = to_message_index
        if to_prompt_id is not None:
            body["to_prompt_id"] = to_prompt_id
        await self._request_json(session, "POST", "/rewind", body=body)

    async def jobs(self, session: Session) -> list:
        raw = await self._request_json(session, "GET", "/jobs")
        if not isinstance(raw, list):
            raise RuntimeIncompatible(
                "Invalid native job listing.", code="invalid_cli_output"
            )
        return raw

    async def job(self, session: Session, handle: str) -> dict:
        return await self._request_json(session, "GET", f"/job/{quote(handle)}")

    async def cancel_job(self, session: Session, handle: str) -> None:
        await self._request_json(
            session, "POST", f"/job/{quote(handle)}/cancel", body={}
        )

    async def job_output(
        self,
        session: Session,
        handle: str,
        *,
        channel: str = "stdout",
        offset: int = 0,
        limit: int = 3000,
    ) -> dict:
        query = urlencode({"channel": channel, "offset": offset, "limit": limit})
        return await self._request_json(
            session, "GET", f"/job/{quote(handle)}/output?{query}"
        )

    async def job_result(self, session: Session, handle: str) -> dict:
        return await self._request_json(
            session, "GET", f"/job/{quote(handle)}/result"
        )

    async def subagent_history(
        self, session: Session, handle: str, *, limit: int = 6
    ) -> list:
        query = urlencode({"limit": limit})
        raw = await self._request_json(
            session, "GET", f"/subagent/{quote(handle)}/history?{query}"
        )
        if not isinstance(raw, list):
            raise RuntimeIncompatible(
                "Invalid native subagent history.", code="invalid_cli_output"
            )
        return raw

    async def unsend_newest_input(self, session: Session, *, content: str) -> dict:
        return await self._request_json(
            session, "DELETE", "/turn/input/newest", body={"content": content}
        )

    async def set_title(self, session: Session, title: str) -> dict:
        return await self._request_json(session, "POST", "/title", body={"title": title})

    async def permission_monitor(self, session: Session) -> dict:
        return await self._request_json(session, "GET", "/permission-monitor")

    async def set_permission_monitor(self, session: Session, *, mode: str) -> dict:
        return await self._request_json(
            session, "POST", "/permission-monitor", body={"mode": mode}
        )

    async def notification_autodrain(self, session: Session) -> dict:
        return await self._request_json(session, "GET", "/notification-autodrain")

    async def set_notification_autodrain(
        self, session: Session, *, enabled: bool
    ) -> dict:
        return await self._request_json(
            session, "POST", "/notification-autodrain", body={"enabled": enabled}
        )

    async def goal_status(self, session: Session) -> dict:
        return await self._request_json(session, "GET", "/goal")

    async def set_goal(self, session: Session, *, summary: str) -> dict:
        return await self._request_json(
            session, "POST", "/goal", body={"summary": summary}
        )

    async def goal_transition(self, session: Session, action: str) -> dict:
        return await self._request_json(session, "POST", f"/goal/{action}", body={})

    async def adventurous_handoff(self, session: Session) -> dict:
        return await self._request_json(session, "GET", "/adventurous-handoff")

    @staticmethod
    def _selection_change(raw: JsonObject) -> SelectionChange:
        values = (raw.get("resulting_cursor"), raw.get("target_revision"))
        if any(value is not None and not isinstance(value, str) for value in values):
            raise RuntimeAmbiguous(
                "The selection mutation returned invalid revision metadata.",
                code="invalid_selection_response",
            )
        return SelectionChange(*values)

    async def select_model(
        self, session: Session, model: str, *, reasoning_effort: str | None = None
    ) -> SelectionChange:
        """Issue one native model change; never retry an uncertain outcome.

        ``model`` is the daemon catalog registry key, not its display label or
        provider-side model name. The caller must persist intent and reconcile
        a fresh snapshot. Native 0.9.11 accepts no operation context here.
        """
        if not isinstance(model, str) or not model.strip():
            raise RuntimeRejected(
                "A model registry key is required.", code="model_name"
            )
        body: JsonObject = {"model": model}
        if reasoning_effort is not None:
            if not isinstance(reasoning_effort, str) or not reasoning_effort.strip():
                raise RuntimeRejected(
                    "Reasoning effort must be a nonempty string.",
                    code="reasoning_effort",
                )
            body["reasoning_effort"] = reasoning_effort
        raw = await self._request_json(session, "POST", "/model", body=body)
        return self._selection_change(raw)

    async def select_facet(self, session: Session, facet: str) -> SelectionChange:
        """Issue one native facet change, including its daemon-owned model pin.

        Busy/transition/admission guards belong to the native endpoint. On an
        ambiguous acknowledgment, inspect current selections before deciding
        whether any subsequent explicit mutation is appropriate.
        """
        if not isinstance(facet, str) or not facet.strip():
            raise RuntimeRejected("A facet name is required.", code="facet_name")
        raw = await self._request_json(session, "POST", "/facet", body={"facet": facet})
        return self._selection_change(raw)

    async def history(self, session: Session) -> list[JsonObject]:
        """Read an entire immutable public snapshot, or fail without partial data."""
        token = "fresh"
        seen_tokens: set[str] = set()
        checkpoint: str | None = None
        items: list[JsonObject] = []
        size = 0
        for _ in range(512):
            page = await self._request_json(
                session,
                "GET",
                "/history",
                params={"checkpoint": token},
            )
            page_checkpoint = _string(page.get("checkpoint_id"), "history checkpoint")
            if checkpoint is not None and page_checkpoint != checkpoint:
                raise RuntimeStateReset(
                    "History pages changed checkpoint mid-read.",
                    code="history_source_changed",
                )
            checkpoint = page_checkpoint
            page_items = page.get("items")
            if not isinstance(page_items, list):
                raise RuntimeIncompatible(
                    "Invalid history items.", code="invalid_response"
                )
            for item in page_items:
                item = _object(item, "history item")
                _string(item.get("lineage"), "history lineage")
                if type(item.get("raw_index")) is not int or item["raw_index"] < 0:
                    raise RuntimeIncompatible(
                        "Invalid history identity.", code="invalid_response"
                    )
                _object(item.get("body"), "history body")
            size += len(json.dumps(page, ensure_ascii=False).encode())
            if size > self.max_history_bytes:
                raise RuntimeRejected(
                    "History exceeds the configured memory limit; start a new conversation.",
                    code="history_limit_exceeded",
                )
            items.extend(page_items)
            next_page = page.get("next_page")
            if next_page is None:
                if page.get("total_items") != len(items):
                    raise RuntimeStateReset(
                        "The history snapshot was incomplete.",
                        code="history_incomplete",
                    )
                return items
            token = _string(next_page, "history continuation")
            if token in seen_tokens:
                raise RuntimeIncompatible(
                    "History continuation repeated.", code="history_cycle"
                )
            seen_tokens.add(token)
        raise RuntimeRejected(
            "History exceeded the page limit.", code="history_limit_exceeded"
        )

    async def read_attachment(
        self,
        session: Session,
        artifact_id: str,
        *,
        max_bytes: int = 16 * 1024 * 1024,
    ) -> tuple[str, bytes]:
        """Retrieve a bounded captured artifact without reading arbitrary files."""
        if not re.fullmatch(r"[A-Za-z0-9_-]{22}", artifact_id):
            raise RuntimeRejected("Invalid artifact ID.", code="artifact_id")
        output = bytearray()
        expected_total: int | None = None
        media_type = ""
        while True:
            part = await self._request_json(
                session,
                "GET",
                f"/attachments/{artifact_id}",
                params={"offset": len(output)},
            )
            total = part.get("total_length")
            if type(total) is not int or total < 0 or total > max_bytes:
                raise RuntimeRejected(
                    "Artifact exceeds the configured limit.", code="attachment_limit"
                )
            if (
                part.get("artifact_id") != artifact_id
                or part.get("offset") != len(output)
                or (expected_total is not None and expected_total != total)
            ):
                raise RuntimeStateReset(
                    "Artifact changed during retrieval.", code="history_source_changed"
                )
            expected_total = total
            current_type = _string(part.get("media_type"), "attachment MIME type")
            if media_type and current_type != media_type:
                raise RuntimeStateReset(
                    "Artifact MIME type changed.", code="history_source_changed"
                )
            media_type = current_type
            try:
                data = base64.b64decode(part["data_base64"], validate=True)
            except (KeyError, TypeError, ValueError, binascii.Error) as exc:
                raise RuntimeIncompatible(
                    "Invalid artifact data.", code="invalid_response"
                ) from exc
            if len(output) + len(data) > total or (not data and len(output) < total):
                raise RuntimeIncompatible(
                    "Invalid artifact chunk length.", code="invalid_response"
                )
            output.extend(data)
            if len(output) == total:
                return media_type, bytes(output)

    @staticmethod
    def _mutation_result(raw: JsonObject, context: JsonObject) -> MutationResult:
        result = raw.get("operation_result")
        if (
            result is None
            and {"daemon_epoch", "window_id", "operation", "status"} <= raw.keys()
        ):
            result = raw
        if not isinstance(result, dict):
            raise RuntimeAmbiguous(
                "The daemon omitted the correlated operation result.",
                code="operation_result_missing",
            )
        if (
            result.get("operation") != context["operation"]
            or result.get("daemon_epoch") != context["daemon_epoch"]
        ):
            raise RuntimeAmbiguous(
                "The daemon returned a mismatched operation result.",
                code="operation_result_mismatch",
            )
        status = result.get("status")
        if status == "failed":
            error = result.get("error") or {}
            code = (
                error.get("code", "operation_failed")
                if isinstance(error, dict)
                else "operation_failed"
            )
            raise RuntimeRejected(
                f"Polytoken recorded a failed operation ({code}).",
                code=code,
                detail=result,
            )
        if status not in {"admitted", "in_progress", "completed"}:
            raise RuntimeAmbiguous(
                "Unknown operation lifecycle status.", code="operation_status"
            )
        return MutationResult(
            status=status,
            prompt_id=raw.get("prompt_id"),
            operation_result=result,
            raw=raw,
        )

    async def submit(
        self,
        session: Session,
        text: str,
        *,
        operation_context: OperationContext | Mapping[str, Any],
        images: list[JsonObject] | None = None,
    ) -> MutationResult:
        context = _operation_dict(operation_context)
        if not isinstance(text, str):
            raise RuntimeRejected("Prompt text must be a string.", code="prompt_text")
        body: JsonObject = {"content": text, "operation_context": context}
        if images:
            body["images"] = images
        raw = await self._request_json(session, "POST", "/prompt", body=body)
        return self._mutation_result(raw, context)

    async def respond(
        self,
        session: Session,
        request_id: str,
        response: Mapping[str, Any],
        *,
        operation_context: OperationContext | Mapping[str, Any],
    ) -> MutationResult:
        try:
            uuid.UUID(request_id)
        except (ValueError, AttributeError) as exc:
            raise RuntimeRejected(
                "Invalid interrogative ID.", code="interrogative_id"
            ) from exc
        context = _operation_dict(operation_context)
        if (
            response.get("kind") not in RESPONSE_KINDS
            or "operation_context" in response
        ):
            raise RuntimeRejected(
                "Invalid interrogative response kind.", code="response_kind"
            )
        body = {**response, "operation_context": context}
        raw = await self._request_json(
            session,
            "POST",
            f"/interrogative/{quote(request_id, safe='')}/respond",
            body=body,
        )
        return self._mutation_result(raw, context)

    async def cancel(
        self,
        session: Session,
        turn_target: TurnTarget,
        *,
        operation_context: OperationContext | Mapping[str, Any],
    ) -> MutationResult:
        context = _operation_dict(operation_context)
        if type(turn_target.generation) is not int or turn_target.generation < 0:
            raise RuntimeRejected(
                "A specific turn generation is required.", code="turn_target"
            )
        body: JsonObject = {
            "generation": turn_target.generation,
            "operation_context": context,
        }
        if turn_target.prompt_id is not None:
            body["prompt_id"] = turn_target.prompt_id
        raw = await self._request_json(session, "POST", "/turn/cancel", body=body)
        return self._mutation_result(raw, context)

    async def has_attached_tui(self, session: Session) -> bool:
        """Read the native attachment lease without claiming or changing it."""
        result = await self._request_json(session, "GET", "/tui-attachment")
        active = result.get("active")
        if active is not None and not isinstance(active, dict):
            raise RuntimeIncompatible(
                "Invalid native TUI attachment state.", code="invalid_response"
            )
        return active is not None

    async def stop(self, session: Session, *, only_if_unattached: bool = False) -> None:
        """Request graceful shutdown, optionally guarded atomically by the daemon."""
        params = {"only_if_unattached": "true"} if only_if_unattached else None
        await self._request_json(session, "POST", "/terminate", params=params)

    async def events(
        self,
        session: Session,
        checkpoint: Snapshot | Mapping[str, str],
    ) -> AsyncIterator[RuntimeEvent]:
        """Replay from a signed snapshot anchor; caller deduplicates revisions.

        In 0.9.11 the SSE ID is a bare revision and is rejected as ``after``.
        ``Last-Event-ID`` does not advance ordered replay. Never replace the
        snapshot anchor with an event revision or manufacture a signed cursor.
        """
        if isinstance(checkpoint, Snapshot):
            if checkpoint.session_id != session.session_id:
                raise RuntimeRejected(
                    "Checkpoint belongs to another session.",
                    code="cursor_wrong_session",
                )
            epoch, anchor = checkpoint.epoch, checkpoint.cursor
        else:
            epoch = _string(checkpoint.get("epoch"), "checkpoint epoch")
            anchor = _string(checkpoint.get("cursor"), "checkpoint cursor")
        client = await self._client()
        token = read_credential(session.credential_file)
        timeout = aiohttp.ClientTimeout(
            total=None,
            connect=min(self.http_timeout, 30),
            sock_read=max(self.http_timeout * 2, 60),
        )
        try:
            async with client.get(
                self._base_url(session) + "/events",
                params={"after": anchor},
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "text/event-stream",
                },
                allow_redirects=False,
                timeout=timeout,
            ) as response:
                if response.status != 200:
                    content = await self._response_bytes(response)
                    try:
                        body = json.loads(content)
                    except ValueError:
                        body = None
                    self._raise_http(response.status, body, mutation=False)
                if response.content_type != "text/event-stream":
                    raise RuntimeIncompatible(
                        "Daemon did not return SSE.", code="event_content_type"
                    )
                async for envelope in iter_sse_json(
                    response.content.iter_chunked(8192),
                    max_event_bytes=self.max_event_bytes,
                ):
                    if envelope.get("session_id") != session.session_id:
                        raise RuntimeStateReset(
                            "Event belongs to another session.",
                            code="session_identity_mismatch",
                        )
                    record = _object(envelope.get("event"), "sync record")
                    revision = _string(record.get("revision"), "record revision")
                    payload = _object(record.get("record"), "sync payload")
                    kind = _string(payload.get("type"), "record kind")
                    yield RuntimeEvent(
                        session_id=session.session_id,
                        epoch=epoch,
                        cursor=revision,
                        kind=kind,
                        data=payload,
                        raw=envelope,
                        replay_anchor=anchor,
                    )
                    if kind == "reset_required" or (
                        kind == "epoch_started" and payload.get("epoch") != epoch
                    ):
                        raise RuntimeStateReset(
                            "The event stream requires a new snapshot.",
                            code="reset_required",
                        )
        except PolytokenError:
            raise
        except (aiohttp.ClientError, TimeoutError, OSError) as exc:
            raise RuntimeTransient(
                "The daemon event stream disconnected.",
                code="event_stream_disconnected",
            ) from exc
        raise RuntimeTransient(
            "The daemon event stream closed.", code="event_stream_closed"
        )
