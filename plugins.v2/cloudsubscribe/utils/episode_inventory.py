"""Account-scoped episodic inventory, sharing the private STRM names database."""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

from .account_strm import ScopeError, account_root, parse_path, resolve_path
from .cloud_routing import _identity, _season_number
from .scoped_scan import safe_name
from .smart_strm import directory_fd, read_local, title_key

MAX_AGE = 48 * 60 * 60
_CODE = re.compile(r"(?i)(?<![a-z0-9])S(\d{1,2})E(\d{1,4})(?:[-.]?E(\d{1,4}))?(?!\d)")
_CATEGORY = {"电影", "电视剧", "动漫", "动画", "未识别", "movie", "movies", "tv", "anime"}


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def season_of(name):
    season = _season_number(name)
    if season is None:
        match = re.fullmatch(r"(?i)(?:season[ ._-]+|s)0*(\d+)", name)
        season = int(match[1]) if match else None
    return season if season is not None and 0 <= season <= 99 else None


def codes(name):
    matches = list(_CODE.finditer(name))
    if len(matches) != 1:
        return None
    m = matches[0]
    if re.match(r"(?i)[.-]?E\d+", name[m.end():]):
        return None
    season, first = int(m[1]), int(m[2])
    last = int(m[3] or first)
    if not 1 <= first <= last <= 9999 or last - first > 100:
        return None
    return season, set(range(first, last + 1))


def identity_parts(relative, name):
    """Exact directory identity and explicit season; never search TMDB here."""
    for i in range(len(relative) - 1, 0, -1):
        season = season_of(relative[i])
        if season is not None:
            return relative[i - 1], season
    code = codes(name)
    if relative and relative[-1].casefold() not in _CATEGORY:
        return relative[-1], code[0] if code else None
    if code:
        prefix = name[:_CODE.search(name).start()].strip(" ._-")
        match = re.fullmatch(r"(.+?)[ ._-]+((?:19|20)\d{2})", prefix)
        if match:
            prefix = f"{match[1]} ({match[2]})"
        return prefix, code[0]
    return "", None


def aliases_for(media, subscribe=None):
    values = [getattr(media, k, "") for k in
              ("title", "original_title", "en_title", "english_title")]
    values.append(getattr(subscribe, "name", ""))
    main = str(values[0] or "")
    return {key for v in values if isinstance(v, str) and v
            for key in (title_key(v), title_key(main + " " + v)) if key}


class EpisodeInventory:
    """Snapshot absence is authoritative only after a fresh, complete scan."""

    def __init__(self, dbpath, root, provider, key, route, cloud_root, extensions=None):
        self.dbpath, self.root = Path(dbpath), Path(root)
        self.provider, self.key, self.route = provider, key, route
        self.account = account_root(self.root, provider.key, provider.playback_binding).name
        cloud = PurePosixPath(cloud_root)
        if not cloud.is_absolute() or cloud == PurePosixPath("/") or not all(safe_name(p) for p in cloud.parts[1:]):
            raise ScopeError("Invalid inventory cloud root")
        self.cloud_root = str(cloud)
        extensions = extensions if extensions is not None else (".mkv", ".mp4", ".avi", ".iso")
        ext_key = sorted({str(ext).strip().lower().lstrip(".") for ext in extensions if str(ext).strip()})
        self.scope = digest(json.dumps([str(self.root), provider.key, provider.playback_binding,
                                       route, self.cloud_root, ext_key], ensure_ascii=False))

    def _connection(self):
        return sqlite3.connect(self.dbpath, timeout=5)

    @staticmethod
    def _schema(db):
        db.execute("CREATE TABLE IF NOT EXISTS cs_episode_snapshot (scope TEXT PRIMARY KEY, verified_at INTEGER NOT NULL, complete INTEGER NOT NULL)")
        db.execute("""CREATE TABLE IF NOT EXISTS cs_episode_inventory (
            scope TEXT NOT NULL, ref TEXT NOT NULL, local_path TEXT NOT NULL,
            cloud_path TEXT NOT NULL, name TEXT NOT NULL, year TEXT NOT NULL,
            tmdb TEXT NOT NULL, season INTEGER, episodes TEXT NOT NULL,
            kind TEXT NOT NULL, uncertain INTEGER NOT NULL, observed_ns INTEGER NOT NULL,
            PRIMARY KEY(scope,ref))""")
        if "observed_ns" not in {row[1] for row in db.execute("PRAGMA table_info(cs_episode_inventory)")}:
            db.execute("ALTER TABLE cs_episode_inventory ADD COLUMN observed_ns INTEGER NOT NULL DEFAULT 0")
        db.execute("""CREATE TABLE IF NOT EXISTS cs_episode_alias (
            scope TEXT NOT NULL, alias TEXT NOT NULL, ref TEXT NOT NULL,
            PRIMARY KEY(scope,alias,ref))""")
        db.execute("CREATE INDEX IF NOT EXISTS cs_episode_tmdb ON cs_episode_inventory(scope,tmdb)")
        db.execute("CREATE INDEX IF NOT EXISTS cs_episode_alias_ref ON cs_episode_alias(scope,ref)")

    def invalidate(self):
        with closing(self._connection()) as db, db:
            self._schema(db)
            db.execute("INSERT INTO cs_episode_snapshot VALUES (?,0,0) ON CONFLICT(scope) DO UPDATE SET complete=0", (self.scope,))

    def _reference(self, value):
        url = urlsplit(value.strip())
        if url.scheme not in {"http", "https"} or not url.netloc or url.username or url.password or url.query or url.fragment:
            raise ScopeError("Invalid inventory reference")
        drive, tag, file_id, _ = parse_path(self.route, url.path)
        resolve_path(self.key, self.route, url.path, {self.provider.key: self.provider})
        return digest(json.dumps([drive, tag, file_id]))

    def _record(self, observation):
        value, relative, local, name, media = observation
        relative, local = tuple(relative), tuple(local)
        if (not local or local[0] != self.account or not local[-1].lower().endswith(".strm")
                or not all(safe_name(p) for p in (*relative, *local, name))):
            raise ScopeError("Invalid inventory path")
        ref = self._reference(value)
        labels, years, ids, seasons, episode_sets = set(), set(), set(), set(), []
        malformed_codes = False
        for dirs, filename in ((relative, name), (local[1:-1], local[-1])):
            title, season = identity_parts(dirs, filename)
            title, year, tmdb = _identity(title)
            if title:
                labels.add(title_key(title))
            if year:
                years.add(year)
            if tmdb:
                ids.add(tmdb)
            if season is not None:
                seasons.add(season)
            code = codes(filename)
            if code:
                seasons.add(code[0])
                episode_sets.append(code[1])
            elif _CODE.search(filename):
                malformed_codes = True
        kind = ""
        if media is not None:
            kind = str(getattr(media, "kind", "") or "")
            labels.update(aliases_for(media))
            english, title = getattr(media, "english", ""), getattr(media, "title", "")
            if english and title:
                labels.update((title_key(english), title_key(title + " " + english)))
            if getattr(media, "year", ""):
                years.add(str(media.year))
            if getattr(media, "tmdb_id", ""):
                ids.add(str(media.tmdb_id))
            if getattr(media, "season", None) is not None:
                seasons.add(int(media.season))
            if getattr(media, "episodes", ()):
                episode_sets.append(set(media.episodes))
        recognized_year = str(getattr(media, "year", "") or "")
        recognized_id = str(getattr(media, "tmdb_id", "") or "")
        uncertain = (malformed_codes or len(ids) > 1 or len(seasons) > 1
                     or (len(years) > 1 and not recognized_id)
                     or any(eps != episode_sets[0] for eps in episode_sets))
        year = recognized_year if recognized_id and recognized_year else (
            next(iter(years)) if len(years) == 1 else "")
        tmdb = next(iter(ids)) if len(ids) == 1 else ""
        season = next(iter(seasons)) if len(seasons) == 1 else None
        episodes = sorted(episode_sets[0]) if episode_sets and not uncertain else []
        return ((self.scope, ref, "/".join(local),
                 str(PurePosixPath(self.cloud_root, *relative, name)), name,
                 year, tmdb, season, json.dumps(episodes), kind, int(uncertain), time.time_ns()),
                labels - {""})

    def save(self, observations, *, complete=False, started_ns=None):
        """Publish a complete snapshot atomically; preserve verified recognition and concurrent writes."""
        rows = {}
        for observation in observations:
            row, labels = self._record(observation)
            rows[row[1]] = (row, labels)
        with closing(self._connection()) as db, db:
            self._schema(db)
            db.execute("BEGIN IMMEDIATE")
            old_aliases = {}
            if complete:
                previous = {r[1]: r for r in db.execute(
                    "SELECT * FROM cs_episode_inventory WHERE scope=?", (self.scope,))}
                for alias, ref in db.execute(
                        "SELECT alias,ref FROM cs_episode_alias WHERE scope=?", (self.scope,)):
                    old_aliases.setdefault(ref, set()).add(alias)
                for ref, old in previous.items():
                    if started_ns is not None and old[11] >= started_ns:
                        # A managed write completed after listing began. Keep that newer observation.
                        rows[ref] = (old, old_aliases.get(ref, set()))
                    elif ref in rows:
                        row, labels = rows[ref]
                        if not old[10] and old[6] and not row[10] and old[4] == row[4]:
                            if ((row[6] and row[6] != old[6]) or
                                    (row[7] is not None and old[7] is not None and row[7] != old[7]) or
                                    (row[8] != "[]" and old[8] != "[]" and row[8] != old[8])):
                                row = (*row[:10], 1, row[11])
                            elif not row[6]:
                                # Existing STRMs need not invoke TMDB recognition again.
                                row = (*row[:5], old[5] or row[5], old[6],
                                       row[7] if row[7] is not None else old[7],
                                       row[8] if row[8] != "[]" else old[8],
                                       old[9] or row[9], row[10], row[11])
                                labels = labels | old_aliases.get(ref, set())
                            rows[ref] = (row, labels)
                db.execute("DELETE FROM cs_episode_alias WHERE scope=?", (self.scope,))
                db.execute("DELETE FROM cs_episode_inventory WHERE scope=?", (self.scope,))
            for row, labels in rows.values():
                db.execute("DELETE FROM cs_episode_alias WHERE scope=? AND ref=?", (self.scope, row[1]))
                db.execute("INSERT OR REPLACE INTO cs_episode_inventory VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", row)
                db.executemany("INSERT OR IGNORE INTO cs_episode_alias VALUES (?,?,?)",
                               ((self.scope, label, row[1]) for label in labels))
            if complete:
                db.execute("INSERT OR REPLACE INTO cs_episode_snapshot VALUES (?,?,1)", (self.scope, int(time.time())))
            else:
                db.execute("INSERT OR IGNORE INTO cs_episode_snapshot VALUES (?,0,0)", (self.scope,))

    def _verified(self, path, ref):
        parts = path.split("/")
        if (not parts or parts[0] != self.account or not all(safe_name(p) for p in parts)
                or not parts[-1].lower().endswith(".strm")):
            return False
        try:
            with directory_fd(self.root, tuple(parts[:-1])) as fd:
                content = read_local(fd, parts[-1])
            return bool(content and self._reference(content.decode("utf-8")) == ref)
        except (OSError, ValueError, UnicodeError, ScopeError):
            return False

    def query(self, media, subscribe, season, start, total, parse_episodes):
        """Query indexed identities, then verify just the matching local STRMs."""
        labels = aliases_for(media, subscribe)
        tmdb = str(getattr(media, "tmdb_id", "") or getattr(subscribe, "tmdbid", "") or "")
        year = str(getattr(media, "year", "") or getattr(subscribe, "year", "") or "")
        if not labels and not tmdb:
            return False, set(), "identity_unknown"
        try:
            with closing(self._connection()) as db:
                row = db.execute("SELECT verified_at,complete FROM cs_episode_snapshot WHERE scope=?", (self.scope,)).fetchone()
                if not row or not row[1] or not 0 <= time.time() - row[0] <= MAX_AGE:
                    return False, set(), "scan_required"
                args = [self.scope, self.scope, tmdb, self.scope]
                sql = ("SELECT ref,local_path,name,year,tmdb,season,episodes,kind,uncertain "
                       "FROM cs_episode_inventory WHERE scope=? AND ref IN ("
                       "SELECT ref FROM cs_episode_inventory WHERE scope=? AND tmdb=? AND tmdb<>'' "
                       "UNION SELECT ref FROM cs_episode_alias WHERE scope=?")
                if labels:
                    sql += " AND alias IN (" + ",".join("?" for _ in labels) + ")"
                    args.extend(sorted(labels))
                else:
                    sql += " AND 0"
                sql += ")"
                rows = db.execute(sql, args).fetchall()
        except sqlite3.Error:
            return False, set(), "scan_required"

        found = set()
        conflict = any((r[4] and tmdb and r[4] != tmdb)
                       or (r[3] and year and r[3] != year and not (tmdb and r[4] == tmdb))
                       for r in rows if r[7] != "movie")
        for ref, local_path, name, row_year, row_id, row_season, episodes, kind, uncertain in rows:
            if kind == "movie" or (row_id and tmdb and row_id != tmdb):
                continue
            if row_year and year and row_year != year and not (tmdb and row_id == tmdb):
                continue
            if row_season is not None and row_season != int(season):
                continue
            if (uncertain or (conflict and not row_year and not row_id)
                    or not self._verified(local_path, ref)):
                return False, set(), "media_unconfirmed"
            known = set(json.loads(episodes))
            if not known:
                parsed = [set(parse_episodes(n)) for n in (name, Path(local_path).name)]
                parsed = [eps for eps in parsed if eps]
                if not parsed or any(eps != parsed[0] for eps in parsed):
                    return False, set(), "episode_unconfirmed"
                known = parsed[0]
            found.update(ep for ep in known if ep >= start and (not total or ep <= total))
        return True, found, "local_index"
