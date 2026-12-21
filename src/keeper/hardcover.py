"""Series and year from Hardcover. Only api.hardcover.app is ever called.

The token is optional. Without one, lookup does nothing. A successful answer
is cached under the data folder. A timeout or a rate limit is not.
"""

import hashlib
import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

import httpx

HOST = "api.hardcover.app"
URL = "https://api.hardcover.app/v1/graphql"
USER_AGENT = "Spruce/1.0.5 (private household library; book series lookup)"
_TOKEN_NAME = "hardcover.token"


class HardcoverUnreachable(Exception):
    """Hardcover did not answer. The message never includes a token or a query."""


@dataclass(frozen=True)
class HardcoverHit:
    title: str
    author: str
    year: int | None
    series: str
    series_index: str
    confident: bool = False
    series_author: str = ""
    series_count: int | None = None
    cover_url: str = ""
    series_entries: tuple = ()


class HttpHardcover:
    """One GraphQL client. A 429 waits and tries again. It does not stop the scan."""

    _stopped = False
    _strikes = 0

    outage = None

    def __init__(self, token: str, http: httpx.Client | None = None, min_interval: float = 1.05, timeout: float = 8.0, retry_cap: float = 8.0):
        from keeper.outage import OutageBreaker

        self.token = token.strip()
        self._http = http
        self._owns = http is None
        self.min_interval = min_interval
        self._base_interval = min_interval
        self.timeout = timeout
        self.retry_cap = retry_cap
        self._last = 0.0
        if HttpHardcover.outage is None:
            HttpHardcover.outage = OutageBreaker()
        HttpHardcover.outage.reset()

    def close(self) -> None:
        if self._owns and self._http is not None:
            self._http.close()

    def test_connection(self) -> bool:
        """One small catalog query. The token never leaves this process."""
        if not self.token or HttpHardcover._stopped or HttpHardcover.outage.stopped:
            return False
        payload = self._graphql("query { search(query: \"a\", query_type: \"Book\", per_page: 1, page: 1) { ids } }")
        return isinstance(payload, dict) and "search" in (payload.get("data") or {})

    def lookup(self, *, title: str = "", author: str = "", _subtitle: bool = False) -> HardcoverHit | None:
        if not self.token or HttpHardcover._stopped or HttpHardcover.outage.stopped:
            return None
        from keeper.epub import _marketing_phrase

        if ":" in (title or ""):
            left, right = [part.strip() for part in title.split(":", 1)]
            if left and _marketing_phrase(right):
                title = left
        query = " ".join(part for part in (title, author) if part).strip()
        if not query:
            return None
        found = self._graphql(
            "query ($q: String!) { search(query: $q, query_type: \"Book\", per_page: 5, page: 1) { results } }",
            {"q": query},
        )
        ids = _candidate_ids((found.get("data") or {}).get("search") or {}, title, author)
        if not ids:
            hit = None
        else:
            detail = self._graphql(
                """
                query ($ids: [Int!]) {
                  books(where: {id: {_in: $ids}}, limit: 5) {
                    id
                    title
                    release_year
                    contributions { contribution author { name } }
                    image { url }
                    book_series {
                      position
                      featured
                      compilation
                      series { name books_count author { name } }
                    }
                  }
                }
                """,
                {"ids": ids[:5]},
            )
            hit = _best_book(((detail.get("data") or {}).get("books") or []), title, author)
        if hit is not None and hit.series:
            return hit
        if not _subtitle and ":" in (title or ""):
            subtitle = re.sub(r"(?i)\s+book\s+#?\s*\d.*$", "", title.split(":", 1)[1]).strip()
            if subtitle and subtitle.casefold() != title.casefold():
                second = self.lookup(title=subtitle, author=author, _subtitle=True)
                if second is not None and second.series:
                    return second
        if not _subtitle and author and title and (hit is None or not hit.series):
            second = self.lookup(title=title, author="", _subtitle=True)
            if second is not None and second.series and _author_ok(author, second.author):
                return second
        return hit

    def series_books(self, name: str) -> list[tuple[str, str, str]]:
        """Title, position, and series name for the canonical series of this name."""
        if not self.token or HttpHardcover._stopped or HttpHardcover.outage.stopped or not (name or "").strip():
            return []
        found = self._graphql(
            """
            query ($name: String!) {
              series(where: {name: {_ilike: $name}, books_count: {_gt: 0}}, limit: 5) {
                name
                canonical_id
                book_series(where: {compilation: {_eq: false}}, limit: 40, order_by: {position: asc}) {
                  position
                  book { title }
                }
              }
            }
            """,
            {"name": name.strip()},
        )
        rows = ((found.get("data") or {}).get("series") or [])
        if not rows:
            return []
        plain = [row for row in rows if not row.get("canonical_id")] or rows
        parent = plain[0]
        from keeper.series_id import canonical_series

        series_name = canonical_series(str(parent.get("name") or name)) or str(parent.get("name") or name)
        books = []
        for row in parent.get("book_series") or []:
            if not isinstance(row, dict) or not isinstance(row.get("position"), (int, float)):
                continue
            book = row.get("book") if isinstance(row.get("book"), dict) else {}
            title = str(book.get("title") or "")
            if title:
                books.append((title, _position(row["position"]), series_name))
        return books

    def author_books(self, author: str) -> list[tuple[str, str, str]]:
        """Every positioned book in this author's series. Titles stay as Hardcover wrote them."""
        if not self.token or HttpHardcover._stopped or HttpHardcover.outage.stopped or not (author or "").strip():
            return []
        found = self._graphql(
            """
            query ($name: String!) {
              authors(where: {name: {_ilike: $name}}, limit: 3) {
                name
                contributions(limit: 40) {
                  book {
                    title
                    book_series(where: {compilation: {_eq: false}}, limit: 4) {
                      position
                      series { name }
                    }
                  }
                }
              }
            }
            """,
            {"name": author.strip()},
        )
        rows = []
        for person in ((found.get("data") or {}).get("authors") or []):
            if not isinstance(person, dict):
                continue
            for contrib in person.get("contributions") or []:
                book = (contrib or {}).get("book") if isinstance(contrib, dict) else None
                if not isinstance(book, dict):
                    continue
                title = str(book.get("title") or "")
                for link in book.get("book_series") or []:
                    if not isinstance(link, dict) or not isinstance(link.get("position"), (int, float)):
                        continue
                    series = link.get("series") if isinstance(link.get("series"), dict) else {}
                    name = str(series.get("name") or "")
                    if title and name:
                        rows.append((title, _position(link["position"]), name))
        return rows

    def _graphql(self, query: str, variables: dict | None = None) -> dict:
        body = {"query": query}
        if variables:
            body["variables"] = variables
        from keeper.cancel import ScanCancelled, interruptible_sleep

        response = None
        for attempt in range(4):
            response = self._post(body)
            if response.status_code != 429:
                break
            self.min_interval = min(3.0, max(self.min_interval * 1.5, self.min_interval + 0.25))
            wait = min(3.0, _retry_after(response, self.retry_cap))
            try:
                interruptible_sleep(max(wait, 0.4 * (2**attempt)))
            except ScanCancelled:
                raise
        if response is not None and response.status_code == 200:
            self.min_interval = max(self._base_interval, self.min_interval * 0.5)
            if self.min_interval < self._base_interval * 1.25:
                self.min_interval = self._base_interval
        if response is None or response.status_code != 200:
            raise HardcoverUnreachable("Hardcover could not be reached")
        HttpHardcover._strikes = 0
        HttpHardcover.outage.success()
        try:
            payload = response.json()
        except json.JSONDecodeError as exc:
            raise HardcoverUnreachable("Hardcover could not be reached") from exc
        if not isinstance(payload, dict) or payload.get("errors"):
            raise HardcoverUnreachable("Hardcover could not be reached")
        return payload

    def _post(self, body: dict) -> httpx.Response:
        _require_url(URL)
        self._wait()
        headers = {
            "authorization": f"Bearer {self.token}",
            "content-type": "application/json",
            "user-agent": USER_AGENT,
        }
        client = self._http or httpx.Client(timeout=self.timeout)
        owns = self._http is None
        try:
            return client.post(URL, json=body, headers=headers, follow_redirects=False)
        except httpx.HTTPError as exc:
            HttpHardcover.outage.note(exc)
            raise HardcoverUnreachable("Hardcover could not be reached") from exc
        finally:
            if owns:
                client.close()

    def _wait(self) -> None:
        if self.min_interval <= 0:
            return
        now = time.monotonic()
        delay = self.min_interval - (now - self._last)
        if delay > 0:
            from keeper.cancel import interruptible_sleep

            interruptible_sleep(delay)
        self._last = time.monotonic()


class CachingHardcover:
    def __init__(self, data_dir: Path, inner: HttpHardcover, *, fresh: bool = False):
        self.data_dir = data_dir
        self.inner = inner
        self.fresh = fresh

    def close(self) -> None:
        self.inner.close()

    def test_connection(self) -> bool:
        return self.inner.test_connection()

    def series_books(self, name: str) -> list[tuple[str, str, str]]:
        return self.inner.series_books(name)

    def lookup(self, *, title: str = "", author: str = "") -> HardcoverHit | None:
        if not self.inner.token:
            return None
        from keeper import __version__
        from keeper.series_id import clean_catalog_query

        raw_title, raw_author = title, author
        title, author, extras = clean_catalog_query(title, author)
        hit = self._remember(title, author, __version__, raw_title, raw_author)
        if hit is not None:
            return hit
        for extra in extras:
            hit = self._remember(extra, author, __version__)
            if hit is not None:
                return hit
        return self._from_author_books(title, author)

    def _remember(self, title: str, author: str, app_version: str, raw_title: str = "", raw_author: str = "") -> HardcoverHit | None:
        from keeper.catalog_cache import stamp, usable

        keys = [f"title:{_norm(title)}|author:{_norm(author)}"]
        raw_key = f"title:{_norm(raw_title)}|author:{_norm(raw_author)}"
        if raw_key not in keys:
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
                if usable(saved, app_version=app_version, require_cover=True):
                    return _hit_from_cache(saved)
        try:
            hit = self.inner.lookup(title=title, author=author)
        except HardcoverUnreachable:
            raise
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
                    "series_author": hit.series_author,
                    "series_count": hit.series_count,
                    "cover_url": hit.cover_url,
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
        payload = stamp({"found": True, "rows": [list(item) for item in rows]}, app_version=__version__)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload), encoding="utf-8")
        return rows

    def _from_author_books(self, title: str, author: str) -> HardcoverHit | None:
        from keeper.openlibrary import titles_fit
        from keeper.proposals import same_title

        if not title or not author or not hasattr(self.inner, "author_books"):
            return None
        try:
            rows = self.author_books(author)
        except (HardcoverUnreachable, AttributeError):
            return None
        for book_title, index, series in rows:
            if same_title(title, book_title) or titles_fit(title, book_title):
                return HardcoverHit(book_title, author, None, series, index, True)
        return None

    def _path(self, key: str) -> Path:
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
        return self.data_dir / "hardcover" / digest[:2] / f"{digest}.json"


def _saved_token(data_dir: Path | None) -> str:
    candidates = []
    if data_dir is not None:
        candidates.append(Path(data_dir) / _TOKEN_NAME)
    doyle = os.environ.get("DOYLE_DATA_DIR", "").strip()
    if doyle:
        candidates.append(Path(doyle) / _TOKEN_NAME)
    seen = set()
    for path in candidates:
        key = str(path)
        if key in seen:
            continue
        seen.add(key)
        try:
            if path.is_file():
                text = path.read_text(encoding="utf-8").strip()
                if text:
                    return text
        except OSError:
            continue
    return ""


def read_token(data_dir: Path | None = None) -> str:
    """A token saved in Settings wins. The environment is only the fallback."""
    saved = _saved_token(data_dir)
    if saved:
        return saved
    return os.environ.get("HARDCOVER_API_TOKEN", "").strip()


def token_source(data_dir: Path | None = None) -> str:
    """'saved in Settings', 'from environment', or empty. Never the token."""
    if _saved_token(data_dir):
        return "saved in Settings"
    if os.environ.get("HARDCOVER_API_TOKEN", "").strip():
        return "from environment"
    return ""


def token_saved(data_dir: Path) -> bool:
    return bool(token_source(data_dir))


def save_token(data_dir: Path, token: str) -> None:
    text = token.strip()
    if not text or len(text) > 4000:
        raise ValueError("That token is empty.")
    path = Path(data_dir) / _TOKEN_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(handle, text.encode("utf-8"))
    finally:
        os.close(handle)
    os.chmod(path, 0o600)


def remove_token(data_dir: Path) -> None:
    path = Path(data_dir) / _TOKEN_NAME
    try:
        path.unlink()
    except FileNotFoundError:
        return


def _require_url(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme != "https" or (parsed.hostname or "").lower() != HOST:
        raise HardcoverUnreachable("Hardcover could not be reached")
    if parsed.port not in {None, 443} or parsed.path != "/v1/graphql":
        raise HardcoverUnreachable("Hardcover could not be reached")


def _retry_after(response: httpx.Response, cap: float) -> float:
    try:
        wait = float(response.headers.get("retry-after") or 1)
    except ValueError:
        wait = 1.0
    return min(max(wait, 0.0), cap)


def _candidate_ids(search: dict, title: str, author: str) -> list[int]:
    """Every search hit whose author fits. Series membership is read from each, not only the first."""
    found = []
    for doc in _documents(search.get("results") if isinstance(search, dict) else search):
        score = _title_score(title, str(doc.get("title") or ""))
        names = doc.get("author_names") or []
        if isinstance(names, str):
            names = [names]
        if author and names and not any(_author_ok(author, str(name)) for name in names):
            continue
        if score < 0.45 and ":" not in (title or ""):
            continue
        if doc.get("id"):
            found.append(int(doc["id"]))
    return found


def _best_book(books: list, title: str, author: str) -> HardcoverHit | None:
    best = None
    best_key = None
    for book in books:
        if not isinstance(book, dict):
            continue
        hit = _hit_from_book(book, title, author, min_score=0.45)
        if hit is None:
            continue
        from keeper.epub import derivative_catalog_title

        if derivative_catalog_title(hit.title or "", title):
            continue
        score = max(_title_score(title, hit.title), _subtitle_score(title, hit.title))
        if score < 0.84:
            continue
        key = (1 if hit.series else 0, score)
        if best_key is None or key > best_key:
            best = hit
            best_key = key
    return best


def _subtitle_score(wanted: str, found: str) -> float:
    scores = [_title_score(wanted, found)]
    for text, other in ((wanted, found), (found, wanted)):
        if ":" in text:
            scores.append(_title_score(text.split(":")[-1].strip(), other))
    return max(scores)


def _match_hit(search: dict, title: str, author: str) -> dict | None:
    best = None
    best_score = 0.0
    for doc in _documents(search.get("results")):
        score = _title_score(title, str(doc.get("title") or ""))
        names = doc.get("author_names") or []
        if isinstance(names, str):
            names = [names]
        author_ok = not author or any(_author_ok(author, str(name)) for name in names)
        if not author_ok or score < 0.84:
            continue
        if score > best_score:
            best = doc
            best_score = score
    return best


def _documents(results) -> list[dict]:
    if isinstance(results, str):
        try:
            results = json.loads(results)
        except json.JSONDecodeError:
            return []
    hits = results
    if isinstance(results, dict):
        hits = results.get("hits") or results.get("documents") or []
    if not isinstance(hits, list):
        return []
    docs = []
    for item in hits:
        if not isinstance(item, dict):
            continue
        doc = item.get("document") if isinstance(item.get("document"), dict) else item
        if isinstance(doc, dict):
            docs.append(doc)
    return docs


def _hit_from_book(book: dict, wanted_title: str, wanted_author: str, min_score: float = 0.84) -> HardcoverHit | None:
    title = str(book.get("title") or wanted_title)
    pairs = []
    for row in book.get("contributions") or []:
        if not isinstance(row, dict):
            continue
        person = row.get("author") if isinstance(row.get("author"), dict) else {}
        name = str(person.get("name") or "")
        if name:
            pairs.append((name, str(row.get("contribution") or "")))
    from keeper.contributors import contributor_authors, join_authors
    from keeper.epub import _close_author

    authors = contributor_authors(pairs)
    author = join_authors(authors) if authors else wanted_author
    if wanted_author and authors and not _close_author(wanted_author, author):
        return None
    from keeper.openlibrary import titles_fit

    if max(_title_score(wanted_title, title), _subtitle_score(wanted_title, title)) < min_score:
        return None
    if not titles_fit(wanted_title, title):
        return None
    rows = book.get("book_series") or []
    chosen = _specific_series(rows)
    entries = tuple(_series_entries(rows))
    series = ""
    index = ""
    series_author = ""
    series_count = None
    if chosen is not None:
        parent = chosen.get("series") if isinstance(chosen.get("series"), dict) else {}
        from keeper.series_id import canonical_series

        series = canonical_series(str(parent.get("name") or "")) or str(parent.get("name") or "")
        series_author = str((parent.get("author") or {}).get("name") or "") if isinstance(parent.get("author"), dict) else ""
        count = parent.get("books_count")
        series_count = count if isinstance(count, int) else None
        position = chosen.get("position")
        if isinstance(position, (int, float)):
            index = _position(position)
    year = book.get("release_year")
    year = year if isinstance(year, int) else None
    sure = bool(series and index)
    image = book.get("image") if isinstance(book.get("image"), dict) else {}
    cover_url = _cover_url(str(image.get("url") or ""))
    return HardcoverHit(title, author, year, series, index, sure, series_author, series_count, cover_url, entries)


def _series_entries(rows: list) -> list[tuple[str, str]]:
    """Every positioned series, main series before reading-order and universe lists."""
    positioned = []
    for row in rows:
        if not isinstance(row, dict) or row.get("compilation"):
            continue
        if not isinstance(row.get("position"), (int, float)):
            continue
        positioned.append(row)
    ordered = sorted(positioned, key=_series_rank)
    found: list[tuple[str, str]] = []
    for row in ordered:
        parent = row.get("series") if isinstance(row.get("series"), dict) else {}
        from keeper.series_id import canonical_series

        name = canonical_series(str(parent.get("name") or "")) or str(parent.get("name") or "")
        if name:
            found.append((name, _position(row["position"])))
    return found


def _specific_series(rows: list) -> dict | None:
    """The tightest series that has a position. A universe with more books loses."""
    positioned = []
    for row in rows:
        if not isinstance(row, dict) or row.get("compilation"):
            continue
        if not isinstance(row.get("position"), (int, float)):
            continue
        positioned.append(row)
    if not positioned:
        return None

    return min(positioned, key=_series_rank)


def _series_rank(row: dict) -> tuple:
    parent = row.get("series") if isinstance(row.get("series"), dict) else {}
    count = parent.get("books_count")
    breadth = count if isinstance(count, int) and count > 0 else 10_000
    name = str(parent.get("name") or "")
    position = row.get("position")
    fractional = 0 if isinstance(position, (int, float)) and float(position) == int(float(position)) else 1
    qualifier = 1 if _series_qualifier(name) else 0
    featured = 0 if row.get("featured") else 1
    return (qualifier, breadth, fractional, featured)


def _cover_url(url: str) -> str:
    parsed = urlparse(url or "")
    host = (parsed.hostname or "").lower()
    if parsed.scheme == "https" and host == "assets.hardcover.app" and parsed.port in {None, 443} and ".." not in parsed.path:
        return url
    return ""


def _series_qualifier(name: str) -> bool:
    from keeper.series_id import meta_series

    if meta_series(name):
        return True
    return bool(re.search(r"(?i)\balternate\s+split\b", name or ""))


def _position(value: float) -> str:
    from keeper.epub import clean_series_index

    text = f"{value:.4f}".rstrip("0").rstrip(".")
    return clean_series_index(text)


def _title_score(left: str, right: str) -> float:
    from keeper.openlibrary import _similar

    if _norm(left) == _norm(right) and _norm(left):
        return 1.0
    return _similar(left, right)


def _author_ok(wanted: str, found: str) -> bool:
    from keeper.openlibrary import _similar, _tokens_cover
    from keeper.series_id import normalize_author

    left = normalize_author(wanted) or wanted
    right = normalize_author(found) or found
    return _similar(left, right) >= 0.72 or _tokens_cover(left, right)


def _hit_from_cache(saved: dict) -> HardcoverHit | None:
    if not saved.get("found"):
        return None
    year = saved.get("year")
    count = saved.get("series_count")
    return HardcoverHit(
        str(saved.get("title") or ""),
        str(saved.get("author") or ""),
        year if isinstance(year, int) else None,
        str(saved.get("series") or ""),
        str(saved.get("series_index") or ""),
        bool(saved.get("confident")),
        str(saved.get("series_author") or ""),
        count if isinstance(count, int) else None,
        str(saved.get("cover_url") or ""),
    )


def _norm(value: str) -> str:
    import re

    return re.sub(r"[^a-z0-9]+", " ", (value or "").casefold()).strip()
