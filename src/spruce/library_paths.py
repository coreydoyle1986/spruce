"""Library folder paths typed in Settings, on a NAS or on this computer."""

import re
from pathlib import Path

_DRIVE = re.compile(r"^[A-Za-z]:")


def normalize_library_path(raw: str) -> str | None:
    """Return a clean absolute path, or None when the text is not a folder path.

    Windows drive paths keep backslashes. POSIX paths keep forward slashes.
    Parent segments are rejected on both.
    """
    text = str(raw or "").strip().strip('"').strip("'")
    if not text or "\x00" in text or "\n" in text or "\r" in text:
        return None
    if text.startswith("\\\\"):
        parts = [piece for piece in text.replace("/", "\\").split("\\") if piece]
        if len(parts) < 2 or any(piece in {".", ".."} for piece in parts):
            return None
        return "\\\\" + "\\".join(parts)
    unified = text.replace("\\", "/")
    pieces = [piece for piece in unified.split("/") if piece not in {"", "."}]
    if not pieces or any(piece == ".." for piece in pieces):
        return None
    if _DRIVE.match(pieces[0]) and len(pieces[0]) == 2:
        drive = pieces[0][0].upper() + ":"
        tail = pieces[1:]
        return drive + "\\" + "\\".join(tail) if tail else drive + "\\"
    if text.startswith("/") or text.startswith("\\"):
        return "/" + "/".join(pieces)
    return None


def path_style(raw: str) -> str:
    """windows, posix, or empty when the text is not an absolute folder path."""
    cleaned = normalize_library_path(raw)
    if cleaned is None:
        return ""
    if cleaned.startswith("\\\\") or _DRIVE.match(cleaned):
        return "windows"
    if cleaned.startswith("/"):
        return "posix"
    return ""
