"""Outbound file attachments: send path, staging layout, cleanup, and migration.

Outbound mirrors the inbound discipline: staged files are size-capped,
sanitized, and owned by the bridge for the whole outbox lifecycle. Delivery
removes them; failures keep them for the retry machinery.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest
import pytest_asyncio

from polytoken_discord.config import Project, Settings
from polytoken_discord.discord_client import BridgeClient
from polytoken_discord.storage import (
    StorageError,
    Store,
    stage_outbound_files,
)

pytestmark = pytest.mark.asyncio

GUILD_ID = 100
OWNER_ID = 200
CHANNEL_ID = 300
LIMIT_BYTES = 1024


@pytest_asyncio.fixture
async def bridge(tmp_path, monkeypatch):
    project_path = tmp_path / "weft"
    project_path.mkdir()
    settings = Settings(
        guild_id=GUILD_ID,
        owner_ids=frozenset({OWNER_ID}),
        token_env="DISCORD_BOT_TOKEN",
        binary=tmp_path / "polytoken",
        expected_version="0.9.11",
        max_sessions=3,
        cli_timeout_seconds=180,
        database=tmp_path / "state.db",
        projects={"weft": Project("weft", project_path)},
        attachment_limit_bytes=LIMIT_BYTES,
    )
    store = await Store.open(settings.database)
    client = BridgeClient(settings, store, object())
    monkeypatch.setattr(
        client.http,
        "request",
        AsyncMock(side_effect=AssertionError("Discord HTTP is forbidden in this test")),
    )
    try:
        yield client
    finally:
        for view in client.persistent_views:
            view.stop()
        await client.close()
        await store.close()


def attach_channel(bridge, monkeypatch, *, send):
    """Wire send_outbox to a fake in-guild channel and return it."""
    channel = SimpleNamespace(guild=SimpleNamespace(id=GUILD_ID), send=send)
    monkeypatch.setattr(bridge, "wait_until_ready", AsyncMock())
    monkeypatch.setattr(bridge, "get_channel", Mock(return_value=channel))
    return channel


def assert_file(path: Path, *, content: bytes | None = None, present: bool = True) -> None:
    """Sync disk assertions for async tests (reads are cheap and blocking)."""
    if not present:
        assert not path.exists()
        return
    assert path.is_file()
    if content is not None:
        assert path.read_bytes() == content


def assert_private_modes(path: Path) -> None:
    assert path.parent.stat().st_mode & 0o777 == 0o700
    assert path.stat().st_mode & 0o777 == 0o600


async def staged_row(bridge, tmp_path, *, key, scope="session-out", names=("report.txt",)):
    sources = []
    for name in names:
        source = tmp_path / name
        source.write_bytes(b"x" * 10)
        sources.append(source)
    staged = stage_outbound_files(
        bridge.settings.attachment_directory, scope, key, sources
    )
    await bridge.store.add_outbox(key, CHANNEL_ID, "Here are the files", None, staged)
    return staged


async def test_delivered_row_sends_files_and_removes_staging(bridge, monkeypatch, tmp_path):
    channel = attach_channel(bridge, monkeypatch, send=AsyncMock(return_value=SimpleNamespace(id=999)))
    staged = await staged_row(bridge, tmp_path, key="key-one")
    item = (await bridge.store.pending_outbox())[0]

    message_id = await bridge.send_outbox(item)

    assert message_id == 999
    call = channel.send.await_args
    assert call.args[0] == "Here are the files"
    files = call.kwargs["files"]
    assert [upload.filename for upload in files] == ["report.txt"]
    for upload in files:
        assert isinstance(upload, discord.File)
    assert call.kwargs["view"] is None
    key_directory = Path(staged[0]["path"]).parent
    assert not key_directory.exists()
    assert not key_directory.parent.exists()  # the scope's out/ folder
    row = (await bridge.store.outbox_rows(CHANNEL_ID))[0]
    assert row["state"] == "pending"  # delivered_outbox belongs to the engine


async def test_text_only_send_keeps_existing_behavior(bridge, monkeypatch):
    channel = attach_channel(bridge, monkeypatch, send=AsyncMock(return_value=SimpleNamespace(id=998)))
    await bridge.store.add_outbox("plain", CHANNEL_ID, "Just text")

    await bridge.send_outbox((await bridge.store.pending_outbox())[0])

    call = channel.send.await_args
    assert call.args[0] == "Just text"
    assert call.kwargs["files"] is None


async def test_send_failure_keeps_staged_files_for_retry(bridge, monkeypatch, tmp_path):
    send = AsyncMock(side_effect=RuntimeError("network hiccup"))
    attach_channel(bridge, monkeypatch, send=send)
    staged = await staged_row(bridge, tmp_path, key="retry-key")
    item = (await bridge.store.pending_outbox())[0]

    with pytest.raises(RuntimeError, match="network hiccup"):
        await bridge.send_outbox(item)

    path = Path(staged[0]["path"])
    assert_file(path, content=b"x" * 10)
    row = (await bridge.store.outbox_rows(CHANNEL_ID))[0]
    assert row["state"] == "pending"

    # The retry succeeds through the same item and the staged copy is removed.
    attach_channel(bridge, monkeypatch, send=AsyncMock(return_value=SimpleNamespace(id=997)))
    await bridge.send_outbox(item)
    assert_file(path, present=False)


async def test_oversized_staged_file_is_rejected_at_send(bridge, monkeypatch, tmp_path):
    channel = attach_channel(bridge, monkeypatch, send=AsyncMock())
    key_directory = bridge.settings.attachment_directory / "session-big" / "out" / "big"
    key_directory.mkdir(mode=0o700, parents=True)
    staged_file = key_directory / "big.bin"
    staged_file.write_bytes(b"x" * (LIMIT_BYTES + 1))
    staged_file.chmod(0o600)
    await bridge.store.add_outbox(
        "big",
        CHANNEL_ID,
        "Too large",
        None,
        [{"path": str(staged_file), "filename": "big.bin"}],
    )
    item = (await bridge.store.pending_outbox())[0]

    with pytest.raises(ValueError, match="exceeds the configured limit"):
        await bridge.send_outbox(item)

    channel.send.assert_not_awaited()
    assert staged_file.exists()


async def test_total_staged_size_is_capped_at_send(bridge, monkeypatch, tmp_path):
    channel = attach_channel(bridge, monkeypatch, send=AsyncMock())
    entries = []
    for index in range(2):
        key_directory = bridge.settings.attachment_directory / "session-total" / "out" / f"part-{index}"
        key_directory.mkdir(mode=0o700, parents=True)
        staged_file = key_directory / f"part-{index}.bin"
        staged_file.write_bytes(b"x" * (LIMIT_BYTES // 2 + 1))
        staged_file.chmod(0o600)
        entries.append({"path": str(staged_file), "filename": staged_file.name})
    await bridge.store.add_outbox("part-total", CHANNEL_ID, "Two halves", None, entries)
    item = (await bridge.store.pending_outbox())[0]

    with pytest.raises(ValueError, match="total upload limit"):
        await bridge.send_outbox(item)

    channel.send.assert_not_awaited()


async def test_send_refuses_paths_outside_the_staging_area(bridge, monkeypatch, tmp_path):
    channel = attach_channel(bridge, monkeypatch, send=AsyncMock())
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    secret = outside / "secret.txt"
    secret.write_bytes(b"secret")
    await bridge.store.add_outbox(
        "outside", CHANNEL_ID, "Leak?", None, [{"path": str(secret)}]
    )
    item = (await bridge.store.pending_outbox())[0]

    with pytest.raises(ValueError, match="outside the bridge staging area"):
        await bridge.send_outbox(item)

    channel.send.assert_not_awaited()
    assert secret.exists()


async def test_stage_outbound_files_copies_privately_and_dedupes_names(tmp_path):
    attachments = tmp_path / "attachments"
    first = tmp_path / "a" / "report.txt"
    second = tmp_path / "b" / "report.txt"
    first.parent.mkdir()
    second.parent.mkdir()
    first.write_bytes(b"first")
    second.write_bytes(b"second")

    staged = stage_outbound_files(
        attachments,
        "session-x",
        "key-x",
        [first, second],
        limit_bytes=LIMIT_BYTES,
    )

    assert [entry["filename"] for entry in staged] == ["report.txt", "report-1.txt"]
    directory = attachments / "session-x" / "out" / "key-x"
    assert Path(staged[0]["path"]).parent == directory
    for entry, expected in zip(staged, (b"first", b"second"), strict=True):
        path = Path(entry["path"])
        assert_file(path, content=expected)
        assert_private_modes(path)


async def test_stage_rejects_missing_or_oversized_sources_before_copying(tmp_path):
    attachments = tmp_path / "attachments"
    missing = tmp_path / "missing.txt"

    with pytest.raises(ValueError, match="missing file"):
        stage_outbound_files(attachments, "s", "k", [missing], limit_bytes=LIMIT_BYTES)

    oversized = tmp_path / "big.txt"
    oversized.write_bytes(b"x" * (LIMIT_BYTES + 1))
    with pytest.raises(ValueError, match="exceeds the configured attachment limit"):
        stage_outbound_files(attachments, "s", "k", [oversized], limit_bytes=LIMIT_BYTES)

    first = tmp_path / "one.bin"
    second = tmp_path / "two.bin"
    for source in (first, second):
        source.write_bytes(b"x" * (LIMIT_BYTES // 2 + 1))
    with pytest.raises(ValueError, match="total attachment limit"):
        stage_outbound_files(
            attachments, "s", "k", [first, second], limit_bytes=LIMIT_BYTES
        )

    assert not attachments.exists()


async def test_outbox_attachments_roundtrip_and_idempotency(tmp_path):
    store = await Store.open(tmp_path / "state.db")
    try:
        staged = [{"path": "/tmp/staged/a.txt", "filename": "a.txt"}]
        first = await store.add_outbox("key", 20, "content", None, staged)
        again = await store.add_outbox("key", 20, "content", None, staged)
        assert again["id"] == first["id"]
        with pytest.raises(StorageError, match="different content"):
            await store.add_outbox("key", 20, "content", None, [])
        item = (await store.pending_outbox())[0]
        assert item["attachments"] == staged
    finally:
        await store.close()


def _write_legacy_database(path: Path) -> None:
    """Create a pre-attachments outbox schema with one delivered row."""
    connection = sqlite3.connect(path)
    try:
        connection.executescript(
            """
            CREATE TABLE sessions (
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
            CREATE TABLE outbox (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                key TEXT NOT NULL UNIQUE,
                channel_id INTEGER NOT NULL,
                content TEXT NOT NULL,
                metadata TEXT NOT NULL DEFAULT '{}',
                state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending', 'delivered', 'dead')),
                discord_message_id INTEGER,
                attempts INTEGER NOT NULL DEFAULT 0,
                next_attempt REAL NOT NULL DEFAULT 0,
                last_error TEXT,
                created_at REAL NOT NULL,
                delivered_at REAL
            );
            """
        )
        connection.execute(
            "INSERT INTO outbox (key, channel_id, content, metadata, state, created_at) "
            "VALUES ('legacy', 20, 'old message', '{}', 'delivered', 1.0)"
        )
        connection.commit()
    finally:
        connection.close()


async def test_migration_adds_attachments_column_to_existing_database(tmp_path):
    database = tmp_path / "legacy.db"
    _write_legacy_database(database)

    store = await Store.open(database)
    try:
        async with store._connection.execute("PRAGMA table_info(outbox)") as cursor:
            columns = {row["name"] for row in await cursor.fetchall()}
        assert "attachments" in columns
        legacy = (await store.outbox_rows(20))[0]
        assert legacy["content"] == "old message"
        assert legacy["state"] == "delivered"
        assert legacy["attachments"] is None
        staged = [{"path": "/tmp/staged/new.txt", "filename": "new.txt"}]
        await store.add_outbox("fresh", 20, "new", None, staged)
        assert (await store.pending_outbox())[0]["attachments"] == staged
        # Re-opening the migrated database must not fail or duplicate work.
        reopened = await Store.open(database)
        await reopened.close()
    finally:
        await store.close()


async def test_opening_a_new_database_includes_attachments_directly(tmp_path):
    store = await Store.open(tmp_path / "state.db")
    try:
        async with store._connection.execute("PRAGMA table_info(outbox)") as cursor:
            columns = {row["name"] for row in await cursor.fetchall()}
        assert "attachments" in columns
    finally:
        await store.close()
