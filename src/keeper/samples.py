"""Release samples are not movies. A title that contains the word Sample still is."""

import re
from pathlib import PurePosixPath

_SAMPLE_DIR = {"sample", "samples"}
_VIDEO = {".mkv", ".mp4", ".avi", ".m4v", ".mov", ".wmv"}
_TINY = 150 * 1024 * 1024
_ADVERT_BYTES = 80 * 1024 * 1024
# A release group used as the whole filename is a torrent advert, not a movie.
_GROUPS = {
    "etrg", "yify", "yts", "rarbg", "sparks", "fgt", "axxo", "dimension", "eztv",
    "ettv", "tgx", "tigole", "qxr", "ntb", "amiable", "geckos", "ion10", "lol",
}
_TAG = re.compile(r"(?i)(?:^|[._-])sample(?:$|[._-])")
_FILLER = {"the", "a", "an", "sample", "samples", "trailer"}


def _stem(relative: str) -> str:
    parts = [part for part in str(relative or "").replace("\\", "/").split("/") if part]
    return PurePosixPath(parts[-1]).stem if parts else ""


def is_sample_path(relative: str) -> bool:
    """A sample folder, or Sample as a tag. 'The Sample (2012)' is still a title."""
    parts = [part for part in str(relative or "").replace("\\", "/").split("/") if part]
    if any(part.casefold() in _SAMPLE_DIR for part in parts[:-1]):
        return True
    leaf = parts[-1] if parts else ""
    stem = PurePosixPath(leaf).stem
    if _TAG.search(leaf) or _TAG.search(stem):
        return True
    tokens = [part for part in re.split(r"[\s._()\[\]-]+", leaf) if part]
    if not tokens or tokens[-1].casefold() not in {"sample", "samples", "trailer"}:
        return False
    return any(
        part.casefold() not in _FILLER and not re.fullmatch(r"(?:19|20)\d{2}", part)
        for part in tokens[:-1]
    )


def is_advert(relative: str, size_bytes: int = 0) -> bool:
    """ETRG.mp4, YTS.jpg promos, and other files that are only a release-group name."""
    stem = _stem(relative)
    if not stem:
        return False
    folded = stem.casefold().strip()
    folded = re.sub(r"^www\.", "", folded)
    token = re.sub(r"[^a-z0-9]+", "", folded)
    size = int(size_bytes or 0)
    if token in _GROUPS and (size <= 0 or size < _ADVERT_BYTES):
        return True
    return False


def is_junk_video(relative: str, size_bytes: int = 0, *, larger_sibling: bool = False) -> bool:
    """A sample clip or a release-group advert. Never a movie to keep or rename."""
    return is_sample_file(relative, size_bytes, larger_sibling=larger_sibling)


def is_sample_file(relative: str, size_bytes: int = 0, *, larger_sibling: bool = False) -> bool:
    """A sample clip or advert. A real movie whose name is 'The Sample' is left alone."""
    if is_sample_path(relative) or is_advert(relative, size_bytes):
        return True
    ext = PurePosixPath(str(relative or "")).suffix.lower()
    size = int(size_bytes or 0)
    return bool(larger_sibling) and ext in _VIDEO and 0 < size < _TINY
