"""Failure-boundary tests for durable gateway state, without network services."""

import asyncio

import pytest
import pytest_asyncio

from polytoken_discord.storage import BusySession, StorageError, Store

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def store(tmp_path):
    instance = await Store.open(tmp_path / "gateway.sqlite3")
    try:
        yield instance
    finally:
        await instance.close()


async def bind(store, channel=20, project="alpha"):
    return await store.pin(10, channel, project, f"/projects/{project}")


async def event(store, session_id, cursor, raw=None, epoch="epoch-one"):
    session = await store.get_session(session_id)
    if session["epoch"] != epoch:
        await store.set_runtime(session_id, "upstream-one", epoch)
    return await store.persist_event(
        session_id, epoch, cursor, raw if raw is not None else {"cursor": cursor}
    )


async def drain(store):
    """Acknowledge outbox items in the same order a single sender would."""
    delivered = []
    while items := await store.pending_outbox(now=float("inf")):
        for item in items:
            delivered.append(item)
            await store.delivered_outbox(item["id"], 1000 + item["id"])
    return delivered


async def test_concurrent_duplicate_message_has_one_operation(store):
    binding = await bind(store)
    results = await asyncio.gather(
        store.enqueue(100, 20, 30, "Run the job"),
        store.enqueue(100, 20, 30, "Run the job"),
    )
    assert sum(result is not None for result in results) == 1
    rows = await store.list_inbox(binding["session_id"])
    assert len(rows) == 1
    assert rows[0]["state"] == "queued"
    assert rows[0]["operation_id"]
    assert rows[0]["binding_revision"] == binding["revision"]


async def test_pin_is_idempotent_and_cross_project_rebind_is_blocked(store):
    binding = await bind(store)
    assert await bind(store) == binding
    assert len(await store.list_sessions()) == 1
    await store.enqueue(100, 20, 30, "Do alpha work")
    with pytest.raises(BusySession):
        await bind(store, project="beta")
    assert await store.get_binding(20) == binding
    assert len(await store.list_sessions()) == 1


async def test_unpin_preserves_accepted_work_and_frozen_routing(store):
    old = await bind(store)
    item = await store.enqueue(100, 20, 30, "Original project")
    inactive = await store.unpin(20)
    assert not inactive["active"]
    assert await store.get_binding(20) is None
    assert await store.enqueue(101, 20, 30, "No longer accepted") is None
    assert await store.next_queued(old["session_id"]) == item
    with pytest.raises(BusySession):
        await bind(store, project="beta")
    await store.begin_dispatch(100, {"request": "operation"})
    await store.finish_inbox(100, "completed")
    new = await bind(store, project="beta")
    assert new["session_id"] != old["session_id"]
    assert new["revision"] > old["revision"]
    frozen = (await store.list_inbox(old["session_id"]))[0]
    assert frozen["session_id"] == item["session_id"]
    assert frozen["binding_revision"] == item["binding_revision"]
    assert (await store.get_session(old["session_id"]))["project_key"] == "alpha"


async def test_repin_same_project_reactivates_existing_session(store):
    first = await bind(store)
    await store.unpin(20)
    second = await bind(store)
    assert second["active"]
    assert second["session_id"] == first["session_id"]
    assert second["revision"] > first["revision"]


async def test_dispatch_serializes_each_session_but_not_other_sessions(store):
    first, second = await bind(store), await bind(store, channel=21)
    await store.enqueue(100, 20, 30, "First")
    await store.enqueue(101, 20, 30, "Second")
    await store.enqueue(102, 21, 30, "Independent")
    with pytest.raises(BusySession):
        await store.begin_dispatch(101, {})
    await store.begin_dispatch(100, {"epoch": "epoch-one"})
    assert await store.next_queued(first["session_id"]) is None
    with pytest.raises(BusySession):
        await store.begin_dispatch(101, {})
    await store.begin_dispatch(102, {})
    assert (await store.list_inbox(second["session_id"]))[0]["state"] == "dispatching"
    await store.finish_inbox(100, "completed")
    assert (await store.next_queued(first["session_id"]))["message_id"] == 101


async def test_restart_marks_only_interrupted_dispatches_uncertain(tmp_path):
    path = tmp_path / "recovery.sqlite3"
    first = await Store.open(path)
    try:
        binding = await bind(first)
        other = await bind(first, channel=21)
        item = await first.enqueue(100, 20, 30, "Possibly sent")
        await first.enqueue(101, 20, 30, "Still queued")
        await first.enqueue(102, 21, 30, "Known accepted")
        await first.begin_dispatch(100, {"before_cursor": "opaque-A"})
        await first.begin_dispatch(102, {})
        await first.finish_inbox(102, "accepted", {"prompt_id": "prompt-two"})
    finally:
        await first.close()
    recovered = await Store.open(path)
    try:
        assert await recovered.recover_dispatching() == 1
        assert await recovered.recover_dispatching() == 0
        rows = await recovered.list_inbox(binding["session_id"])
        assert [row["state"] for row in rows] == ["uncertain", "queued"]
        assert rows[0]["operation_id"] == item["operation_id"]
        assert rows[0]["operation_context"] == {"before_cursor": "opaque-A"}
        assert await recovered.next_queued(binding["session_id"]) is None
        assert (await recovered.list_inbox(other["session_id"]))[0][
            "state"
        ] == "accepted"
        with pytest.raises(BusySession):
            await recovered.rotate_session(20)
    finally:
        await recovered.close()


async def test_rotation_preserves_history_and_requires_no_open_work(store):
    old = await bind(store)
    await store.set_runtime(old["session_id"], "old-upstream", "e1", "opaque", {"a": 1})
    await store.enqueue(100, 20, 30, "Pending")
    with pytest.raises(BusySession):
        await store.rotate_session(20)
    await store.finish_inbox(100, "failed", {"reason": "cancelled before sending"})
    fresh = await store.rotate_session(20)
    assert fresh["id"] != old["session_id"]
    assert fresh["upstream_id"] is None
    assert (await store.get_binding(20))["session_id"] == fresh["id"]
    assert (await store.get_session(old["session_id"]))["snapshot"] == {"a": 1}
    assert len(await store.list_sessions()) == 2


async def test_raw_event_and_resume_checkpoint_survive_restart(tmp_path):
    path = tmp_path / "events.sqlite3"
    first = await Store.open(path)
    try:
        binding = await bind(first)
        received = await event(
            first, binding["session_id"], "opaque/Z", {"type": "delta", "text": "hello"}
        )
    finally:
        await first.close()
    recovered = await Store.open(path)
    try:
        session = await recovered.get_session(binding["session_id"])
        assert session["cursor"] == "opaque/Z"
        pending = await recovered.pending_events()
        assert pending == [received]
        assert pending[0]["raw"]["text"] == "hello"
    finally:
        await recovered.close()


async def test_duplicate_event_never_rewinds_checkpoint(store):
    binding = await bind(store)
    session_id = binding["session_id"]
    first = await event(store, session_id, "opaque-Z", {"n": 1})
    await event(store, session_id, "opaque-A", {"n": 2})
    replay = await store.persist_event(session_id, "epoch-one", "opaque-Z", {"n": 1})
    assert replay["id"] == first["id"]
    assert (await store.get_session(session_id))["cursor"] == "opaque-A"
    with pytest.raises(StorageError):
        await store.persist_event(session_id, "epoch-one", "opaque-Z", {"n": 99})
    assert len(await store.pending_events()) == 2


async def test_epoch_change_resets_cursor_and_fences_old_stream(store):
    session_id = (await bind(store))["session_id"]
    await event(store, session_id, "old-cursor")
    changed = await store.set_runtime(session_id, "new-upstream", "epoch-two")
    assert changed["cursor"] is None
    with pytest.raises(StorageError):
        await store.persist_event(session_id, "epoch-one", "stale", {})
    assert (await store.get_session(session_id))["cursor"] is None
    await store.persist_event(session_id, "epoch-two", "old-cursor", {})
    assert len(await store.pending_events()) == 2


async def test_processing_is_atomic_and_retry_does_not_duplicate_effects(store):
    session_id = (await bind(store))["session_id"]
    received = await event(store, session_id, "one")
    with pytest.raises(KeyError):
        await store.finish_event(
            received["id"],
            [{"content": "would have been sent"}, {}],
            buffer_append=("text", "must roll back"),
        )
    assert await store.pending_outbox() == []
    assert await store.get_text(session_id, "text") == ""
    assert len(await store.pending_events()) == 1
    await store.finish_event(received["id"], [{"content": "one actual message"}])
    await store.finish_event(received["id"], [{"content": "one actual message"}])
    assert await store.pending_events() == []
    assert [row["content"] for row in await drain(store)] == ["one actual message"]


async def test_events_cannot_process_out_of_order_within_session(store):
    session_id = (await bind(store))["session_id"]
    first = await event(store, session_id, "one")
    second = await event(store, session_id, "two")
    with pytest.raises(StorageError):
        await store.finish_event(second["id"], [], buffer_flush="text")
    await store.finish_event(first["id"], [], buffer_append=("text", "Hello"))
    await store.finish_event(second["id"], [], buffer_flush="text")
    assert [row["content"] for row in await drain(store)] == ["Hello"]


async def test_buffer_flush_rolls_back_with_output_and_processed_marker(store):
    session_id = (await bind(store))["session_id"]
    first = await event(store, session_id, "one")
    await store.finish_event(first["id"], [], buffer_append=("text", "original"))
    second = await event(store, session_id, "two")
    with pytest.raises(KeyError):
        await store.finish_event(
            second["id"], [{}], buffer_append=("text", "+new"), buffer_flush="text"
        )
    assert await store.get_text(session_id, "text") == "original"
    assert await store.pending_outbox() == []
    await store.finish_event(
        second["id"], [], buffer_append=("text", "+new"), buffer_flush="text"
    )
    assert await store.get_text(session_id, "text") == ""
    assert [row["content"] for row in await drain(store)] == ["original+new"]


async def test_buffer_survives_restart_and_flushes_deterministic_chunks(tmp_path):
    path = tmp_path / "buffer.sqlite3"
    text = "A" * 1900 + "😀" * 1000 + "\nend"
    first = await Store.open(path)
    try:
        session_id = (await bind(first))["session_id"]
        received = await event(first, session_id, "delta")
        await first.finish_event(received["id"], [], buffer_append=("body", text))
        await first.finish_event(received["id"], [], buffer_append=("body", text))
    finally:
        await first.close()
    recovered = await Store.open(path)
    try:
        assert await recovered.get_text(session_id, "body") == text
        finished = await event(recovered, session_id, "finished")
        await recovered.finish_event(finished["id"], [], buffer_flush="body")
        await recovered.finish_event(finished["id"], [], buffer_flush="body")
        chunks = await drain(recovered)
        assert "".join(row["content"] for row in chunks) == text
        assert all(
            len(row["content"].encode("utf-16-le")) // 2 <= 1900 for row in chunks
        )
        assert len({row["key"] for row in chunks}) == len(chunks)
        assert await recovered.get_text(session_id, "body") == ""
        empty = await event(recovered, session_id, "empty")
        await recovered.finish_event(empty["id"], [], buffer_flush="body")
        assert await recovered.pending_outbox() == []
    finally:
        await recovered.close()


async def test_outbox_failure_preserves_order_and_does_not_block_other_channel(store):
    first = await store.add_outbox("chunk-1", 20, "first")
    second = await store.add_outbox("chunk-2", 20, "second")
    other = await store.add_outbox("other", 21, "independent")
    assert [row["id"] for row in await store.pending_outbox()] == [
        first["id"],
        other["id"],
    ]
    await store.retry_outbox(first["id"], "connection reset", 60)
    assert [row["id"] for row in await store.pending_outbox()] == [other["id"]]
    retry = (await store.pending_outbox(now=float("inf")))[0]
    assert retry["attempts"] == 1
    assert retry["last_error"] == "connection reset"
    await store.delivered_outbox(first["id"], 999)
    await store.delivered_outbox(first["id"], 998)
    assert (await store.add_outbox("chunk-1", 20, "first"))["discord_message_id"] == 999
    ready = await store.pending_outbox()
    assert [row["id"] for row in ready] == [second["id"], other["id"]]


async def test_outbox_key_cannot_silently_represent_different_content(store):
    original = await store.add_outbox("one", 20, "original", {"kind": "answer"})
    assert await store.add_outbox("one", 20, "original", {"kind": "answer"}) == original
    with pytest.raises(StorageError):
        await store.add_outbox("one", 20, "replacement", {"kind": "answer"})
    assert (await store.pending_outbox())[0]["content"] == "original"


async def test_question_answer_survives_restart_without_premature_resolution(tmp_path):
    path = tmp_path / "questions.sqlite3"
    first = await Store.open(path)
    try:
        session_id = (await bind(first))["session_id"]
        received = await event(first, session_id, "question")
        await first.finish_event(
            received["id"],
            [{"content": "Which option?"}],
            question={"upstream_id": "q-one", "payload": {"choices": ["yes", "no"]}},
        )
        question = (await first.questions(session_id))[0]
        answering = await first.set_question_answer(
            question["id"], {"choice": "yes"}, {"request_id": "answer-one"}
        )
        assert answering["status"] == "answering"
    finally:
        await first.close()
    recovered = await Store.open(path)
    try:
        question = await recovered.get_question(question["id"])
        assert question["status"] == "answering"
        assert question["answer"] == {"choice": "yes"}
        assert question["operation_context"] == {"request_id": "answer-one"}
        with pytest.raises(BusySession):
            await recovered.set_question_answer(question["id"], "different answer", {})
        with pytest.raises(BusySession):
            await bind(recovered, project="beta")
        with pytest.raises(BusySession):
            await recovered.rotate_session(20)
        await recovered.enqueue(100, 20, 30, "Later prompt")
        assert await recovered.next_queued(session_id) is None
        await recovered.resolve_question(question["id"])
        assert await recovered.questions(session_id) == []
        assert (await recovered.next_queued(session_id))["message_id"] == 100
    finally:
        await recovered.close()


async def test_replayed_question_does_not_reopen_acknowledged_answer(store):
    session_id = (await bind(store))["session_id"]
    question = {"upstream_id": "q", "payload": {"text": "Continue?"}}
    first = await event(store, session_id, "one")
    await store.finish_event(first["id"], [], question=question)
    local_id = (await store.questions(session_id))[0]["id"]
    second = await event(store, session_id, "two")
    await store.finish_event(second["id"], [], resolved_question_id=local_id)
    third = await event(store, session_id, "three")
    await store.finish_event(third["id"], [], question=question)
    assert (await store.get_question(local_id))["status"] == "resolved"


async def test_completion_matches_prompt_and_late_http_ack_cannot_regress(store):
    session_id = (await bind(store))["session_id"]
    await store.enqueue(100, 20, 30, "Our prompt")
    await store.begin_dispatch(100, {})
    await store.finish_inbox(100, "accepted", {"prompt_id": "our-prompt"})
    unrelated = await event(store, session_id, "other-turn")
    await store.finish_event(unrelated["id"], [], turn_completed="terminal-prompt")
    assert (await store.list_inbox(session_id))[0]["state"] == "accepted"
    unknown = await event(store, session_id, "unidentified-turn")
    await store.finish_event(unknown["id"], [], turn_completed=True)
    assert (await store.list_inbox(session_id))[0]["state"] == "accepted"
    completed = await event(store, session_id, "our-turn")
    await store.finish_event(completed["id"], [], turn_completed="our-prompt")
    assert (await store.list_inbox(session_id))[0]["state"] == "completed"
    late = await store.finish_inbox(100, "accepted", {"prompt_id": "our-prompt"})
    assert late["state"] == "completed"


async def test_early_completion_does_not_guess_unacknowledged_prompt_identity(store):
    session_id = (await bind(store))["session_id"]
    await store.enqueue(100, 20, 30, "Submitting")
    await store.begin_dispatch(100, {})
    completed = await event(
        store, session_id, "done", {"prompt_id": "p", "type": "done"}
    )
    await store.finish_event(completed["id"], [], turn_completed="p")
    assert (await store.list_inbox(session_id))[0]["state"] == "dispatching"
    # The runtime must reconcile this persisted completion after it learns
    # the prompt identity; storage must not guess which external turn it was.
    await store.finish_inbox(100, "accepted", {"prompt_id": "p"})
    await store.finish_inbox(100, "completed")
    assert (await store.list_inbox(session_id))[0]["state"] == "completed"


async def test_failed_item_allows_explicit_recovery_but_not_late_acceptance(store):
    await bind(store)
    await store.enqueue(100, 20, 30, "Rejected")
    await store.begin_dispatch(100, {})
    await store.finish_inbox(100, "failed", {"error": "rejected"})
    assert (await store.finish_inbox(100, "accepted"))["state"] == "failed"
    assert (await store.finish_inbox(100, "queued", {"explicit_retry": True}))[
        "state"
    ] == "queued"
    await store.begin_dispatch(100, {})
    await store.finish_inbox(100, "failed")
    assert (
        await store.finish_inbox(100, "completed", {"operator_acknowledged": True})
    )["state"] == "completed"


async def test_explicit_retry_rotates_identity_and_preserves_prior_attempt(store):
    binding = await bind(store)
    original = await store.enqueue(100, 20, 30, "Explicitly repeat this")
    old_context = {
        "daemon_epoch": "epoch",
        "window": "window",
        "operation": original["operation_id"],
    }
    old_result = {"error": "rejected before admission"}
    await store.begin_dispatch(100, old_context)
    await store.finish_inbox(100, "failed", old_result)
    retry = await store.requeue_inbox(100)
    assert retry["operation_id"] != original["operation_id"]
    assert retry["operation_context"] is None and retry["result"] is None
    assert retry["state"] == "queued"
    assert retry["session_id"] == binding["session_id"]
    assert retry["binding_revision"] == original["binding_revision"]
    assert retry["content"] == original["content"]
    attempts = await store.list_inbox_attempts(100)
    assert len(attempts) == 1
    assert attempts[0]["operation_id"] == original["operation_id"]
    assert attempts[0]["operation_context"] == old_context
    assert attempts[0]["result"] == old_result
    assert attempts[0]["state"] == "failed"
    assert (await store.requeue_inbox(100))["operation_id"] == retry["operation_id"]
    assert len(await store.list_inbox_attempts(100)) == 1
    await store.begin_dispatch(100, {"operation": retry["operation_id"]})
    await store.recover_dispatching()
    assert (await store.get_inbox(100))["operation_id"] == retry["operation_id"]
    assert len(await store.list_inbox_attempts(100)) == 1
    third = await store.requeue_inbox(100)
    assert third["operation_id"] not in {
        original["operation_id"],
        retry["operation_id"],
    }
    assert [row["state"] for row in await store.list_inbox_attempts(100)] == [
        "failed",
        "uncertain",
    ]


@pytest.mark.parametrize("state", ["dispatching", "accepted", "completed"])
async def test_explicit_retry_cannot_replace_live_or_completed_operation(store, state):
    await bind(store)
    original = await store.enqueue(100, 20, 30, "One operation")
    await store.begin_dispatch(100, {})
    if state != "dispatching":
        await store.finish_inbox(100, state)
    with pytest.raises(StorageError):
        await store.requeue_inbox(100)
    assert (await store.get_inbox(100))["operation_id"] == original["operation_id"]
    assert await store.list_inbox_attempts(100) == []


async def test_definite_answer_rejection_only_resets_matching_attempt(store):
    session_id = (await bind(store))["session_id"]
    await store.reconcile_snapshot(
        session_id,
        "upstream",
        "epoch",
        "one",
        {},
        questions=[{"upstream_id": "q", "payload": {"text": "Continue?"}}],
    )
    question_id = (await store.questions(session_id))[0]["id"]
    await store.set_question_answer(question_id, "yes", {"operation": "first"})
    assert not await store.reject_question_answer(question_id, "unrelated")
    assert (await store.get_question(question_id))["status"] == "answering"
    assert await store.reject_question_answer(question_id, "first")
    rejected = await store.get_question(question_id)
    assert rejected["status"] == "pending"
    assert rejected["answer"] == "yes"
    assert rejected["operation_context"] == {"operation": "first"}
    await store.set_question_answer(question_id, "no", {"operation": "second"})
    assert not await store.reject_question_answer(question_id, "first")
    current = await store.get_question(question_id)
    assert current["status"] == "answering" and current["answer"] == "no"
    await store.resolve_question(question_id)
    assert not await store.reject_question_answer(question_id, "second")
    assert (await store.get_question(question_id))["status"] == "resolved"


async def test_snapshot_reconciles_questions_without_losing_in_flight_answer(store):
    session_id = (await bind(store))["session_id"]
    await store.enqueue(100, 20, 30, "Work")
    await store.begin_dispatch(100, {})
    await store.finish_inbox(100, "accepted", {"prompt_id": "our-prompt"})
    pending = {"upstream_id": "q", "payload": {"text": "Continue?"}}
    await store.reconcile_snapshot(
        session_id,
        "upstream",
        "epoch",
        "one",
        {"status": "question"},
        questions=[pending],
        completed_prompt_ids=["unrelated-prompt"],
    )
    question = (await store.questions(session_id))[0]
    await store.set_question_answer(question["id"], "yes", {"request": "answer"})
    await store.reconcile_snapshot(
        session_id,
        "upstream",
        "epoch",
        "two",
        {"status": "question"},
        questions=[pending],
    )
    assert (await store.get_question(question["id"]))["status"] == "answering"
    assert (await store.get_inbox(100))["state"] == "accepted"
    output = {
        "key": "history:answer",
        "content": "Done",
        "metadata": {"kind": "answer"},
    }
    for _ in range(2):
        await store.reconcile_snapshot(
            session_id,
            "upstream",
            "epoch",
            "three",
            {"status": "idle"},
            messages=[output],
            questions=[],
            completed_prompt_ids=["our-prompt"],
        )
    assert (await store.get_inbox(100))["state"] == "completed"
    assert (await store.get_question(question["id"]))["status"] == "resolved"
    assert (await store.get_question(question["id"]))["answer"] == "yes"
    assert (await store.get_session(session_id))["snapshot"] == {"status": "idle"}
    assert [row["content"] for row in await drain(store)] == ["Done"]


async def test_snapshot_failure_rolls_back_checkpoint_and_all_derived_effects(store):
    session_id = (await bind(store))["session_id"]
    await store.reconcile_snapshot(
        session_id,
        "upstream",
        "epoch",
        "one",
        {"version": 1},
        questions=[{"upstream_id": "original", "payload": {"text": "Old?"}}],
    )
    original = await store.questions(session_id)
    with pytest.raises(KeyError):
        await store.reconcile_snapshot(
            session_id,
            "changed",
            "epoch-new",
            "two",
            {"version": 2},
            messages=[{"key": "new-output", "content": "Must roll back"}],
            questions=[{"upstream_id": "new", "payload": {}}, {}],
        )
    session = await store.get_session(session_id)
    assert session["upstream_id"] == "upstream"
    assert session["cursor"] == "one"
    assert session["snapshot"] == {"version": 1}
    assert await store.questions(session_id) == original
    assert await store.pending_outbox() == []


async def test_snapshot_closes_early_completion_after_http_identity_is_known(store):
    session_id = (await bind(store))["session_id"]
    await store.enqueue(100, 20, 30, "Fast work")
    await store.begin_dispatch(100, {})
    await store.reconcile_snapshot(
        session_id, "upstream", "epoch", "done", {}, completed_prompt_ids=["prompt"]
    )
    assert (await store.get_inbox(100))["state"] == "dispatching"
    await store.finish_inbox(100, "accepted", {"prompt_id": "prompt"})
    await store.reconcile_snapshot(
        session_id, "upstream", "epoch", "done", {}, completed_prompt_ids=["prompt"]
    )
    assert (await store.get_inbox(100))["state"] == "completed"
    assert (await store.finish_inbox(100, "accepted"))["state"] == "completed"


async def test_question_reply_lookup_uses_durable_discord_message_identity(store):
    session_id = (await bind(store))["session_id"]
    question_id = f"{session_id}:q"
    await store.reconcile_snapshot(
        session_id,
        "upstream",
        "epoch",
        "question",
        {},
        questions=[
            {"id": question_id, "upstream_id": "q", "payload": {"text": "Which?"}}
        ],
        messages=[
            {
                "key": "question:q",
                "content": "Which?",
                "metadata": {"question_id": question_id},
            }
        ],
    )
    assert await store.question_by_discord_message(1234) is None
    outbox = (await store.pending_outbox())[0]
    await store.delivered_outbox(outbox["id"], 1234)
    question = await store.question_by_discord_message(1234)
    assert question["id"] == question_id
    assert question["status"] == "pending"
    await store.resolve_question(question_id)
    assert (await store.question_by_discord_message(1234))["status"] == "resolved"
    assert await store.question_by_discord_message(5678) is None
