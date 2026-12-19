import re
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import PurePosixPath

_TV_RANGE = re.compile(
    r"(?i)(?<![A-Za-z0-9])s(?P<s>\d{1,2})[\s._-]*e(?P<e1>\d{1,3})[\s._-]*e(?P<e2>\d{1,3})(?!\d)"
)
_TV = re.compile(
    r"(?i)(?<![A-Za-z0-9])(?:s(?P<s>\d{1,2})[\s._-]*e(?P<e>\d{1,3})(?P<part>[A-Za-z])?(?=[\s._-]|$)(?!\d)|(?P<s2>\d{1,2})x(?P<e2>\d{2})(?!\d))"
)
_AIR_DATE = re.compile(
    r"(?<!\d)(?P<y>(?:19|20)\d{2})[\s._-](?P<m>\d{2})[\s._-](?P<d>\d{2})(?!\d)"
)
_YEAR = re.compile(r"(?<!\d)((?:19|20)\d{2})(?!\d)")
_NOISE = re.compile(
    r"(?i)\b("
    r"1080p|720p|2160p|480p|4k|uhd|bluray|blu-ray|bdrip|brrip|webrip|web-dl|webdl|"
    r"web dl|hdtv|dvdrip|hdrip|x264|x265|xvid|divx|h\.?264|h\.?265|hevc|aac|ac3|eac3|"
    r"dts|hdr|remux|proper|repack|extended|theatrical|amzn|atmos|10bit|yts|rarbg|yify|"
    r"sample|cam|telesync|hdcam|scr|r5"
    r")\b"
)
_SITE_PREFIX = re.compile(r"(?i)^www\.[a-z0-9.-]+\.(?:com|org|net)\s*-\s*")
_BRACKET_PREFIX = re.compile(r"^\[[^\]]+\]\s*-?\s*")
_GROUP_SUFFIX = re.compile(
    r"(?i)-(?!(?:19|20)\d{2}$)(?!e\d+$)(?!s\d{1,2}e\d)[a-z0-9]{2,15}$"
)


_EXTRA_TOKEN = {"sample", "trailer", "extra", "extras"}
_ANIME_EP = re.compile(r"(?i)(?<![A-Za-z0-9])(?:e|ep|episode)[\s._-]*(?P<e>\d{1,4})(?!\d)")
_ANIME_DASH = re.compile(r"(?i)[\s._]+-[\s._]+(?P<e>\d{2,4})(?!\d)")
_ABS_END = re.compile(r"(?i)[\s._-]+(?P<e>\d{2,3})$")
_YEAR_SPAN = re.compile(r"(?P<a>(?:19|20)\d{2})\s*[-–]\s*(?P<b>(?:19|20)\d{2})\s*$")
_ORDINAL_SEASON = re.compile(r"(?i)(?<!\d)(\d{1,2})(?:st|nd|rd|th)[\s._-]*season\b")
_SEASON_WORD = re.compile(r"(?i)\bseason[\s._-]*0*(\d{1,2})\b")
_THE_FINAL = re.compile(r"(?i)(?:^|[\s._-])the[\s._-]*final(?:[\s._-]|$)")
_SPECIAL = re.compile(r"(?i)(?:^|[\s._-])special[\s._-]*(\d{1,3})(?:[\s._-]|$)")
_OVA = re.compile(
    r"(?i)(?<![A-Za-z0-9])(?:s(?P<season>\d{1,2})[\s._-]*)?(?:ova|sp)[\s._-]*(?P<index>\d{1,3})(?!\d)"
)
_SEASON_SPECIAL = re.compile(
    r"(?i)(?<![A-Za-z0-9])s(?P<season>\d{1,2})[\s._-]*s(?P<index>\d{1,3})(?![\dE])"
)


def season_words(text: str) -> tuple[int | None, bool]:
    """A season number in a folder or filename, and whether the text says 'the final'."""
    ordinal = _ORDINAL_SEASON.search(text or "")
    if ordinal:
        return int(ordinal.group(1)), False
    word = _SEASON_WORD.search(text or "")
    if word:
        return int(word.group(1)), False
    if _THE_FINAL.search(text or ""):
        return None, True
    return None, False


_SEASON_TAG = re.compile(
    r"(?i)(?:^|[\s._-])(?:\d{1,2}(?:st|nd|rd|th)[\s._-]*season|season[\s._-]*0*\d{1,2}|the[\s._-]*final)(?=[\s._-]|$)"
)
_DUB_TAG = re.compile(r"(?i)(?:^|[\s._-])(?:dubbed|subbed|dub|sub)(?=[\s._-]|$)")


def _web_show_title(prefix: str) -> str:
    """Drop season and dub tags. A hyphenated web name becomes separate words."""
    text = prefix or ""
    previous = None
    while text != previous:
        previous = text
        text = _SEASON_TAG.sub(" ", text)
        text = _DUB_TAG.sub(" ", text)
    text = text.strip(" .-_")
    if text and " " not in text and "-" in text:
        text = text.replace("-", " ")
    return text
_INITIALS = re.compile(r"(?<![A-Za-z])((?:[A-Za-z]\.){2,}[A-Za-z]\.?)(?![A-Za-z])")


@dataclass(frozen=True)
class ParsedName:
    kind: str
    title: str
    year: int | None = None
    season: int | None = None
    episode: int | None = None
    episode_end: int | None = None
    air_date: str | None = None
    absolute: bool = False
    final_season: bool = False
    part: str = ""


def _strip_release_wrapping(stem: str) -> str:
    """Drop a site prefix, a [site] tag, and a trailing scene-group suffix."""
    text = stem.strip()
    previous = None
    while text and text != previous:
        previous = text
        text = _SITE_PREFIX.sub("", text)
        text = _BRACKET_PREFIX.sub("", text)
    text = re.sub(r"\s*\[[^\]]+\]", " ", text)
    text = re.sub(r"\s*\[[^\]]*$", " ", text).strip()
    if "." in text:
        text = _GROUP_SUFFIX.sub("", text)
    return text.strip(" .-_")


def parse_media_filename(filename: str, *, today: date | None = None) -> ParsedName | None:
    today = today or date.today()
    stem = PurePosixPath(filename.replace("\\", "/")).stem
    stem = _strip_release_wrapping(stem)
    if not stem.strip():
        return None
    if _flagged_extra(stem):
        return ParsedName(kind="video", title=_clean(stem) or stem)
    ranged = _TV_RANGE.search(stem)
    if ranged:
        title = _clean(stem[: ranged.start()])
        if not title:
            return ParsedName(kind="video", title=_clean(stem) or stem)
        return ParsedName(
            kind="tv",
            title=title,
            season=int(ranged.group("s")),
            episode=int(ranged.group("e1")),
            episode_end=int(ranged.group("e2")),
        )
    extra = _OVA.search(stem) or _SEASON_SPECIAL.search(stem)
    if extra:
        title = _clean(stem[: extra.start()])
        title, year = _strip_year_range(title, today)
        index = int(extra.group("index"))
        season_bit = extra.groupdict().get("season")
        if season_bit:
            index = int(season_bit) * 100 + index
        if title and index > 0:
            return ParsedName(kind="tv", title=title, year=year, season=0, episode=index)
    tv = _TV.search(stem)
    if tv:
        season = int(tv.group("s") or tv.group("s2"))
        episode = int(tv.group("e") or tv.group("e2"))
        part = (tv.groupdict().get("part") or "").upper()
        raw_title = stem[: tv.start()]
        stripped, ranged_year = _strip_year_range(raw_title, today)
        title = _clean(stripped if ranged_year else raw_title)
        title, year = (title, ranged_year) if ranged_year else _strip_year_range(title, today)
        if not title:
            return ParsedName(kind="tv", title="", year=year, season=season, episode=episode, part=part)
        return ParsedName(kind="tv", title=title, year=year, season=season, episode=episode, part=part)
    special = _SPECIAL.search(stem)
    if special:
        title = _clean(stem[: special.start()])
        title, year = _strip_trailing_year(title, today)
        if title:
            return ParsedName(kind="tv", title=title, year=year, season=0, episode=int(special.group(1)))
    season_number, is_final = season_words(stem)
    episode_word = _ANIME_EP.search(stem) or _ANIME_DASH.search(stem)
    if episode_word and (season_number is not None or is_final):
        title = _clean(_web_show_title(stem[: episode_word.start()]))
        title, year = _strip_trailing_year(title, today)
        if title:
            return ParsedName(
                kind="tv",
                title=title,
                year=year,
                season=season_number,
                episode=int(episode_word.group("e")),
                final_season=is_final and season_number is None,
            )
    air = _air_date(stem)
    if air is not None:
        match, air_date = air
        title = _clean(stem[: match.start()])
        if title:
            return ParsedName(kind="tv", title=title, air_date=air_date)
    anime = _ANIME_EP.search(stem) or _ANIME_DASH.search(stem)
    if anime:
        title = _clean(_web_show_title(stem[: anime.start()]))
        title, year = _strip_trailing_year(title, today)
        if title:
            return ParsedName(
                kind="tv",
                title=title,
                year=year,
                episode=int(anime.group("e")),
                absolute=True,
            )
    span = _YEAR_SPAN.search(stem)
    if span:
        title = _clean(stem[: span.start()])
        if title:
            return ParsedName(kind="tv", title=title, year=int(span.group("a")))
    year_match = _release_year(stem, today or date.today())
    if year_match is not None:
        title = _clean(stem[: year_match.start()])
        if title:
            return ParsedName(kind="movie", title=title, year=int(year_match.group(1)))
    absolute = _ABS_END.search(stem)
    if absolute and not _YEAR.fullmatch(absolute.group("e")):
        title = _clean(stem[: absolute.start()])
        if title and title.casefold() not in {"sample", "trailer", "clip"}:
            return ParsedName(kind="tv", title=title, episode=int(absolute.group("e")), absolute=True)
    title = _clean(stem)
    if not title or title.casefold() in {"sample", "trailer", "clip", "scene"}:
        return ParsedName(kind="video", title=title or stem)
    return ParsedName(kind="video", title=title)


def _flagged_extra(stem: str) -> bool:
    """A bonus marker is not the movie. A title that merely contains the word still is."""
    from keeper.samples import is_sample_path

    if _TV.search(stem) or _TV_RANGE.search(stem):
        return False
    if is_sample_path(stem):
        return True
    if re.search(r"(?i)\b(?:featurette|deleted[\s._-]*scenes?)\b", stem):
        return True
    year = re.search(r"(?:19|20)\d{2}", stem)
    if year:
        tail = stem[year.end() :]
        return bool(re.search(r"(?i)(?:^|[._\-\s\)])(?:trailer|extras?)(?:$|[._\-\s])", tail))
    words = [part.casefold() for part in re.split(r"[\s._()\[\]]+", stem) if part]
    words = [part for part in words if not part.isdigit() and not _NOISE.search(part)]
    if words and all(part in {"trailer", "extra", "extras", "bonus"} for part in words):
        return True
    if len(words) >= 2 and words[-1] in {"trailer", "extra", "extras"} and words[-2] in {"bonus", "trailer", "extra", "extras", "sample"}:
        return True
    return bool(re.search(r"(?i)[._-]trailer(?:$|[._-])", stem))


def _air_date(stem: str):
    for match in _AIR_DATE.finditer(stem):
        year, month, day = int(match.group("y")), int(match.group("m")), int(match.group("d"))
        try:
            datetime(year, month, day)
        except ValueError:
            continue
        return match, f"{year:04d}-{month:02d}-{day:02d}"
    return None


def _release_year(stem: str, today: date):
    matches = [
        match
        for match in _YEAR.finditer(stem)
        if int(match.group(1)) <= today.year and not _part_of_resolution(stem, match)
    ]
    if not matches:
        return None
    first_token = re.split(r"[\s._()\[\]-]+", stem.strip(), maxsplit=1)[0]
    if len(matches) == 1 and first_token == matches[0].group(1):
        return None
    return matches[-1]


def _part_of_resolution(stem: str, match: re.Match) -> bool:
    before = stem[: match.start()]
    after = stem[match.end() :]
    if re.search(r"\d+x$", before):
        return True
    return bool(re.match(r"x\d", after))


def _strip_year_range(title: str, today: date) -> tuple[str, int | None]:
    """A trailing two-year run keeps the premiere and drops both years from the title."""
    text = (title or "").strip()
    trimmed = re.sub(r"[\s._-]+$", "", text)
    patterns = (
        r"(?P<a>(?:19|20)\d{2})\s*\(\s*(?P<b>(?:19|20)\d{2})\s*\)\s*$",
        r"\(\s*(?P<a>(?:19|20)\d{2})\s*[-–]\s*(?P<b>(?:19|20)\d{2})\s*\)\s*$",
        r"(?P<a>(?:19|20)\d{2})\s*[-–]\s*(?P<b>(?:19|20)\d{2})\s*$",
        r"(?P<a>(?:19|20)\d{2})\s+(?P<b>(?:19|20)\d{2})\s*$",
    )
    for pattern in patterns:
        match = re.search(pattern, trimmed)
        if match is None:
            continue
        first, second = int(match.group("a")), int(match.group("b"))
        if second < first or first < 1900 or second > today.year + 1 or second - first > 80:
            continue
        kept = trimmed[: match.start()].strip(" -._")
        if kept:
            return kept, first
    return _strip_trailing_year(text, today)


def _strip_trailing_year(title: str, today: date) -> tuple[str, int | None]:
    match = re.search(r"\s((?:19|20)\d{2})$", title)
    if match and int(match.group(1)) <= today.year:
        return title[: match.start()].strip(), int(match.group(1))
    return title, None


def _clean(value: str) -> str:
    saved: list[str] = []

    def hold(match: re.Match) -> str:
        raw = match.group(1)
        letters = re.findall(r"[A-Za-z]", raw)
        formed = ".".join(letters)
        if raw.endswith("."):
            formed += "."
        saved.append(formed)
        return f" §{len(saved) - 1}§ "

    value = re.sub(r"(?i)(?:^|[\s._-])t\d{2}[-_ ]?\d+\b", " ", value)
    value = re.sub(r"(?i)\b\d\.\d\b", " ", value)
    if re.search(r"(?i)(bluray|1080p|720p|2160p|x264|x265|webrip|dvdrip|hdtv)", value):
        value = re.sub(r"(?i)\.[a-z][a-z0-9]{1,14}$", "", value)
    text = _INITIALS.sub(hold, value)
    text = re.sub(r"(?<=\w)-(?=\w)", "§HY§", text)
    text = text.replace(".", " ").replace("_", " ")
    text = _NOISE.sub(" ", text)
    text = text.replace("-", " ")
    text = text.replace("§HY§", "-")
    text = _NOISE.sub(" ", text)
    text = re.sub(r"[()\[\]]", " ", text)
    text = re.sub(r"\s+", " ", text).strip(" -")
    for index, original in enumerate(saved):
        text = text.replace(f"§{index}§", original)
    return text
