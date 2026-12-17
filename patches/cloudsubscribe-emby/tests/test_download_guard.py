import sys
from pathlib import Path
from urllib.request import Request

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "plugins.v2/cloudsubscribe/utils"))
from download_guard import (
    DownloadPolicyError, GuardedDownloadSession, GuardedRedirect,
    enabled, safe_redirect_headers, validate_url, validate_if_enabled,
    configured_hosts,
)


@pytest.fixture(autouse=True)
def policy(monkeypatch):
    monkeypatch.setenv("MP_HARDENED", "1")
    monkeypatch.setenv("CS_DOWNLOAD_HOSTS", "drive.example.test,cdn.example.test")
    monkeypatch.delenv("CS_DOWNLOAD_HOSTS_115", raising=False)


@pytest.mark.parametrize("url", [
    "http://drive.example.test/a", "https://drive.example.test.evil.test/a",
    "https://drive.example.test@evil.test/a", "https://a:pass@drive.example.test/a",
    "https://127.0.0.1/a", "https://[::1]/a", "https://drive.example.test:444/a",
    "https://other.example.test/a", "https://drive.example.test/a#fragment",
    "https://drive.example.test./a", "https://drive.example.test/a\\b",
])
def test_reject_unapproved_url(url):
    with pytest.raises(DownloadPolicyError):
        validate_url(url)


def test_approved_and_provider_specific(monkeypatch):
    assert validate_url("https://a.cdn.example.test/a?sig=synthetic") == "a.cdn.example.test"
    monkeypatch.setenv("CS_DOWNLOAD_HOSTS_115", "drive.example.test")
    assert validate_url("https://drive.example.test/a", "115") == "drive.example.test"
    with pytest.raises(DownloadPolicyError):
        validate_url("https://cdn.example.test/a", "115")


def test_empty_allowlist_fails(monkeypatch):
    monkeypatch.setenv("CS_DOWNLOAD_HOSTS", "")
    monkeypatch.delenv("CS_EMBY_DOWNLOAD_HOSTS", raising=False)
    with pytest.raises(DownloadPolicyError):
        validate_url("https://drive.example.test/a")


def test_disabled_does_not_change_legacy(monkeypatch):
    monkeypatch.delenv("MP_HARDENED", raising=False)
    monkeypatch.delenv("CS_HARDENED_DOWNLOADS", raising=False)
    assert not enabled()
    assert validate_if_enabled("http://legacy.test/a") == "http://legacy.test/a"


def test_header_filter():
    hdr = {"Cookie": "secret", "Authorization": "secret", "X-API-Key": "secret",
           "Referer": "secret", "Range": "bytes=0-2", "Host": "other", "User-Agent": "test"}
    assert safe_redirect_headers(hdr, False) == {"Range": "bytes=0-2", "User-Agent": "test"}
    assert "Host" not in safe_redirect_headers(hdr, True)
    assert safe_redirect_headers(hdr, True)["Cookie"] == "secret"


def test_urllib_head_redirect():
    req = Request("https://drive.example.test/a", method="HEAD", headers={
        "Cookie": "secret", "Authorization": "secret", "X-Api-Key": "secret", "Range": "bytes=1-2",
    })
    result = GuardedRedirect().redirect_request(req, None, 302, "Found", {}, "https://cdn.example.test/a")
    assert result.get_method() == "HEAD"
    assert {k.lower(): v for k, v in result.header_items()} == {"range": "bytes=1-2"}
    with pytest.raises(DownloadPolicyError):
        GuardedRedirect().redirect_request(req, None, 302, "Found", {}, "http://cdn.example.test/a")


def test_requests_redirect_auth():
    session = GuardedDownloadSession()
    try:
        response = requests.Response()
        response.request = requests.Request("GET", "https://drive.example.test/a").prepare()
        prepared = requests.Request("GET", "https://cdn.example.test/a", headers={
            "Cookie": "secret", "Authorization": "secret", "X-API-Key": "secret", "Range": "bytes=1-2"
        }).prepare()
        session.rebuild_auth(prepared, response)
        assert dict(prepared.headers) == {"Range": "bytes=1-2"}
        assert not session.trust_env
        with pytest.raises(DownloadPolicyError):
            session.send(requests.Request("GET", "http://cdn.example.test/a").prepare())
    finally:
        session.close()


def test_builtin_domains_are_provider_specific(monkeypatch):
    for name in ("CS_DOWNLOAD_HOSTS", "CS_EMBY_DOWNLOAD_HOSTS", "CS_DOWNLOAD_HOSTS_115", "CS_DOWNLOAD_HOSTS_QUARK"):
        monkeypatch.delenv(name, raising=False)
    assert validate_url("https://dl.115cdn.net/file", "115") == "dl.115cdn.net"
    assert validate_url("https://dl-c-zb-u.drive.quark.cn/file", "quark") == "dl-c-zb-u.drive.quark.cn"
    assert validate_url("https://dl.115cdn.net/file") == "dl.115cdn.net"
    for url, drive in [("https://dl.115cdn.net/file", "quark"),
                       ("https://dl.drive.quark.cn/file", "115"),
                       ("https://drive.quark.cn.evil.test/file", "quark"),
                       ("https://evil.test/file", None)]:
        with pytest.raises(DownloadPolicyError):
            validate_url(url, drive)


def test_provider_override_is_visible_to_relay(monkeypatch):
    monkeypatch.delenv("CS_DOWNLOAD_HOSTS", raising=False)
    monkeypatch.delenv("CS_EMBY_DOWNLOAD_HOSTS", raising=False)
    monkeypatch.setenv("CS_DOWNLOAD_HOSTS_115", "cdn.example.test")
    assert "cdn.example.test" in configured_hosts()
    assert validate_url("https://cdn.example.test/file", "115") == "cdn.example.test"
    with pytest.raises(DownloadPolicyError):
        validate_url("https://dl.115cdn.net/file", "115")
