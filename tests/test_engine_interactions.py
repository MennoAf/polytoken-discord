"""Interaction delivery stays independent of public-history availability."""

from __future__ import annotations

from dataclasses import replace

import pytest
from test_engine import harness as harness
from test_live_engine import deliver_pending

from polytoken_discord.engine import interaction_payload
from polytoken_discord.runtime_types import (
    PendingInterrogative,
    RuntimeTransient,
    TurnTarget,
)


async def test_history_failure_cannot_hide_or_block_goal_approval(harness, monkeypatch):
    h = harness
    summary = "Approve the saved goal despite a temporary history failure."
    goal = PendingInterrogative(
        id="native-goal-question",
        kind="goal_proposal",
        display="Accept this goal?",
        detail={
            "type": "interrogative",
            "interrogative_type": "goal_proposal",
            "question": "Accept this goal?",
            "goal_proposal": {
                "proposed_summary": summary,
                "title": "Accept this goal?",
                "action_labels": {"accept": "Accept goal", "reject": "Reject goal"},
            },
        },
    )
    h.runtime.state = replace(
        h.runtime.state,
        turn=TurnTarget(1, "goal-prompt", "waiting_for_input"),
        pending_interrogatives=(goal,),
    )
    history_attempts = 0

    async def history_unavailable(_session):
        nonlocal history_attempts
        history_attempts += 1
        raise RuntimeTransient("History checkpoint unavailable.", code="history_read")

    monkeypatch.setattr(h.runtime, "history", history_unavailable)
    for _ in range(2):
        row = await h.store.get_session(h.sid)
        await h.engine._reconcile(row, h.runtime.session)
    assert history_attempts == 2
    questions = await h.store.questions(h.sid)
    assert len(questions) == 1
    assert (
        questions[0]["payload"]["detail"]["goal_proposal"]["proposed_summary"]
        == summary
    )
    await deliver_pending(h.engine)
    assert sum(summary in item["content"] for item in h.sent) == 1
    assert any("history could not be refreshed" in item["content"] for item in h.sent)
    await h.engine.answer(20, questions[0]["id"], "yes")
    assert h.runtime.responses[0][1] == {
        "kind": "goal_proposal_answer",
        "accepted": True,
    }
    assert (await h.store.get_question(questions[0]["id"]))["status"] == "resolved"


@pytest.mark.parametrize("source", ["typed", "public_preview"])
async def test_extension_review_context_survives_payload_and_outbox(harness, source):
    h = harness
    extension = {
        "extension_name": "isolated-capability-test",
        "manifest_summary": "Reads the project and invokes a local tool.",
        "capabilities": ["read_files", "shell"],
        "signature": {"status": "unsigned"},
    }
    question = PendingInterrogative(
        id="native-capability-question",
        kind="capability",
        display="Grant extension capabilities?",
        allowed_responses=("capability_answer", "cancel"),
        detail={
            "type": "interrogative",
            "interrogative_type": "capability",
            "question": "Grant extension capabilities?",
        },
        extension_context=extension if source == "typed" else None,
        raw={"preview": {"extension_context": extension}}
        if source == "public_preview"
        else {},
    )
    payload = interaction_payload(question)
    assert payload["preview"]["extension_context"] == extension
    h.runtime.state = replace(h.runtime.state, pending_interrogatives=(question,))
    await h.reconcile()
    persisted = (await h.store.questions(h.sid))[0]
    assert persisted["payload"]["preview"]["extension_context"] == extension
    await deliver_pending(h.engine)
    content = "\n".join(item["content"] for item in h.sent)
    for expected in (
        extension["extension_name"],
        extension["manifest_summary"],
        "read_files",
        "shell",
    ):
        assert expected in content


async def test_history_failure_without_pending_question_remains_a_visible_error(
    harness, monkeypatch
):
    h = harness

    async def history_unavailable(_session):
        raise RuntimeTransient("History cannot be read.", code="history_read")

    monkeypatch.setattr(h.runtime, "history", history_unavailable)
    with pytest.raises(RuntimeTransient):
        await h.reconcile()
    assert await h.store.questions(h.sid) == []
