"""Reuse the host MoviePilot 115 OpenAPI authorization for playback and account verification.

No additional AppID, OAuth session, refresh-token storage or fallback account.
The v3 native client owns token refresh, request limiting and risk cooldown.
"""
from __future__ import annotations

import hashlib
import re
import threading
import time
from urllib.parse import parse_qs, urlsplit


class NativeOpenError(RuntimeError):
    """Only sanitized, user-actionable errors cross the plugin boundary."""


def cookie_account(cookies):
    values = {part.strip().partition("=")[2].split("_", 1)[0]
              for part in str(cookies or "").split(";")
              if part.strip().partition("=")[0] == "UID"}
    if len(values) != 1:
        raise NativeOpenError("115 Cookie 账号身份无法确认")
    value = next(iter(values))
    if not value.isascii() or not value.isdigit() or int(value) <= 0:
        raise NativeOpenError("115 Cookie 账号身份无效")
    return value


def _storages():
    # Import lazily: the existing Cookie mode and plugin schema must still load
    # on hosts without the v3 native storage-instance contract.
    from app.application.storage import StorageHelper
    return [item for item in StorageHelper.get_storagies()
            if item.type == "u115" and item.id]


def storage_options():
    try:
        return [{"title": item.name or "115 网盘", "value": str(item.id)}
                for item in _storages()]
    except Exception:
        return []


def _native_storage(storage_id):
    from app.modules.filemanager.storages.u115 import U115Pan
    items = [item for item in _storages() if item.id == storage_id]
    if len(items) != 1:
        raise NativeOpenError("请在 MP 存储管理中添加115网盘并选择准确的存储实例")
    item = items[0]
    if not (item.config or {}).get("refresh_token"):
        raise NativeOpenError("MP 115 存储尚未扫码授权，请先完成原生授权")
    # Match MP's own constructor convention and its rate/cooldown singleton.
    return U115Pan() if item.id == item.type else U115Pan(item.id)


def _header_ua(value):
    # Empty is an explicit UA, not a request for the HTTP client's default.
    if (not isinstance(value, str) or len(value) > 1024
            or any(ord(c) < 32 or ord(c) == 127 or ord(c) > 255 for c in value)):
        raise NativeOpenError("播放器 User-Agent 无效")
    return value


def _download_url(data, pickcode, account, user_agent):
    if not isinstance(data, dict) or len(data) != 1:
        raise NativeOpenError("115 OpenAPI 未返回唯一播放文件")
    item = next(iter(data.values()))
    if not isinstance(item, dict):
        raise NativeOpenError("115 OpenAPI 播放响应不完整")
    returned = item.get("pick_code") or item.get("pickcode")
    if returned and str(returned) != pickcode:
        raise NativeOpenError("115 OpenAPI 返回的文件身份不匹配")
    nested = item.get("url")
    url = nested.get("url") if isinstance(nested, dict) else None
    if not isinstance(url, str) or not url or any(ord(c) <= 32 or ord(c) == 127 for c in url) or "\\" in url:
        raise NativeOpenError("115 OpenAPI 未返回有效播放地址")
    try:
        parsed = urlsplit(url)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username
                or parsed.password or parsed.fragment or parsed.port not in (None, 443)):
            raise ValueError()
        params = parse_qs(parsed.query, keep_blank_values=True)
    except (ValueError, TypeError):
        raise NativeOpenError("115 OpenAPI 播放地址不符合 HTTPS 规则") from None
    if "u" in params and params["u"] != [account]:
        raise NativeOpenError("115 OpenAPI 播放地址的账号身份不匹配")
    flags = params.get("f", ["0"])
    if len(flags) != 1 or flags[0] not in ("", "0", "1"):
        raise NativeOpenError("115 OpenAPI 返回需要额外授权的直链，已停止")
    return url, {"User-Agent": user_agent}, params


class NativeOpenPlayback:
    """Reuse one bounded per-plugin cache, segregated by account/token/UA/file."""

    def __init__(self, storage_lookup=None, clock=None):
        self._storage_lookup = storage_lookup or _native_storage
        self._clock = clock or time.time
        self._lock = threading.RLock()
        self._verified = {}
        self._links = {}

    @staticmethod
    def _token(storage):
        token = storage.access_token  # native refresh lock and persistence
        if not isinstance(token, str) or not token or "\r" in token or "\n" in token:
            raise NativeOpenError("MP 115 授权不可用，请在 MP 存储管理重新扫码")
        return token

    @staticmethod
    def _call(storage, token, method, path, ua, **kwargs):
        # v3's native _request_api accepts per-request headers. Do not mutate
        # its shared RequestUtils headers or session UA, and never expose tokens
        # to STRM or CDN clients. Restrict calls to the two official endpoints.
        if (method, path) not in {("GET", "/open/user/info"), ("POST", "/open/ufile/downurl")}:
            raise NativeOpenError("不支持的115开放平台操作")
        if storage.base_url != "https://proapi.115.com":
            raise NativeOpenError("MP 115 开放平台地址不符合预期")
        return storage._request_api(
            method, path, "data",
            headers={"Authorization": "Bearer " + token, "User-Agent": ua,
                     "Content-Type": "application/x-www-form-urlencoded"},
            allow_redirects=False, **kwargs,
        )

    def resolve(self, storage_id, account, pickcode, user_agent, *, allow_cache=True):
        storage_id = str(storage_id or "")
        account = str(account or "")
        pickcode = str(pickcode or "")
        user_agent = _header_ua(user_agent)
        if not storage_id or not re.fullmatch(r"[0-9]+", account) or not re.fullmatch(r"[A-Za-z0-9]{1,128}", pickcode):
            raise NativeOpenError("115 OpenAPI 存储、账号或文件标识无效")
        with self._lock:
            try:
                storage = self._storage_lookup(storage_id)
                token = self._token(storage)
                digest = hashlib.sha256(token.encode()).digest()
                identity_key = (storage_id, account, digest)
                now = self._clock()
                self._verified = {k: v for k, v in self._verified.items() if v > now}
                self._links = {k: v for k, v in self._links.items() if v[2] > now}
                # Check identity against the exact authorized MP instance,
                # including after any native token rotation.
                if identity_key not in self._verified:
                    info = self._call(storage, token, "GET", "/open/user/info", user_agent)
                    if not isinstance(info, dict) or str(info.get("user_id") or "") != account:
                        raise NativeOpenError("MP OpenAPI 与插件 Cookie 必须是同一个115账号")
                    if self._token(storage) != token:
                        raise NativeOpenError("MP 授权已变更，请重新播放")
                    if len(self._verified) >= 32:
                        self._verified.clear()
                    self._verified[identity_key] = now + 120
                key = (*identity_key, pickcode, user_agent)
                if allow_cache and key in self._links:
                    url, headers, _ = self._links[key]
                    if self._token(storage) != token:
                        raise NativeOpenError("MP 授权已变更，请重新播放")
                    return url, dict(headers)
                data = self._call(storage, token, "POST", "/open/ufile/downurl", user_agent,
                                  data={"pick_code": pickcode})
                if self._token(storage) != token:
                    raise NativeOpenError("MP 授权已变更，请重新播放")
                url, headers, params = _download_url(data, pickcode, account, user_agent)
                # Cache only explicitly unlimited, time-bounded CDN links.
                if allow_cache and params.get("c") == ["0"]:
                    try:
                        expiry = min(now + 60, float(params.get("t", ["0"])[0]) - 15)
                    except (ValueError, TypeError):
                        expiry = 0
                    if expiry > self._clock():
                        if len(self._links) >= 256:
                            self._links.clear()
                        self._links[key] = (url, dict(headers), expiry)
                return url, headers
            except NativeOpenError:
                raise
            except Exception:
                raise NativeOpenError("MP 115 OpenAPI 取链失败，请检查授权或风控状态") from None

def storage_account(storage_id):
    """用实际执行改名操作的 MP 实例确认账号，凭据只在原生驱动内使用。"""
    storage = _native_storage(storage_id)
    token = NativeOpenPlayback._token(storage)
    info = NativeOpenPlayback._call(storage, token, "GET", "/open/user/info", "MoviePilot")
    uid = str(info.get("user_id") or "") if isinstance(info, dict) else ""
    if not uid.isascii() or not uid.isdigit() or int(uid) <= 0 or NativeOpenPlayback._token(storage) != token:
        raise NativeOpenError("MP 115 存储身份校验失败")
    return uid
