import asyncio
import unittest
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
