"""Restricted playback hook for the vendored DDSRem EmbyReverseProxy.

The upstream application owns HTTP/WS routing and client compatibility.
This hook authorizes the exact Emby media source, then asks the existing
CloudSubscribe resolver for a 302 only. It never follows the CDN redirect.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit

import httpx
from starlette.responses import Response

from ...utils.account_strm import parse_path, resolve_path, ScopeError
from ...utils.download_guard import validate_url, DownloadPolicyError
from ...utils.scoped_scan import safe_name
from .media_view import name_lookup, rewrite_metadata, media_size
from .strm_proxy import StrmProxyApi

LOG = logging.getLogger("uvicorn.error")
_ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
_STREAM = re.compile(r"(?:stream|original)(?:\.(?:mp4|mkv|avi|mov|webm|m4v|mpeg|mpg|m2ts|ts|iso|flac|mp3|aac|m4a|ogg|wav))?\Z", re.I)
_AUTH_QUERY = {"api_key", "x-emby-token", "x-mediabrowser-token"}
_MAX_JSON = 8 * 1024 * 1024


def query_values(request, key):
    return [v for k, v in request.query_params.multi_items() if k.lower() == key.lower()]


def token(request):
    values = [v for k, v in request.query_params.multi_items() if k.lower() in _AUTH_QUERY]
    for name in ("x-emby-token", "x-mediabrowser-token"):
        values.extend(request.headers.getlist(name))
    for name in ("authorization", "x-emby-authorization"):
        for value in request.headers.getlist(name):
            values.extend(re.findall(r'\bToken\s*=\s*"([^"\r\n]+)"', value, re.I))
            if value.lower().startswith("bearer "):
                values.append(value[7:])
    unique = set(values)
    if len(unique) != 1:
        return None
    value = next(iter(unique))
    return value if value and len(value) <= 2048 and all(33 <= ord(c) <= 126 for c in value) else None


def sensitive_headers(request):
    # Ordinary MediaBrowser device identification without Token is not secret.
    return bool(any(request.headers.get(name) for name in (
        "authorization", "cookie", "x-emby-token", "x-mediabrowser-token",
        "x-api-key", "proxy-authorization", "x-auth-token", "x-access-token"))
        or any(re.search(r"\bToken\s*=", value, re.I)
               for value in request.headers.getlist("x-emby-authorization")))


def static_request(request, name):
    # Download/file APIs have their own Emby download authorization.
    # Do not intercept them based on playback authorization alone.
    if not _STREAM.fullmatch(name or ""):
        return False
    values = query_values(request, "Static")
    if values:
        return len(values) == 1 and values[0].lower() in {"true", "1"}
    # Explicit encoding, segment or time-based requests stay in Emby.
    return not any(k.lower() in {
        "videocodec", "audiocodec", "videobitrate", "audiobitrate",
        "maxwidth", "maxheight", "maxstreamingbitrate", "transcodingcontainer",
        "transcodingsubprotocol", "starttimeticks", "livestreamid",
    } for k, _ in request.query_params.multi_items())


def eligible(source, item_id):
    return (isinstance(source, dict)
            and _ID.fullmatch(str(source.get("Id") or ""))
            and str(source.get("ItemId") or item_id) == item_id
            and not any(source.get(k) for k in (
                "IsInfiniteStream", "RequiresOpening", "RequiresClosing", "OpenToken", "LiveStreamId")))


def response_ok(data):
    return isinstance(data, dict) and data.get("ErrorCode") in (None, "", 0, "0") and isinstance(data.get("MediaSources"), list)


def record(reason):
    LOG.warning("EMBY302=%s", reason)


def fallback(reason):
    record("FALLBACK_" + reason)
    return None


def event(reason, code):
    record(reason)
    return Response(status_code=code, headers={"Cache-Control": "private, no-store",
                                                "Referrer-Policy": "no-referrer"})


class ManagedPlayback:
    def __init__(self, owner, emby, route, root, origin, read_strm, *, transport=None):
        self.owner, self.emby, self.route = owner, emby.rstrip("/"), route
        self.root, self.origin = Path(root), origin
        self.read_strm = read_strm
        self.transport = transport
        # Match ordinary Emby clients by default; strict deployments can opt out.
        self.header_redirect = os.getenv("CS_EMBY_TRUST_HEADER_REDIRECT", "1") == "1"

    @staticmethod
    def log_native_route():
        record("FALLBACK_NATIVE_HLS")

    def reference(self, source):
        value = source.get("Path") if isinstance(source, dict) else None
        if not isinstance(value, str):
            return None
        if value.startswith("/") and value.lower().endswith(".strm"):
            value = self.read_strm(self.root, value)
        if not isinstance(value, str):
            return None
        try:
            p = urlsplit(value)
            if (p.scheme not in {"http", "https"} or p.username is not None
                    or p.password is not None or not p.hostname or p.query or p.fragment):
                return None
            drive, _, _, _ = parse_path(self.route, p.path)
            # Never request the URL in Path. Only the MAC-authenticated reference
            # is passed to the local resolver, so a migrated STRM origin does not
            # cause a silent fallback or allow an arbitrary outbound HTTP target.
            resolve_path(self.owner._scoped_strm_key, self.route, p.path,
                         self.owner._cloud_drive_registry)
            if f"{p.scheme}://{p.netloc}" != self.origin:
                record("SIGNED_ORIGIN_MIGRATION")
            return value, p.path, drive
        except (ScopeError, ValueError, TypeError):
            return None

    def decorate(self, data):
        with name_lookup(self.owner.get_data_path(), include_size=True) as lookup:
            return rewrite_metadata(data, origin=self.origin, route=self.route,
                read_local=lambda path: self.read_strm(self.root, path), lookup=lookup,
                preserve_direct_play=True)

    async def prepare_info(self, request, data, item_id, body, upstream_direct_play):
        if not response_ok(data) or not _ID.fullmatch(item_id):
            record("INFO_INVALID")
            return
        key = token(request)
        if not key:
            record("INFO_NO_AUTH")
            return
        try:
            obj = json.loads(body) if body else {}
            if not isinstance(obj, dict):
                return
        except (ValueError, UnicodeError):
            return
        settings = {k.lower(): v for k, v in obj.items()}
        def disabled(name):
            return (any(str(v).lower() in {"false", "0"} for v in query_values(request, name))
                    or str(settings.get(name, "")).lower() in {"false", "0"})
        if disabled("isplayback"):
            self.decorate(data)
            return
        if disabled("enabledirectplay") and disabled("enabledirectstream"):
            record("INFO_EXPLICIT_TRANSCODE")
            return
        prepared = 0
        with name_lookup(self.owner.get_data_path(), include_size=True) as lookup:
            for source in data["MediaSources"]:
                ref = self.reference(source)
                if not ref:
                    continue
                observed = lookup(ref[0])
                if isinstance(observed, tuple) and len(observed) == 2:
                    name, size = observed
                    if safe_name(name):
                        source["Name"] = ("115" if ref[2] == "115" else "夸克") + " | " + name
                    if media_size(size):
                        source["Size"] = size
                # Match DDSRem: a verified, finite signed STRM can be offered
                # as direct play even if Emby's generic probe flags are false.
                # The actual client must still support the source codec.
                if not eligible(source, item_id):
                    continue
                # Reuse upstream's original DirectPlay and relative stream URL
                # logic, scoped to this verified source instead of every source.
                upstream_direct_play({"MediaSources": [source]}, item_id)
                url = source.get("DirectStreamUrl")
                if not isinstance(url, str) or not url.startswith(("/videos/", "/audio/")):
                    continue
                p = urlsplit(url)
                pairs = parse_qsl(p.query, keep_blank_values=True)
                session = data.get("PlaySessionId")
                if isinstance(session, str) and _ID.fullmatch(session):
                    pairs.append(("PlaySessionId", session))
                # Browser/video clients without auth headers can use the normal
                # same-origin Emby API key. Never propagate it to the CDN.
                pairs.append(("api_key", key))
                source["DirectStreamUrl"] = p.path + "?" + urlencode(pairs)
                source.pop("RequiredHttpHeaders", None)
                prepared += 1
        record("INFO_DIRECT_READY" if prepared else "INFO_NO_SIGNED_SOURCE")

    async def playback_info(self, request, item_id, sid, key):
        # Authenticate with the actual request's user token; no admin token,
        # guessed UserId, cached item grants or unauthenticated source cache.
        headers = {"X-Emby-Token": key}
        user_agent = request.headers.get("user-agent")
        if user_agent:
            headers["User-Agent"] = user_agent
        body = {"Id": item_id, "IsPlayback": True, "EnableDirectPlay": True,
                "EnableDirectStream": True, "AutoOpenLiveStream": False}
        if sid:
            body["MediaSourceId"] = sid
        try:
            async with httpx.AsyncClient(transport=self.transport, trust_env=False,
                                         follow_redirects=False, timeout=httpx.Timeout(10, connect=4)) as client:
                async with client.stream("POST", self.emby + "/Items/" + item_id + "/PlaybackInfo",
                                         headers=headers, json=body) as resp:
                    if resp.status_code != 200:
                        return None
                    raw = bytearray()
                    async for chunk in resp.aiter_bytes():
                        raw.extend(chunk)
                        if len(raw) > _MAX_JSON:
                            return None
                    return json.loads(raw)
        except (httpx.HTTPError, ValueError, UnicodeError):
            return None

    async def redirect(self, request, item_id, name):
        if not _ID.fullmatch(item_id):
            return fallback("INVALID_ITEM")
        if not static_request(request, name):
            return fallback("NON_STATIC_ROUTE")
        key = token(request)
        if not key:
            return fallback("NO_AUTH_TOKEN")  # normal Emby auth; never resolve a cached source
        ids = query_values(request, "MediaSourceId")
        if len(ids) > 1 or (ids and not _ID.fullmatch(ids[0])):
            return event("INVALID_SOURCE", 400)
        sid = ids[0] if ids else ""
        data = await self.playback_info(request, item_id, sid, key)
        if not response_ok(data):
            return event("EMBY_AUTH_OR_PLAYBACKINFO_FAILED", 403)
        sources = data["MediaSources"]
        if sid:
            matches = [s for s in sources if isinstance(s, dict) and s.get("Id") == sid]
        else:
            matches = sources if len(sources) == 1 else []
        if len(matches) != 1:
            return fallback("SOURCE_NOT_UNIQUE")
        if not eligible(matches[0], item_id):
            return fallback("LIVE_OR_UNSUPPORTED_SOURCE")
        ref = self.reference(matches[0])
        if not ref:
            return fallback("NO_SIGNED_SOURCE")
        if sensitive_headers(request) and not self.header_redirect:
            # The server cannot force a native player to discard custom auth
            # headers on a cross-host redirect. No hidden relay on this path.
            return event("CLIENT_AUTH_HEADER_REDIRECT_NOT_ENABLED", 409)
        try:
            api = self.owner._get_component(StrmProxyApi)
            ua = request.headers.get("user-agent", "")
            result = await asyncio.to_thread(
                api.handle_request, {}, "HEAD", {"User-Agent": ua},
                scoped_path=ref[1], redirect_only=True)
            if result.status_code != 302:
                return event("RESOLVER_NOT_REDIRECTABLE", result.status_code if result.status_code in (404, 409, 502, 503) else 502)
            location = result.headers.get("Location")
            validate_url(location, ref[2])
            # Never follow it or forward Emby credentials, query or cookies.
            record("DIRECT_302")
            return Response(status_code=302, headers={
                "Location": location, "Cache-Control": "private, no-store",
                "Referrer-Policy": "no-referrer"})
        except (DownloadPolicyError, ScopeError, ValueError, TypeError):
            return event("UNAPPROVED_REDIRECT", 502)
        except Exception:
            return event("RESOLVER_FAILED", 502)
