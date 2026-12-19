import json
import sqlite3
from typing import Any

from keeper.timeutil import utcnow


def write_audit(
    conn: sqlite3.Connection,
    *,
    household_id: str,
    library_id: str | None,
    actor: str,
    action: str,
    subject_type: str | None = None,
    subject_id: str | None = None,
    detail: dict[str, Any] | None = None,
) -> None:
    conn.execute(
        """
        INSERT INTO audit_log (
            household_id, library_id, at, actor, action, subject_type, subject_id, detail_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            household_id,
            library_id,
            utcnow(),
            actor,
            action,
            subject_type,
            subject_id,
            json.dumps(detail or {}, sort_keys=True, default=str),
        ),
    )


def list_audit(
    conn: sqlite3.Connection,
    *,
    household_id: str,
    subject_id: str | None = None,
    limit: int = 50,
) -> list[sqlite3.Row]:
    limit = max(1, min(int(limit), 200))
    if subject_id:
        return list(
            conn.execute(
                """
                SELECT * FROM audit_log
                WHERE household_id = ? AND subject_id = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (household_id, subject_id, limit),
            )
        )
    return list(
        conn.execute(
            """
            SELECT * FROM audit_log
            WHERE household_id = ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (household_id, limit),
        )
    )
