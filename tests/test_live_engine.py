"""Opt-in engine acceptance with Polytoken and an isolated loopback provider."""

from __future__ import annotations

import asyncio
from pathlib import Path

from test_runtime import NativeHarness
from test_runtime import native_daemon as native_daemon

from polytoken_discord.config import Project, Settings
from polytoken_discord.engine import Engine
from polytoken_discord.runtime import PolytokenRuntime
from polytoken_discord.storage import Store


async def reconcile_until_completed(
    engine: Engine,
    session_id: str,
    message_id: int,
    native: NativeHarness,
) -> None:
    """Drive the actual snapshot/history path until the durable inbox completes."""
    async with asyncio.timeout(15):
        while True:
            row = await engine.store.get_session(session_id)
            await engine._reconcile(row, native.session, force_history=True)
            inbox = await engine.store.get_inbox(message_id)
            if inbox["state"] == "completed":
                return
            assert inbox["state"] == "accepted"
            await asyncio.sleep(0.05)


async def deliver_pending(engine: Engine) -> None:
    """Use the real outbox worker with a fake Discord sender."""
    worker = asyncio.create_task(engine._deliver())
    try:
        async with asyncio.timeout(5):
            while await engine.store.pending_outbox():  # noqa: ASYNC110
                await asyncio.sleep(0.01)
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


async def test_live_engine_orders_turns_and_reconciles_after_restart(
    native_daemon: NativeHarness,
):
    """Committed native history survives a bridge restart without re-enqueueing."""
    native = native_daemon
    project = native.root / "project"
    settings = Settings(
        guild_id=10,
        owner_ids=frozenset({30}),
        token_env="UNUSED_TEST_TOKEN",
        binary=Path(native.runtime.binary),
        expected_version=native.runtime.expected_version,
        max_sessions=2,
        cli_timeout_seconds=30,
        database=native.root / "bridge.sqlite3",
        projects={"smoke": Project("smoke", project)},
    )
    store = await Store.open(settings.database)
    sent = []
    fresh_runtime = None

    async def sender(item):
        sent.append(item)
        return 10_000 + len(sent)

    try:
        binding = await store.pin(10, 20, "smoke", str(project))
        session_id = binding["session_id"]
        initial = await native.runtime.snapshot(native.session)
        await store.set_runtime(session_id, native.session.session_id, initial.epoch)
        engine = Engine(settings, store, native.runtime, sender)
        engine.connections[session_id] = native.session

        assert await engine.accept(100, 20, 30, "First local engine turn.")
        assert not await engine.accept(100, 20, 30, "First local engine turn.")
        assert await engine.accept(101, 20, 30, "Second local engine turn.")
        first = await store.next_queued(session_id)
        await engine._dispatch(native.session, initial, first)
        assert (await store.get_inbox(100))["state"] == "accepted"
        assert await store.next_queued(session_id) is None

        await reconcile_until_completed(engine, session_id, 100, native)
        await deliver_pending(engine)
        assert [item["content"] for item in sent] == ["Verified local smoke answer."]

        second = await store.next_queued(session_id)
        assert second["message_id"] == 101
        await engine._dispatch(
            native.session,
            engine.snapshots[session_id],
            second,
        )
        await reconcile_until_completed(engine, session_id, 101, native)
        await deliver_pending(engine)
        assert len(sent) == 2
        assert len({item["id"] for item in sent}) == 2
        assert await store.next_queued(session_id) is None

        history = await native.runtime.history(native.session)
        users = [item for item in history if item["body"]["type"] == "user_message"]
        assert [item["body"]["content"]["text"] for item in users] == [
            "First local engine turn.",
            "Second local engine turn.",
        ]
        assert len(native.provider_requests) >= 2

        # Simulate loss of the bridge process, keeping the native daemon alive.
        # No high-level native launch or license acceptance is needed here.
        await native.runtime.close()
        await store.close()
        store = await Store.open(settings.database)
        fresh_runtime = PolytokenRuntime(
            native.runtime.binary,
            config_dir=native.root / "config",
            environment=native.runtime._environment,
            cli_timeout=30,
            http_timeout=5,
        )
        fresh = Engine(settings, store, fresh_runtime, sender)
        discovered = await fresh_runtime.discover(native.session.session_id)
        fresh.connections[session_id] = discovered
        row = await store.get_session(session_id)
        assert row["upstream_id"] == native.session.session_id
        for _ in range(2):
            await fresh._reconcile(row, discovered, force_history=True)
        assert await store.pending_outbox() == []
        assert len(sent) == 2
        for message_id in (100, 101):
            assert (await store.get_inbox(message_id))["state"] == "completed"
    finally:
        if fresh_runtime is not None:
            await fresh_runtime.close()
        await store.close()
