-- Migration: add message_catchup (progress of the catch-up after downtime)
-- Date: 2026-12-23
--
-- Context:
--   cogs/stats_catchup.py saves the messages sent while the bot was offline.
--   This table holds the channels it still has to do, so that an interrupted
--   catch-up continues where it stopped. It is empty when there is no work left.
--   channel_id 0 stands for a gap that is not split up into channels yet.
--
--   New, empty table: instant, and no locks on existing tables.

CREATE TABLE IF NOT EXISTS message_catchup
(
    channel_id bigint NOT NULL
        CONSTRAINT message_catchup_pk PRIMARY KEY,
    after_id   bigint NOT NULL
);
