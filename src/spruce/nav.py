"""Keep the active library and filter on every redirect."""

from urllib.parse import parse_qsl, urlencode, urlsplit

KINDS = {"movie", "tv", "book", "music", "audiobook", "photo"}
LOOKS = {"", "ready", "review", "high", "duplicates"}
PAGES = {"/", "/cleanup", "/history", "/settings"}


def safe_next(value: str, default: str = "/cleanup") -> str:
    raw = str(value or default).strip() or default
    if not raw.startswith("/") or raw.startswith("//") or "://" in raw or "\\" in raw or "\n" in raw or "\r" in raw:
        return default
    split = urlsplit(raw)
    path = split.path or default
    if path in {"/rename", "/fix"}:
        path = "/cleanup"
    query = dict(parse_qsl(split.query, keep_blank_values=False))
    kind = query.get("kind", "")
    if path in {"/dupe", "/dupes"}:
        path = "/cleanup"
        if kind not in KINDS:
            kind = "photo"
    if path not in PAGES:
        path = urlsplit(default).path or "/cleanup"
        split = urlsplit("")
        query = {}
        kind = ""
    kept = {}
    look = query.get("look", "")
    if look == "high":
        look = "ready"
    if path in {"/", "/cleanup"}:
        if kind in KINDS:
            kept["kind"] = kind
        if look in {"ready", "review", "duplicates"}:
            kept["look"] = look
    for key in ("notice", "error", "page"):
        if query.get(key):
            kept[key] = query[key]
    encoded = urlencode(kept)
    return path + (f"?{encoded}" if encoded else "")


def cleanup_url(kind: str = "", look: str = "", **extra: str) -> str:
    query = {}
    if kind in KINDS:
        query["kind"] = kind
    if look in {"ready", "review", "duplicates"}:
        query["look"] = look
    for key, value in extra.items():
        if value:
            query[key] = value
    encoded = urlencode(query)
    return "/cleanup" + (f"?{encoded}" if encoded else "")


def dupes_target(kind: str = "", **extra: str) -> str:
    chosen = kind if kind in KINDS else "photo"
    return cleanup_url(chosen, **extra)
