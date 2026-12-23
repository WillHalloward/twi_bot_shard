"""Polls are saved together with their options, and search stays within limits."""

import json
import os
from unittest.mock import AsyncMock, MagicMock

import pytest

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not os.environ.get("TEST_DATABASE_URL"),
        reason="TEST_DATABASE_URL not set; real-Postgres integration tests skipped",
    ),
]


async def test_failed_option_insert_leaves_no_half_saved_poll(
    real_db, monkeypatch
) -> None:
    import cogs.patreon_poll as polls

    await real_db.pool.execute("TRUNCATE poll CASCADE")
    post = {
        "relationships": {
            "poll": {"data": {"id": "77"}, "links": {"related": "https://api/77"}}
        },
        "attributes": {"patreon_url": "/posts/1"},
    }
    detail = {
        "data": {
            "attributes": {
                "created_at": "2026-01-01T00:00:00+00:00",
                "closes_at": "2026-01-02T00:00:00+00:00",
                "question_text": "Who?",
                "num_responses": 3,
            },
            "relationships": {"choices": {"data": [{}, {}]}},
        }
    }
    monkeypatch.setattr(
        polls,
        "fetch_page",
        AsyncMock(side_effect=[json.dumps({"data": [post]}), json.dumps(detail)]),
    )
    # The second option breaks the unique option id.
    monkeypatch.setattr(
        polls, "_extract_poll_options", lambda _: [("a", 1, 5), ("b", 2, 5)]
    )

    await polls.get_poll(MagicMock(db=real_db))

    assert polls.fetch_page.await_count == 2
    assert await real_db.pool.fetchval("SELECT count(*) FROM poll") == 0


async def test_search_with_many_hits_fits_in_one_embed(real_db) -> None:
    from cogs.patreon_poll import search_poll

    await real_db.pool.execute("TRUNCATE poll CASCADE")
    await real_db.pool.execute(
        "INSERT INTO poll(id, title, api_url, poll_url, start_date, expired, num_options)"
        " VALUES (1, 'Poll', 'x', 'y', now(), true, 30)"
    )
    await real_db.pool.execute(
        "INSERT INTO poll_option(option_text, poll_id, num_votes, option_id, tokens) "
        "SELECT 'Erin ' || n, 1, 0, n, to_tsvector('Erin') FROM generate_series(1, 30) n"
    )

    embed = await search_poll(MagicMock(db=real_db), "Erin")

    assert len(embed.fields) == 25
    assert "30" in embed.footer.text
