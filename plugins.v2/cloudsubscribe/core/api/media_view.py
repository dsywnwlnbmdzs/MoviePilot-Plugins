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


def media_size(value):
    """Only positive integral byte counts supplied by a provider are known."""
    return value if type(value) is int and 0 < value <= 2**63 - 1 else None


def _observation(value):
    if isinstance(value, tuple) and len(value) == 2:
        return value[0], media_size(value[1])
    return value, None


def save_names(directory, names):
    """Upsert original names and optional byte counts keyed by reference hash."""
    if not names:
        return
    path = _index_path(directory, create=True)
    if path is None:
        raise OSError("Private media index unavailable")
    with closing(sqlite3.connect(path, timeout=3)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS names (ref TEXT PRIMARY KEY, name TEXT NOT NULL, size_bytes INTEGER)")
        if "size_bytes" not in {row[1] for row in db.execute("PRAGMA table_info(names)")}:
            db.execute("ALTER TABLE names ADD COLUMN size_bytes INTEGER")
        if "cloud_path" not in {row[1] for row in db.execute("PRAGMA table_info(names)")}:
            db.execute("ALTER TABLE names ADD COLUMN cloud_path TEXT")
        rows = []
        for value, observation in names.items():
            cloud_path = None
            if isinstance(observation, tuple) and len(observation) == 3:
                name, size = _observation(observation[:2])
                candidate = observation[2]
                if (isinstance(candidate, str) and candidate.startswith("/") and len(candidate) <= 8192
                        and all(safe_name(part) for part in candidate.split("/")[1:])):
                    cloud_path = candidate
            else:
                name, size = _observation(observation)
            if isinstance(value, str) and safe_name(name):
                rows.append((_digest(value), name, size, cloud_path))
        db.executemany("INSERT INTO names(ref,name,size_bytes,cloud_path) VALUES (?,?,?,?) ON CONFLICT(ref) DO UPDATE SET name=excluded.name,size_bytes=COALESCE(excluded.size_bytes,names.size_bytes),cloud_path=COALESCE(excluded.cloud_path,names.cloud_path)", rows)


@contextmanager
def name_lookup(directory, *, include_size=False):
    db = None
    has_size = False
    try:
        path = _index_path(directory)
        if path is not None:
            db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)
            has_size = "size_bytes" in {row[1] for row in db.execute("PRAGMA table_info(names)")}
    except (OSError, sqlite3.Error):
        pass
    cache = {}

    def lookup(value):
        if value not in cache:
            name = None
            if db is not None:
                try:
                    query = "SELECT name,size_bytes FROM names WHERE ref=?" if has_size else "SELECT name,NULL FROM names WHERE ref=?"
                    row = db.execute(query, (_digest(value),)).fetchone()
                    # Old media names/sizes are indexed by the original
                    # reference. Reuse them for a validated ISO alias.
                    if (not row or media_size(row[1]) is None) and value.endswith(".iso"):
                        p = urlsplit(value)
                        try:
                            parse_path(p.path.split("/")[1], p.path)
                        except (ValueError, IndexError):
                            pass
                        else:
                            previous = db.execute(query, (_digest(value[:-4]),)).fetchone()
                            if previous:
                                row = (row[0], previous[1]) if row else previous
                    if row and safe_name(row[0]):
                        name = (row[0], media_size(row[1])) if include_size else row[0]
                except sqlite3.Error:
                    pass
            cache[value] = name
        return cache[value]

    try:
        yield lookup
    finally:
        if db is not None:
            db.close()


def rewrite_metadata(payload, *, origin, route, read_local, lookup, preserve_direct_play=False):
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
        name, _ = _observation(lookup(value))
        if not safe_name(name):
            name = next((Path(p).name for p in (source.get("Path"), parent.get("Path"))
                         if isinstance(p, str) and local(p) == value and safe_name(Path(p).name)), None)
        if not safe_name(name):
            name = next((n for n in (source.get("Name"), parent.get("Name")) if safe_name(n)), "STRM")
        label = f"{DRIVE_NAMES[drive]} - {name}"
        return label, label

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
                # Emby expects Size in bytes. Each version retains its own
                # cloud size, never the byte length of the local STRM file.
                _, size = _observation(lookup(value))
                if size is not None:
                    source["Size"] = size
                    if len(sources) == 1 and node.get("Type") in {"Movie", "Episode", "Video"}:
                        node["Size"] = size
                if not preserve_direct_play and "SupportsDirectPlay" in source:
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
        elif node.get("Type") in {"Movie", "Episode", "Video"}:
            value = reference(node.get("Path"))
            if value:
                _, size = _observation(lookup(value))
                if size is not None:
                    node["Size"] = size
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


def episode_inventory(directory, root, provider, key, route, cloud_root, *, create=False, extensions=None):
    """Use the same private SQLite file as the original-name/size mapping."""
    from ...utils.episode_inventory import EpisodeInventory
    path = _index_path(directory, create=create)
    if path is None:
        raise OSError("Private episode index unavailable")
    if extensions is None:
        from ...utils.file_parser import MediaFileParser
        extensions = MediaFileParser.VIDEO_EXTENSIONS
    return EpisodeInventory(path, root, provider, key, route, cloud_root, extensions)
