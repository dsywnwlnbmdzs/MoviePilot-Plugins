from pathlib import Path
from types import SimpleNamespace as NS
import pytest
from isolated_package import load_module
account = load_module("utils.account_strm")
scan = load_module("utils.scoped_scan")
binding, account_root, resolve_path, ScopeError = account.binding, account.account_root, account.resolve_path, account.ScopeError
scan_account, write_new = scan.scan_account, scan.write_new


KEY = b"x" * 32


def item(name, id, is_dir=False):
    return NS(name=name, id=id, is_directory=is_dir)


class Reader:
    def __init__(self, listings):
        self.listings = listings
        self.refreshed = False
    def refresh_directories(self):
        self.refreshed = True
    def resolve_directory(self, path, create):
        assert path == "/media" and create is False
        return NS(checked=True, directory_id="root")
    def list_directory(self, id):
        return self.listings[id]


def listing(*files, checked=True):
    return NS(checked=checked, files=files)


def run(root, listings, drive="115", account="100", alive=lambda: True, **kwargs):
    provider = NS(key=drive, playback_binding=binding(KEY, drive, account))
    reader = Reader(listings)
    reference = NS(proxy_identifier="pickcode" if drive == "115" else "file_id")
    reference.reference_values = lambda file: {reference.proxy_identifier: file.id}
    args = dict(reader=reader, reference=reference, provider=provider, key=KEY, root=root,
                cloud_root="/media", origin="http://moviepilot:9527", route="d",
                extensions=[".mkv", ".mp4", ".iso"], still_current=alive)
    args.update(kwargs)
    return scan_account(**args), provider, reader


def test_two_drives_and_incremental_writes(tmp_path):
    tree = {"root": listing(item("Movies", "m", True), item("Anime", "a", True)),
            "m": listing(item("Movie.mkv", "id1"), item("ignored.nfo", "z")),
            "a": listing(item("S01E01.mp4", "id2"))}
    for drive in ("115", "quark"):
        result, provider, reader = run(tmp_path, tree, drive=drive)
        assert result.created == 2 and result.summary()["complete"] and reader.refreshed
        output = account_root(tmp_path, drive, provider.playback_binding) / "Movies/Movie.strm"
        before = output.stat().st_mtime_ns
        path = output.read_text().removeprefix("http://moviepilot:9527")
        assert resolve_path(KEY, "d", path, {drive: provider}) == (provider, "id1")
        result, _, _ = run(tmp_path, tree, drive=drive)
        assert result.unchanged == 2 and result.created == 0
        assert output.stat().st_mtime_ns == before
        tree["m"] = listing(item("Movie.mkv", "id1"), item("Second.iso", "id3"))
        result, _, _ = run(tmp_path, tree, drive=drive)
        assert result.created == 1 and result.unchanged == 2
        tree["m"] = listing(item("Movie.mkv", "id1"), item("ignored.nfo", "z"))
    assert len(list(tmp_path.rglob("*.strm"))) == 6


def test_conflict_preserves_existing_and_no_delete(tmp_path):
    result, provider, _ = run(tmp_path, {"root": listing(item("A.mkv", "one"), item("B.mp4", "two"))})
    assert result.created == 2
    root = account_root(tmp_path, "115", provider.playback_binding)
    original = (root / "A.strm").read_bytes()
    result, _, _ = run(tmp_path, {"root": listing(item("A.mp4", "three"))})
    assert result.conflicts == 1 and not result.summary()["complete"]
    assert (root / "A.strm").read_bytes() == original and (root / "B.strm").exists()


def test_partial_read_is_not_empty_library(tmp_path):
    result, _, _ = run(tmp_path, {"root": listing(item("Bad", "bad", True), item("Good.mkv", "ok")), "bad": listing(checked=False)})
    assert result.created == 1 and result.read_failed == 1 and not result.summary()["complete"]


def test_no_symlinks_or_traversal(tmp_path):
    outside = tmp_path / "outside"; outside.mkdir()
    root = tmp_path / "root"; root.mkdir()
    (root / "bad").symlink_to(outside, target_is_directory=True)
    with pytest.raises(OSError):
        write_new(root, ("bad",), "A.strm", "value")
    with pytest.raises(ScopeError):
        write_new(root, ("..",), "A.strm", "value")
    (root / "B.strm").symlink_to(outside / "B.strm")
    assert write_new(root, (), "B.strm", "value") == "conflicts"
    assert not list(outside.iterdir())


def test_revoked_during_scan(tmp_path):
    calls = iter((True, True, False))
    result, _, _ = run(tmp_path, {"root": listing(item("A.mkv", "one"))}, alive=lambda: next(calls, False))
    assert result.cancelled and result.created == 0 and not list(tmp_path.rglob("*.strm"))


def test_limit_and_cycle(tmp_path):
    result, _, _ = run(tmp_path, {"root": listing(item("A.mkv", "one"), item("B.mp4", "two"))}, max_entries=1)
    assert result.limited and result.created == 1
    result, _, _ = run(tmp_path, {"root": listing(item("Loop", "root", True))})
    assert result.invalid == 1 and result.directories == 1


def test_never_scan_cloud_root(tmp_path):
    with pytest.raises(ScopeError):
        run(tmp_path, {"root": listing()}, cloud_root="/")


def test_changed_account_keeps_existing_strm(tmp_path):
    tree = {"root": listing(item("Movie.mkv", "same-id"))}
    result, original, _ = run(tmp_path, tree, account="100")
    assert result.created == 1
    output = tmp_path / "Drive-115/Movie.strm"
    before = output.read_bytes()
    result, replacement, _ = run(tmp_path, tree, account="200")
    assert result.conflicts == 1 and result.created == 0
    assert output.read_bytes() == before
    with pytest.raises(ScopeError):
        resolve_path(KEY, "d", before.decode().removeprefix("http://moviepilot:9527"), {"115": replacement})
    assert list(tmp_path.rglob("*.strm")) == [output]


def test_metadata_recovers_existing_strm_and_does_not_replace_conflict(tmp_path):
    record = {}
    media = NS(name="Movie.mkv", id="one", is_directory=False, size=8_000_000_001)
    tree = {"root": listing(media)}
    result, _, _ = run(tmp_path, tree, record_metadata=record.__setitem__)
    assert result.created == 1 and list(record.values()) == [(media.name, media.size)]
    record.clear()
    result, _, _ = run(tmp_path, tree, record_metadata=record.__setitem__)
    assert result.unchanged == 1 and list(record.values()) == [(media.name, media.size)]
    record.clear()
    media.id = "different"
    result, _, _ = run(tmp_path, tree, record_metadata=record.__setitem__)
    assert result.conflicts == 1 and not record
