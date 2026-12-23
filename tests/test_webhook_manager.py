"""An error while using a webhook must reach the caller unchanged."""

from unittest.mock import AsyncMock, MagicMock

import pytest


async def test_session_error_in_the_block_is_not_masked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import utils.webhook_manager as wm

    monkeypatch.setattr(wm.config, "webhooks_enabled", True)
    monkeypatch.setattr(wm, "Webhook", MagicMock())
    session = MagicMock(closed=False, close=AsyncMock())
    client = MagicMock(get_fresh_session=AsyncMock(return_value=session))

    with pytest.raises(RuntimeError, match="Session is closed"):
        async with wm.WebhookManager(client).get_webhook("https://example.com"):
            raise RuntimeError("Session is closed")

    session.close.assert_awaited_once()
