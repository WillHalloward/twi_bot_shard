"""db.transaction() must return its connection to the pool, not close it."""

import os
from unittest.mock import AsyncMock

import asyncpg
import pytest

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not os.environ.get("TEST_DATABASE_URL"),
        reason="TEST_DATABASE_URL not set; real-Postgres integration tests skipped",
    ),
]


async def test_transactions_reuse_the_pooled_connection(real_db) -> None:
    pids = set()
    for _ in range(3):
        async with await real_db.transaction() as trans:
            pids.add(await trans.conn.fetchval("SELECT pg_backend_pid()"))

    assert len(pids) == 1


async def test_connection_is_released_when_begin_fails(real_db) -> None:
    wrapper = await real_db.transaction()
    wrapper.transaction = AsyncMock()
    wrapper.transaction.__aenter__.side_effect = asyncpg.PostgresError("no BEGIN")

    with pytest.raises(asyncpg.PostgresError):
        await wrapper.__aenter__()

    pool = real_db.pool
    in_use = pool.get_size() - pool.get_idle_size()
    if in_use:  # Otherwise closing the pool waits forever.
        await pool.release(wrapper.conn)
    assert in_use == 0
