"""/findpoll finds every poll, whether or not poll_option.tokens is filled."""

import os
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import MagicMock

import pytest

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not os.environ.get("TEST_DATABASE_URL"),
        reason="TEST_DATABASE_URL not set; real-Postgres integration tests skipped",
    ),
]


async def _add_poll(
    db, poll_id: int, title: str, options: list[str], *, tokens: bool = False
) -> None:
    await db.pool.execute(
        "INSERT INTO poll(id, title, start_date, index_serial)"
        " VALUES ($1::int, $2, timestamptz '2026-01-01' + $1::int * interval '1 day', $1::int)",
        poll_id,
        title,
    )
    for n, text in enumerate(options):
        await db.pool.execute(
            "INSERT INTO poll_option(option_text, poll_id, num_votes, option_id, tokens)"
            " VALUES ($1::varchar, $2, 0, $3,"
            " CASE WHEN $4 THEN to_tsvector('english', $1::varchar) END)",
            text,
            poll_id,
            poll_id * 1000 + n,
            tokens,
        )


@pytest.fixture
async def polls(real_db) -> AsyncIterator[Any]:
    await real_db.pool.execute("TRUNCATE poll CASCADE")
    yield real_db
    await real_db.pool.execute("TRUNCATE poll CASCADE")


async def test_finds_polls_with_and_without_tokens_newest_first(polls) -> None:
    from cogs.patreon_poll import search_poll

    await _add_poll(polls, 1, "Old", ["Dragons fly", "Erin"], tokens=True)
    await _add_poll(polls, 2, "New", ["A sleeping dragon", "Ryoka"])

    embed = await search_poll(MagicMock(db=polls), "dragon")

    assert [f.name for f in embed.fields] == ["📊 New", "📊 Old"]
    assert embed.fields[0].value == "**Poll #2** - A sleeping dragon"


async def test_newest_polls_are_the_ones_shown(polls) -> None:
    from cogs.patreon_poll import search_poll

    for poll_id in range(1, 31):
        await _add_poll(polls, poll_id, f"P{poll_id}", ["Erin"], tokens=True)

    embed = await search_poll(MagicMock(db=polls), "Erin")

    assert [f.name for f in embed.fields] == [f"📊 P{n}" for n in range(30, 5, -1)]
    assert "Found 30" in embed.footer.text
    assert "newest 25" in embed.footer.text


async def test_long_options_stay_within_discords_size_limit(polls) -> None:
    from cogs.patreon_poll import search_poll

    await _add_poll(polls, 1, "T" * 300, ["Erin " + "x" * 1500] * 10, tokens=True)

    embed = await search_poll(MagicMock(db=polls), "Erin")

    assert 0 < len(embed.fields) < 10
    assert len(embed) <= 6000
    assert all(len(f.name) <= 256 and len(f.value) <= 1024 for f in embed.fields)


async def test_no_match(polls) -> None:
    from cogs.patreon_poll import search_poll

    await _add_poll(polls, 1, "P", ["Erin"])

    embed = await search_poll(MagicMock(db=polls), "dragon")

    assert [f.name for f in embed.fields] == ["No Results Found"]
