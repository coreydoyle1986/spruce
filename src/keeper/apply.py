import sqlite3
import uuid
from collections.abc import Callable
from pathlib import Path

from keeper.audit import write_audit
from keeper.config import Settings
from keeper.db import transaction
from keeper.errors import (
    HashMismatch,
    InvalidState,
    NotApproved,
    OutputConflict,
    PathSafetyError,
    SourceChanged,
)
from keeper.hashing import sha256_file
from keeper.paths import prune_empty_dirs, resolve_under, unlink_output
from keeper.timeutil import utcnow


def accept_name(conn: sqlite3.Connection, proposal_id: str, actor: str) -> None:
    """Mark a suggestion approved without copying or renaming the file."""
    with transaction(conn):
        prop = _require(conn, proposal_id)
        if prop["status"] != "pending":
            raise InvalidState("Only a waiting suggestion can be approved.")
        conn.execute(
            "UPDATE proposals SET status = 'approved', decided_at = ? WHERE id = ?",
            (utcnow(), proposal_id),
        )
        write_audit(
            conn,
            household_id=prop["household_id"],
            library_id=prop["library_id"],
            actor=actor,
            action="proposal.approved",
            subject_type="proposal",
            subject_id=proposal_id,
            detail={"dest": prop["dest_relative_path"], "kept": "in place"},
        )


def approve(conn: sqlite3.Connection, settings: Settings, proposal_id: str, actor: str, **copy_kwargs) -> dict:
    with transaction(conn):
        prop = _require(conn, proposal_id)
        if prop["status"] != "pending":
            raise InvalidState("Only a waiting proposal can be approved.")
        conn.execute(
            "UPDATE proposals SET status = 'approved', decided_at = ? WHERE id = ?",
            (utcnow(), proposal_id),
        )
        write_audit(
            conn,
            household_id=prop["household_id"],
            library_id=prop["library_id"],
            actor=actor,
            action="proposal.approved",
            subject_type="proposal",
            subject_id=proposal_id,
            detail={"dest": prop["dest_relative_path"]},
        )
    try:
        applied = apply_approved(conn, settings, proposal_id, actor, **copy_kwargs)
    except Exception as exc:
        write_audit(
            conn,
            household_id=prop["household_id"],
            library_id=prop["library_id"],
            actor=actor,
            action="copy.failed",
            subject_type="proposal",
            subject_id=proposal_id,
            detail={"error": exc.__class__.__name__},
        )
        raise
    from keeper.learning import remember_approval

    remember_approval(conn, proposal_id)
    return applied


def apply_approved(
    conn: sqlite3.Connection,
    settings: Settings,
    proposal_id: str,
    actor: str,
    *,
    writer: Callable[[Path, Path], None] | None = None,
) -> dict:
    prop = _require(conn, proposal_id)
    if prop["status"] == "applied":
        raise InvalidState("This proposal is already copied.")
    if prop["status"] != "approved":
        raise NotApproved("Nothing is copied until you approve it.")
    file_row = conn.execute("SELECT * FROM files WHERE id = ?", (prop["file_id"],)).fetchone()
    if file_row is None or file_row["missing"]:
        raise SourceChanged("The original file is no longer in the library.")
    from keeper.media_path import resolve_media_path

    src = resolve_media_path(settings, file_row["relative_path"])
    dest = resolve_under(settings.output_root, prop["dest_relative_path"])
    from keeper.media_path import assert_not_media_write

    assert_not_media_write(settings, dest)
    fresh = sha256_file(src)
    stored = file_row["sha256"] or ""
    proposed = prop["source_sha256"] or ""
    if stored and stored != fresh:
        raise SourceChanged("The original file changed after this proposal was made. Scan again.")
    if proposed and proposed != fresh:
        raise SourceChanged("The original file changed after this proposal was made. Scan again.")
    if not stored or not proposed:
        with transaction(conn):
            if not stored:
                conn.execute("UPDATE files SET sha256 = ? WHERE id = ?", (fresh, file_row["id"]))
            if not proposed:
                conn.execute(
                    "UPDATE proposals SET source_sha256 = ? WHERE id = ?",
                    (fresh, proposal_id),
                )
    if dest.exists():
        if sha256_file(dest) != fresh:
            raise OutputConflict("The output path already has a different file. Nothing was overwritten.")
        actual = fresh
    else:
        actual = copy_and_verify(src, dest, fresh, settings.output_root, writer=writer)
    now = utcnow()
    copy_id = str(uuid.uuid4())
    with transaction(conn):
        current = _require(conn, proposal_id)
        if current["status"] != "approved":
            raise InvalidState("The proposal changed before the copy could be recorded.")
        conn.execute(
            """
            INSERT INTO applied_copies (
                id, proposal_id, household_id, library_id, file_id,
                dest_relative_path, sha256, size_bytes, applied_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                copy_id,
                proposal_id,
                prop["household_id"],
                prop["library_id"],
                prop["file_id"],
                prop["dest_relative_path"],
                actual,
                dest.stat().st_size,
                now,
            ),
        )
        conn.execute(
            "UPDATE proposals SET status = 'applied', applied_at = ? WHERE id = ?",
            (now, proposal_id),
        )
        write_audit(
            conn,
            household_id=prop["household_id"],
            library_id=prop["library_id"],
            actor=actor,
            action="copy.applied",
            subject_type="proposal",
            subject_id=proposal_id,
            detail={"dest": prop["dest_relative_path"], "sha256": actual, "copy_id": copy_id},
        )
    return {"proposal_id": proposal_id, "dest": prop["dest_relative_path"], "sha256": actual}


def copy_and_verify(
    src: Path,
    dest: Path,
    expected_sha: str,
    output_root: Path,
    *,
    writer: Callable[[Path, Path], None] | None = None,
    chunk_size: int = 1024 * 1024,
) -> str:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if writer is not None:
        writer(src, dest)
    else:
        with src.open("rb") as incoming, dest.open("xb") as outgoing:
            while True:
                block = incoming.read(chunk_size)
                if not block:
                    break
                outgoing.write(block)
    actual = sha256_file(dest)
    if actual != expected_sha:
        unlink_output(output_root, dest)
        prune_empty_dirs(output_root, dest.parent)
        raise HashMismatch("The copy does not match the original SHA-256. The copy was removed.")
    return actual


def reject(conn: sqlite3.Connection, proposal_id: str, actor: str) -> None:
    with transaction(conn):
        prop = _require(conn, proposal_id)
        if prop["status"] != "pending":
            raise InvalidState("Only a waiting proposal can be rejected.")
        conn.execute(
            "UPDATE proposals SET status = 'rejected', decided_at = ? WHERE id = ?",
            (utcnow(), proposal_id),
        )
        write_audit(
            conn,
            household_id=prop["household_id"],
            library_id=prop["library_id"],
            actor=actor,
            action="proposal.rejected",
            subject_type="proposal",
            subject_id=proposal_id,
            detail={},
        )
        from keeper.learning import remember_rejection

        remember_rejection(conn, proposal_id)


def undo(conn: sqlite3.Connection, settings: Settings, proposal_id: str, actor: str) -> None:
    prop = _require(conn, proposal_id)
    if prop["status"] == "approved":
        with transaction(conn):
            current = _require(conn, proposal_id)
            if current["status"] != "approved":
                raise InvalidState("This approval was already finished.")
            conn.execute(
                "UPDATE proposals SET status = 'pending', decided_at = NULL WHERE id = ?",
                (proposal_id,),
            )
            write_audit(
                conn,
                household_id=prop["household_id"],
                library_id=prop["library_id"],
                actor=actor,
                action="proposal.reopened",
                subject_type="proposal",
                subject_id=proposal_id,
                detail={"reason": "Approval undone before a copy was kept."},
            )
        return
    if prop["status"] != "applied":
        raise InvalidState("There is no copy to undo.")
    copy_row = conn.execute(
        """
        SELECT * FROM applied_copies
        WHERE proposal_id = ? AND undone_at IS NULL
        ORDER BY applied_at DESC LIMIT 1
        """,
        (proposal_id,),
    ).fetchone()
    if copy_row is None:
        raise InvalidState("There is no recorded copy to undo.")
    dest = resolve_under(settings.output_root, copy_row["dest_relative_path"])
    from keeper.media_path import assert_not_media_write

    assert_not_media_write(settings, dest)
    if dest.exists():
        if sha256_file(dest) != copy_row["sha256"]:
            raise HashMismatch(
                "The output file no longer matches the verified copy. It was left in place."
            )
        unlink_output(settings.output_root, dest)
        prune_empty_dirs(settings.output_root, dest.parent)
    with transaction(conn):
        now = utcnow()
        conn.execute(
            "UPDATE applied_copies SET undone_at = ? WHERE id = ?",
            (now, copy_row["id"]),
        )
        conn.execute(
            """
            UPDATE proposals
            SET status = 'pending', applied_at = NULL, decided_at = NULL
            WHERE id = ?
            """,
            (proposal_id,),
        )
        write_audit(
            conn,
            household_id=prop["household_id"],
            library_id=prop["library_id"],
            actor=actor,
            action="copy.undone",
            subject_type="proposal",
            subject_id=proposal_id,
            detail={"dest": copy_row["dest_relative_path"], "sha256": copy_row["sha256"]},
        )


def reopen(conn: sqlite3.Connection, proposal_id: str, actor: str) -> None:
    with transaction(conn):
        prop = _require(conn, proposal_id)
        if prop["status"] != "rejected":
            raise InvalidState("Only a rejected proposal can be reopened.")
        conn.execute(
            "UPDATE proposals SET status = 'pending', decided_at = NULL WHERE id = ?",
            (proposal_id,),
        )
        write_audit(
            conn,
            household_id=prop["household_id"],
            library_id=prop["library_id"],
            actor=actor,
            action="proposal.reopened",
            subject_type="proposal",
            subject_id=proposal_id,
            detail={},
        )


def _require(conn: sqlite3.Connection, proposal_id: str):
    prop = conn.execute("SELECT * FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
    if prop is None:
        raise InvalidState("No proposal with that id.")
    if not _safe_id(proposal_id):
        raise PathSafetyError("Proposal id is not valid.")
    return prop


def _safe_id(value: str) -> bool:
    return bool(value) and len(value) <= 80 and all(ch.isalnum() or ch == "-" for ch in value)
