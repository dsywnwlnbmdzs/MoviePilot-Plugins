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
