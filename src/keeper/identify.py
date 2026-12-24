"""Match a book from unlabeled clues. Filename grammar is only the fallback.

A filename is split into segments, numbers, and years. Nothing is called the
title or the series until a catalog record explains those clues. A card is
high only when that match is strong. Grammar alone never is.
"""

import re

from keeper.series_id import normalize_author, series_key

_THRESHOLD = 6.0
_FUNCTION_WORDS = {
    "of", "the", "a", "an", "and", "to", "in", "for", "with", "from", "on", "by", "at", "or",
}
_NOISE = re.compile(
    r"(?i)\b(?:anna.?s archive|isbn|md5|press|publishing|publisher|llc|ltd|inc|books|house|source|originals|group|edition)\b"
)


def extract_clues(meta) -> dict:
    """Segments, numbers, years, and name-shaped tokens. No role is assigned."""
    from keeper.epub import _stem

    raw = " ".join(
        part
        for part in (
            _stem(getattr(meta, "filename", "") or ""),
            getattr(meta, "file_title", "") or "",
            getattr(meta, "opf_series", "") or "",
        )
        if part
    )
    raw = raw.replace("_", " ")
    years = [int(item) for item in re.findall(r"\b(?:19|20)\d{2}\b", raw)]
    numbers = []
    for match in re.finditer(
        r"(?i)(?:book\s*#?\s*|\#\s*|,\s*)(\d{1,2}(?:\.\d+)?)|(?:^|\s)(\d{1,2}(?:\.\d+)?)\s*[-:]",
        raw,
    ):
        numbers.append(next(group for group in match.groups() if group))
    if getattr(meta, "opf_index", ""):
        numbers.append(str(meta.opf_index))
    segments = []
    for chunk in re.split(r"\s+--\s+|\s+[:(]\s*|\s*\)\s*|\s+-\s+", raw):
        chunk = " ".join(chunk.split()).strip(" -_,;")
        chunk = _NOISE.sub(" ", chunk)
        chunk = " ".join(chunk.split()).strip(" -_,;")
        if len(chunk) < 3 or re.fullmatch(r"\d+(?:\.\d+)?", chunk):
            continue
        if chunk not in segments:
            segments.append(chunk)
    names = []
    for segment in segments:
        if "," in segment or len(segment.split()) in {2, 3}:
            shown = normalize_author(segment)
            if shown and shown not in names:
                names.append(shown)
    opf_author = normalize_author(getattr(meta, "file_author", "") or getattr(meta, "author", "") or "")
    if opf_author and opf_author not in names:
        names.insert(0, opf_author)
    return {"segments": segments[:8], "numbers": numbers, "years": years, "names": names[:4]}


def looks_truncated(title: str) -> bool:
    """A title cut off mid-phrase, or left hanging on a function word or separator."""
    text = " ".join((title or "").split()).strip(" \"'")
    if not text:
        return False
    if text[-1] in "-:–—,&/":
        return True
    last = re.sub(r"[^A-Za-z']", "", text.split()[-1]).casefold()
    return last in _FUNCTION_WORDS


def catalog_completion(short: str, catalog: str) -> str:
    """The catalog title when the file title is a strict word-prefix of it."""
    left = [word.casefold() for word in (short or "").split() if word]
    right = (catalog or "").split()
    if not left or len(left) >= len(right):
        return ""
    if left == [word.casefold() for word in right[: len(left)]]:
        return " ".join(right)
    return ""


def finish_truncated_title(meta) -> None:
    """Complete a cut-off title from the catalog. An unfinished title cannot be high."""
    current = meta.title or meta.file_title or ""
    for source, candidate in (
        ("hardcover", getattr(meta, "hc_title", "")),
        ("openlibrary", getattr(meta, "ol_title", "")),
    ):
        done = catalog_completion(current, candidate)
        if done:
            meta.title = done
            meta.title_source = source
            meta.truncated = False
            return
    echo = (meta.file_title or "").casefold() == (meta.title or "").casefold()
    meta.truncated = looks_truncated(meta.title or "") or (echo and looks_truncated(meta.file_title or ""))
    if meta.truncated:
        meta.needs_look = True
        if not any("title is cut off" in note for note in meta.notes):
            meta.notes.append("The title is cut off, so this needs a look.")


def clue_queries(meta) -> list[str]:
    """Search strings from the clues. The file title is included so a cache still hits."""
    clues = extract_clues(meta)
    queries = []
    title = " ".join((getattr(meta, "file_title", "") or getattr(meta, "title", "") or "").split())
    if title:
        queries.append(title)
    for segment in clues["segments"]:
        if segment not in queries and len(segment.split()) >= 2:
            queries.append(segment)
    return queries[:5]


def score_record(clues: dict, *, title: str, author: str, series: str, index: str, year: int | None) -> float:
    """How many clues this record explains. Contradictions cost more than leftovers."""
    from keeper.epub import _close_author, _title_score

    score = 0.0
    names = clues["numbers"] and clues["names"]
    if author and clues["names"] and any(_close_author(author, name) or _close_author(name, author) for name in clues["names"]):
        score += 3
    elif author and clues["names"]:
        score -= 4
    best = 0.0
    for segment in clues["segments"] or [""]:
        best = max(best, _title_score(title, segment))
        if ":" in segment:
            best = max(best, _title_score(title, segment.split(":")[-1]))
    score += 4 * best
    if title and best < 0.34:
        score -= 3
    if series:
        key = series_key(series)
        blob = " ".join(clues["segments"])
        if key and (key in series_key(blob) or any(series_key(segment) == key for segment in clues["segments"])):
            score += 2
        else:
            score -= 0.5
    if index:
        if index in {str(item) for item in clues["numbers"]}:
            score += 2
        elif clues["numbers"]:
            score -= 3
    if isinstance(year, int) and clues["years"]:
        score += 1 if year in clues["years"] else -1
    if names is not None:
        return score
    return score


def apply_winner(meta, *, title: str, author: str, series: str, index: str, year: int | None, source: str) -> None:
    """Take the record's canonical fields and drop filename segments it explains."""
    from keeper.epub import _title_score
    from keeper.series_id import canonical_series

    record_title = " ".join((title or "").split())
    clues = extract_clues(meta)
    explained = _title_score(meta.title or meta.file_title or "", record_title) >= 0.34 or any(
        _title_score(segment, record_title) >= 0.5 for segment in clues["segments"]
    )
    if record_title and explained:
        meta.title = record_title
        meta.title_source = source
    if author:
        meta.author = normalize_author(author) or author
        meta.author_source = source
    series_name = canonical_series(series) or series
    if series_name:
        meta.series = series_name
        meta.series_index = str(index or meta.series_index or "")
        meta.series_source = source
        if source == "hardcover":
            meta.hc_series = series_name
            meta.hc_index = meta.series_index
            meta.hc_sure = bool(meta.series_index)
        elif source == "openlibrary":
            meta.ol_series = series_name
            meta.ol_index = meta.series_index
        meta.catalog_no_series = False
        meta.grammar_only = False
        meta.matched = True
        meta.notes.append(f"Series {series_name} {meta.series_index} is confirmed by {source}.".strip())
    else:
        meta.grammar_only = False
        meta.matched = True
        from keeper.series_id import kept_numbered_series

        shelf_name, shelf_index = kept_numbered_series(meta)
        kept = bool(shelf_name) or (
            bool(meta.series)
            and (
                any("was kept from the file" in note for note in meta.notes)
                or bool(getattr(meta, "folder_series", "") and getattr(meta, "opf_series", ""))
            )
        )
        if kept and shelf_name and not meta.series:
            meta.series = shelf_name
            meta.series_index = meta.series_index or shelf_index
        if kept:
            meta.catalog_no_series = False
        else:
            meta.catalog_no_series = True
            if not any("catalog record has no series" in note for note in meta.notes):
                meta.notes.append("A catalog record has no series, and this author has no other series in the library.")
    if isinstance(year, int) and meta.year is None:
        meta.year = year
        meta.year_source = source


def match_book(meta, library=None, hardcover=None) -> bool:
    """Score catalog hits against unlabeled clues. Grammar remains when nothing scores."""
    clues = extract_clues(meta)
    best = None
    best_score = -99.0

    def consider(title, author, series, index, year, source, confident=True):
        nonlocal best, best_score
        if not confident or not (title or series):
            return
        scored = score_record(clues, title=title or "", author=author or "", series=series or "", index=str(index or ""), year=year)
        if scored > best_score:
            best_score = scored
            best = (title, author, series, index, year, source)

    consider(meta.ol_title, meta.ol_author, meta.ol_series, meta.ol_index, meta.ol_year, "openlibrary", bool(meta.ol_title or meta.ol_series))
    consider(meta.hc_title, meta.hc_author, meta.hc_series, meta.hc_index, meta.hc_year, "hardcover", bool(meta.hc_title or meta.hc_series))
    if best_score < _THRESHOLD:
        author_hint = clues["names"][0] if clues["names"] else ""
        for query in clue_queries(meta):
            if library is not None and query != (meta.title or ""):
                try:
                    hit = library.lookup(title=query, author=author_hint)
                except Exception:
                    hit = None
                if hit is not None and getattr(hit, "confident", False):
                    from keeper.epub import derivative_catalog_title

                    if not derivative_catalog_title(hit.title or "", meta.file_title or meta.title or meta.filename):
                        consider(hit.title, hit.author, hit.series, hit.series_index, hit.year, "openlibrary")
            if hardcover is not None and query != (meta.title or ""):
                try:
                    hit = hardcover.lookup(title=query, author=author_hint)
                except Exception:
                    hit = None
                if hit is not None:
                    from keeper.epub import derivative_catalog_title

                    if not derivative_catalog_title(hit.title or "", meta.file_title or meta.title or meta.filename):
                        consider(hit.title, hit.author, hit.series, hit.series_index, hit.year, "hardcover", getattr(hit, "confident", True))
            if best_score >= _THRESHOLD:
                break
    if best is not None and best_score >= _THRESHOLD:
        apply_winner(meta, title=best[0], author=best[1], series=best[2], index=best[3], year=best[4], source=best[5])
        return True
    meta.grammar_only = True
    return False
