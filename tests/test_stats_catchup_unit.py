"""Unit tests for stats_catchup edge cases (no Postgres required)."""

from __future__ import annotations

import asyncio
import importlib
import sys
import types
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

NOW = datetime.now(UTC)
OLD = datetime(2020, 1, 1, tzinfo=UTC)


def _snowflake(minutes_ago: float, offset: int = 0) -> int:
    return discord.utils.time_snowflake(NOW - timedelta(minutes=minutes_ago)) + offset


class _FakeDB:
    """Minimal in-memory stand-in for the ``message_catchup`` table."""

    def __init__(self) -> None:
        self.catchup: dict[int, int] = {}

    async def execute(self, query: str, *args: Any) -> str:
        q = " ".join(query.split())
        if q.startswith("INSERT INTO message_catchup(channel_id, after_id) VALUES"):
            cid, after_id = int(args[0]), int(args[1])
            self.catchup.setdefault(cid, after_id)
        elif "unnest($1::bigint[])" in q:
            channel_ids, after_id = args[0], int(args[1])
            for cid in channel_ids:
                self.catchup.setdefault(int(cid), after_id)
        elif q.startswith("UPDATE message_catchup SET after_id = $2"):
            cid, after_id = int(args[0]), int(args[1])
            if cid in self.catchup:
                self.catchup[cid] = after_id
        elif q.startswith("DELETE FROM message_catchup WHERE channel_id = $1"):
            self.catchup.pop(int(args[0]), None)
        return "OK"

    async def fetchval(self, query: str, *args: Any) -> Any:
        q = " ".join(query.split())
        if "SELECT after_id FROM message_catchup WHERE channel_id = $1" in q:
            return self.catchup.get(int(args[0]))
        if "SELECT count(*) FROM message_catchup" in q:
            return len(self.catchup)
        return None

    async def fetch(self, query: str, *args: Any) -> list[dict[str, Any]]:
        excluded = set(args[0]) if args else set()
        return [
            {"channel_id": cid, "after_id": after_id}
            for cid, after_id in sorted(self.catchup.items())
            if cid not in excluded
        ]


class _FakeChannel:
    def __init__(self, channel_id: int, messages: dict[int, str] | None = None) -> None:
        self.id = channel_id
        self.name = f"c{channel_id}"
        self.messages: dict[int, str] = dict(messages or {})
        self.guild: Any = None
        self.on_history: Any = None
        self.history_afters: list[int] = []

    @property
    def last_message_id(self) -> int | None:
        return max(self.messages, default=None)

    def permissions_for(self, _: Any) -> discord.Permissions:
        return discord.Permissions(view_channel=True, read_message_history=True)

    async def history(
        self, *, limit: int, after: Any, oldest_first: bool
    ) -> AsyncIterator[Any]:
        assert oldest_first
        self.history_afters.append(after.id)
        if self.on_history is not None:
            await self.on_history()
        page_ids = [mid for mid in sorted(self.messages) if mid > after.id][:limit]
        for mid in page_ids:
            author = types.SimpleNamespace(
                id=1, name="user", bot=False, created_at=OLD, display_name="User"
            )
            yield types.SimpleNamespace(
                id=mid,
                created_at=discord.utils.snowflake_time(mid),
                content=self.messages[mid],
                reference=None,
                author=author,
                guild=self.guild,
                channel=self,
                attachments=[],
                mentions=[],
                role_mentions=[],
            )


def _make_guild(*channels: _FakeChannel) -> Any:
    guild = types.SimpleNamespace(
        id=42,
        name="Guild",
        created_at=OLD,
        me=object(),
        unavailable=False,
        text_channels=list(channels),
        forums=[],
        voice_channels=[],
        stage_channels=[],
        threads=[],
    )
    by_id = {c.id: c for c in channels}
    guild.get_channel_or_thread = by_id.get
    for c in channels:
        c.guild = guild
    return guild


def _make_harness(
    monkeypatch: pytest.MonkeyPatch, db: _FakeDB, guild: Any
) -> tuple[Any, Any]:
    monkeypatch.delitem(sys.modules, "cogs.stats_catchup", raising=False)
    mod = importlib.import_module("cogs.stats_catchup")
    monkeypatch.setattr(mod, "PAUSE_SECONDS", 0)
    monkeypatch.setattr(mod, "RETRY_SECONDS", 0)
    monkeypatch.setattr(mod, "catchup_enabled", lambda: True)

    class _CatchupHarness(mod.StatsCatchupMixin):
        def __init__(self, bot: Any) -> None:
            self.bot = bot
            self._init_catchup()

    intents = discord.Intents.default()
    intents.message_content = True
    bot = MagicMock(db=db, guilds=[guild], intents=intents)
    bot.fetch_channel = AsyncMock()
    return mod, _CatchupHarness(bot)


@pytest.mark.asyncio
async def test_partial_batch_failure_does_not_advance_after_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If any message in a page fails to save, after_id must not advance past it."""
    m1, m2, m3 = _snowflake(20, 1), _snowflake(20, 2), _snowflake(20, 3)
    start_after = _snowflake(30)
    channel = _FakeChannel(101, {m1: "ok", m2: "boom", m3: "ok2"})
    db = _FakeDB()
    db.catchup[channel.id] = start_after
    mod, harness = _make_harness(monkeypatch, db, _make_guild(channel))

    calls = 0
    saved_ids: set[int] = set()

    async def fake_flush(_bot: Any, page: list[Any]) -> tuple[int, int]:
        nonlocal calls
        calls += 1
        if calls == 1:
            # Simulate 1 saved and 2 failed in the batch
            saved_ids.add(page[0].id)
            return 1, 2
        # Retry succeeds idempotently (ON CONFLICT DO NOTHING for already-saved)
        for msg in page:
            saved_ids.add(msg.id)
        return len(page), 0

    monkeypatch.setattr(mod, "_flush_message_batch", fake_flush)

    # First pass fails and keeps after_id at start_after (not advanced to m3!)
    await harness._catch_up_once()
    assert db.catchup[channel.id] == start_after

    # Second pass retries from start_after and saves all messages
    await harness._catch_up_once()
    assert channel.id not in db.catchup
    assert saved_ids == {m1, m2, m3}
    assert channel.history_afters == [start_after, start_after]


@pytest.mark.asyncio
async def test_archived_thread_with_none_archive_timestamp_is_handled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Threads with archive_timestamp=None must not raise TypeError."""
    after_id = _snowflake(60)
    thread_none = _FakeChannel(201, {_snowflake(10): "msg"})
    thread_none.archive_timestamp = None  # type: ignore[attr-defined]
    thread_old = _FakeChannel(202, {_snowflake(120): "old"})
    thread_old.archive_timestamp = NOW - timedelta(minutes=100)  # type: ignore[attr-defined]

    parent = _FakeChannel(100)

    async def archived_threads(**_: Any) -> AsyncIterator[Any]:
        yield thread_none
        yield thread_old

    parent.archived_threads = archived_threads  # type: ignore[attr-defined]
    db = _FakeDB()
    _, harness = _make_harness(monkeypatch, db, _make_guild(parent))

    await harness._add_archived_threads(parent, after_id)

    assert 201 in db.catchup
    assert 202 not in db.catchup


@pytest.mark.asyncio
async def test_reconnect_whole_server_gap_during_active_catchup_is_processed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A new WHOLE_SERVER gap inserted while _catchup_task is running must be processed."""
    ch1 = _FakeChannel(1, {_snowflake(30): "first"})
    ch2 = _FakeChannel(2, {_snowflake(25): "second"})
    new_msg_id = _snowflake(1)
    db = _FakeDB()
    guild = _make_guild(ch1, ch2)
    mod, harness = _make_harness(monkeypatch, db, guild)
    monkeypatch.setattr(mod, "MARGIN", timedelta(0))

    saved_ids: list[int] = []

    async def fake_flush(_bot: Any, page: list[Any]) -> tuple[int, int]:
        saved_ids.extend(m.id for m in page)
        return len(page), 0

    monkeypatch.setattr(mod, "_flush_message_batch", fake_flush)

    # Seed initial gap
    db.catchup[mod.WHOLE_SERVER] = _snowflake(40)

    reconnected = False

    async def simulate_reconnect_during_ch2() -> None:
        nonlocal reconnected
        if reconnected:
            return
        reconnected = True
        # New message arrives in ch1 (which already finished in this pass!)
        ch1.messages[new_msg_id] = "during-reconnect"
        # Bot disconnects and reconnects while _catchup_task is still running
        harness._disconnected_at = NOW - timedelta(minutes=2)
        await harness._catchup_on_ready()

    ch2.on_history = simulate_reconnect_during_ch2

    harness._start_catchup()
    assert harness._catchup_task is not None
    await asyncio.wait_for(harness._catchup_task, timeout=5.0)

    assert new_msg_id in saved_ids
    assert db.catchup == {}
