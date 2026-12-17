"""Local-only STRM organization. Cloud identities and signed URLs stay authoritative."""
from __future__ import annotations

import ctypes
import hashlib
import os
import re
import stat
from time import monotonic
import unicodedata
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

from .bt_naming import NamingRejected, edition_tags, identity_prefix, is_standard, numbered_title
from .account_strm import DRIVE_NAMES, ScopeError, account_root, parse_path, playback_origin, resolve_path
from .scoped_scan import safe_name, same_signed_reference, write_new

_CATEGORIES = {
    "movie": "电影", "movies": "电影", "电影": "电影",
    "tv": "电视剧", "tv shows": "电视剧", "电视": "电视剧", "电视剧": "电视剧",
    "anime": "动漫", "动漫": "动漫", "动画": "动漫", "未识别": "未识别",
}
_SEASON_DIR = re.compile(r"(?i)^(?:season[ ._-]*|s)(\d{1,2})$")
_SIDECAR = {".nfo", ".srt", ".ass", ".ssa", ".vtt", ".sub", ".idx", ".sup", ".smi", ".mks",
            ".jpg", ".jpeg", ".png", ".webp"}
_SHARED = re.compile(r"(?i)^(?:tvshow\.nfo|movie\.nfo|(?:poster|fanart|backdrop|folder|banner|logo|clearlogo|landscape|season\d+-(?:poster|fanart|banner))\.(?:jpg|jpeg|png|webp))$")

def clean(value):
    value = unicodedata.normalize("NFC", str(value or ""))
    return re.sub(r'\s+', ' ', re.sub(r'[\\/:*?"<>|\x00-\x1f\x7f]', ' ', value)).strip(" .")

def dotted(value):
    return ".".join(re.findall(r"[A-Za-z0-9]+", unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode()))

def title_key(value):
    return "".join(c for c in unicodedata.normalize("NFKC", str(value or "")).casefold() if c.isalnum())

def quality_tags(filename):
    # Only describe properties present in the source filename. Do not guess
    # media qualities from the file size or a TMDB result.
    patterns = (
        (r"(?<!\d)(?:4320|2160|1080|720|480)[pi](?![a-z0-9])", None),
        (r"\b(?:uhd[ ._-]*)?blu[ ._-]?ray\b", "BluRay"),
        (r"\bweb[ ._-]?dl\b", "WEB-DL"), (r"\bweb[ ._-]?rip\b", "WEBRip"),
        (r"\bhdtv\b", "HDTV"), (r"\bremux\b", "REMUX"),
        (r"\b(?:hevc|h[ .]?265)\b", "HEVC"), (r"\bx265\b", "x265"),
        (r"\b(?:avc|h[ .]?264)\b", "AVC"), (r"\bx264\b", "x264"),
        (r"\bav1\b", "AV1"), (r"\bhdr10\+", "HDR10+"),
        (r"\bhdr10\b", "HDR10"), (r"\bhdr\b", "HDR"),
        (r"\b(?:dolby[ ._-]?vision|dv)\b", "DV"),
        (r"\bdts[ ._-]?hd(?:[ ._-]?ma)?\b", "DTS-HD"),
        (r"\btrue[ ._-]?hd\b", "TrueHD"), (r"\batmos\b", "Atmos"),
        (r"\bddp(?:[ ._-]?\d\.\d)?\b", None),
        (r"\b(?:aac|flac)\b", None),
        (r"(?<!\w)v[123](?!\w)", None), (r"\bfinal[ ._-]+cut\b", "Final.Cut"),
        (r"\bremastered\b", "Remastered"),
        (r"\b(?:extended|unrated|theatrical|directors[ ._-]?cut|imax)\b", None),
    )
    result = []
    for pattern, label in patterns:
        match = re.search(pattern, filename, re.I)
        if match:
            value = label or re.sub(r"[ _]+", ".", match[0])
            if value not in result and not (value == "HDR10" and "HDR10+" in result):
                result.append(value)
    for tag in edition_tags(filename):
        if tag not in result:
            result.append(tag)
    return result

@dataclass(frozen=True)
class MediaName:
    title: str
    english: str
    year: str
    kind: str
    season: int | None = None
    episodes: tuple[int, ...] = ()
    anime: bool = False
    title_dirs: tuple[str, ...] = ()
    team: str = ""
    tmdb_id: str = ""

def output_name(filename):
    return Path(filename).stem + (".iso.strm" if Path(filename).suffix.lower() == ".iso" else ".strm")

def media_stem(filename):
    return filename[:-9] if filename.lower().endswith(".iso.strm") else filename[:-5]

def synced_parent(relative, filename, old):
    """Mirror cloud folders for plain links, retain normalized title/season names."""
    previous = old[1:-1]
    if previous == relative:
        return relative

    # A managed title can differ from its source. Keep its formatted suffix
    # while changing the collection/category prefix (including TV/anime).
    season = bool(previous and _SEASON_DIR.fullmatch(previous[-1]))
    title = len(previous) - 1 - int(season)
    match = re.search(r" \(((?:18|19|20|21)\d{2})\)$", previous[title]) if title >= 0 else None
    if match and (media_stem(old[-1]) != Path(filename).stem
                  or match[1] in media_stem(old[-1]).split(".")):
        prefix = relative
        if prefix and _SEASON_DIR.fullmatch(prefix[-1]):
            prefix = prefix[:-1]
        if prefix and prefix[-1].casefold() not in _CATEGORIES:
            prefix = prefix[:-1]
        if not prefix and previous and previous[0].casefold() in _CATEGORIES:
            prefix = previous[:1]
        return (*prefix, *previous[title:])
    return relative


def smart_path(relative, filename, media):
    """Return a safe relative path or None for an unresolved title/episode."""
    if not media or media.kind not in {"movie", "tv"}:
        return None
    title, english, year = clean(media.title), clean(media.english), str(media.year or "")
    prefix = dotted(english)
    if not title or not prefix or not re.fullmatch(r"(?:18|19|20|21)\d{2}", year):
        return None
    # Preserve the cloud BT name and the actual routed folder for verified transfers.
    if relative and all(safe_name(p) for p in relative):
        cn = numbered_title(media.title, filename) if media.kind == "movie" else media.title
        if media.kind == "movie" or (len(media.episodes) == 1 and media.season is not None):
            try:
                canonical = identity_prefix(cn, media.english, year, media.season, 
                                            media.episodes[0] if media.kind == "tv" else None)
            except NamingRejected:
                canonical = None
            if canonical and is_standard(filename, canonical):
                return (*relative, output_name(filename))
    folder = (title + " " + english if title_key(title) != title_key(english) else english) + f" ({year})"
    group = list(relative)
    known_dirs = set(media.title_dirs)
    # Retain collections and existing classification directories. Replace
    # only the recognized title directory, and its known season directory.
    if group and _SEASON_DIR.fullmatch(group[-1]):
        group.pop()
    if group and group[-1] in known_dirs:
        group.pop()
    category = "电影" if media.kind == "movie" else ("动漫" if media.anime else "电视剧")
    if group and group[0].casefold() in _CATEGORIES:
        current = _CATEGORIES[group[0].casefold()]
        group[0] = category if current == "未识别" else current
    else:
        group.insert(0, category)
    parts = [prefix, year]
    group.append(folder)
    if media.kind == "tv":
        if (type(media.season) is not int or not 0 <= media.season <= 99
                or not media.episodes or any(type(n) is not int or not 1 <= n <= 9999 for n in media.episodes)):
            return None
        episodes = sorted(set(media.episodes))
        if episodes != list(range(episodes[0], episodes[-1] + 1)):
            return None
        code = f"S{media.season:02d}E{episodes[0]:02d}"
        if len(episodes) > 1:
            code += f"-E{episodes[-1]:02d}"
        parts.append(code)
        group.append(f"Season {media.season:02d}")
    parts.extend(quality_tags(Path(filename).stem))
    team = dotted(clean(media.team))
    if team:
        parts.append(team)
    suffix = ".iso.strm" if Path(filename).suffix.lower() == ".iso" else ".strm"
    name = ".".join(parts) + suffix
    return (*group, name) if all(safe_name(x) for x in (*group, name)) else None

@contextmanager
def directory_fd(root, parts=(), *, create=False):
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in parts:
            if not safe_name(part):
                raise ScopeError("Unsafe local media directory")
            if create:
                try:
                    os.mkdir(part, mode=0o755, dir_fd=fd)
                except FileExistsError:
                    pass
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)

def read_local(fd, name):
    """Read only a bounded, non-symlink STRM."""
    try:
        entry = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=fd)
        try:
            st = os.fstat(entry)
            if stat.S_ISREG(st.st_mode) and st.st_size <= 8192 and st.st_nlink == 1:
                return os.read(entry, 8193)
        finally:
            os.close(entry)
    except OSError:
        pass
    return None

def no_replace(srcfd, src, dstfd, dst):
    """Never fall back to an overwriting rename."""
    try:
        rename = ctypes.CDLL(None, use_errno=True).renameat2
        rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
        rename.restype = ctypes.c_int
        return rename(srcfd, os.fsencode(src), dstfd, os.fsencode(dst), 1) == 0
    except (AttributeError, OSError):
        return False

def present(fd, name):
    try:
        os.stat(name, dir_fd=fd, follow_symlinks=False)
        return True
    except FileNotFoundError:
        return False

def version_path(path, identity):
    suffix = ".iso.strm" if path[-1].lower().endswith(".iso.strm") else ".strm"
    stamp = hashlib.sha256("\0".join(identity).encode("ascii")).hexdigest()[:12]
    name = path[-1][:-len(suffix)] + ".Version." + stamp + suffix
    return (*path[:-1], name) if safe_name(name) else None

def sidecar_pairs(old, new, names):
    """Only exact, unambiguous per-file companions; never rename unrelated art."""
    old_stem, new_stem = media_stem(old), media_stem(new)
    stems = [media_stem(x) for x in names if x.lower().endswith(".strm")]
    pairs = []
    for name in names:
        if name.lower().endswith(".strm") or Path(name).suffix.lower() not in _SIDECAR or not safe_name(name):
            continue
        matched = [stem for stem in stems if name.startswith(stem + ".") or name.startswith(stem + "-")]
        if not matched:
            continue
        longest = max(map(len, matched))
        if matched.count(old_stem) != 1 or len(old_stem) != longest or sum(len(s) == longest for s in matched) != 1:
            continue
        target = new_stem + name[len(old_stem):]
        if safe_name(target):
            pairs.append((name, target))
    return pairs

class Organizer:
    """One account-scoped inventory and batch plan; no cloud mutation methods."""
    def __init__(self, root, provider, key, route, *, recognize=None, mode="normal", cloud_root=None, progress=None, max_entries=200000, file_event=None, preserve_source_name=False):
        self.root = Path(root)
        self.provider, self.key, self.route = provider, key, route
        self.account = account_root(self.root, provider.key, provider.playback_binding).name
        self.recognize, self.mode = recognize, mode
        self.cloud_root = cloud_root
        self.progress = progress
        self.file_event = file_event
        self.preserve_source_name = preserve_source_name
        self.renamed_file_ids = None
        self.directory_ids = {}
        self.entries = []
        self.inventory = []
        self.index = defaultdict(list)
        self.occupied = set()
        self.directory_names = {}
        self.vacated_dirs = set()
        self.max_entries = max_entries
        self.stats = {"planned": 0, "renamed": 0, "unrecognized": 0, "sidecars": 0,
                      "shared_metadata": 0, "shared_pending": 0, "conflicts": 0,
                      "examples": [], "pending_examples": []}

    def identity(self, content):
        try:
            url = urlsplit(content.decode("utf-8").strip() if isinstance(content, bytes) else content)
            if url.query or url.fragment or url.username is not None or url.password is not None:
                return None
            playback_origin(f"{url.scheme}://{url.netloc}")
            ref = parse_path(self.route, url.path)
            resolve_path(self.key, self.route, url.path, {self.provider.key: self.provider})
            return ref if ref[0] == self.provider.key else None
        except (ValueError, TypeError, UnicodeError, AttributeError):
            return None

    def load(self):
        """Never interpret an incomplete local inventory as an empty tree."""
        with directory_fd(self.root) as rootfd:
            if not present(rootfd, self.account):
                return
        count = 0
        with directory_fd(self.root, (self.account,)) as accountfd:
            def fail(error):
                raise error
            for folder, dirs, files, fd in os.fwalk(".", dir_fd=accountfd, follow_symlinks=False, onerror=fail):
                parts = (self.account, *Path(folder).parts)
                count += len(files) + len(dirs)
                if count > self.max_entries or len(parts) > 65:
                    raise ScopeError("Local STRM inventory limit")
                if self.renamed_file_ids is not None:
                    st = os.fstat(fd)
                    self.directory_ids[parts] = (st.st_dev, st.st_ino)
                self.directory_names[parts] = tuple(files)
                for name in files:
                    path = (*parts, name)
                    self.occupied.add(path)
                    if name.lower().endswith(".strm") and safe_name(name):
                        value = read_local(fd, name)
                        identity = self.identity(value) if value is not None else None
                        if identity:
                            self.index[identity].append(path)

    def add(self, relative, item, value):
        self.entries.append((tuple(relative), item, value))
        self._log("found", (self.account, *relative, item.name))

    def _log(self, kind, source, target=None, reason=None):
        if self.file_event:
            self.file_event(kind, source, target, reason)

    def _blocked(self, path, old):
        if path == old:
            return False
        if path in self.occupied:
            return True
        # Filesystem path checks here are preview-only; actual writes and
        # moves re-open every directory with O_NOFOLLOW and NOREPLACE.
        return os.path.lexists(self.root.joinpath(*path))

    def _companions(self, old, new):
        if not old or old == new:
            return []
        return sidecar_pairs(old[-1], new[-1], self.directory_names.get(old[:-1], ()))

    def _move(self, old, new, value, companions):
        with directory_fd(self.root, old[:-1]) as src, directory_fd(self.root, new[:-1], create=True) as dst:
            payload = read_local(src, old[-1])
            if not payload or not same_signed_reference(payload, value.encode("utf-8")):
                return False
            pairs = [(old[-1], new[-1])]
            for a, b in companions:
                if old[:-1] == new[:-1] and a == b:
                    continue
                try:
                    st = os.stat(a, dir_fd=src, follow_symlinks=False)
                    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                        return False
                except OSError:
                    return False
                pairs.append((a, b))
            if any(present(dst, b) for _, b in pairs):
                return False
            moved = []
            for a, b in pairs:
                if not no_replace(src, a, dst, b):
                    for x, y in reversed(moved):
                        if not no_replace(dst, y, src, x):
                            raise ScopeError("STRM rollback requires review")
                    return False
                moved.append((a, b))
            self.stats["sidecars"] += len(moved) - 1
            return True

    def _copy_shared(self, source, target):
        if source == target:
            return
        # Shared artwork is copied, not removed; other editions can still
        # use the original folder. Refuse links, huge files and collisions.
        with directory_fd(self.root, source) as src, directory_fd(self.root, target, create=True) as dst:
            for name in self.directory_names.get(source, ()):
                if not _SHARED.fullmatch(name) or present(dst, name):
                    continue
                entry = out = None
                made = False
                try:
                    entry = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=src)
                    st = os.fstat(entry)
                    if not stat.S_ISREG(st.st_mode) or st.st_size > 32 * 1024 * 1024:
                        continue
                    out = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644, dir_fd=dst)
                    made = True
                    with os.fdopen(os.dup(entry), "rb") as a, os.fdopen(os.dup(out), "wb") as b:
                        data = a.read(32 * 1024 * 1024 + 1)
                        if len(data) > 32 * 1024 * 1024:
                            raise OSError("Metadata size limit")
                        b.write(data)
                    self.stats["shared_metadata"] += 1
                except OSError:
                    if made:
                        os.unlink(name, dir_fd=dst)
                    self.stats["conflicts"] += 1
                finally:
                    if entry is not None:
                        os.close(entry)
                    if out is not None:
                        os.close(out)

    def _observe(self, relative, item, value, path, recognized, record_metadata, record_name):
        self.inventory.append((value, relative, path, item.name, recognized))
        if record_metadata is not None:
            observation = (item.name, getattr(item, "size", None))
            if self.cloud_root:
                observation += (str(PurePosixPath(self.cloud_root, *relative, item.name)),)
            record_metadata(value, observation)
        if record_name is not None:
            record_name(value, item.name)

    def _conflict(self, result, reason, relative, item, value, paths=(), *,
                  recognized=None, record_metadata=None, record_name=None):
        """Keep conflicts visible and preserve every file; count only verified local links."""
        self._log("conflict", (self.account, *relative, item.name), reason=reason)
        result.conflicts += 1
        self.stats["conflicts"] += 1
        identity = self.identity(value)
        verified = None
        candidates = [p for p in dict.fromkeys(paths)
                      if p and p[0] == self.account and all(safe_name(x) for x in p)
                      and p[-1].lower().endswith(".strm")]
        canonical = (self.account, *relative, output_name(item.name))
        # Prefer the path corresponding to the actual source. Never choose by
        # filename alone: the URL signature, account and file identity must agree.
        for path in sorted(candidates, key=lambda p: (p != canonical, p)):
            if self.mode == "preview":
                break
            try:
                with directory_fd(self.root, path[:-1]) as fd:
                    raw = read_local(fd, path[-1])
                if identity and raw and self.identity(raw) == identity:
                    verified = path
                    break
            except (OSError, ScopeError, ValueError):
                continue
        if verified is not None:
            self._observe(relative, item, value, verified, recognized, record_metadata, record_name)
            result.indexed_conflicts += 1
        if len(result.conflict_details) < 40:
            result.conflict_details.append({
                "reason": reason,
                "source": "/".join((self.account, *relative, item.name)),
                "paths": ["/".join(p) for p in candidates[:4]],
                "indexed": verified is not None,
            })

    def _collapse_iso_pair(self, paths, value, current):
        """Remove only X.strm beside a verified X.iso.strm of the same signed ISO."""
        if len(paths) != 2:
            return None
        legacy, keep = sorted(paths, key=lambda p: len(p[-1]))
        if (legacy[:-1] != keep[:-1] or not legacy[-1].endswith(".strm")
                or keep[-1] != legacy[-1][:-5] + ".iso.strm"):
            return None
        payload = value.encode("utf-8")
        try:
            with directory_fd(self.root, keep[:-1]) as fd:
                previous = read_local(fd, legacy[-1])
                canonical = read_local(fd, keep[-1])
                if (not previous or not canonical or not same_signed_reference(previous, payload)
                        or not same_signed_reference(canonical, payload) or not current()):
                    return None
                # Upgrade a canonical filename that still carries a legacy playback URL.
                if canonical != payload:
                    if write_new(self.root, keep[:-1], keep[-1], value, update_origin=True) not in (
                            "updated", "unchanged"):
                        return None
                if (not current() or read_local(fd, keep[-1]) != payload
                        or read_local(fd, legacy[-1]) != previous):
                    return None
                os.unlink(legacy[-1], dir_fd=fd)
        except (OSError, ScopeError):
            return None
        self.occupied.discard(legacy)
        self.directory_names[keep[:-1]] = tuple(
            name for name in self.directory_names[keep[:-1]] if name != legacy[-1])
        return keep

    def finish(self, result, current, record_metadata=None, record_name=None, *, sync_paths=False):
        self.load()
        seen, shared, moved_sources = set(), defaultdict(set), defaultdict(set)
        rows = sorted(self.entries, key=lambda row: (row[0], row[1].name))
        ambiguous = set()
        identities = {}
        if sync_paths:
            locations = {}
            for relative, item, value in rows:
                if not current():
                    result.cancelled = True
                    return
                if value not in identities:
                    identities[value] = self.identity(value)
                identity = identities[value]
                location = (relative, item.name)
                if identity and locations.setdefault(identity, location) != location:
                    ambiguous.add(identity)
        next_update = 0.0
        for index, (relative, item, value) in enumerate(rows, 1):
            if not current():
                result.cancelled = True
                break
            if self.progress and (monotonic() >= next_update or index == len(rows)):
                next_update = monotonic() + 0.25
                self.progress(index, len(rows), (self.account, *relative, item.name), result)
            identity = identities[value] if sync_paths else self.identity(value)
            if not identity:
                self._log("invalid", (self.account, *relative, item.name))
                result.invalid += 1
                continue
            if identity in seen:
                continue
            seen.add(identity)
            old_paths = self.index.get(identity, [])
            if identity in ambiguous:
                # Multiple cloud locations cannot establish a unique inventory row.
                self._conflict(result, "duplicate_reference", relative, item, value)
                continue
            iso = Path(item.name).suffix.lower() == ".iso"
            collapsed = None
            if iso and sync_paths and len(old_paths) == 2 and self.mode == "normal":
                collapsed = self._collapse_iso_pair(old_paths, value, current)
                if collapsed:
                    self._log("iso", next(path for path in old_paths if path != collapsed), collapsed)
                    result.iso_legacy_removed += 1
                    self.index[identity] = old_paths = [collapsed]
            if len(old_paths) > 1:
                self._conflict(result, "duplicate_reference", relative, item, value, old_paths,
                               record_metadata=record_metadata, record_name=record_name)
                continue
            old = old_paths[0] if old_paths else None
            desired = None
            recognized = None
            if self.recognize and (not old or self.preserve_source_name or self.mode in {"preview", "apply"}):
                try:
                    recognized = self.recognize(relative, item.name)
                    desired = smart_path(relative, item.name, recognized)
                except Exception:
                    desired = None
                if desired is None:
                    self.stats["unrecognized"] += 1
                    if len(self.stats["pending_examples"]) < 60:
                        self.stats["pending_examples"].append("/".join(old) if old else
                            "/".join((self.account, *relative, item.name)))
            if self.preserve_source_name:
                # 只改目录时保留用户已整理的 STRM 文件名。
                name = output_name(item.name)
                if old and self.renamed_file_ids is not None and str(item.id) not in self.renamed_file_ids:
                    name = old[-1]
                    if iso and not name.lower().endswith(".iso.strm"):
                        name = name[:-5] + ".iso.strm"
                desired = (*relative, name)
            if desired:
                target = (self.account, *desired)
            elif old:
                target = old
                if sync_paths:
                    parent = synced_parent(relative, item.name, old)
                    target = (self.account, *parent, old[-1])
                if iso and not old[-1].lower().endswith(".iso.strm"):
                    target = (*target[:-1], old[-1][:-5] + ".iso.strm")
            else:
                target = (self.account, *relative, output_name(item.name))
            if not all(safe_name(p) for p in target):
                self._log("invalid", (self.account, *relative, item.name))
                result.invalid += 1
                continue
            if self._blocked(target, old):
                # Distinct recognized editions must survive filename collisions.
                original_target = target
                target = version_path(target, identity) if desired and not self.preserve_source_name else None
                if not target or self._blocked(target, old):
                    self._conflict(result, "target_occupied", relative, item, value,
                                   (old, original_target, target), recognized=recognized,
                                   record_metadata=record_metadata, record_name=record_name)
                    continue
            companions = self._companions(old, target)
            moving = bool(old and old != target)
            if moving and any(self._blocked((*target[:-1], b), (*old[:-1], a))
                              for a, b in companions):
                self._conflict(result, "sidecar_occupied", relative, item, value, (old, target),
                               recognized=recognized, record_metadata=record_metadata, record_name=record_name)
                continue
            if moving or not old:
                self.stats["planned"] += 1
                if len(self.stats["examples"]) < 60:
                    self.stats["examples"].append({"from": "/".join(old) if old else None,
                                                  "to": "/".join(target)})
            source = old or (self.account, *relative, item.name)
            pending = bool(self.recognize and (not old or self.mode in {"preview", "apply"}) and not desired)
            if self.mode == "preview":
                kind = "plan_move" if moving else "plan_create" if not old else "unchanged"
                self._log(kind, source, target, "unrecognized" if pending else None)
                self.occupied.add(target)
                self.occupied.update((*target[:-1], b) for _, b in companions)
                self.stats["sidecars"] += sum(1 for a, b in companions if old[:-1] != target[:-1] or a != b)
                result.updated += int(moving)
                result.created += int(old is None)
                result.unchanged += int(old == target)
                continue
            if not current():
                result.cancelled = True
                break
            try:
                if moving:
                    if not self._move(old, target, value, companions):
                        self._conflict(result, "move_refused", relative, item, value, (old, target),
                                       recognized=recognized, record_metadata=record_metadata, record_name=record_name)
                        continue
                    self.stats["renamed"] += 1
                    if old[:-1] != target[:-1]:
                        for depth in range(3, len(old)):
                            if old[:depth] != target[:depth]:
                                self.vacated_dirs.add(old[:depth])
                    self.occupied.update((*target[:-1], b) for _, b in companions)
                    shared[old[:-1]].add(target[:-1])
                    moved_sources[old[:-1]].add(old)
                    # Keep show-level metadata when both directories are
                    # known season directories. Never copy category artwork.
                    if (len(old) >= 4 and len(target) >= 4
                            and _SEASON_DIR.fullmatch(old[-2]) and _SEASON_DIR.fullmatch(target[-2])):
                        shared[old[:-2]].add(target[:-2])
                        moved_sources[old[:-2]].add(old)
                outcome = write_new(self.root, target[:-1], target[-1], value, update_origin=True)
                if (moving or collapsed) and outcome == "unchanged":
                    outcome = "updated"
                if moving and outcome == "conflicts":
                    # The old valid URL was moved intact. Count the path
                    # change separately so Emby is still refreshed.
                    result.updated += 1
                if outcome in {"created", "updated", "unchanged"}:
                    setattr(result, outcome, getattr(result, outcome) + 1)
                    self.occupied.add(target)
                    self.index[identity] = [target]
                    self._observe(relative, item, value, target, recognized, record_metadata, record_name)
                    if not collapsed or moving:
                        self._log("moved" if moving else outcome, source, target,
                                  "unrecognized" if pending else None)
                elif outcome == "conflicts":
                    self._conflict(result, "write_conflict", relative, item, value, (old, target),
                                   recognized=recognized, record_metadata=record_metadata, record_name=record_name)
                else:
                    setattr(result, outcome, getattr(result, outcome) + 1)
            except (OSError, ScopeError, ValueError, UnicodeError):
                self._conflict(result, "local_error", relative, item, value, (old, target),
                               recognized=recognized, record_metadata=record_metadata, record_name=record_name)
        if self.mode != "preview":
            for old, targets in shared.items():
                if not current():
                    result.cancelled = True
                    break
                # Do not associate shared artwork with an unrelated title in
                # a mixed source directory. All local STRMs below this
                # directory must have moved together to the same new scope.
                members = {(*folder, name) for folder, names in self.directory_names.items()
                           if folder[:len(old)] == old for name in names if name.lower().endswith(".strm")}
                if len(targets) == 1 and len(old) >= 3 and members and members <= moved_sources[old]:
                    try:
                        self._copy_shared(old, next(iter(targets)))
                    except (OSError, ScopeError):
                        self.stats["conflicts"] += 1
                elif any(_SHARED.fullmatch(name) for name in self.directory_names.get(old, ())):
                    self.stats["shared_pending"] += 1
        result.naming = self.stats
        result.inventory_count = len(self.inventory)
        # Every distinct cloud file must have a verified local observation.
        # A successfully indexed conflict does not prove that it is safe to clean up.
        result.inventory_complete = (
            self.mode != "preview" and current()
            and not (result.invalid or result.read_failed or result.limited or result.cancelled)
            and len(self.inventory) == len(seen)
            and result.conflicts == result.indexed_conflicts
        )


def write_managed(root, provider, key, route, relative, item, value, *, current,
                  recognize=None, cloud_root=None, record_metadata=None, record_inventory=None,
                  preserve_source_name=False):
    """Single-file entry point for transfer and inbox paths; reuse by identity."""
    from .scoped_scan import ScanResult
    organizer = Organizer(root, provider, key, route, recognize=recognize, cloud_root=cloud_root,
                          preserve_source_name=preserve_source_name)
    organizer.add(relative, item, value)
    result = ScanResult()
    organizer.finish(result, current, record_metadata=record_metadata)
    if record_inventory is not None and not (result.conflicts or result.invalid or result.cancelled):
        for row in organizer.inventory:
            record_inventory(row)
    identity = organizer.identity(value)
    paths = organizer.index.get(identity, ())
    if result.conflicts or result.invalid or result.cancelled or len(paths) != 1:
        return None, "conflicts"
    status = "created" if result.created else "updated" if result.updated else "unchanged"
    return Path(root).joinpath(*paths[0]), status


def media_path(strm_path, original_name):
    """Map a STRM to its media basename for subtitle/NFO/image naming."""
    p = Path(strm_path)
    return p.with_name(media_stem(p.name) + Path(original_name).suffix)
