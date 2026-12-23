"""A failed save or delete must not be answered with a success message."""

from unittest.mock import AsyncMock, MagicMock

import pytest


@pytest.mark.parametrize("command", ["link_delete", "link_edit"])
async def test_link_commands_report_failure(command: str) -> None:
    from cogs.links_tags import LinkTags
    from tests.mock_factories import MockInteractionFactory

    interaction = MockInteractionFactory.create()
    cog = LinkTags(MagicMock())
    cog._refresh_cache = AsyncMock()
    cog.link_repo = AsyncMock()
    cog.link_repo.get_by_title.return_value = MagicMock(
        id_user_who_added=interaction.user.id
    )
    cog.link_repo.update.return_value = False
    cog.link_repo.delete_by_title.return_value = False
    args = ["faq"] + (["https://example.com"] if command == "link_edit" else [])

    await getattr(cog, command).callback(cog, interaction, *args)

    assert cog.link_repo.method_calls
    assert "Successfully" not in str(interaction.mock_calls)


@pytest.mark.parametrize("command", ["creator_link_remove", "creator_link_edit"])
async def test_creator_link_commands_report_failure(command: str) -> None:
    from cogs.creator_links import CreatorLinks
    from tests.mock_factories import MockInteractionFactory

    interaction = MockInteractionFactory.create()
    cog = CreatorLinks(MagicMock())
    cog.creator_link_repo = AsyncMock()
    cog.creator_link_repo.update.return_value = False
    cog.creator_link_repo.delete.return_value = False
    args = ["art"] + (["https://example.com"] if command.endswith("edit") else [])

    await getattr(cog, command).callback(cog, interaction, *args)

    assert cog.creator_link_repo.method_calls
    assert "Successfully" not in str(interaction.mock_calls)
