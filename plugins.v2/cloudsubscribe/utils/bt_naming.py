"""Source-evidenced BT names for inbox intake; no cloud or LLM side effects."""
from __future__ import annotations

import json
import re
import unicodedata
from pathlib import PurePosixPath

# Order is independent of the model. Only literal source evidence is offered.
TECH = (
    ("2in1", r"2[ ._-]*in[ ._-]*1|剧场版\s*[+＋和及]\s*加长版"),
    ("Extended", r"\bextended\b|加长版"), ("Theatrical", r"\btheatrical\b|剧场版"),
    ("Unrated", r"\bunrated\b|未分级版"), ("Directors.Cut", r"director.?s[ ._-]*cut|导演剪辑版"),
    ("IMAX", r"\bimax\b"), ("V2", r"(?<!\w)v2(?!\w)"), ("V3", r"(?<!\w)v3(?!\w)"),
    ("ULTRAHD.BluRay", r"ultra[ ._-]*hd[ ._-]*blu[ ._-]*ray|uhd[ ._-]*blu[ ._-]*ray|uhd[ ._-]*原盘"),
    ("BluRay", r"blu[ ._-]*ray|蓝光原盘"), ("REMUX", r"\bremux\b"),
    ("WEB-DL", r"\bweb[ ._-]*dl\b"), ("WEBRip", r"\bweb[ ._-]*rip\b"), ("HDTV", r"\bhdtv\b"),
    ("2160p", r"(?<!\d)2160p|(?<!\w)4k(?!\w)|uhd"), ("1080p", r"(?<!\d)1080p"),
    ("1080i", r"(?<!\d)1080i"), ("720p", r"(?<!\d)720p"), ("4320p", r"(?<!\d)4320p|(?<!\w)8k(?!\w)"),
    ("3D", r"(?<!\w)3d(?!\w)"), ("60fps", r"\b60[ ._-]*fps\b"), ("HEVC", r"\bhevc\b|\bh[ ._-]*265\b"),
    ("x265", r"\bx265\b"), ("AVC", r"\bavc\b|\bh[ ._-]*264\b"), ("x264", r"\bx264\b"), ("AV1", r"\bav1\b"),
    ("DV", r"dolby[ ._-]*vision|(?<!\w)dv(?!\w)"), ("HDR10+", r"hdr10\+"), ("HDR10", r"hdr10(?!\+)"),
    ("HDR", r"(?<!\w)hdr(?![\w+])"), ("TrueHD", r"true[ ._-]*hd"),
    ("DTS-X", r"dts[ ._:\-：]*x"), ("DTS-HD.MA", r"dts[ ._-]*hd[ ._-]*ma"),
    ("DTS-HD", r"dts[ ._-]*hd(?![ ._-]*ma)"), ("DTS", r"\bdts\b"),
    ("DDP", r"\bddp\b|e[ ._-]*ac3"), ("AC3", r"\bac3\b"), ("AAC", r"\baac\b"),
    ("FLAC", r"\bflac\b"), ("LPCM", r"\blpcm\b"),
    ("7.1", r"(?<!\d)7\.1(?!\d)"), ("5.1", r"(?<!\d)5\.1(?!\d)"),
    ("2.0", r"(?<!\d)2\.0(?!\d)"), ("Atmos", r"\batmos\b"),
)
NOTES = (
    ("剧场加长", r"剧场版\s*[+＋和及]\s*加长版|2[ ._-]*in[ ._-]*1"),
    ("加长", r"加长版"), ("剧场", r"剧场版"), ("重制", r"重制版"),
    ("公映次国", r"公映.{0,8}(?:次世代|次国)|次世代.{0,8}公映"),
    ("双次国", r"双(?:格式|版本)?(?:国语次世代|次世代国语|次国)|双次国"),
    ("次国", r"国语次世代|次世代国语|次国语|次国|国次"),
    ("全景国", r"国语全景声|全景声国语|全景国"), ("临境国", r"国语(?:\d[.\d]*)?临境声|临境声国语|临境国"),
    ("DTS-X国", r"国语.{0,3}dts[ ._:\-：]*x|国配.{0,3}dts[ ._:\-：]*x|dts[ ._:\-：]*x.{0,4}(?:国语|国配)"),
    ("DTS-HD国", r"国语.{0,3}dts[ ._-]*hd|dts[ ._-]*hd.{0,4}国语"),
    ("AC3国", r"国语.{0,4}ac3|ac3.{0,4}(?:国语|国配)"),
    ("上译", r"上译"), ("京译", r"京译"), ("六区国", r"六区(?:国语|国配)"), ("央视国", r"央视(?:国语|国配)"),
    ("德加拉国", r"德加拉"), ("台配", r"台配|台版国语"), ("粤语", r"粤语|粤配"),
    ("国语", r"国语|国配"), ("原生中字", r"自带中字|原盘中字|原生中字"),
    ("简繁英", r"简英繁|简繁英"), ("简繁双语", r"简繁双语|简繁.{0,5}双语|双语.{0,5}简繁"),
    ("简繁", r"简繁|繁简"), ("简英", r"简英"), ("双语特效", r"双语特效"),
    ("特效字幕", r"特效(?:[一二三四五六七八九十\d]+)?字幕|特效中字"),
    ("双导评", r"双导评|两条导评"), ("导评", r"导评|导演评论"),
    ("花絮", r"花絮"), ("短片", r"短片|minimovie"),
    ("IG菜修", r"ig[ ._-]*菜单(?:修改|改|新增)|ig菜修|ig菜改"),
    ("菜修", r"(?:bdj[ ._-]*)?菜单(?:修改|改|新增)|菜修|菜改|新增按钮"),
    ("菜单汉化", r"菜单(?:全)?汉化"), ("无中字", r"无中字"), ("无字幕", r"无字幕"),
)
GROUPS = ("SGNB", "CHDBits", "HDSky", "FRDS", "MTeam", "CMCT", "OurBits", "HDS", "HDChina", "TTG", "WiKi", "PTER", "HDC")


class NamingRejected(ValueError):
    """A safe, actionable deferral, never a destructive fallback."""


def dotted_title(value):
    # Keep title hyphens/apostrophes and Unicode; remove filesystem delimiters.
    value = unicodedata.normalize("NFC", str(value or ""))
    return re.sub(r"[.\s]+", ".", re.sub(r'[/\\:*?"<>|\[\]{}：！？，。；、\x00-\x1f\x7f]+', " ", value)).strip(".")


def identity_prefix(title, english, year, season=None, episode=None):
    title, english, year = dotted_title(title), dotted_title(english), str(year or "")
    if not title or not english or not re.fullmatch(r"(?:18|19|20|21)\d{2}", year):
        raise NamingRejected("unverified_title")
    parts = [title]
    if title.casefold() != english.casefold():
        parts.append(english)
    parts.append(year)
    if episode is not None:
        if type(season) is not int or not 0 <= season <= 99 or type(episode) is not int or not 1 <= episode <= 9999:
            raise NamingRejected("unverified_episode")
        parts.append(f"S{season:02d}E{episode:02d}")
    return ".".join(parts)


def _match_rules(source, rules):
    return {label: m.group(0) for label, pattern in rules
            if (m := re.search(pattern, source, re.I))}


def evidence(source, team=""):
    tags, notes = _match_rules(source, TECH), _match_rules(source, NOTES)
    # Disc and numbered editions are identity-bearing, not optional notes.
    for m in re.finditer(r"(?i)(?<!\w)(?:disc|disk|cd)[ ._-]*0*(\d{1,2})(?!\d)", source):
        tags["Disc" + str(int(m[1]))] = m[0]
    for m in re.finditer(r"第\s*(\d{1,4})\s*部", source):
        notes["第" + str(int(m[1])) + "部"] = m[0]
    # Never turn a leading library sort number into a release number.
    groups = {}
    for label in GROUPS:
        if m := re.search(r"(?<![A-Za-z0-9])" + re.escape(label) + r"(?![A-Za-z0-9])", source, re.I):
            groups[label] = m[0]
    if (isinstance(team, str) and re.fullmatch(r"[A-Za-z0-9@_-]{2,40}", team)
            and re.search(r"(?<![A-Za-z0-9])" + re.escape(team) + r"(?![A-Za-z0-9])", source, re.I)
            and team.casefold().split("@", 1)[0] not in {x.casefold() for x in groups}):
        groups[team] = team
    # CHDBits is the publication site when a release explicitly says SGNB@CHDBits.
    if "SGNB" in groups and re.search(r"sgnb\s*@\s*chd", source, re.I):
        groups.pop("CHDBits", None)
    return tags, notes, groups


def safe_target(name):
    return (isinstance(name, str) and bool(name) and name == name.strip()
            and not re.search(r'[/\\:*?"<>|\x00-\x1f\x7f]', name)
            and len((name + ".strm").encode("utf-8")) <= 255)


def is_standard(source, prefix):
    if not safe_target(source) or not source.startswith(prefix):
        return False
    stem = PurePosixPath(source).stem
    tail = stem[len(prefix):]
    # Exactly one optional terminal bracket, no raw size or verbose whitespace.
    return bool(re.fullmatch(r"(?:\.[A-Za-z0-9+@_'’-]+)*(?:-\[[^\[\]\s]+\])?", tail)
                and not re.search(r"(?i)\d+(?:\.\d+)?[ .]*(?:GB|GiB)(?:[.\]]|$)", stem))


def render(source, prefix, choices, team=""):
    tags, notes, groups = evidence(source, team)
    if not isinstance(choices, dict) or set(choices) != {"tags", "notes"}:
        raise NamingRejected("invalid_ai_result")
    selected = {}
    for key, allowed in (("tags", tags), ("notes", notes)):
        values = choices[key]
        if (not isinstance(values, list) or len(values) > 40
                or any(not isinstance(v, str) or v not in allowed for v in values)):
            raise NamingRejected("unsupported_ai_evidence")
        selected[key] = set(values)
    # Preserve explicit disc/edition and producer numbering regardless of AI choice.
    t = selected["tags"] | {x for x in tags if x.startswith("Disc") or x in {"2in1", "Extended", "Theatrical", "Unrated", "Directors.Cut", "V2", "V3"}}
    if "2in1" in t:
        t -= {"Extended", "Theatrical"}
    if "ULTRAHD.BluRay" in t:
        t.discard("BluRay")
    if "DTS-HD.MA" in t or "DTS-X" in t or "DTS-HD" in t:
        t.discard("DTS")
    if "HDR10+" in t:
        t.discard("HDR10")
    if len(t & {"2160p", "1080p", "1080i", "720p", "4320p"}) > 1:
        raise NamingRejected("ambiguous_resolution")
    n = selected["notes"] | {x for x in notes if re.fullmatch(r"第\d+部", x)}
    if "剧场加长" in n:
        n -= {"剧场", "加长"}
    if n & {"公映次国", "双次国", "全景国", "临境国", "DTS-X国", "DTS-HD国", "AC3国"}:
        n.discard("国语")
    if n & {"公映次国", "双次国"}:
        n.discard("次国")
    if n & {"简繁英", "简繁双语"}:
        n.discard("简繁")
    if "IG菜修" in n:
        n.discard("菜修")
    if "双导评" in n:
        n.discard("导评")
    # A model may resolve ambiguity, but must not drop every explicit property.
    if (tags and not t) or (notes and not n):
        raise NamingRejected("empty_ai_selection")
    ordered_tags = [v for v in tags if v in t]
    ordered_notes = [*groups, *[v for v in notes if v in n and v.startswith("第")],
                     *[v for v in notes if v in n and not v.startswith("第")]]
    name = prefix + ("." + ".".join(ordered_tags) if ordered_tags else "")
    if ordered_notes:
        name += "-[" + ".".join(ordered_notes) + "]"
    name += PurePosixPath(source).suffix
    if not safe_target(name):
        raise NamingRejected("target_name_too_long_or_unsafe")
    return name


def parse_choices(text):
    if not isinstance(text, str) or len(text) > 8192:
        raise NamingRejected("invalid_ai_result")
    text = text.strip()
    if text.startswith("\x60\x60\x60"):
        text = re.sub(r"^\x60\x60\x60(?:json)?\s*|\s*\x60\x60\x60$", "", text, flags=re.I)
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        raise NamingRejected("invalid_ai_result") from None
