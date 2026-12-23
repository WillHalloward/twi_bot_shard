"""Owner commands: slow shell commands, sync errors and which cogs may load."""

from unittest.mock import AsyncMock, MagicMock, patch

import discord


async def test_cmd_defers_before_running_the_command() -> None:
    import cogs.owner as owner
    from tests.mock_factories import MockInteractionFactory

    interaction = MockInteractionFactory.create()
    deferred_first = []

    async def start(*args: object, **kwargs: object) -> MagicMock:
        deferred_first.append(interaction.response.defer.called)
        return MagicMock(returncode=0, communicate=AsyncMock(return_value=(b"ok", b"")))

    cog = owner.OwnerCog(MagicMock())
    with patch.object(owner.asyncio, "create_subprocess_exec", start):
        await cog.cmd.callback(cog, interaction, args="echo ok")

    assert deferred_first == [True]
    assert "ok" in interaction.followup.send.call_args.args[0]


async def test_sync_reports_missing_permission() -> None:
    import cogs.owner as owner
    from tests.mock_factories import MockInteractionFactory

    bot = MagicMock(initial_extensions=[])
    response = MagicMock(status=403, reason="Forbidden")
    bot.tree.sync = AsyncMock(side_effect=discord.Forbidden(response, "no"))
    cog = owner.OwnerCog(bot)
    seen: list[BaseException] = []
    undecorated = cog.sync.callback.__wrapped__

    try:
        await undecorated(cog, MockInteractionFactory.create(), True)
    except Exception as e:
        seen.append(e)

    assert "Bot lacks permission" in str(seen[0])


async def test_load_refuses_modules_that_are_not_cogs() -> None:
    import cogs.owner as owner
    from tests.mock_factories import MockInteractionFactory

    bot = MagicMock(extensions={}, load_extension=AsyncMock())
    cog = owner.OwnerCog(bot)
    with patch.object(owner.asyncio, "sleep", AsyncMock()):
        await cog.load_cog.callback(
            cog, MockInteractionFactory.create(), cog="scripts.database.optimize"
        )

    bot.load_extension.assert_not_awaited()
