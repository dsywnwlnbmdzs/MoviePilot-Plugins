"""Opt-in HTTPS download and credential redirect guard.
This is URL-level policy, not DNS pinning or a host firewall.
"""
from __future__ import annotations

import ipaddress
import os
import re
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener, urlopen

import requests

_SAFE_REDIRECT = frozenset({"range", "if-range", "user-agent", "accept", "accept-encoding"})
_DROP_ALWAYS = frozenset({"host", "proxy-authorization", "proxy-connection"})


class DownloadPolicyError(ValueError):
    pass


def enabled():
    return os.getenv("MP_HARDENED", "") == "1" or os.getenv("CS_HARDENED_DOWNLOADS", "") == "1"


def _hostname(value):
    host = str(value or "").lower()
    if len(host) > 253 or not re.fullmatch(
        r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+", host
    ):
        raise DownloadPolicyError("Invalid download hostname")
    if host.endswith((".local", ".localhost", ".internal", ".lan", ".test.invalid")):
        raise DownloadPolicyError("Local download hostname denied")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return host
    raise DownloadPolicyError("Literal download IP denied")


# Known provider domains only; additional CDN hosts require an explicit override.
_DEFAULT_HOSTS = {
    "115": ("115.com", "115cdn.com", "115cdn.net"),
    "quark": ("drive.quark.cn",),
}


def _split_hosts(raw):
    return tuple(_hostname(h.strip()) for h in raw.split(",") if h.strip())


def configured_hosts(provider=None):
    raw = os.getenv("CS_DOWNLOAD_HOSTS", "").strip() or os.getenv("CS_EMBY_DOWNLOAD_HOSTS", "").strip()

    def selected(drive):
        key = re.sub(r"[^A-Z0-9_]", "_", str(drive).upper())
        specific = os.getenv("CS_DOWNLOAD_HOSTS_" + key, "").strip()
        if specific or raw:
            return _split_hosts(specific or raw)
        return _DEFAULT_HOSTS.get(str(drive).lower(), ()) if enabled() else ()

    if provider:
        return selected(provider)
    # Relay and gateway must also recognize explicit per-provider overrides.
    return tuple(dict.fromkeys((*_split_hosts(raw), *selected("115"), *selected("quark"))))


def validate_url(url, provider=None):
    try:
        if not isinstance(url, str) or any(ord(c) <= 32 or ord(c) == 127 for c in url) or "\\" in url:
            raise DownloadPolicyError("Invalid download URL")
        p = urlsplit(url)
        if p.scheme != "https" or p.username or p.password or p.port not in (None, 443) or p.fragment:
            raise DownloadPolicyError("Download must use approved HTTPS origin")
        host = _hostname(p.hostname)
        if not any(host == d or host.endswith("." + d) for d in configured_hosts(provider)):
            raise DownloadPolicyError("Unapproved download origin")
        return host
    except (ValueError, TypeError) as error:
        if isinstance(error, DownloadPolicyError):
            raise
        raise DownloadPolicyError("Invalid download URL") from None


def validate_if_enabled(url, provider=None):
    if enabled():
        validate_url(url, provider)
    return url


def safe_redirect_headers(headers, same_origin):
    return {k: v for k, v in headers.items()
            if str(k).lower() not in _DROP_ALWAYS
            and (same_origin or str(k).lower() in _SAFE_REDIRECT)}


class GuardedRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old_host = validate_url(req.full_url)
        new_host = validate_url(newurl)
        if req.get_method() not in {"GET", "HEAD"}:
            raise DownloadPolicyError("Unsupported download redirect method")
        return Request(newurl, headers=safe_redirect_headers(dict(req.header_items()), old_host == new_host),
                       method=req.get_method())


def guarded_urlopen(request, *args, **kwargs):
    if not enabled():
        return urlopen(request, *args, **kwargs)
    if not isinstance(request, Request):
        request = Request(request)
    validate_url(request.full_url)
    if request.get_method() not in {"GET", "HEAD"}:
        raise DownloadPolicyError("Unsupported download method")
    req = Request(request.full_url, headers=safe_redirect_headers(dict(request.header_items()), True),
                  method=request.get_method())
    # Do not inherit an environment HTTP proxy for authenticated media requests.
    return build_opener(ProxyHandler({}), GuardedRedirect()).open(req, *args, **kwargs)


class GuardedDownloadSession(requests.Session):
    def __init__(self):
        super().__init__()
        self.trust_env = False

    def send(self, request, **kwargs):
        validate_url(request.url)
        if request.method not in {"GET", "HEAD"} or kwargs.get("verify", True) is False or kwargs.get("proxies"):
            raise DownloadPolicyError("Unsafe download transport option")
        for name in list(request.headers):
            if name.lower() in _DROP_ALWAYS:
                del request.headers[name]
        return super().send(request, **kwargs)

    def rebuild_auth(self, prepared_request, response):
        old_host = validate_url(response.request.url)
        new_host = validate_url(prepared_request.url)
        super().rebuild_auth(prepared_request, response)
        if old_host != new_host:
            headers = safe_redirect_headers(prepared_request.headers, False)
            prepared_request.headers.clear()
            prepared_request.headers.update(headers)


def download_session():
    return GuardedDownloadSession() if enabled() else requests.Session()
