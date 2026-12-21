"""Folder plans for music albums and audiobook units.

Tags are read first. An audiobook unit is one book, even when it is a folder of
chapter files. A music album is one MusicBrainz lookup, not one per track.
"""

from __future__ import annotations

import json
import re
import time
import unicodedata
from collections import defaultdict
from pathlib import Path
from urllib.parse import quote

from keeper.catalog_cache import stamp, usable
from keeper.names import sanitize_segment

AUDIO_EXT = {
    ".flac", ".mp3", ".m4a", ".m4b", ".ogg", ".opus", ".wav", ".aiff", ".aif", ".alac", ".wma", ".aac",
}
AUDIOBOOK_EXT = {".m4b", ".m4a", ".mp3", ".flac", ".ogg", ".opus", ".aac", ".wma"}
MUSIC_EXT = {".flac", ".mp3", ".m4a", ".ogg", ".opus", ".wav", ".aiff", ".aif", ".alac", ".wma"}
AUDIOBOOK_COMPANION = {".jpg", ".jpeg", ".png", ".cue", ".nfo", ".pdf"}
MUSIC_COMPANION = {".jpg", ".jpeg", ".png", ".lrc", ".cue", ".log"}

_DISC = re.compile(r"(?i)^(?:cd|disc|disk)\s*0*\d+\b")
_TRACK_PREFIX = re.compile(r"^(?:\d{1,3}\s*[-.]\s*)+")
_YEAR = re.compile(r"\b(?:19|20)\d{2}\b")
_NOISE = re.compile(
    r"(?i)[\[(][^)\]]{0,48}?(?:unabridged|abridged|retail|audiobook|audio\s*book|"
    r"narrated by|read by|mp3|m4b|flac|ogg|opus|aac|wma|kbps|cdrip|web|"
    r"\d+\s*bit|\d+\s*khz|v[02])[^)\]]{0,24}[\])]"
    r"|\b(?:unabridged|abridged|retail|audiobook|audio\s*book)\b"
    r"|\b\d{2,3}\s*kbps\b"
    r"|\b(?:narrated by|read by)\b[^)\]]*\)?"
)
_SCENE = re.compile(
    r"(?i)[\[(][^)\]]{0,40}?(?:flac|mp3|web|cdrip|v[02]|kbps|\d+\s*bit|\d+\s*khz)[^)\]]{0,20}[\])]"
    r"|\b(?:cdrip|web-?dl|web)\b"
    r"|\b\d{2,3}\s*kbps\b"
    r"|\b\d+\s*bit(?:\s*[-/]\s*\d+\s*khz)?\b"
)
_VARIOUS = {"various artists", "various", "va", "compilation"}
_MB_PAUSE = 1.0


def plan_audio_libraries(rows, plans: dict, settings, client=None) -> None:
    """Fill plans for music and audiobook rows. Other media types are ignored."""
    music = [row for row in rows if str(row["media_type"]) == "music"]
    books = [row for row in rows if str(row["media_type"]) == "audiobook"]
    if books:
        _plan_audiobooks(books, plans, settings)
    if music:
        lookup = client if client is not None else MusicBrainz(getattr(settings, "data_dir", None))
        _plan_music(music, plans, lookup, settings)
    _mark_hash_copies(rows, plans)


def read_tags(path: Path) -> dict:
    """Embedded tags, or an empty dict when the file has none."""
    try:
        from mutagen import File
    except Exception:
        return {}
    try:
        audio = File(path, easy=False)
    except Exception:
        audio = None
    if audio is None:
        return _id3_only(path)
    found = _from_mutagen(audio)
    if found:
        return found
    return _id3_only(path)


class MusicBrainz:
    """One album lookup at a time. A cached or failed lookup does not hit the network."""

    def __init__(self, cache_dir, transport=None, sleep=None, now=None):
        self.cache_dir = Path(cache_dir) if cache_dir else None
        self.transport = transport
        self.sleep = sleep or time.sleep
        self.now = now or time.monotonic
        self._last = 0.0
        self.requests = 0

    def release(self, *, artist: str, album: str, mbid: str = "") -> dict | None:
        key = (mbid or f"{_fold(artist)}|{_fold(album)}").strip("|")
        if not key:
            return None
        cached = self._read(key)
        if cached is not None:
            return cached or None
        self._wait()
        try:
            payload = self._fetch(artist=artist, album=album, mbid=mbid)
        except Exception:
            payload = None
        self._write(key, payload)
        return payload

    def _fetch(self, *, artist: str, album: str, mbid: str) -> dict | None:
        if self.transport is not None:
            self.requests += 1
            return self.transport(artist=artist, album=album, mbid=mbid)
        import httpx

        headers = {"User-Agent": "Spruce/1.0.5 (local)", "Accept": "application/json"}
        with httpx.Client(timeout=8.0, headers=headers) as client:
            self.requests += 1
            if mbid:
                response = client.get(f"https://musicbrainz.org/ws/2/release/{quote(mbid)}?fmt=json&inc=release-groups")
            else:
                query = f'release:"{album}" AND artist:"{artist}"'
                response = client.get("https://musicbrainz.org/ws/2/release/", params={"query": query, "fmt": "json", "limit": 5})
            if response.status_code != 200:
                return None
            return _release_from_json(response.json(), album=album)

    def _wait(self) -> None:
        if self.transport is None or self.requests:
            elapsed = self.now() - self._last
            if self._last and elapsed < _MB_PAUSE:
                self.sleep(_MB_PAUSE - elapsed)
        self._last = self.now()

    def _path(self, key: str) -> Path | None:
        if self.cache_dir is None:
            return None
        safe = re.sub(r"[^a-z0-9]+", "-", key.casefold()).strip("-")[:80] or "album"
        return self.cache_dir / "musicbrainz" / f"{safe}.json"

    def _read(self, key: str):
        path = self._path(key)
        if path is None or not path.is_file():
            return None
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        from keeper import __version__

        if not usable(saved, app_version=__version__):
            return None
        return saved.get("release") or {}

    def _write(self, key: str, payload: dict | None) -> None:
        path = self._path(key)
        if path is None:
            return
        from keeper import __version__

        path.parent.mkdir(parents=True, exist_ok=True)
        body = stamp({"found": payload is not None, "release": payload or {}}, app_version=__version__)
        path.write_text(json.dumps(body), encoding="utf-8")


def _plan_audiobooks(rows, plans: dict, settings) -> None:
    for members in _units(rows, "audiobooks"):
        audio = [row for row in members if _ext(row) in AUDIOBOOK_EXT]
        tags = [_tags(row, settings) for row in audio]
        title, author, series, index, year = _book_identity(audio, tags)
        author = _catalog_author(title, author, tags, settings) or author
        meta = _resolve_book(title, author, series, index, year, audio[0] if audio else members[0])
        folder = _audiobook_folder(meta)
        reason, confidence = _book_reason(meta)
        multi = len(audio) > 1
        for row in members:
            tail = _inside(row["relative_path"], _unit_key(row["relative_path"], "audiobooks"))
            if _ext(row) in AUDIOBOOK_EXT:
                label = _track_title(_tags(row, settings), row, fallback=title)
                number = _track_number(_tags(row, settings), row)
                name = f"{number:02d} - {label}{_ext(row)}" if multi else f"{_safe(meta.title or title)}{_ext(row)}"
                parent = str(Path(tail).parent).replace("\\", "/")
                tail = name if parent in {"", "."} else f"{parent}/{name}"
            dest = _join(folder, tail)
            plans[row["id"]] = _placed(row["relative_path"], dest, reason, confidence)


def _plan_music(rows, plans: dict, client: MusicBrainz, settings) -> None:
    for members in _music_groups(rows, settings):
        audio = [row for row in members if _ext(row) in MUSIC_EXT]
        tags = [_tags(row, settings) for row in audio]
        artist, album, year = _album_identity(audio, tags)
        mbid = next((item.get("mbid") for item in tags if item.get("mbid")), "")
        release = None
        if album and (artist or mbid):
            release = client.release(artist=artist, album=album, mbid=mbid)
        if release:
            if release.get("artist") and not _various(artist):
                artist = release["artist"]
            if release.get("album"):
                album = release["album"]
            if isinstance(release.get("year"), int):
                year = release["year"]
        if _various(artist) or (release and release.get("compilation")):
            artist = "Various Artists"
        discs = {_disc_number(tag, row) for tag, row in zip(tags, audio)}
        multi = len({item for item in discs if item}) > 1 or any(item > 1 for item in discs)
        confident = bool(artist and album and year and all(item.get("title") or _track_title(item, row) for item, row in zip(tags, audio)))
        reason = "Album tags name the artist, album, and tracks."
        if release:
            reason = "MusicBrainz confirmed this album. The original release year is kept."
        confidence = "high" if confident or release else "review"
        if not artist or not album:
            reason = "This track is missing an album or artist, so it needs a look."
            confidence = "review"
        folder = _music_folder(artist or "Unknown", album or _safe(Path(audio[0]["relative_path"]).stem if audio else "Untitled"), year)
        for row, tag in zip(members, [_tags(row, settings) for row in members]):
            if _ext(row) not in MUSIC_EXT:
                dest = _join(folder, Path(row["relative_path"]).name)
            else:
                title = _track_title(tag, row)
                number = _track_number(tag, row)
                name = f"{number:02d} - {title}{_ext(row)}"
                if multi:
                    name = f"Disc {_disc_number(tag, row):02d}/{name}"
                dest = _join(folder, name)
            plans[row["id"]] = _placed(row["relative_path"], dest, reason, confidence)


def _units(rows, root: str) -> list[list]:
    buckets: dict[str, list] = defaultdict(list)
    for row in rows:
        buckets[_unit_key(row["relative_path"], root)].append(row)
    return list(buckets.values())


def _unit_key(relative: str, root: str) -> str:
    parts = [part for part in str(relative).split("/") if part]
    if not parts:
        return root
    folders = parts[:-1]
    while len(folders) > 1 and _DISC.match(folders[-1]):
        folders.pop()
    if len(folders) <= 1:
        return "/".join([*parts[:1], Path(parts[-1]).stem])
    return "/".join(folders)


def _music_groups(rows, settings) -> list[list]:
    buckets: dict[str, list] = defaultdict(list)
    for row in rows:
        buckets[_unit_key(row["relative_path"], "music")].append(row)
    groups = []
    for folder, members in buckets.items():
        audio = [row for row in members if _ext(row) in MUSIC_EXT]
        albums = {_fold(_tags(row, settings).get("album", "")) for row in audio}
        albums.discard("")
        depth = folder.count("/")
        if depth <= 1 and len(albums) != 1:
            for row in audio:
                groups.append([row])
            for row in members:
                if row not in audio:
                    groups.append([row])
            continue
        if len(albums) > 1:
            split: dict[str, list] = defaultdict(list)
            for row in members:
                split[_fold(_tags(row, settings).get("album", ""))].append(row)
            groups.extend(split.values())
            continue
        groups.append(members)
    return groups


def _book_identity(audio, tags) -> tuple[str, str, str, str, int | None]:
    multi = len(audio) > 1
    titles = []
    authors = []
    series = []
    indexes = []
    years = []
    for row, tag in zip(audio, tags):
        titles.append(tag.get("album") if multi and tag.get("album") else tag.get("title") or tag.get("album") or "")
        authors.append(_audiobook_author(tag))
        if tag.get("series"):
            series.append(tag["series"])
        if tag.get("index"):
            indexes.append(str(tag["index"]))
        if isinstance(tag.get("year"), int):
            years.append(tag["year"])
        if isinstance(tag.get("original_year"), int):
            years.append(tag["original_year"])
    folder = _folder_hint(audio[0]["relative_path"]) if audio else ""
    file_title, file_year = _title_year(titles[0] if titles else folder)
    if not file_title:
        file_title = folder
    author = _author(authors[0] if authors else "")
    narrator = _narrator_name(tags[0] if tags else {})
    if author and narrator and _fold(author) == _fold(narrator):
        author = ""
    year = min(years) if years else file_year
    return _strip(_NOISE, file_title), author, _strip(_NOISE, series[0] if series else ""), indexes[0] if indexes else "", year


def _narrator_name(tag: dict) -> str:
    named = str(tag.get("narrator") or "")
    if named:
        return named
    comment = str(tag.get("comment") or "")
    match = re.search(r"(?i)(?:narrated by|read by|narrator)\s*[:\-]?\s*(.+)$", comment)
    return match.group(1).strip() if match else ""


def _audiobook_author(tag: dict) -> str:
    """Prefer an author tag. An artist that matches the narrator is not the author."""
    author = str(tag.get("author") or "").strip()
    narrator = _narrator_name(tag)
    artist = str(tag.get("artist") or "").strip()
    albumartist = str(tag.get("albumartist") or "").strip()
    composer = str(tag.get("composer") or "").strip()
    if author:
        return author
    if albumartist and artist and _fold(albumartist) != _fold(artist):
        if not narrator or _fold(albumartist) != _fold(narrator):
            return albumartist
    if composer and (not artist or _fold(composer) != _fold(artist)):
        if not narrator or _fold(composer) != _fold(narrator):
            return composer
    if artist and narrator and _fold(artist) == _fold(narrator):
        return ""
    if albumartist and narrator and _fold(albumartist) == _fold(narrator):
        return ""
    return albumartist or artist


def _album_identity(audio, tags) -> tuple[str, str, int | None]:
    artists = [tag.get("albumartist") or tag.get("artist") or "" for tag in tags]
    albums = [tag.get("album") or "" for tag in tags]
    years = [tag["original_year"] for tag in tags if isinstance(tag.get("original_year"), int)]
    years += [tag["year"] for tag in tags if isinstance(tag.get("year"), int)]
    artist = _author(next((item for item in artists if item), ""))
    album = _strip(_SCENE, next((item for item in albums if item), ""))
    if not album and audio:
        album = _folder_hint(audio[0]["relative_path"])
    year = min(years) if years else _title_year(album)[1]
    return artist, _strip(_SCENE, album), year


def _catalog_author(title: str, author: str, tags: list, settings) -> str:
    """When the tagged name looks like a narrator, look the book up by title."""
    narrator = next((_narrator_name(tag) for tag in tags if _narrator_name(tag)), "")
    artist = next((str(tag.get("artist") or tag.get("albumartist") or "") for tag in tags if tag.get("artist") or tag.get("albumartist")), "")
    suspect = (not author) or (narrator and _fold(author) == _fold(narrator)) or (
        artist and author and _fold(artist) == _fold(author) and narrator and _fold(narrator) == _fold(artist)
    )
    if not suspect or not title:
        return author
    if settings is None or not getattr(settings, "openlibrary_enabled", True):
        return author
    try:
        from keeper.openlibrary import CachingOpenLibrary, HttpOpenLibrary

        client = CachingOpenLibrary(getattr(settings, "data_dir", None), HttpOpenLibrary())
        hit = client.lookup(title=title, author="")
    except Exception:
        return author
    catalog = str(getattr(hit, "author", "") or "").strip() if hit is not None else ""
    if catalog and (not author or _fold(catalog) != _fold(author)):
        return _author(catalog)
    return author


def _resolve_book(title, author, series, index, year, row):
    from keeper.epub import BookMeta
    from keeper.fields import apply_field_verdicts, clean_display_title
    from keeper.series_id import display_series_name

    meta = BookMeta(
        title=title,
        author=author,
        year=year if isinstance(year, int) else None,
        series=series,
        series_index=str(index or ""),
        filename=Path(str(row["relative_path"])).name,
        file_title=title,
        file_author=author,
        file_series=series,
        file_year=year if isinstance(year, int) else None,
        file_index=str(index or ""),
        name_series=series,
        name_index=str(index or ""),
        name_author=author,
        name_year=year if isinstance(year, int) else None,
        title_source="file",
        author_source="file",
    )
    apply_field_verdicts(meta)
    meta.title = clean_display_title(meta.title or title, meta.series, author=meta.author, file_series=series)
    meta.series = display_series_name(meta.series)
    return meta


def _book_reason(meta) -> tuple[str, str]:
    from keeper.epub import describe

    reason, confidence = describe(meta)
    if confidence not in {"high", "review", "applied"}:
        confidence = "review"
    return reason or "Audiobook tags name the book.", confidence


def _audiobook_folder(meta) -> str:
    author = _safe(meta.author or "Unknown")
    title = _safe(meta.title or "Untitled")
    year = f" ({meta.year})" if isinstance(meta.year, int) else ""
    if meta.series:
        series = _safe(meta.series)
        index = ""
        if str(meta.series_index or "").strip().isdigit():
            index = f"{int(float(meta.series_index)):02d} - "
        return f"Audiobooks/{author}/{series}/{index}{title}{year}"
    return f"Audiobooks/{author}/{title}{year}"


def _music_folder(artist: str, album: str, year: int | None) -> str:
    year_bit = f" ({year})" if isinstance(year, int) else ""
    return f"Music/{_safe(artist)}/{_safe(album)}{year_bit}"


def _placed(source: str, dest: str, reason: str, confidence: str) -> tuple[str, str, str]:
    if _same_name(source, dest):
        return source, "Already named.", "applied"
    return dest, reason, confidence


def _mark_hash_copies(rows, plans: dict) -> None:
    groups: dict[str, list] = defaultdict(list)
    for row in rows:
        digest = str(row["sha256"] or "") if "sha256" in row.keys() else ""
        if digest:
            groups[digest].append(row)
    for members in groups.values():
        if len(members) < 2:
            continue
        winner = max(members, key=lambda row: (1 if _already(row, plans) else 0, int(row["size_bytes"] or 0)))
        dest = plans.get(winner["id"], (winner["relative_path"], "", ""))[0]
        for row in members:
            if row["id"] == winner["id"]:
                continue
            plans[row["id"]] = (dest, f"Exact copy of {dest}.", "high")


def _already(row, plans) -> bool:
    planned = plans.get(row["id"])
    return planned is not None and _same_name(row["relative_path"], planned[0])


def _tags(row, settings) -> dict:
    if "path" in row.keys() and row["path"]:
        return read_tags(Path(row["path"]))
    from keeper.paths import resolve_under
    from keeper.plex_apply import inside_relative, library_for_path

    library = library_for_path(settings, row["relative_path"])
    if library is None:
        return {}
    path = resolve_under(library.root, inside_relative(library, row["relative_path"]))
    if not path.is_file():
        return {}
    return read_tags(path)


def _from_mutagen(audio) -> dict:
    found = {}
    pairs = (
        ("title", ("title", "©nam", "TIT2")),
        ("album", ("album", "©alb", "TALB")),
        ("artist", ("artist", "©ART", "TPE1")),
        ("albumartist", ("albumartist", "aART", "TPE2")),
        ("author", ("author", "©wrt")),
        ("composer", ("composer", "©wrt", "TCOM")),
        ("narrator", ("narrator", "©nrt")),
        ("comment", ("comment", "©cmt", "COMM")),
        ("date", ("date", "originaldate", "©day", "TDRC", "TYER")),
        ("track", ("tracknumber", "trkn", "TRCK")),
        ("disc", ("discnumber", "disk", "TPOS")),
        ("series", ("series", "grouping", "contentgroup", "TIT1")),
        ("index", ("movement", "movementnumber", "seriesindex", "series-index")),
    )
    easy = getattr(audio, "tags", None)
    if easy is None:
        return {}
    text = _tag_map(audio)
    for name, keys in pairs:
        for key in keys:
            value = text.get(key.casefold())
            if value:
                found[name] = value
                break
    if "date" in found:
        years = [int(item) for item in _YEAR.findall(found["date"])]
        if years:
            found["year"] = min(years)
            found["original_year"] = min(years)
    original = text.get("originaldate") or text.get("originalyear")
    if original:
        years = [int(item) for item in _YEAR.findall(original)]
        if years:
            found["original_year"] = min(years)
    if "track" in found:
        found["track"] = _leading_number(found["track"])
    if "disc" in found:
        found["disc"] = _leading_number(found["disc"])
    mbid = text.get("musicbrainz_albumid") or text.get("musicbrainz album id")
    if mbid:
        found["mbid"] = mbid
    return found


def _tag_map(audio) -> dict[str, str]:
    tags = getattr(audio, "tags", None)
    if tags is None:
        return {}
    found = {}
    try:
        items = list(tags.items())
    except Exception:
        items = []
    for key, value in items:
        name = str(key)
        desc = getattr(value, "desc", "")
        if desc:
            name = str(desc)
        elif name.startswith("----"):
            name = name.rsplit(":", 1)[-1]
        text = _tag_text(value)
        if text:
            found[name.casefold()] = text
    return found


def _tag_text(value) -> str:
    if isinstance(value, list) and value:
        value = value[0]
    if isinstance(value, tuple) and value:
        value = value[0]
    text = getattr(value, "text", None)
    if isinstance(text, list) and text:
        text = text[0]
    raw = text or getattr(value, "value", None) or value
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "replace")
    return str(raw or "").strip()


def _id3_only(path: Path) -> dict:
    try:
        from mutagen.id3 import ID3
    except Exception:
        return {}
    try:
        tags = ID3(path)
    except Exception:
        return {}
    dummy = type("Audio", (), {"tags": tags})()
    return _from_mutagen(dummy)


def _release_from_json(payload: dict, *, album: str) -> dict | None:
    if not isinstance(payload, dict):
        return None
    releases = payload.get("releases")
    if releases is None and payload.get("title"):
        releases = [payload]
    if not releases:
        return None
    chosen = None
    chosen_year = None
    for item in releases:
        title = str(item.get("title") or "")
        if album and _fold(title) != _fold(album) and _fold(album) not in _fold(title):
            continue
        year = _json_year(item)
        if chosen is None or (year is not None and (chosen_year is None or year < chosen_year)):
            chosen = item
            chosen_year = year
    if chosen is None:
        chosen = releases[0]
        chosen_year = _json_year(chosen)
    artist = ""
    credits = chosen.get("artist-credit") or []
    if credits and isinstance(credits[0], dict):
        artist = str(credits[0].get("name") or credits[0].get("artist", {}).get("name") or "")
    group = chosen.get("release-group") or {}
    return {
        "artist": artist,
        "album": str(chosen.get("title") or album),
        "year": chosen_year,
        "compilation": str(group.get("primary-type") or "").casefold() == "compilation" or "compilation" in {str(item).casefold() for item in group.get("secondary-types") or []},
    }


def _json_year(item: dict) -> int | None:
    for key in ("first-release-date", "date"):
        match = _YEAR.search(str(item.get(key) or ""))
        if match:
            return int(match.group(0))
    group = item.get("release-group") or {}
    match = _YEAR.search(str(group.get("first-release-date") or ""))
    return int(match.group(0)) if match else None


def _track_title(tag: dict, row, fallback: str = "") -> str:
    raw = tag.get("title") or fallback or Path(str(row["relative_path"])).stem
    raw = _TRACK_PREFIX.sub("", raw)
    raw = _strip(_NOISE, raw)
    raw = _strip(_SCENE, raw)
    return _safe(raw or "Untitled")


def _track_number(tag: dict, row) -> int:
    if isinstance(tag.get("track"), int) and tag["track"] > 0:
        return tag["track"]
    match = re.match(r"(\d{1,3})", Path(str(row["relative_path"])).stem)
    return int(match.group(1)) if match else 1


def _disc_number(tag: dict, row) -> int:
    if isinstance(tag.get("disc"), int) and tag["disc"] > 0:
        return tag["disc"]
    parent = Path(str(row["relative_path"])).parent.name
    match = re.search(r"(?i)(?:cd|disc|disk)\s*0*(\d+)", parent)
    return int(match.group(1)) if match else 1


def _inside(relative: str, unit: str) -> str:
    text = str(relative).replace("\\", "/")
    prefix = unit.strip("/") + "/"
    if text.startswith(prefix):
        return text[len(prefix):]
    return Path(text).name


def _folder_hint(relative: str) -> str:
    parts = [part for part in str(relative).split("/") if part]
    folders = parts[:-1]
    while len(folders) > 1 and _DISC.match(folders[-1]):
        folders.pop()
    if len(folders) <= 1:
        return Path(parts[-1]).stem if parts else ""
    return folders[-1]


def _title_year(text: str) -> tuple[str, int | None]:
    years = [int(item) for item in _YEAR.findall(text or "")]
    year = min(years) if years else None
    cleaned = _YEAR.sub("", text or "")
    return _strip(_NOISE, cleaned), year


def _author(raw: str) -> str:
    from keeper.series_id import normalize_author

    return normalize_author(_strip(_NOISE, raw)) or _strip(_NOISE, raw)


def _strip(pattern, text: str) -> str:
    cleaned = pattern.sub(" ", str(text or ""))
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -_.")
    return cleaned


def _safe(text: str) -> str:
    from keeper.proposals import plex_safe_title

    return sanitize_segment(plex_safe_title(text) or "Untitled")


def _ext(row) -> str:
    return str(row["extension"] or Path(str(row["relative_path"])).suffix).lower()


def _join(folder: str, name: str) -> str:
    name = name.replace("\\", "/").strip("/")
    return f"{folder}/{name}" if name else folder


def _various(name: str) -> bool:
    return _fold(name) in _VARIOUS


def _leading_number(text: str) -> int:
    match = re.match(r"(\d+)", str(text))
    return int(match.group(1)) if match else 0


def _fold(text: str) -> str:
    return unicodedata.normalize("NFKD", str(text or "")).casefold().strip()


def _same_name(left: str, right: str) -> bool:
    def norm(value: str) -> str:
        text = value.replace("\\", "/").casefold()
        text = text.replace(":", " - ")
        text = re.sub(r"[^a-z0-9/]+", " ", text)
        return re.sub(r"\s+", " ", text).strip()

    return norm(left) == norm(right)
