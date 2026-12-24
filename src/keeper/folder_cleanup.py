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
_SDH = re.compile(r"(?i)(?:^|[^a-z])(?:sdh|hi|cc)(?:[^a-z]|$)")
_FORCED_ONLY = re.compile(r"(?i)(?:^|[^a-z])forced(?:[^a-z]|$)")
_TINY_SUBTITLE = 4096
_FULL_SUBTITLE = 10240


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


def video_stem_subtitle(name: str, video_stems: set[str]) -> bool:
    """True when the file is exactly ``video_stem.srt`` for a video in this folder."""
    stem = PurePosixPath(str(name or "")).stem
    suffix = PurePosixPath(str(name or "")).suffix.lower()
    return suffix == ".srt" and stem.casefold() in {item.casefold() for item in video_stems}


def _english_file_code(preferred: str) -> str:
    if preferred in {"en", "eng"}:
        return "eng"
    return preferred or "en"


def classify_preferred_srts(tracks: list[tuple[str, int]]) -> dict[str, object]:
    """Pick one full preferred subtitle, one tiny forced track, and the redundant rest.

    A file under 4096 bytes is a forced/signs stub only when a real track of at
    least 10240 bytes is in the same list. Hearing-impaired tracks stay.
    """
    fulls = [(name, size) for name, size in tracks if size >= _FULL_SUBTITLE]
    if not fulls:
        return {"primary": "", "forced": "", "extras": []}
    largest = max(fulls, key=lambda item: (item[1], -len(item[0]), item[0].casefold()))
    non_sdh = [item for item in fulls if not _SDH.search(item[0])]
    if non_sdh:
        best = max(non_sdh, key=lambda item: (item[1], -len(item[0]), item[0].casefold()))
        primary = best if best[1] >= int(largest[1] * 0.8) else largest
    else:
        primary = largest
    tinies = [(name, size) for name, size in tracks if 0 < size < _TINY_SUBTITLE and name != primary[0]]
    marked = [item for item in tinies if _FORCED_ONLY.search(item[0])]
    pool = marked or tinies
    forced = min(pool, key=lambda item: (item[1], len(item[0]), item[0].casefold())) if pool else None
    extras = []
    for name, size in tracks:
        if name == primary[0] or (forced and name == forced[0]):
            continue
        if size >= _FULL_SUBTITLE and _SDH.search(name):
            continue
        extras.append(name)
    return {"primary": primary[0], "forced": forced[0] if forced else "", "extras": extras}


def preferred_subtitle_names(stem: str, preferred: str) -> tuple[str, str]:
    code = _english_file_code(preferred)
    return f"{stem}.{code}.srt", f"{stem}.{code}.forced.srt"


def _row_name(row) -> str:
    return PurePosixPath(str(row["relative_path"] or "")).name


def _row_size(row) -> int:
    try:
        value = row["size_bytes"]
    except (KeyError, IndexError, TypeError):
        value = 0
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _preferred_srt_tracks(subs, preferred: str, video_stems: set[str]) -> list[tuple[str, int]]:
    tracks = []
    seen = set()
    for row in subs:
        name = _row_name(row)
        if PurePosixPath(name).suffix.lower() != ".srt":
            continue
        key = name.casefold()
        if key in seen:
            continue
        code = subtitle_lang_code(name)
        stem_match = video_stem_subtitle(name, video_stems)
        preferred_track = stem_match or code == preferred or _preferred_variant(name, preferred)
        if not preferred_track:
            continue
        seen.add(key)
        tracks.append((name, _row_size(row)))
    return tracks


def _preferred_plan(subs, preferred: str, video_stems: set[str]) -> dict[str, object]:
    if preferred == "all":
        return {"primary": "", "forced": "", "extras": []}
    return classify_preferred_srts(_preferred_srt_tracks(subs, preferred, video_stems))


def _redundant_preferred_srts(subs, preferred: str, video_stems: set[str]) -> set[str]:
    plan = _preferred_plan(subs, preferred, video_stems)
    return {str(name) for name in plan.get("extras") or []}


def _kept_preferred_names(subs, preferred: str, video_stems: set[str]) -> set[str]:
    plan = _preferred_plan(subs, preferred, video_stems)
    kept = set()
    if plan.get("primary"):
        kept.add(str(plan["primary"]))
    if plan.get("forced"):
        kept.add(str(plan["forced"]))
    return kept


def settle_preferred_subtitles(folder: Path, preferred: str, conn=None, library=None) -> None:
    """Rename the full track to ``Title.eng.srt`` and one tiny stub to ``.eng.forced.srt``."""
    if preferred == "all" or not folder.is_dir():
        return
    try:
        entries = [item for item in folder.iterdir() if item.is_file()]
    except OSError:
        return
    videos = [item for item in entries if item.suffix.lower() in _VIDEO]
    subs = [item for item in entries if item.suffix.lower() == ".srt"]
    if not videos or len(subs) < 2:
        return
    if len(videos) == 1:
        groups = {videos[0].stem: subs}
    else:
        groups = {}
        for video in videos:
            groups[video.stem] = [item for item in subs if item.name.startswith(video.stem)]
    for stem, files in groups.items():
        _settle_subtitle_group(folder, stem, files, preferred, conn, library)


def _settle_subtitle_group(folder: Path, stem: str, files: list[Path], preferred: str, conn, library) -> None:
    video_stems = {stem}
    chosen = []
    for path in files:
        code = subtitle_lang_code(path.name)
        preferred_track = (
            video_stem_subtitle(path.name, video_stems)
            or code == preferred
            or _preferred_variant(path.name, preferred)
        )
        if not preferred_track:
            continue
        try:
            size = path.stat().st_size
        except OSError:
            continue
        chosen.append((path.name, size, path))
    plan = classify_preferred_srts([(name, size) for name, size, _path in chosen])
    primary_name = str(plan.get("primary") or "")
    forced_name = str(plan.get("forced") or "")
    if not primary_name:
        return
    by_name = {name: path for name, _size, path in chosen}
    primary = by_name.get(primary_name)
    forced = by_name.get(forced_name) if forced_name else None
    if primary is None:
        return
    primary_dest, forced_dest = preferred_subtitle_names(stem, preferred)
    primary_path = folder / primary_dest
    forced_path = folder / forced_dest
    if forced is not None and forced.resolve() == primary.resolve():
        forced = None
    if forced is not None and forced_path.resolve() != forced.resolve():
        if forced_path.exists() and forced_path.resolve() != forced.resolve():
            parked = _park_subtitle(folder, forced_path)
            if primary.resolve() == forced_path.resolve():
                primary = parked
        _rename_subtitle(forced, forced_path, conn, library)
        if primary is not None and primary.resolve() == forced.resolve():
            primary = forced_path
    if primary is not None and primary_path.resolve() != primary.resolve():
        if primary_path.exists() and primary_path.resolve() != primary.resolve():
            parked = _park_subtitle(folder, primary_path)
            if forced is not None and forced.resolve() == primary_path.resolve():
                forced = parked
        _rename_subtitle(primary, primary_path, conn, library)


def _park_subtitle(folder: Path, path: Path) -> Path:
    parked = folder / f".spruce-sub-{uuid.uuid4().hex}{path.suffix.lower()}"
    os_rename(path, parked)
    return parked


def _rename_subtitle(source: Path, dest: Path, conn, library) -> None:
    if source.resolve() == dest.resolve():
        return
    old_display = ""
    new_display = ""
    if library is not None:
        from keeper.plex_apply import _display_relative

        old_display = _display_relative(library, source)
        new_display = _display_relative(library, dest)
    os_rename(source, dest)
    if conn is not None and old_display and new_display and old_display != new_display:
        conn.execute(
            "UPDATE files SET relative_path = ? WHERE relative_path = ? AND missing = 0",
            (new_display, old_display),
        )


def os_rename(source: Path, dest: Path) -> None:
    import os

    os.rename(source, dest)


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
        video_stems = {PurePosixPath(row["relative_path"]).stem for row in videos}
        drop = set(subtitle_removals(names, preferred))
        for name in list(drop):
            if video_stem_subtitle(name, video_stems):
                drop.discard(name)
        drop.update(_redundant_preferred_srts(subs, preferred, video_stems))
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
        kept_names = _kept_preferred_names(subs, preferred, video_stems)
        drop -= kept_names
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
            SELECT id, relative_path, extension, sha256, media_type, size_bytes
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
    if str(extra["extension"] or "").lower() in _SUB or src.suffix.lower() in _SUB:
        settle_preferred_subtitles(src.parent, subtitle_language(settings), conn, library)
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
