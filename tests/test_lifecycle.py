"""Regressions for native session ownership and explicit recovery."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from test_engine import harness as harness
from test_engine import wait_until

from polytoken_discord.config import Project
from polytoken_discord.runtime_types import (
    RuntimeAmbiguous,
    RuntimeRejected,
    RuntimeTransient,
    TurnTarget,
)
from polytoken_discord.storage import BusySession

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("native_work", ["turn", "job", "compaction"])
async def test_new_checks_native_work_even_without_discord_input(harness, native_work):
    h = harness
    if native_work == "turn":
        h.runtime.state = replace(
            h.runtime.state, turn=TurnTarget(2, "local-prompt", "running")
        )
    else:
        extra = (
            {"jobs": [{"status": "running", "handle": "j1"}]}
            if native_work == "job"
            else {"actions": {"can_submit_prompt": False}}
        )
        h.runtime.state = replace(h.runtime.state, raw={**h.runtime.state.raw, **extra})
    with pytest.raises(BusySession):
        await h.engine.rotate(20)
    assert (await h.store.get_binding(20))["session_id"] == h.sid
    assert not h.runtime.stopped


async def test_new_releases_idle_slot_and_preserves_old_history_identity(harness):
    h = harness
    fresh = await h.engine.rotate(20)
    assert fresh["id"] != h.sid
    assert h.sid not in h.engine.connections
    assert (await h.store.get_session(h.sid))[
        "upstream_id"
    ] == h.runtime.session.session_id
    assert h.runtime.stopped == [h.runtime.session.session_id]


async def test_project_rebind_checks_native_background_jobs(harness, tmp_path):
    h = harness
    other_path = tmp_path / "beta"
    other_path.mkdir()
    h.runtime.state = replace(h.runtime.state, raw={"jobs": [{"status": "reserved"}]})
    with pytest.raises(BusySession):
        await h.engine.pin(10, 20, Project("beta", other_path))
    assert (await h.store.get_binding(20))["project_key"] == "alpha"


async def test_atomic_stop_rejection_preserves_connection(harness):
    h = harness
    h.runtime.stop_error = RuntimeRejected("A local TUI is attached.", status=409)
    with pytest.raises(RuntimeRejected):
        await h.engine.stop(20)
    assert h.sid in h.engine.connections
    h.runtime.stop_error = None


async def test_stop_discovers_externally_resumed_native_session(harness):
    h = harness
    h.engine.connections.clear()
    h.runtime.discover = AsyncMock(return_value=h.runtime.session)
    h.runtime.state = replace(h.runtime.state, turn=TurnTarget(2, "local", "running"))
    with pytest.raises(BusySession):
        await h.engine.stop(20)
    h.runtime.discover.assert_awaited_once_with(h.runtime.session.session_id)
    assert not h.runtime.stopped


async def test_rejected_question_can_be_corrected(harness):
    h = harness
    question = await h.show_question()
    h.runtime.respond_errors.append(RuntimeRejected("Answer was rejected.", status=400))
    with pytest.raises(RuntimeRejected):
        await h.engine.answer(20, question["id"], "yes")
    assert (await h.store.get_question(question["id"]))["status"] == "pending"
    await h.engine.answer(20, question["id"], "no")
    assert (
        h.runtime.responses[-1][2]["operation"]
        != h.runtime.responses[0][2]["operation"]
    )
    assert (await h.store.get_question(question["id"]))["status"] == "resolved"


async def test_question_preview_update_does_not_conflict_with_old_outbox(harness):
    h = harness
    await h.show_question()
    updated = replace(
        h.runtime.state.pending_interrogatives[0],
        display="Updated prompt",
        detail={"type": "permission_request", "summary": "Updated prompt"},
    )
    h.runtime.state = replace(h.runtime.state, pending_interrogatives=(updated,))
    await h.reconcile()
    assert len(await h.store.questions(h.sid)) == 1


async def test_known_launch_identity_is_saved_even_after_auth_rejection(harness):
    h = harness
    fresh = await h.store.rotate_session(20)
    error = RuntimeRejected(
        "Credential unavailable.", detail={"session_id": "known-native-session"}
    )
    h.runtime.start = AsyncMock(side_effect=error)
    with pytest.raises(RuntimeRejected):
        await h.engine._ensure_session(fresh)
    assert (await h.store.get_session(fresh["id"]))[
        "upstream_id"
    ] == "known-native-session"


async def test_unknown_launch_identity_blocks_automatic_new_daemons(harness):
    h = harness
    fresh = await h.store.rotate_session(20)
    await h.engine.accept(200, 20, 30, "A prompt")
    h.runtime.start = AsyncMock(side_effect=RuntimeAmbiguous("Launch result unknown."))
    with pytest.raises(RuntimeAmbiguous):
        await h.engine._ensure_session(fresh)
    row = await h.store.get_inbox(200)
    assert row["state"] == "uncertain"
    assert row["result"]["launch_uncertain"] is True
    worker = asyncio.create_task(h.engine._session_loop(fresh["id"]))
    try:

        async def reported():
            return fresh["id"] in h.engine.last_errors

        await wait_until(reported)
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
    h.runtime.start.assert_awaited_once()


@pytest.mark.parametrize(
    "failure",
    [
        RuntimeTransient("Daemon restarted.", code="daemon_connection"),
        RuntimeRejected("Credential rotated.", code="credential_unavailable"),
    ],
)
async def test_daemon_connection_loss_resumes_same_native_identity(harness, failure):
    h = harness
    real_snapshot = h.runtime.snapshot
    calls = 0

    async def reconnecting_snapshot(session):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise failure
        return await real_snapshot(session)

    h.runtime.snapshot = reconnecting_snapshot
    h.runtime.resume = AsyncMock(return_value=h.runtime.session)
    await h.engine.accept(200, 20, 30, "Queued work")
    worker = asyncio.create_task(h.engine._session_loop(h.sid))
    try:

        async def resumed():
            return bool(h.runtime.submissions)

        await wait_until(resumed, deadline_seconds=5)
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
    h.runtime.resume.assert_awaited_once_with(h.runtime.session.session_id)
    assert len(h.runtime.submissions) == 1
