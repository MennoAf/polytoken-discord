"""Discord authorization and registration checks using the real discord.py.

No client logs in. Discord HTTP is blocked, and runtime answer submission is
replaced only at that boundary. Message routing uses the real SQLite store.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest
import pytest_asyncio

from polytoken_discord.config import Project, Settings
from polytoken_discord.discord_client import AnswerModal, BridgeClient, QuestionView
from polytoken_discord.storage import Store

pytestmark = pytest.mark.asyncio

GUILD_ID = 100
OWNER_ID = 200
CHANNEL_ID = 300
BOT_ID = 400
QUESTION_ID = "question-one"


@pytest_asyncio.fixture
async def bridge(tmp_path, monkeypatch):
    project_path = tmp_path / "weft"
    project_path.mkdir()
    settings = Settings(
        guild_id=GUILD_ID,
        owner_ids=frozenset({OWNER_ID}),
        token_env="DISCORD_BOT_TOKEN",
        binary=tmp_path / "polytoken",
        expected_version="0.9.11",
        max_sessions=3,
        cli_timeout_seconds=180,
        database=tmp_path / "state.db",
        projects={"weft": Project("weft", project_path)},
    )
    store = await Store.open(settings.database)
    client = BridgeClient(settings, store, object())
    monkeypatch.setattr(
        client.http,
        "request",
        AsyncMock(side_effect=AssertionError("Discord HTTP is forbidden in this test")),
    )
    try:
        yield client
    finally:
        for view in client.persistent_views:
            view.stop()
        await client.close()
        await store.close()


def interaction(*, guild_id=GUILD_ID, user_id=OWNER_ID):
    return SimpleNamespace(
        id=500,
        guild_id=guild_id,
        user=SimpleNamespace(id=user_id),
        channel_id=CHANNEL_ID,
        data={},
        response=SimpleNamespace(
            send_message=AsyncMock(),
            defer=AsyncMock(),
            send_modal=AsyncMock(),
            is_done=Mock(return_value=False),
        ),
        followup=SimpleNamespace(send=AsyncMock()),
    )


def message(
    *,
    guild_id=GUILD_ID,
    user_id=OWNER_ID,
    bot=False,
    webhook_id=None,
    content="Work on this project",
    reference_id=None,
):
    return SimpleNamespace(
        id=600,
        author=SimpleNamespace(id=user_id, bot=bot),
        webhook_id=webhook_id,
        guild=SimpleNamespace(id=guild_id) if guild_id is not None else None,
        channel=SimpleNamespace(id=CHANNEL_ID),
        content=content,
        attachments=[],
        reference=(
            SimpleNamespace(message_id=reference_id)
            if reference_id is not None
            else None
        ),
        add_reaction=AsyncMock(),
        reply=AsyncMock(),
    )


async def pin_project(bridge):
    project = bridge.settings.projects["weft"]
    return await bridge.store.pin(GUILD_ID, CHANNEL_ID, project.name, str(project.path))


async def pending_question(bridge, *, discord_message_id=None):
    binding = await pin_project(bridge)
    await bridge.store.reconcile_snapshot(
        binding["session_id"],
        "upstream-one",
        "epoch-one",
        "cursor-one",
        {},
        questions=[
            {
                "id": QUESTION_ID,
                "upstream_id": "upstream-question",
                "payload": {"preview": {"kind": "permission"}},
            }
        ],
    )
    if discord_message_id is not None:
        outbox = await bridge.store.add_outbox(
            "question-message",
            CHANNEL_ID,
            "Approve this action?",
            {"question_id": QUESTION_ID},
        )
        await bridge.store.delivered_outbox(outbox["id"], discord_message_id)
    return binding


async def test_commands_register_with_expected_parameters(bridge):
    commands = bridge.tree.get_commands()
    assert len(commands) == 30
    assert {command.name for command in commands} == {
        "projects",
        "project",
        "pin",
        "unpin",
        "new",
        "thread",
        "status",
        "queue",
        "ask",
        "answer",
        "cancel",
        "stop",
        "resume",
        "recover",
        "model",
        "facet",
        "selection-recover",
        "bind",
        "redrive",
        "compact",
        "clear",
        "rewind",
        "jobs",
        "job",
        "subagent",
        "unsend",
        "title",
        "permissions",
        "autodrain",
        "goal",
    }
    project_group = bridge.tree.get_command("project")
    assert isinstance(project_group, discord.app_commands.Group)
    assert [command.name for command in project_group.commands] == ["create"]
    assert [param.name for param in bridge.tree.get_command("ask").parameters] == [
        "prompt"
    ]
    assert [param.name for param in bridge.tree.get_command("answer").parameters] == [
        "question",
        "response",
    ]
    recovery = bridge.tree.get_command("recover")
    assert [param.name for param in recovery.parameters] == ["message_id", "action"]
    assert {choice.value for choice in recovery.parameters[1].choices} == {
        "acknowledge",
        "retry",
    }
    assert bridge.intents.message_content


async def test_setup_registers_guild_commands_and_durable_question_views(
    bridge,
    monkeypatch,
):
    await pending_question(bridge)
    sync = AsyncMock(return_value=[])
    monkeypatch.setattr(bridge.tree, "sync", sync)

    await bridge.setup_hook()

    guild = discord.Object(id=GUILD_ID)
    sync.assert_awaited_once_with(guild=guild)
    assert len(bridge.tree.get_commands(guild=guild)) == 30
    assert len(bridge.persistent_views) == 1
    view = bridge.persistent_views[0]
    assert view.is_persistent()
    assert {button.custom_id for button in view.children} == {
        f"pt:{QUESTION_ID}:yes",
        f"pt:{QUESTION_ID}:no",
        f"pt:{QUESTION_ID}:answer",
        f"pt:{QUESTION_ID}:cancel-request",
    }


@pytest.mark.parametrize(
    ("guild_id", "user_id", "allowed"),
    [
        (GUILD_ID, OWNER_ID, True),
        (GUILD_ID, OWNER_ID + 1, False),
        (GUILD_ID + 1, OWNER_ID, False),
        (None, OWNER_ID, False),
    ],
)
async def test_command_tree_requires_owner_and_configured_guild(
    bridge,
    guild_id,
    user_id,
    allowed,
):
    request = interaction(guild_id=guild_id, user_id=user_id)
    assert await bridge.tree.interaction_check(request) is allowed
    if allowed:
        request.response.send_message.assert_not_awaited()
    else:
        assert request.response.send_message.await_args.kwargs["ephemeral"] is True


@pytest.mark.parametrize(
    "changes",
    [
        {"user_id": OWNER_ID + 1},
        {"guild_id": GUILD_ID + 1},
        {"guild_id": None},
        {"bot": True},
        {"webhook_id": 999},
    ],
)
async def test_untrusted_messages_never_enter_the_durable_queue(bridge, changes):
    binding = await pin_project(bridge)
    incoming = message(**changes)

    await bridge.on_message(incoming)

    assert await bridge.store.list_inbox(binding["session_id"]) == []
    incoming.add_reaction.assert_not_awaited()
    incoming.reply.assert_not_awaited()


async def test_owner_message_routes_once_and_unbound_channel_is_ignored(bridge):
    incoming = message()
    await bridge.on_message(incoming)
    assert await bridge.store.list_sessions() == []

    binding = await pin_project(bridge)
    await bridge.on_message(incoming)
    await bridge.on_message(incoming)

    queued = await bridge.store.list_inbox(binding["session_id"])
    assert len(queued) == 1
    assert queued[0]["content"] == incoming.content
    assert queued[0]["author_id"] == OWNER_ID
    incoming.add_reaction.assert_awaited_once_with("📥")


@pytest.mark.parametrize(
    ("guild_id", "user_id"),
    [(GUILD_ID, OWNER_ID + 1), (GUILD_ID + 1, OWNER_ID), (None, OWNER_ID)],
)
async def test_button_dispatch_checks_owner_before_callback(
    bridge,
    monkeypatch,
    guild_id,
    user_id,
):
    answer = AsyncMock()
    monkeypatch.setattr(bridge.engine, "answer", answer)
    view = QuestionView(bridge, QUESTION_ID, "permission")
    request = interaction(guild_id=guild_id, user_id=user_id)

    # Exercise discord.py's guard-and-callback path, not just our guard method.
    await view._scheduled_task(view.children[0], request)

    answer.assert_not_awaited()
    request.response.defer.assert_not_awaited()
    assert request.response.send_message.await_args.kwargs["ephemeral"] is True


@pytest.mark.parametrize(("button_index", "value"), [(0, "yes"), (1, "no")])
async def test_owner_buttons_answer_their_exact_question(
    bridge,
    monkeypatch,
    button_index,
    value,
):
    answer = AsyncMock()
    monkeypatch.setattr(bridge.engine, "answer", answer)
    view = QuestionView(bridge, QUESTION_ID, "permission")
    request = interaction()

    await view._scheduled_task(view.children[button_index], request)

    answer.assert_awaited_once_with(CHANNEL_ID, QUESTION_ID, value)
    request.response.defer.assert_awaited_once_with(ephemeral=True)
    assert request.followup.send.await_args.kwargs["ephemeral"] is True


async def test_question_answer_button_opens_correlated_modal(bridge):
    view = QuestionView(bridge, QUESTION_ID, "clarification")
    assert {button.label for button in view.children} == {"Cancel request", "Answer…"}
    request = interaction()

    answer_button = next(
        button for button in view.children if button.label == "Answer…"
    )
    await view._scheduled_task(answer_button, request)

    modal = request.response.send_modal.await_args.args[0]
    assert isinstance(modal, AnswerModal)
    assert modal.question_id == QUESTION_ID
    modal.stop()


async def test_modal_rechecks_owner_even_after_it_has_been_opened(
    bridge,
    monkeypatch,
):
    answer = AsyncMock()
    monkeypatch.setattr(bridge.engine, "answer", answer)
    modal = AnswerModal(bridge, QUESTION_ID)
    request = interaction(user_id=OWNER_ID + 1)

    await modal.on_submit(request)

    answer.assert_not_awaited()
    request.response.defer.assert_not_awaited()
    assert request.response.send_message.await_args.kwargs["ephemeral"] is True
    modal.stop()


async def test_real_modal_dispatch_preserves_answer_text(bridge, monkeypatch):
    answer = AsyncMock()
    monkeypatch.setattr(bridge.engine, "answer", answer)
    modal = AnswerModal(bridge, QUESTION_ID)
    request = interaction()
    components = [
        {
            "type": 1,
            "components": [
                {
                    "type": 4,
                    "custom_id": modal.response_text.custom_id,
                    "value": "Use the second option.\nKeep the existing files.",
                }
            ],
        }
    ]

    await modal._scheduled_task(request, components, {})

    answer.assert_awaited_once_with(
        CHANNEL_ID,
        QUESTION_ID,
        "Use the second option.\nKeep the existing files.",
    )


@pytest.mark.parametrize("unpin", [False, True])
async def test_text_reply_answers_delivered_question_instead_of_queuing_prompt(
    bridge,
    monkeypatch,
    unpin,
):
    binding = await pending_question(bridge, discord_message_id=900)
    if unpin:
        await bridge.store.unpin(CHANNEL_ID)
    answer = AsyncMock()
    monkeypatch.setattr(bridge.engine, "answer", answer)
    incoming = message(content="yes", reference_id=900)

    await bridge.on_message(incoming)

    answer.assert_awaited_once_with(CHANNEL_ID, QUESTION_ID, "yes")
    assert await bridge.store.list_inbox(binding["session_id"]) == []
    incoming.add_reaction.assert_awaited_once_with("✅")


async def test_project_creation_sets_owner_private_overwrites(bridge):
    everyone = discord.Object(id=GUILD_ID)
    bot = discord.Object(id=BOT_ID)
    owner = discord.Object(id=OWNER_ID)
    created = SimpleNamespace(id=700, mention="<#700>")
    request = interaction()
    request.guild = SimpleNamespace(
        id=GUILD_ID,
        default_role=everyone,
        me=bot,
        get_member=Mock(return_value=owner),
        fetch_member=AsyncMock(),
        create_text_channel=AsyncMock(return_value=created),
    )
    command = bridge.tree.get_command("project").get_command("create")

    await command.callback(request, "weft-work", "weft")

    overwrites = request.guild.create_text_channel.await_args.kwargs["overwrites"]
    assert set(overwrites) == {everyone, bot, owner}
    assert overwrites[everyone].view_channel is False
    assert overwrites[bot].view_channel is True
    assert overwrites[owner].view_channel is True
    assert overwrites[owner].send_messages_in_threads is True
    assert (await bridge.store.get_binding(created.id))["project_key"] == "weft"


async def test_outbox_refuses_a_channel_in_another_guild(bridge, monkeypatch):
    channel = SimpleNamespace(guild=SimpleNamespace(id=GUILD_ID + 1), send=AsyncMock())
    monkeypatch.setattr(bridge, "wait_until_ready", AsyncMock())
    monkeypatch.setattr(bridge, "get_channel", Mock(return_value=channel))

    with pytest.raises(ValueError, match="outside the configured guild"):
        await bridge.send_outbox({"channel_id": CHANNEL_ID, "content": "Private"})

    channel.send.assert_not_awaited()
