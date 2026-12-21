"""Queue reversible cleanup inside movie and TV folders, including folders already named."""

from __future__ import annotations

import re
import uuid
from collections import defaultdict
from pathlib import Path, PurePosixPath

from keeper.hashing import sha256_file
from keeper.orphan_subs import subtitle_lang_code
from keeper.preferences import subtitle_language
from keeper.samples import is_sample_path
from keeper.timeutil import utcnow

_SUB = {".srt", ".sub", ".ass", ".ssa", ".vtt", ".idx"}
_IMAGE = {".jpg", ".jpeg", ".png", ".webp"}
_VIDEO = {".mkv", ".mp4", ".avi", ".m4v", ".mov", ".wmv", ".ts", ".m2ts", ".webm"}
_KEEP_ART = {
    "poster", "folder", "cover", "fanart", "banner", "landscape", "logo",
    "clearlogo", "discart", "season", "thumb",
}
_WWW = re.compile(r"(?i)^www\.[^/]+\.(?:jpe?g|png|webp)$")
_HOST = re.compile(r"(?i)(?:^|[._-])(?:www\.)?[a-z0-9-]{2,}\.(?:com|net|org|to|tv|cc|info)(?:[._-]|$)")
_FORCED = re.compile(r"(?i)(?:^|[^a-z])(?:forced|sdh|hi|cc)(?:[^a-z]|$)")


def is_release_junk(relative: str) -> bool:
    """General release leftovers. Poster and cover art stay."""
    name = PurePosixPath(str(relative or "")).name
    low = name.casefold()
    suffix = PurePosixPath(low).suffix
    stem = PurePosixPath(low).stem
    if is_sample_path(relative):
        return True
    if suffix in {".nfo", ".url", ".sfv", ".md5", ".exe"}:
        return True
    if suffix == ".txt":
        return True
    if suffix in _IMAGE:
        if stem in _KEEP_ART or stem.endswith("-poster") or stem.endswith("-fanart"):
            return False
        if _WWW.match(name) or _HOST.search(stem) or stem.startswith("www."):
            return True
    return False


def _folder_key(relative: str) -> str:
    return str(PurePosixPath(str(relative or "").replace("\\", "/")).parent)


def _clean_name_rank(name: str) -> tuple:
    low = name.casefold()
    penalty = 0
    if re.search(r"\(\d+\)|\bcopy\b", low):
        penalty += 2
    if len(name) > 40:
        penalty += 1
    numbered = 1 if re.search(r"\.\d+\.(?:srt|sub|idx|ass|ssa|vtt)$", low) else 0
    unmarked = 0 if subtitle_lang_code(name) else 1
    return (numbered, penalty, unmarked, len(name), low)


def _preferred_variant(name: str, preferred: str) -> bool:
    code = subtitle_lang_code(name)
    return code == preferred and bool(_FORCED.search(name))


def subtitle_removals(names: list[str], preferred: str) -> list[str]:
    """Subtitle files to quarantine. Keep-all leaves language cleanup off."""
    if preferred == "all" or not names:
        return []
    if len(names) == 1 and not subtitle_lang_code(names[0]):
        return []
    remove = []
    for name in names:
        code = subtitle_lang_code(name)
        if not code or code == preferred or _preferred_variant(name, preferred):
            continue
        remove.append(name)
    return remove


def plan_folder_cleanup(rows, preferred: str) -> list[tuple[object, str]]:
    """Return (file row, reason) pairs that Spruce it up should quarantine."""
    by_folder: dict[str, list] = defaultdict(list)
    for row in rows:
        by_folder[_folder_key(row["relative_path"])].append(row)
    planned = []
    for members in by_folder.values():
        videos = [row for row in members if str(row["extension"] or "").lower() in _VIDEO]
        if not videos:
            continue
        subs = [row for row in members if str(row["extension"] or "").lower() in _SUB]
        names = [PurePosixPath(row["relative_path"]).name for row in subs]
        drop = set(subtitle_removals(names, preferred))
        by_hash: dict[str, list] = defaultdict(list)
        for row in subs:
            digest = str(row["sha256"] or "")
            if digest:
                by_hash[digest].append(row)
        for group in by_hash.values():
            if len(group) < 2:
                continue
            ordered = sorted(group, key=lambda row: _clean_name_rank(PurePosixPath(row["relative_path"]).name))
            for extra in ordered[1:]:
                drop.add(PurePosixPath(extra["relative_path"]).name)
        for row in members:
            name = PurePosixPath(row["relative_path"]).name
            if name in drop and str(row["extension"] or "").lower() in _SUB:
                planned.append((row, "Quarantine: subtitle cleanup."))
            elif is_release_junk(row["relative_path"]) and str(row["extension"] or "").lower() not in _VIDEO:
                planned.append((row, "Quarantine: release leftover."))
    return planned


def queue_folder_cleanup(conn, settings, household_id: str, library_id: str, prefixes: list[str] | None = None) -> int:
    preferred = subtitle_language(settings)
    rows = list(
        conn.execute(
            """
            SELECT id, relative_path, extension, sha256, media_type
            FROM files
            WHERE library_id = ? AND missing = 0
            """,
            (library_id,),
        )
    )
    folders = [item.rstrip("/").casefold() for item in (prefixes or []) if item]
    scoped = []
    for row in rows:
        relative = str(row["relative_path"] or "")
        first = relative.split("/", 1)[0].casefold()
        if first not in {"movies", "movie", "tv", "tv shows"}:
            continue
        if folders and not any(relative.casefold() == folder or relative.casefold().startswith(folder + "/") for folder in folders):
            continue
        scoped.append(row)
    planned = plan_folder_cleanup(scoped, preferred)
    created = 0
    for row, reason in planned:
        if _upsert_quarantine(conn, household_id, library_id, row, reason):
            created += 1
    return created


def queue_certain_duplicates(conn, settings, household_id: str, library_id: str, prefixes: list[str] | None = None) -> int:
    """Exact copies and certain photo resizes become Ready quarantine items."""
    from keeper.duplicates import certain_extras

    created = 0
    for extra, reason in certain_extras(conn, library_id, prefixes):
        if _upsert_quarantine(conn, household_id, library_id, extra, reason):
            created += 1
    return created


def _upsert_quarantine(conn, household_id: str, library_id: str, row, reason: str) -> bool:
    existing = conn.execute(
        """
        SELECT id, status, reason FROM proposals
        WHERE file_id = ? AND status IN ('pending', 'approved')
        """,
        (row["id"],),
    ).fetchone()
    dest = row["relative_path"]
    digest = str(row["sha256"] or "")
    if existing is not None:
        if existing["status"] == "approved" and not str(existing["reason"] or "").startswith("Quarantine:"):
            return False
        conn.execute(
            """
            UPDATE proposals
            SET dest_relative_path = ?, reason = ?, confidence = 'high'
            WHERE id = ?
            """,
            (dest, reason, existing["id"]),
        )
        return True
    conn.execute(
        """
        INSERT INTO proposals (
            id, household_id, library_id, file_id, status, dest_relative_path,
            reason, confidence, source_sha256, created_at, book_json
        ) VALUES (?, ?, ?, ?, 'pending', ?, ?, 'high', ?, ?, '')
        """,
        (str(uuid.uuid4()), household_id, library_id, row["id"], dest, reason, digest, utcnow()),
    )
    return True


def apply_quarantine(settings, conn, proposal_id: str, actor: str) -> None:
    from keeper.errors import InvalidState, SourceChanged
    from keeper.paths import resolve_under
    from keeper.plex_apply import _journal, inside_relative, library_for_path
    from keeper.trash import TRASH_NAME
    import os
    import time

    prop = conn.execute("SELECT * FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
    if prop is None:
        raise InvalidState("That cleanup item is gone.")
    extra = conn.execute("SELECT * FROM files WHERE id = ?", (prop["file_id"],)).fetchone()
    if extra is None or extra["missing"]:
        raise SourceChanged("That file is no longer in the library.")
    library = library_for_path(settings, extra["relative_path"])
    if library is None:
        raise InvalidState("That folder is not configured.")
    if library.kind == "photo":
        if not library.dedupe_trash:
            raise InvalidState("Photos is mounted read-only. Nothing was moved.")
    elif not library.writable:
        raise InvalidState("This folder is still read-only.")
    src = resolve_under(library.root, inside_relative(library, extra["relative_path"]))
    if not src.is_file():
        raise SourceChanged("That file is no longer in the library.")
    from keeper.capture_dates import apply_duplicate_stamp, plan_duplicate_stamp

    stamp = plan_duplicate_stamp(settings, conn, extra["id"])
    root = library.root.resolve()
    relative = src.resolve().relative_to(root).as_posix()
    dest = root / TRASH_NAME / time.strftime("%Y%m%d") / relative
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        dest = dest.with_name(dest.name + "-2")
    from keeper.plex_apply import _display_relative

    shown = extra["relative_path"]
    parked = _display_relative(library, dest)
    try:
        os.rename(src, dest)
    except OSError as exc:
        raise InvalidState("The file could not be moved to Quarantine.") from exc
    _journal(conn, "trash", proposal_id, library.key or "library", shown, parked, actor)
    conn.execute("UPDATE files SET missing = 1 WHERE id = ?", (extra["id"],))
    conn.execute(
        "UPDATE proposals SET status = 'applied', applied_at = ? WHERE id = ?",
        (utcnow(), proposal_id),
    )
    apply_duplicate_stamp(settings, conn, stamp)
