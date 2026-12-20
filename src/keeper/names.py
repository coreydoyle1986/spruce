"""Safe output names. Originals are never renamed; this only shapes the copy path."""

import re
from pathlib import PurePosixPath

_FORBIDDEN = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED = re.compile(r"(?i)^(con|prn|aux|nul|com[1-9]|lpt[1-9])$")
_EXT = re.compile(r"^\.[A-Za-z0-9]{1,8}$")
_MAX_RELATIVE = 1024
_NAME_LIMIT = 200
_BYTE_LIMIT = 255
_YEAR_TAIL = re.compile(r"^(?P<body>.*?)(?P<year> \((?:19|20)\d{2}\))$")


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


def _fits(text: str, limit: int) -> bool:
    return len(text) <= limit and len(text.encode("utf-8")) <= _BYTE_LIMIT


def trim_to_words(text: str, limit: int, *, partial_word: bool = False) -> str:
    """Cut text to a character limit on a space or comma, never mid-word."""
    cleaned = " ".join(str(text or "").split())
    if limit <= 0:
        return ""
    if len(cleaned) <= limit and len(cleaned.encode("utf-8")) <= _BYTE_LIMIT:
        return cleaned
    room = min(limit, len(cleaned))
    while room > 0 and len(cleaned[:room].encode("utf-8")) > _BYTE_LIMIT:
        room -= 1
    if room <= 0:
        return ""
    if len(cleaned) <= room:
        return cleaned
    window = cleaned[:room]
    if cleaned[room] not in " \t,;:":
        comma = window.rfind(",")
        space = window.rfind(" ")
        cut = max(comma, space)
        if cut <= 0:
            if not partial_word:
                return ""
            window = window.rstrip(" .")
        else:
            window = window[:cut]
    return trim_dangling(window)


def _fit_stem(stem: str, room: int, *, partial_word: bool = True) -> str:
    """Shorten a path stem on a word boundary and keep a trailing year when it fits."""
    text = " ".join(str(stem or "").split())
    if room <= 0:
        return ""
    if len(text) <= room and len(text.encode("utf-8")) <= _BYTE_LIMIT:
        return text
    dated = _YEAR_TAIL.match(text)
    if dated and len(dated.group("year")) < room:
        body_room = room - len(dated.group("year"))
        body = trim_to_words(dated.group("body"), body_room, partial_word=partial_word)
        if body:
            fitted = f"{body}{dated.group('year')}"
            if _fits(fitted, room):
                return fitted
    return trim_to_words(text, room, partial_word=partial_word)


def fit_component(value: str, limit: int = _NAME_LIMIT) -> str:
    """Keep a path component within the name cap, including the year and extension."""
    return sanitize_segment(value, limit=limit)


def _clean_piece(value: str) -> str:
    text = str(value).replace("/", " ").replace("\\", " ").replace("{", " ").replace("}", " ").replace("[", " ").replace("]", " ")
    text = _FORBIDDEN.sub(" ", text)
    return re.sub(r"\s+", " ", text).strip(" .")


def episode_filename(show_title: str, label: str, heading: str, ext: str, limit: int = _NAME_LIMIT) -> str:
    """Build a TV episode filename. Drop a stub episode title instead of cutting mid-word."""
    suffix = ext if str(ext).startswith(".") else f".{ext}"
    show = sanitize_segment(show_title, limit=max(limit, _BYTE_LIMIT))
    mark = _clean_piece(label) or "S00E00"
    title = _clean_piece(heading)
    base = f"{show} - {mark}"
    if title:
        full = f"{base} - {title}{suffix}"
        if _fits(full, limit):
            return full
        room = limit - len(base) - 3 - len(suffix)
        if room >= 10:
            trimmed = trim_to_words(title, room)
            if trimmed and len(trimmed) >= 10:
                candidate = f"{base} - {trimmed}{suffix}"
                if _fits(candidate, limit):
                    return candidate
    short = f"{base}{suffix}"
    if _fits(short, limit):
        return short
    tail = f" - {mark}{suffix}"
    room = max(1, limit - len(tail))
    trimmed_show = _fit_stem(show, room, partial_word=True) or "Untitled"
    return f"{trimmed_show}{tail}"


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


def sanitize_segment(value: str, limit: int = _NAME_LIMIT) -> str:
    text = _clean_piece(value)
    if not text or text in {".", ".."}:
        return "Untitled"
    stem, ext = _split_ext(text)
    stem = stem.strip(" .")
    if not stem:
        stem = "Untitled"
    if _RESERVED.fullmatch(stem):
        stem = f"{stem}_file"
    room = max(1, limit - len(ext))
    if len(stem) > room or not _fits(f"{stem}{ext}", limit):
        stem = _fit_stem(stem, room, partial_word=True) or "Untitled"
    fitted = f"{stem}{ext}"
    if _fits(fitted, limit):
        return fitted
    stem = _fit_stem(stem, max(1, min(room, limit - len(ext))), partial_word=True) or "Untitled"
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
            cut = _fit_stem(stem, max(8, len(stem) // 2), partial_word=True)
            stem = cut or "file"
            parts[-1] = f"{stem}{year}{ext}"
        elif len(parts) > 1:
            del parts[-2]
        else:
            parts[-1] = f"{_fit_stem(stem or 'file', 12, partial_word=True) or 'file'}{ext}"[:limit]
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
