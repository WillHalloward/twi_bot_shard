import asyncio
import contextlib
import csv
import io
import mimetypes
import os
import re
import tempfile
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit

import AO3
import discord
import gallery_dl
from discord import app_commands

from utils.base_cog import BaseCog
from utils.command_groups import gallery_admin
from utils.decorators import log_command
from utils.error_handling import handle_interaction_errors
from utils.gallery_data_extractor import GalleryDataExtractor
from utils.permissions import (
    app_admin_or_me_check,
)
from utils.repositories import (
    CreatorLinkRepository,
    GalleryMementosRepository,
    GalleryMigrationRepository,
)
from utils.validation import validate_interaction_params

ao3_pattern = r"https?://archiveofourown\.org/\S+"
twitter_pattern = (
    r"((?:https?://)?(?:www\.|mobile\.)?(?:(?:[fv]x)?twitter|x)\.com/[^/]+/status/\d+)"
)
instagram_pattern = r"https?://www.instagram.com/p/[^/]+"
discord_file_pattern = (
    # The query string holds the signature; Discord refuses links without it.
    r"https?://cdn\.discordapp\.com/attachments/\d+/\d+/[^?\s]+(?:\?[^\s<>]*)?"
)

# How long (seconds) the repost UI views stay interactive before their
# controls are disabled. Kept well under the 15-minute interaction-token
# lifetime so on_timeout can still edit the (ephemeral) message.
VIEW_TIMEOUT = 180.0


def _safe_attachment_filename(name: str) -> str:
    """Sanitize a filename so Discord's stored name matches ``attachment://``."""
    base = os.path.basename(name)
    stem, ext = os.path.splitext(base)
    safe_stem = re.sub(r"[^A-Za-z0-9._-]", "_", stem).strip("._") or "file"
    safe_ext = re.sub(r"[^A-Za-z0-9.]", "", ext)
    return f"{safe_stem}{safe_ext}"


class RepostModal(discord.ui.Modal, title="Repost"):  # type: ignore[call-arg]  # discord.py stubs reject title=
    def __init__(
        self, mention: str, jump_url: str, title: str, extra_description=None
    ) -> None:
        super().__init__()

        self.extra_description = extra_description
        self.title_item = discord.ui.TextInput(
            label="Title",
            style=discord.TextStyle.short,
            placeholder="The title of the embed",
            default=title,
            required=False,
        )
        self.add_item(self.title_item)
        if extra_description is None:
            self.description_item = discord.ui.TextInput(
                label="Description",
                style=discord.TextStyle.long,
                placeholder="The Description of the embed",
                default=f"Created by: {mention}\nSource: {jump_url}",
                required=False,
            )
        else:
            self.description_item = discord.ui.TextInput(
                label="Description",
                style=discord.TextStyle.long,
                placeholder="The Description of the embed",
                default=f"Created by: {mention}\nSource: {jump_url}\n{extra_description}",
                required=False,
            )
        self.add_item(self.description_item)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        self.stop()


class RepostMenu(discord.ui.View):
    def __init__(
        self,
        mention: str,
        jump_url: str,
        title: str,
        description_item=None,
        invoker: discord.User | discord.Member | None = None,
    ) -> None:
        super().__init__(timeout=VIEW_TIMEOUT)
        self.invoker = invoker
        self.message: discord.Message | None = None
        self.title_item: str | None = None
        self.description_item = description_item
        self.mention = mention
        self.jump_url = jump_url
        self.title = title

        self.channel_select = discord.ui.Select(placeholder="Where to post?")
        self.channel_select.callback = self.channel_select_callback
        self.add_item(self.channel_select)

        self.submit_button = discord.ui.Button(
            label="Submit", style=discord.ButtonStyle.primary, emoji="✅", disabled=True
        )
        self.submit_button.callback = self.submit_callback
        self.add_item(self.submit_button)

        self.title_button = discord.ui.Button(
            label="Set Title",
            style=discord.ButtonStyle.primary,
            emoji="📝",
            disabled=True,
        )
        self.title_button.callback = self.modal_open_callback
        self.add_item(self.title_button)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        """Only the mod who started the repost flow may drive this menu."""
        if self.invoker is None or interaction.user.id == self.invoker.id:
            return True
        await interaction.response.send_message(
            "❌ This repost menu belongs to someone else. "
            "Use the Repost context menu yourself to start your own.",
            ephemeral=True,
        )
        return False

    async def on_timeout(self) -> None:
        """Disable the controls so a stale menu doesn't look interactive."""
        self.channel_select.disabled = True
        self.submit_button.disabled = True
        self.title_button.disabled = True
        if self.message is not None:
            # The message may already have been deleted (e.g. by the caller's
            # timeout cleanup) — that's fine, there is nothing left to update.
            with contextlib.suppress(discord.HTTPException):
                await self.message.edit(view=self)

    async def channel_select_callback(self, interaction: discord.Interaction) -> None:
        for option in self.channel_select.options:
            if int(option.value) == int(self.channel_select.values[0]):
                self.channel_select.placeholder = option.label
        self.title_button.disabled = False
        await interaction.response.edit_message(view=self)

    async def modal_open_callback(self, interaction: discord.Interaction) -> None:
        modal = RepostModal(
            jump_url=self.jump_url,
            mention=self.mention,
            title=self.title,
            extra_description=self.description_item,
        )
        await interaction.response.send_modal(modal)
        await modal.wait()
        self.title_item = modal.title_item.value
        self.description_item = modal.description_item.value
        self.submit_button.disabled = False
        await self.message.edit(view=self)  # type: ignore[union-attr]  # message set after init

    async def submit_callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        self.stop()


class ButtonView(discord.ui.View):
    def __init__(self, invoker: discord.User | discord.Member) -> None:
        super().__init__(timeout=VIEW_TIMEOUT)
        self.repost_choice: int | None = None
        self.invoker = invoker
        self.interaction: discord.Interaction | None = None
        self.message: discord.Message | None = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        """Only the invoking mod may pick a repost type; tell others why."""
        if interaction.user.id == self.invoker.id:
            return True
        await interaction.response.send_message(
            "❌ This repost menu belongs to someone else. "
            "Use the Repost context menu yourself to start your own.",
            ephemeral=True,
        )
        return False

    async def on_timeout(self) -> None:
        """Disable the buttons so a stale menu doesn't look interactive."""
        for item in self.children:
            if isinstance(item, discord.ui.Button):
                item.disabled = True
        if self.message is not None:
            # The message may already have been deleted (e.g. by the caller's
            # timeout cleanup) — that's fine, there is nothing left to update.
            with contextlib.suppress(discord.HTTPException):
                await self.message.edit(view=self)

    def _choose(self, interaction: discord.Interaction, choice: int) -> None:
        self.repost_choice = choice
        self.interaction = interaction
        self.stop()

    @discord.ui.button(
        label="Attachment",
        style=discord.ButtonStyle.secondary,
        emoji="📎",
        disabled=True,
    )
    async def attachment(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        self._choose(interaction, 1)

    @discord.ui.button(
        label="AO3", style=discord.ButtonStyle.secondary, emoji="📖", disabled=True
    )
    async def ao3(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        self._choose(interaction, 2)

    @discord.ui.button(
        label="Twitter", style=discord.ButtonStyle.secondary, emoji="🐦", disabled=True
    )
    async def twitter(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        self._choose(interaction, 3)

    @discord.ui.button(
        label="Instagram",
        style=discord.ButtonStyle.secondary,
        emoji="📸",
        disabled=True,
    )
    async def instagram(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        self._choose(interaction, 4)

    @discord.ui.button(
        label="Text", style=discord.ButtonStyle.secondary, emoji="📝", disabled=False
    )
    async def text(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        self._choose(interaction, 5)

    @discord.ui.button(
        label="Discord File",
        style=discord.ButtonStyle.secondary,
        emoji="📁",
        disabled=True,
    )
    async def discord_file(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        self._choose(interaction, 6)


class GalleryCog(BaseCog, name="Gallery & Mementos"):  # type: ignore[call-arg]  # discord.py stubs reject name=
    """Gallery reposting (context menu + repost handlers) and gallery-migration tooling."""

    def __init__(self, bot) -> None:
        super().__init__(bot)
        self.bot = bot
        self.repost_cache: list = []

        # Initialize repositories and data extractor
        self.gallery_mementos_repo = GalleryMementosRepository(bot.get_db_session)
        self.creator_link_repo = CreatorLinkRepository(bot.get_db_session)
        self.migration_repo = GalleryMigrationRepository(bot.get_db_session)
        self.data_extractor = GalleryDataExtractor()

        # Create context menu after method is defined
        self.repost_context_menu = app_commands.ContextMenu(
            name="Repost",
            callback=self.repost,
        )
        self.bot.tree.add_command(self.repost_context_menu)

    async def cog_unload(self) -> None:
        self.bot.tree.remove_command(
            self.repost_context_menu.name, type=self.repost_context_menu.type
        )

    async def cog_load(self) -> None:
        # Bind commands in the gallery_admin group to this cog instance
        # Commands added to external groups don't get automatically bound
        cog_method_names = {
            "set_repost",
            "extract_gallery_data",
            "gallery_migration_stats",
            "review_gallery_entries",
            "update_gallery_tags",
            "mark_entry_reviewed",
        }

        for cmd in gallery_admin.commands:
            if cmd.callback.__name__ in cog_method_names:
                cmd.binding = self

        # Load gallery mementos from database using repository
        self.repost_cache = await self.gallery_mementos_repo.get_all()

    @app_commands.default_permissions(ban_members=True)
    @handle_interaction_errors
    @log_command("repost")
    @validate_interaction_params(
        message=lambda x: x if isinstance(x, discord.Message) else None
    )
    async def repost(
        self, interaction: discord.Interaction, message: discord.Message
    ) -> None:
        """Analyze a message and provide options to repost its content to configured channels.

        Args:
            interaction: The Discord interaction
            message: The message to analyze for repostable content
        """
        # Acknowledge immediately; analyzing the message and building the menu can
        # run past Discord's 3-second window and 404 with 10062 (Unknown interaction).
        # The menu is then surfaced via edit_original_response so it stays the
        # "original response" that delete_original_response() can later remove.
        # Ephemeral: the menu is a personal control surface for the invoking
        # mod, not channel content — nobody else should see (or click) it.
        await interaction.response.defer(ephemeral=True)

        repost_type = []

        # Check for attachments
        if message.attachments:
            repost_type.append(1)

        # Check for various URL patterns with error handling
        try:
            if message.content and re.search(ao3_pattern, message.content):
                repost_type.append(2)
            if message.content and re.search(twitter_pattern, message.content):
                repost_type.append(3)
            if message.content and re.search(instagram_pattern, message.content):
                repost_type.append(4)
            if message.content and re.search(discord_file_pattern, message.content):
                repost_type.append(6)
        except re.error as e:
            self.logger.error(
                f"Regex error in repost command: {e}",
                extra={
                    "command": "repost",
                    "user_id": interaction.user.id,
                    "guild_id": interaction.guild_id,
                    "message_id": message.id,
                },
            )
            await interaction.followup.send(
                "❌ Error analyzing message content. Please try again.", ephemeral=True
            )
            return

        # If no specific content found, default to text repost
        if not repost_type:
            repost_type.append(5)

        if repost_type:
            view = ButtonView(invoker=interaction.user)

            embed = discord.Embed(
                title="Repost",
                description="I found the following repostable content in that message",
                color=discord.Color.green(),
            )
            if 1 in repost_type:
                attachment_count = len(message.attachments)
                embed.add_field(
                    name="📎 Attachments",
                    value=f"Found {attachment_count} attachment{'s' if attachment_count != 1 else ''}",
                    inline=False,
                )
                view.attachment.disabled = False
            if 2 in repost_type:
                try:
                    ao3_match = re.search(ao3_pattern, message.content)
                    ao3_url = ao3_match.group(0) if ao3_match else "Unknown AO3 link"
                    embed.add_field(
                        name="📚 AO3 Link",
                        value=f"Found AO3 link: {ao3_url}",
                        inline=False,
                    )
                    view.ao3.disabled = False
                except (AttributeError, IndexError):
                    self.logger.warning(
                        "Failed to extract AO3 URL from message",
                        extra={
                            "command": "repost",
                            "user_id": interaction.user.id,
                            "message_id": message.id,
                        },
                    )
            if 3 in repost_type:
                try:
                    twitter_match = re.search(twitter_pattern, message.content)
                    twitter_url = (
                        twitter_match.group(0)
                        if twitter_match
                        else "Unknown Twitter link"
                    )
                    embed.add_field(
                        name="🐦 Twitter/X Link",
                        value=f"Found Twitter/X link: {twitter_url}",
                        inline=False,
                    )
                    view.twitter.disabled = False
                except (AttributeError, IndexError):
                    self.logger.warning(
                        "Failed to extract Twitter URL from message",
                        extra={
                            "command": "repost",
                            "user_id": interaction.user.id,
                            "message_id": message.id,
                        },
                    )
            if 4 in repost_type:
                try:
                    instagram_match = re.search(instagram_pattern, message.content)
                    instagram_url = (
                        instagram_match.group(0)
                        if instagram_match
                        else "Unknown Instagram link"
                    )
                    embed.add_field(
                        name="📷 Instagram Link",
                        value=f"Found Instagram link: {instagram_url}",
                        inline=False,
                    )
                    view.instagram.disabled = False
                except (AttributeError, IndexError):
                    self.logger.warning(
                        "Failed to extract Instagram URL from message",
                        extra={
                            "command": "repost",
                            "user_id": interaction.user.id,
                            "message_id": message.id,
                        },
                    )
            if 5 in repost_type:
                embed.add_field(
                    name="📝 Text Content",
                    value="Repost the text content from this message.",
                    inline=False,
                )
            if 6 in repost_type:
                try:
                    discord_file_match = re.search(
                        discord_file_pattern, message.content
                    )
                    discord_file_url = (
                        discord_file_match.group(0)
                        if discord_file_match
                        else "Unknown Discord file"
                    )
                    embed.add_field(
                        name="🔗 Discord File",
                        value=f"Found Discord file: {discord_file_url}",
                        inline=False,
                    )
                    view.discord_file.disabled = False
                except (AttributeError, IndexError):
                    self.logger.warning(
                        "Failed to extract Discord file URL from message",
                        extra={
                            "command": "repost",
                            "user_id": interaction.user.id,
                            "message_id": message.id,
                        },
                    )
            embed.add_field(
                name="📋 Instructions",
                value="Please select the type of repost you want to perform.\n"
                "💡 **Note:** For multiple types, you'll need to run the command again.",
                inline=False,
            )

            try:
                # We deferred above, so the menu becomes the (now-acknowledged)
                # original response via edit rather than a fresh send_message.
                # Keep the returned message so on_timeout can disable the
                # buttons in place if the invoker never picks an option.
                view.message = await interaction.edit_original_response(
                    embed=embed, view=view
                )
            except discord.HTTPException as e:
                self.logger.error(
                    f"Failed to send repost menu: {e}",
                    extra={
                        "command": "repost",
                        "user_id": interaction.user.id,
                        "guild_id": interaction.guild_id,
                    },
                )
                await interaction.followup.send(
                    "❌ Failed to display repost options. Please try again.",
                    ephemeral=True,
                )
                return

            if not await view.wait():
                try:
                    await interaction.delete_original_response()
                except discord.NotFound:
                    pass  # Message already deleted
                except discord.HTTPException as e:
                    self.logger.warning(
                        f"Failed to delete original response: {e}",
                        extra={"command": "repost", "user_id": interaction.user.id},
                    )

                # Handle repost choice with comprehensive error handling
                try:
                    match view.repost_choice:
                        case 1:
                            await self.repost_attachment(view.interaction, message)
                        case 2:
                            await self.repost_ao3(view.interaction, message)
                        case 3:
                            await self.repost_twitter(view.interaction, message)
                        case 4:
                            await self.repost_instagram(view.interaction, message)
                        case 5:
                            await self.repost_text(view.interaction, message)
                        case 6:
                            await self.repost_discord_file(view.interaction, message)
                        case _:  # default
                            await view.interaction.response.send_message(  # type: ignore[union-attr]  # set in button callback
                                "❌ Invalid repost option selected. Please try again.",
                                ephemeral=True,
                            )
                except Exception as e:
                    self.logger.error(
                        f"Error during repost operation: {e}",
                        extra={
                            "command": "repost",
                            "user_id": interaction.user.id,
                            "repost_choice": getattr(view, "repost_choice", "unknown"),
                            "message_id": message.id,
                        },
                    )
                    try:
                        await view.interaction.response.send_message(  # type: ignore[union-attr]  # set in button callback
                            "❌ An error occurred during the repost operation. Please try again.",
                            ephemeral=True,
                        )
                    except discord.InteractionResponded:
                        await view.interaction.followup.send(  # type: ignore[union-attr]  # set in button callback
                            "❌ An error occurred during the repost operation. Please try again.",
                            ephemeral=True,
                        )
            else:
                # User didn't make a selection in time
                try:
                    await interaction.delete_original_response()
                except discord.NotFound:
                    pass  # Message already deleted
                except discord.HTTPException as e:
                    self.logger.warning(
                        f"Failed to delete timed-out response: {e}",
                        extra={"command": "repost", "user_id": interaction.user.id},
                    )

    @handle_interaction_errors
    @log_command("repost_attachment")
    async def repost_attachment(
        self, interaction: discord.Interaction, message: discord.Message
    ) -> None:
        """Repost message attachments to a selected channel.

        Args:
            interaction: The Discord interaction
            message: The message containing attachments to repost
        """
        # Validate attachments and check for supported content types
        if not message.attachments:
            await interaction.response.send_message(
                "❌ No attachments found in the message.", ephemeral=True
            )
            return

        try:
            supported = any(
                attachment.content_type
                and attachment.content_type.startswith(media_type)
                for attachment in message.attachments
                for media_type in ["image", "video", "audio", "text", "application"]
                if attachment.content_type  # Ensure content_type exists
            )
        except AttributeError as e:
            self.logger.error(
                f"Error checking attachment content types: {e}",
                extra={
                    "command": "repost_attachment",
                    "user_id": interaction.user.id,
                    "message_id": message.id,
                },
            )
            await interaction.response.send_message(
                "❌ Error analyzing attachments. Please try again.", ephemeral=True
            )
            return

        if not supported:
            await interaction.response.send_message(
                "❌ No supported attachment types found. Supported types: images, videos, audio, text, and application files.",
                ephemeral=True,
            )
            return

        if supported:
            menu = RepostMenu(
                jump_url=message.jump_url,
                mention=message.author.mention,
                title="",
                invoker=interaction.user,
            )
            # Populate channel options for the current guild
            available_channels = [
                channel
                for channel in self.repost_cache
                if channel.guild_id == interaction.guild_id
            ]

            if not available_channels:
                await interaction.response.send_message(
                    "❌ No repost channels configured for this server. Please ask an admin to set up repost channels first.",
                    ephemeral=True,
                )
                return

            for channel in available_channels:
                menu.channel_select.append_option(
                    option=discord.SelectOption(
                        label=f"#{channel.channel_name}",
                        value=str(channel.channel_id),
                    )
                )

            try:
                await interaction.response.send_message(
                    "📎 Found attachments! Please select where to repost them:",
                    ephemeral=True,
                    view=menu,
                )
            except discord.HTTPException as e:
                self.logger.error(
                    f"Failed to send attachment repost menu: {e}",
                    extra={
                        "command": "repost_attachment",
                        "user_id": interaction.user.id,
                        "guild_id": interaction.guild_id,
                    },
                )
                await interaction.response.send_message(
                    "❌ Failed to display repost options. Please try again.",
                    ephemeral=True,
                )
                return
            try:
                menu.message = await interaction.original_response()
            except discord.HTTPException as e:
                self.logger.error(
                    f"Failed to get original response: {e}",
                    extra={
                        "command": "repost_attachment",
                        "user_id": interaction.user.id,
                    },
                )
                return

            if not await menu.wait() and menu.channel_select.values:
                try:
                    await interaction.delete_original_response()
                except discord.NotFound:
                    pass  # Message already deleted
                except discord.HTTPException as e:
                    self.logger.warning(
                        f"Failed to delete original response: {e}",
                        extra={
                            "command": "repost_attachment",
                            "user_id": interaction.user.id,
                        },
                    )

                x = 1
                embed_list = []
                files_list = []

                # Get the selected repost channel
                try:
                    repost_channel = interaction.guild.get_channel(
                        int(menu.channel_select.values[0])
                    )
                    if not repost_channel:
                        await interaction.followup.send(
                            "❌ Selected channel not found. It may have been deleted.",
                            ephemeral=True,
                        )
                        return
                except (ValueError, IndexError) as e:
                    self.logger.error(
                        f"Invalid channel selection: {e}",
                        extra={
                            "command": "repost_attachment",
                            "user_id": interaction.user.id,
                            "selected_value": (
                                menu.channel_select.values[0]
                                if menu.channel_select.values
                                else "None"
                            ),
                        },
                    )
                    await interaction.followup.send(
                        "❌ Invalid channel selection. Please try again.",
                        ephemeral=True,
                    )
                    return

                # Get creator links for the message author using repository
                try:
                    creator_links = await self.creator_link_repo.get_by_user_id(
                        message.author.id
                    )
                except Exception as e:
                    self.logger.error(
                        f"Failed to fetch creator links: {e}",
                        extra={
                            "command": "repost_attachment",
                            "user_id": interaction.user.id,
                            "author_id": message.author.id,
                        },
                    )
                    creator_links = []  # Continue without creator links
                # Handle regular channels (non-forum)
                if not isinstance(repost_channel, discord.ForumChannel):
                    self.logger.info(
                        f"Reposting attachments to regular channel: {repost_channel.name}",
                        extra={
                            "command": "repost_attachment",
                            "user_id": interaction.user.id,
                            "channel_type": type(repost_channel).__name__,
                            "channel_id": repost_channel.id,
                        },
                    )

                    try:
                        for attachment in message.attachments:
                            # Create embed for each attachment
                            embed = discord.Embed(
                                title=menu.title_item or "Reposted Content",
                                description=menu.description_item
                                or f"Reposted from {message.author.mention}",
                                url=message.jump_url,
                                color=discord.Color.blue(),
                            )
                            embed.set_thumbnail(url=message.author.display_avatar.url)

                            # Add creator links if available
                            if creator_links:
                                for link in creator_links:
                                    if repost_channel.is_nsfw() or not link.nsfw:
                                        embed.add_field(
                                            name=f"{link.title} {' - **NSFW**' if link.nsfw else ''}",
                                            value=link.link,
                                            inline=False,
                                        )

                            # Handle different attachment types
                            if (
                                attachment.content_type
                                and attachment.content_type.startswith("image")
                            ):
                                embed.set_image(url=attachment.url)
                                embed_list.append(embed)
                                if x == 4:  # Send in batches of 4 embeds
                                    try:
                                        await repost_channel.send(embeds=embed_list)
                                        self.logger.info(
                                            f"Successfully sent {len(embed_list)} image embeds",
                                            extra={
                                                "command": "repost_attachment",
                                                "user_id": interaction.user.id,
                                                "channel_id": repost_channel.id,
                                            },
                                        )
                                    except discord.Forbidden:
                                        await interaction.followup.send(
                                            "❌ I don't have permission to send messages to that channel.",
                                            ephemeral=True,
                                        )
                                        return
                                    except discord.HTTPException as e:
                                        self.logger.error(
                                            f"Failed to send embeds: {e}",
                                            extra={
                                                "command": "repost_attachment",
                                                "user_id": interaction.user.id,
                                                "channel_id": repost_channel.id,
                                            },
                                        )
                                        await interaction.followup.send(
                                            "❌ Failed to send embeds to that channel. Please try again.",
                                            ephemeral=True,
                                        )
                                        return
                                    embed_list = []
                                    x = 1
                                x += 1
                            else:
                                # For non-image attachments, convert to file
                                try:
                                    file = await attachment.to_file()
                                    files_list.append(file)
                                except discord.HTTPException as e:
                                    self.logger.error(
                                        f"Failed to convert attachment to file: {e}",
                                        extra={
                                            "command": "repost_attachment",
                                            "user_id": interaction.user.id,
                                            "attachment_url": attachment.url,
                                        },
                                    )
                                    continue

                        # Send remaining embeds and files
                        try:
                            if embed_list and files_list:
                                await repost_channel.send(
                                    embeds=embed_list, files=files_list
                                )
                            elif embed_list and not files_list:
                                await repost_channel.send(embeds=embed_list)
                            elif files_list and not embed_list:
                                # Create a simple embed for files
                                simple_embed = discord.Embed(
                                    title=menu.title_item or "Reposted Files",
                                    description=menu.description_item
                                    or f"Reposted from {message.author.mention}",
                                    url=message.jump_url,
                                    color=discord.Color.blue(),
                                )
                                await repost_channel.send(
                                    files=files_list, embed=simple_embed
                                )

                            await interaction.followup.send(
                                f"✅ Successfully reposted {len(message.attachments)} attachment(s) to {repost_channel.mention}!",
                                ephemeral=True,
                            )

                        except discord.Forbidden:
                            await interaction.followup.send(
                                "❌ I don't have permission to send messages to that channel.",
                                ephemeral=True,
                            )
                        except discord.HTTPException as e:
                            self.logger.error(
                                f"Failed to send final attachments: {e}",
                                extra={
                                    "command": "repost_attachment",
                                    "user_id": interaction.user.id,
                                    "channel_id": repost_channel.id,
                                },
                            )
                            await interaction.followup.send(
                                "❌ Failed to send attachments to that channel. Please try again.",
                                ephemeral=True,
                            )

                    except Exception as e:
                        self.logger.error(
                            f"Unexpected error during attachment repost: {e}",
                            extra={
                                "command": "repost_attachment",
                                "user_id": interaction.user.id,
                                "channel_id": repost_channel.id,
                            },
                        )
                        await interaction.followup.send(
                            "❌ An unexpected error occurred. Please try again.",
                            ephemeral=True,
                        )
                else:
                    # Handle forum channels
                    self.logger.info(
                        f"Reposting attachments to forum channel: {repost_channel.name}",
                        extra={
                            "command": "repost_attachment",
                            "user_id": interaction.user.id,
                            "channel_id": repost_channel.id,
                        },
                    )

                    try:
                        list_of_files = []
                        for attachment in message.attachments:
                            try:
                                file = await attachment.to_file()
                                list_of_files.append(file)
                            except discord.HTTPException as e:
                                self.logger.error(
                                    f"Failed to convert attachment to file: {e}",
                                    extra={
                                        "command": "repost_attachment",
                                        "user_id": interaction.user.id,
                                        "attachment_url": attachment.url,
                                    },
                                )
                                continue

                        if not list_of_files:
                            await interaction.followup.send(
                                "❌ Failed to process any attachments for forum thread.",
                                ephemeral=True,
                            )
                            return

                        embed = discord.Embed(
                            title=menu.title_item or "Reposted Content",
                            description=menu.description_item
                            or f"Reposted from {message.author.mention}",
                            url=message.jump_url,
                            color=discord.Color.green(),
                        )
                        embed.set_thumbnail(url=message.author.display_avatar.url)

                        # Add creator links if available
                        if creator_links:
                            for link in creator_links:
                                if repost_channel.is_nsfw() or not link.nsfw:
                                    embed.add_field(
                                        name=f"{link.title} {' - **NSFW**' if link.nsfw else ''}",
                                        value=link.link,
                                        inline=False,
                                    )

                        try:
                            thread = await repost_channel.create_thread(
                                name=menu.title_item or "Reposted Content",
                                embed=embed,
                                files=list_of_files,
                            )
                            await interaction.followup.send(
                                f"✅ Successfully created forum thread with {len(list_of_files)} attachment(s): {thread.mention}",
                                ephemeral=True,
                            )

                        except discord.Forbidden:
                            await interaction.followup.send(
                                "❌ I don't have permission to create threads in that forum channel.",
                                ephemeral=True,
                            )
                        except discord.HTTPException as e:
                            self.logger.error(
                                f"Failed to create forum thread: {e}",
                                extra={
                                    "command": "repost_attachment",
                                    "user_id": interaction.user.id,
                                    "channel_id": repost_channel.id,
                                },
                            )
                            await interaction.followup.send(
                                "❌ Failed to create forum thread. Please try again.",
                                ephemeral=True,
                            )

                    except Exception as e:
                        self.logger.error(
                            f"Unexpected error during forum thread creation: {e}",
                            extra={
                                "command": "repost_attachment",
                                "user_id": interaction.user.id,
                                "channel_id": repost_channel.id,
                            },
                        )
                        await interaction.followup.send(
                            "❌ An unexpected error occurred while creating the forum thread.",
                            ephemeral=True,
                        )
            else:
                # User didn't make a selection in time
                try:
                    await interaction.delete_original_response()
                except discord.NotFound:
                    pass  # Message already deleted
                except discord.HTTPException as e:
                    self.logger.warning(
                        f"Failed to delete timed-out response: {e}",
                        extra={
                            "command": "repost_attachment",
                            "user_id": interaction.user.id,
                        },
                    )

    @staticmethod
    def _load_ao3_work(url: str) -> SimpleNamespace:
        """Load an AO3 work and read every field the repost needs.

        BLOCKING: run it in a worker thread. AO3 attributes can trigger further
        requests when read, so none of them may be read on the event loop.
        """
        work = AO3.Work(AO3.utils.workid_from_url(url))
        return SimpleNamespace(
            title=work.title,
            summary=work.summary,
            rating=work.rating,
            warnings=work.warnings,
            categories=work.categories,
            nchapters=work.nchapters,
            expected_chapters=work.expected_chapters,
            words=work.words,
            status=work.status,
        )

    @staticmethod
    def _load_tweet(url: str) -> tuple[Any, dict[str, Any] | None]:
        """Read a tweet with gallery-dl. BLOCKING: run it in a worker thread.

        Returns:
            The download job and the tweet's metadata, or None if unreadable.
        """
        gallery_dl.config.load()
        job = gallery_dl.job.DownloadJob(url)
        for x in job.extractor:
            if x[0] == 2 and x[1] is not None:
                return job, x[1]
        return job, None

    async def repost_ao3(
        self, interaction: discord.Interaction, message: discord.Message
    ) -> None:
        # Log identifiers only — message content is user data and must not
        # land in the logs (audit findings-10 D2).
        self.logger.debug(
            "processing_ao3_message",
            message_id=message.id,
            channel_id=message.channel.id,
        )
        url = re.search(ao3_pattern, message.content).group(0)  # type: ignore[union-attr]  # match guaranteed by caller
        self.logger.debug(f"Extracted AO3 URL: {url}")
        # Loading a work takes several seconds: answer Discord first and keep
        # the synchronous AO3 library off the event loop.
        await interaction.response.defer(ephemeral=True, thinking=True)
        work = await asyncio.to_thread(self._load_ao3_work, url)
        menu = RepostMenu(
            jump_url=message.jump_url,
            mention=message.author.mention,
            title=f"{work.title} - **AO3**",
            invoker=interaction.user,
        )
        for channel in self.repost_cache:
            if channel.guild_id == interaction.guild_id:
                menu.channel_select.append_option(
                    option=discord.SelectOption(
                        label=f"#{channel.channel_name}",
                        value=str(channel.channel_id),
                    )
                )
        menu.message = await interaction.edit_original_response(
            content="I found an AO3 link, please select where to repost it",
            view=menu,
        )
        if not await menu.wait() and menu.channel_select.values:
            await interaction.delete_original_response()
            embed = discord.Embed(
                title=f"{menu.title_item}",
                description=f"{menu.description_item}\n{work.summary}",
                url=url,
            )
            embed.set_thumbnail(url=message.author.display_avatar.url)
            embed.add_field(name="Rating", value=work.rating, inline=True)
            embed.add_field(
                name="Warnings", value="\n".join(work.warnings), inline=True
            )
            embed.add_field(name="Categories", value=",".join(work.categories))
            embed.add_field(
                name="Chapters",
                value=f"{work.nchapters}/{work.expected_chapters if work.expected_chapters is not None else '?'}",
                inline=True,
            )
            embed.add_field(name="Words", value=f"{int(work.words):,}", inline=True)
            embed.add_field(name="Status", value=work.status, inline=True)
            repost_channel = interaction.guild.get_channel(
                int(menu.channel_select.values[0])
            )
            creator_links = await self.creator_link_repo.get_by_user_id(
                message.author.id
            )
            if creator_links:
                for link in creator_links:
                    if repost_channel.is_nsfw() or not link.nsfw:
                        embed.add_field(
                            name=f"{link.title} {' - **NSFW**' if link.nsfw else ''}",
                            value=link.link,
                            inline=False,
                        )
            await repost_channel.send(embed=embed)

    async def repost_twitter(
        self, interaction: discord.Interaction, message: discord.Message
    ) -> None:
        url = re.search(twitter_pattern, message.content).group(0)  # type: ignore[union-attr]  # match guaranteed by caller
        # gallery-dl is synchronous: answer Discord first and keep it off the
        # event loop.
        await interaction.response.defer(ephemeral=True, thinking=True)
        tweet, tweet_content = await asyncio.to_thread(self._load_tweet, url)
        if tweet_content is not None:
            content = tweet_content["content"]
            tweet_id = tweet_content["tweet_id"]
            author = tweet_content["author"]
            menu = RepostMenu(
                jump_url=message.jump_url,
                mention=message.author.mention,
                title=f"{author['name']} - **Twitter**",
                invoker=interaction.user,
            )
            for channel in self.repost_cache:
                if channel.guild_id == interaction.guild_id:
                    menu.channel_select.append_option(
                        option=discord.SelectOption(
                            label=f"#{channel.channel_name}",
                            value=str(channel.channel_id),
                        )
                    )
            menu.message = await interaction.edit_original_response(
                content="I found an Tweet, please select where to repost it",
                view=menu,
            )
            await asyncio.to_thread(tweet.run)
            if not await menu.wait() and menu.channel_select.values:
                embed_list = []
                files_list = []
                await interaction.delete_original_response()
                repost_channel = interaction.guild.get_channel(
                    int(menu.channel_select.values[0])
                )
                creator_links = await self.creator_link_repo.get_by_user_id(
                    message.author.id
                )
                for image in sorted(os.listdir("temp_files")):
                    if image.startswith(str(tweet_id)) and not image.endswith(".mp4"):
                        safe_name = _safe_attachment_filename(image)
                        file = discord.File(f"temp_files/{image}", filename=safe_name)
                        embed = discord.Embed(
                            title=menu.title_item,
                            description=f"{menu.description_item}\n{content}",
                            url=url,
                        )
                        embed.set_image(url=f"attachment://{safe_name}")
                        if creator_links:
                            for link in creator_links:
                                if repost_channel.is_nsfw() or not link.nsfw:
                                    embed.add_field(
                                        name=f"{link.title} {' - **NSFW**' if link.nsfw else ''}",
                                        value=link.link,
                                        inline=False,
                                    )
                        embed.set_thumbnail(url=author["profile_image"])
                        embed_list.append(embed)
                        files_list.append(file)
                    elif image.startswith(str(tweet_id)) and image.endswith(".mp4"):
                        embed = discord.Embed(
                            title=menu.title_item,
                            description=f"{menu.description_item}\n{content}",
                            url=url,
                        )
                        if creator_links:
                            for link in creator_links:
                                if repost_channel.is_nsfw() or not link.nsfw:
                                    embed.add_field(
                                        name=f"{link.title} {' - **NSFW**' if link.nsfw else ''}",
                                        value=link.link,
                                        inline=False,
                                    )
                        embed.set_thumbnail(url=author["profile_image"])
                        file = discord.File(f"temp_files/{image}")
                        files_list.append(file)
                if embed_list and files_list:
                    await repost_channel.send(embeds=embed_list, files=files_list)
                elif embed_list and not files_list:
                    await repost_channel.send(embeds=embed_list)
                elif files_list and not embed_list:
                    await repost_channel.send(files=files_list, embed=embed)
                else:
                    await interaction.followup.send(
                        "I could not find any images to repost", ephemeral=True
                    )
                # Another repost may be using this folder: only remove our files.
                for name in os.listdir("temp_files"):
                    if name.startswith(str(tweet_id)):
                        os.remove(f"temp_files/{name}")
            else:
                await interaction.delete_original_response()
        else:
            await interaction.followup.send(
                "I could not read that twitter url", ephemeral=True
            )

    async def repost_instagram(
        self, interaction: discord.Interaction, message: discord.Message
    ) -> None:
        await interaction.response.send_message(
            "Instagram links are not supported yet", ephemeral=True
        )

    async def repost_text(
        self, interaction: discord.Interaction, message: discord.Message
    ) -> None:
        menu = RepostMenu(
            jump_url=message.jump_url,
            mention=message.author.mention,
            title="",
            description_item=message.content,
            invoker=interaction.user,
        )
        for channel in self.repost_cache:
            if channel.guild_id == interaction.guild_id:
                menu.channel_select.append_option(
                    option=discord.SelectOption(
                        label=f"#{channel.channel_name}",
                        value=str(channel.channel_id),
                    )
                )
        await interaction.response.send_message(
            "I found a text message, please select where to repost it",
            ephemeral=True,
            view=menu,
        )
        menu.message = await interaction.original_response()
        if not await menu.wait() and menu.channel_select.values:
            await interaction.delete_original_response()
            repost_channel = interaction.guild.get_channel(
                int(menu.channel_select.values[0])
            )
            creator_links = await self.creator_link_repo.get_by_user_id(
                message.author.id
            )
            embed = discord.Embed(
                title=menu.title_item,
                description=menu.description_item,
                url=message.jump_url,
            )
            if creator_links:
                for link in creator_links:
                    if repost_channel.is_nsfw() or not link.nsfw:
                        embed.add_field(
                            name=f"{link.title} {' - **NSFW**' if link.nsfw else ''}",
                            value=link.link,
                            inline=False,
                        )
            embed.set_thumbnail(url=message.author.display_avatar.url)
            await repost_channel.send(embed=embed)

    async def repost_discord_file(
        self, interaction: discord.Interaction, message: discord.Message
    ) -> None:
        max_file_size = interaction.guild.filesize_limit
        menu = RepostMenu(
            jump_url=message.jump_url,
            mention=message.author.mention,
            title="Discord File",
            invoker=interaction.user,
        )
        for channel in self.repost_cache:
            if channel.guild_id == interaction.guild_id:
                menu.channel_select.add_option(
                    label=f"#{channel.channel_name}",
                    value=str(channel.channel_id),
                )
        await interaction.response.send_message(
            "I found a discord file, please select where to repost it",
            ephemeral=True,
            view=menu,
        )
        urls = re.findall(discord_file_pattern, message.content)

        # Each repost gets its own folder, so two at once cannot mix or delete
        # each other's files, and it is removed whatever happens.
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            for counter, url in enumerate(urls, start=1):
                extension = os.path.splitext(urlsplit(url).path)[1]
                success = await self.bot.http_client.download_file(
                    url, os.path.join(folder, f"{message.id}_{counter}{extension}")
                )
                if not success:
                    self.logger.error(f"Failed to download file {counter}")

            menu.message = await interaction.original_response()
            timed_out = await menu.wait()
            await interaction.delete_original_response()
            if timed_out or not menu.channel_select.values:
                return

            names = sorted(os.listdir(folder))
            if not names:
                await interaction.followup.send(
                    "I could not find any images to repost", ephemeral=True
                )
                return

            repost_channel = interaction.guild.get_channel(
                int(menu.channel_select.values[0])
            )
            creator_links = await self.creator_link_repo.get_by_user_id(
                message.author.id
            )
            embeds: list[discord.Embed] = []
            files: list[discord.File] = []
            batch_size = 0
            last_embed = discord.Embed()
            for name in names:
                path = os.path.join(folder, name)
                size = os.path.getsize(path)
                # Discord allows 10 files per message, within the size limit.
                # An embed must travel with the image it shows.
                if files and (
                    batch_size + size > max_file_size
                    or len(files) == 10
                    or len(embeds) == 4
                ):
                    await repost_channel.send(
                        embeds=embeds or [last_embed], files=files
                    )
                    embeds, files, batch_size = [], [], 0

                embed = discord.Embed(
                    title=menu.title_item,
                    description=f"{menu.description_item}",
                    url=url,
                )
                for link in creator_links or []:
                    if repost_channel.is_nsfw() or not link.nsfw:
                        embed.add_field(
                            name=f"{link.title} {' - **NSFW**' if link.nsfw else ''}",
                            value=link.link,
                            inline=False,
                        )
                embed.set_thumbnail(url=message.author.display_avatar.url)
                safe_name = _safe_attachment_filename(name)
                mime_type, _ = mimetypes.guess_type(name)
                if mime_type and mime_type.startswith("image/"):
                    embed.set_image(url=f"attachment://{safe_name}")
                    embeds.append(embed)
                last_embed = embed
                files.append(discord.File(path, filename=safe_name))
                batch_size += size

            await repost_channel.send(embeds=embeds or [last_embed], files=files)

    @gallery_admin.command(
        name="set_repost", description="Add or remove a channel from repost channels"
    )
    @app_commands.check(app_admin_or_me_check)
    @handle_interaction_errors
    @log_command("set_repost")
    @validate_interaction_params(
        channel=lambda x: x if isinstance(x, discord.TextChannel) else None
    )
    async def set_repost(
        self, interaction: discord.Interaction, channel: discord.TextChannel
    ) -> None:
        """Add or remove a channel from the repost channels list.

        Args:
            interaction: The Discord interaction
            channel: The text channel to add or remove from repost channels
        """
        # Validate channel permissions
        if not channel.permissions_for(interaction.guild.me).send_messages:
            await interaction.response.send_message(
                f"❌ I don't have permission to send messages in {channel.mention}. "
                "Please ensure I have the 'Send Messages' permission in that channel.",
                ephemeral=True,
            )
            return

        try:
            # Check if channel exists in database using repository
            existing = await self.gallery_mementos_repo.get_by_channel_id(channel.id)

            if existing:
                # Remove existing channel using repository
                try:
                    await self.gallery_mementos_repo.delete_by_channel_id(channel.id)

                    embed = discord.Embed(
                        title="🗑️ Repost Channel Removed",
                        description=f"Successfully removed {channel.mention} from repost channels.",
                        color=discord.Color.red(),
                    )
                    embed.add_field(
                        name="Channel Info",
                        value=f"**Name:** {channel.name}\n**ID:** {channel.id}",
                        inline=False,
                    )

                    self.logger.info(
                        f"Removed repost channel: {channel.name} ({channel.id})",
                        extra={
                            "command": "set_repost",
                            "user_id": interaction.user.id,
                            "guild_id": interaction.guild_id,
                            "channel_id": channel.id,
                            "action": "remove",
                        },
                    )

                except Exception as e:
                    self.logger.error(
                        f"Failed to remove repost channel: {e}",
                        extra={
                            "command": "set_repost",
                            "user_id": interaction.user.id,
                            "channel_id": channel.id,
                            "action": "remove",
                        },
                    )
                    await interaction.response.send_message(
                        f"❌ Failed to remove {channel.mention} from repost channels. Please try again.",
                        ephemeral=True,
                    )
                    return

            else:
                # Add new channel using repository
                try:
                    await self.gallery_mementos_repo.create(
                        channel_name=channel.name,
                        channel_id=channel.id,
                        guild_id=channel.guild.id,
                    )

                    embed = discord.Embed(
                        title="✅ Repost Channel Added",
                        description=f"Successfully added {channel.mention} to repost channels.",
                        color=discord.Color.green(),
                    )
                    embed.add_field(
                        name="Channel Info",
                        value=f"**Name:** {channel.name}\n**ID:** {channel.id}",
                        inline=False,
                    )
                    embed.add_field(
                        name="Usage",
                        value="Users can now select this channel when reposting content.",
                        inline=False,
                    )

                    self.logger.info(
                        f"Added repost channel: {channel.name} ({channel.id})",
                        extra={
                            "command": "set_repost",
                            "user_id": interaction.user.id,
                            "guild_id": interaction.guild_id,
                            "channel_id": channel.id,
                            "action": "add",
                        },
                    )

                except Exception as e:
                    self.logger.error(
                        f"Failed to add repost channel: {e}",
                        extra={
                            "command": "set_repost",
                            "user_id": interaction.user.id,
                            "channel_id": channel.id,
                            "action": "add",
                        },
                    )
                    await interaction.response.send_message(
                        f"❌ Failed to add {channel.mention} to repost channels. Please try again.",
                        ephemeral=True,
                    )
                    return

            # Send response with embed
            await interaction.response.send_message(embed=embed, ephemeral=True)

            # Refresh cache using repository
            try:
                self.repost_cache = await self.gallery_mementos_repo.get_all()

                self.logger.info(
                    f"Refreshed repost cache, now contains {len(self.repost_cache)} channels",
                    extra={
                        "command": "set_repost",
                        "user_id": interaction.user.id,
                        "cache_size": len(self.repost_cache),
                    },
                )

            except Exception as e:
                self.logger.error(
                    f"Failed to refresh repost cache: {e}",
                    extra={"command": "set_repost", "user_id": interaction.user.id},
                )
                # Don't fail the command for cache refresh issues
                await interaction.followup.send(
                    "⚠️ Channel updated successfully, but cache refresh failed. "
                    "Changes may not be immediately visible.",
                    ephemeral=True,
                )

        except Exception as e:
            self.logger.error(
                f"Database error in set_repost: {e}",
                extra={
                    "command": "set_repost",
                    "user_id": interaction.user.id,
                    "channel_id": channel.id,
                },
            )
            await interaction.response.send_message(
                "❌ A database error occurred. Please try again later.", ephemeral=True
            )

    @gallery_admin.command(
        name="extract_data", description="Extract gallery data from channels"
    )
    @app_commands.check(app_admin_or_me_check)
    @handle_interaction_errors
    @log_command("extract_gallery_data")
    async def extract_gallery_data(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel,
        after_date: str | None = None,
        chunk_size: int = 500,
        store_in_db: bool = True,
    ) -> None:
        """Extract gallery migration data (core gallery fields) and store in database.

        Args:
            interaction: The Discord interaction
            channel: The channel to analyze
            after_date: Only analyze messages after this date (YYYY-MM-DD format)
            chunk_size: Number of messages to process per chunk (default 500, max 1000)
            store_in_db: Whether to store extracted data in database (default True)
        """
        await interaction.response.defer(ephemeral=True)

        if chunk_size > 1000:
            chunk_size = 1000
            await interaction.followup.send(
                "⚠️ Chunk size reduced to 1000 messages to prevent timeout.",
                ephemeral=True,
            )

        # Parse after_date if provided
        after = None
        if after_date:
            try:
                after = datetime.strptime(after_date, "%Y-%m-%d").replace(tzinfo=UTC)
            except ValueError:
                await interaction.followup.send(
                    "❌ Invalid date format. Please use YYYY-MM-DD format.",
                    ephemeral=True,
                )
                return

        # Initialize tracking variables
        extracted_entries = []
        db_entries = []
        total_processed = 0
        chunk_count = 0
        start_time = datetime.now()
        errors = []

        try:
            # Get total message count for progress tracking
            total_messages = 0
            async for _ in channel.history(limit=None, after=after):
                total_messages += 1
                if total_messages % 1000 == 0:  # Update every 1000 messages counted
                    with contextlib.suppress(Exception):
                        await interaction.edit_original_response(
                            content=f"🔍 Counting messages... Found {total_messages} so far"
                        )

            await interaction.edit_original_response(
                content=f"📊 Found {total_messages} total messages. Starting extraction..."
            )

            # Process messages in chunks
            current_chunk = []
            async for message in channel.history(limit=None, after=after):
                current_chunk.append(message)

                # Process chunk when it reaches the specified size
                if len(current_chunk) >= chunk_size:
                    chunk_count += 1
                    (
                        chunk_data,
                        chunk_db_data,
                        chunk_errors,
                    ) = await self._process_gallery_chunk(
                        current_chunk, chunk_count, channel.name
                    )
                    extracted_entries.extend(chunk_data)
                    db_entries.extend(chunk_db_data)
                    errors.extend(chunk_errors)
                    total_processed += len(current_chunk)

                    # Update progress
                    progress_percent = (total_processed / total_messages) * 100
                    elapsed_time = datetime.now() - start_time
                    estimated_total = elapsed_time * (total_messages / total_processed)
                    remaining_time = estimated_total - elapsed_time

                    with contextlib.suppress(Exception):
                        await interaction.edit_original_response(
                            content=f"🔄 Processing chunk {chunk_count}...\n"
                            f"📈 Progress: {total_processed}/{total_messages} ({progress_percent:.1f}%)\n"
                            f"⏱️ Elapsed: {str(elapsed_time).split('.')[0]}\n"
                            f"⏳ Estimated remaining: {str(remaining_time).split('.')[0]}\n"
                            f"📋 Entries extracted: {len(extracted_entries)}\n"
                            f"❌ Errors: {len(errors)}"
                        )

                    current_chunk = []

                    # Brief pause to prevent rate limiting
                    await asyncio.sleep(0.5)

            # Process remaining messages in the last chunk
            if current_chunk:
                chunk_count += 1
                (
                    chunk_data,
                    chunk_db_data,
                    chunk_errors,
                ) = await self._process_gallery_chunk(
                    current_chunk, chunk_count, channel.name
                )
                extracted_entries.extend(chunk_data)
                db_entries.extend(chunk_db_data)
                errors.extend(chunk_errors)
                total_processed += len(current_chunk)

            # Store in database if requested
            stored_count = 0
            if store_in_db and db_entries:
                try:
                    await interaction.edit_original_response(
                        content=f"💾 Storing {len(db_entries)} entries in database..."
                    )
                    stored_count = await self.migration_repo.bulk_create_entries(
                        db_entries
                    )
                except Exception as e:
                    self.logger.error(f"Error storing entries in database: {e}")
                    errors.append(f"Database storage error: {str(e)}")

        except Exception as e:
            self.logger.error(
                f"Error during gallery data extraction: {e}",
                extra={
                    "command": "extract_gallery_data",
                    "user_id": interaction.user.id,
                    "channel_id": channel.id,
                },
            )
            await interaction.followup.send(
                f"❌ Error during extraction: {str(e)}\n"
                f"Processed {total_processed} messages before error.",
                ephemeral=True,
            )
            return

        # Generate final report and file
        await self._generate_extraction_report(
            interaction,
            extracted_entries,
            channel,
            total_processed,
            start_time,
            after_date,
            chunk_count,
            stored_count,
            errors,
            store_in_db,
        )

    async def _process_gallery_chunk(
        self,
        messages: list[discord.Message],
        chunk_number: int,
        channel_name: str,
    ) -> tuple[list[dict], list[dict], list[str]]:
        """Process a chunk of messages and extract gallery migration data."""
        extracted_data = []
        db_data = []
        errors = []

        for message in messages:
            try:
                # Extract the core gallery fields using the data extractor
                db_entry = await self.data_extractor.extract_and_prepare_for_db(
                    message, channel_name
                )

                # Create a simplified entry for CSV export
                csv_entry = {
                    "message_id": message.id,
                    "chunk_number": chunk_number,
                    "title": db_entry["title"],
                    "images": (
                        "; ".join(filter(None, db_entry["images"]))
                        if db_entry["images"]
                        else ""
                    ),
                    "creator": db_entry["creator"],
                    "tags": (
                        "; ".join(filter(None, db_entry["tags"]))
                        if db_entry["tags"]
                        else ""
                    ),
                    "jump_url": db_entry["jump_url"],
                    "author": message.author.name,
                    "author_id": message.author.id,
                    "is_bot": message.author.bot,
                    "created_at": message.created_at.isoformat(),
                    "target_forum": db_entry["target_forum"],
                    "content_type": db_entry["content_type"],
                    "needs_manual_review": db_entry["needs_manual_review"],
                    "has_attachments": db_entry["has_attachments"],
                    "attachment_count": db_entry["attachment_count"],
                }

                extracted_data.append(csv_entry)
                db_data.append(db_entry)

            except Exception as e:
                error_msg = f"Error processing message {message.id}: {str(e)}"
                errors.append(error_msg)
                self.logger.error(error_msg)

        return extracted_data, db_data, errors

    async def _generate_extraction_report(
        self,
        interaction,
        extracted_data,
        channel,
        total_processed,
        start_time,
        after_date,
        chunk_count,
        stored_count,
        errors,
        store_in_db,
    ) -> None:
        """Generate and send the final extraction report."""
        # Create CSV output
        output_buffer = io.StringIO()
        if extracted_data:
            fieldnames = extracted_data[0].keys()
            writer = csv.DictWriter(output_buffer, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(extracted_data)

        output = output_buffer.getvalue()

        # Calculate statistics
        total_time = datetime.now() - start_time
        bot_entries = len([e for e in extracted_data if e["is_bot"]])
        manual_entries = len([e for e in extracted_data if not e["is_bot"]])
        needs_review = len([e for e in extracted_data if e["needs_manual_review"]])

        # Count entries by target forum
        sfw_entries = len([e for e in extracted_data if e["target_forum"] == "sfw"])
        nsfw_entries = len([e for e in extracted_data if e["target_forum"] == "nsfw"])

        # Count entries with each field populated
        with_title = len([e for e in extracted_data if e["title"]])
        with_images = len([e for e in extracted_data if e["images"]])
        with_creator = len([e for e in extracted_data if e["creator"]])
        with_tags = len([e for e in extracted_data if e["tags"]])

        # Send as file with comprehensive report
        file = discord.File(
            io.StringIO(output),
            filename=f"gallery_extraction_{channel.name}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv",
        )

        embed_report = discord.Embed(
            title="📊 Gallery Data Extraction Complete",
            color=discord.Color.green() if not errors else discord.Color.orange(),
        )

        embed_report.add_field(
            name="📈 Processing Stats",
            value=f"• Messages processed: {total_processed:,}\n"
            f"• Entries extracted: {len(extracted_data):,}\n"
            f"• Chunks processed: {chunk_count}\n"
            f"• Total time: {str(total_time).split('.')[0]}",
            inline=False,
        )

        embed_report.add_field(
            name="🤖 Content Breakdown",
            value=(
                f"• Bot posts: {bot_entries:,}\n"
                f"• Manual posts: {manual_entries:,}\n"
                f"• Bot percentage: {(bot_entries / len(extracted_data) * 100):.1f}%"
                if extracted_data
                else "• No entries found"
            ),
            inline=False,
        )

        embed_report.add_field(
            name="🏷️ Data Quality",
            value=f"• With title: {with_title:,}\n"
            f"• With images: {with_images:,}\n"
            f"• With creator: {with_creator:,}\n"
            f"• With tags: {with_tags:,}\n"
            f"• Needs review: {needs_review:,}",
            inline=False,
        )

        embed_report.add_field(
            name="🎯 Forum Classification",
            value=f"• SFW entries: {sfw_entries:,}\n• NSFW entries: {nsfw_entries:,}",
            inline=False,
        )

        if store_in_db:
            embed_report.add_field(
                name="💾 Database Storage",
                value=(
                    f"• Entries stored: {stored_count:,}\n"
                    f"• Storage success: {(stored_count / len(extracted_data) * 100):.1f}%"
                    if extracted_data
                    else "• No entries to store"
                ),
                inline=False,
            )

        if errors:
            embed_report.add_field(
                name="❌ Errors",
                value=f"• Error count: {len(errors)}\n"
                f"• First few errors:\n" + "\n".join(errors[:3]),
                inline=False,
            )

        embed_report.add_field(
            name="⚙️ Parameters",
            value=f"• Channel: {channel.mention}\n"
            f"• Date filter: {after_date or 'None'}\n"
            f"• Database storage: {'Enabled' if store_in_db else 'Disabled'}\n"
            f"• File size: {len(output):,} characters",
            inline=False,
        )

        await interaction.followup.send(embed=embed_report, file=file, ephemeral=True)

    @gallery_admin.command(
        name="migration_stats", description="View gallery migration statistics"
    )
    @app_commands.check(app_admin_or_me_check)
    @handle_interaction_errors
    @log_command("gallery_migration_stats")
    async def gallery_migration_stats(self, interaction: discord.Interaction) -> None:
        """View gallery migration statistics."""
        await interaction.response.defer(ephemeral=True)

        try:
            stats = await self.migration_repo.get_statistics()

            if not stats:
                await interaction.followup.send(
                    "❌ No migration data found or error retrieving statistics.",
                    ephemeral=True,
                )
                return

            embed = discord.Embed(
                title="📊 Gallery Migration Statistics", color=discord.Color.blue()
            )

            embed.add_field(
                name="📈 Overall Progress",
                value=f"• Total entries: {stats['total_entries']:,}\n"
                f"• Migrated: {stats['migrated_entries']:,}\n"
                f"• Pending: {stats['pending_migration']:,}\n"
                f"• Progress: {stats['migration_progress']:.1f}%",
                inline=False,
            )

            embed.add_field(
                name="🔍 Review Status",
                value=(
                    f"• Needs review: {stats['needs_review']:,}\n"
                    f"• Review percentage: {(stats['needs_review'] / stats['total_entries'] * 100):.1f}%"
                    if stats["total_entries"] > 0
                    else "• No entries"
                ),
                inline=False,
            )

            embed.add_field(
                name="🤖 Content Source",
                value=(
                    f"• Bot posts: {stats['bot_posts']:,}\n"
                    f"• Manual posts: {stats['manual_posts']:,}\n"
                    f"• Bot percentage: {(stats['bot_posts'] / stats['total_entries'] * 100):.1f}%"
                    if stats["total_entries"] > 0
                    else "• No entries"
                ),
                inline=False,
            )

            await interaction.followup.send(embed=embed, ephemeral=True)

        except Exception as e:
            self.logger.error(f"Error getting migration statistics: {e}")
            await interaction.followup.send(
                "❌ Error retrieving migration statistics.", ephemeral=True
            )

    @gallery_admin.command(
        name="review_entries", description="Review and manage gallery entries"
    )
    @app_commands.check(app_admin_or_me_check)
    @handle_interaction_errors
    @log_command("review_gallery_entries")
    async def review_gallery_entries(
        self, interaction: discord.Interaction, limit: int = 10
    ) -> None:
        """View entries that need manual review."""
        await interaction.response.defer(ephemeral=True)

        if limit > 50:
            limit = 50
            await interaction.followup.send(
                "⚠️ Limit reduced to 50 entries to prevent timeout.", ephemeral=True
            )

        try:
            entries = await self.migration_repo.get_entries_needing_review()

            if not entries:
                await interaction.followup.send(
                    "✅ No entries need manual review!", ephemeral=True
                )
                return

            # Limit entries to display
            display_entries = entries[:limit]

            # Create CSV output for review
            output_buffer = io.StringIO()
            fieldnames = [
                "message_id",
                "title",
                "images",
                "creator",
                "tags",
                "jump_url",
                "author_name",
                "is_bot",
                "created_at",
                "target_forum",
                "content_type",
            ]
            writer = csv.DictWriter(output_buffer, fieldnames=fieldnames)
            writer.writeheader()

            for entry in display_entries:
                writer.writerow(
                    {
                        "message_id": entry.message_id,
                        "title": entry.title,
                        "images": "; ".join(entry.images) if entry.images else "",
                        "creator": entry.creator,
                        "tags": "; ".join(entry.tags) if entry.tags else "",
                        "jump_url": entry.jump_url,
                        "author_name": entry.author_name,
                        "is_bot": entry.is_bot,
                        "created_at": entry.created_at.isoformat(),
                        "target_forum": entry.target_forum,
                        "content_type": entry.content_type,
                    }
                )

            output = output_buffer.getvalue()

            file = discord.File(
                io.StringIO(output),
                filename=f"review_entries_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv",
            )

            embed = discord.Embed(
                title="🔍 Entries Needing Manual Review", color=discord.Color.orange()
            )

            embed.add_field(
                name="📊 Review Summary",
                value=f"• Total needing review: {len(entries):,}\n"
                f"• Showing: {len(display_entries)}\n"
                f"• Bot posts: {len([e for e in display_entries if e.is_bot])}\n"
                f"• Manual posts: {len([e for e in display_entries if not e.is_bot])}",
                inline=False,
            )

            embed.add_field(
                name="📝 Next Steps",
                value="1. Review the CSV file\n"
                "2. Use `/update_gallery_tags` to update tags\n"
                "3. Use `/mark_entry_reviewed` when complete",
                inline=False,
            )

            await interaction.followup.send(embed=embed, file=file, ephemeral=True)

        except Exception as e:
            self.logger.error(f"Error getting entries for review: {e}")
            await interaction.followup.send(
                "❌ Error retrieving entries for review.", ephemeral=True
            )

    @gallery_admin.command(
        name="update_tags", description="Update tags for a gallery entry"
    )
    @app_commands.check(app_admin_or_me_check)
    @handle_interaction_errors
    @log_command("update_gallery_tags")
    async def update_gallery_tags(
        self, interaction: discord.Interaction, message_id: str, tags: str
    ) -> None:
        """Update tags for a gallery migration entry.

        Args:
            interaction: The Discord interaction that triggered the command
            message_id: The Discord message ID
            tags: Comma-separated list of tags
        """
        await interaction.response.defer(ephemeral=True)

        try:
            msg_id = int(message_id)
        except ValueError:
            await interaction.followup.send(
                "❌ Invalid message ID. Please provide a valid number.", ephemeral=True
            )
            return

        # Parse and validate tags
        tag_list = [tag.strip() for tag in tags.split(",") if tag.strip()]
        available_tags = self.data_extractor.AVAILABLE_TAGS

        invalid_tags = [tag for tag in tag_list if tag not in available_tags]
        if invalid_tags:
            await interaction.followup.send(
                f"❌ Invalid tags: {', '.join(invalid_tags)}\n"
                f"Available tags: {', '.join(available_tags)}",
                ephemeral=True,
            )
            return

        try:
            success = await self.migration_repo.update_tags(msg_id, tag_list)

            if success:
                await interaction.followup.send(
                    f"✅ Updated tags for message {msg_id}:\n"
                    f"Tags: {', '.join(tag_list)}",
                    ephemeral=True,
                )
            else:
                await interaction.followup.send(
                    f"❌ Failed to update tags for message {msg_id}. Entry may not exist.",
                    ephemeral=True,
                )

        except Exception as e:
            self.logger.error(f"Error updating tags for {msg_id}: {e}")
            await interaction.followup.send("❌ Error updating tags.", ephemeral=True)

    @gallery_admin.command(
        name="mark_reviewed", description="Mark a gallery entry as reviewed"
    )
    @app_commands.check(app_admin_or_me_check)
    @handle_interaction_errors
    @log_command("mark_entry_reviewed")
    async def mark_entry_reviewed(
        self, interaction: discord.Interaction, message_id: str
    ) -> None:
        """Mark a gallery migration entry as reviewed.

        Args:
            interaction: The Discord interaction that triggered the command
            message_id: The Discord message ID
        """
        await interaction.response.defer(ephemeral=True)

        try:
            msg_id = int(message_id)
        except ValueError:
            await interaction.followup.send(
                "❌ Invalid message ID. Please provide a valid number.", ephemeral=True
            )
            return

        try:
            success = await self.migration_repo.update_review_status(
                msg_id, reviewed=True, reviewed_by=interaction.user.id
            )

            if success:
                await interaction.followup.send(
                    f"✅ Marked message {msg_id} as reviewed.", ephemeral=True
                )
            else:
                await interaction.followup.send(
                    f"❌ Failed to mark message {msg_id} as reviewed. Entry may not exist.",
                    ephemeral=True,
                )

        except Exception as e:
            self.logger.error(f"Error marking entry {msg_id} as reviewed: {e}")
            await interaction.followup.send(
                "❌ Error marking entry as reviewed.", ephemeral=True
            )


async def setup(bot) -> None:
    await bot.add_cog(GalleryCog(bot))
