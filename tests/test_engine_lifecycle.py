"""Engine lifecycle races: slot accounting, lock revalidation, retire guard."""

from __future__ import annotations

import pytest
import pytest_asyncio  # noqa: F401  (keeps asyncio fixtures consistent)

from polytoken_discord.config import Project, Settings
from polytoken_discord.engine import Engine
from polytoken_discord.runtime_types import (
    CompactionStart,
    MutationResult,
    OperationWindow,
    RuntimeAmbiguous,
    RuntimeRejected,
    Session,
    Snapshot,
)
from polytoken_discord.storage import BusySession, Store

pytestmark = pytest.mark.asyncio


def make_settings(tmp_path, max_sessions=1):
    project = (tmp_path / "project").resolve()
    project.mkdir()
    settings = Settings(
        guild_id=10,
        owner_ids=frozenset({30}),
        token_env="UNUSED_TEST_TOKEN",
        binary=tmp_path / "not-a-real-runtime",
        expected_version="0.9.11",
        max_sessions=max_sessions,
        cli_timeout_seconds=1,
        database=tmp_path / "state.sqlite3",
        projects={"alpha": Project("alpha", project)},
    )
    return settings, project


class FakeRuntime:
    def __init__(self, project):
        self.session = Session("upstream-one", project, running=True)
        self.state = Snapshot(
            session_id=self.session.session_id,
            epoch="epoch-one",
            cursor="cursor-one",
            features=frozenset(),
            operation_window=OperationWindow("window", "token", "later"),
            turn=None,
            pending_interrogatives=(),
            raw={"history": {"total_items": 0}, "queue": {"items": []}},
        )
        self.history_items = []
        self.stopped = []
        self.start_calls = 0
        self.start_script = []
        self.resume_script = []
        self.submissions = []
        self.submit_error = None
        self.compact_calls = []
        self.compact_error = None
        self.calls = []
        self.jobs_fixture = []
        self.monitor_state = {"type": "standard"}
        self.autodrain_enabled = False
        self.goal_state = None

    async def start(self, project):
        self.start_calls += 1
        if self.start_script:
            action = self.start_script.pop(0)
            if isinstance(action, Exception):
                raise action
            return action
        return self.session

    async def resume(self, session_id):
        if self.resume_script:
            action = self.resume_script.pop(0)
            if isinstance(action, Exception):
                raise action
            return action
        return self.session

    async def submit(self, session, content, *, operation_context):
        self.submissions.append((content, operation_context.to_dict()))
        if self.submit_error is not None:
            raise self.submit_error
        prompt_id = f"p-{len(self.submissions)}"
        return MutationResult("accepted", prompt_id, {}, {"prompt_id": prompt_id})

    async def compact(self, session, *, guidance=None, queue_if_busy=False):
        self.compact_calls.append(guidance)
        if self.compact_error is not None:
            raise self.compact_error
        return CompactionStart("compaction-1", "cursor-a", "cursor-a")

    async def clear_context(self, session):
        self.calls.append("clear")

    async def rewind(self, session, *, to_message_index=None, to_prompt_id=None):
        self.calls.append(("rewind", to_message_index, to_prompt_id))

    async def jobs(self, session):
        return list(self.jobs_fixture)

    async def job(self, session, handle):
        return {
            "handle": handle,
            "kind": "shell",
            "status": {"status": "running"},
            "tool_name": "bash",
        }

    async def cancel_job(self, session, handle):
        self.calls.append(("cancel-job", handle))

    async def job_output(self, session, handle, *, channel="stdout", offset=0, limit=3000):
        return {
            "handle": handle,
            "channel": channel,
            "offset": 0,
            "limit": limit,
            "total": 12,
            "content": "line one\nline two",
        }

    async def job_result(self, session, handle):
        return {"handle": handle, "status": {"status": "completed"}, "content": "result text", "is_error": False}

    async def subagent_history(self, session, handle, *, limit=6):
        return [
            {
                "body": {
                    "type": "assistant_message",
                    "blocks": [{"type": "text", "text": {"text": "working on it", "truncated": False}}],
                }
            }
        ]

    async def unsend_newest_input(self, session, *, content):
        self.calls.append(("unsend", content))
        return {"dequeued_item": {"content": content}, "items": [], "queue_revision": 2}

    async def set_title(self, session, title):
        self.calls.append(("title", title))
        return {
            "title": title,
            "overridden": True,
            "title_applied": True,
            "resulting_cursor": None,
            "target_revision": None,
        }

    async def permission_monitor(self, session):
        return {
            "monitor": dict(self.monitor_state),
            "config_default": {},
            "configured_autonomous": {},
        }

    async def set_permission_monitor(self, session, *, mode):
        self.calls.append(("perm-mode", mode))
        self.monitor_state = {"type": mode}
        return {"monitor": dict(self.monitor_state)}

    async def notification_autodrain(self, session):
        return {"enabled": self.autodrain_enabled, "config_default": self.autodrain_enabled}

    async def set_notification_autodrain(self, session, *, enabled):
        self.calls.append(("autodrain", enabled))
        self.autodrain_enabled = enabled
        return {"enabled": enabled, "config_default": enabled}

    async def goal_status(self, session):
        return {"current_goal": dict(self.goal_state) if self.goal_state else None}

    async def set_goal(self, session, *, summary):
        self.calls.append(("goal-set", summary))
        self.goal_state = {"id": "goal-1", "lifecycle": "active", "summary": summary}
        return {"current_goal": dict(self.goal_state)}

    async def goal_transition(self, session, action):
        self.calls.append(("goal", action))
        if self.goal_state and action != "clear":
            self.goal_state = dict(self.goal_state, lifecycle=action)
            return {"current_goal": dict(self.goal_state)}
        self.goal_state = None
        return {"current_goal": None}

    async def adventurous_handoff(self, session):
        return {"enabled": False}

    async def snapshot(self, session):
        return self.state

    async def history(self, session):
        return list(self.history_items)

    async def stop(self, session, **kwargs):
        self.stopped.append((session.session_id, kwargs))

    async def close(self):
        return None


async def sender(item):
    return 1000


async def open_engine(tmp_path, max_sessions=1):
    settings, project = make_settings(tmp_path, max_sessions)
    store = await Store.open(settings.database)
    runtime = FakeRuntime(project)
    engine = Engine(settings, store, runtime, sender)
    return engine, store, runtime, project


async def test_uncertain_launch_identity_occupies_a_slot(tmp_path):
    engine, store, runtime, project = await open_engine(tmp_path, max_sessions=1)
    binding = await store.pin(10, 20, "alpha", str(project))
    sid = binding["session_id"]
    try:
        runtime.start_script = [
            RuntimeAmbiguous(
                "The session was created but client initialization failed.",
                code="launch_initialization_failed",
                detail={"session_id": "orphan-one"},
            )
        ]
        with pytest.raises(RuntimeAmbiguous):
            await engine._ensure_session(await store.get_session(sid))
        assert (await store.get_session(sid))["upstream_id"] == "orphan-one"
        assert engine._reserved[sid] == {"orphan-one"}

        # A different session cannot launch while the uncertain slot is held.
        other = await store.pin(10, 21, "alpha", str(project))
        with pytest.raises(BusySession):
            await engine._ensure_session(await store.get_session(other["session_id"]))

        # Adopting the uncertain identity releases the slot.
        runtime.resume_script = [Session("orphan-one", project, running=True)]
        await engine._ensure_session(await store.get_session(sid))
        assert sid in engine.connections
        assert sid not in engine._reserved
    finally:
        await engine.close()
        await store.close()


async def test_project_mismatch_after_launch_stops_the_daemon(tmp_path):
    engine, store, runtime, project = await open_engine(tmp_path, max_sessions=1)
    binding = await store.pin(10, 20, "alpha", str(project))
    try:
        mismatched = Session("upstream-two", project.parent / "elsewhere", running=True)
        runtime.start_script = [mismatched]
        with pytest.raises(RuntimeRejected):
            await engine._ensure_session(await store.get_session(binding["session_id"]))
        assert runtime.stopped == [("upstream-two", {"only_if_unattached": True})]
        assert engine.connections == {}
        assert engine._reserved == {}
    finally:
        await engine.close()
        await store.close()


async def test_resume_rejects_when_binding_changed_under_lock(tmp_path):
    engine, store, runtime, project = await open_engine(tmp_path, max_sessions=2)
    binding = await store.pin(10, 20, "alpha", str(project))
    sid = binding["session_id"]
    engine.connections[sid] = runtime.session
    try:
        stale = await store.get_session(sid)
        await store.rotate_session(20)
        calls = {"n": 0}
        original = engine._bound_session

        async def alternate(channel_id):
            calls["n"] += 1
            if calls["n"] == 1:
                return stale
            return await original(channel_id)

        engine._bound_session = alternate
        with pytest.raises(BusySession):
            await engine.resume(20)
        assert calls["n"] >= 2
        assert runtime.start_calls == 0
    finally:
        await engine.close()
        await store.close()


async def test_recover_rejects_when_binding_changed_under_lock(tmp_path):
    engine, store, runtime, project = await open_engine(tmp_path, max_sessions=2)
    binding = await store.pin(10, 20, "alpha", str(project))
    sid = binding["session_id"]
    try:
        stale = await store.get_session(sid)
        await store.rotate_session(20)
        assert await engine.accept(100, 20, 30, "Work")
        calls = {"n": 0}
        original = engine._bound_session

        async def alternate(channel_id):
            calls["n"] += 1
            if calls["n"] == 1:
                return await original(channel_id)
            return stale

        engine._bound_session = alternate
        with pytest.raises(BusySession):
            await engine.recover(20, 100, "acknowledge")
        assert calls["n"] >= 2
    finally:
        await engine.close()
        await store.close()


async def test_retire_blocks_while_failed_submission_awaits_recovery(tmp_path):
    engine, store, runtime, project = await open_engine(tmp_path, max_sessions=1)
    binding = await store.pin(10, 20, "alpha", str(project))
    sid = binding["session_id"]
    try:
        assert await engine.accept(100, 20, 30, "Work")
        await store.finish_inbox(100, "failed", {"error": "submission rejected"})
        row = await store.get_session(sid)
        with pytest.raises(BusySession):
            await engine._retire_idle(row)
        await store.finish_inbox(100, "completed", {"operator_acknowledged": True})
        await engine._retire_idle(await store.get_session(sid))
    finally:
        await engine.close()
        await store.close()
