"""Database reads must see current rows unless the caller opts in to the cache."""

import os
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from utils.db import Database

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not os.environ.get("TEST_DATABASE_URL"),
        reason="TEST_DATABASE_URL not set; real-Postgres integration tests skipped",
    ),
]

_INSERT = (
    "INSERT INTO roles(id, name) VALUES ((SELECT count(*) FROM roles), $1) RETURNING id"
)
_COUNT = "SELECT count(*) FROM roles"


async def test_repeated_insert_returning_inserts_every_time(
    real_db: "Database",
) -> None:
    first = await real_db.fetchval(_INSERT, "same")
    second = await real_db.fetchval(_INSERT, "same")

    assert first != second
    assert await real_db.pool.fetchval(_COUNT) == 2


async def test_read_after_write_is_fresh(real_db: "Database") -> None:
    assert await real_db.fetchval(_COUNT) == 0
    await real_db.execute("INSERT INTO roles(id, name) VALUES (1, 'a')")
    assert await real_db.fetchval(_COUNT) == 1


async def test_cache_still_available_on_request(real_db: "Database") -> None:
    query = "SELECT count(*) AS opt_in FROM roles"
    assert await real_db.fetchval(query, use_cache=True) == 0
    await real_db.pool.execute("INSERT INTO roles(id, name) VALUES (1, 'a')")
    assert await real_db.fetchval(query, use_cache=True) == 0
    assert await real_db.fetchval(query) == 1
