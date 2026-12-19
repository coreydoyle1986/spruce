import json
import sqlite3

from keeper.config import Settings


def library_ids(settings: Settings) -> tuple[str, str]:
    payload = json.loads((settings.data_dir / "instance.json").read_text(encoding="utf-8"))
    return payload["household_id"], payload["library_id"]


def dashboard_counts(conn: sqlite3.Connection, library_id: str) -> dict:
    files = conn.execute(
        "SELECT COUNT(*) AS n FROM files WHERE library_id = ? AND missing = 0",
        (library_id,),
    ).fetchone()["n"]
    by_type = {
        row["media_type"]: row["n"]
        for row in conn.execute(
            """
            SELECT media_type, COUNT(*) AS n
            FROM files WHERE library_id = ? AND missing = 0
            GROUP BY media_type
            """,
            (library_id,),
        )
    }
    proposals = {
        row["status"]: row["n"]
        for row in conn.execute(
            "SELECT status, COUNT(*) AS n FROM proposals WHERE library_id = ? GROUP BY status",
            (library_id,),
        )
    }
    duplicates = {
        row["kind"]: row["n"]
        for row in conn.execute(
            "SELECT kind, COUNT(*) AS n FROM duplicate_groups WHERE library_id = ? GROUP BY kind",
            (library_id,),
        )
    }
    jobs = {
        row["status"]: row["n"]
        for row in conn.execute(
            "SELECT status, COUNT(*) AS n FROM jobs WHERE library_id = ? GROUP BY status",
            (library_id,),
        )
    }
    return {
        "files": files,
        "by_type": by_type,
        "proposals": proposals,
        "duplicates": duplicates,
        "jobs": jobs,
    }


def latest_scan(conn: sqlite3.Connection, library_id: str):
    return conn.execute(
        """
        SELECT * FROM scans WHERE library_id = ?
        ORDER BY started_at DESC, rowid DESC LIMIT 1
        """,
        (library_id,),
    ).fetchone()


def inventory_page(
    conn: sqlite3.Connection,
    library_id: str,
    *,
    query: str,
    media_type: str,
    limit: int,
    offset: int,
):
    from keeper.inventory import _like

    clauses = ["f.library_id = ?", "f.missing = 0"]
    params: list = [library_id]
    if media_type:
        clauses.append("f.media_type = ?")
        params.append(media_type)
    if query:
        clauses.append("f.relative_path LIKE ? ESCAPE '\\'")
        params.append(_like(query))
    where = " AND ".join(clauses)
    total = conn.execute(f"SELECT COUNT(*) AS n FROM files f WHERE {where}", params).fetchone()["n"]
    rows = conn.execute(
        f"""
        SELECT f.*,
            EXISTS (
                SELECT 1 FROM duplicate_members m
                JOIN duplicate_groups g ON g.id = m.group_id
                WHERE m.file_id = f.id AND g.kind = 'exact'
            ) AS exact_dupe,
            EXISTS (
                SELECT 1 FROM duplicate_members m
                JOIN duplicate_groups g ON g.id = m.group_id
                WHERE m.file_id = f.id AND g.kind = 'near'
            ) AS near_dupe
        FROM files f
        WHERE {where}
        ORDER BY f.relative_path
        LIMIT ? OFFSET ?
        """,
        [*params, limit, offset],
    ).fetchall()
    return list(rows), int(total)


def proposal_filters(
    *,
    status: str = "",
    media_type: str = "",
    confidence: str = "",
    dupes: str = "",
    needs_review: bool = False,
) -> tuple[str, list]:
    clauses = ["p.library_id = ?"]
    params: list = []
    if status:
        clauses.append("p.status = ?")
        params.append(status)
    if media_type:
        clauses.append("f.media_type = ?")
        params.append(media_type)
    if confidence:
        clauses.append("p.confidence = ?")
        params.append(confidence)
    if needs_review:
        clauses.append("(p.confidence = 'review' OR p.dest_relative_path LIKE 'Needs Review/%')")
    if dupes == "exact":
        clauses.append(
            """EXISTS (
                SELECT 1 FROM duplicate_members m
                JOIN duplicate_groups g ON g.id = m.group_id
                WHERE m.file_id = p.file_id AND g.kind = 'exact'
            )"""
        )
    elif dupes == "near":
        clauses.append(
            """EXISTS (
                SELECT 1 FROM duplicate_members m
                JOIN duplicate_groups g ON g.id = m.group_id
                WHERE m.file_id = p.file_id AND g.kind = 'near'
            )"""
        )
    elif dupes == "any":
        clauses.append(
            "EXISTS (SELECT 1 FROM duplicate_members m WHERE m.file_id = p.file_id)"
        )
    elif dupes == "none":
        clauses.append(
            "NOT EXISTS (SELECT 1 FROM duplicate_members m WHERE m.file_id = p.file_id)"
        )
    return " AND ".join(clauses), params


def list_proposals(
    conn: sqlite3.Connection,
    library_id: str,
    status: str,
    limit: int,
    offset: int,
    *,
    media_type: str = "",
    confidence: str = "",
    dupes: str = "",
    needs_review: bool = False,
):
    where, extra = proposal_filters(
        status=status,
        media_type=media_type,
        confidence=confidence,
        dupes=dupes,
        needs_review=needs_review,
    )
    params: list = [library_id, *extra]
    total = conn.execute(
        f"""
        SELECT COUNT(*) AS n
        FROM proposals p
        JOIN files f ON f.id = p.file_id
        WHERE {where}
        """,
        params,
    ).fetchone()["n"]
    rows = conn.execute(
        f"""
        SELECT p.*, f.relative_path, f.media_type, f.description, f.size_bytes, f.sha256
        FROM proposals p
        JOIN files f ON f.id = p.file_id
        WHERE {where}
        ORDER BY CASE p.status WHEN 'pending' THEN 0 WHEN 'approved' THEN 1 WHEN 'applied' THEN 2 ELSE 3 END,
                 f.relative_path
        LIMIT ? OFFSET ?
        """,
        [*params, limit, offset],
    ).fetchall()
    return list(rows), int(total)


def get_proposal(conn: sqlite3.Connection, library_id: str, proposal_id: str):
    return conn.execute(
        """
        SELECT p.*, f.relative_path, f.media_type, f.description, f.size_bytes, f.sha256,
               f.exif_datetime, f.suggested_name, f.caption_model,
               f.caption_tags, f.detected_text, f.caption_confidence
        FROM proposals p
        JOIN files f ON f.id = p.file_id
        WHERE p.library_id = ? AND p.id = ?
        """,
        (library_id, proposal_id),
    ).fetchone()
