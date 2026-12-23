"""Reposting from AO3, Twitter and Discord file links."""

import asyncio
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest


@pytest.fixture
def setup(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> SimpleNamespace:
    """A GalleryCog whose repost menu is answered at once with channel 1."""
    import cogs.gallery as gallery
    from tests.mock_factories import MockInteractionFactory

    monkeypatch.chdir(tmp_path)
    menu = MagicMock(title_item="T", description_item="D", wait=AsyncMock())
    menu.wait.return_value = False
    menu.channel_select.values = ["1"]
    monkeypatch.setattr(gallery, "RepostMenu", MagicMock(return_value=menu))
    interaction = MockInteractionFactory.create()
    interaction.guild_id = 1
    interaction.edit_original_response = AsyncMock()
    interaction.original_response = AsyncMock()
    interaction.delete_original_response = AsyncMock()
    interaction.guild = MagicMock(premium_tier=0, filesize_limit=10 * 1024 * 1024)
    channel = MagicMock(send=AsyncMock())
    interaction.guild.get_channel.return_value = channel
    cog = MagicMock(spec=gallery.GalleryCog)
    cog.logger = MagicMock()
    cog.bot = MagicMock()
    cog.repost_cache = []
    cog.creator_link_repo = AsyncMock()
    cog.creator_link_repo.get_by_user_id.return_value = []
    for name in ("_load_ao3_work", "_load_tweet"):
        if hasattr(gallery.GalleryCog, name):
            setattr(cog, name, getattr(gallery.GalleryCog, name))
    message = MagicMock(id=9)
    message.author.display_avatar.url = "https://example.com/a.png"
    return SimpleNamespace(
        gallery=gallery,
        cog=cog,
        interaction=interaction,
        channel=channel,
        message=message,
    )


async def test_ao3_is_loaded_off_the_event_loop_after_answering(
    setup: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[bool, bool]] = []

    def load(work_id: int) -> MagicMock:
        response = setup.interaction.response
        calls.append(
            (
                threading.current_thread() is threading.main_thread(),
                response.defer.called,
            )
        )
        return MagicMock(words=1, warnings=[], categories=[])

    monkeypatch.setattr(setup.gallery.AO3, "Work", load)
    setup.message.content = "https://archiveofourown.org/works/123"

    await setup.gallery.GalleryCog.repost_ao3(
        setup.cog, setup.interaction, setup.message
    )

    assert calls == [(False, True)]
    setup.channel.send.assert_awaited_once()


async def test_twitter_only_removes_its_own_files(
    setup: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = Path("temp_files")
    folder.mkdir()
    (folder / "555_1.png").write_bytes(b"other repost")
    on_main: list[bool] = []

    def run() -> None:
        on_main.append(threading.current_thread() is threading.main_thread())
        (folder / "777_1.png").write_bytes(b"mine")

    tweet = {
        "content": "hi",
        "tweet_id": 777,
        "author": {"name": "n", "profile_image": "https://example.com/p.png"},
    }
    job = MagicMock(extractor=[(2, tweet)], run=run)
    monkeypatch.setattr(setup.gallery, "gallery_dl", MagicMock())
    setup.gallery.gallery_dl.job.DownloadJob.return_value = job
    setup.message.content = "https://x.com/n/status/777"

    async def send(files: list[discord.File], **_: Any) -> None:
        for file in files:
            file.close()

    setup.channel.send.side_effect = send
    await setup.gallery.GalleryCog.repost_twitter(
        setup.cog, setup.interaction, setup.message
    )

    assert on_main == [False]
    assert [p.name for p in folder.iterdir()] == ["555_1.png"]


async def test_discord_files_keep_signature_and_travel_with_their_embeds(
    setup: SimpleNamespace,
) -> None:
    base = "https://cdn.discordapp.com/attachments/1/2/"
    urls = [f"{base}{i}.png?ex=a{i}&is=b&hm=c&" for i in range(6)]
    setup.message.content = "look: " + " ".join(urls)
    downloaded: list[str] = []

    async def download(url: str, path: str) -> bool:
        downloaded.append(url)
        await asyncio.to_thread(Path(path).write_bytes, b"x")
        return True

    setup.cog.bot.http_client.download_file = download
    sent: list[tuple[set[str], set[str]]] = []

    async def send(
        embeds: list[discord.Embed] = [],  # noqa: B006
        files: list[discord.File] = [],  # noqa: B006
        **_: Any,
    ) -> None:
        sent.append(
            (
                {str(e.image.url).removeprefix("attachment://") for e in embeds},
                {f.filename for f in files},
            )
        )
        for file in files:
            file.close()

    setup.channel.send.side_effect = send
    await setup.gallery.GalleryCog.repost_discord_file(
        setup.cog, setup.interaction, setup.message
    )

    assert downloaded == urls
    assert [len(files) for _, files in sent] == [4, 2]
    assert all(shown == files for shown, files in sent)
    assert list(Path().iterdir()) == []  # nothing left in the working folder
