import importlib.util
from pathlib import Path, PurePosixPath
from types import SimpleNamespace as NS
import unittest

path = Path(__file__).resolve().parents[1] / "plugins.v2/cloudsubscribe/utils/cloud_routing.py"
spec = importlib.util.spec_from_file_location("cloud_routing_tested", path)
r = importlib.util.module_from_spec(spec)
spec.loader.exec_module(r)


class CloudRoutingTest(unittest.TestCase):
    def settings(self, **extra):
        return r.settings({"cloud_route_115_enabled": True, **extra}.get, "115")

    def test_marvel_two_levels_and_existing_directories(self):
        movie = NS(type="电影", title="超凡蜘蛛侠", year="2012", tmdb_id=1930,
                   tmdb_info={"belongs_to_collection": {"id": 555, "name": "The Amazing Spider-Man Collection"}})
        src = "超凡蜘蛛侠 (2012)/a.iso"
        self.assertEqual(str(r.collection_path(movie, src)), "漫威（系列）/蜘蛛侠（系列）/" + src)
        tree = {"/媒体/电影": ["漫威（系列）"], "/媒体/电影/漫威（系列）": ["蜘蛛侠 (系列)"],
                "/媒体/电影/漫威（系列）/蜘蛛侠 (系列)": ["超凡蜘蛛侠 (2012) {tmdb-1930}"]}
        target = r.resolve_relative(self.settings(), "/媒体", movie, "", src, None, lambda p: tree[str(p)])
        self.assertEqual(str(target), "电影/漫威（系列）/蜘蛛侠 (系列)/超凡蜘蛛侠 (2012) {tmdb-1930}/a.iso")
        tree["/媒体/电影/漫威（系列）"].append("蜘蛛侠（系列）")
        with self.assertRaises(ValueError):
            r.resolve_relative(self.settings(), "/媒体", movie, "", src, None, lambda p: tree[str(p)])

    def test_marvel_standalone_and_exclusions(self):
        src = "黑寡妇 (2021)/a.iso"
        movie = NS(type="movie", original_title="Black Widow", year=2021, tmdb_id=497698)
        self.assertEqual(str(r.collection_path(movie, src)), "漫威（系列）/" + src)
        movie.genre_ids = [99]
        self.assertEqual(str(r.collection_path(movie, src)), src)
        for title in ("Hellboy", "The Batman", "Marvel Studios: Behind the Scenes"):
            movie = NS(type="movie", original_title=title, year=2019, tmdb_id=123)
            self.assertEqual(str(r.collection_path(movie, src)), src)
        movie.tmdb_info = {"belongs_to_collection": {"id": 3, "name": "X-Men Collection"}}
        movie.type = "tv"
        self.assertEqual(str(r.collection_path(movie, src)), src)
        movie.type = "movie"
        self.assertEqual(str(r.collection_path(movie, "自定/" + src)), "自定/" + src)

    def test_legacy_opt_in(self):
        self.assertIsNone(r.settings({}.get, "115"))

    def test_genres_and_movie(self):
        self.assertEqual(r.media_kind(NS(type="电视剧", genre_ids=[16])), "anime")
        self.assertEqual(r.media_kind(NS(type="tv", tmdb_info={"genres": [{"id": 16}]})), "anime")
        self.assertEqual(r.media_kind(NS(type="电影", genre_ids=[16])), "movie")
        self.assertEqual(r.media_kind(NS(type="电视剧"), "国漫"), "anime")
        self.assertEqual(r.media_kind(NS(type="电视剧", genre_ids=[18])), "tv")
        self.assertEqual(r.media_kind(NS(type=None)), "unknown")

    def test_independent_settings_and_validation(self):
        cfg = {"cloud_route_115_enabled": True, "cloud_route_quark_enabled": True,
               "cloud_route_quark_anime": "动画库"}
        self.assertEqual(r.settings(cfg.get, "115")["dirs"]["anime"], ("动漫",))
        self.assertEqual(r.settings(cfg.get, "quark")["dirs"]["anime"], ("动画库",))
        for unsafe in ("../动漫", "/动漫", "a//b", "a/../b", "a\\b", "电视剧"):
            with self.subTest(unsafe=unsafe), self.assertRaises(ValueError):
                self.settings(cloud_route_115_anime=unsafe)

    def test_bond_collection_preserves_each_movie_and_iso(self):
        for title, year, name in [
            ("大战皇家赌场", 2006, "James Bond Collection"),
            ("大破量子危机", 2008, "007（系列）"),
            ("大破天幕杀机", 2012, "007 (系列)"),
            ("幽灵党", 2015, "007系列"),
            ("无暇赴死", 2021, "007（系列）"),
        ]:
            movie = NS(type="电影", title="007：" + title, year=year,
                       tmdb_info={"belongs_to_collection": {"id": 645, "name": name}})
            original = f"{movie.title} ({year})/{title}.iso"
            expected = PurePosixPath("007（系列）") / original
            self.assertEqual(r.collection_path(movie, original), expected)
            self.assertEqual(r.collection_path(movie, expected), expected)
            calls = []
            result = r.resolve_relative(self.settings(), "/媒体", movie, "", original, None,
                                        lambda path: calls.append(str(path)) or [])
            self.assertEqual(result, "电影" / expected)
            self.assertEqual(calls, ["/媒体/电影"])

    def test_reuse_series_before_title_lookup(self):
        movie = NS(type="movie", title="敢死队", year=2010,
                   tmdb_info={"belongs_to_collection": {"id": 42, "name": "敢死队（系列）"}})
        route = self.settings(cloud_route_115_subcategories=True)
        dirs = {"/媒体/电影/动作": ["敢死队 (系列)", "敢死队 (2010)"],
                "/媒体/电影/动作/敢死队 (系列)": ["敢死队"]}
        def resolve():
            return r.resolve_relative(route, "/媒体", movie, "动作", "敢死队 (2010)/a.mkv",
                                      None, lambda path: dirs[str(path)])
        self.assertEqual(str(resolve()), "电影/动作/敢死队 (系列)/敢死队/a.mkv")
        dirs["/媒体/电影/动作"].append("敢死队（系列）")
        with self.assertRaises(ValueError):
            resolve()

    def test_collection_requires_confirmed_safe_movie_membership(self):
        original = PurePosixPath("007：幽灵党 (2015)/a.iso")
        for value in (None, {}, {"id": 0, "name": "007"}, {"name": "007"},
                      {"id": 1, "name": "../目录"}, {"id": 2, "name": "x" * 256}):
            movie = NS(type="movie", tmdb_info={"belongs_to_collection": value})
            self.assertEqual(r.collection_path(movie, original), original)
        movie = NS(type="movie", tmdb_info={"belongs_to_collection": {"id": 1, "name": "007"}})
        custom = "手动指定/" + str(original)
        self.assertEqual(str(r.collection_path(movie, custom)), custom)
        movie.type = "电视剧"
        self.assertEqual(r.collection_path(movie, original), original)
        movie.type, movie.collection_id = "movie", 2
        self.assertEqual(r.collection_path(movie, original), original)

    def test_existing_title_and_season(self):
        media = NS(type="电视剧", genre_ids=[16], title="示例动画", year=2020, tmdb_id=123)
        dirs = {"/媒体/动漫": ["示例动画"], "/媒体/动漫/示例动画": ["Season 01"]}
        rel = r.resolve_relative(self.settings(), "/媒体", media, "国漫",
                                 "示例动画 (2020)/Season 1/示例动画 - S01E02.mkv", 1,
                                 lambda path: dirs.get(str(path), []))
        self.assertEqual(rel, PurePosixPath("动漫/示例动画/Season 01/示例动画 - S01E02.mkv"))
        self.assertEqual(PurePosixPath("/媒体") / rel,
                         PurePosixPath("/媒体/动漫/示例动画/Season 01/示例动画 - S01E02.mkv"))
        self.assertEqual(PurePosixPath("/strm/account") / rel,
                         PurePosixPath("/strm/account/动漫/示例动画/Season 01/示例动画 - S01E02.mkv"))

    def test_new_directory_and_subcategories(self):
        media = NS(type="tv", genre_ids=[16], title="示例动画", year=2020)
        route = self.settings(cloud_route_115_subcategories=True)
        rel = r.resolve_relative(route, "/media", media, "国漫",
                                 "示例动画/Season 1/E01.mkv", 1, lambda _: [])
        self.assertEqual(str(rel), "动漫/国漫/示例动画/Season 1/E01.mkv")
        route = self.settings(cloud_route_115_reuse=False)
        self.assertEqual(str(r.resolve_relative(route, "/media", media, "国漫",
                            "示例动画/Season 1/E01.mkv", 1, lambda _: self.fail("unexpected lookup"))),
                         "动漫/示例动画/Season 1/E01.mkv")

    def test_ambiguity_and_unsafe_name(self):
        with self.assertRaises(ValueError):
            r.select_title_folder(["示例动画", "示例动画 (2021)"], "示例动画 (2020)",
                                  "示例动画", "2020", "123")
        self.assertEqual(r.select_title_folder(["示例动画 (2021)"], "示例动画 (2020)",
                                              "示例动画", "2020", "123"), "示例动画 (2020)")
        self.assertEqual(r.select_title_folder(["示例动画 [tmdbid=123]"], "示例动画 (2020)",
                                              "示例动画", "2020", "123"), "示例动画 [tmdbid=123]")
        media = NS(type="tv", title="示例动画")
        with self.assertRaises(ValueError):
            r.resolve_relative(self.settings(), "/media", media, "", "../escape.mkv", 1, lambda _: [])



    def test_read_both_anime_locations_and_season_aliases(self):
        media = NS(title="示例动画", year=2020, tmdb_id=123)
        dirs = {
            "/media/动漫": ["示例动画 (2020)", "示例动画 (2021)"],
            "/media/动漫/示例动画 (2020)": ["Season 1", "Season 01", "Season 2"],
            "/media/电视剧/动漫": ["示例动画 [tmdbid=123]"],
            "/media/电视剧/动漫/示例动画 [tmdbid=123]": ["第1季"],
        }
        paths = r.subscription_season_candidates(
            "/media", "/media/动漫/示例动画 (2020)/Season 1",
            None, media, 1, ["/media/电视剧/动漫"], lambda p: dirs.get(str(p), []))
        self.assertEqual({str(p) for p in paths}, {
            "/media/动漫/示例动画 (2020)/Season 1",
            "/media/动漫/示例动画 (2020)/Season 01",
            "/media/电视剧/动漫/示例动画 [tmdbid=123]/第1季",
        })

    def test_read_only_scope_and_ambiguity(self):
        media = NS(title="示例动画", year=2020, tmdb_id=123)
        with self.assertRaises(ValueError):
            r.subscription_season_candidates(
                "/media", "/elsewhere/Show/Season 1", None, media, 1, [], lambda _: [])
        with self.assertRaises(ValueError):
            r.subscription_season_candidates(
                "/media", "/media/动漫/示例动画 (2020)/Season 1", None, media, 1,
                [], lambda _: ["示例动画", "示例动画 (2021)"])
        def failed_read(_):
            raise OSError("cloud listing failed")
        with self.assertRaises(OSError):
            r.subscription_season_candidates(
                "/media", "/media/动漫/示例动画 (2020)/Season 1", None, media, 1,
                [], failed_read)

if __name__ == "__main__":
    unittest.main()
