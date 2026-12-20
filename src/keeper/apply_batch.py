"""Apply every waiting suggestion in one batch, then allow one undo."""

import json
import logging
import sqlite3
import threading
import uuid

from keeper.apply import accept_name
from keeper.config import Settings
from keeper.db import connect
from keeper.errors import KeeperError
from keeper.migrate import migrate
from keeper.plex_apply import _apply_one, library_for_path, undo_proposal
from keeper.timeutil import utcnow

log = logging.getLogger("keeper.apply")
_lock = threading.Lock()
_running: set[str] = set()
_threads: dict[str, threading.Thread] = {}
_cancel: set[str] = set()
_STALE_SECONDS = 120


def begin_apply(conn: sqlite3.Connection, actor: str, proposal_ids: list[str]) -> tuple[str, bool]:
    """Start one batch. A second click while one is running joins that batch."""
    from datetime import datetime, timedelta, timezone

    recent = (datetime.now(timezone.utc) - timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    release_stale_jobs(conn)
    with _lock:
        current = conn.execute(
            """
            SELECT id FROM apply_batches
            WHERE status = 'running'
               OR (status = 'queued' AND created_at >= ?)
            ORDER BY rowid DESC
            LIMIT 1
            """,
            (recent,),
        ).fetchone()
        if current is not None:
            return current["id"], False
        from keeper.progress import count_label

        label = count_label("Renaming", len(proposal_ids), "file", "files")
        return create_batch(conn, actor, proposal_ids, label=label), True


def create_batch(conn: sqlite3.Connection, actor: str, proposal_ids: list[str], label: str = "Renaming…") -> str:
    batch_id = str(uuid.uuid4())
    conn.execute(
        """
        INSERT INTO apply_batches (id, actor, proposal_ids, done, total, status, created_at, used, label)
        VALUES (?, ?, ?, 0, ?, 'queued', ?, 0, ?)
        """,
        (batch_id, actor, json.dumps(proposal_ids), len(proposal_ids), utcnow(), label),
    )
    return batch_id


def claim_batch(conn: sqlite3.Connection, batch_id: str) -> list[str] | None:
    cursor = conn.execute(
        "UPDATE apply_batches SET used = 1, status = 'running', touched_at = ? WHERE id = ? AND used = 0",
        (utcnow(), batch_id),
    )
    if cursor.rowcount != 1:
        return None
    row = conn.execute("SELECT proposal_ids FROM apply_batches WHERE id = ?", (batch_id,)).fetchone()
    return list(json.loads(row["proposal_ids"]))


def batch_status(conn: sqlite3.Connection, batch_id: str) -> dict | None:
    row = conn.execute("SELECT * FROM apply_batches WHERE id = ?", (batch_id,)).fetchone()
    if row is None:
        return None
    done = int(row["done"])
    total = int(row["total"])
    status = row["status"]
    label = (row["label"] or "").strip()
    note = (row["note"] or "").strip()
    from keeper.progress import percent_complete

    if status == "done":
        message = note or "Done."
    elif status == "undone":
        message = "Undone."
    elif status == "failed":
        message = note or "That job stopped before it finished."
    elif status == "interrupted":
        message = note or "Stopped when Doyle restarted. It was not continued."
    elif status == "running":
        message = label or "In progress"
        if total:
            message = f"{message} · {done} of {total}"
    else:
        message = label or "Waiting…"
    return {
        "id": batch_id,
        "done": done,
        "total": total,
        "percent": percent_complete(done, total),
        "status": status,
        "message": message,
        "label": label,
        "started": _column(row, "created_at"),
        "proposal_ids": list(json.loads(row["proposal_ids"])),
        "failures": _failures(row),
    }


def _failures(row) -> list:
    raw = ""
    try:
        raw = row["detail"] or ""
    except (KeyError, IndexError):
        raw = ""
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return []
    return parsed if isinstance(parsed, list) else []


def _column(row, name: str, default: str = "") -> str:
    try:
        value = row[name]
    except (KeyError, IndexError):
        return default
    return value or default


def _age_seconds(stamp: str) -> float:
    from datetime import datetime, timezone

    text = (stamp or "").replace("Z", "+00:00")
    if not text:
        return _STALE_SECONDS + 1
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return _STALE_SECONDS + 1
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - moment).total_seconds()


def _worker_alive(batch_id: str) -> bool:
    thread = _threads.get(batch_id)
    return thread is not None and thread.is_alive()


def release_stale_jobs(conn: sqlite3.Connection) -> int:
    """Drop a lock whose worker is gone, or whose heartbeat is older than two minutes."""
    try:
        rows = conn.execute(
            """
            SELECT id, status, created_at, touched_at FROM apply_batches
            WHERE status IN ('queued', 'running')
            """
        ).fetchall()
    except sqlite3.OperationalError:
        rows = conn.execute(
            """
            SELECT id, status, created_at, '' AS touched_at FROM apply_batches
            WHERE status IN ('queued', 'running')
            """
        ).fetchall()
    released = 0
    for row in rows:
        batch_id = row["id"]
        if row["status"] in {"done", "failed", "interrupted"}:
            continue
        alive = _worker_alive(batch_id)
        touched = _column(row, "touched_at")
        heartbeat = touched or _column(row, "created_at")
        age = _age_seconds(heartbeat)
        # A row inserted this moment has not started its thread yet. Once the
        # worker has heartbeated, a dead thread is stale immediately. A live
        # thread that stops writing for two minutes is stale too.
        if alive and age < _STALE_SECONDS:
            continue
        if not alive and not touched and age < 2:
            continue
        if alive:
            _cancel.add(batch_id)
        conn.execute(
            """
            UPDATE apply_batches
            SET status = 'interrupted',
                note = 'Stopped because that job was no longer running.',
                touched_at = ?
            WHERE id = ? AND status IN ('queued', 'running')
            """,
            (utcnow(), batch_id),
        )
        _running.discard(batch_id)
        if not alive:
            _threads.pop(batch_id, None)
        released += 1
    return released


def cancel_job(conn: sqlite3.Connection, batch_id: str) -> bool:
    """Ask a live job to stop, or mark a dead one interrupted now."""
    _cancel.add(batch_id)
    if _worker_alive(batch_id):
        return True
    cursor = conn.execute(
        """
        UPDATE apply_batches
        SET status = 'interrupted', note = 'Cancelled.', touched_at = ?
        WHERE id = ? AND status IN ('queued', 'running')
        """,
        (utcnow(), batch_id),
    )
    _running.discard(batch_id)
    return cursor.rowcount == 1


def active_job(conn: sqlite3.Connection):
    """The bulk job that is still queued or running, if any."""
    release_stale_jobs(conn)
    try:
        row = conn.execute(
            """
            SELECT id, label, status, created_at, touched_at FROM apply_batches
            WHERE status IN ('queued', 'running')
            ORDER BY rowid DESC LIMIT 1
            """
        ).fetchone()
    except sqlite3.OperationalError:
        row = conn.execute(
            """
            SELECT id, label, status, created_at FROM apply_batches
            WHERE status IN ('queued', 'running')
            ORDER BY rowid DESC LIMIT 1
            """
        ).fetchone()
    return row


def start_batch(settings: Settings, batch_id: str) -> bool:
    return start_each(settings, batch_id, _apply_suggestion, _renamed_note)


def interrupt_orphaned_jobs(conn: sqlite3.Connection) -> int:
    """A restart has no worker left. Do not leave those rows looking active."""
    cursor = conn.execute(
        """
        UPDATE apply_batches
        SET status = 'interrupted',
            note = 'Stopped when Doyle restarted. It was not continued.'
        WHERE status IN ('running', 'queued')
        """
    )
    return int(cursor.rowcount)


def start_each(settings: Settings, batch_id: str, worker, finish=None) -> bool:
    """Run a counted job. The total is the number of ids already stored on the batch."""
    with _lock:
        if batch_id in _running:
            return False
        _running.add(batch_id)
    thread = threading.Thread(
        target=_run_each,
        args=(settings, batch_id, worker, finish),
        name=f"apply-{batch_id[:8]}",
        daemon=True,
    )
    _threads[batch_id] = thread
    thread.start()
    return True


def _run(settings: Settings, batch_id: str) -> None:
    def finish(settings, conn, removed, failures=None):
        row = conn.execute("SELECT label FROM apply_batches WHERE id = ?", (batch_id,)).fetchone()
        label = (row["label"] if row else "") or ""
        text = _renamed_note(settings, conn, removed, failures)
        if "old subtitles" not in label:
            return text
        from keeper.orphan_subs import cleanup_old_subtitle_folders

        def beat(_relative=None):
            conn.execute(
                "UPDATE apply_batches SET touched_at = ? WHERE id = ?",
                (utcnow(), batch_id),
            )

        extra = cleanup_old_subtitle_folders(
            settings, conn, _actor(conn, batch_id), on_folder=beat
        )
        return f"{text} {extra}"

    _run_each(settings, batch_id, _apply_suggestion, finish)


def _run_each(settings: Settings, batch_id: str, worker, finish) -> None:
    conn = connect(settings.database_path)
    try:
        migrate(conn)
        ids = claim_batch(conn, batch_id)
        if ids is None:
            return
        from keeper.plex_apply import _larger_episode_first

        ids = _larger_episode_first(settings, conn, ids)
        done = 0
        removed = 0
        failures: list[dict] = []
        actor = _actor(conn, batch_id)
        try:
            for item_id in ids:
                conn.execute(
                    "UPDATE apply_batches SET touched_at = ? WHERE id = ?",
                    (utcnow(), batch_id),
                )
                if batch_id in _cancel:
                    conn.execute(
                        """
                        UPDATE apply_batches
                        SET status = 'interrupted', note = 'Cancelled.', done = ?, touched_at = ?
                        WHERE id = ?
                        """,
                        (done, utcnow(), batch_id),
                    )
                    return
                try:
                    worker(settings, conn, item_id, actor)
                    removed += 1
                except Exception as exc:
                    reason = str(exc).strip() or exc.__class__.__name__
                    failures.append({"id": item_id, "reason": reason})
                    log.warning("Job %s skipped %s: %s", batch_id, item_id, reason)
                done += 1
                conn.execute(
                    "UPDATE apply_batches SET done = ?, touched_at = ? WHERE id = ?",
                    (done, utcnow(), batch_id),
                )
            if batch_id in _cancel:
                conn.execute(
                    """
                    UPDATE apply_batches
                    SET status = 'interrupted', note = 'Cancelled.', done = ?, touched_at = ?
                    WHERE id = ?
                    """,
                    (done, utcnow(), batch_id),
                )
                return
            current = conn.execute(
                "SELECT status FROM apply_batches WHERE id = ?", (batch_id,)
            ).fetchone()
            if current is not None and current["status"] not in {"queued", "running"}:
                return
            note = ""
            if finish is not None:
                note = finish(settings, conn, removed, failures) or ""
            conn.execute(
                """
                UPDATE apply_batches
                SET status = 'done', done = ?, note = ?, detail = ?
                WHERE id = ?
                """,
                (done, note or "Done.", json.dumps(failures), batch_id),
            )
        except Exception as exc:
            log.exception("Job %s failed", batch_id)
            message = str(exc).strip() or "That job stopped before it finished."
            conn.execute(
                """
                UPDATE apply_batches
                SET status = 'failed', done = ?, note = ?, detail = ?
                WHERE id = ?
                """,
                (done, message, json.dumps(failures), batch_id),
            )
    finally:
        conn.close()
        with _lock:
            _running.discard(batch_id)
            _cancel.discard(batch_id)
            _threads.pop(batch_id, None)


def _actor(conn, batch_id: str) -> str:
    row = conn.execute("SELECT actor FROM apply_batches WHERE id = ?", (batch_id,)).fetchone()
    return row["actor"] if row else "admin"


def _renamed_note(_settings, _conn, removed: int, failures=None) -> str:
    word = "file" if removed == 1 else "files"
    text = f"Renamed {removed} {word}."
    failed = len(failures or [])
    if failed:
        text += f" {failed} failed."
    return text


def _apply_suggestion(settings: Settings, conn, proposal_id: str, actor: str) -> None:
    prop = conn.execute(
        """
        SELECT p.status, f.relative_path, f.media_type
        FROM proposals p JOIN files f ON f.id = p.file_id
        WHERE p.id = ?
        """,
        (proposal_id,),
    ).fetchone()
    if prop is None:
        return
    from keeper.errors import OutputConflict
    from keeper.proposals import refuse_target_collisions

    if proposal_id in refuse_target_collisions(settings, conn, [proposal_id]):
        raise OutputConflict("Another file already wants that name. Nothing was moved.")
    prop = conn.execute(
        """
        SELECT p.status, f.relative_path, f.media_type
        FROM proposals p JOIN files f ON f.id = p.file_id
        WHERE p.id = ?
        """,
        (proposal_id,),
    ).fetchone()
    if prop is None or prop["status"] == "rejected":
        return
    if prop["status"] == "pending":
        accept_name(conn, proposal_id, actor)
    reason_row = conn.execute("SELECT reason FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
    reason = str(reason_row["reason"] or "") if reason_row is not None else ""
    library = library_for_path(settings, prop["relative_path"])
    if reason.startswith("Quarantine:"):
        if library is None:
            return
        if library.kind == "photo" and not library.dedupe_trash:
            return
        if library.kind != "photo" and not library.writable:
            return
        _apply_one(settings, conn, proposal_id, actor)
        return
    if library is None or not library.writable or library.kind == "photo" or prop["media_type"] == "photo":
        return
    _apply_one(settings, conn, proposal_id, actor)


def undo_batch(settings: Settings, conn, batch_id: str, actor: str) -> int:
    status = batch_status(conn, batch_id)
    if status is None or status["status"] != "done":
        raise KeeperError("That batch is not finished.")
    total = 0
    for proposal_id in status["proposal_ids"]:
        try:
            total += undo_proposal(settings, conn, proposal_id, actor)
        except KeeperError:
            continue
    conn.execute("UPDATE apply_batches SET status = 'undone' WHERE id = ?", (batch_id,))
    return total
