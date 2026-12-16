"""Regression: preserve explicit empty user agents in both 115 playback modes."""
import ast
import importlib.util
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
import requests

ROOT = Path(__file__).resolve().parents[1] / "plugins.v2/cloudsubscribe"
if not ROOT.is_dir():
    ROOT = Path(__file__).resolve().parent
    helper_path = ROOT / "strm_ua_helpers.py"
    native_path = ROOT / "native_open.py"
else:
    helper_path = ROOT / "core/api/strm_proxy.py"
    native_path = ROOT / "drive/p115/native_open.py"

# The module imports the MP application; exercise the exact pure policy
# functions without starting MP or using credentials.
tree = ast.parse(helper_path.read_text())
helpers = {"parse_qs": parse_qs, "urlsplit": urlsplit}
body = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in
        {"_p115_playback_user_agent", "_p115_needs_relay"}]
assert len(body) == 2
exec(compile(ast.Module(body=body, type_ignores=[]), str(helper_path), "exec"), helpers)
choose = helpers["_p115_playback_user_agent"]
needs_relay = helpers["_p115_needs_relay"]
spec = importlib.util.spec_from_file_location("native_open_test", native_path)
native = importlib.util.module_from_spec(spec)
spec.loader.exec_module(native)


@pytest.mark.parametrize("headers", [{}, {"User-Agent": ""}, {"user-agent": ""}])
def test_direct_only_does_not_substitute_default(headers):
    assert choose(headers, redirect_only=True) == ("", "")
    assert choose(headers) == ("", "CloudSubscribe/1.0")


@pytest.mark.parametrize("headers", [{"User-Agent":"bad\nheader"}, {"User-Agent":"a","user-agent":"b"}, {"User-Agent":"x"*1025}])
def test_invalid_ua_rejected(headers):
    with pytest.raises(ValueError):
        choose(headers, redirect_only=True)


@pytest.mark.parametrize("flag,headers,ua,expected", [
    ("0", {}, "", False), ("", {}, "", False),
    ("1", {"User-Agent":""}, "", False),
    ("1", {"User-Agent":"CloudSubscribe/1.0"}, "", True),
    ("1", {"User-Agent":"Player/1"}, "Player/1", False),
    ("1", {"User-Agent":"Other"}, "Player/1", True),
    ("3", {"User-Agent":"", "Cookie":"fixture"}, "", True),
    ("0", {"Authorization":"fixture"}, "", True),
])
def test_direct_requires_actual_headers(flag, headers, ua, expected):
    assert needs_relay("https://cdn.115.com/file?f="+flag, headers, ua, redirect_only=True) is expected


@pytest.mark.parametrize("flag,headers", [("3", {"User-Agent":""}), ("1", {}), ("1&f=0", {"User-Agent":""}), ("9", {})])
def test_unknown_or_missing_authorization_rejected(flag, headers):
    with pytest.raises(ValueError):
        needs_relay("https://cdn.115.com/file?f="+flag, headers, "", redirect_only=True)


def test_relay_with_no_ua_stays_relay():
    assert needs_relay("https://cdn.115.com/file?f=0", {}, "")


class FakeStorage:
    base_url = "https://proapi.115.com"
    access_token = "fixture-token"

    def __init__(self):
        self.calls = []

    def _request_api(self, method, path, result_key, **kwargs):
        self.calls.append((path, kwargs["headers"]))
        # requests merges an explicit empty header without injecting its UA.
        prepared = requests.Session().prepare_request(requests.Request(method, self.base_url+path, headers=kwargs["headers"]))
        assert prepared.headers["User-Agent"] == kwargs["headers"]["User-Agent"]
        if path.endswith("/info"):
            return {"user_id": 42}
        return {"99": {"pick_code":"abc123", "url":{"url":"https://cdn.115.com/file?u=42&f=1&c=0&t=2000"}}}


def test_openapi_empty_ua_and_cache_isolation():
    storage = FakeStorage()
    bridge = native.NativeOpenPlayback(lambda ref: storage, lambda: 1000)
    for ua in ("", "", "Player/1", ""):
        _, headers = bridge.resolve("storage", "42", "abc123", ua)
        assert headers == {"User-Agent": ua}
        assert not needs_relay("https://cdn.115.com/file?f=1", headers, ua, redirect_only=True)
    assert [h["User-Agent"] for p,h in storage.calls] == ["", "", "Player/1"]


@pytest.mark.parametrize("ua", [None, "bad\nheader", "x"*1025])
def test_openapi_invalid_ua_stops_before_network(ua):
    storage = FakeStorage()
    bridge = native.NativeOpenPlayback(lambda ref: storage, lambda: 1000)
    with pytest.raises(native.NativeOpenError):
        bridge.resolve("storage", "42", "abc123", ua)
    assert not storage.calls
