import sqlite3
from contextlib import closing

import pytest
from isolated_package import load_module

m = load_module("core.api.media_view")
ORIGIN = "http://moviepilot:9527"


def link(drive, ident="one"):
    return f"{ORIGIN}/d/v1/{drive}/" + "a" * 32 + f"/{ident}/" + "b" * 64


def rewrite(item, lookup, read_local=lambda _: None):
    return m.rewrite_metadata(item, origin=ORIGIN, route="d", read_local=read_local, lookup=lookup)


def test_migrate_existing_name_index(tmp_path):
    path = tmp_path / "strm-media-names.sqlite3"
    value = link("115")
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE names (ref TEXT PRIMARY KEY, name TEXT NOT NULL)")
        db.execute("INSERT INTO names VALUES (?,?)", (m._digest(value), "old.mkv"))
    path.chmod(0o600)
    with m.name_lookup(tmp_path, include_size=True) as get:
        assert get(value) == ("old.mkv", None)
    m.save_names(tmp_path, {value: ("original.mkv", 9_000_000_000)})
    with m.name_lookup(tmp_path) as get:
        assert get(value) == "original.mkv"
    with m.name_lookup(tmp_path, include_size=True) as get:
        assert get(value) == ("original.mkv", 9_000_000_000)
    assert value.encode() not in path.read_bytes()
    assert path.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("wrap", [lambda v: v, lambda v: {"Items": [v]}, lambda v: {"NowPlayingItem": v}])
def test_exact_sizes_per_version(wrap):
    a, b = link("115"), link("quark", "two")
    sizes = {a: ("One.mkv", 8_000_000_001), b: ("Two.mp4", 4_000_000_002)}
    item = {"Type": "Movie", "MediaSources": [
        {"Path": a, "Size": 123, "Container": "mkv", "MediaStreams": [{"Codec": "hevc"}]},
        {"Path": b, "Container": "mp4"},
        {"Path": "/native/movie.mp4", "Size": 555},
    ]}
    assert rewrite(wrap(item), sizes.get)
    assert [s["Size"] for s in item["MediaSources"]] == [8_000_000_001, 4_000_000_002, 555]
    assert "Size" not in item
    assert item["MediaSources"][0]["MediaStreams"] == [{"Codec": "hevc"}]
    assert item["MediaSources"][0]["Path"] == "Drive-115 - One.mkv"


@pytest.mark.parametrize("local", [False, True])
@pytest.mark.parametrize("sources", [False, True])
def test_single_media_item_size(local, sources):
    a = link("115")
    path = "/strm/Drive-115/One.strm" if local else a
    item = {"Type": "Episode", "Path": path, "Size": 140}
    if sources:
        item["MediaSources"] = [{"Path": path}]
    assert rewrite(item, lambda _: ("One.mp4", 123456789), lambda p: a if p == path else None)
    assert item["Size"] == 123456789
    if sources:
        assert item["MediaSources"][0]["Size"] == item["Size"]


@pytest.mark.parametrize("bad", [None, 0, -1, True, "1000", 1.5, 2**63])
def test_unknown_or_invalid_size_never_invented(tmp_path, bad):
    a = link("115")
    m.save_names(tmp_path, {a: ("One.mp4", bad)})
    with m.name_lookup(tmp_path, include_size=True) as get:
        assert get(a) == ("One.mp4", None)
        item = {"MediaSources": [{"Path": a}]}
        assert rewrite(item, get)
        assert "Size" not in item["MediaSources"][0]


def test_legacy_name_and_size_update(tmp_path):
    a = link("115")
    m.save_names(tmp_path, {a: "One.mp4"})
    m.save_names(tmp_path, {a: ("One.mp4", 200)})
    m.save_names(tmp_path, {a: ("One.mp4", 300)})
    with m.name_lookup(tmp_path, include_size=True) as get:
        assert get(a) == ("One.mp4", 300)
    m.save_names(tmp_path, {a: ("One.mp4", 0)})
    with m.name_lookup(tmp_path, include_size=True) as get:
        # A missing observation must not erase the last verified cloud size.
        assert get(a) == ("One.mp4", 300)
