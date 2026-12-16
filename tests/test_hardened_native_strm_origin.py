"""Native playback origin migration; only same signed reference can be rewritten."""
import importlib.util
import sys
import tempfile
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "plugins.v2/cloudsubscribe/utils"
PACKAGE = "_scoped_origin_test"
package = types.ModuleType(PACKAGE)
package.__path__ = [str(ROOT)]
sys.modules[PACKAGE] = package

def load(name):
    spec = importlib.util.spec_from_file_location(f"{PACKAGE}.{name}", ROOT / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module

account = load("account_strm")
scan = load("scoped_scan")


class OriginTests(unittest.TestCase):
    def test_client_address_independent_of_listener(self):
        for raw, expected in [
            ("http://media.example", "http://media.example:9527"),
            ("https://media.example", "https://media.example"),
            ("https://media.example:8443", "https://media.example:8443"),
            ("http://media.example:8080", "http://media.example:8080"),
        ]:
            self.assertEqual(account.playback_origin(raw, 9527), expected)

    def test_reject_malformed_origin(self):
        for raw in ("", "file:///tmp/a", "http://user:pass@media.example",
                    "https://media.example/path", "https://media.example?x=1",
                    "https://media.example#frag", "https://media.example:0"):
            with self.subTest(raw=raw), self.assertRaises(account.ScopeError):
                account.playback_origin(raw)

    def test_migrate_only_identical_signed_path(self):
        key = b"x" * 32
        tag = account.binding(key, "115", "42")
        path = account.sign_path(key, "d", "115", tag, "abc123")
        old = "http://moviepilot:9527" + path
        new = "https://media.example" + path
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            filename = "movie.strm"
            self.assertEqual(scan.write_new(root, (), filename, old), "created")
            self.assertEqual(scan.write_new(root, (), filename, new), "conflicts")
            self.assertEqual(scan.write_new(root, (), filename, new, update_origin=True), "updated")
            self.assertEqual((root / filename).read_text(), new)
            self.assertEqual(scan.write_new(root, (), filename, new, update_origin=True), "unchanged")
            other = "https://media.example" + account.sign_path(key, "d", "115", tag, "other")
            self.assertEqual(scan.write_new(root, (), filename, other, update_origin=True), "conflicts")
            self.assertEqual((root / filename).read_text(), new)

    def test_iso_alias_retains_signature_and_account(self):
        key = b"x" * 32
        tag = account.binding(key, "115", "42")
        provider = types.SimpleNamespace(playback_binding=tag)
        registry = {"115": provider}
        path = account.sign_path(key, "d", "115", tag, "abc123")
        iso = account.sign_path(key, "d", "115", tag, "abc123", iso=True)
        self.assertEqual(iso, path + ".iso")
        self.assertEqual(account.resolve_path(key, "d", iso, registry), (provider, "abc123"))
        self.assertEqual(account.resolve_path(key, "d", path, registry), (provider, "abc123"))
        for bad in (iso + ".iso", path + ".mkv", iso.replace("abc123", "other"),
                    iso.replace(tag, "0" * 32)):
            with self.subTest(bad=bad), self.assertRaises(account.ScopeError):
                account.resolve_path(key, "d", bad, registry)

    def test_iso_migration_does_not_duplicate_or_overwrite(self):
        key = b"x" * 32
        tag = account.binding(key, "115", "42")
        old = "http://moviepilot:9527" + account.sign_path(key, "d", "115", tag, "abc123")
        new = old + ".iso"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertEqual(scan.write_new(root, (), "movie.strm", old), "created")
            self.assertEqual(scan.write_new(root, (), "movie.iso.strm", new,
                update_origin=True, legacy_name="movie.strm"), "updated")
            self.assertFalse((root / "movie.strm").exists())
            self.assertEqual(scan.write_new(root, (), "movie.iso.strm", new,
                update_origin=True, legacy_name="movie.strm"), "unchanged")
            self.assertEqual((root / "movie.iso.strm").read_text(), new)
            self.assertEqual(scan.write_new(root, (), "movie.iso.strm", old,
                update_origin=True), "conflicts")

    def test_iso_scan_migration_for_each_drive(self):
        for drive in ("115", "quark"):
            for suffix in ("", ".iso"):
                with self.subTest(drive=drive, suffix=suffix), tempfile.TemporaryDirectory() as directory:
                    key = b"x" * 32
                    tag = account.binding(key, drive, "42")
                    provider = types.SimpleNamespace(key=drive, playback_binding=tag)
                    reader = types.SimpleNamespace(
                        refresh_directories=lambda: None,
                        resolve_directory=lambda path, create=False: types.SimpleNamespace(checked=True, directory_id="root"),
                        list_directory=lambda directory_id: types.SimpleNamespace(checked=True, files=[
                            types.SimpleNamespace(name="disc.iso", is_directory=False, id="abc123", size=87341596672),
                            types.SimpleNamespace(name="video.mkv", is_directory=False, id="def456", size=1024),
                        ]),
                    )
                    reference = types.SimpleNamespace(proxy_identifier="pickcode",
                        reference_values=lambda item: {"pickcode": item.id})
                    origin = "http://moviepilot:9527"
                    old = origin + account.sign_path(key, "d", drive, tag, "abc123")
                    root = Path(directory)
                    account_dir = root / account.DRIVE_NAMES[drive]
                    account_dir.mkdir()
                    legacy = account_dir / "disc.strm"
                    canonical = account_dir / "disc.iso.strm"
                    legacy.write_text(old + suffix)
                    observations = {}
                    kwargs = dict(reader=reader, reference=reference, provider=provider, key=key,
                        root=root, cloud_root="/movies", origin=origin, route="d",
                        extensions=[".iso", ".mkv"], still_current=lambda: True,
                        record_metadata=observations.__setitem__)
                    result = scan.scan_account(**kwargs)
                    self.assertEqual((result.updated, result.created, result.conflicts), (1, 1, 0))
                    self.assertFalse(legacy.exists())
                    self.assertEqual(canonical.read_text(), old + ".iso")
                    self.assertTrue((account_dir / "video.strm").exists())
                    self.assertEqual(observations[old + ".iso"], ("disc.iso", 87341596672))
                    self.assertEqual(scan.scan_account(**kwargs).unchanged, 2)
                    legacy.write_text(old)
                    self.assertEqual(scan.scan_account(**kwargs).conflicts, 1)
                    self.assertEqual(legacy.read_text(), old)
                    self.assertEqual(canonical.read_text(), old + ".iso")

    def test_iso_migration_does_not_replace_other_files(self):
        key = b"x" * 32
        tag = account.binding(key, "115", "42")
        old = "http://moviepilot:9527" + account.sign_path(key, "d", "115", tag, "disc")
        other = "http://moviepilot:9527" + account.sign_path(key, "d", "115", tag, "other")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            legacy = root / "disc.strm"
            canonical = root / "disc.iso.strm"
            legacy.write_text(old)
            canonical.write_text(other)
            self.assertEqual(scan.write_new(root, (), canonical.name, old + ".iso",
                update_origin=True, legacy_name=legacy.name), "conflicts")
            self.assertEqual(legacy.read_text(), old)
            self.assertEqual(canonical.read_text(), other)
            canonical.unlink()
            legacy.write_text(other)
            self.assertEqual(scan.write_new(root, (), canonical.name, old + ".iso",
                update_origin=True, legacy_name=legacy.name), "created")
            self.assertEqual(legacy.read_text(), other)
            self.assertEqual(canonical.read_text(), old + ".iso")

    def test_do_not_overwrite_symlink(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "target").write_text("keep")
            (root / "media.strm").symlink_to(root / "target")
            key = b"x" * 32
            value = "https://media.example" + account.sign_path(
                key, "d", "115", account.binding(key, "115", "42"), "abc")
            self.assertEqual(scan.write_new(root, (), "media.strm", value, update_origin=True), "conflicts")
            self.assertEqual((root / "target").read_text(), "keep")


if __name__ == "__main__":
    unittest.main()
