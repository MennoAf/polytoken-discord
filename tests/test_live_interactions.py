"""Native approval roundtrips through the gateway with a loopback model."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from test_live_engine import deliver_pending, reconcile_until_completed
from test_runtime import MockModelReply, NativeHarness
from test_runtime import native_daemon as native_daemon

from polytoken_discord.config import Project, Settings
from polytoken_discord.engine import Engine
from polytoken_discord.storage import Store

GOAL_SUMMARY = "Verify explicit goal approval reaches the native runtime."


@dataclass
class InteractionHarness:
    native: NativeHarness
    engine: Engine
    session_id: str
    sent: list[dict[str, Any]]

    async def submit(self, prompt: str) -> None:
        assert await self.engine.accept(100, 20, 30, prompt)
        snapshot = await self.native.runtime.snapshot(self.native.session)
        item = await self.engine.store.next_queued(self.session_id)
        await self.engine._dispatch(self.native.session, snapshot, item)
        assert (await self.engine.store.get_inbox(100))["state"] == "accepted"

    async def wait_for_question(self):
        for _ in range(200):
            row = await self.engine.store.get_session(self.session_id)
            snapshot = await self.engine._reconcile(
                row,
                self.native.session,
                force_history=True,
            )
            if snapshot.pending_interrogatives:
                question = snapshot.pending_interrogatives[0]
                local = (await self.engine.store.questions(self.session_id))[0]
                return question, local
            if not snapshot.busy:
                history = await self.native.runtime.history(self.native.session)
                tool_schemas = [
                    tool
                    for body in self.native.provider_requests
                    for tool in body.get("tools", [])
                    if tool.get("function", {}).get("name")
                    in {"propose_goal", "write_plan", "handoff_plan"}
                ]
                raise AssertionError(
                    "Native turn ended without an interrogative: "
                    + json.dumps({"history": history, "tools": tool_schemas})
                )
            await asyncio.sleep(0.05)
        history = await self.native.runtime.history(self.native.session)
        state = await self.native.runtime._request_json(
            self.native.session, "GET", "/state"
        )
        raise AssertionError(
            "Native turn did not expose an interrogative: "
            + json.dumps(
                {
                    "turn": snapshot.raw.get("turn"),
                    "history": history,
                    "pending": state.get("pending_interrogatives"),
                    "provider_wait": state.get("main_provider_wait"),
                    "request_count": len(self.native.provider_requests),
                }
            )
        )

    async def recreate_engine(self) -> None:
        """Drop bridge memory while retaining the running native approval."""
        previous = self.engine
        await previous.runtime.close()
        await previous.store.close()
        store = await Store.open(previous.settings.database)
        self.engine = Engine(
            previous.settings,
            store,
            previous.runtime,
            previous.sender,
        )
        connection = await previous.runtime.discover(self.native.session.session_id)
        self.engine.connections[self.session_id] = connection


@pytest_asyncio.fixture
async def interaction_engine(native_daemon: NativeHarness):
    native = native_daemon
    project = native.root / "project"
    settings = Settings(
        guild_id=10,
        owner_ids=frozenset({30}),
        token_env="UNUSED_TEST_TOKEN",
        binary=Path(native.runtime.binary),
        expected_version=native.runtime.expected_version,
        max_sessions=1,
        cli_timeout_seconds=30,
        database=native.root / "interactions.sqlite3",
        projects={"smoke": Project("smoke", project)},
    )
    store = await Store.open(settings.database)
    sent = []

    async def sender(item):
        sent.append(item)
        return 10_000 + len(sent)

    harness = None
    try:
        binding = await store.pin(10, 20, "smoke", str(project))
        session_id = binding["session_id"]
        initial = await native.runtime.snapshot(native.session)
        await store.set_runtime(session_id, native.session.session_id, initial.epoch)
        engine = Engine(settings, store, native.runtime, sender)
        engine.connections[session_id] = native.session
        harness = InteractionHarness(native, engine, session_id, sent)
        yield harness
    finally:
        await (harness.engine.store if harness else store).close()


@pytest.mark.parametrize(
    ("accepted", "restart_pending"),
    [(True, False), (False, False), (True, True)],
)
async def test_live_goal_proposal_approval_roundtrip(
    interaction_engine, accepted, restart_pending
):
    h = interaction_engine
    h.native.provider_replies.extend(
        [
            MockModelReply(
                tool_name="propose_goal",
                arguments={"summary": GOAL_SUMMARY},
            ),
            MockModelReply(text="Native goal approval was received."),
        ]
    )
    await h.submit("Propose the local test goal and await explicit approval.")
    question, local = await h.wait_for_question()
    assert question.kind == "goal_proposal"
    assert question.detail["type"] == "interrogative"
    assert question.detail["interrogative_type"] == "goal_proposal"
    assert question.detail["goal_proposal"]["proposed_summary"] == GOAL_SUMMARY
    assert "goal_proposal_answer" in question.allowed_responses or not (
        question.allowed_responses
    )

    await deliver_pending(h.engine)
    assert any(GOAL_SUMMARY in item["content"] for item in h.sent)
    if restart_pending:
        original_id = local["id"]
        delivered_count = len(h.sent)
        await h.recreate_engine()
        question, local = await h.wait_for_question()
        assert local["id"] == original_id
        assert await h.engine.store.pending_outbox() == []
        assert len(h.sent) == delivered_count
    await h.engine.answer(20, local["id"], "yes" if accepted else "no")
    stored = await h.engine.store.get_question(local["id"])
    assert stored["answer"] == {
        "kind": "goal_proposal_answer",
        "accepted": accepted,
    }
    assert stored["status"] == "resolved"

    await reconcile_until_completed(h.engine, h.session_id, 100, h.native)
    await deliver_pending(h.engine)
    assert any(
        "Native goal approval was received." in item["content"] for item in h.sent
    )
    snapshot = await h.native.runtime.snapshot(h.native.session)
    assert not snapshot.pending_interrogatives
    goal_status = await h.native.runtime._request_json(h.native.session, "GET", "/goal")
    goal = goal_status.get("current_goal")
    if accepted:
        assert goal["summary"] == GOAL_SUMMARY
        assert goal["source"] == "model"
    else:
        assert goal is None


async def test_live_structured_question_roundtrip(interaction_engine):
    h = interaction_engine
    question_input = {
        "questions": [
            {
                "id": "color",
                "question": "Which color should the test use?",
                "context": "This isolated test records a color without changing files.",
                "mode": "single_select",
                "allow_free_text": True,
                "options": [
                    {
                        "id": "blue",
                        "label": "Blue",
                        "description": "Choose the blue sample.",
                    },
                    {
                        "id": "green",
                        "label": "Green",
                        "description": "Choose the green sample.",
                    },
                ],
            }
        ]
    }
    h.native.provider_replies.extend(
        [
            MockModelReply(tool_name="ask_user_question", arguments=question_input),
            MockModelReply(text="Native structured answer was received."),
        ]
    )
    await h.submit("Ask the local structured question and wait for the answer.")
    question, local = await h.wait_for_question()
    assert question.kind == "ask_user_question"
    assert question.detail["type"] == "ask_user_question"
    await deliver_pending(h.engine)
    assert any("Which color" in item["content"] for item in h.sent)
    await h.engine.answer(20, local["id"], "blue")
    stored = await h.engine.store.get_question(local["id"])
    assert stored["answer"] == {
        "kind": "ask_user_question_answers",
        "answers": [{"question_id": "color", "selected_option_ids": ["blue"]}],
    }
    assert stored["status"] == "resolved"
    await reconcile_until_completed(h.engine, h.session_id, 100, h.native)
    await deliver_pending(h.engine)
    assert any("Native structured answer was received." in x["content"] for x in h.sent)


@pytest.mark.parametrize("granted", [True, False])
async def test_live_external_file_permission_roundtrip(interaction_engine, granted):
    h = interaction_engine
    outside = h.native.root / "permission-fixture.txt"
    sentinel = "ISOLATED_APPROVAL_FIXTURE_CONTENT"
    await asyncio.to_thread(outside.write_text, sentinel)
    h.native.provider_replies.extend(
        [
            MockModelReply(tool_name="file_read", arguments={"path": str(outside)}),
            MockModelReply(text="Native permission decision was received."),
        ]
    )
    await h.submit("Ask for permission to read the isolated file outside the project.")
    question, local = await h.wait_for_question()
    assert question.kind == "permission"
    assert question.detail["type"] == "interrogative"
    assert question.detail["interrogative_type"] == "permission"
    await deliver_pending(h.engine)
    assert any(str(outside) in item["content"] for item in h.sent)
    await h.engine.answer(20, local["id"], "yes" if granted else "no")
    stored = await h.engine.store.get_question(local["id"])
    assert stored["answer"] == {"kind": "permission_answer", "granted": granted}
    assert stored["status"] == "resolved"
    await reconcile_until_completed(h.engine, h.session_id, 100, h.native)
    history = await h.native.runtime.history(h.native.session)
    results = [item for item in history if item["body"]["type"] == "tool_result"]
    assert (sentinel in json.dumps(results)) is granted


@pytest.mark.parametrize(
    ("response", "decision", "expected_facet"),
    [
        ("implement_current_context", "implement_current_context", "execute"),
        (
            "refuse: Add a rollback step.",
            {"refuse": {"feedback": "Add a rollback step."}},
            "plan",
        ),
    ],
)
async def test_live_plan_handoff_roundtrip(
    interaction_engine, response, decision, expected_facet
):
    h = interaction_engine
    await h.native.runtime._request_json(
        h.native.session, "POST", "/facet", body={"facet": "plan"}
    )
    plan = "# Isolated approval test\n\nReview the native plan and record acceptance."
    h.native.provider_replies.extend(
        [
            MockModelReply(tool_name="write_plan", arguments={"content": plan}),
            MockModelReply(tool_name="handoff_plan", arguments={"facet": "execute"}),
            MockModelReply(text="Native plan handoff was received."),
        ]
    )
    await h.submit("Write the local test plan and request an explicit handoff.")
    question, local = await h.wait_for_question()
    assert question.kind == "plan_handoff", question.detail
    assert question.detail["type"] == "interrogative"
    assert question.detail["interrogative_type"] == "plan_handoff"
    assert plan in question.detail["plan_handoff"]["plan_text"]
    await deliver_pending(h.engine)
    assert any("Isolated approval test" in item["content"] for item in h.sent)
    await h.engine.answer(20, local["id"], response)
    stored = await h.engine.store.get_question(local["id"])
    assert stored["answer"] == {
        "kind": "plan_handoff_answer",
        "decision": decision,
    }
    assert stored["status"] == "resolved"
    await reconcile_until_completed(h.engine, h.session_id, 100, h.native)
    state = await h.native.runtime._request_json(h.native.session, "GET", "/state")
    assert state["active_facet"] == expected_facet
    snapshot = await h.native.runtime.snapshot(h.native.session)
    assert snapshot.selections.facet == expected_facet
    if isinstance(decision, dict):
        history = await h.native.runtime.history(h.native.session)
        results = [item for item in history if item["body"]["type"] == "tool_result"]
        assert "Add a rollback step." in json.dumps(results)
