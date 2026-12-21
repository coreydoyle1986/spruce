"""Rank duplicate copies. The winner is the copy worth keeping."""

from __future__ import annotations

import re
from pathlib import PurePosixPath

_COPYISH = re.compile(
    r"(?i)(?:\(\d+\)|(?:^|[^a-z])copy(?:[^a-z]|$)|web[\s._-]*sharing|thumb(?:nail)?|sample|resized)"
)
_SUBTITLE = {".srt", ".sub", ".ass", ".ssa", ".vtt", ".idx"}
_PHOTO_LOSSLESS = {".raw", ".dng", ".cr2", ".nef", ".arw", ".tif", ".tiff", ".png", ".heic", ".heif"}
_PHOTO_LOSSY = {".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
_STANDARD_VIDEO = {".mp4", ".mov", ".m4v", ".mkv", ".webm"}
_LEGACY_VIDEO = {".heic.qt", ".qt"}
_PHOTO_VIDEO = _STANDARD_VIDEO | _LEGACY_VIDEO | {".avi", ".wmv", ".mpg", ".mpeg", ".m2ts", ".3gp", ".3g2"}
_VIDEO_HEIGHT = (
    (2160, 4),
    (1440, 3),
    (1080, 3),
    (720, 2),
    (480, 1),
)
_BOOK_RANK = {".epub": 4, ".kepub": 4, ".pdf": 3, ".azw3": 2, ".azw": 2, ".mobi": 1}
_AUDIOBOOK_RANK = {".m4b": 4, ".flac": 3, ".m4a": 2, ".mp3": 1, ".ogg": 1, ".opus": 1}
_MUSIC_RANK = {".flac": 5, ".wav": 5, ".aiff": 5, ".alac": 5, ".m4a": 3, ".aac": 2, ".ogg": 2, ".opus": 2, ".mp3": 1}
_CODEC_RANK = (
    ("av1", 4),
    ("hevc", 3),
    ("h265", 3),
    ("x265", 3),
    ("h264", 2),
    ("x264", 2),
)


def library_kind(path: str, media: str = "") -> str:
    first = str(path or "").replace("\\", "/").split("/", 1)[0].casefold()
    mapped = {
        "photos": "photo",
        "photo": "photo",
        "movies": "movie",
        "movie": "movie",
        "tv": "tv",
        "tv shows": "tv",
        "books": "book",
        "book": "book",
        "music": "music",
        "audiobooks": "audiobook",
        "audiobook": "audiobook",
    }
    if first in mapped:
        return mapped[first]
    if media in {"photo", "movie", "tv", "book", "music", "audiobook", "video"}:
        return "movie" if media == "video" else media
    return "movie"


def _value(member, key, default=None):
    try:
        value = member[key]
    except (KeyError, IndexError, TypeError):
        value = default
    return default if value is None else value


def _suffix(path: str) -> str:
    name = PurePosixPath(str(path or "")).name.casefold()
    if name.endswith(".heic.qt"):
        return ".heic.qt"
    return PurePosixPath(name).suffix


def filename_penalty(path: str) -> int:
    name = PurePosixPath(str(path or "")).name
    return 1 if _COPYISH.search(name) else 0


def _pixels(member) -> int:
    return int(_value(member, "width", 0) or 0) * int(_value(member, "height", 0) or 0)


def _video_rank(member) -> int:
    height = int(_value(member, "height", 0) or 0)
    name = str(_value(member, "relative_path", "")).casefold()
    if "2160" in name or "4k" in name or "uhd" in name:
        height = max(height, 2160)
    elif "1080" in name:
        height = max(height, 1080)
    elif "720" in name:
        height = max(height, 720)
    for floor, rank in _VIDEO_HEIGHT:
        if height >= floor:
            return rank
    if height:
        return 1
    return 0


def _codec_rank(path: str) -> int:
    name = str(path or "").casefold()
    for token, rank in _CODEC_RANK:
        if token in name:
            return rank
    return 0


def rank_tuple(member, kind: str) -> tuple:
    path = str(_value(member, "relative_path", ""))
    suffix = _suffix(path)
    size = int(_value(member, "size_bytes", 0) or 0)
    clean = -filename_penalty(path)
    if kind == "photo":
        media = str(_value(member, "media_type", ""))
        if media == "video" or suffix in _PHOTO_VIDEO:
            container = 2 if suffix in _STANDARD_VIDEO else (0 if suffix in _LEGACY_VIDEO else 1)
            return (container, _pixels(member), size, clean, path)
        fidelity = 2 if suffix in _PHOTO_LOSSLESS else (1 if suffix in _PHOTO_LOSSY else 0)
        return (_pixels(member), fidelity, size, clean, path)
    if suffix in _SUBTITLE:
        from keeper.orphan_subs import subtitle_lang_code

        name = PurePosixPath(path).name
        numbered = 1 if re.search(r"\.\d+\.(?:srt|sub|idx|ass|ssa|vtt)$", name.casefold()) else 0
        tagged = 1 if subtitle_lang_code(name) else 0
        return (-numbered, tagged, clean, -len(name), path)
    if kind in {"movie", "tv"}:
        return (_video_rank(member), size, _codec_rank(path), clean, path)
    table = {"book": _BOOK_RANK, "audiobook": _AUDIOBOOK_RANK, "music": _MUSIC_RANK}.get(kind, {})
    return (table.get(suffix, 0), size, clean, path)


def choose_best(members: list, kind: str = "", *, exact: bool = False) -> str:
    if not members:
        return ""
    sample = members[0]
    resolved = kind or library_kind(str(_value(sample, "relative_path", "")), str(_value(sample, "media_type", "")))
    def key(member):
        ranked = rank_tuple(member, resolved)
        path = str(_value(member, "relative_path", ""))
        # Higher quality wins. On a tie, the shorter cleaner path wins.
        # Exact copies that still tie keep the earlier valid file date.
        stamp = str(_value(member, "mtime", "") or "9999") if exact else ""
        return (tuple(-value if isinstance(value, (int, float)) else value for value in ranked[:-1]), stamp, len(path), path)

    winner = min(members, key=key)
    return str(_value(winner, "file_id", "") or _value(winner, "id", ""))


def quality_reason(winner, loser, kind: str = "") -> str:
    resolved = kind or library_kind(
        str(_value(winner, "relative_path", "")),
        str(_value(winner, "media_type", "")),
    )
    win_px = _pixels(winner)
    lose_px = _pixels(loser)
    if win_px and lose_px and win_px > lose_px:
        return (
            f"Higher resolution · {int(_value(winner, 'width', 0))}×{int(_value(winner, 'height', 0))} "
            f"vs {int(_value(loser, 'width', 0))}×{int(_value(loser, 'height', 0))}"
        )
    if resolved in {"movie", "tv"} and _video_rank(winner) > _video_rank(loser):
        return "Higher resolution"
    win_suffix = _suffix(str(_value(winner, "relative_path", "")))
    lose_suffix = _suffix(str(_value(loser, "relative_path", "")))
    if resolved == "photo" and win_suffix in _PHOTO_LOSSLESS and lose_suffix not in _PHOTO_LOSSLESS:
        return "Higher-fidelity format"
    if resolved == "photo" and win_suffix in _STANDARD_VIDEO and lose_suffix in _LEGACY_VIDEO:
        return "Preferred format"
    if resolved in {"book", "audiobook", "music"}:
        table = {"book": _BOOK_RANK, "audiobook": _AUDIOBOOK_RANK, "music": _MUSIC_RANK}[resolved]
        if table.get(win_suffix, 0) > table.get(lose_suffix, 0):
            if win_suffix in {".flac", ".wav", ".aiff", ".alac", ".m4b"}:
                return "Higher bitrate / lossless"
            return "Preferred format"
    win_size = int(_value(winner, "size_bytes", 0) or 0)
    lose_size = int(_value(loser, "size_bytes", 0) or 0)
    if win_size > lose_size:
        return "Larger file size"
    if filename_penalty(str(_value(loser, "relative_path", ""))) and not filename_penalty(str(_value(winner, "relative_path", ""))):
        return "Cleaner filename"
    return "Best copy of this file"


def badge_for(member, winner_id: str, *, exact: bool) -> str:
    file_id = str(_value(member, "file_id", "") or _value(member, "id", ""))
    if file_id == winner_id:
        return "Best quality · Keep"
    return "Exact copy · Remove" if exact else "Lower quality · Remove"
