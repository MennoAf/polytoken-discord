"""Engine /compact: quiescence guards, guidance trim, happy path."""

from dataclasses import replace

import pytest

from polytoken_discord.runtime_types import TurnTarget
from polytoken_discord.storage import BusySession

from test_engine_lifecycle import open_engine

pytestmark = pytest.mark.asyncio


def set_actions(runtime, can_compact=True, busy=False):
    runtime.state = replace(
        runtime.state,
        raw={
            "history": {"total_items": 0},
            "queue": {"items": []},
            "actions": {"can_compact": can_compact},
        },
        turn=TurnTarget(1, "p-1", "running") if busy else None,
    )


async def test_compact_queues_when_quiescent_and_trims_guidance(tmp_path):
    engine, store, runtime, project = await open_engine(tmp_path)
    binding = await store.pin(10, 20, "alpha", str(project))
    sid = binding["session_id"]
    engine.connections[sid] = runtime.session
    try:
        set_actions(runtime, can_compact=True)
        result = await engine.compact(20, "  focus on the parser  ")
        assert "compaction-1" in result
        assert runtime.compact_calls == ["focus on the parser"]
    finally:
        engine._stopping = True
        await store.close()


async def test_compact_without_guidance_sends_none(tmp_path):
    engine, store, runtime, project = await open_engine(tmp_path)
    binding = await store.pin(10, 20, "alpha", str(project))
    sid = binding["session_id"]
    engine.connections[sid] = runtime.session
    try:
        set_actions(runtime, can_compact=True)
        await engine.compact(20, "   ")
        assert runtime.compact_calls == [None]
    finally:
        engine._stopping = True
        await store.close()


async def test_compact_refuses_a_busy_turn(tmp_path):
    engine, store, runtime, project = await open_engine(tmp_path)
    binding = await store.pin(10, 20, "alpha", str(project))
    sid = binding["session_id"]
    engine.connections[sid] = runtime.session
    try:
        set_actions(runtime, can_compact=True, busy=True)
        with pytest.raises(BusySession):
            await engine.compact(20)
        assert runtime.compact_calls == []
    finally:
        engine._stopping = True
        await store.close()


async def test_compact_refuses_when_the_daemon_does_not_offer_it(tmp_path):
    engine, store, runtime, project = await open_engine(tmp_path)
    binding = await store.pin(10, 20, "alpha", str(project))
    sid = binding["session_id"]
    engine.connections[sid] = runtime.session
    try:
        set_actions(runtime, can_compact=False)
        with pytest.raises(BusySession):
            await engine.compact(20)
        assert runtime.compact_calls == []
    finally:
        engine._stopping = True
        await store.close()
