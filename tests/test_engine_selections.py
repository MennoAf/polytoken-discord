"""Durable selection changes through Engine and SQLite, without native HTTP."""

from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest
import pytest_asyncio
from test_engine import FakeRuntime, wait_until
from test_engine import harness as harness

from polytoken_discord.engine import Engine
from polytoken_discord.runtime_types import (
    ActiveSelections,
    FacetOption,
    ModelOption,
    PendingInterrogative,
    RuntimeAmbiguous,
    RuntimeRejected,
    SelectionCatalog,
    SelectionChange,
    TurnTarget,
)
from polytoken_discord.storage import BusySession, Store


class SelectionRuntime(FakeRuntime):
    """Models state confirmation separately from a mutation acknowledgment."""

    def __init__(self, project):
        super().__init__(project)
        self.selection_calls = []
        self.catalog_calls = 0
        self.selection_error = None
        self.apply_before_error = False
        self.before_selection = None
        self.catalog = SelectionCatalog(
            self.state.epoch,
            "catalog-1",
            models=(
                ModelOption("smoke", "Smoke", "local", "openai"),
                ModelOption(
                    "smoke-alternate",
                    "Alternate",
                    "local",
                    "openai",
                    reasoning_kind="effort",
                    reasoning_levels=("low", "high"),
                ),
            ),
            facets=(FacetOption("execute"), FacetOption("plan")),
        )
        self.state = replace(
            self.state,
            state_selections=ActiveSelections("smoke", "execute"),
            raw={
                **self.state.raw,
                "actions": {"can_switch_selection": True, "can_submit_prompt": True},
            },
        )

    def set_active(self, model="smoke", facet="execute", effort=None):
        self.state = replace(
            self.state,
            state_selections=ActiveSelections(model, facet, effort),
        )

    async def selection_catalog(self, _session):
        self.catalog_calls += 1
        return self.catalog

    async def _select(self, session, kind, name, effort=None):
        self.selection_calls.append((session.session_id, kind, name, effort))
        if self.before_selection is not None:
            await self.before_selection()
        if self.selection_error is not None and not self.apply_before_error:
            raise self.selection_error
        current = self.state.selections
        if kind == "model":
            self.set_active(name, current.facet, effort)
        else:
            # A facet pin can change the active model as part of one native switch.
            self.set_active("smoke-alternate", name, "low")
        if self.selection_error is not None:
            raise self.selection_error
        return SelectionChange(resulting_cursor="observed-revision")

    async def select_model(self, session, name, *, reasoning_effort=None):
        return await self._select(session, "model", name, reasoning_effort)

    async def select_facet(self, session, name):
        return await self._select(session, "facet", name)


@pytest_asyncio.fixture
async def selection_harness(harness):
    runtime = SelectionRuntime(harness.runtime.session.project_dir)
    harness.runtime = runtime
    harness.engine.runtime = runtime
    harness.engine.connections[harness.sid] = runtime.session
    yield harness


@pytest.mark.parametrize(
    ("kind", "name", "effort"),
    [("model", "smoke-alternate", "high"), ("facet", "plan", None)],
)
async def test_selection_changes_keep_the_existing_native_conversation(
    selection_harness, kind, name, effort
):
    h = selection_harness
    original = await h.store.get_session(h.sid)

    async def assert_persisted_before_mutation():
        pending = await h.store.pending_selection(h.sid)
        assert pending["kind"] == kind
        assert pending["target"] == name
        assert pending["previous_selection"] == {
            "model": "smoke",
            "facet": "execute",
            "effort": None,
        }

    h.runtime.before_selection = assert_persisted_before_mutation
    result = await h.engine.change_selection(
        20, kind, name, effort, expected_session_id=h.sid
    )
    assert "Confirmed" in result
    current = await h.store.get_session(h.sid)
    assert current["id"] == original["id"]
    assert current["upstream_id"] == original["upstream_id"]
    assert (await h.store.get_binding(20))["session_id"] == h.sid
    assert h.runtime.selection_calls == [
        (h.runtime.session.session_id, kind, name, effort)
    ]
    assert await h.store.pending_selection(h.sid) is None
    assert (await h.store.selection_changes(h.sid))[0]["status"] == "confirmed"
    info = await h.engine.selection_info(20)
    assert info["current"][kind] == name
    if kind == "facet":
        assert info["current"]["model"] == "smoke-alternate"


@pytest.mark.parametrize("guard", ["turn", "question", "native_availability"])
async def test_selection_preflight_refuses_busy_native_state(selection_harness, guard):
    h = selection_harness
    if guard == "turn":
        h.runtime.state = replace(
            h.runtime.state, turn=TurnTarget(1, "active-prompt", "running")
        )
    elif guard == "question":
        h.runtime.state = replace(
            h.runtime.state,
            pending_interrogatives=(
                PendingInterrogative("pending-goal", "goal_proposal", "Approve goal?"),
            ),
        )
    else:
        h.runtime.state = replace(
            h.runtime.state,
            raw={**h.runtime.state.raw, "actions": {"can_switch_selection": False}},
        )
    with pytest.raises(BusySession):
        await h.engine.change_selection(20, "model", "smoke-alternate")
    assert h.runtime.selection_calls == []
    assert await h.store.selection_changes(h.sid) == []


@pytest.mark.parametrize("kind", ["model", "facet"])
async def test_unknown_selection_is_rejected_before_mutation(selection_harness, kind):
    h = selection_harness
    with pytest.raises(ValueError, match="Unknown"):
        await h.engine.change_selection(20, kind, "not-in-the-native-catalog")
    assert h.runtime.selection_calls == []
    assert await h.store.selection_changes(h.sid) == []


@pytest.mark.parametrize(("kind", "name"), [("model", "smoke"), ("facet", "execute")])
async def test_current_selection_is_a_true_noop(selection_harness, kind, name):
    h = selection_harness
    result = await h.engine.change_selection(20, kind, name)
    assert "unchanged" in result
    assert h.runtime.selection_calls == []
    assert await h.store.selection_changes(h.sid) == []


async def test_native_busy_race_is_definitively_rejected_and_clears_pending(
    selection_harness,
):
    h = selection_harness
    h.runtime.selection_error = RuntimeRejected(
        "A native turn started during the preflight.",
        code="turn_in_flight",
        status=409,
    )
    with pytest.raises(RuntimeRejected) as failure:
        await h.engine.change_selection(20, "model", "smoke-alternate")
    assert failure.value.code == "turn_in_flight"
    assert len(h.runtime.selection_calls) == 1
    assert await h.store.pending_selection(h.sid) is None
    assert (await h.store.selection_changes(h.sid))[0]["status"] == "rejected"


async def test_lost_switch_ack_is_confirmed_from_state_without_another_post(
    selection_harness,
):
    h = selection_harness
    h.runtime.selection_error = RuntimeAmbiguous("Response was lost.")
    h.runtime.apply_before_error = True
    result = await h.engine.change_selection(20, "model", "smoke-alternate", "high")
    assert "Confirmed" in result
    assert len(h.runtime.selection_calls) == 1
    assert await h.store.pending_selection(h.sid) is None
    change = (await h.store.selection_changes(h.sid))[0]
    assert change["status"] == "confirmed"
    assert change["result"]["observed"]["effort"] == "high"
    await h.reconcile()
    assert len(h.runtime.selection_calls) == 1


async def test_uncertain_selection_survives_restart_and_holds_queued_prompts(
    selection_harness,
):
    h = selection_harness
    h.runtime.selection_error = RuntimeAmbiguous("Connection lost before outcome.")
    with pytest.raises(RuntimeAmbiguous):
        await h.engine.change_selection(20, "model", "smoke-alternate")
    pending = await h.store.pending_selection(h.sid)
    assert pending is not None
    assert await h.engine.accept(100, 20, 30, "Wait for a known model.")
    await h.store.close()
    recovered_store = await Store.open(h.settings.database)
    fresh = Engine(h.settings, recovered_store, h.runtime, h.engine.sender)
    worker = None
    try:
        assert (await recovered_store.pending_selection(h.sid))["id"] == pending["id"]
        worker = asyncio.create_task(fresh._session_loop(h.sid))

        async def notice_saved():
            return any(
                "not confirmed" in item["content"]
                for item in await recovered_store.pending_outbox()
            )

        await wait_until(notice_saved)
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
        worker = None
        assert h.runtime.submissions == []
        assert len(h.runtime.selection_calls) == 1
        assert (await recovered_store.get_inbox(100))["state"] == "queued"

        # The operator chooses the current state after a local TUI change.
        stale = h.runtime.state
        fresh.snapshots[h.sid] = stale
        h.runtime.set_active("smoke", "plan", "low")
        snapshots_before = h.runtime.snapshot_count
        result = await fresh.recover_selection(20)
        assert h.runtime.snapshot_count > snapshots_before
        assert "smoke" in result and "plan" in result
        assert await recovered_store.pending_selection(h.sid) is None
        change = (await recovered_store.selection_changes(h.sid))[0]
        assert change["status"] == "acknowledged"
        assert change["result"]["observed"] == {
            "model": "smoke",
            "facet": "plan",
            "effort": "low",
        }
        assert len(h.runtime.selection_calls) == 1

        worker = asyncio.create_task(fresh._session_loop(h.sid))

        async def submitted_once():
            return (await recovered_store.get_inbox(100))["state"] == "accepted"

        await wait_until(submitted_once)
        assert len(h.runtime.submissions) == 1
        assert len(h.runtime.selection_calls) == 1
    finally:
        if worker is not None:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
        await fresh.close()
        await recovered_store.close()


async def test_stale_conversation_choice_is_rejected_before_any_runtime_read(
    selection_harness,
):
    h = selection_harness
    with pytest.raises(ValueError, match="changed conversations"):
        await h.engine.change_selection(
            20,
            "model",
            "smoke-alternate",
            expected_session_id="a-previous-conversation",
        )
    assert h.runtime.snapshot_count == 0
    assert h.runtime.catalog_calls == 0
    assert h.runtime.selection_calls == []
    assert await h.store.selection_changes(h.sid) == []
