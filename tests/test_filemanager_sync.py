"""Offline MP file manager events with real signed files, SQLite and scoped service."""
import importlib
import sqlite3
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace as NS
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1] / "plugins.v2/cloudsubscribe"
PKG = "_filemanager_test"


def service(case):
    modules = {}
    for path in ("", "utils", "drive", "drive/p115", "core", "core/api", "core/services"):
        name = PKG + ("." + path.replace("/", ".") if path else "")
        modules[name] = ModuleType(name)
        modules[name].__path__ = [str(ROOT / path)]
    modules["app.log"] = NS(logger=Mock())
    modules[PKG + ".core.services.runtime"] = NS(sync_lock=threading.Lock())
    modules[PKG + ".core.services.inbox"] = NS(refresh_scanned_emby=Mock(return_value="requested"))
    env = patch.dict(sys.modules, modules)
    env.start()
    case.addCleanup(env.stop)
    return importlib.import_module(PKG + ".core.services.filemanager")


class FileManagerTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.api = service(self)
        self.api.enabled = lambda: True
        self.api.storage_account = Mock(return_value="42")
        self.config = dict(strm_filemanager_sync_enabled=True, strm_proxy_enabled=True,
                           strm_generate_enabled=True, scoped_strm_cleanup_enabled=True,
                           p115_media_path="/媒体", local_resource_path=str(self.root),
                           strm_base_url="http://fixture:9527", strm_proxy_route="d")
        self.folder = "/媒体/动漫/新番"
        self.items = [self.item("1", "新.S01E01.mkv"), self.item("2", "第二集.iso")]
        self.reader = NS(refresh_directories=Mock(), resolve_directory=Mock(return_value=NS(
            checked=True, directory_id="9")), list_directory=Mock(side_effect=lambda _: NS(
                checked=True, files=self.items)))
        reference = NS(proxy_identifier="pickcode", reference_values=lambda item: {"pickcode": "pc" + item.id})
        key = b"k" * 32
        provider = NS(key="115", playback_binding=self.api.binding(key, "115", "42"),
                      require=lambda cap: self.reader if cap == self.api.CloudDriveCapability.DIRECTORY_READ
                      else reference)
        self.owner = NS(save_data=Mock(), _applied_config=self.config, _enabled=True, _stop_event=threading.Event(),
                        _scoped_strm_key=key, _strm_proxy_server=NS(running=True),
                        _scoped_scan_lock=threading.Lock(), _cloud_drive_registry={"115": provider},
                        get_data_path=lambda: self.root,
                        _sync_operation_executor=NS(submit=lambda fn, *args: fn(*args)))
        self.local = self.root / "Drive-115/动漫/新番"
        self.first = self.local / "新.S01E01.strm"
        self.second = self.local / "第二集.iso.strm"

    @staticmethod
    def item(fid, name):
        return NS(name=name, id=fid, size=123, is_directory=False)

    def event(self, path, fid="1", name="", folder=False):
        row = dict(path=path, type="dir" if folder else "file", fileid=fid, storage="mp")
        if name:
            row["new_name"] = name
        return dict(items=[row], storage="mp", provider="u115",
                    operation="rename" if name else "delete", observations={})

    def send(self, event, before=False):
        self.api.receive(self.owner, event, before=before)

    def seed(self):
        self.send(self.event("/媒体/动漫/旧番/", "9", "新番", True))
        self.assertTrue(self.first.exists() and self.second.exists(), self.api.logger.mock_calls)
        self.api.refresh_scanned_emby.reset_mock()

    def counts(self):
        with sqlite3.connect(self.root / "strm-media-names.sqlite3") as db:
            return tuple(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                         for table in ("names", "cs_episode_inventory", "cs_episode_alias"))

    def test_operation_log_is_current_archived_and_translated(self):
        logs = importlib.import_module(PKG + ".utils.scan_lifecycle")
        self.seed()
        self.items[0].name = "八仙.2026.2160p.mkv"
        self.send(self.event(self.folder + "/新.S01E01.mkv", name=self.items[0].name))
        status = self.owner._scoped_scan_runtime
        self.owner.save_data.assert_called_with("scoped_strm_last_scan", status)
        self.assertEqual(status["mode"], "rename")
        self.assertEqual(status["status"], "complete")
        page = logs.log_page(self.root, "scan", status["log_id"])
        self.assertEqual(page["events"], list(status["events"]))
        for label in ("八仙.2026.2160p.strm", "媒体名称索引已更新", "集数索引已更新", "已请求刷新"):
            self.assertIn(label, str(page))
        self.assertNotIn("requested", str(page))
        self.assertIn("STRM 改名或更新 1", str(self.api.logger.info.call_args_list))
        old = logs.ScanLog(self.root, "normal")
        old.append({"text": "MP 文件管理 · 改名"})
        old.close()
        self.assertEqual({row["mode"] for row in logs.log_history(self.root, "scan")}, {"rename"})
        self.assertEqual(logs.log_history(self.root, "naming"), [])

    def test_failed_lookup_and_account_mismatch_are_visible(self):
        change = self.event(self.folder + "/旧.mkv", fid="404", name="新.mkv")
        self.send(change)
        self.assertEqual(self.owner._scoped_scan_runtime["status"], "failed")
        self.api.storage_account.return_value = "77"
        self.send(change)
        self.assertEqual(self.owner._scoped_scan_runtime["status"], "partial")
        self.assertIn("账号不一致", str(self.owner._scoped_scan_runtime))

    def test_outside_disabled_and_root_do_not_touch_cloud_or_disk(self):
        for path in ("/媒体", "/媒体2/1.mkv", "/媒体/../其他/1.mkv", "/下载/1.mkv", "/媒体/1.nfo"):
            for new in ("", "new.nfo" if path.endswith("nfo") else "new.mkv"):
                self.send(self.event(path, name=new), before=not new)
                if not new:
                    self.send(self.event(path))
        self.config["strm_filemanager_sync_enabled"] = False
        self.send(self.event("/媒体/a.mkv", name="b.mkv"))
        self.api.storage_account.assert_not_called()
        self.api.refresh_scanned_emby.assert_not_called()
        self.assertFalse(list(self.root.iterdir()))

    def test_file_and_replay_no_duplicate_refresh(self):
        self.seed()
        self.items[0].name = "改.S01E03.mkv"
        event = self.event(self.folder + "/新.S01E01.mkv", name=self.items[0].name)
        self.send(event)
        self.send(event)
        self.assertFalse(self.first.exists())
        self.assertTrue((self.local / "改.S01E03.strm").is_file())
        self.assertTrue(self.second.exists())
        self.api.refresh_scanned_emby.assert_called_once_with(self.owner, True)
        self.assertEqual(self.counts()[:2], (2, 2))
        with sqlite3.connect(self.root / "strm-media-names.sqlite3") as db:
            rows = db.execute("SELECT episodes FROM cs_episode_inventory WHERE name LIKE '改%'").fetchall()
            self.assertEqual(rows, [("[3]",)])

    def test_recursive_rename_preserves_custom_name_and_one_listing(self):
        self.seed()
        self.second.rename(self.local / "自定义.iso.strm")
        self.reader.list_directory.reset_mock()
        self.items[0].name = "新版.mkv"
        event = self.event(self.folder + "/新.S01E01.mkv", name="新版.mkv")
        event["items"] += self.event(self.folder, "9", "新版目录", True)["items"]
        self.send(event)
        new = self.local.parent / "新版目录"
        self.assertTrue((new / "自定义.iso.strm").exists())
        self.assertTrue((new / "新版.strm").exists())
        self.assertFalse(self.local.exists())
        self.reader.list_directory.assert_called_once_with("9")
        self.api.refresh_scanned_emby.assert_called_once()

    def test_conflict_preserved(self):
        self.seed()
        dest = self.local / "占用.strm"
        dest.write_text("foreign")
        self.items[0].name = "占用.mkv"
        self.send(self.event(self.folder + "/新.S01E01.mkv", name="占用.mkv"))
        self.assertTrue(self.first.is_file())
        self.assertEqual(dest.read_text(), "foreign")
        self.api.refresh_scanned_emby.assert_not_called()

    def test_verified_file_delete_preserves_sidecar_and_unrelated_episode(self):
        self.seed()
        subtitle = self.first.with_suffix(".srt")
        subtitle.write_text("subtitle")
        event = self.event(self.folder + "/" + self.items[0].name)
        self.send(event, True)
        self.assertTrue(self.first.exists())
        self.items.pop(0)
        self.send(event)
        self.send(event)
        self.assertFalse(self.first.exists(), self.api.logger.mock_calls)
        self.assertTrue(subtitle.exists() and self.second.exists())
        self.api.refresh_scanned_emby.assert_called_once()
        self.assertEqual(self.counts()[:2], (1, 1))

    def test_directory_delete_uses_receipt_and_prunes_only_empty_below_category(self):
        self.seed()
        event = self.event(self.folder, "9", folder=True)
        self.send(event, True)
        self.items.clear()
        self.send(event)
        self.assertFalse(self.local.exists(), self.api.logger.mock_calls)
        self.assertTrue(self.local.parent.is_dir())
        self.api.refresh_scanned_emby.assert_called_once()
        self.assertEqual(self.counts(), (0, 0, 0))
        status = self.owner._scoped_scan_runtime
        self.assertEqual(status["mode"], "delete")
        self.assertIn("各移除 2 条", str(status["events"]))

    def test_ambiguous_or_unconfirmed_delete_never_unlinks(self):
        self.seed()
        for reason in ("missing", "account", "replaced", "failed", "index", "tamper"):
            with self.subTest(reason=reason):
                self.items = [self.item("1", "新.S01E01.mkv")]
                event = self.event(self.folder + "/" + self.items[0].name)
                if reason != "missing":
                    self.send(event, True)
                self.items.clear()
                if reason == "account":
                    self.api.storage_account.return_value = "88"
                if reason == "replaced":
                    self.items.append(self.item("3", "新.S01E01.mkv"))
                if reason == "failed":
                    self.reader.list_directory.side_effect = OSError
                if reason == "index":
                    with sqlite3.connect(self.root / "strm-media-names.sqlite3") as db:
                        db.execute("UPDATE names SET cloud_path='/other'")
                if reason == "tamper":
                    self.first.write_text("unmanaged")
                self.send(event)
                self.api.storage_account.return_value = "42"
                self.reader.list_directory.side_effect = lambda _: NS(checked=True, files=self.items)
                self.assertTrue(self.first.is_file())
                self.api.refresh_scanned_emby.assert_not_called()

    def test_wrong_fileid_and_account_never_create(self):
        event = self.event(self.folder + "/before.mkv", fid="7", name=self.items[0].name)
        self.send(event)
        self.api.storage_account.return_value = "88"
        event["items"][0]["fileid"] = "1"
        self.send(event)
        self.assertFalse(self.first.exists())
        self.api.refresh_scanned_emby.assert_not_called()


if __name__ == "__main__":
    unittest.main()
