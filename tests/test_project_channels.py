"""Project discovery UX and durable channel provisioning with mocked Discord."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest
import pytest_asyncio
from test_discord_client import BOT_ID, CHANNEL_ID, GUILD_ID, OWNER_ID, interaction
from test_discord_client import bridge as bridge

from polytoken_discord.config import Project
from polytoken_discord.discord_client import BridgeClient, ProjectPickerView
from polytoken_discord.storage import Store


class DiscoverySnapshot:
    """A changing directory catalog; resolution remains an explicit fresh read."""

    def __init__(self, projects):
        self.items = tuple(projects)
        self.warnings = ()
        self.partial = False
        self.resolve = AsyncMock(side_effect=self._resolve)
        self.refresh = AsyncMock(side_effect=self._refresh)
        self.close = AsyncMock()

    def projects(self):
        return self.items

    async def _refresh(self):
        return self.items

    async def _resolve(self, project_id, *, bound_path=None):
        for project in self.items:
            if project.name == project_id:
                if bound_path is not None and str(project.path) != bound_path:
                    raise ValueError(
                        "The bound project path no longer matches the resolved folder."
                    )
                return project
        raise ValueError("This project folder is no longer available.")


def text_channel(guild, channel_id, name="project-channel"):
    channel = Mock(spec=discord.TextChannel)
    channel.id = channel_id
    channel.guild = guild
    channel.name = name
    channel.mention = f"<#{channel_id}>"
    # Model the overwrites a provisioned project channel actually installs,
    # so reuse-time drift checks behave like the real gateway. Some tests
    # pass bare guild namespaces where the gate fails before drift checks.
    everyone = getattr(guild, "default_role", None)
    bot = getattr(guild, "me", None)
    owner = guild.get_member(OWNER_ID) if hasattr(guild, "get_member") else None
    if everyone is not None and bot is not None and owner is not None:
        channel.overwrites = {
            everyone: discord.PermissionOverwrite(view_channel=False),
            bot: discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                read_message_history=True,
            ),
            owner: discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
            ),
        }
    else:
        channel.overwrites = {}
    return channel


def http_error(kind, status):
    response = SimpleNamespace(status=status, reason="Test Discord response")
    return kind(response, {"message": "Isolated test error", "code": 10003})


def picker_request(*, guild_id=GUILD_ID, user_id=OWNER_ID, channel_id=CHANNEL_ID):
    request = interaction(guild_id=guild_id, user_id=user_id)
    request.channel_id = channel_id
    request.response.edit_message = AsyncMock()
    request.edit_original_response = AsyncMock()
    return request


@dataclass
class ProjectChannels:
    client: BridgeClient
    discovery: DiscoverySnapshot
    guild: SimpleNamespace
    request: SimpleNamespace
    channels: dict

    @property
    def project(self):
        return self.discovery.items[0]


def attach_discord_edges(client, discovery, guild, channels, monkeypatch):
    async def fetch(channel_id):
        if channel_id not in channels:
            raise http_error(discord.NotFound, 404)
        return channels[channel_id]

    monkeypatch.setattr(client, "discovery", discovery)
    monkeypatch.setattr(client, "get_channel", Mock(side_effect=channels.get))
    monkeypatch.setattr(client, "fetch_channel", AsyncMock(side_effect=fetch))
    monkeypatch.setattr(
        client.http,
        "request",
        AsyncMock(side_effect=AssertionError("Discord network is forbidden in tests")),
    )
    guild.get_channel = Mock(side_effect=channels.get)


@pytest_asyncio.fixture
async def project_channels(bridge, monkeypatch):
    project = bridge.settings.projects["weft"]
    discovery = DiscoverySnapshot((project,))
    channels = {}
    everyone = discord.Object(id=GUILD_ID)
    bot = discord.Object(id=BOT_ID)
    owner = discord.Object(id=OWNER_ID)
    guild = SimpleNamespace(
        id=GUILD_ID,
        default_role=everyone,
        me=bot,
        get_member=Mock(return_value=owner),
        fetch_member=AsyncMock(return_value=owner),
    )
    next_channel_id = 700

    async def create(name, **_kwargs):
        nonlocal next_channel_id
        channel_id = next_channel_id
        next_channel_id += 1
        await asyncio.sleep(0)
        channel = text_channel(guild, channel_id, name)
        channels[channel_id] = channel
        return channel

    guild.create_text_channel = AsyncMock(side_effect=create)
    attach_discord_edges(bridge, discovery, guild, channels, monkeypatch)
    request = picker_request()
    request.guild = guild
    request.channel = text_channel(guild, CHANNEL_ID, "agent-control")
    yield ProjectChannels(bridge, discovery, guild, request, channels)


async def test_pin_without_arguments_refreshes_folder_picker_without_creating_channel(
    project_channels,
):
    h = project_channels
    await h.client.tree.get_command("pin").callback(h.request)
    h.discovery.refresh.assert_awaited_once_with()
    h.guild.create_text_channel.assert_not_awaited()
    assert h.request.followup.send.await_args.kwargs["ephemeral"] is True
    view = h.request.followup.send.await_args.kwargs["view"]
    assert isinstance(view, ProjectPickerView)
    assert [option.value for option in view.children[0].options] == [h.project.name]
    assert await h.client.store.get_binding(CHANNEL_ID) is None
    view.stop()


async def test_direct_pin_creates_private_dedicated_channel_and_persists_mapping(
    project_channels,
):
    h = project_channels
    await h.client.tree.get_command("pin").callback(h.request, h.project.name)
    h.guild.create_text_channel.assert_awaited_once()
    call = h.guild.create_text_channel.await_args
    overwrites = call.kwargs["overwrites"]
    assert set(overwrites) == {
        h.guild.default_role,
        h.guild.me,
        h.guild.get_member(OWNER_ID),
    }
    assert overwrites[h.guild.default_role].view_channel is False
    for principal in (h.guild.me, h.guild.get_member(OWNER_ID)):
        assert overwrites[principal].view_channel is True
        assert overwrites[principal].send_messages is True
        assert overwrites[principal].read_message_history is True
        assert overwrites[principal].send_messages_in_threads is True
    assert overwrites[h.guild.me].manage_threads is True
    remembered = await h.client.store.get_project_channel(GUILD_ID, str(h.project.path))
    assert remembered["channel_id"] == 700
    binding = await h.client.store.get_binding(700)
    assert binding["project_key"] == h.project.name
    assert await h.client.store.get_binding(CHANNEL_ID) is None


async def test_concurrent_pin_requests_create_one_channel(project_channels):
    h = project_channels
    channels = await asyncio.gather(
        *(
            h.client.provision_project_channel(h.request, h.project.name)
            for _ in range(5)
        )
    )
    assert {channel.id for channel in channels} == {700}
    h.guild.create_text_channel.assert_awaited_once()
    assert len(await h.client.store.list_sessions()) == 1


async def test_repeat_pin_reuses_channel_and_repins_after_unpin(project_channels):
    h = project_channels
    created = await h.client.provision_project_channel(h.request, h.project.name)
    original = await h.client.store.get_binding(created.id)
    await h.client.store.unpin(created.id)
    reused = await h.client.provision_project_channel(h.request, h.project.name)
    current = await h.client.store.get_binding(created.id)
    assert reused.id == created.id
    assert current["session_id"] == original["session_id"]
    assert current["active"]
    h.guild.create_text_channel.assert_awaited_once()


async def test_dedicated_channel_is_reused_after_database_and_client_reopen(
    project_channels, monkeypatch
):
    h = project_channels
    first = await h.client.provision_project_channel(h.request, h.project.name)
    original = await h.client.store.get_binding(first.id)
    await h.client.store.close()
    store = await Store.open(h.client.settings.database)
    fresh = BridgeClient(h.client.settings, store, object())
    attach_discord_edges(fresh, h.discovery, h.guild, h.channels, monkeypatch)
    try:
        reused = await fresh.provision_project_channel(h.request, h.project.name)
        assert reused.id == first.id
        assert (await store.get_binding(reused.id))["session_id"] == original[
            "session_id"
        ]
        h.guild.create_text_channel.assert_awaited_once()
    finally:
        await fresh.close()
        await store.close()


async def test_deleted_dedicated_channel_is_replaced_after_confirmed_not_found(
    project_channels,
):
    h = project_channels
    first = await h.client.provision_project_channel(h.request, h.project.name)
    del h.channels[first.id]
    replacement = await h.client.provision_project_channel(h.request, h.project.name)
    assert replacement.id != first.id
    assert h.guild.create_text_channel.await_count == 2
    remembered = await h.client.store.get_project_channel(GUILD_ID, str(h.project.path))
    assert remembered["channel_id"] == replacement.id


@pytest.mark.parametrize("problem", ["wrong_guild", "forbidden", "wrong_type"])
async def test_unusable_remembered_channel_does_not_spawn_a_replacement(
    project_channels, problem
):
    h = project_channels
    await h.client.store.remember_project_channel(GUILD_ID, str(h.project.path), 999)
    if problem == "wrong_guild":
        h.channels[999] = text_channel(SimpleNamespace(id=GUILD_ID + 1), 999)
    elif problem == "wrong_type":
        h.channels[999] = Mock(spec=discord.Thread, id=999, guild=h.guild)
    else:
        h.client.fetch_channel.side_effect = http_error(discord.Forbidden, 403)
    with pytest.raises((ValueError, discord.Forbidden)):
        await h.client.provision_project_channel(h.request, h.project.name)
    h.guild.create_text_channel.assert_not_awaited()
    remembered = await h.client.store.get_project_channel(GUILD_ID, str(h.project.path))
    assert remembered["channel_id"] == 999


async def test_folder_is_revalidated_after_waiting_before_channel_creation(
    project_channels,
):
    h = project_channels
    h.discovery.resolve.side_effect = [h.project, ValueError("Folder was replaced.")]
    with pytest.raises(ValueError, match="replaced"):
        await h.client.provision_project_channel(h.request, h.project.name)
    assert h.discovery.resolve.await_count == 2
    h.guild.create_text_channel.assert_not_awaited()
    assert (
        await h.client.store.get_project_channel(GUILD_ID, str(h.project.path)) is None
    )


async def test_custom_project_create_preserves_name_and_forces_a_separate_channel(
    project_channels,
):
    h = project_channels
    first = await h.client.provision_project_channel(h.request, h.project.name)
    command = h.client.tree.get_command("project").get_command("create")
    await command.callback(h.request, "my-custom-workspace", h.project.name)
    assert h.guild.create_text_channel.await_count == 2
    assert h.guild.create_text_channel.await_args.args[0] == "my-custom-workspace"
    assert first.id != 701
    assert (await h.client.store.get_binding(701))["project_key"] == h.project.name


async def test_bind_targets_the_existing_channel_without_creating_another(
    project_channels,
):
    h = project_channels
    await h.client.tree.get_command("bind").callback(h.request, h.project.name)
    assert (await h.client.store.get_binding(CHANNEL_ID))[
        "project_key"
    ] == h.project.name
    h.guild.create_text_channel.assert_not_awaited()


async def test_thread_resolves_the_project_before_creation_and_binding(
    project_channels,
):
    h = project_channels
    await h.client.store.pin(GUILD_ID, CHANNEL_ID, h.project.name, str(h.project.path))
    created = SimpleNamespace(id=900, mention="<#900>")
    h.request.channel.create_thread = AsyncMock(return_value=created)
    await h.client.tree.get_command("thread").callback(h.request, "An isolated thread")
    assert (await h.client.store.get_binding(900))["project_key"] == h.project.name
    assert h.discovery.resolve.await_count >= 1


def project_options(view):
    return next(
        child for child in view.children if isinstance(child, discord.ui.Select)
    )


def button(view, label):
    return next(
        child for child in view.children if getattr(child, "label", None) == label
    )


async def test_picker_paginates_all_folders_and_clamps_after_refresh(project_channels):
    h = project_channels
    projects = tuple(
        Project(
            f"project-{index:03}", h.project.path / str(index), f"Folder {index:03}"
        )
        for index in range(51)
    )
    h.discovery.items = projects
    view = ProjectPickerView(h.client, CHANNEL_ID, projects)
    try:
        assert len(project_options(view).options) == 25
        assert button(view, "Previous").disabled
        seen = [option.value for option in project_options(view).options]
        for _ in range(2):
            await view._scheduled_task(button(view, "Next"), h.request)
            seen.extend(option.value for option in project_options(view).options)
        assert seen == [project.name for project in projects]
        assert button(view, "Next").disabled
        h.discovery.items = projects[:3]
        await view._scheduled_task(button(view, "Refresh folders"), h.request)
        assert view.page == 0
        assert [option.value for option in project_options(view).options] == [
            project.name for project in projects[:3]
        ]
        assert "Page 1 of 1" in view.content()
    finally:
        view.stop()


@pytest.mark.parametrize(
    "changes",
    [
        {"user_id": OWNER_ID + 1},
        {"guild_id": GUILD_ID + 1},
        {"guild_id": None},
        {"channel_id": CHANNEL_ID + 1},
    ],
)
async def test_picker_authorization_precedes_selection_callback(
    project_channels, changes
):
    h = project_channels
    view = ProjectPickerView(h.client, CHANNEL_ID, h.discovery.projects())
    request = picker_request(**changes)
    request.data = {"values": [h.project.name]}
    try:
        await view._scheduled_task(project_options(view), request)
        h.discovery.resolve.assert_not_awaited()
        h.guild.create_text_channel.assert_not_awaited()
        assert request.response.send_message.await_args.kwargs["ephemeral"] is True
    finally:
        view.stop()


async def test_refresh_cannot_retarget_a_delayed_selection_by_list_position(
    project_channels,
):
    h = project_channels
    original = h.project
    other = Project("another-project", original.path.parent / "another")
    h.discovery.items = (original, other)
    view = ProjectPickerView(h.client, CHANNEL_ID, h.discovery.projects())
    old_selector = project_options(view)
    try:
        h.discovery.items = (other, original)
        await view._scheduled_task(button(view, "Refresh folders"), h.request)
        h.request.data = {"values": [original.name]}
        await view._scheduled_task(old_selector, h.request)
        assert h.discovery.resolve.await_args.args == (original.name,)
        remembered = await h.client.store.get_project_channel(
            GUILD_ID, str(original.path)
        )
        assert remembered is not None
        assert (
            await h.client.store.get_project_channel(GUILD_ID, str(other.path)) is None
        )
    finally:
        view.stop()


async def test_picker_selection_removed_by_refresh_never_creates_a_channel(
    project_channels,
):
    h = project_channels
    project_id = h.project.name
    view = ProjectPickerView(h.client, CHANNEL_ID, h.discovery.projects())
    original_selector = project_options(view)
    h.discovery.items = ()
    h.request.data = {"values": [project_id]}
    try:
        await view._scheduled_task(original_selector, h.request)
        h.guild.create_text_channel.assert_not_awaited()
        assert "no longer available" in h.request.followup.send.await_args.args[0]
        assert h.request.followup.send.await_args.kwargs["ephemeral"] is True
    finally:
        view.stop()
