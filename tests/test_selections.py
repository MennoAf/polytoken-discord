"""Native model/facet contracts: exact payloads, state, and busy guards."""

from __future__ import annotations

import asyncio
import json
import uuid

import pytest
import pytest_asyncio
from aiohttp import web
from test_runtime import EPOCH, sync_body
from test_runtime import daemon as daemon
from test_runtime import native_daemon as native_daemon

from polytoken_discord.runtime import parse_selection_catalog
from polytoken_discord.runtime_types import (
    ActiveSelections,
    OperationContext,
    RuntimeAmbiguous,
    RuntimeIncompatible,
    RuntimeRejected,
    SelectionChange,
)


def catalog_body():
    return {
        "version": 1,
        "daemon_epoch": EPOCH,
        "catalog_revision": "catalog-4",
        "models": [
            {
                "name": "registry-key",
                "label": "Provider / Display Name",
                "provider": "configured-provider",
                "api_type": "openai_chat_completions",
                "reasoning_capability": {
                    "type": "effort",
                    "levels": ["low", "high"],
                    "default_level": "low",
                    "can_disable": False,
                },
            }
        ],
        "facets": [
            {
                "name": "plan",
                "description": "Plan before implementation.",
                "model": "@mg:polytoken:plan_facet",
                "transitions": {"execute": True},
                "colors": {"light": [1, 2, 3], "dark": [4, 5, 6]},
            }
        ],
    }


async def test_catalog_returns_registry_identities_and_sanitized_metadata(daemon):
    runtime, session, handlers, seen, token = daemon
    body = catalog_body()
    body["private_configuration"] = {"credential": "do-not-copy-private-data"}
    handlers["/daemon-state"] = lambda *_: web.json_response(body)
    catalog = await runtime.selection_catalog(session)
    assert catalog.epoch == EPOCH and catalog.revision == "catalog-4"
    model = catalog.models[0]
    assert model.name == "registry-key"
    assert model.label == "Provider / Display Name"
    assert model.provider == "configured-provider"
    assert model.reasoning_levels == ("low", "high")
    assert model.default_reasoning_effort == "low"
    assert catalog.facets[0].model == "@mg:polytoken:plan_facet"
    assert catalog.facets[0].transitions == {"execute": True}
    assert "do-not-copy-private-data" not in repr(catalog)
    assert seen[-1]["method"] == "GET"
    assert seen[-1]["authorization"] == f"Bearer {token}"


async def test_state_selections_override_stale_sync_without_exporting_state_secrets(
    daemon,
):
    runtime, session, handlers, _, _ = daemon
    raw = sync_body()
    raw["selections"] = {"model": "old-model", "facet": "plan", "effort": "low"}
    raw["actions"] = {"can_switch_selection": True}
    handlers["/sync"] = lambda *_: web.json_response(raw)
    handlers["/state"] = lambda *_: web.json_response(
        {
            "active_model": "new-model",
            "active_facet": "execute",
            "active_reasoning_effort": "high",
            "pending_interrogatives": [],
            "env": {"PRIVATE_TOKEN": "do-not-copy"},
        }
    )
    snapshot = await runtime.snapshot(session)
    assert snapshot.selections == ActiveSelections("new-model", "execute", "high")
    assert snapshot.raw["selections"]["facet"] == "plan"
    assert "env" not in snapshot.raw
    assert snapshot.can_switch_selection
    raw["actions"]["can_switch_selection"] = False
    snapshot = await runtime.snapshot(session)
    assert not snapshot.busy
    assert not snapshot.can_switch_selection


async def test_known_native_turn_blocks_a_stale_true_selection_action(daemon):
    runtime, session, handlers, _, _ = daemon
    raw = sync_body()
    raw["actions"] = {"can_switch_selection": True}
    handlers["/sync"] = lambda *_: web.json_response(raw)
    handlers["/state"] = lambda *_: web.json_response(
        {"pending_interrogatives": [], "turn_in_flight": True}
    )
    snapshot = await runtime.snapshot(session)
    assert snapshot.turn is None
    assert not snapshot.can_switch_selection


async def test_selection_requests_use_native_payloads_without_fabricated_operation_context(
    daemon,
):
    runtime, session, handlers, seen, _ = daemon
    response = {"resulting_cursor": "12", "target_revision": "12"}
    handlers["/model"] = lambda *_: web.json_response(response)
    handlers["/facet"] = lambda *_: web.json_response(response)
    result = await runtime.select_model(
        session, "registry-key", reasoning_effort="high"
    )
    assert result == SelectionChange("12", "12")
    await runtime.select_facet(session, "plan")
    assert [entry["body"] for entry in seen] == [
        {"model": "registry-key", "reasoning_effort": "high"},
        {"facet": "plan"},
    ]
    assert all(entry["method"] == "POST" for entry in seen)
    assert all("operation_context" not in entry["body"] for entry in seen)


@pytest.mark.parametrize(
    ("status", "code", "expected_error"),
    [
        (401, "unauthorized", RuntimeRejected),
        (409, "turn_in_flight", RuntimeRejected),
        (409, "no_change", RuntimeRejected),
        (409, "edit_format_locked", RuntimeRejected),
        (400, "unknown_model", RuntimeRejected),
        (500, "persist_failed", RuntimeAmbiguous),
    ],
)
async def test_model_failure_is_typed_and_never_automatically_retried(
    daemon, status, code, expected_error
):
    runtime, session, handlers, seen, _ = daemon
    handlers["/model"] = lambda *_: web.json_response({"code": code}, status=status)
    with pytest.raises(expected_error) as caught:
        await runtime.select_model(session, "registry-key")
    assert caught.value.code == code
    assert len(seen) == 1


async def test_facet_transition_rejection_does_not_trigger_an_alternative(daemon):
    runtime, session, handlers, seen, _ = daemon
    handlers["/facet"] = lambda *_: web.json_response(
        {"code": "transition_denied"}, status=403
    )
    with pytest.raises(RuntimeRejected) as caught:
        await runtime.select_facet(session, "plan")
    assert caught.value.code == "transition_denied"
    assert len(seen) == 1


async def test_success_with_unverifiable_selection_metadata_is_ambiguous(daemon):
    runtime, session, handlers, seen, _ = daemon
    handlers["/model"] = lambda *_: web.json_response({"target_revision": 123})
    with pytest.raises(RuntimeAmbiguous):
        await runtime.select_model(session, "registry-key")
    assert len(seen) == 1


async def test_selection_identity_is_validated_before_transport(daemon):
    runtime, session, _, seen, _ = daemon
    with pytest.raises(RuntimeRejected):
        await runtime.select_model(session, " ")
    with pytest.raises(RuntimeRejected):
        await runtime.select_model(session, "model", reasoning_effort="")
    with pytest.raises(RuntimeRejected):
        await runtime.select_facet(session, "")
    assert seen == []


def test_catalog_rejects_conflicting_identities_and_invalid_capability_metadata():
    body = catalog_body()
    body["models"].append(dict(body["models"][0]))
    with pytest.raises(RuntimeIncompatible):
        parse_selection_catalog(body)
    body = catalog_body()
    body["models"][0]["reasoning_capability"]["levels"] = "not-an-array"
    with pytest.raises(RuntimeIncompatible):
        parse_selection_catalog(body)


@pytest_asyncio.fixture
async def selection_daemon(native_daemon):
    """Add a second local alias, using only the isolated fixture's provider."""
    harness = native_daemon
    path = harness.root / "config" / "config.yaml"
    config = json.loads(await asyncio.to_thread(path.read_text))
    config["models"]["smoke-alternate"] = dict(config["models"]["smoke"])
    await asyncio.to_thread(path.write_text, json.dumps(config))
    result = await harness.runtime._request_json(harness.session, "POST", "/reload")
    assert not result.get("queued")
    catalog = await harness.runtime.selection_catalog(harness.session)
    assert {"smoke", "smoke-alternate"} <= {model.name for model in catalog.models}
    return harness


async def finish_native_turn(harness):
    async with asyncio.timeout(15):
        for _ in range(150):
            snapshot = await harness.runtime.snapshot(harness.session)
            if not snapshot.busy:
                return snapshot
            await asyncio.sleep(0.1)
    pytest.fail("The isolated native turn did not finish")


async def submit_native(harness, text):
    snapshot = await harness.runtime.snapshot(harness.session)
    context = OperationContext(
        snapshot.epoch, snapshot.operation_window.token, str(uuid.uuid4())
    )
    result = await harness.runtime.submit(
        harness.session, text, operation_context=context
    )
    await finish_native_turn(harness)
    return result


async def test_live_native_model_and_facet_switch_keep_conversation_history(
    selection_daemon,
):
    harness = selection_daemon
    runtime, session = harness.runtime, harness.session
    first = await submit_native(harness, "Keep this earlier conversation context.")
    before = await runtime.history(session)
    initial = await runtime.snapshot(session)
    assert initial.can_switch_selection and initial.selections is not None
    changed = await runtime.select_facet(session, "plan")
    assert changed.resulting_cursor is not None
    after_facet = await runtime.snapshot(session)
    assert after_facet.selections.facet == "plan"
    changed = await runtime.select_model(session, "smoke-alternate")
    assert changed.target_revision is not None
    after_model = await runtime.snapshot(session)
    assert after_model.selections.model == "smoke-alternate"
    assert after_model.selections.facet == "plan"
    second = await submit_native(harness, "Continue in the same conversation.")
    after = await runtime.history(session)
    before_users = {
        (item["lineage"], item["raw_index"])
        for item in before
        if item["body"]["type"] == "user_message"
    }
    after_users = [item for item in after if item["body"]["type"] == "user_message"]
    assert before_users <= {
        (item["lineage"], item["raw_index"]) for item in after_users
    }
    assert {item["prompt_id"] for item in after_users} == {
        first.prompt_id,
        second.prompt_id,
    }
    assert len(after_users) == 2
    provider_messages = json.dumps(harness.provider_requests[-1]["messages"])
    assert "Keep this earlier conversation context." in provider_messages
    assert "Continue in the same conversation." in provider_messages


async def test_live_native_busy_guards_reject_both_selection_mutations(
    selection_daemon,
):
    harness = selection_daemon
    runtime, session = harness.runtime, harness.session
    initial = await runtime.snapshot(session)
    harness.provider_gate.clear()
    context = OperationContext(
        initial.epoch, initial.operation_window.token, str(uuid.uuid4())
    )
    try:
        await runtime.submit(
            session, "Wait for the local provider gate.", operation_context=context
        )
        pending = await runtime.snapshot(session)
        assert pending.busy
        assert not pending.can_switch_selection
        with pytest.raises(RuntimeRejected) as model_error:
            await runtime.select_model(session, "smoke-alternate")
        with pytest.raises(RuntimeRejected) as facet_error:
            await runtime.select_facet(session, "plan")
        assert model_error.value.code == "turn_in_flight"
        assert facet_error.value.code == "turn_in_flight"
        assert (await runtime.snapshot(session)).selections == initial.selections
    finally:
        harness.provider_gate.set()
    await finish_native_turn(harness)
