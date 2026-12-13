"""Private, signed STRM references bound to a verified drive account."""
from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
import stat
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

DRIVE_NAMES = {"115": "Drive-115", "quark": "Drive-Quark"}
_ROUTE = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
_TAG = re.compile(r"[a-f0-9]{32}\Z")
_FILE = re.compile(r"[A-Za-z0-9_-]{1,256}\Z")
_SIG = re.compile(r"[a-f0-9]{64}\Z")
_UID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")


class ScopeError(ValueError):
    pass


def enabled():
    return os.getenv("CS_SCOPED_STRM", "") == "1"


def identity(*values):
    """Accept only one consistent nonempty account ID, never a display name."""
    found = set()
    for value in values:
        if value is None or value == "":
            continue
        if isinstance(value, bool) or not isinstance(value, (str, int)):
            raise ScopeError("Invalid account identity")
        value = str(value)
        if value == "0" or not _UID.fullmatch(value):
            raise ScopeError("Invalid account identity")
        found.add(value)
    if len(found) != 1:
        raise ScopeError("Account identity missing or ambiguous")
    return next(iter(found))


def load_key(directory):
    """Generate a persistent private key once; never replace an existing key."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    if directory.is_symlink():
        raise ScopeError("Invalid signing key directory")
    path = directory / "strm-signing.key"
    if not path.exists():
        fd, tmp = tempfile.mkstemp(prefix=".strm-key-", dir=directory)
        try:
            with os.fdopen(fd, "wb") as output:
                output.write(secrets.token_bytes(32))
                output.flush()
                os.fsync(output.fileno())
            try:
                os.link(tmp, path, follow_symlinks=False)
            except FileExistsError:
                pass
        finally:
            os.unlink(tmp)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        st = os.fstat(fd)
        if (not stat.S_ISREG(st.st_mode) or st.st_mode & 0o077
                or st.st_uid != os.geteuid() or st.st_size != 32):
            raise ScopeError("Invalid STRM signing key permissions or format")
        key = os.read(fd, 33)
        if len(key) != 32:
            raise ScopeError("Invalid STRM signing key")
        return key
    finally:
        os.close(fd)


def _mac(key, *fields):
    if not isinstance(key, bytes) or len(key) != 32:
        raise ScopeError("STRM signing key unavailable")
    return hmac.new(key, "\0".join(fields).encode("ascii"), hashlib.sha256).hexdigest()


def binding(key, drive, account):
    if drive not in DRIVE_NAMES:
        raise ScopeError("Unsupported scoped drive")
    return _mac(key, "account-v1", drive, identity(account))[:32]


def _validate_fields(route, drive, tag, file_id):
    if (not _ROUTE.fullmatch(route) or drive not in DRIVE_NAMES
            or not _TAG.fullmatch(tag) or not _FILE.fullmatch(file_id)):
        raise ScopeError("Invalid scoped STRM fields")


def sign_path(key, route, drive, tag, file_id):
    _validate_fields(route, drive, tag, file_id)
    sig = _mac(key, "playback-v1", route, drive, tag, file_id)
    return f"/{route}/v1/{drive}/{tag}/{file_id}/{sig}"


def parse_path(route, path):
    parts = path.split("/")
    if len(parts) != 7 or parts[:3] != ["", route, "v1"]:
        raise ScopeError("Invalid scoped STRM route")
    drive, tag, file_id, sig = parts[3:]
    _validate_fields(route, drive, tag, file_id)
    if not _SIG.fullmatch(sig):
        raise ScopeError("Invalid scoped STRM signature")
    return drive, tag, file_id, sig


def resolve_path(key, route, path, registry):
    drive, tag, file_id, sig = parse_path(route, path)
    expected = _mac(key, "playback-v1", route, drive, tag, file_id)
    if not hmac.compare_digest(sig, expected):
        raise ScopeError("Invalid scoped STRM signature")
    try:
        provider = registry.get(drive)
    except (AttributeError, KeyError):
        raise ScopeError("Requested drive is not connected") from None
    current = getattr(provider, "playback_binding", "")
    if not current or not hmac.compare_digest(tag, current):
        raise ScopeError("Requested account is not connected")
    return provider, file_id


def account_root(root, drive, tag):
    _validate_fields("d", drive, tag, "file")
    root = Path(root)
    if not root.is_absolute() or ".." in root.parts or root.is_symlink():
        raise ScopeError("Invalid local STRM root")
    drive_root = root / DRIVE_NAMES[drive]
    result = drive_root / ("Account-" + tag)
    if drive_root.is_symlink() or result.is_symlink():
        raise ScopeError("Invalid account STRM directory")
    return result


def validate_origin(base, port):
    try:
        p = urlsplit(base)
        if (p.scheme not in ("http", "https") or not p.hostname or p.username or p.password
                or p.path not in ("", "/") or p.query or p.fragment
                or not 1 <= int(port) <= 65535 or p.port != int(port)):
            raise ScopeError("Invalid scoped STRM listener origin")
        return f"{p.scheme}://{p.netloc}"
    except (ValueError, TypeError):
        raise ScopeError("Invalid scoped STRM listener origin") from None
