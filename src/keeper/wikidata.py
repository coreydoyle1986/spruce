"""Series and publication year from Wikidata.

The Action API on www.wikidata.org is asked first. The query service is only
a fallback. A successful answer is cached under the Keeper data folder.
A timeout is not.
"""

import hashlib
import json
import re
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

import httpx

QUERY_URL = "https://query.wikidata.org/sparql"
ACTION_URL = "https://www.wikidata.org/w/api.php"
USER_AGENT = "Spruce/1.0.6 (private household library; +https://www.wikidata.org/wiki/Wikidata:Data_access)"
_QUERY_HOST = "query.wikidata.org"
_ACTION_HOST = "www.wikidata.org"
_SMALL = {"a", "an", "the", "of", "and", "or", "in", "on", "to", "for"}
_SUFFIXES = {"saga", "trilogy", "tetralogy", "duology", "series", "ser", "sequence"}
# Public Wikidata classes that are not books. A book is never filed into one of these.
_NON_BOOK = {
    "Q11424",  # film
    "Q24856",  # film series
    "Q202866",  # animated film
    "Q506240",  # television film
    "Q5398426",  # television series
    "Q1259759",  # miniseries
    "Q7889",  # video game
    "Q7058673",  # video game series
    "Q222910",  # soundtrack album
    "Q29652773",  # film soundtrack
}
_NON_BOOK_LABEL = re.compile(
    r"(?i)\b(?:film|movie|television|tv series|soundtrack|video game)\b"
)


def non_book_series(label: str) -> bool:
    """A series label that names a film, show, game, or soundtrack is not a book series."""
    return bool(_NON_BOOK_LABEL.search(label or ""))


def non_book_instances(ids) -> bool:
    return any(str(item) in _NON_BOOK for item in ids or ())


class WikidataUnreachable(Exception):
    """Wikidata did not answer. The message never includes a query from the user."""


@dataclass(frozen=True)
class WikidataHit:
    title: str
    author: str
    year: int | None
    series: str
    series_index: str
    confident: bool = False


class HttpWikidata:
    # query.wikidata.org currently answers 429 for every caller. One refusal
    # pauses this process so a scan does not ask again for every book.
    _quiet_until = 0.0

    last_failure = ""
    outage = None

    def __init__(self, http: httpx.Client | None = None, min_interval: float = 1.0, timeout: float = 8.0, retry_cap: float = 8.0):
        from keeper.outage import OutageBreaker

        self._http = http
        self._owns = http is None
        self.min_interval = min_interval
        self.timeout = timeout
        self.retry_cap = retry_cap
        self._last = 0.0
        if HttpWikidata.outage is None:
            HttpWikidata.outage = OutageBreaker()
        HttpWikidata.outage.reset()

    def close(self) -> None:
        if self._owns and self._http is not None:
            self._http.close()

    def lookup_many(self, pairs: list[tuple[str, str]]) -> tuple[dict, dict[str, WikidataHit | None]]:
        titles = []
        for title, _author in pairs:
            safe = _sparql_string(title)
            if safe and safe not in titles:
                titles.append(safe)
        if not titles:
            return {}, {}
        payload = self._query(query_many(titles))
        return payload, parse_batch(payload, pairs)

    def lookup(self, *, title: str = "", author: str = "") -> WikidataHit | None:
        if HttpWikidata.outage.stopped:
            raise WikidataUnreachable("Wikidata could not be reached")
        if not _sparql_string(title) or not _sparql_string(author):
            return None
        action_error = None
        try:
            hit = self._lookup_action(title, author)
        except WikidataUnreachable as exc:
            hit = None
            action_error = exc
        if hit is not None:
            return hit
        try:
            return self._lookup_sparql(title, author)
        except WikidataUnreachable:
            if action_error is not None:
                raise action_error
            return None

    def _lookup_sparql(self, title: str, author: str) -> WikidataHit | None:
        payload = self._query(_query(_sparql_string(title)))
        return _choose(payload, title, author)

    def _lookup_action(self, title: str, author: str) -> WikidataHit | None:
        found = self._action(
            {
                "action": "wbsearchentities",
                "search": title,
                "language": "en",
                "uselang": "en",
                "type": "item",
                "format": "json",
                "limit": "8",
            }
        )
        ids = []
        for item in found.get("search") or []:
            if isinstance(item, dict) and str(item.get("id") or "").startswith("Q"):
                ids.append(item["id"])
        if not ids:
            return None
        entities = self._action(
            {
                "action": "wbgetentities",
                "ids": "|".join(ids[:8]),
                "props": "labels|descriptions|claims",
                "languages": "en",
                "format": "json",
            }
        )
        books = entities.get("entities") or {}
        if not isinstance(books, dict):
            return None
        extra = []
        parsed = []
        for qid in ids:
            entity = books.get(qid)
            if not isinstance(entity, dict):
                continue
            row = _action_book(entity)
            if row is None:
                continue
            parsed.append(row)
            extra.extend(row["authors"])
            if row["series_id"]:
                extra.append(row["series_id"])
        labels = self._labels(extra)
        series_kinds = self._instances([row["series_id"] for row in parsed if row.get("series_id")])
        wanted = _fold(author)
        ranked = []
        for row in parsed:
            names = [labels.get(item, "") for item in row["authors"]]
            author_ok = any(_author_matches(author, name) for name in names if name)
            if not author_ok and wanted and wanted not in _fold(row["description"]):
                continue
            if not author_ok and not names and wanted not in _fold(row["description"]):
                continue
            from keeper.epub import derivative_catalog_title

            if derivative_catalog_title(str(row.get("title") or ""), title):
                continue
            description = row["description"].casefold()
            score = 0
            if row["series_id"]:
                score += 4
            if row["index"]:
                score += 2
            if "novel" in description:
                score += 2
            if "edition" in description or "audiobook" in description:
                score -= 3
            ranked.append((score, row, names))
        if not ranked:
            return None
        _score, row, names = max(ranked, key=lambda item: item[0])
        series = labels.get(row["series_id"], "") if row["series_id"] else ""
        if series and (non_book_series(series) or non_book_instances(series_kinds.get(row["series_id"], ()))):
            series = ""
            row = {**row, "index": ""}
        return WikidataHit(
            row["title"] or title,
            next((name for name in names if name), author),
            row["year"],
            folder_name(series) or series,
            row["index"],
            True,
        )

    def _instances(self, ids: list[str]) -> dict[str, list[str]]:
        unique = []
        for item in ids:
            if item and item not in unique:
                unique.append(item)
        if not unique:
            return {}
        payload = self._action(
            {
                "action": "wbgetentities",
                "ids": "|".join(unique[:40]),
                "props": "claims",
                "format": "json",
            }
        )
        found = {}
        for qid, entity in (payload.get("entities") or {}).items():
            if not isinstance(entity, dict):
                continue
            claims = entity.get("claims") or {}
            found[qid] = [
                _entity_id(row.get("mainsnak") or {})
                for row in claims.get("P31") or []
                if isinstance(row, dict)
            ]
        return found

    def _labels(self, ids: list[str]) -> dict[str, str]:
        unique = []
        for item in ids:
            if item and item not in unique:
                unique.append(item)
        if not unique:
            return {}
        payload = self._action(
            {
                "action": "wbgetentities",
                "ids": "|".join(unique[:40]),
                "props": "labels",
                "languages": "en",
                "format": "json",
            }
        )
        found = {}
        for qid, entity in (payload.get("entities") or {}).items():
            if isinstance(entity, dict):
                found[qid] = str(((entity.get("labels") or {}).get("en") or {}).get("value") or "")
        return found

    def _action(self, params: dict) -> dict:
        if HttpWikidata.outage.stopped:
            raise WikidataUnreachable("Wikidata could not be reached")
        _require_action_url(ACTION_URL)
        self._wait()
        client = self._http or httpx.Client(timeout=self.timeout)
        owns = self._http is None
        try:
            response = client.get(
                ACTION_URL,
                params=params,
                headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
                follow_redirects=False,
                timeout=self.timeout,
            )
        except httpx.TimeoutException as exc:
            HttpWikidata.last_failure = "timeout"
            HttpWikidata.outage.note(exc)
            raise WikidataUnreachable("Wikidata could not be reached") from exc
        except httpx.HTTPError as exc:
            HttpWikidata.last_failure = "connection error"
            HttpWikidata.outage.note(exc)
            raise WikidataUnreachable("Wikidata could not be reached") from exc
        finally:
            if owns:
                client.close()
        if response.status_code in {301, 302, 303, 307, 308}:
            location = response.headers.get("location") or ""
            host = (urlparse(location).hostname or "").lower()
            if host == "www.wikidata.org" and location.startswith("https://"):
                follow = httpx.Client(timeout=self.timeout)
                try:
                    response = follow.get(
                        location,
                        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
                        follow_redirects=False,
                        timeout=self.timeout,
                    )
                except httpx.TimeoutException as exc:
                    HttpWikidata.last_failure = "timeout"
                    HttpWikidata.outage.note(exc)
                    raise WikidataUnreachable("Wikidata could not be reached") from exc
                except httpx.HTTPError as exc:
                    HttpWikidata.last_failure = "connection error"
                    HttpWikidata.outage.note(exc)
                    raise WikidataUnreachable("Wikidata could not be reached") from exc
                finally:
                    follow.close()
        if response.status_code >= 400:
            HttpWikidata.last_failure = f"HTTP {response.status_code}"
        if response.status_code == 429:
            wait = _retry_after(response.headers.get("retry-after"), self.retry_cap)
            if wait > 0:
                time.sleep(wait)
                return self._action_once(params)
            raise WikidataUnreachable("Wikidata could not be reached")
        HttpWikidata.outage.success()
        return _read_json(response)

    def _action_once(self, params: dict) -> dict:
        client = self._http or httpx.Client(timeout=self.timeout)
        owns = self._http is None
        try:
            response = client.get(
                ACTION_URL,
                params=params,
                headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
                follow_redirects=False,
                timeout=self.timeout,
            )
        except httpx.HTTPError as exc:
            HttpWikidata.outage.note(exc)
            raise WikidataUnreachable("Wikidata could not be reached") from exc
        finally:
            if owns:
                client.close()
        if response.status_code == 429 or response.status_code >= 400:
            raise WikidataUnreachable("Wikidata could not be reached")
        HttpWikidata.outage.success()
        return _read_json(response)

    def _query(self, sparql: str, *, retry: bool = True) -> dict:
        if HttpWikidata.outage.stopped:
            raise WikidataUnreachable("Wikidata could not be reached")
        _require_query_url(QUERY_URL)
        if time.monotonic() < HttpWikidata._quiet_until:
            raise WikidataUnreachable("Wikidata could not be reached")
        self._wait()
        client = self._http or httpx.Client(timeout=self.timeout)
        owns = self._http is None
        try:
            response = client.get(
                QUERY_URL,
                params={"query": sparql},
                headers={"User-Agent": USER_AGENT, "Accept": "application/sparql-results+json"},
                follow_redirects=False,
                timeout=self.timeout,
            )
        except httpx.HTTPError as exc:
            HttpWikidata.outage.note(exc)
            raise WikidataUnreachable("Wikidata could not be reached") from exc
        finally:
            if owns:
                client.close()
        if response.status_code == 429:
            HttpWikidata._quiet_until = time.monotonic() + 60
            raise WikidataUnreachable("Wikidata could not be reached")
        if response.status_code in {301, 302, 303, 307, 308} or response.status_code >= 400:
            raise WikidataUnreachable("Wikidata could not be reached")
        if len(response.content) > 1_000_000:
            raise WikidataUnreachable("Wikidata could not be reached")
        try:
            payload = response.json()
        except json.JSONDecodeError as exc:
            raise WikidataUnreachable("Wikidata could not be reached") from exc
        if not isinstance(payload, dict):
            raise WikidataUnreachable("Wikidata could not be reached")
        HttpWikidata.outage.success()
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


class CachingWikidata:
    def __init__(self, data_dir: Path, inner: HttpWikidata, *, fresh: bool = False):
        self.data_dir = data_dir
        self.inner = inner
        self.fresh = fresh

    def close(self) -> None:
        self.inner.close()

    def lookup(self, *, title: str = "", author: str = "") -> WikidataHit | None:
        from keeper.series_id import clean_catalog_query

        raw_title, raw_author = title, author
        title, author, extras = clean_catalog_query(title, author)
        hit = self._cached_lookup(title, author, raw_title, raw_author)
        if hit is not None:
            return hit
        for extra in extras:
            hit = self._cached_lookup(extra, author)
            if hit is not None:
                return hit
        return None

    def _cached_lookup(self, title: str, author: str, raw_title: str = "", raw_author: str = "") -> WikidataHit | None:
        from keeper import __version__
        from keeper.catalog_cache import stamp, usable

        keys = [f"{_fold(title)}|{_fold(author)}"]
        raw_key = f"{_fold(raw_title)}|{_fold(raw_author)}"
        if raw_title and raw_key not in keys:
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
                if usable(saved, app_version=__version__):
                    return _hit_from_cache(saved)
        hit = self.inner.lookup(title=title, author=author)
        payload = stamp({"found": hit is not None}, app_version=__version__)
        if hit is not None:
            payload.update(
                {
                    "title": hit.title,
                    "author": hit.author,
                    "year": hit.year,
                    "series": hit.series,
                    "series_index": hit.series_index,
                    "confident": hit.confident,
                }
            )
        if hit is None and path.is_file():
            return None
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload), encoding="utf-8")
        return hit

    def _path(self, key: str) -> Path:
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
        return self.data_dir / "wikidata" / digest[:2] / f"{digest}.json"


def folder_name(label: str) -> str:
    """'Red Rising Saga' is the folder Red Rising. 'The Expanse' stays as it is."""
    words = [word for word in str(label or "").split() if word]
    while words and words[-1].casefold().strip(".,") in _SUFFIXES:
        words.pop()
    return " ".join(words)


def choose_title(*candidates: str) -> str:
    """Keep the casing that capitalises words. Title-case only when every source is lowercase."""
    from keeper.names import usable_text

    texts = []
    for candidate in candidates:
        text = usable_text(candidate or "")
        if text and text not in texts:
            texts.append(text)
    if not texts:
        return ""
    cased = [text for text in texts if _case_score(text) > 0]
    pool = cased or texts

    def prefixed(longer: str, shorter: str) -> bool:
        return _fold(longer).endswith(_fold(shorter)) and _fold(longer) != _fold(shorter)

    bare = [text for text in pool if any(prefixed(other, text) for other in pool)]
    if bare:
        pool = bare
    best = max(pool, key=lambda text: (_case_score(text), -len(text)))
    if _case_score(best) == 0:
        return _smart_title(best)
    return best


def _case_score(text: str) -> int:
    words = re.findall(r"[A-Za-z]+(?:'[A-Za-z]+)?", text)
    if not words or all(word.islower() for word in words):
        return 0
    return sum(1 for word in words if word[0].isupper())


def _smart_title(text: str) -> str:
    parts = text.split(" ")
    titled = []
    for index, word in enumerate(parts):
        match = re.match(r"^([^A-Za-z]*)([A-Za-z]+(?:'[A-Za-z]+)?)(.*)$", word)
        if not match:
            titled.append(word)
            continue
        prefix, core, suffix = match.groups()
        edge = index == 0 or index == len(parts) - 1
        if not edge and core.casefold() in _SMALL:
            core = core.lower()
        else:
            core = core[0].upper() + core[1:].lower()
        titled.append(prefix + core + suffix)
    return " ".join(titled)


def query_many(titles: list[str]) -> str:
    """One SPARQL query for several English titles. Titles must already be safe strings."""
    values = " ".join(f'"{title}"' for title in titles)
    return f"""
SELECT ?wanted ?work ?workLabel ?authorLabel ?seriesLabel ?seriesAlt ?ordinal ?date WHERE {{
  VALUES ?wanted {{ {values} }}
  {{
    ?work rdfs:label ?label .
    FILTER(LANG(?label) = "en" || LANG(?label) = "mul")
    FILTER(LCASE(STR(?label)) = LCASE(?wanted))
  }} UNION {{
    ?work skos:altLabel ?label .
    FILTER(LANG(?label) = "en")
    FILTER(LCASE(STR(?label)) = LCASE(?wanted))
  }}
  ?work wdt:P50 ?author .
  ?author rdfs:label ?authorLabel FILTER(LANG(?authorLabel) = "en") .
  OPTIONAL {{ ?work rdfs:label ?workLabel FILTER(LANG(?workLabel) = "en") }}
  OPTIONAL {{
    ?work p:P179 ?stmt .
    ?stmt ps:P179 ?series .
    OPTIONAL {{ ?stmt pq:P1545 ?ordinal }}
    OPTIONAL {{ ?series rdfs:label ?seriesLabel FILTER(LANG(?seriesLabel) = "en" || LANG(?seriesLabel) = "mul") }}
    OPTIONAL {{ ?series skos:altLabel ?seriesAlt FILTER(LANG(?seriesAlt) = "en") }}
  }}
  OPTIONAL {{ ?work wdt:P577 ?date }}
  OPTIONAL {{ ?work wdt:P31 ?workType }}
  OPTIONAL {{ ?series wdt:P31 ?seriesType }}
}}
LIMIT 400
"""


def parse_batch(payload: dict, pairs: list[tuple[str, str]]) -> dict[str, WikidataHit | None]:
    """Split a multi-title response back into one hit per title."""
    rows = payload.get("results", {}).get("bindings", [])
    grouped: dict[str, list] = {}
    if isinstance(rows, list):
        for row in rows:
            if isinstance(row, dict):
                grouped.setdefault(_fold(_cell(row, "wanted")), []).append(row)
    found = {}
    for title, author in pairs:
        subset = grouped.get(_fold(title), [])
        found[title] = _choose({"results": {"bindings": subset}}, title, author)
    return found


def _query(title: str) -> str:
    return f"""
SELECT ?work ?workLabel ?authorLabel ?seriesLabel ?seriesAlt ?ordinal ?date WHERE {{
  {{
    ?work rdfs:label "{title}"@en .
  }} UNION {{
    ?work skos:altLabel "{title}"@en .
  }}
  ?work wdt:P50 ?author .
  ?author rdfs:label ?authorLabel FILTER(LANG(?authorLabel) = "en") .
  OPTIONAL {{ ?work rdfs:label ?workLabel FILTER(LANG(?workLabel) = "en") }}
  OPTIONAL {{
    ?work p:P179 ?stmt .
    ?stmt ps:P179 ?series .
    OPTIONAL {{ ?stmt pq:P1545 ?ordinal }}
    OPTIONAL {{ ?series rdfs:label ?seriesLabel FILTER(LANG(?seriesLabel) = "en" || LANG(?seriesLabel) = "mul") }}
    OPTIONAL {{ ?series skos:altLabel ?seriesAlt FILTER(LANG(?seriesAlt) = "en") }}
  }}
  OPTIONAL {{ ?work wdt:P577 ?date }}
  OPTIONAL {{ ?work wdt:P31 ?workType }}
  OPTIONAL {{ ?series wdt:P31 ?seriesType }}
}}
LIMIT 80
"""


def _choose(payload: dict, title: str, author: str) -> WikidataHit | None:
    rows = payload.get("results", {}).get("bindings", [])
    if not isinstance(rows, list):
        return None
    works: dict[str, list[dict]] = {}
    blocked: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        work = _cell(row, "work")
        from keeper.epub import derivative_catalog_title

        if work and derivative_catalog_title(_cell(row, "workLabel") or "", title):
            continue
        work_type = _cell(row, "workType").rsplit("/", 1)[-1]
        if work and work_type in _NON_BOOK:
            blocked.add(work)
            continue
        if work:
            works.setdefault(work, []).append(row)
    for work in blocked:
        works.pop(work, None)
    if not works:
        return None
    from keeper.contributors import join_authors
    from keeper.epub import _close_author

    matching = {}
    for work, group in works.items():
        names = []
        for row in group:
            found_author = _cell(row, "authorLabel")
            if found_author and found_author not in names:
                names.append(found_author)
        if author and names and not _close_author(author, join_authors(names)):
            continue
        matching[work] = group
    if not matching:
        return None
    best_rows = max(matching.values(), key=lambda group: (_series_rank(group), _exact_title(group, title)))
    series, index = _main_series(best_rows)
    year = _earliest_year(best_rows)
    found_title = ""
    names = []
    for row in best_rows:
        found_title = found_title or _cell(row, "workLabel") or title
        found_author = _cell(row, "authorLabel")
        if found_author and found_author not in names:
            names.append(found_author)
    return WikidataHit(found_title or title, join_authors(names) or author, year, series, index, True)


def _main_series(rows: list[dict]) -> tuple[str, str]:
    candidates: list[tuple[str, str]] = []
    for row in rows:
        name = _cell(row, "seriesLabel") or _cell(row, "seriesAlt")
        if not name or re.fullmatch(r"Q\d+", name):
            continue
        series_type = _cell(row, "seriesType").rsplit("/", 1)[-1]
        if series_type in _NON_BOOK or non_book_series(name):
            continue
        ordinal = _cell(row, "ordinal")
        if ordinal and not re.fullmatch(r"\d+(?:\.\d+)?", ordinal):
            ordinal = ""
        pair = (name, ordinal)
        if pair not in candidates:
            candidates.append(pair)
    numbered = [item for item in candidates if item[1]]
    pool = numbered or candidates
    if not pool:
        return "", ""
    if numbered:
        highest = max(float(item[1]) for item in numbered)
        pool = [item for item in numbered if float(item[1]) == highest]
    plain = [item for item in pool if item[0].split()[-1].casefold().strip(".,") not in _SUFFIXES]
    if plain and len(plain) < len(pool):
        pool = plain
    name, ordinal = min(pool, key=lambda item: (len(folder_name(item[0]).split()), item[0].casefold()))
    return folder_name(name), ordinal


def _series_rank(rows: list[dict]) -> tuple[int, int]:
    series, ordinal = _main_series(rows)
    return (1 if series else 0, 1 if ordinal else 0)


def _exact_title(rows: list[dict], title: str) -> int:
    wanted = _fold(title)
    for row in rows:
        if _fold(_cell(row, "workLabel")) == wanted:
            return 1
    return 0


def _earliest_year(rows: list[dict]) -> int | None:
    years = []
    for row in rows:
        date = _cell(row, "date")
        match = re.match(r"(-?\d{4})", date)
        if match:
            year = int(match.group(1))
            if 1000 <= year <= 2100:
                years.append(year)
    return min(years) if years else None


def _author_matches(wanted: str, found: str) -> bool:
    wanted_tokens = [token for token in _fold(wanted).split() if len(token) > 1]
    found_tokens = set(_fold(found).split())
    if not wanted_tokens or not found_tokens:
        return False
    return all(token in found_tokens for token in wanted_tokens)


def _cell(row: dict, key: str) -> str:
    value = row.get(key, {})
    if isinstance(value, dict):
        return str(value.get("value") or "").strip()
    return ""


def _sparql_string(value: str) -> str:
    text = " ".join(str(value or "").split())
    if not text or any(char in text for char in '{}"\\[]'):
        return ""
    return text


def _fold(value: str) -> str:
    text = unicodedata.normalize("NFKD", value or "")
    text = "".join(char for char in text if not unicodedata.combining(char))
    return re.sub(r"[^a-z0-9]+", " ", text.casefold()).strip()


def _hit_from_cache(saved: dict) -> WikidataHit | None:
    if not saved.get("found"):
        return None
    year = saved.get("year")
    series = str(saved.get("series") or "")
    index = str(saved.get("series_index") or "")
    if non_book_series(series):
        series = ""
        index = ""
    return WikidataHit(
        str(saved.get("title") or ""),
        str(saved.get("author") or ""),
        year if isinstance(year, int) else None,
        series,
        index,
        bool(saved.get("confident")),
    )


def _require_query_url(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme != "https" or (parsed.hostname or "").lower() != _QUERY_HOST or parsed.path != "/sparql":
        raise WikidataUnreachable("Wikidata could not be reached")
    if parsed.port not in {None, 443}:
        raise WikidataUnreachable("Wikidata could not be reached")


def _require_action_url(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme != "https" or (parsed.hostname or "").lower() != _ACTION_HOST or parsed.path != "/w/api.php":
        raise WikidataUnreachable("Wikidata could not be reached")
    if parsed.port not in {None, 443}:
        raise WikidataUnreachable("Wikidata could not be reached")


def _retry_after(header, cap: float) -> float:
    try:
        wait = float(header or 2)
    except (TypeError, ValueError):
        wait = 2.0
    return max(0.0, min(wait, cap))


def _read_json(response) -> dict:
    if response.status_code in {301, 302, 303, 307, 308} or response.status_code >= 400:
        raise WikidataUnreachable("Wikidata could not be reached")
    if len(response.content) > 2_000_000:
        raise WikidataUnreachable("Wikidata could not be reached")
    try:
        payload = response.json()
    except json.JSONDecodeError as exc:
        raise WikidataUnreachable("Wikidata could not be reached") from exc
    if not isinstance(payload, dict):
        raise WikidataUnreachable("Wikidata could not be reached")
    return payload


def _entity_id(snak: dict) -> str:
    value = ((snak or {}).get("datavalue") or {}).get("value")
    if isinstance(value, dict):
        return str(value.get("id") or "")
    return ""


def _action_book(entity: dict) -> dict | None:
    claims = entity.get("claims") or {}
    if not isinstance(claims, dict):
        return None
    title = str(((entity.get("labels") or {}).get("en") or {}).get("value") or "")
    instances = [_entity_id(row.get("mainsnak") or {}) for row in claims.get("P31") or [] if isinstance(row, dict)]
    if non_book_instances(instances):
        return None
    authors = [_entity_id(row.get("mainsnak") or {}) for row in claims.get("P50") or [] if isinstance(row, dict)]
    series_id = ""
    index = ""
    for row in claims.get("P179") or []:
        if not isinstance(row, dict):
            continue
        series_id = _entity_id(row.get("mainsnak") or {}) or series_id
        ordinals = ((row.get("qualifiers") or {}).get("P1545") or [])
        if ordinals and isinstance(ordinals[0], dict):
            raw = str(((ordinals[0].get("datavalue") or {}).get("value") or "")).strip()
            if re.fullmatch(r"\d+(?:\.\d+)?", raw):
                index = raw
                series_id = _entity_id(row.get("mainsnak") or {}) or series_id
                break
    years = []
    for row in claims.get("P577") or []:
        if not isinstance(row, dict):
            continue
        stamp = str((((row.get("mainsnak") or {}).get("datavalue") or {}).get("value") or {}).get("time") or "")
        match = re.search(r"(\d{4})", stamp)
        if match:
            years.append(int(match.group(1)))
    year = min(years) if years else None
    description = str(((entity.get("descriptions") or {}).get("en") or {}).get("value") or "")
    return {
        "title": title,
        "authors": [item for item in authors if item],
        "series_id": series_id,
        "index": index,
        "year": year,
        "description": description,
        "instances": [item for item in instances if item],
    }
