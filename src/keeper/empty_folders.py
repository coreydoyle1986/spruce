"""Folders with no video and no subtitle anywhere inside them."""

import os
import threading
import time
import uuid
from pathlib import Path

from keeper.config import Settings
from keeper.libraries import libraries_for
from keeper.trash import TRASH_NAME, in_trash

_VIDEO = {".mkv", ".mp4", ".avi", ".m4v", ".mov", ".ts", ".wmv"}
_SUBTITLE = {".srt", ".sub", ".idx", ".ass", ".ssa", ".vtt"}
_BOOK = {".epub", ".pdf"}
_lock = threading.Lock()
_job = {"status": "idle", "seen": 0, "library": "", "folders": [], "error": ""}


def keepers_for(kind: str) -> set[str]:
    found = set(_VIDEO | _SUBTITLE)
    if kind == "book":
        found |= _BOOK
    return found


def find_empty_folders(root: Path, *, kind: str = "movie", progress=None) -> list[dict]:
    """Highest folders that hold no video and no subtitle underneath.

    A parent that is itself empty of those files is listed once, not its children.
    The library root and .doyle-trash are never listed.
    """
    root = root.resolve()
    if not root.is_dir():
        return []
    keepers = keepers_for(kind)
    info: dict[Path, dict] = {}
    seen = 0
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [name for name in dirnames if name not in {".doyle-trash", ".spruce-trash"} and not name.startswith(".")]
        current = Path(dirpath)
        exts = []
        has_media = False
        for name in filenames:
            if name.startswith("."):
                continue
            suffix = ".epub" if name.casefold().endswith(".kepub.epub") else Path(name).suffix.lower()
            exts.append(suffix or "(no extension)")
            if suffix in keepers:
                has_media = True
        info[current] = {"has": has_media, "exts": exts, "files": len(exts)}
        seen += 1
        if progress is not None and seen % 50 == 0:
            progress(seen)
    if progress is not None:
        progress(seen)
    for path in sorted(info, key=lambda item: len(item.parts), reverse=True):
        parent = path.parent
        if parent not in info:
            continue
        if info[path]["has"]:
            info[parent]["has"] = True
        info[parent]["files"] += info[path]["files"]
        info[parent]["exts"].extend(info[path]["exts"])
    found = []
    for path, data in info.items():
        if path == root or data["has"] or in_trash(path):
            continue
        parent = path.parent
        if parent in info and parent != root and not info[parent]["has"]:
            continue
        relative = path.relative_to(root).as_posix()
        if not relative or relative == ".":
            continue
        found.append({"relative": relative, "summary": _summary(data["files"], data["exts"])})
    found.sort(key=lambda item: item["relative"].casefold())
    return found


def _summary(count: int, exts: list[str]) -> str:
    if count <= 0:
        return "empty"
    shown = ", ".join(sorted(set(exts)))
    noun = "file" if count == 1 else "files"
    return f"{count} {noun}: {shown}"


def empty_libraries(settings: Settings, key: str = ""):
    """Writable Movies, TV, and Books. Photos are never included."""
    chosen = []
    for library in libraries_for(settings):
        if library.kind not in {"movie", "tv", "book"} or library.kind == "photo":
            continue
        if not library.enabled or not library.writable or not library.root.is_dir():
            continue
        if key and library.key != key:
            continue
        chosen.append(library)
    return chosen


def job_status() -> dict:
    with _lock:
        return {
            "status": _job["status"],
            "seen": _job["seen"],
            "library": _job["library"],
            "folders": list(_job["folders"]),
            "error": _job["error"],
        }


def begin_find(settings: Settings, key: str) -> bool:
    """Start one scan. A second click while it is running does not start another."""
    if key not in {"movies", "tv", "books", "music", "audiobooks"}:
        return False
    with _lock:
        if _job["status"] == "running":
            return False
        _job.update(status="running", seen=0, library=key, folders=[], error="")
    thread = threading.Thread(target=_run_find, args=(settings, key), name="empty-folders", daemon=True)
    thread.start()
    return True


def _run_find(settings: Settings, key: str) -> None:
    try:
        libraries = empty_libraries(settings, key)
        found = []
        seen = 0

        def progress(count: int) -> None:
            nonlocal seen
            seen = count
            with _lock:
                _job["seen"] = count

        for library in libraries:
            rows = find_empty_folders(library.root, kind=library.kind, progress=progress)
            prefix = f"{library.key}/" if library.key else ""
            for row in rows:
                found.append({**row, "path": prefix + row["relative"]})
        with _lock:
            _job.update(status="done", seen=seen, folders=found, error="")
    except Exception as exc:
        with _lock:
            _job.update(status="done", error=str(exc)[:200])


def trash_empty_folders(settings: Settings, conn, actor: str, paths: list[str], folders: list | None = None) -> tuple[int, str]:
    """Move the chosen folders into .spruce-trash. Returns how many, and an undo id."""
    from keeper.errors import InvalidState, PathSafetyError
    from keeper.paths import resolve_under
    from keeper.plex_apply import _display_relative, _journal, _purge_trash, assert_safe_cleanup

    listed = folders if folders is not None else job_status()["folders"]
    allowed = {item["path"]: item for item in listed}
    batch = str(uuid.uuid4())
    moved = 0
    for raw in paths:
        item = allowed.get(str(raw or "").replace("\\", "/").strip("/"))
        if item is None:
            continue
        library = next((lib for lib in empty_libraries(settings) if item["path"].startswith(f"{lib.key}/")), None)
        if library is None or library.kind == "photo":
            continue
        inside = item["relative"]
        try:
            folder = resolve_under(library.root, inside)
        except PathSafetyError:
            continue
        root = library.root.resolve()
        try:
            folder = folder.resolve()
        except OSError:
            continue
        if folder == root or not folder.is_dir() or in_trash(folder) or not str(folder).startswith(str(root)):
            continue
        if not _still_empty(folder, library.kind):
            continue
        try:
            assert_safe_cleanup(folder)
        except InvalidState:
            continue
        _purge_trash(root)
        dest = root / TRASH_NAME / time.strftime("%Y%m%d") / inside
        if dest.exists():
            dest = dest.with_name(dest.name + "-" + batch[:8])
        dest.parent.mkdir(parents=True, exist_ok=True)
        _journal(
            conn,
            "trash",
            batch,
            library.key or "library",
            _display_relative(library, folder),
            _display_relative(library, dest),
            actor,
        )
        os.rename(folder, dest)
        moved += 1
    with _lock:
        if _job["library"]:
            _job["folders"] = [item for item in _job["folders"] if item["path"] not in set(paths)]
    return moved, batch


def _still_empty(folder: Path, kind: str) -> bool:
    keepers = keepers_for(kind)
    for dirpath, dirnames, filenames in os.walk(folder, followlinks=False):
        dirnames[:] = [name for name in dirnames if name not in {".doyle-trash", ".spruce-trash"} and not name.startswith(".")]
        for name in filenames:
            if name.startswith("."):
                continue
            suffix = ".epub" if name.casefold().endswith(".kepub.epub") else Path(name).suffix.lower()
            if suffix in keepers:
                return False
    return True


def undo_empty_folders(settings: Settings, conn, batch: str, actor: str) -> int:
    from keeper.plex_apply import _restore_trash

    rows = conn.execute(
        """
        SELECT * FROM plex_journal
        WHERE proposal_id = ? AND action = 'trash'
          AND NOT EXISTS (
            SELECT 1 FROM plex_journal later
            WHERE later.proposal_id = plex_journal.proposal_id
              AND later.action = 'undo' AND later.id > plex_journal.id
              AND later.from_path = plex_journal.to_path
          )
        ORDER BY id DESC
        """,
        (batch,),
    ).fetchall()
    restored = 0
    for row in rows:
        _restore_trash(settings, conn, row, actor)
        restored += 1
    return restored
