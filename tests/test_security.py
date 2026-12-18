import unittest

import bot


class SecurityTests(unittest.TestCase):
    def test_reject_untrusted_urls(self):
        for value in ("http://localhost", "https://youtube.com.example.org/", "file:///tmp"):
            with self.assertRaises(ValueError):
                bot.youtube_query(value)

    def test_video_and_search(self):
        self.assertEqual(bot.youtube_query("song"), "ytsearch1:song")
        self.assertEqual(
            bot.youtube_query("https://youtu.be/abcdefghijk?t=1"),
            "https://www.youtube.com/watch?v=abcdefghijk",
        )

    def test_mentions(self):
        self.assertEqual(bot.bot.allowed_mentions.to_dict()["parse"], [])
