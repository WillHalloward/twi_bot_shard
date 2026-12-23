"""Text typed into /wiki must reach the wiki as one search term."""

import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer
from yarl import URL


async def test_special_characters_stay_in_the_search_term() -> None:
    import cogs.twi as twi
    from tests.mock_factories import MockInteractionFactory

    seen: list[dict[str, Any]] = []

    async def api(request: web.Request) -> web.Response:
        seen.append(dict(request.query))
        return web.Response(text=json.dumps({}))

    app = web.Application()
    app.router.add_get("/api.php", api)
    async with TestServer(app) as server, ClientSession() as real:
        session = MagicMock()
        session.get = lambda url, **kw: real.get(
            URL(str(server.make_url("/api.php")) + url.partition("api.php")[2]), **kw
        )
        cog = MagicMock()
        cog.bot.http_client.get_session_with_retry = AsyncMock(return_value=session)
        query = "Tom & Jerry#1&action=parse"
        cog_class = next(c for c in vars(twi).values() if hasattr(c, "wiki"))

        await cog_class.wiki.callback(cog, MockInteractionFactory.create(), query)

    assert seen[0]["gsrsearch"] == query
    assert seen[0]["action"] == "query"
