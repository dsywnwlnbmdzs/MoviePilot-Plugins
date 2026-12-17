"""Independent cloud library routing; no local directory configuration required."""
import re
import unicodedata
from pathlib import PurePosixPath

DEFAULTS = {"movie": "电影", "tv": "电视剧", "anime": "动漫", "unknown": "未识别"}
FLAGS = {"enabled": False, "subcategories": False, "reuse": True}
_INVALID = re.compile(r'[\x00-\x1f\x7f\\:*?"<>|]')
_ANIME = {"动漫", "动画", "国漫", "日番", "日漫", "其他动画", "欧美动漫", "国产动漫",
          "日本动漫", "animation", "anime"}
_ID = re.compile(r"\s*[\[{](?:tmdb(?:id)?[=:\- ]+)(\d+)[\]}]\s*$", re.I)
_YEAR = re.compile(r"\s*[\[(]((?:19|20)\d{2})[\])]\s*$")
_SEASON = re.compile(r"(?:season\s*0*(\d+)|s0*(\d+)|第\s*0*(\d+)\s*季)", re.I)


def key(drive, name):
    return f"cloud_route_{drive}_{name}"


def relative_parts(value):
    if not isinstance(value, str):
        raise ValueError("网盘分类路径必须为文本")
    value = value.strip()
    parts = value.split("/")
    if (not value or len(parts) > 4 or any(
            not p or p in {".", ".."} or p != p.strip() or p.endswith(".")
            or _INVALID.search(p) for p in parts)):
        raise ValueError("网盘分类路径须为安全相对路径，最多四级目录")
    return tuple(parts)


def settings(get_value, drive):
    if not drive or get_value(key(drive, "enabled"), False) is not True:
        return None
    dirs = {kind: relative_parts(get_value(key(drive, kind), default))
            for kind, default in DEFAULTS.items()}
    paths = [tuple(p.casefold() for p in path) for path in dirs.values()]
    for i, path in enumerate(paths):
        if any(path[:len(other)] == other or other[:len(path)] == path
               for other in paths[i + 1:]):
            raise ValueError("电影、电视剧、动漫、未识别目录不能相同或互相包含")
    return {"dirs": dirs,
            "subcategories": get_value(key(drive, "subcategories"), False) is True,
            "reuse": get_value(key(drive, "reuse"), True) is True}


def validate_config(config):
    for name in tuple(config):
        if name.startswith("cloud_route_") and name.endswith("_enabled"):
            drive = name[len("cloud_route_"):-len("_enabled")]
            settings(config.get, drive)


def media_kind(media, category=""):
    value = getattr(media, "type", None)
    kind = str(getattr(value, "value", value) or "").casefold()
    if kind in {"movie", "电影"}:
        return "movie"
    if kind not in {"tv", "电视剧", "剧集", "series"}:
        return "unknown"
    tmdb = getattr(media, "tmdb_info", None)
    tmdb = tmdb if isinstance(tmdb, dict) else {}
    genres = []
    for values in (getattr(media, "genre_ids", None), getattr(media, "genres", None),
                   tmdb.get("genre_ids"), tmdb.get("genres")):
        if isinstance(values, (list, tuple, set)):
            genres.extend(values)
    for item in genres:
        if isinstance(item, dict):
            if str(item.get("id")) == "16" or str(item.get("name", "")).casefold() in _ANIME:
                return "anime"
        elif str(item).casefold() in _ANIME | {"16"}:
            return "anime"
    categories = (category, getattr(media, "category", None),
                  getattr(media, "library_category", None))
    if any(str(c or "").split("/")[-1].strip().casefold() in _ANIME for c in categories):
        return "anime"
    source = str(getattr(media, "media_source", "") or "").casefold()
    if source in {"bangumi", "anilist"}:
        return "anime"
    return "tv"


def category_parts(route, media, category=""):
    kind = media_kind(media, category)
    parts = route["dirs"][kind]
    if route["subcategories"] and category and kind != "unknown":
        # A stable category identifier is not a directory name.
        if re.fullmatch(r"[0-9a-f]{8}-[0-9a-f-]{27,}", category, re.I):
            return parts
        extra = relative_parts(category)
        if extra != parts and extra[-1] != parts[-1]:
            return parts + extra
    return parts


def _normalized(value):
    return unicodedata.normalize("NFKC", str(value)).strip().casefold()


def _identity(name):
    name = unicodedata.normalize("NFKC", str(name)).strip()
    year = media_id = ""
    while True:
        m = _ID.search(name)
        if m and not media_id:
            media_id, name = m.group(1), name[:m.start()].strip()
            continue
        m = _YEAR.search(name)
        if m and not year:
            year, name = m.group(1), name[:m.start()].strip()
            continue
        break
    return _normalized(name), year, media_id


def _safe_name(name):
    return (isinstance(name, str) and name not in {"", ".", ".."}
            and "/" not in name and name == name.strip()
            and not _INVALID.search(name))


def _season_number(name):
    match = _SEASON.fullmatch(name.strip())
    return int(next(x for x in match.groups() if x)) if match else None


def select_title_folder(names, canonical, title, year="", tmdb_id=""):
    """Reuse only a unique title/year or explicit identity within the selected category."""
    names = [name for name in names if _safe_name(name)]
    if canonical in names:
        return canonical
    expected = _normalized(title)
    if not expected or _identity(canonical)[0] != expected:
        return canonical
    year, tmdb_id = str(year or ""), str(tmdb_id or "")
    scored, conflict = [], False
    for name in names:
        label, candidate_year, candidate_id = _identity(name)
        if label != expected:
            continue
        if candidate_id and tmdb_id and candidate_id != tmdb_id:
            conflict = True
            continue
        if candidate_year and year and candidate_year != year:
            conflict = True
            continue
        if candidate_id and not tmdb_id or candidate_year and not year:
            conflict = True
            continue
        score = 3 if candidate_id and tmdb_id else 2 if candidate_year and year else 1
        scored.append((score, name))
    if not scored:
        return canonical
    best = max(score for score, _ in scored)
    matched = [name for score, name in scored if score == best]
    if len(matched) != 1 or (best == 1 and conflict):
        raise ValueError("存在多个可能的同名影视目录，请确认分类目录后重试")
    return matched[0]


_COLLECTION_SUFFIX = re.compile(
    r"(?:\s*[(（]\s*(?:系列|合集|collection)\s*[)）]|\s*(?:系列|合集)|\s+collection)$", re.I
)


def _collection_label(name):
    label = _COLLECTION_SUFFIX.sub("", name.strip()).strip()
    if _normalized(label) in {"james bond", "詹姆斯·邦德", "詹姆斯邦德", "007", "007:詹姆斯·邦德", "007系列电影"}:
        return "007"
    return label.replace(":", "：")


def movie_collection_folder(media):
    """Only TMDB movie membership may introduce a collection, never a title prefix."""
    if media_kind(media) != "movie":
        return None
    detail = getattr(media, "tmdb_info", None)
    member = detail.get("belongs_to_collection") if isinstance(detail, dict) else None
    if not isinstance(member, dict):
        return None
    ident, name = member.get("id"), member.get("name")
    if not re.fullmatch(r"[1-9][0-9]*", str(ident)) or not isinstance(name, str):
        return None
    projected = getattr(media, "collection_id", None)
    if projected and str(projected) != str(ident):
        return None
    label = _collection_label(name)
    folder = label + "（系列）"
    if not _safe_name(label) or len(folder.encode("utf-8")) > 255:
        return None
    return folder


# Only exact names from verified movie metadata, never filename prefixes.
_MARVEL_SERIES = {
    "蜘蛛侠": ("蜘蛛侠", "超凡蜘蛛侠", "蜘蛛侠动画", "蜘蛛侠：平行宇宙", "蜘蛛侠：英雄",
             "Spider-Man", "The Amazing Spider-Man", "Spider-Man (Avengers)", "Spider-Man: Spider-Verse"),
    "复仇者联盟": ("复仇者联盟", "The Avengers", "Avengers"),
    "钢铁侠": ("钢铁侠", "Iron Man"), "雷神": ("雷神", "Thor"),
    "美国队长": ("美国队长", "Captain America"), "金刚狼": ("金刚狼", "Wolverine", "The Wolverine"),
    "X战警": ("X战警", "X-Men"), "死侍": ("死侍", "Deadpool"), "毒液": ("毒液", "Venom"),
    "刀锋战士": ("刀锋战士", "Blade"), "蚁人": ("蚁人", "Ant-Man"),
    "奇异博士": ("奇异博士", "Doctor Strange"), "黑豹": ("黑豹", "Black Panther"),
    "银河护卫队": ("银河护卫队", "Guardians of the Galaxy"),
    "神奇四侠": ("神奇四侠", "Fantastic Four"), "灵魂战车": ("灵魂战车", "Ghost Rider"),
    "惩罚者": ("惩罚者", "The Punisher", "Punisher"), "惊奇队长": ("惊奇队长", "Captain Marvel"),
}
_MARVEL_LABELS = {_normalized(alias): name for name, aliases in _MARVEL_SERIES.items() for alias in aliases}
# Standalone films and reboots lacking a common TMDB collection.
_MARVEL_MOVIES = {
    ("black widow", "2021"): "", ("eternals", "2021"): "",
    ("shang-chi and the legend of the ten rings", "2021"): "",
    ("the incredible hulk", "2008"): "", ("hulk", "2003"): "",
    ("daredevil", "2003"): "", ("elektra", "2005"): "",
    ("fantastic four", "2015"): "神奇四侠", ("the punisher", "2004"): "惩罚者",
    ("punisher: war zone", "2008"): "惩罚者",
    ("spider-man: into the spider-verse", "2018"): "蜘蛛侠",
    ("spider-man: across the spider-verse", "2023"): "蜘蛛侠",
}


def _collection_levels(media):
    folder = movie_collection_folder(media)
    normal = (folder,) if folder else ()
    if media_kind(media) != "movie":
        return ()
    info = getattr(media, "tmdb_info", None)
    info = info if isinstance(info, dict) else {}
    for genres in (getattr(media, "genre_ids", None), info.get("genre_ids"), info.get("genres")):
        if isinstance(genres, (list, tuple, set)) and any(
                str(g.get("id") if isinstance(g, dict) else g) == "99" for g in genres):
            return normal
    label = _MARVEL_LABELS.get(_normalized(_collection_label(folder))) if folder else None
    mid = str(getattr(media, "tmdb_id", None) or info.get("id") or "")
    if re.fullmatch(r"[1-9]\d*", mid) and (not info.get("id") or str(info["id"]) == mid):
        original = info.get("original_title") or getattr(media, "original_title", "")
        year = str(getattr(media, "year", "") or "")
        label = _MARVEL_MOVIES.get((_normalized(original), year), label)
        companies = info.get("production_companies")
        if label is None and isinstance(companies, (list, tuple)) and any(
                isinstance(c, dict) and c.get("name") == "Marvel Studios" for c in companies):
            label = ""
    if label is None:
        return normal
    return ("漫威（系列）",) + ((label + "（系列）",) if label else ())


def _existing_level(folder, existing):
    matches = [name for name in existing if _safe_name(name) and _COLLECTION_SUFFIX.search(name)
               and _normalized(_collection_label(name)) == _normalized(_collection_label(folder))]
    if len(matches) > 1:
        raise ValueError("存在多个匹配的电影系列目录，请确认后重试")
    return matches[0] if matches else folder


def collection_path(media, relative_name, existing=()):
    """Preserve explicit nested templates and each movie's own folder."""
    path = PurePosixPath(relative_name)
    if len(path.parts) != 2 or path.is_absolute() or ".." in path.parts or _COLLECTION_SUFFIX.search(path.parts[0]):
        return path
    levels = _collection_levels(media)
    if not levels:
        return path
    return PurePosixPath(_existing_level(levels[0], existing), *levels[1:]) / path


def movie_template(media, relative_name, source):
    """Only normalize the plain title/year template, preserving custom paths and IDs."""
    from .bt_naming import numbered_title
    path = PurePosixPath(relative_name)
    if media_kind(media) != "movie" or len(path.parts) != 2 or path.is_absolute():
        return path
    title = str(getattr(media, "title", "") or "")
    year = str(getattr(media, "year", "") or "")
    label, stamp, _ = _identity(path.parts[0])
    if not title or not year or stamp != year or label != _normalized(title):
        return path
    suffix = _ID.search(path.parts[0])
    title = numbered_title(title, str(source or ""))
    title = re.sub(r"\s*[:：]\s*", "：", title)
    title = re.sub(r"\s*\((上|下|中)\)", r"（\1）", title)
    folder = f"{title} ({year})" + (suffix[0] if suffix else "")
    return PurePosixPath(folder, path.name) if _safe_name(folder) else path


def resolve_relative(route, cloud_root, media, category, relative_name, season, list_dirs):
    """Return one relative path for cloud writes and local STRM mirrors."""
    relative = PurePosixPath(relative_name)
    if (relative.is_absolute() or not relative.parts or ".." in relative.parts
            or any(not _safe_name(p) for p in relative.parts)):
        raise ValueError("无效的媒体命名路径")
    parts = list(relative.parts)
    base = category_parts(route, media, category)
    reuse = route["reuse"] and len(parts) >= 2 and media_kind(media, category) != "unknown"
    parent = PurePosixPath(cloud_root).joinpath(*base)
    names = list_dirs(parent) if reuse else []
    grouped = collection_path(media, relative)
    for level in grouped.parts[:-len(parts)]:
        if _normalized(base[-1]) == _normalized(level):
            continue
        folder = _existing_level(level, names)
        parent = parent / folder
        base += (folder,)
        names = list_dirs(parent) if folder in names else []
    if reuse:
        parts[0] = select_title_folder(
            names, parts[0], getattr(media, "title", ""),
            getattr(media, "year", ""), getattr(media, "tmdb_id", ""))
        if (parts[0] in names and len(parts) >= 3 and season is not None
                and _season_number(parts[1]) == int(season)):
            existing = list_dirs(parent / parts[0])
            if parts[1] not in existing:
                candidates = [name for name in existing if _safe_name(name)
                              and _season_number(name) == int(season)]
                if len(candidates) > 1:
                    raise ValueError("存在多个匹配的季目录，请确认后重试")
                if candidates:
                    parts[1] = candidates[0]
    return PurePosixPath(*base, *parts)


def subscription_season_candidates(cloud_root, primary, legacy, media, season, extra_bases, list_dirs):
    """Read-only union of exact identity matches in known category roots.

    A legacy location is never a write destination. Failed or ambiguous reads
    propagate to the caller, which must not interpret them as missing episodes.
    """
    root = PurePosixPath(cloud_root)
    if not root.is_absolute() or ".." in root.parts:
        raise ValueError("无效的媒体库根目录")
    season = int(season)
    expected_title = _normalized(getattr(media, "title", "") or "")
    expected_year = str(getattr(media, "year", "") or "")
    expected_id = str(getattr(media, "tmdb_id", "") or "")
    candidates = set()
    bases = set()
    canonical = set()

    def scoped(value):
        path = PurePosixPath(value)
        if (path == root or not path.is_relative_to(root)
                or any(not _safe_name(p) for p in path.relative_to(root).parts)):
            raise ValueError("订阅目录超出当前网盘媒体库范围")
        return path

    for value in (primary, legacy):
        if value is None:
            continue
        path = scoped(value)
        candidates.add(path)
        if _season_number(path.name) == season and path.parent != root:
            canonical.add(path.parent.name)
            if path.parent.parent != root:
                bases.add(scoped(path.parent.parent))
    for base in extra_bases:
        bases.add(scoped(base))

    labels = {expected_title} | {_identity(name)[0] for name in canonical}
    labels.discard("")
    for base in sorted(bases):
        strong, weak, conflict = set(), set(), False
        for name in list_dirs(base):
            if not _safe_name(name):
                continue
            title, year, media_id = _identity(name)
            if title not in labels and not (expected_id and media_id == expected_id):
                continue
            if ((media_id and media_id != expected_id)
                    or (year and year != expected_year)):
                conflict = True
                continue
            if name in canonical or (media_id and media_id == expected_id) or (year and year == expected_year):
                strong.add(name)
            else:
                weak.add(name)
        if weak and (conflict or len(weak) > 1):
            raise ValueError("订阅存在无法安全确认的同名目录，暂停补集")
        for name in sorted(strong | weak):
            show = scoped(base / name)
            for child in list_dirs(show):
                if _safe_name(child) and _season_number(child) == season:
                    candidates.add(scoped(show / child))
    return sorted(candidates)
