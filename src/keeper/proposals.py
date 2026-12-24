import json
import re
import sqlite3
import unicodedata
import uuid
from difflib import SequenceMatcher
from pathlib import PurePosixPath

import httpx

from keeper.audit import write_audit
from keeper.config import Settings
from keeper.duplicates import duplicate_note
from keeper.errors import PathSafetyError
from keeper.media_parse import ParsedName, parse_media_filename
from keeper.names import clamp_relative, episode_filename, sanitize_relative, sanitize_segment
from keeper.paths import resolve_under
from keeper.timeutil import utcnow
from keeper.tmdb import TmdbAuthError, TmdbUnreachable


def _dest_matches_file(row, dest: str) -> bool:
    parsed = parse_media_filename(PurePosixPath(row["relative_path"]).name)
    if parsed is None or not parsed.title:
        return True
    folder = PurePosixPath(dest or "").parent.name
    dest_title = re.sub(r"\s*\((?:19|20)\d{2}\)\s*$", "", folder).strip()
    return same_title(parsed.title, dest_title)


def _folder_title_year(relative: str) -> tuple[str, int] | None:
    """A parent folder already named 'Title (Year)' is the movie, not the rip filename."""
    parent = PurePosixPath(str(relative or "")).parent.name.strip()
    match = re.fullmatch(r"(.+?) \(((?:19|20)\d{2})\)", parent)
    if not match:
        return None
    title = match.group(1).strip()
    if not title:
        return None
    return title, int(match.group(2))


def _roman(number: int) -> str:
    values = (
        (10, "X"),
        (9, "IX"),
        (5, "V"),
        (4, "IV"),
        (1, "I"),
    )
    text = ""
    remaining = int(number)
    for value, glyph in values:
        while remaining >= value:
            text += glyph
            remaining -= value
    return text


def _sequel_queries(filename: str) -> list[str]:
    """'Series 2 - Subtitle' becomes the TMDB forms, then the subtitle alone.

    TMDB uses Roman numerals, a colon, and sometimes a leading 'The' on the
    subtitle. Digits and a dash are tried too. The title that comes back is
    TMDB's, not one of these guesses.
    """
    stem = PurePosixPath(filename).stem.replace(".", " ")
    stem = re.sub(r"\s+", " ", stem).strip()
    match = re.match(r"^(?P<series>.+?)\s+(?P<num>\d{1,2})\s*[-:]\s*(?P<sub>.+)$", stem)
    if not match:
        return []
    series = match.group("series").strip()
    subtitle = match.group("sub").strip(" .")
    number = int(match.group("num"))
    if not series or not subtitle or not 1 <= number <= 30:
        return []
    roman = _roman(number)
    subtitles = [subtitle]
    if not subtitle.casefold().startswith("the "):
        subtitles.append(f"The {subtitle}")
    queries = []
    for sub in subtitles:
        queries.append(f"{series} {roman}: {sub}")
        queries.append(f"{series} {number}: {sub}")
        queries.append(f"{series} {number} - {sub}")
        queries.append(sub)
    seen = set()
    ordered = []
    for query in queries:
        key = query.casefold()
        if key in seen:
            continue
        seen.add(key)
        ordered.append(query)
    return ordered


def _title_variants(title: str) -> list[str]:
    """Known title spellings. Sorcerer's Stone and 'Part 1' are the same film."""
    text = " ".join(str(title or "").split())
    if not text:
        return []
    found = [text]
    swaps = (
        ("Sorcerer's Stone", "Philosopher's Stone"),
        ("Sorcerer’s Stone", "Philosopher's Stone"),
        ("Philosopher's Stone", "Sorcerer's Stone"),
    )
    for left, right in swaps:
        if left in text:
            found.append(text.replace(left, right))
    part = re.sub(r"(?i)\bpart\s+(\d+)\b", r"- Part \1", text)
    plain = re.sub(r"(?i)\s*-\s*part\s+(\d+)\b", r" Part \1", text)
    for item in (part, plain):
        if item not in found:
            found.append(item)
    return found


def _prefix_kept(relative: str, title: str, dest_title: str) -> bool:
    parts = [part for part in str(relative or "").split("/") if part]
    if len(parts) < 3:
        return False
    parent = parts[-3]
    for item in _title_variants(title):
        if _same_movie_title(f"{parent} and the {item}", dest_title) or _same_movie_title(f"{parent} {item}", dest_title):
            return True
    return False


def _prefix_queries(relative: str, title: str) -> list[str]:
    """'Harry Potter' / 'Goblet Of Fire' is 'Harry Potter and the Goblet of Fire'."""
    parts = [part for part in str(relative or "").split("/") if part]
    if len(parts) < 3 or not title:
        return []
    parent = parts[-3]
    if parent.casefold() in _LIBRARY_ROOTS or parent.startswith(".") or parent.casefold() in {"#recycle"}:
        return []
    queries = []
    for item in _title_variants(title):
        queries.append(f"{parent} and the {item}")
        queries.append(f"{parent} {item}")
        if item != title:
            queries.append(item)
    return queries


_LIBRARY_FOLDERS = {
    "movies": ("movies", "movie"),
    "tv": ("tv", "tv shows"),
    "books": ("books", "book"),
    "music": ("music",),
    "audiobooks": ("audiobooks", "audiobook"),
    "photos": ("photos", "photo"),
}


def _library_folder(path: str) -> str:
    """The library a stored path belongs to, from its first folder."""
    first = str(path or "").casefold().strip("/").split("/", 1)[0]
    for key, names in _LIBRARY_FOLDERS.items():
        if first == key or first in names:
            return key
    return ""


def _drop_outside_library(conn, library_id: str, prefixes: list[str]) -> None:
    """Drop a pending card that points into this scan from a file that lives elsewhere.

    Cards for another library stay, so a TV scan does not clear Movies.
    """
    if not prefixes:
        return
    scanned = {_library_folder(prefix) or prefix.casefold().strip("/") for prefix in prefixes}
    rows = conn.execute(
        """
        SELECT p.id, f.relative_path, p.dest_relative_path
        FROM proposals p JOIN files f ON f.id = p.file_id
        WHERE p.library_id = ? AND p.status = 'pending'
        """,
        (library_id,),
    ).fetchall()
    now = utcnow()
    for row in rows:
        if any(_path_under(row["relative_path"], prefix) for prefix in prefixes):
            continue
        home = _library_folder(row["relative_path"])
        dest_home = _library_folder(row["dest_relative_path"])
        if home and home not in scanned and dest_home not in scanned:
            continue
        conn.execute(
            "UPDATE proposals SET status = 'archived', decided_at = ? WHERE id = ? AND status = 'pending'",
            (now, row["id"]),
        )


def _stay(row, reason: str) -> tuple[str, str, str]:
    """Couldn't identify stays where it is. It is not moved into Needs Review."""
    text = reason if str(reason).startswith("Couldn't identify") else f"Couldn't identify this file. {reason}".strip()
    return row["relative_path"], text, "review"


def _clear_wrong_title_cards(conn) -> None:
    """A pending card that renames Bang Bang to Bang is settled or dropped.

    The filename's words are the title. A shorter or longer TMDB name is not used.
    """
    try:
        rows = conn.execute(
            """
            SELECT f.id, f.relative_path, f.extension, f.sha256, f.household_id, f.library_id,
                   p.id AS proposal_id, p.dest_relative_path
            FROM proposals p JOIN files f ON f.id = p.file_id
            WHERE p.status = 'pending' AND f.missing = 0
              AND f.media_type IN ('movie', 'video')
            """
        ).fetchall()
    except sqlite3.OperationalError:
        return
    for row in rows:
        folder_id = _folder_title_year(row["relative_path"])
        file_parsed = parse_media_filename(PurePosixPath(row["relative_path"]).name)
        parsed = (
            ParsedName(kind="movie", title=folder_id[0], year=folder_id[1])
            if folder_id
            else file_parsed
        )
        if parsed is None or not parsed.title:
            continue
        if not str(row["dest_relative_path"] or "").startswith("Movies/"):
            continue
        folder = PurePosixPath(row["dest_relative_path"]).parent.name
        dest_title = re.sub(r"\s*\((?:19|20)\d{2}\)\s*$", "", folder).strip()
        if (
            file_parsed
            and file_parsed.title
            and _same_movie_title(file_parsed.title, dest_title)
            and not _same_movie_title(parsed.title, dest_title)
        ):
            continue
        if folder_id and _prefix_kept(row["relative_path"], folder_id[0], dest_title):
            continue
        if _same_movie_title(parsed.title, dest_title):
            continue
        ext = row["extension"] or PurePosixPath(row["relative_path"]).suffix or ".mkv"
        official = official_movie_name(parsed.title, parsed.year)
        dest = tmdb_movie_dest(official, ext)
        if _same_place(row["relative_path"], dest):
            _settle_in_place(conn, row, dest, row["household_id"], row["library_id"])
            continue
        conn.execute(
            """
            UPDATE proposals
            SET dest_relative_path = ?, confidence = 'review',
                reason = 'The filename is kept. A different TMDB title was not used.'
            WHERE id = ? AND status = 'pending'
            """,
            (dest, row["proposal_id"]),
        )


def build_proposals(
    conn: sqlite3.Connection,
    settings: Settings,
    household_id: str,
    library_id: str,
    tmdb,
    *,
    prefix: str = "",
    prefixes: list[str] | None = None,
    book_lookup="auto",
    wiki_lookup="auto",
    fresh: bool = False,
    bypass_cache: bool | None = None,
    on_progress=None,
    resume_path: str = "",
    series_stats: dict | None = None,
) -> int:
    files = list(
        conn.execute(
            "SELECT * FROM files WHERE library_id = ? AND missing = 0 ORDER BY relative_path",
            (library_id,),
        )
    )
    chosen = [item.rstrip("/") for item in (prefixes if prefixes is not None else ([prefix] if prefix else [])) if item]
    _drop_outside_library(conn, library_id, chosen)
    if chosen:
        files = [row for row in files if any(_path_under(row["relative_path"], folder) for folder in chosen)]
    open_rows = list(
        conn.execute(
            """
            SELECT p.id, p.status, p.dest_relative_path, p.source_sha256, p.file_id,
                   p.confidence, p.book_json, f.relative_path
            FROM proposals p
            JOIN files f ON f.id = p.file_id
            WHERE p.library_id = ? AND p.status IN ('pending', 'approved', 'applied')
            """,
            (library_id,),
        )
    )
    by_path: dict[str, sqlite3.Row] = {}
    for item in open_rows:
        current = by_path.get(item["relative_path"])
        if current is None or _open_rank(item["status"]) > _open_rank(current["status"]):
            by_path[item["relative_path"]] = item
    scanned = {row["relative_path"] for row in files}
    # A pending suggestion for a file in this scan is replaced, so it does not
    # block that same file. A different source, or a name already approved, does.
    reserved: dict[str, str] = {}
    for item in open_rows:
        if item["status"] in {"approved", "applied"} or item["relative_path"] not in scanned:
            reserved[item["dest_relative_path"].casefold()] = item["relative_path"]

    sample_ids = _sample_ids(files)
    _drop_sample_backlog(conn, sample_ids)
    global _SHOW_HINTS, _NUMBERED
    _SHOW_HINTS = _index_show_hints(files)
    _NUMBERED = _index_numbered_episodes(files)
    warm_show_lookups(files, tmdb, on_progress)
    plans: dict[str, tuple[str, str, str]] = {}
    video_dest_by_stem: dict[tuple[str, str], str] = {}
    if bypass_cache is None:
        bypass_cache = fresh
    book_client = _book_client(settings, fresh=bypass_cache) if book_lookup == "auto" else book_lookup
    try:
        book_records: dict[str, str] = {}
        _assign_plans(
            files,
            plans,
            video_dest_by_stem,
            reserved,
            by_path,
            tmdb,
            settings,
            book_client,
            book_records,
            wiki_lookup,
            fresh,
            bypass_cache,
            on_progress,
            resume_path,
            series_stats,
            sample_ids,
            conn,
        )
    finally:
        if book_client is not None:
            book_client.close()

    from keeper.orphan_subs import plan_orphan_subs

    plans.update(plan_orphan_subs(files, conn, tmdb))
    created = 0
    for row in files:
        if row["id"] not in plans:
            continue
        dest, reason, confidence = _guard_suggestion(plans[row["id"]], row)
        plans[row["id"]] = (dest, reason, confidence)
        identified = not str(reason).startswith("Couldn't identify")
        exact_copy = str(reason).startswith("Exact copy of ")
        choose_copy = str(reason).startswith(("Choose which copy", "Possible duplicate"))
        if (
            not exact_copy
            and not choose_copy
            and row["media_type"] == "book"
            and identified
            and (
                (confidence != "review" and _same_place(row["relative_path"], dest))
                or (_identical_path(row["relative_path"], dest) and not _book_file_change(book_records.get(row["id"], "")))
            )
        ):
            remember_title(conn, row["id"], reason)
            continue
        if confidence == "applied" or (
            identified
            and row["media_type"] != "book"
            and _same_place(row["relative_path"], dest)
            and not _review_stays(reason, confidence)
        ):
            remember_title(conn, row["id"], reason)
            _settle_in_place(conn, row, dest, household_id, library_id)
            continue
        if fresh:
            try:
                resolve_under(settings.output_root, dest)
            except PathSafetyError:
                continue
            if _save_fresh(
                conn, row, dest, reason, confidence, book_records.get(row["id"], ""), household_id, library_id
            ):
                created += 1
            continue
        existing = by_path.get(row["relative_path"])
        if existing is not None and existing["status"] in {"approved", "applied"}:
            if (
                existing["status"] == "applied"
                and confidence == "review"
                and _review_stays(reason, confidence)
            ):
                conn.execute(
                    """
                    UPDATE proposals
                    SET status = 'pending', dest_relative_path = ?, reason = ?, confidence = 'review',
                        source_sha256 = ?
                    WHERE id = ?
                    """,
                    (dest, reason, row["sha256"], existing["id"]),
                )
                created += 1
                continue
            if row["media_type"] != "book" or dest.casefold() == row["relative_path"].casefold():
                continue
            # One proposal per file. Reopen the applied loose name as a series move.
            conn.execute(
                """
                UPDATE proposals
                SET status = 'pending', dest_relative_path = ?, reason = ?, confidence = ?,
                    source_sha256 = ?, book_json = ?
                WHERE id = ?
                """,
                (dest, reason, confidence, row["sha256"], book_records.get(row["id"], ""), existing["id"]),
            )
            created += 1
            continue
        note = duplicate_note(conn, row["id"])
        if note:
            reason = f"{reason} {note}"
        companions = _subtitle_companions(files, row)
        if companions:
            word = "subtitle" if len(companions) == 1 else "subtitles"
            reason = f"{reason} Also renames {len(companions)} {word}."
        try:
            resolve_under(settings.output_root, dest)
        except PathSafetyError:
            continue
        if existing is not None and existing["status"] == "pending":
            changed = (
                existing["dest_relative_path"] != dest
                or existing["source_sha256"] != (row["sha256"] or "")
                or existing["file_id"] != row["id"]
            )
            from keeper.fields import PLAN_VERSION

            stale = _plan_version(existing["book_json"] if "book_json" in existing.keys() else "") != PLAN_VERSION and row["media_type"] == "book"
            if changed or existing["confidence"] != confidence or stale:
                conn.execute(
                    """
                    UPDATE proposals
                    SET dest_relative_path = ?, reason = ?, confidence = ?,
                        source_sha256 = ?, file_id = ?, book_json = ?
                    WHERE id = ? AND status = 'pending'
                    """,
                    (
                        dest,
                        reason,
                        confidence,
                        row["sha256"],
                        row["id"],
                        book_records.get(row["id"], ""),
                        existing["id"],
                    ),
                )
            if existing["dest_relative_path"] != dest:
                write_audit(
                    conn,
                    household_id=household_id,
                    library_id=library_id,
                    actor="system",
                    action="proposal.superseded",
                    subject_type="proposal",
                    subject_id=existing["id"],
                    detail={"source": row["relative_path"], "dest": dest, "previous": existing["dest_relative_path"]},
                )
            continue
        if not _should_create(conn, row, dest):
            continue
        proposal_id = str(uuid.uuid4())
        now = utcnow()
        conn.execute(
            """
            INSERT INTO proposals (
                id, household_id, library_id, file_id, status, dest_relative_path,
                reason, confidence, source_sha256, created_at, book_json
            ) VALUES (?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?)
            """,
            (
                proposal_id,
                household_id,
                library_id,
                row["id"],
                dest,
                reason,
                confidence,
                row["sha256"],
                now,
                book_records.get(row["id"], ""),
            ),
        )
        write_audit(
            conn,
            household_id=household_id,
            library_id=library_id,
            actor="system",
            action="proposal.created",
            subject_type="proposal",
            subject_id=proposal_id,
            detail={
                "file_id": row["id"],
                "source": row["relative_path"],
                "dest": dest,
                "confidence": confidence,
            },
        )
        created += 1
    _clear_wrong_title_cards(conn)
    return created


def fix_sentence(renames: int, subs: int, unknown: int, needs: int = 0, copies: int = 0) -> str:
    """One line for the library page. Nothing left is its own sentence."""
    if renames <= 0 and subs <= 0 and unknown <= 0 and needs <= 0 and copies <= 0:
        return "Done. 0 left to fix."
    parts = []
    if renames > 0:
        parts.append(f"{renames} rename" if renames == 1 else f"{renames} renames")
    if copies > 0:
        parts.append(f"{copies} exact copy" if copies == 1 else f"{copies} exact copies")
    if needs > 0:
        parts.append(f"{needs} need a look" if needs != 1 else "1 needs a look")
    if subs > 0:
        parts.append(f"{subs} old subtitle folder" if subs == 1 else f"{subs} old subtitle folders")
    if unknown > 0:
        parts.append(f"{unknown} couldn't identify")
    return ", ".join(parts)


def drop_photos_video_plans(conn: sqlite3.Connection) -> int:
    """Pending movie plans for files under Photos do not belong on Movies.

    Quarantine rows stay. They are the Photos copies. A leftover rename plan
    from an older scan is removed so Movies clears without editing the database.
    """
    rows = conn.execute(
        """
        SELECT p.id
        FROM proposals p
        JOIN files f ON f.id = p.file_id
        WHERE p.status = 'pending'
          AND f.media_type != 'photo'
          AND (lower(f.relative_path) LIKE 'photos/%' OR lower(f.relative_path) LIKE 'photo/%')
          AND p.reason NOT LIKE 'Quarantine:%'
        """
    ).fetchall()
    if not rows:
        return 0
    ids = [row["id"] for row in rows]
    marks = ",".join("?" for _ in ids)
    conn.execute(f"DELETE FROM proposals WHERE id IN ({marks})", ids)
    return len(ids)


def _in_this_library(relative: str, kind: str) -> bool:
    """True when this file belongs on the page for that library. Photos never belong on Movies."""
    folded = str(relative or "").casefold()
    first = folded.split("/", 1)[0]
    homes = {
        "movie": {"movies", "movie"},
        "tv": {"tv", "tv shows"},
        "book": {"books", "book"},
        "photo": {"photos", "photo"},
        "music": {"music"},
        "audiobook": {"audiobooks", "audiobook"},
    }
    known = {"movies", "movie", "tv", "tv shows", "books", "book", "photos", "photo", "music", "audiobooks", "audiobook"}
    if first in {"photos", "photo"} and kind != "photo":
        return False
    if kind in homes and first in known:
        return first in homes[kind]
    return kind != "photo"


def collect_fix_ids(rows) -> list[str]:
    """Every name that looks right, plus anything already approved and still waiting."""
    targets = []
    for row in rows:
        reason = str(row["reason"] or "")
        status = str(row["status"] or "")
        if reason.startswith("Couldn't identify"):
            continue
        if status == "approved" or reason.startswith("Exact copy of ") or reason.startswith("Quarantine:") or row["confidence"] == "high":
            targets.append(row["id"])
    return targets


def library_fix_summary(conn: sqlite3.Connection, library_id: str, kind: str, subs: int = 0, settings=None) -> dict:
    """Renames the Fix confirm will apply, and files that still need a person."""
    revalidate_targets(conn, settings, library_id)
    types = _visible_types("rename", kind)
    marks = ",".join("?" for _ in types)
    rows = conn.execute(
        f"""
        SELECT p.id, p.reason, p.confidence, p.dest_relative_path, f.relative_path, f.media_type
        FROM proposals p JOIN files f ON f.id = p.file_id
        WHERE p.library_id = ? AND p.status = 'pending' AND f.missing = 0
          AND f.media_type IN ({marks})
          AND (f.media_type != 'book' OR p.book_json IS NULL OR p.book_json = '' OR json_extract(p.book_json, '$.plan_version') = ?)
        """,
        [library_id, *types, "0.7.62"],
    ).fetchall()
    rename_ids = []
    unknown = 0
    needs = 0
    copies = 0
    for row in rows:
        if not _in_this_library(row["relative_path"], kind):
            continue
        reason = str(row["reason"] or "")
        dest = str(row["dest_relative_path"] or "")
        if reason.startswith("Exact copy of "):
            copies += 1
            rename_ids.append(row["id"])
            continue
        if reason.startswith("Couldn't identify") or dest.startswith("Needs Review/"):
            unknown += 1
            continue
        if kind == "book" and row["confidence"] == "high" and dest.startswith("Books/"):
            rename_ids.append(row["id"])
            continue
        if row["confidence"] == "high" and dest.startswith(("Movies/", "TV Shows/", "Music/", "Audiobooks/")):
            rename_ids.append(row["id"])
            continue
        needs += 1
    move_count = len(rename_ids) - copies
    return {
        "rename_ids": rename_ids,
        "renames": move_count,
        "copies": copies,
        "needs": needs,
        "unknown": unknown,
        "subs": int(subs or 0),
        "sentence": fix_sentence(move_count, int(subs or 0), unknown, needs, copies),
    }


def suggestion_counts(
    conn: sqlite3.Connection, library_id: str, tool: str, kind: str = ""
) -> dict:
    """The same rows Clear would remove, split into what this page shows and what it hides."""
    visible, hidden = _pending_sets(conn, library_id, tool, kind)
    approved = _approved_ids(conn, library_id, tool, kind)
    lines = _count_lines(conn, visible, hidden, kind)
    return {
        "pending": len(visible),
        "hidden": len(hidden),
        "approved": len(approved),
        "lines": lines,
    }


def archive_suggestions(
    conn: sqlite3.Connection,
    *,
    household_id: str,
    library_id: str,
    tool: str,
    include_approved: bool,
    actor: str,
    kind: str = "",
) -> dict[str, int]:
    """Hide the pending suggestions this page counted. Approved names stay unless asked.

    Applied names are never touched. The ids are the same list suggestion_counts uses.
    """
    visible, hidden = _pending_sets(conn, library_id, tool, kind)
    ids = [*visible, *hidden]
    approved_ids = _approved_ids(conn, library_id, tool, kind) if include_approved else []
    ids.extend(approved_ids)
    if not ids:
        return {"count": 0, "pending": 0, "approved": 0}
    now = utcnow()
    pending = approved = 0
    for proposal_id in ids:
        row = conn.execute(
            "SELECT status FROM proposals WHERE id = ? AND status IN ('pending', 'approved')",
            (proposal_id,),
        ).fetchone()
        if row is None:
            continue
        updated = conn.execute(
            "UPDATE proposals SET status = 'archived', decided_at = ? WHERE id = ? AND status = ?",
            (now, proposal_id, row["status"]),
        ).rowcount
        if updated != 1:
            continue
        if row["status"] == "approved":
            approved += 1
        else:
            pending += 1
    write_audit(
        conn,
        household_id=household_id,
        library_id=library_id,
        actor=actor or "admin",
        action="proposals.cleared",
        subject_type="library",
        subject_id=library_id,
        detail={
            "tool": tool,
            "pending": pending,
            "approved": approved,
            "include_approved": include_approved,
        },
    )
    return {"count": pending + approved, "pending": pending, "approved": approved}


def _visible_types(tool: str, kind: str) -> tuple[str, ...]:
    if tool == "dupe":
        return ("photo",)
    if kind == "movie":
        return ("movie", "video")
    if kind == "tv":
        return ("tv", "video")
    if kind in {"photo", "book", "music", "audiobook"}:
        return (kind,)
    return ("movie", "tv", "photo", "book", "music", "audiobook", "video")


def _pending_sets(
    conn: sqlite3.Connection, library_id: str, tool: str, kind: str = ""
) -> tuple[list[str], list[str]]:
    """Pending rows this page shows, then every other pending row in this library.

    A file that is gone, or a subtitle or other type the Rename list skips, is hidden.
    Both lists are what Clear removes. Applied rows are not included.
    """
    types = _visible_types(tool, kind)
    marks = ",".join("?" for _ in types)
    params: list = [library_id, *types]
    dupe = ""
    if tool == "dupe":
        dupe = " AND p.file_id IN (SELECT file_id FROM duplicate_members WHERE library_id = ?)"
        params.append(library_id)
    visible_rows = conn.execute(
        f"""
        SELECT p.id, f.relative_path FROM proposals p
        JOIN files f ON f.id = p.file_id
        WHERE p.library_id = ? AND p.status = 'pending' AND f.missing = 0
          AND f.media_type IN ({marks}){dupe}
        """,
        params,
    ).fetchall()
    visible = [row["id"] for row in visible_rows if not kind or _in_this_library(row["relative_path"], kind)]
    hidden_rows = conn.execute(
        """
        SELECT p.id FROM proposals p
        LEFT JOIN files f ON f.id = p.file_id
        WHERE p.library_id = ? AND p.status = 'pending'
        """,
        (library_id,),
    ).fetchall()
    shown = set(visible)
    hidden = [row["id"] for row in hidden_rows if row["id"] not in shown]
    return visible, hidden


def _approved_ids(conn: sqlite3.Connection, library_id: str, tool: str, kind: str) -> list[str]:
    types = _visible_types(tool, kind)
    marks = ",".join("?" for _ in types)
    params: list = [library_id, *types]
    dupe = ""
    if tool == "dupe":
        dupe = " AND p.file_id IN (SELECT file_id FROM duplicate_members WHERE library_id = ?)"
        params.append(library_id)
    rows = conn.execute(
        f"""
        SELECT p.id, f.relative_path FROM proposals p
        JOIN files f ON f.id = p.file_id
        WHERE p.library_id = ? AND p.status = 'approved' AND f.missing = 0
          AND f.media_type IN ({marks}){dupe}
        """,
        params,
    ).fetchall()
    return [row["id"] for row in rows if not kind or _in_this_library(row["relative_path"], kind)]


def _count_lines(conn, visible: list[str], hidden: list[str], kind: str) -> list[str]:
    labels = {"movie": "Movies", "tv": "TV", "photo": "Photos", "book": "Books", "music": "Music", "audiobook": "Audiobooks"}
    if kind in labels:
        return [f"On this page: {len(visible)}", f"Hidden: {len(hidden)}"]
    if not visible:
        return [f"On this page: 0", f"Hidden: {len(hidden)}"]
    marks = ",".join("?" for _ in visible)
    rows = conn.execute(
        f"""
        SELECT f.media_type, COUNT(*) AS n
        FROM proposals p JOIN files f ON f.id = p.file_id
        WHERE p.id IN ({marks})
        GROUP BY f.media_type
        ORDER BY f.media_type
        """,
        visible,
    ).fetchall()
    lines = [f"{labels.get(row['media_type'], row['media_type'])}: {row['n']}" for row in rows]
    lines.append(f"Hidden: {len(hidden)}")
    return lines


def _suggestion_ids(
    conn: sqlite3.Connection,
    library_id: str,
    tool: str,
    *,
    include_approved: bool = False,
    statuses: tuple[str, ...] | None = None,
    kind: str = "",
) -> list[str]:
    visible, hidden = _pending_sets(conn, library_id, tool, kind)
    if statuses == ("approved",):
        return _approved_ids(conn, library_id, tool, kind)
    ids = [*visible, *hidden]
    if include_approved or (statuses and "approved" in statuses):
        ids.extend(_approved_ids(conn, library_id, tool, kind))
    return ids


def apply_caption(
    conn: sqlite3.Connection,
    file_id: str,
    description: str,
    suggested_filename: str,
    model: str,
    *,
    tags: str = "",
    detected_text: str = "",
    confidence: float | None = None,
) -> None:
    row = conn.execute("SELECT * FROM files WHERE id = ?", (file_id,)).fetchone()
    if row is None:
        return
    safe = safe_filename(suggested_filename, row["extension"])
    now = utcnow()
    conn.execute(
        """
        UPDATE files
        SET description = ?, suggested_name = ?, caption_model = ?, captioned_at = ?,
            caption_tags = ?, detected_text = ?, caption_confidence = ?
        WHERE id = ?
        """,
        (
            description.strip()[:4000],
            safe,
            model[:120],
            now,
            (tags or "")[:300],
            (detected_text or "")[:500],
            confidence,
            file_id,
        ),
    )
    pending = conn.execute(
        """
        SELECT * FROM proposals
        WHERE file_id = ? AND status = 'pending'
        ORDER BY created_at DESC LIMIT 1
        """,
        (file_id,),
    ).fetchone()
    if pending is None or row["media_type"] != "photo":
        return
    parent = str(PurePosixPath(pending["dest_relative_path"]).parent)
    updated = f"{parent}/{safe}" if parent != "." else safe
    if not _relative_destination(updated):
        return
    reason = pending["reason"]
    extra = f" Suggested filename from {model}: {safe}."
    if extra.strip() not in reason:
        reason = (reason + extra)[:2000]
    conn.execute(
        "UPDATE proposals SET dest_relative_path = ?, reason = ? WHERE id = ?",
        (updated, reason, pending["id"]),
    )


def _guard_suggestion(plan: tuple[str, str, str], row) -> tuple[str, str, str]:
    """A suggestion path has to be a clean name. A bad path stays where it is."""
    from keeper.names import destination_ok

    dest, reason, confidence = plan
    if "Episode:" in str(reason) and confidence == "high":
        confidence = "review"
    if str(dest).startswith("Needs Review/") and str(reason).startswith("Couldn't identify"):
        return _stay(row, reason)
    if destination_ok(dest) or dest == row["relative_path"] or _same_place(row["relative_path"], dest):
        return dest, reason, confidence
    name = sanitize_segment(PurePosixPath(str(row["relative_path"])).name) or "file"
    return f"Needs Review/{name}", reason or "The suggested path was not a clean name.", "review"


def _number_words(title: str) -> str:
    """Roman numerals and digits are the same sequel number when titles are compared."""
    romans = {
        "ii": "2", "iii": "3", "iv": "4", "vi": "6", "vii": "7", "viii": "8", "ix": "9",
        "xi": "11", "xii": "12", "xiii": "13", "xiv": "14", "xv": "15", "x": "10", "v": "5",
    }
    folded = _fold_title(title)
    return " ".join(romans.get(word, word) for word in folded.split())


def _release_folder(relative: str) -> str:
    """The folder a rip shares. A file sitting in Movies itself has none."""
    parent = str(PurePosixPath(relative).parent)
    parts = [part for part in parent.split("/") if part and part != "."]
    if len(parts) <= 1:
        return ""
    return parent


def _sample_ids(files) -> set[str]:
    """Videos that are release samples, including a tiny clip beside a real movie."""
    from keeper.samples import _TINY, is_sample_file

    groups: dict[str, list] = {}
    for row in files:
        if row["media_type"] not in {"movie", "tv", "video"}:
            continue
        parent = _release_folder(row["relative_path"])
        if not parent:
            continue
        groups.setdefault(parent, []).append(row)
    smaller: set[str] = set()
    for group in groups.values():
        biggest = max(int(row["size_bytes"] or 0) for row in group)
        if biggest < _TINY:
            continue
        for row in group:
            size = int(row["size_bytes"] or 0)
            if 0 < size < biggest:
                smaller.add(row["id"])
    found = set()
    for row in files:
        if row["media_type"] not in {"movie", "tv", "video"}:
            continue
        if is_sample_file(row["relative_path"], int(row["size_bytes"] or 0), larger_sibling=row["id"] in smaller):
            found.add(row["id"])
    return found


def _drop_sample_backlog(conn, sample_ids: set[str]) -> None:
    """An approved sample is not waiting to be renamed."""
    if not sample_ids:
        return
    now = utcnow()
    for file_id in sample_ids:
        conn.execute(
            """
            UPDATE proposals SET status = 'rejected', decided_at = ?
            WHERE file_id = ? AND status IN ('pending', 'approved')
            """,
            (now, file_id),
        )


def _relative_destination(relative: str) -> bool:
    path = PurePosixPath(relative)
    return bool(path.parts) and ".." not in path.parts and not relative.startswith("/") and "\\" not in relative


def safe_filename(suggestion: str, extension: str) -> str:
    from keeper.names import caption_to_filename

    return caption_to_filename(suggestion, extension)


def _plan_version(raw: str) -> str:
    import json

    if not raw:
        return ""
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return ""
    return str(data.get("plan_version") or "") if isinstance(data, dict) else ""


def _book_resolved(meta) -> bool:
    """A catalog already settled the series, or confirmed the book is standalone."""
    if _hardcover_settled(meta) or _open_library_settled(meta):
        return True
    if getattr(meta, "catalog_no_series", False) and not (getattr(meta, "series", "") or ""):
        return True
    source = getattr(meta, "series_source", "") or ""
    return bool(source in {"hardcover", "openlibrary", "wikidata"} and meta.series and meta.series_index)


def _match_author_series(pending, client, on_progress=None) -> None:
    """When one book by an author has a catalog series, see if the others are in it."""
    if client is None or not (hasattr(client, "series_books") or hasattr(client, "author_books")):
        return
    from keeper.epub import _author_key
    from keeper.series_id import canonical_series, match_title_in_series

    groups: dict[str, list] = {}
    for _row, _reason, _confidence, meta in pending:
        if meta is None or getattr(meta, "omnibus", False):
            continue
        key = _author_key(getattr(meta, "author", ""))
        if key:
            groups.setdefault(key, []).append(meta)
    pending_groups = [metas for metas in groups.values() if not all(_book_resolved(meta) for meta in metas)]
    for index, metas in enumerate(pending_groups, start=1):
        if on_progress is not None:
            on_progress(f"Checking authors {index} of {len(pending_groups)}")
        names: list[str] = []
        for meta in metas:
            raw = getattr(meta, "hc_series", "") or ""
            cleaned = canonical_series(raw) or raw
            if cleaned and cleaned not in names:
                names.append(cleaned)
        lists = []
        for name in names:
            try:
                rows = client.series_books(name)
            except Exception:
                rows = []
            if rows:
                lists.append(rows)
        if hasattr(client, "author_books"):
            author = next((getattr(meta, "author", "") or "" for meta in metas if getattr(meta, "author", "")), "")
            if author:
                try:
                    rows = client.author_books(author)
                except Exception:
                    rows = []
                if rows:
                    lists.append(rows)
        for meta in metas:
            if getattr(meta, "hc_series", "") and getattr(meta, "hc_index", ""):
                continue
            found = None
            for rows in lists:
                found = match_title_in_series(meta.title or "", rows)
                if found is None and meta.file_title:
                    found = match_title_in_series(meta.file_title, rows)
                if found is not None:
                    break
            if found is None:
                continue
            book_title, index, series_name = found
            series_name = canonical_series(series_name) or series_name
            inner = getattr(client, "inner", client)
            catalog = "hardcover" if hasattr(client, "series_books") or hasattr(inner, "series_books") else "openlibrary"
            file_index = str(getattr(meta, "name_index", "") or getattr(meta, "opf_index", "") or "")
            if file_index and index and file_index != index:
                meta.notes.append(f"Series number: catalog says {series_name} #{index}, file says #{file_index}.")
                index = file_index
            meta.series = series_name
            meta.series_index = index
            if catalog == "hardcover":
                meta.hc_series = series_name
                meta.hc_index = index
                meta.hc_sure = file_index == "" or file_index == index
                meta.hc_title = book_title or meta.hc_title
            else:
                meta.ol_series = series_name
                meta.ol_index = index
                meta.ol_title = book_title or meta.ol_title
            meta.series_source = catalog
            label = "Hardcover" if catalog == "hardcover" else "Open Library"
            if not any(f"confirmed by {catalog}" in note for note in meta.notes):
                meta.notes.append(f"Series {series_name} {index} is confirmed by {label}.")


def _assign_plans(
    files,
    plans,
    video_dest_by_stem,
    reserved,
    by_path,
    tmdb,
    settings,
    book_client,
    book_records,
    wiki_lookup="auto",
    fresh: bool = False,
    bypass_cache: bool = False,
    on_progress=None,
    resume_path: str = "",
    series_stats: dict | None = None,
    sample_ids: set[str] | None = None,
    conn=None,
) -> None:
    from keeper.cancel import ScanCancelled, cancel_requested

    global _SHOW_YEARS
    _SHOW_YEARS = _index_show_years(files)
    bare_books: dict[str, tuple] = {}
    book_metas: dict[str, object] = {}
    pending_books: list[tuple] = []
    audio_rows: list = []
    claimants: dict[str, list[str]] = {}
    owns_wiki = wiki_lookup == "auto"
    wiki = _wiki_client(settings, fresh=bypass_cache) if owns_wiki else wiki_lookup
    hardcover = _hardcover_client(settings, fresh=bypass_cache)
    kept_copies = _kept_copies(files)
    try:
        for row in files:
            if cancel_requested():
                raise ScanCancelled("You stopped this scan.")
            if row["id"] in (sample_ids or ()):
                continue
            library_head = str(row["relative_path"]).split("/", 1)[0].casefold()
            if library_head in {"photos", "photo"} and row["media_type"] != "photo":
                continue
            if row["media_type"] == "subtitle" or _ignored_book_extra(row):
                continue
            if row["media_type"] == "document" and str(row["relative_path"]).split("/", 1)[0].casefold() in {
                "movies", "movie", "tv", "tv shows",
            }:
                continue
            if (
                not fresh
                and conn is not None
                and row["media_type"] in {"movie", "tv", "video"}
                and _locked_already(conn, row)
            ):
                plans[row["id"]] = (row["relative_path"], "", "applied")
                continue
            if on_progress is not None:
                on_progress(row["relative_path"])
            existing = by_path.get(row["relative_path"])
            if (
                not fresh
                and existing is not None
                and existing["status"] in {"approved", "applied"}
                and row["media_type"] != "book"
                and _dest_matches_file(row, existing["dest_relative_path"])
                and not (
                    row["media_type"] in {"tv", "video"}
                    and _show_folder_needs_year(row["relative_path"])
                    and existing["status"] == "applied"
                )
            ):
                plans[row["id"]] = (existing["dest_relative_path"], "", "")
            elif row["media_type"] == "book":
                try:
                    _ignored, reason, confidence, book_meta = _plan_book(row, settings, book_client, wiki, hardcover)
                except ScanCancelled:
                    raise
                except Exception:
                    reason = "This book could not be looked up, so this needs a look."
                    confidence = "review"
                    book_meta = None
                    plans[row["id"]] = (
                        f"Needs Review/{sanitize_segment(PurePosixPath(row['relative_path']).name)}",
                        reason,
                        confidence,
                    )
                    continue
                pending_books.append((row, reason, confidence, book_meta))
            elif row["media_type"] in {"music", "audiobook"}:
                audio_rows.append(row)
            else:
                try:
                    dest, reason, confidence = _plan_file(row, tmdb, _collection_parents(files))
                except ScanCancelled:
                    raise
                except Exception:
                    dest = f"Needs Review/{sanitize_segment(PurePosixPath(row['relative_path']).name)}"
                    reason = "This file could not be looked up, so this needs a look."
                    confidence = "review"
                if str(reason).startswith("Couldn't identify"):
                    plans[row["id"]] = (dest, reason, confidence)
                    continue
                parsed_now = parse_media_filename(PurePosixPath(row["relative_path"]).name)
                if (
                    parsed_now
                    and parsed_now.title
                    and isinstance(parsed_now.year, int)
                    and row["media_type"] in {"movie", "video"}
                ):
                    ext = row["extension"] or PurePosixPath(row["relative_path"]).suffix or ".mkv"
                    own = tmdb_movie_dest(official_movie_name(parsed_now.title, parsed_now.year), ext)
                    if _same_place(row["relative_path"], own) and not _review_stays(reason, confidence):
                        plans[row["id"]] = (own, reason, "applied")
                        if conn is not None:
                            remember_title(conn, row["id"], reason)
                        continue
                dest = _existing_folder_spelling(files, dest)
                dest = clamp_relative(dest, limit=1024)
                if _same_place(row["relative_path"], dest) and not _review_stays(reason, confidence):
                    plans[row["id"]] = (dest, reason, "applied")
                    if conn is not None:
                        remember_title(conn, row["id"], reason)
                    continue
                if _same_place(row["relative_path"], dest) and _review_stays(reason, confidence):
                    plans[row["id"]] = (row["relative_path"], reason, "review")
                    continue
                kept = _movie_kept(dest, row["media_type"], kept_copies)
                if kept and kept["path"] != row["relative_path"]:
                    reason = _duplicate_reason(row, kept)
                    confidence = "review"
                elif (occupancy := _dest_occupancy(settings, row["relative_path"], dest)) in {"same", "different"}:
                    from keeper.plex_apply import copy_identity

                    if confidence == "high" and copy_identity(dest):
                        plans[row["id"]] = (dest, reason, "high")
                        continue
                    reason = _duplicate_reason(row, {"path": dest, "size": 0})
                    if "needs a look" not in reason:
                        reason = f"{reason} This needs a look."
                    confidence = "review"
                else:
                    dest, note = _claim_dest(dest, row, reserved, claimants)
                    if note:
                        reason = f"{reason} {note}".strip()
                        confidence = "review"
                plans[row["id"]] = (dest, reason, confidence)
                if row["media_type"] in {"movie", "tv", "video"}:
                    video_dest_by_stem[_stem_key(row["relative_path"])] = dest
        if audio_rows:
            from keeper.audio_plan import plan_audio_libraries

            plan_audio_libraries(audio_rows, plans, settings)
    finally:
        try:
            if owns_wiki and wiki is not None:
                wiki.close()
            _match_author_series(pending_books, hardcover, on_progress)
            _match_author_series(pending_books, book_client, on_progress)
        finally:
            if hardcover is not None:
                hardcover.close()
    from keeper.epub import adopt_sibling_series, describe, keep_series_membership, settle_confidence

    live = [meta for _row, _reason, _confidence, meta in pending_books if meta is not None]
    _unify_series_folders(live)
    adopt_sibling_series(live)
    for meta in live:
        keep_series_membership(meta)
    book_files = [row for row in files if row["media_type"] == "book"]
    prior_hash = {}
    for index, row in enumerate(book_files, start=1):
        if on_progress is not None:
            on_progress(f"Checking book files {index} of {len(book_files)}: {PurePosixPath(row['relative_path']).name}")
        prior_hash[row["id"]] = _book_sha(settings, row["relative_path"])
    for row, _reason, _confidence, book_meta in pending_books:
        if book_meta is not None:
            settle_confidence(book_meta)
    from keeper.series_id import corroborate_library

    corroborate_library(live)
    from keeper.fields import apply_field_verdicts, restore_kept_series
    from keeper.series_id import series_key

    previous_years: dict[tuple[str, str], int] = {}

    def _series_order(meta) -> tuple:
        try:
            number = float(str(meta.series_index))
        except (TypeError, ValueError):
            number = 0.0
        return (str(meta.author or ""), series_key(meta.series), number)

    ordered = sorted(
        (meta for meta in live if meta.series and meta.series_index),
        key=_series_order,
    )
    for meta in ordered:
        key = (str(meta.author or "").casefold(), series_key(meta.series))
        if key in previous_years:
            meta.previous_series_year = previous_years[key]
        if isinstance(meta.year, int):
            previous_years[key] = meta.year if key not in previous_years else max(previous_years[key], meta.year)

    for row, _reason, _confidence, book_meta in pending_books:
        if book_meta is None:
            continue
        if "mtime" in row.keys():
            book_meta.file_mtime = row["mtime"]
        restore_kept_series(book_meta)
        apply_field_verdicts(book_meta)
    from keeper.series_id import flag_series_collisions

    flag_series_collisions(live)
    refreshed = []
    for row, reason, confidence, book_meta in pending_books:
        if book_meta is not None:
            reason, confidence = describe(book_meta)
        refreshed.append((row, reason, confidence, book_meta))
    pending_books = refreshed
    for row, reason, confidence, book_meta in pending_books:
        from keeper.epub import book_record, book_relative_path

        if book_meta is not None:
            restore_kept_series(book_meta)
        dest = book_relative_path(book_meta) if book_meta is not None else ""
        if book_meta is not None and not book_meta.series:
            from keeper.series_id import kept_numbered_series

            if not kept_numbered_series(book_meta)[0]:
                dest = _standalone_book_name(book_meta, row, plans, reserved, bare_books)
        dest, note = _claim_dest(clamp_relative(dest), row, reserved, claimants)
        if note and not str(dest).startswith("Books/"):
            reason = f"{reason} {note}".strip()
            confidence = "review"
        elif note:
            reason = f"{reason} {note}".strip()
        plans[row["id"]] = (dest, reason, confidence)
        if book_meta is not None:
            book_records[row["id"]] = json.dumps(book_record(book_meta))
            book_metas[row["id"]] = book_meta
    _apply_series_authors(book_metas, plans, book_records)
    _mark_book_duplicates(files, plans, book_records, settings, prior_hash)
    _demote_shared_targets(plans, claimants)
    if series_stats is not None:
        series_rows = []
        for row, _reason, _confidence, book_meta in pending_books:
            planned = plans.get(row["id"])
            if book_meta is None or planned is None:
                continue
            if str(planned[1]).startswith("Exact copy of "):
                continue
            series_rows.append((row, book_meta))
        for index, (row, book_meta) in enumerate(series_rows, start=1):
            if on_progress is not None:
                on_progress(f"Checking series tags {index} of {len(series_rows)}: {PurePosixPath(row['relative_path']).name}")
            _note_series_write(settings, row, book_meta, series_stats)


def _note_series_write(settings, row, book_meta, series_stats: dict | None) -> None:
    """Write Kobo series tags from a confident series or from the series folder."""
    if series_stats is None or book_meta is None:
        return
    from keeper.book_fix import ensure_series, series_decision

    decision = series_decision(
        row["relative_path"],
        book_meta.series or "",
        book_meta.series_index or "",
        lookup_trusted=not book_meta.needs_look,
    )
    state = decision["state"]
    if state == "standalone":
        series_stats["standalone"] = series_stats.get("standalone", 0) + 1
        return
    if state == "unsure":
        series_stats["unsure"] = series_stats.get("unsure", 0) + 1
        series_stats.setdefault("unsure_items", []).append(
            {
                "relative": row["relative_path"],
                "series": decision["series"],
                "index": decision["index"],
                "reason": decision["reason"],
            }
        )
        book_meta.notes.append(f"Series metadata unsure: {decision['reason']}.")
        return
    result = ensure_series(settings, row["relative_path"], decision["series"], decision["index"])
    if result == "skipped":
        series_stats["unsure"] = series_stats.get("unsure", 0) + 1
        series_stats.setdefault("unsure_items", []).append(
            {
                "relative": row["relative_path"],
                "series": decision["series"],
                "index": decision["index"],
                "reason": f"folder says {decision['series']}, the EPUB could not be updated",
            }
        )
        return
    series_stats[result] = series_stats.get(result, 0) + 1
    if result == "written":
        book_meta.notes.append(f"Series info written to this EPUB ({decision['series']} {decision['index']}).")


def _standalone_book_name(meta, row, plans, reserved, bare_books: dict[str, tuple]) -> str:
    """Two different standalone books with one filename each get the author's name added."""
    from keeper.epub import book_relative_path

    bare = book_relative_path(meta, with_author=False)
    key = bare.casefold()
    owner = bare_books.get(key)
    taken = owner is not None or reserved.get(key) not in {None, row["relative_path"]}
    if owner and _same_book(owner[1], meta):
        return bare
    if not taken:
        bare_books[key] = (row["relative_path"], meta, row["id"])
        return bare
    if owner and owner[0] not in {"", row["relative_path"]}:
        path, previous, plan_id = owner
        old = plans.get(plan_id)
        if old and old[0] == bare:
            authored = book_relative_path(previous, with_author=True)
            if reserved.get(key) == path:
                reserved.pop(key, None)
            reserved[authored.casefold()] = path
            plans[plan_id] = (authored, old[1], old[2])
        bare_books[key] = ("", previous, "")
    return book_relative_path(meta, with_author=True)


def _same_book(previous, meta) -> bool:
    """Same published title and author. A different author is a different book."""
    from keeper.epub import _fold, looks_junk

    if previous is None or meta is None:
        return False
    author = _fold(getattr(meta, "author", ""))
    if not author or looks_junk(getattr(meta, "author", "")):
        return False
    return author == _fold(getattr(previous, "author", "")) and _fold(getattr(meta, "title", "")) == _fold(
        getattr(previous, "title", "")
    )


def _mark_book_duplicates(files, plans, book_records: dict[str, str], settings=None, prior_hash=None) -> None:
    """The file already at the shelf path is the one to keep. A loose copy is the duplicate."""
    from keeper.epub import _fold, looks_junk

    groups: dict[tuple[str, str], list] = {}
    for row in files:
        raw = book_records.get(row["id"])
        plan = plans.get(row["id"])
        if not raw or plan is None:
            continue
        try:
            record = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if not isinstance(record, dict):
            continue
        title = _fold(str(record.get("title") or ""))
        author = _fold(str(record.get("author") or ""))
        if not title or not author or looks_junk(str(record.get("author") or "")):
            continue
        groups.setdefault((title, author), []).append((row, record))
    for members in groups.values():
        if len(members) < 2:
            continue
        dest = ""
        for row, _record in members:
            planned = plans.get(row["id"])
            if planned and planned[0].startswith("Books/"):
                dest = planned[0]
                break
        if not dest:
            continue
        known = prior_hash or {}

        def digest(row) -> str:
            current = known.get(row["id"]) or _book_sha(settings, row["relative_path"])
            if settings is None:
                return current
            backup = settings.output_root / "Book backups" / "series" / PurePosixPath(row["relative_path"]).name
            if not backup.is_file():
                return current
            from keeper.hashing import sha256_file

            saved = sha256_file(backup)
            return saved or current

        def richness(row, record) -> tuple:
            score = sum(1 for key in ("isbn", "file_series", "series", "year", "file_title", "author") if record.get(key))
            if record.get("has_cover"):
                score += 1
            return (score, int(row["size_bytes"] or 0))

        def rank(row, record) -> tuple:
            score, _size = richness(row, record)
            already = 1 if _same_place(row["relative_path"], dest) else 0
            return (score, already, int(row["size_bytes"] or 0))

        winner_row, _winner_record = max(members, key=lambda pair: rank(pair[0], pair[1]))
        winner_plan = plans.get(winner_row["id"])
        plans[winner_row["id"]] = (dest, winner_plan[1] if winner_plan else "", winner_plan[2] if winner_plan else "review")
        winner_hash = digest(winner_row)
        for row, record in members:
            if row["id"] == winner_row["id"]:
                continue
            record["duplicate_of"] = dest
            book_records[row["id"]] = json.dumps(record)
            if winner_hash and digest(row) == winner_hash:
                plans[row["id"]] = (dest, f"Exact copy of {dest}.", "high")
            else:
                plans[row["id"]] = (
                    row["relative_path"],
                    f"Possible duplicate of {dest}. Choose which copy to keep. This file differs from {dest}.",
                    "review",
                )


def _book_sha(settings, relative: str) -> str:
    if settings is None:
        return ""
    from keeper.hashing import sha256_file

    try:
        from keeper.media_path import resolve_media_path

        path = resolve_media_path(settings, relative)
    except PathSafetyError:
        return ""
    if not path.is_file():
        return ""
    return sha256_file(path)


def _ignored_book_extra(row) -> bool:
    return str(row["relative_path"]).startswith("books/") and row["media_type"] != "book"


def _book_client(settings, *, fresh: bool = False):
    if not getattr(settings, "openlibrary_enabled", True):
        return None
    from keeper.openlibrary import CachingOpenLibrary, HttpOpenLibrary

    return CachingOpenLibrary(settings.data_dir, HttpOpenLibrary(), fresh=fresh)


def _hardcover_client(settings, *, fresh: bool = False):
    from keeper.hardcover import CachingHardcover, HttpHardcover, read_token

    token = read_token(getattr(settings, "data_dir", None))
    if not token:
        return None
    return CachingHardcover(settings.data_dir, HttpHardcover(token), fresh=fresh)


def _wiki_client(settings, *, fresh: bool = False):
    if not getattr(settings, "wikidata_enabled", True):
        return None
    from keeper.wikidata import CachingWikidata, HttpWikidata

    return CachingWikidata(settings.data_dir, HttpWikidata(), fresh=fresh)


def _worth_suggesting(row, dest: str, record: str) -> bool:
    """A fresh scan only speaks up when the path or the book info would change."""
    if dest.casefold() != str(row["relative_path"]).casefold():
        return True
    if row["media_type"] in {"tv", "video"} and _show_folder_needs_year(row["relative_path"]):
        return True
    if row["media_type"] != "book" or not record:
        return False
    try:
        data = json.loads(record)
    except json.JSONDecodeError:
        return False
    if not isinstance(data, dict):
        return False
    pairs = (
        ("title", "file_title"),
        ("author", "file_author"),
        ("series", "file_series"),
    )
    for proposed, current in pairs:
        if _plain(data.get(proposed)) != _plain(data.get(current)):
            return True
    proposed_year = data.get("year")
    file_year = data.get("file_year")
    if proposed_year != file_year:
        return True
    return False


def _plain(value) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(value or "").casefold()).strip()


def _save_fresh(conn, row, dest: str, reason: str, confidence: str, record: str, household_id: str, library_id: str) -> bool:
    """Reopen a skipped or applied file only when the new result differs. Never applies it."""
    latest = conn.execute(
        """
        SELECT id, status, dest_relative_path FROM proposals
        WHERE file_id = ?
        ORDER BY created_at DESC
        LIMIT 1
        """,
        (row["id"],),
    ).fetchone()
    worth = _worth_suggesting(row, dest, record)
    if not worth:
        if latest is not None and latest["status"] in {"pending", "approved"}:
            conn.execute(
                "UPDATE proposals SET status = 'archived', decided_at = ? WHERE id = ?",
                (utcnow(), latest["id"]),
            )
        return False
    if latest is None:
        proposal_id = str(uuid.uuid4())
        conn.execute(
            """
            INSERT INTO proposals (
                id, household_id, library_id, file_id, status, dest_relative_path,
                reason, confidence, source_sha256, created_at, book_json
            ) VALUES (?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?)
            """,
            (
                proposal_id,
                household_id,
                library_id,
                row["id"],
                dest,
                reason,
                confidence,
                row["sha256"],
                utcnow(),
                record,
            ),
        )
        return True
    if latest["status"] == "pending" and latest["dest_relative_path"] == dest:
        conn.execute(
            "UPDATE proposals SET reason = ?, confidence = ?, book_json = ? WHERE id = ?",
            (reason, confidence, record, latest["id"]),
        )
        return False
    conn.execute(
        """
        UPDATE proposals
        SET status = 'pending', dest_relative_path = ?, reason = ?, confidence = ?,
            source_sha256 = ?, book_json = ?, decided_at = NULL
        WHERE id = ?
        """,
        (dest, reason, confidence, row["sha256"], record, latest["id"]),
    )
    write_audit(
        conn,
        household_id=household_id,
        library_id=library_id,
        actor="system",
        action="proposal.reopened",
        subject_type="proposal",
        subject_id=latest["id"],
        detail={"source": row["relative_path"], "dest": dest, "previous": latest["status"]},
    )
    return True


def _file_year(meta) -> int | None:
    if isinstance(getattr(meta, "file_year", None), int):
        return meta.file_year
    return None


def _year_ready(meta, year) -> bool:
    """A catalog year is settled when the file has none, or the two are within a year."""
    if not isinstance(year, int):
        return False
    file_year = _file_year(meta)
    if file_year is None:
        return True
    return abs(year - file_year) <= 1


def _hardcover_year_needs_crosscheck(meta) -> bool:
    """A Hardcover year 1–2 years off the file still needs Open Library and Wikidata."""
    hc = getattr(meta, "hc_year", None)
    if not isinstance(hc, int):
        return False
    years = []
    for value in (getattr(meta, "name_year", None), getattr(meta, "file_year", None)):
        if isinstance(value, int):
            years.append(value)
    return any(1 <= abs(hc - year) <= 2 for year in years)


def _hardcover_settled(meta) -> bool:
    """Hardcover already named the book, the year, and either the series or a standalone."""
    if not (meta.hc_title and meta.hc_author and _year_ready(meta, meta.hc_year)):
        return False
    if _hardcover_year_needs_crosscheck(meta) and not (
        isinstance(getattr(meta, "ol_year", None), int) or isinstance(getattr(meta, "wd_year", None), int)
    ):
        return False
    if meta.hc_series and meta.hc_index:
        return True
    return bool(meta.catalog_no_series and not meta.hc_series)


def _open_library_settled(meta) -> bool:
    """Open Library filled the series and index. A blank series is still unconfirmed."""
    if not (meta.ol_title and meta.ol_author and _year_ready(meta, meta.ol_year)):
        return False
    return bool(meta.ol_series and meta.ol_index)


def _plan_book(row, settings, client, wiki=None, hardcover=None) -> tuple[str, str, str]:
    from keeper.epub import BookMeta, apply_open_library, apply_wikidata, book_relative_path, describe, read_epub
    from keeper.epub import _from_filename
    from keeper.openlibrary import OpenLibraryUnreachable

    filename = PurePosixPath(row["relative_path"]).name
    source = None
    try:
        from keeper.media_path import resolve_media_path

        source = resolve_media_path(settings, row["relative_path"])
        meta = read_epub(source)
    except (OSError, PathSafetyError):
        meta = BookMeta(filename=filename, kepub=filename.lower().endswith(".kepub.epub"))
        meta.notes.append("The book could not be opened, so this uses the filename.")
        _from_filename(meta)
        meta.file_title = meta.title
        meta.parsed_title = meta.parsed_title or meta.title
    if not meta.opf_read:
        if not meta.file_author:
            meta.file_author = meta.author
        if not meta.file_series:
            meta.file_series = ""
        if meta.file_year is None:
            meta.file_year = meta.year
    if not meta.parsed_title:
        meta.parsed_title = meta.title
    from keeper.series_id import folder_clue

    folder_series, folder_index = folder_clue(row["relative_path"])
    if folder_series:
        meta.folder_series = folder_series
        meta.folder_index = folder_index
        from keeper.series_id import strip_known_series

        cleaned = strip_known_series(meta.title or "", folder_series)
        if cleaned and cleaned.casefold() != (meta.title or "").casefold():
            meta.title = cleaned
    if hardcover is not None and (meta.title or meta.author):
        from keeper.hardcover import HardcoverUnreachable

        try:
            hc_hit = hardcover.lookup(title=meta.title, author=meta.author)
        except HardcoverUnreachable:
            hc_hit = None
            meta.notes.append("Hardcover did not answer.")
        if hc_hit is not None:
            from keeper.epub import apply_hardcover

            apply_hardcover(meta, hc_hit)
    resolved = _hardcover_settled(meta)
    if resolved:
        pass
    elif client is None:
        meta.notes.append("Open Library is turned off, so this uses the file.")
    elif meta.isbn or meta.title or meta.series:
        try:
            hit = _open_library_hit(client, meta)
        except OpenLibraryUnreachable:
            meta.unreachable = True
            meta.notes.append("Open Library could not be reached, so this uses the file only.")
            hit = None
        if not meta.unreachable:
            if hit is not None and getattr(hit, "confident", False) and hit.cover_id:
                from keeper.epub import derivative_catalog_title

                if not derivative_catalog_title(hit.title or "", meta.file_title or meta.title or meta.filename):
                    meta.cover_id = hit.cover_id
            apply_open_library(meta, hit)
        resolved = _hardcover_settled(meta) or _open_library_settled(meta)
    if (not resolved or _hardcover_year_needs_crosscheck(meta)) and wiki is not None and (meta.title or meta.author) and not isinstance(getattr(meta, "wd_year", None), int):
        from keeper.wikidata import WikidataUnreachable

        try:
            wiki_hit = wiki.lookup(title=meta.title, author=meta.author)
        except WikidataUnreachable:
            meta.wiki_failed = True
            wiki_hit = None
        if wiki_hit is not None:
            apply_wikidata(meta, wiki_hit)
    from keeper.identify import match_book

    if _hardcover_settled(meta) or _open_library_settled(meta):
        match_book(meta, None, None)
    else:
        match_book(meta, client if not getattr(meta, "unreachable", False) else None, hardcover)
    from keeper.epub import mark_omnibus, settle_confidence

    mark_omnibus(meta)
    settle_confidence(meta)
    if source is not None and source.is_file():
        from keeper.epub_fix import cover_thumbnail, extract_cover

        try:
            raw = extract_cover(source)
            meta.has_cover = bool(raw and cover_thumbnail(raw))
            if raw:
                from keeper.book_fix import cover_is_junk

                meta.cover_junk = cover_is_junk(raw)
        except Exception:
            meta.has_cover = False
    reason, confidence = describe(meta)
    return book_relative_path(meta), reason, confidence, meta


def _open_library_hit(client, meta):
    """Try the cleaned title, then title-only, then the series name and number."""
    from dataclasses import replace

    from keeper.epub import clean_book_title, clean_series_index, looks_like_person
    from keeper.openlibrary import _similar, _tokens_cover

    author = meta.author if looks_like_person(meta.author) else ""
    cleaned = clean_book_title(meta.title)
    titles = []
    if cleaned:
        titles.append(cleaned)
    from keeper.identify import clue_queries

    for query in clue_queries(meta):
        if query not in titles:
            titles.append(query)
    if meta.series and meta.series_index:
        series_query = f"{meta.series} {clean_series_index(meta.series_index)}"
        if series_query not in titles:
            titles.append(series_query)
    isbn_hit = None
    if meta.isbn:
        isbn_hit = client.lookup(isbn=meta.isbn, title=cleaned, author=author)
        if isbn_hit is not None and isbn_hit.confident and (isbn_hit.series or not cleaned):
            return isbn_hit

    def agrees(hit, query_title: str, *, series_query: bool) -> bool:
        if hit is None:
            return False
        author_ok = not author or _similar(author, hit.author) >= 0.72 or _tokens_cover(author, hit.author)
        if not author_ok:
            return False
        from keeper.openlibrary import titles_fit

        if not titles_fit(cleaned or query_title, hit.title):
            return False
        if series_query:
            return True
        return hit.confident or _similar(query_title, hit.title) >= 0.72

    for title in titles[:3]:
        series_query = bool(meta.series) and title.casefold().startswith(meta.series.casefold()) and title != cleaned
        hit = client.lookup(title=title, author=author)
        if agrees(hit, title, series_query=series_query):
            if hit.confident:
                return hit
            return replace(hit, confident=True, matched_by="series" if series_query else "title")
        if author:
            bare = client.lookup(title=title, author="")
            if agrees(bare, title, series_query=series_query):
                return replace(bare, confident=True, matched_by="series" if series_query else "title")
    return isbn_hit


def _unify_series_folders(metas: list) -> None:
    """Same author and the same series core share one folder. Sub-series stay apart."""
    from keeper.epub import _author_key, _fold
    from keeper.wikidata import folder_name

    from keeper.series_id import canonical_series, series_key

    groups: dict[tuple[str, str], list] = {}
    for meta in metas:
        series = canonical_series(folder_name(getattr(meta, "series", "") or "")) or folder_name(getattr(meta, "series", "") or "")
        if series:
            meta.series = series
        stem = series_key(series) or _series_stem(series)
        author = _author_key(getattr(meta, "author", "")) or _fold(getattr(meta, "author", ""))
        if stem and author:
            groups.setdefault((author, stem), []).append(meta)
    for items in groups.values():
        names = [meta.series for meta in items if meta.series]
        if not names:
            continue
        from keeper.series_id import canonical_series, series_key

        on_disk = ""
        for meta in items:
            exact = " ".join(str(getattr(meta, "folder_series", "") or "").split())
            if exact and series_key(exact) == series_key(items[0].series):
                on_disk = exact
                break
        if on_disk:
            for meta in items:
                meta.series = on_disk
            continue
        sourced = []
        for meta in items:
            for raw in (getattr(meta, "hc_series", ""), getattr(meta, "wd_series", ""), getattr(meta, "ol_series", "")):
                if raw and series_key(raw) == series_key(items[0].series):
                    sourced.append(canonical_series(raw) or raw)
        counts: dict[str, int] = {}
        for name in sourced or names:
            counts[name] = counts.get(name, 0) + 1
        def _rank(name: str) -> tuple:
            article = 0 if name.split()[:1] and name.split()[0].casefold() in {"a", "an", "the"} else 1
            return (counts[name], article, -len(series_key(name).split()))

        best = max(counts, key=_rank)
        for meta in items:
            meta.series = best


def _series_stem(name: str) -> str:
    from keeper.epub import _fold

    words = _fold(name).split()
    while words and words[-1] in {"saga", "trilogy", "tetralogy", "duology", "series", "sequence"}:
        words.pop()
    if words and words[0] == "the":
        words = words[1:]
    return " ".join(words)


def _lowest_index(items, name: str) -> int:
    ranks = []
    for meta in items:
        if meta.series != name:
            continue
        try:
            ranks.append(float(meta.series_index or "999"))
        except ValueError:
            ranks.append(999)
    return min(ranks) if ranks else 999


def _apply_series_authors(book_metas: dict, plans, book_records: dict) -> None:
    """If most books in a series name one author, use that name for the outliers."""
    from collections import Counter

    from keeper.epub import _fold, book_record, looks_like_person

    groups: dict[str, list] = {}
    for meta in book_metas.values():
        if getattr(meta, "series", ""):
            groups.setdefault(_fold(meta.series), []).append(meta)
    for items in groups.values():
        if len(items) < 2:
            continue
        counts = Counter(_fold(meta.author) for meta in items if looks_like_person(meta.author))
        if not counts:
            continue
        winner_fold, votes = counts.most_common(1)[0]
        if votes < 2 or votes * 2 <= len(items):
            continue
        winner = next(meta.author for meta in items if _fold(meta.author) == winner_fold)
        for meta in items:
            if _fold(meta.author) == winner_fold:
                continue
            if meta.author_source == "openlibrary" and looks_like_person(meta.author):
                continue
            meta.author = winner
            meta.notes.append(f"Author set to {winner} because the other books in this series use that name.")
    for proposal_id, meta in book_metas.items():
        book_records[proposal_id] = json.dumps(book_record(meta))


def _plan_file(row, tmdb, collections: set[str] | None = None) -> tuple[str, str, str]:
    relative = row["relative_path"]
    name = PurePosixPath(relative).name
    if row["media_type"] == "photo":
        return _plan_photo(row, name)
    if row["media_type"] in {"movie", "tv", "video"}:
        return _plan_video(row, name, tmdb, collections or set())
    if row["media_type"] == "document":
        return (
            f"Documents/{sanitize_relative(relative)}",
            "Document. The folder path is kept under Documents/.",
            "high",
        )
    return (
        f"Misc/{sanitize_relative(relative)}",
        "This file is not a photo, video, or document. It is filed under Misc/ with its current path.",
        "review",
    )


def _plan_photo(row, name: str) -> tuple[str, str, str]:
    when = row["exif_datetime"] or row["mtime"]
    day = when[:10]
    year = day[:4]
    if row["exif_datetime"]:
        reason = f"Photo dated {day} from the camera data."
        confidence = "high"
    else:
        reason = f"Photo filed by the file date {day} because no camera date was found."
        confidence = "review"
    return f"Photos/{year}/{day}/{sanitize_segment(name)}", reason, confidence


def _best_parse(row, name: str):
    """Prefer the filename. A vague file uses the release folder's name instead."""
    parsed = parse_media_filename(name)
    parent = PurePosixPath(row["relative_path"]).parent.name
    if not parent or parent in {".", ".."} or parent.casefold() in _LIBRARY_ROOTS:
        return parsed
    folder = parse_media_filename(parent + ".mkv")
    file_weak = (
        parsed is None
        or parsed.kind == "video"
        or (not parsed.title and parsed.season is None and parsed.episode is None)
        or (generic_title(parsed.title) and not isinstance(parsed.year, int) and parsed.season is None)
    )
    if folder is not None and folder.title and not generic_title(folder.title) and file_weak:
        return folder
    return parsed


_COLLECTION_WORDS = {"movies", "collection", "collections", "series", "trilogy", "saga", "anthology"}


def _named_collection(name: str) -> bool:
    """A grouping folder, not a movie. 'Title (Year)' is still a movie folder."""
    text = str(name or "").strip()
    if not text or text in {".", ".."}:
        return False
    if re.search(r"\((?:19|20)\d{2}\)\s*$", text):
        return False
    tokens = {part.casefold() for part in re.split(r"[\s._\-]+", text) if part}
    return bool(tokens & _COLLECTION_WORDS)


def _collection_parents(files) -> set[str]:
    """Folders that hold a set of movies, so each file is identified on its own."""
    groups: dict[str, set[str]] = {}
    video_ext = {".mkv", ".mp4", ".avi", ".m4v", ".mov", ".wmv"}
    for row in files:
        if row["media_type"] not in {"movie", "tv", "video"}:
            continue
        ext = (row["extension"] or PurePosixPath(row["relative_path"]).suffix).lower()
        if ext not in video_ext:
            continue
        parent = str(PurePosixPath(row["relative_path"]).parent)
        groups.setdefault(parent, set()).add(PurePosixPath(row["relative_path"]).stem.casefold())
    found = set()
    for parent, stems in groups.items():
        name = PurePosixPath(parent).name
        if not name or name in {".", ".."} or name.casefold() in _LIBRARY_ROOTS:
            continue
        if _named_collection(name) or (len(stems) >= 2 and not re.search(r"\((?:19|20)\d{2}\)\s*$", name)):
            found.add(parent)
    return found


def _same_movie_title(left: str, right: str) -> bool:
    """Same movie when the only differences are Roman numerals, a colon, or 'The'."""
    if same_title(_number_words(left), _number_words(right)):
        return True
    left_words = [word for word in _number_words(left).split() if word != "the"]
    right_words = [word for word in _number_words(right).split() if word != "the"]
    return bool(left_words) and left_words == right_words


def _plan_video(row, name: str, tmdb, collections: set[str] | None = None) -> tuple[str, str, str]:
    from keeper.media_parse import _flagged_extra

    if _flagged_extra(PurePosixPath(name).stem):
        return _stay(row, "Couldn't identify this file. It looks like a sample or a trailer.")
    parent = str(PurePosixPath(row["relative_path"]).parent)
    in_collection = parent in (collections or set()) or _named_collection(PurePosixPath(parent).name)
    identity = None if in_collection else _folder_title_year(row["relative_path"])
    ext = row["extension"] or PurePosixPath(name).suffix
    if identity and _folder_kind(row["relative_path"]) != "tv":
        parsed = ParsedName(kind="movie", title=identity[0], year=identity[1])
        result = _finish_movie(row, parsed, ext, tmdb, name)
        if result[0] and result[2] == "high":
            return result
        file_parsed = parse_media_filename(name)
        if (
            file_parsed
            and file_parsed.title
            and not same_title(file_parsed.title, identity[0])
        ):
            alt = ParsedName(kind="movie", title=file_parsed.title, year=identity[1] or file_parsed.year)
            alt_result = _finish_movie(row, alt, ext, tmdb, name)
            if alt_result[0] and alt_result[2] == "high":
                return alt_result
        return result
    parsed = parse_media_filename(name) if in_collection else _best_parse(row, name)
    if _folder_kind(row["relative_path"]) == "tv" or str(row["relative_path"]).casefold().startswith(("tv/", "tv shows/")):
        parsed = _show_episode(row, name, parsed)
        if parsed is None or not parsed.title or parsed.title.casefold() in _BAD_SHOW:
            return _stay(row, "Couldn't identify this file. The show folder is not a title.")
        dest, note, confidence = _plan_tv(parsed, ext, tmdb, filename=name, relative=row["relative_path"])
        if not dest:
            return _stay(row, note or "Couldn't identify this file. The show folder is not a title.")
        return dest, note, confidence
    if parsed is None or parsed.kind == "video":
        if (
            parsed is not None
            and parsed.title
            and not generic_title(parsed.title)
            and _folder_kind(row["relative_path"]) != "tv"
        ):
            parsed = ParsedName(kind="movie", title=parsed.title, year=parsed.year)
        else:
            return _stay(row, "Couldn't identify this file. The name has no title to match.")
    if generic_title(parsed.title) and not isinstance(parsed.year, int):
        return _stay(row, "Couldn't identify this file. The title is too vague to match.")
    if parsed.kind == "tv":
        return _plan_tv(parsed, ext, tmdb)
    return _finish_movie(row, parsed, ext, tmdb, name)


def _finish_movie(row, parsed: ParsedName, ext: str, tmdb, filename: str) -> tuple[str, str, str]:
    dest, note, confidence = _plan_movie(parsed, ext, tmdb)
    if dest and confidence == "high":
        return dest, note, confidence
    for query in _prefix_queries(row["relative_path"], parsed.title) + _sequel_queries(filename):
        alt = ParsedName(kind="movie", title=query, year=None)
        alt_dest, alt_note, alt_confidence = _plan_movie(alt, ext, tmdb)
        if alt_dest and alt_confidence == "high":
            return alt_dest, alt_note, alt_confidence
    if dest:
        return dest, note, confidence
    return _stay(row, note or "Couldn't identify this file. No strict TMDB title matched.")


def _plan_movie(parsed: ParsedName, ext: str, tmdb) -> tuple[str, str, str]:
    title, year, note, confidence = _match_title(parsed, tmdb, kind="movie")
    if note.startswith("Couldn't identify"):
        return "", note, "review"
    if not same_title(title, parsed.title):
        title = parsed.title
        year = parsed.year
        note = "Movie parsed from the filename. A different TMDB title was not used."
        confidence = "review"
    title = plex_safe_title(title)
    folder = f"{title} ({year})" if year else title
    filename = f"{folder}{ext}"
    from keeper.names import fit_component

    dest = f"Movies/{fit_component(folder)}/{fit_component(filename)}"
    return dest, note, confidence


_BAD_SHOW = {"season", "seasons", "specials", "absolute", "extras", "extra", "subs", "subtitles"}
_EPISODE_SPAN = re.compile(
    r"(?i)s\d{1,2}[\s._-]*e\d{1,3}(?:[\s._-]*e\d{1,3})?"
)
_SEASON_FOLDER = re.compile(r"(?i)^season\s*0*(\d{1,2})\b")
_SOURCE_TAG = re.compile(
    r"(?i)^(1080p|720p|2160p|480p|bluray|blu-ray|bdrip|brrip|hdrip|webrip|web-dl|webdl|"
    r"dvdrip|hdtv|x264|x265|h264|h265|xvid|divx|ac3|eac3|aac|dts|flac|hevc|10bit|remux|proper|repack)$"
)


def _release_span(tokens: list[str], index: int) -> int:
    """How many tokens a codec, resolution, or audio tag uses. 'Web' alone is a title word."""
    token = tokens[index].casefold().replace(".", "")
    nxt = [part.casefold().replace(".", "") for part in tokens[index + 1 : index + 3]]
    if token == "web" and nxt and nxt[0] in {"dl", "rip"}:
        return 2
    if token in {"dd", "ddp", "aac", "ac3"} and len(nxt) >= 2 and nxt[0].isdigit() and nxt[1].isdigit():
        return 3
    if token in {"dd", "ddp"} and nxt and nxt[0].isdigit():
        return 2
    if re.fullmatch(r"(?:dd|ddp|aac|ac3)\d", token) and nxt and nxt[0].isdigit():
        return 2
    if re.fullmatch(r"(?:dd|ddp|aac|ac3)\d{2}", token):
        return 1
    if _SOURCE_TAG.match(tokens[index]):
        return 1
    return 0


def clean_show_query(name: str) -> tuple[str, int | None, str]:
    """Show title, first year, and a US/UK tag taken off a dirty folder name."""
    from keeper.media_parse import _BRACKET_PREFIX, _SITE_PREFIX

    text = _SITE_PREFIX.sub("", str(name or "").strip())
    text = _BRACKET_PREFIX.sub("", text)
    text = re.sub(r"(?i)[._\s-]*seasons?[._\s-]+\d+[._\s-]*[-–][._\s-]*\d+", " ", text)
    text = re.sub(r"(?i)[._\s-]*(?:complete|collection)\b", " ", text)
    text = re.sub(r"(?i)[._\s-]+by[._\s-]+[A-Za-z0-9].*$", " ", text)
    years = [int(item) for item in re.findall(r"(?:19|20)\d{2}", text)]
    title, parsed_year = _clean_show_folder(text or name)
    title = re.sub(r"\(?\s*(?:19|20)\d{2}\s*\)?", " ", title)
    title = " ".join(title.split()).strip(" -")
    country = ""
    tagged = re.search(r"(?i)(?:^|[\s._-])(?P<code>USA|US|UK)\s*$", title)
    if tagged and tagged.start() > 0:
        country = "GB" if tagged.group("code").upper() == "UK" else "US"
        title = title[: tagged.start()].strip(" -")
    return title, (min(years) if years else parsed_year), country


def years_in_label(name: str) -> list[int]:
    """Every year written on a folder or file name, in the order they appear."""
    return [int(item) for item in re.findall(r"(?:19|20)\d{2}", name or "")]


def year_matches_premiere(file_year, catalog_year, hinted_years: list[int] | None = None) -> bool:
    """A range folder matches when the catalog premiere is the earlier year."""
    if not isinstance(catalog_year, int):
        return False
    years = [int(item) for item in (hinted_years or []) if isinstance(item, int)]
    if file_year is None:
        return True
    try:
        file_year = int(file_year)
    except (TypeError, ValueError):
        return False
    if len(years) >= 2 and catalog_year == min(years) and file_year in years:
        return True
    try:
        return abs(int(file_year) - catalog_year) <= 1
    except (TypeError, ValueError):
        return False


def _clean_show_folder(name: str) -> tuple[str, int | None]:
    """Release-folder words for a show, without Complete Collection, codecs, or the group."""
    from keeper.media_parse import _BRACKET_PREFIX, _GROUP_SUFFIX, _NOISE, _SITE_PREFIX

    text = _SITE_PREFIX.sub("", name)
    text = _BRACKET_PREFIX.sub("", text)
    text = re.sub(
        r"-([A-Za-z][A-Za-z0-9]{1,20})$",
        lambda match: " " + match.group(1)
        if any(char.islower() for char in match.group(1)) and any(char.isupper() for char in match.group(1))
        else match.group(0),
        text,
    )
    text = _GROUP_SUFFIX.sub("", text)
    text = re.sub(r"(?i)[._\s-]*s\d{1,2}(?:e\d{1,3})?.*", "", text).strip(" .-_")
    parts = [part for part in re.split(r"[._]+", text) if part]
    junk = {"complete", "collection", "internal", "proper", "repack"}

    def sourceish(part: str) -> bool:
        return bool(_SOURCE_TAG.match(part)) or bool(_NOISE.search(part))

    kept: list[str] = []
    for index, part in enumerate(parts):
        if part.casefold() in junk or sourceish(part):
            continue
        nxt = parts[index + 1] if index + 1 < len(parts) else ""
        if len(kept) >= 2 and nxt and sourceish(nxt) and part.casefold() not in {"and", "the", "of", "a", "an"}:
            continue
        kept.append(part)
    title = " ".join(kept).strip()
    parsed = parse_media_filename((title or name) + ".mkv")
    if parsed is None or not parsed.title:
        return name, None
    return parsed.title, parsed.year


def _show_groups(files) -> list[dict]:
    """One bucket per show. Episodes in that show share one TMDB show lookup and one lookup per season."""
    groups: dict[tuple, dict] = {}
    for row in files:
        if row["media_type"] not in {"tv", "video", "movie"}:
            continue
        folded = str(row["relative_path"]).casefold()
        if not folded.startswith(("tv/", "tv shows/")) and _folder_kind(row["relative_path"]) != "tv":
            continue
        name = PurePosixPath(row["relative_path"]).name
        parsed = parse_media_filename(name)
        show, year, in_folder, country = _show_from_path(row["relative_path"])
        if not in_folder:
            if parsed is None or parsed.kind != "tv" or not parsed.title:
                continue
            show, year, country = clean_show_query(parsed.title)
        if not show or show.casefold() in _BAD_SHOW:
            continue
        season = parsed.season if parsed is not None and parsed.season is not None else _season_folder_number(row["relative_path"])
        key = (show.casefold(), year if isinstance(year, int) else None, country)
        bucket = groups.setdefault(
            key,
            {
                "title": show,
                "year": year if isinstance(year, int) else None,
                "country": country,
                "seasons": set(),
                "episodes": 0,
            },
        )
        bucket["episodes"] += 1
        if isinstance(season, int):
            bucket["seasons"].add(season)
        hint_season, hint_year = _folder_hint(row["relative_path"])
        if isinstance(hint_season, int):
            bucket["max_season"] = max(int(bucket.get("max_season") or 0), hint_season)
        if isinstance(hint_year, int) and bucket.get("sibling_year") is None:
            bucket["sibling_year"] = hint_year
    return list(groups.values())


def warm_show_lookups(files, tmdb, progress=None) -> None:
    """Look up each show once, then each season once. Later episodes reuse the cache.

    Lookups stay on this thread. The TMDB cache uses one sqlite connection, and
    a second thread writing that connection makes the scan fail at random.
    """
    from keeper.cancel import ScanCancelled, cancel_requested

    groups = _show_groups(files)
    if tmdb is None or not groups:
        return
    total = len(groups)
    checked = 0
    episodes = 0
    matches = []
    for group in groups:
        if cancel_requested():
            raise ScanCancelled("You stopped this scan.")
        match = None
        try:
            if hasattr(tmdb, "search_tv"):
                positive = [item for item in group["seasons"] if isinstance(item, int) and item > 0]
                hint = max(positive) if positive else None
                try:
                    match = tmdb.search_tv(
                        group["title"],
                        group["year"],
                        group.get("country") or "",
                        hint,
                        group.get("max_season") or None,
                        group.get("sibling_year"),
                    )
                except TypeError:
                    match = tmdb.search_tv(group["title"], group["year"])
        except ScanCancelled:
            raise
        except Exception as exc:
            group = {**group, "title": group.get("title") or "a show", "error": str(exc)}
            match = None
        matches.append((group, match))
        checked += 1
        episodes += group["episodes"]
        if progress is not None:
            progress(f"Checking {checked} of {total} shows ({episodes} episodes)")
    if not hasattr(tmdb, "season_episodes"):
        return
    for group, match in matches:
        show_id = getattr(match, "tmdb_id", None) if match is not None else None
        if not show_id:
            continue
        for season in sorted(group["seasons"]):
            try:
                tmdb.season_episodes(int(show_id), int(season))
            except Exception:
                continue


def _show_episode(row, name: str, parsed: ParsedName | None) -> ParsedName | None:
    """The series is the folder under TV. The filename supplies SxxEyy and, if needed, the episode title."""
    show, year, in_folder, _country = _show_from_path(row["relative_path"])
    file_parsed = parsed if parsed is not None else parse_media_filename(name)
    if not in_folder:
        return file_parsed
    if not show or show.casefold() in _BAD_SHOW:
        return None
    known = _SHOW_YEARS.get(_show_key(show))
    if not isinstance(year, int) and known is not None:
        year, show = known
    season = file_parsed.season if file_parsed is not None and file_parsed.season is not None else None
    if season is None:
        season = _season_folder_number(row["relative_path"])
    episode = file_parsed.episode if file_parsed is not None else None
    if episode is None:
        numbered = _NUMBERED.get(row["relative_path"])
        if numbered is not None:
            episode = numbered
            if season is None:
                season = 0
    if season is None and episode is not None:
        season = parent_season(row["relative_path"])
    episode_end = file_parsed.episode_end if file_parsed is not None else None
    final = bool(file_parsed and file_parsed.final_season) or _folder_is_final(row["relative_path"])
    if _folder_is_extras(row["relative_path"]) or (file_parsed is not None and file_parsed.season == 0):
        season = 0
    absolute = bool(file_parsed and file_parsed.absolute and season is None and not final)
    if season is not None:
        absolute = False
        final = False
    return ParsedName(
        kind="tv",
        title=show,
        year=year if isinstance(year, int) else (file_parsed.year if file_parsed else None),
        season=season,
        episode=episode,
        episode_end=episode_end,
        absolute=absolute,
        final_season=final,
        part=(file_parsed.part if file_parsed is not None else ""),
    )


def _show_from_path(relative: str) -> tuple[str, int | None, bool, str]:
    """The series folder under the TV root. A file sitting in the root has no folder show."""
    inside = [part for part in library_inside(relative).split("/") if part]
    if len(inside) < 2:
        return "", None, False, ""
    title, year, country = clean_show_query(inside[0])
    bare = _without_season_phrase(title)
    if bare:
        title = bare
    return title, year, True, country


def parent_season(relative: str) -> int | None:
    """Season N written on the file's parent folder, including 'Show Season 3'."""
    from keeper.media_parse import season_words

    parent = PurePosixPath(str(relative or "")).parent.name
    if not parent or parent.casefold() in {"absolute", "extras", "extra", "specials", "tv", "tv shows", "."}:
        return None
    number, _final = season_words(parent)
    if isinstance(number, int):
        return number
    match = _SEASON_FOLDER.match(parent.strip())
    return int(match.group(1)) if match else None


def _without_season_phrase(name: str) -> str:
    text = re.sub(r"(?i)\b\d{1,2}(?:st|nd|rd|th)[\s._-]*season\b", " ", name or "")
    text = re.sub(r"(?i)\bseason[\s._-]*0*\d{1,2}\b", " ", text)
    return " ".join(text.split()).strip(" -")


_SHOW_YEARS: dict[str, tuple[int, str]] = {}
_SHOW_HINTS: dict[str, dict] = {}
_NUMBERED: dict[str, int] = {}


def _folder_hint(relative: str) -> tuple[int | None, int | None]:
    """Highest season in this show folder, and a year written on a sibling folder."""
    inside = [part for part in library_inside(relative).split("/") if part]
    if not inside:
        return None, None
    info = _SHOW_HINTS.get(inside[0].casefold()) or {}
    season = info.get("max_season")
    sibling = info.get("sibling_year")
    return (season if isinstance(season, int) and season > 0 else None, sibling if isinstance(sibling, int) else None)


def _index_show_hints(files) -> dict[str, dict]:
    """One hint per show folder: its highest season, and a sibling folder's year."""
    folders: dict[str, dict] = {}
    for row in files:
        folded = str(row["relative_path"]).casefold()
        if row["media_type"] not in {"tv", "video"} and not folded.startswith(("tv/", "tv shows/")):
            continue
        if not folded.startswith(("tv/", "tv shows/")) and _folder_kind(row["relative_path"]) != "tv":
            continue
        show, year, in_folder, _country = _show_from_path(row["relative_path"])
        if not in_folder or not show:
            continue
        inside = [part for part in library_inside(row["relative_path"]).split("/") if part]
        folder = inside[0]
        bucket = folders.setdefault(folder, {"title": show, "year": year if isinstance(year, int) else None, "max_season": 0})
        parsed = parse_media_filename(PurePosixPath(row["relative_path"]).name)
        season = parsed.season if parsed is not None and parsed.season is not None else None
        if season is None:
            season = _season_folder_number(row["relative_path"]) or parent_season(row["relative_path"])
        if isinstance(season, int) and season > bucket["max_season"]:
            bucket["max_season"] = season
    by_title: dict[str, list[tuple[str, dict]]] = {}
    for folder, info in folders.items():
        by_title.setdefault(info["title"].casefold(), []).append((folder, info))
    hints: dict[str, dict] = {}
    for folder, info in folders.items():
        sibling_years = []
        for other, other_info in by_title.get(info["title"].casefold(), []):
            if other != folder and isinstance(other_info["year"], int):
                sibling_years.append(other_info["year"])
        unique = sorted(set(sibling_years))
        hints[folder.casefold()] = {
            "max_season": info["max_season"] or None,
            "sibling_year": unique[0] if len(unique) == 1 else None,
            "title": info["title"],
        }
    return hints


def _split_numbered_stem(filename: str) -> tuple[str | None, int | None]:
    stem = PurePosixPath(filename).stem
    match = re.match(r"(?i)^(?P<body>.+?)[\s._-]*(?P<n>\d{1,2})$", stem)
    if match is None:
        return None, None
    if re.fullmatch(r"(?:19|20)\d{2}", match.group("n")):
        return None, None
    body = match.group("body").strip(" .-_")
    number = int(match.group("n"))
    if not body or number < 1:
        return None, None
    return body, number


def _index_numbered_episodes(files) -> dict[str, int]:
    """Stem1, Stem2, Stem3 in one folder are episodes, not one shared filename."""
    groups: dict[tuple[str, str], list[tuple[int, str]]] = {}
    for row in files:
        if row["media_type"] not in {"tv", "video", "movie"}:
            continue
        name = PurePosixPath(row["relative_path"]).name
        parsed = parse_media_filename(name)
        if parsed is not None and parsed.episode is not None:
            continue
        body, number = _split_numbered_stem(name)
        if body is None or number is None:
            continue
        parent = str(PurePosixPath(row["relative_path"]).parent).casefold()
        groups.setdefault((parent, body.casefold()), []).append((number, row["relative_path"]))
    found: dict[str, int] = {}
    for items in groups.values():
        numbers = [number for number, _path in items]
        if len(items) < 2 or len(set(numbers)) != len(numbers):
            continue
        ordered = sorted(numbers)
        if ordered[0] < 1 or ordered[-1] > 99:
            continue
        if ordered != list(range(ordered[0], ordered[0] + len(ordered))):
            continue
        for number, path in items:
            found[path] = number
    return found


def _show_key(name: str) -> str:
    text = re.sub(r"\s*\((?:19|20)\d{2}\)\s*$", "", name or "")
    return re.sub(r"\s+", " ", text).strip().casefold()


def _index_show_years(files) -> dict[str, tuple[int, str]]:
    """A year written on one copy of a show applies to the other spellings."""
    found: dict[str, tuple[int, str]] = {}
    for row in files:
        folded = str(row["relative_path"]).casefold()
        if not folded.startswith(("tv/", "tv shows/")) and _folder_kind(row["relative_path"]) != "tv":
            continue
        show, year, in_folder, _country = _show_from_path(row["relative_path"])
        if not in_folder or not show or not isinstance(year, int):
            continue
        found.setdefault(_show_key(show), (year, show))
    return found


def _season_folder_number(relative: str) -> int | None:
    from keeper.media_parse import season_words

    inside = [part for part in library_inside(relative).split("/") if part]
    if len(inside) < 3:
        return None
    for part in inside[1:-1]:
        if part.casefold() in {"extras", "extra", "specials"}:
            continue
        number, _final = season_words(part)
        if isinstance(number, int):
            return number
        match = _SEASON_FOLDER.match(part.strip())
        if match:
            return int(match.group(1))
    return None


def _folder_is_final(relative: str) -> bool:
    from keeper.media_parse import season_words

    inside = [part for part in library_inside(relative).split("/") if part]
    return any(season_words(part)[1] for part in inside[1:-1])


def _folder_is_extras(relative: str) -> bool:
    inside = [part for part in library_inside(relative).split("/") if part]
    return any(part.casefold() in {"extras", "extra", "specials"} for part in inside[1:-1])


def _release_tag(token: str) -> bool:
    """A codec, source, or single-word site tag. The word Web alone is a title word."""
    raw = token.strip("[](){}.,")
    if not raw or raw.casefold() == "web":
        return False
    if _SOURCE_TAG.match(raw):
        return True
    from keeper.media_parse import _NOISE

    found = _NOISE.search(raw)
    if found and found.group(0).casefold() == raw.casefold():
        return True
    if raw.casefold() in {"complete", "collection", "pack"}:
        return True
    if raw.casefold() in {"a", "an", "the", "of", "and", "part"}:
        return False
    if re.fullmatch(r"[A-Za-z0-9]{2,12}", raw) and (any(ch.isdigit() for ch in raw) or raw.isupper()):
        return True
    return False


def _pack_only(text: str) -> bool:
    """True when every word is season, pack, or release metadata."""
    tokens = [token.strip(".,") for token in (text or "").split() if token.strip(".,")]
    index = 0
    if not tokens:
        return True
    while index < len(tokens):
        token = tokens[index]
        folded = token.casefold()
        if folded in {"season", "seasons"}:
            index += 1
            if index < len(tokens) and re.fullmatch(r"\d{1,2}", tokens[index]):
                index += 1
                if index < len(tokens) and tokens[index] in {"-", "–"}:
                    index += 1
                if index < len(tokens) and re.fullmatch(r"\d{1,2}", tokens[index]):
                    index += 1
            elif index < len(tokens) and re.fullmatch(r"\d{1,2}\s*[-–]\s*\d{1,2}", tokens[index]):
                index += 1
            continue
        if folded == "by" and index + 1 < len(tokens):
            index += 2
            continue
        if folded in {"complete", "collection", "pack", "proper", "repack"}:
            index += 1
            continue
        if _release_tag(token) or _SOURCE_TAG.match(token):
            index += 1
            continue
        if re.fullmatch(r"\d{1,2}(?:[-–]\d{1,2})?", token):
            index += 1
            continue
        return False
    return True


def _after_show(text: str, show_title: str) -> str | None:
    """The words after a leading show name. None when the text does not start with it."""
    words = (text or "").split()
    show = (show_title or "").split()
    if not show or len(words) < len(show):
        return None
    if [word.casefold() for word in words[: len(show)]] != [word.casefold() for word in show]:
        return None
    return " ".join(words[len(show) :])


def _left_is_show_pack(text: str, show_title: str) -> bool:
    """The left side is the show plus season or release metadata, not an episode title."""
    if same_title(text, show_title):
        return True
    rest = _after_show(text, show_title)
    return rest is not None and _pack_only(rest)


def _punct_spaced(text: str) -> str:
    """Hyphens and other punctuation become spaces before a show-name comparison."""
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(char for char in text if not unicodedata.combining(char))
    text = re.sub(r"[^0-9A-Za-z]+", " ", text)
    return " ".join(text.split())


def _right_repeats_show(text: str, show_title: str) -> bool:
    """The right side is the show name, or one site tag plus that show name."""
    flat = _punct_spaced(text)
    show = _punct_spaced(show_title)
    if not flat or not show:
        return False
    if same_title(flat, show):
        return True
    words = [word for word in flat.split() if not _release_tag(word)]
    cleaned = " ".join(words)
    if same_title(cleaned, show):
        return True
    if len(words) >= 2 and re.fullmatch(r"[A-Za-z0-9]+", words[0]):
        return same_title(" ".join(words[1:]), show)
    return False


def _filename_episode_title(filename: str, show_title: str, in_show_folder: bool) -> str:
    """Text in the filename that is the episode, not the show."""
    stem = PurePosixPath(filename).stem
    match = _EPISODE_SPAN.search(stem)
    special = re.search(r"(?i)(?:^|[\s._-])special[\s._-]*\d{1,3}(?P<after>.*)$", stem)
    if match is None and special is None:
        return ""

    def words(text: str) -> str:
        text = text.replace("_", " ")
        text = re.sub(r"(?<=\w)\.(?=\w)", " ", text)
        text = text.lstrip(" .-_")
        if text.startswith("(") and text.count("(") > text.count(")"):
            text = text[1:].lstrip()
        if text.startswith("[") and text.count("[") > text.count("]"):
            text = text[1:].lstrip()
        text = re.sub(r"(?i)-(?!\d)\s*[a-z0-9]{2,}$", "", text)
        raw = [token for token in re.split(r"\s+", text.strip(" .-_")) if token]
        kept = []
        seen_title = False
        index = 0
        while index < len(raw):
            span = _release_span(raw, index)
            if span and seen_title:
                break
            token = raw[index]
            if span or _SOURCE_TAG.match(token):
                index += span or 1
                continue
            kept.append(token)
            if token.casefold() not in {"a", "an", "the", "of", "and"}:
                seen_title = True
            index += 1
        return " ".join(kept)

    if match is None:
        return words(special.group("after"))
    raw_right = stem[match.end() :]
    right = words(raw_right)
    left = words(stem[: match.start()])
    left = re.sub(r"(?i)^www\s+\S+\s+com\s*-?\s*", "", left)
    left = re.sub(r"(?i)\b(?:19|20)\d{2}\b", "", left).strip(" -")
    if _right_repeats_show(raw_right, show_title):
        right = ""
    elif right and not _right_repeats_show(right, show_title):
        return right
    if in_show_folder and left and not _left_is_show_pack(left, show_title):
        return left
    return ""


def _episode_heading(tmdb, tmdb_id: int | None, season: int, episode: int, episode_end: int | None, fallback: str, show_title: str = "") -> str:
    """TMDB title for the episode, or the title written in the filename."""
    found: dict[int, str] = {}
    if tmdb is not None and tmdb_id and hasattr(tmdb, "season_episodes"):
        try:
            raw = tmdb.season_episodes(int(tmdb_id), int(season)) or {}
        except (TmdbAuthError, TmdbUnreachable, httpx.HTTPError, TypeError, ValueError):
            raw = {}
        for key, value in raw.items():
            try:
                found[int(key)] = str(value or "").strip()
            except (TypeError, ValueError):
                continue

    def one(number: int) -> str:
        name = found.get(number, "")
        if not name or name.casefold() in {"episode", f"episode {number}"}:
            return ""
        return plex_safe_title(name)

    from keeper.fields import resolve_episode

    fallback_title = plex_safe_title(fallback) if fallback else ""
    resolved, problem = resolve_episode(episode, fallback_title, found, show_title=show_title)
    chosen = resolved or episode
    if int(season) == 0 and fallback_title:
        if not problem:
            return one(int(chosen)) or fallback_title, int(chosen), ""
        return fallback_title, int(episode), problem
    return one(chosen) or fallback_title, chosen, problem


def _tmdb_show_id(note: str) -> int | None:
    match = re.search(r"TMDB id (\d+)", note or "")
    if not match:
        return None
    return int(match.group(1))


def _review_stays(reason: str, confidence: str) -> bool:
    """A yearless show folder stays visible even when the planned path matches the file."""
    return confidence == "review" and "has no year" in str(reason or "").casefold()


def _identical_path(source: str, dest: str) -> bool:
    """True when the only difference is letter case. A hyphen changed to a space is still a rename."""
    def norm(value: str) -> str:
        return str(value or "").replace("\\", "/").casefold().strip("/")

    return bool(norm(source)) and norm(source) == norm(dest)


def _show_folder_needs_year(relative: str) -> bool:
    """True when the show folder itself has no (Year)."""
    inside = [part for part in library_inside(relative).split("/") if part]
    if len(inside) < 2:
        return False
    return re.search(r"\((?:19|20)\d{2}\)$", inside[0]) is None


def _book_file_change(raw: str) -> bool:
    """A same-path book card is only for a cover or series change, not a no-op rename."""
    if not raw:
        return False
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return False
    if not isinstance(data, dict):
        return False
    if data.get("replace_cover") or data.get("cover_choice") == "replace":
        return True
    series = " ".join(str(data.get("series") or "").split())
    filed = " ".join(str(data.get("file_series") or "").split())
    return bool(series) and series.casefold() != filed.casefold()


def _already_plex_episode(relative: str, show: str, year: int | None, season: int, episode: int, episode_end: int | None) -> bool:
    """True when the file is already Show (Year)/Season NN/Show (Year) - SxxEyy, title or not."""
    inside = [part for part in library_inside(relative).split("/") if part]
    if len(inside) < 3:
        return False
    show_folder, season_folder, filename = inside[0], inside[1], inside[-1]
    bare = re.sub(r" \((?:19|20)\d{2}\)$", "", show_folder).strip()
    if not same_title(bare, show):
        return False
    if isinstance(year, int) and f"({year})" not in show_folder:
        return False
    season_match = _SEASON_FOLDER.match(season_folder.strip())
    if season_match is None or int(season_match.group(1)) != season:
        return False
    label = f"S{season:02d}E{episode:02d}"
    if episode_end and episode_end != episode:
        label += f"-E{episode_end:02d}"
    expected = f"{show_folder} - {label}"
    stem = PurePosixPath(filename).stem
    return stem == expected or stem.startswith(expected + " - ")


def _show_folders(relative: str) -> list[str]:
    """Ancestor folders, with a repeated show folder counted once."""
    inside = [part for part in library_inside(relative).split("/") if part]
    folders = inside[:-1]
    deduped = []
    for part in folders:
        if deduped and same_title(_punct_spaced(deduped[-1]), _punct_spaced(part)):
            continue
        deduped.append(part)
    return deduped


def _subfolder_part(relative: str) -> tuple[str, str, int] | None:
    """Show, subfolder, and trailing part number for Show/.../Subfolder/Subfolder N."""
    inside = [part for part in library_inside(relative).split("/") if part]
    if len(inside) < 3:
        return None
    filename = inside[-1]
    if _EPISODE_SPAN.search(filename):
        return None
    body, number = _split_numbered_stem(filename)
    if body is None or number is None:
        return None
    folders = _show_folders(relative)
    if len(folders) < 2:
        return None
    parent = folders[-1]
    if not same_title(_punct_spaced(body), _punct_spaced(parent)):
        return None
    return folders[0], parent, number


def _article_same_show(left: str, right: str) -> bool:
    """Leading The, A, and An do not make a different show."""
    def bare(text: str) -> tuple[str, ...]:
        words = token_sequence(text)
        if words and words[0] in {"the", "a", "an"}:
            words = words[1:]
        return words

    a, b = bare(left), bare(right)
    return bool(a) and a == b


def _show_query_variants(name: str) -> list[str]:
    text = " ".join((name or "").split())
    if not text:
        return []
    found = [text]
    words = text.split()
    if words[0].casefold() in {"the", "a", "an"} and len(words) > 1:
        bare = " ".join(words[1:])
        if bare not in found:
            found.append(bare)
    else:
        for article in ("The", "A", "An"):
            titled = f"{article} {text}"
            if titled not in found:
                found.append(titled)
    return found


def _tv_candidates(tmdb, query: str) -> list:
    if tmdb is None or not hasattr(tmdb, "search_list"):
        return []
    try:
        listed = tmdb.search_list("tv", query) or []
    except (TmdbAuthError, TmdbUnreachable, httpx.HTTPError, TypeError, ValueError):
        return []
    return [
        item
        for item in listed
        if same_title(query, getattr(item, "title", "") or "")
        or same_title(query, getattr(item, "original_title", "") or "")
        or _article_same_show(query, getattr(item, "title", "") or "")
    ]


def _match_from_show(query: str, match) -> tuple[str, int | None, str, str] | None:
    show_id = getattr(match, "tmdb_id", None)
    title = getattr(match, "title", "") or ""
    if not show_id or not title:
        return None
    if not (same_title(query, title) or _article_same_show(query, title) or same_title(query, getattr(match, "original_title", "") or "")):
        return None
    year = match.year if isinstance(getattr(match, "year", None), int) else None
    shown = title if same_title(query, title) or _article_same_show(query, title) else query
    note = f"TV matched on TMDB as {shown}. TMDB id {int(show_id)}."
    return shown, year, note, "high"


def _recover_parent_show(tmdb, relative: str, title: str, year, note: str, confidence: str):
    """A nested show folder still resolves the parent show, even with no sibling files."""
    if tmdb is None or "TMDB id" in (note or ""):
        return title, year, note, confidence
    found = _subfolder_part(relative)
    if found is None:
        return title, year, note, confidence
    show_name, subfolder, number = found
    ancestors = [part for part in _show_folders(relative) if not same_title(_punct_spaced(part), _punct_spaced(subfolder))]
    queries: list[str] = []
    for part in ancestors or [show_name]:
        for variant in _show_query_variants(part):
            if variant not in queries:
                queries.append(variant)
    for query in queries:
        alt = ParsedName(kind="tv", title=query, year=None, season=0, episode=number)
        alt_title, alt_year, alt_note, alt_confidence = _match_title(alt, tmdb, kind="tv")
        if "TMDB id" in (alt_note or "") and (
            same_title(alt_title, query) or _article_same_show(alt_title, show_name) or same_title(alt_title, show_name)
        ):
            return alt_title, alt_year, alt_note, alt_confidence
        for item in _tv_candidates(tmdb, query):
            show_id = getattr(item, "tmdb_id", None)
            if not show_id:
                continue
            for season in (0, 1):
                episodes = _load_season(tmdb, int(show_id), season)
                if number not in episodes:
                    continue
                packed = _match_from_show(query, item)
                if packed is not None:
                    return packed
    return title, year, note, confidence


def _plan_subfolder_part(parsed, ext, tmdb, relative, title, year, note, confidence):
    """A numbered file in a show subfolder can be a special or a miniseries episode."""
    found = _subfolder_part(relative)
    if found is None or tmdb is None:
        return None
    show_name, subfolder, number = found
    attempts = []
    if "TMDB id" in (note or "") and (
        same_title(title, show_name) or same_title(title, subfolder) or _article_same_show(title, show_name)
    ):
        attempts.append((title, year, note, confidence))
    ancestors = [part for part in _show_folders(relative) if not same_title(_punct_spaced(part), _punct_spaced(subfolder))]
    queries: list[str] = []
    for part in ancestors:
        for variant in _show_query_variants(part):
            if variant not in queries:
                queries.append(variant)
    for extra in (f"{show_name}: {subfolder}", subfolder):
        if extra not in queries:
            queries.append(extra)
    for query in queries:
        if any(same_title(query, item[0]) for item in attempts):
            continue
        alt = ParsedName(kind="tv", title=query, year=parsed.year, season=None, episode=number)
        alt_title, alt_year, alt_note, alt_confidence = _match_title(alt, tmdb, kind="tv")
        if "TMDB id" not in (alt_note or ""):
            continue
        if not (
            same_title(alt_title, query)
            or same_title(alt_title, show_name)
            or same_title(alt_title, subfolder)
            or _article_same_show(alt_title, show_name)
            or _article_same_show(alt_title, query)
        ):
            continue
        attempts.append((alt_title, alt_year, alt_note, alt_confidence))
        continue
    if not attempts:
        for query in queries:
            for item in _tv_candidates(tmdb, query):
                packed = _match_from_show(query, item)
                if packed is None:
                    continue
                show_id = _tmdb_show_id(packed[2])
                if any(number in _load_season(tmdb, show_id, season) for season in (0, 1)):
                    attempts.append(packed)
                    break
    for alt_title, alt_year, alt_note, _alt_confidence in attempts:
        show_id = _tmdb_show_id(alt_note)
        for season in (0, 1):
            episodes = _load_season(tmdb, show_id, season)
            if number not in episodes:
                continue
            show_title = f"{alt_title} ({alt_year})" if isinstance(alt_year, int) else alt_title
            show = sanitize_segment(show_title)
            label = f"S{season:02d}E{number:02d}"
            heading = plex_safe_title(episodes.get(number) or "")
            leaf = f"{show_title} - {label}"
            if heading:
                leaf = f"{leaf} - {heading}"
            named = episode_filename(show_title, label, heading, ext)
            dest = f"TV Shows/{show}/Season {season:02d}/{named}"
            return dest, f"{alt_note} Matched by episode title.", "high"
    return None


def _plan_tv(parsed: ParsedName, ext: str, tmdb, *, filename: str = "", relative: str = "") -> tuple[str, str, str]:
    _folder, _folder_year, in_show, country = _show_from_path(relative) if relative else ("", None, False, "")
    folder_season, sibling_year = _folder_hint(relative) if relative else (None, None)
    title, year, note, confidence = _match_title(
        parsed,
        tmdb,
        kind="tv",
        country=country if in_show else "",
        folder_season=folder_season,
        sibling_year=None if isinstance(parsed.year, int) else sibling_year,
    )
    if relative and _subfolder_part(relative) and "TMDB id" not in (note or ""):
        title, year, note, confidence = _recover_parent_show(tmdb, relative, title, year, note, confidence)
    if title.casefold() in _BAD_SHOW:
        return "", note, "review"
    if not same_title(title, parsed.title) and not _article_same_show(title, parsed.title):
        title = parsed.title
        year = parsed.year
        note = "Show parsed from the filename. A different TMDB title was not used."
        confidence = "review"
    if title.casefold() in _BAD_SHOW:
        return "", note, "review"
    title = plex_safe_title(title)
    if parsed.final_season and parsed.season is None and parsed.episode is not None:
        last = _season_count(tmdb, title, year if isinstance(year, int) else None)
        if isinstance(last, int):
            parsed = ParsedName(
                kind="tv",
                title=title,
                year=year if isinstance(year, int) else parsed.year,
                season=last,
                episode=parsed.episode,
                episode_end=parsed.episode_end,
            )
    show_title = f"{title} ({year})" if isinstance(year, int) else title
    show = sanitize_segment(show_title)
    in_folder = len([part for part in library_inside(relative).split("/") if part]) >= 2
    already_named = (
        parsed.season is not None
        and parsed.episode is not None
        and not parsed.absolute
        and _already_plex_episode(
            relative,
            title,
            year if isinstance(year, int) else None,
            int(parsed.season),
            int(parsed.episode),
            parsed.episode_end,
        )
    )
    if already_named and (isinstance(year, int) or not _show_folder_needs_year(relative)):
        return relative, note, "applied"
    if relative and _subfolder_part(relative):
        subfolder = _plan_subfolder_part(parsed, ext, tmdb, relative, title, year, note, confidence)
        if subfolder is not None:
            return subfolder
    if parsed.season is None and parsed.episode is None and not parsed.air_date and not parsed.absolute:
        companion = _companion_marker(filename or relative)
        if companion is not None:
            _kind, number, subtitle = companion
            specials = _load_season(tmdb, _tmdb_show_id(note), 0)
            chosen_ep, chosen_title = number, subtitle
            if subtitle and specials:
                from keeper.epub import _title_score

                hits = [
                    (ep, name)
                    for ep, name in specials.items()
                    if name and (
                        _title_score(subtitle, name) >= 0.84
                        or subtitle.casefold() in name.casefold()
                        or name.casefold() in subtitle.casefold()
                    )
                ]
                if len(hits) == 1:
                    chosen_ep, chosen_title = hits[0]
            label = f"S00E{int(chosen_ep):02d}"
            leaf = f"{show_title} - {label}"
            if chosen_title:
                leaf = f"{leaf} - {plex_safe_title(chosen_title)}"
            named = episode_filename(show_title, label, plex_safe_title(chosen_title) if chosen_title else "", ext)
            dest = f"TV Shows/{show}/Season 00/{named}"
            return dest, note, confidence
        filename_only = sanitize_segment(f"{show_title}{ext}")
        dest = f"TV Shows/{show}/{filename_only}"
        return dest, f"No episode number was in the name, so this stays in the show folder. {note}", "review"
    if parsed.air_date:
        named = sanitize_segment(f"{show_title} - {parsed.air_date}{ext}")
        dest = f"TV Shows/{show}/{parsed.air_date[:4]}/{named}"
        return dest, f"Dated episode {parsed.air_date}. {note}", confidence
    season = int(parsed.season or 0)
    episode = int(parsed.episode or 0)
    if parsed.absolute and parsed.season is None:
        placed = _place_absolute(tmdb, _tmdb_show_id(note), int(episode))
        if placed is not None:
            parsed = ParsedName(
                kind="tv",
                title=parsed.title,
                year=parsed.year,
                season=placed[0],
                episode=placed[1],
                episode_end=parsed.episode_end,
            )
            season = placed[0]
            episode = placed[1]
        else:
            named = episode_filename(show_title, f"E{episode:03d}", "", ext)
            dest = f"TV Shows/{show}/Absolute/{named}"
            return dest, f"Absolute episode number {episode}. Confirm the season before you trust it. {note}", "review"
    fallback = _filename_episode_title(filename or relative, title, in_folder)
    filed_episode = episode
    heading, episode, episode_problem = _episode_heading(
        tmdb, _tmdb_show_id(note), season, episode, parsed.episode_end, fallback, show_title=title
    )
    if episode_problem and "no episode" in episode_problem.casefold() and season > 0:
        moved = _relocate_episode(tmdb, _tmdb_show_id(note), season, episode)
        if moved is not None:
            season, episode, moved_title = moved
            if moved_title:
                heading = plex_safe_title(moved_title)
            episode_problem = ""
    if parsed.episode_end and parsed.episode_end != episode:
        label = f"S{season:02d}E{episode:02d}-E{parsed.episode_end:02d}"
        note = f"This file looks like episodes {episode} and {parsed.episode_end} together. {note}"
    else:
        label = f"S{season:02d}E{episode:02d}"
    if episode_problem:
        note = f"{note} Episode: {episode_problem}"
        confidence = "review"
    elif episode != filed_episode:
        note = f"{note} Matched by episode title."
    if "Episode:" in note:
        confidence = "review"
    if season == 0 and not heading and re.search(r"(?i)special", filename or relative):
        heading = f"Special {episode}"
    leaf = f"{show_title} - {label}"
    if heading:
        leaf = f"{leaf} - {heading}"
    if parsed.part:
        leaf = f"{leaf} - Part {parsed.part}"
    named = episode_filename(show_title, label, heading, ext)
    if parsed.part:
        named = episode_filename(show_title, label, f"{heading} - Part {parsed.part}".strip(" -"), ext)
    dest = f"TV Shows/{show}/Season {season:02d}/{named}"
    if not isinstance(year, int) and _show_folder_needs_year(relative):
        note = f"{note} This show folder has no year, and the catalog did not confirm the title. Search TMDB or edit the name.".strip()
        confidence = "review"
    return dest, note, confidence


_COMPANION = re.compile(
    r"(?i)(?P<kind>movie|film|special|ova)[\s._-]*(?P<num>\d{1,3})(?:[\s._]+(?P<rest>[^_].*))?$"
)


def _companion_marker(filename: str) -> tuple[str, int, str] | None:
    """A numbered movie, film, special, or OVA inside a show folder, plus any subtitle after it."""
    stem = PurePosixPath(str(filename or "").replace("\\", "/")).stem
    stem = re.sub(r"^\[[^\]]+\]\s*-?\s*", "", stem)
    stem = stem.replace("_", " ")
    match = _COMPANION.search(stem)
    if match is None:
        return None
    number = int(match.group("num"))
    if number < 1:
        return None
    rest = " ".join((match.group("rest") or "").split()).strip(" .-_")
    return match.group("kind").casefold(), number, rest


def _load_season(tmdb, tmdb_id: int | None, season: int) -> dict[int, str]:
    if tmdb is None or not tmdb_id or not hasattr(tmdb, "season_episodes"):
        return {}
    try:
        raw = tmdb.season_episodes(int(tmdb_id), int(season)) or {}
    except (TmdbAuthError, TmdbUnreachable, httpx.HTTPError, TypeError, ValueError):
        return {}
    found: dict[int, str] = {}
    for key, value in raw.items():
        try:
            found[int(key)] = str(value or "").strip()
        except (TypeError, ValueError):
            continue
    return found


def _relocate_episode(tmdb, tmdb_id: int | None, season: int, episode: int) -> tuple[int, int, str] | None:
    """A continuous episode number may live in a neighboring season, or as an absolute count."""
    if tmdb is None or not tmdb_id or season < 1 or episode < 1:
        return None
    here = _load_season(tmdb, tmdb_id, season)
    if episode in here:
        return None
    order: list[int] = []
    for step in range(1, 40):
        for candidate in (season + step, season - step):
            if 1 <= candidate <= 40 and candidate not in order:
                order.append(candidate)
    hits: list[tuple[int, int, str]] = []
    for candidate in order:
        other = _load_season(tmdb, tmdb_id, candidate)
        if episode in other:
            hits.append((candidate, episode, other[episode]))
            if len(hits) > 1:
                return None
    if len(hits) == 1:
        return hits[0]
    largest = max(here) if here else 0
    if episode <= largest:
        return None
    placed = _place_absolute(tmdb, tmdb_id, episode)
    if placed is None:
        return None
    abs_season, abs_episode = placed
    titles = here if abs_season == season else _load_season(tmdb, tmdb_id, abs_season)
    return abs_season, abs_episode, titles.get(abs_episode, "")


def _place_absolute(tmdb, tmdb_id: int | None, number: int) -> tuple[int, int] | None:
    """Walk regular seasons in order. Season 0 specials are not part of the count."""
    from keeper.fields import place_absolute_episode

    if tmdb is None or not tmdb_id or not hasattr(tmdb, "season_episodes"):
        return None
    try:
        counts: dict[int, int] = {}
        remaining = number
        for season in range(1, 40):
            raw = tmdb.season_episodes(int(tmdb_id), season) or {}
            count = len(raw)
            if count < 1:
                break
            counts[season] = count
            if remaining <= count:
                break
            remaining -= count
        return place_absolute_episode(number, counts)
    except Exception:
        return None


def _season_count(tmdb, title: str, year: int | None) -> int | None:
    if tmdb is None or not hasattr(tmdb, "search_tv"):
        return None
    try:
        match = tmdb.search_tv(title, year)
    except Exception:
        return None
    count = getattr(match, "seasons", None)
    return count if isinstance(count, int) and count > 0 else None


def _accepted_title(filename: str, match) -> bool:
    """True when the filename equals the TMDB title or its original title."""
    if same_title(filename, getattr(match, "title", "") or ""):
        return True
    original = getattr(match, "original_title", "") or ""
    return bool(original) and same_title(filename, original)


def _match_title(
    parsed: ParsedName,
    tmdb,
    *,
    kind: str,
    country: str = "",
    folder_season: int | None = None,
    sibling_year: int | None = None,
) -> tuple[str, int | None, str, str]:
    if tmdb is None:
        label = "Movie" if kind == "movie" else "TV episode"
        where = "TMDB is not configured, so this uses the filename only."
        return parsed.title, parsed.year, f"{label} parsed from the filename. {where}", "review"
    try:
        if kind == "movie":
            match = tmdb.search_movie(parsed.title, parsed.year)
        else:
            # SxxEyy already says this is a show. The year is only a hint:
            # M.A.S.H.1970.S01E01 is the 1972 series, not a 1970 premiere.
            year_filter = None if parsed.season is not None or folder_season else parsed.year
            try:
                match = tmdb.search_tv(parsed.title, year_filter, country, parsed.season, folder_season, sibling_year)
            except TypeError:
                try:
                    match = tmdb.search_tv(parsed.title, year_filter, country, parsed.season)
                except TypeError:
                    match = tmdb.search_tv(parsed.title, year_filter)
    except RuntimeError as exc:
        label = "Movie" if kind == "movie" else "Show"
        return parsed.title, parsed.year, f"Couldn't check {parsed.title}. {label} lookup failed: {exc}", "review"
    except TmdbAuthError:
        label = "Movie" if kind == "movie" else "TV episode"
        return (
            parsed.title,
            parsed.year,
            f"{label} parsed from the filename. TMDB rejected the key (401) — check you used the API Key or Read Access Token.",
            "review",
        )
    except (TmdbUnreachable, httpx.HTTPError):
        label = "Movie" if kind == "movie" else "TV episode"
        return (
            parsed.title,
            parsed.year,
            f"{label} parsed from the filename. TMDB could not be reached, so please confirm it.",
            "review",
        )
    if match is None or not _accepted_title(parsed.title, match):
        label = "Movie" if kind == "movie" else "Show"
        if kind == "movie" and match is None and not isinstance(parsed.year, int):
            return (
                parsed.title,
                None,
                f"Couldn't identify this file. No strict TMDB title matched {parsed.title}.",
                "review",
            )
        suggested = ""
        if match is not None and match.title and not _accepted_title(parsed.title, match):
            suggested = f" TMDB suggested {match.title}, which is not the same title, so this needs a look."
        elif match is None:
            suggested = " TMDB had no match, so please confirm it."
        return (
            parsed.title,
            parsed.year,
            f"{label} parsed from the filename.{suggested}",
            "review",
        )
    title_bad = False
    if _short_title(parsed.title):
        title_bad = not (
            isinstance(parsed.year, int)
            and match.year == parsed.year
            and same_title(parsed.title, match.title if same_title(parsed.title, match.title) else parsed.title)
        )
    kept = parsed.title if not same_title(parsed.title, match.title) else match.title
    year = match.year if isinstance(match.year, int) else parsed.year
    official = official_movie_name(kept, year if kind == "movie" else None)
    poster = f" [[poster:{match.poster}]]" if getattr(match, "poster", "") else ""
    token = f" [[tmdb:{official}]]{poster}"
    if title_bad:
        label = "Movie" if kind == "movie" else "Show"
        return (
            parsed.title,
            parsed.year,
            f"{label} parsed from the filename. TMDB suggested {match.title}, which is not the same title, so this needs a look.",
            "review",
        )
    problem = movie_match_problem(
        parsed.title,
        parsed.year,
        kept,
        match.year,
        tmdb_minutes=getattr(match, "runtime", None),
    )
    if kind == "movie":
        note = (
            f"Movie matched on TMDB as {kept}"
            + (f" ({year})" if year else "")
            + f". TMDB id {match.tmdb_id}.{token}"
        )
    else:
        episode = f" season {parsed.season} episode {parsed.episode}" if parsed.season else ""
        if parsed.air_date:
            episode = f" dated {parsed.air_date}"
        note = f"TV matched on TMDB as {kept}{episode}. TMDB id {match.tmdb_id}.{token}"
    if problem:
        note += f" {problem}"
        return kept, year, note, "review"
    return kept, year, note, "high"


def _plan_subtitle(row, video_dest_by_stem: dict) -> tuple[str, str, str]:
    key = _stem_key(row["relative_path"])
    video_dest = video_dest_by_stem.get(key)
    if video_dest:
        parent = str(PurePosixPath(video_dest).parent)
        filename = sanitize_segment(PurePosixPath(video_dest).stem + row["extension"])
        dest = f"{parent}/{filename}" if parent != "." else filename
        return dest, "Subtitle kept beside the matching video in the output library.", "high"
    return (
        f"Subtitles/{sanitize_relative(row['relative_path'])}",
        "Subtitle with no matching video name in the same folder.",
        "review",
    )


def _stem_key(relative: str) -> tuple[str, str]:
    path = PurePosixPath(relative)
    return (str(path.parent), path.stem.casefold())


_SUBTITLE_EXT = {".srt", ".sub", ".idx", ".ass", ".ssa", ".vtt"}


def _subtitle_companions(files, row) -> list:
    """Subtitles that will follow this video: same stem, or the only subtitle in the folder."""
    if row["media_type"] not in {"movie", "tv", "video"}:
        return []
    parent = str(PurePosixPath(row["relative_path"]).parent)
    stem = PurePosixPath(row["relative_path"]).stem.casefold()
    subs = []
    for other in files:
        path = PurePosixPath(other["relative_path"])
        if str(path.parent) != parent or path.suffix.lower() not in _SUBTITLE_EXT:
            continue
        if other["id"] == row["id"]:
            continue
        subs.append(other)
    matched = [
        other
        for other in subs
        if PurePosixPath(other["relative_path"]).name.casefold().startswith(stem + ".")
        or PurePosixPath(other["relative_path"]).stem.casefold() == stem
    ]
    if matched:
        return matched
    if len(subs) == 1:
        return subs
    return []


def _open_rank(status: str) -> int:
    return {"applied": 3, "approved": 2, "pending": 1}.get(status, 0)


_LIBRARY_ROOTS = {"movies", "movie", "tv", "tv shows", "books", "book", "photos", "photo"}


def library_inside(relative: str) -> str:
    """Path under the library, ignoring a movies/Movies style root label."""
    parts = [part for part in str(relative or "").replace("\\", "/").split("/") if part and part not in {".", ".."}]
    while parts and parts[0].casefold() in _LIBRARY_ROOTS:
        parts = parts[1:]
    return "/".join(parts)


def _words(text: str) -> tuple[str, ...]:
    text = str(text or "").casefold().replace("\u2019", "").replace("'", "").replace("\u2018", "")
    text = text.replace("\u2013", " ").replace("\u2014", " ")
    return tuple(part for part in re.sub(r"[^a-z0-9]+", " ", text).split() if not re.fullmatch(r"(?:19|20)\d{2}", part))


def _short_title(title: str) -> bool:
    letters = re.sub(r"[^A-Za-z0-9]", "", title or "")
    return 0 < len(letters) < 3


def _review_dest(relative: str) -> str:
    """A Needs Review name that is never nested inside another Needs Review."""
    parts = [
        part
        for part in str(relative or "").replace("\\", "/").split("/")
        if part and part.casefold() not in {"needs review", *_LIBRARY_ROOTS}
    ]
    name = sanitize_segment(parts[-1] if parts else "file", limit=240)
    return f"Needs Review/{name}"


def _segment_key(segment: str) -> str:
    segment = re.sub(r"\.(?:mp4|mkv|avi|m4v|mov|wmv|ts|m2ts)$", "", segment, flags=re.IGNORECASE)
    years = re.findall(r"(?:19|20)\d{2}", segment)
    words = " ".join(_words(segment))
    year = years[-1] if years else ""
    return f"{words}|{year}"


def _folder_key(dest: str) -> str:
    parts = [part for part in library_inside(dest).split("/") if part]
    if len(parts) >= 2:
        return _segment_key(parts[-2])
    return _segment_key(parts[0]) if parts else ""


_SEASON_DIR = re.compile(r"(?i)^(?:season\s*\d+|specials|s\d{1,2})$")


def _movie_kept(dest: str, media_type: str, kept_copies: dict) -> dict | None:
    """Movie-folder duplicates only. A TV season folder is not a movie."""
    if media_type == "tv":
        return None
    inside = library_inside(dest)
    folded = inside.casefold()
    if folded.startswith("tv shows/") or folded.startswith("tv/"):
        return None
    return kept_copies.get(_folder_key(dest))


def _kept_copies(files) -> dict[str, dict]:
    """The renamed file for each movie folder, keyed by normalized title and year."""
    index: dict[str, dict] = {}
    for row in files:
        if row["media_type"] == "tv" or row["media_type"] not in {"movie", "video"}:
            continue
        from keeper.samples import is_junk_video

        if is_junk_video(row["relative_path"], int(row["size_bytes"] or 0)):
            continue
        parts = [part for part in library_inside(row["relative_path"]).split("/") if part]
        if len(parts) < 2 or parts[0].casefold() in {"needs review", "tv", "tv shows"}:
            continue
        if _SEASON_DIR.match(parts[-2].strip()):
            continue
        key = _segment_key(parts[-2])
        if not key.split("|", 1)[0]:
            continue
        stem_key = _segment_key(PurePosixPath(parts[-1]).stem)
        proper = stem_key == key
        current = index.get(key)
        if current is None or (proper and not current["proper"]):
            index[key] = {
                "path": row["relative_path"],
                "size": int(row["size_bytes"] or 0),
                "proper": proper,
            }
    return index


def _size_label(size: int) -> str:
    if size >= 1_000_000_000:
        return f"{size / 1_000_000_000:.1f} GB"
    if size >= 1_000_000:
        return f"{size / 1_000_000:.1f} MB"
    if size >= 1_000:
        return f"{size / 1_000:.0f} KB"
    return f"{size} B"


def _duplicate_reason(row, kept: dict) -> str:
    return (
        f"Duplicate copy. This copy is {_size_label(int(row['size_bytes'] or 0))}. "
        f"The renamed copy is {_size_label(int(kept.get('size') or 0))} at {kept['path']}. "
        "Keep the renamed copy, trash this one?"
    )


def _existing_folder_spelling(files, dest: str) -> str:
    """Use the folder that is already on disk when the only difference is case or punctuation."""
    parts = [part for part in str(dest or "").split("/") if part]
    if len(parts) < 3:
        return dest
    key = _segment_key(parts[-2])
    for row in files:
        segs = [part for part in library_inside(row["relative_path"]).split("/") if part]
        if len(segs) < 2 or _segment_key(segs[-2]) != key or segs[-2] == parts[-2]:
            continue
        if _segment_key(PurePosixPath(segs[-1]).stem) != key:
            continue
        parts[-2] = segs[-2]
        file = PurePosixPath(parts[-1])
        if _segment_key(file.stem) == key:
            parts[-1] = f"{segs[-2]}{file.suffix}"
        return "/".join(parts)
    return dest


def _normalize_place(relative: str) -> str:
    """Compare names ignoring root case, dash style, spacing, and trailing dots."""
    text = library_inside(relative)
    text = re.sub(r"\.(?:mp4|mkv|avi|m4v|mov|wmv|ts|m2ts)$", "", text, flags=re.IGNORECASE)
    text = text.casefold()
    text = text.replace("\u2013", "-").replace("\u2014", "-").replace(":", "-")
    text = re.sub(r"\s*-\s*", "-", text)
    text = re.sub(r"\s+", " ", text).strip()
    parts = [part.strip().rstrip(".") for part in text.split("/")]
    return "/".join(part for part in parts if part)


def _keys_close(left: str, right: str) -> bool:
    if left == right:
        return True
    left_words, left_year = left.rsplit("|", 1)
    right_words, right_year = right.rsplit("|", 1)
    if left_year != right_year:
        return False
    short, long = (left_words, right_words) if len(left_words) <= len(right_words) else (right_words, left_words)
    return len(short) >= 80 and long.startswith(short)


def _same_place(source: str, dest: str) -> bool:
    """True when the folder and file already match, ignoring punctuation and root case."""
    def keys(relative: str) -> list[str]:
        return [
            _segment_key(part)
            for part in library_inside(relative).split("/")
            if part and _segment_key(part).split("|", 1)[0]
        ]

    left, right = keys(source), keys(dest)
    if not left or len(left) != len(right):
        return False
    return all(_keys_close(one, other) for one, other in zip(left, right))


def _place_key(relative: str) -> str:
    return "/".join(_segment_key(part) for part in library_inside(relative).split("/") if part)


def _dest_occupancy(settings, source_rel: str, dest: str) -> str:
    """'same' or 'different' when another file already sits at the destination."""
    from keeper.plex_apply import files_match, library_for_path, plex_name
    from keeper.plex_apply import inside_relative
    from keeper.paths import resolve_under
    from keeper.errors import PathSafetyError

    library = library_for_path(settings, source_rel)
    if library is None:
        return ""
    try:
        src = resolve_under(library.root, inside_relative(library, source_rel))
        target = resolve_under(library.root, plex_name(dest))
    except PathSafetyError:
        return ""
    if not src.is_file() or not target.is_file() or src.resolve() == target.resolve():
        return ""
    return "same" if files_match(src, target) else "different"


def _settle_in_place(conn, row, dest: str, household_id: str, library_id: str) -> None:
    """The file is already named correctly. No card."""
    now = utcnow()
    existing = conn.execute(
        """
        SELECT id, status FROM proposals
        WHERE file_id = ? AND status IN ('pending', 'approved', 'applied')
        ORDER BY created_at DESC
        LIMIT 1
        """,
        (row["id"],),
    ).fetchone()
    if existing is None:
        conn.execute(
            """
            INSERT INTO proposals (
                id, household_id, library_id, file_id, status, dest_relative_path,
                reason, confidence, source_sha256, created_at, applied_at, book_json
            ) VALUES (?, ?, ?, ?, 'applied', ?, '', 'high', ?, ?, ?, '')
            """,
            (str(uuid.uuid4()), household_id, library_id, row["id"], dest, row["sha256"] or "", now, now),
        )
        return
    if existing["status"] == "applied":
        return
    conn.execute(
        "UPDATE proposals SET status = 'applied', dest_relative_path = ?, applied_at = ?, confidence = 'high' WHERE id = ?",
        (dest, now, existing["id"]),
    )


def drop_missing_proposals(conn, library_id: str) -> None:
    """A pending suggestion for a file that is no longer on disk is not a card."""
    conn.execute(
        """
        DELETE FROM proposals
        WHERE status = 'pending'
          AND file_id IN (SELECT id FROM files WHERE library_id = ? AND missing = 1)
        """,
        (library_id,),
    )


def _claim_dest(dest: str, row, reserved: dict[str, str], claimants: dict[str, list[str]] | None = None) -> tuple[str, str]:
    """Keep the real destination. Say so when another file wants the same name."""
    source = row["relative_path"]
    key = _place_key(dest) or dest.casefold()
    if claimants is not None and not _same_place(source, dest):
        claimants.setdefault(key, [])
        if row["id"] not in claimants[key]:
            claimants[key].append(row["id"])
    owner = reserved.get(key)
    if owner is None or owner == source or _same_place(owner, dest):
        reserved[key] = source
        return dest, ""
    return dest, "Another file in this scan also wants this name, so this needs a look."


def _demote_shared_targets(plans: dict, claimants: dict[str, list[str]]) -> None:
    """Every file in a colliding group needs a look. The first claimant is not exempt."""
    for ids in claimants.values():
        if len(ids) < 2:
            continue
        real = []
        for file_id in ids:
            current = plans.get(file_id)
            if current is None:
                continue
            reason = str(current[1])
            if reason.startswith("Exact copy of ") or reason.startswith("Possible duplicate of "):
                continue
            real.append(file_id)
        if len(real) < 2:
            if len(real) == 1:
                dest, reason, confidence = plans[real[0]]
                reason = reason.replace("Another file in this scan also wants this name, so this needs a look.", "").strip()
                plans[real[0]] = (dest, reason, confidence)
            continue
        from keeper.plex_apply import copy_identity

        identities = [copy_identity(plans[file_id][0]) for file_id in real]
        if all(identities) and len(set(identities)) == 1:
            for file_id in real:
                dest, reason, confidence = plans[file_id]
                reason = reason.replace("Another file in this scan also wants this name, so this needs a look.", "").strip()
                if confidence == "review" and "needs a look" not in reason.casefold() and not reason.startswith("Couldn"):
                    confidence = "high"
                plans[file_id] = (dest, reason, confidence)
            continue
        for file_id in real:
            dest, reason, _confidence = plans[file_id]
            if "also wants this name" not in reason:
                reason = f"{reason} Another file in this scan also wants this name, so this needs a look.".strip()
            plans[file_id] = (dest, reason, "review")


def revalidate_targets(conn: sqlite3.Connection, settings=None, library_id: str = "") -> int:
    """Approved and pending names are checked again. A collision goes back to Needs a look."""
    where = "p.status IN ('pending', 'approved') AND f.missing = 0"
    params: list = []
    if library_id:
        where += " AND p.library_id = ?"
        params.append(library_id)
    rows = conn.execute(
        f"""
        SELECT p.id, p.dest_relative_path, p.confidence, f.relative_path, f.media_type
        FROM proposals p JOIN files f ON f.id = p.file_id
        WHERE {where}
        """,
        params,
    ).fetchall()
    groups: dict[str, list] = {}
    for row in rows:
        dest = str(row["dest_relative_path"] or "")
        if not dest or _same_place(row["relative_path"], dest):
            continue
        groups.setdefault(_place_key(dest) or dest.casefold(), []).append(row)
    changed = 0
    for group in groups.values():
        occupied = False
        if settings is not None and group:
            occupied = _dest_occupancy(settings, group[0]["relative_path"], group[0]["dest_relative_path"]) in {
                "same",
                "different",
            }
        if len(group) < 2 and not occupied:
            continue
        if _high_episode_group(group):
            continue
        if occupied and len(group) < 2:
            reason = "A file is already at that name, so this needs a look."
        else:
            reason = "Another file in this scan also wants this name, so this needs a look."
        for row in group:
            conn.execute(
                "UPDATE proposals SET status = 'pending', confidence = 'review', reason = ? WHERE id = ?",
                (reason, row["id"]),
            )
            changed += 1
    return changed


def refuse_target_collisions(settings, conn: sqlite3.Connection, proposal_ids: list[str]) -> set[str]:
    """The whole group that shares a target is refused. Other ids are left to apply."""
    if not proposal_ids:
        return set()
    wanted = set(proposal_ids)
    rows = conn.execute(
        """
        SELECT p.id, p.dest_relative_path, p.reason, p.confidence, f.relative_path, f.media_type
        FROM proposals p JOIN files f ON f.id = p.file_id
        WHERE p.status IN ('pending', 'approved') AND f.missing = 0
        """
    ).fetchall()
    groups: dict[str, list] = {}
    for row in rows:
        dest = str(row["dest_relative_path"] or "")
        if not dest or _same_place(row["relative_path"], dest):
            continue
        if str(row["reason"] or "").startswith("Exact copy of "):
            continue
        groups.setdefault(_place_key(dest) or dest.casefold(), []).append(row)
    blocked: set[str] = set()
    for group in groups.values():
        if not any(row["id"] in wanted for row in group):
            continue
        occupied = _dest_occupancy(settings, group[0]["relative_path"], group[0]["dest_relative_path"]) in {
            "same",
            "different",
        }
        if len(group) < 2 and not occupied:
            continue
        if _high_episode_group(group):
            continue
        reason = (
            "A file is already at that name, so this needs a look."
            if occupied and len(group) < 2
            else "Another file in this scan also wants this name, so this needs a look."
        )
        for row in group:
            conn.execute(
                "UPDATE proposals SET status = 'pending', confidence = 'review', reason = ? WHERE id = ?",
                (reason, row["id"]),
            )
            if row["id"] in wanted:
                blocked.add(row["id"])
    return blocked


def _high_episode_group(group) -> bool:
    """High-confidence copies of one episode are resolved when Fix runs, not blocked."""
    from keeper.plex_apply import copy_identity

    if len(group) < 1:
        return False
    if any(row["confidence"] != "high" for row in group):
        return False
    keys = [copy_identity(row["dest_relative_path"] or "") for row in group]
    return all(keys) and len(set(keys)) == 1


def _should_create(conn, row, dest: str = "") -> bool:
    existing = conn.execute(
        """
        SELECT status, source_sha256 FROM proposals
        WHERE file_id = ?
        ORDER BY created_at DESC
        LIMIT 1
        """,
        (row["id"],),
    ).fetchone()
    if existing is None:
        return True
    if existing["status"] == "pending" and existing["source_sha256"] == row["sha256"]:
        return False
    if existing["status"] in {"approved", "applied"} and existing["source_sha256"] == row["sha256"]:
        # A loose book that now belongs in a series folder gets a new suggestion.
        if row["media_type"] == "book" and dest and dest.casefold() != row["relative_path"].casefold():
            return True
        return False
    if existing["status"] == "rejected" and existing["source_sha256"] == row["sha256"]:
        return False
    if existing["status"] in {"approved", "applied"}:
        return False
    return True


_SIMILARITY_MIN = 0.72
_GENERIC_TITLES = {
    "show",
    "show name",
    "movie",
    "movie name",
    "film",
    "film name",
    "video",
    "video name",
    "untitled",
    "unknown",
    "sample",
    "trailer",
    "extra",
    "extras",
    "title",
    "name",
    "tv",
    "tv show",
    "episode",
    "test",
    "clip",
    "scene",
    "the show",
    "the movie",
    "a show",
    "a movie",
    "new movie",
    "new show",
}
_STOPWORDS = {"the", "a", "an", "of", "and", "part"}


def generic_title(title: str) -> bool:
    folded = _fold_title(title)
    if not folded or folded in _GENERIC_TITLES:
        return True
    tokens = folded.split()
    if all(token in _GENERIC_TITLES or token in _STOPWORDS for token in tokens):
        return True
    letters = re.sub(r"[^a-z0-9]", "", folded)
    if len(letters) < 3 and not re.fullmatch(r"(?:19|20)\d{2}", letters):
        return True
    return False


def plex_safe_title(title: str) -> str:
    """Plex title. A colon becomes ' - '. Other illegal characters do not glue words together."""
    text = _filename_title(str(title or ""))
    text = re.sub(
        r"\b(?:[A-Za-z]\s*[/\\]\s*)+[A-Za-z]\b",
        lambda match: "-".join(re.findall(r"[A-Za-z]", match.group(0))),
        text,
    )
    text = re.sub(r"(?<=[A-Za-z]-)([A-Za-z])\s*[/\\]\s*", r"\1 ", text)
    text = re.sub(r"\s*:\s*", " - ", text)
    text = re.sub(r"\s*[/\\]\s*", " - ", text)
    text = re.sub(r'[?*"<>|]', "", text)
    text = re.sub(r"(?:\s*-\s*){2,}", " - ", text)
    text = re.sub(r"\s+", " ", text).strip()
    from keeper.names import trim_dangling

    text = trim_dangling(text)
    return text or "Untitled"


def official_movie_name(title: str, year: int | None) -> str:
    """TMDB's title and year, with only filesystem-illegal characters changed."""
    text = plex_safe_title(title)
    if isinstance(year, int):
        text = f"{text} ({year})"
    return text


def tmdb_movie_dest(name: str, ext: str) -> str:
    suffix = ext if str(ext).startswith(".") else ".mkv"
    return f"Movies/{name}/{name}{suffix}"


def movie_match_problem(
    parsed_title: str,
    parsed_year: int | None,
    tmdb_title: str,
    tmdb_year: int | None,
    file_minutes: float | None = None,
    tmdb_minutes: float | None = None,
) -> str:
    """Empty when the filename agrees with TMDB. Otherwise the card needs a look."""
    if not titles_agree(parsed_title, tmdb_title):
        return f"TMDB suggested {tmdb_title}, which is not close enough, so this needs a look."
    if isinstance(parsed_year, int) and isinstance(tmdb_year, int) and abs(parsed_year - tmdb_year) > 1:
        return (
            f"The filename year {parsed_year} is not within a year of TMDB {tmdb_year}, so this needs a look."
        )
    if file_minutes and tmdb_minutes:
        if file_minutes < tmdb_minutes * 0.9 or file_minutes > tmdb_minutes * 1.1:
            return "The file length does not match TMDB's runtime, so this needs a look."
    return ""


def apply_tmdb_name(conn, proposal_id: str) -> bool:
    """Point one confident movie at the TMDB title. Sidecars follow that name on apply."""
    row = conn.execute(
        """
        SELECT p.reason, p.dest_relative_path, f.media_type, f.relative_path, f.extension
        FROM proposals p JOIN files f ON f.id = p.file_id
        WHERE p.id = ? AND p.status = 'pending'
        """,
        (proposal_id,),
    ).fetchone()
    if row is None:
        return False
    match = re.search(r"\[\[tmdb:(.+?)\]\]", row["reason"] or "")
    if not match:
        return False
    from keeper.media_parse import parse_media_filename

    parsed = parse_media_filename(PurePosixPath(row["relative_path"]).name)
    official_title = re.sub(r"\s*\(\d{4}\)\s*$", "", match.group(1)).strip()
    if parsed is None or not parsed.title or not same_title(parsed.title, official_title):
        return False
    ext = row["extension"] or PurePosixPath(row["dest_relative_path"]).suffix or ".mkv"
    if row["media_type"] == "tv":
        from keeper.media_parse import ParsedName, parse_media_filename

        parsed = parse_media_filename(PurePosixPath(row["relative_path"]).name)
        chosen = ParsedName(
            kind="tv",
            title=match.group(1),
            season=None if parsed is None else parsed.season,
            episode=None if parsed is None else parsed.episode,
            episode_end=None if parsed is None else parsed.episode_end,
            air_date=None if parsed is None else parsed.air_date,
            absolute=False if parsed is None else parsed.absolute,
        )
        dest, _reason, _confidence = _plan_tv(chosen, ext, None)
    else:
        dest = tmdb_movie_dest(match.group(1), ext)
    conn.execute("UPDATE proposals SET dest_relative_path = ? WHERE id = ?", (dest, proposal_id))
    return True


def replace_tmdb_match(conn, proposal_id: str, match) -> bool:
    """Use a match the person picked. The host stays api.themoviedb.org."""
    from keeper.media_parse import ParsedName, parse_media_filename

    row = conn.execute(
        """
        SELECT p.status, f.relative_path, f.extension, f.media_type
        FROM proposals p JOIN files f ON f.id = p.file_id
        WHERE p.id = ?
        """,
        (proposal_id,),
    ).fetchone()
    if row is None or row["status"] != "pending" or row["media_type"] not in {"movie", "tv", "video"}:
        return False
    if not match or not str(match.title or "").strip() or not isinstance(match.tmdb_id, int):
        return False
    name = PurePosixPath(row["relative_path"]).name
    ext = row["extension"] or PurePosixPath(name).suffix or ".mkv"
    poster = f" [[poster:{match.poster}]]" if getattr(match, "poster", "") else ""
    if row["media_type"] in {"movie", "video"}:
        official = official_movie_name(match.title, match.year)
        dest = tmdb_movie_dest(official, ext)
        reason = f"Movie chosen from TMDB as {match.title}. TMDB id {match.tmdb_id}. [[tmdb:{official}]]{poster}"
    else:
        parsed = parse_media_filename(name)
        chosen = ParsedName(
            kind="tv",
            title=match.title,
            year=match.year,
            season=None if parsed is None else parsed.season,
            episode=None if parsed is None else parsed.episode,
            episode_end=None if parsed is None else parsed.episode_end,
            air_date=None if parsed is None else parsed.air_date,
            absolute=False if parsed is None else parsed.absolute,
        )
        dest, reason, _confidence = _plan_tv(chosen, ext, None)
        reason = f"{reason} Chosen from TMDB.{poster}"
    conn.execute(
        "UPDATE proposals SET dest_relative_path = ?, reason = ?, confidence = 'high' WHERE id = ?",
        (dest, reason, proposal_id),
    )
    return True


_EDITION = re.compile(
    r"\b(?:"
    r"director s cuts?|directors cuts?|director cuts?|directorscuts?|"
    r"extended cuts?|extended editions?|extended versions?|extended|"
    r"unrated cuts?|unrated|"
    r"remastered editions?|remastered|"
    r"theatrical cuts?|theatrical|"
    r"imax|"
    r"criterion collections?|criterion|"
    r"ultimate cuts?|ultimate editions?|"
    r"final cuts?|"
    r"special editions?|"
    r"anniversary editions?|"
    r"collectors editions?|collector s editions?|"
    r"open matte|"
    r"international cuts?|international versions?|"
    r"workprints?|uncut|uncensored|restored"
    r")\b"
)


def strip_edition(title: str) -> str:
    """Drop a cut or edition tag so Director's Cut still matches the movie."""
    cleaned = _EDITION.sub(" ", _fold_title(title))
    return re.sub(r"\s+", " ", cleaned).strip()


def token_sequence(title: str) -> tuple[str, ...]:
    """Every normalized word, in order. Bang Bang, Bang, and Bang Bang Bang stay different."""
    return tuple(part for part in strip_edition(title).split() if part)


def _hyphen_as_space(title: str) -> tuple[str, ...]:
    return token_sequence((title or "").replace("-", " "))


def same_title(left: str, right: str) -> bool:
    """True when both names are the same words in the same order. Repeats count.

    Bang Bang is not Bang and not Bang Bang Bang. An edition tag such as
    Director's Cut is ignored. '&' and 'and' are the same word, and a hyphen
    may be a space (One-Punch Man) or a join (Butt-Head). This is the only
    title comparison.
    """
    a = token_sequence(left)
    b = token_sequence(right)
    if a and a == b:
        return True
    spaced_a = _hyphen_as_space(left)
    spaced_b = _hyphen_as_space(right)
    return bool(spaced_a) and (spaced_a == b or spaced_a == spaced_b or a == spaced_b)


def titles_agree(parsed_title: str, tmdb_title: str) -> bool:
    """True only when the filename and the TMDB title are the same words."""
    return same_title(parsed_title, tmdb_title)


def pick_movie_match(title: str, year: int | None, matches: list):
    """The result whose words equal the filename, preferring the same year.

    A shorter or longer title is not a candidate.
    """
    exact = []
    for match in matches:
        if match is None:
            continue
        title_ok = same_title(title, getattr(match, "title", "") or "")
        original = getattr(match, "original_title", "") or ""
        original_ok = bool(original) and same_title(title, original)
        if not title_ok and not original_ok:
            continue
        if isinstance(year, int) and isinstance(match.year, int) and abs(year - match.year) > 1:
            continue
        exact.append(match)
    if not exact:
        return None

    def distance(match) -> int:
        if match.year == year:
            return 0
        if isinstance(year, int) and isinstance(match.year, int):
            return abs(year - match.year)
        return 1

    return min(exact, key=distance)


def _path_under(path: str, folder: str) -> bool:
    """True when path is that folder. movies and Movies are the same prefix."""
    left = str(path or "").casefold().strip("/")
    right = str(folder or "").casefold().strip("/")
    return bool(right) and (left == right or left.startswith(right + "/"))


def remember_title(conn, file_id: str, reason: str) -> None:
    """Keep the TMDB id the file was given, so a later scan does not pick another movie."""
    if not file_id or not reason or "not close enough" in reason or "not the same title" in reason:
        return
    id_match = re.search(r"TMDB id (\d+)", reason)
    name_match = re.search(r"\[\[tmdb:(.+?)\]\]", reason)
    if not id_match or not name_match:
        return
    official = name_match.group(1).strip()
    year = None
    title = official
    year_match = re.search(r"\((\d{4})\)\s*$", official)
    if year_match:
        year = int(year_match.group(1))
        title = official[: year_match.start()].strip()
    try:
        conn.execute(
            """
            INSERT INTO title_locks (file_id, tmdb_id, title, year, locked_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(file_id) DO UPDATE SET
                tmdb_id = excluded.tmdb_id,
                title = excluded.title,
                year = excluded.year,
                locked_at = excluded.locked_at
            """,
            (file_id, int(id_match.group(1)), title, year, utcnow()),
        )
    except sqlite3.OperationalError:
        return


def _locked_already(conn, row) -> bool:
    """True when this file was already named as the movie that was approved."""
    try:
        locked = conn.execute(
            "SELECT title, year FROM title_locks WHERE file_id = ?",
            (row["id"],),
        ).fetchone()
    except sqlite3.OperationalError:
        return False
    if locked is None:
        return False
    parsed = parse_media_filename(PurePosixPath(row["relative_path"]).name)
    if parsed is None or not same_title(parsed.title or "", locked["title"] or ""):
        try:
            conn.execute("DELETE FROM title_locks WHERE file_id = ?", (row["id"],))
        except sqlite3.OperationalError:
            return False
        return False
    if parsed is None or not parsed.title:
        return False
    if token_sequence(parsed.title) != token_sequence(locked["title"]):
        return False
    if isinstance(parsed.year, int) and isinstance(locked["year"], int) and abs(parsed.year - locked["year"]) > 1:
        return False
    if row["media_type"] in {"tv", "video"} and _show_folder_needs_year(row["relative_path"]):
        return False
    return True


def tmdb_match_rows(conn, kind: str = "") -> list[dict]:
    """Every waiting movie or show that already has a TMDB name, on every page."""
    clauses = ["p.status = 'pending'", "p.reason LIKE '%[[tmdb:%'"]
    params: list = []
    if kind in {"movie", "tv"}:
        clauses.append("f.media_type = ?")
        params.append(kind)
    else:
        clauses.append("f.media_type IN ('movie', 'tv')")
    rows = conn.execute(
        f"""
        SELECT p.id, p.reason, f.relative_path
        FROM proposals p
        JOIN files f ON f.id = p.file_id
        WHERE {' AND '.join(clauses)}
        ORDER BY f.relative_path
        """,
        params,
    ).fetchall()
    items = []
    for row in rows:
        match = re.search(r"\[\[tmdb:(.+?)\]\]", row["reason"] or "")
        if not match:
            continue
        items.append({"id": row["id"], "before": row["relative_path"], "after": match.group(1)})
    return items


def ids_for_selected(conn, proposal_ids: list[str], *, use_tmdb: bool) -> list[str]:
    """Keep the cards he checked, including ones that need a look.

    Use TMDB name only keeps a card when that name is already on it.
    """
    ready = []
    for proposal_id in proposal_ids:
        if use_tmdb:
            if apply_tmdb_name(conn, proposal_id):
                ready.append(proposal_id)
            continue
        row = conn.execute("SELECT status FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
        if row is not None and row["status"] == "pending":
            ready.append(proposal_id)
    return ready


def tmdb_name_ids(conn) -> list[str]:
    rows = conn.execute(
        """
        SELECT p.id FROM proposals p
        JOIN files f ON f.id = p.file_id
        WHERE p.status = 'pending' AND f.media_type = 'movie' AND p.confidence = 'high'
          AND p.reason LIKE '%[[tmdb:%'
        ORDER BY f.relative_path
        """
    ).fetchall()
    return [row["id"] for row in rows]


def title_similarity(left: str, right: str) -> float:
    a = _fold_title(left)
    b = _fold_title(right)
    if not a or not b:
        return 0.0
    if a == b or a.replace(" ", "") == b.replace(" ", ""):
        return 1.0
    ratio = SequenceMatcher(None, a, b).ratio()
    ta = set(a.split()) - _STOPWORDS
    tb = set(b.split()) - _STOPWORDS
    if ta and tb:
        overlap = len(ta & tb) / len(ta | tb)
    else:
        overlap = 0.0
    return max(ratio, overlap)


def _fold_title(title: str) -> str:
    text = unicodedata.normalize("NFKD", title)
    text = "".join(char for char in text if not unicodedata.combining(char))
    text = text.casefold()
    text = text.replace("&", " and ")
    text = re.sub(r"(?<=[a-z0-9]{2})-(?=[a-z0-9]{2})", "", text)
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _folder_kind(relative: str) -> str:
    first = str(relative or "").split("/", 1)[0]
    if first in {"tv", "movies", "photos"}:
        return {"tv": "tv", "movies": "movie", "photos": "photo"}[first]
    return ""


def _filename_title(title: str) -> str:
    """Keep M*A*S*H readable after Windows-forbidden stars are removed."""
    return re.sub(r"(?<=[A-Za-z0-9])\*(?=[A-Za-z0-9])", ".", title)


