import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import bot


class StartupTests(unittest.TestCase):
    def test_music_only(self):
        music = set("join leave play stop pause resume skip queue clear panel move remove search choose soundtest".split())
        self.assertEqual({cmd.name for cmd in bot.tree.get_commands()}, music)
        self.assertEqual({cmd.name for cmd in bot.bot.commands}, music | {"help", "helpme"})

    def test_host_does_not_need_dotenv(self):
        with patch.dict(sys.modules, {"dotenv": None}), patch.dict(
            os.environ, {"DISCORD_TOKEN": "test"}
        ):
            bot.load_local_settings(Path("missing.env"))
            bot.load_local_settings(Path(__file__))
            self.assertEqual(os.environ["DISCORD_TOKEN"], "test")

    def test_pending_install(self):
        with patch("importlib.util.find_spec", side_effect=[None] + [True] * 9), patch(
            "time.sleep"
        ) as sleep:
            bot.wait_for_dependencies()
            sleep.assert_called_once()

    def test_missing_package_report(self):
        with patch("importlib.util.find_spec", return_value=None):
            with self.assertRaisesRegex(SystemExit, "discord.py"):
                bot.wait_for_dependencies(timeout=0)
