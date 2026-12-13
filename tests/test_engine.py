"""Engine failure and concurrency tests against the real durable store."""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio

from polytoken_discord.config import Project, Settings
from polytoken_discord.engine import Engine
from polytoken_discord.runtime_types import (
    MutationResult,
    OperationContext,
    OperationWindow,
    PendingInterrogative,
    RuntimeAmbiguous,
    RuntimeRejected,
    Session,
    Snapshot,
    TurnTarget,
)
from polytoken_discord.storage import BusySession, Store

pytestmark = pytest.mark.asyncio


def assistant_message(prompt_id="p-1", text="Result", index=0):
    return {
        "lineage": "lineage-one",
        "raw_index": index,
        "prompt_id": prompt_id,
        "body": {
            "type": "assistant_message",
            "blocks": [{"type": "text", "text": {"text": text, "truncated": False}}],
        },
    }


def permission_question():
    return PendingInterrogative(
        id="question-one",
        kind="permission",
        display="Allow this operation?",
        allowed_responses=("permission_answer", "cancel"),
        detail={
            "type": "interrogative",
            "interrogative_type": "permission",
            "question": "Allow this operation?",
        },
    )


class FakeRuntime:
    """Models public runtime state and explicit ambiguous mutation outcomes."""

    def __init__(self, project: Path):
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
        self.submissions = []
        self.responses = []
        self.stopped = []
        self.submit_error = None
        self.omit_prompt_id = False
        self.respond_errors = deque()
        self.stop_error = None
        self.before_snapshot = None
        self.snapshot_count = 0

    async def start(self, project):
        assert Path(project) == self.session.project_dir
        return self.session

    async def resume(self, session_id):
        assert session_id == self.session.session_id
        return self.session

    async def snapshot(self, session):
        self.snapshot_count += 1
        if self.before_snapshot is not None:
            await self.before_snapshot()
        return self.state

    async def history(self, session):
        return list(self.history_items)

    async def submit(self, session, content, *, operation_context):
        self.submissions.append((content, operation_context.to_dict()))
        if self.submit_error is not None:
            raise self.submit_error
        prompt_id = f"p-{len(self.submissions)}"
        self.state = replace(
            self.state, turn=TurnTarget(len(self.submissions), prompt_id, "running")
        )
        reported_id = None if self.omit_prompt_id else prompt_id
        return MutationResult("accepted", reported_id, {}, {"prompt_id": reported_id})

    async def respond(self, session, question_id, answer, *, operation_context):
        context = (
            operation_context.to_dict()
            if isinstance(operation_context, OperationContext)
            else dict(operation_context)
        )
        self.responses.append((question_id, answer, context))
        error = self.respond_errors.popleft() if self.respond_errors else None
        if error is not None:
            raise error
        self.state = replace(self.state, pending_interrogatives=())
        return MutationResult("accepted", None, {}, {})

    async def cancel(self, session, turn, *, operation_context):
        self.state = replace(self.state, turn=None)
        return MutationResult("accepted", turn.prompt_id, {}, {})

    async def stop(self, session, **kwargs):
        if self.stop_error is not None:
            raise self.stop_error
        self.stopped.append(session.session_id)

    async def close(self):
        return None


@dataclass
class Harness:
    engine: Engine
    store: Store
    runtime: FakeRuntime
    binding: dict[str, Any]
    settings: Settings
    sent: list

    @property
    def sid(self):
        return self.binding["session_id"]

    async def reconcile(self):
        row = await self.store.get_session(self.sid)
        return await self.engine._reconcile(
            row, self.runtime.session, force_history=True
        )

    async def submit_first(self, message_id=100, content="First prompt"):
        assert await self.engine.accept(message_id, 20, 30, content)
        item = await self.store.next_queued(self.sid)
        await self.engine._dispatch(self.runtime.session, self.runtime.state, item)
        return await self.store.get_inbox(message_id)

    async def show_question(self):
        self.runtime.state = replace(
            self.runtime.state,
            turn=TurnTarget(1, "p-1", "waiting_for_input"),
            pending_interrogatives=(permission_question(),),
        )
        await self.reconcile()
        return (await self.store.questions(self.sid))[0]


@pytest_asyncio.fixture
async def harness(tmp_path):
    project = (tmp_path / "project").resolve()
    project.mkdir()
    settings = Settings(
        guild_id=10,
        owner_ids=frozenset({30}),
        token_env="UNUSED_TEST_TOKEN",
        binary=tmp_path / "not-a-real-runtime",
        expected_version="0.9.11",
        max_sessions=2,
        cli_timeout_seconds=1,
        database=tmp_path / "state.sqlite3",
        projects={"alpha": Project("alpha", project)},
    )
    store = await Store.open(settings.database)
    runtime = FakeRuntime(project)
    sent = []

    async def sender(item):
        sent.append(item)
        return 1000 + len(sent)

    engine = Engine(settings, store, runtime, sender)
    binding = await store.pin(10, 20, "alpha", str(project))
    # Tests of routing/delivery adopt an already authenticated connection.
    # Session startup has a separate test below.
    engine.connections[binding["session_id"]] = runtime.session
    await store.set_runtime(
        binding["session_id"], runtime.session.session_id, runtime.state.epoch
    )
    try:
        yield Harness(engine, store, runtime, binding, settings, sent)
    finally:
        await engine.close()
        await store.close()


async def wait_until(predicate, deadline_seconds=3):
    async with asyncio.timeout(deadline_seconds):
        # These tests wait for another worker's durable commit, not a callback.
        while not await predicate():  # noqa: ASYNC110
            await asyncio.sleep(0.01)


async def test_duplicate_input_is_ignored_and_turns_remain_ordered(harness):
    h = harness
    assert await h.engine.accept(100, 20, 30, "First")
    assert not await h.engine.accept(100, 20, 30, "First")
    assert await h.engine.accept(101, 20, 30, "Second")
    first = await h.store.next_queued(h.sid)
    await h.engine._dispatch(h.runtime.session, h.runtime.state, first)
    assert await h.store.next_queued(h.sid) is None
    assert [item[0] for item in h.runtime.submissions] == ["First"]
    h.runtime.history_items = [assistant_message()]
    h.runtime.state = replace(h.runtime.state, turn=None)
    await h.reconcile()
    second = await h.store.next_queued(h.sid)
    assert second["message_id"] == 101
    await h.engine._dispatch(h.runtime.session, h.runtime.state, second)
    assert [item[0] for item in h.runtime.submissions] == ["First", "Second"]


async def test_question_answer_bypasses_blocked_prompt_queue(harness):
    h = harness
    await h.submit_first()
    assert await h.engine.accept(101, 20, 30, "Later prompt")
    question = await h.show_question()
    assert await h.store.next_queued(h.sid) is None
    await h.engine.answer(20, question["id"], "yes")
    assert h.runtime.responses[0][1] == {"kind": "permission_answer", "granted": True}
    assert (await h.store.get_question(question["id"]))["status"] == "resolved"
    assert (await h.store.get_inbox(101))["state"] == "queued"
    assert len(h.runtime.submissions) == 1


async def test_question_ambiguous_ack_preserves_answer_and_same_operation(harness):
    h = harness
    question = await h.show_question()
    h.runtime.respond_errors.append(RuntimeAmbiguous("acknowledgment lost"))
    with pytest.raises(RuntimeAmbiguous):
        await h.engine.answer(20, question["id"], "yes")
    saved = await h.store.get_question(question["id"])
    assert saved["status"] == "answering"
    assert saved["answer"] == {"kind": "permission_answer", "granted": True}
    assert saved["operation_context"] == h.runtime.responses[0][2]
    await h.engine.answer(20, question["id"], "yes")
    assert h.runtime.responses[1][2] == h.runtime.responses[0][2]
    assert (await h.store.get_question(question["id"]))["status"] == "resolved"


async def test_concurrent_identical_answer_reuses_persisted_operation_after_ambiguity(
    harness,
):
    h = harness
    question = await h.show_question()
    entered, release = asyncio.Event(), asyncio.Event()
    should_block = True

    async def block_first_snapshot():
        nonlocal should_block
        if should_block:
            should_block = False
            entered.set()
            await release.wait()

    h.runtime.before_snapshot = block_first_snapshot
    h.runtime.respond_errors.append(RuntimeAmbiguous("first acknowledgment lost"))
    first = asyncio.create_task(h.engine.answer(20, question["id"], "yes"))
    await asyncio.wait_for(entered.wait(), 1)
    second = asyncio.create_task(h.engine.answer(20, question["id"], "yes"))
    await asyncio.sleep(0.02)
    release.set()
    results = await asyncio.gather(first, second, return_exceptions=True)
    assert isinstance(results[0], RuntimeAmbiguous)
    assert results[1] is None
    assert len(h.runtime.responses) == 2
    assert h.runtime.responses[0][2] == h.runtime.responses[1][2]


async def test_answer_from_another_channel_is_rejected_without_runtime_mutation(
    harness,
):
    h = harness
    question = await h.show_question()
    before = h.runtime.snapshot_count
    with pytest.raises(ValueError, match="own project channel"):
        await h.engine.answer(999, question["id"], "yes")
    assert h.runtime.responses == []
    assert h.runtime.snapshot_count == before
    assert (await h.store.get_question(question["id"]))["status"] == "pending"


async def test_snapshot_history_is_deduplicated_across_engine_restart(harness):
    h = harness
    h.runtime.history_items = [assistant_message(text="A" * 4000)]
    await h.reconcile()
    await h.reconcile()
    content = []
    while items := await h.store.pending_outbox():
        for item in items:
            content.append(item["content"])
            await h.store.delivered_outbox(item["id"], 1000 + item["id"])
    assert "".join(content) == "A" * 4000
    fresh = Engine(h.settings, h.store, h.runtime, h.engine.sender)
    row = await h.store.get_session(h.sid)
    await fresh._reconcile(row, h.runtime.session, force_history=True)
    assert await h.store.pending_outbox() == []


async def test_ambiguous_submission_blocks_automatic_resubmission(harness):
    h = harness
    h.runtime.submit_error = RuntimeAmbiguous("response lost after transmission")
    first = await h.submit_first()
    assert first["state"] == "uncertain"
    assert await h.engine.accept(101, 20, 30, "Wait behind it")
    assert await h.store.next_queued(h.sid) is None
    worker = asyncio.create_task(h.engine._session_loop(h.sid))

    async def notice_persisted():
        return bool(await h.store.pending_outbox())

    try:
        await wait_until(notice_persisted)
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
    assert len(h.runtime.submissions) == 1
    assert (await h.store.get_inbox(101))["state"] == "queued"
    assert (await h.store.get_inbox(100))["operation_context"] == first[
        "operation_context"
    ]


async def test_sender_failure_survives_restart_then_retries(harness):
    h = harness
    outbox = await h.store.add_outbox("durable-message", 20, "Keep this")

    async def failing_sender(item):
        raise ConnectionError("Discord unavailable")

    h.engine.sender = failing_sender
    worker = asyncio.create_task(h.engine._deliver())

    async def failed_once():
        row = await h.store.add_outbox("durable-message", 20, "Keep this")
        return row["attempts"] >= 1

    try:
        await wait_until(failed_once)
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
    await h.store.close()
    recovered = await Store.open(h.settings.database)
    delivered = []

    async def successful_sender(item):
        delivered.append(item)
        return 12345

    fresh = Engine(h.settings, recovered, h.runtime, successful_sender)
    retry_worker = asyncio.create_task(fresh._deliver())

    async def acknowledged():
        row = await recovered.add_outbox("durable-message", 20, "Keep this")
        return row["state"] == "delivered"

    try:
        persisted = await recovered.add_outbox("durable-message", 20, "Keep this")
        assert persisted["state"] == "pending"
        assert persisted["last_error"] == "ConnectionError"
        await wait_until(acknowledged, deadline_seconds=4)
        assert [item["id"] for item in delivered] == [outbox["id"]]
        assert (await recovered.add_outbox("durable-message", 20, "Keep this"))[
            "discord_message_id"
        ] == 12345
    finally:
        retry_worker.cancel()
        await asyncio.gather(retry_worker, return_exceptions=True)
        await recovered.close()


async def test_failed_submission_can_be_explicitly_requeued(harness):
    h = harness
    h.runtime.submit_error = RuntimeRejected("rejected before admission")
    failed = await h.submit_first()
    assert failed["state"] == "failed"
    await h.engine.recover(20, 100, "retry")
    retry = await h.store.get_inbox(100)
    assert retry["state"] == "queued"
    assert retry["operation_id"] != failed["operation_id"]
    assert (await h.store.list_inbox_attempts(100))[0]["operation_id"] == failed[
        "operation_id"
    ]
    assert (await h.store.next_queued(h.sid))["message_id"] == 100


async def test_definitely_rejected_question_answer_can_be_corrected(harness):
    h = harness
    question = await h.show_question()
    h.runtime.respond_errors.append(RuntimeRejected("answer was not admitted"))
    with pytest.raises(RuntimeRejected):
        await h.engine.answer(20, question["id"], "yes")
    rejected = await h.store.get_question(question["id"])
    assert rejected["status"] == "pending"
    assert rejected["answer"] == {"kind": "permission_answer", "granted": True}
    await h.engine.answer(20, question["id"], "no")
    assert h.runtime.responses[1][1] == {"kind": "permission_answer", "granted": False}
    assert (
        h.runtime.responses[1][2]["operation"] != h.runtime.responses[0][2]["operation"]
    )
    assert (await h.store.get_question(question["id"]))["status"] == "resolved"


async def test_concurrent_accept_cannot_overfill_queue(harness):
    h = harness
    h.engine.settings = replace(h.settings, max_queue_per_session=1)
    results = await asyncio.gather(
        h.engine.accept(100, 20, 30, "First"),
        h.engine.accept(101, 20, 30, "Second"),
        return_exceptions=True,
    )
    assert sum(result is True for result in results) == 1
    assert sum(isinstance(result, ValueError) for result in results) == 1
    assert len(await h.store.list_inbox(h.sid, states=["queued"])) == 1


async def test_duplicate_message_is_ignored_even_when_queue_is_full(harness):
    h = harness
    h.engine.settings = replace(h.settings, max_queue_per_session=1)
    assert await h.engine.accept(100, 20, 30, "Once")
    assert not await h.engine.accept(100, 20, 30, "Once")


async def test_completed_prompt_is_not_blocked_by_retained_idle_turn_identity(harness):
    h = harness
    await h.submit_first()
    h.runtime.history_items = [assistant_message()]
    h.runtime.state = replace(h.runtime.state, turn=TurnTarget(1, "p-1", "idle"))
    await h.reconcile()
    assert (await h.store.get_inbox(100))["state"] == "completed"


async def test_cancellation_without_assistant_prose_releases_queue_after_idle(harness):
    h = harness
    await h.submit_first()
    await h.engine.accept(101, 20, 30, "Next prompt")
    await h.engine.cancel(20)
    assert not h.runtime.state.busy
    assert h.runtime.history_items == []
    await h.reconcile()
    assert (await h.store.get_inbox(100))["state"] in {"completed", "failed"}
    assert (await h.store.next_queued(h.sid))["message_id"] == 101


async def test_capacity_limit_preserves_existing_session_for_local_tui(harness):
    h = harness
    h.engine.settings = replace(h.settings, max_sessions=1)
    another = await h.store.pin(10, 21, "alpha", str(h.runtime.session.project_dir))
    row = await h.store.get_session(another["session_id"])
    with pytest.raises(BusySession):
        await h.engine._ensure_session(row)
    assert h.engine.connections[h.sid] is h.runtime.session
    assert h.runtime.stopped == []


async def test_new_session_persists_upstream_identity(harness):
    h = harness
    h.engine.connections.clear()
    await h.store.set_runtime(h.sid, None, h.runtime.state.epoch)
    row = await h.store.get_session(h.sid)
    connection = await h.engine._ensure_session(row)
    assert connection == h.runtime.session
    assert (await h.store.get_session(h.sid))["upstream_id"] == connection.session_id


async def test_ended_prompt_without_assistant_message_does_not_block_later_work(
    harness,
):
    h = harness
    await h.submit_first()
    await h.engine.accept(101, 20, 30, "Next prompt")
    h.runtime.history_items = [
        {
            "lineage": "lineage-one",
            "raw_index": 0,
            "prompt_id": "p-1",
            "body": {"type": "user_message", "text": "First prompt"},
        }
    ]
    h.runtime.state = replace(h.runtime.state, turn=None)
    await h.reconcile()
    assert (await h.store.get_inbox(100))["state"] == "completed"
    assert (await h.store.next_queued(h.sid))["message_id"] == 101
    assert await h.store.pending_outbox(), (
        "The operator needs notice of the missing assistant result"
    )


async def test_accepted_response_without_prompt_identity_is_uncertain(harness):
    h = harness
    h.runtime.omit_prompt_id = True
    item = await h.submit_first()
    assert item["state"] == "uncertain"
    await h.engine.accept(101, 20, 30, "Wait")
    assert await h.store.next_queued(h.sid) is None
