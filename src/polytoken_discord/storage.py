"""Durable routing, execution receipts, and delivery for the Discord gateway.

Each write uses one SQLite transaction. Raw events are recorded before their
cursor advances; processing an event commits its outbox/question/buffer effects
with its processed marker. Network requests never belong inside these methods.
"""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import time
import uuid
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import aiosqlite


class StorageError(RuntimeError):
    """A storage operation would violate a durable-state invariant."""


class BindingNotFound(StorageError):
    """The channel does not have an active project binding."""


class BusySession(StorageError):
    """The session has unfinished work that must first be resolved."""


_INBOX_STATES = frozenset(
    {"queued", "dispatching", "accepted", "completed", "failed", "uncertain"}
)
_JSON_FIELDS = frozenset(
    {
        "snapshot",
        "operation_context",
        "result",
        "metadata",
        "raw",
        "payload",
        "answer",
        "previous_selection",
        "attachments",
    }
)
_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    project_key TEXT NOT NULL,
    project_path TEXT NOT NULL,
    channel_id INTEGER NOT NULL,
    upstream_id TEXT,
    epoch TEXT NOT NULL DEFAULT '',
    cursor TEXT,
    snapshot TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS bindings (
    channel_id INTEGER PRIMARY KEY,
    guild_id INTEGER NOT NULL,
    project_key TEXT NOT NULL,
    project_path TEXT NOT NULL,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    active INTEGER NOT NULL CHECK (active IN (0, 1)),
    revision INTEGER NOT NULL CHECK (revision > 0)
);
CREATE TABLE IF NOT EXISTS inbox (
    message_id INTEGER PRIMARY KEY,
    channel_id INTEGER NOT NULL,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    binding_revision INTEGER NOT NULL,
    author_id INTEGER NOT NULL,
    content TEXT NOT NULL,
    state TEXT NOT NULL CHECK (
        state IN ('queued', 'dispatching', 'accepted', 'completed', 'failed', 'uncertain')
    ),
    operation_id TEXT NOT NULL UNIQUE,
    operation_context TEXT,
    result TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS inbox_session_state ON inbox(session_id, state, message_id);
CREATE TABLE IF NOT EXISTS inbox_attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id INTEGER NOT NULL REFERENCES inbox(message_id),
    operation_id TEXT NOT NULL UNIQUE,
    operation_context TEXT,
    result TEXT,
    state TEXT NOT NULL,
    recorded_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS inbox_attempts_message ON inbox_attempts(message_id, id);
CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT NOT NULL UNIQUE,
    channel_id INTEGER NOT NULL,
    content TEXT NOT NULL,
    metadata TEXT NOT NULL DEFAULT '{}',
    attachments TEXT,
    state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending', 'delivered', 'dead')),
    discord_message_id INTEGER,
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt REAL NOT NULL DEFAULT 0,
    last_error TEXT,
    created_at REAL NOT NULL,
    delivered_at REAL
);
CREATE INDEX IF NOT EXISTS outbox_pending ON outbox(state, channel_id, id);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    epoch TEXT NOT NULL,
    cursor TEXT NOT NULL,
    raw TEXT NOT NULL,
    processed INTEGER NOT NULL DEFAULT 0 CHECK (processed IN (0, 1)),
    created_at REAL NOT NULL,
    UNIQUE(session_id, epoch, cursor)
);
CREATE INDEX IF NOT EXISTS events_pending ON events(processed, id);
CREATE TABLE IF NOT EXISTS questions (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    upstream_id TEXT NOT NULL,
    payload TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (
        status IN ('pending', 'answering', 'resolved')
    ),
    answer TEXT,
    operation_context TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE(session_id, upstream_id)
);
CREATE INDEX IF NOT EXISTS questions_pending ON questions(session_id, status);
CREATE TABLE IF NOT EXISTS selection_changes (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    kind TEXT NOT NULL CHECK (kind IN ('model', 'facet')),
    target TEXT NOT NULL,
    effort TEXT,
    previous_selection TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (
        status IN ('pending', 'confirmed', 'rejected', 'acknowledged')
    ),
    result TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS one_pending_selection
ON selection_changes(session_id) WHERE status = 'pending';
CREATE TABLE IF NOT EXISTS project_channels (
    guild_id INTEGER NOT NULL,
    project_path TEXT NOT NULL,
    channel_id INTEGER NOT NULL UNIQUE,
    PRIMARY KEY (guild_id, project_path)
);
CREATE TABLE IF NOT EXISTS session_buffers (
    session_id TEXT NOT NULL REFERENCES sessions(id),
    block_id TEXT NOT NULL,
    text TEXT NOT NULL,
    PRIMARY KEY(session_id, block_id)
);
"""


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _row(value: aiosqlite.Row | None) -> dict[str, Any] | None:
    if value is None:
        return None
    result = dict(value)
    for key in _JSON_FIELDS.intersection(result):
        if result[key] is not None:
            result[key] = json.loads(result[key])
    for key in ("active", "processed"):
        if key in result:
            result[key] = bool(result[key])
    return result


def _chunks(text: str, limit: int = 1900) -> Iterable[str]:
    """Split without losing characters; also respect UTF-16 length limits."""
    chunk: list[str] = []
    size = 0
    for char in text:
        width = 2 if ord(char) > 0xFFFF else 1
        if size + width > limit:
            yield "".join(chunk)
            chunk, size = [], 0
        chunk.append(char)
        size += width
    if chunk:
        yield "".join(chunk)


def sanitize_filename(name: str) -> str:
    """Normalize a supplied filename the same way inbound uploads are."""
    return re.sub(r"[^A-Za-z0-9._-]", "_", Path(name).name)[:120] or "file"


def stage_outbound_files(
    attachment_directory: Path,
    scope: str,
    key: str,
    sources: Iterable[Path],
    *,
    limit_bytes: int | None = None,
) -> list[dict]:
    """Copy source files into the bridge-managed outbound staging area.

    Outbound layout: <attachment_directory>/<scope>/out/<key>/<sanitized-name>,
    where scope is the bridge session id (or a channel-<id> fallback when the
    sender has no session). This sits beside the inbound per-session layout so
    one attachment_directory holds both directions. The bridge owns the staged
    copies for the whole outbox lifecycle: retries re-read the same bytes,
    send_outbox deletes them only after the message is delivered, and a source
    file that changes or disappears mid-queue cannot corrupt a pending send.

    When limit_bytes is given, per-file and total sizes are validated before
    anything is copied. Returns one {"path", "filename"} entry per source for
    the outbox row's attachments column.
    """
    resolved = [Path(source).expanduser().resolve() for source in sources]
    if limit_bytes is not None:
        total = 0
        for source in resolved:
            if not source.is_file():
                raise ValueError(f"Cannot stage a missing file: {source}")
            size = source.stat().st_size
            if size > limit_bytes:
                raise ValueError(
                    f"File exceeds the configured attachment limit: {source.name}"
                )
            total += size
            if total > limit_bytes:
                raise ValueError(
                    "Files exceed the configured total attachment limit."
                )
    directory = attachment_directory / scope / "out" / key
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    staged: list[dict] = []
    used: set[str] = set()
    for source in resolved:
        base = sanitize_filename(source.name)
        stem, suffix = Path(base).stem, Path(base).suffix
        name, counter = base, 1
        while name in used:
            name = f"{stem}-{counter}{suffix}"
            counter += 1
        used.add(name)
        destination = directory / name
        shutil.copyfile(source, destination)
        destination.chmod(0o600)
        staged.append({"path": str(destination), "filename": name})
    return staged


class Store:
    """A serialized asynchronous connection to the gateway's SQLite database."""

    def __init__(self, connection: aiosqlite.Connection) -> None:
        self._connection = connection
        self._lock = asyncio.Lock()
        self._closed = False

    @classmethod
    async def open(cls, path: str | Path) -> Store:
        database = str(path)
        if database != ":memory:":
            Path(database).parent.mkdir(parents=True, exist_ok=True)
        connection = await aiosqlite.connect(database, isolation_level=None)
        connection.row_factory = aiosqlite.Row
        try:
            await connection.execute("PRAGMA foreign_keys = ON")
            await connection.execute("PRAGMA busy_timeout = 5000")
            await connection.execute("PRAGMA journal_mode = WAL")
            await connection.execute("PRAGMA synchronous = FULL")
            await connection.executescript(_SCHEMA)
            # Databases created before outbound attachments existed lack the
            # column; add it in place instead of requiring a state reset.
            async with connection.execute("PRAGMA table_info(outbox)") as cursor:
                columns = {row["name"] for row in await cursor.fetchall()}
            if "attachments" not in columns:
                await connection.execute(
                    "ALTER TABLE outbox ADD COLUMN attachments TEXT"
                )
        except BaseException:
            await connection.close()
            raise
        return cls(connection)

    async def close(self) -> None:
        async with self._lock:
            if not self._closed:
                await self._connection.close()
                self._closed = True

    @asynccontextmanager
    async def _transaction(self) -> AsyncIterator[None]:
        async with self._lock:
            try:
                await self._connection.execute("BEGIN IMMEDIATE")
                yield
                await self._connection.commit()
            except BaseException:
                await self._connection.rollback()
                raise

    async def _one(self, sql: str, parameters: Iterable[Any] = ()) -> dict | None:
        async with self._connection.execute(sql, tuple(parameters)) as cursor:
            return _row(await cursor.fetchone())

    async def _all(self, sql: str, parameters: Iterable[Any] = ()) -> list[dict]:
        async with self._connection.execute(sql, tuple(parameters)) as cursor:
            return [_row(item) for item in await cursor.fetchall()]  # type: ignore[misc]

    async def _require_session(self, session_id: str) -> dict:
        session = await self._one("SELECT * FROM sessions WHERE id = ?", (session_id,))
        if session is None:
            raise StorageError(f"Unknown session: {session_id}")
        return session

    async def _has_open_work(self, session_id: str) -> bool:
        inbox = await self._one(
            "SELECT 1 FROM inbox WHERE session_id = ? "
            "AND state IN ('queued', 'dispatching', 'accepted', 'uncertain') LIMIT 1",
            (session_id,),
        )
        question = await self._one(
            "SELECT 1 FROM questions WHERE session_id = ? "
            "AND status != 'resolved' LIMIT 1",
            (session_id,),
        )
        selection = await self._one(
            "SELECT 1 FROM selection_changes WHERE session_id = ? "
            "AND status = 'pending' LIMIT 1",
            (session_id,),
        )
        return inbox is not None or question is not None or selection is not None

    async def _new_session(
        self, channel_id: int, project_key: str, project_path: str
    ) -> str:
        session_id = str(uuid.uuid4())
        now = time.time()
        await self._connection.execute(
            "INSERT INTO sessions "
            "(id, project_key, project_path, channel_id, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (session_id, project_key, project_path, channel_id, now, now),
        )
        return session_id

    async def pin(
        self, guild_id: int, channel_id: int, project_key: str, project_path: str
    ) -> dict:
        project_path = str(project_path)
        async with self._transaction():
            old = await self._one(
                "SELECT * FROM bindings WHERE channel_id = ?", (channel_id,)
            )
            if old is not None and old["guild_id"] != guild_id:
                raise StorageError("A channel cannot change guilds")
            same_project = bool(
                old
                and old["project_key"] == project_key
                and old["project_path"] == project_path
            )
            if same_project and old["active"]:
                return old
            if (
                old
                and not same_project
                and await self._has_open_work(old["session_id"])
            ):
                raise BusySession(
                    "Finish or resolve this channel's work before rebinding"
                )
            session_id = (
                old["session_id"]
                if same_project
                else await self._new_session(channel_id, project_key, project_path)
            )
            revision = old["revision"] + 1 if old else 1
            await self._connection.execute(
                "INSERT INTO bindings "
                "(channel_id, guild_id, project_key, project_path, session_id, active, revision) "
                "VALUES (?, ?, ?, ?, ?, 1, ?) "
                "ON CONFLICT(channel_id) DO UPDATE SET "
                "guild_id = excluded.guild_id, project_key = excluded.project_key, "
                "project_path = excluded.project_path, session_id = excluded.session_id, "
                "active = 1, revision = excluded.revision",
                (channel_id, guild_id, project_key, project_path, session_id, revision),
            )
            return await self._one(
                "SELECT * FROM bindings WHERE channel_id = ?", (channel_id,)
            )

    async def unpin(self, channel_id: int) -> dict | None:
        async with self._transaction():
            await self._connection.execute(
                "UPDATE bindings SET active = 0, revision = revision + 1 "
                "WHERE channel_id = ? AND active = 1",
                (channel_id,),
            )
            return await self._one(
                "SELECT * FROM bindings WHERE channel_id = ?", (channel_id,)
            )

    async def get_binding(
        self, channel_id: int, active_only: bool = True
    ) -> dict | None:
        async with self._lock:
            return await self._one(
                "SELECT * FROM bindings WHERE channel_id = ?"
                + (" AND active = 1" if active_only else ""),
                (channel_id,),
            )

    async def list_bindings(self, active_only: bool = True) -> list[dict]:
        async with self._lock:
            return await self._all(
                "SELECT * FROM bindings"
                + (" WHERE active = 1" if active_only else "")
                + " ORDER BY channel_id"
            )

    async def get_session(self, session_id: str) -> dict | None:
        async with self._lock:
            return await self._one("SELECT * FROM sessions WHERE id = ?", (session_id,))

    async def list_sessions(self) -> list[dict]:
        async with self._lock:
            return await self._all("SELECT * FROM sessions ORDER BY created_at, id")

    async def latest_session(self) -> dict | None:
        """The most recently updated session, for callers targeting "the current one"."""
        async with self._lock:
            return await self._one(
                "SELECT * FROM sessions ORDER BY updated_at DESC, id LIMIT 1"
            )

    async def rotate_session(self, channel_id: int) -> dict:
        """Create a fresh local session; preserve the previous session and work."""
        async with self._transaction():
            binding = await self._one(
                "SELECT * FROM bindings WHERE channel_id = ? AND active = 1",
                (channel_id,),
            )
            if binding is None:
                raise BindingNotFound(f"Channel {channel_id} is not pinned")
            if await self._has_open_work(binding["session_id"]):
                raise BusySession(
                    "Finish or resolve pending work before starting a new session"
                )
            session_id = await self._new_session(
                channel_id, binding["project_key"], binding["project_path"]
            )
            await self._connection.execute(
                "UPDATE bindings SET session_id = ?, revision = revision + 1 "
                "WHERE channel_id = ?",
                (session_id, channel_id),
            )
            return await self._one("SELECT * FROM sessions WHERE id = ?", (session_id,))

    async def set_runtime(
        self,
        session_id: str,
        upstream_id: str | None,
        epoch: str,
        cursor: str | None = None,
        snapshot: Any = None,
    ) -> dict:
        """Set opaque upstream identifiers; a new epoch resets an omitted cursor."""
        epoch = str(epoch)
        async with self._transaction():
            old = await self._require_session(session_id)
            new_epoch = epoch != old["epoch"]
            next_cursor = (
                str(cursor)
                if cursor is not None
                else (None if new_epoch else old["cursor"])
            )
            next_snapshot = (
                snapshot
                if snapshot is not None
                else ({} if new_epoch else old["snapshot"])
            )
            await self._connection.execute(
                "UPDATE sessions SET upstream_id = ?, epoch = ?, cursor = ?, "
                "snapshot = ?, updated_at = ? WHERE id = ?",
                (
                    upstream_id,
                    epoch,
                    next_cursor,
                    _json(next_snapshot),
                    time.time(),
                    session_id,
                ),
            )
            return await self._require_session(session_id)

    async def enqueue(
        self, message_id: int, channel_id: int, author_id: int, content: str
    ) -> dict | None:
        """Atomically freeze routing; return None for duplicates or unpinned channels."""
        async with self._transaction():
            if await self._one(
                "SELECT 1 FROM inbox WHERE message_id = ?", (message_id,)
            ):
                return None
            binding = await self._one(
                "SELECT * FROM bindings WHERE channel_id = ? AND active = 1",
                (channel_id,),
            )
            if binding is None:
                return None
            now = time.time()
            await self._connection.execute(
                "INSERT INTO inbox (message_id, channel_id, session_id, binding_revision, "
                "author_id, content, state, operation_id, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?)",
                (
                    message_id,
                    channel_id,
                    binding["session_id"],
                    binding["revision"],
                    author_id,
                    content,
                    str(uuid.uuid4()),
                    now,
                    now,
                ),
            )
            return await self._one(
                "SELECT * FROM inbox WHERE message_id = ?", (message_id,)
            )

    async def next_queued(self, session_id: str) -> dict | None:
        """Return the next prompt only when no active or uncertain turn blocks it."""
        async with self._lock:
            blocker = await self._one(
                "SELECT 1 FROM inbox WHERE session_id = ? "
                "AND state IN ('dispatching', 'accepted', 'uncertain') LIMIT 1",
                (session_id,),
            )
            question = await self._one(
                "SELECT 1 FROM questions WHERE session_id = ? "
                "AND status != 'resolved' LIMIT 1",
                (session_id,),
            )
            if blocker or question:
                return None
            return await self._one(
                "SELECT * FROM inbox WHERE session_id = ? AND state = 'queued' "
                "ORDER BY created_at, message_id LIMIT 1",
                (session_id,),
            )

    async def begin_dispatch(self, message_id: int, operation_context: Any) -> dict:
        async with self._transaction():
            item = await self._one(
                "SELECT * FROM inbox WHERE message_id = ?", (message_id,)
            )
            if item is None or item["state"] != "queued":
                raise StorageError("Only a queued inbox item can begin dispatch")
            blocker = await self._one(
                "SELECT 1 FROM inbox WHERE session_id = ? "
                "AND state IN ('dispatching', 'accepted', 'uncertain') LIMIT 1",
                (item["session_id"],),
            )
            question = await self._one(
                "SELECT 1 FROM questions WHERE session_id = ? "
                "AND status != 'resolved' LIMIT 1",
                (item["session_id"],),
            )
            if blocker or question:
                raise BusySession("This session already has an active turn or question")
            first = await self._one(
                "SELECT message_id FROM inbox WHERE session_id = ? AND state = 'queued' "
                "ORDER BY created_at, message_id LIMIT 1",
                (item["session_id"],),
            )
            if first["message_id"] != message_id:
                raise BusySession("An earlier queued message must run first")
            await self._connection.execute(
                "UPDATE inbox SET state = 'dispatching', operation_context = ?, updated_at = ? "
                "WHERE message_id = ?",
                (_json(operation_context), time.time(), message_id),
            )
            return await self._one(
                "SELECT * FROM inbox WHERE message_id = ?", (message_id,)
            )

    async def finish_inbox(
        self, message_id: int, state: str, result: Any = None
    ) -> dict:
        if state not in _INBOX_STATES:
            raise ValueError(f"Unknown inbox state: {state}")
        async with self._transaction():
            item = await self._one(
                "SELECT * FROM inbox WHERE message_id = ?", (message_id,)
            )
            if item is None:
                raise StorageError(f"Unknown inbox message: {message_id}")
            # A completion event can beat the HTTP acceptance response. Never
            # let that late response put an already completed turn back in flight.
            if item["state"] == "completed" and state != "completed":
                return item
            if item["state"] == "failed" and state not in {
                "failed",
                "queued",
                "completed",
            }:
                return item
            await self._connection.execute(
                "UPDATE inbox SET state = ?, result = COALESCE(?, result), updated_at = ? "
                "WHERE message_id = ?",
                (
                    state,
                    _json(result) if result is not None else None,
                    time.time(),
                    message_id,
                ),
            )
            return await self._one(
                "SELECT * FROM inbox WHERE message_id = ?", (message_id,)
            )

    async def recover_dispatching(self) -> int:
        """Fence ambiguous interrupted submissions instead of sending them again."""
        async with self._transaction():
            cursor = await self._connection.execute(
                "UPDATE inbox SET state = 'uncertain', updated_at = ? WHERE state = 'dispatching'",
                (time.time(),),
            )
            return cursor.rowcount

    async def list_inbox(
        self, session_id: str, states: Iterable[str] | None = None
    ) -> list[dict]:
        parameters: list[Any] = [session_id]
        condition = ""
        if states is not None:
            selected = [states] if isinstance(states, str) else list(states)
            if not selected:
                return []
            if not set(selected) <= _INBOX_STATES:
                raise ValueError("Unknown inbox state filter")
            condition = " AND state IN (" + ",".join("?" for _ in selected) + ")"
            parameters.extend(selected)
        async with self._lock:
            return await self._all(
                "SELECT * FROM inbox WHERE session_id = ?"
                + condition
                + " ORDER BY created_at, message_id",
                parameters,
            )

    async def get_inbox(self, message_id: int) -> dict | None:
        async with self._lock:
            return await self._one(
                "SELECT * FROM inbox WHERE message_id = ?", (message_id,)
            )

    async def requeue_inbox(self, message_id: int) -> dict:
        """Archive an unsuccessful attempt and explicitly request a new execution.

        This method is for an operator-authorized retry, never automatic
        reconciliation. In particular an uncertain prior attempt may have run.
        """
        async with self._transaction():
            item = await self._one(
                "SELECT * FROM inbox WHERE message_id = ?", (message_id,)
            )
            if item is None:
                raise StorageError(f"Unknown inbox message: {message_id}")
            if item["state"] == "queued":
                return item
            if item["state"] not in {"failed", "uncertain"}:
                raise StorageError(
                    "Only failed or uncertain submissions can be explicitly retried"
                )
            now = time.time()
            await self._connection.execute(
                "INSERT INTO inbox_attempts "
                "(message_id, operation_id, operation_context, result, state, recorded_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    message_id,
                    item["operation_id"],
                    _json(item["operation_context"])
                    if item["operation_context"] is not None
                    else None,
                    _json(item["result"]) if item["result"] is not None else None,
                    item["state"],
                    now,
                ),
            )
            await self._connection.execute(
                "UPDATE inbox SET state = 'queued', operation_id = ?, "
                "operation_context = NULL, result = NULL, updated_at = ? WHERE message_id = ?",
                (str(uuid.uuid4()), now, message_id),
            )
            return await self._one(
                "SELECT * FROM inbox WHERE message_id = ?", (message_id,)
            )

    async def list_inbox_attempts(self, message_id: int) -> list[dict]:
        async with self._lock:
            return await self._all(
                "SELECT * FROM inbox_attempts WHERE message_id = ? ORDER BY id",
                (message_id,),
            )

    async def _insert_outbox(
        self,
        key: str,
        channel_id: int,
        content: str,
        metadata: Any = None,
        attachments: Any = None,
    ) -> dict:
        metadata = {} if metadata is None else metadata
        existing = await self._one("SELECT * FROM outbox WHERE key = ?", (key,))
        if existing is not None:
            if (
                existing["channel_id"],
                existing["content"],
                existing["metadata"],
                existing["attachments"],
            ) != (channel_id, content, metadata, attachments):
                raise StorageError(f"Outbox key reused with different content: {key}")
            return existing
        await self._connection.execute(
            "INSERT INTO outbox (key, channel_id, content, metadata, attachments, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                key,
                channel_id,
                content,
                _json(metadata),
                None if attachments is None else _json(attachments),
                time.time(),
            ),
        )
        return await self._one("SELECT * FROM outbox WHERE key = ?", (key,))

    async def add_outbox(
        self,
        key: str,
        channel_id: int,
        content: str,
        metadata: Any = None,
        attachments: Any = None,
    ) -> dict:
        async with self._transaction():
            return await self._insert_outbox(
                key, channel_id, content, metadata, attachments
            )

    async def pending_outbox(
        self, limit: int = 50, now: float | None = None
    ) -> list[dict]:
        """Return the first due item per channel, preserving order through retries."""
        if limit < 1:
            return []
        async with self._lock:
            return await self._all(
                "SELECT o.* FROM outbox AS o WHERE o.state = 'pending' "
                "AND o.next_attempt <= ? AND NOT EXISTS ("
                "SELECT 1 FROM outbox AS earlier WHERE earlier.channel_id = o.channel_id "
                "AND earlier.state = 'pending' AND earlier.id < o.id) "
                "ORDER BY o.id LIMIT ?",
                (time.time() if now is None else now, limit),
            )

    async def delivered_outbox(self, outbox_id: int, discord_message_id: int) -> None:
        async with self._transaction():
            await self._connection.execute(
                "UPDATE outbox SET state = 'delivered', discord_message_id = ?, "
                "attempts = attempts + 1, last_error = NULL, delivered_at = ? "
                "WHERE id = ? AND state = 'pending'",
                (discord_message_id, time.time(), outbox_id),
            )

    async def retry_outbox(self, outbox_id: int, error: str, delay: float) -> None:
        if delay < 0:
            raise ValueError("Retry delay cannot be negative")
        async with self._transaction():
            await self._connection.execute(
                "UPDATE outbox SET attempts = attempts + 1, next_attempt = ?, last_error = ? "
                "WHERE id = ? AND state = 'pending'",
                (time.time() + delay, str(error), outbox_id),
            )

    async def dead_outbox(self, outbox_id: int, error: str) -> None:
        """Park a permanently undeliverable item instead of retrying forever."""
        async with self._transaction():
            await self._connection.execute(
                "UPDATE outbox SET state = 'dead', attempts = attempts + 1, "
                "next_attempt = 0, last_error = ? WHERE id = ? AND state = 'pending'",
                (str(error), outbox_id),
            )

    async def dead_outbox_rows(self, channel_id: int, limit: int = 50) -> list[dict]:
        async with self._lock:
            return await self._all(
                "SELECT id, key, channel_id, last_error, attempts FROM outbox "
                "WHERE channel_id = ? AND state = 'dead' ORDER BY id LIMIT ?",
                (channel_id, limit),
            )

    async def outbox_rows(self, channel_id: int, limit: int = 100) -> list[dict]:
        """Every outbox row for a channel, including delivered and dead items.

        pending_outbox intentionally returns one due item per channel; callers
        that need the full delivery ledger use this instead.
        """
        async with self._lock:
            return await self._all(
                "SELECT * FROM outbox WHERE channel_id = ? ORDER BY id LIMIT ?",
                (channel_id, limit),
            )

    async def redrive_dead_outbox(self, channel_id: int) -> int:
        """Requeue dead-lettered output for a channel after operator action."""
        async with self._transaction():
            cursor = await self._connection.execute(
                "UPDATE outbox SET state = 'pending', next_attempt = 0, last_error = NULL "
                "WHERE channel_id = ? AND state = 'dead'",
                (channel_id,),
            )
            return cursor.rowcount

    async def persist_event(
        self, session_id: str, epoch: str, cursor: str, raw: Any
    ) -> dict:
        """Store raw data before advancing the opaque resume cursor atomically."""
        epoch, cursor = str(epoch), str(cursor)
        async with self._transaction():
            session = await self._require_session(session_id)
            if session["epoch"] != epoch:
                raise StorageError(
                    "A stale event stream cannot advance this session's cursor"
                )
            existing = await self._one(
                "SELECT * FROM events WHERE session_id = ? AND epoch = ? AND cursor = ?",
                (session_id, epoch, cursor),
            )
            if existing is not None:
                if existing["raw"] != raw:
                    raise StorageError("An event cursor was reused for different data")
                return existing
            await self._connection.execute(
                "INSERT INTO events (session_id, epoch, cursor, raw, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (session_id, epoch, cursor, _json(raw), time.time()),
            )
            await self._connection.execute(
                "UPDATE sessions SET cursor = ?, updated_at = ? WHERE id = ?",
                (cursor, time.time(), session_id),
            )
            return await self._one(
                "SELECT * FROM events WHERE session_id = ? AND epoch = ? AND cursor = ?",
                (session_id, epoch, cursor),
            )

    async def pending_events(self, limit: int = 50) -> list[dict]:
        async with self._lock:
            return await self._all(
                "SELECT * FROM events WHERE processed = 0 ORDER BY id LIMIT ?",
                (max(0, limit),),
            )

    async def _append_text(self, session_id: str, block_id: str, text: str) -> None:
        await self._connection.execute(
            "INSERT INTO session_buffers (session_id, block_id, text) VALUES (?, ?, ?) "
            "ON CONFLICT(session_id, block_id) DO UPDATE SET "
            "text = session_buffers.text || excluded.text",
            (session_id, block_id, text),
        )

    async def append_text(self, session_id: str, block_id: str, text: str) -> None:
        """Low-level helper; event processing should use finish_event instead."""
        async with self._transaction():
            await self._append_text(session_id, block_id, text)

    async def get_text(self, session_id: str, block_id: str) -> str:
        async with self._lock:
            row = await self._one(
                "SELECT text FROM session_buffers WHERE session_id = ? AND block_id = ?",
                (session_id, block_id),
            )
            return row["text"] if row else ""

    async def take_text(self, session_id: str, block_id: str) -> str:
        """Destructively read a buffer; use finish_event for durable delivery."""
        async with self._transaction():
            row = await self._one(
                "SELECT text FROM session_buffers WHERE session_id = ? AND block_id = ?",
                (session_id, block_id),
            )
            await self._connection.execute(
                "DELETE FROM session_buffers WHERE session_id = ? AND block_id = ?",
                (session_id, block_id),
            )
            return row["text"] if row else ""

    async def _upsert_question(self, session_id: str, question: dict) -> None:
        upstream_id = str(question["upstream_id"])
        question_id = str(question.get("id") or f"{session_id}:{upstream_id}")
        existing = await self._one(
            "SELECT * FROM questions WHERE session_id = ? AND upstream_id = ?",
            (session_id, upstream_id),
        )
        if existing is not None and existing["id"] != question_id:
            raise StorageError(
                "An upstream question cannot change its local identifier"
            )
        now = time.time()
        await self._connection.execute(
            "INSERT INTO questions "
            "(id, session_id, upstream_id, payload, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(session_id, upstream_id) "
            "DO UPDATE SET payload = excluded.payload, updated_at = excluded.updated_at",
            (
                question_id,
                session_id,
                upstream_id,
                _json(question.get("payload", question)),
                now,
                now,
            ),
        )

    async def finish_event(
        self,
        event_id: int,
        messages: list[dict],
        question: dict | None = None,
        resolved_question_id: str | None = None,
        turn_completed: bool | str = False,
        *,
        buffer_append: tuple[str, str] | None = None,
        buffer_flush: str | None = None,
    ) -> None:
        """Commit all derived effects and the processed marker exactly once.

        Messages accept ``key`` (optional), ``channel_id`` (defaults to the
        session's channel), ``content``, and ``metadata`` (optional). Questions
        accept ``upstream_id``, ``payload``, and an optional stable local ``id``.
        Buffer flushes split into durable <=1900 UTF-16-unit outbox messages.
        A string ``turn_completed`` identifies the upstream prompt to complete;
        a boolean alone cannot establish which inbox submission produced a turn.
        """
        async with self._transaction():
            event = await self._one("SELECT * FROM events WHERE id = ?", (event_id,))
            if event is None:
                raise StorageError(f"Unknown event: {event_id}")
            if event["processed"]:
                return
            session_id = event["session_id"]
            session = await self._require_session(session_id)
            earlier = await self._one(
                "SELECT 1 FROM events WHERE session_id = ? AND id < ? AND processed = 0 LIMIT 1",
                (session_id, event_id),
            )
            if earlier:
                raise StorageError(
                    "Earlier events for this session must be processed first"
                )
            if buffer_append is not None:
                block_id, text = buffer_append
                await self._append_text(session_id, block_id, text)
            if buffer_flush is not None:
                buffered = await self._one(
                    "SELECT text FROM session_buffers WHERE session_id = ? AND block_id = ?",
                    (session_id, buffer_flush),
                )
                for part, content in enumerate(
                    _chunks(buffered["text"] if buffered else "")
                ):
                    await self._insert_outbox(
                        f"event:{event_id}:buffer:{part}",
                        session["channel_id"],
                        content,
                        {
                            "session_id": session_id,
                            "epoch": event["epoch"],
                            "cursor": event["cursor"],
                            "block_id": buffer_flush,
                            "part": part,
                        },
                    )
                await self._connection.execute(
                    "DELETE FROM session_buffers WHERE session_id = ? AND block_id = ?",
                    (session_id, buffer_flush),
                )
            for index, message in enumerate(messages):
                await self._insert_outbox(
                    str(message.get("key") or f"event:{event_id}:message:{index}"),
                    message.get("channel_id", session["channel_id"]),
                    message["content"],
                    message.get("metadata"),
                )
            if question is not None:
                await self._upsert_question(session_id, question)
            if resolved_question_id is not None:
                await self._connection.execute(
                    "UPDATE questions SET status = 'resolved', updated_at = ? "
                    "WHERE id = ? AND session_id = ?",
                    (time.time(), resolved_question_id, session_id),
                )
            if isinstance(turn_completed, str) and turn_completed:
                await self._connection.execute(
                    "UPDATE inbox SET state = 'completed', updated_at = ? "
                    "WHERE session_id = ? AND state IN ('dispatching', 'accepted') "
                    "AND json_extract(result, '$.prompt_id') = ?",
                    (time.time(), session_id, turn_completed),
                )
            await self._connection.execute(
                "UPDATE events SET processed = 1 WHERE id = ?",
                (event_id,),
            )

    async def questions(
        self, session_id: str | None = None, unresolved_only: bool = True
    ) -> list[dict]:
        conditions, parameters = [], []
        if session_id is not None:
            conditions.append("session_id = ?")
            parameters.append(session_id)
        if unresolved_only:
            conditions.append("status != 'resolved'")
        async with self._lock:
            return await self._all(
                "SELECT * FROM questions"
                + (" WHERE " + " AND ".join(conditions) if conditions else "")
                + " ORDER BY created_at, id",
                parameters,
            )

    async def get_question(self, question_id: str) -> dict | None:
        async with self._lock:
            return await self._one(
                "SELECT * FROM questions WHERE id = ?", (question_id,)
            )

    async def question_by_discord_message(self, discord_message_id: int) -> dict | None:
        """Look up the durable question referenced by a delivered Discord message."""
        async with self._lock:
            return await self._one(
                "SELECT q.* FROM questions AS q JOIN outbox AS o "
                "ON q.id = json_extract(o.metadata, '$.question_id') "
                "WHERE o.discord_message_id = ? AND o.state = 'delivered' LIMIT 1",
                (discord_message_id,),
            )

    async def reconcile_snapshot(
        self,
        session_id: str,
        upstream_id: str | None,
        epoch: str,
        cursor: str | None,
        snapshot: Any,
        *,
        messages: list[dict] | None = None,
        questions: list[dict] | None = None,
        completed_prompt_ids: list[str] | None = None,
    ) -> None:
        """Atomically reconcile an authoritative snapshot and immutable history.

        The caller supplies stable message keys and the full current pending
        question set. A snapshot may complete accepted prompts only when their
        upstream prompt IDs match; it never guesses about dispatching requests.
        """
        pending_questions = questions or []
        completed = [str(item) for item in (completed_prompt_ids or [])]
        async with self._transaction():
            session = await self._require_session(session_id)
            await self._connection.execute(
                "UPDATE sessions SET upstream_id = ?, epoch = ?, cursor = ?, "
                "snapshot = ?, updated_at = ? WHERE id = ?",
                (
                    upstream_id,
                    str(epoch),
                    str(cursor) if cursor is not None else None,
                    _json(snapshot),
                    time.time(),
                    session_id,
                ),
            )
            for message in messages or []:
                if not message.get("key"):
                    raise StorageError("Snapshot outbox messages require a stable key")
                await self._insert_outbox(
                    str(message["key"]),
                    message.get("channel_id", session["channel_id"]),
                    message["content"],
                    message.get("metadata"),
                )
            upstream_questions = []
            for question in pending_questions:
                await self._upsert_question(session_id, question)
                upstream_questions.append(str(question["upstream_id"]))
            condition = ""
            parameters: list[Any] = [time.time(), session_id]
            if upstream_questions:
                condition = (
                    " AND upstream_id NOT IN ("
                    + ",".join("?" for _ in upstream_questions)
                    + ")"
                )
                parameters.extend(upstream_questions)
            await self._connection.execute(
                "UPDATE questions SET status = 'resolved', updated_at = ? "
                "WHERE session_id = ? AND status != 'resolved'" + condition,
                parameters,
            )
            if completed:
                placeholders = ",".join("?" for _ in completed)
                await self._connection.execute(
                    "UPDATE inbox SET state = 'completed', updated_at = ? "
                    "WHERE session_id = ? AND state = 'accepted' "
                    "AND json_extract(result, '$.prompt_id') IN (" + placeholders + ")",
                    [time.time(), session_id, *completed],
                )

    async def set_question_answer(
        self, question_id: str, answer: Any, operation_context: Any
    ) -> dict:
        async with self._transaction():
            question = await self._one(
                "SELECT * FROM questions WHERE id = ?", (question_id,)
            )
            if question is None or question["status"] == "resolved":
                raise StorageError("This question is no longer pending")
            if question["status"] == "answering":
                if question["answer"] != answer:
                    raise BusySession(
                        "An answer is already being submitted for this question"
                    )
                return question
            await self._connection.execute(
                "UPDATE questions SET status = 'answering', answer = ?, operation_context = ?, "
                "updated_at = ? WHERE id = ?",
                (_json(answer), _json(operation_context), time.time(), question_id),
            )
            return await self._one(
                "SELECT * FROM questions WHERE id = ?", (question_id,)
            )

    async def resolve_question(self, question_id: str) -> None:
        async with self._transaction():
            await self._connection.execute(
                "UPDATE questions SET status = 'resolved', updated_at = ? WHERE id = ?",
                (time.time(), question_id),
            )

    async def reject_question_answer(self, question_id: str, operation_id: str) -> bool:
        """Allow correction only after a definite rejection of this exact attempt.

        Preserve the rejected answer/context until the replacement is recorded.
        A delayed rejection cannot reset a later answer with a different identity.
        """
        async with self._transaction():
            cursor = await self._connection.execute(
                "UPDATE questions SET status = 'pending', updated_at = ? "
                "WHERE id = ? AND status = 'answering' "
                "AND json_extract(operation_context, '$.operation') = ?",
                (time.time(), question_id, operation_id),
            )
            return cursor.rowcount == 1

    async def pending_selection(self, session_id: str) -> dict | None:
        async with self._lock:
            return await self._one(
                "SELECT * FROM selection_changes WHERE session_id = ? AND status = 'pending'",
                (session_id,),
            )

    async def begin_selection(
        self,
        session_id: str,
        kind: str,
        target: str,
        effort: str | None,
        previous_selection: dict,
    ) -> dict:
        """Persist an uncorrelated native mutation before crossing the network."""
        if kind not in {"model", "facet"} or not isinstance(target, str) or not target:
            raise StorageError("Invalid selection target")
        async with self._transaction():
            await self._require_session(session_id)
            pending = await self._one(
                "SELECT 1 FROM selection_changes WHERE session_id = ? AND status = 'pending'",
                (session_id,),
            )
            if pending:
                raise BusySession(
                    "An earlier selection change still needs reconciliation"
                )
            identifier = str(uuid.uuid4())
            now = time.time()
            await self._connection.execute(
                "INSERT INTO selection_changes "
                "(id, session_id, kind, target, effort, previous_selection, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    identifier,
                    session_id,
                    kind,
                    target,
                    effort,
                    _json(previous_selection),
                    now,
                    now,
                ),
            )
            return await self._one(
                "SELECT * FROM selection_changes WHERE id = ?", (identifier,)
            )

    async def finish_selection(self, change_id: str, status: str, result: dict) -> None:
        if status not in {"confirmed", "rejected", "acknowledged"}:
            raise StorageError("Invalid completed selection status")
        async with self._transaction():
            await self._connection.execute(
                "UPDATE selection_changes SET status = ?, result = ?, updated_at = ? "
                "WHERE id = ? AND status = 'pending'",
                (status, _json(result), time.time(), change_id),
            )

    async def selection_changes(self, session_id: str) -> list[dict]:
        async with self._lock:
            return await self._all(
                "SELECT * FROM selection_changes WHERE session_id = ? ORDER BY created_at, id",
                (session_id,),
            )

    async def get_project_channel(
        self, guild_id: int, project_path: str
    ) -> dict | None:
        async with self._lock:
            return await self._one(
                "SELECT * FROM project_channels WHERE guild_id = ? AND project_path = ?",
                (guild_id, project_path),
            )

    async def remember_project_channel(
        self, guild_id: int, project_path: str, channel_id: int
    ) -> None:
        async with self._transaction():
            await self._connection.execute(
                "INSERT INTO project_channels (guild_id, project_path, channel_id) VALUES (?, ?, ?) "
                "ON CONFLICT(guild_id, project_path) DO UPDATE SET channel_id = excluded.channel_id",
                (guild_id, project_path, channel_id),
            )

    async def forget_project_channel(
        self, guild_id: int, project_path: str, channel_id: int
    ) -> None:
        async with self._transaction():
            await self._connection.execute(
                "DELETE FROM project_channels WHERE guild_id = ? AND project_path = ? AND channel_id = ?",
                (guild_id, project_path, channel_id),
            )
