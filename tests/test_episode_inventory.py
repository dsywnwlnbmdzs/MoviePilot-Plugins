"""Isolated SQLite/local-STRM checks; no provider network calls."""
import importlib
import sys
import sqlite3
import time
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

ROOT = Path(__file__).resolve().parents[1] / "plugins.v2/cloudsubscribe/utils"
PACKAGE = "_cloudsubscribe_inventory_test"
package = types.ModuleType(PACKAGE)
package.__path__ = [str(ROOT)]
sys.modules[PACKAGE] = package
index_module = importlib.import_module(PACKAGE + ".episode_inventory")
account = importlib.import_module(PACKAGE + ".account_strm")


class EpisodeInventoryTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = self.root / "index.sqlite3"
        self.key = b"x" * 32
        self.provider = NS(key="115", playback_binding=account.binding(self.key, "115", "fixture"))
        self.index = index_module.EpisodeInventory(self.db, self.root, self.provider,
                                                   self.key, "play", "/media")
        self.media = NS(title="Example Anime", year=2020, tmdb_id=123)
        self.sub = NS(name="Example Anime", tmdbid=123, year=2020)

    def row(self, identifier, parts, episode, *, media=None, local=None, name=None):
        name = name or f"Example.Anime.S01E{episode:02d}.mkv"
        local = local or ("Drive-115", *parts, name[:-4] + ".strm")
        value = "http://localhost:9527" + account.sign_path(self.key, "play", "115",
            self.provider.playback_binding, identifier)
        target = self.root.joinpath(*local)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(value, encoding="utf-8")
        return value, parts, local, name, media

    def query(self, *, season=1):
        return self.index.query(self.media, self.sub, season, 1, 12, lambda _: set())

    def test_snapshot_unions_old_and_new_without_cloud(self):
        first = self.row("a", ("动漫", "Example Anime (2020)", "Season 1"), 1)
        second = self.row("b", ("电视剧", "动漫", "Example Anime (2020)", "Season 01"), 2)
        self.index.save([first, second], complete=True)
        self.assertEqual(self.query(), (True, {1, 2}, "local_index"))
        self.assertEqual(self.query(season=2), (True, set(), "local_index"))

    def test_incremental_and_snapshot_replacement(self):
        first = self.row("a", ("动漫", "Example Anime", "Season 1"), 1)
        second = self.row("b", ("动漫", "Example Anime", "Season 1"), 2)
        self.index.save([first], complete=True)
        self.index.save([second])
        self.assertEqual(self.query()[1], {1, 2})
        self.index.save([second], complete=True)
        self.assertEqual(self.query()[1], {2})
        self.index.invalidate()
        self.assertEqual(self.query(), (False, set(), "scan_required"))

    def test_local_signature_and_scope(self):
        first = self.row("a", ("动漫", "Example Anime", "Season 1"), 1)
        self.index.save([first], complete=True)
        self.root.joinpath(*first[2]).write_text("http://invalid", encoding="utf-8")
        self.assertEqual(self.query(), (False, set(), "media_unconfirmed"))
        other = NS(key="115", playback_binding=account.binding(self.key, "115", "different"))
        other_index = index_module.EpisodeInventory(self.db, self.root, other, self.key, "play", "/media")
        self.assertFalse(other_index.query(self.media, self.sub, 1, 1, 12, lambda _: set())[0])

    def test_tmdb_and_multiepisode(self):
        recognized = NS(title="Different folder", english="Different folder",
                        year=2020, tmdb_id=123, kind="tv", season=1, episodes=(3, 4))
        row = self.row("multi", ("动漫", "Different folder (2020)", "Season 1"), 3,
                       media=recognized, name="Different.S01E03-E04.mkv")
        self.index.save([row], complete=True)
        self.assertEqual(self.query()[1], {3, 4})

    def test_unparsed_is_not_missing(self):
        row = self.row("a", ("动漫", "Example Anime (2020)", "Season 1"), 1,
                       name="unparsed.mkv")
        self.index.save([row], complete=True)
        self.assertEqual(self.query(), (False, set(), "episode_unconfirmed"))

    def test_no_snapshot_no_search(self):
        self.index.save([])
        self.assertEqual(self.query(), (False, set(), "scan_required"))



    def test_recognition_survives_normal_scan(self):
        media = NS(title="Different folder", english="Different folder",
                   year=2020, tmdb_id=123, kind="tv", season=1, episodes=(3,))
        row = self.row("recognized", ("动漫", "Different folder (2020)", "Season 1"), 3,
                       media=media, name="Different.S01E03.mkv")
        self.index.save([row], complete=True)
        self.index.save([(*row[:-1], None)], complete=True)
        self.assertEqual(self.query()[1], {3})

    def test_concurrent_incremental_not_lost_by_snapshot(self):
        one = self.row("a", ("动漫", "Example Anime", "Season 1"), 1)
        two = self.row("b", ("动漫", "Example Anime", "Season 1"), 2)
        self.index.save([one], complete=True)
        started_ns = time.time_ns()
        self.index.invalidate()
        self.index.save([two])
        self.index.save([one], complete=True, started_ns=started_ns)
        self.assertEqual(self.query()[1], {1, 2})

    def test_expired_or_extension_change_defers(self):
        one = self.row("a", ("动漫", "Example Anime", "Season 1"), 1)
        self.index.save([one], complete=True)
        changed = index_module.EpisodeInventory(self.db, self.root, self.provider,
                         self.key, "play", "/media", [".mkv"])
        self.assertEqual(changed.query(self.media, self.sub, 1, 1, 12, lambda _: set())[2], "scan_required")
        with sqlite3.connect(self.db) as db:
            db.execute("UPDATE cs_episode_snapshot SET verified_at=0")
        self.assertEqual(self.query(), (False, set(), "scan_required"))

    def test_unrecognized_other_season_does_not_hide_own_episode(self):
        one = self.row("a", ("动漫", "Example Anime", "Season 1"), 1)
        two = self.row("b", ("动漫", "Example Anime", "Season 2"), 1,
                       name="Unknown.mkv")
        self.index.save([one, two], complete=True)
        self.assertEqual(self.query()[1], {1})

if __name__ == "__main__":
    unittest.main()
