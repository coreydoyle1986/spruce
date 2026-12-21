import sqlite3
import uuid
import re
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

from keeper.hashing import aspect_close, color_similarity, hamming, same_color_mode
from keeper.quality import choose_best, library_kind, quality_reason
from keeper.timeutil import utcnow

_LOOK_DHASH = 8
_LOOK_PHASH = 10
_LOOK_ASPECT = 0.08
_LOOK_COLOR = 0.75
_SURE_DHASH = 4
_SURE_PHASH = 6
_SURE_ASPECT = 0.02
_SURE_COLOR = 0.80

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
            SELECT id, sha256, phash, phash_dct, color_sig, chroma, pixel_hash, media_type, relative_path, mtime,
                   size_bytes, width, height, exif_datetime, exif_make, exif_model, exif_lat, exif_lon
            FROM files
            WHERE library_id = ? AND missing = 0
            """,
            (library_id,),
        )
    )
    if folders:
        rows = [row for row in rows if _under_prefixes(row["relative_path"], folders)]
    exact = 0
    by_hash: dict[tuple[str, str], list] = defaultdict(list)
    photos = [row for row in rows if _photos_library(row) and row["sha256"]]
    for row in rows:
        if row["sha256"]:
            by_hash[(row["sha256"], _library_bucket(row["relative_path"]))].append(row)
    for (_digest, _bucket), members in by_hash.items():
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
        if not all(same_color_mode(_chroma(members[0]), _chroma(member)) for member in members[1:]):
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

    photos = [row for row in photos if row["phash"] and row["id"] not in pixel_ids]
    ordered = sorted(photos, key=lambda row: row["relative_path"])
    clusters: list[list] = []
    for row in ordered:
        placed = False
        for cluster in clusters:
            if all(_looks_alike(row, member, strict=False) for member in cluster):
                cluster.append(row)
                placed = True
                break
        if not placed:
            clusters.append([row])

    near = 0
    for members in clusters:
        if len(members) < 2:
            continue
        if len({member["sha256"] for member in members}) == 1:
            continue
        unique = {}
        for member in members:
            current = unique.get(member["sha256"])
            if current is None or len(str(member["relative_path"])) < len(str(current["relative_path"])):
                unique[member["sha256"]] = member
        members = list(unique.values())
        if len(members) < 2:
            continue
        certain = _certain_resize(members)
        anchor = members[0]
        anchor_hash = int(anchor["phash"], 16)
        scored = [(member, hamming(int(member["phash"], 16), anchor_hash)) for member in members]
        _insert_group(
            conn,
            household_id,
            library_id,
            kind="near",
            confidence="certain" if certain else "similar",
            detail=(
                "These photos are the same picture at different sizes."
                if certain
                else (
                    "These photos look alike. That is not proof they are the same picture. "
                    "Burst shots and different moments can look this close."
                )
            ),
            members=scored,
        )
        near += 1
    return exact, near


def _library_bucket(relative: str) -> str:
    return str(relative or "").replace("\\", "/").split("/", 1)[0].casefold()


def _photos_library(row) -> bool:
    path = str(row["relative_path"] or "").replace("\\", "/").casefold()
    return path == "photos" or path.startswith("photos/") or path.startswith("photo/")


def _hash_int(value) -> int | None:
    text = str(value or "")
    if len(text) != 16:
        return None
    try:
        return int(text, 16)
    except ValueError:
        return None


def _chroma(row):
    try:
        return row["chroma"]
    except (KeyError, IndexError, TypeError):
        return None


def _looks_alike(left, right, *, strict: bool) -> bool:
    if not same_color_mode(_chroma(left), _chroma(right)):
        return False
    left_d = _hash_int(left["phash"])
    right_d = _hash_int(right["phash"])
    if left_d is None or right_d is None:
        return False
    dhash_limit = _SURE_DHASH if strict else _LOOK_DHASH
    if hamming(left_d, right_d) > dhash_limit:
        return False
    left_p = _hash_int(left["phash_dct"] if "phash_dct" in left.keys() else "")
    right_p = _hash_int(right["phash_dct"] if "phash_dct" in right.keys() else "")
    if left_p is not None and right_p is not None:
        if hamming(left_p, right_p) > (_SURE_PHASH if strict else _LOOK_PHASH):
            return False
    aspect = _SURE_ASPECT if strict else _LOOK_ASPECT
    if not aspect_close(left["width"], left["height"], right["width"], right["height"], aspect):
        return False
    left_sig = str(left["color_sig"] if "color_sig" in left.keys() else "")
    right_sig = str(right["color_sig"] if "color_sig" in right.keys() else "")
    if left_sig and right_sig:
        if color_similarity(left_sig, right_sig) < (_SURE_COLOR if strict else _LOOK_COLOR):
            return False
    return True


def _certain_resize(members: list) -> bool:
    if len(members) < 2:
        return False
    if not all(_looks_alike(members[0], member, strict=True) for member in members[1:]):
        return False
    if not all(_looks_alike(left, right, strict=True) for index, left in enumerate(members) for right in members[index + 1 :]):
        return False
    pixels = [int(member["width"] or 0) * int(member["height"] or 0) for member in members]
    if max(pixels) <= 0 or min(pixels) <= 0:
        return False
    # Same picture at a clearly higher resolution. Same-size recompressions stay a review.
    return max(pixels) >= min(pixels) * 1.35


def certain_extras(conn, library_id: str, prefixes: list[str] | None = None) -> list[tuple]:
    """Lower-quality copies from exact, pixel, and certain-resize groups."""
    folders = [item.rstrip("/") for item in (prefixes or []) if item]
    groups = list_duplicate_groups(conn, library_id)
    extras = []
    for item in groups:
        group = item["group"]
        members = item["members"]
        if folders and not all(_under_prefixes(member["relative_path"], folders) for member in members):
            continue
        certain = group["kind"] in {"exact", "pixel"} or (
            group["kind"] == "near" and group["confidence"] == "certain"
        )
        if not certain or len(members) < 2:
            continue
        kind = library_kind(members[0]["relative_path"], members[0]["media_type"])
        winner_id = choose_best(members, kind, exact=group["kind"] == "exact")
        winner = next(member for member in members if member["file_id"] == winner_id)
        for member in members:
            if member["file_id"] == winner_id:
                continue
            reason = quality_reason(winner, member, kind)
            label = "Exact copy" if group["kind"] == "exact" else "Lower quality"
            extras.append(
                (
                    {
                        "id": member["file_id"],
                        "relative_path": member["relative_path"],
                        "sha256": member["sha256"],
                    },
                    f"Quarantine: {label} · Remove. {reason}.",
                )
            )
    return extras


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
