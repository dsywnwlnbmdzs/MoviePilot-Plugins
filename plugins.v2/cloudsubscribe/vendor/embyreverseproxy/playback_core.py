"""DDSRem playback pipeline, with the CloudSubscribe authorization boundary.

The vendored routes, PlaybackInfo rewrite and external-player integrations call
this single pipeline. The boundary supplies authenticated source references,
provider links and bounded caches; it does not implement another redirect path.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import re
from time import monotonic
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

import httpx
from starlette.responses import Response

LOG = logging.getLogger("uvicorn.error")
_ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
_EXTENSION = re.compile(r"[a-z0-9]{1,12}\Z")
_CONTAINERS = frozenset("mkv mp4 m4v mov avi ts m2ts mts mpg mpeg webm flv wmv asf rm rmvb iso vob ogv 3gp flac mp3 m4a aac ogg opus wav wma ape dts ac3 eac3".split())
_MEDIA_HEADERS = ("user-agent", "range", "if-range", "accept", "accept-encoding")
_DEVICE_HEADERS = ("x-emby-device-id", "x-emby-device-name", "x-emby-client", "x-emby-client-version", "x-device-id", "x-device-name", "x-client")
_EXTERNAL_SCHEMES = frozenset("potplayer vlc vlc-x-callback intent iina infuse mpv-handler nplayer-mac nplayer-http nplayer-https omniplayer figplayer senplayer filebox stellar ddplay".split())


def record(reason):
    LOG.warning("EMBY302=%s", reason)


def event(reason, code):
    record(reason)
    return Response(status_code=code, headers={"Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer"})


def direct_response(location):
    record("DIRECT_302")
    return Response(status_code=302, headers={"Location": location, "Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer"})


def client_origin(request):
    try:
        host = request.headers.get("host") or request.url.netloc
        scheme = request.scope.get("scheme", "http")
        if scheme not in {"http", "https"} or not re.fullmatch(r"[A-Za-z0-9.\-:\[\]]+", host):
            return None
        parsed = urlsplit(f"{scheme}://{host}")
        if not parsed.hostname or parsed.username or parsed.password or parsed.port == 0:
            return None
        return f"{scheme}://{host}"
    except (ValueError, TypeError):
        return None


def media_extension(source, filename=None):
    # Prefer a known original filename (especially when Emby reports a list
    # of aliases such as mov,mp4,m4a); never invent an MP4 container.
    for name in (filename, source.get("Name"), source.get("Path")):
        if isinstance(name, str):
            ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
            if ext in _CONTAINERS:
                return ext
    container = source.get("Container")
    if isinstance(container, str):
        for ext in container.lower().split(","):
            ext = ext.strip()
            if _EXTENSION.fullmatch(ext) and ext in _CONTAINERS:
                return ext
    return ""


def stream_url(item_id, source, key, *, audio=False, session=None, filename=None, prefix=""):
    sid = source.get("Id") if isinstance(source, dict) else None
    if not isinstance(item_id, str) or not _ID.fullmatch(item_id) or not isinstance(sid, str) or not _ID.fullmatch(sid) or not key:
        return None
    pairs = [("Static", "true"), ("MediaSourceId", sid), ("api_key", key)]
    if isinstance(session, str) and _ID.fullmatch(session):
        pairs.append(("PlaySessionId", session))
    kind = "audio" if audio or str(source.get("Type", "")).lower() == "audio" else "videos"
    ext = media_extension(source, filename)
    return f"{prefix}/{kind}/{item_id}/stream" + ("." + ext if ext else "") + "?" + urlencode(pairs)


def media_headers(request):
    # Do not forward Emby credentials, cookies, referer, device IDs or host to
    # cloud providers. Preserve Range even at offsets beyond 2 or 4 GiB.
    return {name.title(): request.headers[name] for name in _MEDIA_HEADERS if name in request.headers}


def range_kind(value):
    if not value:
        return "NONE"
    if not isinstance(value, str) or len(value) > 1024:
        return "INVALID"
    if re.fullmatch(r"bytes=-[0-9]{1,20}", value, re.I):
        return "SUFFIX"
    if re.fullmatch(r"bytes=[0-9]{1,20}-[0-9]{0,20}", value, re.I):
        return "FROM_START" if int(value.split("=", 1)[1].split("-", 1)[0]) == 0 else "SEEK"
    if value.lower().startswith("bytes=") and "," in value:
        return "MULTI"
    return "INVALID"


def log_head_response(response, headers):
    # HEAD is a server-side probe, not the player's GET result. HTTP servers
    # can legitimately ignore Range on HEAD. Log only fixed classifications.
    kind = range_kind(headers.get("Range"))
    if response.status_code == 416:
        result = "UNSATISFIABLE"
    elif response.status_code == 206:
        cr = response.headers.get("Content-Range", "")
        match = re.fullmatch(r"bytes ([0-9]{1,20})-([0-9]{1,20})/([0-9]{1,20}|\*)", cr, re.I)
        if not match:
            result = "MISSING_OR_INVALID"
        else:
            start, end = int(match[1]), int(match[2])
            total = int(match[3]) if match[3] != "*" else None
            requested = headers.get("Range", "")
            expected = re.fullmatch(r"bytes=([0-9]{1,20})-[0-9]{0,20}", requested, re.I)
            if start > end or (total is not None and end >= total) or (expected and start != int(expected[1])):
                result = "MISMATCH"
            else:
                result = "PARTIAL"
            if total is not None:
                LOG.warning("EMBY302_CDN_HEAD_TOTAL=%d", total)
    elif response.status_code == 200 and kind != "NONE":
        result = "IGNORED"
    else:
        result = "NONE" if kind == "NONE" else "UNCONFIRMED"
    LOG.warning("EMBY302_CDN_HEAD_RANGE=%s", result)
    mime = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
    label = ("MEDIA" if mime.startswith(("video/", "audio/")) or mime == "application/octet-stream"
             else "DOCUMENT" if mime in {"text/html", "application/json", "text/plain"}
             else "OTHER" if mime else "UNSPECIFIED")
    LOG.warning("EMBY302_CDN_HEAD_TYPE=%s", label)


def device_digest(request):
    parts = [f"{name}:{request.headers[name]}" for name in _DEVICE_HEADERS if name in request.headers]
    return hashlib.sha256("\n".join(parts).encode()).digest()


def limited_link(url, drive):
    if drive != "115":
        return False
    limits = parse_qs(urlsplit(url).query, keep_blank_values=True).get("c", [""])
    return limits not in ([""], ["0"])


def requires_client_chain(url, drive):
    if drive != "115":
        return False
    flags = parse_qs(urlsplit(url).query, keep_blank_values=True).get("f", [""])
    return flags not in ([""], ["0"], ["1"])


async def resolve_redirect(client, url, drive, headers, validate, *, budget=6):
    """Follow DDSRem's HEAD redirect chain, validating every hop.

    Return (url, reusable). On network/HEAD failure retain the first provider
    URL so the player can perform its own GET; never cache an unverified probe.
    A limited link is not probed because that can consume a download slot.
    No GET, download, relay, credential-bearing request or automatic redirects.
    """
    validate(url, drive)
    if limited_link(url, drive) or requires_client_chain(url, drive):
        record("CDN_HEAD_SKIPPED_LIMITED")
        return url, False
    if client is None:  # direct boundary unit tests; production has a pool
        return url, True
    current = url
    visited = set()
    try:
        async with asyncio.timeout(budget):
            for _ in range(6):
                if current in visited:
                    break
                visited.add(current)
                validate(current, drive)
                async with client.stream("HEAD", current, headers=headers, follow_redirects=False,
                                         timeout=httpx.Timeout(5, connect=3)) as response:
                    LOG.warning("EMBY302_CDN_HEAD_STATUS=%d", response.status_code)
                    if response.status_code in (301, 302, 303, 307, 308):
                        target = response.headers.get("Location")
                        if not target:
                            break
                        target = urljoin(current, target)
                        validate(target, drive)
                        # A player's own redirect chain may be required to
                        # receive provider-issued cookies or limited tokens.
                        if (response.headers.get("Set-Cookie") or limited_link(target, drive)
                                or requires_client_chain(target, drive)):
                            record("CDN_HEAD_CLIENT_CHAIN")
                            return url, False
                        current = target
                        continue
                    log_head_response(response, headers)
                    if response.status_code in (200, 206):
                        record("CDN_HEAD_FINAL")
                        return current, not bool(response.headers.get("Set-Cookie"))
                    # A provider can reject HEAD or this server IP while GET
                    # from the actual player still works. Don't force a relay.
                    break
    except (httpx.HTTPError, TimeoutError):
        record("CDN_HEAD_UNAVAILABLE")
    record("CDN_HEAD_FALLBACK")
    return url, False


def external_signature(secret, encoded):
    return hmac.new(secret, encoded.encode("utf-8"), hashlib.sha256).hexdigest()


def valid_external_link(secret, encoded, signature, decoded):
    if not secret or not encoded or not signature or len(encoded) > 32768 or len(signature) != 64:
        return False
    if not hmac.compare_digest(external_signature(secret, encoded), signature):
        return False
    scheme = decoded.split(":", 1)[0].lower()
    return scheme in _EXTERNAL_SCHEMES and not any(ord(c) < 32 or ord(c) == 127 for c in decoded)


async def try_media_response(request, item_id, name, boundary, *, cdn_client=None):
    """Single DDSRem-style flow: URL cache -> source -> final HEAD -> 302."""
    context = boundary.playback_context(request, item_id, name)
    if context is None or isinstance(context, Response):
        return context
    key, sid = context
    agents = request.headers.getlist("user-agent")
    if len(agents) > 1 or any(len(ua) > 1024 or any(ord(c) < 32 or ord(c) > 126 for c in ua) for ua in agents):
        return event("INVALID_USER_AGENT", 400)
    headers = media_headers(request)
    headers.setdefault("User-Agent", "")
    LOG.warning("EMBY302_REQUEST_UA=%s", "PRESENT" if headers["User-Agent"] else "EMPTY")
    LOG.warning("EMBY302_REQUEST_RANGE=%s", range_kind(headers.get("Range")))
    cache_key = boundary.cache_key(request, key, item_id, sid)
    location = boundary.cached_url(cache_key)
    if location:
        record("CACHE_HIT")
        return direct_response(location)
    gate, count = boundary.pending.get(cache_key, (asyncio.Lock(), 0))
    boundary.pending[cache_key] = (gate, count + 1)
    try:
        async with gate:
            location = boundary.cached_url(cache_key)
            if location:
                record("CACHE_HIT")
                return direct_response(location)
            selected = await boundary.source_for(request, item_id, sid, key, cache_key)
            if selected is None or isinstance(selected, Response):
                return selected
            ref, expires = selected
            try:
                stamp = boundary.provider_stamp(ref)
                started = monotonic()
                result = await boundary.download_link(ref, headers)
                LOG.warning("EMBY302_TIMING=RESOLVER_MS:%d", (monotonic() - started) * 1000)
                if result.status_code != 302:
                    LOG.warning("EMBY302_RESOLVER_STATUS=%d", result.status_code)
                    return event("RESOLVER_NOT_REDIRECTABLE", result.status_code if result.status_code in (404, 409, 502, 503) else 502)
                started = monotonic()
                location, reusable = await resolve_redirect(cdn_client, result.headers.get("Location"), ref[2], headers, boundary.validate_url)
                LOG.warning("EMBY302_TIMING=CDN_HEAD_MS:%d", (monotonic() - started) * 1000)
                if boundary.provider_stamp(ref) != stamp:
                    return event("ACCOUNT_CHANGED", 409)
                if reusable:
                    boundary.remember_url(cache_key, location, ref, stamp, expires)
                return direct_response(location)
            except boundary.policy_errors:
                return event("UNAPPROVED_REDIRECT", 502)
            except Exception:
                return event("RESOLVER_FAILED", 502)
    finally:
        _, count = boundary.pending[cache_key]
        if count == 1:
            boundary.pending.pop(cache_key, None)
        else:
            boundary.pending[cache_key] = (gate, count - 1)
