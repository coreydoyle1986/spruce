import json
import sqlite3
import uuid

from keeper.audit import write_audit
from keeper.db import transaction
from keeper.errors import InvalidState
from keeper.timeutil import utcnow


def enqueue_caption_jobs(conn: sqlite3.Connection, household_id: str, library_id: str) -> int:
    rows = conn.execute(
        """
        SELECT f.id
        FROM files f
        WHERE f.library_id = ?
          AND f.missing = 0
          AND f.media_type = 'photo'
          AND f.description IS NULL
          AND NOT EXISTS (
              SELECT 1 FROM jobs j
              WHERE j.file_id = f.id
                AND j.kind = 'caption'
                AND j.status IN ('queued', 'claimed', 'done')
          )
        ORDER BY f.relative_path
        """,
        (library_id,),
    ).fetchall()
    now = utcnow()
    for row in rows:
        conn.execute(
            """
            INSERT INTO jobs (
                id, household_id, library_id, file_id, kind, status, created_at
            ) VALUES (?, ?, ?, ?, 'caption', 'queued', ?)
            """,
            (str(uuid.uuid4()), household_id, library_id, row["id"], now),
        )
    return len(rows)


def claim_next(conn: sqlite3.Connection, worker_name: str) -> sqlite3.Row | None:
    with transaction(conn):
        row = conn.execute(
            """
            SELECT id FROM jobs
            WHERE status = 'queued'
            ORDER BY created_at, id
            LIMIT 1
            """
        ).fetchone()
        if row is None:
            return None
        claimed = conn.execute(
            """
            UPDATE jobs
            SET status = 'claimed', claimed_by = ?, claimed_at = ?
            WHERE id = ? AND status = 'queued'
            """,
            (worker_name[:80], utcnow(), row["id"]),
        )
        if claimed.rowcount != 1:
            raise InvalidState("The job was claimed by someone else.")
        job_id = row["id"]
    return job_payload(conn, job_id)


def job_payload(conn: sqlite3.Connection, job_id: str) -> sqlite3.Row:
    return conn.execute(
        """
        SELECT j.id AS job_id, j.kind, j.status, j.household_id, j.library_id,
               f.id AS file_id, f.relative_path, f.sha256, f.media_type, f.size_bytes,
               f.width, f.height, f.exif_datetime, f.extension
        FROM jobs j
        JOIN files f ON f.id = j.file_id
        WHERE j.id = ?
        """,
        (job_id,),
    ).fetchone()


def complete_job(conn: sqlite3.Connection, job_id: str, worker_name: str, result: dict) -> sqlite3.Row:
    with transaction(conn):
        job = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if job is None or job["status"] != "claimed":
            raise InvalidState("That job is not waiting for a result.")
        if job["claimed_by"] != worker_name:
            raise InvalidState("This job belongs to a different worker.")
        conn.execute(
            """
            UPDATE jobs
            SET status = 'done', finished_at = ?, result_json = ?, error = NULL
            WHERE id = ?
            """,
            (utcnow(), json.dumps(result, sort_keys=True), job_id),
        )
        write_audit(
            conn,
            household_id=job["household_id"],
            library_id=job["library_id"],
            actor=f"worker:{worker_name}",
            action="job.completed",
            subject_type="job",
            subject_id=job_id,
            detail={"file_id": job["file_id"], "model": result.get("model", "")},
        )
    return conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()


def fail_job(conn: sqlite3.Connection, job_id: str, worker_name: str, error: str) -> None:
    with transaction(conn):
        job = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if job is None or job["status"] != "claimed":
            raise InvalidState("That job is not claimed.")
        if job["claimed_by"] != worker_name:
            raise InvalidState("This job belongs to a different worker.")
        conn.execute(
            """
            UPDATE jobs
            SET status = 'failed', finished_at = ?, error = ?
            WHERE id = ?
            """,
            (utcnow(), error[:1000], job_id),
        )
        write_audit(
            conn,
            household_id=job["household_id"],
            library_id=job["library_id"],
            actor=f"worker:{worker_name}",
            action="job.failed",
            subject_type="job",
            subject_id=job_id,
            detail={"error": error[:300]},
        )
