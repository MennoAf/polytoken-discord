"""Reuse drift, /ask acknowledgment order, and attachment-race regressions."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest
import pytest_asyncio
from test_discord_client import BOT_ID, CHANNEL_ID, GUILD_ID, OWNER_ID
from test_discord_client import bridge as bridge  # noqa: F401
from test_discord_client import interaction, message
from test_project_channels import (
    ProjectChannels,
    attach_discord_edges,
    picker_request,
    text_channel,
)

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def reuse(bridge, monkeypatch):
    project = bridge.settings.projects["weft"]
    discovery = DiscoverySnapshotShim(project)
    channels = {}
    guild = SimpleNamespace(
        id=GUILD_ID,
        default_role=discord.Object(id=GUILD_ID),
        me=discord.Object(id=BOT_ID),
        get_member=Mock(return_value=discord.Object(id=OWNER_ID)),
        fetch_member=AsyncMock(return_value=discord.Object(id=OWNER_ID)),
        create_text_channel=AsyncMock(),
    )
    attach_discord_edges(bridge, discovery, guild, channels, monkeypatch)
    request = picker_request()
    request.guild = guild
    request.channel = text_channel(guild, CHANNEL_ID, "agent-control")
    return ProjectChannels(bridge, discovery, guild, request, channels)


class DiscoverySnapshotShim:
    """Minimal discovery double satisfying provision_project_channel."""

    def __init__(self, project):
        self.items = (project,)
        self.warnings = ()
        self.partial = False
        self.resolve = AsyncMock(side_effect=self._resolve)
        self.refresh = AsyncMock()
        self.close = AsyncMock()

    def projects(self):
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


async def test_reuse_fails_closed_when_channel_is_no_longer_private(reuse):
    h = reuse
    channel = text_channel(h.guild, 700)
    h.channels[700] = channel
    await h.client.store.remember_project_channel(GUILD_ID, str(h.project.path), 700)
    channel.overwrites.pop(h.guild.default_role)

    with pytest.raises(ValueError, match="no longer private"):
        await h.client.provision_project_channel(h.request, "weft")

    h.guild.create_text_channel.assert_not_awaited()


async def test_reuse_fails_closed_when_owner_lost_access(reuse):
    h = reuse
    channel = text_channel(h.guild, 700)
    h.channels[700] = channel
    await h.client.store.remember_project_channel(GUILD_ID, str(h.project.path), 700)
    channel.overwrites.pop(h.guild.get_member(OWNER_ID))

    with pytest.raises(ValueError, match="owner"):
        await h.client.provision_project_channel(h.request, "weft")

    h.guild.create_text_channel.assert_not_awaited()


async def test_private_reuse_passes_drift_check_and_repins(reuse):
    h = reuse
    channel = text_channel(h.guild, 700)
    h.channels[700] = channel
    await h.client.store.remember_project_channel(GUILD_ID, str(h.project.path), 700)

    result = await h.client.provision_project_channel(h.request, "weft")

    assert result.id == 700
    binding = await h.client.store.get_binding(700)
    assert binding["project_key"] == h.project.name
    assert binding["project_path"] == str(h.project.path)
    h.guild.create_text_channel.assert_not_awaited()


async def test_ask_defers_before_accepting(bridge, monkeypatch):
    order = []

    async def accept(message_id, channel_id, author_id, text, **kwargs):
        order.append("accept")
        return True

    monkeypatch.setattr(bridge.engine, "accept", accept)
    request = interaction()
    request.response = SimpleNamespace(
        send_message=AsyncMock(),
        defer=AsyncMock(side_effect=lambda **kwargs: order.append("defer")),
        send_modal=AsyncMock(),
        is_done=Mock(return_value=False),
    )

    await bridge.tree.get_command("ask").callback(request, "Do the thing")

    assert order == ["defer", "accept"]
    request.followup.send.assert_awaited_once_with(
        "Queued in this project's conversation.", ephemeral=True
    )


async def test_attachment_files_removed_when_binding_rotated_mid_download(
    bridge, tmp_path, monkeypatch
):
    project = bridge.settings.projects["weft"]
    binding = await bridge.store.pin(GUILD_ID, CHANNEL_ID, project.name, str(project.path))
    expected_session = binding["session_id"]
    saved = [tmp_path / "a.bin", tmp_path / "b.bin"]
    for path in saved:
        path.write_bytes(b"payload")

    async def fake_save(incoming, session_id):
        # The operator rotated the conversation while Discord downloads ran.
        assert session_id == expected_session
        await bridge.store.rotate_session(CHANNEL_ID)
        return "\n\nAttached local files:\n@" + str(saved[0]), saved

    monkeypatch.setattr(bridge, "_save_attachments", fake_save)
    incoming = message(content="Use these files")
    incoming.attachments = [
        SimpleNamespace(size=7, filename="a.bin", id=1, read=AsyncMock())
    ]

    await bridge.on_message(incoming)

    assert all(not path.exists() for path in saved)
    current = await bridge.store.get_binding(CHANNEL_ID)
    assert current["session_id"] != expected_session
    assert await bridge.store.list_inbox(current["session_id"]) == []
    incoming.reply.assert_awaited_once()
