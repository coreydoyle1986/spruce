"""Safe output names. Originals are never renamed; this only shapes the copy path."""

import re
from pathlib import PurePosixPath

_FORBIDDEN = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED = re.compile(r"(?i)^(con|prn|aux|nul|com[1-9]|lpt[1-9])$")
_EXT = re.compile(r"^\.[A-Za-z0-9]{1,8}$")
_MAX_RELATIVE = 180


_DIRTY = re.compile(r"[{}\[\]]|('key'|\"key\")|/series/|OL\d+L")


def usable_text(value) -> str:
    """A name that is safe to put in a path or write into a book. A dict repr is not."""
    if not isinstance(value, str):
        return ""
    text = " ".join(value.replace("\u2019", "'").replace("\u2018", "'").split()).strip()
    if not text or _DIRTY.search(text):
        return ""
    if text[0] in "{[":
        return ""
    return text


def destination_ok(relative: str) -> bool:
    """Reject empty pieces, braces, and Open Library record ids in a suggestion path."""
    text = str(relative or "").replace("\\", "/")
    if not text or len(text.encode("utf-8")) > 1024 or _DIRTY.search(text):
        return False
    parts = text.split("/")
    if any(part.strip() in {"", ".", ".."} for part in parts):
        return False
    if any(len(part.encode("utf-8")) > 255 for part in parts):
        return False
    return True


def fit_component(value: str, limit: int = 255) -> str:
    """Keep a path component within a byte limit, including the year and extension."""
    text = sanitize_segment(value, limit=limit)
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text
    match = re.search(r"(\s\((?:19|20)\d{2}\))(\.[A-Za-z0-9]{1,8})?$", text)
    suffix = match.group(0) if match else ""
    if not suffix:
        stem, ext = _split_ext(text)
        suffix = ext
        head = stem
    else:
        head = text[: -len(suffix)]
    budget = max(1, limit - len(suffix.encode("utf-8")))
    encoded = head.encode("utf-8")[:budget]
    while encoded and encoded[-1] & 0xC0 == 0x80:
        encoded = encoded[:-1]
    trimmed = encoded.decode("utf-8", errors="ignore").rstrip(" .-") or "Untitled"
    return f"{trimmed}{suffix}"


def trim_dangling(text: str) -> str:
    """Drop a trailing comma, dash, or open parenthesis left by a cut title."""
    cleaned = " ".join(str(text or "").split()).strip()
    if cleaned.startswith("(") and cleaned.count("(") > cleaned.count(")"):
        cleaned = cleaned[1:].lstrip()
    if cleaned.startswith("[") and cleaned.count("[") > cleaned.count("]"):
        cleaned = cleaned[1:].lstrip()
    cleaned = cleaned.rstrip(" .,;:–—-")
    while cleaned.count("(") > cleaned.count(")") and "(" in cleaned[1:]:
        cut = cleaned.rfind("(")
        cleaned = cleaned[:cut].rstrip(" .,;:–—-")
    while cleaned.startswith(")") or cleaned.count(")") > cleaned.count("("):
        if ")" not in cleaned:
            break
        cleaned = cleaned[cleaned.find(")") + 1 :].lstrip(" .,;:–—-")
    return cleaned.strip()


def sanitize_segment(value: str, limit: int = 80) -> str:
    text = str(value).replace("/", " ").replace("\\", " ").replace("{", " ").replace("}", " ").replace("[", " ").replace("]", " ")
    text = _FORBIDDEN.sub(" ", text)
    text = re.sub(r"\s+", " ", text).strip(" .")
    if not text or text in {".", ".."}:
        return "Untitled"
    stem, ext = _split_ext(text)
    stem = stem.strip(" .")
    if not stem:
        stem = "Untitled"
    if _RESERVED.fullmatch(stem):
        stem = f"{stem}_file"
    room = max(1, limit - len(ext))
    if len(stem) > room:
        stem = trim_dangling(stem[:room]) or "Untitled"
    return f"{stem}{ext}"


def sanitize_relative(relative: str) -> str:
    parts = []
    for piece in str(relative).replace("\\", "/").split("/"):
        if piece in {"", ".", ".."}:
            continue
        parts.append(sanitize_segment(piece))
    if not parts:
        return "Untitled"
    return clamp_relative("/".join(parts))


def clamp_relative(relative: str, limit: int = _MAX_RELATIVE) -> str:
    parts = [piece for piece in str(relative).replace("\\", "/").split("/") if piece not in {"", ".", ".."}]
    if not parts:
        return "Untitled"
    guard = 0
    while len("/".join(parts)) > limit and guard < 24:
        guard += 1
        stem, ext = _split_ext(parts[-1])
        year = ""
        dated = re.match(r"^(?P<body>.*?)(?P<year> \((?:19|20)\d{2}\))$", stem)
        if dated:
            stem = dated.group("body")
            year = dated.group("year")
        if len(stem) > 16:
            cut = stem[: max(8, len(stem) // 2)]
            stem = (cut.rsplit(" ", 1)[0] if " " in cut else cut).strip(" .(") or "file"
            parts[-1] = f"{stem}{year}{ext}"
        elif len(parts) > 1:
            del parts[-2]
        else:
            parts[-1] = f"{(stem or 'file')[:12]}{ext}"[:limit]
            break
    return "/".join(parts)


def caption_to_filename(text: str, extension: str) -> str:
    """Turn a caption into a short ASCII filename. Words stay readable; the rest is dropped."""
    words = re.findall(r"[A-Za-z0-9]+", text.lower())
    skipped = {"a", "an", "the", "of", "and", "with", "on", "in", "to", "for", "at"}
    kept = [word for word in words if word not in skipped][:5] or ["photo"]
    stem = "-".join(kept)[:40].strip("-") or "photo"
    if _RESERVED.fullmatch(stem):
        stem = f"{stem}-file"
    ext = extension if str(extension).startswith(".") else f".{extension}"
    ext = ext.lower() if _EXT.fullmatch(ext.lower()) else ".jpg"
    return f"{stem}{ext}"


def _split_ext(value: str) -> tuple[str, str]:
    path = PurePosixPath(value)
    suffix = path.suffix
    if suffix and _EXT.fullmatch(suffix):
        return path.stem, suffix
    return value, ""
