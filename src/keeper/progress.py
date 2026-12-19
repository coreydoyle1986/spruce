"""Real completion for a bar, and the line shown after photo duplicates are removed."""


def percent_complete(done: int, total: int | None) -> int | None:
    """0–100 from done/total. None when the total is not known yet."""
    if total is None:
        return None
    total = int(total)
    if total <= 0:
        return None
    done = int(done or 0)
    if done < 0:
        done = 0
    if done > total:
        done = total
    return int(round(100 * done / total))


def duplicate_removal_summary(removed: int, remaining: int) -> str:
    """'34 duplicates removed, 1,456 photos remaining'."""
    return (
        f"{_count(removed, 'duplicate', 'duplicates')} removed, "
        f"{_count(remaining, 'photo', 'photos')} remaining"
    )


def photos_remaining(conn, library_id: str | None) -> int:
    """Photo and video files still in Photos, not the trash."""
    params: list = []
    library = ""
    if library_id:
        library = "AND library_id = ?"
        params.append(library_id)
    row = conn.execute(
        f"""
        SELECT COUNT(*) FROM files
        WHERE missing = 0
          AND media_type IN ('photo', 'video')
          {library}
          AND (relative_path = 'photos' OR relative_path LIKE 'photos/%')
          AND relative_path NOT LIKE '%/.doyle-trash/%'
          AND relative_path NOT LIKE '%/.spruce-trash/%'
        """,
        params,
    ).fetchone()
    return int(row[0])


def subs_job_summary(removed: int, failed: int) -> str:
    word = "folder" if int(removed) == 1 else "folders"
    return f"Moved subs for {int(removed)} {word}, {int(failed)} failed"


def count_label(verb: str, total: int, singular: str, plural: str) -> str:
    """'Renaming 12 files' — the words sit outside the bar."""
    word = singular if int(total) == 1 else plural
    return f"{verb} {int(total)} {word}"


def scan_label(scan, sources) -> str:
    """'Scanning Movies' for a scan the user started."""
    if scan is None:
        return ""
    from keeper.libraries import scan_target_names

    target = scan_target_names(str(_field(scan, "tool", "") or ""), str(_field(scan, "scope", "") or ""), sources)
    if target.endswith(" only"):
        target = target[: -len(" only")]
    current = str(_field(scan, "current_path", "") or "")
    if current.startswith("Checking ") and "shows" in current:
        return current
    stage = str(_field(scan, "stage", "") or "")
    name = current.replace("\\", "/").rsplit("/", 1)[-1] if current else ""
    if stage == "hashing":
        done = int(_field(scan, "files_hashed", 0) or 0)
        total = int(_field(scan, "hash_total", 0) or 0)
        count = f"{done} of {total}" if total else str(done)
        line = f"Checking {target}: hashed {count}"
        return f"{line}. {name}" if name else line
    if stage in {"names", "rescan"}:
        done = int(_field(scan, "files_seen", 0) or 0)
        total = int(_field(scan, "files_total", 0) or 0)
        verb = "Looking up" if stage == "rescan" else "Reading"
        line = f"{verb} {target}"
        if total:
            line = f"{line}: {done} of {total}"
        return f"{line}. {name}" if name else line
    if stage == "listing":
        return f"Counting {target}"
    return f"Scanning {target}"


def scan_meter(scan) -> dict:
    """Which counter the scan bar should use. Listing has no total yet."""
    if scan is None:
        return {"done": 0, "total": 0, "percent": None}
    stage = str(_field(scan, "stage", "") or "")
    if stage == "hashing":
        done = int(_field(scan, "files_hashed", 0) or 0)
        total = int(_field(scan, "hash_total", 0) or 0)
    elif stage in {"names", "rescan"}:
        done = int(_field(scan, "files_seen", 0) or 0)
        total = int(_field(scan, "files_total", 0) or 0)
    elif stage == "done":
        total = int(_field(scan, "files_total", 0) or 0)
        done = total
    else:
        return {"done": 0, "total": 0, "percent": None}
    return {"done": done, "total": total, "percent": percent_complete(done, total)}


def _count(count: int, singular: str, plural: str) -> str:
    word = singular if int(count) == 1 else plural
    return f"{int(count):,} {word}"


def _field(scan, name: str, default):
    try:
        value = scan[name]
    except (KeyError, IndexError, TypeError):
        return default
    return default if value is None else value
