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
from collections import OrderedDict
from hashlib import sha256
from time import monotonic, time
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
_AUTH_QUERY = {"api_key", "x-emby-token", "x-mediabrowser-token"}
_MAX_JSON = 8 * 1024 * 1024
_CACHE_TTL = 90
_SOURCE_TTL = 300
_CACHE_MAX = 500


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


def client_origin(request):
    # Derive the externally reachable origin from the current connection,
    # not the Docker service URL, nor an untrusted forwarded-host header.
    try:
        host = request.headers.get("host")
        if host is None:
            host = request.url.netloc
        scheme = request.scope.get("scheme", "http")
        if scheme not in {"http", "https"} or not re.fullmatch(r"[A-Za-z0-9.\-:\[\]]+", host):
            return None
        parsed = urlsplit(f"{scheme}://{host}")
        if not parsed.hostname or parsed.username or parsed.password:
            return None
        if parsed.port == 0:
            return None
        return f"{scheme}://{host}"
    except (ValueError, TypeError):
        return None


def playback_url(item_id, sid, key, *, audio=False, session=None):
    if not isinstance(item_id, str) or not _ID.fullmatch(item_id):
        return None
    if not isinstance(sid, str) or not _ID.fullmatch(sid):
        return None
    pairs = [("Static", "true"), ("MediaSourceId", sid), ("api_key", key)]
    if isinstance(session, str) and _ID.fullmatch(session):
        pairs.append(("PlaySessionId", session))
    kind = "audio" if audio else "videos"
    return f"/{kind}/{item_id}/stream?" + urlencode(pairs)


def client_source_path(source, absolute):
    # Clients such as Infuse can use Path directly instead of DirectStreamUrl.
    source["Path"] = absolute
    source["Protocol"] = "Http"
    source["IsRemote"] = True
    source.pop("RequiredHttpHeaders", None)


def sensitive_headers(request):
    # Ordinary MediaBrowser device identification without Token is not secret.
    return bool(any(request.headers.get(name) for name in (
        "authorization", "cookie", "x-emby-token", "x-mediabrowser-token",
        "x-api-key", "proxy-authorization", "x-auth-token", "x-access-token"))
        or any(re.search(r"\bToken\s*=", value, re.I)
               for value in request.headers.getlist("x-emby-authorization")))


def eligible(source, item_id):
    return (isinstance(source, dict)
            and _ID.fullmatch(str(source.get("Id") or ""))
            and str(source.get("ItemId") or item_id) == item_id
            and not any(source.get(k) for k in (
                "IsInfiniteStream", "RequiresOpening", "RequiresClosing", "OpenToken", "LiveStreamId")))


def selected_source(sources, sid):
    # Respect the requested Emby version. Without an ID, preserve the first
    # source in Emby's response; never search for a more convenient STRM.
    if not sid:
        first = sources[0] if sources else None
        sid = first.get("Id") if isinstance(first, dict) else None
        if not isinstance(sid, str) or not _ID.fullmatch(sid):
            return None
    matches = [s for s in sources if isinstance(s, dict) and s.get("Id") == sid]
    return matches[0] if len(matches) == 1 else None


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
        self.cache = OrderedDict()
        self.sources = OrderedDict()
        self.pending = {}
        # Match ordinary Emby clients by default; strict deployments can opt out.
        self.header_redirect = os.getenv("CS_EMBY_TRUST_HEADER_REDIRECT", "1") == "1"

    def cache_key(self, request, key, item_id, sid):
        # Hash credentials; never log or persist the cache keys or URLs.
        return (sha256(key.encode()).digest(), item_id, sid,
                request.headers.get("user-agent", ""))

    @staticmethod
    def source_key(key):
        # Explicit source IDs identify the version regardless of the API/player
        # User-Agent. Unspecified versions retain the original client scope.
        return key[:3] + (("" if key[2] else key[3]),)

    def prime_sources(self, request, key, item_id, settings, sources, prepared):
        ids = query_values(request, "MediaSourceId")
        body_id = settings.get("mediasourceid")
        if body_id not in (None, ""):
            ids.append(body_id)
        if any(not isinstance(v, str) or not _ID.fullmatch(v) for v in ids) or len(set(ids)) > 1:
            return
        selected = ids[0] if ids else ""
        counts = {}
        for source in sources:
            if isinstance(source, dict) and isinstance(source.get("Id"), str):
                sid = source["Id"]
                counts[sid] = counts.get(sid, 0) + 1
        entries = {}
        expires = monotonic() + _SOURCE_TTL
        for sid, path, ref in prepared:
            if counts.get(sid) != 1 or (selected and selected != sid):
                continue
            try:
                entries[sid] = (expires, path, ref, self.provider_stamp(ref))
            except (ScopeError, ValueError, TypeError):
                continue
        # A filtered prepared list cannot determine Emby's default. Only the
        # original first source can prime the unspecified-version cache.
        default = selected_source(sources, "") if not selected else None
        if default is not None and default["Id"] in entries:
            entries[""] = entries[default["Id"]]
        prefix = self.cache_key(request, key, item_id, "")
        def affected(k):
            # A targeted response cannot establish default ordering. Drop
            # default aliases, but retain unrelated explicit source IDs.
            return k[:2] == prefix[:2] and (not selected or k[2] in ("", selected))
        for k in list(self.sources):
            if affected(k):
                self.sources.pop(k, None)
        # A newly authenticated response supersedes a changed/removed version.
        for k, (_, _, ref, stamp) in list(self.cache.items()):
            if affected(k):
                entry = entries.get(k[2])
                if not entry or entry[2:] != (ref, stamp):
                    self.cache.pop(k, None)
        for sid, entry in entries.items():
            k = self.source_key(self.cache_key(request, key, item_id, sid))
            self.sources[k] = entry
            self.sources.move_to_end(k)
        while len(self.sources) > _CACHE_MAX:
            self.sources.popitem(last=False)

    def cached_source(self, key):
        k = self.source_key(key)
        entry = self.sources.get(k)
        if entry:
            expires, path, ref, stamp = entry
            try:
                if (monotonic() < expires and self.reference({"Path": path}) == ref
                        and self.provider_stamp(ref) == stamp):
                    self.sources.move_to_end(k)
                    return ref, expires
            except (ScopeError, ValueError, TypeError):
                pass
            self.sources.pop(k, None)
        return None

    def provider_stamp(self, ref):
        provider, _ = resolve_path(self.owner._scoped_strm_key, self.route,
                                   ref[1], self.owner._cloud_drive_registry)
        cfg = getattr(self.owner, "_applied_config", None) or {}
        return (id(provider), getattr(provider, "playback_scope", None),
                cfg.get("p115_playback_mode"), cfg.get("p115_mp_storage_id"))

    def cached_url(self, key):
        entry = self.cache.get(key)
        if entry:
            expires, location, ref, stamp = entry
            try:
                if monotonic() < expires and self.provider_stamp(ref) == stamp:
                    validate_url(location, ref[2])
                    self.cache.move_to_end(key)
                    return location
            except (ScopeError, DownloadPolicyError, ValueError, TypeError):
                pass
            self.cache.pop(key, None)
        return None

    def remember_url(self, key, location, ref, stamp, source_expires=None):
        ttl = _CACHE_TTL
        if source_expires is not None:
            ttl = min(ttl, source_expires - monotonic())
        params = parse_qsl(urlsplit(location).query, keep_blank_values=True)
        # 115 c is the permitted number of simultaneous opens. A nonzero
        # value is a limited link, not a reusable URL for parallel Range reads.
        if ref[2] == "115":
            limits = [v for k, v in params if k.lower() == "c"]
            if limits and (len(limits) != 1 or limits[0] not in ("0", "")):
                record("LIMITED_LINK_NO_CACHE")
                return
        # Honor explicit provider URL expiry. Do not extend a signed URL's life.
        for k, v in params:
            if k.lower() in {"t", "expires", "expire", "expiration"} and v.isdigit():
                expiry = int(v)
                if expiry > 10**12:
                    expiry /= 1000
                if expiry > 10**9:
                    ttl = min(ttl, expiry - time() - 10)
        if ttl <= 0:
            return
        self.cache[key] = (monotonic() + ttl, location, ref, stamp)
        self.cache.move_to_end(key)
        while len(self.cache) > _CACHE_MAX:
            self.cache.popitem(last=False)

    @staticmethod
    def direct_response(location):
        record("DIRECT_302")
        return Response(status_code=302, headers={
            "Location": location, "Cache-Control": "private, no-store",
            "Referrer-Policy": "no-referrer"})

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

    def decorate(self, data, request=None, item_id=None):
        # Catalog responses are not playback grants. Keep original references
        # until the presentation rewrite is complete, then expose only
        # same-origin, authenticated Emby routes for verified media sources.
        key = token(request) if request is not None else None
        base = client_origin(request) if key else None
        paths = []

        def collect(node, root=False):
            if isinstance(node, list):
                for child in node:
                    collect(child)
            elif isinstance(node, dict):
                item = node.get("Id") or (item_id if root else None)
                sources = node.get("MediaSources")
                if isinstance(sources, list) and isinstance(item, str) and _ID.fullmatch(item):
                    item_ref = self.reference(node)
                    matching = []
                    for source in sources:
                        if not eligible(source, item):
                            continue
                        ref = self.reference(source)
                        if not ref:
                            continue
                        url = playback_url(item, source.get("Id"), key,
                                           audio=str(node.get("Type", "")).lower() == "audio"
                                           or str(source.get("Type", "")).lower() == "audio")
                        if not url:
                            continue
                        absolute = base + url
                        paths.append((source, absolute, True))
                        if item_ref and ref == item_ref:
                            matching.append(absolute)
                    if len(matching) == 1:
                        paths.append((node, matching[0], False))
                for field, child in node.items():
                    if field != "MediaSources" and isinstance(child, (dict, list)):
                        collect(child)

        if base:
            collect(data, root=True)
        with name_lookup(self.owner.get_data_path(), include_size=True) as lookup:
            changed = rewrite_metadata(data, origin=self.origin, route=self.route,
                read_local=lambda path: self.read_strm(self.root, path), lookup=lookup,
                preserve_direct_play=True)
        for node, absolute, is_source in paths:
            if is_source:
                client_source_path(node, absolute)
            else:
                node["Path"] = absolute
        return changed or bool(paths)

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
            self.decorate(data, request=request, item_id=item_id)
            return
        base = client_origin(request)
        prepared = []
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
                # Save the original reference before rewriting the public DTO.
                prepared.append((source["Id"], source["Path"], ref))
                source.pop("RequiredHttpHeaders", None)
                if base:
                    client_source_path(source, base + source["DirectStreamUrl"])
                    for field in ("EncoderPath", "ProbePath"):
                        if self.reference({"Path": source.get(field)}) == ref:
                            source[field] = source["Path"]
                    record("CLIENT_PATH_8097")
        self.prime_sources(request, key, item_id, settings, data["MediaSources"], prepared)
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
        async def fetch(client):
                async with client.stream("POST", self.emby + "/Items/" + item_id + "/PlaybackInfo",
                                         headers=headers, json=body, timeout=httpx.Timeout(10, connect=4)) as resp:
                    if resp.status_code != 200:
                        return None
                    raw = bytearray()
                    async for chunk in resp.aiter_bytes():
                        raw.extend(chunk)
                        if len(raw) > _MAX_JSON:
                            return None
                    return json.loads(raw)
        try:
            # Use the upstream DDSRem lifespan-managed connection pool.
            client = getattr(request.scope.get("app"), "state", None)
            shared = getattr(client, "http_client_no_follow", None)
            if self.transport is None and shared is not None:
                return await fetch(shared)
            async with httpx.AsyncClient(transport=self.transport, trust_env=False,
                                         follow_redirects=False) as isolated:
                return await fetch(isolated)
        except (httpx.HTTPError, ValueError, UnicodeError):
            return None

    async def redirect(self, request, item_id, name):
        if not _ID.fullmatch(item_id):
            return fallback("INVALID_ITEM")
        # DDSRem owns MEDIA_ROUTES and NON_MEDIA_NAMES. Do not add a second
        # filter for file extensions, Static, codecs, bitrate or seek options.
        # Download/sync endpoints have separate Emby authorization semantics.
        if not name:
            return fallback("NATIVE_DOWNLOAD")
        key = token(request)
        if not key:
            return fallback("NO_AUTH_TOKEN")  # normal Emby auth; never resolve a cached source
        ids = query_values(request, "MediaSourceId")
        if len(ids) > 1 or (ids and not _ID.fullmatch(ids[0])):
            return event("INVALID_SOURCE", 400)
        sid = ids[0] if ids else ""
        if sensitive_headers(request) and not self.header_redirect:
            return event("CLIENT_AUTH_HEADER_REDIRECT_NOT_ENABLED", 409)
        cache_key = self.cache_key(request, key, item_id, sid)
        location = self.cached_url(cache_key)
        if location:
            record("CACHE_HIT")
            return self.direct_response(location)
        # Concurrent probe/range requests for the same authenticated source
        # share one lookup. Keep the lock table bounded by active requests.
        gate, count = self.pending.get(cache_key, (asyncio.Lock(), 0))
        self.pending[cache_key] = (gate, count + 1)
        try:
            async with gate:
                location = self.cached_url(cache_key)
                if location:
                    record("CACHE_HIT")
                    return self.direct_response(location)
                return await self.resolve(request, item_id, sid, key, cache_key)
        finally:
            _, count = self.pending[cache_key]
            if count == 1:
                self.pending.pop(cache_key, None)
            else:
                self.pending[cache_key] = (gate, count - 1)

    async def resolve(self, request, item_id, sid, key, cache_key):
        cached = self.cached_source(cache_key)
        source_expires = None
        if cached:
            ref, source_expires = cached
            record("SOURCE_CACHE_HIT")
        else:
            started = monotonic()
            data = await self.playback_info(request, item_id, sid, key)
            LOG.warning("EMBY302_TIMING=PLAYBACKINFO_MS:%d", (monotonic()-started)*1000)
            if not response_ok(data):
                return event("EMBY_AUTH_OR_PLAYBACKINFO_FAILED", 403)
            source = selected_source(data["MediaSources"], sid)
            if source is None:
                return fallback("SOURCE_NOT_UNIQUE")
            ref = self.reference(source) if eligible(source, item_id) else None
            if not ref:
                # Let native Emby handle its selected source. The adapter must
                # not substitute a different disk or version to obtain a 302.
                return fallback("NO_SIGNED_SOURCE")
        try:
            stamp = self.provider_stamp(ref)
            started = monotonic()
            api = self.owner._get_component(StrmProxyApi)
            ua = request.headers.get("user-agent", "")
            result = await asyncio.to_thread(
                api.handle_request, {}, "HEAD", {"User-Agent": ua},
                scoped_path=ref[1], redirect_only=True)
            LOG.warning("EMBY302_TIMING=RESOLVER_MS:%d", (monotonic()-started)*1000)
            if result.status_code != 302:
                LOG.warning("EMBY302_RESOLVER_STATUS=%d", result.status_code)
                return event("RESOLVER_NOT_REDIRECTABLE", result.status_code if result.status_code in (404, 409, 502, 503) else 502)
            location = result.headers.get("Location")
            validate_url(location, ref[2])
            # Invalidate an in-flight resolution if the account changed.
            if self.provider_stamp(ref) != stamp:
                return event("ACCOUNT_CHANGED", 409)
            self.remember_url(cache_key, location, ref, stamp, source_expires)
            return self.direct_response(location)
        except (DownloadPolicyError, ScopeError, ValueError, TypeError):
            return event("UNAPPROVED_REDIRECT", 502)
        except Exception:
            return event("RESOLVER_FAILED", 502)
