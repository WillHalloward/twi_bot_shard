"""Without allow_modifications, /admin sql must not be able to write."""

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


WRITES = [
    "EXPLAIN ANALYZE DELETE FROM roles",
    "SELECT * INTO roles_copy FROM roles",
    "MERGE INTO roles r USING roles s ON r.id = s.id WHEN MATCHED THEN DELETE",
    "/* x */ DELETE FROM roles",
    "DO $$ BEGIN PERFORM 1; EXECUTE 'DELETE FROM roles'; END $$",
]


@pytest.mark.parametrize("query", WRITES)
async def test_sql_without_allow_modifications_cannot_write(real_db, query) -> None:
    from cogs.owner import OwnerCog
    from tests.mock_factories import MockInteractionFactory

    await real_db.pool.execute("DROP TABLE IF EXISTS roles_copy")
    await real_db.pool.execute("INSERT INTO roles(id, name) VALUES (1, 'keep')")
    cog = OwnerCog(MagicMock(db=real_db))

    await cog.sql_query.callback(cog, MockInteractionFactory.create(), query)

    assert await real_db.pool.fetchval("SELECT count(*) FROM roles") == 1
    assert await real_db.pool.fetchval("SELECT to_regclass('roles_copy')") is None


async def test_sql_select_still_works(real_db) -> None:
    from cogs.owner import OwnerCog
    from tests.mock_factories import MockInteractionFactory

    interaction = MockInteractionFactory.create()
    cog = OwnerCog(MagicMock(db=real_db))

    await cog.sql_query.callback(cog, interaction, "SELECT 42 AS answer")

    assert "42" in str(interaction.followup.send.call_args)
