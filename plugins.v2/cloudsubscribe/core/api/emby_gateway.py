"""Opt-in Emby reverse proxy for CloudSubscribe. No administrator API key.
Only a user-authorized, locally verified STRM can enter the playback fast path.
"""
from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import logging
import json
import os
import re
import socket
import stat
import threading
import time
from collections import OrderedDict
from contextvars import ContextVar
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit

import httpx
import uvicorn
from starlette.requests import Request
from starlette.responses import Response, StreamingResponse
from starlette.websockets import WebSocket, WebSocketDisconnect
from ...utils.account_strm import enabled as scoped_enabled, parse_path, ScopeError
from ...utils.download_guard import enabled as hardened_downloads, configured_hosts
from .emby_delete import delete_route, handle_delete
from .media_view import catalog_route, name_lookup, rewrite_metadata, source_matches, verified_source

_ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
_PLAY = re.compile(r"/(?:emby/)?Items/([A-Za-z0-9_-]{1,128})/PlaybackInfo/?$", re.I)
_STREAM = re.compile(r"/(?:emby/)?Videos?/([A-Za-z0-9_-]{1,128})/stream(?:\.[A-Za-z0-9]{1,12})?/?$", re.I)
_USER_ROUTE = re.compile(r"/(?:emby/)?Users/([A-Za-z0-9_-]{1,128})(?:/Items(?:/[^/]+)?/?)?$", re.I)
_FAST_LOG = logging.getLogger("uvicorn.error")
_HOP = {b"connection", b"keep-alive", b"proxy-authenticate", b"proxy-authorization", b"te", b"trailer", b"transfer-encoding", b"upgrade"}
_AUTH_KEYS = {"api_key", "x-emby-token", "x-mediabrowser-token"}
_MAX_JSON = 8 * 1024 * 1024
_MAX_GRANTS = 2048
_GRANT_TTL = 3600
_GATEWAY_REQUEST = ContextVar("cloudsubscribe_emby_request", default=False)


class _GatewayLogFilter(logging.Filter):
    def filter(self, record):
        # httpx INFO logs include the complete URL, including Emby api_key.
        return not _GATEWAY_REQUEST.get()


def clean_headers(headers, *, request=False):
    names = set(_HOP)
    names.update(part.strip().lower() for k, v in headers if k.lower() == b"connection" for part in v.split(b","))
    if request:
        names.update({b"host", b"forwarded", b"proxy-connection", b"expect"})
    return [(k.lower(), v) for k, v in headers if k.lower() not in names and not (request and k.lower().startswith(b"x-forwarded-"))]


def token_and_query(req):
    pairs = parse_qsl(req.url.query, keep_blank_values=True)
    auth_query = [(k, v) for k, v in pairs if k.lower() in _AUTH_KEYS]
    values = [v for _, v in auth_query]
    for name in ("x-emby-token", "x-mediabrowser-token"):
        values.extend(req.headers.getlist(name))
    for name in ("authorization", "x-emby-authorization"):
        for value in req.headers.getlist(name):
            values.extend(re.findall(r'\bToken\s*=\s*"([^"\r\n]+)"', value, re.I))
            if value.lower().startswith("bearer "):
                values.append(value[7:])
    unique = set(v.strip() for v in values if v.strip())
    if len(unique) != 1:
        return None, auth_query
    token = next(iter(unique))
    if len(token) > 2048 or any(ord(c) < 33 for c in token):
        return None, auth_query
    return hashlib.sha256(token.encode()).digest(), auth_query


def query_value(req, key):
    values = [v for k, v in req.query_params.multi_items() if k.lower() == key.lower()]
    return values[0] if len(values) == 1 else ""


def playback_user(req, body=b""):
    """Collect consistent identity hints; Emby must still validate the user."""
    values = [v for k, v in req.query_params.multi_items() if k.lower() == "userid"]
    for name in ("authorization", "x-emby-authorization"):
        for value in req.headers.getlist(name):
            values.extend(re.findall(r'\bUserId\s*=\s*"([^"\r\n]+)"', value, re.I))
    values.extend(req.headers.getlist("x-emby-user-id"))
    if body:
        try:
            obj = json.loads(body)
            if isinstance(obj, dict):
                values.extend(str(v) for k, v in obj.items() if k.lower() == "userid" and v)
        except (ValueError, UnicodeError):
            return None
    unique = set(values)
    if not unique:
        return ""
    return next(iter(unique)) if len(unique) == 1 and _ID.fullmatch(next(iter(unique))) else None


def static_source(source):
    """Never turn a transcode, opening/live session or incompatible source into original bytes."""
    return (isinstance(source, dict) and not source.get("IsInfiniteStream")
            and not source.get("RequiresOpening") and not source.get("RequiresClosing")
            and not source.get("LiveStreamId") and not source.get("OpenToken")
            and bool(source.get("SupportsDirectPlay") or source.get("SupportsDirectStream")))


def fast_log(reason):
    # Fixed reason codes only; never emit URL, UA, identifiers or token values.
    _FAST_LOG.warning("CS_PLAYBACK=%s", reason)


def origin(value):
    p = urlsplit(value)
    if (p.scheme not in ("http", "https") or not p.hostname or p.username or p.password
            or p.path not in ("", "/") or p.query or p.fragment):
        raise ValueError("invalid configured service origin")
    # Accessing port also rejects malformed port values.
    _ = p.port
    return f"{p.scheme}://{p.netloc}"


def read_strm(root: Path, absolute_path: str):
    """Read a bounded regular file under the mounted root; refuse symlinks."""
    try:
        p = Path(absolute_path)
        if not p.is_absolute() or p.suffix.lower() != ".strm" or ".." in p.parts:
            return None
        parts = p.relative_to(root).parts
        if not parts:
            return None
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            for i, part in enumerate(parts):
                flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                if i < len(parts) - 1:
                    flags |= os.O_DIRECTORY
                newfd = os.open(part, flags, dir_fd=fd)
                os.close(fd)
                fd = newfd
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_size > 8192:
                return None
            data = os.read(fd, 8193)
            if len(data) > 8192:
                return None
            value = data.decode("utf-8").strip()
            return value if value and "\n" not in value and "\r" not in value else None
        finally:
            os.close(fd)
    except (OSError, ValueError, UnicodeError):
        return None


class Gateway:
    def __init__(self, emby_origin, strm_origin, strm_port, root, route, download_hosts, *, transport=None, delete_owner=None, media_names_dir=None):
        self.emby = origin(emby_origin)
        self.strm_origin = origin(strm_origin)
        self.strm_port = int(strm_port)
        self.root = Path(root).absolute()
        if not self.root.is_dir() or self.root.is_symlink():
            raise ValueError("invalid STRM root")
        if urlsplit(self.strm_origin).port != self.strm_port or not 1 <= self.strm_port <= 65535:
            raise ValueError("STRM listener port mismatch")
        if not re.fullmatch(r"[A-Za-z0-9_-]+", route):
            raise ValueError("invalid STRM route")
        self.route = route
        self.download_hosts = tuple(h.strip().lower().strip(".") for h in download_hosts if h.strip())
        for host in self.download_hosts:
            if not re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+", host) or host.endswith((".local", ".internal", ".localhost")):
                raise ValueError("invalid approved download hostname")
            try:
                ipaddress.ip_address(host)
            except ValueError:
                pass
            else:
                raise ValueError("literal download IP forbidden")
        self.grants = OrderedDict()
        self.users = OrderedDict()
        self.transport = transport  # only injected by synthetic tests
        self.delete_owner = delete_owner
        self.media_names_dir = media_names_dir

    def client(self):
        # Per-request clients: no cross-user cookie jar or proxy environment.
        return httpx.AsyncClient(transport=self.transport, trust_env=False, follow_redirects=False,
                                 timeout=httpx.Timeout(30, connect=5))

    def local_url(self, value):
        try:
            p = urlsplit(value)
            if p.username or p.password or p.fragment or f"{p.scheme}://{p.netloc}" != self.strm_origin:
                return None
            if scoped_enabled():
                if p.query:
                    return None
                parse_path(self.route, p.path)
            else:
                if not re.fullmatch(rf"/{re.escape(self.route)}/[A-Za-z0-9_-]{{1,256}}", p.path):
                    return None
                # Do not permit query parameters to override the playback identifier.
                if p.query and not p.query.startswith("/"):
                    return None
            return f"http://127.0.0.1:{self.strm_port}{p.path}"
        except (TypeError, ValueError):
            return None

    def allowed_location(self, value):
        try:
            p = urlsplit(value)
            host = (p.hostname or "").lower()
            return (p.scheme == "https" and not p.username and not p.password and p.port in (None, 443)
                    and not any(ord(c) <= 32 or ord(c) == 127 for c in value)
                    and any(host == d or host.endswith("." + d) for d in self.download_hosts))
        except ValueError:
            return False

    @staticmethod
    def auth_headers(req):
        allowed = {b"authorization", b"x-emby-authorization", b"x-emby-token", b"x-mediabrowser-token", b"user-agent", b"cookie"}
        return [(k, v) for k, v in req.headers.raw if k.lower() in allowed]

    async def get_json(self, client, path, req, auth_query, extra=()):
        try:
            async with client.stream("GET", self.emby + path, params=list(auth_query) + list(extra),
                                     headers=self.auth_headers(req)) as resp:
                if resp.status_code != 200:
                    return None
                data = bytearray()
                async for chunk in resp.aiter_bytes():
                    data.extend(chunk)
                    if len(data) > _MAX_JSON:
                        return None
                return json.loads(data)
        except (httpx.HTTPError, ValueError, UnicodeError):
            return None

    async def item_source(self, client, req, auth_query, user, item, source):
        if not all(_ID.fullmatch(v) for v in (user, item, source)):
            return None
        result = await self.get_json(client, f"/Users/{user}/Items/{item}", req, auth_query,
                                     (("Fields", "Path,MediaSources"),))
        if not isinstance(result, dict) or str(result.get("Id")) != item or result.get("MediaType") != "Video":
            return None
        if scoped_enabled():
            matches = [s for s in result.get("MediaSources") or [] if isinstance(s, dict)
                       and str(s.get("Id")) == source
                       and str(s.get("Protocol", "")).lower() in {"http", "file"}]
            if len(matches) != 1:
                return None
            return verified_source(result, matches[0], lambda path: read_strm(self.root, path), self.local_url)
        path = result.get("Path")
        if not isinstance(path, str):
            return None
        content = read_strm(self.root, path)
        if not content or not self.local_url(content):
            return None
        matches = [s for s in result.get("MediaSources") or [] if isinstance(s, dict)
                   and str(s.get("Id")) == source and s.get("Path") == content
                   and str(s.get("Protocol", "")).lower() == "http"]
        return content if len(matches) == 1 else None

    def remember_user(self, fingerprint, user):
        if not fingerprint or not _ID.fullmatch(user):
            return
        old = self.users.get(fingerprint)
        # Ambiguous identities must not become inferred user IDs.
        if old and old[0] > time.monotonic() and old[1] != user:
            user = ""
        self.users[fingerprint] = (time.monotonic() + _GRANT_TTL, user)
        self.users.move_to_end(fingerprint)
        while len(self.users) > _MAX_GRANTS:
            self.users.popitem(last=False)

    def remembered_user(self, fingerprint):
        entry = self.users.get(fingerprint)
        if not entry or entry[0] <= time.monotonic():
            self.users.pop(fingerprint, None)
            return ""
        return entry[1]

    async def validate_user(self, client, req, auth_query, user):
        if not _ID.fullmatch(user):
            return False
        result = await self.get_json(client, f"/Users/{user}", req, auth_query)
        if not isinstance(result, dict) or str(result.get("Id") or "") != user:
            return False
        policy = result.get("Policy") or {}
        return (isinstance(policy, dict) and not policy.get("IsDisabled")
                and policy.get("EnableMediaPlayback") is not False)

    def grant(self, key, user, value):
        self.grants[key] = (time.monotonic() + _GRANT_TTL, user, value)
        self.grants.move_to_end(key)
        while len(self.grants) > _MAX_GRANTS:
            self.grants.popitem(last=False)

    async def optimize_info(self, client, req, response, item, body):
        fingerprint, auth_query = token_and_query(req)
        hint = playback_user(req, body)
        user = hint or self.remembered_user(fingerprint)
        if hint is None or not fingerprint or not _ID.fullmatch(user) or not isinstance(response, dict):
            fast_log("INFO_SKIP_IDENTITY")
            return False
        if not await self.validate_user(client, req, auth_query, user):
            fast_log("INFO_SKIP_USER")
            return False
        self.remember_user(fingerprint, user)
        changed = False
        for source in response.get("MediaSources") or []:
            if not static_source(source):
                continue
            sid = str(source.get("Id") or "")
            if not _ID.fullmatch(sid) or str(source.get("ItemId") or item) != item:
                continue
            value = await self.item_source(client, req, auth_query, user, item, sid)
            if not value or not (source_matches(source, value, lambda path: read_strm(self.root, path))
                                 if scoped_enabled() else source.get("Path") == value):
                continue
            existing = source.get("DirectStreamUrl") or ""
            if not isinstance(existing, str):
                continue
            try:
                old_query = parse_qsl(urlsplit(existing).query, keep_blank_values=True)
            except ValueError:
                continue
            keep = [(k, v) for k, v in old_query if k.lower() in {"playsessionid", "deviceid"}]
            session = response.get("PlaySessionId")
            if isinstance(session, str) and _ID.fullmatch(session) and not any(k.lower() == "playsessionid" for k, _ in keep):
                keep.append(("PlaySessionId", session))
            keep.extend(auth_query)
            prefix = "/emby" if req.url.path.lower().startswith("/emby/") else ""
            self.grant((fingerprint, item, sid), user, value)
            source["DirectStreamUrl"] = f"{prefix}/Videos/{item}/stream?" + urlencode([("MediaSourceId", sid), ("Static", "true"), ("UserId", user)] + keep)
            if scoped_enabled():
                # Managed STRMs cannot be read directly by LAN clients.
                # This is the same original byte stream, not a forced transcode.
                source["SupportsDirectPlay"] = False
                source["SupportsDirectStream"] = True
            changed = True
        fast_log("INFO_READY" if changed else "INFO_SKIP_SOURCE")
        return changed

    async def stream_fast(self, client, req, item):
        if query_value(req, "Static").lower() != "true":
            fast_log("FALLBACK_NONSTATIC")
            return None
        fingerprint, auth_query = token_and_query(req)
        if not fingerprint:
            fast_log("FALLBACK_AUTH_IDENTITY")
            return None
        sid = query_value(req, "MediaSourceId")
        # A conflicting or duplicated media-source parameter is not absence.
        sid_values = [v for k, v in req.query_params.multi_items() if k.lower() == "mediasourceid"]
        if len(sid_values) > 1 or (sid_values and not _ID.fullmatch(sid)):
            fast_log("FALLBACK_SOURCE_ID")
            return None
        key = (fingerprint, item, sid)
        grant = self.grants.get(key) if sid else None
        if grant and grant[0] <= time.monotonic():
            self.grants.pop(key, None)
            grant = None
        hinted_user = playback_user(req)
        user = grant[1] if grant else (hinted_user or self.remembered_user(fingerprint))
        if hinted_user is None or not _ID.fullmatch(user) or (hinted_user and hinted_user != user):
            fast_log("FALLBACK_USER")
            return None
        if not await self.validate_user(client, req, auth_query, user):
            fast_log("FALLBACK_USER_DENIED")
            return None
        extra = [("UserId", user)]
        if sid:
            extra.append(("MediaSourceId", sid))
        info = await self.get_json(client, f"/Items/{item}/PlaybackInfo", req, auth_query, extra)
        if not isinstance(info, dict) or info.get("ErrorCode") not in (None, "", 0, "0"):
            fast_log("FALLBACK_PLAYBACK_INFO")
            return None
        sources = info.get("MediaSources")
        if not isinstance(sources, list) or any(not isinstance(s, dict) for s in sources):
            fast_log("FALLBACK_PLAYBACK_INFO")
            return None
        if not sid:
            # Only choose implicitly if there is exactly one source in Emby's
            # authorized response, not just one source that happens to be playable.
            if len(sources) != 1:
                fast_log("FALLBACK_AMBIGUOUS_SOURCE")
                return None
            sid = str(sources[0].get("Id") or "")
            if not _ID.fullmatch(sid):
                fast_log("FALLBACK_SOURCE_ID")
                return None
            key = (fingerprint, item, sid)
        matches = [s for s in sources if str(s.get("Id") or "") == sid]
        if len(matches) != 1 or not static_source(matches[0]):
            fast_log("FALLBACK_INCOMPATIBLE_SOURCE")
            return None
        current = await self.item_source(client, req, auth_query, user, item, sid)
        if not current or not (source_matches(matches[0], current, lambda path: read_strm(self.root, path))
                               if scoped_enabled() else matches[0].get("Path") == current):
            fast_log("FALLBACK_SOURCE_UNVERIFIED")
            return None
        if grant and grant[2] != current:
            self.grants.pop(key, None)
            fast_log("DENY_SOURCE_CHANGED")
            return Response(status_code=403)
        self.remember_user(fingerprint, user)
        self.grant(key, user, current)
        fast_log("FAST_GRANT_HIT" if grant else "FAST_GRANT_RECOVERED")
        target = self.local_url(current)
        if not target:
            fast_log("FALLBACK_LOCAL_REFERENCE")
            return None
        headers = [(k, v) for k, v in req.headers.raw if k.lower() in {b"range", b"if-range", b"user-agent"}]
        header_auth = any(k.lower() in {b"authorization", b"cookie", b"x-emby-token",
            b"x-mediabrowser-token", b"x-emby-authorization", b"x-api-key",
            b"proxy-authorization"} for k, _ in req.headers.raw)
        if scoped_enabled() and header_auth:
            # The private loopback STRM listener preserves provider headers;
            # no Emby credentials or client-supplied relay header are forwarded.
            headers.append((b"x-cs-internal-relay", b"1"))
        # Do not share an Emby cookie jar with the STRM endpoint.
        local_client = self.client()
        try:
            upstream = await local_client.send(local_client.build_request(req.method, target, headers=headers), stream=True)
        except BaseException:
            await local_client.aclose()
            raise
        if upstream.status_code in (301, 302, 303, 307, 308):
            location = upstream.headers.get("location", "")
            await upstream.aclose()
            await local_client.aclose()
            if not self.allowed_location(location):
                return Response("Unapproved download destination", status_code=502)
            # Clients may retain custom authentication headers across redirects.
            # Do not issue a cross-origin 302 for header-authenticated requests.
            if header_auth:
                if scoped_enabled():
                    return Response("Private relay unavailable", status_code=502)
                return None
            fast_log("DIRECT_302")
            return Response(status_code=302, headers={"Location": location, "Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer"})
        fast_log(("RELAY_AUTH_HEADER" if header_auth else "RELAY_PROVIDER")
                 if upstream.status_code in (200, 206) else "FAST_UPSTREAM_ERROR")
        allowed = {b"content-type", b"content-length", b"content-range", b"accept-ranges", b"etag", b"last-modified", b"content-encoding"}
        await client.aclose()
        return self.stream_response(local_client, upstream, req.method, allowed)

    @staticmethod
    def stream_response(client, upstream, method, allowed=None):
        headers = clean_headers(upstream.headers.raw)
        if allowed is not None:
            headers = [(k, v) for k, v in headers if k in allowed]
            headers.append((b"cache-control", b"private, no-store"))
        async def content():
            try:
                if method != "HEAD":
                    async for chunk in upstream.aiter_raw():
                        yield chunk
            finally:
                await upstream.aclose()
                await client.aclose()
        response = StreamingResponse(content(), status_code=upstream.status_code)
        response.raw_headers = headers
        return response

    async def http(self, req):
        client = self.client()
        handed_off = False
        try:
            if scoped_enabled() and self.delete_owner is not None:
                ids = [v for k, v in req.query_params.multi_items() if k.lower() == "ids"]
                deletion = delete_route(req.method, req.url.path, ids)
                if deletion is not None:
                    return await handle_delete(self, client, req, deletion, token_and_query, read_strm)
            stream = _STREAM.fullmatch(req.url.path)
            if stream and req.method in ("GET", "HEAD"):
                result = await self.stream_fast(client, req, stream.group(1))
                if result is not None:
                    handed_off = isinstance(result, StreamingResponse)
                    return result
            info = _PLAY.fullmatch(req.url.path) if req.method in ("GET", "POST") else None
            catalog = scoped_enabled() and catalog_route(req.method, req.url.path)
            rewrite_json = bool(info or catalog)
            headers = clean_headers(req.headers.raw, request=True)
            # Never trust a client-supplied forwarding chain.
            if req.client:
                headers += [(b"x-forwarded-for", req.client.host.encode("ascii")), (b"x-forwarded-proto", req.url.scheme.encode("ascii"))]
            # Request fresh identity-encoded metadata; old ETags can retain
            # the private URL in clients' cached responses.
            if rewrite_json:
                headers = [(k, v) for k, v in headers if k not in {b"accept-encoding", b"if-none-match", b"if-modified-since"}] + [(b"accept-encoding", b"identity")]
            if info:
                body = bytearray()
                async for chunk in req.stream():
                    body.extend(chunk)
                    if len(body) > _MAX_JSON:
                        return Response(status_code=413)
                body = bytes(body)
            else:
                body = req.stream() if req.method not in ("GET", "HEAD") or req.headers.get("content-length", "0") != "0" else None
            raw_path = req.scope.get("raw_path", req.url.path.encode()).decode("ascii")
            query = req.scope.get("query_string", b"").decode("ascii")
            target = self.emby + raw_path + ("?" + query if query else "")
            upstream = await client.send(client.build_request(req.method, target, headers=headers, content=body), stream=True)
            if rewrite_json and upstream.status_code == 200 and "json" in upstream.headers.get("content-type", "").lower():
                raw = bytearray()
                async for chunk in upstream.aiter_bytes():
                    raw.extend(chunk)
                    if len(raw) > (_MAX_JSON * 4 if catalog and not info else _MAX_JSON):
                        await upstream.aclose()
                        return Response(status_code=502)
                await upstream.aclose()
                try:
                    data = json.loads(raw)
                    changed = bool(info and await self.optimize_info(client, req, data, info.group(1), body))
                    # Clients may omit UserId in PlaybackInfo after navigating
                    # their user-specific library. Learn it only from a successful
                    # authenticated user lookup, never from a naked path.
                    user_route = _USER_ROUTE.fullmatch(req.url.path) if catalog and not info else None
                    if user_route:
                        fp, aq = token_and_query(req)
                        user_id = user_route.group(1)
                        if (fp and self.remembered_user(fp) != user_id
                                and await self.validate_user(client, req, aq, user_id)):
                            self.remember_user(fp, user_id)
                    if scoped_enabled():
                        with name_lookup(self.media_names_dir, include_size=True) as lookup:
                            changed = rewrite_metadata(data, origin=self.strm_origin, route=self.route,
                                read_local=lambda path: read_strm(self.root, path), lookup=lookup) or changed
                    if changed:
                        raw = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
                except (ValueError, TypeError, UnicodeError, RecursionError):
                    if scoped_enabled():
                        return Response("Invalid media metadata", status_code=502)
                response = Response(bytes(raw), status_code=200)
                response.raw_headers = [(k, v) for k, v in clean_headers(upstream.headers.raw) if k not in {b"content-length", b"content-encoding", b"etag", b"content-md5"}] + [(b"content-length", str(len(raw)).encode())]
                return response
            handed_off = True
            return self.stream_response(client, upstream, req.method)
        except (httpx.HTTPError, OSError, ValueError):
            return Response("Upstream unavailable", status_code=502)
        finally:
            if not handed_off:
                await client.aclose()

    async def ws(self, ws):
        # The dependency websocket-client is already in MoviePilot's pyproject.
        import websocket
        conn = None
        accepted = False
        try:
            # Fixed upstream origin; never forward a client-selected host.
            p = urlsplit(self.emby)
            target = ("wss" if p.scheme == "https" else "ws") + "://" + p.netloc + ws.url.path
            if ws.url.query:
                target += "?" + ws.url.query
            allowed = {b"authorization", b"x-emby-authorization", b"x-emby-token", b"x-mediabrowser-token", b"cookie", b"user-agent"}
            headers = [f"{k.decode()}: {v.decode('latin1')}" for k, v in ws.headers.raw if k.lower() in allowed]
            conn = await asyncio.to_thread(websocket.create_connection, target, timeout=5,
                                           header=headers, subprotocols=ws.scope.get("subprotocols") or None,
                                           http_no_proxy=[p.hostname], suppress_origin=True)
            await ws.accept(subprotocol=conn.getsubprotocol() or None)
            accepted = True
            conn.settimeout(1)
            async def from_client():
                while True:
                    message = await ws.receive()
                    if message["type"] == "websocket.disconnect":
                        return
                    if message.get("text") is not None:
                        await asyncio.to_thread(conn.send, message["text"], websocket.ABNF.OPCODE_TEXT)
                    elif message.get("bytes") is not None:
                        await asyncio.to_thread(conn.send, message["bytes"], websocket.ABNF.OPCODE_BINARY)
            async def from_server():
                while True:
                    try:
                        op, data = await asyncio.to_thread(conn.recv_data)
                    except websocket.WebSocketTimeoutException:
                        continue
                    if op == websocket.ABNF.OPCODE_TEXT:
                        await ws.send_text(data.decode() if isinstance(data, bytes) else data)
                    elif op == websocket.ABNF.OPCODE_BINARY:
                        await ws.send_bytes(data)
                    elif op == websocket.ABNF.OPCODE_CLOSE:
                        return
            tasks = [asyncio.create_task(from_client()), asyncio.create_task(from_server())]
            try:
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        except (OSError, websocket.WebSocketException, WebSocketDisconnect, RuntimeError):
            pass
        finally:
            if conn:
                await asyncio.to_thread(conn.close, timeout=1)
            try:
                await ws.close(code=1000 if accepted else 1011)
            except (RuntimeError, WebSocketDisconnect):
                pass

    async def __call__(self, scope, receive, send):
        marker = _GATEWAY_REQUEST.set(True)
        try:
            await self.dispatch(scope, receive, send)
        finally:
            _GATEWAY_REQUEST.reset(marker)

    async def dispatch(self, scope, receive, send):
        if scope["type"] == "http":
            req = Request(scope, receive)
            response = await self.http(req)
            await response(scope, receive, send)
        elif scope["type"] == "websocket":
            await self.ws(WebSocket(scope, receive, send))
        elif scope["type"] == "lifespan":
            while True:
                message = await receive()
                if message["type"] == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
                elif message["type"] == "lifespan.shutdown":
                    await send({"type": "lifespan.shutdown.complete"})
                    return


class GatewayServer:
    def __init__(self, app, port):
        self.socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self.socket.bind(("0.0.0.0", port))
            self.socket.listen(128)
        except BaseException:
            self.socket.close()
            raise
        self.server = uvicorn.Server(uvicorn.Config(app, access_log=False, proxy_headers=False,
            server_header=False, log_level="warning", lifespan="off", timeout_graceful_shutdown=3))
        self.log_filter = _GatewayLogFilter()
        names = {"httpx", "httpcore", "httpcore.connection", "httpcore.connection_pool", "httpcore.http11", "httpcore.http2", "httpcore.proxy", "httpcore.socks", "websocket"}
        self.filtered_loggers = [logging.getLogger(name) for name in names]
        for log in self.filtered_loggers:
            log.addFilter(self.log_filter)
        self.thread = threading.Thread(target=self._run, name="cloudsubscribe-emby-gateway", daemon=True)
        self.thread.start()

    def _run(self):
        try:
            self.server.run(sockets=[self.socket])
        finally:
            self.socket.close()
            for log in self.filtered_loggers:
                log.removeFilter(self.log_filter)

    def stop(self):
        self.server.should_exit = True
        self.thread.join(timeout=5)
        if self.thread.is_alive():
            self.server.force_exit = True
            self.thread.join(timeout=2)


def start_for(owner):
    if os.getenv("CS_EMBY_GATEWAY", "0") != "1":
        return None
    config = owner._applied_config or {}
    listener = getattr(owner, "_strm_proxy_server", None)
    if not config.get("strm_proxy_enabled") or not listener or not listener.running:
        raise RuntimeError("STRM listener not available")
    port = int(os.getenv("CS_EMBY_GATEWAY_PORT", "8097"))
    if port in (3000, 8096, listener.port) or not 1 <= port <= 65535:
        raise ValueError("invalid gateway port")
    app = Gateway(os.getenv("CS_EMBY_ORIGIN", "http://emby:8096"),
        os.getenv("CS_EMBY_STRM_ORIGIN", f"http://moviepilot:{listener.port}"), listener.port,
        os.getenv("CS_EMBY_STRM_ROOT", "/strm"), str(config.get("strm_proxy_route") or "d"),
        configured_hosts() if hardened_downloads() else os.getenv("CS_EMBY_DOWNLOAD_HOSTS", "").split(","),
        delete_owner=owner, media_names_dir=owner.get_data_path() if scoped_enabled() else None)
    return GatewayServer(app, port)
