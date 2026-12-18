import unittest
from unittest.mock import patch

import bot


class MusicTests(unittest.IsolatedAsyncioTestCase):
    async def test_login_required(self):
        error = RuntimeError("Sign in to confirm you’re not a bot. private details")
        with patch.object(bot.ytdl, "extract_info", side_effect=error):
            with self.assertRaises(bot.YouTubeLoginRequired) as caught:
                await bot.extract_stream("song")
        message = bot.playback_error(caught.exception)
        self.assertIn("로그인", message)
        self.assertNotIn("private", message)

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
