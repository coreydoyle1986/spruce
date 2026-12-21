"""Which folders Rename and Dupes are allowed to read.

Paths on the NAS are set in .env. Inside Docker each one is a separate read-only mount.
An empty host path turns that folder off.
"""

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class LibrarySource:
    key: str
    name: str
    kind: str
    tools: frozenset[str]
    root: Path
    host_path: str
    enabled: bool
    writable: bool = False
    dedupe_trash: bool = False

    @property
    def mounted(self) -> bool:
        return self.enabled and self.root.is_dir()


def _photos_mount_mode(env: dict[str, str]) -> str:
    """SPRUCE_LIBRARY_PHOTOS_MOUNT wins. The older KEEPER name is the fallback."""
    spruce = str(env.get("SPRUCE_LIBRARY_PHOTOS_MOUNT", "") or "").strip().lower()
    if spruce:
        return spruce
    return str(env.get("KEEPER_LIBRARY_PHOTOS_MOUNT", "") or "").strip().lower()


def photos_root_writable(root: Path | str | None) -> bool:
    """True when the Photos folder is absent, or present and actually writable.

    A Docker :ro mount can leave the environment saying rw. The filesystem flag
    and the write bit are what the banner has to follow.
    """
    if root is None:
        return True
    path = Path(root)
    if not path.exists():
        return True
    try:
        if hasattr(os, "statvfs"):
            flags = os.statvfs(path).f_flag
            readonly = getattr(os, "ST_RDONLY", 1)
            if flags & readonly:
                return False
        return os.access(path, os.W_OK)
    except OSError:
        return False


def photos_dedupe_trash(env: dict[str, str] | None = None, root: Path | str | None = None) -> bool:
    """True only when Photos is mounted read-write for exact-duplicate trash.

    This is not a general write switch. Renames and every other Photos change stay off.
    An unset mount stays read-only. An explicit rw still has to match the folder
    when that folder is on disk.
    """
    env = os.environ if env is None else env
    mode = _photos_mount_mode(env)
    if mode != "rw":
        return False
    return photos_root_writable(root)


def _library_overlay(settings) -> dict:
    """In-app library folders saved by Spruce. Missing file means use the environment."""
    import json

    data_dir = getattr(settings, "data_dir", None)
    if data_dir is None:
        return {}
    path = Path(data_dir) / "libraries.json"
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def libraries_for(settings, environ: dict[str, str] | None = None) -> list[LibrarySource]:
    env = dict(os.environ if environ is None else environ)
    overlay = _library_overlay(settings)
    if overlay:
        env["KEEPER_LIBRARIES"] = "1"
        for key in ("movies", "tv", "books", "music", "audiobooks", "photos"):
            item = overlay.get(key) if isinstance(overlay.get(key), dict) else {}
            path = str(item.get("path") or "").strip()
            if path:
                env[f"KEEPER_LIBRARY_{key.upper()}_ROOT"] = path
                env[f"KEEPER_LIBRARY_{key.upper()}_HOST"] = str(item.get("host") or path)
            if item.get("writable"):
                env[f"KEEPER_LIBRARY_{key.upper()}_WRITABLE"] = "1"
                if key == "photos":
                    env["KEEPER_LIBRARY_PHOTOS_MOUNT"] = "rw"
            elif "writable" in item:
                env[f"KEEPER_LIBRARY_{key.upper()}_WRITABLE"] = "0"
    if env.get("KEEPER_LIBRARIES", "").strip() != "1":
        host = _clean(env.get("KEEPER_LIBRARY_HOST", ""))
        return [
            LibrarySource(
                key="",
                name=settings.library_name,
                kind="mixed",
                tools=frozenset({"rename", "dupe"}),
                root=settings.library_root,
                host_path=host,
                enabled=True,
                writable=False,
            )
        ]
    movies_host = _clean(env.get("KEEPER_LIBRARY_MOVIES_HOST", "")) or _clean(env.get("KEEPER_LIBRARY_HOST", ""))
    specs = (
        (
            "movies",
            "Movies",
            "movie",
            frozenset({"rename"}),
            env.get("KEEPER_LIBRARY_MOVIES_ROOT", "/libraries/movies"),
            movies_host,
        ),
        (
            "tv",
            "TV Shows",
            "tv",
            frozenset({"rename"}),
            env.get("KEEPER_LIBRARY_TV_ROOT", "/libraries/tv"),
            _clean(env.get("KEEPER_LIBRARY_TV_HOST", "")),
        ),
        (
            "photos",
            "Photos",
            "photo",
            frozenset({"dupe"}),
            env.get("KEEPER_LIBRARY_PHOTOS_ROOT", "/libraries/photos"),
            _clean(env.get("KEEPER_LIBRARY_PHOTOS_HOST", "")),
        ),
        (
            "books",
            "Books",
            "book",
            frozenset({"rename"}),
            env.get("KEEPER_LIBRARY_BOOKS_ROOT", "/libraries/books"),
            _clean(env.get("KEEPER_LIBRARY_BOOKS_HOST", "")) or _clean(env.get("KEEPER_LIBRARY_BOOKS", "")),
        ),
        (
            "music",
            "Music",
            "music",
            frozenset({"rename"}),
            env.get("KEEPER_LIBRARY_MUSIC_ROOT", "/libraries/music"),
            _clean(env.get("KEEPER_LIBRARY_MUSIC_HOST", "")),
        ),
        (
            "audiobooks",
            "Audiobooks",
            "audiobook",
            frozenset({"rename"}),
            env.get("KEEPER_LIBRARY_AUDIOBOOKS_ROOT", "/libraries/audiobooks"),
            _clean(env.get("KEEPER_LIBRARY_AUDIOBOOKS_HOST", "")),
        ),
    )
    found = []
    for key, name, kind, tools, root, host in specs:
        flag = f"KEEPER_LIBRARY_{key.upper()}_WRITABLE"
        writable = kind != "photo" and env.get(flag, "").strip() == "1"
        found.append(
            LibrarySource(
                key=key,
                name=name,
                kind=kind,
                tools=tools,
                root=Path(root),
                host_path=host,
                enabled=bool(host),
                writable=writable,
                dedupe_trash=kind == "photo" and photos_dedupe_trash(env, root),
            )
        )
    return found


def libraries_for_tool(settings, tool: str, environ: dict[str, str] | None = None) -> list[LibrarySource]:
    chosen = [item for item in libraries_for(settings, environ) if item.enabled]
    if tool in {"rename", "dupe"}:
        chosen = [item for item in chosen if tool in item.tools]
    return chosen


_ACTIVITY = {
    "listing": "Counting the files.",
    "names": "Reading names.",
    "rescan": "Looking up every file again.",
    "hashing": "Checking files.",
    "duplicates": "Comparing copies.",
}


def scan_target_names(tool: str, scope: str, sources: list[LibrarySource]) -> str:
    """Plain phrase such as 'Movies and TV Shows' or 'Movies only'."""
    scope = str(scope or "").strip().strip("/")
    if scope:
        key = scope.split("/", 1)[0]
        match = next((item for item in sources if item.key == key), None)
        if match:
            return f"{match.name} only"
        return "the chosen folder"
    named = [item.name for item in sources if item.enabled and item.key and (not tool or tool in item.tools)]
    if not named:
        return "the library"
    if len(named) == 1:
        return f"{named[0]} only"
    if len(named) == 2:
        return f"{named[0]} and {named[1]}"
    return ", ".join(named[:-1]) + ", and " + named[-1]


def describe_scan(scan, sources: list[LibrarySource]) -> dict:
    tool = scope = stage = status = started = finished = ""
    seen = total = 0
    if scan is not None:
        keys = set(scan.keys())
        tool = scan["tool"] if "tool" in keys else ""
        scope = scan["scope"] or ""
        stage = scan["stage"] or ""
        status = scan["status"] or ""
        started = scan["started_at"] or ""
        finished = scan["finished_at"] if "finished_at" in keys else ""
        seen = int(scan["files_seen"] or 0)
        total = int(scan["files_total"] or 0) if "files_total" in keys else 0
    target = scan_target_names(tool, scope, sources)
    if status == "running" and stage == "rescan":
        headline = f"Rescanning {target}."
    elif status == "running":
        headline = f"Scanning {target}."
    elif status == "interrupted":
        headline = f"The last scan of {target} stopped. It did not start again."
    elif status == "failed":
        headline = f"The scan of {target} stopped with a problem."
    else:
        headline = f"The last scan of {target} is done."
    stalled = False
    if status == "running" and seen == 0 and started:
        from datetime import datetime, timedelta, timezone

        try:
            moment = datetime.strptime(started, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        except ValueError:
            moment = None
        if moment is not None and datetime.now(timezone.utc) - moment > timedelta(seconds=60):
            stalled = True
    elapsed = ""
    if started:
        from datetime import datetime, timezone

        try:
            began = datetime.strptime(started, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
            end = datetime.now(timezone.utc)
            if status != "running" and finished:
                end = datetime.strptime(finished, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
            seconds = max(0, int((end - began).total_seconds()))
            elapsed = f"{seconds // 60}m {seconds % 60}s"
        except ValueError:
            elapsed = ""
    return {
        "headline": headline,
        "activity": _ACTIVITY.get(stage, ""),
        "stalled": stalled,
        "target": target,
        "elapsed": elapsed,
        "seen": seen,
        "total": total,
    }


def _clean(value: str) -> str:
    text = str(value or "").strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in {'"', "'"}:
        text = text[1:-1].strip()
    return text
