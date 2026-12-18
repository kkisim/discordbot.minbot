import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import bot


class PanelTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.guild = MagicMock(id=9876543)
        self.guild.voice_client.is_paused.return_value = False
        self.guild.voice_client.channel.name = "음악"
        self.channel = MagicMock()
        self.message = AsyncMock()
        self.message.edit.return_value = self.message
        self.channel.send = AsyncMock(return_value=self.message)
        self.song = dict(title="첫 곡", channel=self.channel, duration=120)
        bot.current_track[self.guild.id] = self.song

    def tearDown(self):
        for mapping in (bot.current_track, bot.panels, bot.panel_state, bot.queues,
                        bot.panel_locks, bot.shuffle_mode):
            mapping.pop(self.guild.id, None)

    async def test_concurrent_updates_song_change_and_stop(self):
        await asyncio.gather(*(bot.update_panel(self.guild, self.channel) for _ in range(4)))
        self.message.edit.assert_not_awaited()
        self.song["title"] = "새 곡"
        await bot.update_panel(self.guild)
        self.channel.send.assert_awaited_once()
        self.message.edit.assert_awaited_once()
        self.assertIn("새 곡", self.message.edit.call_args.kwargs["embed"].description)
        self.message.delete.assert_not_awaited()
        bot.current_track[self.guild.id] = None
        await bot.update_panel(self.guild)
        self.message.delete.assert_awaited_once()
        self.assertNotIn(self.guild.id, bot.panels)

    async def test_move_and_recover(self):
        await bot.update_panel(self.guild)
        await bot.update_panel(self.guild, self.channel, move=True)
        self.message.delete.assert_awaited_once()
        self.message.id = 77
        await bot.on_raw_message_delete(SimpleNamespace(guild_id=self.guild.id, message_id=77))
        await bot.update_panel(self.guild)
        self.assertEqual(self.channel.send.await_count, 3)

    async def test_shuffle_does_not_drop_first_or_send_extra_notice(self):
        queue = bot.get_queue(self.guild.id)
        queue.extend([self.song, dict(self.song, title="두 번째")])
        bot.shuffle_mode[self.guild.id] = True
        with patch.object(bot, "play_track"), patch.object(bot, "save_state"), patch.object(
            bot.random, "randrange", return_value=1
        ):
            await bot.start_playback(self.guild, self.guild.voice_client)
        self.assertEqual(list(queue), [self.song])
        self.channel.send.assert_awaited_once()
        self.assertIn("embed", self.channel.send.call_args.kwargs)

    async def test_slash_start_is_private(self):
        interaction = MagicMock(guild=self.guild, channel=self.channel)
        interaction.user.display_name = "리스너"
        interaction.response.is_done.return_value = False
        interaction.response.defer = AsyncMock()
        interaction.delete_original_response = AsyncMock()
        interaction.followup.send = AsyncMock()
        voice = self.guild.voice_client
        voice.is_playing.return_value = voice.is_paused.return_value = False
        interaction.user.voice.channel = voice.channel
        with patch.object(bot, "extract_stream", return_value=self.song), patch.object(
            bot, "play_track"
        ), patch.object(bot, "save_state"), patch.object(bot, "check_cooldown", return_value=None), patch.object(
            bot, "ALLOWED_ROLE", None
        ):
            await bot.slash_play.callback(interaction, "song")
        interaction.response.defer.assert_awaited_once_with(thinking=True, ephemeral=True)
        interaction.delete_original_response.assert_awaited_once()
        interaction.followup.send.assert_not_called()
        self.channel.send.assert_awaited_once()


class PriceTests(unittest.IsolatedAsyncioTestCase):
    def test_world_and_guild_isolation(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(
            bot, "PRICE_DB", Path(folder) / "prices.sqlite3"
        ):
            name, world = bot.parse_auction("루나 몽환의 벨트")
            self.assertEqual((name, world), ("몽환의 벨트", "루나"))
            bot.guild_prices(1, name, world, 500)
            bot.guild_prices(1, name, "베라", 300)
            self.assertEqual(bot.guild_prices(2, name, ""), [])
            self.assertEqual(len(bot.guild_prices(1, name, "")), 2)
            self.assertEqual(bot.guild_prices(1, "몽환의벨트", world)[0][1], 500)
            self.assertEqual(bot.guild_prices(1, name, world, 0), [])
            with self.assertRaises(ValueError):
                bot.parse_auction("루나")

    async def test_provider_world_and_price_validation(self):
        item = dict(item_name="벨트", world_name="루나", unit_price=300, updated_at=123)
        rows = [item, dict(item, unit_price=100), dict(item, world_name="베라", unit_price=50),
                dict(item, unit_price=-1), dict(item, item_name="다른 아이템", unit_price=10)]
        with patch.object(bot, "PRICE_API", "https://example.org/prices"), patch.object(
            bot.aiohttp, "ClientSession"
        ) as session:
            client = session.return_value.__aenter__.return_value
            client.get = MagicMock()
            response = client.get.return_value.__aenter__.return_value
            response.status = 200
            response.json = AsyncMock(return_value={"items": rows})
            self.assertEqual(await bot.external_prices("벨트", "루나"), [("루나", 100, 123)])
