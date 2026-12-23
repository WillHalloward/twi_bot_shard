"""/quote delete must remove the quote it showed and authorised."""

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


async def test_delete_removes_the_quote_that_was_looked_up(real_db) -> None:
    from cogs.quotes import Quotes
    from tests.mock_factories import MockInteractionFactory

    interaction = MockInteractionFactory.create()
    # Physical order (what the index shows) differs from time order.
    await real_db.pool.execute("TRUNCATE quotes RESTART IDENTITY")
    await real_db.pool.execute(
        "INSERT INTO quotes(quote, author_id, time) VALUES "
        "('mine', $1, now()), ('someone elses', 1, now() - interval '1 year')",
        interaction.user.id,
    )
    cog = Quotes(MagicMock(db=real_db))

    await cog.quote_delete.callback(cog, interaction, 1)

    left = await real_db.pool.fetch("SELECT quote FROM quotes")
    assert [row["quote"] for row in left] == ["someone elses"]
