"""Real discord.py selection and approval controls without Discord networking.

Only the Engine boundary and Discord responses are mocked. Component tests use
discord.py's state refresh and authorization dispatch, including concurrent
refresh of a model catalog while a selection acknowledgment is in flight.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import discord
import pytest
from test_discord_client import CHANNEL_ID, GUILD_ID, OWNER_ID, QUESTION_ID, interaction
from test_discord_client import bridge as bridge

from polytoken_discord.discord_client import QuestionView, SelectionView
from polytoken_discord.runtime_types import (
    FacetOption,
    ModelOption,
    RuntimeAmbiguous,
    SelectionCatalog,
)

pytestmark = pytest.mark.asyncio


def catalog(*, count: int = 2) -> SelectionCatalog:
    return SelectionCatalog(
        epoch="native-epoch",
        revision="catalog-revision",
        models=tuple(
            ModelOption(
                name=f"registry/model-{index}",
                label=f"Friendly model {index}",
                provider="local-test-provider",
                api_type="openai",
            )
            for index in range(count)
        ),
        facets=tuple(
            FacetOption(f"facet-{index}", f"Facet description {index}")
            for index in range(count)
        ),
    )


def selection_info(
    *,
    count: int = 2,
    session_id: str = "original-conversation",
    can_switch: bool = True,
    pending: dict | None = None,
) -> dict:
    return {
        "session_id": session_id,
        "current": {
            "model": "registry/model-0",
            "facet": "facet-0",
            "effort": None,
        },
        "catalog": catalog(count=count),
        "can_switch": can_switch,
        "pending": pending,
    }


def ui_interaction(**kwargs):
    request = interaction(**kwargs)
    request.response.edit_message = AsyncMock()
    request.edit_original_response = AsyncMock()
    return request


def selector(view: SelectionView) -> discord.ui.Select:
    return next(item for item in view.children if isinstance(item, discord.ui.Select))


def button(view: discord.ui.View, label: str) -> discord.ui.Button:
    return next(
        item
        for item in view.children
        if isinstance(item, discord.ui.Button) and item.label == label
    )


async def select_value(view, value, request=None):
    request = request or ui_interaction()
    item = selector(view)
    request.data = {
        "component_type": discord.ComponentType.string_select.value,
        "custom_id": item.custom_id,
        "values": [value],
    }
    await view._scheduled_task(item, request)
    return request


async def test_selection_command_parameters_are_optional_string_inputs(bridge):
    model = bridge.tree.get_command("model")
    facet = bridge.tree.get_command("facet")

    assert [parameter.name for parameter in model.parameters] == ["name", "effort"]
    assert [parameter.name for parameter in facet.parameters] == ["name"]
    for command in (model, facet):
        for parameter in command.parameters:
            assert not parameter.required
            assert parameter.type == discord.AppCommandOptionType.string
    assert model.parameters[0].autocomplete
    assert facet.parameters[0].autocomplete


@pytest.mark.parametrize("kind", ["model", "facet"])
async def test_no_argument_command_opens_real_ephemeral_picker(
    bridge, monkeypatch, kind
):
    info = selection_info()
    inspect = AsyncMock(return_value=info)
    change = AsyncMock()
    monkeypatch.setattr(bridge.engine, "selection_info", inspect)
    monkeypatch.setattr(bridge.engine, "change_selection", change)
    request = ui_interaction()

    await bridge.tree.get_command(kind).callback(request)

    inspect.assert_awaited_once_with(CHANNEL_ID)
    change.assert_not_awaited()
    request.response.defer.assert_awaited_once_with(ephemeral=True)
    sent = request.followup.send.await_args
    view = sent.kwargs["view"]
    assert sent.kwargs["ephemeral"] is True
    assert isinstance(view, SelectionView)
    assert view.kind == kind
    assert view.session_id == info["session_id"]
    assert "registry/model-0" in sent.args[0]
    assert "facet-0" in sent.args[0]
    assert not selector(view).disabled
    view.stop()


@pytest.mark.parametrize(
    ("kind", "kwargs", "expected"),
    [
        (
            "model",
            {"name": "registry/exact-key"},
            ("model", "registry/exact-key", None),
        ),
        (
            "model",
            {"name": "registry/exact-key", "effort": "high"},
            ("model", "registry/exact-key", "high"),
        ),
        ("facet", {"name": "execute"}, ("facet", "execute")),
    ],
)
async def test_direct_selection_routes_exact_arguments_without_opening_picker(
    bridge, monkeypatch, kind, kwargs, expected
):
    change = AsyncMock(return_value="The requested selection is confirmed.")
    inspect = AsyncMock()
    monkeypatch.setattr(bridge.engine, "change_selection", change)
    monkeypatch.setattr(bridge.engine, "selection_info", inspect)
    request = ui_interaction()

    await bridge.tree.get_command(kind).callback(request, **kwargs)

    change.assert_awaited_once_with(CHANNEL_ID, *expected)
    inspect.assert_not_awaited()
    request.followup.send.assert_awaited_once_with(
        "The requested selection is confirmed.", ephemeral=True
    )


async def test_effort_only_targets_observed_model_and_original_conversation(
    bridge, monkeypatch
):
    info = selection_info()
    monkeypatch.setattr(bridge.engine, "selection_info", AsyncMock(return_value=info))
    change = AsyncMock(return_value="Effort confirmed.")
    monkeypatch.setattr(bridge.engine, "change_selection", change)
    request = ui_interaction()

    await bridge.tree.get_command("model").callback(request, effort="high")

    change.assert_awaited_once_with(
        CHANNEL_ID,
        "model",
        "registry/model-0",
        "high",
        expected_session_id="original-conversation",
    )


@pytest.mark.parametrize("kind", ["model", "facet"])
async def test_picker_pages_over_discord_limit_without_losing_exact_identity(
    bridge, monkeypatch, kind
):
    info = selection_info(count=51)
    view = SelectionView(bridge, CHANNEL_ID, kind, info)
    change = AsyncMock(return_value="Changed the original conversation.")
    monkeypatch.setattr(bridge.engine, "change_selection", change)

    assert len(selector(view).options) == 25
    assert button(view, "Previous").disabled
    assert not button(view, "Next").disabled
    assert "Page 1 of 3" in view.content()

    request = ui_interaction()
    await view._scheduled_task(button(view, "Next"), request)
    assert request.response.edit_message.await_args.kwargs["view"] is view
    assert [option.value for option in selector(view).options] == [
        str(index) for index in range(25, 50)
    ]
    assert not button(view, "Previous").disabled

    await view._scheduled_task(button(view, "Next"), ui_interaction())
    assert [option.value for option in selector(view).options] == ["50"]
    assert button(view, "Next").disabled
    assert "Page 3 of 3" in view.content()

    request = await select_value(view, "50")
    expected = "registry/model-50" if kind == "model" else "facet-50"
    change.assert_awaited_once_with(
        CHANNEL_ID,
        kind,
        expected,
        expected_session_id="original-conversation",
    )
    request.edit_original_response.assert_awaited_once_with(
        content="Changed the original conversation.", view=None
    )
    assert view.is_finished()


async def test_picker_keeps_full_registry_key_separate_from_display_label(
    bridge, monkeypatch
):
    info = selection_info(count=1)
    exact_name = "registry/" + "x" * 120
    info["catalog"] = SelectionCatalog(
        "native-epoch",
        "revision-long-name",
        (ModelOption(exact_name, "A friendly model", "provider", "openai"),),
        (),
    )
    view = SelectionView(bridge, CHANNEL_ID, "model", info)
    change = AsyncMock(return_value="Confirmed.")
    monkeypatch.setattr(bridge.engine, "change_selection", change)

    option = selector(view).options[0]
    assert option.label == "A friendly model"
    assert len(option.description) == 100
    await select_value(view, option.value)

    assert change.await_args.args[2] == exact_name


@pytest.mark.parametrize(
    ("guild_id", "user_id", "channel_id"),
    [
        (GUILD_ID, OWNER_ID + 1, CHANNEL_ID),
        (GUILD_ID + 1, OWNER_ID, CHANNEL_ID),
        (None, OWNER_ID, CHANNEL_ID),
        (GUILD_ID, OWNER_ID, CHANNEL_ID + 1),
    ],
)
async def test_selection_dispatch_rejects_wrong_operator_guild_or_channel(
    bridge, monkeypatch, guild_id, user_id, channel_id
):
    view = SelectionView(bridge, CHANNEL_ID, "model", selection_info())
    change = AsyncMock()
    monkeypatch.setattr(bridge.engine, "change_selection", change)
    request = ui_interaction(guild_id=guild_id, user_id=user_id)
    request.channel_id = channel_id

    await select_value(view, "0", request)

    change.assert_not_awaited()
    request.response.defer.assert_not_awaited()
    assert request.response.send_message.await_args.kwargs["ephemeral"] is True
    view.stop()


@pytest.mark.parametrize(
    ("can_switch", "pending", "warning"),
    [
        (False, None, "busy or waiting"),
        (True, {"kind": "model", "target": "registry/model-1"}, "Unconfirmed model"),
    ],
)
async def test_busy_or_uncertain_selection_disables_choices_but_allows_refresh(
    bridge, can_switch, pending, warning
):
    info = selection_info(can_switch=can_switch, pending=pending)
    view = SelectionView(bridge, CHANNEL_ID, "model", info)

    assert selector(view).disabled
    assert not button(view, "Refresh").disabled
    assert warning in view.content()
    view.stop()


async def test_refresh_reenables_choices_and_clamps_a_shrunken_catalog(
    bridge, monkeypatch
):
    view = SelectionView(
        bridge, CHANNEL_ID, "model", selection_info(count=51, can_switch=False)
    )
    await view._scheduled_task(button(view, "Next"), ui_interaction())
    await view._scheduled_task(button(view, "Next"), ui_interaction())
    assert view.page == 2
    fresh = selection_info(count=1)
    fresh["current"]["model"] = "registry/model-from-latest-state"
    inspect = AsyncMock(return_value=fresh)
    monkeypatch.setattr(bridge.engine, "selection_info", inspect)
    request = ui_interaction()

    await view._scheduled_task(button(view, "Refresh"), request)

    inspect.assert_awaited_once_with(CHANNEL_ID)
    assert view.page == 0
    assert len(selector(view).options) == 1
    assert not selector(view).disabled
    assert "registry/model-from-latest-state" in view.content()
    request.edit_original_response.assert_awaited_once_with(
        content=view.content(), view=view
    )
    view.stop()


async def test_refresh_refuses_rebound_conversation(bridge, monkeypatch):
    original = selection_info()
    view = SelectionView(bridge, CHANNEL_ID, "model", original)
    monkeypatch.setattr(
        bridge.engine,
        "selection_info",
        AsyncMock(return_value=selection_info(session_id="new-conversation")),
    )
    request = ui_interaction()

    await view._scheduled_task(button(view, "Refresh"), request)

    assert view.info is original
    assert view.session_id == "original-conversation"
    assert "changed conversations" in request.followup.send.await_args.args[0]
    assert request.followup.send.await_args.kwargs["ephemeral"] is True
    request.edit_original_response.assert_not_awaited()
    view.stop()


async def test_concurrent_refresh_cannot_substitute_the_clicked_model(
    bridge, monkeypatch
):
    original = selection_info()
    view = SelectionView(bridge, CHANNEL_ID, "model", original)
    refreshed = selection_info()
    old_catalog = refreshed["catalog"]
    refreshed["catalog"] = SelectionCatalog(
        old_catalog.epoch,
        "reordered-revision",
        tuple(reversed(old_catalog.models)),
        old_catalog.facets,
    )
    monkeypatch.setattr(
        bridge.engine, "selection_info", AsyncMock(return_value=refreshed)
    )
    change = AsyncMock(return_value="Confirmed the clicked model.")
    monkeypatch.setattr(bridge.engine, "change_selection", change)
    acknowledgment_started = asyncio.Event()
    release_acknowledgment = asyncio.Event()

    async def delayed_acknowledgment():
        acknowledgment_started.set()
        await release_acknowledgment.wait()

    request = ui_interaction()
    request.response.defer = AsyncMock(side_effect=delayed_acknowledgment)
    choosing = asyncio.create_task(select_value(view, "0", request))
    try:
        await asyncio.wait_for(acknowledgment_started.wait(), timeout=1)
        await view._scheduled_task(button(view, "Refresh"), ui_interaction())
        assert view.options[0].name == "registry/model-1"
    finally:
        release_acknowledgment.set()
        await asyncio.wait_for(choosing, timeout=1)

    change.assert_awaited_once_with(
        CHANNEL_ID,
        "model",
        "registry/model-0",
        expected_session_id="original-conversation",
    )


@pytest.mark.parametrize("value", ["25", "-1", "not-an-index", ""])
async def test_select_rejects_values_outside_its_original_page(
    bridge, monkeypatch, value
):
    view = SelectionView(bridge, CHANNEL_ID, "model", selection_info(count=51))
    change = AsyncMock()
    monkeypatch.setattr(bridge.engine, "change_selection", change)

    request = await select_value(view, value)

    change.assert_not_awaited()
    request.response.defer.assert_not_awaited()
    assert request.response.send_message.await_args.kwargs["ephemeral"] is True
    view.stop()


async def test_uncertain_selection_does_not_claim_success_or_discard_picker(
    bridge, monkeypatch
):
    view = SelectionView(bridge, CHANNEL_ID, "model", selection_info())
    change = AsyncMock(side_effect=RuntimeAmbiguous("Refresh before recovery."))
    monkeypatch.setattr(bridge.engine, "change_selection", change)

    request = await select_value(view, "0")

    request.edit_original_response.assert_not_awaited()
    request.followup.send.assert_awaited_once_with(
        "Refresh before recovery.", ephemeral=True
    )
    assert not view.is_finished()
    view.stop()


async def test_autocomplete_uses_exact_keys_and_bounds_discord_choices(
    bridge, monkeypatch
):
    cache = AsyncMock(return_value=catalog(count=51).models)
    monkeypatch.setattr(bridge.engine, "cached_selection_choices", cache)

    choices = await bridge._model_choices(ui_interaction(), "REGISTRY/MODEL-")

    cache.assert_awaited_once_with(CHANNEL_ID, "model")
    assert len(choices) == 25
    assert choices[0].name == "Friendly model 0"
    assert choices[0].value == "registry/model-0"


@pytest.mark.parametrize(
    ("guild_id", "user_id"),
    [(GUILD_ID + 1, OWNER_ID), (GUILD_ID, OWNER_ID + 1)],
)
async def test_unauthorized_autocomplete_does_not_read_catalog(
    bridge, monkeypatch, guild_id, user_id
):
    cache = AsyncMock()
    monkeypatch.setattr(bridge.engine, "cached_selection_choices", cache)

    choices = await bridge._model_choices(
        ui_interaction(guild_id=guild_id, user_id=user_id), ""
    )

    assert choices == []
    cache.assert_not_awaited()


def generic_question(kind: str) -> dict:
    return {
        "id": QUESTION_ID,
        "payload": {
            "preview": {"kind": "interrogative", "allowed_responses": []},
            "detail": {
                "type": "interrogative",
                "interrogative_type": kind,
                "interrogative_id": "native-question-identity",
                "prompt_id": "native-prompt-identity",
                "question": "Approve this native request?",
            },
        },
    }


@pytest.mark.parametrize(
    ("label", "expected_answer", "suffix"),
    [
        ("Accept goal", "yes", "yes"),
        ("Reject goal", "no", "no"),
        ("Cancel request", '{"kind":"cancel"}', "cancel-request"),
    ],
)
async def test_generic_goal_buttons_keep_the_original_question_identity(
    bridge, monkeypatch, label, expected_answer, suffix
):
    question = generic_question("goal_proposal")
    view = bridge._register_question_view(question)
    answer = AsyncMock()
    monkeypatch.setattr(bridge.engine, "answer", answer)
    item = button(view, label)
    request = ui_interaction()

    assert item.custom_id == f"pt:{QUESTION_ID}:{suffix}"
    assert view.is_persistent()
    await view._scheduled_task(item, request)

    answer.assert_awaited_once_with(CHANNEL_ID, QUESTION_ID, expected_answer)
    request.response.defer.assert_awaited_once_with(ephemeral=True)
    request.followup.send.assert_awaited_once_with(
        "Answer acknowledged by Polytoken.", ephemeral=True
    )


@pytest.mark.parametrize(
    ("label", "expected_answer"),
    [
        ("Implement here", "implement_current_context"),
        ("Implement in new context", "implement_new_context"),
        ("Cancel plan", "cancel"),
        ("Cancel request", '{"kind":"cancel"}'),
    ],
)
async def test_plan_handoff_buttons_distinguish_plan_and_request_cancellation(
    bridge, monkeypatch, label, expected_answer
):
    view = bridge._register_question_view(generic_question("plan_handoff"))
    answer = AsyncMock()
    monkeypatch.setattr(bridge.engine, "answer", answer)
    request = ui_interaction()

    await view._scheduled_task(button(view, label), request)

    answer.assert_awaited_once_with(CHANNEL_ID, QUESTION_ID, expected_answer)
    assert len({item.custom_id for item in view.children}) == len(view.children)


@pytest.mark.parametrize("kind", ["goal_proposal", "plan_handoff"])
async def test_advertised_cancel_only_question_does_not_offer_decisions(bridge, kind):
    question = generic_question(kind)
    question["payload"]["preview"]["allowed_responses"] = ["cancel"]

    view = bridge._register_question_view(question)

    assert [item.label for item in view.children] == ["Cancel request"]


@pytest.mark.parametrize(
    ("guild_id", "user_id"),
    [(GUILD_ID + 1, OWNER_ID), (GUILD_ID, OWNER_ID + 1)],
)
async def test_generic_goal_dispatch_checks_authorization(
    bridge, monkeypatch, guild_id, user_id
):
    view = bridge._register_question_view(generic_question("goal_proposal"))
    answer = AsyncMock()
    monkeypatch.setattr(bridge.engine, "answer", answer)
    request = ui_interaction(guild_id=guild_id, user_id=user_id)

    await view._scheduled_task(button(view, "Accept goal"), request)

    answer.assert_not_awaited()
    request.response.defer.assert_not_awaited()
    assert request.response.send_message.await_args.kwargs["ephemeral"] is True


async def test_unknown_question_never_registers_an_invented_control(bridge):
    question = generic_question("future_native_approval")
    persistent_before = len(bridge.persistent_views)

    assert bridge._register_question_view(question) is None
    assert QUESTION_ID not in bridge._view_ids
    assert len(bridge.persistent_views) == persistent_before
    view = QuestionView(bridge, QUESTION_ID, "interrogative", question["payload"])
    assert view.children == []
    view.stop()
