"""Messages sent while the bot was offline reach the database exactly once."""

import asyncio
import importlib
import os
import sys
import types
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not os.environ.get("TEST_DATABASE_URL"),
        reason="TEST_DATABASE_URL not set; real-Postgres integration tests skipped",
    ),
]

NOW = datetime.now(UTC)
OLD = datetime(2020, 1, 1, tzinfo=UTC)


def _id(minutes_ago: float, n: int = 0) -> int:
    return discord.utils.time_snowflake(NOW - timedelta(minutes=minutes_ago)) + n


def _http_error(cls: Any, status: int) -> Exception:
    return cls(MagicMock(status=status, reason="x"), "x")


class Channel:
    """A text channel; ``messages`` maps message ids to their text."""

    def __init__(self, channel_id: int, messages: dict[int, str] | None = None) -> None:
        self.id = channel_id
        self.name = f"c{channel_id}"
        self.messages = messages or {}
        self.readable = True
        self.error: Exception | None = None
        self.requests: list[int] = []
        self.on_page: Callable[[], Any] | None = None
        self.guild: Any = None

    @property
    def last_message_id(self) -> int | None:
        return max(self.messages, default=None)

    def permissions_for(self, _: Any) -> discord.Permissions:
        return discord.Permissions(
            view_channel=True, read_message_history=self.readable
        )

    async def history(
        self, *, limit: int, after: Any, oldest_first: bool
    ) -> AsyncIterator[Any]:
        assert oldest_first
        self.requests.append(after.id)
        if self.error:
            raise self.error
        page = [m for m in sorted(self.messages) if m > after.id][:limit]
        result = [self._message(m) for m in page]
        if self.on_page:
            await self.on_page()
        for message in result:
            yield message

    def _message(self, message_id: int) -> Any:
        author = types.SimpleNamespace(
            id=1, name="a", bot=False, created_at=OLD, display_name="A"
        )
        return types.SimpleNamespace(
            id=message_id,
            created_at=discord.utils.snowflake_time(message_id),
            content=self.messages[message_id],
            reference=None,
            author=author,
            guild=self.guild,
            channel=self,
            attachments=[],
            mentions=[],
            role_mentions=[],
        )


class Parent(Channel):
    """A text channel with archived threads."""

    archived: list[Any] = []
    archive_error: Exception | None = None

    async def archived_threads(self, **_: Any) -> AsyncIterator[Any]:
        if self.archive_error:
            raise self.archive_error
        for thread in self.archived:
            yield thread


def _guild(*channels: Channel, threads: tuple[Channel, ...] = ()) -> Any:
    guild = types.SimpleNamespace(
        id=9,
        name="G",
        created_at=OLD,
        me=None,
        unavailable=False,
        text_channels=list(channels),
        forums=[],
        voice_channels=[],
        stage_channels=[],
        threads=list(threads),
    )
    known = {c.id: c for c in (*channels, *threads)}
    guild.get_channel_or_thread = known.get
    for channel in known.values():
        channel.guild = guild
    return guild


@pytest.fixture
def start(real_db, monkeypatch) -> Callable[..., Any]:
    """Start a cog the way the bot does: load it, then (maybe) connect."""
    # "from cogs import stats" could return a copy from an earlier test.
    stats = importlib.import_module("cogs.stats")
    stats_catchup = importlib.import_module("cogs.stats_catchup")
    # test_integration.py puts a mock in place of config while pytest collects the
    # tests, and stats_catchup may have kept it. A mock says yes to is_production().
    monkeypatch.delitem(sys.modules, "config", raising=False)
    config = importlib.import_module("config")

    monkeypatch.setattr(stats_catchup, "config", config)
    monkeypatch.setattr(config, "logfile", "test")
    monkeypatch.setattr(config, "ENVIRONMENT", config.Environment.PRODUCTION)
    monkeypatch.setattr(stats_catchup, "PAUSE_SECONDS", 0)
    monkeypatch.setattr(stats_catchup, "RETRY_SECONDS", 0)

    async def _start(guild: Any, *, content: bool = True, run: bool = True) -> Any:
        intents = discord.Intents.default()
        intents.message_content = content
        bot = MagicMock(db=real_db, guilds=[guild], intents=intents)
        bot.is_ready.return_value = False
        bot.fetch_channel = AsyncMock(side_effect=_http_error(discord.NotFound, 404))
        cog = stats.StatsCogs(bot)
        await cog.cog_load()
        if run:
            await connect(cog)
        return cog

    return _start


async def connect(cog: Any) -> None:
    await cog._catchup_on_ready()
    await cog._catchup_task


async def _seen(db: Any, channel: Channel, message_id: int) -> None:
    """Save a message the way the live listener does."""
    from cogs.stats_listeners import save_message

    channel.messages[message_id] = "live"
    await save_message(types.SimpleNamespace(db=db), channel._message(message_id))


async def _saved(db: Any) -> list[int]:
    rows = await db.pool.fetch("SELECT message_id FROM messages ORDER BY 1")
    return [row["message_id"] for row in rows]


async def _waiting(db: Any) -> int:
    return await db.pool.fetchval("SELECT count(*) FROM message_catchup")


async def test_missed_messages_are_saved_once(real_db, start) -> None:
    a, b, voice = Channel(1), Channel(2), Channel(3)
    guild = _guild(a, b)
    voice.guild = guild
    guild.voice_channels = [voice]
    guild.get_channel_or_thread = {1: a, 2: b, 3: voice}.get
    await _seen(real_db, a, _id(60))
    a.messages |= {_id(30, n): "hello" for n in range(250)}  # three pages
    b.messages[_id(20)] = "hi"
    voice.messages[_id(10)] = "hi"

    await start(guild)

    everything = sorted([*a.messages, *b.messages, *voice.messages])
    assert await _saved(real_db) == everything
    assert await _waiting(real_db) == 0

    await start(guild)  # a second start changes nothing
    assert await _saved(real_db) == everything


async def test_live_messages_do_not_hide_the_gap(real_db, start) -> None:
    """A message saved right after connecting must not move the starting point."""
    a = Channel(1)
    guild = _guild(a)
    await _seen(real_db, a, _id(60))
    a.messages[_id(30)] = "missed"
    cog = await start(guild, run=False)
    await _seen(real_db, a, _id(0))

    await connect(cog)

    assert await _saved(real_db) == sorted(a.messages)
    assert len(a.messages) == 3


async def test_interrupted_catchup_continues_where_it_stopped(real_db, start) -> None:
    a, b = Channel(1), Channel(2)
    guild = _guild(a, b)
    await _seen(real_db, a, _id(60))
    a.messages |= {_id(30, n): "x" for n in range(150)}
    b.messages[_id(30, 500)] = "x"
    cog = await start(guild, run=False)
    calls = 0

    async def shut_down_on_second_page() -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            await asyncio.sleep(3600)

    a.on_page = shut_down_on_second_page
    await cog._catchup_on_ready()
    async with asyncio.timeout(10):
        while calls < 2:
            await asyncio.sleep(0.01)
    await cog.cog_unload()
    assert len(await _saved(real_db)) == 100
    await _seen(real_db, b, _id(0))  # newer than the rest of the gap

    a.on_page = None
    a.requests.clear()
    await start(guild)

    assert await _saved(real_db) == sorted([*a.messages, *b.messages])
    assert a.requests[0] == sorted(a.messages)[99]  # not from the beginning


async def test_unreadable_and_quiet_channels_cost_no_requests(real_db, start) -> None:
    a, secret, quiet, empty = Channel(1), Channel(2), Channel(3), Channel(4)
    orphan = Channel(5, {_id(30, 2): "x"})  # a thread in a hidden channel
    orphan.permissions_for = MagicMock(  # type: ignore[method-assign]
        side_effect=discord.ClientException("Parent channel not found")
    )
    guild = _guild(a, secret, quiet, empty, threads=(orphan,))
    await _seen(real_db, a, _id(60))
    a.messages[_id(30)] = "x"
    secret.messages[_id(30, 1)] = "x"
    secret.readable = False
    quiet.messages[_id(600)] = "x"

    await start(guild)

    assert await _saved(real_db) == sorted(a.messages)
    assert [len(c.requests) for c in (a, secret, quiet, empty, orphan)] == [
        1,
        0,
        0,
        0,
        0,
    ]


async def test_failing_channels_do_not_stop_the_others(real_db, start) -> None:
    broken, forbidden, ok = Channel(1), Channel(2), Channel(3)
    guild = _guild(broken, forbidden, ok)
    await _seen(real_db, ok, _id(60))
    for channel in (broken, forbidden, ok):
        channel.messages[_id(30, channel.id)] = "x"
    broken.error = _http_error(discord.DiscordServerError, 503)
    forbidden.error = _http_error(discord.Forbidden, 403)

    await start(guild)

    assert await _saved(real_db) == sorted(ok.messages)
    assert len(broken.requests) == 3
    assert len(forbidden.requests) == 1
    assert await _waiting(real_db) == 1

    broken.error = None  # the next start finishes the job
    await start(guild)
    assert set(broken.messages) <= set(await _saved(real_db))
    assert await _waiting(real_db) == 0


async def test_threads_including_those_archived_meanwhile(real_db, start) -> None:
    parent, active = Parent(1), Channel(2, {_id(30): "x"})
    archived, long_ago = Channel(3, {_id(25): "x"}), Channel(4, {_id(900): "x"})
    archived.archive_timestamp = NOW - timedelta(minutes=20)  # type: ignore[attr-defined]
    long_ago.archive_timestamp = NOW - timedelta(minutes=800)  # type: ignore[attr-defined]
    parent.archived = [archived, long_ago]
    guild = _guild(parent, threads=(active,))
    archived.guild = guild
    await _seen(real_db, parent, _id(60))
    cog = await start(guild, run=False)
    cog.bot.fetch_channel = AsyncMock(return_value=archived)

    await connect(cog)

    assert await _saved(real_db) == sorted(
        [*parent.messages, *active.messages, *archived.messages]
    )
    assert long_ago.requests == []


async def test_refused_thread_list_does_not_lose_the_channel(real_db, start) -> None:
    parent = Parent(1)
    parent.archive_error = _http_error(discord.Forbidden, 403)
    guild = _guild(parent)
    await _seen(real_db, parent, _id(60))
    parent.messages[_id(30)] = "x"

    await start(guild)

    assert await _saved(real_db) == sorted(parent.messages)


async def test_very_long_gap_is_limited(real_db, start) -> None:
    day = 24 * 60
    a = Channel(1)
    guild = _guild(a)
    await _seen(real_db, a, _id(100 * day))
    a.messages |= {_id(50 * day): "too old", _id(13 * day): "x"}

    await start(guild)

    assert await _saved(real_db) == [_id(100 * day), _id(13 * day)]


async def test_empty_database_does_not_fetch_all_history(real_db, start) -> None:
    a = Channel(1, {_id(30): "x"})

    await start(_guild(a))

    assert a.requests == []


@pytest.mark.parametrize(("content", "length"), [(True, 5), (False, None)])
async def test_no_text_is_stored(
    real_db, start, content: bool, length: int | None
) -> None:
    a = Channel(1)
    guild = _guild(a)
    await _seen(real_db, a, _id(60))
    a.messages[_id(30)] = "hello" if content else ""

    await start(guild, content=content)

    row = await real_db.pool.fetchrow(
        "SELECT * FROM messages WHERE message_id = $1", _id(30)
    )
    assert row["content_length"] == length
    assert "hello" not in map(str, row.values())


async def test_changes_while_a_page_is_being_saved(real_db, start) -> None:
    """The live listeners find no row yet; the changes must not get lost."""
    a = Channel(1)
    guild = _guild(a)
    await _seen(real_db, a, _id(60))
    a.messages |= {_id(30): "deleted", _id(29): "edited", _id(28): "same"}
    cog = await start(guild, run=False)

    async def change() -> None:
        delete: Any = types.SimpleNamespace(message_id=_id(30))
        edit: Any = types.SimpleNamespace(
            message_id=_id(29),
            data={
                "id": str(_id(29)),
                "content": "a longer text",
                "edited_timestamp": NOW.isoformat(),
            },
        )
        await cog.message_deleted(delete)
        await cog._catchup_note_delete(delete)
        await cog.message_edited(edit)
        await cog._catchup_note_edit(edit)

    a.on_page = change
    await connect(cog)

    rows = await real_db.pool.fetch(
        "SELECT message_id, deleted, content_length FROM messages"
        " WHERE message_id >= $1 ORDER BY message_id",
        _id(30),
    )
    assert [tuple(row) for row in rows] == [
        (_id(30), True, 7),
        (_id(29), False, 13),
        (_id(28), False, 4),
    ]


async def test_lost_connection_without_restart(real_db, start, monkeypatch) -> None:
    stats_catchup = importlib.import_module("cogs.stats_catchup")
    a = Channel(1)
    guild = _guild(a)
    await _seen(real_db, a, _id(60))
    cog = await start(guild)
    a.messages[_id(-1)] = "missed"  # sent after the connection was lost

    await cog._catchup_on_disconnect()
    await cog._catchup_on_resumed()  # Discord sends the missed events itself
    a.requests.clear()
    await connect(cog)
    assert a.requests == []

    monkeypatch.setattr(stats_catchup, "MARGIN", timedelta(0))
    await cog._catchup_on_disconnect()
    await connect(cog)
    assert _id(-1) in await _saved(real_db)


async def test_server_missing_at_first_is_done_later(real_db, start) -> None:
    a = Channel(1)
    guild, down = _guild(a), _guild()
    await _seen(real_db, a, _id(60))
    a.messages[_id(30)] = "x"
    down.unavailable = True
    down.text_channels = guild.text_channels
    guild.text_channels = []
    cog = await start(guild, run=False)
    cog.bot.guilds = [types.SimpleNamespace(**{**vars(down), "text_channels": []})]

    await connect(cog)
    assert await _waiting(real_db) == 1  # the gap is remembered

    guild.text_channels = [a]
    await start(guild)
    assert await _saved(real_db) == sorted(a.messages)


@pytest.mark.parametrize("environment", ["development", "testing"])
async def test_nothing_runs_outside_production_and_staging(
    real_db, start, monkeypatch, environment: str
) -> None:
    config = importlib.import_module("cogs.stats_catchup").config
    a = Channel(1)
    guild = _guild(a)
    await _seen(real_db, a, _id(60))
    monkeypatch.setattr(config, "ENVIRONMENT", environment)

    cog = await start(guild, run=False)
    await cog._catchup_on_ready()

    assert cog._catchup_task is None
    assert cog._catchup_settled.is_set()
    assert await _waiting(real_db) == 0


async def test_migration_matches_init_sql_and_can_run_twice(real_db) -> None:
    from pathlib import Path

    sql = Path("database/schema/migrations/20261223_add_message_catchup.sql")
    query = (
        "SELECT column_name, data_type, is_nullable FROM information_schema.columns"
        " WHERE table_name = 'message_catchup' ORDER BY 1"
    )
    before = await real_db.pool.fetch(query)
    async with real_db.pool.acquire() as conn:
        transaction = conn.transaction()
        await transaction.start()
        await conn.execute("DROP TABLE message_catchup")
        await conn.execute(sql.read_text())
        await conn.execute(sql.read_text())
        assert await conn.fetch(query) == before
        await transaction.rollback()
