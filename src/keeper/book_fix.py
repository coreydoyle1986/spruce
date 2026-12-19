"""Update the title, author, series, and cover stored inside an EPUB.

The original bytes are copied into the copies folder before anything is
changed. Undo puts those bytes back.
"""

import json
import os
import re
import shutil
import time
from pathlib import Path
from urllib.parse import urljoin, urlparse

import httpx

from keeper.config import Settings
from keeper.epub_fix import epub_has_cover, rewrite_book, validate_cover
from keeper.errors import InvalidState, PathSafetyError, SourceChanged
from keeper.hashing import sha256_file
from keeper.inventory import _iso_mtime
from keeper.paths import resolve_under
from keeper.plex_apply import _journal, inside_relative, library_for_path
from keeper.timeutil import utcnow

COVER_HOST = "covers.openlibrary.org"
HARDCOVER_COVER_HOST = "assets.hardcover.app"
COVER_HOSTS = {COVER_HOST, HARDCOVER_COVER_HOST}
_MAX_COVER = 5_000_000
_ISBN = re.compile(r"^[0-9Xx]{10}$|^[0-9]{13}$")
_last_cover = 0.0


def fetch_cover(
    *,
    cover_id: int | None = None,
    isbn: str = "",
    cover_url: str = "",
    http: httpx.Client | None = None,
) -> bytes:
    url = cover_url.strip() if cover_url else _cover_url(cover_id, isbn)
    _require_cover_host(url)
    _wait_cover()
    client = http or httpx.Client(timeout=8.0)
    owns = http is None
    try:
        response = None
        for _hop in range(4):
            try:
                response = client.get(
                    url,
                    headers={"User-Agent": "Spruce/1.0.0 (private household library; book cover)"},
                    follow_redirects=False,
                )
            except httpx.HTTPError as exc:
                raise InvalidState("Open Library did not return a cover.") from exc
            if response.status_code not in {301, 302, 303, 307, 308}:
                break
            nxt = urljoin(url, response.headers.get("location") or "")
            _allow_cover_redirect(nxt)
            url = nxt
    finally:
        if owns:
            client.close()
    if response is None or response.status_code != 200 or len(response.content) > _MAX_COVER:
        raise InvalidState("Open Library did not return a cover.")
    validate_cover(response.content)
    return response.content


def series_key(name: str) -> str:
    """Compare series names without a leading The, case, or punctuation."""
    words = re.sub(r"[^a-z0-9]+", " ", (name or "").casefold()).split()
    if words and words[0] == "the":
        words = words[1:]
    return " ".join(words)


def layout_parts(relative: str) -> tuple[str, str]:
    """Series folder and a leading number in the filename. Number may be blank."""
    parts = str(relative or "").replace("\\", "/").strip("/").split("/")
    if parts and parts[0].casefold() in {"books", "book"}:
        parts = parts[1:]
    if len(parts) < 2:
        return "", ""
    folder, filename = parts[-2], parts[-1]
    if not folder or folder.casefold() in {"books", "book"}:
        return "", ""
    if not filename.casefold().endswith(".epub"):
        return folder, ""
    match = re.match(r"^(\d+(?:\.\d+)?)(?:\s*[-‐‑‒–—―.:]\s*|\s+)", filename)
    if not match:
        return folder, ""
    from keeper.epub import clean_series_index

    return folder, clean_series_index(match.group(1))


def series_from_layout(relative: str) -> tuple[str, str] | None:
    """Books/Red Rising/02 - Golden Son (2015).epub is series Red Rising, number 2."""
    folder, index = layout_parts(relative)
    if folder and index:
        return folder, index
    return None


def series_decision(
    relative: str,
    lookup_series: str = "",
    lookup_index: str = "",
    *,
    lookup_trusted: bool = True,
) -> dict:
    """Trust a series folder and a leading number unless a trusted lookup disagrees."""
    folder, number = layout_parts(relative)
    lookup = (lookup_series or "").strip()
    trusted_index = lookup_index if lookup_trusted else ""
    if not folder:
        if lookup_trusted and lookup and lookup_index:
            return {"state": "confident", "series": lookup, "index": lookup_index, "reason": ""}
        return {"state": "standalone", "series": "", "index": "", "reason": "Loose file, no series evidence."}
    names_differ = bool(lookup) and series_key(folder) != series_key(lookup)
    if names_differ and lookup_trusted:
        extra = "" if number else ", filename has no number"
        return {
            "state": "unsure",
            "series": folder,
            "index": number,
            "reason": f"folder says {folder}, lookup says {lookup}{extra}",
        }
    index = number or trusted_index
    if not index:
        parts = [f"folder says {folder}"]
        if lookup and lookup.casefold() != folder.casefold():
            parts.append(f"lookup says {lookup}")
        parts.append("filename has no number")
        return {"state": "unsure", "series": folder, "index": "", "reason": ", ".join(parts)}
    return {"state": "confident", "series": folder, "index": index, "reason": ""}


def _unsure_path(settings: Settings) -> Path:
    return settings.data_dir / "series-unsure.json"


def save_series_unsure(settings: Settings, items: list[dict]) -> None:
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    _unsure_path(settings).write_text(json.dumps(items), encoding="utf-8")


def load_series_unsure(settings: Settings) -> list[dict]:
    path = _unsure_path(settings)
    if not path.is_file():
        return []
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(loaded, list):
        return []
    return [item for item in loaded if isinstance(item, dict) and item.get("relative")]


def forget_series_unsure(settings: Settings, relative: str) -> None:
    kept = [item for item in load_series_unsure(settings) if item.get("relative") != relative]
    save_series_unsure(settings, kept)


def preview_series_writes(settings: Settings) -> list[dict]:
    """Books in a series folder, including ones the scan could not place."""
    from keeper.epub import clean_series_index
    from keeper.libraries import libraries_for

    saved = {item["relative"]: item for item in load_series_unsure(settings)}
    jobs = []
    for library in libraries_for(settings):
        if not library.enabled or library.kind != "book" or not library.root.is_dir():
            continue
        for path in library.root.rglob("*.epub"):
            from keeper.trash import in_trash

            if not path.is_file() or in_trash(path):
                continue
            relative = path.relative_to(library.root.resolve()).as_posix()
            if library.key:
                relative = f"{library.key}/{relative}"
            noted = saved.get(relative)
            decision = series_decision(relative)
            if noted:
                jobs.append(
                    {
                        "relative": relative,
                        "series": noted.get("series") or decision["series"],
                        "index": noted.get("index") or decision["index"],
                        "state": "unsure",
                        "reason": noted.get("reason") or decision["reason"],
                    }
                )
                continue
            if decision["state"] != "confident":
                if decision["state"] == "unsure":
                    jobs.append(
                        {
                            "relative": relative,
                            "series": decision["series"],
                            "index": decision["index"],
                            "state": "unsure",
                            "reason": decision["reason"],
                        }
                    )
                continue
            series, index = decision["series"], decision["index"]
            current_series, current_index, has_collection = _opf_series(path)
            ready = (
                current_series == series
                and clean_series_index(current_index) == clean_series_index(index)
                and has_collection
            )
            jobs.append(
                {
                    "relative": relative,
                    "series": series,
                    "index": index,
                    "state": "already" if ready else "write",
                    "reason": "",
                }
            )
    return jobs


def apply_series_writes(settings: Settings) -> tuple[int, int]:
    written = already = 0
    for job in preview_series_writes(settings):
        if job["state"] != "write":
            if job["state"] == "already":
                already += 1
            continue
        result = ensure_series(settings, job["relative"], job["series"], job["index"])
        if result == "written":
            written += 1
        elif result == "already":
            already += 1
    return written, already


def apply_folder_series(settings: Settings, relative: str, index: str) -> str:
    """Write the series folder onto one book. The number can be typed."""
    folder, number = layout_parts(relative)
    chosen = str(index or "").strip() or number
    if not folder or not re.fullmatch(r"\d+(?:\.\d+)?", chosen):
        return "skipped"
    from keeper.epub import clean_series_index

    result = ensure_series(settings, relative, folder, clean_series_index(chosen))
    if result in {"written", "already"}:
        forget_series_unsure(settings, relative)
    return result


def ensure_series(settings: Settings, relative: str, series: str, index: str) -> str:
    """Write Kobo series meta. Returns written, already, or skipped."""
    from keeper.epub_fix import rewrite_book
    from keeper.names import usable_text

    series = usable_text(series)
    index = str(index or "").strip()
    if not series or not index:
        return "skipped"
    library = library_for_path(settings, relative)
    if library is None or not library.writable or library.kind != "book":
        return "skipped"
    try:
        path = resolve_under(library.root, inside_relative(library, relative))
    except PathSafetyError:
        return "skipped"
    if not path.is_file():
        return "skipped"
    current_series, current_index, has_collection = _opf_series(path)
    from keeper.epub import clean_series_index

    if (
        current_series == series
        and clean_series_index(current_index) == clean_series_index(index)
        and has_collection
    ):
        return "already"
    backup = settings.output_root / "Book backups" / "series"
    backup.mkdir(parents=True, exist_ok=True)
    saved = backup / path.name
    if not saved.exists():
        shutil.copy2(path, saved)
    tmp = path.with_name(path.name + ".doyle-tmp")
    try:
        rewrite_book(path, tmp, {"series": series, "series_index": index}, None, replace_cover=False)
        os.replace(tmp, path)
        os.utime(path, None)
    except Exception:
        return "skipped"
    finally:
        if tmp.exists():
            tmp.unlink()
    return "written"


def _opf_series(path: Path) -> tuple[str, str, bool]:
    """Read only the OPF series tags. The filename is not a substitute."""
    import zipfile
    from xml.etree import ElementTree as ET

    series = index = ""
    has_collection = False
    try:
        with zipfile.ZipFile(path) as archive:
            names = [info.filename for info in archive.infolist()]
            opf_name = next((name for name in names if name.lower().endswith(".opf")), "")
            if not opf_name:
                return "", "", False
            root = ET.fromstring(archive.read(opf_name))
    except Exception:
        return "", "", False
    for el in root.iter():
        local = el.tag.rsplit("}", 1)[-1]
        if local != "meta":
            continue
        name = (el.attrib.get("name") or "").casefold()
        content = (el.attrib.get("content") or el.text or "").strip()
        if name == "calibre:series" and content:
            series = content
        elif name == "calibre:series_index" and content:
            index = content
        elif el.attrib.get("property") == "belongs-to-collection" and (el.text or "").strip():
            has_collection = True
    return series, index, has_collection


def fix_book(settings: Settings, conn, proposal_id: str, actor: str, *, replace_cover: bool = False, http=None) -> None:
    prop, file_row, record, library, path = _ready(settings, conn, proposal_id)
    _verify(path, file_row)
    backup = _backup(settings, proposal_id, path)
    _journal(
        conn,
        "book-fix",
        proposal_id,
        library.key or "books",
        backup.relative_to(settings.output_root.resolve()).as_posix(),
        file_row["relative_path"],
        actor,
    )
    cover = _maybe_cover(record, path, replace_cover, http)
    tmp = path.with_name(path.name + ".doyle-tmp")
    try:
        rewrite_book(path, tmp, record, cover, replace_cover=replace_cover)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()
    _remember_file(conn, path, file_row["id"])


def undo_book_fix(settings: Settings, conn, row, actor: str) -> None:
    library = library_for_path(settings, row["to_path"])
    if library is None or not library.writable or library.kind != "book":
        raise InvalidState("Books is still read-only, so the original cannot be restored.")
    backup = resolve_under(settings.output_root, row["from_path"])
    target = resolve_under(library.root, inside_relative(library, row["to_path"]))
    if not backup.is_file():
        raise InvalidState("The backup of that book is missing. Nothing was restored.")
    tmp = target.with_name(target.name + ".doyle-tmp")
    shutil.copy2(backup, tmp)
    os.replace(tmp, target)
    file_row = conn.execute(
        "SELECT file_id FROM proposals WHERE id = ?",
        (row["proposal_id"],),
    ).fetchone()
    if file_row is not None:
        _remember_file(conn, target, file_row["file_id"])
    _journal(conn, "undo", row["proposal_id"], library.key or "books", row["to_path"], row["from_path"], actor)


def _ready(settings: Settings, conn, proposal_id: str):
    prop = conn.execute("SELECT * FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
    if prop is None or prop["status"] not in {"pending", "approved"}:
        raise InvalidState("That book suggestion is not waiting to be fixed.")
    file_row = conn.execute("SELECT * FROM files WHERE id = ?", (prop["file_id"],)).fetchone()
    if file_row is None or file_row["media_type"] != "book" or file_row["missing"]:
        raise InvalidState("That file is not a book in the library.")
    library = library_for_path(settings, file_row["relative_path"])
    if library is None or not library.writable or library.kind != "book":
        raise InvalidState("Books is still read-only. Fix book info stays off until you allow it.")
    try:
        record = json.loads(prop["book_json"] or "{}")
    except json.JSONDecodeError as exc:
        raise InvalidState("That suggestion has no book details.") from exc
    if not isinstance(record, dict) or not record.get("title"):
        raise InvalidState("That suggestion has no book details.")
    if prop["confidence"] != "high":
        record = dict(record)
        record["series"] = ""
        record["series_index"] = ""
    path = resolve_under(library.root, inside_relative(library, file_row["relative_path"]))
    return prop, file_row, record, library, path


def _verify(path: Path, file_row) -> None:
    if not path.is_file():
        raise SourceChanged("That book is no longer in the library.")
    stat = path.stat()
    if stat.st_size != int(file_row["size_bytes"]):
        raise SourceChanged("The book changed. Scan again before fixing it.")
    if _iso_mtime(stat.st_mtime) != file_row["mtime"]:
        raise SourceChanged("The book changed. Scan again before fixing it.")
    stored = file_row["sha256"] or ""
    if stored and sha256_file(path) != stored:
        raise SourceChanged("The book changed. Scan again before fixing it.")


def _backup(settings: Settings, proposal_id: str, path: Path) -> Path:
    folder = settings.output_root / "Book backups" / proposal_id
    folder.mkdir(parents=True, exist_ok=True)
    if _nested(folder, settings.library_root):
        raise PathSafetyError("Refusing to store a backup inside the library.")
    from keeper.libraries import libraries_for

    for library in libraries_for(settings):
        if library.key and _nested(folder, library.root):
            raise PathSafetyError("Refusing to store a backup inside the library.")
    target = folder / path.name
    if not target.exists():
        shutil.copy2(path, target)
    return target.resolve()


def _maybe_cover(record: dict, path: Path, replace_cover: bool, http) -> bytes | None:
    if epub_has_cover(path) and not replace_cover:
        return None
    cover_id = record.get("cover_id")
    numeric = cover_id if isinstance(cover_id, int) else (int(cover_id) if str(cover_id or "").isdigit() else None)
    isbn = str(record.get("isbn") or "")
    official = str(record.get("cover_url") or "")
    if official:
        try:
            return fetch_cover(cover_url=official, http=http)
        except InvalidState:
            official = ""
    if not numeric and not isbn:
        return None
    try:
        return fetch_cover(cover_id=numeric, isbn=isbn, http=http)
    except InvalidState:
        return None


def _remember_file(conn, path: Path, file_id: str) -> None:
    stat = path.stat()
    conn.execute(
        "UPDATE files SET sha256 = ?, size_bytes = ?, mtime = ? WHERE id = ?",
        (sha256_file(path), stat.st_size, _iso_mtime(stat.st_mtime), file_id),
    )


def _cover_url(cover_id: int | None, isbn: str) -> str:
    if isinstance(cover_id, int) and cover_id > 0:
        return f"https://{COVER_HOST}/b/id/{cover_id}-L.jpg"
    digits = re.sub(r"[^0-9Xx]", "", isbn or "").upper()
    if _ISBN.fullmatch(digits):
        return f"https://{COVER_HOST}/b/isbn/{digits}-L.jpg"
    raise InvalidState("That book has no Open Library cover to fetch.")


def _allow_cover_redirect(url: str) -> None:
    """A cover may move to Open Library, the Internet Archive, or Hardcover."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    allowed = (
        host in COVER_HOSTS
        or host == "archive.org"
        or host.endswith(".archive.org")
        or host.endswith(".openlibrary.org")
    )
    if parsed.scheme != "https" or not allowed or parsed.port not in {None, 443} or ".." in parsed.path:
        raise InvalidState("Refusing a cover from an unknown host.")


def _require_cover_host(url: str) -> None:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or host not in COVER_HOSTS or parsed.port not in {None, 443}:
        raise InvalidState("Refusing a cover from an unknown host.")
    if ".." in parsed.path:
        raise InvalidState("Refusing a cover from an unknown host.")
    if host == COVER_HOST and not parsed.path.startswith("/b/"):
        raise InvalidState("Refusing a cover that is not from covers.openlibrary.org.")
    if host == HARDCOVER_COVER_HOST and not parsed.path.startswith("/"):
        raise InvalidState("Refusing a cover that is not from assets.hardcover.app.")


def cover_is_junk(data: bytes) -> bool:
    """A tiny, blank, badly shaped, or icon-like image is not a book cover."""
    import io

    from PIL import Image, ImageStat

    try:
        image = Image.open(io.BytesIO(data)).convert("RGB")
    except Exception:
        return True
    width, height = image.size
    if width < 80 or height < 80:
        return True
    ratio = width / max(height, 1)
    if ratio > 1.8 or ratio < 0.4:
        return True
    sample = image.resize((32, 48))
    stat = ImageStat.Stat(sample)
    if max(stat.var) < 20:
        return True
    pixels = [tuple(pixel) if not isinstance(pixel, tuple) else pixel for pixel in sample.getdata()]
    edges = 0
    for index, pixel in enumerate(pixels[:-1]):
        nxt = pixels[index + 1]
        if sum(abs(pixel[channel] - nxt[channel]) for channel in range(3)) > 40:
            edges += 1
    density = edges / max(len(pixels), 1)
    book_shaped = 0.5 <= ratio <= 0.85
    if density < 0.08 and not book_shaped:
        return True
    return _logo_like(sample)


def _logo_like(sample) -> bool:
    """A small centered mark on a flat background is a logo, not a book cover."""
    colors = sample.getcolors(maxcolors=64) or []
    if not colors:
        return True
    _count, dominant = max(colors, key=lambda item: item[0])
    if not isinstance(dominant, tuple):
        dominant = (dominant, dominant, dominant)
    width, height = sample.size
    ink = []
    for y in range(height):
        for x in range(width):
            pixel = sample.getpixel((x, y))
            if not isinstance(pixel, tuple):
                pixel = (pixel, pixel, pixel)
            if sum(abs(pixel[channel] - dominant[channel]) for channel in range(3)) > 36:
                ink.append((x, y))
    if not ink:
        return not (0.55 <= width / max(height, 1) <= 0.8)
    share = len(ink) / (width * height)
    if 0.55 <= width / max(height, 1) <= 0.8 and share > 0.08:
        return False
    if share > 0.35:
        return False
    xs = [point[0] for point in ink]
    ys = [point[1] for point in ink]
    box = (max(xs) - min(xs) + 1) * (max(ys) - min(ys) + 1)
    centered = min(xs) > width * 0.12 and max(xs) < width * 0.88 and min(ys) > height * 0.12 and max(ys) < height * 0.88
    return centered and box / (width * height) < 0.45 and len(colors) <= 16


def _wait_cover() -> None:
    global _last_cover
    now = time.monotonic()
    delay = 1.0 - (now - _last_cover)
    if _last_cover and delay > 0:
        time.sleep(delay)
    _last_cover = time.monotonic()


def _nested(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
    except ValueError:
        return False
    return True
