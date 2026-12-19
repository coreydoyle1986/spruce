"""Read-only per-field report. It looks up catalogs and changes no files."""

import json
from pathlib import Path

from keeper.fields import FieldVerdict, apply_field_verdicts


def run_self_check(settings) -> dict:
    """Judge Books, Movies, and TV with the catalogs this install already has."""
    from keeper.db import connect
    from keeper.proposals import _book_client, _hardcover_client, _wiki_client

    report = {
        "books": _empty("title", "author", "year", "series", "cover"),
        "movies": _empty("title", "year", "tmdb", "poster"),
        "tv": _empty("title", "year", "season", "episode", "episode_title"),
        "music": _empty("artist", "album", "title", "year"),
        "audiobooks": _empty("author", "title", "year"),
    }
    try:
        conn = connect(settings.database_path)
    except Exception:
        return report
    try:
        rows = conn.execute(
            "SELECT relative_path, media_type FROM files WHERE missing = 0 ORDER BY relative_path"
        ).fetchall()
    finally:
        conn.close()
    books = _book_client(settings)
    hardcover = _hardcover_client(settings)
    wiki = _wiki_client(settings)
    tmdb = _tmdb(settings)
    try:
        for row in rows:
            kind = str(row["media_type"] or "")
            path = str(row["relative_path"] or "")
            if kind == "book":
                _judge_book(settings, path, report["books"], books, hardcover, wiki)
            elif kind == "movie" and _in_library(path, {"movies", "movie"}):
                _judge_screen(settings, path, "movie", report["movies"], tmdb)
            elif kind == "tv" and _in_library(path, {"tv", "tv shows"}):
                _judge_screen(settings, path, "tv", report["tv"], tmdb)
            elif kind == "music":
                _judge_audio(settings, path, report["music"], kind="music")
            elif kind == "audiobook":
                _judge_audio(settings, path, report["audiobooks"], kind="audiobook")
    finally:
        for client in (books, hardcover, wiki, tmdb):
            close = getattr(client, "close", None)
            if close:
                close()
    return report


def report_text(report: dict) -> str:
    lines = ["Doyle self-check", "Read only. No files were renamed or deleted.", ""]
    for library in ("books", "movies", "tv", "music", "audiobooks"):
        block = report.get(library) or {}
        lines.append(library.upper())
        for name, counts in (block.get("fields") or {}).items():
            lines.append(
                f"  {name}: PASS {counts.get('PASS', 0)}, "
                f"Needs a look {counts.get('NEEDS LOOK', 0)}, "
                f"unverified {counts.get('unverified', 0)}"
            )
        lines.append("  Needs a look:")
        shown = 0
        for item in block.get("items") or []:
            reasons = [f"{field['name']}: {field['reason']}" for field in item.get("fields") or [] if field.get("verdict") == "NEEDS LOOK"]
            if not reasons:
                continue
            shown += 1
            lines.append(f"  - {item.get('path')}")
            for reason in reasons:
                lines.append(f"      {reason}")
        if not shown:
            lines.append("  - none")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _empty(*names: str) -> dict:
    return {
        "fields": {name: {"PASS": 0, "NEEDS LOOK": 0, "unverified": 0} for name in names},
        "items": [],
    }


def _add(block: dict, path: str, verdicts: list[FieldVerdict]) -> None:
    fields = []
    for item in verdicts:
        bucket = block["fields"].setdefault(item.name, {"PASS": 0, "NEEDS LOOK": 0, "unverified": 0})
        bucket[item.verdict] = bucket.get(item.verdict, 0) + 1
        fields.append({"name": item.name, "verdict": item.verdict, "value": item.value, "reason": item.reason})
    block["items"].append({"path": path, "fields": fields})


def _judge_book(settings, relative: str, block: dict, books, hardcover, wiki) -> None:
    from keeper.epub import BookMeta, apply_open_library, apply_wikidata, read_epub
    from keeper.identify import match_book
    from keeper.paths import resolve_under

    try:
        from keeper.media_path import resolve_media_path

        source = resolve_media_path(settings, relative)
        meta = read_epub(source) if source.is_file() else BookMeta(filename=Path(relative).name)
    except Exception:
        meta = BookMeta(filename=Path(relative).name)
    if books is not None and (meta.title or meta.author):
        try:
            apply_open_library(meta, books.lookup(title=meta.title, author=meta.author))
        except Exception:
            meta.notes.append("Open Library did not answer.")
    if hardcover is not None and (meta.title or meta.author):
        try:
            from keeper.epub import apply_hardcover

            apply_hardcover(meta, hardcover.lookup(title=meta.title, author=meta.author))
        except Exception:
            meta.notes.append("Hardcover did not answer.")
    if wiki is not None and (meta.title or meta.author):
        try:
            apply_wikidata(meta, wiki.lookup(title=meta.title, author=meta.author))
        except Exception:
            meta.wiki_failed = True
    try:
        match_book(meta, books, hardcover)
    except Exception:
        pass
    apply_field_verdicts(meta)
    _add(block, relative, list(getattr(meta, "field_verdicts", []) or []))


def _judge_audio(settings, relative: str, block: dict, *, kind: str) -> None:
    """Read embedded tags. A missing tag needs a look. Nothing is renamed."""
    from keeper.audio_plan import read_tags
    from keeper.paths import resolve_under

    try:
        from keeper.media_path import resolve_media_path

        source = resolve_media_path(settings, relative)
        tags = read_tags(source) if source.is_file() else {}
    except Exception:
        tags = {}
    if kind == "music":
        pairs = (("artist", tags.get("albumartist") or tags.get("artist") or ""), ("album", tags.get("album") or ""), ("title", tags.get("title") or ""), ("year", str(tags.get("year") or "")))
    else:
        pairs = (("author", tags.get("author") or tags.get("albumartist") or tags.get("artist") or ""), ("title", tags.get("album") or tags.get("title") or ""), ("year", str(tags.get("year") or "")))
    verdicts = []
    for name, value in pairs:
        if value:
            verdicts.append(FieldVerdict(name, value, "file", "PASS", "The file tag is filled in."))
        else:
            verdicts.append(FieldVerdict(name, "", "file", "NEEDS LOOK", "This tag is missing."))
    _add(block, relative, verdicts)


def _in_library(relative: str, roots: set[str]) -> bool:
    first = str(relative or "").replace("\\", "/").split("/", 1)[0].casefold()
    return first in roots


def _judge_screen(settings, relative: str, kind: str, block: dict, tmdb) -> None:
    from keeper.media_parse import parse_media_filename

    parsed = parse_media_filename(Path(relative).name)
    if parsed is None:
        names = ("title", "year", "tmdb", "poster") if kind == "movie" else ("title", "year", "season", "episode", "episode_title")
        _add(block, relative, [FieldVerdict(name, "", "file", "NEEDS LOOK", "the filename could not be read") for name in names])
        return
    match = None
    hinted: list[int] = []
    if tmdb is not None:
        try:
            if kind == "tv":
                from dataclasses import replace

                from keeper.proposals import _show_from_path, clean_show_query, years_in_label

                folder, folder_year, in_folder, country = _show_from_path(relative)
                hinted = years_in_label(folder if in_folder and folder else Path(relative).parent.name)
                if in_folder and folder:
                    show, year = folder, folder_year
                else:
                    show, year, country = clean_show_query(parsed.title)
                    hinted = years_in_label(parsed.title) or hinted
                if len(hinted) >= 2:
                    year = min(hinted)
                if show:
                    parsed = replace(parsed, title=show, year=year if isinstance(year, int) else parsed.year)
                from keeper.proposals import parent_season

                if parsed.season is None and parsed.episode is not None:
                    folder_season = parent_season(relative)
                    if folder_season is not None:
                        parsed = replace(parsed, season=folder_season, absolute=False)
                try:
                    match = tmdb.search_tv(parsed.title, parsed.year, country, parsed.season)
                except TypeError:
                    match = tmdb.search_tv(parsed.title, parsed.year, country)
            else:
                match = tmdb.search_movie(parsed.title, parsed.year)
        except Exception:
            match = None
    if kind == "movie":
        _add(block, relative, _movie_fields(parsed, match))
        return
    if (
        tmdb is not None
        and match is not None
        and parsed.absolute
        and parsed.season is None
        and parsed.episode is not None
    ):
        from dataclasses import replace

        from keeper.proposals import _place_absolute

        placed = _place_absolute(tmdb, int(match.tmdb_id), int(parsed.episode))
        if placed is not None:
            parsed = replace(parsed, season=placed[0], episode=placed[1], absolute=False)
    episodes = {}
    if tmdb is not None and match is not None and parsed.season is not None and hasattr(tmdb, "season_episodes"):
        try:
            episodes = tmdb.season_episodes(int(match.tmdb_id), int(parsed.season)) or {}
        except Exception:
            episodes = {}
    _add(block, relative, _tv_fields(parsed, match, episodes, hinted))


def _movie_fields(parsed, match) -> list[FieldVerdict]:
    file_title = parsed.title or ""
    file_year = parsed.year if isinstance(parsed.year, int) else None
    if match is None:
        return [
            FieldVerdict("title", file_title, "file", "NEEDS LOOK", "no catalog title"),
            FieldVerdict("year", str(file_year or ""), "file", "NEEDS LOOK", "no catalog year"),
            FieldVerdict("tmdb", "", "file", "NEEDS LOOK", "no TMDB id"),
            FieldVerdict("poster", "", "file", "unverified", "Kept, no official cover found"),
        ]
    from keeper.proposals import same_title

    title_ok = same_title(file_title, match.title or "") or (
        bool(match.original_title) and same_title(file_title, match.original_title)
    )
    year_ok = file_year is None or (isinstance(match.year, int) and abs(file_year - match.year) <= 1)
    poster = bool(getattr(match, "poster", ""))
    return [
        FieldVerdict("title", match.title or file_title, "TMDB" if title_ok else "file", "PASS" if title_ok else "NEEDS LOOK", "matches TMDB" if title_ok else f"catalog says {match.title}, file says {file_title}"),
        FieldVerdict("year", str(match.year or file_year or ""), "TMDB" if year_ok else "file", "PASS" if year_ok else "NEEDS LOOK", "matches TMDB" if year_ok else f"catalog says {match.year}, file says {file_year}"),
        FieldVerdict("tmdb", str(match.tmdb_id or ""), "TMDB", "PASS" if title_ok and year_ok else "NEEDS LOOK", "matches the title and year" if title_ok and year_ok else "the id is not confirmed"),
        FieldVerdict("poster", "TMDB" if poster else "", "TMDB" if poster else "file", "PASS" if poster else "unverified", "TMDB poster" if poster else "Kept, no official cover found"),
    ]


def _tv_fields(parsed, match, episodes: dict, hinted_years: list[int] | None = None) -> list[FieldVerdict]:
    from keeper.fields import resolve_episode

    from keeper.proposals import same_title, year_matches_premiere

    show_ok = match is not None and same_title(parsed.title, str(match.title or ""))
    year_ok = match is not None and year_matches_premiere(parsed.year, getattr(match, "year", None), hinted_years)
    season = parsed.season
    episode = parsed.episode
    problem = ""
    if isinstance(episode, int):
        episode, problem = resolve_episode(episode, "", {int(key): str(value) for key, value in (episodes or {}).items()})
    season_ok = isinstance(season, int) and (not episodes or True)
    episode_ok = isinstance(episode, int) and not problem and (not episodes or episode in {int(key) for key in episodes})
    return [
        FieldVerdict("title", (match.title if show_ok else parsed.title) or "", "TMDB" if show_ok else "file", "PASS" if show_ok else "NEEDS LOOK", "matches TMDB" if show_ok else "no catalog title"),
        FieldVerdict("year", str((match.year if match is not None else None) or parsed.year or ""), "TMDB" if year_ok else "file", "PASS" if year_ok else "NEEDS LOOK", "matches TMDB" if year_ok else "no catalog year"),
        FieldVerdict("season", str(season or ""), "filename", "PASS" if season_ok else "NEEDS LOOK", "in the filename" if season_ok else "no season number"),
        FieldVerdict("episode", str(episode or ""), "filename", "PASS" if episode_ok else "NEEDS LOOK", problem or ("in the filename" if episode_ok else "no episode number")),
        FieldVerdict("episode_title", "", "TMDB" if episodes else "file", "PASS" if episodes and episode_ok else "unverified", "catalog episode list" if episodes else "Kept, no catalog episode title"),
    ]


def _tmdb(settings):
    key = getattr(settings, "tmdb_api_key", None)
    if not key:
        return None
    from keeper.tmdb import HttpTmdbClient

    return HttpTmdbClient(key)


def dumps(report: dict) -> str:
    return json.dumps(report, indent=2)
