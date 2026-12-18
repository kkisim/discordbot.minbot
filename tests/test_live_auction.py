from types import SimpleNamespace
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch


import bot
from src.utils.auction import AuctionBridge, AuctionError, listing_embed, owner_allowed, profile_directory


class AuctionTests(unittest.IsolatedAsyncioTestCase):
    def test_dedicated_profile(self):
        with patch.dict("os.environ", {"LOCALAPPDATA": "private-app-data"}):
            self.assertEqual(profile_directory(), Path("private-app-data/Minbot/MapleAuction/ChromeProfile"))

    async def test_close_profile_before_driver(self):
        bridge = AuctionBridge()
        bridge.context, bridge.driver = AsyncMock(), AsyncMock()
        context, driver = bridge.context, bridge.driver
        await bridge.stop()
        await bridge.stop()
        context.close.assert_awaited_once()
        driver.stop.assert_awaited_once()
        self.assertFalse(bridge.active())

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

    async def test_browser_only_runs_on_auction_origin(self):
        bridge = AuctionBridge()
        page = bridge.page = MagicMock()
        page.is_closed.return_value = False
        page.evaluate = AsyncMock(return_value={"items": []})
        for url in ["https://nxlogin.nexon.com/", "https://auction.maplestory.nexon.com.example.org/",
                    "http://auction.maplestory.nexon.com/"]:
            page.url = url
            with self.assertRaises(AuctionError):
                await bridge.search("루나", "벨트")
        page.evaluate.assert_not_called()
        page.url = "https://auction.maplestory.nexon.com/"
        self.assertEqual(await bridge.search("루나", "벨트"), [])
        with self.assertRaises(AuctionError):
            await bridge.search("루나", "벨트")
        page.evaluate.assert_awaited_once()

    async def test_nonowner_cannot_open_window(self):
        app = SimpleNamespace(team=None, owner=SimpleNamespace(id=7))
        interaction = MagicMock()
        interaction.user.id = 2
        interaction.response.send_message = AsyncMock()
        with patch.object(bot, "bot", application=app), patch.object(bot.auction_bridge, "open") as op:
            await bot.open_auction.callback(interaction)
            op.assert_not_called()
            self.assertTrue(interaction.response.send_message.call_args.kwargs["ephemeral"])
