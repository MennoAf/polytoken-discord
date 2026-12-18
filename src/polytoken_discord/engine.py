"""Durable project routing and snapshot reconciliation, independent of Discord."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from typing import Any

from .config import (
    SUPPORTED_CONTRACT_SERIES,
    ConfigurationError,
    Project,
    Settings,
    contract_series,
)
from .formatting import parse_answer, question_text, split_message
from .runtime_types import (
    OperationContext,
    PolytokenError,
    RuntimeAmbiguous,
    RuntimeIncompatible,
    RuntimeRejected,
    RuntimeStateReset,
    RuntimeTransient,
    Session,
    Snapshot,
)
from .storage import BusySession, Store

log = logging.getLogger(__name__)
Sender = Callable[[dict[str, Any]], Awaitable[int]]


def operation_context(snapshot: Snapshot, operation_id: str) -> OperationContext:
    if snapshot.operation_window is None:
        raise RuntimeRejected("The runtime has not provided an operation window.")
    return OperationContext(
        snapshot.epoch, snapshot.operation_window.token, operation_id
    )


def interaction_payload(question: Any) -> dict[str, Any]:
    preview = {
        "kind": question.kind,
        "display": question.display,
        "allowed_responses": list(question.allowed_responses),
        "persistence_choices": list(question.persistence_choices),
    }
    extension_context = getattr(question, "extension_context", None)
    if extension_context is None:
        extension_context = question.raw.get("preview", {}).get("extension_context")
    if extension_context is not None:
        preview["extension_context"] = extension_context
    return {
        "preview": preview,
        "detail": question.detail,
    }


def history_messages(local_session: dict, history: list[dict]) -> list[dict]:
    """Project public assistant blocks to stable, individually deliverable chunks."""
    messages = []
    for item in history:
        body = item.get("body", {})
        if body.get("type") != "assistant_message":
            continue
        identity = (
            f"{local_session['id']}:{item.get('lineage')}:{item.get('raw_index')}"
        )
        for index, block in enumerate(body.get("blocks", [])):
            if block.get("type") != "text":
                continue
            bounded = block.get("text", {})
            text = (
                bounded.get("text", "") if isinstance(bounded, dict) else str(bounded)
            )
            if isinstance(bounded, dict) and bounded.get("truncated"):
                text += "\n[Polytoken bounded this public text. The complete content is available in the local session.]"
            for chunk_index, content in enumerate(split_message(text)):
                messages.append(
                    {
                        "key": f"history:{identity}:{index}:{chunk_index}",
                        "channel_id": local_session["channel_id"],
                        "content": content,
                        "metadata": {
                            "session_id": local_session["id"],
                            "prompt_id": item.get("prompt_id"),
                        },
                    }
                )
    return messages


class Engine:
    """Coordinates accepted messages, native runtime sessions, and delivery."""

    def __init__(
        self,
        settings: Settings,
        store: Store,
        runtime: Any,
        sender: Sender,
        *,
        project_resolver: Callable[[str, str], Awaitable[Project]] | None = None,
    ) -> None:
        self.settings = settings
        self.store = store
        self.runtime = runtime
        self.sender = sender
        self.project_resolver = project_resolver
        self.connections: dict[str, Session] = {}
        self.snapshots: dict[str, Snapshot] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._connection_lock = asyncio.Lock()
        self._workers: dict[str, asyncio.Task] = {}
        self._tasks: list[asyncio.Task] = []
        self._last_used: dict[str, float] = {}
        # Session IDs with a possibly-live daemon but no adopted connection.
        # They occupy runtime.max_sessions slots until adopted or retired, so
        # a failed launch cannot hide a running daemon from the cap.
        self._reserved: dict[str, set[str]] = {}
        self._history: dict[str, list[dict]] = {}
        self._history_marks: dict[str, tuple] = {}
        self._catalogs: dict[str, Any] = {}
        self._stopping = False
        self.last_errors: dict[str, str] = {}

    def lock(self, session_id: str) -> asyncio.Lock:
        return self._locks.setdefault(session_id, asyncio.Lock())

    async def start(self) -> None:
        if self._tasks:
            return
        recovered = await self.store.recover_dispatching()
        if recovered:
            log.warning("%d interrupted submissions require reconciliation", recovered)
        self._tasks = [
            asyncio.create_task(self._manager(), name="session-manager"),
            asyncio.create_task(self._deliver(), name="discord-outbox"),
        ]

    async def close(self) -> None:
        self._stopping = True
        tasks = [*self._tasks, *self._workers.values()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        # Explicit ownership: only stop daemons this gateway adopted or created.
        for connection in list(self.connections.values()):
            with contextlib.suppress(PolytokenError, OSError, asyncio.TimeoutError):
                await self.runtime.stop(connection)
        await self.runtime.close()

    async def accept(
        self,
        message_id: int,
        channel_id: int,
        author_id: int,
        text: str,
        *,
        expected_session_id: str | None = None,
        expected_revision: int | None = None,
    ) -> bool:
        if await self.store.get_inbox(message_id):
            return False
        binding = await self.store.get_binding(channel_id)
        if not binding:
            raise ValueError(
                "This channel is not bound to a project. Use /pin to open a project's channel, or /bind to connect this channel."
            )
        if not text.strip():
            raise ValueError("Send text or an attachment.")
        if len(text) > self.settings.max_prompt_characters:
            raise ValueError("This message exceeds the configured prompt limit.")
        async with self.lock(binding["session_id"]):
            if await self.store.get_inbox(message_id):
                return False
            current = await self.store.get_binding(channel_id)
            if not current or current["revision"] != binding["revision"]:
                raise ValueError(
                    "The channel binding changed while accepting your message. Check /status and send it again."
                )
            if (
                expected_session_id is not None
                and current["session_id"] != expected_session_id
            ) or (
                expected_revision is not None
                and current["revision"] != expected_revision
            ):
                # The caller observed an earlier binding (for example before a
                # slow attachment download). Trust that observation, not two
                # fresh reads that can both land after a rotation or rebind.
                raise ValueError(
                    "The channel's conversation changed while your message was prepared. Check /status and send it again."
                )
            queued = await self.store.list_inbox(
                binding["session_id"], states=["queued"]
            )
            if len(queued) >= self.settings.max_queue_per_session:
                raise ValueError(
                    "This session's queue is full. Wait for work to finish or cancel it."
                )
            row = await self.store.enqueue(message_id, channel_id, author_id, text)
            return row is not None

    async def _manager(self) -> None:
        while not self._stopping:
            try:
                for row in await self.store.list_sessions():
                    sid = row["id"]
                    worker = self._workers.get(sid)
                    if worker is None or worker.done():
                        if worker and not worker.cancelled() and worker.exception():
                            log.error("Session worker failed: %s", worker.exception())
                        self._workers[sid] = asyncio.create_task(
                            self._session_loop(sid), name=f"session-{sid}"
                        )
            except Exception:
                log.exception("Session manager failed; retrying")
            await asyncio.sleep(1)

    async def _ensure_session(self, row: dict) -> Session:
        sid = row["id"]
        async with self._connection_lock:
            if sid in self.connections:
                self._last_used[sid] = time.monotonic()
                return self.connections[sid]
            if self.project_resolver is not None:
                try:
                    selected = await self.project_resolver(
                        row["project_key"], row["project_path"]
                    )
                except (ValueError, OSError) as exc:
                    raise RuntimeRejected(
                        f"Project is no longer available: {exc}",
                        code="project_unavailable",
                    ) from exc
                if str(selected.path) != row["project_path"]:
                    raise RuntimeRejected(
                        "The configured project path changed. Rebind the channel before continuing.",
                        code="project_path_changed",
                    )
            # This session's own uncertain identity is what this call adopts;
            # only reservations held by other sessions occupy slots here.
            reserved_elsewhere = len(self._reserved) - (
                1 if sid in self._reserved else 0
            )
            if (
                len(self.connections) + reserved_elsewhere
                >= self.settings.max_sessions
            ):
                raise BusySession(
                    "All runtime slots are occupied. Use /stop on an idle session or raise runtime.max_sessions. This project's work stays queued."
                )
            try:
                if row.get("upstream_id"):
                    connection = await self.runtime.resume(row["upstream_id"])
                else:
                    connection = await self.runtime.start(row["project_path"])
            except PolytokenError as exc:
                detail = exc.detail if isinstance(exc.detail, dict) else {}
                if not row.get("upstream_id"):
                    if detail.get("session_id"):
                        await self.store.set_runtime(sid, detail["session_id"], None)
                    elif isinstance(exc, RuntimeAmbiguous):
                        # An unknown launch identity must not create an unbounded
                        # series of orphan daemons on automatic retries.
                        queued = await self.store.list_inbox(sid, states=["queued"])
                        if queued:
                            await self.store.finish_inbox(
                                queued[0]["message_id"],
                                "uncertain",
                                {"launch_uncertain": True, "error": str(exc)},
                            )
                uncertain_id = detail.get("session_id") or (
                    row.get("upstream_id")
                    if isinstance(exc, RuntimeAmbiguous)
                    else None
                )
                if uncertain_id:
                    # A daemon with this identity may exist without an adopted
                    # connection. It occupies a slot until this session adopts
                    # it or retires the conversation.
                    self._reserved[sid] = {str(uncertain_id)}
                raise
            if str(connection.project_dir.resolve()) != row["project_path"]:
                # The launch succeeded but this session cannot adopt it. Stop
                # the daemon instead of leaving it outside slot accounting.
                with contextlib.suppress(PolytokenError, OSError, asyncio.TimeoutError):
                    await self.runtime.stop(connection, only_if_unattached=True)
                raise RuntimeRejected(
                    "Runtime session project path does not match the stored project."
                )
            self.connections[sid] = connection
            self._last_used[sid] = time.monotonic()
            self._reserved.pop(sid, None)
            await self.store.set_runtime(sid, connection.session_id, row.get("epoch"))
            return connection

    async def _session_loop(self, sid: str) -> None:
        while not self._stopping:
            try:
                row = await self.store.get_session(sid)
                work = await self.store.list_inbox(
                    sid, states=["queued", "dispatching", "accepted", "uncertain"]
                )
                if (
                    sid not in self.connections
                    and not work
                    and not await self.store.questions(sid)
                    and not await self.store.pending_selection(sid)
                ):
                    await asyncio.sleep(2)
                    continue
                async with self.lock(sid):
                    # A command can retire this conversation while the worker
                    # waits for its lock. Re-read before adopting any daemon.
                    row = await self.store.get_session(sid)
                    work = await self.store.list_inbox(
                        sid, states=["queued", "dispatching", "accepted", "uncertain"]
                    )
                    if (
                        sid not in self.connections
                        and not work
                        and not await self.store.questions(sid)
                        and not await self.store.pending_selection(sid)
                    ):
                        continue
                    if not row.get("upstream_id") and any(
                        (item.get("result") or {}).get("launch_uncertain")
                        for item in work
                    ):
                        raise BusySession(
                            "A launch returned no confirmed session ID. Inspect `polytoken sessions`, then use /recover to acknowledge or explicitly retry the blocked message."
                        )
                    connection = await self._ensure_session(row)
                    snapshot = await self._reconcile(row, connection)
                    uncertain = await self.store.list_inbox(sid, states=["uncertain"])
                    pending_selection = await self.store.pending_selection(sid)
                    if pending_selection:
                        await self.store.add_outbox(
                            f"selection-uncertain:{pending_selection['id']}",
                            row["channel_id"],
                            f"The {pending_selection['kind']} change to {pending_selection['target']} is not confirmed. Prompts are waiting. Check /model or /facet, then use /selection-recover to explicitly keep the observed state. No automatic switch retry will run.",
                        )
                    elif uncertain:
                        for item in uncertain:
                            await self.store.add_outbox(
                                f"uncertain:{item['message_id']}:{item['operation_id']}",
                                row["channel_id"],
                                f"Message {item['message_id']} has an uncertain delivery outcome. Check /status and the session, then use /recover to acknowledge it or explicitly retry. Later messages are waiting.",
                            )
                    elif (
                        not snapshot.busy
                        and not snapshot.pending_interrogatives
                        and not snapshot.raw.get("queue", {}).get("items")
                        and snapshot.raw.get("actions", {}).get(
                            "can_submit_prompt", True
                        )
                    ):
                        item = await self.store.next_queued(sid)
                        if item:
                            await self._dispatch(connection, snapshot, item)
                self.last_errors.pop(sid, None)
            except asyncio.CancelledError:
                raise
            except (PolytokenError, BusySession, OSError) as exc:
                self.last_errors[sid] = str(exc)
                log.warning("Session %s: %s", sid, exc)
                row = await self.store.get_session(sid)
                notice_key = hashlib.sha256(str(exc).encode()).hexdigest()[:16]
                await self.store.add_outbox(
                    f"runtime-error:{sid}:{notice_key}",
                    row["channel_id"],
                    f"Session unavailable: {exc}\nAccepted input is retained. Use /status for details.",
                )
                if isinstance(exc, RuntimeIncompatible):
                    # Never switch versions behind a running service.
                    await asyncio.sleep(15)
                elif isinstance(exc, (RuntimeRejected, RuntimeStateReset)) and getattr(
                    exc, "status", None
                ) in {401, 404}:
                    self.connections.pop(sid, None)
                elif isinstance(exc, RuntimeRejected) and exc.code in {
                    "credential_missing",
                    "credential_unavailable",
                    "session_not_running",
                }:
                    self.connections.pop(sid, None)
                elif isinstance(exc, RuntimeTransient) and exc.code in {
                    "daemon_connection",
                    "session_not_running",
                }:
                    # Resume the same persisted native ID on the next pass. A
                    # restart can change both its port and credential file.
                    self.connections.pop(sid, None)
            except Exception:
                self.last_errors[sid] = (
                    "Unexpected internal error; inspect the service log."
                )
                log.exception("Session worker %s failed", sid)
            await asyncio.sleep(2)

    async def _dispatch(
        self, connection: Session, snapshot: Snapshot, item: dict
    ) -> None:
        context = operation_context(snapshot, item["operation_id"])
        await self.store.begin_dispatch(item["message_id"], context.to_dict())
        try:
            result = await self.runtime.submit(
                connection, item["content"], operation_context=context
            )
        except RuntimeAmbiguous as exc:
            await self.store.finish_inbox(
                item["message_id"], "uncertain", {"error": str(exc)}
            )
        except PolytokenError as exc:
            state = (
                "uncertain"
                if exc.category in {"state_reset", "transient"}
                else "failed"
            )
            await self.store.finish_inbox(
                item["message_id"], state, {"error": str(exc)}
            )
            row = await self.store.get_session(item["session_id"])
            await self.store.add_outbox(
                f"submit-error:{item['message_id']}:{item['operation_id']}",
                row["channel_id"],
                f"Message {item['message_id']} was not confirmed: {exc}",
            )
        else:
            state = "accepted" if result.prompt_id else "uncertain"
            await self.store.finish_inbox(
                item["message_id"],
                state,
                {"prompt_id": result.prompt_id, "response": result.raw},
            )

    async def _reconcile(
        self, row: dict, connection: Session, *, force_history: bool = False
    ) -> Snapshot:
        snapshot = await self.runtime.snapshot(connection)
        sid = row["id"]
        await self._observe_selection(row, snapshot)
        total = snapshot.raw.get("history", {}).get("total_items")
        # Periodic refresh also detects rewrites that retain the same item count.
        mark = (snapshot.epoch, total, int(time.monotonic() // 15))
        history_error = None
        if force_history or self._history_marks.get(sid) != mark:
            try:
                self._history[sid] = await self.runtime.history(connection)
            except PolytokenError as exc:
                if not snapshot.pending_interrogatives:
                    raise
                # An independent history failure must never hide a pending
                # approval. Keep its typed state and retry history next poll.
                history_error = str(exc)
            else:
                self._history_marks[sid] = mark
        history = self._history.get(sid, [])
        messages = history_messages(row, history)
        if history_error:
            error_key = hashlib.sha256(history_error.encode()).hexdigest()[:16]
            messages.append(
                {
                    "key": f"history-unavailable:{sid}:{error_key}",
                    "channel_id": row["channel_id"],
                    "content": "Conversation history could not be refreshed. Pending agent questions are still shown and can be answered; history will be retried.",
                    "metadata": {"session_id": sid},
                }
            )
        questions = []
        for question in snapshot.pending_interrogatives:
            local_id = hashlib.sha256(f"{sid}:{question.id}".encode()).hexdigest()[:16]
            payload = interaction_payload(question)
            questions.append(
                {"id": local_id, "upstream_id": question.id, "payload": payload}
            )
            rendered = question_text(local_id, payload)
            revision = hashlib.sha256(rendered.encode()).hexdigest()[:16]
            for index, content in enumerate(split_message(rendered)):
                messages.append(
                    {
                        "key": f"question:{sid}:{question.id}:{revision}:{index}",
                        "channel_id": row["channel_id"],
                        "content": content,
                        "metadata": {"question_id": local_id, "session_id": sid},
                    }
                )
        current_prompt = (
            snapshot.turn.prompt_id if snapshot.busy and snapshot.turn else None
        )
        # A committed assistant response plus absence from the active turn and queue
        # establishes that the bridge may move on. Unknown outcomes remain visible.
        assistant_prompts = {
            item.get("prompt_id")
            for item in history
            if item.get("body", {}).get("type") == "assistant_message"
        }
        completed = [pid for pid in assistant_prompts if pid and pid != current_prompt]
        accepted = await self.store.list_inbox(sid, states=["accepted"])
        recorded_prompts = {
            item.get("prompt_id")
            for item in history
            if item.get("body", {}).get("type") == "user_message"
        }
        if not snapshot.busy and not snapshot.raw.get("queue", {}).get("items"):
            for item in accepted:
                result = item.get("result") or {}
                pid = result.get("prompt_id")
                if pid and (
                    pid in recorded_prompts or result.get("cancellation_requested")
                ):
                    completed.append(pid)
                    if pid not in assistant_prompts:
                        messages.append(
                            {
                                "key": f"turn-ended:{sid}:{pid}",
                                "channel_id": row["channel_id"],
                                "content": "The turn ended without a committed assistant reply. Check /status or attach locally to inspect the outcome.",
                                "metadata": {"prompt_id": pid},
                            }
                        )
        await self.store.reconcile_snapshot(
            sid,
            connection.session_id,
            snapshot.epoch,
            snapshot.cursor,
            snapshot.raw,
            messages=messages,
            questions=questions,
            completed_prompt_ids=completed,
        )
        self.snapshots[sid] = snapshot
        return snapshot

    @staticmethod
    def _selection_data(snapshot: Snapshot) -> dict:
        selections = getattr(snapshot, "selections", None)
        if selections is None:
            raise RuntimeIncompatible(
                "The runtime did not provide its active model and facet."
            )
        return asdict(selections)

    async def _observe_selection(self, row: dict, snapshot: Snapshot) -> bool:
        pending = await self.store.pending_selection(row["id"])
        if pending is None:
            return False
        current = self._selection_data(snapshot)
        matched = current[pending["kind"]] == pending["target"]
        if pending["kind"] == "model" and pending["effort"] is not None:
            matched = matched and current["effort"] == pending["effort"]
        if matched:
            await self.store.finish_selection(
                pending["id"], "confirmed", {"observed": current}
            )
            await self.store.add_outbox(
                f"selection-confirmed:{pending['id']}",
                row["channel_id"],
                f"Confirmed {pending['kind']}: {pending['target']}. The conversation continues in the same native session.",
            )
        return matched

    async def selection_info(self, channel_id: int) -> dict:
        row = await self._bound_session(channel_id)
        async with self.lock(row["id"]):
            connection = await self._ensure_session(row)
            snapshot = await self._reconcile(row, connection)
            catalog = await self.runtime.selection_catalog(connection)
            if catalog.epoch != snapshot.epoch:
                raise RuntimeStateReset(
                    "The session restarted while reading choices. Open the command again."
                )
            self._catalogs[row["id"]] = catalog
            return {
                "session_id": row["id"],
                "current": self._selection_data(snapshot),
                "catalog": catalog,
                "pending": await self.store.pending_selection(row["id"]),
                "can_switch": snapshot.can_switch_selection
                and not snapshot.pending_interrogatives,
            }

    async def cached_selection_choices(self, channel_id: int, kind: str) -> list:
        binding = await self.store.get_binding(channel_id, active_only=False)
        catalog = self._catalogs.get(binding["session_id"]) if binding else None
        if catalog is None and binding is not None:
            # Cold cache: autocomplete runs before any picker was opened.
            # Fetch once so typing gets real suggestions; never let a slow
            # or failing daemon break the autocomplete deadline.
            try:
                await self.selection_info(channel_id)
                catalog = self._catalogs.get(binding["session_id"])
            except Exception:
                # Suggestions are advisory; autocomplete must never fail the
                # interaction because the daemon is slow or broken.
                log.warning(
                    "Selection autocomplete could not fetch a catalog for %s",
                    binding["session_id"],
                )
                return []
        if catalog is None:
            return []
        return list(getattr(catalog, "models" if kind == "model" else "facets", ()))

    @staticmethod
    def _match_selection(options: Any, kind: str, name: str) -> str:
        """Resolve a typed selection name to its canonical catalog name.

        Matching is case-insensitive against catalog entries. A miss raises
        with the available names so free-typed input teaches the operator the
        canonical vocabulary instead of failing opaque.
        """
        wanted = name.strip().lower()
        for option in options:
            if option.name.lower() == wanted:
                return option.name
        preview = ", ".join(option.name for option in options[:8])
        more = " …" if len(options) > 8 else ""
        raise ValueError(
            f"Unknown {kind} {name!r}. Available {kind}s: {preview}{more}. "
            f"Run /{kind} with no arguments for the full picker."
        )

    async def change_selection(
        self,
        channel_id: int,
        kind: str,
        name: str,
        effort: str | None = None,
        *,
        expected_session_id: str | None = None,
    ) -> str:
        if (
            kind not in {"model", "facet"}
            or not isinstance(name, str)
            or not name.strip()
        ):
            raise ValueError("Choose a model or facet by its configured name.")
        row = await self._bound_session(channel_id)
        if expected_session_id is not None and row["id"] != expected_session_id:
            raise ValueError(
                "This channel changed conversations. Open the selection command again."
            )
        async with self.lock(row["id"]):
            current_binding = await self._bound_session(channel_id)
            if current_binding["id"] != row["id"]:
                raise ValueError(
                    "This channel changed conversations. Open the selection command again."
                )
            connection = await self._ensure_session(row)
            snapshot = await self._reconcile(row, connection)
            if await self.store.pending_selection(row["id"]):
                raise BusySession(
                    "An earlier switch is unresolved. Inspect /model or /facet, then use /selection-recover to keep the observed state."
                )
            if (
                snapshot.busy
                or snapshot.pending_interrogatives
                or not snapshot.can_switch_selection
            ):
                raise BusySession(
                    "Polytoken cannot switch selections now. Finish the current turn or answer its pending question first."
                )
            if await self.store.list_inbox(
                row["id"], states=["dispatching", "accepted", "uncertain"]
            ):
                raise BusySession(
                    "Resolve the current or uncertain prompt before switching selections."
                )
            catalog = await self.runtime.selection_catalog(connection)
            if catalog.epoch != snapshot.epoch:
                raise RuntimeStateReset(
                    "The session restarted while checking the selection. Open the command again."
                )
            options = catalog.models if kind == "model" else catalog.facets
            name = self._match_selection(options, kind, name)
            effort = (
                effort.strip().lower()
                if isinstance(effort, str) and effort.strip()
                else effort
            )
            current = self._selection_data(snapshot)
            if current[kind] == name and (
                kind != "model" or effort is None or current["effort"] == effort
            ):
                return f"Current {kind}: {name}. The native session is unchanged."
            change = await self.store.begin_selection(
                row["id"], kind, name, effort, current
            )
            try:
                if kind == "model":
                    await self.runtime.select_model(
                        connection, name, reasoning_effort=effort
                    )
                else:
                    await self.runtime.select_facet(connection, name)
            except RuntimeRejected as exc:
                await self.store.finish_selection(
                    change["id"], "rejected", {"error": str(exc)}
                )
                raise
            except PolytokenError:
                # These endpoints have no correlated operation context. Read
                # the result; never pretend a blind repeated POST is a replay.
                try:
                    observed = await self.runtime.snapshot(connection)
                    confirmed = await self._observe_selection(row, observed)
                    self.snapshots[row["id"]] = observed
                except PolytokenError:
                    confirmed = False
                if confirmed:
                    return f"Confirmed current {kind}: {name}, after reconnecting."
                raise RuntimeAmbiguous(
                    "The switch outcome is uncertain. New prompts are held. Inspect /model or /facet; /selection-recover explicitly accepts the observed current state."
                ) from None
            observed = await self.runtime.snapshot(connection)
            self.snapshots[row["id"]] = observed
            if not await self._observe_selection(row, observed):
                raise RuntimeAmbiguous(
                    "The daemon acknowledged the switch, but its current state does not confirm it yet. Prompts are held until reconciliation."
                )
            return (
                f"Confirmed {kind}: {name}. Continuing session {connection.session_id}."
            )

    async def recover_selection(self, channel_id: int) -> str:
        row = await self._bound_session(channel_id)
        async with self.lock(row["id"]):
            connection = await self._ensure_session(row)
            snapshot = await self.runtime.snapshot(connection)
            if (
                snapshot.busy
                or snapshot.pending_interrogatives
                or not snapshot.can_switch_selection
            ):
                raise BusySession(
                    "Wait until the native session is idle before acknowledging an uncertain switch."
                )
            current = self._selection_data(snapshot)
            self.snapshots[row["id"]] = snapshot
            pending = await self.store.pending_selection(row["id"])
            if pending:
                await self.store.finish_selection(
                    pending["id"],
                    "acknowledged",
                    {"operator_acknowledged": True, "observed": current},
                )
            return f"Keeping the observed model {current['model']} and facet {current['facet']}. No switch was resubmitted; queued prompts may continue."

    async def answer(self, channel_id: int, question_id: str, response: str) -> None:
        question = await self.store.get_question(question_id)
        if not question or question["status"] == "resolved":
            raise ValueError("That question is no longer pending.")
        row = await self.store.get_session(question["session_id"])
        if row["channel_id"] != channel_id:
            raise ValueError(
                "Answer this question in its own project channel or thread."
            )
        async with self.lock(row["id"]):
            question = await self.store.get_question(question_id)
            if not question or question["status"] == "resolved":
                raise ValueError("That question is no longer pending.")
            connection = await self._ensure_session(row)
            snapshot = await self._reconcile(row, connection)
            pending = next(
                (
                    q
                    for q in snapshot.pending_interrogatives
                    if q.id == question["upstream_id"]
                ),
                None,
            )
            if not pending:
                raise ValueError(
                    "The runtime has already resolved or withdrawn that question."
                )
            answer = parse_answer(interaction_payload(pending), response)
            if question["status"] == "answering" and question.get("operation_context"):
                if question.get("answer") != answer:
                    raise ValueError(
                        "An earlier answer has an uncertain outcome. Retry the identical answer or inspect the local session."
                    )
                context = question["operation_context"]
            else:
                context = operation_context(snapshot, str(uuid.uuid4())).to_dict()
                stored = await self.store.set_question_answer(
                    question_id, answer, context
                )
                context = stored["operation_context"]
            try:
                await self.runtime.respond(
                    connection, pending.id, answer, operation_context=context
                )
            except RuntimeRejected:
                await self.store.reject_question_answer(
                    question_id, context["operation"]
                )
                raise
            await self.store.resolve_question(question_id)

    @staticmethod
    def _require_idle(snapshot: Snapshot) -> None:
        if (
            snapshot.busy
            or snapshot.pending_interrogatives
            or snapshot.raw.get("queue", {}).get("items")
        ):
            raise BusySession(
                "The native session still has work or an unanswered question. Finish it before switching or stopping this conversation."
            )
        jobs = snapshot.raw.get("jobs", [])
        if any(
            job.get("status") not in {"completed", "failed", "cancelled"}
            for job in jobs
        ):
            raise BusySession(
                "The native session has a background job. Finish or stop that job locally before switching or stopping this conversation."
            )
        if not snapshot.raw.get("actions", {}).get("can_submit_prompt", True):
            raise BusySession(
                "The native session is not idle. Wait for its current operation to finish."
            )

    async def _retire_idle(self, row: dict) -> None:
        """Check durable input and fresh native state before releasing a slot."""
        sid = row["id"]
        if (
            await self.store.list_inbox(
                sid,
                states=["queued", "dispatching", "accepted", "uncertain", "failed"],
            )
            or await self.store.questions(sid)
            or await self.store.pending_selection(sid)
        ):
            raise BusySession(
                "Resolve queued or uncertain messages first. Use /cancel for the active turn and /recover for unresolved submissions."
            )
        connection = self.connections.get(sid)
        if connection is None and row.get("upstream_id"):
            try:
                connection = await self.runtime.discover(row["upstream_id"])
            except RuntimeTransient as exc:
                if exc.code != "session_not_running":
                    raise
        if connection:
            snapshot = await self.runtime.snapshot(connection)
            self._require_idle(snapshot)
            await self.runtime.stop(connection, only_if_unattached=True)
        self.connections.pop(sid, None)
        self._reserved.pop(sid, None)
        self.snapshots.pop(sid, None)
        self._history.pop(sid, None)
        self._history_marks.pop(sid, None)
        self._catalogs.pop(sid, None)

    async def pin(self, guild_id: int, channel_id: int, project: Project) -> dict:
        binding = await self.store.get_binding(channel_id, active_only=False)
        if binding is None:
            return await self.store.pin(
                guild_id, channel_id, project.name, str(project.path)
            )
        async with self.lock(binding["session_id"]):
            current = await self.store.get_binding(channel_id, active_only=False)
            if not current or current["session_id"] != binding["session_id"]:
                raise BusySession(
                    "This channel changed conversations while the command waited. Check /status and try again."
                )
            if binding["project_key"] != project.name or binding["project_path"] != str(
                project.path
            ):
                row = await self.store.get_session(binding["session_id"])
                await self._retire_idle(row)
            return await self.store.pin(
                guild_id, channel_id, project.name, str(project.path)
            )

    async def rotate(self, channel_id: int) -> dict:
        row = await self._bound_session(channel_id)
        async with self.lock(row["id"]):
            current = await self._bound_session(channel_id)
            if current["id"] != row["id"]:
                raise BusySession(
                    "This channel already changed conversations. Check /status before starting another."
                )
            await self._retire_idle(row)
            return await self.store.rotate_session(channel_id)

    async def status(self, channel_id: int) -> str:
        binding = await self.store.get_binding(channel_id, active_only=False)
        if not binding:
            return "This channel has no project binding. Use /pin to open a project channel, or /bind to connect this channel."
        row = await self.store.get_session(binding["session_id"])
        sid = row["id"]
        snapshot = self.snapshots.get(sid)
        inbox = await self.store.list_inbox(
            sid, states=["queued", "dispatching", "accepted", "uncertain"]
        )
        counts: dict[str, int] = {}
        for item in inbox:
            counts[item["state"]] = counts.get(item["state"], 0) + 1
        lines = [
            f"Project: {binding['project_key']}",
            f"Routing: {'pinned' if binding['active'] else 'unpinned'}",
            f"Session: {row.get('upstream_id') or 'starts on first message'}",
            f"State: {snapshot.turn.phase if snapshot and snapshot.turn else 'idle or stopped'}",
            f"Queue: {counts or 'empty'}",
        ]
        usage = ((snapshot.raw if snapshot else {}).get("context") or {}).get("usage") or {}
        used, limit = usage.get("used_tokens"), usage.get("limit_tokens")
        if isinstance(used, int) and isinstance(limit, int) and limit > 0:
            lines.append(
                f"Context: {used:,}/{limit:,} tokens ({used * 100 // limit}%)"
            )
        if await self.store.dead_outbox_rows(binding["channel_id"], limit=1):
            lines.append(
                "Undeliverable Discord output is parked. Use /queue and /redrive."
            )
        if row.get("upstream_id"):
            lines.append(f"Local attach: polytoken attach {row['upstream_id']}")
        daemon_versions = getattr(self.runtime, "detected_daemon_versions", {})
        upstream_id = row.get("upstream_id")
        runtime_version = (
            daemon_versions.get(upstream_id)
            if isinstance(daemon_versions, dict) and upstream_id
            else None
        ) or getattr(self.runtime, "detected_cli_version", None)
        if isinstance(runtime_version, str) and runtime_version:
            suffix = ""
            try:
                if contract_series(runtime_version) not in SUPPORTED_CONTRACT_SERIES:
                    suffix = " (unvalidated series; using protocol v1 capabilities)"
            except ConfigurationError:
                pass
            lines.append(f"Runtime: polytoken {runtime_version}{suffix}")
        if snapshot and getattr(snapshot, "selections", None):
            current = self._selection_data(snapshot)
            lines.append(
                f"Model: {current['model']} (effort: {current['effort'] or 'default'})"
            )
            lines.append(f"Facet: {current['facet']}")
        pending_selection = await self.store.pending_selection(sid)
        if pending_selection:
            lines.append(
                f"Unconfirmed selection: {pending_selection['kind']} → {pending_selection['target']}; prompts held"
            )
        for question in await self.store.questions(sid):
            lines.append(f"Pending question: {question['id']} ({question['status']})")
        if sid in self.last_errors:
            lines.append(f"Last error: {self.last_errors[sid]}")
        return "\n".join(lines)

    async def cancel(self, channel_id: int) -> str:
        row = await self._bound_session(channel_id)
        async with self.lock(row["id"]):
            connection = await self._ensure_session(row)
            snapshot = await self.runtime.snapshot(connection)
            if not snapshot.busy or snapshot.turn is None:
                return (
                    "There is no active turn to cancel. Queued messages remain queued."
                )
            context = operation_context(snapshot, str(uuid.uuid4()))
            await self.runtime.cancel(
                connection, snapshot.turn, operation_context=context
            )
            for item in await self.store.list_inbox(row["id"], states=["accepted"]):
                result = item.get("result") or {}
                if result.get("prompt_id") == snapshot.turn.prompt_id:
                    await self.store.finish_inbox(
                        item["message_id"],
                        "accepted",
                        {**result, "cancellation_requested": True},
                    )
            return "Cancellation requested for the current turn."

    async def stop(self, channel_id: int) -> str:
        row = await self._bound_session(channel_id)
        async with self.lock(row["id"]):
            await self._retire_idle(row)
            return "Session stopped; its history and project binding are retained."

    async def resume(self, channel_id: int) -> str:
        row = await self._bound_session(channel_id)
        async with self.lock(row["id"]):
            # A rotation or rebind can win the lock first. Re-read and adopt
            # only the conversation that is still current for this channel.
            current = await self._bound_session(channel_id)
            if current["id"] != row["id"]:
                raise BusySession(
                    "This channel already changed conversations. Check /status before resuming."
                )
            connection = await self._ensure_session(current)
            await self._reconcile(current, connection, force_history=True)
            return f"Session available: {connection.session_id}"

    async def compact(self, channel_id: int, guidance: str | None = None) -> str:
        row = await self._bound_session(channel_id)
        async with self.lock(row["id"]):
            connection = await self._ensure_session(row)
            snapshot = await self._reconcile(row, connection)
            actions = snapshot.raw.get("actions") or {}
            if (
                snapshot.busy
                or snapshot.pending_interrogatives
                or not actions.get("can_compact")
            ):
                raise BusySession(
                    "Polytoken cannot compact now. Finish the current turn or question first; the daemon only accepts compaction when it reports the session quiescent."
                )
            trimmed = guidance.strip()[:2000] if guidance and guidance.strip() else None
            started = await self.runtime.compact(connection, guidance=trimmed)
            return (
                f"Compaction queued ({started.compaction_id[:12]}…). Context usage drops as the daemon finishes; this conversation continues unchanged."
            )

    async def clear_context(self, channel_id: int) -> str:
        row = await self._bound_session(channel_id)
        async with self.lock(row["id"]):
            connection = await self._ensure_session(row)
            snapshot = await self._reconcile(row, connection)
            queue = (snapshot.raw.get("queue") or {}).get("items") or []
            if snapshot.busy or snapshot.pending_interrogatives or queue:
                raise BusySession(
                    "Polytoken cannot clear context now. Finish the current turn; queued messages must be unsent (or cancelled) first."
                )
            await self.runtime.clear_context(connection)
            self._history.pop(row["id"], None)
            self._history_marks.pop(row["id"], None)
            self.snapshots.pop(row["id"], None)
            return (
                "Context cleared. The session, binding, and queued work stay; earlier turns are gone from live context."
            )

    async def rewind(
        self,
        channel_id: int,
        to_message_index: int | None = None,
        to_prompt_id: str | None = None,
    ) -> str:
        if to_message_index is None and not to_prompt_id:
            raise ValueError("Give an index or a prompt id to rewind to.")
        row = await self._bound_session(channel_id)
        async with self.lock(row["id"]):
            connection = await self._ensure_session(row)
            snapshot = await self._reconcile(row, connection)
            if snapshot.busy or snapshot.pending_interrogatives:
                raise BusySession(
                    "Polytoken cannot rewind now. Finish the current turn or question first."
                )
            await self.runtime.rewind(
                connection,
                to_message_index=to_message_index,
                to_prompt_id=to_prompt_id,
            )
            self._history.pop(row["id"], None)
            self._history_marks.pop(row["id"], None)
            self.snapshots.pop(row["id"], None)
            target = (
                f"message index {to_message_index}"
                if to_message_index is not None
                else f"prompt {to_prompt_id}"
            )
            return f"Rewound to {target}. Discarded turns are gone from live context."

    async def jobs(self, channel_id: int) -> str:
        row = await self._bound_session(channel_id)
        async with self.lock(row["id"]):
            connection = await self._ensure_session(row)
            jobs = await self.runtime.jobs(connection)
        if not jobs:
            return "No background jobs."
        lines = []
        for job in jobs[:10]:
            handle = job.get("handle", "?")
            kind = job.get("kind", "?")
            status = job.get("status")
            status_text = (
                status.get("status", "?") if isinstance(status, dict) else str(status)
            )
            progress = job.get("subagent_progress") or job.get("tool_name") or ""
            lines.append(f"{handle} — {kind} — {status_text} — {progress}"[:150])
        if len(jobs) > 10:
            lines.append(f"…and {len(jobs) - 10} more.")
        lines.append("Peek, read, or cancel with /job handle:<handle> action:<choice>.")
        return "\n".join(lines)

    async def job(
        self, channel_id: int, handle: str, action: str
    ) -> str:
        row = await self._bound_session(channel_id)
        async with self.lock(row["id"]):
            connection = await self._ensure_session(row)
            if action == "peek":
                page = await self.runtime.job_output(connection, handle, limit=1500)
                content = str(page.get("content", ""))[-1500:]
                total = page.get("total")
                return (
                    f"Job {handle} output (showing the tail of {total} chars):\n{content}"
                    if content
                    else f"Job {handle} has no output yet."
                )
            if action == "result":
                result = await self.runtime.job_result(connection, handle)
                flag = "ERROR" if result.get("is_error") else "ok"
                content = str(result.get("content", ""))[:1500]
                return f"Job {handle} result ({flag}):\n{content}"
            if action == "cancel":
                await self.runtime.cancel_job(connection, handle)
                return f"Cancellation requested for job {handle}."
        raise ValueError("Action must be peek, result, or cancel.")

    async def subagent(self, channel_id: int, handle: str) -> str:
        row = await self._bound_session(channel_id)
        async with self.lock(row["id"]):
            connection = await self._ensure_session(row)
            history = await self.runtime.subagent_history(connection, handle)
        lines = []
        for message in history[-6:]:
            body = message.get("body", {}) if isinstance(message, dict) else {}
            for block in body.get("blocks", []):
                if block.get("type") == "text":
                    text = (block.get("text") or {}).get("text", "")
                    if text.strip():
                        lines.append(text[:300])
        return (
            "\n---\n".join(lines)
            or f"Subagent {handle} has no text history yet."
        )[:1900]

    async def unsend(self, channel_id: int) -> str:
        row = await self._bound_session(channel_id)
        async with self.lock(row["id"]):
            connection = await self._ensure_session(row)
            snapshot = await self._reconcile(row, connection)
            items = (snapshot.raw.get("queue") or {}).get("items") or []
            if not items:
                return "No queued messages to unsend."
            newest = items[-1]
            content = newest.get("content") if isinstance(newest, dict) else None
            if not isinstance(content, str):
                raise ValueError(
                    "The newest queued item could not be confirmed; inspect /queue first."
                )
            result = await self.runtime.unsend_newest_input(connection, content=content)
            remaining = result.get("items") or []
            preview = content[:80]
            return (
                f"Unsent: {preview!r}. {len(remaining)} message(s) remain queued."
            )

    async def set_title(self, channel_id: int, title: str) -> str:
        title = title.strip()
        if not title or len(title) > 100:
            raise ValueError("Titles are 1-100 characters.")
        row = await self._bound_session(channel_id)
        async with self.lock(row["id"]):
            connection = await self._ensure_session(row)
            result = await self.runtime.set_title(connection, title)
        applied = result.get("title_applied")
        note = "" if applied in (True, None) else " (queued; applies when the turn ends)"
        return f"Session title set to {result.get('title', title)!r}{note}."

    PERMISSION_MODES = ("standard", "bypass", "bypass_plus", "autonomous")

    async def permission_posture(self, channel_id: int) -> str:
        row = await self._bound_session(channel_id)
        async with self.lock(row["id"]):
            connection = await self._ensure_session(row)
            monitor = await self.runtime.permission_monitor(connection)
            autodrain = await self.runtime.notification_autodrain(connection)
            goal = await self.runtime.goal_status(connection)
            handoff = await self.runtime.adventurous_handoff(connection)
        monitor_state = monitor.get("monitor") or {}
        goal_state = goal.get("current_goal") or {}
        lines = [
            f"Permission mode: {monitor_state.get('type', 'unknown')}",
            f"Notification autodrain: {'on' if autodrain.get('enabled') else 'off'}",
        ]
        if goal_state:
            lines.append(
                f"Goal ({goal_state.get('lifecycle', '?')}): {str(goal_state.get('summary', ''))[:200]}"
            )
        else:
            lines.append("Goal: none")
        lines.append(
            f"Adventurous handoff: {'active' if handoff.get('enabled') else 'inactive'}"
        )
        lines.append(
            "Change the mode with /permissions mode:<choice> — increases ask for confirmation."
        )
        return "\n".join(lines)[:1900]

    async def set_permission_mode(self, channel_id: int, mode: str) -> str:
        if mode not in self.PERMISSION_MODES:
            raise ValueError(
                f"Mode must be one of: {', '.join(self.PERMISSION_MODES)}."
            )
        row = await self._bound_session(channel_id)
        async with self.lock(row["id"]):
            connection = await self._ensure_session(row)
            result = await self.runtime.set_permission_monitor(connection, mode=mode)
        monitor = result.get("monitor") or {}
        return f"Permission mode: {monitor.get('type', mode)}."

    async def set_autodrain(self, channel_id: int, enabled: bool) -> str:
        row = await self._bound_session(channel_id)
        async with self.lock(row["id"]):
            connection = await self._ensure_session(row)
            result = await self.runtime.set_notification_autodrain(
                connection, enabled=enabled
            )
        return f"Notification autodrain: {'on' if result.get('enabled') else 'off'}."

    async def goal(
        self, channel_id: int, action: str, summary: str | None = None
    ) -> str:
        if action not in {"status", "set", "pause", "resume", "clear"}:
            raise ValueError("Action must be status, set, pause, resume, or clear.")
        row = await self._bound_session(channel_id)
        async with self.lock(row["id"]):
            connection = await self._ensure_session(row)
            if action == "status":
                result = await self.runtime.goal_status(connection)
            elif action == "set":
                trimmed = (summary or "").strip()
                if not trimmed:
                    raise ValueError("Setting a goal requires a summary.")
                result = await self.runtime.set_goal(
                    connection, summary=trimmed[:500]
                )
            else:
                result = await self.runtime.goal_transition(connection, action)
        goal_state = result.get("current_goal") or {}
        if not goal_state:
            return "No goal is set for this session."
        return f"Goal ({goal_state.get('lifecycle', '?')}): {str(goal_state.get('summary', ''))[:300]}"

    async def _bound_session(self, channel_id: int) -> dict:
        binding = await self.store.get_binding(channel_id, active_only=False)
        if not binding:
            raise ValueError("This channel has no project binding.")
        return await self.store.get_session(binding["session_id"])

    async def recover(self, channel_id: int, message_id: int, action: str) -> str:
        item = await self.store.get_inbox(message_id)
        row = await self._bound_session(channel_id)
        if not item or item["session_id"] != row["id"]:
            raise ValueError("That message does not belong to the current session.")
        async with self.lock(row["id"]):
            current = await self._bound_session(channel_id)
            if current["id"] != row["id"]:
                raise BusySession(
                    "This channel changed conversations while the command waited. Check /status and the new conversation's /queue."
                )
            item = await self.store.get_inbox(message_id)
            if not item or item["session_id"] != current["id"]:
                raise ValueError("That message does not belong to the current session.")
            if item["state"] not in {"uncertain", "failed", "accepted", "queued"}:
                raise ValueError("That message does not need recovery.")
            if action == "retry":
                if item["state"] == "accepted":
                    raise ValueError(
                        "The runtime accepted that message. Inspect the session before acknowledging its outcome."
                    )
                await self.store.requeue_inbox(message_id)
                return "Explicit retry queued. Check external effects before retrying an uncertain task."
            if action == "acknowledge":
                await self.store.finish_inbox(
                    message_id, "completed", {"operator_acknowledged": True}
                )
                return (
                    "Recorded your acknowledgment; that prompt will not be resubmitted."
                )
            raise ValueError("Action must be acknowledge or retry.")

    @staticmethod
    def _permanent_send_failure(exc: Exception) -> bool:
        """Discord rejected the content or the destination, not the transport."""
        return getattr(exc, "status", None) in {400, 403, 404, 413}

    async def redrive(self, channel_id: int) -> int:
        """Operator-triggered requeue of dead-lettered output for a channel."""
        return await self.store.redrive_dead_outbox(channel_id)

    async def _deliver(self) -> None:
        while not self._stopping:
            try:
                for item in await self.store.pending_outbox():
                    try:
                        message_id = await self.sender(item)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        # A network acknowledgment can be lost after Discord accepted
                        # the send. Delivery is at-least-once, never falsely exactly-once.
                        if self._permanent_send_failure(exc):
                            # 400/403/404/413 will never succeed; retrying forever
                            # would starve the channel behind the ordering guard.
                            await self.store.dead_outbox(item["id"], repr(exc))
                        else:
                            delay = min(300, 2 ** min(item.get("attempts", 0) + 1, 8))
                            await self.store.retry_outbox(
                                item["id"], type(exc).__name__, delay
                            )
                    else:
                        await self.store.delivered_outbox(item["id"], message_id)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Outbox worker failed; pending output remains stored")
            await asyncio.sleep(0.5)
