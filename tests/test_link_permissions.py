"""/link delete and /link edit share one rule: the creator or an administrator."""

from unittest.mock import AsyncMock, MagicMock

import pytest

ME = 42


@pytest.mark.parametrize("command", ["link_delete", "link_edit"])
@pytest.mark.parametrize(
    ("creator", "administrator", "allowed"),
    [
        (ME, False, True),
        (7, True, True),
        (7, False, False),
        (None, False, False),  # old link without a stored creator
        (None, True, True),
    ],
)
async def test_only_creator_or_administrator(
    command: str, creator: int | None, administrator: bool, allowed: bool
) -> None:
    from cogs.links_tags import LinkTags
    from tests.mock_factories import MockInteractionFactory

    interaction = MockInteractionFactory.create()
    interaction.user.id = ME
    interaction.user.guild_permissions = MagicMock(administrator=administrator)
    cog = LinkTags(MagicMock())
    cog._refresh_cache = AsyncMock()
    cog.link_repo = AsyncMock()
    cog.link_repo.get_by_title.return_value = MagicMock(
        id_user_who_added=creator, user_who_added="Erin"
    )
    args = ["faq"] + (["https://example.com"] if command == "link_edit" else [])

    await getattr(cog, command).callback(cog, interaction, *args)

    changed = (
        cog.link_repo.delete_by_title.await_count + cog.link_repo.update.await_count
    )
    assert changed == int(allowed)
    assert ("Successfully" in str(interaction.mock_calls)) is allowed
