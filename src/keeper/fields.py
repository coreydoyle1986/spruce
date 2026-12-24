"""Five independent verdicts. A card looks right only when every field passes.

OPF metadata is one source. It is never enough on its own for the title or the
year, and a series written in the file counts only when a catalog or the
filename agrees. Hardcover alone cannot pass a field the file contradicts.
"""

import re
from dataclasses import dataclass

PLAN_VERSION = "0.7.62"
_CATALOG_YEAR = {"Hardcover", "Open Library", "Wikidata", "TMDB"}
_FILE_YEAR = {"filename", "the book", "folder"}


@dataclass(frozen=True)
class FieldVerdict:
    name: str
    value: str
    sources: str
    verdict: str
    reason: str

    def passed(self) -> bool:
        return self.verdict in {"PASS", "unverified"}


def _catalog_base_title(catalog_title: str, file_title: str) -> bool:
    """The catalog title is the file title with a series or promotional tail removed."""
    catalog = " ".join((catalog_title or "").split())
    found = " ".join((file_title or "").split())
    if len(catalog) < 4 or not found.casefold().startswith(catalog.casefold()):
        return False
    rest = found[len(catalog) :]
    if not rest:
        return True
    return bool(re.match(
        r"(?i)^(?:\s*[:\-(–—]\s*|\s+)(?:book\s+(?:\d+|[A-Za-z]+)\s+of\b|a\s+.{0,80}?\bnovel\b|the\s+brand\s+new\b)",
        rest,
    ))


def _catalog_confirmed_book(meta) -> bool:
    """A catalog title that matches this file. An unrelated or rejected hit does not count."""
    from keeper.epub import _close_author, _title_score

    file_title = meta.file_title or meta.title or ""
    file_author = meta.file_author or meta.author or ""
    for title, author in (
        (getattr(meta, "hc_title", ""), getattr(meta, "hc_author", "")),
        (getattr(meta, "ol_title", ""), getattr(meta, "ol_author", "")),
        (getattr(meta, "wd_title", ""), getattr(meta, "wd_author", "")),
    ):
        if not title or _title_score(file_title, title) < 0.84:
            continue
        if author and file_author and not _close_author(file_author, author):
            continue
        return True
    return False


def _earlier_file_year(meta) -> int | None:
    """The earlier of the filename year and the EPUB year. A reprint date does not win."""
    from datetime import datetime, timezone

    ceiling = datetime.now(timezone.utc).year + 1
    years = []
    for value in (
        getattr(meta, "name_year", None),
        getattr(meta, "file_year", None),
        meta.year if getattr(meta, "year_source", "") in {"file", "filename"} else None,
    ):
        if isinstance(value, int) and 1000 <= value <= ceiling and value not in years:
            years.append(value)
    return min(years) if years else None


def _unindexed_file_book(meta) -> bool:
    """No catalog confirmed this book, and the file itself has a clean title, author, and year."""
    if _catalog_confirmed_book(meta):
        return False
    if any(getattr(meta, name, "") for name in ("hc_series", "ol_series", "wd_series")) and not getattr(meta, "catalog_rejected", False):
        return False
    catalog_years = {item for item in (getattr(meta, name, None) for name in ("hc_year", "ol_year", "wd_year")) if isinstance(item, int)}
    name_year = getattr(meta, "name_year", None)
    if len(catalog_years) >= 2 or (catalog_years and isinstance(name_year, int) and name_year in catalog_years):
        return False
    from keeper.series_id import placeholder_series

    title = " ".join((meta.file_title or meta.title or "").split())
    author = " ".join((meta.file_author or meta.author or "").split())
    year = _earlier_file_year(meta)
    from datetime import datetime, timezone

    ceiling = datetime.now(timezone.utc).year + 1
    if not title or not author or not isinstance(year, int) or not 1000 <= year <= ceiling:
        return False
    from keeper.epub import looks_junk, looks_like_person

    if looks_junk(title) or looks_junk(author) or not looks_like_person(author):
        return False
    from keeper.epub import _author_overlaps_title

    if _author_overlaps_title(author, title):
        return False
    if re.search(r"(?i)\b(?:web-?dl|brrip|bdrip|x264|x265|h264|h265|epub|retail)\b", title):
        return False
    if re.search(r"(?i)https?://|www\.", title) or re.search(r"[#\[\]{}]", title):
        return False
    series = meta.opf_series or meta.file_series or meta.name_series or meta.series or ""
    if placeholder_series(series):
        series = ""
    if series and looks_junk(series):
        return False
    from keeper.identify import looks_truncated

    if looks_truncated(title):
        return False
    return True


def _accept_unindexed_file(meta) -> None:
    """Trust a clean file when every catalog missed it."""
    year = _earlier_file_year(meta)
    meta.year = year
    meta.year_source = "filename" if isinstance(getattr(meta, "name_year", None), int) and year == meta.name_year else "file"
    meta.year_disputed = False
    meta.needs_look = False
    from keeper.series_id import placeholder_series

    from keeper.series_id import series_key

    from keeper.series_id import display_series_name

    named = display_series_name(meta.opf_series or meta.file_series or meta.name_series or "")
    if placeholder_series(named) or series_key(named) == series_key(meta.title or ""):
        named = ""
    series = named or display_series_name(meta.series or "")
    if placeholder_series(series):
        series = ""
        meta.series = ""
    if series:
        meta.series = series
        meta.series_source = meta.series_source or "file"
    note = "No catalog matched this book, so the file's title, author, and year were used."
    if note not in meta.notes:
        meta.notes.append(note)
    meta.field_verdicts = [
        FieldVerdict("title", meta.title, "file", "PASS", "the file supplied the title"),
        FieldVerdict("author", meta.author, "file", "PASS", "the file supplied the author"),
        FieldVerdict("year", str(year), "file", "PASS", "the file supplied the year"),
        FieldVerdict(
            "series",
            meta.series,
            "file",
            "PASS",
            "the file supplied the series" if meta.series else "the file has no series",
        ),
        FieldVerdict("cover", "current", "file", "unverified", "Kept, no official cover found"),
    ]
    meta.cover_choice = "unverified"
    meta.replace_cover = False


def restore_kept_series(meta) -> None:
    """A series kept from the file or folder stays, even when a catalog names no series."""
    if getattr(meta, "omnibus", False):
        return
    from keeper.series_id import kept_numbered_series, series_key
    from keeper.wikidata import non_book_series

    shelf_name, shelf_index = kept_numbered_series(meta)
    if shelf_name and (not meta.series or series_key(str(meta.series)) == series_key(shelf_name)):
        meta.series = meta.series or shelf_name
        if not meta.series_index:
            meta.series_index = shelf_index
        meta.series_source = meta.series_source or "file"
        meta.catalog_no_series = False
        return
    kept = any("was kept from the file" in note for note in getattr(meta, "notes", []))
    folder = str(getattr(meta, "folder_series", "") or "")
    folder_index = str(getattr(meta, "folder_index", "") or "")
    opf = str(getattr(meta, "opf_series", "") or getattr(meta, "file_series", "") or "")
    confirmed = bool(folder and opf and series_key(folder) and series_key(folder) == series_key(opf))
    shelf = bool(folder and folder_index and series_key(folder) and not non_book_series(folder))
    literary = [
        name
        for name in (
            getattr(meta, "hc_series", ""),
            getattr(meta, "ol_series", ""),
            getattr(meta, "wd_series", ""),
        )
        if name and series_key(str(name)) and not non_book_series(str(name))
    ]
    conflict = any(series_key(str(name)) != series_key(folder) for name in literary)
    if shelf and not conflict and (not meta.series or series_key(str(meta.series)) == series_key(folder)):
        meta.series = meta.series or folder
        if not meta.series_index:
            meta.series_index = folder_index
        meta.series_source = meta.series_source or "file"
        meta.catalog_no_series = False
        return
    if not kept and not confirmed:
        return
    name = str(getattr(meta, "series", "") or folder or opf or getattr(meta, "file_series", "") or "")
    if not name or non_book_series(name):
        return
    if not meta.series:
        meta.series = name
        meta.series_source = meta.series_source or "file"
    if not meta.series_index:
        meta.series_index = (
            folder_index
            or getattr(meta, "opf_index", "")
            or getattr(meta, "file_index", "")
            or getattr(meta, "name_index", "")
            or ""
        )
    meta.catalog_no_series = False


def apply_field_verdicts(meta) -> None:
    """Write the cleaned fields, then mark the card from the five verdicts."""
    from keeper.series_id import canonical_series, normalize_author, _without_trailing_title

    restore_kept_series(meta)
    if meta.series and (meta.title or meta.file_title):
        trimmed = _without_trailing_title(meta.series, meta.title or meta.file_title)
        if trimmed:
            meta.series = trimmed
    cleaned = clean_display_title(
        meta.title or meta.file_title or "",
        meta.series or meta.ol_series or meta.hc_series or "",
        author=meta.author or meta.file_author or "",
        file_series=meta.name_series or meta.opf_series or meta.file_series or "",
    )
    if cleaned:
        meta.title = cleaned
    if meta.author:
        shown = normalize_author(meta.author)
        if shown:
            meta.author = shown
    if meta.series:
        meta.series = canonical_series(meta.series) or meta.series
    _prefer_uncontradicted_index(meta)
    verdicts = judge_fields(meta)
    confirm_series_index(meta)
    if not meta.series_index:
        verdicts = [
            FieldVerdict(item.name, meta.series or item.value, item.sources, item.verdict, item.reason)
            if item.name == "series" and meta.series and "#" in item.value
            else item
            for item in verdicts
        ]
    by_name = {item.name: item for item in verdicts}
    year = by_name.get("year")
    confirmed = all(by_name[name].verdict == "PASS" for name in ("title", "author", "series") if name in by_name)
    identity = (
        by_name.get("title") is not None
        and by_name["title"].verdict == "PASS"
        and by_name.get("author") is not None
        and by_name["author"].verdict == "PASS"
    )
    series_absent = not any(
        getattr(meta, name, "")
        for name in ("series", "hc_series", "ol_series", "wd_series", "file_series", "name_series", "opf_series", "folder_series")
    )
    if year is not None and year.verdict == "NEEDS LOOK" and identity:
        relaxed = _year(meta, allow_reprints=True, trust_identity=True)
        if relaxed.verdict == "PASS":
            verdicts = [relaxed if item.name == "year" else item for item in verdicts]
    if _unindexed_file_book(meta):
        _accept_unindexed_file(meta)
        return
    meta.field_verdicts = verdicts
    cover = next(item for item in verdicts if item.name == "cover")
    meta.cover_choice = "replace" if cover.verdict == "PASS" and "New cover" in cover.reason else (
        "unverified" if cover.verdict == "unverified" else "kept"
    )
    meta.replace_cover = meta.cover_choice == "replace"
    failing = [item for item in verdicts if item.verdict == "NEEDS LOOK" and item.name != "cover"]
    if meta.omnibus or failing:
        meta.needs_look = True
        for item in failing:
            note = f"{item.name.title()}: {item.reason}"
            if note not in meta.notes:
                meta.notes.append(note)
        return
    meta.needs_look = False


def judge_fields(meta) -> list[FieldVerdict]:
    return [
        _title(meta),
        _author(meta),
        _year(meta),
        _series(meta),
        _cover(meta),
    ]


def field_source_line(meta) -> str:
    verdicts = list(getattr(meta, "field_verdicts", []) or [])
    if not verdicts:
        return ""
    failing = [f"{item.name.title()}: {item.reason}" for item in verdicts if item.verdict == "NEEDS LOOK"]
    if failing:
        return " ".join(failing)[:500]
    bits = []
    for item in verdicts:
        if item.name == "cover":
            bits.append(item.reason)
        elif item.sources:
            bits.append(f"{item.name.title()} from {item.sources}")
    return ". ".join(bits)[:500]


def clean_display_title(title: str, series: str = "", *, author: str = "", file_series: str = "") -> str:
    """Drop a series prefix, a Book N parenthesis, and a genre tagline."""
    from keeper.series_id import display_series_name, strip_leading_author

    text = " ".join((title or "").replace("_", " ").split())
    text = strip_leading_author(text, author)
    text = re.sub(r"\s+[0-9a-fA-F]{32,64}\b", "", text)
    series_name = " ".join((series or "").split())

    def _paren(match: re.Match) -> str:
        return "" if _qualifier(match.group(1), series_name) else match.group(0)

    text = re.sub(r"\(([^)]*)\)", _paren, text)
    before = text
    for candidate in (series, file_series, display_series_name(file_series), display_series_name(series)):
        text = _strip_series_prefix(text, candidate)
    if text != before and text[:1].islower():
        text = text[:1].upper() + text[1:]
    text = re.sub(
        r"(?i)\s+a\s+(?:[\w']+\s+){0,6}(?:litrpg|gamelit|progression|isekai|adventure|comedy|novel|thriller|death game)(?:\s+[\w']+){0,4}\s*$",
        "",
        text,
    )
    return " ".join(text.split()).strip(" -–—:,")


def _qualifier(inner: str, series: str) -> bool:
    from keeper.series_id import series_key

    text = " ".join((inner or "").split())
    folded = text.casefold()
    if re.search(r"(?i)\b(book|vol\.?|volume|part|#)\b", folded):
        return True
    if re.search(r"(?i)\b(litrpg|adventure|novel|comedy|thriller|omnibus|saga)\b", folded):
        return True
    key = series_key(series)
    inner_key = series_key(text)
    if key and inner_key and (key in inner_key or inner_key in key):
        return True
    return False


def _strip_series_prefix(title: str, series: str) -> str:
    if not series:
        return title
    from keeper.series_id import _series_number_prefix

    numbered = _series_number_prefix(series)
    if numbered:
        stripped = re.sub(rf"(?i)^{numbered}", "", title).strip(" :-_–—")
        if stripped and stripped.casefold() != title.casefold():
            return stripped
    pattern = re.compile(rf"(?i)^{re.escape(series)}\s*[:_\-–—]\s*")
    stripped = pattern.sub("", title).strip()
    if stripped and stripped.casefold() != title.casefold():
        return stripped
    prefix = series.casefold() + " "
    if title.casefold().startswith(prefix):
        rest = title[len(series):].strip(" :-_–—")
        # A one-word remainder after a multi-word series is the book title
        # ("Sample Cycle Tale"). A one-word series is part of the title
        # ("North Story"), and a multi-word remainder stays ("Bright Path Complete Collection").
        if rest and " " not in rest and " " in series.strip() and not rest.casefold().startswith(("and ", "of ", "the ", "a ")):
            return rest
    return title


def _title(meta) -> FieldVerdict:
    from keeper.epub import _close_author, _title_score
    from keeper.identify import catalog_completion, looks_truncated
    from keeper.series_id import comparable_book_title

    title = " ".join((meta.title or "").split())
    file_title = clean_display_title(meta.file_title or meta.parsed_title or title, meta.series or "")
    catalog = []
    for source, candidate, author in (
        ("Hardcover", meta.hc_title, meta.hc_author),
        ("Open Library", meta.ol_title, meta.ol_author),
        ("Wikidata", meta.wd_title, meta.wd_author),
    ):
        if candidate:
            catalog.append((source, " ".join(candidate.split()), author or ""))
    if looks_truncated(title) or looks_truncated(file_title):
        done_by = []
        for source, candidate, _author in catalog:
            done = catalog_completion(title, candidate) or catalog_completion(file_title, candidate)
            if done:
                done_by.append((source, clean_display_title(done, meta.series or "")))
        same = {item[1].casefold() for item in done_by}
        filename_has_full = any(item[1].casefold() in (meta.filename or "").replace("_", " ").casefold() for item in done_by)
        if len(done_by) >= 2 and len(same) == 1 or (len(done_by) == 1 and filename_has_full):
            from keeper.epub import _plain_title_case

            meta.title = _plain_title_case(done_by[0][1]) or done_by[0][1]
            meta.title_source = done_by[0][0].casefold().replace(" ", "")
            meta.truncated = False
            title = meta.title
        else:
            meta.truncated = True
            return FieldVerdict("title", title, "file", "NEEDS LOOK", "the title is cut off and no two sources completed it")
    if not title:
        return FieldVerdict("title", "", "file", "NEEDS LOOK", "no title")
    if not catalog:
        if _unindexed_file_book(meta):
            meta.title = file_title or title
            meta.title_source = meta.title_source or "file"
            return FieldVerdict("title", meta.title, "file", "PASS", "the file supplied the title")
        return FieldVerdict("title", title, "file", "NEEDS LOOK", "no catalog title for this author")
    matched = [
        (source, candidate)
        for source, candidate, author in catalog
        if (not author or not meta.author or _close_author(meta.author, author))
        and (
            _title_score(title, clean_display_title(candidate, meta.series or "")) >= 0.84
            or _title_score(file_title, clean_display_title(candidate, meta.series or "")) >= 0.84
            or _title_score(comparable_book_title(file_title), comparable_book_title(candidate)) >= 0.84
            or _title_score(comparable_book_title(title), comparable_book_title(candidate)) >= 0.84
            or bool(catalog_completion(file_title, candidate))
            or bool(catalog_completion(title, candidate))
        )
    ]
    if not matched:
        for source, candidate, author in catalog:
            if author and meta.author and not _close_author(meta.author, author):
                continue
            if _catalog_base_title(candidate, file_title or title):
                meta.title = clean_display_title(candidate, meta.series or "") or candidate
                meta.title_source = "hardcover" if source == "Hardcover" else "openlibrary"
                return FieldVerdict("title", meta.title, source, "PASS", f"matches {source}")
        shown = catalog[0][1]
        return FieldVerdict("title", title, catalog[0][0], "NEEDS LOOK", f"catalog says {shown}, file says {file_title or title}")
    source, candidate = matched[0]
    polished = clean_display_title(candidate, meta.series or "") or title
    if polished and (_title_score(polished, title) >= 0.84 or _catalog_base_title(polished, file_title or title)):
        from keeper.epub import _plain_title_case

        meta.title = _plain_title_case(polished) or polished
        meta.title_source = "hardcover" if source == "Hardcover" else "openlibrary"
    return FieldVerdict("title", meta.title, source, "PASS", f"matches {source}")


def _author(meta) -> FieldVerdict:
    from keeper.epub import _close_author
    from keeper.series_id import normalize_author

    author = normalize_author(meta.author or "") or " ".join((meta.author or "").split())
    catalog = []
    if meta.hc_author:
        catalog.append(("Hardcover", normalize_author(meta.hc_author) or meta.hc_author))
    if meta.ol_author:
        catalog.append(("Open Library", normalize_author(meta.ol_author) or meta.ol_author))
    if meta.wd_author:
        catalog.append(("Wikidata", normalize_author(meta.wd_author) or meta.wd_author))
    if not author:
        return FieldVerdict("author", "", "file", "NEEDS LOOK", "no author")
    if not catalog:
        if _unindexed_file_book(meta):
            meta.author = author
            meta.author_source = meta.author_source or "file"
            return FieldVerdict("author", author, "file", "PASS", "the file supplied the author")
        return FieldVerdict("author", author, "file", "NEEDS LOOK", "no catalog author")
    hit = next((item for item in catalog if _close_author(author, item[1]) or _close_author(item[1], author)), None)
    if hit is None:
        return FieldVerdict("author", author, catalog[0][0], "NEEDS LOOK", f"catalog says {catalog[0][1]}, file says {author}")
    meta.author = hit[1]
    meta.author_source = "hardcover" if hit[0] == "Hardcover" else "openlibrary"
    return FieldVerdict("author", meta.author, hit[0], "PASS", f"matches {hit[0]}")


def norm_index(value) -> str:
    """'1', 1, '1.0' and '01' are the same position."""
    from keeper.epub import clean_series_index

    if isinstance(value, bool):
        return ""
    if isinstance(value, float) and value == int(value):
        value = int(value)
    if isinstance(value, int):
        return str(value)
    return clean_series_index(str(value or "").strip().replace("_", "."))


def _year_number(value) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value == int(value):
        return int(value)
    text = str(value or "").strip()
    if text.isdigit() and len(text) == 4:
        return int(text)
    return None


def _year(meta, allow_reprints: bool = False, trust_identity: bool = False) -> FieldVerdict:
    """The first publication is the earliest credible year. Later dates are reprints."""
    from datetime import datetime, timezone

    from keeper.epub import discard_derivative_fields

    discard_derivative_fields(meta)
    votes: list[tuple[str, int]] = []
    for source, raw in (
        ("Hardcover", meta.hc_year),
        ("Open Library", meta.ol_year),
        ("Wikidata", meta.wd_year),
        ("filename", meta.name_year),
        ("the book", meta.file_year),
    ):
        year = _year_number(raw)
        if year is None and source == "filename" and meta.year_source == "filename":
            year = _year_number(meta.year)
        if year is None:
            continue
        if not any(item[0] == source and item[1] == year for item in votes):
            votes.append((source, year))
    ceiling = datetime.now(timezone.utc).year
    votes = [(source, year) for source, year in votes if 1000 <= year <= ceiling]
    floor = getattr(meta, "min_series_year", None)
    if isinstance(floor, int):
        later = [(source, year) for source, year in votes if year >= floor]
        if later:
            votes = later
            meta.notes = [note for note in meta.notes if "earlier than the previous book" not in note]
        elif votes and not any("earlier than the previous book" in note for note in meta.notes):
            meta.notes.append("The year is earlier than the previous book in this series, so this needs a look.")
    series_clash = any("earlier than the previous book" in note for note in getattr(meta, "notes", []))
    floor_years = {year for _source, year in votes}
    if not votes:
        return FieldVerdict("year", "", "file", "NEEDS LOOK", "no year")
    grouped: dict[int, list[str]] = {}
    for source, item in votes:
        grouped.setdefault(item, [])
        if source not in grouped[item]:
            grouped[item].append(source)
    supported = [item for item, sources in grouped.items() if _independent(sources) >= 2]
    catalog_years = [item for item, sources in grouped.items() if any(source in _CATALOG_YEAR for source in sources)]
    file_years = [item for item, sources in grouped.items() if any(source in _FILE_YEAR for source in sources)]
    catalog_by_year = {
        item: [source for source in sources if source in _CATALOG_YEAR]
        for item, sources in grouped.items()
        if any(source in _CATALOG_YEAR for source in sources)
    }
    suggestion = min(grouped)
    disagreed = ""
    consensus = _hardcover_filename_consensus(meta)
    if consensus is not None:
        year = consensus
        passed = True
    elif len(catalog_by_year) >= 2:
        agreed = [item for item, sources in catalog_by_year.items() if len(sources) >= 2]
        earliest = min(catalog_by_year)
        originals = [item for item in catalog_by_year if item <= earliest + 1]
        reprints = [item for item in catalog_by_year if item >= earliest + 5]
        original = _original_year_over_reprint(catalog_by_year, file_years)
        if original is not None:
            year = original
            passed = True
        elif len(agreed) == 1:
            year = agreed[0]
            earlier = _earlier_catalog_year(catalog_by_year, year, meta)
            if earlier is not None:
                year = earlier
            passed = True
        elif allow_reprints and originals and (
            (reprints and len(originals) + len(reprints) == len(catalog_by_year)) or max(catalog_by_year) - earliest <= 1
        ):
            year = min(originals)
            passed = True
            sources = []
            for item in originals:
                sources.extend(catalog_by_year[item])
        else:
            settled = _consensus_year(catalog_by_year, file_years, meta)
            if settled is not None:
                year = settled
                passed = True
                sources = grouped.get(year, [])
            else:
                year = min(file_years) if file_years else min(catalog_by_year)
                passed = False
                disagreed = ", ".join(
                    f"{item} ({' and '.join(catalog_by_year[item])})" for item in sorted(catalog_by_year)
                )
    elif supported:
        year = min(supported)
        passed = True
    elif len(catalog_years) == 1:
        labels = catalog_by_year[catalog_years[0]]
        only_open_library = labels == ["Open Library"]
        if only_open_library and file_years and catalog_years[0] not in file_years:
            year = min(file_years)
            passed = True
        elif not file_years or all(item > catalog_years[0] for item in file_years):
            year = catalog_years[0]
            passed = True
        else:
            year = suggestion
            passed = False
    else:
        year = suggestion
        passed = False
    sources = grouped.get(year, [])
    if trust_identity and not passed:
        agreed = [item for item in file_years if item in catalog_by_year]
        if len(agreed) == 1:
            year = agreed[0]
            earlier = _earlier_catalog_year(catalog_by_year, year, meta)
            if earlier is not None:
                year = earlier
            sources = grouped.get(year, [])
            passed = True
            disagreed = ""
        elif catalog_by_year and file_years and min(catalog_by_year) < min(file_years):
            earlier = {item: labels for item, labels in catalog_by_year.items() if item < min(file_years)}
            corroborated = {item: labels for item, labels in earlier.items() if labels != ["Open Library"]}
            if not corroborated:
                year = min(file_years)
                sources = grouped.get(year, [])
                passed = True
                disagreed = ""
            else:
                preferred = None
                for label in ("Wikidata", "Hardcover"):
                    for item, labels in corroborated.items():
                        if label in labels:
                            preferred = item
                            break
                    if preferred is not None:
                        break
                year = preferred if preferred is not None else min(corroborated)
                sources = list(catalog_by_year[year])
                passed = True
                disagreed = ""
        elif not file_years and catalog_by_year:
            original = _original_year_over_reprint(catalog_by_year, file_years)
            if original is None:
                preferred_wiki = next((item for item, labels in catalog_by_year.items() if "Wikidata" in labels), None)
                original = _earlier_catalog_year(catalog_by_year, preferred_wiki, meta)
            if original is not None:
                year = original
            else:
                preferred = None
                for label in ("Wikidata", "Hardcover"):
                    for item, labels in catalog_by_year.items():
                        if label in labels:
                            preferred = item
                            break
                    if preferred is not None:
                        break
                year = preferred if preferred is not None else min(catalog_by_year)
            sources = list(catalog_by_year[year])
            passed = True
            disagreed = ""
        elif file_years:
            year = min(file_years)
            sources = grouped.get(year, [])
            passed = True
        elif _unindexed_file_book(meta):
            file_only = meta.file_year if isinstance(meta.file_year, int) else meta.year
            if isinstance(file_only, int):
                year = file_only
                sources = ["the book"]
                passed = True
    year = _chronological_year(meta, year, catalog_by_year, file_years)
    paired = _paired_file_year(meta)
    if (
        paired is not None
        and isinstance(year, int)
        and paired - year > 2
        and not _earlier_year_corroborated(meta, year, catalog_by_year)
    ):
        year = paired
        passed = True
        disagreed = ""
    tie_in = _prefer_wikidata_over_tie_in(meta, year, catalog_by_year)
    if tie_in != year:
        year = tie_in
        passed = True
        disagreed = ""
    if _study_guide_rejected(meta) and isinstance(year, int):
        original_pool = list(file_years) + list(catalog_by_year)
        if original_pool:
            earliest = min(original_pool)
            if year >= earliest + 5:
                year = earliest
                passed = True
                disagreed = ""
    guarded = reconcile_publication_year(meta, year, catalog_by_year)
    if guarded != year:
        year = guarded
        passed = True
        disagreed = ""
    sources = grouped.get(year, sources)
    if isinstance(floor, int) and isinstance(year, int) and year >= floor and len(floor_years) == 1 and year in floor_years:
        passed = True
        disagreed = ""
        series_clash = False
        meta.notes = [note for note in meta.notes if "earlier than the previous book" not in note]
    meta.year = year
    meta.year_source = _year_source(sources) if sources else "file"
    meta.year_disputed = not passed
    if not passed:
        if disagreed:
            return FieldVerdict("year", str(year), ", ".join(sources), "NEEDS LOOK", f"catalogs disagree: {disagreed}")
        catalog_bit = min(catalog_years) if catalog_years else "none"
        file_bit = min(file_years) if file_years else "none"
        return FieldVerdict("year", str(year), ", ".join(sources), "NEEDS LOOK", f"catalog says {catalog_bit}, file says {file_bit}")
    if _year_contradicts_file_date(meta, year):
        meta.year_disputed = True
        return FieldVerdict("year", str(year), ", ".join(sources), "NEEDS LOOK", "the year is after the file date")
    if series_clash:
        meta.year_disputed = True
        return FieldVerdict("year", str(year), ", ".join(sources), "NEEDS LOOK", "the year contradicts another book in this series")
    return FieldVerdict("year", str(year), ", ".join(sources), "PASS", f"agreed by {' and '.join(sources)}")


def reconcile_publication_year(meta, year: int | None, catalog_by_year: dict[int, list[str]] | None = None) -> int | None:
    """Keep a valid file year when a catalog year is a later reprint or an uncorroborated earlier date."""
    if not isinstance(year, int):
        return year
    anchors = []
    for raw in (getattr(meta, "file_year", None), getattr(meta, "name_year", None)):
        if isinstance(raw, int):
            anchors.append(raw)
    if len(set(anchors)) != 1:
        return year
    anchor = anchors[0]
    floor = getattr(meta, "min_series_year", None)
    if isinstance(floor, int) and anchor < floor and isinstance(year, int) and year >= floor:
        return year
    if year == anchor:
        return year
    grouped = catalog_by_year or {}
    if not grouped:
        for label, raw in (
            ("Hardcover", getattr(meta, "hc_year", None)),
            ("Open Library", getattr(meta, "ol_year", None)),
            ("Wikidata", getattr(meta, "wd_year", None)),
        ):
            if isinstance(raw, int):
                grouped.setdefault(raw, [])
                if label not in grouped[raw]:
                    grouped[raw].append(label)
    if year >= anchor + 5:
        return anchor
    if year < anchor:
        gap = anchor - year
        votes = sum(len(labels) for item, labels in grouped.items() if abs(item - year) <= 1)
        # A one- or two-year catalog difference can still settle. A larger earlier
        # year replaces the file only when two catalogs agree on that first publication.
        if gap <= 2 or votes >= 2:
            return year
        return anchor
    return year


def confirm_series_index(meta) -> None:
    """A catalog index stays only when the literary series and position are confirmed."""
    from keeper.series_id import series_key
    from keeper.wikidata import non_book_series

    raw = (
        getattr(meta, "file_series", "")
        or getattr(meta, "opf_series", "")
        or getattr(meta, "name_series", "")
        or getattr(meta, "folder_series", "")
        or ""
    )
    dropped = bool(raw and non_book_series(str(raw))) or any(
        "non-book series" in str(note) for note in getattr(meta, "notes", [])
    )
    if not dropped or not getattr(meta, "series_index", ""):
        return
    chosen = norm_index(meta.series_index)
    votes = 0
    for name, index in (
        (getattr(meta, "hc_series", ""), getattr(meta, "hc_index", "")),
        (getattr(meta, "ol_series", ""), getattr(meta, "ol_index", "")),
        (getattr(meta, "wd_series", ""), getattr(meta, "wd_index", "")),
    ):
        if not name or not index or non_book_series(str(name)):
            continue
        if meta.series and series_key(str(name)) == series_key(str(meta.series)) and norm_index(index) == chosen:
            votes += 1
    if votes < 2:
        meta.series_index = ""


def _original_year_over_reprint(catalog_by_year: dict[int, list[str]], file_years: list[int]) -> int | None:
    """Prefer the first-publication year when later catalog years are a reprint consensus."""
    if len(catalog_by_year) < 2:
        return None
    earliest = min(catalog_by_year)
    later = [item for item in catalog_by_year if item >= earliest + 5]
    if not later:
        return None
    if not any(len(catalog_by_year[item]) >= 2 for item in later):
        return None
    if any(item in catalog_by_year and item >= earliest + 5 for item in file_years):
        return None
    # A single Open Library year does not beat a later year two catalogs share.
    if len(catalog_by_year[earliest]) < 2 and earliest not in file_years:
        return None
    return earliest


def _hardcover_filename_consensus(meta) -> int | None:
    """Prefer the filename year when Hardcover is 1–2 years off and another catalog agrees."""
    hc = _year_number(getattr(meta, "hc_year", None))
    name = _year_number(getattr(meta, "name_year", None))
    if name is None and getattr(meta, "year_source", "") == "filename":
        name = _year_number(getattr(meta, "year", None))
    if hc is None or name is None or abs(hc - name) not in {1, 2}:
        return None
    ol = _year_number(getattr(meta, "ol_year", None))
    wd = _year_number(getattr(meta, "wd_year", None))
    if ol == name or wd == name:
        return name
    if isinstance(ol, int) and ol == wd:
        return ol
    return None


def _paired_file_year(meta) -> int | None:
    """The year written in both the filename and the book, when they agree."""
    file_year = meta.file_year if isinstance(getattr(meta, "file_year", None), int) else None
    name_year = meta.name_year if isinstance(getattr(meta, "name_year", None), int) else None
    if file_year is not None and name_year is not None and file_year == name_year:
        return file_year
    return None


def _earlier_year_corroborated(meta, year: int, catalog_by_year: dict[int, list[str]]) -> bool:
    """An earlier catalog year needs two catalogs, or an ISBN edition match."""
    votes = sum(len(labels) for item, labels in catalog_by_year.items() if abs(item - year) <= 1)
    if votes >= 2:
        return True
    isbn = bool(getattr(meta, "ol_isbn", False) or str(getattr(meta, "isbn", "") or "").strip())
    return bool(isbn and _catalog_confirmed_book(meta))


def _film_series_dropped(meta) -> bool:
    from keeper.wikidata import non_book_series

    if any("non-book series" in str(note).casefold() for note in getattr(meta, "notes", [])):
        return True
    for raw in (
        getattr(meta, "file_series", ""),
        getattr(meta, "opf_series", ""),
        getattr(meta, "name_series", ""),
        getattr(meta, "folder_series", ""),
    ):
        if raw and non_book_series(str(raw)):
            return True
    return False


def _prefer_wikidata_over_tie_in(meta, year: int | None, catalog_by_year: dict[int, list[str]]) -> int | None:
    """A movie tie-in year does not replace Wikidata's original publication year."""
    if not isinstance(year, int) or not _film_series_dropped(meta):
        return year
    wiki = [item for item, labels in catalog_by_year.items() if "Wikidata" in labels]
    if not wiki:
        return year
    original = min(wiki)
    if year >= original + 5:
        return original
    return year


def _study_guide_rejected(meta) -> bool:
    if meta is None:
        return False
    if isinstance(getattr(meta, "hc_year", None), int):
        return False
    notes = " ".join(getattr(meta, "notes", []) or []).casefold()
    if "study guide" in notes or "summary" in notes:
        return True
    title = str(getattr(meta, "hc_title", "") or "")
    source = str(getattr(meta, "file_title", "") or getattr(meta, "title", "") or "")
    if not title:
        return False
    from keeper.epub import derivative_catalog_title

    return derivative_catalog_title(title, source)


def _earlier_catalog_year(catalog_by_year: dict[int, list[str]], chosen: int | None = None, meta=None) -> int | None:
    """An earlier year replaces a later Wikidata date only when that earlier year is corroborated."""
    hardcover = [item for item, labels in catalog_by_year.items() if "Hardcover" in labels]
    library = [item for item, labels in catalog_by_year.items() if "Open Library" in labels]
    wikidata = [item for item, labels in catalog_by_year.items() if "Wikidata" in labels]
    if not wikidata:
        return None
    later = min(wikidata)
    if chosen is not None and chosen != later:
        return None
    if hardcover and min(hardcover) == later:
        return None
    candidates = []
    if hardcover and library and min(hardcover) == min(library) and min(hardcover) < later:
        candidates.append(min(hardcover))
    if library and _study_guide_rejected(meta) and not hardcover:
        original = min(library)
        previous = getattr(meta, "previous_series_year", None) if meta is not None else None
        if later >= original + 5 and (not isinstance(previous, int) or original >= previous):
            candidates.append(original)
    if not candidates:
        return None
    return min(candidates)


def _consensus_year(catalog_by_year: dict[int, list[str]], file_years: list[int], meta=None) -> int | None:
    """A year the catalogs and the file can share. None when nothing agrees."""
    file_set = set(file_years)
    if len(file_set) == 1:
        shared = [item for item in file_set if item in catalog_by_year]
        if len(shared) == 1:
            earlier = _earlier_catalog_year(catalog_by_year, shared[0], meta)
            if earlier is not None:
                return earlier
            return shared[0]
    if len(catalog_by_year) >= 2 and max(catalog_by_year) - min(catalog_by_year) <= 1:
        return None
    wikidata = [item for item, labels in catalog_by_year.items() if "Wikidata" in labels]
    hardcover = [item for item, labels in catalog_by_year.items() if "Hardcover" in labels]
    library = [item for item, labels in catalog_by_year.items() if "Open Library" in labels]
    earlier = _earlier_catalog_year(catalog_by_year, None, meta)
    if earlier is not None:
        return earlier
    if hardcover and wikidata and min(hardcover) == min(wikidata):
        return min(hardcover)
    if wikidata and hardcover and library and library[0] not in wikidata and library[0] not in hardcover:
        return wikidata[0]
    if wikidata and library and not hardcover and library[0] not in wikidata and len(file_set) <= 1:
        return wikidata[0]
    if hardcover and library and not wikidata and library[0] not in hardcover and len(file_set) <= 1:
        return hardcover[0]
    if len(file_set) == 1 and library and not wikidata and not hardcover:
        return min(file_set)
    return None


def _chronological_year(meta, year: int, catalog_by_year: dict[int, list[str]], file_years: list[int]) -> int:
    """An uncorroborated year cannot land before the previous book when another catalog year fits."""
    previous = getattr(meta, "previous_series_year", None)
    if not isinstance(previous, int) or year >= previous:
        return year
    labels = catalog_by_year.get(year, [])
    corroborated = len(labels) >= 2 or year in file_years
    if corroborated:
        return year
    consistent = [item for item in catalog_by_year if item >= previous]
    if not consistent:
        return year
    agreed = [item for item in consistent if len(catalog_by_year[item]) >= 2 or item in file_years]
    pool = agreed or consistent
    for label in ("Wikidata", "Hardcover", "Open Library"):
        named = [item for item in pool if label in catalog_by_year[item]]
        if named:
            return min(named)
    return min(pool)


def _independent(sources: list[str]) -> int:
    """The file counts once. Each catalog counts on its own."""
    catalogs = {source for source in sources if source not in _FILE_YEAR}
    file_vote = 1 if any(source in _FILE_YEAR for source in sources) else 0
    return len(catalogs) + file_vote


def _year_source(sources: list[str]) -> str:
    if "Hardcover" in sources:
        return "hardcover"
    if "Open Library" in sources:
        return "openlibrary"
    if "Wikidata" in sources:
        return "wikidata"
    if "filename" in sources:
        return "filename"
    return "file"


def _year_contradicts_file_date(meta, year: int) -> bool:
    raw = str(getattr(meta, "file_mtime", "") or "")
    if len(raw) < 4 or not raw[:4].isdigit():
        return False
    return year > int(raw[:4])


def _drop_imprint_series(meta, file_series: str, file_index: str, catalog: list) -> tuple[str, str, list]:
    """A publisher shelf yields to the catalog series that names the story."""
    from keeper.series_id import imprint_series

    publisher = getattr(meta, "publisher", "") or ""
    if not catalog:
        return file_series, file_index, catalog
    real = [item for item in catalog if item[1] and not imprint_series(item[1], publisher)]
    file_imprint = bool(file_series) and imprint_series(file_series, publisher)
    if file_imprint and real:
        return "", "", real
    if file_series and not file_imprint and real and len(real) != len(catalog):
        return file_series, file_index, real
    return file_series, file_index, catalog


def _library_series_verdict(meta, catalog: list, file_series: str, file_index: str) -> FieldVerdict | None:
    """Snap to the shelf that already exists, or to the shorter of two names for one series."""
    from keeper.series_id import imprint_series, series_key, series_related, shorter_series_name

    folders = getattr(meta, "library_folder_names", None) or {}
    folder_exact = " ".join(str(getattr(meta, "folder_series", "") or "").split())
    folder_key = series_key(folder_exact)
    publisher = getattr(meta, "publisher", "") or ""
    catalog_name = catalog[0][1] if catalog else ""
    catalog_index = norm_index(catalog[0][2]) if catalog else ""
    if folder_exact and imprint_series(folder_exact, publisher) and catalog_name and not imprint_series(catalog_name, publisher):
        folder_exact = ""
        folder_key = ""

    def finish(name: str, index: str, reason: str) -> FieldVerdict:
        number = norm_index(index)
        occupied = set(getattr(meta, "folder_taken_indexes", ()) or ())
        meta.series = name
        meta.series_index = number
        meta.series_source = "library"
        label = f"{name} #{number}" if number else name
        if number and number in occupied:
            return FieldVerdict("series", label, "your library", "NEEDS LOOK", "two books share this series number")
        return FieldVerdict("series", label, "your library", "PASS", reason)

    if folder_exact and folder_key:
        exact = folders.get(folder_key, folder_exact)
        index = _index_on_shelf(meta, catalog, exact, file_series, file_index, getattr(meta, "folder_taken_indexes", ()) or ())
        return finish(exact, index, "matches the other books in this folder")
    if file_series and not imprint_series(file_series, publisher):
        key = series_key(file_series)
        if key in folders:
            return finish(folders[key], file_index or catalog_index, "matches the other books in this folder")
        for exact in folders.values():
            if series_related(file_series, exact) and series_key(file_series) != series_key(exact):
                return finish(exact, file_index or catalog_index, "matches the other books in this folder")
    if catalog_name and not imprint_series(catalog_name, publisher):
        key = series_key(catalog_name)
        if key in folders:
            return finish(folders[key], file_index or catalog_index, "matches the other books in this folder")
    if (
        file_series
        and catalog_name
        and series_related(file_series, catalog_name)
        and series_key(file_series) != series_key(catalog_name)
        and not imprint_series(file_series, publisher)
    ):
        exact = folders.get(series_key(catalog_name), "") or folders.get(series_key(file_series), "")
        name = exact or catalog_name
        index = file_index if file_index and file_index == catalog_index else (catalog_index or file_index)
        meta.series = name
        meta.series_index = norm_index(index)
        meta.series_source = "library" if exact else "file"
        label = f"{name} #{meta.series_index}" if meta.series_index else name
        source = "your library" if exact else (catalog[0][0] if catalog else "file")
        return FieldVerdict("series", label, source, "PASS", "the longer series name is the same series")
    return None


def _index_on_shelf(meta, catalog: list, folder_name: str, file_series: str, file_index: str, taken) -> str:
    """The parent folder's catalog number, when the file's sub-series number collides or belongs elsewhere."""
    from keeper.series_id import series_key, series_related

    occupied = {norm_index(item) for item in taken if norm_index(item)}
    file_number = norm_index(file_index)
    rows = list(catalog)
    for attr, source in (
        ("hc_series_entries", "Hardcover"),
        ("ol_series_entries", "Open Library"),
        ("wd_series_entries", "Wikidata"),
    ):
        for name, index in getattr(meta, attr, ()) or ():
            rows.append((source, name, norm_index(index)))
    exact_number = ""
    related_number = ""
    for _source, name, index in rows:
        number = norm_index(index)
        if not number or number in occupied:
            continue
        if series_key(name) == series_key(folder_name):
            exact_number = exact_number or number
        elif series_related(name, folder_name):
            related_number = related_number or number
    catalog_number = exact_number or related_number
    title_named = bool(file_series) and series_key(file_series) == series_key(getattr(meta, "title", "") or "")
    if catalog_number and (not file_number or file_number in occupied or title_named):
        return catalog_number
    if file_number and file_number not in occupied:
        return file_number
    return catalog_number or file_number


def _catalog_rows(meta) -> list[tuple[str, str, str]]:
    """Every catalog series, each name kept with the index written on that same series."""
    from keeper.series_id import parse_catalog_series_entries, placeholder_series

    rows: list[tuple[str, str, str]] = []
    for source, entries, raw_name, raw_index in (
        ("Hardcover", getattr(meta, "hc_series_entries", ()) or (), meta.hc_series, meta.hc_index),
        ("Open Library", getattr(meta, "ol_series_entries", ()) or (), meta.ol_series, meta.ol_index),
        ("Wikidata", getattr(meta, "wd_series_entries", ()) or (), meta.wd_series, meta.wd_index),
    ):
        found = list(entries) or parse_catalog_series_entries(raw_name or "")
        if len(found) == 1 and raw_index and not found[0][1]:
            found = [(found[0][0], raw_index)]
        elif not found and raw_name:
            found = [(raw_name, raw_index)]
        for name, index in found:
            from keeper.wikidata import non_book_series

            if name and not placeholder_series(name) and not non_book_series(name):
                rows.append((source, name, norm_index(index)))
    return rows


def _one_series_rows(catalog: list) -> list:
    """Indexes from other series are not votes against the series being resolved."""
    from keeper.series_id import series_key

    if not catalog:
        return catalog
    key = series_key(catalog[0][1])
    same = [row for row in catalog if series_key(row[1]) == key]
    return same or catalog


def _prefer_shelf_series(catalog: list, file_series: str, folder_series: str) -> list:
    """A catalog series that matches the shelf or the file comes before a universe list."""
    from keeper.series_id import meta_series, series_key, series_related

    def matches(name: str) -> bool:
        if meta_series(name):
            return False
        for target in (folder_series, file_series):
            if target and (series_key(name) == series_key(target) or series_related(name, target)):
                return True
        return False

    preferred = [row for row in catalog if matches(row[1])]
    rest = [row for row in catalog if row not in preferred]
    return preferred + rest


def _series(meta) -> FieldVerdict:
    from keeper.series_id import canonical_series, kept_numbered_series, series_key, series_names_agree

    if meta.omnibus:
        return FieldVerdict("series", "", "", "NEEDS LOOK", "this looks like an omnibus")
    shelf_name, shelf_index = kept_numbered_series(meta)
    if shelf_name:
        meta.catalog_no_series = False
        if not meta.series or series_key(str(meta.series)) == series_key(shelf_name):
            meta.series = shelf_name
            meta.series_index = meta.series_index or shelf_index
            meta.series_source = meta.series_source or "file"
        folder = str(getattr(meta, "folder_series", "") or "")
        opf = str(getattr(meta, "opf_series", "") or getattr(meta, "file_series", "") or "")
        if folder and opf and series_key(folder) == series_key(opf) == series_key(shelf_name):
            label = f"{meta.series} #{meta.series_index}" if meta.series_index else meta.series
            return FieldVerdict("series", label, "file", "PASS", "the folder and the file name the same series")
    catalog = _catalog_rows(meta)
    from keeper.series_id import placeholder_series as _blank

    file_hint = meta.name_series or meta.opf_series or meta.file_series or ""
    catalog = _prefer_shelf_series(catalog, file_hint, getattr(meta, "folder_series", "") or "")
    if any("other books by this author" in note for note in meta.notes) and catalog:
        source, name, index = catalog[0]
        if index:
            catalog.append(("your library", name, index))
    from keeper.series_id import normalize_file_series, placeholder_series

    file_series = meta.name_series or meta.opf_series or meta.file_series or ""
    file_index = norm_index(meta.name_index or meta.opf_index or meta.file_index or getattr(meta, "folder_index", ""))
    if placeholder_series(file_series):
        file_series = ""
    if file_series and not series_key(file_series):
        file_series = ""
    original_file_series = file_series
    file_series, file_index, catalog = _drop_imprint_series(meta, file_series, file_index, catalog)
    if original_file_series and not file_series and catalog:
        source, name, index = catalog[0]
        meta.series = name
        meta.series_index = norm_index(index)
        meta.series_source = {"Hardcover": "hardcover", "Open Library": "openlibrary", "Wikidata": "wikidata"}.get(source, "openlibrary")
        label = f"{name} #{meta.series_index}" if meta.series_index else name
        return FieldVerdict("series", label, source, "PASS", f"matches {source}")
    snapped = _library_series_verdict(meta, catalog, file_series, file_index)
    if snapped is not None:
        return snapped
    if file_series and series_key(file_series) == series_key(meta.title or ""):
        file_series = ""
    if file_series and catalog:
        catalog_name = catalog[0][1]
        catalog_index = norm_index(catalog[0][2])
        same_name = normalize_file_series(file_series) and normalize_file_series(file_series) == normalize_file_series(catalog_name)
        from keeper.series_id import imprint_series, series_names_agree, series_related

        imprint = imprint_series(file_series, getattr(meta, "publisher", "") or "")
        names_agree = same_name or series_related(file_series, catalog_name) or series_names_agree(
            file_series, catalog_name, file_index, catalog_index
        )
        if names_agree and (not file_index or not catalog_index or file_index == catalog_index):
            folders = getattr(meta, "library_folder_names", None) or {}
            from keeper.series_id import series_key as _series_key

            exact = folders.get(_series_key(catalog_name), "") or folders.get(_series_key(file_series), "")
            meta.series = exact or catalog_name
            meta.series_index = catalog_index or file_index
            meta.series_source = {"Hardcover": "hardcover", "Open Library": "openlibrary", "Wikidata": "wikidata"}.get(catalog[0][0], "openlibrary")
            label = f"{catalog_name} #{meta.series_index}" if meta.series_index else catalog_name
            return FieldVerdict("series", label, catalog[0][0], "PASS", f"matches {catalog[0][0]}")
        if (not file_index or imprint) and catalog_index and not same_name:
            file_series = ""
            file_index = ""
    if not meta.series and not catalog:
        if _unindexed_file_book(meta):
            from keeper.series_id import display_series_name

            shown = display_series_name(file_series or "")
            meta.series = shown
            meta.series_index = file_index
            meta.series_source = "file" if shown else ""
            label = f"{shown} #{file_index}" if shown and file_index else shown
            return FieldVerdict(
                "series",
                label,
                "file",
                "PASS",
                "the file supplied the series" if shown else "the file has no series",
            )
        if meta.catalog_no_series and not file_series:
            return FieldVerdict("series", "", "catalog", "PASS", "catalog record has no series")
        if any("has a series in the library" in note for note in meta.notes):
            return FieldVerdict("series", "", "library", "NEEDS LOOK", "this author has a series in the library")
        return FieldVerdict("series", "", "file", "NEEDS LOOK", "no catalog series")
    if not catalog:
        shown = meta.series or file_series
        if meta.series and any("other books by this author" in note for note in meta.notes):
            meta.series_index = meta.series_index or file_index
            label = f"{meta.series} #{meta.series_index}" if meta.series_index else meta.series
            return FieldVerdict("series", label, "your library", "PASS", "matches the other books by this author")
        return FieldVerdict("series", shown, "file", "NEEDS LOOK", "the series is only in the file")
    from keeper.series_id import series_candidates

    raw_series = meta.opf_series or meta.name_series or meta.file_series or file_series
    options = series_candidates(raw_series) if raw_series else []
    source, name, index = _resolved_series(_one_series_rows(catalog), file_series, file_index)
    if name:
        for option_name, option_index in options:
            if series_key(option_name) and series_key(option_name) == series_key(name):
                file_series = option_name
                if option_index:
                    file_index = norm_index(option_index)
                source, name, index = _resolved_series(_one_series_rows(catalog), file_series, file_index)
                break
    index = norm_index(index)
    file_index = norm_index(file_index)
    folder_key = series_key(getattr(meta, "folder_series", "") or "")
    file_key = series_key(file_series)
    known = set(getattr(meta, "known_library_series", ()) or ())
    kept_key = folder_key or (file_key if file_key in known else "")
    catalog_key = series_key(name)
    subseries = bool(kept_key and catalog_key and catalog_key != kept_key and (catalog_key.startswith(kept_key + " ") or f"{kept_key} " in catalog_key))
    omnibus = bool(re.search(r"(?i)\b(?:omnibus|anthology|collection)\b", name or ""))
    if kept_key and (subseries or omnibus or (folder_key and file_key == folder_key and catalog_key != folder_key)):
        explicit = norm_index(meta.name_index or meta.opf_index or meta.folder_index)
        occupied = set(getattr(meta, "folder_taken_indexes", ()) or ())
        if not (explicit and explicit in occupied):
            meta.series = meta.folder_series or file_series
            meta.series_index = explicit or file_index or index
            meta.series_source = "library"
            label = f"{meta.series} #{meta.series_index}" if meta.series_index else meta.series
            return FieldVerdict("series", label, "your library", "PASS", "matches the other books in this folder")
    if (
        (folder_key or file_key in known)
        and file_series
        and name
        and series_key(file_series) == series_key(name)
        and file_index
        and index
        and file_index != index
    ):
        occupied = set(getattr(meta, "folder_taken_indexes", ()) or ())
        hc_index = norm_index(meta.hc_index)
        if file_index not in occupied:
            meta.series = name
            meta.series_index = file_index
            meta.series_source = "library" if folder_key else meta.series_source or "file"
            return FieldVerdict("series", f"{name} #{file_index}", "your library", "PASS", "the file number does not collide")
        if hc_index and re.fullmatch(r"\d+", hc_index) and hc_index not in occupied:
            meta.series = name
            meta.series_index = hc_index
            meta.series_source = "hardcover"
            return FieldVerdict("series", f"{name} #{hc_index}", "Hardcover", "PASS", "Hardcover's number does not collide")
    if (
        file_series
        and getattr(meta, "library_series_peers", False)
        and series_key(getattr(meta, "folder_series", "") or "") == series_key(file_series)
    ):
        explicit = norm_index(meta.name_index or meta.opf_index)
        if not (explicit and index and explicit != index):
            meta.series = file_series
            meta.series_index = explicit or meta.folder_index or index or meta.series_index
            meta.series_source = "library"
            label = f"{meta.series} #{meta.series_index}" if meta.series_index else meta.series
            return FieldVerdict("series", label, "your library", "PASS", "matches the other books in this folder")
    if source == "" and series_key(name) and (
        series_key(name) == series_key(file_series) or series_names_agree(file_series, name, file_index, index)
    ) and index == file_index:
        source = catalog[0][0]
    if source == "":
        if name:
            meta.series = name
        if index and not meta.name_index:
            meta.series_index = index
        return FieldVerdict(
            "series",
            file_series or name,
            "file",
            "NEEDS LOOK",
            f"catalog says {name} #{index}".strip() + (f", file says {file_series} #{file_index}".strip() if file_series or file_index else ""),
        )
    if (
        file_series
        and series_key(file_series) != series_key(name)
        and not series_names_agree(file_series, name, file_index, index)
        and _independent([source, "filename"]) < 2
    ):
        return FieldVerdict("series", name, source, "NEEDS LOOK", f"catalog says {name}, file says {file_series}")
    if any("has a series in the library" in note for note in meta.notes) and not meta.series and not meta.catalog_no_series:
        return FieldVerdict("series", "", "library", "NEEDS LOOK", "this author has a series in the library")
    meta.series = name
    if index:
        meta.series_index = index
    meta.series_source = {"Hardcover": "hardcover", "Open Library": "openlibrary", "Wikidata": "wikidata"}.get(source, "openlibrary")
    label = f"{name} #{index}" if index else name
    return FieldVerdict("series", label, source, "PASS", f"matches {source}")


def _hardcover_integer_index(catalog: list[tuple[str, str, str]], file_index: str) -> tuple[str, str, str] | None:
    """Hardcover's integer series number, unless the file states a different one."""
    found = []
    for source, name, index in catalog:
        if source != "Hardcover":
            continue
        number = norm_index(index)
        if re.fullmatch(r"\d+", number or ""):
            found.append((source, name, number))
    if len(found) != 1:
        return None
    source, name, number = found[0]
    if file_index and norm_index(file_index) != number:
        return None
    return source, name, number


def _resolved_series(catalog: list[tuple[str, str, str]], file_series: str, file_index: str) -> tuple[str, str, str]:
    """A number the filename shares with one catalog wins. A lone dissent does not."""
    from keeper.series_id import series_key, series_names_agree

    file_index = norm_index(file_index)
    numbers = {norm_index(index) for _source, _name, index in catalog if norm_index(index)}
    hardcover = _hardcover_integer_index(catalog, "")
    if hardcover and file_index and file_index != hardcover[2]:
        return "", hardcover[1], hardcover[2]
    if not file_index and len(numbers) > 1 and hardcover is not None:
        return hardcover
    indexes: dict[str, list[str]] = {}
    names: dict[str, tuple[str, str]] = {}
    for source, name, index in catalog:
        key = series_key(name)
        names.setdefault(key, (source, name))
        number = norm_index(index)
        if number:
            indexes.setdefault(number, []).append(source)
    if file_series and names and not any(
        series_key(file_series) == series_key(item[1])
        or series_names_agree(file_series, item[1], file_index, item[2])
        for item in catalog
    ):
        catalog_index = next((item[2] for item in catalog if item[2]), "")
        return "", next(iter(names.values()))[1], catalog_index or file_index
    file_index = norm_index(file_index)
    if file_index:
        indexes.setdefault(file_index, []).append("filename")
    winners = [(index, sources) for index, sources in indexes.items() if _independent(sources) >= 2]
    if len(winners) != 1:
        if winners:
            return "", catalog[0][1] if catalog else file_series, winners[0][0]
        if file_index and indexes.get(file_index) == ["filename"]:
            catalog_only = [idx for idx, srcs in indexes.items() if "filename" not in srcs]
            return "", catalog[0][1] if catalog else file_series, catalog_only[0] if len(catalog_only) == 1 else file_index
        if not indexes and names:
            source, name = next(iter(names.values()))
            allies = [item[0] for item in catalog if series_key(item[1]) == series_key(name)]
            if file_series and (
                series_key(file_series) == series_key(name)
                or series_names_agree(file_series, name, file_index, "")
            ):
                allies.append("filename")
            if _independent(allies) >= 2:
                return source, name, ""
        catalog_only = [idx for idx, srcs in indexes.items() if "filename" not in srcs]
        return "", catalog[0][1] if catalog else "", catalog_only[0] if len(catalog_only) == 1 else file_index
    index, sources = winners[0]
    if file_index and file_index != index and "filename" not in sources:
        return "", catalog[0][1], index
    name_key = series_key(file_series) if file_series else ""
    if name_key and name_key in names:
        source, name = names[name_key]
    elif names:
        source, name = next(iter(names.values()))
    else:
        source, name = catalog[0][0], catalog[0][1]
    return source, name, index


def _prefer_uncontradicted_index(meta) -> None:
    file_index = norm_index(meta.name_index or meta.opf_index)
    catalog_index = norm_index(meta.hc_index or meta.ol_index or meta.wd_index)
    if file_index and catalog_index and file_index != catalog_index:
        meta.series_index = file_index


_EPISODE_NOISE = re.compile(
    r"(?i)^(?:webisodes?|specials?|extras?|webdl|web-dl|brrip|bdrip|hdrip|webrip|"
    r"bluray|blu-ray|dvdrip|hdtv|x264|x265|h264|h265|hevc|xvid|divx|remux|10bit|"
    r"480p|720p|1080p|2160p)$"
)


def _edge_clean(text: str) -> str:
    """Trim unmatched punctuation and parentheses from the ends of a title."""
    cleaned = " ".join((text or "").split()).strip(" .,;:–—-\"'")
    if cleaned.startswith("(") and cleaned.count("(") > cleaned.count(")"):
        cleaned = cleaned[1:].lstrip()
    if cleaned.startswith("[") and cleaned.count("[") > cleaned.count("]"):
        cleaned = cleaned[1:].lstrip()
    while cleaned.count("(") > cleaned.count(")") and "(" in cleaned[1:]:
        cleaned = cleaned[: cleaned.rfind("(")].rstrip(" .,;:–—-")
    while cleaned.count(")") > cleaned.count("(") and cleaned.startswith(")"):
        cleaned = cleaned[1:].lstrip(" .,;:–—-")
    return cleaned.strip()


def _episode_fold(text: str) -> str:
    text = _edge_clean(text).casefold().replace("&", " and ")
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return " ".join(word for word in text.split() if word not in {"the", "a", "an"})


def _truncated_catalog_prefix(file_title: str, catalog_title: str) -> bool:
    """A long filename cut off mid-word is still that catalog title."""
    left = re.sub(r"\s+", " ", _edge_clean(file_title).casefold())
    right = re.sub(r"\s+", " ", _edge_clean(catalog_title).casefold())
    if len(left) < 20 or len(left.split()) < 4:
        return False
    return bool(left) and left != right and right.startswith(left)


def _bare_episode_title(text: str) -> str:
    """Episode title without a leading webisode label, a codec, or a trailing release group."""
    title, _part = _strip_episode_noise(text or "")
    return title


def _colon_arc(file_title: str, episodes: dict[int, str]) -> list[int]:
    """Several 'Title: part' episodes are one arc, not a match for the bare title."""
    bare = _bare_episode_title(file_title)
    if ":" in bare:
        return []
    base = _episode_fold(bare)
    if not base:
        return []
    hits = []
    for episode, name in episodes.items():
        raw = name or ""
        if ":" not in raw:
            continue
        if _episode_fold(raw.split(":", 1)[0]) == base:
            hits.append(int(episode))
    return hits


def _clean_prefix(short: str, long: str) -> bool:
    """True when short is a whole-word prefix, at least two words or four letters."""
    if not short or not long.startswith(short):
        return False
    if short != long and not long.startswith(short + " "):
        return False
    return len(short) >= 4 or len(short.split()) >= 2


def _strip_episode_noise(title: str) -> tuple[str, str]:
    """Drop leading noise and a trailing part marker. Return the title and the part."""
    text = re.sub(
        r"(?i)(?:web-?dl|brrip|bdrip|hdrip|webrip|dvdrip|bluray|blu-ray|x26[45]|h\.?26[45]|hevc)",
        " ",
        title or "",
    )
    text = re.sub(r"(?i)-(?!\d)\s*[a-z0-9]{2,}$", "", text)
    part = ""
    match = re.search(r"(?i)(?:\(\s*(?P<n>\d{1,2})\s*\)|\bpart\s+(?P<p>\d{1,2}))\s*$", text)
    if match:
        part = match.group("n") or match.group("p") or ""
        text = text[: match.start()]
    tokens = [token for token in re.split(r"[\s._]+", text) if token]
    while tokens and (_EPISODE_NOISE.match(tokens[0]) or tokens[0].casefold() in {"web", "dl"}):
        tokens.pop(0)
    kept = [token for token in tokens if not _EPISODE_NOISE.match(token)]
    return " ".join(kept).strip(" -"), part


def episode_titles_fit(file_title: str, catalog_title: str, show_title: str = "") -> bool:
    """A filename episode title matches the catalog title, a prefix, or a show-prefixed catalog title."""
    from keeper.epub import _title_score

    file_clean, file_part = _strip_episode_noise(file_title)
    catalog_clean, catalog_part = _strip_episode_noise(catalog_title)
    if file_part and catalog_part and file_part != catalog_part:
        return False
    file_norm = _episode_fold(file_clean)
    catalog_norm = _episode_fold(catalog_clean)
    show_norm = _episode_fold(show_title)
    if not file_norm or not catalog_norm:
        return False
    if _title_score(file_norm, catalog_norm) >= 0.84:
        return True
    if _clean_prefix(file_norm, catalog_norm) or _clean_prefix(catalog_norm, file_norm):
        return True
    if _truncated_catalog_prefix(file_clean, catalog_clean):
        return True
    if show_norm and catalog_norm.startswith(show_norm + " "):
        rest = catalog_norm[len(show_norm) + 1 :]
        if rest == file_norm or _clean_prefix(file_norm, rest):
            return True
    return False


def _episode_score(file_title: str, catalog_title: str, show_title: str) -> float:
    from keeper.epub import _title_score

    file_clean, file_part = _strip_episode_noise(file_title)
    catalog_clean, catalog_part = _strip_episode_noise(catalog_title)
    if file_part and catalog_part and file_part != catalog_part:
        return 0.0
    file_norm = _episode_fold(file_clean)
    catalog_norm = _episode_fold(catalog_clean)
    if not file_norm or not catalog_norm:
        return 0.0
    if file_norm == catalog_norm:
        return 1.0
    if episode_titles_fit(file_title, catalog_title, show_title):
        return 0.92
    return _title_score(file_norm, catalog_norm)


def _episode_fold_words(text: str) -> list[str]:
    folded = re.sub(r"[^0-9a-z]+", " ", str(text or "").casefold())
    return [word for word in folded.split() if word]


def _release_only_episode_title(text: str) -> bool:
    """True when the episode slot is only broadcast, source, audio, or codec tags."""
    tokens = [token for token in re.split(r"[\s._-]+", str(text or "").strip()) if token]
    if not tokens:
        return False
    source = re.compile(
        r"(?i)^(?:1080p|720p|2160p|480p|bluray|blu-ray|bdrip|brrip|hdrip|webrip|web-?dl|webdl|"
        r"dvdrip|hdtv|x264|x265|h264|h265|xvid|divx|ac3|eac3|aac|dts|flac|hevc|10bit|remux|proper|repack|"
        r"dd|ddp)$"
    )
    cleaned = [token.strip("[](){}.,") for token in tokens]
    signal = any(source.match(token) or any(ch.isdigit() for ch in token) for token in cleaned)
    index = 0
    while index < len(cleaned):
        token = cleaned[index]
        folded = token.casefold()
        nxt = cleaned[index + 1].casefold() if index + 1 < len(cleaned) else ""
        if folded in {"web", "dl"} and (folded == "dl" or nxt in {"dl", "rip"}):
            index += 1
            continue
        if source.match(token):
            index += 1
            continue
        if re.fullmatch(r"(?i)(?:dd|ddp|aac|ac3|eac3|dts)\d?", token) and nxt.isdigit():
            index += 2
            continue
        if re.fullmatch(r"\d{1,2}", token):
            index += 1
            continue
        if re.fullmatch(r"[A-Za-z]*\d[A-Za-z0-9]*", token) and re.search(r"[A-Za-z]", token):
            index += 1
            continue
        if signal and token.isupper() and token.isalpha() and 2 <= len(token) <= 6:
            index += 1
            continue
        return False
    return True


def _repeats_show_title(filename_title: str, show_title: str) -> bool:
    """True when the episode slot repeats, truncates, or abbreviates the show title."""
    show = _episode_fold_words(show_title)
    words = _episode_fold_words(filename_title)
    while words and (
        any(ch.isdigit() for ch in words[-1])
        or words[-1] in {"hdtv", "web", "dl", "aac", "ddp"}
    ):
        words.pop()
    if not show or not words:
        return False
    if words == show:
        return True
    flat = " ".join(words)
    show_flat = " ".join(show)
    if show_flat.startswith(flat) and len(flat) >= 4 and flat != show_flat:
        return True
    if len(words) > len(show):
        return False
    for index, word in enumerate(words):
        target = show[index]
        if word == target:
            continue
        if target.startswith(word) and len(word) >= 2:
            continue
        if word.startswith(target) and any(ch.isdigit() for ch in word):
            continue
        return False
    return len(words) < len(show) or any(len(word) < len(show[index]) for index, word in enumerate(words))


def episode_slot_is_blank(filename_title: str, show_title: str = "") -> bool:
    """Broadcast tags or a repeated show title are not an episode name."""
    text = str(filename_title or "").strip()
    if not text:
        return True
    return _release_only_episode_title(text) or _repeats_show_title(text, show_title)


def resolve_episode(number: int | None, filename_title: str, episodes: dict[int, str], show_title: str = "") -> tuple[int | None, str]:
    """The episode title plus the catalog list beat a lone number. A tie stays unresolved."""
    if number is None:
        return None, "no episode number"
    if not episodes:
        return number, ""
    if episode_slot_is_blank(filename_title, show_title):
        filename_title = ""
    if not (filename_title or "").strip():
        if number not in episodes:
            return number, f"TMDB has no episode {number} in this season"
        return number, ""
    named = episodes.get(number, "")
    arcs = _colon_arc(filename_title, episodes)
    if len(arcs) > 1:
        return number, "the episode title matches more than one catalog episode"
    file_clean, file_part = _strip_episode_noise(filename_title)
    if not file_part:
        parts = set()
        for name in episodes.values():
            base, part = _strip_episode_noise(name)
            if part and _episode_fold(base) == _episode_fold(file_clean):
                parts.add(part)
        if len(parts) > 1:
            return number, "the episode title matches more than one catalog episode"
    if named and episode_titles_fit(filename_title, named, show_title):
        return number, ""
    scored = []
    for episode, name in episodes.items():
        score = _episode_score(filename_title, name, show_title)
        if score >= 0.84:
            scored.append((score, int(episode), name))
    scored.sort(key=lambda item: (-item[0], item[1]))
    if not scored:
        if named:
            return number, f"catalog says episode {number} is {named}, file says {filename_title}"
        if number not in episodes:
            return number, f"TMDB has no episode {number} in this season"
        return number, ""
    best = scored[0]
    if len(scored) == 1 or best[0] - scored[1][0] >= 0.08:
        return best[1], ""
    return number, "the episode title matches more than one catalog episode"


def place_absolute_episode(number: int, counts: dict[int, int]) -> tuple[int, int] | None:
    """Map an absolute episode onto season 1, then 2, then 3. Season 0 is specials."""
    if number < 1 or not counts:
        return None
    remaining = number
    for season in sorted(item for item in counts if isinstance(item, int) and item > 0):
        count = counts[season]
        if not isinstance(count, int) or count < 1:
            continue
        if remaining <= count:
            return season, remaining
        remaining -= count
    return None


def packed_episode(number: int) -> tuple[int, int] | None:
    """101 can mean season 1 episode 1. 100 and a real year do not."""
    if number < 101 or number > 999:
        return None
    season, episode = divmod(number, 100)
    if season < 1 or episode < 1:
        return None
    return season, episode


def _cover(meta) -> FieldVerdict:
    """An official catalog cover replaces the one in the file. No catalog cover keeps it."""
    if meta.cover_url:
        source = "Hardcover" if (meta.cover_source or "Hardcover") == "Hardcover" else meta.cover_source
        return FieldVerdict("cover", source or "Hardcover", source or "Hardcover", "PASS", f"New cover from {source or 'Hardcover'}")
    if meta.cover_id:
        source = meta.cover_source or "Open Library"
        return FieldVerdict("cover", source, source, "PASS", f"New cover from {source}")
    return FieldVerdict("cover", "current", "file", "unverified", "Kept, no official cover found")
