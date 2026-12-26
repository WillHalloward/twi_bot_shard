"""Regression tests for audit bug fixes across cogs and utils."""

from __future__ import annotations

import datetime
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from utils.error_handling import detect_sensitive_info, redact_sensitive_info
from utils.gallery_data_extractor import GalleryDataExtractor


def test_gallery_extractor_calls_is_spoiler_method() -> None:
    """Non-spoiler attachments must classify as SFW, spoiler attachments as NSFW."""
    extractor = GalleryDataExtractor()

    def _msg(spoiler: bool) -> MagicMock:
        msg = MagicMock()
        msg.channel.is_nsfw.return_value = False
        msg.content = "Nice fanart"
        msg.embeds = []
        att = MagicMock()
        att.is_spoiler = MagicMock(return_value=spoiler)
        msg.attachments = [att]
        return msg

    assert extractor.classify_for_forum(_msg(False), {}) == "sfw"
    assert extractor.classify_for_forum(_msg(True), {}) == "nsfw"


def test_gallery_safe_attachment_filename() -> None:
    """Attachment filenames with spaces or punctuation sanitize cleanly."""
    from cogs.gallery import _safe_attachment_filename

    assert _safe_attachment_filename("simple_art.png") == "simple_art.png"
    assert _safe_attachment_filename("my art (1).png") == "my_art__1.png"
    assert _safe_attachment_filename("../evil/name?.jpg") == "name.jpg"
    assert _safe_attachment_filename("!!!.png") == "file.png"


def test_error_handling_prose_slashes_not_redacted_but_paths_are() -> None:
    """POSIX path regex should redact real file paths without eating prose slashes."""
    prose = "Failed to check user/role and/or /polllist permissions"
    assert detect_sensitive_info(prose) is False
    assert redact_sensitive_info(prose) == prose

    path_msg = "Error reading /home/app/secret_config.py in user/role handler"
    assert detect_sensitive_info(path_msg) is True
    redacted = redact_sensitive_info(path_msg)
    assert "/home/app/secret_config.py" not in redacted
    assert "user/role handler" in redacted


def test_mod_group_and_subcommand_permissions() -> None:
    """mod group carries default_permissions and subcommands carry app_moderator_check."""
    import cogs.mods  # noqa: F401
    from utils.command_groups import mod
    from utils.permissions import app_moderator_check

    assert mod.default_permissions is not None
    assert mod.default_permissions.ban_members is True

    by_name = {cmd.name: cmd for cmd in mod.commands}
    for name in ("reset", "state"):
        assert name in by_name
        assert app_moderator_check in by_name[name].checks


@pytest.mark.asyncio
async def test_log_attachment_omits_raw_message_content() -> None:
    """log_attachment must not include raw message text in the webhook embed."""
    from cogs.mods import ModCogs
    from tests.mock_factories import (
        MockChannelFactory,
        MockGuildFactory,
        MockMessageFactory,
        MockUserFactory,
    )
    from tests.test_utils import TestSetup

    bot = await TestSetup.create_test_bot()
    cog = ModCogs(bot)

    guild = MockGuildFactory.create()
    channel = MockChannelFactory.create_text_channel(guild=guild)
    user = MockUserFactory.create(bot=False)
    message = MockMessageFactory.create(
        channel=channel, author=user, content="super secret message text"
    )
    att = MagicMock()
    att.filename = "pic.png"
    att.is_spoiler = MagicMock(return_value=False)
    att.to_file = AsyncMock(return_value=MagicMock())
    message.attachments = [att]

    mock_webhook = AsyncMock()
    cog.webhook_manager.get_webhook = MagicMock(
        return_value=MagicMock(
            __aenter__=AsyncMock(return_value=mock_webhook), __aexit__=AsyncMock()
        )
    )

    await cog.log_attachment(message)

    embed = mock_webhook.send.call_args.kwargs["embed"]
    assert not embed.description
    assert "super secret message text" not in repr(embed.to_dict())


def test_polllist_uses_app_command_check_and_runtime_year_default() -> None:
    """polllist must use @app_commands.check(app_is_bot_channel) and year default None."""
    import inspect

    from cogs.patreon_poll import PollCog
    from utils.permissions import app_is_bot_channel

    cmd = PollCog.poll_list
    assert isinstance(cmd, discord.app_commands.Command)
    assert app_is_bot_channel in cmd.checks

    sig = inspect.signature(cmd.callback)
    assert sig.parameters["year"].default is None
    assert datetime.datetime.now(datetime.UTC).year >= 2026
