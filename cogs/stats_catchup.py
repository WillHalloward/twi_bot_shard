"""Save the messages that were sent while the bot was offline.

Where to start is read from the database *before* the bot connects: the newest
saved message is the last one the bot saw. Reading it later would be wrong,
because new messages are saved as soon as the bot is connected.

The work still to do is kept in the ``message_catchup`` table, one row per
channel or thread, so a catch-up that is interrupted continues where it stopped.
A row is removed when its channel is done. ``WHOLE_SERVER`` marks a gap that has
not been split up into channels yet, which is only possible once connected.

Everything runs in a background task at a gentle pace. Saving a message twice is
harmless (``ON CONFLICT DO NOTHING``), so overlap with live events is fine.
"""

import asyncio
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import Any

import discord
import structlog
from discord.ext.commands import Cog

import config

from .stats_base import StatsMixinBase
from .stats_listeners import _flush_message_batch, _has_message_content

logger = structlog.get_logger("cogs.stats_catchup")

# Older messages are left alone; the owner command !save_recent can fetch them.
MAX_PERIOD = timedelta(days=14)
# Start a little early: events are not always handled in the order they were sent.
MARGIN = timedelta(minutes=5)
# Discord returns at most 100 messages per request. discord.py waits when Discord
# asks it to; this pause leaves room for the bot's other requests.
PAGE_SIZE = 100
PAUSE_SECONDS = 1.0
# Channels that failed (Discord or database trouble) are tried again. What is
# still left after that waits for the next start.
ATTEMPTS = 3
RETRY_SECONDS = 300

WHOLE_SERVER = 0


def catchup_enabled() -> bool:
    """Whether this bot records messages, and so should catch up on them."""
    return config.is_production() or config.is_staging()


def _snowflake(moment: datetime) -> int:
    """The lowest message id that Discord could give out at this moment."""
    snowflake: int = discord.utils.time_snowflake(moment)
    return max(0, snowflake)


def _may_have_news(channel: Any, after_id: int) -> bool:
    """Whether the channel's newest message is later than ``after_id``."""
    return (
        hasattr(channel, "history")
        and channel.last_message_id is not None
        and channel.last_message_id > after_id
    )


def _readable(channel: Any, me: Any) -> bool:
    try:
        may = channel.permissions_for(me)
    except discord.ClientException:  # a thread in a channel the bot can't see
        return False
    return bool(may.view_channel and may.read_message_history)


class StatsCatchupMixin(StatsMixinBase):
    """Mixin that saves missed messages after a start or a lost connection."""

    def _init_catchup(self) -> None:
        self._catchup_task: asyncio.Task[None] | None = None
        self._catchup_needed = False
        self._disconnected_at: datetime | None = None
        # Set when the first pass is over, so the daily report can wait for it.
        self._catchup_settled = asyncio.Event()
        if not catchup_enabled():
            self._catchup_settled.set()
        # Changes that arrive while a page is being saved; see _save_page.
        self._deleted_meanwhile: set[int] = set()
        self._edited_meanwhile: dict[int, int] = {}

    # ---------------------------------------------------------- when to start

    async def _note_gap_before_connecting(self) -> None:
        """Remember the newest saved message. Must run before new ones arrive."""
        if not catchup_enabled():
            return
        try:
            newest = await self.bot.db.fetchval("SELECT max(message_id) FROM messages")
            if newest is not None:
                await self._note_gap(discord.utils.snowflake_time(newest))
        except Exception as e:
            # Never keep the bot from starting because of this.
            logger.error("catchup_note_gap_failed", error=str(e))
        if self.bot.is_ready():  # the cog was reloaded; on_ready won't follow
            self._start_catchup()

    async def _note_gap(self, last_seen: datetime) -> None:
        # An unfinished older gap is kept: it covers this one as well.
        await self.bot.db.execute(
            "INSERT INTO message_catchup(channel_id, after_id) VALUES ($1, $2)"
            " ON CONFLICT (channel_id) DO NOTHING",
            WHOLE_SERVER,
            _snowflake(last_seen - MARGIN),
        )

    @Cog.listener("on_disconnect")
    async def _catchup_on_disconnect(self) -> None:
        if self._disconnected_at is None:
            self._disconnected_at = datetime.now(UTC)

    @Cog.listener("on_resumed")
    async def _catchup_on_resumed(self) -> None:
        # Discord sends the missed events itself when a session is resumed.
        self._disconnected_at = None

    @Cog.listener("on_ready")
    async def _catchup_on_ready(self) -> None:
        if not catchup_enabled():
            return
        lost, self._disconnected_at = self._disconnected_at, None
        if lost is not None:
            try:
                await self._note_gap(lost)
            except Exception as e:
                logger.error("catchup_note_gap_failed", error=str(e))
        self._start_catchup()

    def _start_catchup(self) -> None:
        if self._catchup_task is None or self._catchup_task.done():
            self._catchup_needed = False
            self._catchup_task = asyncio.create_task(self._run_catchup())
        else:
            # A new reconnect gap arrived while catch-up is already running;
            # make sure _run_catchup runs another pass before exiting.
            self._catchup_needed = True

    async def _stop_catchup(self) -> None:
        if self._catchup_task is not None:
            self._catchup_task.cancel()
            await asyncio.gather(self._catchup_task, return_exceptions=True)

    # ------------------------------------------------------------- the work

    async def _run_catchup(self) -> None:
        started = datetime.now(UTC)
        messages = 0
        try:
            for attempt in range(ATTEMPTS):
                if attempt:
                    await asyncio.sleep(RETRY_SECONDS)
                try:
                    while True:
                        self._catchup_needed = False
                        messages += await self._catch_up_once()
                        if not self._catchup_needed:
                            break
                    left = await self.bot.db.fetchval(
                        "SELECT count(*) FROM message_catchup"
                    )
                except Exception as e:
                    logger.error("catchup_failed", error=str(e))
                    continue
                finally:
                    self._catchup_settled.set()
                logger.info(
                    "catchup_finished" if not left else "catchup_incomplete",
                    messages=messages,
                    channels_left=left,
                    seconds=round((datetime.now(UTC) - started).total_seconds()),
                )
                if not left:
                    return
        finally:
            self._catchup_settled.set()

    async def _catch_up_once(self) -> int:
        """Work through every waiting channel once; return the messages handled."""
        messages = 0
        failed: set[int] = set()
        tried: set[int] = {WHOLE_SERVER}
        unavailable_seen = False
        while True:
            if not unavailable_seen:
                split_result = await self._split_gap_into_channels()
                if split_result == "split":
                    # A new WHOLE_SERVER reconnect gap may cover channels we
                    # already finished earlier in this pass; re-check them while
                    # keeping channels that already failed on this attempt out.
                    tried = {WHOLE_SERVER} | failed
                elif split_result == "unavailable":
                    unavailable_seen = True
            # Read again after each round: archived threads (or a new reconnect
            # gap) may have been added on the way.
            rows = await self.bot.db.fetch(
                "SELECT channel_id, after_id FROM message_catchup"
                " WHERE NOT channel_id = ANY($1::bigint[]) ORDER BY channel_id",
                list(tried),
            )
            if not rows:
                return messages
            for row in rows:
                channel_id = row["channel_id"]
                tried.add(channel_id)
                try:
                    messages += await self._catch_up_channel(
                        channel_id, row["after_id"]
                    )
                except (discord.Forbidden, discord.NotFound) as e:
                    logger.warning(
                        "catchup_channel_skipped", channel_id=channel_id, error=str(e)
                    )
                except Exception as e:
                    # The row stays, so the channel is tried again later.
                    failed.add(channel_id)
                    logger.error(
                        "catchup_channel_failed", channel_id=channel_id, error=str(e)
                    )
                    continue
                await self.bot.db.execute(
                    "DELETE FROM message_catchup WHERE channel_id = $1", channel_id
                )

    async def _split_gap_into_channels(self) -> str:
        after_id = await self.bot.db.fetchval(
            "SELECT after_id FROM message_catchup WHERE channel_id = $1", WHOLE_SERVER
        )
        if after_id is None:
            return "none"
        oldest = _snowflake(datetime.now(UTC) - MAX_PERIOD)
        if after_id < oldest:
            logger.warning(
                "catchup_gap_too_long",
                offline_since=str(discord.utils.snowflake_time(after_id)),
                max_days=MAX_PERIOD.days,
            )
            after_id = oldest

        channels = []
        unreadable = 0
        for guild in self.bot.guilds:
            for channel in (
                *guild.text_channels,
                *guild.forums,
                *guild.voice_channels,
                *guild.stage_channels,
                *guild.threads,
            ):
                if not _readable(channel, guild.me):
                    unreadable += 1
                # Channels that can have archived threads are always looked at.
                elif hasattr(channel, "archived_threads") or _may_have_news(
                    channel, after_id
                ):
                    channels.append(channel.id)
        await self._add_channels(channels, after_id)

        # During an outage a server can be missing at first: look again later.
        unavailable = any(guild.unavailable for guild in self.bot.guilds)
        if unavailable:
            logger.warning("catchup_server_unavailable")
        else:
            await self.bot.db.execute(
                "DELETE FROM message_catchup WHERE channel_id = $1", WHOLE_SERVER
            )
        logger.info(
            "catchup_started",
            after=str(discord.utils.snowflake_time(after_id)),
            channels=len(channels),
            unreadable_channels=unreadable,
        )
        return "unavailable" if unavailable else "split"

    async def _add_channels(self, channel_ids: Iterable[int], after_id: int) -> None:
        # A channel that is still waiting from an earlier gap keeps its place.
        await self.bot.db.execute(
            "INSERT INTO message_catchup(channel_id, after_id)"
            " SELECT DISTINCT id, $2::bigint FROM unnest($1::bigint[]) AS id"
            " ON CONFLICT (channel_id) DO NOTHING",
            list(channel_ids),
            after_id,
        )

    async def _catch_up_channel(self, channel_id: int, after_id: int) -> int:
        channel: Any = None
        for guild in self.bot.guilds:
            channel = channel or guild.get_channel_or_thread(channel_id)
        if channel is None:  # an archived thread, or deleted
            channel = await self.bot.fetch_channel(channel_id)
            await asyncio.sleep(PAUSE_SECONDS)

        after_id = max(after_id, _snowflake(datetime.now(UTC) - MAX_PERIOD))
        if hasattr(channel, "archived_threads"):
            await self._add_archived_threads(channel, after_id)

        messages = 0
        while _may_have_news(channel, after_id):
            self._deleted_meanwhile.clear()
            self._edited_meanwhile.clear()
            page = [
                message
                async for message in channel.history(
                    limit=PAGE_SIZE,
                    after=discord.Object(after_id),
                    oldest_first=True,
                )
            ]
            if page:
                await self._save_page(page)
                messages += len(page)
                after_id = max(message.id for message in page)
                await self.bot.db.execute(
                    "UPDATE message_catchup SET after_id = $2 WHERE channel_id = $1",
                    channel_id,
                    after_id,
                )
            await asyncio.sleep(PAUSE_SECONDS)
            if len(page) < PAGE_SIZE:
                break
        return messages

    async def _add_archived_threads(self, channel: Any, after_id: int) -> None:
        """Add threads that were archived after the gap began.

        Discord only lists active threads when the bot connects.
        """
        since = discord.utils.snowflake_time(after_id)
        listings: list[dict[str, bool]] = [{}]
        if (
            isinstance(channel, discord.TextChannel)
            and not channel.is_news()
            and channel.permissions_for(channel.guild.me).manage_threads
        ):
            listings.append({"private": True})
        found = []
        for options in listings:
            try:
                # Most recently archived first.
                async for thread in channel.archived_threads(limit=None, **options):
                    if (
                        thread.archive_timestamp is not None
                        and thread.archive_timestamp < since
                    ):
                        break
                    if _may_have_news(thread, after_id):
                        found.append(thread.id)
            except discord.Forbidden as e:
                # The channel's own messages can still be readable.
                logger.warning(
                    "catchup_threads_skipped", channel_id=channel.id, error=str(e)
                )
            await asyncio.sleep(PAUSE_SECONDS)
        if found:
            await self._add_channels(found, after_id)

    async def _save_page(self, page: list[discord.Message]) -> None:
        saved, errors = await _flush_message_batch(self.bot, page)
        if errors:
            raise RuntimeError(
                f"{errors} of {saved + errors} messages could not be saved"
            )

        # A message can be deleted or edited after the page was fetched but
        # before it was saved. The live listener then found no row to update.
        ids = {message.id for message in page}
        deleted = ids & self._deleted_meanwhile
        if deleted:
            await self.bot.db.execute(
                "UPDATE messages SET deleted = true"
                " WHERE message_id = ANY($1::bigint[])",
                list(deleted),
            )
        for message_id in ids & self._edited_meanwhile.keys():
            await self.bot.db.execute(
                "UPDATE messages SET content_length = $1 WHERE message_id = $2",
                self._edited_meanwhile[message_id],
                message_id,
            )

    def _catchup_running(self) -> bool:
        return self._catchup_task is not None and not self._catchup_task.done()

    @Cog.listener("on_raw_message_delete")
    async def _catchup_note_delete(
        self, payload: discord.RawMessageDeleteEvent
    ) -> None:
        if self._catchup_running():
            self._deleted_meanwhile.add(payload.message_id)

    @Cog.listener("on_raw_message_edit")
    async def _catchup_note_edit(self, payload: discord.RawMessageUpdateEvent) -> None:
        # Only the length is kept, and only when the bot may read the text.
        if (
            self._catchup_running()
            and _has_message_content(self.bot)
            and "content" in payload.data
        ):
            self._edited_meanwhile[payload.message_id] = len(
                payload.data["content"] or ""
            )
