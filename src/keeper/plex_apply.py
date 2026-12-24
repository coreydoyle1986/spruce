"""Rename approved files in place inside a writable Movies or TV folder.

Photos stay read-only. A move uses os.rename on the same drive. The undo
journal is written before each rename and is never updated.
"""

import json
import os
import re
import sqlite3
import time
import uuid
from pathlib import Path, PurePosixPath

from keeper.audit import write_audit
from keeper.config import Settings
from keeper.errors import InvalidState, OutputConflict, PathSafetyError, SourceChanged
from keeper.hashing import sha256_file
from keeper.inventory import _iso_mtime
from keeper.libraries import LibrarySource, libraries_for
from keeper.paths import resolve_under
from keeper.timeutil import utcnow
from keeper.trash import TRASH_NAME, TRASH_NAMES, in_trash

_SIDECAR = {".srt", ".nfo", ".jpg", ".jpeg", ".png", ".sub", ".idx", ".ass", ".ssa", ".vtt", ".opf"}
_SUBTITLE = {".srt", ".sub", ".idx", ".ass", ".ssa", ".vtt"}
_VIDEO = {".mkv", ".mp4", ".avi", ".m4v", ".mov", ".ts", ".wmv"}
_AUDIO = {".mka", ".ac3", ".eac3", ".dts", ".aac", ".flac", ".m4a", ".mp3"}
_SIDECAR = _SIDECAR | _AUDIO
_FLAG_SUFFIX = re.compile(
    r"((?:\.(?:[a-z]{2,3}|forced|sdh|hi|cc))+)(\.(?:srt|sub|idx|ass|ssa|vtt|mka|ac3|eac3|dts|aac|flac|m4a|mp3))$",
    re.IGNORECASE,
)
_JUNK = {".txt", ".jpg", ".jpeg", ".png", ".nfo", ".url", ".exe", ".sfv", ".md5"}
_MAX_PER_MINUTE = 60
_recent: list[float] = []


def library_for_path(settings: Settings, relative: str) -> LibrarySource | None:
    rel = str(relative or "").replace("\\", "/").strip("/")
    for item in libraries_for(settings):
        if not item.enabled:
            continue
        if not item.key:
            return item
        if _has_library_key(rel, item.key):
            return item
    return None


def _has_library_key(relative: str, key: str) -> bool:
    if not key:
        return False
    folded = relative.casefold()
    prefix = key.casefold()
    return folded == prefix or folded.startswith(prefix + "/")


def inside_relative(library: LibrarySource, relative: str) -> str:
    rel = str(relative or "").replace("\\", "/").strip("/")
    if library.key and _has_library_key(rel, library.key):
        return rel[len(library.key) + 1 :] if rel.casefold() != library.key.casefold() else ""
    return rel


_PLEX_PREFIXES = ("tv shows/", "movies/", "movie/", "books/", "book/", "tv/", "music/", "audiobooks/", "audiobook/")


def plex_name(dest_relative: str) -> str:
    """Drop the copy-library folder so the name sits in the Plex folder itself.

    Repeated roots are removed too, so TV Shows/tv/Show never stays nested.
    """
    text = str(dest_relative or "").replace("\\", "/").strip("/")
    changed = True
    while text and changed:
        changed = False
        folded = text.casefold()
        for prefix in _PLEX_PREFIXES:
            if folded.startswith(prefix):
                text = text[len(prefix) :].lstrip("/")
                changed = True
                break
    return text


_EPISODE_DEST = re.compile(
    r"^(?P<show>.+)/Season (?P<folder>\d+)/(?P=show) - S(?P<s>\d+)E(?P<e>\d+)(?:-E(?P<end>\d+))?(?: - .+)?\.[^.]+$",
    re.IGNORECASE,
)


def copy_identity(dest: str) -> tuple | None:
    """One verified movie, book, or episode. A different extension is still the same copy."""
    episode = episode_identity(dest)
    if episode is not None:
        return ("episode",) + episode
    text = plex_name(dest)
    movie = re.match(r"^(?P<name>[^/]+)/(?P=name)\.(?P<ext>[^/]+)$", text)
    if movie and f".{movie.group('ext').casefold()}" in {".mkv", ".mp4", ".avi", ".mov", ".m4v", ".wmv", ".webm", ".mpeg", ".mpg", ".m2ts"}:
        return ("movie", movie.group("name").casefold())
    lowered = text.casefold()
    if not lowered.endswith(".epub"):
        return None
    stem = text[: -len(".epub")]
    if stem.casefold().endswith(".kepub"):
        stem = stem[: -len(".kepub")]
    stem = stem.strip()
    return ("book", stem.casefold()) if stem else None


def episode_identity(dest: str) -> tuple[str, int, int, int] | None:
    """Show, season, episode, and episode end. A range is not the same as one episode."""
    text = plex_name(dest)
    match = _EPISODE_DEST.match(text)
    if match is None:
        return None
    season = int(match.group("s"))
    if int(match.group("folder")) != season:
        return None
    start = int(match.group("e"))
    end = int(match.group("end") or start)
    return (match.group("show").casefold(), season, start, end)


def plan_moves(settings: Settings, conn: sqlite3.Connection, proposal_id: str) -> list[tuple[Path, Path, str]]:
    """Return (source, dest, relative-from) without touching the disk."""
    prop = conn.execute("SELECT * FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
    if prop is None or prop["status"] != "approved":
        raise InvalidState("Only an approved name can be applied in Plex.")
    file_row = conn.execute("SELECT * FROM files WHERE id = ?", (prop["file_id"],)).fetchone()
    if file_row is None or file_row["missing"]:
        raise SourceChanged("That file is no longer in the library.")
    library = library_for_path(settings, file_row["relative_path"])
    if library is None or not library.writable:
        raise InvalidState("This folder is still read-only. Apply in Plex stays off until you allow it.")
    if library.kind == "photo":
        raise InvalidState("Photos stay read-only.")
    inside = inside_relative(library, file_row["relative_path"])
    src = resolve_under(library.root, inside)
    dest_inside = plex_name(prop["dest_relative_path"])
    if not dest_inside or ".." in dest_inside.split("/"):
        raise PathSafetyError("That new name is not inside this library.")
    dest = resolve_under(library.root, dest_inside)
    _verify_source(src, file_row)
    moves = [(src, dest, file_row["relative_path"])]
    reserved: set[str] = set()
    preferred = _preferred_language(settings)
    for extra in _sidecars(src, preferred):
        name = _unused_sidecar(dest.parent, _sidecar_name(src, extra, dest, preferred), reserved)
        reserved.add(name.casefold())
        extra_dest = dest.parent / name
        if extra_dest.resolve() == extra.resolve():
            continue
        resolve_under(library.root, extra_dest.resolve().relative_to(library.root.resolve()).as_posix())
        extra_from = _display_relative(library, extra)
        moves.append((extra, extra_dest, extra_from))
    if dest.exists() and dest.resolve() != src.resolve() and not _same_high_copy(conn, proposal_id, prop["dest_relative_path"]):
        raise OutputConflict("A file is already at the new name. Nothing was moved.")
    moving = {source.resolve() for source, _target, _shown in moves}
    for source, target, _shown in moves:
        if target.exists() and target.resolve() != source.resolve() and target.resolve() not in moving:
            raise OutputConflict("A file is already at the new name. Nothing was moved.")
        if not _same_library(library.root, source) or not _same_library(library.root, target):
            raise PathSafetyError("Refusing to move a file out of its library.")
    return moves


def _same_high_copy(conn, proposal_id: str, dest: str) -> bool:
    prop = conn.execute(
        """
        SELECT p.confidence, f.media_type
        FROM proposals p JOIN files f ON f.id = p.file_id
        WHERE p.id = ?
        """,
        (proposal_id,),
    ).fetchone()
    if prop is None or prop["confidence"] != "high":
        return False
    identity = copy_identity(dest)
    if identity is None:
        return False
    kind = identity[0]
    if kind == "episode":
        return prop["media_type"] in {"tv", "video"}
    if kind == "movie":
        return prop["media_type"] in {"movie", "video"}
    return prop["media_type"] == "book"


def _larger_episode_first(settings: Settings, conn, proposal_ids: list[str]) -> list[str]:
    """Apply the bigger copy first so the smaller one is the leftover."""
    ranked = []
    for proposal_id in proposal_ids:
        row = conn.execute(
            """
            SELECT p.dest_relative_path, p.confidence, f.size_bytes, f.media_type
            FROM proposals p JOIN files f ON f.id = p.file_id
            WHERE p.id = ?
            """,
            (proposal_id,),
        ).fetchone()
        identity = None
        size = 0
        if row is not None and row["confidence"] == "high":
            identity = copy_identity(row["dest_relative_path"] or "")
            size = int(row["size_bytes"] or 0)
        ranked.append((identity, -size, proposal_id))
    if not any(item[0] for item in ranked):
        return list(proposal_ids)
    return [item[2] for item in sorted(ranked, key=lambda item: (item[0] is None, str(item[0]), item[1]))]


def _trash_path(library: LibrarySource, path: Path, conn, proposal_id: str, actor: str) -> None:
    """Move one file into .spruce-trash and remember it so Undo can put it back."""
    if not path.is_file():
        return
    root = library.root.resolve()
    relative = path.resolve().relative_to(root).as_posix()
    parked = root / TRASH_NAME / time.strftime("%Y%m%d") / relative
    parked.parent.mkdir(parents=True, exist_ok=True)
    shown = _display_relative(library, path)
    parked_shown = _display_relative(library, parked)
    _journal(conn, "trash", proposal_id, library.key or "library", shown, parked_shown, actor)
    os.rename(path, parked)
    conn.execute(
        "UPDATE files SET missing = 1, relative_path = ? WHERE relative_path = ? AND missing = 0",
        (parked_shown, shown),
    )


def _incumbent_copy(library: LibrarySource, dest: Path, src: Path, identity: tuple) -> Path | None:
    """The file already sitting at this movie, book, or episode, even with another extension."""
    if dest.is_file() and dest.resolve() != src.resolve():
        return dest
    if not dest.parent.is_dir():
        return None
    for child in dest.parent.iterdir():
        if not child.is_file() or child.resolve() == src.resolve():
            continue
        inside = child.resolve().relative_to(library.root.resolve()).as_posix()
        if copy_identity(inside) == identity:
            return child
    return None


def _resolve_same_episode(settings: Settings, conn, proposal_id: str, actor: str) -> bool:
    """Keep the larger high-confidence copy. The smaller one goes to the trash."""
    prop = conn.execute("SELECT * FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
    if prop is None or prop["status"] != "approved":
        return False
    file_row = conn.execute("SELECT * FROM files WHERE id = ?", (prop["file_id"],)).fetchone()
    identity = copy_identity(prop["dest_relative_path"] or "")
    if file_row is None or prop["confidence"] != "high" or identity is None:
        return False
    if not _same_high_copy(conn, proposal_id, prop["dest_relative_path"]):
        return False
    library = library_for_path(settings, file_row["relative_path"])
    if library is None or not library.writable:
        return False
    src = resolve_under(library.root, inside_relative(library, file_row["relative_path"]))
    dest = resolve_under(library.root, plex_name(prop["dest_relative_path"]))
    incumbent = _incumbent_copy(library, dest, src, identity)
    if incumbent is None:
        return False
    _verify_source(src, file_row)
    if incumbent.stat().st_size >= src.stat().st_size:
        preferred = _preferred_language(settings)
        for extra in _sidecars(src, preferred):
            _trash_path(library, extra, conn, proposal_id, actor)
        _trash_path(library, src, conn, proposal_id, actor)
        conn.execute("UPDATE files SET missing = 1 WHERE id = ?", (prop["file_id"],))
        conn.execute(
            "UPDATE proposals SET status = 'applied', applied_at = ? WHERE id = ?",
            (utcnow(), proposal_id),
        )
        _clear_leftover(library, src.parent, conn, proposal_id, actor)
        _prune_empty(library.root, src.parent)
        return True
    preferred = _preferred_language(settings)
    for extra in _sidecars(incumbent, preferred):
        _trash_path(library, extra, conn, proposal_id, actor)
    _trash_path(library, incumbent, conn, proposal_id, actor)
    return False


def dry_run(settings: Settings, conn: sqlite3.Connection, proposal_ids: list[str]) -> list[dict]:
    rows = []
    for proposal_id in proposal_ids:
        for source, target, shown in plan_moves(settings, conn, proposal_id):
            rows.append({"proposal_id": proposal_id, "from": shown, "to": _dest_display(settings, target)})
    return rows


def save_preview(conn: sqlite3.Connection, proposal_ids: list[str]) -> str:
    preview_id = str(uuid.uuid4())
    conn.execute(
        "INSERT INTO plex_previews (id, proposal_ids, created_at) VALUES (?, ?, ?)",
        (preview_id, json.dumps(proposal_ids), utcnow()),
    )
    return preview_id


def take_preview(conn: sqlite3.Connection, preview_id: str) -> list[str]:
    row = conn.execute(
        "SELECT proposal_ids, used_at FROM plex_previews WHERE id = ?",
        (preview_id,),
    ).fetchone()
    if row is None or row["used_at"]:
        raise InvalidState("That preview expired. Look at the paths again before renaming.")
    conn.execute("UPDATE plex_previews SET used_at = ? WHERE id = ?", (utcnow(), preview_id))
    return list(json.loads(row["proposal_ids"]))


def apply_preview(settings: Settings, conn: sqlite3.Connection, proposal_ids: list[str], actor: str) -> int:
    from keeper.proposals import refuse_target_collisions

    proposal_ids = _larger_episode_first(settings, conn, proposal_ids)
    blocked = refuse_target_collisions(settings, conn, proposal_ids)
    _charge(len(proposal_ids))
    done = 0
    for proposal_id in proposal_ids:
        if proposal_id in blocked:
            continue
        try:
            _apply_one(settings, conn, proposal_id, actor)
        except OutputConflict:
            continue
        done += 1
    return done


def undo_proposal(settings: Settings, conn: sqlite3.Connection, proposal_id: str, actor: str) -> int:
    rows = _open_moves(conn, proposal_id)
    if not rows:
        raise InvalidState("There is no rename to undo.")
    count = 0
    for row in reversed(rows):
        try:
            _undo_one(settings, conn, row, actor)
        except Exception:
            continue
        count += 1
    return count


def undo_open(settings: Settings, conn: sqlite3.Connection, actor: str) -> int:
    ids = []
    seen = set()
    for row in conn.execute(
        """
        SELECT proposal_id FROM plex_journal
        WHERE action IN ('move', 'trash', 'book-fix')
        ORDER BY id
        """
    ):
        if row["proposal_id"] not in seen and _open_moves(conn, row["proposal_id"]):
            seen.add(row["proposal_id"])
            ids.append(row["proposal_id"])
    _charge(len(ids))
    total = 0
    for proposal_id in ids:
        try:
            total += undo_proposal(settings, conn, proposal_id, actor)
        except Exception:
            continue
    return total


def _apply_one(settings: Settings, conn: sqlite3.Connection, proposal_id: str, actor: str) -> None:
    prop = conn.execute(
        "SELECT book_json, file_id, reason FROM proposals WHERE id = ?",
        (proposal_id,),
    ).fetchone()
    reason = (prop["reason"] if prop else "") or ""
    if reason.startswith("Quarantine:"):
        from keeper.folder_cleanup import apply_quarantine

        apply_quarantine(settings, conn, proposal_id, actor)
        return
    if reason.startswith("Exact copy of "):
        file_id = prop["file_id"] if prop else ""
        extra = conn.execute("SELECT * FROM files WHERE id = ?", (file_id,)).fetchone()
        if extra is not None and extra["media_type"] in {"book", "music", "audiobook"}:
            library = library_for_path(settings, extra["relative_path"])
            if library is not None and library.writable:
                src = resolve_under(library.root, inside_relative(library, extra["relative_path"]))
                if src.is_file():
                    root = library.root.resolve()
                    relative = src.resolve().relative_to(root).as_posix()
                    dest = root / TRASH_NAME / time.strftime("%Y%m%d") / relative
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    os.rename(src, dest)
                    trash_rel = dest.resolve().relative_to(root).as_posix()
                    _journal(conn, "trash", proposal_id, library.key or "books", extra["relative_path"], trash_rel, actor)
                    conn.execute("UPDATE files SET missing = 1 WHERE id = ?", (file_id,))
                    conn.execute(
                        "UPDATE proposals SET status = 'applied', applied_at = ? WHERE id = ?",
                        (utcnow(), proposal_id),
                    )
                    return
        return
    if "delete old folder" in reason and "subtitle" in reason:
        from keeper.orphan_subs import apply_orphan_folder

        apply_orphan_folder(settings, conn, proposal_id, actor)
        return
    if _resolve_same_episode(settings, conn, proposal_id, actor):
        return
    if prop is not None and (prop["book_json"] or "").strip():
        file_row = conn.execute("SELECT media_type FROM files WHERE id = ?", (prop["file_id"],)).fetchone()
        if file_row is not None and file_row["media_type"] == "book":
            from keeper.book_fix import fix_book

            replace_cover = False
            try:
                replace_cover = bool(json.loads(prop["book_json"] or "{}").get("replace_cover"))
            except json.JSONDecodeError:
                replace_cover = False
            fix_book(settings, conn, proposal_id, actor, replace_cover=replace_cover)
    moves = plan_moves(settings, conn, proposal_id)
    library = library_for_path(settings, moves[0][2])
    if library is None:
        raise InvalidState("This folder is still read-only.")
    preferred = _preferred_language(settings)
    foreign_subs = _foreign_subtitles(moves[0][0], preferred) + _duplicate_subtitles(moves[0][0], preferred)
    old_parents = []
    for source, target, shown in moves:
        target.parent.mkdir(parents=True, exist_ok=True)
        _journal(conn, "move", proposal_id, library.key or "library", shown, _dest_display(settings, target), actor)
        try:
            os.rename(source, target)
        except OSError as exc:
            if getattr(exc, "errno", None) == 18:
                raise InvalidState("Those folders are not on the same drive. Nothing else was moved.") from exc
            raise InvalidState("The file could not be renamed. Check that the folder is writable.") from exc
        old_parents.append(source.parent)
    main_target = moves[0][1]
    new_relative = _dest_display(settings, main_target)
    prop = conn.execute("SELECT file_id, household_id, library_id FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
    _claim_relative_path(conn, prop["file_id"], new_relative)
    conn.execute("UPDATE files SET relative_path = ? WHERE id = ?", (new_relative, prop["file_id"]))
    conn.execute(
        "UPDATE proposals SET status = 'applied', applied_at = ? WHERE id = ?",
        (utcnow(), proposal_id),
    )
    from keeper.proposals import remember_title

    remember_title(conn, prop["file_id"], reason)
    write_audit(
        conn,
        household_id=prop["household_id"],
        library_id=prop["library_id"],
        actor=actor,
        action="plex.moved",
        subject_type="proposal",
        subject_id=proposal_id,
        detail={"to": new_relative},
    )
    for subtitle in foreign_subs:
        _trash_foreign_subtitle(library, subtitle, conn, proposal_id, actor)
    for parent in old_parents:
        _drop_empty_children(parent)
        _clear_leftover(library, parent, conn, proposal_id, actor)
        _prune_empty(library.root, parent)


def _audit_undo(conn, prop, actor: str, subject_id: str, detail: dict) -> None:
    """A cleanup journal id is not a proposal row. Record the undo anyway."""
    if prop is not None:
        household_id = prop["household_id"]
        library_id = prop["library_id"]
        subject_type = "proposal"
    else:
        home = conn.execute("SELECT id FROM households LIMIT 1").fetchone()
        if home is None:
            return
        library = conn.execute(
            "SELECT id FROM libraries WHERE household_id = ? LIMIT 1",
            (home["id"],),
        ).fetchone()
        household_id = home["id"]
        library_id = library["id"] if library is not None else None
        subject_type = "cleanup"
    write_audit(
        conn,
        household_id=household_id,
        library_id=library_id,
        actor=actor,
        action="plex.undone",
        subject_type=subject_type,
        subject_id=subject_id,
        detail=detail,
    )


def _undo_one(settings: Settings, conn: sqlite3.Connection, row, actor: str) -> None:
    if row["action"] == "trash":
        _restore_trash(settings, conn, row, actor)
        conn.execute(
            "UPDATE files SET missing = 0, relative_path = ? WHERE relative_path IN (?, ?)",
            (row["from_path"], row["from_path"], row["to_path"]),
        )
        conn.execute(
            "UPDATE proposals SET status = 'pending', applied_at = NULL WHERE id = ?",
            (row["proposal_id"],),
        )
        return
    if row["action"] == "book-fix":
        from keeper.book_fix import undo_book_fix

        undo_book_fix(settings, conn, row, actor)
        return
    library = _library_by_key(settings, row["library_key"])
    if library is None or not library.writable:
        raise InvalidState("That folder is read-only, so the rename cannot be undone.")
    src = resolve_under(library.root, _strip_key(library, row["to_path"]))
    dest = resolve_under(library.root, _strip_key(library, row["from_path"]))
    if not src.is_file() or dest.exists():
        raise InvalidState("The files are not where the rename left them. Nothing was moved back.")
    _journal(conn, "undo", row["proposal_id"], library.key or "library", row["to_path"], row["from_path"], actor)
    dest.parent.mkdir(parents=True, exist_ok=True)
    os.rename(src, dest)
    prop = conn.execute("SELECT file_id, household_id, library_id FROM proposals WHERE id = ?", (row["proposal_id"],)).fetchone()
    if prop is not None:
        current = conn.execute("SELECT relative_path FROM files WHERE id = ?", (prop["file_id"],)).fetchone()
        if current is not None and current["relative_path"] == row["to_path"]:
            conn.execute("UPDATE files SET relative_path = ? WHERE id = ?", (row["from_path"], prop["file_id"]))
            conn.execute(
                "UPDATE proposals SET status = 'approved', applied_at = NULL WHERE id = ?",
                (row["proposal_id"],),
            )
    _audit_undo(conn, prop, actor, row["proposal_id"], {"to": row["from_path"]})
    _prune_empty(library.root, src.parent)


def _open_moves(conn: sqlite3.Connection, proposal_id: str) -> list:
    return list(
        conn.execute(
            """
            SELECT * FROM plex_journal
            WHERE proposal_id = ? AND action IN ('move', 'book-fix', 'trash')
              AND NOT EXISTS (
                SELECT 1 FROM plex_journal later
                WHERE later.proposal_id = plex_journal.proposal_id
                  AND later.action = 'undo'
                  AND later.id > plex_journal.id
              )
            ORDER BY id
            """,
            (proposal_id,),
        )
    )


def _journal(conn, action: str, proposal_id: str, library_key: str, src: str, dest: str, actor: str) -> None:
    conn.execute(
        """
        INSERT INTO plex_journal (at, action, proposal_id, library_key, from_path, to_path, actor)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (utcnow(), action, proposal_id, library_key, src, dest, actor),
    )


def _claim_relative_path(conn, file_id: str, relative: str) -> None:
    """Free a destination path held by a stale missing row so the rename can be stored."""
    current = conn.execute("SELECT library_id FROM files WHERE id = ?", (file_id,)).fetchone()
    if current is None:
        return
    occupant = conn.execute(
        """
        SELECT id, missing FROM files
        WHERE library_id = ? AND relative_path = ? AND id != ?
        """,
        (current["library_id"], relative, file_id),
    ).fetchone()
    if occupant is None or not occupant["missing"]:
        return
    conn.execute(
        "UPDATE files SET relative_path = ?, missing = 1 WHERE id = ?",
        (f"{relative}#retired-{occupant['id']}", occupant["id"]),
    )
    conn.execute(
        """
        UPDATE proposals SET status = 'archived', decided_at = ?
        WHERE file_id = ? AND status IN ('pending', 'approved')
        """,
        (utcnow(), occupant["id"]),
    )


def _verify_source(path: Path, file_row) -> None:
    if not path.is_file():
        raise SourceChanged("That file is no longer in the library.")
    stat = path.stat()
    if stat.st_size != int(file_row["size_bytes"]):
        raise SourceChanged("The file size changed. Scan again before renaming it.")
    if _iso_mtime(stat.st_mtime) != file_row["mtime"]:
        raise SourceChanged("The file was modified. Scan again before renaming it.")
    stored = file_row["sha256"] or ""
    if stored and sha256_file(path) != stored:
        raise SourceChanged("The file contents changed. Scan again before renaming it.")


def _name_stems(src: Path) -> list[str]:
    stem = src.stem
    stems = [stem]
    if stem.lower().endswith(".kepub"):
        bare = stem[: -len(".kepub")]
        if bare:
            stems.append(bare)
    return stems


_SUBTITLE_DIRS = {"subs", "subtitles", "subtitle"}


def _preferred_language(settings: Settings) -> str:
    from keeper.preferences import subtitle_language

    return subtitle_language(settings) or "en"


def _subtitle_code(path: Path) -> str:
    from keeper.orphan_subs import subtitle_lang_code

    return subtitle_lang_code(path.name)


def _foreign_subtitle(path: Path, preferred: str = "en") -> bool:
    """True when the filename names a language other than the preferred one."""
    if path.suffix.lower() not in _SUBTITLE or preferred == "all":
        return False
    if _untagged_video_sidecar(path):
        return False
    code = _subtitle_code(path)
    return bool(code) and code != preferred


def _untagged_video_sidecar(path: Path) -> bool:
    """``Movie (Year).srt`` beside ``Movie (Year).mkv`` is the video's own subtitle."""
    if path.suffix.lower() != ".srt":
        return False
    try:
        videos = [
            item
            for item in path.parent.iterdir()
            if item.is_file() and item.suffix.lower() in _VIDEO and item.stem.casefold() == path.stem.casefold()
        ]
    except OSError:
        return False
    return bool(videos)


def _subtitle_files(src: Path) -> list[Path]:
    """Subtitle files beside the video, including a Subs folder."""
    if not src.parent.is_dir():
        return []
    found = []
    folders = [src.parent]
    try:
        children = list(src.parent.iterdir())
    except OSError:
        return []
    for child in children:
        if child.is_dir() and not child.is_symlink() and child.name.casefold() in _SUBTITLE_DIRS:
            folders.append(child)
    for folder in folders:
        try:
            entries = list(folder.iterdir())
        except OSError:
            continue
        for item in entries:
            if item.is_file() and item.suffix.lower() in _SUBTITLE:
                found.append(item)
    return found


def _single_video_folder(src: Path) -> bool:
    """True when this folder holds only one video, so every subtitle belongs with it."""
    try:
        videos = [
            item
            for item in src.parent.iterdir()
            if item.is_file() and item.suffix.lower() in _VIDEO
        ]
    except OSError:
        return False
    return len(videos) == 1


def _matched_candidates(src: Path) -> list[Path]:
    stems = _name_stems(src)
    subtitles = _subtitle_files(src)
    matched = [
        item
        for item in subtitles
        if any(item.stem == stem or item.name.startswith(stem + ".") for stem in stems)
    ]
    if not matched and len(subtitles) == 1:
        matched = list(subtitles)
    if _single_video_folder(src):
        matched = list(subtitles)
    return matched


def _subtitle_keep_key(path: Path) -> tuple:
    name = path.name.casefold()
    numbered = 1 if re.search(r"\.\d+\.(?:srt|sub|idx|ass|ssa|vtt)$", name) else 0
    unmarked = 0 if _subtitle_code(path) else 1
    return (numbered, unmarked, len(name), name)


def _dedupe_subtitles(paths: list[Path]) -> tuple[list[Path], list[Path]]:
    groups: dict[str, list[Path]] = {}
    for path in paths:
        try:
            digest = sha256_file(path)
        except OSError:
            digest = path.name
        groups.setdefault(digest, []).append(path)
    keep = []
    extras = []
    for group in groups.values():
        ordered = sorted(group, key=_subtitle_keep_key)
        keep.append(ordered[0])
        extras.extend(ordered[1:])
    return keep, extras


def _preferred_subtitles(src: Path, preferred: str = "en") -> list[Path]:
    matched = _matched_candidates(src)
    foreign_stems = {item.stem.casefold() for item in matched if _foreign_subtitle(item, preferred)}
    kept = []
    for item in matched:
        if _foreign_subtitle(item, preferred) or item.stem.casefold() in foreign_stems:
            continue
        kept.append(item)
    return kept


def _subtitle_keep_and_drop(src: Path, preferred: str = "en") -> tuple[list[Path], list[Path]]:
    """One full preferred subtitle, one tiny forced track, and the redundant rest."""
    from keeper.folder_cleanup import classify_preferred_srts

    paths = _preferred_subtitles(src, preferred)
    keep, hash_extras = _dedupe_subtitles(paths)
    sized = []
    for path in keep:
        if path.suffix.lower() != ".srt":
            continue
        code = _subtitle_code(path)
        if code != preferred and not _untagged_video_sidecar(path):
            continue
        try:
            sized.append((path, path.stat().st_size))
        except OSError:
            continue
    plan = classify_preferred_srts([(path.name, size) for path, size in sized])
    primary_name = str(plan.get("primary") or "")
    if not primary_name:
        return keep, hash_extras
    by_name = {path.name: path for path, _size in sized}
    primary = by_name.get(primary_name)
    forced = by_name.get(str(plan.get("forced") or ""))
    chosen = [item for item in (primary, forced) if item is not None]
    chosen_ids = {item.resolve() for item in chosen}
    other = [path for path in keep if path.suffix.lower() != ".srt"]
    extras = list(hash_extras)
    for path in keep:
        if path.suffix.lower() != ".srt":
            continue
        if path.resolve() in chosen_ids:
            continue
        if path.name not in {item.name for item, _size in sized}:
            chosen.append(path)
            continue
        if path.name in set(plan.get("extras") or []):
            extras.append(path)
        elif _SDH_NAME.search(path.name):
            chosen.append(path)
        else:
            extras.append(path)
    return other + chosen, extras


_SDH_NAME = re.compile(r"(?i)(?:^|[^a-z])(?:sdh|hi|cc)(?:[^a-z]|$)")


def _matched_subtitles(src: Path, preferred: str = "en") -> list[Path]:
    """Stem matches, plus the only subtitle beside the video."""
    keep, _extras = _subtitle_keep_and_drop(src, preferred)
    return keep


def _duplicate_subtitles(src: Path, preferred: str = "en") -> list[Path]:
    _keep, extras = _subtitle_keep_and_drop(src, preferred)
    return sorted(extras, key=lambda item: item.name)


def _foreign_subtitles(src: Path, preferred: str = "en") -> list[Path]:
    matched = _matched_candidates(src)
    foreign_stems = {item.stem.casefold() for item in matched if _foreign_subtitle(item, preferred)}
    return sorted(
        [item for item in matched if _foreign_subtitle(item, preferred) or item.stem.casefold() in foreign_stems],
        key=lambda item: item.name,
    )


def _sidecars(src: Path, preferred: str = "en") -> list[Path]:
    """Stem matches, plus the only subtitle in the folder (a YIFY .srt often has another name)."""
    if not src.parent.is_dir():
        return []
    stems = _name_stems(src)
    children = [child for child in src.parent.iterdir() if child.is_file() and child.resolve() != src.resolve()]
    matched = []
    for child in children:
        ext = child.suffix.lower()
        if ext in _SUBTITLE or ext not in _SIDECAR:
            continue
        if any(child.stem == stem or child.name.startswith(stem + ".") for stem in stems):
            matched.append(child)
    subtitles = _matched_subtitles(src, preferred)
    subtitles.sort(key=lambda item: _sidecar_move_rank(src, item, preferred))
    matched.extend(subtitles)
    return matched


def _sidecar_move_rank(src: Path, path: Path, preferred: str) -> tuple:
    """Move a stub that currently owns the clean ``.eng.srt`` name before the full track."""
    from keeper.folder_cleanup import preferred_subtitle_names

    primary_name, _forced_name = preferred_subtitle_names(src.stem, preferred)
    holds_primary = path.name.casefold() == primary_name.casefold()
    return (0 if holds_primary else 1, path.name.casefold())


def _sidecar_name(src: Path, extra: Path, dest: Path, preferred: str = "en") -> str:
    src_stems = _name_stems(src)
    dest_stem = _name_stems(dest)[0]
    clean = _clean_preferred_name(src, extra, dest_stem, preferred)
    if clean:
        return clean
    for src_stem in src_stems:
        if extra.stem == src_stem or extra.name.startswith(src_stem + "."):
            return f"{dest_stem}{extra.name[len(src_stem):]}"
    return f"{dest_stem}{_flag_suffix(extra.name)}"


def _clean_preferred_name(src: Path, extra: Path, dest_stem: str, preferred: str) -> str:
    """When several preferred .srt tracks share a folder, keep one clean full name."""
    from keeper.folder_cleanup import classify_preferred_srts, preferred_subtitle_names

    if extra.suffix.lower() != ".srt":
        return ""
    keep, _extras = _subtitle_keep_and_drop(src, preferred)
    srt = []
    for path in keep:
        if path.suffix.lower() != ".srt":
            continue
        try:
            srt.append((path, path.stat().st_size))
        except OSError:
            continue
    plan = classify_preferred_srts([(path.name, size) for path, size in srt])
    if not plan.get("primary"):
        return ""
    primary_name, forced_name = preferred_subtitle_names(dest_stem, preferred)
    if extra.name == plan.get("primary"):
        return primary_name
    if plan.get("forced") and extra.name == plan.get("forced"):
        return forced_name
    return ""


def _flag_suffix(name: str) -> str:
    match = _FLAG_SUFFIX.search(name)
    if match:
        return match.group(1).lower() + match.group(2).lower()
    return PurePosixPath(name).suffix.lower()


def _unused_sidecar(folder: Path, name: str, reserved: set[str]) -> str:
    """Never overwrite a sidecar. A taken name gets a counter before the extension."""

    def taken(candidate: str) -> bool:
        return candidate.casefold() in reserved or (folder / candidate).exists()

    if not taken(name):
        return name
    path = PurePosixPath(name)
    stem, suffix = path.stem, path.suffix
    number = 2
    while taken(f"{stem}.{number}{suffix}") and number < 100:
        number += 1
    return f"{stem}.{number}{suffix}"


def _move_error(exc: OSError) -> str:
    err = getattr(exc, "errno", None)
    if err in {1, 13, 30}:
        return "That folder is read-only, so nothing was moved."
    if err == 18:
        return "Those folders are not on the same drive. Nothing was moved."
    detail = exc.strerror or str(exc)
    return f"The file could not be moved ({detail})."


def _same_library(root: Path, path: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
    except ValueError:
        return False
    return True


def _display_relative(library: LibrarySource, path: Path) -> str:
    """Path from the library root, using the folder's real name. Movies and movies differ."""
    inside = path.resolve().relative_to(library.root.resolve()).as_posix()
    if library.key:
        return f"{library.root.resolve().name}/{inside}"
    return inside


def _dest_display(settings: Settings, path: Path) -> str:
    for item in libraries_for(settings):
        if item.enabled and _same_library(item.root, path):
            return _display_relative(item, path)
    raise PathSafetyError("Refusing to move a file out of its library.")


def _strip_key(library: LibrarySource, displayed: str) -> str:
    return inside_relative(library, displayed)


def _library_by_key(settings: Settings, key: str) -> LibrarySource | None:
    for item in libraries_for(settings):
        if item.key == key or (not item.key and key == "library"):
            return item
    return None


def files_match(left: Path, right: Path) -> bool:
    """Same size, and the same bytes at the start and end. Not a full read."""
    try:
        left_stat = left.stat()
        right_stat = right.stat()
    except OSError:
        return False
    if not left.is_file() or not right.is_file():
        return False
    if left_stat.st_size != right_stat.st_size:
        return False
    return _edge_hash(left, left_stat.st_size) == _edge_hash(right, right_stat.st_size)


def _edge_hash(path: Path, size: int) -> str:
    import hashlib

    chunk = 4 * 1024 * 1024
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        hasher.update(handle.read(chunk))
        if size > chunk:
            handle.seek(max(0, size - chunk))
            hasher.update(handle.read(chunk))
    hasher.update(str(size).encode())
    return hasher.hexdigest()


def assert_safe_cleanup(path: Path, *, allow_video: bool = False) -> None:
    """Cleanup may remove folders and filler. It may not throw away a video.

    The disk is checked at the moment of the move. allow_video is only for the
    duplicate-movie action, which is the one path allowed to trash a video.
    """
    if in_trash(path):
        return
    if path.is_file():
        if path.suffix.lower() in _VIDEO and not allow_video and not _ignored_video(path):
            raise InvalidState("Refusing to trash a video file.")
        return
    if path.is_dir() and _contains_video(path):
        if not allow_video:
            raise InvalidState("Refusing to trash a folder that still has a video in it.")


def _contains_video(folder: Path) -> bool:
    for dirpath, dirnames, filenames in os.walk(folder, followlinks=False):
        current = Path(dirpath)
        if in_trash(current):
            dirnames[:] = []
            continue
        for name in filenames:
            candidate = current / name
            if Path(name).suffix.lower() in _VIDEO and not _ignored_video(candidate):
                return True
    return False


def _sample_video(path: Path) -> bool:
    from keeper.samples import is_junk_video

    try:
        size = path.stat().st_size
    except OSError:
        size = 0
    return is_junk_video(path.as_posix(), size)


def _ignored_video(path: Path) -> bool:
    """A sample or a thumbnail inside @eaDir is not a movie we have to keep."""
    if any(part.casefold() in {"@eadir", "#recycle", "@tmp"} for part in path.parts):
        return True
    return _sample_video(path)


def _move_to_trash(library: LibrarySource, path: Path, conn, proposal_id: str, actor: str, allow_video: bool = False) -> None:
    """Move a file or a whole folder into .spruce-trash. Photos are not handled here."""
    if library.kind == "photo":
        raise InvalidState("Photos stay read-only except for an exact duplicate.")
    root = library.root.resolve()
    try:
        path = path.resolve()
    except OSError as exc:
        raise SourceChanged("That file is no longer in the library.") from exc
    if path == root or in_trash(path) or not _same_library(root, path):
        raise InvalidState("That folder cannot be removed.")
    assert_safe_cleanup(path, allow_video=allow_video)
    relative = path.relative_to(root).as_posix()
    dest = root / TRASH_NAME / time.strftime("%Y%m%d") / relative
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        dest = dest.with_name(dest.name + "-2")
    shown = _display_relative(library, path)
    parked = _display_relative(library, dest)
    _journal(conn, "trash", proposal_id, library.key or "library", shown, parked, actor)
    try:
        os.rename(path, dest)
    except OSError as exc:
        raise InvalidState(_move_error(exc)) from exc


def trash_duplicate_show_shells(settings: Settings, conn, actor: str) -> int:
    """Trash an empty or junk-only copy of a show when the real folder is still there."""
    removed = 0
    for library in libraries_for(settings):
        if library.kind != "tv" or not library.writable or not library.root.is_dir():
            continue
        folders = [
            path for path in library.root.iterdir()
            if path.is_dir() and not path.name.startswith(".") and path.name not in TRASH_NAMES
        ]
        groups: dict[str, list[Path]] = {}
        for folder in folders:
            key = _show_shell_key(folder.name)
            if key:
                groups.setdefault(key, []).append(folder)
        for group in groups.values():
            if len(group) < 2:
                continue
            keep = sorted(group, key=lambda path: (bool(re.search(r"\((?:19|20)\d{2}\)$", path.name)), _contains_video(path)), reverse=True)[0]
            marker = str(uuid.uuid4())
            for folder in group:
                if folder == keep or _contains_video(folder):
                    continue
                try:
                    _move_to_trash(library, folder, conn, marker, actor)
                    removed += 1
                except (InvalidState, OSError):
                    continue
        for folder in folders:
            if not folder.is_dir():
                continue
            for child in list(folder.iterdir()):
                if not child.is_dir() or not re.match(r"(?i)^season\s*0*\d{1,2}$", child.name.strip()):
                    continue
                if _contains_video(child):
                    continue
                try:
                    _move_to_trash(library, child, conn, str(uuid.uuid4()), actor)
                    removed += 1
                except (InvalidState, OSError):
                    continue
    return removed


def _show_shell_key(name: str) -> str:
    """Show folders that differ only by a year or by punctuation are the same show."""
    text = re.sub(r"\s*\((?:19|20)\d{2}(?:\s*[-–]\s*(?:19|20)\d{2})?\)\s*$", "", name or "")
    text = re.sub(r"\s+(?:19|20)\d{2}\s*$", "", text)
    text = re.sub(r"[._]+", " ", text)
    text = re.sub(r"[-–]+", " ", text)
    return re.sub(r"\s+", " ", text).strip().casefold()


def _duplicate_reason(reason: str) -> bool:
    text = reason or ""
    return (
        "Delete the leftover copy?" in text
        or "Keep the renamed copy, trash this one?" in text
        or text.startswith("Possible duplicate of ")
        or text.startswith("Exact copy of ")
        or text.startswith("Choose which copy")
    )


def trash_leftover_copy(
    settings: Settings, conn: sqlite3.Connection, proposal_id: str, actor: str, keep: str = "renamed"
) -> None:
    """Move the discarded copy into trash. Keep existing, keep incoming, or trash the duplicate."""
    prop = conn.execute("SELECT * FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
    if prop is None or prop["status"] != "pending":
        raise InvalidState("That suggestion is not waiting.")
    if not _duplicate_reason(prop["reason"] or ""):
        raise InvalidState("That file was not marked as a leftover copy.")
    aliases = {
        "renamed": "existing",
        "existing": "existing",
        "extra": "incoming",
        "incoming": "incoming",
        "trash": "existing",
    }
    chosen = aliases.get(keep)
    if chosen is None:
        raise InvalidState("Choose which copy to keep.")
    file_row = conn.execute("SELECT * FROM files WHERE id = ?", (prop["file_id"],)).fetchone()
    if file_row is None or file_row["missing"]:
        raise SourceChanged("That file is no longer in the library.")
    library = library_for_path(settings, file_row["relative_path"])
    if library is None or not library.writable or library.kind == "photo":
        raise InvalidState("This folder is still read-only.")
    src = resolve_under(library.root, inside_relative(library, file_row["relative_path"]))
    if not src.is_file():
        raise SourceChanged("That file is no longer in the library.")
    kept_relative, kept = _resolve_kept(settings, conn, prop["reason"])
    if kept is None or not kept.is_file():
        raise InvalidState("The other copy is not on disk.")
    from keeper.capture_dates import apply_duplicate_stamp, plan_duplicate_stamp

    other = conn.execute(
        "SELECT id FROM files WHERE missing = 0 AND lower(relative_path) = lower(?)",
        (kept_relative,),
    ).fetchone()
    if chosen == "incoming":
        stamp = plan_duplicate_stamp(settings, conn, other["id"], file_row["id"]) if other is not None else None
    else:
        stamp = plan_duplicate_stamp(settings, conn, file_row["id"], other["id"] if other is not None else "")
    video = library.kind in {"movie", "tv", "mixed"} or src.suffix.lower() in _VIDEO
    if chosen == "existing" and video and kept.stat().st_size < src.stat().st_size:
        raise InvalidState("This copy is larger than the renamed one. Pick which file to keep.")
    if chosen == "incoming":
        kept_library = library_for_path(settings, kept_relative) or library
        _move_to_trash(kept_library, kept, conn, proposal_id, actor, allow_video=video)
        if kept_relative:
            conn.execute("UPDATE files SET missing = 1 WHERE relative_path = ?", (kept_relative,))
        dest_relative = str(prop["dest_relative_path"] or "")
        if dest_relative and dest_relative != file_row["relative_path"] and kept_relative and dest_relative == kept_relative:
            dest_library = library_for_path(settings, dest_relative) or library
            dest = resolve_under(dest_library.root, inside_relative(dest_library, dest_relative))
            if not dest.exists():
                dest.parent.mkdir(parents=True, exist_ok=True)
                shown_from = file_row["relative_path"]
                os.rename(src, dest)
                _journal(conn, "move", proposal_id, library.key or "library", shown_from, dest_relative, actor)
                _claim_relative_path(conn, file_row["id"], dest_relative)
                conn.execute("UPDATE files SET relative_path = ? WHERE id = ?", (dest_relative, file_row["id"]))
        conn.execute(
            "UPDATE proposals SET status = 'rejected', decided_at = ? WHERE id = ?",
            (utcnow(), proposal_id),
        )
        apply_duplicate_stamp(settings, conn, stamp)
        return
    parent = src.parent
    other_videos = [
        item
        for item in parent.iterdir()
        if item.is_file() and item.resolve() != src.resolve() and item.suffix.lower() in _VIDEO
    ]
    if video and not other_videos and parent.resolve() != library.root.resolve():
        _move_to_trash(library, parent, conn, proposal_id, actor, allow_video=True)
    else:
        if video:
            preferred = _preferred_language(settings)
            for extra in _sidecars(src, preferred):
                if extra.stem == src.stem or extra.name.startswith(src.stem + "."):
                    _move_to_trash(library, extra, conn, proposal_id, actor)
        _move_to_trash(library, src, conn, proposal_id, actor, allow_video=video)
    conn.execute(
        "UPDATE proposals SET status = 'rejected', decided_at = ? WHERE id = ?",
        (utcnow(), proposal_id),
    )
    conn.execute("UPDATE files SET missing = 1 WHERE id = ?", (file_row["id"],))
    apply_duplicate_stamp(settings, conn, stamp)
    if parent.exists():
        _clear_leftover(library, parent, conn, proposal_id, actor)
        _prune_empty(library.root, parent)


def _kept_relative(reason: str) -> str:
    text = reason or ""
    match = re.search(r" at (.+)\. Keep the renamed copy, trash this one\?$", text)
    if match:
        return match.group(1)
    match = re.search(r"Possible duplicate of (.+?)\. Choose which copy", text)
    if match:
        return match.group(1)
    match = re.search(r"^Exact copy of (.+)\.$", text)
    if match:
        return match.group(1)
    match = re.search(r"Delete the leftover copy\?.*? at (.+)\.?$", text)
    return match.group(1) if match else ""


def _resolve_kept(settings: Settings, conn, reason: str) -> tuple[str, Path | None]:
    """Find the other copy, including a file that has not been renamed to its planned path yet."""
    relative = _kept_relative(reason)
    kept = _kept_copy(settings, reason)
    if kept is not None and kept.is_file():
        return relative, kept
    if not relative:
        return "", None
    row = conn.execute(
        """
        SELECT f.relative_path
        FROM files f
        LEFT JOIN proposals p ON p.file_id = f.id AND p.status IN ('pending', 'approved', 'applied')
        WHERE f.missing = 0
          AND (lower(f.relative_path) = lower(?) OR lower(p.dest_relative_path) = lower(?))
        ORDER BY CASE WHEN lower(f.relative_path) = lower(?) THEN 0 ELSE 1 END
        LIMIT 1
        """,
        (relative, relative, relative),
    ).fetchone()
    if row is None:
        return relative, None
    found = row["relative_path"]
    library = library_for_path(settings, found)
    if library is None:
        return found, None
    try:
        return found, resolve_under(library.root, inside_relative(library, found))
    except PathSafetyError:
        return found, None


def _kept_copy(settings: Settings, reason: str) -> Path | None:
    relative = _kept_relative(reason)
    if not relative:
        return None
    library = library_for_path(settings, relative)
    if library is None:
        return None
    try:
        return resolve_under(library.root, inside_relative(library, relative))
    except PathSafetyError:
        return None


def _kept_video(settings: Settings, reason: str) -> Path | None:
    return _kept_copy(settings, reason)


def duplicate_copy_rows(conn: sqlite3.Connection, settings: Settings) -> list[dict]:
    """Each extra movie copy, with both sizes, for the confirm list."""
    rows = conn.execute(
        """
        SELECT p.id, p.reason, f.relative_path, f.size_bytes
        FROM proposals p
        JOIN files f ON f.id = p.file_id
        WHERE p.status = 'pending' AND f.missing = 0
          AND p.reason LIKE '%Keep the renamed copy, trash this one?%'
        ORDER BY f.relative_path
        """
    ).fetchall()
    found = []
    for row in rows:
        extra = int(row["size_bytes"] or 0)
        kept_path = _kept_relative(row["reason"])
        kept_file = _kept_video(settings, row["reason"])
        kept = kept_file.stat().st_size if kept_file is not None and kept_file.is_file() else None
        if kept is None:
            larger = "missing"
        elif kept > extra:
            larger = "kept"
        elif extra > kept:
            larger = "extra"
        else:
            larger = "same"
        found.append(
            {
                "id": row["id"],
                "extra_path": row["relative_path"],
                "extra_label": _byte_label(extra),
                "kept_path": kept_path,
                "kept_exists": kept is not None,
                "kept_label": _byte_label(kept or 0) if kept is not None else "missing",
                "larger": larger,
            }
        )
    return found


def _byte_label(size: int) -> str:
    if size >= 1_000_000_000:
        return f"{size / 1_000_000_000:.1f} GB"
    if size >= 1_000_000:
        return f"{size / 1_000_000:.1f} MB"
    if size >= 1_000:
        return f"{size / 1_000:.0f} KB"
    return f"{size} B"


def trash_exact_photo_duplicate(settings: Settings, conn, keep_id: str, extra_id: str, actor: str) -> None:
    """Photos stay read-only except this: trash one extra file with the same SHA-256."""
    if keep_id == extra_id:
        raise InvalidState("Choose a different file to delete.")
    keep = conn.execute("SELECT * FROM files WHERE id = ?", (keep_id,)).fetchone()
    extra = conn.execute("SELECT * FROM files WHERE id = ?", (extra_id,)).fetchone()
    if keep is None or extra is None:
        raise InvalidState("That photo is not in the library.")
    allowed = {"photo", "video", "movie"}
    if keep["media_type"] not in allowed or extra["media_type"] not in allowed:
        raise InvalidState("Only a photo can be removed from Photos.")
    video_like = {"video", "movie"}
    # A photo and a movie are not the same kind of file, even when the bytes match.
    if (keep["media_type"] == "photo") != (extra["media_type"] == "photo"):
        raise InvalidState("Only a photo can be removed from Photos.")
    if (keep["media_type"] in video_like or extra["media_type"] in video_like) and not (
        keep["sha256"] and keep["sha256"] == (extra["sha256"] or "")
    ):
        raise InvalidState("Only an exact duplicate can be removed from Photos.")
    digest = keep["sha256"] or ""
    same_bytes = bool(digest) and digest == (extra["sha256"] or "")
    same_pixels = bool(keep["pixel_hash"]) and keep["pixel_hash"] == (extra["pixel_hash"] or "")
    if not same_bytes and not same_pixels:
        raise InvalidState("Only an exact duplicate can be removed from Photos.")
    library = library_for_path(settings, extra["relative_path"])
    if library is None or library.kind != "photo":
        raise InvalidState("That file is not in Photos.")
    if not library.dedupe_trash:
        raise InvalidState("Photo deletes are off: Photos is mounted read-only.")
    src = resolve_under(library.root, inside_relative(library, extra["relative_path"]))
    if not src.is_file():
        raise SourceChanged("That photo is no longer in the library.")
    from keeper.capture_dates import apply_duplicate_stamp, plan_duplicate_stamp

    stamp = plan_duplicate_stamp(settings, conn, extra_id, keep_id)
    if same_bytes and sha256_file(src) != digest:
        raise InvalidState("Only an exact duplicate can be removed from Photos.")
    if not same_bytes:
        from PIL import Image

        from keeper.hashing import pixel_hash as decoded_pixels

        try:
            with Image.open(src) as image:
                found = decoded_pixels(image)
        except (OSError, ValueError):
            found = None
        if not found or found != (keep["pixel_hash"] or ""):
            raise InvalidState("Only an exact duplicate can be removed from Photos.")
    root = library.root.resolve()
    relative = src.resolve().relative_to(root).as_posix()
    dest = root / TRASH_NAME / time.strftime("%Y%m%d") / relative
    dest.parent.mkdir(parents=True, exist_ok=True)
    shown = _display_relative(library, src)
    parked = _display_relative(library, dest)
    try:
        os.rename(src, dest)
    except OSError as exc:
        if getattr(exc, "errno", None) == 18:
            raise InvalidState("Photos is mounted read-only or on another drive. Nothing was moved.") from exc
        raise InvalidState("Photos is mounted read-only. Nothing was moved.") from exc
    _journal(conn, "trash", extra_id, library.key or "photos", shown, parked, actor)
    conn.execute("UPDATE files SET missing = 1 WHERE id = ?", (extra_id,))
    apply_duplicate_stamp(settings, conn, stamp)


def trash_lookalike_photo(settings: Settings, conn, file_id: str, actor: str) -> None:
    """Move one look-alike the person did not keep into Photos .spruce-trash."""
    extra = conn.execute("SELECT * FROM files WHERE id = ?", (file_id,)).fetchone()
    if extra is None or extra["missing"]:
        raise InvalidState("That photo is not in the library.")
    if extra["media_type"] != "photo":
        raise InvalidState("Only a photo can be removed from Photos.")
    member = conn.execute(
        """
        SELECT g.id FROM duplicate_members m
        JOIN duplicate_groups g ON g.id = m.group_id
        WHERE m.file_id = ? AND g.kind = 'near'
        """,
        (file_id,),
    ).fetchone()
    if member is None:
        raise InvalidState("That photo is not in a look-alike group.")
    library = library_for_path(settings, extra["relative_path"])
    if library is None or library.kind != "photo":
        raise InvalidState("That file is not in Photos.")
    if not library.dedupe_trash:
        raise InvalidState("Photos is not mounted for changes, so these photos stay where they are.")
    src = resolve_under(library.root, inside_relative(library, extra["relative_path"]))
    if not src.is_file():
        raise SourceChanged("That photo is no longer in the library.")
    from keeper.capture_dates import apply_duplicate_stamp, plan_duplicate_stamp

    stamp = plan_duplicate_stamp(settings, conn, file_id)
    root = library.root.resolve()
    relative = src.resolve().relative_to(root).as_posix()
    dest = root / TRASH_NAME / time.strftime("%Y%m%d") / relative
    dest.parent.mkdir(parents=True, exist_ok=True)
    shown = _display_relative(library, src)
    parked = _display_relative(library, dest)
    try:
        os.rename(src, dest)
    except OSError as exc:
        raise InvalidState("Photos is mounted read-only. Nothing was moved.") from exc
    _journal(conn, "trash", file_id, library.key or "photos", shown, parked, actor)
    conn.execute("UPDATE files SET missing = 1 WHERE id = ?", (file_id,))
    apply_duplicate_stamp(settings, conn, stamp)


def undo_latest_photo_trash(settings: Settings, conn, actor: str) -> None:
    """Put the most recent exact photo duplicate back. Photos still cannot be renamed."""
    row = conn.execute(
        """
        SELECT * FROM plex_journal
        WHERE library_key = 'photos' AND action = 'trash'
          AND NOT EXISTS (
            SELECT 1 FROM plex_journal later
            WHERE later.proposal_id = plex_journal.proposal_id
              AND later.action = 'undo' AND later.id > plex_journal.id
          )
        ORDER BY id DESC LIMIT 1
        """
    ).fetchone()
    if row is None:
        raise InvalidState("There is no photo delete to undo.")
    _restore_trash(settings, conn, row, actor)
    conn.execute("UPDATE files SET missing = 0 WHERE id = ?", (row["proposal_id"],))


def trash_duplicate_proposals(settings: Settings, conn, actor: str) -> int:
    """Trash every extra movie copy already marked. Nothing runs without this call."""
    rows = conn.execute(
        """
        SELECT p.id FROM proposals p
        JOIN files f ON f.id = p.file_id
        WHERE p.status = 'pending' AND f.missing = 0
          AND p.reason LIKE '%Keep the renamed copy, trash this one?%'
        """
    ).fetchall()
    done = 0
    for row in rows:
        try:
            trash_leftover_copy(settings, conn, row["id"], actor)
            done += 1
        except (InvalidState, SourceChanged, PathSafetyError):
            continue
    return done


def _junk(path: Path) -> bool:
    from keeper.samples import is_sample_path

    if is_sample_path(path.as_posix()):
        return True
    return path.suffix.lower() in _JUNK


def _clear_leftover(library: LibrarySource, folder: Path, conn, proposal_id: str, actor: str) -> None:
    """Delete a source folder that no longer holds a book, movie, episode, or audio file."""
    root = library.root.resolve()
    try:
        folder = folder.resolve()
    except OSError:
        return
    if folder == root or library.kind == "photo" or not folder.is_dir() or not _same_library(root, folder):
        return
    relative = folder.relative_to(root).as_posix()
    if not relative:
        return
    if not library.key and "/" not in relative:
        return
    _drop_empty_children(folder)
    names = list(folder.iterdir())
    if any(item.is_dir() for item in names):
        return
    files = [item for item in names if item.is_file()]
    if any(not _junk(item) for item in files):
        return
    try:
        assert_safe_cleanup(folder)
    except InvalidState:
        return
    _purge_trash(root)
    for item in files:
        dest = root / TRASH_NAME / time.strftime("%Y%m%d") / relative / item.name
        dest.parent.mkdir(parents=True, exist_ok=True)
        _journal(
            conn,
            "trash",
            proposal_id,
            library.key or "library",
            _display_relative(library, item),
            _display_relative(library, dest),
            actor,
        )
        os.rename(item, dest)
    try:
        if folder.exists() and not any(folder.iterdir()):
            folder.rmdir()
    except OSError:
        return


def leftover_folders(settings: Settings) -> list[str]:
    """Folders left behind by earlier renames. Photos are never included."""
    found = []
    for library in libraries_for(settings):
        if not library.enabled or not library.writable or library.kind == "photo":
            continue
        if not library.root.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(library.root):
            current = Path(dirpath)
            if current.resolve() == library.root.resolve() or in_trash(current):
                continue
            relative = current.relative_to(library.root.resolve()).as_posix()
            if "/" not in relative or dirnames:
                continue
            if filenames and any(not _junk(current / name) for name in filenames):
                continue
            found.append(_display_relative(library, current))
        for dirpath, _dirnames, filenames in os.walk(library.root):
            current = Path(dirpath)
            if in_trash(current) or "name-conflict" not in current.parts:
                continue
            for name in filenames:
                found.append(_display_relative(library, current / name))
    return sorted(found)


def clean_listed_folders(settings: Settings, conn, actor: str, relatives: list[str]) -> int:
    removed = 0
    allowed = set(leftover_folders(settings))
    for relative in relatives:
        if relative not in allowed:
            continue
        library = library_for_path(settings, relative)
        if library is None:
            continue
        target = resolve_under(library.root, inside_relative(library, relative))
        if target.is_file():
            _trash_parked_file(library, target, conn, actor)
        else:
            _clear_leftover(library, target, conn, "cleanup", actor)
        removed += 1
    return removed


def _trash_parked_file(library: LibrarySource, path: Path, conn, actor: str) -> None:
    """A file Doyle already moved under Needs Review/name-conflict."""
    if not path.is_file() or "name-conflict" not in path.parts:
        return
    try:
        assert_safe_cleanup(path)
    except InvalidState:
        return
    relative = path.resolve().relative_to(library.root.resolve()).as_posix()
    dest = library.root / TRASH_NAME / time.strftime("%Y%m%d") / relative
    dest.parent.mkdir(parents=True, exist_ok=True)
    _journal(
        conn,
        "trash",
        "cleanup",
        library.key or "library",
        _display_relative(library, path),
        _display_relative(library, dest),
        actor,
    )
    os.rename(path, dest)
    _prune_empty(library.root, path.parent)


def _purge_trash(root: Path) -> None:
    for name in TRASH_NAMES:
        _purge_one_trash(root / name)


def _purge_one_trash(trash: Path) -> None:
    if not trash.is_dir():
        return
    cutoff = time.time() - 30 * 24 * 60 * 60
    for dirpath, _dirs, filenames in os.walk(trash, topdown=False):
        current = Path(dirpath)
        for name in filenames:
            item = current / name
            try:
                if item.stat().st_mtime < cutoff:
                    item.unlink()
            except OSError:
                continue
        try:
            if current != trash and not any(current.iterdir()):
                current.rmdir()
        except OSError:
            continue


def _restore_trash(settings: Settings, conn, row, actor: str) -> None:
    library = _library_by_key(settings, row["library_key"])
    if library is None:
        raise InvalidState("That folder is read-only, so the leftover cannot be restored.")
    if library.kind == "photo" and not library.dedupe_trash:
        raise InvalidState("Photo deletes are off: Photos is mounted read-only.")
    src = resolve_under(library.root, _strip_key(library, row["to_path"]))
    dest = resolve_under(library.root, _strip_key(library, row["from_path"]))
    if not src.exists():
        raise InvalidState("The leftover is no longer in the trash.")
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        raise InvalidState("The original folder already has that file. Nothing was restored.")
    _journal(conn, "undo", row["proposal_id"], library.key or "library", row["to_path"], row["from_path"], actor)
    os.rename(src, dest)


def _drop_empty_children(folder: Path) -> None:
    """Remove empty subtitle folders left beside a renamed video."""
    try:
        children = list(folder.iterdir())
    except OSError:
        return
    for child in children:
        if not child.is_dir() or child.is_symlink() or in_trash(child):
            continue
        _drop_empty_children(child)
        try:
            if child.is_dir() and not any(child.iterdir()):
                child.rmdir()
        except OSError:
            continue


def _trash_foreign_subtitle(library: LibrarySource, path: Path, conn, proposal_id: str, actor: str) -> None:
    if not path.is_file() or not _same_library(library.root, path):
        return
    try:
        relative = path.resolve().relative_to(library.root.resolve()).as_posix()
    except (OSError, ValueError):
        return
    dest = library.root / TRASH_NAME / time.strftime("%Y%m%d") / relative
    dest.parent.mkdir(parents=True, exist_ok=True)
    shown = _display_relative(library, path)
    _journal(conn, "trash", proposal_id, library.key or "library", shown, _display_relative(library, dest), actor)
    os.rename(path, dest)
    conn.execute(
        "UPDATE files SET missing = 1 WHERE relative_path IN (?, ?)",
        (shown, f"{library.key}/{relative}" if library.key else relative),
    )
    _prune_empty(library.root, path.parent)


def _prune_empty(root: Path, start: Path) -> None:
    current = start
    while not current.exists() and current != root:
        current = current.parent
    try:
        current = current.resolve()
    except OSError:
        return
    boundary = root.resolve()
    while current != boundary and _same_library(boundary, current):
        try:
            if any(current.iterdir()):
                return
            parent = current.parent
            current.rmdir()
        except OSError:
            return
        current = parent


def _charge(count: int) -> None:
    """One Fix or Apply is one action, however many files it renames."""
    if count <= 0:
        return
    now = time.monotonic()
    fresh = [stamp for stamp in _recent if now - stamp < 60]
    if len(fresh) >= _MAX_PER_MINUTE:
        raise InvalidState("Too many renames in a short time. Wait a minute and try again.")
    fresh.append(now)
    _recent[:] = fresh
