"""Readable media paths backed by the existing authenticated playback boundary."""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import re
from urllib.parse import quote

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESSIV

_ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
_TICKET = re.compile(r"[A-Za-z0-9_-]{24,4096}\Z")


def _identifier(value):
    return isinstance(value, str) and bool(_ID.fullmatch(value))


def _token(value):
    return (isinstance(value, str) and 0 < len(value) <= 2048
            and all(33 <= ord(c) <= 126 for c in value))


def valid_filename(value):
    try:
        return (isinstance(value, str) and bool(value.strip()) and value not in {".", ".."}
                and not any(c in value for c in ("/", "\\"))
                and not any(ord(c) < 32 or ord(c) == 127 for c in value)
                and len(value.encode("utf-8")) <= 255)
    except UnicodeError:
        return False


def _cipher(secret):
    if not isinstance(secret, bytes) or len(secret) != 32:
        raise ValueError("Named media key unavailable")
    return AESSIV(hmac.digest(secret, b"cloudsubscribe/emby-named-media/v1", hashlib.sha512))


def _associated(item_id, filename):
    return [b"cloudsubscribe/emby-named-media/v1", item_id.encode("ascii"), filename.encode("utf-8")]


def named_path(secret, item_id, sid, token, filename):
    if not (_identifier(item_id) and _identifier(sid) and _token(token) and valid_filename(filename)):
        return None
    payload = json.dumps([sid, token], ensure_ascii=True, separators=(",", ":")).encode("ascii")
    try:
        raw = _cipher(secret).encrypt(payload, _associated(item_id, filename))
    except (ValueError, TypeError):
        return None
    ticket = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    if not _TICKET.fullmatch(ticket):
        return None
    return f"/emby/cs-media/{item_id}/{ticket}/{quote(filename, safe='')}"


def open_named_path(secret, item_id, ticket, filename):
    if not (_identifier(item_id) and isinstance(ticket, str) and _TICKET.fullmatch(ticket)
            and valid_filename(filename)):
        return None
    try:
        raw = base64.b64decode(ticket + "=" * (-len(ticket) % 4), altchars=b"-_", validate=True)
        if base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=") != ticket:
            return None
        sid, token = json.loads(_cipher(secret).decrypt(raw, _associated(item_id, filename)))
        if _identifier(sid) and _token(token):
            return sid, token
    except (InvalidTag, ValueError, TypeError, binascii.Error, UnicodeError):
        pass
    return None
