"""Build a return URL that stays on the library tab the person was using."""

from urllib.parse import parse_qsl, urlencode, urlsplit

KIND_BY_LIBRARY = {
    "movies": "movie",
    "tv": "tv",
    "books": "book",
    "music": "music",
    "audiobooks": "audiobook",
    "photos": "photo",
}
LIBRARY_BY_KIND = {kind: key for key, kind in KIND_BY_LIBRARY.items()}
RENAME_KINDS = {"movie", "tv", "book", "music", "audiobook", "photo"}
LOOKS = {"high", "review", "tmdb"}


def library_target(
    next_value: str = "",
    *,
    kind: str = "",
    look: str = "",
    library: str = "",
    default: str = "/rename",
    **extra: str,
) -> str:
    """A /fix, /dupes, or / URL. Kind and look survive the round trip."""
    raw = str(next_value or default).strip() or default
    if (
        not raw.startswith("/")
        or raw.startswith("//")
        or "://" in raw
        or "\\" in raw
        or "\n" in raw
        or "\r" in raw
    ):
        raw = default if str(default).startswith("/") and not str(default).startswith("//") else "/rename"
    if raw == "/dupe" or raw.startswith("/dupe?"):
        raw = "/dupes" + raw[5:]
    split = urlsplit(raw)
    path = split.path or "/rename"
    if path == "/rename":
        path = "/fix"
    if path not in {"/dupes", "/fix", "/"}:
        fallback = urlsplit(default)
        path = fallback.path or "/rename"
        if path == "/rename":
            path = "/fix"
        if path not in {"/dupes", "/fix", "/"}:
            path = "/fix"
        split = urlsplit("")
    query = dict(parse_qsl(split.query, keep_blank_values=False))
    kept = {}
    if path == "/fix":
        chosen = str(kind or query.get("kind") or "")
        if chosen not in RENAME_KINDS:
            chosen = KIND_BY_LIBRARY.get(str(library or ""), "")
        seen = str(look or query.get("look") or "")
        if chosen in RENAME_KINDS:
            kept["kind"] = chosen
        if seen in LOOKS:
            kept["look"] = seen
    for key, value in extra.items():
        text = str(value or "").strip()
        if text:
            kept[key] = text
    encoded = urlencode(kept)
    return path + (f"?{encoded}" if encoded else "")
