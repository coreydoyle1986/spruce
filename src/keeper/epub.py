"""Read title, author, year, and series from an EPUB. The file stays put.

XML is parsed without external entities. A member that is too large is refused.
"""

import re
import unicodedata
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

_MAX_MEMBER = 2_000_000
_JUNK = {"unknown", "untitled", "title", "author", "none", "n/a", "na", "ebook", "epub"}
_DERIVATIVE = re.compile(
    r"summary\s*&\s*study guide|study guide|summary of|book summary|cliff notes|cliffsnotes|"
    r"sparknotes|workbook|reading guide|companion guide|literary analysis|key takeaways|"
    r"\btrivia\b|by\s+.+\s+summary",
    re.IGNORECASE,
)


def derivative_catalog_title(catalog_title: str, source_title: str = "") -> bool:
    """True when a catalog title is a study guide or summary and the source file is not."""
    catalog = str(catalog_title or "")
    source = str(source_title or "")
    if not catalog or not _DERIVATIVE.search(catalog):
        return False
    return not _DERIVATIVE.search(source)


@dataclass
class BookMeta:
    title: str = ""
    author: str = ""
    year: int | None = None
    series: str = ""
    series_index: str = ""
    isbn: str = ""
    kepub: bool = False
    filename: str = ""
    file_title: str = ""
    file_author: str = ""
    file_series: str = ""
    file_year: int | None = None
    cover_id: int | None = None
    has_cover: bool = False
    duplicate_of: str = ""
    title_source: str = "filename"
    author_source: str = "filename"
    year_source: str = ""
    year_disputed: bool = False
    truncated: bool = False
    cover_url: str = ""
    cover_source: str = ""
    series_source: str = ""
    disagreement: bool = False
    unreachable: bool = False
    needs_look: bool = False
    omnibus: bool = False
    ol_isbn: bool = False
    ol_title: str = ""
    ol_author: str = ""
    ol_series: str = ""
    ol_index: str = ""
    ol_year: int | None = None
    wd_title: str = ""
    wd_author: str = ""
    wd_series: str = ""
    wd_index: str = ""
    wd_year: int | None = None
    hc_title: str = ""
    hc_author: str = ""
    hc_series: str = ""
    hc_index: str = ""
    hc_year: int | None = None
    hc_sure: bool = False
    file_index: str = ""
    parsed_title: str = ""
    sibling_series: str = ""
    sibling_index: str = ""
    wiki_failed: bool = False
    name_series: str = ""
    name_index: str = ""
    name_author: str = ""
    name_year: int | None = None
    folder_series: str = ""
    folder_index: str = ""
    opf_series: str = ""
    opf_index: str = ""
    opf_read: bool = False
    grammar_only: bool = False
    catalog_no_series: bool = False
    previous_series_year: int | None = None
    min_series_year: int | None = None
    matched: bool = False
    notes: list[str] = field(default_factory=list)


class EpubUnsafe(Exception):
    """The book container is not safe to read."""


def read_epub(path: Path) -> BookMeta:
    name = path.name
    meta = BookMeta(filename=name, kepub=name.lower().endswith(".kepub.epub"))
    try:
        with zipfile.ZipFile(path) as archive:
            opf_name = _opf_name(archive)
            root = _xml(archive, opf_name)
    except (EpubUnsafe, zipfile.BadZipFile, OSError, KeyError):
        _from_filename(meta)
        meta.file_title = meta.title
        meta.notes.append("The book metadata could not be read, so this uses the filename.")
        return meta
    _from_opf(root, meta)
    if not meta.title or not meta.author:
        _fill_filename_gaps(meta)
    opf_title = meta.title
    meta.file_title = opf_title
    meta.file_author = meta.author
    meta.file_series = meta.series
    meta.file_index = meta.series_index
    meta.file_year = meta.year
    meta.opf_read = True
    if meta.year is None:
        named_year = _year_from_filename(meta.filename)
        if named_year:
            meta.year = named_year
            meta.year_source = "filename"
    apply_filename_clues(meta)
    _recover_swapped_title(meta)
    if looks_junk(meta.title, meta.filename):
        meta.notes.append("The title in the file looks like a placeholder.")
    if looks_junk(meta.author, meta.filename):
        meta.notes.append("The author in the file looks like a placeholder.")
    if not meta.file_title:
        meta.file_title = meta.title
    named = _filename_year(meta.filename)
    if isinstance(named, int) and not isinstance(meta.name_year, int):
        meta.name_year = named
    if isinstance(meta.name_year, int) and isinstance(meta.file_year, int) and meta.name_year < meta.file_year:
        meta.year = meta.name_year
        meta.year_source = "filename"
        meta.file_year = meta.name_year
    return meta


def looks_junk(value: str, filename: str = "") -> bool:
    text = _fold(value)
    if not text or text in _JUNK:
        return True
    if ".epub" in value.casefold() or value.count("_") >= 3:
        return True
    stem = _stem(filename)
    return bool(stem) and text == _fold(stem)


def _book_extension(meta: BookMeta) -> str:
    name = (meta.filename or "").lower()
    if meta.kepub or name.endswith(".kepub.epub"):
        return ".kepub.epub"
    if name.endswith(".pdf"):
        return ".pdf"
    return ".epub"


def _shorten_title(title: str, room: int) -> str:
    text = " ".join((title or "").split())
    if len(text) <= room:
        return text or "Untitled"
    cut = text[:room].rsplit(" ", 1)[0].strip(" .")
    return cut or text[:room].strip(" .") or "Untitled"


_GENRE = re.compile(
    r"(?i)\b(?:litrpg|dungeon core|adventure|thriller|death game|epic fantasy|a novel)\b"
)
_MARKET = {
    "litrpg", "dungeon", "core", "adventure", "thriller", "epic", "fantasy", "novel",
    "comedy", "action", "death", "game", "sci", "fi", "science", "fiction", "dark",
    "progression", "isekai", "gamelit", "romance", "horror", "mystery",
}
_SMALL_WORDS = {"a", "an", "the", "of", "and", "for", "who", "to", "in", "on"}


def polish_book_title(meta: BookMeta) -> None:
    """Drop a series tag or a marketing subtitle once the series is known.

    A genre phrase is never left as the title. When the real title is the series
    name, that name stays and the marketing subtitle goes.
    """
    from keeper.series_id import series_key

    anchor = (meta.file_title or meta.parsed_title or "").split(":")[0].strip()
    if _marketing_phrase(meta.title or "") and anchor and not _marketing_phrase(anchor):
        meta.title = anchor
        if meta.series and series_key(meta.series) == series_key(anchor):
            meta.series = ""
            meta.series_index = ""
    if meta.title_source in {"openlibrary", "hardcover"}:
        cased = _plain_title_case(meta.title)
        if cased.strip():
            meta.title = cased.strip()
        return
    original = " ".join((meta.title or "").split())
    series = " ".join((meta.series or "").split())
    index = clean_series_index(meta.series_index)
    text = _strip_parens(original, series) if series else original
    text = _prefer_real_title(text, series)
    if series:
        text = _strip_series_decor(text, series, index)
        text = _prefer_real_title(text, series)
    if _marketing_phrase(text):
        main = _main_title(original, series)
        text = main or original
    text = _plain_title_case(text)
    if not text.strip() or _marketing_phrase(text):
        text = _plain_title_case(_main_title(original, series) or original)
    if _marketing_phrase(text):
        meta.needs_look = True
        if not any("marketing subtitle" in note for note in meta.notes):
            meta.notes.append("The title is only a marketing subtitle, so this needs a look.")
    if text.strip():
        meta.title = text.strip()


def _marketing_phrase(text: str) -> bool:
    """True when every content word is a genre or marketing word."""
    words = re.findall(r"[A-Za-z0-9']+", text or "")
    content = [word for word in words if word.casefold() not in _SMALL_WORDS]
    if not content:
        return False
    hits = [word for word in content if word.casefold() in _MARKET]
    if len(hits) != len(content):
        return False
    genre = {"litrpg", "adventure", "thriller", "novel", "fantasy", "epic", "gamelit", "isekai", "progression"}
    return len(hits) >= 2 or any(word.casefold() in genre for word in hits)


def _same_series_name(text: str, series: str) -> bool:
    from keeper.series_id import series_key

    cleaned = re.sub(r"\s+\d+(?:\.\d+)?$", "", text or "").strip()
    return bool(series_key(series) and series_key(cleaned) == series_key(series))


def _main_title(original: str, series: str) -> str:
    """The part before a colon, or the series name when that is the real title."""
    left = re.split(r"\s*:\s*", original, maxsplit=1)[0].strip()
    if left and not _marketing_phrase(left):
        if not series or not _same_series_name(left, series) or ":" not in original:
            return left
        right = original.split(":", 1)[1]
        if _marketing_phrase(right) or _same_series_name(right, series):
            return left
    if series and not _marketing_phrase(series):
        return series
    return left


def _prefer_real_title(text: str, series: str) -> str:
    """Keep the book title. Drop a marketing subtitle or a repeated series name."""
    parts = [part.strip() for part in re.split(r"\s*:\s*", text, maxsplit=1)]
    if len(parts) == 2 and parts[0] and parts[1]:
        left, right = parts
        if _marketing_phrase(right) or (series and _same_series_name(right, series)):
            return left
        if series and _same_series_name(left, series) and not _marketing_phrase(right):
            rest = _prefer_real_title(right, series)
            return rest or right
    if series and _same_series_name(text, series):
        return text
    return text


def _strip_parens(text: str, series: str) -> str:
    def drop(match: re.Match) -> str:
        inside = match.group(1)
        folded = inside.casefold()
        core = series.casefold()
        for lead in ("the ", "a ", "an "):
            if core.startswith(lead):
                core = core[len(lead):]
        if (
            (core and core in folded)
            or re.search(r"(?i)\bbook\s+#?\s*\d", inside)
            or re.search(r"(?i)\b(?:saga|trilogy|series|cycle)\b", inside)
            or _GENRE.search(inside)
            or _marketing_phrase(inside)
        ):
            return ""
        return match.group(0)

    return " ".join(re.sub(r"\s*\(([^)]*)\)", drop, text).split()).strip(" :-")


def _strip_series_decor(text: str, series: str, index: str) -> str:
    original = text

    def drop(match: re.Match) -> str:
        inside = match.group(1)
        folded = inside.casefold()
        core = series.casefold()
        for lead in ("the ", "a ", "an "):
            if core.startswith(lead):
                core = core[len(lead):]
        if (
            (core and core in folded)
            or re.search(r"(?i)\bbook\s+#?\s*\d", inside)
            or re.search(r"(?i)\b(?:saga|trilogy|series|cycle)\b", inside)
            or _GENRE.search(inside)
        ):
            return ""
        return match.group(0)

    text = re.sub(r"\s*\(([^)]*)\)", drop, text)
    escaped = re.escape(series)
    if index:
        text = re.sub(rf"(?i)^{escaped}\s+{re.escape(index)}\s*[:\-]\s*", "", text)
    text = re.sub(rf"(?i)^{escaped}\s*:\s*", "", text)
    if index:
        text = re.sub(rf"(?i)\s+{escaped}\s+book\s+#?\s*{re.escape(index)}\s*$", "", text)
    text = re.sub(r"(?i)\s+book\s+#?\s*\d+(?:\.\d+)?\s*$", "", text)
    if series and text.casefold().endswith(series.casefold()) and text.casefold() != series.casefold():
        text = text[: -len(series)].strip(" :-")
    text = " ".join(text.split()).strip(" :-")
    if not text or _marketing_phrase(text):
        return original
    return text


def _strip_genre_tail(text: str) -> str:
    parts = re.split(r"\s*:\s*", text, maxsplit=1)
    if len(parts) == 2 and parts[0].strip() and _GENRE.search(parts[1]):
        return parts[0].strip()
    return text


def _plain_title_case(text: str) -> str:
    words = text.split()
    if not words:
        return text
    letters = [char for char in text if char.isalpha()]
    if not letters:
        return text
    small = {"a", "an", "the", "of", "and", "in", "on", "to", "for", "with"}
    content = [word for word in words if word.casefold() not in small]
    if content and all(word[:1].isupper() for word in content):
        return text
    titled = []
    for index, word in enumerate(words):
        if index and word.casefold() in small:
            titled.append(word.casefold())
        else:
            titled.append(word[:1].upper() + word[1:])
    return " ".join(titled)


def book_relative_path(meta: BookMeta, *, with_author: bool = False) -> str:
    """Series books live in a series folder. Standalone books sit in Books/.

    The shelf is the series, not the author. A second standalone with the same
    filename gets ' - Author' added.
    """
    from keeper.names import clamp_relative, destination_ok, sanitize_segment, usable_text
    from keeper.series_id import kept_numbered_series

    if not meta.omnibus and not usable_text(meta.series):
        shelf_name, shelf_index = kept_numbered_series(meta)
        if shelf_name:
            meta.series = shelf_name
            meta.series_index = meta.series_index or shelf_index
            meta.catalog_no_series = False

    author = sanitize_segment(usable_text(meta.author) or "Unknown")
    ext = _book_extension(meta)
    year = f" ({meta.year})" if meta.year else ""
    from keeper.series_id import mangled_series, placeholder_series

    from keeper.series_id import _without_trailing_title

    from keeper.series_id import display_series_name

    series_name = display_series_name(mangled_series(usable_text(meta.series) or ""))
    series_name = _without_trailing_title(series_name, meta.title or meta.file_title or "")
    if placeholder_series(series_name):
        series_name = ""
    folders = getattr(meta, "library_folder_names", None) or {}
    from keeper.series_id import series_key

    exact = folders.get(series_key(series_name), "")
    if exact:
        series_name = exact
    if series_name:
        series = sanitize_segment(series_name)
        index = format_series_index(meta.series_index)
        prefix = f"{index} - " if index else ""
        room = 120 - len(prefix) - len(year) - len(ext)
        title = _shorten_title(sanitize_segment(usable_text(meta.title) or "Untitled", limit=max(room, 12)), max(room, 12))
        leaf = f"{prefix}{title}{year}"
        filename = _with_ext(leaf, ext)
        path = clamp_relative(f"Books/{series}/{filename}")
        if destination_ok(path):
            return path
    title = _shorten_title(sanitize_segment(usable_text(meta.title) or "Untitled", limit=80), 80)
    leaf = f"{title}{year} - {author}" if with_author else f"{title}{year}"
    filename = _with_ext(leaf, ext)
    path = clamp_relative(f"Books/{filename}")
    if destination_ok(path):
        return path
    return clamp_relative(f"Needs Review/{sanitize_segment(title + ext)}")


_PARTICLES = {
    "af",
    "al",
    "av",
    "bin",
    "da",
    "das",
    "de",
    "del",
    "della",
    "den",
    "der",
    "des",
    "di",
    "dos",
    "du",
    "el",
    "ibn",
    "la",
    "le",
    "les",
    "saint",
    "st",
    "ten",
    "ter",
    "van",
    "von",
    "zu",
    "zum",
    "zur",
}
_SUFFIXES = {"jr", "sr", "ii", "iii", "iv", "v"}


def _suffix_key(token: str) -> str:
    return token.casefold().rstrip(".")


def _is_suffix(token: str) -> bool:
    return _suffix_key(token) in _SUFFIXES


def _suffix_text(token: str) -> str:
    key = _suffix_key(token)
    if key in {"jr", "sr"}:
        return key.capitalize() + "."
    return key.upper()


def _is_particle(token: str) -> bool:
    return token.casefold().rstrip(".") in _PARTICLES


def file_as_name(author: str) -> str:
    """Turn 'Ursula K. Le Guin' into the sort form 'Le Guin, Ursula K.'."""
    text = " ".join((author or "").split())
    if not text:
        return ""
    if "," in text:
        return text
    parts = text.split(" ")
    suffix = ""
    if len(parts) > 1 and _is_suffix(parts[-1]):
        suffix = _suffix_text(parts[-1])
        parts = parts[:-1]
    if len(parts) <= 1:
        return text
    surname = [parts[-1]]
    index = len(parts) - 2
    while index >= 0 and _is_particle(parts[index]):
        surname.insert(0, parts[index])
        index -= 1
    given = parts[: index + 1]
    if not given:
        return text
    file_as = f"{' '.join(surname)}, {' '.join(given)}"
    if suffix:
        file_as = f"{file_as}, {suffix}"
    return file_as


def book_record(meta: BookMeta) -> dict:
    from keeper.names import usable_text

    return {
        "title": usable_text(meta.title) or "Untitled",
        "author": usable_text(meta.author) or "Unknown",
        "file_as": file_as_name(meta.author),
        "year": meta.year,
        "series": usable_text(meta.series),
        "series_index": meta.series_index,
        "isbn": meta.isbn,
        "cover_id": meta.cover_id,
        "cover_url": meta.cover_url,
        "cover_source": meta.cover_source,
        "file_title": meta.file_title,
        "file_author": meta.file_author or meta.author,
        "file_series": meta.file_series,
        "file_year": meta.file_year,
        "has_cover": meta.has_cover,
        "duplicate_of": meta.duplicate_of,
        "series_source": meta.series_source,
        "year_source": meta.year_source,
        "source_line": source_line(meta),
        "plan_version": "0.7.62",
        "cover_choice": getattr(meta, "cover_choice", "kept"),
        "replace_cover": bool(getattr(meta, "replace_cover", False)),
    }


def clean_series_index(raw: str) -> str:
    """'7.0' becomes '7'. '2.5' stays '2.5'."""
    text = str(raw or "").strip()
    match = re.fullmatch(r"(\d+)(?:\.(\d+))?", text)
    if not match:
        return text
    whole = str(int(match.group(1)))
    frac = match.group(2)
    if frac is None or set(frac) <= {"0"}:
        return whole
    return f"{whole}.{frac.rstrip('0') or '0'}"


def format_series_index(raw: str) -> str:
    text = clean_series_index(raw)
    match = re.fullmatch(r"(\d+)(?:\.(\d+))?", text)
    if not match:
        return ""
    whole = int(match.group(1))
    frac = match.group(2)
    if frac is None:
        return f"{whole:02d}"
    return f"{whole:02d}.{frac}"


def _stored_series_entries(entries, fallback_name: str, fallback_index: str) -> list[tuple[str, str]]:
    """Keep each catalog series with its own index. One name is never given another's number."""
    from keeper.series_id import parse_catalog_series_entries

    found: list[tuple[str, str]] = []
    for name, index in entries or []:
        parsed = parse_catalog_series_entries(str(name or ""))
        if len(parsed) > 1:
            found.extend(parsed)
        elif parsed:
            found.append((parsed[0][0], parsed[0][1] or str(index or "")))
        elif name:
            found.append((str(name), str(index or "")))
    if not found and fallback_name:
        found.append((fallback_name, str(fallback_index or "")))
    return found


def _discard_catalog(meta: BookMeta, source: str) -> None:
    """Drop every field that came from a rejected catalog match, including its year."""
    discarded_year = {"hardcover": meta.hc_year, "openlibrary": meta.ol_year, "wikidata": getattr(meta, "wd_year", None)}.get(source)
    if source == "hardcover":
        meta.hc_title = ""
        meta.hc_author = ""
        meta.hc_series = ""
        meta.hc_index = ""
        meta.hc_year = None
        meta.hc_sure = False
    elif source == "openlibrary":
        meta.ol_title = ""
        meta.ol_author = ""
        meta.ol_series = ""
        meta.ol_index = ""
        meta.ol_year = None
        meta.ol_isbn = False
    elif source == "wikidata":
        meta.wd_title = ""
        meta.wd_author = ""
        meta.wd_series = ""
        meta.wd_index = ""
        meta.wd_year = None
    file_year = meta.file_year if isinstance(meta.file_year, int) else None
    name_year = meta.name_year if isinstance(getattr(meta, "name_year", None), int) else None
    fallback = file_year if file_year is not None else name_year
    remaining = [year for year in (meta.hc_year, meta.ol_year, getattr(meta, "wd_year", None)) if isinstance(year, int)]
    attributed = meta.year_source == source or (
        isinstance(meta.year, int)
        and isinstance(discarded_year, int)
        and meta.year == discarded_year
        and meta.year not in remaining
    )
    if attributed:
        meta.year = fallback
        meta.year_source = "file" if file_year is not None and meta.year == file_year else (
            "filename" if isinstance(meta.year, int) else ""
        )
    if meta.cover_source and source.casefold() in meta.cover_source.casefold():
        meta.cover_url = ""
        meta.cover_id = None
        meta.cover_source = ""


def apply_hardcover(meta: BookMeta, hit) -> None:
    """Hardcover is curated. A strong title and author match can stand alone."""
    if hit is None:
        return
    from keeper.names import usable_text

    from keeper.series_id import catalog_series_pair, parse_catalog_series_entries

    source_title = meta.file_title or meta.title or meta.filename
    if derivative_catalog_title(getattr(hit, "title", "") or "", source_title):
        _discard_catalog(meta, "hardcover")
        meta.notes.append("The catalog match was a study guide or summary, so the file title stays.")
        return
    meta.hc_title = usable_text(hit.title)
    meta.hc_author = usable_text(hit.author)
    series_name, embedded_index = catalog_series_pair(usable_text(hit.series))
    from keeper.wikidata import non_book_series

    if series_name and non_book_series(series_name):
        series_name = ""
        embedded_index = ""
        meta.notes.append("A non-book series was ignored.")
        hit_index = ""
    else:
        hit_index = hit.series_index or ""
    meta.hc_series = series_name
    meta.hc_index = clean_series_index(embedded_index or hit_index)
    meta.hc_series_entries = _stored_series_entries(getattr(hit, "series_entries", ()), meta.hc_series, meta.hc_index)
    meta.hc_year = hit.year if isinstance(hit.year, int) else None
    meta.hc_sure = bool(getattr(hit, "confident", False) and meta.hc_series and meta.hc_index)
    cover = str(getattr(hit, "cover_url", "") or "")
    if cover:
        meta.cover_url = cover
        meta.cover_source = "Hardcover"
    if meta.hc_title and _should_take_curated_title(meta, meta.hc_title):
        meta.title = meta.hc_title
        meta.title_source = "hardcover"
    if meta.hc_series:
        meta.series = meta.hc_series
        if meta.hc_index:
            meta.series_index = meta.hc_index
        meta.series_source = "hardcover"
    if meta.year is None and isinstance(meta.hc_year, int):
        meta.year = meta.hc_year
        meta.year_source = "hardcover"
    meta.catalog_no_series = not bool(meta.hc_series)
    meta.notes.insert(0, "Series from Hardcover.")


def apply_open_library(meta: BookMeta, hit) -> None:
    """Use a confident Open Library match as the published name. Otherwise keep the file."""
    if hit is None or not getattr(hit, "confident", False):
        meta.notes.append("Open Library had no confident match, so this uses the file.")
        if hit is not None:
            meta.catalog_rejected = True
        return
    from keeper.names import usable_text

    original = meta.file_title or meta.title
    title = usable_text(_plain_quotes(hit.title or ""))
    if derivative_catalog_title(title or hit.title or "", original or meta.filename):
        _discard_catalog(meta, "openlibrary")
        meta.notes.append("Open Library matched a study guide or summary, so the file title stays.")
        meta.catalog_rejected = True
        return
    meta.ol_title = title
    meta.ol_isbn = getattr(hit, "matched_by", "") == "isbn"
    if isinstance(getattr(hit, "cover_id", None), int):
        meta.cover_id = hit.cover_id
        meta.cover_source = meta.cover_source or "Open Library"
    if isinstance(hit.year, int):
        meta.ol_year = hit.year
        if meta.year is None:
            meta.year = hit.year
            meta.year_source = "openlibrary"
    if title and (meta.ol_isbn or looks_junk(meta.title, meta.filename) or _title_score(meta.title, title) >= 0.55):
        meta.title = title
        meta.title_source = "openlibrary"
    elif hit.title:
        meta.needs_look = True
        meta.notes.append("Open Library's title was not a clean name, so this needs a look.")
    author = usable_text(display_author("", _plain_quotes(hit.author or "")))
    meta.ol_author = author
    if author and meta.author and meta.author_source in {"file", "hardcover", "filename"} and _close_author(meta.author, author):
        author = meta.author
    if author:
        meta.author = author
        meta.author_source = "openlibrary"
    elif hit.author:
        meta.needs_look = True
        meta.notes.append("Open Library's author was not a clean name, so this needs a look.")
    from keeper.series_id import catalog_series_pair, parse_catalog_series_entries

    series_name, embedded_index = catalog_series_pair(usable_text(hit.series))
    from keeper.wikidata import non_book_series

    series = series_name
    if series and non_book_series(series):
        series = ""
        series_name = ""
        embedded_index = ""
        meta.notes.append("A non-book series was ignored.")
    meta.ol_series = series
    meta.ol_index = clean_series_index(embedded_index or ("" if not series else hit.series_index) or "")
    stored = getattr(hit, "series_entries", ()) or parse_catalog_series_entries(usable_text(hit.series))
    meta.ol_series_entries = _stored_series_entries(stored, meta.ol_series, meta.ol_index)
    if series:
        meta.series = series
        meta.series_index = meta.ol_index or clean_series_index(meta.series_index)
        meta.series_source = "openlibrary"
    elif hit.series:
        meta.needs_look = True
        if not usable_text(meta.series):
            meta.series = ""
            meta.series_index = ""
        meta.notes.append("Open Library's series name was not a clean name, so this needs a look.")
    elif meta.series:
        meta.notes.append(f"Series {meta.series} was kept from the file.")
    if not meta.ol_series and not meta.hc_series:
        meta.catalog_no_series = True
    elif meta.ol_series:
        meta.catalog_no_series = False
    meta.notes.insert(0, "Published name from Open Library.")
    if original and _fold(original) != _fold(meta.title):
        meta.notes.append(f"The file title was {original}.")


def apply_wikidata(meta: BookMeta, hit) -> None:
    """Wikidata names the series. A year already read from the book stays."""
    if hit is None or not getattr(hit, "confident", False):
        meta.notes.append("Wikidata had no matching literary work, so the series and year stay as they were.")
        return
    from keeper.names import usable_text
    from keeper.wikidata import choose_title, folder_name

    source_title = meta.file_title or meta.title or meta.filename
    if derivative_catalog_title(getattr(hit, "title", "") or "", source_title):
        _discard_catalog(meta, "wikidata")
        meta.notes.append("Wikidata matched a study guide or summary, so the file title stays.")
        return
    title = choose_title(meta.title, hit.title)
    if title:
        meta.title = title
        if usable_text(hit.title) and _fold(hit.title) == _fold(title):
            meta.title_source = "wikidata"
    from keeper.series_id import catalog_series_pair

    series_name, embedded_index = catalog_series_pair(folder_name(usable_text(hit.series)))
    from keeper.wikidata import non_book_series

    series = series_name
    if series and non_book_series(series):
        series = ""
        series_name = ""
        embedded_index = ""
        hit_index = ""
        meta.notes.append("A non-book series was ignored.")
    else:
        hit_index = hit.series_index or ""
    meta.wd_title = usable_text(hit.title)
    meta.wd_author = usable_text(hit.author)
    meta.wd_series = series
    meta.wd_index = clean_series_index(embedded_index or hit_index)
    meta.wd_year = hit.year if isinstance(hit.year, int) else None
    if series:
        meta.series = series
        if meta.wd_index:
            meta.series_index = meta.wd_index
        meta.series_source = "wikidata"
    if isinstance(hit.year, int) and meta.year is None:
        meta.year = hit.year
        meta.year_source = "wikidata"
    meta.notes.insert(0, "Series and year from Wikidata.")


_OMNIBUS = re.compile(
    r"\b(omnibus|box ?set|boxset|collection set|books set|complete (series|collection)|"
    r"\d+\s*-\s*\d+\s+books)\b",
    re.IGNORECASE,
)


def mark_omnibus(meta: BookMeta) -> None:
    """A boxed set stays loose in Books/. It is not book 1 of the series."""
    blob = " ".join([meta.title or "", meta.file_title or "", meta.filename or ""])
    if not _OMNIBUS.search(blob):
        return
    meta.omnibus = True
    meta.series = ""
    meta.series_index = ""
    meta.needs_look = True
    meta.notes.append("This looks like an omnibus or boxed set, so it stays loose in Books.")


def settle_confidence(meta: BookMeta) -> None:
    """Looks right only when two sources agree, or the ISBN matched. Otherwise it needs a look."""
    if meta.omnibus:
        meta.needs_look = True
        return
    from keeper.series_id import apply_series_decision

    from keeper.identify import finish_truncated_title

    confirmed = apply_series_decision(meta)
    finish_truncated_title(meta)
    if meta.truncated:
        confirmed = False
    if meta.matched and not meta.grammar_only and not meta.truncated and not any("different series" in note for note in meta.notes):
        if (meta.series and meta.series_index) or (meta.catalog_no_series and not meta.series):
            meta.needs_look = False
            confirmed = True
    discard_derivative_fields(meta)
    _choose_year(meta)
    polish_book_title(meta)
    if meta.year_disputed or meta.truncated:
        meta.needs_look = True
        from keeper.fields import apply_field_verdicts

        apply_field_verdicts(meta)
        return
    if meta.wiki_failed and not _another_series_source(meta):
        if not any("Wikidata did not answer" in note for note in meta.notes):
            meta.notes.append("Wikidata did not answer.")
    if confirmed and not meta.needs_look:
        from keeper.fields import apply_field_verdicts

        apply_field_verdicts(meta)
        return
    if not meta.series and (meta.ol_series or meta.wd_series or meta.file_series or meta.sibling_series):
        meta.needs_look = True
        if not any("needs a look" in note for note in meta.notes):
            meta.notes.append("This belongs in a series, so it is not a loose book. This needs a look.")
        from keeper.fields import apply_field_verdicts

        apply_field_verdicts(meta)
        return
    if _sources_agree(meta):
        meta.needs_look = False
    else:
        meta.needs_look = True
        if not any("needs a look" in note for note in meta.notes):
            meta.notes.append("Only one source confirms this name, so this needs a look.")
    from keeper.fields import apply_field_verdicts

    apply_field_verdicts(meta)


def keep_series_membership(meta: BookMeta) -> None:
    """Do not leave a book loose when a source already named its series."""
    if meta.omnibus or meta.series:
        return
    for name, index, source in (
        (meta.hc_series, meta.hc_index, "hardcover"),
        (meta.wd_series, meta.wd_index, "wikidata"),
        (meta.ol_series, meta.ol_index, "openlibrary"),
        (meta.sibling_series, meta.sibling_index, "siblings"),
        (meta.file_series, meta.file_index, "file"),
    ):
        if not name:
            continue
        meta.series = name
        meta.series_index = clean_series_index(index)
        meta.series_source = meta.series_source or source
        return


def _consensus_publication_year(meta: BookMeta, filename_year: int | None) -> int | None:
    """When Hardcover is 1–2 years off, keep the year the filename and another catalog share."""
    hc = meta.hc_year if isinstance(meta.hc_year, int) else None
    if hc is None or not isinstance(filename_year, int) or abs(hc - filename_year) not in {1, 2}:
        return None
    ol = meta.ol_year if isinstance(meta.ol_year, int) else None
    wd = meta.wd_year if isinstance(getattr(meta, "wd_year", None), int) else None
    if ol == filename_year or wd == filename_year:
        return filename_year
    if isinstance(ol, int) and ol == wd:
        return ol
    return None


def discard_derivative_fields(meta: BookMeta) -> bool:
    """A study guide or summary contributes no title, year, series, or index."""
    source_title = meta.file_title or meta.title or meta.filename
    dropped = False
    for source, title in (
        ("hardcover", meta.hc_title),
        ("openlibrary", meta.ol_title),
        ("wikidata", meta.wd_title),
    ):
        if derivative_catalog_title(title or "", source_title):
            _discard_catalog(meta, source)
            dropped = True
    return dropped


def _choose_year(meta: BookMeta) -> None:
    """Catalog first publication wins. An OPF date is used only when it agrees."""
    discard_derivative_fields(meta)
    filename_year = meta.name_year if isinstance(meta.name_year, int) else (
        meta.year if meta.year_source == "filename" and isinstance(meta.year, int) else None
    )
    catalog = []
    source_title = meta.file_title or meta.title or meta.filename
    if isinstance(meta.hc_year, int) and not derivative_catalog_title(meta.hc_title or "", source_title):
        catalog.append(("hardcover", meta.hc_year))
    if isinstance(meta.ol_year, int) and not derivative_catalog_title(meta.ol_title or "", source_title):
        catalog.append(("openlibrary", meta.ol_year))
    if isinstance(getattr(meta, "wd_year", None), int) and not derivative_catalog_title(meta.wd_title or "", source_title):
        catalog.append(("wikidata", meta.wd_year))
    if catalog:
        consensus = _consensus_publication_year(meta, filename_year)
        if consensus is not None:
            meta.year = consensus
            meta.year_source = "filename" if consensus == filename_year else "wikidata"
            meta.year_disputed = False
            return
        agreed = [item for item in catalog if filename_year is not None and item[1] == filename_year]
        counts: dict[int, int] = {}
        for _source, item in catalog:
            counts[item] = counts.get(item, 0) + 1
        corroborated = [item for item, count in counts.items() if count >= 2]
        if agreed:
            source, year = agreed[0]
        elif len(corroborated) == 1:
            year = corroborated[0]
            source = next(item[0] for item in catalog if item[1] == year)
        else:
            preferred = next((item for item in catalog if item[0] == "wikidata"), None)
            preferred = preferred or next((item for item in catalog if item[0] == "hardcover"), None)
            preferred = preferred or catalog[0]
            source, year = preferred
            library_years = [item[1] for item in catalog if item[0] == "openlibrary"]
            wiki_years = [item[1] for item in catalog if item[0] == "wikidata"]
            hardcover_years = [item[1] for item in catalog if item[0] == "hardcover"]
            study_guide = bool(getattr(meta, "catalog_rejected", False)) or any("study guide" in note.casefold() or "summary" in note.casefold() for note in meta.notes)
            if (
                study_guide
                and not hardcover_years
                and library_years
                and wiki_years
                and min(wiki_years) >= min(library_years) + 5
            ):
                source, year = "openlibrary", min(library_years)
        from keeper.fields import reconcile_publication_year

        guarded = reconcile_publication_year(meta, year)
        if isinstance(guarded, int) and guarded != year:
            meta.year = guarded
            meta.year_source = "file" if meta.file_year == guarded else "filename"
            meta.year_disputed = False
            return
        meta.year = year
        meta.year_source = source
        meta.year_disputed = False
        return
    file_year = meta.file_year if isinstance(meta.file_year, int) else None
    if filename_year is not None and file_year is not None and file_year != filename_year:
        meta.year = filename_year
        meta.year_source = "filename"
        meta.year_disputed = True
        meta.needs_look = True
        if not any("disagree on the year" in note for note in meta.notes):
            meta.notes.append("The sources disagree on the year, so this needs a look.")
        return
    if filename_year is not None:
        meta.year = filename_year
        meta.year_source = "filename"
        meta.year_disputed = False
        return
    if file_year is not None:
        meta.year = file_year
        meta.year_source = "file"
        meta.year_disputed = False
        if isinstance(meta.wd_year, int) and meta.wd_year != file_year and not any("disagree on the year" in note for note in meta.notes):
            meta.notes.append("The sources disagree on the year.")
        return
    if isinstance(meta.wd_year, int):
        meta.year = meta.wd_year
        meta.year_source = "wikidata"
        meta.year_disputed = False


def source_line(meta: BookMeta) -> str:
    """Which source supplied the series and the year. Shown on the book card."""
    from keeper.fields import field_source_line

    compact = field_source_line(meta)
    if compact:
        return compact
    if meta.series:
        series = _source_label(meta.series_source)
        if any("your library" in note for note in meta.notes) and "your library" not in series:
            series = f"{series}, your library"
        series_bit = f"Series from {series}"
    else:
        series_bit = "No series found"
    if meta.wiki_failed and not _another_series_source(meta):
        series_bit = f"{series_bit}; Wikidata did not answer"
    year_bit = f"Year from {_year_label(meta.year_source)}" if isinstance(meta.year, int) else "No year found"
    return f"{series_bit}. {year_bit}."


def _source_label(source: str) -> str:
    return {
        "hardcover": "Hardcover",
        "wikidata": "Wikidata",
        "openlibrary": "Open Library",
        "filename": "filename",
        "file": "the book",
        "siblings": "your library",
        "library": "your library",
    }.get(source, source or "the book")


def _author_overlaps_title(author: str, title: str) -> bool:
    """True when the author field is really the title, or most of its words."""
    if not author or not title:
        return False
    if _title_score(author, title) >= 0.55:
        return True
    author_words = [word for word in re.findall(r"[a-z0-9]+", author.casefold()) if word not in {"a", "an", "the"}]
    title_words = set(re.findall(r"[a-z0-9]+", title.casefold()))
    if not author_words:
        return False
    shared = sum(1 for word in author_words if word in title_words)
    return shared / len(author_words) >= 0.6


def _close_author(left: str, right: str) -> bool:
    """One shared person is enough when the file lists more than one author."""
    if _one_author(left, right):
        return True
    from keeper.series_id import normalize_author

    def parts(text: str) -> list[str]:
        shown = normalize_author(text) or str(text or "")
        return [part.strip() for part in re.split(r"\s*(?:&|;|\band\b)\s*", shown) if part.strip()]

    lefts = parts(left)
    rights = parts(right)
    if len(lefts) < 2 and len(rights) < 2:
        return False
    return any(_one_author(person, other) for person in lefts for other in rights)


def _one_author(left: str, right: str) -> bool:
    from keeper.openlibrary import _similar

    if _similar(left, right) >= 0.84:
        return True
    a = str(left or "").split()
    b = str(right or "").split()
    if not a or not b:
        return False
    return a[0][:1].casefold() == b[0][:1].casefold() and _similar(a[-1], b[-1]) >= 0.8


def _another_series_source(meta: BookMeta) -> bool:
    return bool(meta.opf_series or meta.hc_series or meta.ol_series or meta.name_series or meta.folder_series)


def _year_label(source: str) -> str:
    return {
        "file": "the book",
        "filename": "the filename",
        "hardcover": "Hardcover",
        "openlibrary": "Open Library",
        "wikidata": "Wikidata",
    }.get(source, source or "the book")


def _year_from_filename(filename: str) -> int | None:
    match = re.search(r"\(((?:1[0-9]|20)\d{2})\)", _stem(filename))
    if not match:
        return None
    return int(match.group(0)[1:5])


def _file_states_its_shelf(meta: BookMeta) -> bool:
    """The book's own metadata names the series, the number, the title, and the year.

    A filename alone does not. A second source that names a different series does not.
    """
    from keeper.wikidata import folder_name

    if meta.omnibus:
        return False
    if meta.series_source != "file" or meta.title_source not in {"file", "filename"}:
        return False
    if not meta.series or not clean_series_index(meta.series_index) or not isinstance(meta.year, int):
        return False
    chosen = _series_stem(folder_name(meta.series))
    if not chosen:
        return False
    for name in (meta.ol_series, meta.wd_series):
        stem = _series_stem(folder_name(name))
        if stem and stem != chosen:
            return False
    return True


def _sources_agree(meta: BookMeta) -> bool:
    from keeper.wikidata import folder_name

    titles = [_fold(meta.parsed_title), _fold(meta.file_title), _fold(meta.ol_title), _fold(meta.wd_title)]
    authors = [_fold(meta.file_author), _fold(meta.ol_author), _fold(meta.wd_author)]
    identity = meta.ol_isbn or (_agreed(titles) and _agreed(authors))
    if not identity:
        return False
    keys = []
    for name, index in (
        (meta.file_series, meta.file_index),
        (meta.ol_series, meta.ol_index),
        (meta.wd_series, meta.wd_index),
        (meta.sibling_series, meta.sibling_index),
    ):
        stem = _series_stem(folder_name(name))
        if stem:
            keys.append((stem, clean_series_index(index)))
    if meta.series:
        chosen = (_series_stem(folder_name(meta.series)), clean_series_index(meta.series_index))
        if not chosen[1]:
            return False
        support = [key for key in keys if key == chosen]
        if len(support) < 2 and not (meta.ol_isbn and len(support) >= 1):
            return False
        if len({key for key in keys}) > 1 and len(support) < 2:
            return False
    elif meta.wd_title and not meta.wd_series and not meta.ol_isbn:
        # Wikidata found the book and no series. That is a gap, not proof it is standalone.
        return False
    return True


def _agreed(values: list[str]) -> bool:
    present = [value for value in values if value]
    return any(present.count(item) >= 2 for item in set(present))


def adopt_sibling_series(metas: list) -> None:
    """Fill a missing Wikidata series from the folder the author's other books already use.

    The number still has to come from the file or from Open Library. Nothing is invented.
    """
    from keeper.wikidata import folder_name

    groups: dict[str, list] = {}
    for meta in metas:
        if getattr(meta, "omnibus", False):
            continue
        key = _author_key(getattr(meta, "author", ""))
        if key:
            groups.setdefault(key, []).append(meta)
    for items in groups.values():
        known: dict[str, str] = {}
        for meta in items:
            for raw in (getattr(meta, "wd_series", ""), getattr(meta, "ol_series", "")):
                folder = folder_name(raw)
                stem = _series_stem(folder)
                if stem:
                    known.setdefault(stem, folder)
        if not known:
            continue
        for meta in items:
            if getattr(meta, "wd_series", ""):
                continue
            clue_folder = ""
            clue_index = ""
            for name, index in (
                (getattr(meta, "file_series", ""), getattr(meta, "file_index", "")),
                (getattr(meta, "ol_series", ""), getattr(meta, "ol_index", "")),
            ):
                stem = _series_stem(folder_name(name))
                if not stem or stem not in known:
                    continue
                backed = any(
                    other is not meta
                    and _series_stem(folder_name(other.wd_series or other.ol_series or "")) == stem
                    for other in items
                )
                if not backed:
                    continue
                clue_folder = known[stem]
                clue_index = clean_series_index(index)
                break
            if not clue_folder or not clue_index:
                continue
            meta.sibling_series = clue_folder
            meta.sibling_index = clue_index
            own = _series_stem(folder_name(meta.series))
            if not own or own == _series_stem(clue_folder):
                meta.series = clue_folder
                meta.series_source = meta.series_source or "siblings"
                if not meta.series_index:
                    meta.series_index = clue_index
                meta.notes.append(f"Series {clue_folder} follows the other books by this author.")
        if len(known) == 1:
            folder = next(iter(known.values()))
            for meta in items:
                if meta.omnibus or meta.series or meta.wd_series:
                    continue
                meta.series = folder
                meta.series_source = "siblings"
                meta.sibling_series = folder
                meta.notes.append(
                    f"Series {folder} follows the other books by this author. The number was not in the file."
                )


def _author_key(author: str) -> str:
    tokens = [token for token in _fold(author).split() if token not in {"jr", "sr", "ii", "iii"} and len(token) > 1]
    if not tokens:
        return ""
    return f"{tokens[-1]} {tokens[0]}"


def _series_stem(name: str) -> str:
    words = _fold(name).split()
    while words and words[-1] in {"saga", "trilogy", "tetralogy", "duology", "series", "sequence"}:
        words.pop()
    if words and words[0] == "the":
        words = words[1:]
    return " ".join(words)


def _confirmation_key(sentence: str) -> str:
    match = re.match(r"(?i)^(Series .+? \S+) is confirmed by .+\.$", sentence.strip())
    return match.group(1).casefold() if match else ""


def _dedupe_reason(reason: str) -> str:
    """Drop a sentence that was already printed, and keep the fullest series confirmation."""
    parts = [part.strip() for part in re.split(r"(?<=\.)\s+", str(reason or "")) if part.strip()]
    best: dict[str, str] = {}
    for part in parts:
        key = _confirmation_key(part)
        if not key:
            continue
        current = best.get(key)
        if current is None or len(part) > len(current):
            best[key] = part
    kept = []
    seen = set()
    used = set()
    for part in parts:
        key = _confirmation_key(part)
        if key:
            if key in used:
                continue
            part = best[key]
            used.add(key)
        if part in seen:
            continue
        seen.add(part)
        kept.append(part)
    return " ".join(kept)


def describe(meta: BookMeta) -> tuple[str, str]:
    verdicts = list(getattr(meta, "field_verdicts", []) or [])
    flagged = (
        meta.needs_look
        or meta.omnibus
        or meta.year_disputed
        or any(getattr(item, "verdict", "") == "NEEDS LOOK" for item in verdicts)
    )
    notes = list(meta.notes)
    if not flagged:
        notes = [note for note in notes if "needs a look" not in str(note).casefold()]
    if flagged:
        reason = "Book suggestion from the file."
        if notes:
            reason = f"{reason} {' '.join(notes)}"
        if "needs a look" not in reason.lower():
            reason += " This needs a look."
        return _dedupe_reason(reason)[:2000], "review"
    if verdicts and all(item.verdict in {"PASS", "unverified"} for item in verdicts):
        reason = "Book suggestion from the file."
        if notes:
            reason = f"{reason} {' '.join(notes)}"
        return _dedupe_reason(reason)[:2000], "high"
    if any("No catalog matched this book" in note for note in notes):
        reason = "Book suggestion from the file."
        if notes:
            reason = f"{reason} {' '.join(notes)}"
        return _dedupe_reason(reason)[:2000], "high"
    confirmed = any("confirmed by" in note or "nothing contradicts" in note for note in notes)
    if not meta.series and not meta.needs_look and not meta.omnibus and any("catalog record has no series" in note for note in notes):
        reason = "Book suggestion from the file."
        if notes:
            reason = f"{reason} {' '.join(notes)}"
        return _dedupe_reason(reason)[:2000], "high"
    if meta.series and not meta.needs_look and not meta.omnibus and confirmed:
        origin = {
            "filename": "the filename",
            "file": "the file",
            "hardcover": "Hardcover",
            "openlibrary": "Open Library",
            "wikidata": "Wikidata",
        }.get(meta.series_source, "the file")
        confidence = "high"
        reason = f"Book suggestion from {origin}."
        if notes:
            reason = f"{reason} {' '.join(notes)}"
        return _dedupe_reason(reason)[:2000], confidence
    if _file_states_its_shelf(meta):
        origin = "the file" if meta.series_source == "file" else "the filename"
        confidence = "high"
    elif meta.needs_look:
        origin = "Open Library"
        confidence = "review"
    elif meta.title_source == "wikidata" or meta.series_source == "wikidata":
        origin = "Wikidata"
        confidence = "high"
    elif meta.title_source == "openlibrary":
        origin = "Open Library"
        confidence = "high"
    elif meta.title_source == "filename" or meta.author_source == "filename":
        origin = "the filename"
        confidence = "review"
    else:
        origin = "the file"
        confidence = "review"
    reason = f"Book suggestion from {origin}."
    if notes:
        reason = f"{reason} {' '.join(notes)}"
    if confidence == "review" and "needs a look" not in reason:
        reason += " This needs a look."
    return _dedupe_reason(reason)[:2000], confidence


def _fill_or_compare(meta: BookMeta, field_name: str, incoming: str, source_field: str) -> None:
    incoming = (incoming or "").strip()
    if not incoming:
        return
    current = getattr(meta, field_name)
    source = getattr(meta, source_field)
    junk = looks_junk(current, meta.filename) or source == "filename" or not current
    if junk:
        setattr(meta, field_name, incoming)
        setattr(meta, source_field, "openlibrary")
        meta.notes.append(f"Open Library supplied the {field_name} {incoming}.")
        return
    if _fold(current) != _fold(incoming):
        meta.disagreement = True
        meta.notes.append(
            f"The file {field_name} is {current} and Open Library says {incoming}. The file value was kept."
        )


def _from_filename(meta: BookMeta) -> None:
    from keeper.series_id import filename_clue

    clue = filename_clue(meta.filename)
    if clue is not None:
        title, series, index, author, year = clue
        meta.title = title or "Untitled"
        meta.author = author or "Unknown"
        meta.series = series
        meta.series_index = index
        meta.name_series = series
        meta.name_index = index
        meta.name_author = author
        meta.parsed_title = title
        meta.year = year
        meta.title_source = "filename"
        meta.author_source = "filename"
        meta.series_source = "filename" if series else ""
        meta.year_source = "filename" if year else ""
        return
    stem = _stem(meta.filename)
    year = None
    match = re.search(r"\((19|20)\d{2}\)\s*$", stem)
    if match:
        year = int(match.group(0)[1:5])
        stem = stem[: match.start()].strip(" -")
    if " - " in stem:
        author, title = stem.split(" - ", 1)
    else:
        author, title = "Unknown", stem or "Untitled"
    meta.title = title.strip() or "Untitled"
    meta.author = display_author("", author.strip()) or "Unknown"
    meta.year = year
    meta.title_source = "filename"
    meta.author_source = "filename"
    if year:
        meta.year_source = "filename"


def _fill_filename_gaps(meta: BookMeta) -> None:
    guessed = BookMeta(filename=meta.filename, kepub=meta.kepub)
    _from_filename(guessed)
    if not meta.title:
        meta.title = guessed.title
        meta.title_source = "filename"
    if not meta.author:
        meta.author = guessed.author
        meta.author_source = "filename"
    if meta.year is None and guessed.year and meta.year_source == "":
        meta.year = guessed.year
        meta.year_source = "filename"


def _from_opf(root, meta: BookMeta) -> None:
    creators = []
    titles = []
    dated: list[tuple[str, str]] = []
    identifiers = []
    metas = []
    for el in root.iter():
        local = _local(el.tag)
        text = (el.text or "").strip()
        if local == "title" and text:
            titles.append(text)
        elif local == "creator":
            creators.append(
                {
                    "text": text,
                    "role": _attr(el, "role"),
                    "file_as": _attr(el, "file-as"),
                    "id": el.attrib.get("id") or "",
                }
            )
        elif local == "date" and text:
            dated.append((text, _attr(el, "event")))
        elif local == "identifier" and text:
            identifiers.append(text)
        elif local == "meta":
            metas.append(el)
    for el in metas:
        refines = (el.attrib.get("refines") or "").lstrip("#")
        prop = el.attrib.get("property") or ""
        content = (el.text or el.attrib.get("content") or "").strip()
        if not refines or not content:
            continue
        for creator in creators:
            if creator["id"] != refines:
                continue
            if prop == "file-as":
                creator["file_as"] = content
            elif prop == "role":
                creator["role"] = content
    chosen = _pick_creator(creators)
    if titles:
        meta.title = titles[0]
        meta.title_source = "file"
    if chosen:
        meta.author = display_author(chosen["file_as"], chosen["text"])
        meta.author_source = "file"
    for el in metas:
        prop = (_attr(el, "property") or el.attrib.get("name") or "").casefold()
        content = (el.text or el.attrib.get("content") or "").strip()
        if prop in {"dcterms:date", "date"} and content:
            dated.append((content, "publication"))
    year = _publication_year(dated, _filename_year(meta.filename))
    if year:
        meta.year = year
        meta.year_source = "file"
    isbn = _isbn(identifiers)
    if isbn:
        meta.isbn = isbn
    series, index = _series(metas)
    if series:
        meta.series = series
        meta.series_index = clean_series_index(index)
        meta.series_source = "file"
        meta.opf_series = meta.series
        meta.opf_index = meta.series_index
    if not meta.series:
        _guess_series(meta)


def display_author(file_as: str, text: str) -> str:
    """Show 'First Last'. file-as and 'Last, First' both flip."""
    for source in (text, file_as):
        flipped = _flip_last_first(source)
        if flipped:
            return _space_initials(flipped)
    return _space_initials((text or file_as or "").strip())


def _space_initials(name: str) -> str:
    """'A.B. Surname' and 'C. D E Person' both show a period and a space."""
    text = re.sub(r"\.(?=[A-Za-z])", ". ", name or "")
    parts = text.split()
    shown = []
    for part in parts:
        bare = part[:-1] if part.endswith(".") else part
        if len(bare) == 1 and bare.isalpha():
            shown.append(f"{bare.upper()}.")
        else:
            shown.append(part)
    return " ".join(shown)


def _flip_last_first(value: str) -> str:
    """'Le Guin, Ursula K.' and 'King, Stephen, Jr.' become display names."""
    source = " ".join((value or "").split())
    if "," not in source:
        return ""
    parts = [part.strip() for part in source.split(",") if part.strip()]
    if len(parts) < 2:
        return ""
    suffix = ""
    if len(parts) >= 3 and _is_suffix(parts[-1]):
        suffix = _suffix_text(parts[-1])
        parts = parts[:-1]
    if len(parts) != 2:
        return ""
    last, first = parts
    if not first or not last:
        return ""
    display = f"{first} {last}"
    if suffix:
        display = f"{display} {suffix}"
    return display


def _plain_quotes(value: str) -> str:
    return (
        (value or "")
        .replace("\u2019", "'")
        .replace("\u2018", "'")
        .replace("\u201c", '"')
        .replace("\u201d", '"')
    )


def clean_book_title(value: str) -> str:
    """Drop archive tags, hashes, and parenthetical junk such as '(RR version)'."""
    text = _plain_quotes(value or "")
    text = re.sub(r"\s+--\s+Anna's Archive\b.*", "", text, flags=re.IGNORECASE)
    text = re.sub(
        r"\s*\((?:[^)]*(?:version|retail|epub|scan|archive|pug|sans|azw3|mobi|pdf)[^)]*)\)",
        "",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(r"\s+[0-9a-fA-F]{32,64}\s*$", "", text)
    return " ".join(text.split()).strip(" -_")


def _looks_like_catalog_line(title: str) -> bool:
    text = title or ""
    return bool(re.search(r",\s+\S.*\s-\s+", text) or re.search(r"(?i)\bseries\s+\d+\b", text) and " - " in text)


def _looks_like_title_name(name: str) -> bool:
    words = (name or "").split()
    if len(words) < 3:
        return False
    return not any("." in word for word in words[:2])


def _series_from_display_title(meta: BookMeta) -> None:
    from keeper.series_id import parse_title_patterns

    if meta.name_series and meta.name_index:
        return
    _title, series, index = parse_title_patterns(meta.title or "")
    if series and not meta.name_series:
        meta.name_series = series
    if index and not meta.name_index:
        meta.name_index = index
    if series and not meta.series:
        meta.series = series
        meta.series_index = index
        meta.series_source = meta.series_source or "filename"


def looks_like_person(name: str) -> bool:
    """'Matt Dinniman' is a person. 'DoctorHepa' is not."""
    shown = display_author("", name) or " ".join((name or "").split())
    if not shown or looks_junk(shown):
        return False
    parts = [part for part in shown.replace(",", " ").split() if part]
    return len(parts) >= 2 and all(len(part) <= 24 for part in parts)


def _recover_swapped_title(meta: BookMeta) -> bool:
    """The author field sometimes holds the full title, and the filename holds the author."""
    prefix = (meta.parsed_title or "").strip()
    embedded = (meta.file_author or "").strip()
    person = (meta.name_author or "").strip()
    if not prefix or not embedded or not person:
        return False
    if _fold(embedded) == _fold(person):
        return False
    if not looks_like_person(person):
        return False
    left = re.sub(r"[^a-z0-9]+", "", prefix.casefold())
    right = re.sub(r"[^a-z0-9]+", "", embedded.casefold())
    if len(left) < 4 or len(right) <= len(left):
        return False
    window = embedded[: max(len(prefix) + 12, len(prefix))]
    if not (right.startswith(left) or _title_score(prefix, window) >= 0.84):
        return False
    meta.title = embedded
    meta.title_source = "file"
    meta.author = person
    meta.author_source = "filename"
    return True


def apply_filename_clues(meta: BookMeta) -> None:
    """Prefer a filename that names the series, title, and a real author over junk OPF."""
    from keeper.series_id import _dangling, filename_clue, filename_isbn

    clue = filename_clue(meta.filename)
    # "Series N_Title_Last, First" is the older splitter. Anna's Archive uses " -- ".
    if clue is not None and " -- " not in (meta.filename or ""):
        clue = None
    if clue is not None:
        title, series, index, author, year = clue
        meta.name_series = series
        meta.name_index = index
        meta.name_author = author
        meta.parsed_title = title or meta.parsed_title
        bad_title = (
            not meta.title
            or looks_junk(meta.title, meta.filename)
            or meta.title_source == "filename"
            or " -- " in (meta.title or "")
            or _looks_like_catalog_line(meta.title)
            or bool(re.fullmatch(r"\d+(?:\.\d+)?", meta.title or ""))
        )
        if title and bad_title:
            meta.title = title
            meta.title_source = "filename"
        if author and not _author_overlaps_title(author, title or meta.title) and (
            not looks_like_person(meta.author)
            or meta.author_source in {"", "filename"}
            or _looks_like_title_name(meta.author)
            or _author_overlaps_title(meta.author, title or meta.title)
        ):
            meta.author = author
            meta.author_source = "filename"
        if series and (not meta.series or meta.series_source in {"", "filename"} or looks_junk(meta.series, meta.filename)):
            meta.series = series
            meta.series_index = index
            meta.series_source = "filename"
        if year:
            meta.name_year = year
        if year and meta.year is None:
            meta.year = year
            meta.year_source = "filename"
        if (
            _dangling(title or "")
            and meta.file_title
            and not _looks_like_catalog_line(meta.file_title)
            and len(meta.file_title) > len(title or "")
        ):
            meta.title = meta.file_title
            meta.title_source = "file"
        isbn = filename_isbn(meta.filename)
        if isbn and not meta.isbn:
            meta.isbn = isbn
        _series_from_display_title(meta)
        return
    parsed = _split_filename(meta.filename)
    if not parsed:
        return
    title, series, index, author = parsed
    if series and (not meta.series or meta.series_source == "filename"):
        meta.series = series
        meta.series_index = clean_series_index(index)
        meta.series_source = "filename"
        meta.name_series = series
        meta.name_index = clean_series_index(index)
    shown = display_author("", author) if author else ""
    if shown and looks_like_person(shown):
        if not looks_like_person(meta.author) or _fold(shown) != _fold(meta.author):
            meta.author = shown
            meta.author_source = "filename"
    cleaned = clean_book_title(meta.title)
    if cleaned and cleaned != meta.title:
        meta.title = cleaned
    file_title = clean_book_title(title) if title else ""
    if not file_title and series and clean_series_index(index) == "1":
        file_title = series
    if file_title and (not meta.title or looks_junk(meta.title) or _title_score(meta.title, file_title) < 0.55):
        meta.title = file_title
        meta.title_source = "filename"


def _title_score(left: str, right: str) -> float:
    from difflib import SequenceMatcher

    a, b = _fold(left), _fold(right)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    return SequenceMatcher(None, a, b).ratio()


def _guess_series(meta: BookMeta) -> None:
    stem = _clean_filename_stem(meta.filename)
    from_title = _split_series(meta.title)
    parsed = from_title or _split_series(stem) or _split_filename(meta.filename)
    if not parsed:
        return
    title, series, index, author = parsed
    if title and (from_title or not meta.title or looks_junk(meta.title, meta.filename)):
        meta.title = title
    meta.series = series
    meta.series_index = clean_series_index(index)
    meta.series_source = meta.series_source or "filename"
    meta.name_series = series
    meta.name_index = clean_series_index(index)
    if author and (looks_junk(meta.author) or meta.author_source == "filename" or "," in meta.author):
        meta.author = display_author("", author)
        if meta.author_source == "filename" or not meta.author_source:
            meta.author_source = "filename"


def _split_series(title: str) -> tuple[str, str, str, str] | None:
    text = " ".join((title or "").split())
    patterns = (
        r"^(?P<title>.+?):\s*(?P<series>.+?),\s*Book\s+(?P<index>\d+(?:\.\d+)?)\s*$",
        r"^(?P<title>.+?)\s*\((?P<series>[^)#]+?)\s*#\s*(?P<index>\d+(?:\.\d+)?)\)\s*$",
        r"^(?P<series>.+?)\s+Book\s+(?P<index>\d+(?:\.\d+)?)\s*[-:]\s*(?P<title>.+)$",
        r"^(?P<series>.+?)\s+(?P<index>\d{1,3}(?:\.\d+)?)\s+-\s+(?P<title>.+)$",
    )
    for pattern in patterns:
        match = re.match(pattern, text, flags=re.IGNORECASE)
        if match:
            return (
                match.group("title").strip(" -"),
                match.group("series").strip(),
                match.group("index"),
                "",
            )
    return None


def _clean_filename_stem(filename: str) -> str:
    stem = _stem(filename)
    stem = re.sub(r"\s+--\s+Anna's Archive\b.*", "", stem, flags=re.IGNORECASE)
    stem = re.sub(r"\s+[0-9a-fA-F]{32,64}(?=\.|$)", "", stem)
    stem = re.sub(r"\s*\((?:19|20)\d{2}\)\s*$", "", stem)
    return stem.strip(" -_")


def _split_filename(filename: str) -> tuple[str, str, str, str] | None:
    stem = _clean_filename_stem(filename)
    numbered = re.match(
        r"^(?:(?P<lead>[^-]+?)\s+-\s+)?(?P<title>.+?)\s*\((?P<series>[^)#]+?)\s*#\s*(?P<index>\d+(?:\.\d+)?)\)\s*(?:-\s*(?P<author>.+))?$",
        stem,
    )
    if numbered:
        author = (numbered.group("author") or numbered.group("lead") or "").strip()
        return (
            numbered.group("title").strip(" -"),
            numbered.group("series").strip(),
            numbered.group("index"),
            author,
        )
    titled = re.match(
        r"^(?P<series>.+?)\s+(?P<index>\d+(?:\.\d+)?)_(?P<title>[^_]+)_(?P<author>.+)$",
        stem,
    )
    if titled:
        return (
            titled.group("title").strip(),
            titled.group("series").strip(),
            titled.group("index"),
            titled.group("author").strip(),
        )
    tail = re.match(
        r"^(?P<series>.+?)\s+(?P<index>\d+(?:\.\d+)?)_(?P<rest>.+)$",
        stem,
    )
    if not tail:
        return None
    rest = tail.group("rest").strip()
    series = tail.group("series").strip()
    index = tail.group("index")
    if _filename_author(rest):
        return ("", series, index, rest)
    return (rest, series, index, "")


def _filename_author(value: str) -> bool:
    text = " ".join(value.split())
    if "," in text:
        return True
    parts = text.split(" ")
    return 2 <= len(parts) <= 3


def _pick_creator(creators: list[dict]) -> dict | None:
    authors = [item for item in creators if item["role"].casefold() in {"aut", "author"}]
    pool = authors or creators
    for item in pool:
        if item["text"] or item["file_as"]:
            return item
    return None


def _series(metas) -> tuple[str, str]:
    name = index = ""
    collections: dict[str, dict[str, str]] = {}
    for el in metas:
        prop = el.attrib.get("property") or ""
        meta_name = (el.attrib.get("name") or "").casefold()
        content = (el.attrib.get("content") or el.text or "").strip()
        if meta_name == "calibre:series" and content:
            name = content
        elif meta_name == "calibre:series_index" and content:
            index = content
        elif meta_name in {"kobo.series", "kobo:series", "schema:series"} and content and not name:
            name = content
        elif meta_name in {"kobo.series_index", "kobo:series_index", "schema:series_index"} and content and not index:
            index = content
        elif prop in {"schema:series", "kobo:series"} and (el.text or content) and not name:
            name = (el.text or content).strip()
        elif prop == "belongs-to-collection":
            ident = el.attrib.get("id") or ""
            collections.setdefault(ident, {})["name"] = (el.text or "").strip()
        elif prop in {"collection-type", "group-position"}:
            refines = (el.attrib.get("refines") or "").lstrip("#")
            collections.setdefault(refines, {})[prop] = (el.text or content).strip()
    for item in collections.values():
        if item.get("collection-type", "series").casefold() not in {"series", ""}:
            continue
        if item.get("name"):
            return item["name"], item.get("group-position") or index
    return name, index


def _opf_name(archive: zipfile.ZipFile) -> str:
    root = _xml(archive, "META-INF/container.xml")
    for el in root.iter():
        if _local(el.tag) != "rootfile":
            continue
        full = el.attrib.get("full-path") or ""
        return _safe_member(full)
    raise EpubUnsafe("The book does not name its metadata file.")


def _xml(archive: zipfile.ZipFile, name: str):
    member = _safe_member(name)
    try:
        info = archive.getinfo(member)
    except KeyError:
        lowered = {item.filename.replace("\\", "/").lower(): item for item in archive.infolist()}
        info = lowered.get(member.lower())
        if info is None:
            raise
    if info.file_size > _MAX_MEMBER or info.compress_size > _MAX_MEMBER:
        raise EpubUnsafe("A file inside the book is too large.")
    if info.compress_size and info.file_size / max(info.compress_size, 1) > 100:
        raise EpubUnsafe("A file inside the book is too large.")
    data = archive.read(info)
    if len(data) > _MAX_MEMBER:
        raise EpubUnsafe("A file inside the book is too large.")
    if b"<!DOCTYPE" in data.upper() or b"<!ENTITY" in data.upper():
        raise EpubUnsafe("The book metadata is not safe to read.")
    try:
        from defusedxml.ElementTree import fromstring
        from defusedxml.common import DefusedXmlException
    except ImportError:
        from xml.etree import ElementTree as ET

        return ET.fromstring(data)
    try:
        return fromstring(data)
    except (DefusedXmlException, Exception) as exc:
        from xml.etree.ElementTree import ParseError

        if not isinstance(exc, (DefusedXmlException, ParseError)):
            raise
        raise EpubUnsafe("The book metadata is not safe to read.") from exc


def _safe_member(name: str) -> str:
    text = str(name or "").replace("\\", "/").lstrip("/")
    parts = [part for part in text.split("/") if part not in {"", "."}]
    if not parts or any(part == ".." for part in parts):
        raise EpubUnsafe("The book metadata path leaves the book.")
    return "/".join(parts)


def _isbn(values: list[str]) -> str:
    for value in values:
        match = re.search(r"(97[89][\d\-\s]{10,18}|[\d\-\s]{9,16}[\dXx])", value)
        if not match:
            continue
        digits = re.sub(r"[^0-9Xx]", "", match.group(0)).upper()
        if len(digits) in {10, 13}:
            return digits
    return ""


def _filename_year(filename: str) -> int | None:
    """A year written as '-- 2011 --' or '(2011)'. A bare number in the title is not a year."""
    stem = _stem(filename or "")
    marked = re.findall(r"(?:--|[(])\s*((?:1[0-9]|20)\d{2})\s*(?:--|[)])", stem)
    if not marked:
        return None
    return int(marked[-1])


def _publication_year(dated: list[tuple[str, str]], filename_year: int | None) -> int | None:
    """The publication date. A creation or modification date is not the edition year."""
    parsed = []
    for text, event in dated:
        match = re.search(r"(19|20)\d{2}", text or "")
        if match:
            parsed.append((int(match.group(0)), (event or "").casefold()))
    if not parsed:
        return None
    published = [year for year, event in parsed if "publi" in event]
    pool = published or [year for year, event in parsed if event not in {"creation", "modification", "modified"}]
    if not pool:
        return None
    if filename_year is not None and filename_year <= min(pool):
        return filename_year
    if filename_year in pool:
        return filename_year
    return max(pool)


def _should_take_curated_title(meta: BookMeta, curated: str) -> bool:
    """Use Hardcover's title when the file title is the series label, or the two titles agree."""
    from keeper.series_id import series_key

    current = meta.title or ""
    if not current or _looks_like_catalog_line(current):
        return True
    if meta.series and series_key(current) == series_key(meta.series):
        return True
    if re.fullmatch(rf"(?i){re.escape(meta.series or '')}\s+\d+(?:\.\d+)?", current.strip()):
        return True
    return _title_score(current, curated) >= 0.84


def _year(values: list[str]) -> int | None:
    found = []
    for value in values:
        match = re.search(r"(19|20)\d{2}", value)
        if match:
            found.append(int(match.group(0)))
    return max(found) if found else None


def _local(tag: str) -> str:
    return str(tag).rsplit("}", 1)[-1]


def _attr(el, name: str) -> str:
    for key, value in el.attrib.items():
        if _local(key) == name:
            return str(value or "").strip()
    return ""


def _stem(filename: str) -> str:
    text = filename
    lowered = text.lower()
    if lowered.endswith(".kepub.epub"):
        return text[: -len(".kepub.epub")]
    if lowered.endswith(".epub"):
        return text[:-5]
    return text


def _with_ext(filename: str, ext: str) -> str:
    if filename.lower().endswith(ext):
        return filename
    return f"{filename}{ext}"


def _fold(value: str) -> str:
    text = unicodedata.normalize("NFKD", value or "")
    text = "".join(char for char in text if not unicodedata.combining(char))
    return re.sub(r"[^a-z0-9]+", " ", text.casefold()).strip()
