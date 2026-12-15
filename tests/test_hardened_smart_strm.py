"""Offline regression tests with synthetic accounts and local media files."""
import importlib.util
import sys
import tempfile
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "plugins.v2/cloudsubscribe/utils"
PACKAGE = "_smart_strm_test"
package = types.ModuleType(PACKAGE)
package.__path__ = [str(ROOT)]
sys.modules[PACKAGE] = package

def load(name):
    spec = importlib.util.spec_from_file_location(PACKAGE + "." + name, ROOT / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module

account = load("account_strm")
scan = load("scoped_scan")
smart = load("smart_strm")
KEY = b"x" * 32

class NamingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.origin = "http://fixture:9527"
        self.provider = types.SimpleNamespace(key="115", playback_binding=account.binding(KEY, "115", "42"))
        self.movie = smart.MediaName("水之道", "Avatar The Way of Water", "2022", "movie",
                                    title_dirs=("水之道",))
        self.relative = ("电影", "Avatar Collection", "水之道")
        self.original = "水之道.2160p.BluRay.REMUX.HEVC.Atmos.iso"

    def value(self, file_id, *, iso=False, provider=None):
        p = provider or self.provider
        return self.origin + account.sign_path(KEY, "d", p.key, p.playback_binding, file_id, iso=iso)

    def item(self, name=None, file_id="disc1"):
        return types.SimpleNamespace(name=name or self.original, id=file_id,
                                     is_directory=False, size=87341596672)

    def organizer(self, mode, recognize=True, provider=None):
        return smart.Organizer(self.root, provider or self.provider, KEY, "d",
            recognize=(lambda rel, name: self.movie) if recognize else None,
            mode=mode, cloud_root="/library")

    def put(self, parts, value):
        path = self.root.joinpath(*parts)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value)
        return path

    def execute(self, mode, rows, recognize=True, provider=None):
        obj = self.organizer(mode, recognize, provider)
        for relative, item, value in rows:
            obj.add(relative, item, value)
        result, meta = scan.ScanResult(), {}
        obj.finish(result, lambda: True, record_metadata=meta.__setitem__)
        return result, meta

    def full_scan(self, folders, filename, *, mode="normal", duplicate=False, incomplete=False):
        listing = {}
        for i, folder in enumerate(folders):
            listing[i] = [types.SimpleNamespace(name=folder, id=str(i+1), is_directory=True)]
        listing[len(folders)] = [self.item(filename)]
        if duplicate:
            listing[0].append(self.item(filename))
        reader = types.SimpleNamespace(
            refresh_directories=lambda: None,
            resolve_directory=lambda path, create=False: types.SimpleNamespace(checked=True, directory_id="0"),
            list_directory=lambda path: types.SimpleNamespace(
                checked=not (incomplete and int(path) == len(folders)), files=listing[int(path)]))
        reference = types.SimpleNamespace(proxy_identifier="pickcode",
            reference_values=lambda item: {"pickcode": item.id})
        return scan.scan_account(reader=reader, reference=reference, provider=self.provider,
            key=KEY, root=self.root, cloud_root="/library", origin=self.origin,
            route="d", extensions=[".iso", ".mkv"], still_current=lambda: True,
            organizer=self.organizer(mode, recognize=False))

    def test_preview_apply_and_scan_emit_per_file_actions_without_urls(self):
        old = self.put(("Drive-115", *self.relative, "old.iso.strm"), self.value("disc1", iso=True))
        for mode, kind in (("preview", "plan_move"), ("apply", "moved"), ("normal", "unchanged")):
            log = load("scan_lifecycle").ScanProgress()
            org = self.organizer(mode)
            org.file_event = log.file
            org.add(self.relative, self.item(), self.value("disc1", iso=True))
            org.finish(scan.ScanResult(), lambda: True)
            self.assertEqual([entry["kind"] for entry in log.events], ["found", kind])
            self.assertTrue(log.events[0]["text"].endswith(self.original))
            self.assertNotIn(self.origin, str(log.events))
            if mode != "normal":
                self.assertTrue(log.events[-1]["target"].endswith(".iso.strm"))
                self.assertEqual(old.exists(), mode == "preview")

    def test_only_connected_scoped_providers(self):
        quark = types.SimpleNamespace(key="quark")
        other = types.SimpleNamespace(key="other")
        for available, expected in [([], []), ([self.provider], [self.provider]),
                                    ([quark], [quark]), ([other], []),
                                    ([quark, self.provider, other], [self.provider, quark])]:
            registry = types.SimpleNamespace(available=lambda: available)
            self.assertEqual(scan.scan_providers(registry, account.DRIVE_NAMES), expected)

    def test_verified_iso_pair_keeps_canonical_and_subtitle(self):
        directory = ("电影", "阿凡达（系列）")
        legacy = self.put(("Drive-115", *directory, Path(self.original).stem + ".strm"), self.value("disc1"))
        canonical = self.put(("Drive-115", *directory, smart.output_name(self.original)), self.value("disc1", iso=True))
        sub = legacy.with_suffix(".zh.srt")
        sub.write_text("keep")
        self.full_scan(directory, self.original, mode="preview")
        self.assertTrue(legacy.exists() and canonical.exists())
        self.assertFalse(self.full_scan(directory, self.original, incomplete=True).cloud_complete)
        self.assertTrue(legacy.exists() and canonical.exists())
        result = self.full_scan(directory, self.original)
        self.assertTrue(result.summary()["complete"] and result.cloud_complete and result.inventory_complete)
        self.assertEqual((result.updated, result.iso_legacy_removed, result.conflicts), (1, 1, 0))
        self.assertFalse(legacy.exists())
        self.assertEqual(canonical.read_text(), self.value("disc1", iso=True))
        self.assertEqual(sub.read_text(), "keep")
        again = self.full_scan(directory, self.original)
        self.assertEqual((again.unchanged, again.iso_legacy_removed), (1, 0))

    def test_iso_pair_upgrades_playback_alias_and_preserves_distinct_id(self):
        legacy = self.put(("Drive-115", "disc.strm"), self.value("disc1", iso=True))
        canonical = self.put(("Drive-115", "disc.iso.strm"), self.value("disc1"))
        self.assertEqual(self.full_scan((), "disc.iso").iso_legacy_removed, 1)
        self.assertEqual(canonical.read_text(), self.value("disc1", iso=True))
        legacy.write_text(self.value("other"))
        self.assertEqual(self.full_scan((), "disc.iso").iso_legacy_removed, 0)
        self.assertEqual(legacy.read_text(), self.value("other"))

    def test_duplicate_non_iso_is_not_auto_deleted(self):
        paths = [self.put(("Drive-115", name), self.value("disc1")) for name in ("A.strm", "A.iso.strm")]
        result = self.full_scan((), "A.mkv")
        self.assertTrue(result.cloud_complete)
        self.assertEqual((result.conflicts, result.iso_legacy_removed), (1, 0))
        self.assertTrue(all(p.exists() for p in paths))

    def test_full_scan_relocates_anime_and_subtitle_once(self):
        folders = ("动漫", "作品", "Season 01")
        old = self.put(("Drive-115", "电视剧", *folders, "E01.strm"), self.value("disc1"))
        subtitle = old.with_suffix(".zh.srt")
        subtitle.write_text("sub")
        dest = self.root.joinpath("Drive-115", *folders, old.name)
        self.assertEqual(self.full_scan(folders, "E01.mkv", mode="preview").updated, 1)
        self.assertTrue(old.exists())
        self.assertFalse(dest.exists())
        self.assertEqual(self.full_scan(folders, "E01.mkv").updated, 1)
        self.assertEqual(dest.read_text(), self.value("disc1"))
        self.assertEqual(dest.with_suffix(".zh.srt").read_text(), "sub")
        self.assertFalse(old.exists() or subtitle.exists())
        self.assertEqual(self.full_scan(folders, "E01.mkv").unchanged, 1)

    def test_full_scan_preserves_formatted_title_and_upgrades_iso(self):
        suffix = ("作品 Example (2024)", "Season 01")
        old = self.put(("Drive-115", "电视剧", "动漫", *suffix, "Example.2024.S01E01.strm"),
                       self.value("disc1"))
        folders = ("动漫", "合集", "作品", "S01")
        self.assertEqual(self.full_scan(folders, "raw.iso").updated, 1)
        dest = self.root.joinpath("Drive-115", "动漫", "合集", *suffix, "Example.2024.S01E01.iso.strm")
        self.assertEqual(dest.read_text(), self.value("disc1", iso=True))
        self.assertFalse(old.exists())
        self.assertEqual(self.full_scan(folders, "raw.iso").unchanged, 1)

    def test_full_scan_refuses_incomplete_or_ambiguous_source(self):
        old = self.put(("Drive-115", "电视剧", "A.strm"), self.value("disc1"))
        self.assertEqual(self.full_scan(("动漫",), "A.mkv", incomplete=True).read_failed, 1)
        self.assertEqual(self.full_scan(("动漫",), "A.mkv", duplicate=True).conflicts, 1)
        self.assertTrue(old.exists())
        self.assertFalse((self.root / "Drive-115" / "动漫").exists())

    def test_full_scan_keeps_both_when_destination_occupied(self):
        old = self.put(("Drive-115", "电视剧", "A.strm"), self.value("disc1"))
        dest = self.put(("Drive-115", "动漫", "A.strm"), "manual")
        self.assertEqual(self.full_scan(("动漫",), "A.mkv").conflicts, 1)
        self.assertEqual(dest.read_text(), "manual")
        self.assertEqual(old.read_text(), self.value("disc1"))

    def test_movie_collection_and_quality(self):
        target = smart.smart_path(self.relative, self.original, self.movie)
        self.assertEqual(target, ("电影", "Avatar Collection",
            "水之道 Avatar The Way of Water (2022)",
            "Avatar.The.Way.of.Water.2022.2160p.BluRay.REMUX.HEVC.Atmos.iso.strm"))

    def test_tv_anime_and_multi_episode(self):
        media = smart.MediaName("示例动画", "Example Animation", "2024", "tv",
            season=2, episodes=(3, 4), anime=True, title_dirs=("示例动画",))
        path = smart.smart_path(("动漫", "示例动画", "Season 02"),
            "Example.Animation.S02E03-E04.1080p.WEB-DL.x265.mkv", media)
        self.assertEqual(path, ("动漫", "示例动画 Example Animation (2024)", "Season 02",
            "Example.Animation.2024.S02E03-E04.1080p.WEB-DL.x265.strm"))
        self.assertIsNone(smart.smart_path((), "Example.mkv", smart.MediaName(
            "示例", "Example", "2024", "tv", season=None, episodes=(1,))))
        self.assertEqual(smart.media_path(Path("/strm/movie.iso.strm"), "old.iso").name, "movie.iso")

    def test_preview_then_migrate_with_companions_and_idempotency(self):
        old = self.put(("Drive-115", *self.relative, Path(self.original).stem + ".strm"),
                       self.value("disc1"))
        subtitle = old.with_suffix(".zh-cn.srt")
        subtitle.write_text("subtitle")
        nfo = old.with_suffix(".nfo")
        nfo.write_text("nfo")
        poster = old.parent / "poster.jpg"
        poster.write_bytes(b"poster")
        target = self.root.joinpath("Drive-115", *smart.smart_path(self.relative, self.original, self.movie))
        rows = [(self.relative, self.item(), self.value("disc1", iso=True))]
        preview, meta = self.execute("preview", rows)
        self.assertEqual(preview.updated, 1)
        self.assertEqual(preview.naming["sidecars"], 2)
        self.assertFalse(meta)
        self.assertTrue(old.exists())
        self.assertFalse(target.exists())
        result, meta = self.execute("apply", rows)
        self.assertEqual(result.updated, 1)
        self.assertEqual(result.naming["renamed"], 1)
        self.assertEqual(result.naming["sidecars"], 2)
        self.assertFalse(old.exists())
        self.assertEqual(target.read_text(), self.value("disc1", iso=True))
        self.assertEqual(target.with_name(smart.media_stem(target.name) + ".zh-cn.srt").read_text(), "subtitle")
        self.assertEqual(target.with_name(smart.media_stem(target.name) + ".nfo").read_text(), "nfo")
        self.assertEqual((target.parent / "poster.jpg").read_bytes(), b"poster")
        self.assertEqual(meta[self.value("disc1", iso=True)], (self.original, 87341596672,
            "/library/" + "/".join((*self.relative, self.original))))
        self.assertEqual(self.execute("apply", rows)[0].unchanged, 1)
        self.assertEqual(self.execute("normal", rows, recognize=False)[0].unchanged, 1)
        self.assertEqual(len(list(self.root.rglob("*.strm"))), 1)

    def test_two_versions_no_overwrite(self):
        rows = [(self.relative, self.item(file_id=x), self.value(x, iso=True))
                for x in ("disc1", "disc2")]
        result, _ = self.execute("apply", rows)
        self.assertEqual(result.created, 2)
        files = list(self.root.rglob("*.iso.strm"))
        self.assertEqual(len(files), 2)
        self.assertEqual({f.read_text() for f in files}, {row[2] for row in rows})
        self.assertEqual(sum(".Version." in f.name for f in files), 1)
        self.assertEqual(self.execute("apply", rows)[0].unchanged, 2)

    def test_unrecognized_iso_and_normal_file(self):
        old = self.put(("Drive-115", "未识别", "unknown.strm"), self.value("disc1"))
        video = self.put(("Drive-115", "未识别", "video.strm"), self.value("video"))
        rows = [(("未识别",), self.item("unknown.iso"), self.value("disc1", iso=True)),
                (("未识别",), self.item("video.mkv", "video"), self.value("video"))]
        result, _ = self.execute("apply", rows, recognize=False)
        self.assertEqual(result.updated, 1)
        self.assertEqual(result.unchanged, 1)
        self.assertFalse(old.exists())
        self.assertEqual(old.with_suffix(".iso.strm").read_text(), self.value("disc1", iso=True))
        self.assertTrue(video.exists())

    def test_conflicting_sidecar_preserves_old(self):
        old = self.put(("Drive-115", *self.relative, "水之道.strm"), self.value("disc1"))
        old.with_suffix(".nfo").write_text("old")
        dest = self.root.joinpath("Drive-115", *smart.smart_path(self.relative, self.original, self.movie))
        dest.parent.mkdir(parents=True)
        companion = dest.with_name(smart.media_stem(dest.name) + ".nfo")
        companion.write_text("different")
        result, _ = self.execute("apply", [(self.relative, self.item(), self.value("disc1", iso=True))])
        self.assertEqual(result.conflicts, 1)
        self.assertTrue(old.exists())
        self.assertFalse(dest.exists())
        self.assertEqual(companion.read_text(), "different")

    def test_quark_and_account_scope(self):
        q = types.SimpleNamespace(key="quark", playback_binding=account.binding(KEY, "quark", "99"))
        other = self.put(("Drive-Quark", "old.strm"), self.value("disc1"))
        value = self.value("disc1", iso=True, provider=q)
        result, _ = self.execute("apply", [(self.relative, self.item(), value)], provider=q)
        self.assertEqual(result.created, 1)
        self.assertTrue(other.exists())
        files = list((self.root / "Drive-Quark").rglob("*.iso.strm"))
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].read_text(), value)

    def test_incomplete_cloud_scan_never_migrates(self):
        old = self.put(("Drive-115", "movie.strm"), self.value("disc1"))
        reader = types.SimpleNamespace(
            refresh_directories=lambda: None,
            resolve_directory=lambda path, create=False: types.SimpleNamespace(checked=True, directory_id="root"),
            list_directory=lambda path: types.SimpleNamespace(checked=False, files=[]))
        reference = types.SimpleNamespace(proxy_identifier="pickcode",
            reference_values=lambda item: {"pickcode": item.id})
        result = scan.scan_account(reader=reader, reference=reference, provider=self.provider,
            key=KEY, root=self.root, cloud_root="/library", origin=self.origin,
            route="d", extensions=[".iso"], still_current=lambda: True,
            organizer=self.organizer("apply"))
        self.assertFalse(result.summary()["complete"])
        self.assertTrue(old.exists())

    def test_inbox_preserves_bt_name_and_existing_signed_reference(self):
        old = self.put(("Drive-115", *self.relative, "old.iso.strm"), self.value("disc1", iso=True))
        new_name = "阿凡达.水之道.Avatar.The.Way.of.Water.2022.2160p-[SGNB.次国].iso"
        path, status = smart.write_managed(self.root, self.provider, KEY, "d", self.relative,
            self.item(new_name), self.value("disc1", iso=True), current=lambda: True,
            recognize=lambda rel, name: self.movie, cloud_root="/library", preserve_source_name=True)
        self.assertEqual(path, self.root.joinpath("Drive-115", *self.relative, new_name + ".strm"))
        self.assertFalse(old.exists())
        self.assertEqual(path.read_text(), self.value("disc1", iso=True))
        self.assertEqual(list(self.root.rglob("*.strm")), [path])

    def test_transfer_reuses_normalized_identity(self):
        value = self.value("disc1", iso=True)
        path, status = smart.write_managed(self.root, self.provider, KEY, "d", self.relative,
            self.item(), value, current=lambda: True, recognize=lambda rel, name: self.movie)
        self.assertEqual(status, "created")
        again, status = smart.write_managed(self.root, self.provider, KEY, "d", self.relative,
            self.item(), value, current=lambda: True)
        self.assertEqual(status, "unchanged")
        self.assertEqual(path, again)
        self.assertEqual(len(list(self.root.rglob("*.strm"))), 1)


    def test_duplicate_reference_is_indexed_without_deleting(self):
        value = self.value("disc1", iso=True)
        canonical = self.put(("Drive-115", *self.relative, smart.output_name(self.original)), value)
        other = self.put(("Drive-115", "old", "old.iso.strm"), value)
        org = self.organizer("normal", recognize=False)
        org.add(self.relative, self.item(), value)
        result, meta = scan.ScanResult(), {}
        org.finish(result, lambda: True, record_metadata=meta.__setitem__)
        self.assertEqual(result.conflicts, 1)
        self.assertFalse(result.summary()["complete"])
        self.assertTrue(result.inventory_complete)
        self.assertEqual(result.indexed_conflicts, 1)
        self.assertEqual(result.inventory_count, 1)
        self.assertEqual(self.root.joinpath(*org.inventory[0][2]), canonical)
        self.assertEqual(result.conflict_details[0]["reason"], "duplicate_reference")
        self.assertTrue(result.conflict_details[0]["indexed"])
        self.assertNotIn(value, str(result.conflict_details))
        self.assertTrue(other.exists() and canonical.exists())
        self.assertIn(value, meta)

    def test_occupied_unverified_target_blocks_inventory(self):
        path = self.put(("Drive-115", *self.relative, smart.output_name(self.original)),
                        "http://invalid.example/unsigned")
        org = self.organizer("normal", recognize=False)
        org.add(self.relative, self.item(), self.value("disc1", iso=True))
        result = scan.ScanResult()
        org.finish(result, lambda: True)
        self.assertEqual(result.conflicts, 1)
        self.assertFalse(result.inventory_complete)
        self.assertEqual(result.inventory_count, 0)
        self.assertEqual(result.conflict_details[0]["reason"], "target_occupied")
        self.assertFalse(result.conflict_details[0]["indexed"])
        self.assertEqual(path.read_text(), "http://invalid.example/unsigned")

    def test_sidecar_conflict_still_indexes_verified_media(self):
        old = self.put(("Drive-115", *self.relative, "water.iso.strm"), self.value("disc1", iso=True))
        old.with_name("water.nfo").write_text("old")
        dest = self.root.joinpath("Drive-115", *smart.smart_path(self.relative, self.original, self.movie))
        dest.parent.mkdir(parents=True)
        companion = dest.with_name(smart.media_stem(dest.name) + ".nfo")
        companion.write_text("different")
        result, _ = self.execute("apply", [(self.relative, self.item(), self.value("disc1", iso=True))])
        self.assertEqual(result.conflicts, 1)
        self.assertTrue(result.inventory_complete)
        self.assertEqual(result.indexed_conflicts, 1)
        self.assertEqual(result.conflict_details[0]["reason"], "sidecar_occupied")
        self.assertTrue(old.exists())
        self.assertFalse(dest.exists())
        self.assertEqual(companion.read_text(), "different")

    def test_partial_or_preview_never_confirms_inventory(self):
        org = self.organizer("preview", recognize=False)
        org.add(self.relative, self.item(), self.value("disc1", iso=True))
        result = scan.ScanResult()
        org.finish(result, lambda: True)
        self.assertFalse(result.inventory_complete)
        org = self.organizer("normal", recognize=False)
        org.add(self.relative, self.item(), self.value("disc1", iso=True))
        result = scan.ScanResult()
        org.finish(result, lambda: False)
        self.assertFalse(result.inventory_complete)

if __name__ == "__main__":
    unittest.main()
