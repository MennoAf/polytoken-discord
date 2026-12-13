"""Tier 1: native clear/rewind/jobs/subagent/unsend/title and context status."""

from dataclasses import replace

import pytest

from polytoken_discord.storage import BusySession

from test_engine_lifecycle import open_engine

pytestmark = pytest.mark.asyncio


def set_raw(runtime, **overrides):
    raw = {
        "history": {"total_items": 0},
        "queue": {"items": []},
        "actions": {},
    }
    raw.update(overrides)
    runtime.state = replace(runtime.state, raw=raw)


async def pinned_engine(tmp_path):
    engine, store, runtime, project = await open_engine(tmp_path)
    binding = await store.pin(10, 20, "alpha", str(project))
    sid = binding["session_id"]
    engine.connections[sid] = runtime.session
    return engine, store, runtime, project, sid


async def test_clear_context_resets_cached_history(tmp_path):
    engine, store, runtime, project, sid = await pinned_engine(tmp_path)
    try:
        set_raw(runtime)
        engine._history[sid] = [{"stale": True}]
        result = await engine.clear_context(20)
        assert "Context cleared" in result
        assert "clear" in runtime.calls
        assert sid not in engine._history
    finally:
        engine._stopping = True
        await store.close()


async def test_clear_refuses_with_queued_messages(tmp_path):
    engine, store, runtime, project, sid = await pinned_engine(tmp_path)
    try:
        set_raw(runtime, queue={"items": [{"content": "waiting work"}]})
        with pytest.raises(BusySession):
            await engine.clear_context(20)
        assert "clear" not in runtime.calls
    finally:
        engine._stopping = True
        await store.close()


async def test_rewind_needs_a_target(tmp_path):
    engine, store, runtime, project, sid = await pinned_engine(tmp_path)
    try:
        set_raw(runtime)
        with pytest.raises(ValueError, match="index or a prompt id"):
            await engine.rewind(20)
        await engine.rewind(20, to_message_index=3)
        assert ("rewind", 3, None) in runtime.calls
    finally:
        engine._stopping = True
        await store.close()


async def test_jobs_lists_and_job_actions(tmp_path):
    engine, store, runtime, project, sid = await pinned_engine(tmp_path)
    try:
        set_raw(runtime)
        runtime.jobs_fixture = [
            {
                "handle": "job-1",
                "kind": "shell",
                "status": {"status": "running"},
                "tool_name": "bash",
            }
        ]
        listing = await engine.jobs(20)
        assert "job-1" in listing and "shell" in listing

        peek = await engine.job(20, "job-1", "peek")
        assert "line two" in peek
        result = await engine.job(20, "job-1", "result")
        assert "result text" in result and "(ok)" in result
        cancel = await engine.job(20, "job-1", "cancel")
        assert "Cancellation requested" in cancel
        assert ("cancel-job", "job-1") in runtime.calls

        runtime.jobs_fixture = []
        assert await engine.jobs(20) == "No background jobs."
    finally:
        engine._stopping = True
        await store.close()


async def test_subagent_renders_text_blocks(tmp_path):
    engine, store, runtime, project, sid = await pinned_engine(tmp_path)
    try:
        set_raw(runtime)
        preview = await engine.subagent(20, "sub-1")
        assert "working on it" in preview
    finally:
        engine._stopping = True
        await store.close()


async def test_unsend_echoes_newest_queue_content(tmp_path):
    engine, store, runtime, project, sid = await pinned_engine(tmp_path)
    try:
        set_raw(runtime, queue={"items": [{"content": "queued text"}]})
        result = await engine.unsend(20)
        assert "Unsent" in result and "queued text" in result
        assert ("unsend", "queued text") in runtime.calls

        set_raw(runtime, queue={"items": []})
        assert await engine.unsend(20) == "No queued messages to unsend."
    finally:
        engine._stopping = True
        await store.close()


async def test_title_sets_and_reports(tmp_path):
    engine, store, runtime, project, sid = await pinned_engine(tmp_path)
    try:
        set_raw(runtime)
        result = await engine.set_title(20, "  Shuttle trial  ")
        assert "Shuttle trial" in result
        assert ("title", "Shuttle trial") in runtime.calls
        with pytest.raises(ValueError, match="1-100 characters"):
            await engine.set_title(20, "   ")
    finally:
        engine._stopping = True
        await store.close()


async def test_status_reports_context_usage(tmp_path):
    engine, store, runtime, project, sid = await pinned_engine(tmp_path)
    try:
        set_raw(
            runtime,
            context={"usage": {"used_tokens": 85144, "limit_tokens": 1000000}},
        )
        engine.snapshots[sid] = runtime.state
        status = await engine.status(20)
        assert "Context: 85,144/1,000,000 tokens (8%)" in status
    finally:
        engine._stopping = True
        await store.close()
