"""Read capture dates from photos and QuickTime movies, then keep the earlier one.

No external decoder is required. A QuickTime or MP4 creation time lives in the
mvhd box. A photo date lives in EXIF. Epoch zero, dates before 1980, and dates
in the future are ignored.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

_QT_EPOCH = datetime(1904, 1, 1, tzinfo=timezone.utc)
_VIDEO_DATES = {".mp4", ".mov", ".qt", ".m4v"}
_EXIF_ORIGINAL = 36867
_EXIF_DIGITIZED = 36868
_EXIF_CREATED = 36868
_EXIF_DATETIME = 306


def valid_moment(moment: datetime | None, *, now: datetime | None = None) -> datetime | None:
    """Drop epoch zero, dates before 1980, and dates later than now."""
    if moment is None:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    else:
        moment = moment.astimezone(timezone.utc)
    ceiling = now or datetime.now(timezone.utc)
    if moment.timestamp() <= 0:
        return None
    if moment.year < 1980 or moment > ceiling + timedelta(days=1):
        return None
    return moment


def parse_exif_datetime(value) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    for fmt in ("%Y:%m:%d %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(text[:19], fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def photo_created(path: Path) -> datetime | None:
    """EXIF DateTimeOriginal, then CreateDate, then the file's DateTime."""
    try:
        from PIL import Image
    except Exception:
        return None
    try:
        with Image.open(path) as image:
            exif = image.getexif()
            if not exif:
                return None
            raw = exif.get(_EXIF_ORIGINAL) or exif.get(_EXIF_DIGITIZED) or exif.get(_EXIF_CREATED) or exif.get(_EXIF_DATETIME)
            if not raw:
                try:
                    ifd = exif.get_ifd(0x8769)
                except Exception:
                    ifd = {}
                raw = ifd.get(_EXIF_ORIGINAL) or ifd.get(_EXIF_DIGITIZED) or ifd.get(_EXIF_DATETIME)
    except Exception:
        return None
    return valid_moment(parse_exif_datetime(raw))


def _boxes(handle, start: int, end: int):
    cursor = start
    while cursor + 8 <= end:
        handle.seek(cursor)
        header = handle.read(8)
        if len(header) < 8:
            return
        size = int.from_bytes(header[:4], "big")
        kind = header[4:8]
        header_size = 8
        if size == 1:
            wide = handle.read(8)
            if len(wide) < 8:
                return
            size = int.from_bytes(wide, "big")
            header_size = 16
        elif size == 0:
            size = end - cursor
        if size < header_size or cursor + size > end:
            return
        yield kind, cursor + header_size, cursor + size
        cursor += size


def quicktime_created(path: Path) -> datetime | None:
    """Movie header creation time. QuickTime counts seconds from 1904-01-01."""
    try:
        size = path.stat().st_size
        with path.open("rb") as handle:
            for kind, payload, end in _boxes(handle, 0, size):
                if kind != b"moov":
                    continue
                for child, child_payload, child_end in _boxes(handle, payload, end):
                    if child != b"mvhd" or child_end - child_payload < 8:
                        continue
                    handle.seek(child_payload)
                    header = handle.read(4)
                    if len(header) < 4:
                        return None
                    version = header[0]
                    if version == 1:
                        raw = handle.read(8)
                        if len(raw) < 8:
                            return None
                        seconds = int.from_bytes(raw, "big")
                    else:
                        raw = handle.read(4)
                        if len(raw) < 4:
                            return None
                        seconds = int.from_bytes(raw, "big")
                    if seconds <= 0:
                        return None
                    return valid_moment(_QT_EPOCH + timedelta(seconds=seconds))
    except OSError:
        return None
    return None


def embedded_created(path: Path) -> datetime | None:
    suffix = path.suffix.casefold()
    if suffix in _VIDEO_DATES:
        return quicktime_created(path)
    return photo_created(path)


def file_mtime(path: Path) -> datetime | None:
    try:
        stamp = path.stat().st_mtime
    except OSError:
        return None
    if stamp <= 0:
        return None
    return valid_moment(datetime.fromtimestamp(stamp, timezone.utc))


def earliest_exact_moment(kept: Path, copies: list[Path]) -> datetime | None:
    """Earliest embedded capture date, or the earliest valid filesystem time."""
    paths = [kept, *copies]
    embedded = [moment for moment in (embedded_created(path) for path in paths) if moment]
    stamps = [moment for moment in (file_mtime(path) for path in paths) if moment]
    found = [*embedded, *stamps]
    return min(found) if found else None


def same_picture_moment(kept: Path, removed: Path) -> datetime | None:
    """Keep the kept photo's EXIF date, or the removed copy's date when the kept file has none."""
    kept_date = photo_created(kept)
    if kept_date is not None:
        return kept_date
    return photo_created(removed)


def stamp_if_earlier(path: Path, moment: datetime | None) -> bool:
    """Move the kept file back to an earlier authentic date. Never move it forward."""
    chosen = valid_moment(moment)
    if chosen is None or not path.is_file():
        return False
    current = file_mtime(path)
    if current is not None and chosen >= current:
        return False
    stamp = chosen.timestamp()
    os.utime(path, (stamp, stamp))
    return True


def planned_moment(kept: Path, removed: list[Path], *, exact: bool) -> datetime | None:
    if exact:
        return earliest_exact_moment(kept, removed)
    moment = None
    for path in removed:
        found = same_picture_moment(kept, path)
        if found is not None and (moment is None or found < moment):
            moment = found
    return moment


def preserve_kept_date(kept: Path, removed: list[Path], *, exact: bool) -> bool:
    return stamp_if_earlier(kept, planned_moment(kept, removed, exact=exact))


def disk_path(settings, relative: str) -> Path | None:
    from keeper.media_path import resolve_media_path

    try:
        path = resolve_media_path(settings, relative)
    except Exception:
        return None
    return path if path.is_file() else None


def plan_duplicate_stamp(settings, conn, removed_id: str, keep_id: str = "") -> tuple[str, str, datetime | None] | None:
    """Read dates while both copies are still on disk. The stamp is applied after the extra moves."""
    from keeper.quality import choose_best, library_kind

    removed = conn.execute("SELECT * FROM files WHERE id = ?", (removed_id,)).fetchone()
    if removed is None:
        return None
    group = conn.execute(
        """
        SELECT g.id, g.kind
        FROM duplicate_members m
        JOIN duplicate_groups g ON g.id = m.group_id
        WHERE m.file_id = ?
        ORDER BY CASE g.kind WHEN 'exact' THEN 0 WHEN 'pixel' THEN 1 ELSE 2 END
        LIMIT 1
        """,
        (removed_id,),
    ).fetchone()
    members = []
    kind_name = "exact"
    if group is not None:
        kind_name = group["kind"]
        members = list(
            conn.execute(
                """
                SELECT f.*
                FROM duplicate_members m
                JOIN files f ON f.id = m.file_id
                WHERE m.group_id = ? AND f.missing = 0
                """,
                (group["id"],),
            )
        )
    staying = [member for member in members if member["id"] != removed_id]
    if keep_id:
        chosen = next((member for member in staying if member["id"] == keep_id), None)
        if chosen is None:
            chosen = conn.execute("SELECT * FROM files WHERE id = ? AND missing = 0", (keep_id,)).fetchone()
        if chosen is None:
            return None
        keep = chosen
    elif staying:
        kind = library_kind(staying[0]["relative_path"], staying[0]["media_type"])
        chosen_id = choose_best(staying, kind, exact=kind_name == "exact")
        keep = next(member for member in staying if member["id"] == chosen_id)
    else:
        return None
    kept_path = disk_path(settings, keep["relative_path"])
    removed_path = disk_path(settings, removed["relative_path"])
    if kept_path is None or removed_path is None or kept_path.resolve() == removed_path.resolve():
        return None
    exact = bool(keep["sha256"]) and keep["sha256"] == (removed["sha256"] or "")
    if not exact and kind_name != "pixel":
        return None
    copies = [removed_path]
    if exact:
        for member in members:
            if member["id"] == keep["id"]:
                continue
            path = disk_path(settings, member["relative_path"])
            if path is not None and path.resolve() != kept_path.resolve() and path not in copies:
                copies.append(path)
    moment = planned_moment(kept_path, copies, exact=exact)
    return keep["relative_path"], keep["id"], moment


def apply_duplicate_stamp(settings, conn, plan: tuple[str, str, datetime | None] | None) -> None:
    if plan is None:
        return
    relative, keep_id, moment = plan
    path = disk_path(settings, relative)
    if path is None or not stamp_if_earlier(path, moment):
        return
    from keeper.inventory import _iso_mtime

    conn.execute("UPDATE files SET mtime = ? WHERE id = ?", (_iso_mtime(path.stat().st_mtime), keep_id))

