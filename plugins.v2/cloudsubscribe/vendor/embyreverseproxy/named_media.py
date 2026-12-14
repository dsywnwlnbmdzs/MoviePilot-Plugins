"""Readable media paths backed by the existing authenticated playback boundary."""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import re
from urllib.parse import quote, unquote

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


def client_family(request):
    """Use client identification only for presentation, never authorization."""
    if request is None:
        return ""
    values = [request.headers.get("user-agent", "")]
    fields = {"x-emby-client", "x-mediabrowser-client", "client"}
    values.extend(v for k, v in request.headers.items() if k.lower() in fields)
    values.extend(v for k, v in request.query_params.multi_items() if k.lower() in fields)
    for header in ("authorization", "x-emby-authorization"):
        for value in request.headers.getlist(header):
            values.extend(re.findall(r'\bClient\s*=\s*"([^"\r\n]+)"', value, re.I))
    found = set()
    for value in values:
        found.update(re.findall(r"\b(infuse|senplayer)\b", value.lower()))
    return next(iter(found)) if len(found) == 1 else ""


def readable_iri(path):
    """Render the named path in a JSON DTO, not as an HTTP Location header.

    Decode just the last segment once. Keep URL structural delimiters escaped,
    so a filename cannot change the target, query or fragment. HTTP clients
    encode the Unicode/space representation when sending the request.
    """
    if not path.startswith("/emby/cs-media/"):
        return path
    prefix, _, tail = path.rpartition("/")
    try:
        name = unquote(tail, errors="strict")
    except UnicodeError:
        return path
    if not valid_filename(name):
        return path
    safe = "-._~!$&'()*+,;=:@[] "
    rendered = "".join(c if (c.isascii() and (c.isalnum() or c in safe))
                       or (not c.isascii() and c.isprintable()) else quote(c, safe="")
                       for c in name)
    return prefix + "/" + rendered


def media_label(drive, filename):
    if not valid_filename(filename) or drive not in {"115", "quark"}:
        return None
    label = ("115" if drive == "115" else "\u5938\u514b") + " - " + filename
    return label if valid_filename(label) else filename


def catalog_display_path(family, absolute, drive, filename):
    # SenPlayer's catalog details print the whole Path verbatim. Preserve the
    # authenticated DirectStreamUrl and real PlaybackInfo Path separately.
    if family == "senplayer":
        return media_label(drive, filename) or absolute
    return absolute
