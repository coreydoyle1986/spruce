import json
import logging
import sqlite3
import uuid
from dataclasses import dataclass
from pathlib import Path

from keeper.audit import write_audit
from keeper.config import Settings
from keeper.db import transaction
from keeper.duplicates import rebuild_duplicates
from keeper.errors import ConfigError, PathSafetyError
from keeper.inventory import inspect_file, iter_library_files, mark_all_missing, upsert_file
from keeper.libraries import libraries_for_tool
from keeper.paths import resolve_under
from keeper.jobs import enqueue_caption_jobs
from keeper.logging_setup import log_event
from keeper.proposals import build_proposals
from keeper.timeutil import utcnow
from keeper.tmdb import CachingTmdbClient, HttpTmdbClient

log = logging.getLogger("keeper.scan")


@dataclass(frozen=True)
class ScanSummary:
    scan_id: str
    files_seen: int
    proposals_created: int
    jobs_queued: int
    exact_groups: int
    near_groups: int


def ensure_instance(conn: sqlite3.Connection, settings: Settings) -> dict[str, str]:
    path = settings.data_dir / "instance.json"
    saved = None
    if path.exists():
        saved = json.loads(path.read_text(encoding="utf-8"))
        if settings.household_id and settings.household_id != saved["household_id"]:
            raise ConfigError("KEEPER_HOUSEHOLD_ID does not match the household already stored in this data folder.")
        if settings.library_id and settings.library_id != saved["library_id"]:
            raise ConfigError("KEEPER_LIBRARY_ID does not match the library already stored in this data folder.")
        data = {"household_id": saved["household_id"], "library_id": saved["library_id"]}
    else:
        data = {
            "household_id": settings.household_id or str(uuid.uuid4()),
            "library_id": settings.library_id or str(uuid.uuid4()),
        }
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    household = conn.execute(
        "SELECT name FROM households WHERE id = ?",
        (data["household_id"],),
    ).fetchone()
    library = conn.execute(
        "SELECT household_id, name, root_path FROM libraries WHERE id = ?",
        (data["library_id"],),
    ).fetchone()
    household_ok = household is not None and household["name"] == settings.household_name
    library_ok = (
        library is not None
        and library["household_id"] == data["household_id"]
        and library["name"] == settings.library_name
        and library["root_path"] == str(settings.library_root)
    )
    if household_ok and library_ok:
        return data
    now = utcnow()
    with transaction(conn):
        if not household_ok:
            conn.execute(
                """
                INSERT INTO households (id, name, created_at) VALUES (?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET name = excluded.name
                """,
                (data["household_id"], settings.household_name, now),
            )
        if not library_ok:
            conn.execute(
                """
                INSERT INTO libraries (id, household_id, name, root_path, created_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    name = excluded.name,
                    root_path = excluded.root_path
                """,
                (
                    data["library_id"],
                    data["household_id"],
                    settings.library_name,
                    str(settings.library_root),
                    now,
                ),
            )
    return data


def scan_is_running(conn, library_id: str, *, max_idle_minutes: int = 10) -> bool:
    """True only when a scan row is running and its heartbeat is fresh."""
    from datetime import datetime, timedelta, timezone

    row = conn.execute(
        """
        SELECT finished_at FROM scans
        WHERE library_id = ? AND status = 'running'
        ORDER BY started_at DESC LIMIT 1
        """,
        (library_id,),
    ).fetchone()
    if row is None:
        return False
    stamp = row["finished_at"] or ""
    if not stamp:
        return True
    try:
        moment = datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return True
    return datetime.now(timezone.utc) - moment < timedelta(minutes=max_idle_minutes)


def reconcile_scans(conn, library_id: str, runner_alive: bool) -> None:
    """A live worker, or one whose heartbeat is still fresh, is not started again."""
    if runner_alive or scan_is_running(conn, library_id):
        return
    stale = conn.execute(
        "SELECT id FROM scans WHERE library_id = ? AND status = 'running' LIMIT 1",
        (library_id,),
    ).fetchone()
    if stale is None:
        return
    mark_interrupted_scans(conn, library_id)


def _resume_path(conn, library_id: str, scope: str, tool: str, current_id: str) -> str:
    """Where an interrupted scan stopped, so the next one can continue."""
    row = conn.execute(
        """
        SELECT current_path FROM scans
        WHERE library_id = ? AND scope = ? AND status IN ('interrupted', 'failed')
          AND id != ? AND current_path != ''
        ORDER BY started_at DESC LIMIT 1
        """,
        (library_id, scope, current_id or ""),
    ).fetchone()
    return str(row["current_path"]) if row else ""


def mark_interrupted_scans(conn: sqlite3.Connection, library_id: str) -> None:
    conn.execute(
        """
        UPDATE scans
        SET status = 'interrupted', finished_at = ?, error = ?
        WHERE library_id = ? AND status = 'running'
        """,
        (utcnow(), "The scan stopped because the app restarted. It did not start again.", library_id),
    )


def _scan_error_text(exc: Exception) -> str:
    return (str(exc).strip() or exc.__class__.__name__)[:400]


def library_scope(root, scope: str) -> tuple[object, str]:
    """Return the folder to walk and its path relative to the library root.

    An empty scope is the whole library. Anything else must be a real folder
    inside the read-only mount, with no parent segments.
    """
    from pathlib import Path

    text = str(scope or "").strip().replace("\\", "/").strip("/")
    root_resolved = Path(root).resolve()
    if not text:
        return root_resolved, ""
    target = _scoped_dir(root_resolved, text)
    if target is None:
        raise ConfigError("That folder is not inside the library.")
    relative = target.resolve().relative_to(root_resolved).as_posix()
    return target, relative


def _scoped_dir(root, text: str):
    """The folder scope names. movies and Movies are the same directory."""
    from keeper.paths import resolve_under

    try:
        target = resolve_under(root, text)
    except PathSafetyError:
        target = None
    if target is not None and target.is_dir():
        return target
    current = root
    for part in [piece for piece in text.split("/") if piece]:
        if not current.is_dir():
            return None
        match = None
        try:
            children = list(current.iterdir())
        except OSError:
            return None
        for child in children:
            if child.name.casefold() == part.casefold() and child.is_dir() and not child.is_symlink():
                match = child
                break
        if match is None:
            return None
        current = match
    return current if current.is_dir() else None


def _stop_requested(conn, scan_id: str, cancel) -> bool:
    if cancel is None or not cancel.is_set():
        return False
    _touch_scan(
        conn,
        scan_id,
        status="interrupted",
        stage="done",
        current_path="",
        error="You stopped this scan.",
        finished_at=utcnow(),
    )
    return True


def _confirm_present(conn, settings, library_id: str, prefixes: list[str]) -> None:
    """Stat every row in this scan. A path that is not a file is gone."""
    from keeper.errors import PathSafetyError
    from keeper.paths import resolve_under
    from keeper.plex_apply import inside_relative, library_for_path

    rows = conn.execute(
        "SELECT id, relative_path FROM files WHERE library_id = ? AND missing = 0",
        (library_id,),
    ).fetchall()
    for row in rows:
        relative = row["relative_path"]
        if prefixes and not _under_prefixes(relative, prefixes) and not _under_prefixes(relative.casefold(), [item.casefold() for item in prefixes]):
            continue
        library = library_for_path(settings, relative)
        try:
            if library is None:
                path = resolve_under(settings.library_root, relative)
            else:
                path = resolve_under(library.root, inside_relative(library, relative))
        except PathSafetyError:
            path = None
        if path is None or not path.is_file():
            conn.execute("UPDATE files SET missing = 1 WHERE id = ?", (row["id"],))


def _under_prefixes(relative: str, prefixes: list[str]) -> bool:
    """True when relative is inside one of these folders. movies and Movies match."""
    folded = str(relative or "").casefold()
    folders = [item.rstrip("/").casefold() for item in prefixes if item]
    if not folders:
        return True
    return any(folded == folder or folded.startswith(folder + "/") for folder in folders)


def _is_inside(path, root) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
    except ValueError:
        return False
    return True


def _paths_for(settings, selected, scope_rel: str, start) -> list[tuple]:
    named = [item for item in selected if item.key]
    if not named:
        if scope_rel:
            return list(iter_library_files(settings.library_root, start=start))
        return list(iter_library_files(settings.library_root))
    paths = []
    wanted = scope_rel.split("/", 1)[0].casefold() if scope_rel else ""
    for item in named:
        if wanted and item.key.casefold() != wanted:
            continue
        if not item.root.is_dir():
            continue
        for path, inner in iter_library_files(item.root):
            paths.append((path, f"{item.key}/{inner}" if inner else item.key))
    return paths


def _refresh_file_stats(conn, settings, household_id: str, library_id: str, prefixes: list[str]) -> None:
    """Update size and date after names. Series writes can change a book without a new hash."""
    from keeper.media_path import resolve_media_path

    rows = conn.execute(
        """
        SELECT relative_path FROM files
        WHERE library_id = ? AND missing = 0
        ORDER BY relative_path
        """,
        (library_id,),
    ).fetchall()
    for row in rows:
        relative = row["relative_path"]
        if prefixes and not _under_prefixes(relative, prefixes):
            continue
        try:
            path = resolve_media_path(settings, relative)
            item = inspect_file(path, relative, hashed=False)
        except (OSError, PathSafetyError):
            continue
        upsert_file(conn, (household_id, library_id), item)
    conn.commit()


def _files_to_hash(conn, library_id: str, pending, prefixes: list[str]):
    """Hash photos fully. Hash a non-photo only when another present file shares its size."""
    rows = conn.execute(
        """
        SELECT relative_path, size_bytes, media_type FROM files
        WHERE library_id = ? AND missing = 0
        """,
        (library_id,),
    ).fetchall()
    if prefixes:
        rows = [row for row in rows if _under_prefixes(row["relative_path"], prefixes)]
    counts: dict[int, int] = {}
    for row in rows:
        size = int(row["size_bytes"] or 0)
        counts[size] = counts.get(size, 0) + 1
    chosen = []
    for row in pending:
        relative = str(row["relative_path"] or "").casefold()
        photo_library = relative.startswith("photos/") or relative.startswith("photo/")
        if (row["media_type"] == "photo" and photo_library) or counts.get(int(row["size_bytes"] or 0), 0) > 1:
            chosen.append(row)
    return chosen


def _delete_unhashed_proposals(conn, library_id: str, prefixes: list[str]) -> None:
    """Drop pending proposals only for files that should have been hashed and were not."""
    rows = conn.execute(
        """
        SELECT id, relative_path, size_bytes, media_type, sha256 FROM files
        WHERE library_id = ? AND missing = 0
        """,
        (library_id,),
    ).fetchall()
    scoped = [row for row in rows if not prefixes or _under_prefixes(row["relative_path"], prefixes)]
    counts: dict[int, int] = {}
    for row in scoped:
        size = int(row["size_bytes"] or 0)
        counts[size] = counts.get(size, 0) + 1
    failed = [
        row["id"]
        for row in scoped
        if not row["sha256"]
        and (row["media_type"] == "photo" or counts.get(int(row["size_bytes"] or 0), 0) > 1)
    ]
    if not failed:
        return
    marks = ",".join("?" for _ in failed)
    conn.execute(
        f"""
        DELETE FROM proposals
        WHERE status = 'pending' AND source_sha256 = '' AND file_id IN ({marks})
        """,
        failed,
    )


def _with_subtitle_note(note: str, conn, settings, client, selected, scope_rel: str) -> str:
    """Add the old-subtitle count when this scan walked Movies or TV."""
    keys = []
    folded = scope_rel.casefold().strip("/")
    for item in selected:
        if item.kind not in {"movie", "tv"} or not item.key:
            continue
        if folded and folded != item.key.casefold() and not folded.startswith(item.key.casefold() + "/"):
            if not item.root.name or folded.split("/")[0] != item.root.name.casefold():
                continue
        keys.append(item.key)
    if not keys:
        return note
    from keeper.orphan_subs import run_subtitle_folder_pass

    extra = run_subtitle_folder_pass(conn, settings, client, keys=keys)
    if not extra:
        return note
    return f"{note} {extra}".strip() if note else extra


def _scan_note(skipped: int, series_stats: dict) -> str:
    parts = []
    if skipped:
        parts.append(f"Skipped {skipped} unreadable files.")
    written = int(series_stats.get("written") or 0)
    already = int(series_stats.get("already") or 0)
    standalone = int(series_stats.get("standalone") or 0)
    unsure = int(series_stats.get("unsure") or 0)
    if written or already or standalone or unsure:
        parts.append(
            f"Series info written to {written} books, already set on {already}, "
            f"standalone {standalone}, unsure {unsure}."
        )
    return " ".join(parts)


def _touch_scan(conn, scan_id: str, reset: bool = False, **fields) -> None:
    allowed = {
        "status",
        "stage",
        "files_seen",
        "files_total",
        "files_hashed",
        "hash_total",
        "proposals_created",
        "current_path",
        "error",
        "finished_at",
        "scope",
    }
    fields = {**fields, "finished_at": utcnow()}
    current = conn.execute("SELECT files_seen, files_hashed FROM scans WHERE id = ?", (scan_id,)).fetchone()
    if current is not None and not reset:
        for column in ("files_seen", "files_hashed"):
            if column in fields and int(current[column] or 0) > int(fields[column] or 0):
                fields[column] = current[column]
    keys = [key for key in fields if key in allowed]
    if not keys:
        return
    assignments = ", ".join(f"{key} = ?" for key in keys)
    conn.execute(
        f"UPDATE scans SET {assignments} WHERE id = ?",
        [fields[key] for key in keys] + [scan_id],
    )
    conn.commit()


def _scoped_missing(conn, library_id: str, scope_rel: str) -> None:
    if not scope_rel:
        mark_all_missing(conn, library_id)
        return
    folder = scope_rel.rstrip("/")
    like = folder.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "/%"
    conn.execute(
        """
        UPDATE files SET missing = 1
        WHERE library_id = ? AND (relative_path = ? OR relative_path LIKE ? ESCAPE '\\')
        """,
        (library_id, folder, like),
    )


def scan_library(
    conn: sqlite3.Connection,
    settings: Settings,
    tmdb=None,
    *,
    scope: str = "",
    stop_after: str = "hashes",
    tool: str = "",
    cancel=None,
    thumb_cache: Path | None = None,
    fresh: bool = False,
) -> ScanSummary:
    ids = ensure_instance(conn, settings)
    household_id = ids["household_id"]
    library_id = ids["library_id"]
    selected = libraries_for_tool(settings, tool)
    if not selected:
        raise ConfigError("No folder is hooked up for this scan.")
    scope_text = str(scope or "").strip().replace("\\", "/").strip("/")
    named_match = None
    if scope_text:
        key = scope_text.split("/", 1)[0]
        named_match = next((item for item in selected if item.key and item.key.casefold() == key.casefold()), None)
    if named_match is not None:
        if not named_match.root.is_dir():
            raise ConfigError("That folder is not inside the library.")
        start, scope_rel = named_match.root, named_match.key
    else:
        start, scope_rel = library_scope(settings.library_root, scope)
    prefixes = [item.key for item in selected if item.key]
    if scope_rel:
        allowed = _under_prefixes(scope_rel, prefixes)
        if prefixes and not allowed:
            raise ConfigError("That folder is not one this page is allowed to scan.")
        if not any(
            scope_rel.casefold() == item.key.casefold()
            or scope_rel.casefold().startswith(item.key.casefold() + "/")
            or item.root == start
            or _is_inside(start, item.root)
            for item in selected
        ):
            raise ConfigError("That folder is not one this page is allowed to scan.")
    scan_id = str(uuid.uuid4())
    conn.execute(
        """
        INSERT INTO scans (
            id, household_id, library_id, status, stage, files_seen, files_total,
            files_hashed, scope, current_path, tool, started_at
        ) VALUES (?, ?, ?, 'running', 'listing', 0, 0, 0, ?, '', ?, ?)
        """,
        (scan_id, household_id, library_id, scope_rel, tool, utcnow()),
    )
    write_audit(
        conn,
        household_id=household_id,
        library_id=library_id,
        actor="system",
        action="scan.started",
        subject_type="scan",
        subject_id=scan_id,
        detail={"scope": scope_rel},
    )
    seen = 0
    hashed = 0
    proposals = 0
    jobs = 0
    exact = 0
    near = 0
    skipped = 0
    from keeper.cancel import ScanCancelled, bind_cancel

    try:
        bind_cancel(cancel)
        _touch_scan(conn, scan_id, stage="listing", current_path=scope_rel)
        paths = _paths_for(settings, selected, scope_rel, start)
        total = len(paths)
        _touch_scan(
            conn,
            scan_id,
            stage="rescan" if fresh else "names",
            files_total=total,
            files_seen=0,
        )
        if scope_rel:
            _scoped_missing(conn, library_id, scope_rel)
        elif not prefixes:
            mark_all_missing(conn, library_id)
        else:
            for folder in prefixes:
                _scoped_missing(conn, library_id, folder)
        for path, relative in paths:
            if _stop_requested(conn, scan_id, cancel):
                return ScanSummary(scan_id, seen, proposals, jobs, exact, near)
            _touch_scan(conn, scan_id, current_path=relative[:240], files_seen=seen)
            try:
                item = inspect_file(path, relative, hashed=False)
            except Exception:
                skipped += 1
                log_event(
                    log,
                    logging.WARNING,
                    "Skipped an unreadable file",
                    "scan.skipped",
                    relative_path=relative,
                )
                continue
            upsert_file(conn, (household_id, library_id), item)
            seen += 1
            _touch_scan(conn, scan_id, files_seen=seen, current_path=relative[:240])
        _confirm_present(conn, settings, library_id, [scope_rel] if scope_rel else prefixes)
        from keeper.proposals import drop_missing_proposals

        drop_missing_proposals(conn, library_id)
        client = tmdb
        if client is not None:
            interval = 0.25 if isinstance(client, HttpTmdbClient) else 0.0
            client = CachingTmdbClient(client, conn, household_id, library_id, min_interval=interval)
        plan_prefixes = [scope_rel] if scope_rel else prefixes
        name_stage = "rescan" if fresh else "names"
        named = {"n": 0}

        def _proposal_progress(relative: str) -> None:
            if str(relative).startswith("Checking "):
                _touch_scan(conn, scan_id, current_path=relative[:240], stage=name_stage)
                return
            named["n"] += 1
            shown = named["n"] if not total or named["n"] <= total else total
            _touch_scan(
                conn,
                scan_id,
                current_path=relative[:240],
                stage=name_stage,
                files_seen=shown,
                files_total=total,
            )

        _touch_scan(
            conn,
            scan_id,
            stage=name_stage,
            files_seen=0,
            files_total=total,
            current_path="",
            reset=True,
        )
        series_stats: dict[str, int] = {}
        proposals = build_proposals(
            conn,
            settings,
            household_id,
            library_id,
            client,
            prefixes=plan_prefixes or None,
            fresh=fresh,
            bypass_cache=fresh,
            on_progress=_proposal_progress,
            series_stats=series_stats,
        )
        jobs = enqueue_caption_jobs(conn, household_id, library_id)
        _touch_scan(conn, scan_id, proposals_created=proposals, files_seen=seen, files_total=total)
        plan_prefixes = [scope_rel] if scope_rel else prefixes
        _refresh_file_stats(conn, settings, household_id, library_id, plan_prefixes)
        if stop_after == "names":
            from keeper.book_fix import save_series_unsure

            save_series_unsure(settings, list(series_stats.get("unsure_items") or []))
            note = _with_subtitle_note(_scan_note(skipped, series_stats), conn, settings, client, selected, scope_rel)
            from keeper.video_count import record_video_counts

            record_video_counts(conn, scan_id, selected, scope_rel)
            _touch_scan(conn, scan_id, stage="names", error=note, current_path="")
            return ScanSummary(scan_id, seen, proposals, jobs, 0, 0)

        pending = conn.execute(
            """
            SELECT relative_path, size_bytes, media_type FROM files
            WHERE library_id = ? AND missing = 0
              AND (sha256 = '' OR (
                    media_type = 'photo'
                    AND (lower(relative_path) LIKE 'photos/%' OR lower(relative_path) LIKE 'photo/%')
                    AND (phash_dct = '' OR color_sig = '' OR chroma IS NULL)
              ))
            ORDER BY relative_path
            """,
            (library_id,),
        ).fetchall()
        limit = [scope_rel] if scope_rel else prefixes
        if limit:
            pending = [
                row
                for row in pending
                if _under_prefixes(row["relative_path"], limit)
            ]
        pending = _files_to_hash(conn, library_id, pending, limit)
        _touch_scan(
            conn,
            scan_id,
            stage="hashing",
            files_hashed=0,
            hash_total=len(pending),
            current_path="",
            reset=True,
        )
        for row in pending:
            if _stop_requested(conn, scan_id, cancel):
                return ScanSummary(scan_id, seen, proposals, jobs, exact, near)
            relative = row["relative_path"]
            _touch_scan(conn, scan_id, current_path=relative[:240], files_hashed=hashed)
            try:
                from keeper.media_path import resolve_media_path

                path = resolve_media_path(settings, relative)
                item = inspect_file(path, relative, hashed=True)
            except (OSError, PathSafetyError):
                skipped += 1
                continue
            upsert_file(conn, (household_id, library_id), item)
            conn.commit()
            hashed += 1
            _touch_scan(conn, scan_id, files_hashed=hashed, current_path=relative[:240])
        plan_prefixes = [scope_rel] if scope_rel else prefixes
        _delete_unhashed_proposals(conn, library_id, plan_prefixes)
        conn.commit()
        named["n"] = 0
        _touch_scan(
            conn,
            scan_id,
            stage=name_stage,
            files_seen=0,
            files_total=total,
            current_path="",
            reset=True,
        )
        build_proposals(
            conn,
            settings,
            household_id,
            library_id,
            client,
            prefixes=plan_prefixes or None,
            fresh=fresh,
            bypass_cache=False,
            on_progress=_proposal_progress,
        )
        _refresh_file_stats(conn, settings, household_id, library_id, plan_prefixes)
        _touch_scan(conn, scan_id, stage="duplicates", current_path="")
        with transaction(conn):
            exact, near = rebuild_duplicates(
                conn,
                household_id,
                library_id,
                settings.near_dupe_threshold,
                prefixes=[scope_rel] if scope_rel else None,
            )
        from keeper.folder_cleanup import queue_certain_duplicates, queue_folder_cleanup

        queue_certain_duplicates(
            conn,
            settings,
            household_id,
            library_id,
            prefixes=[scope_rel] if scope_rel else None,
        )
        queue_folder_cleanup(
            conn,
            settings,
            household_id,
            library_id,
            prefixes=[scope_rel] if scope_rel else prefixes,
        )
        from keeper.proposals import drop_photos_video_plans

        drop_photos_video_plans(conn)
        conn.commit()
        from keeper.book_fix import save_series_unsure

        save_series_unsure(settings, list(series_stats.get("unsure_items") or []))
        note = _with_subtitle_note(_scan_note(skipped, series_stats), conn, settings, client, selected, scope_rel)
        from keeper.video_count import record_video_counts

        record_video_counts(conn, scan_id, selected, scope_rel)
        _touch_scan(
            conn,
            scan_id,
            status="completed",
            stage="done",
            files_seen=seen,
            files_total=total,
            files_hashed=hashed,
            proposals_created=proposals,
            current_path="",
            error=note,
            finished_at=utcnow(),
        )
        write_audit(
            conn,
            household_id=household_id,
            library_id=library_id,
            actor="system",
            action="scan.completed",
            subject_type="scan",
            subject_id=scan_id,
            detail={
                "files_seen": seen,
                "proposals_created": proposals,
                "jobs_queued": jobs,
                "exact_groups": exact,
                "near_groups": near,
                "files_hashed": hashed,
                "scope": scope_rel,
            },
        )
    except ScanCancelled:
        _stop_requested(conn, scan_id, cancel)
        return ScanSummary(scan_id, seen, proposals, jobs, exact, near)
    except Exception as exc:
        conn.execute(
            """
            UPDATE scans
            SET status = 'failed', stage = 'failed', finished_at = ?, error = ?
            WHERE id = ?
            """,
            (utcnow(), _scan_error_text(exc), scan_id),
        )
        log_event(log, logging.ERROR, "Scan failed", "scan.failed", scan_id=scan_id, error=_scan_error_text(exc))
        raise
    finally:
        bind_cancel(None)
    log_event(
        log,
        logging.INFO,
        "Scan finished",
        "scan.completed",
        household_id=household_id,
        library_id=library_id,
        files_seen=seen,
        proposals_created=proposals,
        jobs_queued=jobs,
    )
    return ScanSummary(scan_id, seen, proposals, jobs, exact, near)
