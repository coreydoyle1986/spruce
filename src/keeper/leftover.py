"""Leftover collection folders: samples, adverts, and stray subtitles.

A folder with no real movie is not a film. English subtitles move next to the
real movie. The rest goes to .doyle-trash. A large file that is not a sample
or an advert is never trashed.
"""

import os
import re
import uuid
from pathlib import Path

from keeper.hashing import sha256_file
from keeper.orphan_subs import subtitle_language
from keeper.samples import is_junk_video

_VIDEO = {".mkv", ".mp4", ".avi", ".m4v", ".mov", ".wmv"}
_SUB = {".srt", ".ass", ".ssa", ".vtt", ".sub", ".idx"}
_SKIP = {"#recycle", "@eadir", "@tmp", ".doyle-trash", ".spruce-trash"}
# A video this large is a movie unless its name is a sample or an advert.
REAL_MOVIE_BYTES = 100 * 1024 * 1024


def _skip_dir(name: str) -> bool:
    folded = name.casefold()
    return not name or name.startswith(".") or folded in _SKIP


def _year_title(name: str) -> tuple[str, int | None]:
    match = re.fullmatch(r"(.+?) \(((?:19|20)\d{2})\)", name.strip())
    if not match:
        return name.strip(), None
    return match.group(1).strip(), int(match.group(2))


def _fold(text: str) -> str:
    value = str(text or "").casefold().replace("’", "'")
    value = value.replace("sorcerer's stone", "philosopher's stone")
    value = value.replace("sorcerers stone", "philosopher's stone")
    value = re.sub(r"\bpart\s+(\d+)\b", r"part \1", value)
    value = re.sub(r"[^a-z0-9]+", " ", value)
    return " ".join(value.split())


def _titles_match(folder_name: str, real_name: str) -> bool:
    left, left_year = _year_title(folder_name)
    right, right_year = _year_title(real_name)
    if left_year and right_year and left_year != right_year:
        return False
    folded_left = _fold(left)
    folded_right = _fold(right)
    if not folded_left or not folded_right:
        return False
    return folded_left == folded_right or folded_left in folded_right or folded_right in folded_left


def _videos(folder: Path) -> list[Path]:
    found = []
    if not folder.is_dir():
        return found
    for path in folder.iterdir():
        if path.is_file() and not path.name.startswith(".") and path.suffix.lower() in _VIDEO:
            found.append(path)
    return found


def _guard_blocks(folder: Path) -> str:
    """A large file that is not junk is a movie. The folder stays."""
    for dirpath, dirnames, filenames in os.walk(folder, followlinks=False):
        dirnames[:] = [name for name in dirnames if not _skip_dir(name)]
        for name in filenames:
            path = Path(dirpath) / name
            if path.suffix.lower() not in _VIDEO or path.name.startswith("."):
                continue
            try:
                size = path.stat().st_size
            except OSError:
                continue
            if size >= REAL_MOVIE_BYTES and not is_junk_video(path.name, size):
                return path.name
    return ""


def _is_leftover(folder: Path) -> bool:
    if not folder.is_dir() or _skip_dir(folder.name):
        return False
    if _guard_blocks(folder):
        return False
    videos = []
    sub = False
    for path in folder.rglob("*"):
        if not path.is_file() or path.name.startswith("."):
            continue
        if any(_skip_dir(part) for part in path.relative_to(folder).parts):
            continue
        if path.suffix.lower() in _VIDEO:
            videos.append(path)
        elif path.suffix.lower() in _SUB:
            sub = True
    if not videos and not sub:
        return False
    for path in videos:
        try:
            size = path.stat().st_size
        except OSError:
            return False
        if not is_junk_video(path.name, size):
            return False
    return True


def find_leftover_folders(root: Path) -> list[Path]:
    """Movie-named folders that hold only samples, adverts, and subtitles."""
    root = Path(root)
    if not root.is_dir():
        return []
    found = []
    for dirpath, dirnames, _filenames in os.walk(root, followlinks=False):
        dirnames[:] = [name for name in dirnames if not _skip_dir(name) and not (Path(dirpath) / name).is_symlink()]
        current = Path(dirpath)
        if current == root or not _is_leftover(current):
            continue
        if any(child.is_dir() and _is_leftover(child) for child in current.iterdir() if child.is_dir()):
            continue
        found.append(current)
    return sorted(found, key=lambda path: path.as_posix().casefold())


def _real_folders(root: Path) -> list[Path]:
    found = []
    for child in root.iterdir():
        if not child.is_dir() or _skip_dir(child.name) or child.is_symlink():
            continue
        if _is_leftover(child):
            continue
        videos = _videos(child)
        if any(not is_junk_video(path.name, path.stat().st_size) for path in videos):
            found.append(child)
    return found


def match_real_folder(folder: Path, real_folders: list[Path]) -> Path | None:
    hits = [item for item in real_folders if _titles_match(folder.name, item.name)]
    if len(hits) == 1:
        return hits[0]
    return None


def _english_subs(folder: Path) -> list[Path]:
    return [
        path for path in folder.iterdir()
        if path.is_file() and path.suffix.lower() in _SUB and subtitle_language(path.name) == "en"
    ]


def preview_leftovers(root: Path) -> list[dict]:
    """What would move, and what would be trashed, for one confirm."""
    root = Path(root)
    real = _real_folders(root)
    rows = []
    for folder in find_leftover_folders(root):
        home = match_real_folder(folder, real)
        moves = []
        trash = [path.relative_to(root).as_posix() for path in folder.rglob("*") if path.is_file()]
        if home is not None:
            title, year = _year_title(home.name)
            label = f"{title} ({year})" if year else title
            existing = _english_subs(home)
            for sub in _english_subs(folder):
                rel = sub.relative_to(root).as_posix()
                if existing:
                    moves.append({"from": rel, "to": "", "action": "trash"})
                else:
                    moves.append({"from": rel, "to": f"{home.name}/{label}.en.srt", "action": "move"})
                    trash = [item for item in trash if item != rel]
        rows.append(
            {
                "folder": folder.relative_to(root).as_posix(),
                "home": home.name if home is not None else "",
                "moves": moves,
                "trash": trash,
            }
        )
    return rows


def apply_leftovers(settings, conn, actor: str) -> tuple[str, str]:
    """Move English subtitles, then trash each leftover folder. One confirm already happened."""
    from keeper.libraries import libraries_for
    from keeper.plex_apply import _journal, _move_to_trash

    moved = 0
    trashed = 0
    marker = str(uuid.uuid4())
    for library in libraries_for(settings):
        if library.kind != "movie" or not library.writable or not library.root.is_dir():
            continue
        root = library.root
        real = _real_folders(root)
        for folder in find_leftover_folders(root):
            if _guard_blocks(folder):
                continue
            home = match_real_folder(folder, real)
            if home is None and _english_subs(folder):
                continue
            if home is not None:
                title, year = _year_title(home.name)
                label = f"{title} ({year})" if year else title
                existing = _english_subs(home)
                for sub in _english_subs(folder):
                    if existing:
                        continue
                    dest = home / f"{label}.en.srt"
                    if dest.exists() and sha256_file(dest) == sha256_file(sub):
                        continue
                    if dest.exists():
                        continue
                    shown = sub.relative_to(root).as_posix()
                    parked = dest.relative_to(root).as_posix()
                    _journal(conn, "move", marker, library.key or "movies", shown, parked, actor)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    os.rename(sub, dest)
                    moved += 1
                    existing = [dest]
            _move_to_trash(library, folder, conn, marker, actor)
            trashed += 1
    if moved == 0 and trashed == 0:
        return "No leftover folders.", ""
    text = f"Moved {moved} English subtitle{'s' if moved != 1 else ''}. Trashed {trashed} leftover folder{'s' if trashed != 1 else ''}."
    return text, marker
