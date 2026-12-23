"""One link title with a long number must not break the whole listing."""

import os
from unittest.mock import MagicMock

import pytest

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not os.environ.get("TEST_DATABASE_URL"),
        reason="TEST_DATABASE_URL not set; real-Postgres integration tests skipped",
    ),
]


@pytest.mark.parametrize("tag", ["guides", None])
async def test_long_numbers_in_titles_sort(real_db, tag) -> None:
    from cogs.links_tags import LinkTags
    from tests.mock_factories import MockInteractionFactory

    await real_db.pool.execute("TRUNCATE links")
    for title in ("part 10", "part 9", "archive 20261223123456"):
        await real_db.pool.execute(
            "INSERT INTO links(title, tag) VALUES ($1, $2)", title, tag
        )
    interaction = MockInteractionFactory.create()
    cog = LinkTags(MagicMock(db=real_db))

    await cog.link_list.callback(cog, interaction, tag or "uncategorized")

    sent = str(interaction.followup.send.call_args)
    assert sent.index("part 9") < sent.index("part 10") < sent.index("archive")
