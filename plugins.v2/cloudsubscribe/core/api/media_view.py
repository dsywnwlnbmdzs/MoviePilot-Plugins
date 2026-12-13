"""Client-facing names for managed STRM media. Never authorizes playback."""
from __future__ import annotations

import hashlib
import os
import sqlite3
import stat
from contextlib import closing, contextmanager
from pathlib import Path
from urllib.parse import urlsplit

from ...utils.account_strm import DRIVE_NAMES, parse_path
from ...utils.scoped_scan import safe_name

LABELS = {"115": "115", "quark": "\u5938\u514b"}
CATALOG_ROOTS = frozenset({"items", "users", "shows", "movies", "search", "sessions", "playlists",
                           "collections", "genres", "studios", "persons", "artists", "channels"})


def catalog_route(method, path):
    parts = path.lower().strip("/").split("/")
    if parts and parts[0] == "emby":
        parts.pop(0)
    return bool(method == "GET" and parts and parts[0] in CATALOG_ROOTS)


def drive_of(value, origin, route):
    if not isinstance(value, str):
        return None
    try:
        p = urlsplit(value)
        if (f"{p.scheme}://{p.netloc}" != origin or p.username or p.password
                or p.query or p.fragment):
            return None
        return parse_path(route, p.path)[0]
    except (TypeError, ValueError):
        return None


def source_matches(source, content, read_local):
    """Emby may return the actual STRM path or its HTTP contents."""
    path = source.get("Path") if isinstance(source, dict) else None
    return isinstance(path, str) and (path == content or read_local(path) == content)


def verified_source(item, source, read_local, local_url):
    """Require one exact on-disk STRM matching this specific media source."""
    found = set()
    for path in (source.get("Path"), item.get("Path")):
        if not isinstance(path, str):
            continue
        value = read_local(path)
        if value and local_url(value) and source_matches(source, value, read_local):
            found.add(value)
    return next(iter(found)) if len(found) == 1 else None


def _index_path(directory, create=False):
    if directory is None:
        return None
    directory = Path(directory).absolute()
    if directory.is_symlink() or not directory.is_dir():
        return None
    path = directory / "strm-media-names.sqlite3"
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    if create:
        flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(path, flags, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o077:
            return None
    finally:
        os.close(fd)
    return path


def _digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def save_names(directory, names):
    """Batch upsert observed original names. No raw signed URLs are persisted."""
    if not names:
        return
    path = _index_path(directory, create=True)
    if path is None:
        raise OSError("Private media index unavailable")
    with closing(sqlite3.connect(path, timeout=3)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS names (ref TEXT PRIMARY KEY, name TEXT NOT NULL)")
        db.executemany("INSERT INTO names(ref,name) VALUES (?,?) ON CONFLICT(ref) DO UPDATE SET name=excluded.name",
                       ((_digest(value), name) for value, name in names.items()
                        if isinstance(value, str) and safe_name(name)))


@contextmanager
def name_lookup(directory):
    db = None
    try:
        path = _index_path(directory)
        if path is not None:
            db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)
    except (OSError, sqlite3.Error):
        pass
    cache = {}

    def lookup(value):
        if value not in cache:
            name = None
            if db is not None:
                try:
                    row = db.execute("SELECT name FROM names WHERE ref=?", (_digest(value),)).fetchone()
                    if row and safe_name(row[0]):
                        name = row[0]
                except sqlite3.Error:
                    pass
            cache[value] = name
        return cache[value]

    try:
        yield lookup
    finally:
        if db is not None:
            db.close()


def rewrite_metadata(payload, *, origin, route, read_local, lookup):
    """Rewrite only the presentation of scoped STRMs; keep real probe results.

    The Path is a display path, not a client-accessible file. Managed sources
    use Emby's authenticated DirectStreamUrl/TranscodingUrl instead of DirectPlay.
    The gateway validates the original, unchanged media source before playback.
    """
    changed = False
    local_cache = {}
    def local(path):
        if not isinstance(path, str) or not path.startswith("/") or not path.lower().endswith(".strm"):
            return None
        if path not in local_cache:
            local_cache[path] = read_local(path)
        return local_cache[path]

    def reference(value):
        if drive_of(value, origin, route):
            return value
        candidate = local(value)
        return candidate if drive_of(candidate, origin, route) else None

    def display(value, source, parent):
        drive = drive_of(value, origin, route)
        name = lookup(value)
        if not safe_name(name):
            name = next((Path(p).name for p in (source.get("Path"), parent.get("Path"))
                         if isinstance(p, str) and local(p) == value and safe_name(Path(p).name)), None)
        if not safe_name(name):
            name = next((n for n in (source.get("Name"), parent.get("Name")) if safe_name(n)), "STRM")
        return f"/strm/{DRIVE_NAMES[drive]}/{name}", f"{LABELS[drive]} | {name}"

    def visit(node, parent=None):
        nonlocal changed
        if isinstance(node, list):
            for child in node:
                visit(child, parent)
            return
        if not isinstance(node, dict):
            return
        sources = node.get("MediaSources")
        if isinstance(sources, list):
            for source in sources:
                if not isinstance(source, dict):
                    continue
                value = reference(source.get("Path"))
                if not value:
                    continue
                path, name = display(value, source, node)
                source["Path"] = path
                source["Name"] = name
                if "SupportsDirectPlay" in source:
                    source["SupportsDirectPlay"] = False
                # Never hand the private upstream HTTP headers to a client.
                source.pop("RequiredHttpHeaders", None)
                for field in ("EncoderPath", "ProbePath", "SortName"):
                    if reference(source.get(field)) == value:
                        source[field] = path
                for field in ("DirectStreamUrl", "TranscodingUrl"):
                    if drive_of(source.get(field), origin, route):
                        source.pop(field, None)
                changed = True
        # Other known DTO fields can also carry the same private link. Only
        # change exact managed URLs, not arbitrary titles or other HTTP media.
        for field, value in list(node.items()):
            if isinstance(value, str) and drive_of(value, origin, route):
                path, _ = display(value, node, parent or {})
                node[field] = path
                changed = True
            elif isinstance(value, (dict, list)):
                visit(value, node)

    visit(payload)
    return changed
