"""Preview images cached under a data folder. The original library is never written."""

import re
import shutil
import subprocess
import sys
from io import BytesIO
from pathlib import Path

from PIL import Image, UnidentifiedImageError

from keeper.config import Settings
from keeper.paths import resolve_under

_VIDEO = {"movie", "tv", "video"}
MAX_EDGE = 320
COMPARE_EDGE = 2048
_DIGEST = re.compile(r"^[a-f0-9]{64}$")


def _register_heif() -> bool:
    try:
        from pillow_heif import register_heif_opener
    except Exception:
        return False
    register_heif_opener()
    return True


HEIF_READY = _register_heif()


def thumbnail_file(data_dir: Path, digest: str) -> Path:
    return data_dir / "thumbnails" / digest[:2] / f"{digest}.jpg"


def compare_file(data_dir: Path, digest: str) -> Path:
    return data_dir / "compares" / digest[:2] / f"{digest}.jpg"


def ensure_thumbnail(settings: Settings, relative_path: str, digest: str, media_type: str) -> Path | None:
    return cache_thumbnail(
        settings.data_dir,
        settings.library_root,
        relative_path,
        digest,
        media_type,
        settings=settings,
    )


def _thumbnail_source(library_root: Path, relative_path: str, settings):
    if settings is not None:
        try:
            from keeper.media_path import resolve_media_path

            source = resolve_media_path(settings, relative_path)
        except Exception:
            return None, library_root
        if not source.is_file():
            return None, library_root
        return source, source.parent
    try:
        source = resolve_under(library_root, relative_path)
    except Exception:
        return None, library_root
    if not source.is_file():
        return None, library_root
    return source, library_root


def cache_thumbnail(
    cache_dir: Path,
    library_root: Path,
    relative_path: str,
    digest: str,
    media_type: str,
    *,
    polite: bool = False,
    settings=None,
) -> Path | None:
    """Write a JPEG of at most 320px under cache_dir. Returns None when it cannot."""
    if not _DIGEST.fullmatch(digest or ""):
        return None
    dest = thumbnail_file(cache_dir, digest)
    if dest.is_file() and dest.stat().st_size > 0:
        return dest
    source, guard = _thumbnail_source(library_root, relative_path, settings)
    if source is None:
        return None
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    if _nested(dest, guard) or _nested(cache_dir, guard):
        return None
    if media_type == "photo":
        return _photo(source, dest, polite=polite)
    if media_type in _VIDEO:
        return _video(source, dest, polite=polite)
    return None


def placeholder_jpeg() -> bytes:
    image = Image.new("RGB", (320, 180), (239, 230, 218))
    buffer = BytesIO()
    image.save(buffer, format="JPEG", quality=70)
    return buffer.getvalue()


def _photo(source: Path, dest: Path, *, polite: bool) -> Path | None:
    if polite:
        return _photo_polite(source, dest)
    try:
        _write_photo(source, dest)
    except (UnidentifiedImageError, OSError, ValueError):
        dest.unlink(missing_ok=True)
        return None
    return dest if dest.is_file() and dest.stat().st_size > 0 else None


def _write_photo(source: Path, dest: Path, edge: int = MAX_EDGE) -> None:
    with Image.open(source) as image:
        frame = image.convert("RGB")
        frame.thumbnail((edge, edge))
        frame.save(dest, format="JPEG", quality=80)


def cache_compare(
    cache_dir: Path,
    library_root: Path,
    relative_path: str,
    digest: str,
    media_type: str,
    settings=None,
) -> Path | None:
    """A larger JPEG for the compare view, at most 2048px on the long edge."""
    if media_type != "photo" or not _DIGEST.fullmatch(digest or ""):
        return None
    dest = compare_file(cache_dir, digest)
    if dest.is_file() and dest.stat().st_size > 0:
        return dest
    source, guard = _thumbnail_source(library_root, relative_path, settings)
    if source is None:
        return None
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        _write_photo(source, dest, COMPARE_EDGE)
    except (UnidentifiedImageError, OSError, ValueError):
        dest.unlink(missing_ok=True)
        return None
    if _nested(dest, guard):
        dest.unlink(missing_ok=True)
        return None
    return dest if dest.is_file() and dest.stat().st_size > 0 else None


def _photo_polite(source: Path, dest: Path) -> Path | None:
    script = (
        "import sys\n"
        "from pathlib import Path\n"
        "from PIL import Image\n"
        "try:\n"
        "    from pillow_heif import register_heif_opener\n"
        "    register_heif_opener()\n"
        "except Exception:\n"
        "    pass\n"
        "source, dest, edge = sys.argv[1:]\n"
        "edge = int(edge)\n"
        "with Image.open(source) as image:\n"
        "    frame = image.convert('RGB')\n"
        "    frame.thumbnail((edge, edge))\n"
        "    Path(dest).parent.mkdir(parents=True, exist_ok=True)\n"
        "    frame.save(dest, format='JPEG', quality=80)\n"
    )
    result = _run_niced([sys.executable, "-c", script, str(source), str(dest), str(MAX_EDGE)], timeout=30)
    if result is None or result.returncode != 0:
        dest.unlink(missing_ok=True)
        return None
    return dest if dest.is_file() and dest.stat().st_size > 0 else None


def _video(source: Path, dest: Path, *, polite: bool) -> Path | None:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return None
    for offset in ("1", "0"):
        dest.unlink(missing_ok=True)
        command = [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-ss",
            offset,
            "-i",
            str(source),
            "-frames:v",
            "1",
            "-vf",
            f"scale={MAX_EDGE}:-1",
            str(dest),
        ]
        try:
            result = _run_niced(command, timeout=20) if polite else subprocess.run(
                command,
                capture_output=True,
                timeout=20,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            dest.unlink(missing_ok=True)
            return None
        if result is not None and result.returncode == 0 and dest.is_file() and dest.stat().st_size > 0:
            return dest
    dest.unlink(missing_ok=True)
    return None


def _run_niced(command: list[str], *, timeout: int) -> subprocess.CompletedProcess | None:
    nice = shutil.which("nice")
    argv = [nice, "-n", "10", *command] if nice else command
    try:
        return subprocess.run(argv, capture_output=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None


def warm_duplicate_thumbnails(
    conn, library_root: Path, cache_dir: Path, library_id: str, cancel=None, settings=None, prefixes=None
) -> int:
    """Build previews for duplicate files. Runs inside the scan, at low priority."""
    rows = conn.execute(
        """
        SELECT DISTINCT f.relative_path, f.sha256, f.media_type
        FROM duplicate_members m
        JOIN files f ON f.id = m.file_id
        WHERE m.library_id = ? AND f.missing = 0 AND f.sha256 != ''
          AND f.media_type IN ('photo', 'movie', 'tv', 'video')
        """,
        (library_id,),
    ).fetchall()
    folders = [str(item).rstrip("/") for item in (prefixes or []) if item]
    if folders:
        rows = [
            row
            for row in rows
            if any(
                str(row["relative_path"]).casefold() == folder.casefold()
                or str(row["relative_path"]).casefold().startswith(folder.casefold() + "/")
                for folder in folders
            )
        ]
    made = 0
    for row in rows:
        if cancel is not None and cancel.is_set():
            break
        path = cache_thumbnail(
            cache_dir,
            library_root,
            row["relative_path"],
            row["sha256"],
            row["media_type"],
            polite=True,
            settings=settings,
        )
        if path is not None:
            made += 1
    return made


def _nested(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
    except ValueError:
        return False
    return True
