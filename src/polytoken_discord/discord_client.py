"""Discord controls: project channels, conversations, and correlated answers."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import re
from pathlib import Path
from typing import Any

import discord
from discord import app_commands

from .config import Project, Settings
from .discovery import ProjectDiscovery
from .engine import Engine
from .formatting import (
    KNOWN_INTERACTION_KINDS,
    available_response_kinds,
    interaction_kind,
)
from .runtime_types import PolytokenError
from .storage import StorageError, Store, sanitize_filename

log = logging.getLogger(__name__)
USER_ERRORS = (ValueError, StorageError, PolytokenError)


def _ranked_projects(projects, needle: str) -> list[Project]:
    """Order projects for autocomplete: basename matches come first.

    Discord caps autocomplete responses at 25 choices. Ranking exact and
    prefix basename matches ahead of loose label substrings keeps a typed
    folder name visible even in a long list.
    """
    query = needle.strip().lower()
    scored: list[tuple[int, str, str, Project]] = []
    for project in projects:
        label = project.display_name
        basename = project.path.name.lower()
        haystack = f"{label} {project.name}".lower()
        if query and query not in haystack:
            continue
        if not query:
            rank = 3
        elif basename == query:
            rank = 0
        elif basename.startswith(query):
            rank = 1
        elif query in basename:
            rank = 2
        else:
            rank = 3
        scored.append((rank, label.casefold(), project.name, project))
    scored.sort()
    return [project for _, _, _, project in scored]


def format_available_projects(projects, limit: int = 25) -> str:
    names = [project.display_name for project in projects]
    lines = [
        f"{len(names)} project folders available. Use /pin to choose one and "
        "open its channel."
    ]
    lines.extend(f"- {name}" for name in names[:limit])
    if len(names) > limit:
        lines.append(
            f"…and {len(names) - limit} more; type in /pin to search them all."
        )
    return "\n".join(lines)


class OwnerTree(app_commands.CommandTree):
    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        client = self.client
        if not client.settings.authorized(interaction.guild_id, interaction.user.id):
            await interaction.response.send_message(
                "This agent is restricted to its configured owners.", ephemeral=True
            )
            return False
        return True

    async def on_error(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError
    ) -> None:
        original = getattr(error, "original", error)
        if isinstance(original, USER_ERRORS):
            message = str(original)
        else:
            log.error("Discord command failed", exc_info=original)
            message = (
                "The command failed. Check the service log; no success was assumed."
            )
        if interaction.response.is_done():
            await interaction.followup.send(message[:1900], ephemeral=True)
        else:
            await interaction.response.send_message(message[:1900], ephemeral=True)


class AnswerModal(discord.ui.Modal, title="Answer the agent"):
    response_text = discord.ui.TextInput(
        label="Your answer", style=discord.TextStyle.paragraph, max_length=4000
    )

    def __init__(self, client: BridgeClient, question_id: str) -> None:
        super().__init__(timeout=600)
        self.client = client
        self.question_id = question_id

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not self.client.settings.authorized(
            interaction.guild_id, interaction.user.id
        ):
            await interaction.response.send_message(
                "You cannot operate this agent.", ephemeral=True
            )
            return
        await interaction.response.defer(ephemeral=True)
        try:
            await self.client.engine.answer(
                interaction.channel_id, self.question_id, str(self.response_text)
            )
        except USER_ERRORS as exc:
            await interaction.followup.send(str(exc)[:1900], ephemeral=True)
        else:
            await interaction.followup.send(
                "Answer acknowledged by Polytoken.", ephemeral=True
            )


class QuestionView(discord.ui.View):
    def __init__(
        self,
        client: BridgeClient,
        question_id: str,
        kind: str,
        payload: dict | None = None,
    ) -> None:
        super().__init__(timeout=None)
        self.client = client
        self.question_id = question_id
        payload = payload or {"preview": {"kind": kind}}
        kind = interaction_kind(payload)
        if kind not in KNOWN_INTERACTION_KINDS:
            return
        choices = []
        available = available_response_kinds(payload)
        boolean_kind = {
            "permission": "permission_answer",
            "confirmation": "confirmation_answer",
            "capability": "capability_answer",
            "goal_proposal": "goal_proposal_answer",
        }.get(kind)
        if boolean_kind in available:
            positive = "Accept goal" if kind == "goal_proposal" else "Approve / Yes"
            negative = "Reject goal" if kind == "goal_proposal" else "Deny / No"
            choices.extend(
                [
                    ("yes", positive, discord.ButtonStyle.success),
                    ("no", negative, discord.ButtonStyle.danger),
                ]
            )
        elif kind == "plan_handoff" and "plan_handoff_answer" in available:
            choices.extend(
                [
                    (
                        "implement_current_context",
                        "Implement here",
                        discord.ButtonStyle.primary,
                    ),
                    (
                        "implement_new_context",
                        "Implement in new context",
                        discord.ButtonStyle.primary,
                    ),
                    ("cancel", "Cancel plan", discord.ButtonStyle.secondary),
                ]
            )
        if "cancel" in available:
            choices.append(
                ('{"kind":"cancel"}', "Cancel request", discord.ButtonStyle.secondary)
            )
        for answer, label, style in choices:
            suffix = "cancel-request" if answer.startswith("{") else answer
            button = discord.ui.Button(
                label=label, style=style, custom_id=f"pt:{question_id}:{suffix}"
            )

            async def respond(
                interaction: discord.Interaction, value: str = answer
            ) -> None:
                await interaction.response.defer(ephemeral=True)
                try:
                    await self.client.engine.answer(
                        interaction.channel_id, self.question_id, value
                    )
                except USER_ERRORS as exc:
                    await interaction.followup.send(str(exc)[:1900], ephemeral=True)
                else:
                    await interaction.followup.send(
                        "Answer acknowledged by Polytoken.", ephemeral=True
                    )

            button.callback = respond
            self.add_item(button)
        if not available - {"cancel"}:
            return
        button = discord.ui.Button(
            label="Answer…", custom_id=f"pt:{question_id}:answer"
        )

        async def show_modal(interaction: discord.Interaction) -> None:
            await interaction.response.send_modal(AnswerModal(client, question_id))

        button.callback = show_modal
        self.add_item(button)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not self.client.settings.authorized(
            interaction.guild_id, interaction.user.id
        ):
            await interaction.response.send_message(
                "You cannot operate this agent.", ephemeral=True
            )
            return False
        return True


class SelectionView(discord.ui.View):
    """A paged selector bound to the conversation that opened it."""

    def __init__(
        self, client: BridgeClient, channel_id: int, kind: str, info: dict
    ) -> None:
        super().__init__(timeout=180)
        self.client = client
        self.channel_id = channel_id
        self.kind = kind
        self.info = info
        self.session_id = info["session_id"]
        self.page = 0
        self._build()

    @property
    def options(self) -> tuple:
        return (
            self.info["catalog"].models
            if self.kind == "model"
            else self.info["catalog"].facets
        )

    def content(self) -> str:
        current = self.info["current"]
        lines = [
            f"**Current model:** {current['model']}",
            f"**Reasoning effort:** {current['effort'] or 'default'}",
            f"**Current facet:** {current['facet']}",
        ]
        pending = self.info["pending"]
        if pending:
            lines.append(
                f"Unconfirmed {pending['kind']} change to {pending['target']}. Prompts are held. Use /selection-recover to explicitly keep this observed state."
            )
        elif not self.info["can_switch"]:
            lines.append(
                "Polytoken is busy or waiting for an answer. Finish that interaction, then refresh these choices."
            )
        else:
            lines.append(f"Choose a {self.kind} for this same conversation.")
        lines.append(
            f"Page {self.page + 1} of {max(1, (len(self.options) + 24) // 25)}"
        )
        return "\n".join(lines)[:1900]

    def _build(self) -> None:
        self.clear_items()
        start = self.page * 25
        visible = self.options[start : start + 25]
        if visible:
            choices = []
            for index, option in enumerate(visible, start):
                label = getattr(option, "label", None) or option.name
                description = (
                    option.name
                    if self.kind == "model"
                    else (option.description or option.name)
                )
                choices.append(
                    discord.SelectOption(
                        label=label[:100],
                        value=str(index),
                        description=description[:100],
                    )
                )
            selector = discord.ui.Select(
                placeholder=f"Choose a {self.kind}",
                options=choices,
                disabled=bool(self.info["pending"]) or not self.info["can_switch"],
                row=0,
            )

            async def select(interaction: discord.Interaction) -> None:
                try:
                    index = int(selector.values[0])
                    if not start <= index < start + len(visible):
                        raise ValueError("Choose an item from the current page.")
                    selected_name = visible[index - start].name
                except (ValueError, IndexError):
                    await interaction.response.send_message(
                        "Choose an item from the current page.", ephemeral=True
                    )
                    return
                await interaction.response.defer()
                try:
                    result = await self.client.engine.change_selection(
                        self.channel_id,
                        self.kind,
                        selected_name,
                        expected_session_id=self.session_id,
                    )
                except (ValueError, StorageError, PolytokenError) as exc:
                    await interaction.followup.send(str(exc)[:1900], ephemeral=True)
                else:
                    await interaction.edit_original_response(
                        content=result[:1900], view=None
                    )
                    self.stop()

            selector.callback = select
            self.add_item(selector)
        for step, label in ((-1, "Previous"), (1, "Next")):
            button = discord.ui.Button(
                label=label,
                row=1,
                disabled=(
                    self.page == 0 if step == -1 else start + 25 >= len(self.options)
                ),
            )

            async def page(interaction: discord.Interaction, delta: int = step) -> None:
                self.page = max(
                    0, min(self.page + delta, max(0, (len(self.options) - 1) // 25))
                )
                self._build()
                await interaction.response.edit_message(
                    content=self.content(), view=self
                )

            button.callback = page
            self.add_item(button)
        refresh = discord.ui.Button(label="Refresh", row=1)

        async def refresh_choices(interaction: discord.Interaction) -> None:
            await interaction.response.defer()
            try:
                info = await self.client.engine.selection_info(self.channel_id)
                if info["session_id"] != self.session_id:
                    raise ValueError(
                        "This channel changed conversations. Open the command again."
                    )
                self.info = info
                self.page = min(self.page, max(0, (len(self.options) - 1) // 25))
                self._build()
                await interaction.edit_original_response(
                    content=self.content(), view=self
                )
            except USER_ERRORS as exc:
                await interaction.followup.send(str(exc)[:1900], ephemeral=True)

        refresh.callback = refresh_choices
        self.add_item(refresh)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if (
            interaction.channel_id != self.channel_id
            or not self.client.settings.authorized(
                interaction.guild_id, interaction.user.id
            )
        ):
            await interaction.response.send_message(
                "This selector belongs to another conversation or operator.",
                ephemeral=True,
            )
            return False
        return True


class ProjectPickerView(discord.ui.View):
    """Select a discovered folder and provision its dedicated project channel."""

    def __init__(
        self,
        client: BridgeClient,
        origin_channel_id: int,
        projects: tuple,
        *,
        category: discord.CategoryChannel | None = None,
    ) -> None:
        super().__init__(timeout=180)
        self.client = client
        self.origin_channel_id = origin_channel_id
        self.projects = projects
        self.category = category
        self.page = 0
        self._build()

    def content(self) -> str:
        lines = [
            "**Choose a project folder**",
            "Selecting a folder creates its private Discord channel, or reopens its existing dedicated channel.",
        ]
        if not self.projects:
            lines.append(
                "No projects are currently available. Check the configured code roots with /projects, then refresh."
            )
        lines.append(
            f"{len(self.projects)} available projects · Page {self.page + 1} of {max(1, (len(self.projects) + 24) // 25)}"
        )
        for warning in self.client.discovery.warnings[:3]:
            lines.append(f"Discovery notice: {warning}")
        return "\n".join(lines)[:1900]

    def _build(self) -> None:
        self.clear_items()
        start = self.page * 25
        visible = self.projects[start : start + 25]
        if visible:
            selector = discord.ui.Select(
                placeholder="Choose a project folder",
                row=0,
                options=[
                    discord.SelectOption(
                        label=project.display_name[:100], value=project.name
                    )
                    for project in visible
                ],
            )
            offered = {project.name: project for project in visible}

            async def select(interaction: discord.Interaction) -> None:
                selected_id = selector.values[0] if selector.values else ""
                if selected_id not in offered:
                    await interaction.response.send_message(
                        "Choose a project from the displayed page.", ephemeral=True
                    )
                    return
                selected = offered[selected_id]
                await interaction.response.defer()
                try:
                    channel = await self.client.provision_project_channel(
                        interaction, selected_id, category=self.category
                    )
                except (
                    ValueError,
                    StorageError,
                    PolytokenError,
                    discord.HTTPException,
                ) as exc:
                    await interaction.followup.send(
                        f"Project channel could not be prepared: {exc}"[:1900],
                        ephemeral=True,
                    )
                else:
                    await interaction.edit_original_response(
                        content=f"**{selected.display_name}** is ready in {channel.mention}. Send a message there to use its persistent conversation.",
                        view=None,
                    )
                    self.stop()

            selector.callback = select
            self.add_item(selector)
        for step, label in ((-1, "Previous"), (1, "Next")):
            button = discord.ui.Button(
                label=label,
                row=1,
                disabled=(
                    self.page == 0 if step == -1 else start + 25 >= len(self.projects)
                ),
            )

            async def page(interaction: discord.Interaction, delta: int = step) -> None:
                self.page = max(
                    0, min(self.page + delta, max(0, (len(self.projects) - 1) // 25))
                )
                self._build()
                await interaction.response.edit_message(
                    content=self.content(), view=self
                )

            button.callback = page
            self.add_item(button)
        refresh = discord.ui.Button(label="Refresh folders", row=1)

        async def refresh_folders(interaction: discord.Interaction) -> None:
            await interaction.response.defer()
            self.projects = await self.client.discovery.refresh()
            self.page = min(self.page, max(0, (len(self.projects) - 1) // 25))
            self._build()
            await interaction.edit_original_response(content=self.content(), view=self)

        refresh.callback = refresh_folders
        self.add_item(refresh)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if (
            interaction.channel_id != self.origin_channel_id
            or not self.client.settings.authorized(
                interaction.guild_id, interaction.user.id
            )
        ):
            await interaction.response.send_message(
                "This project picker is restricted to its configured guild and operators.",
                ephemeral=True,
            )
            return False
        return True


class BridgeClient(discord.Client):
    def __init__(self, settings: Settings, store: Store, runtime: object) -> None:
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__(
            intents=intents, allowed_mentions=discord.AllowedMentions.none()
        )
        self.settings = settings
        self.store = store
        self.tree = OwnerTree(self)
        self.discovery = ProjectDiscovery(settings)
        self.engine = Engine(
            settings,
            store,
            runtime,
            self.send_outbox,
            project_resolver=self._resolve_bound_project,
        )
        self._project_creation_locks: dict[tuple[int, str], asyncio.Lock] = {}
        self._view_ids: set[str] = set()
        self._register_commands()

    async def setup_hook(self) -> None:
        await self.discovery.start()
        guild = discord.Object(id=self.settings.guild_id)
        self.tree.copy_global_to(guild=guild)
        await self.tree.sync(guild=guild)
        for question in await self.store.questions():
            self._register_question_view(question)

    async def close(self) -> None:
        await self.discovery.close()
        await super().close()

    async def on_ready(self) -> None:
        log.info("Discord connected; project controls available")
        await self.engine.start()

    def _register_question_view(self, question: dict) -> QuestionView | None:
        kind = interaction_kind(question["payload"])
        if kind not in KNOWN_INTERACTION_KINDS:
            return None
        view = QuestionView(self, question["id"], kind, question["payload"])
        if question["id"] not in self._view_ids:
            self.add_view(view)
            self._view_ids.add(question["id"])
        return view

    async def _confirm_followup(
        self,
        interaction: discord.Interaction,
        prompt: str,
        button_label: str,
        on_confirm,
        after=None,
    ) -> None:
        """Ephemeral confirm button for autonomy-increasing commands.

        on_confirm runs only after the tap; after(result_text) is an optional
        post-success hook used for the channel-visible audit line.
        """
        view = discord.ui.View(timeout=120)

        async def confirm(confirm_interaction: discord.Interaction) -> None:
            if not self.settings.authorized(
                getattr(confirm_interaction.guild, "id", None),
                confirm_interaction.user.id,
            ):
                await confirm_interaction.response.send_message(
                    "Not authorized.", ephemeral=True
                )
                return
            try:
                result = await on_confirm()
            except USER_ERRORS as exc:
                await confirm_interaction.response.send_message(
                    str(exc)[:1900], ephemeral=True
                )
                return
            await confirm_interaction.response.edit_message(
                content=str(result)[:1900], view=None
            )
            view.stop()
            if after is not None:
                await after(str(result))

        button = discord.ui.Button(label=button_label, style=discord.ButtonStyle.danger)
        button.callback = confirm
        view.add_item(button)
        await interaction.followup.send(prompt, view=view, ephemeral=True)

    async def send_outbox(self, item: dict) -> int:
        await self.wait_until_ready()
        channel = self.get_channel(item["channel_id"]) or await self.fetch_channel(
            item["channel_id"]
        )
        if (
            getattr(getattr(channel, "guild", None), "id", None)
            != self.settings.guild_id
        ):
            raise ValueError("Stored output channel is outside the configured guild.")
        metadata = item.get("metadata") or {}
        view = None
        if metadata.get("question_id"):
            question = await self.store.get_question(metadata["question_id"])
            if question and question["status"] != "resolved":
                view = self._register_question_view(question)
        uploads: list[discord.File] = []
        staged = item.get("attachments") or []
        if staged:
            uploads = self._open_outbound_attachments(staged)
        try:
            message = await channel.send(
                item["content"],
                files=uploads or None,
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except BaseException:
            for upload in uploads:
                with contextlib.suppress(Exception):
                    upload.close()
            raise
        for upload in uploads:
            upload.close()
        # Discord acknowledged the send, so the staged copies are no longer
        # needed. On any failure above they survive untouched for retry.
        await self._remove_staged(staged)
        return message.id

    def _open_outbound_attachments(self, attachments: Any) -> list[discord.File]:
        """Validate staged outbound attachments and open their file handles.

        Each entry is a {"path", "filename"} object produced by
        storage.stage_outbound_files; path must live under the bridge's
        attachment staging area so an outbox row can never send an arbitrary
        local file. Per-file and total sizes mirror the inbound upload cap.
        """
        limit = self.settings.attachment_limit_bytes
        staging_root = self.settings.attachment_directory.resolve()
        total = 0
        uploads: list[discord.File] = []
        for entry in attachments:
            path = Path(str(entry["path"])).resolve()
            if not path.is_relative_to(staging_root) or not path.is_file():
                raise ValueError(
                    "Staged attachment is missing or outside the bridge "
                    f"staging area: {path}"
                )
            size = path.stat().st_size
            if size > limit:
                raise ValueError(
                    f"Staged attachment exceeds the configured limit: {path.name}"
                )
            total += size
            if total > limit:
                raise ValueError(
                    "Staged attachments exceed the configured total upload limit."
                )
            uploads.append(
                discord.File(
                    str(path),
                    filename=sanitize_filename(
                        str(entry.get("filename") or path.name)
                    ),
                )
            )
        return uploads

    async def _remove_staged(self, attachments: Any) -> None:
        """Delete delivered staged files, then their empty staging directories.

        The layout is <attachment_directory>/<scope>/out/<key>/<name>; the key
        directory and its out/ parent are removed only when empty, so
        concurrent or surviving sends in other keys are never disturbed.
        """
        for entry in attachments or []:
            path = Path(str(entry["path"]))
            with contextlib.suppress(OSError):
                await asyncio.to_thread(path.unlink, missing_ok=True)
            for directory in (path.parent, path.parent.parent):
                with contextlib.suppress(OSError):
                    await asyncio.to_thread(directory.rmdir)

    async def on_message(self, message: discord.Message) -> None:
        if (
            message.author.bot
            or message.webhook_id
            or not self.settings.authorized(
                getattr(message.guild, "id", None), message.author.id
            )
        ):
            return
        try:
            if message.reference and message.reference.message_id:
                question = await self.store.question_by_discord_message(
                    message.reference.message_id
                )
                if question and not message.attachments:
                    await self.engine.answer(
                        message.channel.id, question["id"], message.content
                    )
                    with contextlib.suppress(discord.HTTPException):
                        await message.add_reaction("✅")
                    return
            binding = await self.store.get_binding(message.channel.id)
            if not binding:
                return
            text = message.content or ""
            expected_session = binding["session_id"]
            expected_revision = binding["revision"]
            saved: list[Path] = []
            if message.attachments:
                text, saved = await self._save_attachments(message, expected_session)
            accepted = False
            try:
                accepted = await self.engine.accept(
                    message.id,
                    message.channel.id,
                    message.author.id,
                    text,
                    expected_session_id=expected_session,
                    expected_revision=expected_revision,
                )
            finally:
                if not accepted:
                    # The binding check rejected or deduplicated this message;
                    # do not leave orphan files for a conversation that never
                    # received the reference.
                    for path in saved:
                        with contextlib.suppress(OSError):
                            await asyncio.to_thread(path.unlink, missing_ok=True)
            if accepted:
                with contextlib.suppress(discord.HTTPException):
                    await message.add_reaction("📥")
        except USER_ERRORS as exc:
            await message.reply(
                str(exc)[:1900],
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except Exception:
            log.exception("Incoming Discord message failed: %s", message.id)
            await message.reply(
                "I could not confirm that message. Check /status before retrying.",
                mention_author=False,
            )

    async def _save_attachments(
        self, message: discord.Message, session_id: str
    ) -> tuple[str, list[Path]]:
        total = sum(attachment.size for attachment in message.attachments)
        if total > self.settings.attachment_limit_bytes:
            raise ValueError("Attachments exceed the configured total upload limit.")
        directory = self.settings.attachment_directory / session_id
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        references = []
        saved_paths: list[Path] = []
        for attachment in message.attachments:
            safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", Path(attachment.filename).name)[
                :120
            ]
            destination = (
                directory / f"{message.id}-{attachment.id}-{safe_name or 'upload'}"
            )
            # discord.py downloads from Discord's supplied attachment URL. The gateway
            # never fetches an arbitrary user-provided URL as an attachment.
            data = await attachment.read()
            if len(data) > self.settings.attachment_limit_bytes:
                raise ValueError("Downloaded attachment exceeds the configured limit.")
            await asyncio.to_thread(destination.write_bytes, data)
            destination.chmod(0o600)
            references.append(f"@{destination}")
            saved_paths.append(destination)
        return "\n\nAttached local files:\n" + "\n".join(references), saved_paths

    async def _project_choices(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        if not self.settings.authorized(interaction.guild_id, interaction.user.id):
            return []
        return [
            app_commands.Choice(name=project.display_name[:100], value=project.name)
            for project in _ranked_projects(self.discovery.projects(), current)
        ][:25]

    async def _selection_choices(
        self, interaction: discord.Interaction, current: str, kind: str
    ) -> list[app_commands.Choice[str]]:
        if not self.settings.authorized(interaction.guild_id, interaction.user.id):
            return []
        options = await self.engine.cached_selection_choices(
            interaction.channel_id, kind
        )
        return [
            app_commands.Choice(
                name=(getattr(option, "label", None) or option.name)[:100],
                value=option.name,
            )
            for option in options
            if len(option.name) <= 100 and current.lower() in option.name.lower()
        ][:25]

    async def _model_choices(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        return await self._selection_choices(interaction, current, "model")

    async def _facet_choices(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        return await self._selection_choices(interaction, current, "facet")

    async def _project(self, name: str):
        return await self.discovery.resolve(name)

    async def _resolve_bound_project(self, name: str, path: str):
        return await self.discovery.resolve(name, bound_path=path)

    async def _managed_channel_drift(
        self, channel: discord.TextChannel, guild: discord.Guild
    ) -> str:
        """Describe why a remembered channel stopped being owner-private."""
        problems: list[str] = []
        overwrites = channel.overwrites
        everyone = overwrites.get(guild.default_role)
        if everyone is None or everyone.view_channel is not False:
            problems.append("@everyone is not denied view access")
        bot = overwrites.get(guild.me)
        if (
            bot is None
            or bot.view_channel is not True
            or bot.send_messages is not True
            or bot.read_message_history is not True
        ):
            problems.append("the bot's access overwrites are missing")
        for owner_id in self.settings.owner_ids:
            try:
                member = (
                    guild.get_member(owner_id) or await guild.fetch_member(owner_id)
                )
            except discord.NotFound:
                problems.append(f"owner {owner_id} is not in the guild")
                continue
            owner_overwrite = overwrites.get(member)
            if owner_overwrite is None or owner_overwrite.view_channel is not True:
                problems.append(f"owner {owner_id} lacks view access")
        return "; ".join(problems)

    async def provision_project_channel(
        self,
        interaction: discord.Interaction,
        project_id: str,
        *,
        name: str | None = None,
        category: discord.CategoryChannel | None = None,
        reuse: bool = True,
    ) -> discord.TextChannel:
        if not self.settings.authorized(interaction.guild_id, interaction.user.id):
            raise ValueError("You cannot create a project channel for this agent.")
        selected = await self._project(project_id)
        path = str(selected.path)
        key = (interaction.guild_id, path)
        lock = self._project_creation_locks.setdefault(key, asyncio.Lock())
        async with lock:
            # Revalidate after waiting: a directory may have disappeared or
            # been replaced since the picker was rendered.
            selected = await self._project(project_id)
            if str(selected.path) != path:
                raise ValueError(
                    "The selected project moved. Refresh the folder picker."
                )
            remembered = (
                await self.store.get_project_channel(interaction.guild_id, path)
                if reuse
                else None
            )
            if remembered:
                channel = self.get_channel(remembered["channel_id"])
                if channel is None:
                    try:
                        channel = await self.fetch_channel(remembered["channel_id"])
                    except discord.NotFound:
                        await self.store.forget_project_channel(
                            interaction.guild_id, path, remembered["channel_id"]
                        )
                if channel is not None:
                    if (
                        not isinstance(channel, discord.TextChannel)
                        or channel.guild.id != interaction.guild_id
                    ):
                        raise ValueError(
                            "The remembered project channel is not a text channel in this guild."
                        )
                    drift = await self._managed_channel_drift(
                        channel, interaction.guild
                    )
                    if drift:
                        raise ValueError(
                            "The remembered project channel is no longer private to the owners: "
                            f"{drift}. Recreate it with /project create, or restore "
                            "the channel overwrites before reuse."
                        )
                    await self.engine.pin(interaction.guild_id, channel.id, selected)
                    return channel
            if name is None:
                slug = re.sub(r"[^a-z0-9-]+", "-", selected.display_name.lower()).strip(
                    "-"
                )
                name = slug[:70] or "project"
                if len(slug) > 70:
                    name += "-" + hashlib.sha256(path.encode()).hexdigest()[:8]
            if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,79}", name):
                raise ValueError(
                    "Use a lowercase channel name with letters, numbers, and hyphens."
                )
            guild = interaction.guild
            if category is not None and category.guild.id != guild.id:
                raise ValueError("Choose a category in this guild.")
            overwrites = {
                guild.default_role: discord.PermissionOverwrite(view_channel=False),
                guild.me: discord.PermissionOverwrite(
                    view_channel=True,
                    send_messages=True,
                    read_message_history=True,
                    manage_threads=True,
                    send_messages_in_threads=True,
                    create_public_threads=True,
                    add_reactions=True,
                ),
            }
            for owner_id in self.settings.owner_ids:
                owner = guild.get_member(owner_id) or await guild.fetch_member(owner_id)
                overwrites[owner] = discord.PermissionOverwrite(
                    view_channel=True,
                    send_messages=True,
                    read_message_history=True,
                    send_messages_in_threads=True,
                )
            channel = await guild.create_text_channel(
                name,
                category=category,
                overwrites=overwrites,
                reason="Owner selected a Polytoken project folder",
            )
            await self.store.remember_project_channel(guild.id, path, channel.id)
            try:
                await self.engine.pin(guild.id, channel.id, selected)
            except Exception:
                await interaction.followup.send(
                    f"Created {channel.mention}, but binding failed. Use /bind inside it to select the project again.",
                    ephemeral=True,
                )
                raise
            return channel

    def _register_commands(self) -> None:
        @self.tree.command(
            name="model",
            description="Show models or switch this conversation's model between turns",
        )
        @app_commands.autocomplete(name=self._model_choices)
        async def model(
            interaction: discord.Interaction,
            name: str | None = None,
            effort: str | None = None,
        ) -> None:
            await interaction.response.defer(ephemeral=True)
            if name is not None:
                result = await self.engine.change_selection(
                    interaction.channel_id, "model", name, effort
                )
                await interaction.followup.send(result[:1900], ephemeral=True)
                return
            info = await self.engine.selection_info(interaction.channel_id)
            if effort is not None:
                result = await self.engine.change_selection(
                    interaction.channel_id,
                    "model",
                    info["current"]["model"],
                    effort,
                    expected_session_id=info["session_id"],
                )
                await interaction.followup.send(result[:1900], ephemeral=True)
                return
            view = SelectionView(self, interaction.channel_id, "model", info)
            await interaction.followup.send(view.content(), view=view, ephemeral=True)

        @self.tree.command(
            name="facet",
            description="Show facets or switch this conversation's facet between turns",
        )
        @app_commands.autocomplete(name=self._facet_choices)
        async def facet(
            interaction: discord.Interaction, name: str | None = None
        ) -> None:
            await interaction.response.defer(ephemeral=True)
            if name is not None:
                result = await self.engine.change_selection(
                    interaction.channel_id, "facet", name
                )
                await interaction.followup.send(result[:1900], ephemeral=True)
                return
            info = await self.engine.selection_info(interaction.channel_id)
            view = SelectionView(self, interaction.channel_id, "facet", info)
            await interaction.followup.send(view.content(), view=view, ephemeral=True)

        @self.tree.command(
            name="selection-recover",
            description="Keep the observed model/facet after an uncertain switch",
        )
        async def selection_recover(interaction: discord.Interaction) -> None:
            await interaction.response.defer(ephemeral=True)
            result = await self.engine.recover_selection(interaction.channel_id)
            await interaction.followup.send(result[:1900], ephemeral=True)

        @self.tree.command(
            name="projects",
            description="Refresh discovered project folders and list their channel bindings",
        )
        async def projects(interaction: discord.Interaction) -> None:
            await interaction.response.defer(ephemeral=True)
            available = await self.discovery.refresh()
            bindings = await self.store.list_bindings()
            lines = [format_available_projects(available)]
            for project in available:
                channels = [
                    f"<#{item['channel_id']}>"
                    for item in bindings
                    if item["project_path"] == str(project.path)
                ]
                if channels:
                    lines.append(
                        f"**{project.display_name}** — {', '.join(channels)}"
                    )
            lines.extend(
                f"Discovery notice: {warning}"
                for warning in self.discovery.warnings[:3]
            )
            await interaction.followup.send("\n".join(lines)[:1900], ephemeral=True)

        project_group = app_commands.Group(
            name="project", description="Create project channels"
        )

        @project_group.command(
            name="create", description="Create a private project channel and pin it"
        )
        @app_commands.autocomplete(project=self._project_choices)
        async def project_create(
            interaction: discord.Interaction,
            name: str,
            project: str,
            category: discord.CategoryChannel | None = None,
        ) -> None:
            await interaction.response.defer(ephemeral=True)
            selected = await self._project(project)
            channel = await self.provision_project_channel(
                interaction, project, name=name, category=category, reuse=False
            )
            await interaction.followup.send(
                f"Created {channel.mention} for **{selected.display_name}**. Send a message to start its session.",
                ephemeral=True,
            )

        self.tree.add_command(project_group)

        @self.tree.command(
            name="pin",
            description="Choose a project folder and create or reopen its dedicated channel",
        )
        @app_commands.autocomplete(project=self._project_choices)
        async def pin(
            interaction: discord.Interaction,
            project: str | None = None,
            category: discord.CategoryChannel | None = None,
        ) -> None:
            await interaction.response.defer(ephemeral=True)
            if project is not None:
                selected = await self._project(project)
                channel = await self.provision_project_channel(
                    interaction, project, category=category
                )
                await interaction.followup.send(
                    f"**{selected.display_name}** is ready in {channel.mention}.",
                    ephemeral=True,
                )
                return
            available = await self.discovery.refresh()
            view = ProjectPickerView(
                self, interaction.channel_id, available, category=category
            )
            await interaction.followup.send(view.content(), view=view, ephemeral=True)

        @self.tree.command(
            name="bind",
            description="Bind this existing channel or thread to a project folder",
        )
        @app_commands.autocomplete(project=self._project_choices)
        async def bind(interaction: discord.Interaction, project: str) -> None:
            if not isinstance(
                interaction.channel, (discord.TextChannel, discord.Thread)
            ):
                raise ValueError("Bind a text channel or thread.")
            await interaction.response.defer(ephemeral=True)
            selected = await self._project(project)
            await self.engine.pin(
                interaction.guild_id, interaction.channel_id, selected
            )
            await interaction.followup.send(
                f"Bound to **{selected.display_name}**. This conversation is persistent.",
                ephemeral=True,
            )

        @self.tree.command(
            name="unpin",
            description="Stop routing new messages; preserve existing work and history",
        )
        async def unpin(interaction: discord.Interaction) -> None:
            binding = await self.store.unpin(interaction.channel_id)
            await interaction.response.send_message(
                "Unpinned. Accepted work and pending output are retained."
                if binding
                else "This channel has no binding.",
                ephemeral=True,
            )

        @self.tree.command(
            name="new",
            description="Start a fresh conversation in this pinned channel when idle",
        )
        async def new(interaction: discord.Interaction) -> None:
            await interaction.response.defer(ephemeral=True)
            await self.engine.rotate(interaction.channel_id)
            await interaction.followup.send(
                "A fresh conversation is ready. Previous session history is retained.",
                ephemeral=True,
            )

        @self.tree.command(
            name="thread",
            description="Create a separate project conversation in a thread",
        )
        async def thread(interaction: discord.Interaction, title: str) -> None:
            binding = await self.store.get_binding(interaction.channel_id)
            if not binding or not isinstance(interaction.channel, discord.TextChannel):
                raise ValueError(
                    "Create a conversation thread from a pinned project text channel."
                )
            await interaction.response.defer(ephemeral=True)
            selected = await self._resolve_bound_project(
                binding["project_key"], binding["project_path"]
            )
            created = await interaction.channel.create_thread(
                name=title[:100],
                type=discord.ChannelType.public_thread,
                auto_archive_duration=1440,
                reason="Owner requested a separate project conversation",
            )
            await self.engine.pin(interaction.guild_id, created.id, selected)
            await interaction.followup.send(
                f"Created {created.mention} with its own session.", ephemeral=True
            )

        @self.tree.command(
            name="status",
            description="Show this channel's session, pending work, and local attach command",
        )
        async def status(interaction: discord.Interaction) -> None:
            await interaction.response.send_message(
                (await self.engine.status(interaction.channel_id))[:1900],
                ephemeral=True,
            )

        @self.tree.command(
            name="queue", description="List queued or unresolved message IDs"
        )
        async def queue(interaction: discord.Interaction) -> None:
            row = await self.engine._bound_session(interaction.channel_id)
            items = await self.store.list_inbox(
                row["id"],
                states=["queued", "dispatching", "accepted", "uncertain", "failed"],
            )
            lines = [
                f"{item['message_id']} — {item['state']} — {item['content'][:90]}"
                for item in items[-15:]
            ]
            dead = await self.store.dead_outbox_rows(interaction.channel_id)
            for outbox_row in dead[-10:]:
                lines.append(
                    f"outbox {outbox_row['id']} — undeliverable — {outbox_row['last_error']}"
                )
            text = "\n".join(lines)
            await interaction.response.send_message(
                text[:1900] or "No queued or unresolved messages.", ephemeral=True
            )

        @self.tree.command(
            name="redrive",
            description="Requeue undeliverable Discord output for this channel",
        )
        async def redrive(interaction: discord.Interaction) -> None:
            count = await self.engine.redrive(interaction.channel_id)
            await interaction.response.send_message(
                f"Requeued {count} undeliverable item(s)."
                if count
                else "No undeliverable output for this channel.",
                ephemeral=True,
            )

        @self.tree.command(
            name="permissions",
            description="Show or change the session's permission posture",
        )
        @app_commands.choices(
            mode=[
                app_commands.Choice(name="standard", value="standard"),
                app_commands.Choice(name="bypass", value="bypass"),
                app_commands.Choice(name="bypass_plus", value="bypass_plus"),
                app_commands.Choice(name="autonomous", value="autonomous"),
            ]
        )
        async def permissions(
            interaction: discord.Interaction, mode: str | None = None
        ) -> None:
            await interaction.response.defer(ephemeral=True)
            if mode is None:
                result = await self.engine.permission_posture(interaction.channel_id)
                await interaction.followup.send(result[:1900], ephemeral=True)
                return
            if mode not in self.engine.PERMISSION_MODES:
                raise ValueError(
                    f"Mode must be one of: {', '.join(self.engine.PERMISSION_MODES)}."
                )
            channel = self.get_channel(interaction.channel_id)

            async def apply() -> str:
                return await self.engine.set_permission_mode(
                    interaction.channel_id, mode
                )

            async def announce(result_text: str) -> None:
                if isinstance(channel, discord.TextChannel):
                    with contextlib.suppress(discord.HTTPException):
                        await channel.send(
                            f"⚙️ Permission mode set to **{mode}** by <@{interaction.user.id}>."
                        )

            await self._confirm_followup(
                interaction,
                f"Set permission mode to **{mode}**? In bypass/autonomous modes the daemon stops asking before running tools.",
                f"Confirm {mode}",
                apply,
                after=announce,
            )

        @self.tree.command(
            name="autodrain", description="Toggle daemon notification auto-drain"
        )
        @app_commands.choices(
            state=[
                app_commands.Choice(name="on", value="on"),
                app_commands.Choice(name="off", value="off"),
            ]
        )
        async def autodrain(interaction: discord.Interaction, state: str) -> None:
            await interaction.response.defer(ephemeral=True)
            result = await self.engine.set_autodrain(
                interaction.channel_id, state == "on"
            )
            await interaction.followup.send(result[:1900], ephemeral=True)

        @self.tree.command(
            name="goal", description="Goal mode: status, set, pause, resume, clear"
        )
        @app_commands.choices(
            action=[
                app_commands.Choice(name="status", value="status"),
                app_commands.Choice(name="set", value="set"),
                app_commands.Choice(name="pause", value="pause"),
                app_commands.Choice(name="resume", value="resume"),
                app_commands.Choice(name="clear", value="clear"),
            ]
        )
        async def goal(
            interaction: discord.Interaction,
            action: str,
            summary: str | None = None,
        ) -> None:
            await interaction.response.defer(ephemeral=True)
            if action == "set" and not (summary or "").strip():
                raise ValueError("Setting a goal requires a summary.")
            if action == "set":

                async def apply() -> str:
                    return await self.engine.goal(
                        interaction.channel_id, "set", summary
                    )

                await self._confirm_followup(
                    interaction,
                    f"Set this goal and let goal mode drive the session? Summary: {(summary or '')[:200]}",
                    "Confirm goal",
                    apply,
                )
                return
            result = await self.engine.goal(interaction.channel_id, action, summary)
            await interaction.followup.send(result[:1900], ephemeral=True)

        @self.tree.command(
            name="clear", description="Clear this conversation's live context (binding and session stay)"
        )
        async def clear(interaction: discord.Interaction) -> None:
            await interaction.response.defer(ephemeral=True)
            result = await self.engine.clear_context(interaction.channel_id)
            await interaction.followup.send(result[:1900], ephemeral=True)

        @self.tree.command(
            name="rewind", description="Rewind the conversation to an earlier point"
        )
        async def rewind(
            interaction: discord.Interaction,
            index: int | None = None,
            prompt_id: str | None = None,
        ) -> None:
            await interaction.response.defer(ephemeral=True)
            result = await self.engine.rewind(
                interaction.channel_id, to_message_index=index, to_prompt_id=prompt_id
            )
            await interaction.followup.send(result[:1900], ephemeral=True)

        @self.tree.command(
            name="jobs", description="List this session's background jobs"
        )
        async def jobs(interaction: discord.Interaction) -> None:
            await interaction.response.defer(ephemeral=True)
            result = await self.engine.jobs(interaction.channel_id)
            await interaction.followup.send(result[:1900], ephemeral=True)

        @self.tree.command(
            name="job",
            description="Peek output, read the result, or cancel a background job",
        )
        @app_commands.choices(
            action=[
                app_commands.Choice(name="peek", value="peek"),
                app_commands.Choice(name="result", value="result"),
                app_commands.Choice(name="cancel", value="cancel"),
            ]
        )
        async def job(
            interaction: discord.Interaction, handle: str, action: str
        ) -> None:
            await interaction.response.defer(ephemeral=True)
            result = await self.engine.job(
                interaction.channel_id, handle, action
            )
            await interaction.followup.send(result[:1900], ephemeral=True)

        @self.tree.command(
            name="subagent", description="Preview a subagent's recent activity"
        )
        async def subagent(interaction: discord.Interaction, handle: str) -> None:
            await interaction.response.defer(ephemeral=True)
            result = await self.engine.subagent(interaction.channel_id, handle)
            await interaction.followup.send(result[:1900], ephemeral=True)

        @self.tree.command(
            name="unsend", description="Take back the newest queued message"
        )
        async def unsend(interaction: discord.Interaction) -> None:
            await interaction.response.defer(ephemeral=True)
            result = await self.engine.unsend(interaction.channel_id)
            await interaction.followup.send(result[:1900], ephemeral=True)

        @self.tree.command(name="title", description="Set this session's title")
        async def title(interaction: discord.Interaction, name: str) -> None:
            await interaction.response.defer(ephemeral=True)
            result = await self.engine.set_title(interaction.channel_id, name)
            await interaction.followup.send(result[:1900], ephemeral=True)

        @self.tree.command(
            name="compact",
            description="Compact this conversation's context (daemon-side)",
        )
        async def compact(
            interaction: discord.Interaction, guidance: str | None = None
        ) -> None:
            await interaction.response.defer(ephemeral=True)
            result = await self.engine.compact(interaction.channel_id, guidance)
            await interaction.followup.send(result[:1900], ephemeral=True)

        @self.tree.command(
            name="ask", description="Submit a prompt to this pinned project"
        )
        async def ask(interaction: discord.Interaction, prompt: str) -> None:
            # Accept waits on the session lock and can pass through launch and
            # submit; acknowledge within Discord's interaction deadline first.
            await interaction.response.defer(ephemeral=True)
            accepted = await self.engine.accept(
                interaction.id, interaction.channel_id, interaction.user.id, prompt
            )
            if accepted:
                await interaction.followup.send(
                    "Queued in this project's conversation.", ephemeral=True
                )
            else:
                await interaction.followup.send(
                    "That message was already queued.", ephemeral=True
                )

        @self.tree.command(
            name="answer", description="Answer a specific pending agent question"
        )
        async def answer(
            interaction: discord.Interaction, question: str, response: str
        ) -> None:
            await interaction.response.defer(ephemeral=True)
            await self.engine.answer(interaction.channel_id, question, response)
            await interaction.followup.send(
                "Answer acknowledged by Polytoken.", ephemeral=True
            )

        @self.tree.command(
            name="cancel", description="Cancel the currently active turn"
        )
        async def cancel(interaction: discord.Interaction) -> None:
            await interaction.response.defer(ephemeral=True)
            await interaction.followup.send(
                await self.engine.cancel(interaction.channel_id), ephemeral=True
            )

        @self.tree.command(
            name="stop", description="Stop an idle session while retaining its history"
        )
        async def stop(interaction: discord.Interaction) -> None:
            await interaction.response.defer(ephemeral=True)
            await interaction.followup.send(
                await self.engine.stop(interaction.channel_id), ephemeral=True
            )

        @self.tree.command(
            name="resume", description="Resume the saved conversation for this channel"
        )
        async def resume(interaction: discord.Interaction) -> None:
            await interaction.response.defer(ephemeral=True)
            await interaction.followup.send(
                await self.engine.resume(interaction.channel_id), ephemeral=True
            )

        @self.tree.command(
            name="recover",
            description="Resolve an uncertain submission after checking the session",
        )
        @app_commands.choices(
            action=[
                app_commands.Choice(
                    name="Acknowledge without resubmitting", value="acknowledge"
                ),
                app_commands.Choice(name="Explicitly retry the prompt", value="retry"),
            ]
        )
        async def recover(
            interaction: discord.Interaction,
            message_id: str,
            action: app_commands.Choice[str],
        ) -> None:
            await interaction.response.defer(ephemeral=True)
            if not message_id.isdecimal():
                raise ValueError("Use a message ID from /queue.")
            await interaction.followup.send(
                await self.engine.recover(
                    interaction.channel_id, int(message_id), action.value
                ),
                ephemeral=True,
            )
