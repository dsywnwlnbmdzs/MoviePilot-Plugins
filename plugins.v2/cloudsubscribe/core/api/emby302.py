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
from urllib.parse import parse_qsl, urlsplit

import httpx
from starlette.responses import Response

from ...utils.account_strm import parse_path, resolve_path, ScopeError
from ...utils.download_guard import validate_url, DownloadPolicyError
from ...utils.scoped_scan import safe_name
from .media_view import name_lookup, rewrite_metadata, media_size
from .strm_proxy import StrmProxyApi
from ...vendor.embyreverseproxy.playback_core import (
    client_origin, stream_url, media_extension, device_digest, try_media_response,
    event, record,
)

from ...vendor.embyreverseproxy.named_media import (
    named_path, valid_filename, readable_iri, media_label,
    media_display_path, catalog_display_path,
)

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


def client_source_path(source, absolute, direct=None):
    # Clients such as Infuse can use Path directly instead of DirectStreamUrl.
    source["Path"] = absolute
    source["Protocol"] = "Http"
    source["IsRemote"] = True
    source.pop("RequiredHttpHeaders", None)
    public = urlsplit(direct or absolute)
    source["DirectStreamUrl"] = public.path + (("?" + public.query) if public.query else "")
    for field in ("EncoderPath", "ProbePath"):
        if field in source:
            source[field] = absolute


def iso_source(source, ref, filename=None):
    # Trust only the already verified STRM path or indexed original filename.
    # Do not guess the optical-disc subtype (BluRay vs DVD).
    path = source.get("Path", "")
    return (isinstance(filename, str) and filename.lower().endswith(".iso")
            or isinstance(path, str) and path.lower().endswith(".iso.strm")
            or ref[1].endswith(".iso"))


def mark_iso(source):
    source["Container"] = "iso"
    source["VideoType"] = "Iso"


def source_metadata(source, ref, lookup):
    observed = lookup(ref[0])
    name, size = observed if isinstance(observed, tuple) and len(observed) == 2 else (None, None)
    iso = iso_source(source, ref, name)
    if not valid_filename(name) or (iso and not name.lower().endswith(".iso")):
        path = source.get("Path")
        local = Path(path).name[:-5] if isinstance(path, str) and path.startswith("/") and path.lower().endswith(".strm") else None
        name = local if valid_filename(local) else None
        if not name:
            candidate = source.get("Name")
            leaf = ref[1].rsplit("/", 1)[-1]
            if (valid_filename(candidate) and candidate not in {leaf, leaf.removesuffix(".iso")}
                    and media_extension({}, candidate)):
                name = candidate
    if name:
        ext = "iso" if iso else media_extension(source, name)
        if ext and not name.lower().endswith("." + ext):
            name += "." + ext
        if not valid_filename(name):
            name = None
    return name, media_size(size), iso


def apply_source_metadata(source, ref, name, size, iso):
    display = media_display_path(ref[2], name)
    if display:
        source["Name"] = display
    if size is not None:
        source["Size"] = size
    if iso:
        mark_iso(source)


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


def fallback(reason):
    record("FALLBACK_" + reason)
    return None


class ManagedPlayback:
    """Signed-source and authorization boundary; the vendor core owns playback."""
    policy_errors = (DownloadPolicyError, ScopeError, ValueError, TypeError)
    validate_url = staticmethod(validate_url)
    client_token = staticmethod(token)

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
                request.headers.get("user-agent", ""), device_digest(request))

    @staticmethod
    def source_key(key):
        # Explicit source IDs identify the version regardless of the API/player
        # User-Agent. Unspecified versions retain the original client scope.
        return key[:3] + (("", b"") if key[2] else key[3:])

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

    def readable_path(self, base, item, source, key, ref, name, direct):
        if base and valid_filename(name) and media_extension({}, name):
            # Keep the source visible even in clients that show only basename.
            label = media_label(ref[2], name)
            path = named_path(self.owner._scoped_strm_key, item, source["Id"], key, label)
            if path:
                return base + readable_iri(path)
        return base + direct

    def decorate(self, data, request=None, item_id=None, *, playable=False):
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
                        filename, size, iso = source_metadata(source, ref, lookup)
                        if iso:
                            mark_iso(source)
                        url = stream_url(item, source, key, prefix="/emby",
                                         filename=filename or ("media.iso" if iso else None),
                                         audio=str(node.get("Type", "")).lower() == "audio")
                        if not url:
                            continue
                        absolute = self.readable_path(base, item, source, key, ref, filename, url)
                        paths.append((source, absolute, url, ref, filename, size, iso))
                        if item_ref and ref == item_ref:
                            display = absolute if playable else catalog_display_path(absolute, ref[2], filename)
                            matching.append((display, size))
                    if len(matching) == 1:
                        absolute, size = matching[0]
                        paths.append((node, absolute, None, None, None,
                                      size if len(sources) == 1 else None, False))
                for field, child in node.items():
                    if field != "MediaSources" and isinstance(child, (dict, list)):
                        collect(child)

        with name_lookup(self.owner.get_data_path(), include_size=True) as lookup:
            if base:
                collect(data, root=True)
            changed = rewrite_metadata(data, origin=self.origin, route=self.route,
                read_local=lambda path: self.read_strm(self.root, path), lookup=lookup,
                preserve_direct_play=True)
        for node, absolute, direct, ref, filename, size, iso in paths:
            if ref is not None:
                apply_source_metadata(node, ref, filename, size, iso)
                client_source_path(node, absolute, direct)
                if not playable:
                    # Catalog metadata is presentation-only. PlaybackInfo,
                    # including IsPlayback=false, retains an actual URL.
                    display = catalog_display_path(absolute, ref[2], filename)
                    node["Path"] = display
                    for field in ("EncoderPath", "ProbePath"):
                        if field in node:
                            node[field] = display
            else:
                node["Path"] = absolute
                if size is not None and node.get("Type") in {"Movie", "Episode", "Video"}:
                    node["Size"] = size
        if paths and not playable:
            record("PRESENTATION_MEDIA_CATALOG")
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
            self.decorate(data, request=request, item_id=item_id, playable=True)
            return
        base = client_origin(request)
        prepared = []
        with name_lookup(self.owner.get_data_path(), include_size=True) as lookup:
            for source in data["MediaSources"]:
                ref = self.reference(source)
                if not ref:
                    continue
                filename, size, iso = source_metadata(source, ref, lookup)
                apply_source_metadata(source, ref, filename, size, iso)
                if iso:
                    record("ISO_SOURCE_READY")
                # Match DDSRem: a verified, finite signed STRM can be offered
                # as direct play even if Emby's generic probe flags are false.
                # The actual client must still support the source codec.
                if not eligible(source, item_id):
                    continue
                # Reuse upstream's original DirectPlay and relative stream URL
                # logic, scoped to this verified source instead of every source.
                upstream_direct_play({"MediaSources": [source]}, item_id)
                url = stream_url(item_id, source, key, prefix="/emby",
                                 session=data.get("PlaySessionId"), filename=filename or ("media.iso" if iso else None))
                if not url:
                    continue
                # Cache the unmodified signed reference, not the client URL.
                prepared.append((source["Id"], source["Path"], ref))
                source["DirectStreamUrl"] = url
                source.pop("RequiredHttpHeaders", None)
                if base:
                    absolute = self.readable_path(base, item_id, source, key, ref, filename, url)
                    client_source_path(source, absolute, url)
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

    def playback_context(self, request, item_id, name):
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
        return key, sid

    async def redirect(self, request, item_id, name):
        # Compatibility entry for boundary-level tests; the HTTP route invokes
        # this same vendor pipeline directly with its lifecycle CDN pool.
        state = getattr(request.scope.get("app"), "state", None)
        return await try_media_response(request, item_id, name, self,
                                        cdn_client=getattr(state, "http_client_cdn", None))

    async def source_for(self, request, item_id, sid, key, cache_key):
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
        return ref, source_expires

    async def download_link(self, ref, headers):
        api = self.owner._get_component(StrmProxyApi)
        return await asyncio.to_thread(
            api.handle_request, {}, "HEAD", headers,
            scoped_path=ref[1], redirect_only=True)
