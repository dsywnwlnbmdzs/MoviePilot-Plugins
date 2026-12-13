import asyncio
import json
from pathlib import Path
from threading import Event, Lock, RLock
from types import SimpleNamespace as Obj

import pytest
from isolated_package import load_module

mod = load_module("utils.scoped_delete")
links = load_module("utils.account_strm")
api = load_module("core.api.emby_delete")


class Cloud:
    def __init__(self, drive):
        self.drive = drive
        self.uid = "account1"
        self.calls = []
        self.checked = True
        self.result = True
        self.remove = True
        self.proxy_identifier = "pickcode" if drive == "115" else "file_id"
        self.file = Obj(id="123456" if drive == "115" else "quark-file", name="Example.mkv", is_directory=False)
        self.items = [self.file, Obj(id="unrelated", name="Example.mp4", is_directory=False)]
        self.on_delete = lambda: None

    def require(self, capability):
        return self

    def get_playback_account_id(self):
        return self.uid

    def refresh_directories(self):
        self.calls.append(("refresh",))

    def resolve_directory(self, path, create=False):
        self.calls.append(("resolve", path, create))
        return Obj(checked=self.checked, directory_id="parent")

    def list_directory(self, directory_id):
        return Obj(checked=self.checked, files=self.items)

    def reference_values(self, item):
        return {self.proxy_identifier: "PC123" if self.drive == "115" and item is self.file else item.id}

    def delete_files(self, ids):
        self.calls.append(("delete", ids))
        self.on_delete()
        if self.result and self.remove:
            self.items = [entry for entry in self.items if entry.id not in ids]
        return set(ids) if self.result else set()


@pytest.fixture(params=["115", "quark"])
def fixture(tmp_path, monkeypatch, request):
    monkeypatch.setenv("CS_SCOPED_STRM", "1")
    drive = request.param
    cloud = Cloud(drive)
    cloud.key = drive
    key = b"x" * 32
    cloud.playback_binding = links.binding(key, drive, cloud.uid)
    registry = {drive: cloud, "quark" if drive == "115" else "115": Cloud("quark" if drive == "115" else "115")}
    root = tmp_path / "strm"
    p = root / links.DRIVE_NAMES[drive] / "Movies" / "Example.strm"
    p.parent.mkdir(parents=True)
    content = "http://moviepilot:9527" + links.sign_path(key, "d", drive, cloud.playback_binding,
                                                      cloud.reference_values(cloud.file)[cloud.proxy_identifier])
    p.write_text(content)
    history = []
    manager = Obj(registry=registry, _registration_lock=RLock())
    owner = Obj(_enabled=True, _platform_media_sync_enabled=True, _platform_delete_linkage_enabled=True,
                _scoped_scan_lock=Lock(), _drive_manager=manager, _cloud_drive_registry=registry,
                _applied_config={"local_resource_path": str(root), mod.ROOT_KEYS[drive]: "/Library"},
                _scoped_strm_key=key, _stop_event=Event(), get_data_path=lambda: tmp_path,
                _sync_handler=Obj(remove_scoped_recycled_history=lambda *args: history.append(args) or 1))
    return Obj(cloud=cloud, owner=owner, root=root, path=p, content=content, history=history, drive=drive)


def recycle(f):
    return mod.recycle_one(f.owner, f.root, "http://moviepilot:9527", "d", str(f.path), f.content)


def deleted(f):
    return [c for c in f.cloud.calls if c[0] == "delete"]


def test_exact_single_file_recycle(fixture):
    f = fixture
    assert recycle(f) == {"recycled": 1, "strm_deleted": 1, "history_deleted": 1}
    assert not f.path.exists()
    journal = Path(f.owner.get_data_path()) / "scoped-delete.jsonl"
    assert journal.stat().st_mode & 0o777 == 0o600
    assert [json.loads(line)["phase"] for line in journal.read_text().splitlines()] == ["prepared", "cloud_confirmed", "complete"]
    assert f.content not in journal.read_text() and str(f.path) not in journal.read_text()
    assert deleted(f) == [("delete", [f.cloud.file.id])]
    assert ("resolve", "/Library/Movies", False) in f.cloud.calls
    assert f.history == [(f.drive, f.cloud.playback_binding, f.cloud.file.id, "/Library/Movies", "Example.mkv")]
    with pytest.raises(mod.DeleteRejected):
        recycle(f)
    assert len(deleted(f)) == 1


@pytest.mark.parametrize("fault", ["disabled", "busy", "changed_account", "old_binding", "bad_signature",
                                  "symlink", "outside", "wrong_drive", "listing_failed", "missing", "duplicate",
                                  "directory", "root", "cloud_failure"])
def test_fail_closed(fixture, fault, tmp_path):
    f = fixture
    if fault == "disabled":
        f.owner._platform_delete_linkage_enabled = False
    elif fault == "busy":
        f.owner._scoped_scan_lock.acquire()
    elif fault == "changed_account":
        f.cloud.uid = "account2"
    elif fault == "old_binding":
        f.cloud.playback_binding = links.binding(f.owner._scoped_strm_key, f.drive, "account2")
    elif fault == "bad_signature":
        f.content = f.content[:-1] + ("1" if f.content[-1] == "0" else "0")
        f.path.write_text(f.content)
    elif fault == "symlink":
        real = tmp_path / "other.strm"
        real.write_text(f.content)
        f.path.unlink()
        f.path.symlink_to(real)
    elif fault == "outside":
        f.path = tmp_path / "outside.strm"
        f.path.write_text(f.content)
    elif fault == "wrong_drive":
        f.path = f.root / "OtherDrive" / "Example.strm"
        f.path.parent.mkdir()
        f.path.write_text(f.content)
    elif fault == "listing_failed":
        f.cloud.checked = False
    elif fault == "missing":
        f.cloud.items = [f.cloud.items[1]]
    elif fault == "duplicate":
        f.cloud.items.append(f.cloud.file)
    elif fault == "directory":
        f.cloud.file.is_directory = True
    elif fault == "root":
        f.owner._applied_config[mod.ROOT_KEYS[f.drive]] = "/"
    elif fault == "cloud_failure":
        f.cloud.result = False
    with pytest.raises(mod.DeleteRejected):
        recycle(f)
    assert f.path.exists()
    assert f.history == []
    assert len(deleted(f)) == (1 if fault == "cloud_failure" else 0)


def test_replaced_strm_after_cloud_delete_not_unlinked(fixture):
    f = fixture
    f.cloud.on_delete = lambda: f.path.write_text("replacement")
    with pytest.raises(mod.DeleteIncomplete):
        recycle(f)
    assert f.path.read_text() == "replacement"
    assert not f.history


def test_history_exact_account_match(fixture):
    f = fixture
    record = {"scoped_target_drive": f.drive, "scoped_account_binding": f.cloud.playback_binding,
              "file_id": f.cloud.file.id, "cloud_dir": "/Library/Movies", "file_name": "Example.mkv", "status": "\u6210\u529f"}
    args = (f.drive, f.cloud.playback_binding, f.cloud.file.id, "/Library/Movies", "Example.mkv")
    assert mod.history_matches(record, *args)
    for field in record:
        assert not mod.history_matches({**record, field: "different"}, *args)
    assert not mod.history_matches({**record, "finalize_key": "pending"}, *args)


def test_routes():
    assert api.delete_route("DELETE", "/emby/Items/123") == "123"
    assert api.delete_route("POST", "/Items/123/Delete") == "123"
    assert api.delete_route("DELETE", "/Items") == ""
    assert api.delete_route("POST", "/Items/Delete") == ""
    assert api.delete_route("POST", "/Items/Delete", ["123"]) == "123"
    assert api.delete_route("DELETE", "/Items", ["123"]) == "123"
    assert api.delete_route("POST", "/Items/Delete", ["123,456"]) == ""
    assert api.delete_route("DELETE", "/Items", ["123", "456"]) == ""
    assert api.delete_route("POST", "/Items/123") is None
    assert api.delete_route("GET", "/Items/123/DeleteInfo") is None
    assert api.delete_route("DELETE", "/Items/123/Images/Primary") is None


@pytest.mark.parametrize("fault", [None, "no_token", "no_admin", "no_permission", "two_admins", "folder", "multi_source", "batch", "cannot_delete", "bad_scope"])
def test_gateway_authorization(fixture, fault):
    f = fixture
    policy = {"IsAdministrator": True, "IsDisabled": False, "EnableContentDeletion": True, "EnableAllFolders": True}
    users = [{"Id": "admin", "Policy": policy}]
    info = {"Id": "123", "CanDelete": fault != "cannot_delete", "Type": "Movie", "MediaType": "Video", "Path": str(f.path), "MediaSources": [{"Path": f.content}]}
    if fault == "no_permission":
        policy["EnableContentDeletion"] = False
    if fault == "two_admins":
        users.append({"Id": "other", "Policy": policy.copy()})
    if fault == "folder":
        info["IsFolder"] = True
    if fault == "multi_source":
        info["MediaSources"].append({"Path": f.content})

    async def get_json(client, path, req, auth, extra):
        if path == "/Users/Query":
            return None if fault == "no_admin" else {"Items": users, "TotalRecordCount": len(users)}
        if path == "/Items/123/DeleteInfo":
            return {"Paths": [] if fault == "bad_scope" else [str(f.path)]}
        assert path == "/Users/admin/Items/123"
        return info

    class Client:
        async def post(self, url, **kwargs):
            assert url == "http://emby:8096/Library/Refresh"
            return Obj(status_code=204)

    gw = Obj(delete_owner=f.owner, root=f.root, strm_origin="http://moviepilot:9527", route="d",
             emby="http://emby:8096", get_json=get_json, local_url=lambda v: v,
             auth_headers=lambda req: [])
    result = asyncio.run(api.handle_delete(gw, Client(), Obj(), "" if fault == "batch" else "123",
                                         lambda req: (None if fault == "no_token" else b"digest", []),
                                         lambda root, p: Path(p).read_text()))
    if fault is None:
        assert result.status_code == 204
        assert not f.path.exists()
    else:
        assert result.status_code >= 400 and f.path.exists() and not deleted(f)


@pytest.mark.parametrize("fault", ["still_present", "unchecked_after", "account_changed_after"])
def test_post_delete_verification_preserves_local(fixture, fault):
    f = fixture
    if fault == "still_present":
        f.cloud.remove = False
    elif fault == "unchecked_after":
        f.cloud.on_delete = lambda: setattr(f.cloud, "checked", False)
    else:
        f.cloud.on_delete = lambda: setattr(f.cloud, "uid", "different")
    with pytest.raises((mod.DeleteRejected, mod.DeleteIncomplete)):
        recycle(f)
    assert f.path.read_text() == f.content
    assert not f.history
    journal = Path(f.owner.get_data_path()) / "scoped-delete.jsonl"
    assert json.loads(journal.read_text().splitlines()[-1])["phase"] == "needs_review"


def test_unsafe_audit_blocks_mutation(fixture):
    f = fixture
    journal = Path(f.owner.get_data_path()) / "scoped-delete.jsonl"
    journal.symlink_to(f.path)
    with pytest.raises(mod.DeleteRejected):
        recycle(f)
    assert not deleted(f)
    assert f.path.read_text() == f.content
