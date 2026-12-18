import asyncio
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import bot
from src.utils.auction import AuctionBridge, listing_embed, owner_allowed


class AuctionTests(unittest.IsolatedAsyncioTestCase):
    async def test_nonowner_has_no_search_access(self):
        app = SimpleNamespace(team=SimpleNamespace(owner_id=7), owner=SimpleNamespace(id=2))
        self.assertTrue(owner_allowed(app, 7))
        self.assertFalse(owner_allowed(app, 2))
        interaction = MagicMock()
        interaction.user.id = 2
        interaction.response.send_message = AsyncMock()
        with patch.object(bot, "bot", application=app), patch.object(bot.auction_bridge, "search") as search:
            await bot.live_auction.callback(interaction, "루나", "벨트")
            search.assert_not_called()
            self.assertTrue(interaction.response.send_message.call_args.kwargs["ephemeral"])

    def test_only_show_matching_items_sorted(self):
        rows = [dict(name="벨트", price=n, stars=22, potential="STR +12%") for n in range(600, 0, -100)]
        rows.extend([dict(name="다른 아이템", price=1), dict(name="벨트", price=-1)])
        card = listing_embed("루나", "벨트", rows)
        self.assertEqual(len(card.fields), 5)
        self.assertIn("100 메소", card.fields[0].name)
        self.assertIn("22성", card.fields[0].value)
        self.assertIn("STR", card.fields[0].value)

    async def test_browser_pairing(self):
        bridge = AuctionBridge()
        bridge.key = b"test"
        app = web.Application()
        app.router.add_get("/auction", bridge.connect)
        async with TestClient(TestServer(app)) as client:
            self.assertEqual((await client.get("/auction")).status, 403)
            origin = "chrome-extension://" + "a"*32
            async with client.ws_connect("/auction", origin=origin) as ws:
                nonce = "a"*32
                await ws.send_str(nonce)
                packet = await ws.receive_json()
                self.assertEqual(packet["proof"], bridge.proof("bot:"+nonce+packet["salt"]))
                await ws.send_str(bridge.proof("ext:"+nonce+packet["salt"]))
                for _ in range(20):
                    if bridge.socket is not None:
                        break
                    await asyncio.sleep(.01)
                task = asyncio.create_task(bridge.search("루나", "벨트"))
                request = await ws.receive_json(timeout=2)
                self.assertEqual(sorted(request), ["id", "name", "world"])
                await ws.send_str(json.dumps({"id":request["id"], "items":[]}))
                self.assertEqual(await task, [])
