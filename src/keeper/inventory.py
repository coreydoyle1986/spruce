import os
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from PIL import Image, UnidentifiedImageError

from keeper.hashing import pixel_hash, phash_hex, sha256_file
from keeper.paths import resolve_under
from keeper.timeutil import utcnow

PHOTO_EXT = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".tif", ".tiff", ".bmp", ".heic", ".heif"}
EPUB_EXT = {".epub"}
VIDEO_EXT = {".mkv", ".mp4", ".avi", ".mov", ".qt", ".m4v", ".wmv", ".webm", ".mpeg", ".mpg", ".m2ts", ".3gp", ".3g2"}
DOC_EXT = {".pdf", ".txt", ".md", ".doc", ".docx", ".rtf", ".odt", ".xls", ".xlsx", ".csv", ".ppt", ".pptx"}
SUB_EXT = {".srt", ".ass", ".ssa", ".vtt", ".sub", ".idx"}

_EXIF_ORIGINAL = 36867
_EXIF_DATETIME = 306
_EXIF_MAKE = 271
_EXIF_MODEL = 272


@dataclass(frozen=True)
class IndexedFile:
    relative_path: str
    size_bytes: int
    mtime: str
    media_type: str
    extension: str
    sha256: str
    phash: str | None
    width: int | None
    height: int | None
    exif_datetime: str | None
    exif_make: str | None
    exif_model: str | None
    pixel_hash: str = ""
    exif_gps: int = 0
    exif_lat: float | None = None
    exif_lon: float | None = None
    phash_dct: str = ""
    color_sig: str = ""
    chroma: int | None = None


_VAGUE_TITLE = {"clip", "untitled", "sample", "trailer", "video", "movie", "extra", "extras", "test", "scene"}


def _named_video(parsed) -> bool:
    """A real title, even with no year. 'clip untitled' is not one."""
    title = getattr(parsed, "title", "") or ""
    words = [word for word in re.split(r"[^a-z0-9]+", title.casefold()) if word]
    return any(word not in _VAGUE_TITLE for word in words)


def classify_extension(suffix: str, parsed=None) -> str:
    ext = suffix.lower()
    kind = parsed if isinstance(parsed, str) else getattr(parsed, "kind", None)
    if ext in EPUB_EXT:
        return "book"
    if ext in PHOTO_EXT:
        return "photo"
    if ext in SUB_EXT:
        return "subtitle"
    if ext in DOC_EXT:
        return "document"
    if ext in VIDEO_EXT:
        if kind in {"movie", "tv"}:
            return kind
        if kind == "video" and not isinstance(parsed, str) and _named_video(parsed):
            return "movie"
        return "video"
    return "other"


_SKIP_DIRS = {".doyle-trash", ".spruce-trash", "@eadir", "#recycle", "@tmp"}


def _skip_dir(name: str) -> bool:
    return name.startswith(".") or name.casefold() in _SKIP_DIRS


def iter_library_files(root: Path, *, start: Path | None = None):
    """Every real file under the library. scandir, never glob, so '[' stays literal."""
    root_resolved = root.resolve()
    origin = start.resolve() if start is not None else root_resolved
    if origin != root_resolved and not origin.is_relative_to(root_resolved):
        raise ValueError("Scan folder is outside the library.")

    def walk(folder: Path):
        try:
            entries = list(os.scandir(folder))
        except OSError:
            return
        files = []
        folders = []
        for entry in entries:
            name = entry.name
            if name.startswith(".") or _skip_dir(name):
                continue
            try:
                if entry.is_symlink():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    folders.append(entry)
                elif entry.is_file(follow_symlinks=False):
                    files.append(entry)
            except OSError:
                continue
        for entry in sorted(files, key=lambda item: item.name):
            path = Path(entry.path)
            try:
                relative = path.resolve().relative_to(root_resolved).as_posix()
                resolve_under(root_resolved, relative)
            except (OSError, ValueError):
                continue
            yield path, relative
        for entry in sorted(folders, key=lambda item: item.name):
            yield from walk(Path(entry.path))

    yield from walk(origin)


def inspect_file(path: Path, relative: str, *, hashed: bool = True) -> IndexedFile:
    stat = path.stat()
    extension = Path(relative).suffix.lower()
    if Path(relative).name.casefold().endswith(".heic.qt"):
        extension = ".heic.qt"
    from keeper.media_parse import parse_media_filename

    parsed = parse_media_filename(Path(relative).name) if extension in VIDEO_EXT or extension == ".heic.qt" else None
    media_type = "video" if extension == ".heic.qt" else classify_extension(extension, parsed)
    first = relative.replace("\\", "/").split("/", 1)[0].casefold()
    if first in {"tv", "tv shows"} and media_type == "movie" and not (parsed and parsed.kind == "tv"):
        media_type = "video"
    if first in {"photos", "photo", "movies", "movie"} and media_type == "tv":
        media_type = "video"
    if relative.startswith("books/") and media_type != "book":
        media_type = "other"
    from keeper.audio_plan import AUDIOBOOK_COMPANION, AUDIOBOOK_EXT, MUSIC_COMPANION, MUSIC_EXT

    if first == "music" and extension in MUSIC_EXT | MUSIC_COMPANION:
        media_type = "music"
    if first == "audiobooks" and extension in AUDIOBOOK_EXT | AUDIOBOOK_COMPANION:
        media_type = "audiobook"
    width = height = None
    phash = exif_datetime = exif_make = exif_model = None
    pixels = ""
    dct = ""
    signature = ""
    chroma = None
    gps = 0
    lat = lon = None
    digest = ""
    if hashed:
        if media_type == "photo":
            width, height, exif_datetime, exif_make, exif_model, phash, pixels, gps, lat, lon, dct, signature, chroma = _photo_details(path)
        digest = sha256_file(path)
    return IndexedFile(
        relative_path=relative,
        size_bytes=stat.st_size,
        mtime=_iso_mtime(stat.st_mtime),
        media_type=media_type,
        extension=extension,
        sha256=digest,
        phash=phash,
        width=width,
        height=height,
        exif_datetime=exif_datetime,
        exif_make=_clean_text(exif_make),
        exif_model=_clean_text(exif_model),
        pixel_hash=pixels or "",
        exif_gps=1 if gps else 0,
        exif_lat=lat,
        exif_lon=lon,
        phash_dct=dct or "",
        color_sig=signature or "",
        chroma=chroma,
    )


def upsert_file(conn: sqlite3.Connection, settings_ids: tuple[str, str], item: IndexedFile) -> tuple[str, bool]:
    household_id, library_id = settings_ids
    existing = conn.execute(
        "SELECT id, sha256, size_bytes, mtime FROM files WHERE library_id = ? AND relative_path = ?",
        (library_id, item.relative_path),
    ).fetchone()
    now = utcnow()
    if existing:
        if item.sha256 == "" and existing["sha256"] and existing["size_bytes"] == item.size_bytes and existing["mtime"] == item.mtime:
            conn.execute(
                "UPDATE files SET missing = 0, indexed_at = ? WHERE id = ?",
                (now, existing["id"]),
            )
            return existing["id"], False
        conn.execute(
            """
            UPDATE files SET
                size_bytes = ?, mtime = ?, media_type = ?, extension = ?, sha256 = ?,
                phash = ?, width = ?, height = ?, exif_datetime = ?, exif_make = ?,
                exif_model = ?, pixel_hash = ?, exif_gps = ?, exif_lat = ?, exif_lon = ?,
                phash_dct = ?, color_sig = ?, chroma = ?, missing = 0, indexed_at = ?
            WHERE id = ?
            """,
            (
                item.size_bytes,
                item.mtime,
                item.media_type,
                item.extension,
                item.sha256,
                item.phash,
                item.width,
                item.height,
                item.exif_datetime,
                item.exif_make,
                item.exif_model,
                item.pixel_hash,
                item.exif_gps,
                item.exif_lat,
                item.exif_lon,
                item.phash_dct,
                item.color_sig,
                item.chroma,
                now,
                existing["id"],
            ),
        )
        return existing["id"], existing["sha256"] != item.sha256
    file_id = _new_id()
    conn.execute(
        """
        INSERT INTO files (
            id, household_id, library_id, relative_path, size_bytes, mtime, media_type,
            extension, sha256, phash, width, height, exif_datetime, exif_make, exif_model,
            pixel_hash, exif_gps, exif_lat, exif_lon, phash_dct, color_sig, chroma, missing, indexed_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
        """,
        (
            file_id,
            household_id,
            library_id,
            item.relative_path,
            item.size_bytes,
            item.mtime,
            item.media_type,
            item.extension,
            item.sha256,
            item.phash,
            item.width,
            item.height,
            item.exif_datetime,
            item.exif_make,
            item.exif_model,
            item.pixel_hash,
            item.exif_gps,
            item.exif_lat,
            item.exif_lon,
            item.phash_dct,
            item.color_sig,
            item.chroma,
            now,
        ),
    )
    return file_id, True


def mark_all_missing(conn: sqlite3.Connection, library_id: str) -> None:
    conn.execute("UPDATE files SET missing = 1 WHERE library_id = ?", (library_id,))


def search_files(
    conn: sqlite3.Connection,
    library_id: str,
    *,
    query: str = "",
    media_type: str = "",
    limit: int = 50,
    offset: int = 0,
) -> list[sqlite3.Row]:
    limit = max(1, min(int(limit), 100))
    offset = max(0, int(offset))
    clauses = ["library_id = ?", "missing = 0"]
    params: list = [library_id]
    if media_type:
        clauses.append("media_type = ?")
        params.append(media_type)
    if query:
        clauses.append("relative_path LIKE ? ESCAPE '\\'")
        params.append(_like(query))
    params.extend([limit, offset])
    sql = f"""
        SELECT * FROM files
        WHERE {' AND '.join(clauses)}
        ORDER BY relative_path
        LIMIT ? OFFSET ?
    """
    return list(conn.execute(sql, params))


def count_files(
    conn: sqlite3.Connection,
    library_id: str,
    *,
    query: str = "",
    media_type: str = "",
) -> int:
    clauses = ["library_id = ?", "missing = 0"]
    params: list = [library_id]
    if media_type:
        clauses.append("media_type = ?")
        params.append(media_type)
    if query:
        clauses.append("relative_path LIKE ? ESCAPE '\\'")
        params.append(_like(query))
    row = conn.execute(
        f"SELECT COUNT(*) AS n FROM files WHERE {' AND '.join(clauses)}",
        params,
    ).fetchone()
    return int(row["n"])


def _like(query: str) -> str:
    cleaned = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{cleaned}%"


def _gps_ratio(value) -> float | None:
    try:
        if isinstance(value, tuple) and len(value) == 2 and value[1]:
            return float(value[0]) / float(value[1])
        return float(value)
    except (TypeError, ValueError, ZeroDivisionError):
        return None


def _gps_degrees(value) -> float | None:
    if isinstance(value, (list, tuple)) and len(value) == 3:
        parts = [_gps_ratio(part) for part in value]
        if any(part is None for part in parts):
            return None
        return parts[0] + parts[1] / 60 + parts[2] / 3600
    return _gps_ratio(value)


def _gps_point(exif) -> tuple[float, float] | None:
    try:
        gps = exif.get_ifd(34853)
    except (AttributeError, KeyError, ValueError):
        return None
    if not gps:
        return None
    lat = _gps_degrees(gps.get(2))
    lon = _gps_degrees(gps.get(4))
    if lat is None or lon is None:
        return None
    if str(gps.get(1) or "N").upper().startswith("S"):
        lat = -abs(lat)
    if str(gps.get(3) or "E").upper().startswith("W"):
        lon = -abs(lon)
    return lat, lon


def _photo_details(path: Path):
    try:
        with Image.open(path) as image:
            width, height = image.size
            exif = image.getexif()
            raw_dt = None
            make = model = None
            gps = False
            lat = lon = None
            if exif:
                raw_dt = exif.get(_EXIF_ORIGINAL) or exif.get(_EXIF_DATETIME)
                make = exif.get(_EXIF_MAKE)
                model = exif.get(_EXIF_MODEL)
                point = _gps_point(exif)
                if point is not None:
                    lat, lon = point
                    gps = True
            pixels = pixel_hash(image) or ""
            from keeper.hashing import color_sig, dct_phash_hex, mean_chroma

            return (
                width, height, _normalize_exif_datetime(raw_dt), make, model, phash_hex(image), pixels, gps, lat, lon,
                dct_phash_hex(image), color_sig(image), mean_chroma(image),
            )
    except (UnidentifiedImageError, OSError, ValueError):
        return None, None, None, None, None, None, "", False, None, None, "", "", None


def _normalize_exif_datetime(value) -> str | None:
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    for fmt in ("%Y:%m:%d %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            parsed = datetime.strptime(text, fmt)
        except ValueError:
            continue
        return parsed.strftime("%Y-%m-%dT%H:%M:%S")
    return None


def _iso_mtime(stamp: float) -> str:
    """Keep microseconds so a same-size rewrite is still a changed file."""
    return datetime.fromtimestamp(stamp, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _clean_text(value) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text[:120] or None


def _new_id() -> str:
    import uuid

    return str(uuid.uuid4())


def library_snapshot(root: Path) -> dict[str, tuple[int, int, str]]:
    """Bytes, mtime, and hash for every real file. Used to prove originals are unchanged."""
    snapshot = {}
    for path, relative in iter_library_files(root):
        stat = path.stat()
        snapshot[relative] = (stat.st_size, stat.st_mtime_ns, sha256_file(path))
    return snapshot
