"""MoviePilot recognition for local STRM naming; never rename cloud media."""
from __future__ import annotations

import re
import unicodedata
from pathlib import Path

from ...utils.smart_strm import MediaName, title_key
from ..media import recognize_media, tmdb_id_of

_EXPLICIT = re.compile(r"(?i)(?:\{|\[)tmdb(?:id)?[-:= ]+(\d+)(?:\}|\])")
_EPISODE = re.compile(r"(?i)(?<![a-z0-9])S(\d{1,2})E(\d{1,4})(?:[-.]?E(\d{1,4}))?(?!\d)")
_SEASON = re.compile(r"(?i)^(?:season[ ._-]*|s)(\d{1,2})$")

def english_title(info):
    for field in ("en_title", "english_title", "original_title", "title"):
        value = getattr(info, field, None)
        if not isinstance(value, str) or not value.strip():
            continue
        # TMDB original titles such as 1917, 300 and 65 are complete titles.
        if value.strip().isascii() and value.strip().isdigit():
            return value.strip()
        letters = [c for c in value if c.isalpha()]
        if letters and all("LATIN" in unicodedata.name(c, "") for c in letters):
            return value
    return None

def values(meta):
    return tuple(str(getattr(meta, key, "") or "") for key in ("name", "cn_name", "en_name"))

def numeric(value, *, minimum=1, maximum=9999):
    try:
        value = int(value)
        return value if minimum <= value <= maximum else None
    except (ValueError, TypeError):
        return None

class Recognizer:
    """Exact title/year or explicit TMDB identity, with per-run lookup reuse."""
    def __init__(self, chain):
        self.chain = chain
        self.cache = {}
        self.parsed = {}

    def meta(self, value):
        from app.core.metainfo import MetaInfo
        if value not in self.parsed:
            self.parsed[value] = MetaInfo(value)
        return self.parsed[value]

    def __call__(self, relative, filename):
        from app.schemas.types import MediaType
        file_meta = self.meta(filename)
        text = "/".join((*relative, filename))
        explicit = set(_EXPLICIT.findall(text))
        if len(explicit) > 1:
            return None
        explicit_id = int(next(iter(explicit))) if explicit else None
        code = _EPISODE.search(Path(filename).stem)
        episode = int(code[2]) if code else numeric(getattr(file_meta, "begin_episode", None))
        end = int(code[3]) if code and code[3] else numeric(getattr(file_meta, "end_episode", None)) or episode
        explicit_season = re.search(r"(?i)(?:\bS\d{1,2}\b|\bSeason[ ._-]*\d+|第\s*\d+\s*季|\b\d{1,2}x\d+)", filename)
        season = int(code[1]) if code else (
            numeric(getattr(file_meta, "begin_season", None), minimum=0, maximum=99)
            if explicit_season else None)
        dir_seasons = {int(m[1]) for part in relative if (m := _SEASON.fullmatch(part))}
        if len(dir_seasons) > 1 or (season is not None and dir_seasons and season not in dir_seasons):
            return None
        if season is None and dir_seasons:
            season = next(iter(dir_seasons))
        mtype = MediaType.TV if episode is not None else getattr(file_meta, "type", None)
        # Use the filename first, then its immediately containing media
        # directory (not the whole collection hierarchy).
        candidates = [(filename, file_meta)]
        for part in reversed(relative[-2:]):
            if not _SEASON.fullmatch(part):
                candidates.append((part, self.meta(part)))
        info = None
        for candidate_name, meta in candidates:
            year = str(getattr(meta, "year", "") or "")
            if not explicit_id and not any(len(title_key(x)) >= 2 for x in values(meta)):
                continue
            cache_key = (explicit_id, str(mtype), tuple(title_key(x) for x in values(meta)), year)
            if cache_key not in self.cache:
                self.cache[cache_key] = recognize_media(self.chain, meta=meta, mtype=mtype,
                    tmdb_id=explicit_id, cache=True)
            match = self.cache[cache_key]
            if not match or not tmdb_id_of(match) or match.type not in (MediaType.MOVIE, MediaType.TV):
                continue
            if explicit_id and tmdb_id_of(match) != explicit_id:
                continue
            english = english_title(match)
            canonical = str(getattr(match, "title", "") or "")
            known = {title_key(x) for x in (canonical, english, getattr(match, "original_title", None)) if x}
            known |= {title_key(canonical + " " + english)} if canonical and english else set()
            if not explicit_id and not any(title_key(v) in known and len(title_key(v)) >= 2 for v in values(meta)):
                continue
            if not explicit_id and candidate_name != filename:
                file_keys = {title_key(v) for v in values(file_meta) if len(title_key(v)) >= 2}
                if file_keys and not file_keys.intersection(known) and not (
                        episode is not None and code and code.start() == 0):
                    continue
            actual_year = str(getattr(match, "year", "") or "")
            years = {str(getattr(x, "year", "") or "") for _, x in candidates} - {""}
            # Season release years may differ from the series premiere year;
            # for movies a conflicting release year or lack of identity is unsafe.
            if match.type == MediaType.MOVIE and (years and years != {actual_year} or not years and not explicit_id):
                continue
            if not english or not canonical or not actual_year:
                continue
            info = match
            break
        if not info:
            return None
        english, title, year = english_title(info), str(info.title), str(info.year)
        title_dirs = []
        titles = {title_key(x) for x in (title, english, title + " " + english, getattr(info, "original_title", "")) if x}
        for part in relative:
            # A collection is not an individual movie/show title directory.
            if re.search(r"(?i)(?:合集|系列|全集|collection|trilogy|anthology|box[ ._-]?set)", part):
                continue
            stripped = re.sub(r"\s*\((?:18|19|20|21)\d{2}\)\s*$", "", part)
            if title_key(stripped) in titles or any(title_key(x) in titles for x in values(self.meta(part))):
                title_dirs.append(part)
        if info.type == MediaType.TV:
            if episode is None or end is None or not 1 <= episode <= end <= 9999 or end - episode > 100:
                return None
            if code and re.match(r"(?i)[.-]?E\d+", Path(filename).stem[code.end():]):
                return None
            listed = getattr(file_meta, "episode_list", None)
            if listed:
                try:
                    parsed = sorted(set(int(x) for x in listed))
                    if parsed != list(range(episode, end + 1)):
                        return None
                except (TypeError, ValueError):
                    return None
            if season is None:
                available = getattr(info, "seasons", None)
                known = {numeric(x) for x in available} - {None} if isinstance(available, dict) else set()
                if known != {1} and numeric(getattr(info, "number_of_seasons", None)) != 1:
                    return None
                season = 1
            if not 0 <= season <= 99:
                return None
            kind = "tv"
            episodes = tuple(range(episode, end + 1))
        else:
            if episode is not None or season is not None:
                return None
            kind, episodes = "movie", ()
        genre = getattr(info, "genre_ids", None) or ()
        anime = any(str(x) == "16" for x in genre) or any(x.casefold() in {"动漫", "anime", "动画"} for x in relative)
        return MediaName(title, english, year, kind, season, episodes, anime, tuple(title_dirs),
                         str(getattr(file_meta, "resource_team", "") or ""), str(tmdb_id_of(info)))
