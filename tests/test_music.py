import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import bot


class MusicTests(unittest.IsolatedAsyncioTestCase):
    async def test_soundtest_commands(self):
        command = bot.bot.get_command("soundtest")
        self.assertIs(bot.bot.get_command("소리테스트"), command)
        self.assertIs(bot.tree.get_command("soundtest"), command.app_command)
        for interaction in (None, MagicMock()):
            ctx = MagicMock(interaction=interaction, send=AsyncMock(), defer=AsyncMock())
            ctx.author.voice.channel = ctx.voice_client.channel
            ctx.voice_client.is_playing.return_value = False
            ctx.voice_client.is_paused.return_value = False
            with patch.object(bot, "check_cooldown", return_value=None), patch.object(
                bot, "ALLOWED_ROLE", None
            ), patch.object(bot, "play_audio") as play:
                await command.callback(ctx)
                play.assert_awaited_once_with(ctx.voice_client)
                self.assertEqual(ctx.defer.await_count, int(interaction is not None))
                ctx.send.assert_awaited_once()

    async def test_empty_youtube_stream_switches_once(self):
        voice = MagicMock()
        voice.guild.me.voice = None
        track = {"title": "video", "url": "https://rr1.googlevideo.com/playback",
                 "fallback_query": "artist song", "requester_id": 7}
        alternate = {"title": "[SoundCloud] song", "url": "https://cf.sndcdn.com/audio"}
        failed, working = MagicMock(), MagicMock()
        failed.read.return_value = b""
        working.read.return_value = b"audio"
        with patch.object(bot, "pcm_available", return_value=False), patch.object(bot, "BufferedOpus", side_effect=[failed, working]), patch.object(
            bot, "resolve_soundcloud", return_value=alternate
        ) as lookup:
            await bot.play_track(voice, track, None)
        failed.cleanup.assert_called_once()
        lookup.assert_awaited_once_with("artist song")
        self.assertIs(voice.play.call_args.args[0], working)
        self.assertEqual(track["title"], alternate["title"])
        self.assertEqual(track["requester_id"], 7)

    async def test_no_retry_for_soundcloud_or_permission_error(self):
        for url, error in [
            ("https://cf.sndcdn.com/audio", bot.StreamOpenError("empty")),
            ("https://rr1.googlevideo.com/audio", bot.AudioError("muted")),
        ]:
            with patch.object(bot, "play_audio", side_effect=error), patch.object(
                bot, "resolve_soundcloud"
            ) as lookup, self.assertRaises(bot.AudioError):
                await bot.play_track(None, {"url": url}, None)
            lookup.assert_not_called()

    async def test_direct_soundcloud(self):
        with patch.object(bot, "resolve_soundcloud") as lookup, patch.object(
            bot.ytdl, "extract_info"
        ) as youtube:
            await bot.extract_stream("sc: 아이유 좋은 날")
            lookup.assert_awaited_once_with("아이유 좋은 날")
            youtube.assert_not_called()

    async def test_first_packet_is_audio(self):
        voice = MagicMock()
        voice.guild.me.voice = None
        with patch.object(bot, "pcm_available", return_value=False), patch.object(bot.shutil, "which", return_value=None):
            await bot.play_audio(voice)
        source = voice.play.call_args.args[0]
        try:
            packet = source.read()
            self.assertTrue(packet)
            self.assertFalse(packet.startswith((b"OpusHead", b"OpusTags")))
        finally:
            source.cleanup()

    async def test_tone_without_ffmpeg(self):
        voice = MagicMock()
        voice.guild.me.voice = None
        voice.sequence = 0
        with patch.object(bot, "pcm_available", return_value=True), patch.object(bot.shutil, "which") as which:
            await bot.play_audio(voice)
            which.assert_not_called()
        source = voice.play.call_args.args[0]
        self.assertFalse(source.is_opus())
        for _ in range(100):
            frame = source.read()
            self.assertEqual(len(frame), 3840)
            self.assertTrue(any(frame))
        self.assertEqual(source.read(), b"")

    async def test_muted_voice(self):
        voice = MagicMock()
        voice.guild.me.voice.mute = True
        with self.assertRaises(bot.AudioError):
            await bot.play_audio(voice)
        voice.play.assert_not_called()

    async def test_login_required(self):
        error = RuntimeError("Sign in to confirm you’re not a bot. private details")
        with patch.object(bot.ytdl, "extract_info", side_effect=error), patch.object(
            bot, "video_title", side_effect=ValueError("private details")
        ):
            with self.assertRaises(bot.YouTubeLoginRequired) as caught:
                await bot.extract_stream("https://youtu.be/pgXpM4l_MwI")
        message = bot.playback_error(caught.exception)
        self.assertIn("로그인", message)
        self.assertNotIn("private", message)

    async def test_retry_localized_search_with_original_title(self):
        with patch.object(bot.ytdl, "extract_info", side_effect=TimeoutError()), patch.object(
            bot, "search_tracks", return_value=[{"title": "【Ado】 唱"}]
        ), patch.object(bot, "soundcloud_track", side_effect=[
            bot.NoSongMatch("no match"), {"title": "Ado - 唱"}
        ]) as lookup:
            result = await bot.extract_stream("아도 쇼")
            lookup.assert_called_with("【Ado】 唱")
            self.assertEqual(result["title"], "Ado - 唱")

    async def test_no_match_is_not_login_error(self):
        with patch.object(bot.yt_dlp.YoutubeDL, "extract_info", return_value={"entries": []}):
            with self.assertRaises(bot.NoSongMatch):
                await bot.extract_stream("sc: unknown")

    async def test_fallback_for_query_link_and_selection(self):
        error = RuntimeError("Sign in to confirm you're not a bot")
        link = "https://youtu.be/DYbt8rmJT40"
        with patch.object(bot.ytdl, "extract_info", side_effect=error), patch.object(
            bot, "video_title", return_value="link song"
        ) as metadata, patch.object(bot, "soundcloud_track", return_value={"title": "ok"}) as sc:
            for url, title, expected in [
                ("아이유 좋은날", None, "아이유 좋은날"),
                (link, None, "link song"),
                (link, "selected song", "selected song"),
            ]:
                result = await bot.extract_stream(url, title=title)
                sc.assert_called_with(expected)
                self.assertEqual(result["title"], "ok")
            metadata.assert_awaited_once()

    async def test_unrelated_failure_does_not_search(self):
        with patch.object(bot.ytdl, "extract_info", side_effect=ValueError()), patch.object(
            bot, "soundcloud_track"
        ) as sc:
            with self.assertRaises(ValueError):
                await bot.extract_stream("song")
            sc.assert_not_called()

    def test_soundcloud_match_and_source(self):
        song = {"id": "42", "title": "좋은 날", "uploader": "아이유"}
        entries = [{"title": "좋은 날 remix", "uploader": "아이유", "id": "1"},
                   {"title": "좋은 날", "uploader": "other", "id": "2"}, song]
        with patch.object(bot.yt_dlp.YoutubeDL, "extract_info", side_effect=[
            {"entries": entries}, dict(song, url="https://cf-media.sndcdn.com/song")
        ]) as fetch:
            result = bot.soundcloud_track("아이유 - 좋은 날 (Official MV)")
            self.assertEqual(result["title"], "[SoundCloud] 좋은 날")
            fetch.assert_called_with("https://api.soundcloud.com/tracks/42", download=False)

    async def test_search_and_resolve(self):
        video = {"id": "DYbt8rmJT40", "title": "song"}
        stream = {"url": "https://example.org/audio", "title": "song"}
        with patch.object(bot.search_ytdl, "extract_info", return_value={"entries": [video]}):
            with patch.object(bot.ytdl, "extract_info", return_value=stream) as resolve:
                results = await bot.search_tracks("song")
                resolve.assert_not_called()
                track = await bot.extract_stream(results[0]["url"])
                resolve.assert_called_once_with(
                    "https://www.youtube.com/watch?v=DYbt8rmJT40", download=False
                )
                self.assertEqual(track["url"], stream["url"])
