"""Lifecycle and scoped deletion support for the vendored DDSRem proxy.

The former custom media routing and playback-grant gateway have been removed.
"""
from __future__ import annotations

import hashlib
import ipaddress
import logging
import json
import os
import re
import socket
import stat
import threading
from contextvars import ContextVar
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import httpx
import uvicorn
from starlette.requests import Request
from ...utils.account_strm import enabled as scoped_enabled, parse_path
from ...utils.download_guard import enabled as hardened_downloads, configured_hosts
from .emby_delete import delete_route, handle_delete

_HOP = {b"connection", b"keep-alive", b"proxy-authenticate", b"proxy-authorization", b"te", b"trailer", b"transfer-encoding", b"upgrade"}
_AUTH_KEYS = {"api_key", "x-emby-token", "x-mediabrowser-token"}
_MAX_JSON = 8 * 1024 * 1024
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


class DeletionSupport:
    def __init__(self, emby_origin, strm_origin, strm_port, root, route, download_hosts, *, transport=None, delete_owner=None, media_names_dir=None):
        self.emby = origin(emby_origin)
        self.strm_origin = origin(strm_origin)
        self.strm_port = int(strm_port)
        self.root = Path(root).absolute()
        if not self.root.is_dir() or self.root.is_symlink():
            raise ValueError("invalid STRM root")
        if not 1 <= self.strm_port <= 65535:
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


class PrivateProxy:
    def __init__(self, app, deletion):
        self.app, self.deletion = app, deletion

    async def __call__(self, scope, receive, send):
        marker = _GATEWAY_REQUEST.set(True)
        try:
            if scope["type"] == "http":
                req = Request(scope, receive)
                ids = [v for k, v in req.query_params.multi_items() if k.lower() == "ids"]
                item = delete_route(req.method, req.url.path, ids)
                if item is not None:
                    async with self.deletion.client() as client:
                        response = await handle_delete(self.deletion, client, req, item,
                                                       token_and_query, read_strm)
                    return await response(scope, receive, send)
            await self.app(scope, receive, send)
        finally:
            _GATEWAY_REQUEST.reset(marker)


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
            server_header=False, log_level="warning", lifespan="on", timeout_graceful_shutdown=3))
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
    if not scoped_enabled() or not hardened_downloads():
        raise RuntimeError("The managed Emby 302 proxy requires signed STRM and download policy")
    config = owner._applied_config or {}
    listener = getattr(owner, "_strm_proxy_server", None)
    if not config.get("strm_proxy_enabled") or not listener or not listener.running:
        raise RuntimeError("STRM listener not available")
    port = int(os.getenv("CS_EMBY_GATEWAY_PORT", "8097"))
    if port in (3000, 8096, listener.port) or not 1 <= port <= 65535:
        raise ValueError("invalid proxy port")
    from .emby302 import ManagedPlayback
    from ...vendor.embyreverseproxy.upstream_proxy import create_app
    emby = origin(os.getenv("CS_EMBY_ORIGIN", "http://emby:8096"))
    strm_origin = origin(config.get("strm_base_url") or f"http://moviepilot:{listener.port}")
    root = Path(os.getenv("CS_EMBY_STRM_ROOT", "/strm"))
    route = str(config.get("strm_proxy_route") or "d")
    deletion = DeletionSupport(emby, strm_origin, listener.port, root, route,
        configured_hosts(), delete_owner=owner)
    managed = ManagedPlayback(owner, emby, route, root, strm_origin, read_strm)
    app = create_app(emby, managed_playback=managed,
                     external_player_url=os.getenv("CS_EMBY_EXTERNAL_PLAYERS", "1") == "1")
    return GatewayServer(PrivateProxy(app, deletion), port)
