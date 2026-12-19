import json
import re
import sqlite3
import time
import unicodedata
from dataclasses import dataclass, replace

import httpx

from keeper.timeutil import utcnow


@dataclass(frozen=True)
class TmdbMatch:
    kind: str
    tmdb_id: int
    title: str
    year: int | None
    runtime: int | None = None
    poster: str = ""
    original_title: str = ""
    popularity: float = 0.0
    seasons: int | None = None
    vote_count: int = 0
    countries: tuple[str, ...] = ()


class TmdbAuthError(Exception):
    """TMDB rejected the credential. The message never includes the secret."""


class TmdbUnreachable(Exception):
    """TMDB did not answer. The message never includes the secret."""


def uses_bearer_token(value: str) -> bool:
    """A v4 Read Access Token is a JWT. A v3 API key is a short string."""
    text = (value or "").strip()
    if text.startswith("eyJ"):
        return True
    if text.count(".") >= 2:
        return True
    return len(text) > 40


class HttpTmdbClient:
    """TMDB lookup. A short API key goes in the query. A JWT goes in the Authorization header. Neither is logged."""

    def __init__(self, api_key: str, http: httpx.Client | None = None):
        self._api_key = api_key
        self._bearer = uses_bearer_token(api_key)
        self._http = http or httpx.Client(timeout=httpx.Timeout(8.0, connect=5.0))
        self._owns_client = http is None

    def close(self) -> None:
        if self._owns_client:
            self._http.close()

    def search_movie(self, title: str, year: int | None) -> TmdbMatch | None:
        params = {"query": title, "include_adult": "false"}
        if year:
            params["year"] = str(year)
            params["primary_release_year"] = str(year)
        response = self._get("https://api.themoviedb.org/3/search/movie", params)
        found = _many(response.json().get("results") or [], "movie", "title", "release_date")
        return _choose(found, year, query=title)

    def search_tv(
        self,
        name: str,
        year: int | None = None,
        country: str = "",
        season: int | None = None,
        folder_season: int | None = None,
        sibling_year: int | None = None,
    ) -> TmdbMatch | None:
        hint = folder_season if isinstance(folder_season, int) and folder_season > 0 else season
        chosen = self._search_tv_once(name, year, country, hint, sibling_year)
        if chosen is None and year:
            chosen = self._search_tv_once(name, None, country, hint, sibling_year)
        return chosen

    def _search_tv_once(
        self,
        name: str,
        year: int | None,
        country: str,
        season: int | None = None,
        sibling_year: int | None = None,
    ) -> TmdbMatch | None:
        params = {"query": name, "include_adult": "false"}
        if year:
            params["first_air_date_year"] = str(year)
        response = self._get("https://api.themoviedb.org/3/search/tv", params)
        found = _many(response.json().get("results") or [], "tv", "name", "first_air_date")
        code = {"UK": "GB", "USA": "US"}.get(country.upper(), country.upper())
        if code:
            local = [item for item in found if code in item.countries]
            if local:
                found = local
        if not isinstance(year, int):
            found = self._attach_season_counts(found, name)
        chosen = _choose(found, year, query=name, country=code, season=season, sibling_year=sibling_year)
        if chosen is not None:
            return chosen
        return self._match_alternate_title(name, found)

    def _match_alternate_title(self, name: str, found: list[TmdbMatch]) -> TmdbMatch | None:
        """One longer title, or one alternative title, can confirm a shorter folder name."""
        partial = [
            item
            for item in found
            if _query_is_title_prefix(name, item.title) or _query_is_title_prefix(name, item.original_title)
        ]
        if len(partial) == 1:
            return partial[0]
        if len(partial) > 1:
            return None
        hits = []
        for item in found[:3]:
            titles = self._alternative_titles(item.tmdb_id)
            if any(_names_equal(name, title) or _query_is_title_prefix(name, title) for title in titles):
                hits.append(item)
        return hits[0] if len(hits) == 1 else None

    def _alternative_titles(self, tmdb_id: int) -> list[str]:
        if int(tmdb_id) <= 0:
            return []
        try:
            response = self._get(f"https://api.themoviedb.org/3/tv/{int(tmdb_id)}/alternative_titles", {})
            payload = response.json()
        except (TmdbAuthError, TmdbUnreachable, httpx.HTTPError, ValueError, TypeError):
            return []
        found = []
        for item in payload.get("results") or []:
            if not isinstance(item, dict):
                continue
            title = " ".join(str(item.get("title") or "").split())
            if title:
                found.append(title)
        return found

    def _attach_season_counts(self, found: list[TmdbMatch], name: str) -> list[TmdbMatch]:
        """Search results omit number_of_seasons. A yearless tie needs the show record."""
        exact = [item for item in found if _names_match(name, item)]
        if len(exact) < 2:
            return found
        missing = [item for item in exact if not isinstance(item.seasons, int)][:4]
        if not missing:
            return found
        counts: dict[int, int] = {}
        for item in missing:
            count = self._season_count(item.tmdb_id)
            if isinstance(count, int):
                counts[item.tmdb_id] = count
        if not counts:
            return found
        return [replace(item, seasons=counts[item.tmdb_id]) if item.tmdb_id in counts else item for item in found]

    def _season_count(self, tmdb_id: int) -> int | None:
        response = self._get(f"https://api.themoviedb.org/3/tv/{int(tmdb_id)}", {})
        count = response.json().get("number_of_seasons")
        return count if isinstance(count, int) else None

    def season_episodes(self, tmdb_id: int, season: int) -> dict[int, str]:
        """Episode titles for one season. One request. The key is never logged."""
        if int(tmdb_id) <= 0 or int(season) < 0:
            return {}
        response = self._get(f"https://api.themoviedb.org/3/tv/{int(tmdb_id)}/season/{int(season)}", {})
        found: dict[int, str] = {}
        for item in response.json().get("episodes") or []:
            if not isinstance(item, dict):
                continue
            number = item.get("episode_number")
            name = " ".join(str(item.get("name") or "").split())
            if isinstance(number, int) and name:
                found[number] = name
        return found

    def search_list(self, kind: str, title: str, year: int | None = None) -> list[TmdbMatch]:
        """Up to eight matches for a manual pick. The key is never logged."""
        title = " ".join(str(title or "").split())
        if kind not in {"movie", "tv"} or not title or len(title) > 120:
            return []
        if kind == "movie":
            params = {"query": title, "include_adult": "false"}
            if year:
                params["year"] = str(year)
            response = self._get("https://api.themoviedb.org/3/search/movie", params)
            return _many(response.json().get("results") or [], "movie", "title", "release_date")[:8]
        params = {"query": title, "include_adult": "false"}
        if year:
            params["first_air_date_year"] = str(year)
        response = self._get("https://api.themoviedb.org/3/search/tv", params)
        return _many(response.json().get("results") or [], "tv", "name", "first_air_date")[:8]

    def _get(self, url: str, params: dict, *, retry: bool = True) -> httpx.Response:
        parsed = httpx.URL(url)
        if parsed.scheme != "https" or (parsed.host or "").lower() != "api.themoviedb.org":
            raise TmdbUnreachable("TMDB could not be reached")
        headers: dict[str, str] = {}
        if self._bearer:
            headers["Authorization"] = f"Bearer {self._api_key}"
        else:
            params = {**params, "api_key": self._api_key}
        response = None
        for attempt in range(4 if retry else 1):
            try:
                response = self._http.get(url, params=params, headers=headers, timeout=httpx.Timeout(8.0, connect=5.0))
            except httpx.HTTPError as exc:
                if attempt == 3 or not retry:
                    raise TmdbUnreachable("TMDB could not be reached") from exc
                from keeper.cancel import interruptible_sleep

                interruptible_sleep(0.4 * (2**attempt))
                continue
            if response.status_code not in {429, 500, 502, 503, 504} or not retry or attempt == 3:
                break
            try:
                wait = min(3.0, float(response.headers.get("retry-after") or 0))
            except ValueError:
                wait = 0.0
            from keeper.cancel import interruptible_sleep

            interruptible_sleep(max(wait, 0.4 * (2**attempt)))
        if response is None:
            raise TmdbUnreachable("TMDB could not be reached")
        if response.status_code == 401:
            raise TmdbAuthError(
                "TMDB rejected the key (401) — check you used the API Key or Read Access Token"
            )
        if response.status_code >= 400:
            raise TmdbUnreachable("TMDB could not be reached")
        return response


TMDB_CACHE_VERSION = "4"


class CachingTmdbClient:
    """Remember lookups and wait between network calls. A cache hit does not wait."""

    def __init__(self, inner, conn: sqlite3.Connection, household_id: str, library_id: str, min_interval: float = 0.0):
        self.inner = inner
        self.conn = conn
        # Named columns are convenient, but callers such as the live check
        # open a plain connection. Reads below use position so either works.
        if conn.row_factory is None:
            conn.row_factory = sqlite3.Row
        self.household_id = household_id
        self.library_id = library_id
        self.min_interval = min_interval
        self._last = 0.0

    def search_movie(self, title: str, year: int | None) -> TmdbMatch | None:
        return self._lookup(
            "movie",
            f"v{TMDB_CACHE_VERSION}|{title.casefold()}|{year or ''}",
            lambda: self.inner.search_movie(title, year),
            query=title,
        )

    def search_tv(
        self,
        name: str,
        year: int | None = None,
        country: str = "",
        season: int | None = None,
        folder_season: int | None = None,
        sibling_year: int | None = None,
    ) -> TmdbMatch | None:
        def _call():
            try:
                return self.inner.search_tv(name, year, country, season, folder_season, sibling_year)
            except TypeError:
                try:
                    return self.inner.search_tv(name, year, country, season)
                except TypeError:
                    try:
                        return self.inner.search_tv(name, year, country)
                    except TypeError:
                        return self.inner.search_tv(name, year)

        return self._lookup(
            "tv",
            f"v{TMDB_CACHE_VERSION}|{name.casefold()}|{year or ''}|{country}|{season or ''}|{folder_season or ''}|{sibling_year or ''}",
            _call,
            query=name,
        )

    def search_list(self, kind: str, title: str, year: int | None = None) -> list[TmdbMatch]:
        return self.inner.search_list(kind, title, year)

    def season_episodes(self, tmdb_id: int, season: int) -> dict[int, str]:
        """One cached request per show and season. A hit does not wait or call TMDB again."""
        key = f"v{TMDB_CACHE_VERSION}|{int(tmdb_id)}|{int(season)}"
        row = self.conn.execute(
            """
            SELECT payload_json FROM tmdb_cache
            WHERE library_id = ? AND kind = ? AND query_key = ?
            """,
            (self.library_id, "tv-season", key),
        ).fetchone()
        if row is not None:
            return _episode_map(_payload(row))
        self._wait()
        if not hasattr(self.inner, "season_episodes"):
            found: dict[int, str] = {}
        else:
            found = self.inner.season_episodes(int(tmdb_id), int(season)) or {}
        payload = json.dumps({str(number): title for number, title in found.items()})
        self.conn.execute(
            """
            INSERT INTO tmdb_cache (
                household_id, library_id, kind, query_key, payload_json, fetched_at
            ) VALUES (?, ?, 'tv-season', ?, ?, ?)
            ON CONFLICT(library_id, kind, query_key) DO UPDATE SET
                payload_json = excluded.payload_json,
                fetched_at = excluded.fetched_at
            """,
            (self.household_id, self.library_id, key, payload, utcnow()),
        )
        self._last = time.monotonic()
        return {int(number): title for number, title in found.items()}

    def _lookup(self, kind: str, key: str, fetch, query: str = ""):
        row = self.conn.execute(
            """
            SELECT payload_json FROM tmdb_cache
            WHERE library_id = ? AND kind = ? AND query_key = ?
            """,
            (self.library_id, kind, key),
        ).fetchone()
        if row is not None:
            cached = _from_json(_payload(row))
            if _cache_ok(query, cached):
                return cached
        self._wait()
        match = fetch()
        self.conn.execute(
            """
            INSERT INTO tmdb_cache (
                household_id, library_id, kind, query_key, payload_json, fetched_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(library_id, kind, query_key) DO UPDATE SET
                payload_json = excluded.payload_json,
                fetched_at = excluded.fetched_at
            """,
            (self.household_id, self.library_id, kind, key, _to_json(match), utcnow()),
        )
        return match

    def _wait(self) -> None:
        if self.min_interval <= 0:
            return
        elapsed = time.monotonic() - self._last
        if elapsed < self.min_interval:
            from keeper.cancel import interruptible_sleep

            interruptible_sleep(self.min_interval - elapsed)
        self._last = time.monotonic()


class FakeTmdbClient:
    def __init__(self, movies: dict | None = None, shows: dict | None = None):
        self.movies = movies or {}
        self.shows = shows or {}

    def search_movie(self, title: str, year: int | None) -> TmdbMatch | None:
        return self.movies.get((title.casefold(), year)) or self.movies.get((title.casefold(), None))

    def search_tv(self, name: str, year: int | None = None) -> TmdbMatch | None:
        return self.shows.get(name.casefold())

    def season_episodes(self, tmdb_id: int, season: int) -> dict[int, str]:
        return {}


def _episode_map(payload: str) -> dict[int, str]:
    try:
        data = json.loads(payload or "{}")
    except json.JSONDecodeError:
        return {}
    if not isinstance(data, dict):
        return {}
    found: dict[int, str] = {}
    for key, value in data.items():
        try:
            number = int(key)
        except (TypeError, ValueError):
            continue
        name = " ".join(str(value or "").split())
        if name:
            found[number] = name
    return found


def _payload(row) -> str:
    """Read the cached JSON whether the row is a tuple or a sqlite3.Row."""
    try:
        return row["payload_json"]
    except (KeyError, IndexError, TypeError):
        return row[0]


def _pick(results: list, kind: str, title_key: str, date_key: str, year: int | None) -> TmdbMatch | None:
    if not results:
        return None
    chosen = None
    if year is not None:
        for item in results:
            date = str(item.get(date_key) or "")
            if date.startswith(str(year)):
                chosen = item
                break
    if chosen is None:
        chosen = results[0]
    title = str(chosen.get(title_key) or "").strip()
    if not title:
        return None
    date = str(chosen.get(date_key) or "")
    found_year = int(date[:4]) if len(date) >= 4 and date[:4].isdigit() else None
    try:
        tmdb_id = int(chosen["id"])
    except (KeyError, TypeError, ValueError):
        return None
    raw_runtime = chosen.get("runtime")
    runtime = raw_runtime if isinstance(raw_runtime, int) else None
    original = str(chosen.get("original_title") or chosen.get("original_name") or "").strip()
    try:
        popularity = float(chosen.get("popularity") or 0)
    except (TypeError, ValueError):
        popularity = 0.0
    return TmdbMatch(
        kind=kind,
        tmdb_id=tmdb_id,
        title=title,
        year=found_year,
        runtime=runtime,
        poster=_poster(chosen),
        original_title=original,
        popularity=popularity,
        seasons=chosen.get("number_of_seasons") if isinstance(chosen.get("number_of_seasons"), int) else None,
        vote_count=int(chosen.get("vote_count") or 0) if str(chosen.get("vote_count") or "0").isdigit() else 0,
        countries=tuple(str(code) for code in (chosen.get("origin_country") or []) if str(code)),
    )


def _poster(item: dict) -> str:
    path = str(item.get("poster_path") or "")
    if path.startswith("/") and ".." not in path and len(path) <= 200:
        return path
    return ""


def _many(results: list, kind: str, title_key: str, date_key: str) -> list[TmdbMatch]:
    found = []
    for item in results:
        if not isinstance(item, dict):
            continue
        match = _pick([item], kind, title_key, date_key, None)
        if match is not None:
            found.append(match)
    return found


def _title_tokens(title: str) -> tuple[str, ...]:
    """Words in order. Repeats stay, so Bang Bang is not Bang."""
    text = unicodedata.normalize("NFKD", str(title or ""))
    text = "".join(char for char in text if not unicodedata.combining(char))
    text = re.sub(r"[^a-z0-9]+", " ", text.casefold())
    return tuple(text.split())


def _year_near(left: int | None, right: int | None) -> bool:
    if not isinstance(left, int) or not isinstance(right, int):
        return True
    return abs(left - right) <= 1


def _names_equal(left: str, right: str) -> bool:
    from keeper.proposals import same_title

    return bool(left and right) and same_title(left, right)


def _query_is_title_prefix(query: str, title: str) -> bool:
    """The folder name is the start of a longer show title, such as a subtitle edition."""
    left = _title_tokens(query)
    right = _title_tokens(title)
    if len(left) < 2 or len(right) <= len(left):
        return False
    return right[: len(left)] == left


def _names_match(query: str, match: TmdbMatch) -> bool:
    """The filename words equal the TMDB title or its original title. Repeats count."""
    from keeper.proposals import same_title

    if same_title(query, match.title):
        return True
    return bool(match.original_title) and same_title(query, match.original_title)


def _cache_ok(query: str, match: TmdbMatch | None) -> bool:
    """A stored hit is usable only when it still passes the strict title check."""
    if not query:
        return True
    if match is None:
        return True
    return _names_match(query, match)


def _main_feature(items: list[TmdbMatch]) -> TmdbMatch | None:
    """One same-year title wins when it is a feature and the rest have almost no votes."""
    ranked = sorted(items, key=lambda item: (item.vote_count, item.popularity), reverse=True)
    top = ranked[0]
    if top.vote_count < 25:
        return None
    for item in ranked[1:]:
        if item.vote_count and item.vote_count * 8 >= top.vote_count:
            return None
        if item.vote_count >= 10 and item.popularity * 5 >= top.popularity:
            return None
    return top


def _has_season(match: TmdbMatch, season: int) -> bool:
    return isinstance(match.seasons, int) and match.seasons >= season


def _only_show_with_season(items: list[TmdbMatch], season: int | None) -> TmdbMatch | None:
    """A yearless remake tie breaks when only one of the shows has this season."""
    if not isinstance(season, int) or season < 1 or len(items) < 2:
        return None
    able = [item for item in items if _has_season(item, season)]
    return able[0] if len(able) == 1 else None


def _choose(
    found: list[TmdbMatch],
    year: int | None,
    query: str = "",
    country: str = "",
    season: int | None = None,
    sibling_year: int | None = None,
) -> TmdbMatch | None:
    if not found:
        return None
    if query:
        exact = [item for item in found if _names_match(query, item) and _year_near(year, item.year)]
        if country:
            local = [item for item in exact if country in item.countries]
            if local:
                exact = local
        if not exact:
            return None
        if not isinstance(year, int):
            if len(exact) == 1:
                return exact[0]
            picked = _only_show_with_season(exact, season)
            if picked is not None:
                return picked
            if isinstance(sibling_year, int):
                dated = [
                    item
                    for item in exact
                    if isinstance(item.year, int) and abs(item.year - sibling_year) <= 1
                ]
                if len(dated) == 1:
                    return dated[0]
            return None
        same = [item for item in exact if item.year == year]
        if len(same) == 1:
            return same[0]
        if len(same) > 1:
            return _main_feature(same)
        near = [item for item in exact if isinstance(item.year, int) and abs(item.year - year) == 1]
        return near[0] if len(near) == 1 else None
    if year is not None:
        for item in found:
            if item.year == year:
                return item
    return found[0]


def poster_url(path: str) -> str:
    """w185 poster. Only image.tmdb.org, and only as an image URL."""
    if not path.startswith("/") or ".." in path or len(path) > 200:
        return ""
    return f"https://image.tmdb.org/t/p/w185{path}"


def _to_json(match: TmdbMatch | None) -> str:
    if match is None:
        return "null"
    return json.dumps(
        {
            "kind": match.kind,
            "tmdb_id": match.tmdb_id,
            "title": match.title,
            "year": match.year,
            "runtime": match.runtime,
            "poster": match.poster,
            "original_title": match.original_title,
            "popularity": match.popularity,
            "seasons": match.seasons,
            "vote_count": match.vote_count,
            "countries": list(match.countries),
        }
    )


def _from_json(payload: str) -> TmdbMatch | None:
    if payload == "null":
        return None
    data = json.loads(payload)
    if not data:
        return None
    runtime = data.get("runtime")
    poster = data.get("poster") if isinstance(data.get("poster"), str) else ""
    original = data.get("original_title") if isinstance(data.get("original_title"), str) else ""
    try:
        popularity = float(data.get("popularity") or 0)
    except (TypeError, ValueError):
        popularity = 0.0
    return TmdbMatch(
        data["kind"],
        int(data["tmdb_id"]),
        data["title"],
        data.get("year"),
        runtime if isinstance(runtime, int) else None,
        poster if poster.startswith("/") else "",
        original,
        popularity,
        data.get("seasons") if isinstance(data.get("seasons"), int) else None,
        int(data.get("vote_count") or 0),
        tuple(str(code) for code in (data.get("countries") or []) if str(code)),
    )
