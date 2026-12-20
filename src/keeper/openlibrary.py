"""Open Library fallback for books. Only openlibrary.org is ever called.

A lookup is cached under the Keeper data folder. If the site cannot be
reached, the caller keeps the file metadata.
"""

import hashlib
import json
import re
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

import httpx

HOST = "openlibrary.org"
SEARCH_URL = "https://openlibrary.org/search.json"
USER_AGENT = "Spruce/1.0.4 (private household library; metadata fallback)"
_WORK = re.compile(r"^/works/OL\d+W$")
_AUTHOR = re.compile(r"^/authors/OL\d+A$")
_SERIES = re.compile(r"^/series/OL\d+L$")
_SIMILAR = 0.72


class OpenLibraryUnreachable(Exception):
    """Open Library did not answer. The message never includes a URL from the user."""


@dataclass(frozen=True)
class OpenLibraryHit:
    title: str
    author: str
    year: int | None
    series: str
    series_index: str
    confident: bool = False
    matched_by: str = ""
    cover_id: int | None = None
    series_entries: tuple = ()


class HttpOpenLibrary:
    outage = None

    def __init__(self, http: httpx.Client | None = None, min_interval: float = 1.0):
        from keeper.outage import OutageBreaker

        self._http = http
        self._owns = http is None
        self.min_interval = min_interval
        self._last = 0.0
        self._series_names: dict[str, str] = {}
        if HttpOpenLibrary.outage is None:
            HttpOpenLibrary.outage = OutageBreaker()
        HttpOpenLibrary.outage.reset()

    def close(self) -> None:
        if self._owns and self._http is not None:
            self._http.close()

    def lookup(self, *, isbn: str = "", title: str = "", author: str = "") -> OpenLibraryHit | None:
        if HttpOpenLibrary.outage.stopped:
            raise OpenLibraryUnreachable("Open Library could not be reached")
        params: dict[str, str] = {"limit": "5"}
        if isbn:
            params["isbn"] = isbn
        elif title:
            params["title"] = title
            if author and author.casefold() not in {"unknown", ""}:
                params["author"] = author
        else:
            return None
        query_author = author
        payload = self._get_json(SEARCH_URL, params)
        chosen = _choose_doc(payload.get("docs") or [], title, isbn)
        if chosen is None:
            return None
        hit = _doc_hit(chosen)
        if hit is None:
            return None
        work = _record(self, chosen.get("key"), _WORK)
        source = work or chosen
        series, index = _series_value(source.get("series"), self)
        if not series:
            series, index = _edition_series(self, str(chosen.get("key") or ""))
        hit = OpenLibraryHit(
            _canonical_title(source) or hit.title,
            hit.author,
            hit.year,
            series or hit.series,
            index or hit.series_index,
            cover_id=hit.cover_id,
        )
        found_author = _author_name(self, chosen)
        if found_author:
            hit = OpenLibraryHit(
                hit.title, found_author, hit.year, hit.series, hit.series_index, cover_id=hit.cover_id
            )
        from keeper.epub import derivative_catalog_title

        if derivative_catalog_title(hit.title or "", title):
            return None
        matched_by = "isbn" if isbn else "title"
        confident = matched_by == "isbn" or _title_author_match(title, author_query(query_author), hit)
        return OpenLibraryHit(
            hit.title,
            hit.author,
            hit.year,
            hit.series,
            hit.series_index,
            confident,
            matched_by,
            hit.cover_id,
        )

    def author_books(self, author: str) -> list[tuple[str, str, str]]:
        """Positioned works by this author. Used when a filename never names the series."""
        if not (author or "").strip():
            return []
        payload = self._get_json(SEARCH_URL, {"author": author.strip(), "limit": "8"})
        rows = []
        for doc in (payload.get("docs") or [])[:8]:
            if not isinstance(doc, dict):
                continue
            title = str(doc.get("title") or "")
            work = _record(self, doc.get("key"), _WORK)
            series, index = _series_value((work or doc).get("series"), self)
            if title and series:
                rows.append((title, index, series))
        return rows

    def _get_json(self, url: str, params: dict) -> dict:
        if HttpOpenLibrary.outage.stopped:
            raise OpenLibraryUnreachable("Open Library could not be reached")
        _require_host(url)
        client = self._http or httpx.Client(timeout=5.0)
        owns = self._http is None
        response = None
        try:
            for attempt in range(4):
                if HttpOpenLibrary.outage.stopped:
                    raise OpenLibraryUnreachable("Open Library could not be reached")
                self._wait()
                try:
                    response = client.get(url, params=params, headers={"User-Agent": USER_AGENT}, follow_redirects=False)
                except httpx.HTTPError as exc:
                    HttpOpenLibrary.outage.note(exc)
                    if HttpOpenLibrary.outage.stopped or attempt == 3:
                        raise OpenLibraryUnreachable("Open Library could not be reached") from exc
                    from keeper.cancel import interruptible_sleep

                    interruptible_sleep(0.4 * (2**attempt))
                    continue
                if response.status_code not in {429, 500, 502, 503, 504} or attempt == 3:
                    break
                try:
                    wait = min(3.0, float(response.headers.get("retry-after") or 0))
                except ValueError:
                    wait = 0.0
                from keeper.cancel import interruptible_sleep

                interruptible_sleep(max(wait, 0.4 * (2**attempt)))
        finally:
            if owns:
                client.close()
        if response is None or response.status_code in {301, 302, 303, 307, 308} or response.status_code >= 400:
            raise OpenLibraryUnreachable("Open Library could not be reached")
        if len(response.content) > 1_000_000:
            raise OpenLibraryUnreachable("Open Library could not be reached")
        try:
            payload = response.json()
        except json.JSONDecodeError as exc:
            raise OpenLibraryUnreachable("Open Library could not be reached") from exc
        if not isinstance(payload, dict):
            raise OpenLibraryUnreachable("Open Library could not be reached")
        HttpOpenLibrary.outage.success()
        return payload

    def _wait(self) -> None:
        if self.min_interval <= 0:
            return
        now = time.monotonic()
        delay = self.min_interval - (now - self._last)
        if delay > 0:
            from keeper.cancel import interruptible_sleep

            interruptible_sleep(delay)
        self._last = time.monotonic()


class CachingOpenLibrary:
    """Remember a successful lookup or a real miss. A network failure is not cached."""

    def __init__(self, data_dir: Path, inner: HttpOpenLibrary, *, fresh: bool = False):
        self.data_dir = data_dir
        self.inner = inner
        self.fresh = fresh

    def close(self) -> None:
        self.inner.close()

    def lookup(self, *, isbn: str = "", title: str = "", author: str = "") -> OpenLibraryHit | None:
        from keeper import __version__
        from keeper.series_id import clean_catalog_query

        extras: list[str] = []
        raw_title, raw_author = title, author
        if not isbn:
            title, author, extras = clean_catalog_query(title, author)
        hit = self._remember(isbn, title, author, __version__, raw_title, raw_author)
        if hit is not None or isbn:
            return hit
        for extra in extras:
            hit = self._remember("", extra, author, __version__)
            if hit is not None:
                return hit
        return self._from_author_books(title, author)

    def _remember(self, isbn: str, title: str, author: str, app_version: str, raw_title: str = "", raw_author: str = "") -> OpenLibraryHit | None:
        from keeper.catalog_cache import stamp, usable

        keys = [f"isbn:{isbn}"] if isbn else [f"title:{_norm(title)}|author:{_norm(author)}"]
        raw_key = f"title:{_norm(raw_title)}|author:{_norm(raw_author)}"
        if not isbn and raw_key not in keys:
            keys.append(raw_key)
        path = self._path(keys[0])
        if not self.fresh:
            for key in keys:
                candidate = self._path(key)
                if not candidate.is_file():
                    continue
                try:
                    saved = json.loads(candidate.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    saved = None
                if usable(saved, app_version=app_version):
                    return _hit_from_cache(saved)
        hit = self.inner.lookup(isbn=isbn, title=title, author=author)
        payload = stamp({"found": hit is not None}, app_version=app_version)
        if hit is not None:
            payload.update(
                {
                    "title": hit.title,
                    "author": hit.author,
                    "year": hit.year,
                    "series": hit.series,
                    "series_index": hit.series_index,
                    "confident": hit.confident,
                    "matched_by": hit.matched_by,
                    "cover_id": hit.cover_id,
                }
            )
        if hit is None and path.is_file():
            return None
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload), encoding="utf-8")
        return hit

    def author_books(self, author: str) -> list[tuple[str, str, str]]:
        from keeper import __version__
        from keeper.catalog_cache import stamp, usable
        from keeper.series_id import normalize_author

        author = normalize_author(author) or " ".join((author or "").split())
        key = f"author-books:{_norm(author)}"
        path = self._path(key)
        if not self.fresh and path.is_file():
            try:
                saved = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                saved = None
            if usable(saved, app_version=__version__) and isinstance(saved.get("rows"), list):
                return [tuple(item) for item in saved["rows"] if isinstance(item, list) and len(item) == 3]
        rows = self.inner.author_books(author)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(stamp({"found": True, "rows": [list(item) for item in rows]}, app_version=__version__)), encoding="utf-8")
        return rows

    def _from_author_books(self, title: str, author: str) -> OpenLibraryHit | None:
        from keeper.proposals import same_title

        if not title or not author or not hasattr(self.inner, "author_books"):
            return None
        try:
            rows = self.author_books(author)
        except (OpenLibraryUnreachable, AttributeError):
            return None
        for book_title, index, series in rows:
            if same_title(title, book_title) or titles_fit(title, book_title):
                return OpenLibraryHit(book_title, author, None, series, index, True, "author")
        return None

    def _path(self, key: str) -> Path:
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
        return self.data_dir / "openlibrary" / digest[:2] / f"{digest}.json"


def _require_host(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme != "https" or (parsed.hostname or "").lower() != HOST:
        raise OpenLibraryUnreachable("Open Library could not be reached")
    if parsed.port not in {None, 443}:
        raise OpenLibraryUnreachable("Open Library could not be reached")


def author_query(author: str) -> str:
    if author.casefold() in {"", "unknown"}:
        return ""
    return author


def _record(client: HttpOpenLibrary, key, pattern: re.Pattern) -> dict | None:
    text = str(key or "")
    if pattern is _AUTHOR and text and not text.startswith("/"):
        text = f"/authors/{text}"
    if pattern is _WORK and text and not text.startswith("/"):
        text = f"/works/{text}" if text.startswith("OL") else text
    if not pattern.fullmatch(text):
        return None
    try:
        payload = client._get_json(f"https://{HOST}{text}.json", {})
    except OpenLibraryUnreachable:
        return None
    return payload


def _author_name(client: HttpOpenLibrary, doc: dict) -> str:
    keys = doc.get("author_key") or []
    if not keys:
        return ""
    record = _record(client, keys[0], _AUTHOR)
    if not record:
        return ""
    name = str(record.get("name") or record.get("personal_name") or "").strip()
    if not name:
        return ""
    from keeper.epub import display_author

    return display_author("", name)


def _choose_doc(docs: list, wanted_title: str, isbn: str) -> dict | None:
    rows = [doc for doc in docs if isinstance(doc, dict) and (doc.get("title") or doc.get("author_name"))]
    if not rows:
        return None
    from keeper.epub import derivative_catalog_title

    kept = [doc for doc in rows if not derivative_catalog_title(str(doc.get("title") or ""), wanted_title)]
    if not kept:
        return None
    rows = kept
    if isbn:
        digits = re.sub(r"[^0-9Xx]", "", isbn).upper()
        for doc in rows:
            found = doc.get("isbn") or []
            if any(re.sub(r"[^0-9Xx]", "", str(item)).upper() == digits for item in found):
                return doc
        return rows[0]
    wanted = _norm(wanted_title)
    best = None
    best_key = None
    for doc in rows:
        title = str(doc.get("title") or "")
        norm = _norm(title)
        score = 1.0 if wanted and norm == wanted else _similar(wanted_title, title)
        if "deluxe" in norm and "deluxe" not in wanted:
            score -= 0.25
        if "duplicate" in norm:
            score -= 0.4
        year = doc.get("first_publish_year")
        year_rank = -(year if isinstance(year, int) else 9999)
        key = (score, year_rank)
        if best_key is None or key > best_key:
            best_key = key
            best = doc
    return best


def _canonical_title(record: dict) -> str:
    """Main title. A separate subtitle is left off unless it is already the title."""
    title = str(record.get("title") or "").strip()
    subtitle = str(record.get("subtitle") or "").strip()
    if not title or not subtitle:
        return title
    if ":" in title:
        main, rest = title.split(":", 1)
        if _norm(rest) == _norm(subtitle):
            return main.strip()
    for sep in (" — ", " – ", " - ", ": "):
        suffix = f"{sep}{subtitle}"
        if title.endswith(suffix):
            return title[: -len(suffix)].strip()
    return title


def titles_fit(wanted: str, found: str) -> bool:
    """The catalog title has to be this book, not only the series name."""
    from keeper.epub import _title_score
    from keeper.series_id import series_key

    if not (wanted or "").strip():
        return True
    if _title_score(wanted, found) >= 0.84:
        return True
    words = [word for word in series_key(wanted).split() if len(word) > 2]
    have = set(series_key(found).split())
    return bool(words) and all(word in have for word in words)


def _title_author_match(title: str, author: str, hit: OpenLibraryHit) -> bool:
    if not author or _similar(title, hit.title) < _SIMILAR:
        return False
    return _similar(author, hit.author) >= _SIMILAR or _tokens_cover(author, hit.author)


def _similar(left: str, right: str) -> float:
    from difflib import SequenceMatcher

    a, b = _norm(left), _norm(right)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    return SequenceMatcher(None, a, b).ratio()


def _tokens_cover(query: str, found: str) -> bool:
    skip = {"jr", "sr", "j", "r"}
    wanted = [token for token in _norm(query).split() if token not in skip]
    have = set(_norm(found).split())
    return bool(wanted) and all(token in have for token in wanted)


def _pick(docs: list, wanted_title: str) -> OpenLibraryHit | None:
    hits = [_doc_hit(doc) for doc in docs if isinstance(doc, dict)]
    hits = [hit for hit in hits if hit is not None]
    if not hits:
        return None
    if not wanted_title:
        return hits[0]
    folded = _norm(wanted_title)
    for hit in hits:
        if _norm(hit.title) == folded:
            return hit
    return hits[0]


def _doc_hit(doc: dict) -> OpenLibraryHit | None:
    title = _plain_quotes(str(doc.get("title") or "").strip())
    from keeper.contributors import contributor_authors, join_authors
    from keeper.epub import display_author

    pairs = [(str(name), "author") for name in (doc.get("author_name") or []) if str(name).strip()]
    for item in doc.get("contributor") or []:
        text = str(item or "").strip()
        role = ""
        marked = re.search(r"\(([^)]+)\)\s*$", text)
        if marked:
            role = marked.group(1)
            text = text[: marked.start()].strip()
        if text:
            pairs.append((text, role))
    names = [display_author("", name) or name for name in contributor_authors(pairs)]
    author = join_authors(names)
    # The work's first publication, never an edition's publish_date or publish_year.
    year = doc.get("first_publish_year")
    if not isinstance(year, int):
        year = None
    series, index, entries = _series_details(doc.get("series"))
    if not title and not author:
        return None
    cover = doc.get("cover_i")
    cover_id = int(cover) if isinstance(cover, int) or (isinstance(cover, str) and str(cover).isdigit()) else None
    return OpenLibraryHit(title, author, year, series, index, cover_id=cover_id, series_entries=tuple(entries))


def _work_key(docs: list, title: str) -> str:
    folded = _norm(title)
    for doc in docs:
        if not isinstance(doc, dict):
            continue
        if folded and _norm(str(doc.get("title") or "")) != folded:
            continue
        key = str(doc.get("key") or "")
        if _WORK.fullmatch(key):
            return key
    return ""


def _series_details(value, client: HttpOpenLibrary | None = None) -> tuple[str, str, list[tuple[str, str]]]:
    """Every series on the record. An integer position beats a fractional one. Names stay with their own index."""
    from keeper.names import usable_text
    from keeper.series_id import meta_series, parse_catalog_series_entries

    items = value if isinstance(value, list) else [value]
    pairs: list[tuple[str, str]] = []
    for item in items:
        if isinstance(item, str):
            pairs.extend(parse_catalog_series_entries(item))
            continue
        parsed_name, parsed_index = _one_series(item, client)
        parsed = parse_catalog_series_entries(parsed_name) if parsed_name else []
        if len(parsed) > 1 or (parsed and parsed[0][1]):
            pairs.extend(parsed)
        elif parsed_name or parsed_index:
            pairs.append(((parsed[0][0] if parsed else parsed_name), parsed_index or (parsed[0][1] if parsed else "")))
    if not pairs and len(items) > 1 and isinstance(items[1], str) and re.fullmatch(r"\d+(?:\.\d+)?", items[1].strip()):
        return "", items[1].strip(), []
    main = [pair for pair in pairs if pair[0] and not meta_series(pair[0])]
    listed = [pair for pair in pairs if pair[0] and meta_series(pair[0])]
    ordered = main + listed
    pool = main or ordered
    whole = [pair for pair in pool if re.fullmatch(r"\d+", pair[1] or "")]
    chosen = whole[0] if whole else (pool[0] if pool else ("", ""))
    name = next((pair[0] for pair in (whole or pool) if pair[0]), chosen[0])
    return usable_text(name), chosen[1].strip(), ordered


def _series_value(value, client: HttpOpenLibrary | None = None) -> tuple[str, str]:
    """Read a series name and position. A series record is fetched, never stringified."""
    name, index, _entries = _series_details(value, client)
    return name, index


def _one_series(item, client: HttpOpenLibrary | None) -> tuple[str, str]:
    if isinstance(item, str):
        return _parse_series_string(item)
    if not isinstance(item, dict):
        return "", ""
    position = str(item.get("position") or item.get("series_index") or "").strip()
    if position and not re.fullmatch(r"\d+(?:\.\d+)?", position):
        position = ""
    ref = item.get("series")
    key = ""
    if isinstance(ref, dict):
        key = str(ref.get("key") or "")
    elif isinstance(ref, str):
        key = ref
    if key:
        return _resolve_series_key(key, client), position
    named = item.get("name") or item.get("title") or ""
    if isinstance(named, str):
        parsed_name, parsed_index = _parse_series_string(named)
        return parsed_name, position or parsed_index
    return "", position


def _parse_series_string(value: str) -> tuple[str, str]:
    from keeper.names import usable_text
    from keeper.series_id import parse_catalog_series_entries

    text = _plain_quotes(value).strip()
    if not usable_text(text):
        return "", ""
    entries = parse_catalog_series_entries(text)
    if entries:
        return usable_text(entries[0][0]), entries[0][1]
    patterns = (
        r"^(?P<name>.+?),\s*book\s+(?P<index>\d+(?:\.\d+)?)\s*$",
        r"^(?P<name>.+?),\s*#\s*(?P<index>\d+(?:\.\d+)?)\s*$",
        r"^(?P<name>.+?)\s*;\s*(?P<index>\d+(?:\.\d+)?)\s*$",
        r"^(?P<name>.+?)\s+\(#\s*(?P<index>\d+(?:\.\d+)?)\)\s*$",
        r"^(?P<name>.+?),\s*(?P<index>\d+(?:\.\d+)?)\s*$",
        r"^(?P<name>.+?)\s+#\s*(?P<index>\d+(?:\.\d+)?)\s*$",
    )
    for pattern in patterns:
        match = re.match(pattern, text, flags=re.IGNORECASE)
        name = match.group("name").strip(" ,") if match else ""
        if match and usable_text(name):
            return usable_text(name), match.group("index")
    return usable_text(text), ""


def _edition_series(client: HttpOpenLibrary, work_key: str) -> tuple[str, str]:
    """search.json and the work often omit series. Editions carry the series name."""
    if not _WORK.fullmatch(work_key):
        return "", ""
    try:
        payload = client._get_json(f"https://{HOST}{work_key}/editions.json", {"limit": "8"})
    except Exception:
        return "", ""
    for entry in payload.get("entries") or []:
        if not isinstance(entry, dict):
            continue
        name, index = _series_value(entry.get("series"), None)
        if name:
            return name, index
    return "", ""


def _resolve_series_key(key: str, client: HttpOpenLibrary | None) -> str:
    from keeper.names import usable_text

    text = str(key or "").strip()
    if text and not text.startswith("/"):
        text = f"/series/{text}"
    if not _SERIES.fullmatch(text) or client is None:
        return ""
    cached = client._series_names.get(text)
    if cached is not None:
        return cached
    record = _record(client, text, _SERIES)
    name = ""
    if isinstance(record, dict):
        raw = record.get("name") or record.get("title") or ""
        name = usable_text(raw) if isinstance(raw, str) else ""
    client._series_names[text] = name
    return name


def _hit_from_cache(saved: dict) -> OpenLibraryHit | None:
    if not saved.get("found"):
        return None
    year = saved.get("year")
    return OpenLibraryHit(
        str(saved.get("title") or ""),
        str(saved.get("author") or ""),
        year if isinstance(year, int) else None,
        str(saved.get("series") or ""),
        str(saved.get("series_index") or ""),
        bool(saved.get("confident")),
        str(saved.get("matched_by") or ""),
        saved.get("cover_id") if isinstance(saved.get("cover_id"), int) else None,
    )


def _plain_quotes(value: str) -> str:
    return (
        (value or "")
        .replace("\u2019", "'")
        .replace("\u2018", "'")
        .replace("\u201c", '"')
        .replace("\u201d", '"')
    )


def _norm(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (value or "").casefold()).strip()
