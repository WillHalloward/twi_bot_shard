"""Starting the bot leaves the listeners on and doesn't wait for old messages."""

from unittest.mock import AsyncMock, MagicMock

import pytest


@pytest.mark.parametrize(
    ("environment", "records"),
    [("production", True), ("staging", True), ("development", False)],
)
async def test_startup(
    monkeypatch: pytest.MonkeyPatch, environment: str, records: bool
) -> None:
    import asyncio

    monkeypatch.setenv("DB_SSL", "disable")
    # main.py starts the bot when it is imported.
    monkeypatch.setattr(asyncio, "run", lambda coroutine: coroutine.close())
    import cogs.stats_listeners as listeners
    import main

    save = AsyncMock()
    monkeypatch.setattr(listeners, "perform_comprehensive_save", save)
    monkeypatch.setattr(main.config, "ENVIRONMENT", environment)
    monkeypatch.setattr(main, "setup_permissions", AsyncMock())
    monkeypatch.setattr(main, "setup_global_exception_handler", MagicMock())
    bot = MagicMock()
    bot.loaded_extensions = {"cogs.stats": True}
    bot.startup_times = {}
    bot.http_client.get_session = AsyncMock()
    bot.resource_monitor.start_monitoring = AsyncMock()
    bot.load_extensions = AsyncMock()
    bot.db = AsyncMock()

    await main.Cognita.setup_hook(bot)

    save.assert_not_awaited()
    assert bot.unsubscribe_stats_listeners.called is not records
