"""Count real movie and episode files, and remember each scan's count."""

import os
from pathlib import Path

from keeper.samples import is_sample_file
from keeper.timeutil import utcnow

_VIDEO = {".mkv", ".mp4", ".avi", ".m4v", ".mov", ".ts", ".wmv"}


def count_video_files(root: Path) -> int:
    """Video files under root, skipping samples and anything in .doyle-trash."""
    root = root.resolve()
    if not root.is_dir():
        return 0
    total = 0
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [name for name in dirnames if name not in {".doyle-trash", ".spruce-trash"} and not name.startswith(".")]
        current = Path(dirpath)
        from keeper.trash import in_trash

        if in_trash(current):
            continue
        videos = []
        for name in filenames:
            if name.startswith("."):
                continue
            path = current / name
            if path.suffix.lower() not in _VIDEO:
                continue
            try:
                size = path.stat().st_size
            except OSError:
                continue
            videos.append((path, size))
        largest = max((size for _path, size in videos), default=0)
        for path, size in videos:
            relative = path.relative_to(root).as_posix()
            if is_sample_file(relative, size, larger_sibling=largest > size):
                continue
            total += 1
    return total


def record_video_counts(conn, scan_id: str, sources, scope: str = "") -> list[dict]:
    """Store a Movies or TV count when this scan covered that library."""
    scope = str(scope or "").strip().strip("/")
    saved = []
    when = utcnow()
    for source in sources:
        key = getattr(source, "key", "") or ""
        kind = getattr(source, "kind", "") or ""
        if key not in {"movies", "tv"} and kind not in {"movie", "tv"}:
            continue
        library_key = "tv" if key == "tv" or kind == "tv" else "movies"
        if scope and scope != library_key and not scope.startswith(library_key + "/"):
            continue
        root = source.root
        if not root.is_dir():
            continue
        count = count_video_files(root)
        conn.execute(
            """
            INSERT INTO video_counts (scan_id, library_key, video_files, counted_at)
            VALUES (?, ?, ?, ?)
            """,
            (scan_id, library_key, count, when),
        )
        saved.append({"library_key": library_key, "video_files": count, "counted_at": when})
    return saved


def video_count_line(library_key: str, count: int) -> str:
    count = int(count)
    if library_key == "tv":
        word = "episode file" if count == 1 else "episode files"
        return f"TV Shows: {count:,} {word}"
    word = "movie file" if count == 1 else "movie files"
    return f"Movies: {count:,} {word}"


def video_count_history(conn, limit: int = 12) -> list[dict]:
    rows = conn.execute(
        """
        SELECT library_key, video_files, counted_at
        FROM video_counts
        ORDER BY id DESC
        LIMIT ?
        """,
        (max(limit * 8, limit),),
    ).fetchall()
    found = []
    for row in rows:
        item = {
            "library_key": row["library_key"],
            "count": int(row["video_files"]),
            "count_text": f"{int(row['video_files']):,}",
            "when": str(row["counted_at"])[:10],
            "line": video_count_line(row["library_key"], int(row["video_files"])),
            "times": 1,
        }
        previous = found[-1] if found else None
        if previous and (previous["when"], previous["library_key"], previous["count"]) == (
            item["when"], item["library_key"], item["count"],
        ):
            previous["times"] += 1
            continue
        found.append(item)
        if len(found) >= limit:
            break
    return found
