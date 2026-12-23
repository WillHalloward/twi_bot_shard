"""Cognita background loops, interaction logging and default mention rules.

``main.py`` starts the bot when imported, so its last statement is left out here.
"""

import ast
import asyncio
import itertools
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

_MAIN = Path(__file__).resolve().parents[1] / "main.py"


@pytest.fixture
def main_module(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    monkeypatch.setenv("DB_SSL", "disable")  # No client certificates in tests.
    tree = ast.parse(_MAIN.read_text(encoding="utf-8"))
    assert ast.unparse(tree.body.pop()) == "asyncio.run(main())"
    namespace: dict[str, Any] = {"__name__": "main_test", "__file__": str(_MAIN)}
    exec(compile(tree, str(_MAIN), "exec"), namespace)
    return namespace


class _StopLoop(BaseException):
    """Ends an endless loop from the patched sleep."""


async def test_status_loop_survives_an_error(
    main_module: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    bot = MagicMock(wait_until_ready=AsyncMock())
    bot.is_closed.return_value = False
    bot.change_presence = AsyncMock(side_effect=[ConnectionResetError("closing"), None])
    main_module["status"] = itertools.cycle(["a"])
    monkeypatch.setattr(asyncio, "sleep", AsyncMock(side_effect=[None, _StopLoop]))

    with pytest.raises(_StopLoop):
        await main_module["Cognita"].start_status_loop(bot)

    assert bot.change_presence.await_count == 2


@pytest.mark.parametrize(
    ("in_use", "idle", "closed"), [(1, 0, False), (0, 1, True), (0, 0, True)]
)
async def test_cleanup_only_closes_a_session_without_running_requests(
    main_module: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    in_use: int,
    idle: int,
    closed: bool,
) -> None:
    connector = SimpleNamespace(
        _acquired={object() for _ in range(in_use)},
        _conns={"host": [object()] * idle},
    )
    session = SimpleNamespace(connector=connector, close=AsyncMock())
    bot = MagicMock()
    bot.is_closed.return_value = False
    bot.http_client = SimpleNamespace(_session=session)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock(side_effect=[None, _StopLoop]))

    with pytest.raises(_StopLoop):
        await main_module["Cognita"].periodic_cleanup(bot)

    assert session.close.await_count == int(closed)


async def test_autocomplete_is_not_recorded_as_a_command(
    main_module: dict[str, Any],
) -> None:
    bot = MagicMock()
    bot.db.execute = AsyncMock()
    bot.db.fetchval = AsyncMock()
    interaction = MagicMock(type=discord.InteractionType.autocomplete)
    interaction.data = {"options": []}

    await main_module["Cognita"].on_interaction(bot, interaction)

    bot.db.execute.assert_not_awaited()
    bot.db.fetchval.assert_not_awaited()


async def test_bot_never_pings_everyone_by_default(
    main_module: dict[str, Any],
) -> None:
    bot = main_module["Cognita"](
        "!",
        intents=discord.Intents.none(),
        initial_extensions=[],
        db_pool=MagicMock(),
        http_client=MagicMock(),
    )

    assert bot.allowed_mentions is not None
    assert bot.allowed_mentions.to_dict()["parse"] == ["users", "roles"]
