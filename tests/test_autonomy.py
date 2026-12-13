"""Autonomy dial: posture view, guarded mode changes, autodrain, goals."""

import pytest

from test_engine_lifecycle import open_engine

pytestmark = pytest.mark.asyncio


async def opened(tmp_path):
    engine, store, runtime, project = await open_engine(tmp_path)
    binding = await store.pin(10, 20, "alpha", str(project))
    sid = binding["session_id"]
    engine.connections[sid] = runtime.session
    return engine, store, runtime, sid


async def test_posture_renders_every_surface(tmp_path):
    engine, store, runtime, sid = await opened(tmp_path)
    runtime.goal_state = {
        "id": "goal-1",
        "lifecycle": "blocked",
        "summary": "Add a daily-brief loop to Shuttle",
    }
    runtime.autodrain_enabled = True
    try:
        posture = await engine.permission_posture(20)
        assert "Permission mode: standard" in posture
        assert "autodrain: on" in posture
        assert "Goal (blocked): Add a daily-brief loop" in posture
        assert "handoff: inactive" in posture
    finally:
        engine._stopping = True
        await store.close()


async def test_set_permission_mode_validates_and_applies(tmp_path):
    engine, store, runtime, sid = await opened(tmp_path)
    try:
        with pytest.raises(ValueError, match="Mode must be one of"):
            await engine.set_permission_mode(20, "yolo")
        result = await engine.set_permission_mode(20, "bypass")
        assert "Permission mode: bypass" in result
        assert ("perm-mode", "bypass") in runtime.calls
    finally:
        engine._stopping = True
        await store.close()


async def test_autodrain_toggles(tmp_path):
    engine, store, runtime, sid = await opened(tmp_path)
    try:
        assert "on" in await engine.set_autodrain(20, True)
        assert ("autodrain", True) in runtime.calls
        assert "off" in await engine.set_autodrain(20, False)
    finally:
        engine._stopping = True
        await store.close()


async def test_goal_lifecycle_and_summary_requirement(tmp_path):
    engine, store, runtime, sid = await opened(tmp_path)
    try:
        assert await engine.goal(20, "status") == "No goal is set for this session."
        with pytest.raises(ValueError, match="requires a summary"):
            await engine.goal(20, "set", "   ")
        result = await engine.goal(20, "set", "Add the daily-brief loop")
        assert "Goal (active)" in result and "daily-brief" in result
        paused = await engine.goal(20, "pause")
        assert "Goal (pause)" in paused
        assert await engine.goal(20, "clear") == "No goal is set for this session."
        assert ("goal", "pause") in runtime.calls and ("goal", "clear") in runtime.calls
    finally:
        engine._stopping = True
        await store.close()
