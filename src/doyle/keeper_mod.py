"""Keeper inside Doyle AI. The library stays read-only. Standalone Keeper can be restored."""

import shutil
import sqlite3
from pathlib import Path

from keeper.config import Settings, load_settings
from keeper.db import connect
from keeper.errors import ConfigError
from keeper.migrate import migrate


def load_module_settings(environ: dict[str, str] | None = None) -> Settings | None:
    import os

    env = os.environ if environ is None else environ
    if not env.get("KEEPER_LIBRARY_ROOT", "").strip():
        return None
    return load_settings(env)


def open_module(settings: Settings) -> sqlite3.Connection:
    connection = connect(settings.database_path)
    migrate(connection)
    return connection


def library_ids(settings: Settings, connection: sqlite3.Connection) -> tuple[str, str]:
    from keeper.scan import ensure_instance

    ids = ensure_instance(connection, settings)
    return ids["household_id"], ids["library_id"]


def show_bucket(relative: str) -> str:
    """The show folder under the TV library. Files in the root have no show."""
    parts = [part for part in str(relative or "").replace("\\", "/").split("/") if part]
    if parts and parts[0].casefold() in {"tv", "tv shows"}:
        parts = parts[1:]
    return parts[0] if parts else ""


def group_show_rows(rows) -> list[dict]:
    """Episode rows grouped by show folder, in the order the shows first appear."""
    groups: dict[str, dict] = {}
    order: list[str] = []
    for row in rows:
        key = show_bucket(row["relative_path"]) or "Shows"
        if key not in groups:
            groups[key] = {"key": key, "name": key, "rows": []}
            order.append(key)
        groups[key]["rows"].append(row)
    return [groups[key] for key in order]


def page_slice(rows, page: int, per_page: int = 80) -> tuple[list, int, int, int, int, int]:
    """One page of rows, plus the page number, page count, and the Showing X–Y of Z range."""
    total = len(rows)
    per_page = max(1, int(per_page))
    page_count = max(1, (total + per_page - 1) // per_page)
    page = min(max(1, int(page or 1)), page_count)
    start_index = (page - 1) * per_page
    shown = list(rows[start_index : start_index + per_page])
    start = start_index + 1 if shown else 0
    end = start_index + len(shown)
    return shown, page, page_count, start, end, total


def page_groups(groups, page: int, per_page: int = 80) -> tuple[list, int, int, int, int, int]:
    """Pages of whole shows. A show is not split just because the page is full."""
    pages: list[list] = []
    current: list = []
    count = 0
    for group in groups:
        size = len(group["rows"])
        if current and count >= per_page:
            pages.append(current)
            current = []
            count = 0
        current.append(group)
        count += size
    if current:
        pages.append(current)
    total = sum(len(group["rows"]) for group in groups)
    if not pages:
        return [], 1, 1, 0, 0, total
    page_count = len(pages)
    page = min(max(1, int(page or 1)), page_count)
    selected = pages[page - 1]
    before = sum(len(group["rows"]) for chunk in pages[: page - 1] for group in chunk)
    shown = sum(len(group["rows"]) for group in selected)
    start = before + 1 if shown else 0
    end = before + shown
    return selected, page, page_count, start, end, total


def rename_proposals(
    connection: sqlite3.Connection,
    *,
    kind: str = "",
    confidence: str = "",
    status: str = "pending",
    limit: int | None = None,
    offset: int = 0,
) -> list[sqlite3.Row]:
    """Movies, shows, and photos waiting for a named copy."""
    from keeper.fields import PLAN_VERSION

    clauses = [
        "p.status = ?",
        "f.missing = 0",
        "(f.media_type != 'book' OR p.book_json IS NULL OR p.book_json = '' OR json_extract(p.book_json, '$.plan_version') = ?)",
    ]
    params: list = [status if status in {"pending", "approved", "applied"} else "pending", PLAN_VERSION]
    if kind == "movie":
        clauses.append(
            """f.media_type != 'photo'
               AND lower(f.relative_path) NOT LIKE 'photos/%'
               AND lower(f.relative_path) NOT LIKE 'photo/%'
               AND lower(f.relative_path) NOT LIKE 'tv/%'
               AND lower(f.relative_path) NOT LIKE 'tv shows/%'
               AND lower(f.relative_path) NOT LIKE 'books/%'
               AND lower(f.relative_path) NOT LIKE 'music/%'
               AND lower(f.relative_path) NOT LIKE 'audiobooks/%'
               AND (f.media_type IN ('movie', 'video'))"""
        )
    elif kind == "tv":
        clauses.append(
            """(f.media_type = 'tv' OR f.media_type = 'video')
               AND (lower(f.relative_path) LIKE 'tv/%' OR lower(f.relative_path) LIKE 'tv shows/%')"""
        )
    elif kind == "photo":
        clauses.append(
            "(lower(f.relative_path) LIKE 'photos/%' OR lower(f.relative_path) LIKE 'photo/%' OR f.media_type = 'photo')"
        )
    elif kind in {"book", "music", "audiobook"}:
        clauses.append("f.media_type = ?")
        params.append(kind)
    else:
        clauses.append("f.media_type IN ('movie', 'tv', 'photo', 'book', 'music', 'audiobook', 'video')")
    if confidence in {"high", "review"}:
        clauses.append("p.confidence = ?")
        params.append(confidence)
    limit_sql = ""
    if limit is not None:
        limit_sql = " LIMIT ? OFFSET ?"
        params.extend([int(limit), max(0, int(offset))])
    return list(
        connection.execute(
            f"""
            SELECT p.id, p.dest_relative_path, p.reason, p.confidence, p.book_json,
                   f.id AS file_id, f.relative_path, f.media_type, f.description,
                   f.exif_datetime, f.suggested_name, f.size_bytes, f.mtime
            FROM proposals p
            JOIN files f ON f.id = p.file_id
            WHERE {' AND '.join(clauses)}
            ORDER BY f.media_type, f.relative_path
            {limit_sql}
            """,
            params,
        ).fetchall()
    )


def all_pending_ids(connection: sqlite3.Connection, *, kind: str = "", confidence: str = "") -> list[str]:
    """Every waiting suggestion, not just the ones on the current page."""
    from keeper.fields import PLAN_VERSION

    clauses = [
        "p.status = 'pending'",
        "f.missing = 0",
        "(f.media_type != 'book' OR p.book_json IS NULL OR p.book_json = '' OR json_extract(p.book_json, '$.plan_version') = ?)",
    ]
    params: list = [PLAN_VERSION]
    if kind == "movie":
        clauses.append(
            """f.media_type != 'photo'
               AND lower(f.relative_path) NOT LIKE 'photos/%'
               AND lower(f.relative_path) NOT LIKE 'photo/%'
               AND lower(f.relative_path) NOT LIKE 'tv/%'
               AND lower(f.relative_path) NOT LIKE 'tv shows/%'
               AND lower(f.relative_path) NOT LIKE 'books/%'
               AND lower(f.relative_path) NOT LIKE 'music/%'
               AND lower(f.relative_path) NOT LIKE 'audiobooks/%'
               AND (f.media_type IN ('movie', 'video'))"""
        )
    elif kind == "tv":
        clauses.append(
            """(f.media_type = 'tv' OR f.media_type = 'video')
               AND (lower(f.relative_path) LIKE 'tv/%' OR lower(f.relative_path) LIKE 'tv shows/%')"""
        )
    elif kind == "photo":
        clauses.append(
            "(lower(f.relative_path) LIKE 'photos/%' OR lower(f.relative_path) LIKE 'photo/%' OR f.media_type = 'photo')"
        )
    elif kind in {"book", "music", "audiobook"}:
        clauses.append("f.media_type = ?")
        params.append(kind)
    else:
        clauses.append("f.media_type IN ('movie', 'tv', 'photo', 'book', 'music', 'audiobook', 'video')")
    if confidence in {"high", "review"}:
        clauses.append("p.confidence = ?")
        params.append(confidence)
    rows = connection.execute(
        f"""
        SELECT p.id
        FROM proposals p
        JOIN files f ON f.id = p.file_id
        WHERE {' AND '.join(clauses)}
        ORDER BY f.media_type, f.relative_path
        """,
        params,
    ).fetchall()
    return [row["id"] for row in rows]


def pending_rename_count(connection: sqlite3.Connection) -> int:
    row = connection.execute(
        """
        SELECT COUNT(*) AS n
        FROM proposals p
        JOIN files f ON f.id = p.file_id
        WHERE p.status = 'pending' AND f.media_type IN ('movie', 'tv', 'photo', 'book', 'video')
        """
    ).fetchone()
    return int(row["n"])


def dupe_groups(connection: sqlite3.Connection, library_id: str) -> list[dict]:
    """Exact SHA-256 groups and look-alike photos. The wording comes from the scanner."""
    from keeper.duplicates import choose_keep, choose_pixel_keep, list_duplicate_groups

    groups = list_duplicate_groups(connection, library_id)
    if not groups:
        return groups
    file_ids = [member["file_id"] for item in groups for member in item["members"]]
    pending = {}
    if file_ids:
        marks = ",".join("?" for _ in file_ids)
        for row in connection.execute(
            f"""
            SELECT id, file_id, dest_relative_path FROM proposals
            WHERE status = 'pending' AND file_id IN ({marks})
            """,
            file_ids,
        ):
            pending[row["file_id"]] = row
    enriched = []
    for item in groups:
        from keeper.quality import choose_best

        keep_id = choose_best(item["members"], exact=item["group"]["kind"] == "exact")
        pixels = [(int(member["width"] or 0) * int(member["height"] or 0)) for member in item["members"]]
        sizes = [int(member["size_bytes"] or 0) for member in item["members"]]
        best_pixels = max(pixels) if pixels else 0
        best_size = max(sizes) if sizes else 0
        members = []
        for index, member in enumerate(item["members"]):
            proposal = pending.get(member["file_id"])
            members.append(
                {
                    "file_id": member["file_id"],
                    "relative_path": member["relative_path"],
                    "hamming": member["hamming"],
                    "media_type": member["media_type"],
                    "mtime": member["mtime"],
                    **file_facts(member),
                    "proposal_id": proposal["id"] if proposal else "",
                    "dest_relative_path": proposal["dest_relative_path"] if proposal else "",
                    "keep": member["file_id"] == keep_id,
                    "width": int(member["width"] or 0),
                    "height": int(member["height"] or 0),
                    "size_bytes": int(member["size_bytes"] or 0),
                    "higher_resolution": best_pixels > 0 and pixels.count(best_pixels) == 1 and pixels[index] == best_pixels,
                    "larger_file": best_size > 0 and sizes.count(best_size) == 1 and sizes[index] == best_size,
                }
            )
        enriched.append({"group": item["group"], "members": members, "keep_id": keep_id})
    return enriched


def file_facts(row) -> dict[str, str]:
    return {
        "size_label": _size_label(int(row["size_bytes"] or 0)),
        "when_label": _when_label(row["exif_datetime"], row["mtime"]),
        "dimension_label": _dimension_label(row["width"], row["height"]),
    }


def _size_label(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size / (1024 * 1024):.1f} MB"


def _when_label(exif_datetime, mtime) -> str:
    if exif_datetime:
        return "Taken " + str(exif_datetime).replace("T", " ")[:16]
    if mtime:
        return "File date " + str(mtime).replace("T", " ")[:16]
    return "Date not recorded"


def _dimension_label(width, height) -> str:
    if width and height:
        return f"{int(width)} × {int(height)}"
    return ""


def migrate_database(source: Path, module_dir: Path) -> Path:
    """Copy an existing Keeper database. The source file is not changed."""
    if not source.is_file():
        raise ConfigError("There is no Keeper database to bring in.")
    module_dir.mkdir(parents=True, exist_ok=True)
    snapshot = module_dir / "keeper-standalone.sqlite3"
    live = module_dir / "keeper.sqlite3"
    if not snapshot.exists():
        _copy_db(source, snapshot)
    if not live.exists():
        _copy_db(source, live)
    return snapshot


def rollback_database(module_dir: Path) -> None:
    """Put the module database back to the standalone snapshot."""
    snapshot = module_dir / "keeper-standalone.sqlite3"
    live = module_dir / "keeper.sqlite3"
    if not snapshot.is_file():
        raise ConfigError("There is no standalone snapshot to restore.")
    _copy_db(snapshot, live)


def _copy_db(source: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        dest.unlink()
    shutil.copy2(source, dest)
    for suffix in ("-wal", "-shm"):
        extra = Path(str(dest) + suffix)
        extra.unlink(missing_ok=True)
