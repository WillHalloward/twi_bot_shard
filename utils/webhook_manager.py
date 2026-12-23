import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from discord import Webhook

import config


class _DisabledWebhook:
    """A no-op webhook that silently ignores all operations when webhooks are disabled."""

    async def send(self, *args, **kwargs) -> None:
        """Silently ignore send operations."""
        pass


class WebhookManager:
    """Manages Discord webhook access, yielding a no-op webhook when webhooks are disabled."""

    def __init__(self, http_client) -> None:
        self.http_client = http_client
        self.logger = logging.getLogger(__name__)
        self._disabled_webhook = _DisabledWebhook()

    @asynccontextmanager
    async def get_webhook(
        self, webhook_url: str
    ) -> AsyncIterator[Webhook | _DisabledWebhook]:
        """Context manager for webhook operations with automatic session management.

        Args:
            webhook_url: The webhook URL to use

        Yields:
            discord.Webhook: Ready-to-use webhook instance, or a no-op webhook if disabled
        """
        # In staging mode with webhooks disabled, return a no-op webhook
        if not config.webhooks_enabled:
            self.logger.debug("Webhooks disabled - skipping webhook operation")
            yield self._disabled_webhook
            return

        # A fresh session per operation. There is no retry here: a context manager
        # can only yield once, so an error in the caller's block must propagate.
        session = await self.http_client.get_fresh_session()
        try:
            yield Webhook.from_url(webhook_url, session=session)
        finally:
            if not session.closed:
                await session.close()
