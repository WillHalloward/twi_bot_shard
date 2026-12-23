"""Logs must not reveal anonymous reporters, report text or message text."""

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest


async def test_anonymous_report_is_not_traceable_in_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from cogs.report import ReportView
    from tests.mock_factories import MockInteractionFactory

    caplog.set_level(logging.DEBUG)
    message = MagicMock()
    message.id = 555
    interaction = MockInteractionFactory.create()
    interaction.data = {"values": ["yes"]}
    view = ReportView(message, MagicMock(), AsyncMock())
    view.selected_reason = "harassment"
    view.additional_info_text = "private details"

    await view.anonymous_callback(interaction)
    await view.submit_callback(interaction)

    assert "Report submitted for message 555" in caplog.text
    assert "private details" not in caplog.text
    assert str(interaction.user.id) not in caplog.text


async def test_failed_edit_does_not_log_message_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import cogs.stats_listeners as listeners

    log = MagicMock()
    monkeypatch.setattr(listeners, "logger", log)
    cog = MagicMock()
    cog.bot.db.execute = AsyncMock(side_effect=RuntimeError("db down"))
    payload = MagicMock(message_id=1)
    payload.data = {
        "id": "1",
        "content": "secret words",
        "edited_timestamp": "2026-01-01T00:00:00+00:00",
    }
    mixin = next(
        c
        for c in vars(listeners).values()
        if isinstance(c, type) and hasattr(c, "message_edited")
    )

    await mixin.message_edited(cog, payload)

    log.exception.assert_called_once()
    assert "secret words" not in str(log.exception.call_args)
