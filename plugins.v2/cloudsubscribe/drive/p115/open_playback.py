"""Optional 115 OpenAPI playback authorization; Cookie transfer stays unchanged."""
from __future__ import annotations

import base64
import hashlib
import re
import secrets
import threading
import time
from urllib.parse import parse_qs, urlsplit

import requests

_AUTH_URL = "https://qrcodeapi.115.com"
_API_URL = "https://proapi.115.com"
_STORAGE_KEY = "p115_open_auth_session"
_COMPONENT_LOCK = threading.RLock()
_SCAN_TTL = 300
_LINK_TTL = 60


class OpenAPIError(RuntimeError):
    """Sanitized upstream failure; never include a token or response body."""

    def __init__(self, message, http_status=0):
        super().__init__(message)
        self.http_status = http_status


def _cookie_account(cookie):
    for part in str(cookie or "").split(";"):
        key, _, value = part.strip().partition("=")
        if key == "UID":
            uid = value.split("_", 1)[0]
            return uid if uid.isdigit() else ""
    return ""


def _request(method, base, path, *, payload=None, token="", user_agent=""):
    headers = {}
    if token:
        headers["Authorization"] = "Bearer " + token
    if user_agent:
        headers["User-Agent"] = user_agent
    try:
        response = requests.request(
            method, base + path, headers=headers,
            params=payload if method == "GET" else None,
            data=payload if method == "POST" else None,
            timeout=(8, 15), allow_redirects=False,
        )
        if response.status_code != 200:
            raise OpenAPIError(f"115 OpenAPI HTTP {response.status_code}", response.status_code)
        body = response.json()
    except OpenAPIError:
        raise
    except (requests.RequestException, ValueError):
        raise OpenAPIError("115 OpenAPI 网络请求或响应解析失败") from None
    if not isinstance(body, dict) or body.get("state") not in (True, 1, "1"):
        code = str(body.get("code") or body.get("errno") or "") if isinstance(body, dict) else ""
        code = code if code.isdigit() else "unknown"
        raise OpenAPIError(f"115 OpenAPI 请求未成功（{code}）")
    data = body.get("data")
    if not isinstance(data, dict):
        raise OpenAPIError("115 OpenAPI 响应数据不完整")
    return data


def open_playback(owner):
    """Use one service per plugin owner for QR state and token refresh locking."""
    with _COMPONENT_LOCK:
        return owner._get_component(P115OpenPlayback)


class P115OpenPlayback:
    """Server-side PKCE and account-bound, opt-in playback link resolver."""

    def __init__(self, owner):
        self.owner = owner
        self.lock = threading.RLock()
        self.pending = {}
        self.links = {}

    def _settings(self):
        config = self.owner.get_config() or {}
        app_id = str(config.get("p115_open_app_id") or "").strip()
        account = _cookie_account(config.get("cookies"))
        return config, app_id, account

    def enabled(self):
        return (self.owner.get_config() or {}).get("p115_open_playback") is True

    def _identity(self):
        _, app_id, account = self._settings()
        if not re.fullmatch(r"[0-9]{1,20}", app_id):
            raise OpenAPIError("请先保存已获许可的115开放平台 AppID")
        if not account:
            raise OpenAPIError("请先配置同一115账号的 Cookie（用于转存和整理）")
        return app_id, account

    def create_qrcode(self):
        with self.lock:
            app_id, account = self._identity()
            now = time.time()
            self.pending = {k: v for k, v in self.pending.items() if v["expires"] > now}
            if len(self.pending) >= 4:
                raise OpenAPIError("已有扫码会话，请先完成或等待过期")
            verifier = secrets.token_hex(48)
            challenge = base64.b64encode(hashlib.sha256(verifier.encode()).digest()).decode()
            data = _request("POST", _AUTH_URL, "/open/authDeviceCode", payload={
                "client_id": app_id, "code_challenge": challenge,
                "code_challenge_method": "sha256",
            })
            if not all(data.get(k) for k in ("uid", "time", "sign", "qrcode")):
                raise OpenAPIError("115 OpenAPI 二维码参数不完整")
            handle = "open-" + secrets.token_urlsafe(24)
            self.pending[handle] = {
                "uid": data["uid"], "time": data["time"], "sign": data["sign"],
                "verifier": verifier, "app_id": app_id, "account": account,
                "expires": now + _SCAN_TTL,
            }
            return {
                "uid": handle, "time": str(data["time"]), "sign": "server",
                "client_type": "openapi", "channel_name": "OpenAPI PKCE",
                "qr_url": data["qrcode"], "interval": 2,
            }

    def check_qrcode(self, handle):
        with self.lock:
            session = self.pending.get(handle)
            if not session or session["expires"] <= time.time():
                self.pending.pop(handle, None)
                return {"status": "expired", "message": "二维码已过期"}
            if self._identity() != (session["app_id"], session["account"]):
                self.pending.pop(handle, None)
                raise OpenAPIError("账号或 AppID 已变更，请重新扫码")
            data = _request("GET", _AUTH_URL, "/get/status/", payload={
                key: session[key] for key in ("uid", "time", "sign")
            })
            status = str(data.get("status"))
            if status == "0":
                return {"status": "waiting", "message": "等待扫码"}
            if status == "1":
                return {"status": "scanned", "message": "已扫码，等待确认"}
            if status in ("-1", "-2"):
                self.pending.pop(handle, None)
                return {"status": "expired" if status == "-1" else "cancelled",
                        "message": "二维码已结束，请重新扫码"}
            if status != "2":
                raise OpenAPIError("115 OpenAPI 返回未知扫码状态")
            # A device code must not be exchanged more than once, even after a timeout.
            self.pending.pop(handle, None)
            tokens = _request("POST", _AUTH_URL, "/open/deviceCodeToToken", payload={
                "uid": session["uid"], "code_verifier": session["verifier"],
            })
            record = self._record(tokens, session["app_id"], session["account"])
            info = _request("GET", _API_URL, "/open/user/info", token=record["access_token"])
            if str(info.get("user_id") or "") != session["account"]:
                raise OpenAPIError("OpenAPI 与 Cookie 必须授权同一个115账号")
            if self._identity() != (session["app_id"], session["account"]):
                raise OpenAPIError("账号或 AppID 已变更，请重新扫码")
            self.owner.save_data(_STORAGE_KEY, record)
            self.links.clear()
            return {"status": "success", "message": "115 OpenAPI 播放授权成功"}

    @staticmethod
    def _record(tokens, app_id, account):
        access = str(tokens.get("access_token") or "")
        refresh = str(tokens.get("refresh_token") or "")
        try:
            expires = int(tokens.get("expires_in") or 0)
        except (ValueError, TypeError):
            expires = 0
        if not access or not refresh or expires <= 60:
            raise OpenAPIError("115 OpenAPI 未返回完整授权凭据")
        return {"access_token": access, "refresh_token": refresh,
                "expires_at": time.time() + expires,
                "app_id": app_id, "account": account, "blocked": False}

    def _credentials(self, app_id, account, force=False):
        record = self.owner.get_data(_STORAGE_KEY) or {}
        if (record.get("app_id") != app_id or record.get("account") != account
                or record.get("blocked") or not record.get("refresh_token")
                or not record.get("access_token")):
            raise OpenAPIError("115 OpenAPI 播放授权未配置或已失效，请重新扫码")
        if not force and float(record.get("expires_at") or 0) > time.time() + 60:
            return record
        # Refresh tokens are single-use. Persist an in-flight marker before consuming
        # one, so an uncertain response/restart never replays the old refresh token.
        self.owner.save_data(_STORAGE_KEY, {**record, "blocked": True})
        self.links.clear()
        try:
            data = _request("POST", _AUTH_URL, "/open/refreshToken", payload={
                "refresh_token": record["refresh_token"],
            })
            new_record = self._record(data, app_id, account)
            self.owner.save_data(_STORAGE_KEY, new_record)
        except Exception:
            raise OpenAPIError("115 OpenAPI 刷新未确认，请重新扫码授权") from None
        return new_record

    @staticmethod
    def _download(record, pickcode, user_agent):
        data = _request("POST", _API_URL, "/open/ufile/downurl",
                        payload={"pick_code": pickcode}, token=record["access_token"],
                        user_agent=user_agent)
        for item in data.values():
            if not isinstance(item, dict) or str(item.get("pick_code") or "") != pickcode:
                continue
            nested = item.get("url")
            url = str(nested.get("url") or "") if isinstance(nested, dict) else ""
            try:
                parsed = urlsplit(url)
            except ValueError:
                continue
            if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
                continue
            params = parse_qs(parsed.query)
            flags = params.get("f", ["0"])[0]
            if flags not in ("", "0", "1") or (flags == "1" and not user_agent):
                raise OpenAPIError("115 OpenAPI 直链需要额外请求凭据，不能安全302直连")
            return url, params
        raise OpenAPIError("115 OpenAPI 未返回匹配的可用播放直链")

    def resolve(self, pickcode, user_agent):
        pickcode = str(pickcode or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9]{1,64}", pickcode):
            raise OpenAPIError("115 播放标识不合法")
        user_agent = str(user_agent or "")
        if len(user_agent) > 1024 or "\\r" in user_agent or "\\n" in user_agent:
            raise OpenAPIError("播放器 User-Agent 不合法")
        with self.lock:
            app_id, account = self._identity()
            record = self._credentials(app_id, account)
            now = time.time()
            key = (app_id, account, pickcode, user_agent)
            self.links = {k: v for k, v in self.links.items() if v[1] > now}
            if key in self.links:
                return self.links[key][0], {}
            try:
                url, params = self._download(record, pickcode, user_agent)
            except OpenAPIError as error:
                # Do not switch accounts/drivers or retry rate/permission errors.
                if error.http_status != 401:
                    raise
                record = self._credentials(app_id, account, force=True)
                url, params = self._download(record, pickcode, user_agent)
            if self._identity() != (app_id, account) or not self.enabled():
                raise OpenAPIError("115 播放配置已变更，请重试")
            # Cache only links explicitly permitting unlimited opens and with a
            # usable expiration timestamp. Never cache bearer tokens in URLs.
            if params.get("c", [""])[0] == "0":
                try:
                    expires = min(float(params.get("t", ["0"])[0]) - 15, now + _LINK_TTL)
                except (TypeError, ValueError):
                    expires = 0
                if expires > now:
                    if len(self.links) >= 256:
                        self.links.clear()
                    self.links[key] = (url, expires)
            return url, {}
