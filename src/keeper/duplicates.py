import sqlite3
import uuid
import re
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

from keeper.hashing import hamming
from keeper.timeutil import utcnow

_DEFAULT_DAYS = {date(1970, 1, 1), date(1980, 1, 1), date(2000, 1, 1)}
_FILENAME_DAY = re.compile(
    r"(?P<y>\d{4})-(?P<m>\d{2})-(?P<d>\d{2})|(?:IMG|PXL)_?(?P<y2>\d{4})(?P<m2>\d{2})(?P<d2>\d{2})",
    re.IGNORECASE,
)


def _under_prefixes(relative: str, prefixes: list[str]) -> bool:
    folded = str(relative or "").casefold()
    folders = [item.rstrip("/").casefold() for item in prefixes if item]
    if not folders:
        return True
    return any(folded == folder or folded.startswith(folder + "/") for folder in folders)


def _delete_scoped_groups(conn: sqlite3.Connection, library_id: str, prefixes: list[str]) -> None:
    """Drop groups that belong only to the scanned folders. Other libraries stay."""
    groups = conn.execute(
        "SELECT id FROM duplicate_groups WHERE library_id = ?",
        (library_id,),
    ).fetchall()
    for group in groups:
        members = conn.execute(
            """
            SELECT f.relative_path
            FROM duplicate_members m
            JOIN files f ON f.id = m.file_id
            WHERE m.group_id = ?
            """,
            (group["id"],),
        ).fetchall()
        if not members or not all(_under_prefixes(row["relative_path"], prefixes) for row in members):
            continue
        conn.execute("DELETE FROM duplicate_members WHERE group_id = ?", (group["id"],))
        conn.execute("DELETE FROM duplicate_groups WHERE id = ?", (group["id"],))


def rebuild_duplicates(
    conn: sqlite3.Connection,
    household_id: str,
    library_id: str,
    threshold: int,
    prefixes: list[str] | None = None,
) -> tuple[int, int]:
    folders = [item.rstrip("/") for item in (prefixes or []) if item]
    if folders:
        _delete_scoped_groups(conn, library_id, folders)
    else:
        conn.execute("DELETE FROM duplicate_members WHERE library_id = ?", (library_id,))
        conn.execute("DELETE FROM duplicate_groups WHERE library_id = ?", (library_id,))
    rows = list(
        conn.execute(
            """
            SELECT id, sha256, phash, pixel_hash, media_type, relative_path, mtime,
                   exif_datetime, exif_make, exif_model, exif_lat, exif_lon
            FROM files
            WHERE library_id = ? AND missing = 0
            """,
            (library_id,),
        )
    )
    if folders:
        rows = [row for row in rows if _under_prefixes(row["relative_path"], folders)]
    exact = 0
    by_hash: dict[str, list] = defaultdict(list)
    photos = [row for row in rows if row["media_type"] == "photo" and row["sha256"]]
    for row in rows:
        if row["sha256"]:
            by_hash[row["sha256"]].append(row)
    for digest, members in by_hash.items():
        if len(members) < 2:
            continue
        _insert_group(
            conn,
            household_id,
            library_id,
            kind="exact",
            confidence="certain",
            detail="These files are byte-for-byte copies. The SHA-256 hashes match.",
            members=[(member, 0) for member in members],
        )
        exact += 1

    pixel_ids: set[str] = set()
    by_pixel: dict[str, list] = defaultdict(list)
    for row in photos:
        if row["pixel_hash"]:
            by_pixel[row["pixel_hash"]].append(row)
    for members in by_pixel.values():
        if len({member["sha256"] for member in members}) < 2:
            continue
        _insert_group(
            conn,
            household_id,
            library_id,
            kind="pixel",
            confidence="certain",
            detail="These photos have the same pixels. The file bytes differ.",
            members=[(member, 0) for member in members],
        )
        pixel_ids.update(member["id"] for member in members)

    photos = [row for row in rows if row["media_type"] == "photo" and row["phash"] and row["id"] not in pixel_ids]
    parent = {row["id"]: row["id"] for row in photos}
    parsed = [(row, int(row["phash"], 16)) for row in photos]

    def find(item: str) -> str:
        while parent[item] != item:
            parent[item] = parent[parent[item]]
            item = parent[item]
        return item

    def union(left: str, right: str) -> None:
        ra, rb = find(left), find(right)
        if ra != rb:
            parent[rb] = ra

    for i in range(len(parsed)):
        for j in range(i + 1, len(parsed)):
            if hamming(parsed[i][1], parsed[j][1]) <= threshold:
                union(parsed[i][0]["id"], parsed[j][0]["id"])

    clusters: dict[str, list] = defaultdict(list)
    for row, _digest in parsed:
        clusters[find(row["id"])].append(row)

    near = 0
    for members in clusters.values():
        if len(members) < 2:
            continue
        if len({member["sha256"] for member in members}) == 1:
            continue
        # Exact byte copies stay in the SHA-256 group. One of them can still anchor a look-alike.
        unique = {}
        for member in members:
            current = unique.get(member["sha256"])
            if current is None or len(str(member["relative_path"])) < len(str(current["relative_path"])):
                unique[member["sha256"]] = member
        members = list(unique.values())
        if len(members) < 2:
            continue
        keeper = min(members, key=lambda member: member["relative_path"])
        keeper_hash = int(keeper["phash"], 16)
        scored = [(member, hamming(int(member["phash"], 16), keeper_hash)) for member in members]
        _insert_group(
            conn,
            household_id,
            library_id,
            kind="near",
            confidence="similar",
            detail=(
                "These photos look alike. That is not proof they are the same picture. "
                "Burst shots and different moments can look this close."
            ),
            members=scored,
        )
        near += 1
    return exact, near


def duplicate_note(conn: sqlite3.Connection, file_id: str) -> str:
    rows = list(
        conn.execute(
            """
            SELECT g.kind, f.relative_path
            FROM duplicate_members mine
            JOIN duplicate_groups g ON g.id = mine.group_id
            JOIN duplicate_members other ON other.group_id = g.id AND other.file_id != mine.file_id
            JOIN files f ON f.id = other.file_id
            WHERE mine.file_id = ?
            ORDER BY g.kind, f.relative_path
            """,
            (file_id,),
        )
    )
    exact = [row["relative_path"] for row in rows if row["kind"] == "exact"]
    near = [row["relative_path"] for row in rows if row["kind"] == "near"]
    parts = []
    if exact:
        listed = ", ".join(exact[:5])
        parts.append(f"Exact duplicate of {listed}. Same SHA-256, so the bytes match.")
    if near:
        listed = ", ".join(near[:5])
        parts.append(
            f"Looks similar to {listed}. Visual similarity is not proof it is the same photo."
        )
    return " ".join(parts)


def purge_non_photo_groups(conn: sqlite3.Connection, library_id: str) -> None:
    """Near and pixel groups stay photo-only. Exact copies are kept for every library."""
    conn.execute(
        """
        DELETE FROM duplicate_members
        WHERE library_id = ? AND group_id IN (
            SELECT m.group_id FROM duplicate_members m
            JOIN files f ON f.id = m.file_id
            JOIN duplicate_groups g ON g.id = m.group_id
            WHERE m.library_id = ? AND f.media_type != 'photo' AND g.kind != 'exact'
        )
        """,
        (library_id, library_id),
    )
    conn.execute(
        """
        DELETE FROM duplicate_groups
        WHERE library_id = ? AND id NOT IN (SELECT group_id FROM duplicate_members)
        """,
        (library_id,),
    )


def _value(member, key, default=None):
    try:
        value = member[key]
    except (KeyError, IndexError, TypeError):
        return default
    return default if value is None else value


def _stamp(value: str) -> datetime | None:
    text = str(value or "").strip().replace("Z", "")
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y:%m:%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(text[:19] if len(text) >= 19 and fmt != "%Y-%m-%d" else text[:10], fmt)
        except ValueError:
            continue
    return None


def _filename_day(path: str) -> date | None:
    match = _FILENAME_DAY.search(str(path or ""))
    if not match:
        return None
    year = match.group("y") or match.group("y2")
    month = match.group("m") or match.group("m2")
    day = match.group("d") or match.group("d2")
    try:
        return date(int(year), int(month), int(day))
    except ValueError:
        return None


def metadata_penalties(member, now: datetime | None = None) -> int:
    """How many ways this copy's date or GPS looks wrong. Fewer is better."""
    clock = now or datetime.now(timezone.utc).replace(tzinfo=None)
    count = 0
    taken = _stamp(_value(member, "exif_datetime", ""))
    if taken is not None:
        if taken > clock:
            count += 1
        if taken.year < 1990:
            count += 1
        if taken.date() in _DEFAULT_DAYS:
            count += 1
        named = _filename_day(_value(member, "relative_path", ""))
        if named is not None and abs((taken.date() - named).days) > 1:
            count += 1
        modified = _stamp(_value(member, "mtime", ""))
        if modified is not None and taken - modified > timedelta(days=1):
            count += 1
    lat = _value(member, "exif_lat")
    lon = _value(member, "exif_lon")
    if lat is not None and lon is not None:
        if not (-90 <= float(lat) <= 90 and -180 <= float(lon) <= 180):
            count += 1
        elif float(lat) == 0 and float(lon) == 0:
            count += 1
    return count


def metadata_count(member) -> int:
    """Date, GPS, and camera each count once."""
    score = 0
    if _value(member, "exif_datetime"):
        score += 1
    if _value(member, "exif_lat") is not None and _value(member, "exif_lon") is not None:
        score += 1
    if _value(member, "exif_make") or _value(member, "exif_model"):
        score += 1
    return score


def choose_pixel_keep(members: list, now: datetime | None = None) -> str:
    """Most plausible metadata, then the richest, then the oldest, then the shortest path."""

    def rank(member) -> tuple:
        path = str(_value(member, "relative_path", ""))
        return (
            metadata_penalties(member, now),
            -metadata_count(member),
            str(_value(member, "mtime", "") or "9999"),
            len(path),
            path,
        )

    return min(members, key=rank)["file_id"]


def choose_keep(members: list) -> str:
    """Prefer a name that is not a copy, then the oldest file date."""
    def rank(member) -> tuple:
        name = str(member["relative_path"]).casefold()
        copyish = 1 if re.search(r"\(\d+\)| copy\b", name) else 0
        return (copyish, str(member["mtime"] or "9999"), name)

    return min(members, key=rank)["file_id"]


def list_duplicate_groups(conn: sqlite3.Connection, library_id: str) -> list[dict]:
    purge_non_photo_groups(conn, library_id)
    groups = list(
        conn.execute(
            """
            SELECT * FROM duplicate_groups
            WHERE library_id = ?
            ORDER BY kind, created_at, id
            """,
            (library_id,),
        )
    )
    result = []
    for group in groups:
        members = list(
            conn.execute(
                """
                SELECT m.hamming, f.relative_path, f.size_bytes, f.sha256, f.media_type,
                       f.id AS file_id, f.width, f.height, f.exif_datetime, f.mtime,
                       f.exif_make, f.exif_model, f.exif_lat, f.exif_lon
                FROM duplicate_members m
                JOIN files f ON f.id = m.file_id
                WHERE m.group_id = ?
                ORDER BY f.relative_path
                """,
                (group["id"],),
            )
        )
        result.append({"group": group, "members": members})
    return result


def _insert_group(conn, household_id, library_id, *, kind, confidence, detail, members) -> None:
    group_id = str(uuid.uuid4())
    conn.execute(
        """
        INSERT INTO duplicate_groups (
            id, household_id, library_id, kind, confidence, detail, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (group_id, household_id, library_id, kind, confidence, detail, utcnow()),
    )
    for member, distance in members:
        conn.execute(
            """
            INSERT INTO duplicate_members (
                id, group_id, household_id, library_id, file_id, hamming
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (str(uuid.uuid4()), group_id, household_id, library_id, member["id"], distance),
        )
