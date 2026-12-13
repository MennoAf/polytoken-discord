"""Outbox dead-lettering, redrive, notice keys, and chunk accounting."""

from __future__ import annotations

import asyncio

import pytest

from polytoken_discord.formatting import _utf16_length, split_message
from polytoken_discord.runtime_types import RuntimeRejected

from test_engine_lifecycle import open_engine


async def wait_until(predicate, deadline_seconds=3):
    async with asyncio.timeout(deadline_seconds):
        while True:
            result = predicate()
            if asyncio.iscoroutine(result):
                result = await result
            if result:
                return
            await asyncio.sleep(0.01)  # noqa: ASYNC110


class PermanentSendError(Exception):
    status = 403


async def _outbox_rows(store):
    rows = await store.outbox_rows(20)
    return {row["key"]: row for row in rows}


def test_split_message_accounts_for_utf16_units():
    emoji = "🎉"  # one Python character, two UTF-16 code units
    assert len(emoji * 950) == 950
    assert _utf16_length(emoji * 950) == 1900
    assert split_message(emoji * 950) == [emoji * 950]
    chunks = split_message(emoji * 951)
    assert len(chunks) == 2
    assert all(_utf16_length(chunk) <= 1900 for chunk in chunks)
    assert "".join(chunks) == emoji * 951


def test_split_message_never_emits_whitespace_only_chunks():
    assert split_message(" " * 1900 + "word") == ["word"]
    chunks = split_message("a\n" + "\n" * 4000 + "b")
    assert all(_utf16_length(chunk) <= 1900 for chunk in chunks)
    assert all(chunk.strip() for chunk in chunks)
    assert [chunk.strip() for chunk in chunks] == ["a", "b"]


def test_split_message_preserves_short_and_tiny_inputs():
    assert split_message("hello") == ["hello"]
    assert split_message("   ") == ["   "]
    with pytest.raises(ValueError):
        split_message("x", limit=10)


@pytest.mark.asyncio
async def test_permanent_send_error_dead_letters_without_starving_channel(tmp_path):
    engine, store, runtime, project = await open_engine(tmp_path)
    try:
        await store.pin(10, 20, "alpha", str(project))
        await store.add_outbox("dead-one", 20, "first")
        await store.add_outbox("dead-two", 20, "second")
        calls = []

        async def sender(item):
            calls.append(item["key"])
            if item["key"] == "dead-one" and len(calls) == 1:
                raise PermanentSendError("Bad Request: undeliverable content")
            return 500 + len(calls)

        engine.sender = sender
        task = asyncio.create_task(engine._deliver())

        async def parked():
            rows = await _outbox_rows(store)
            return (
                len(await store.dead_outbox_rows(20)) == 1
                and rows["dead-two"]["state"] == "delivered"
            )

        await wait_until(parked)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

        dead = await store.dead_outbox_rows(20)
        assert [row["key"] for row in dead] == ["dead-one"]
        assert "Bad Request" in dead[0]["last_error"]
        rows = await _outbox_rows(store)
        assert rows["dead-two"]["state"] == "delivered"
        assert calls == ["dead-one", "dead-two"]

        # Operator redrive requeues the parked item and delivery succeeds.
        assert await engine.redrive(20) == 1
        task = asyncio.create_task(engine._deliver())

        async def redrived():
            rows = await _outbox_rows(store)
            return (
                len(await store.dead_outbox_rows(20)) == 0
                and rows["dead-one"]["state"] == "delivered"
            )

        await wait_until(redrived)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert calls.count("dead-one") == 2
        assert await engine.redrive(20) == 0
    finally:
        engine._stopping = True
        await store.close()


@pytest.mark.asyncio
async def test_transient_send_error_still_retries(tmp_path):
    engine, store, runtime, project = await open_engine(tmp_path)
    try:
        await store.pin(10, 20, "alpha", str(project))
        await store.add_outbox("retry-one", 20, "later")

        async def sender(item):
            raise RuntimeError("network hiccup")

        engine.sender = sender
        task = asyncio.create_task(engine._deliver())

        async def attempted():
            rows = await _outbox_rows(store)
            return (
                rows["retry-one"]["state"] == "pending"
                and rows["retry-one"]["attempts"] >= 1
            )

        await wait_until(attempted)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        row = (await _outbox_rows(store))["retry-one"]
        assert row["attempts"] == 1
        assert row["last_error"] == "RuntimeError"
    finally:
        engine._stopping = True
        await store.close()


@pytest.mark.asyncio
async def test_submit_error_notice_keys_are_scoped_to_the_attempt(tmp_path):
    engine, store, runtime, project = await open_engine(tmp_path)
    binding = await store.pin(10, 20, "alpha", str(project))
    sid = binding["session_id"]
    try:
        engine.connections[sid] = runtime.session
        assert await engine.accept(100, 20, 30, "Work")
        runtime.submit_error = RuntimeRejected("first failure")
        await engine._dispatch(
            runtime.session, runtime.state, await store.next_queued(sid)
        )
        await store.requeue_inbox(100)
        runtime.submit_error = RuntimeRejected("second failure")
        await engine._dispatch(
            runtime.session, runtime.state, await store.next_queued(sid)
        )

        keys = [
            row["key"]
            for row in (await _outbox_rows(store)).values()
            if row["key"].startswith("submit-error:100:")
        ]
        assert len(keys) == 2
        assert len(set(keys)) == 2
    finally:
        engine._stopping = True
        await store.close()
