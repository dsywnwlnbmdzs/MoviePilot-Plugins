from pathlib import Path
from types import SimpleNamespace
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "plugins.v2/cloudsubscribe/utils"))
import pytest
from account_strm import (
    ScopeError, identity, load_key, binding, sign_path, parse_path,
    resolve_path, account_root, validate_origin,
)


@pytest.fixture
def registry(tmp_path):
    key = load_key(tmp_path)
    p115 = SimpleNamespace(key="115", playback_binding=binding(key, "115", "12345"))
    quark = SimpleNamespace(key="quark", playback_binding=binding(key, "quark", "67890"))
    return key, {"115": p115, "quark": quark}


def test_same_account_and_key_survive_restart(tmp_path):
    key = load_key(tmp_path)
    assert key == load_key(tmp_path)
    assert len(key) == 32
    assert (tmp_path / "strm-signing.key").stat().st_mode & 0o777 == 0o600
    assert binding(key, "115", 12345) == binding(load_key(tmp_path), "115", "12345")
    assert binding(key, "115", "12345") != binding(key, "quark", "12345")


def test_drive_selection_never_uses_active(registry):
    key, providers = registry
    for drive, provider in providers.items():
        path = sign_path(key, "d", drive, provider.playback_binding, "same-file-id")
        selected, file_id = resolve_path(key, "d", path, providers)
        assert selected is provider and file_id == "same-file-id"
        assert "12345" not in path and "67890" not in path


def test_account_switch_and_disconnect(registry):
    key, providers = registry
    path = sign_path(key, "d", "115", providers["115"].playback_binding, "abc")
    providers["115"].playback_binding = binding(key, "115", "54321")
    with pytest.raises(ScopeError):
        resolve_path(key, "d", path, providers)
    del providers["115"]
    with pytest.raises(ScopeError):
        resolve_path(key, "d", path, providers)


@pytest.mark.parametrize("edit", [
    lambda p: p.replace("/115/", "/quark/"),
    lambda p: p.replace("/abc/", "/xyz/"),
    lambda p: p[:-1] + ("1" if p[-1] == "0" else "0"),
    lambda p: p + "?pickcode=other",
    lambda p: p.replace("/abc/", "/%61bc/"),
    lambda p: p.replace("/abc/", "/../"),
    lambda p: "/d/abc",
    lambda p: p.replace("/d/", "/other/"),
])
def test_tamper_denied(registry, edit):
    key, providers = registry
    path = sign_path(key, "d", "115", providers["115"].playback_binding, "abc")
    with pytest.raises(ScopeError):
        resolve_path(key, "d", edit(path), providers)


@pytest.mark.parametrize("values", [(None,), ("",), ("0",), (False,), ("one", "two"), ("../one",), ({"uid": "1"},)])
def test_identity_must_be_unambiguous(values):
    with pytest.raises(ScopeError):
        identity(*values)


def test_account_roots(registry, tmp_path):
    key, providers = registry
    root = tmp_path / "strm"
    a = account_root(root, "115", providers["115"].playback_binding)
    b = account_root(root, "quark", providers["quark"].playback_binding)
    assert a.parent.name == "Drive-115" and b.parent.name == "Drive-Quark"
    assert a != b
    assert a != account_root(root, "115", binding(key, "115", "54321"))
    root.mkdir(); (root / "Drive-115").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ScopeError):
        account_root(root, "115", providers["115"].playback_binding)


def test_key_permissions_and_no_replacement(tmp_path):
    key = load_key(tmp_path)
    p = tmp_path / "strm-signing.key"
    p.chmod(0o644)
    with pytest.raises(ScopeError):
        load_key(tmp_path)
    assert p.read_bytes() == key


@pytest.mark.parametrize("url", ["http://mp:8097", "http://mp:9527/path", "http://user@mp:9527", "http://mp:9527?x=1", "file:///data", "http://mp:9527#x"])
def test_origin_mismatch(url):
    with pytest.raises(ScopeError):
        validate_origin(url, 9527)


def test_valid_origin():
    assert validate_origin("http://moviepilot:9527/", 9527) == "http://moviepilot:9527"
