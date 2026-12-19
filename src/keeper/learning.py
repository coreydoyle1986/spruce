"""Remember filename choices on this NAS. Nothing here leaves the household database."""

import json
import re
import sqlite3
import uuid
from collections import Counter

from keeper.audit import write_audit
from keeper.errors import InvalidState
from keeper.names import caption_to_filename
from keeper.timeutil import utcnow

_STOP = {
    "photo", "image", "picture", "file", "the", "and", "with", "from", "that", "this",
    "jpg", "jpeg", "png", "img",
}


def remember_approval(conn: sqlite3.Connection, proposal_id: str) -> None:
    row = _proposal_file(conn, proposal_id)
    if row is None:
        return
    chosen = _basename(row["dest_relative_path"])
    suggested = row["suggested_name"] or ""
    outcome = "edited" if suggested and suggested != chosen else "accepted"
    _insert_feedback(conn, row, outcome=outcome, suggested_name=suggested, chosen_name=chosen)
    _refresh_rules(conn, row["household_id"], row["library_id"])


def remember_rejection(conn: sqlite3.Connection, proposal_id: str) -> None:
    row = _proposal_file(conn, proposal_id)
    if row is None:
        return
    _insert_feedback(
        conn,
        row,
        outcome="rejected",
        suggested_name=row["suggested_name"] or _basename(row["dest_relative_path"]),
        chosen_name="",
    )
    _refresh_rules(conn, row["household_id"], row["library_id"])


def rename_suggestion(conn: sqlite3.Connection, proposal_id: str, new_name: str, actor: str) -> str:
    row = _proposal_file(conn, proposal_id)
    if row is None or row["status"] != "pending":
        raise InvalidState("Only a waiting proposal can be renamed.")
    safe = caption_to_filename(new_name, row["extension"] or ".jpg")
    parent_parts = row["dest_relative_path"].replace("\\", "/").split("/")[:-1]
    updated = "/".join([*parent_parts, safe]) if parent_parts else safe
    if ".." in updated.split("/"):
        raise InvalidState("That filename is not usable.")
    now = utcnow()
    conn.execute(
        "UPDATE proposals SET dest_relative_path = ?, reason = ? WHERE id = ?",
        (
            updated,
            (row["reason"] + f" Filename edited to {safe}.")[:2000],
            proposal_id,
        ),
    )
    conn.execute(
        "UPDATE files SET suggested_name = ? WHERE id = ?",
        (safe, row["file_id"]),
    )
    _insert_feedback(
        conn,
        row,
        outcome="edited",
        suggested_name=row["suggested_name"] or _basename(row["dest_relative_path"]),
        chosen_name=safe,
    )
    _refresh_rules(conn, row["household_id"], row["library_id"])
    write_audit(
        conn,
        household_id=row["household_id"],
        library_id=row["library_id"],
        actor=actor,
        action="proposal.renamed",
        subject_type="proposal",
        subject_id=proposal_id,
        detail={"chosen_name": safe},
    )
    return safe


def style_for_prompt(conn: sqlite3.Connection, household_id: str, library_id: str) -> dict:
    rules = [
        row["rule"]
        for row in conn.execute(
            """
            SELECT rule FROM style_rules
            WHERE household_id = ? AND library_id = ?
            ORDER BY created_at, id
            LIMIT 12
            """,
            (household_id, library_id),
        )
    ]
    examples = [
        {"caption": row["caption"] or "", "filename": row["chosen_name"] or ""}
        for row in conn.execute(
            """
            SELECT caption, chosen_name FROM suggestion_feedback
            WHERE household_id = ? AND library_id = ? AND outcome IN ('accepted', 'edited')
              AND chosen_name IS NOT NULL AND chosen_name != ''
            ORDER BY created_at DESC
            LIMIT 8
            """,
            (household_id, library_id),
        )
    ]
    rejected = [
        row["suggested_name"]
        for row in conn.execute(
            """
            SELECT suggested_name FROM suggestion_feedback
            WHERE household_id = ? AND library_id = ? AND outcome = 'rejected'
              AND suggested_name IS NOT NULL AND suggested_name != ''
            ORDER BY created_at DESC
            LIMIT 6
            """,
            (household_id, library_id),
        )
    ]
    return {"rules": rules, "examples": list(reversed(examples)), "rejected": rejected}


def list_learning(conn: sqlite3.Connection, household_id: str, library_id: str) -> dict:
    return {
        "rules": list(
            conn.execute(
                """
                SELECT id, rule, created_at FROM style_rules
                WHERE household_id = ? AND library_id = ?
                ORDER BY created_at DESC
                """,
                (household_id, library_id),
            )
        ),
        "examples": list(
            conn.execute(
                """
                SELECT outcome, suggested_name, chosen_name, caption, created_at
                FROM suggestion_feedback
                WHERE household_id = ? AND library_id = ?
                ORDER BY created_at DESC
                LIMIT 40
                """,
                (household_id, library_id),
            )
        ),
    }


def clear_learning(conn: sqlite3.Connection, household_id: str, library_id: str, actor: str) -> None:
    conn.execute(
        "DELETE FROM suggestion_feedback WHERE household_id = ? AND library_id = ?",
        (household_id, library_id),
    )
    conn.execute(
        "DELETE FROM style_rules WHERE household_id = ? AND library_id = ?",
        (household_id, library_id),
    )
    write_audit(
        conn,
        household_id=household_id,
        library_id=library_id,
        actor=actor,
        action="learning.cleared",
        subject_type="household",
        subject_id=household_id,
        detail={},
    )


def render_style_prompt(style: dict | None) -> str:
    if not style:
        return ""
    lines = []
    rules = [str(rule).strip() for rule in style.get("rules") or [] if str(rule).strip()]
    if rules:
        lines.append("Naming rules from this household:")
        lines.extend(f"- {rule}" for rule in rules[:12])
    examples = style.get("examples") or []
    if examples:
        lines.append("Recent filenames this household kept:")
        for example in examples[:8]:
            caption = str(example.get("caption") or "").strip().replace("\n", " ")[:180]
            filename = str(example.get("filename") or "").strip()[:80]
            if filename:
                lines.append(f"- {caption or 'photo'} -> {filename}")
    rejected = [str(name).strip() for name in style.get("rejected") or [] if str(name).strip()]
    if rejected:
        lines.append("Do not suggest names like: " + ", ".join(rejected[:6]))
    return "\n".join(lines)


def _insert_feedback(conn, row, *, outcome: str, suggested_name: str, chosen_name: str) -> None:
    conn.execute(
        """
        INSERT INTO suggestion_feedback (
            id, household_id, library_id, file_id, outcome, suggested_name, chosen_name,
            caption, tags, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            str(uuid.uuid4()),
            row["household_id"],
            row["library_id"],
            row["file_id"],
            outcome,
            (suggested_name or "")[:180],
            (chosen_name or "")[:180],
            (row["description"] or "")[:500],
            (row["caption_tags"] or "")[:300],
            utcnow(),
        ),
    )


def _refresh_rules(conn, household_id: str, library_id: str) -> None:
    names = [
        row["chosen_name"]
        for row in conn.execute(
            """
            SELECT chosen_name FROM suggestion_feedback
            WHERE household_id = ? AND library_id = ? AND outcome IN ('accepted', 'edited')
            """,
            (household_id, library_id),
        )
        if row["chosen_name"]
    ]
    conn.execute(
        "DELETE FROM style_rules WHERE household_id = ? AND library_id = ?",
        (household_id, library_id),
    )
    rules: list[str] = []
    if names and sum(1 for name in names if _hyphenated(name)) >= max(1, len(names) // 2):
        rules.append("Prefer short lowercase hyphenated filenames.")
    counts: Counter[str] = Counter()
    for name in names:
        for token in re.split(r"[^a-z0-9]+", name.lower()):
            if len(token) >= 4 and token not in _STOP and not token.isdigit():
                counts[token] += 1
    for token, count in counts.most_common(8):
        if count >= 2:
            rules.append(f"This household uses the name \"{token}\".")
    now = utcnow()
    for rule in rules:
        conn.execute(
            """
            INSERT INTO style_rules (id, household_id, library_id, rule, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (str(uuid.uuid4()), household_id, library_id, rule, now),
        )


def _hyphenated(name: str) -> bool:
    stem = name.rsplit(".", 1)[0]
    return "-" in stem and stem.replace("-", "").isalnum() and stem.islower()


def _proposal_file(conn, proposal_id: str):
    return conn.execute(
        """
        SELECT p.id, p.status, p.dest_relative_path, p.reason, p.household_id, p.library_id,
               p.file_id, f.suggested_name, f.description, f.caption_tags, f.extension
        FROM proposals p
        JOIN files f ON f.id = p.file_id
        WHERE p.id = ?
        """,
        (proposal_id,),
    ).fetchone()


def _basename(path: str) -> str:
    return path.replace("\\", "/").rstrip("/").split("/")[-1]
