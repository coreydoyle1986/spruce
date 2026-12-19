"""Bulk decisions. Each copy is still checked and logged on its own."""

import json
import sqlite3
import uuid

from keeper.apply import apply_approved, approve, reject, undo
from keeper.config import Settings
from keeper.db import transaction
from keeper.errors import KeeperError
from keeper.queries import proposal_filters
from keeper.timeutil import utcnow

MAX_BATCH = 500
ACTIONS = {"approve", "reject", "undo"}


def matching_ids(
    conn: sqlite3.Connection,
    library_id: str,
    *,
    status: str,
    media_type: str,
    confidence: str,
    dupes: str,
    needs_review: bool,
) -> list[str]:
    where, extra = proposal_filters(
        status=status,
        media_type=media_type,
        confidence=confidence,
        dupes=dupes,
        needs_review=needs_review,
    )
    rows = conn.execute(
        f"""
        SELECT p.id
        FROM proposals p
        JOIN files f ON f.id = p.file_id
        WHERE {where}
        ORDER BY f.relative_path
        LIMIT ?
        """,
        [library_id, *extra, MAX_BATCH],
    ).fetchall()
    return [row["id"] for row in rows]


def create_nonce(
    conn: sqlite3.Connection,
    *,
    household_id: str,
    library_id: str,
    action: str,
    ids: list[str],
) -> str:
    if action not in ACTIONS:
        raise KeeperError("That bulk action is not available.")
    if not ids:
        raise KeeperError("Nothing matched.")
    nonce = str(uuid.uuid4())
    conn.execute(
        """
        INSERT INTO bulk_nonces (id, household_id, library_id, action, ids_json, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (nonce, household_id, library_id, action, json.dumps(ids), utcnow()),
    )
    return nonce


def take_nonce(conn: sqlite3.Connection, library_id: str, nonce: str) -> tuple[str, list[str]] | None:
    with transaction(conn):
        row = conn.execute(
            """
            SELECT action, ids_json FROM bulk_nonces
            WHERE id = ? AND library_id = ? AND used_at IS NULL
            """,
            (nonce, library_id),
        ).fetchone()
        if row is None:
            return None
        updated = conn.execute(
            "UPDATE bulk_nonces SET used_at = ? WHERE id = ? AND used_at IS NULL",
            (utcnow(), nonce),
        )
        if updated.rowcount != 1:
            return None
    ids = json.loads(row["ids_json"])
    if not isinstance(ids, list):
        return None
    return row["action"], [str(item) for item in ids]


def run_bulk(conn: sqlite3.Connection, settings: Settings, action: str, ids: list[str]) -> tuple[int, int]:
    done = 0
    failed = 0
    for proposal_id in ids:
        try:
            if action == "approve":
                approve(conn, settings, proposal_id, actor="dashboard")
            elif action == "reject":
                reject(conn, proposal_id, actor="dashboard")
            elif action == "undo":
                undo(conn, settings, proposal_id, actor="dashboard")
            else:
                failed += 1
                continue
            done += 1
        except KeeperError:
            failed += 1
    return done, failed
