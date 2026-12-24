"""Spruce web app: cleanup, duplicates, history, and settings."""

import json
import os
import re
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from dataclasses import replace

from keeper.auth import tokens_equal
from keeper.backup import backup_database, prove_restore, read_backup_status, run_backup_cycle
from keeper.db import connect as keeper_connect
from keeper.errors import ConfigError, KeeperError
from keeper.hardcover import read_token, remove_token, save_token, token_source
from keeper.libraries import libraries_for
from keeper.migrate import migrate
from keeper.progress import percent_complete, scan_meter
from keeper.queries import latest_scan
from keeper.runner import ScanRunner
from keeper.scan import ensure_instance, mark_interrupted_scans, reconcile_scans
from spruce import __version__
from spruce.config import Settings, load_settings
from spruce.nav import cleanup_url, dupes_target, safe_next
from spruce.store import (
    clear_login_failures,
    create_session,
    create_user,
    delete_session,
    get_setting,
    login_allowed,
    open_store,
    put_setting,
    read_signed_session,
    record_login_failure,
    session_row,
    sign_session,
    user_by_name,
    user_count,
    verify_password,
)

WEB = Path(__file__).resolve().parent / "web"
TEMPLATES = Jinja2Templates(directory=str(WEB / "templates"))
PAGE_SIZE = 40
KIND_LABELS = {
    "movie": "Movies",
    "tv": "TV Shows",
    "book": "Books",
    "music": "Music",
    "audiobook": "Audiobooks",
    "photo": "Photos",
}
KIND_LIBRARY = {
    "movie": "movies",
    "tv": "tv",
    "book": "books",
    "music": "music",
    "audiobook": "audiobooks",
    "photo": "photos",
}
DISPLAY_PREFIX = {
    "movies": "Movies",
    "movie": "Movies",
    "tv": "TV Shows",
    "tv shows": "TV Shows",
    "books": "Books",
    "book": "Books",
    "music": "Music",
    "audiobooks": "Audiobooks",
    "audiobook": "Audiobooks",
    "photos": "Photos",
    "photo": "Photos",
}
LIBRARY_KIND = {value: key for key, value in KIND_LIBRARY.items()}
STAGE_LABELS = {
    "listing": "Indexing files",
    "hashing": "Indexing files",
    "names": "Matching catalog",
    "rescan": "Matching catalog",
    "duplicates": "Checking duplicates",
    "done": "Finished",
}
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "X-Robots-Tag": "noindex, nofollow",
    "Content-Security-Policy": (
        "default-src 'self'; img-src 'self' data:; style-src 'self'; "
        "script-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'self'"
    ),
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
}
ID_RE = re.compile(r"^[A-Za-z0-9-]{8,80}$")
USER_RE = re.compile(r"^[A-Za-z0-9._-]{2,40}$")


def filesize(value: int) -> str:
    size = float(value or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{int(size)} B" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{int(value)} B"


def local_time(value: str, zone_name: str = "UTC") -> str:
    if not value:
        return ""
    try:
        moment = datetime.strptime(value.replace("Z", ""), "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return value
    try:
        zone = ZoneInfo(zone_name)
    except ZoneInfoNotFoundError:
        zone = timezone.utc
    return moment.astimezone(zone).strftime("%Y-%m-%d %H:%M %Z")


TEMPLATES.env.filters["filesize"] = filesize
TEMPLATES.env.autoescape = True


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or load_settings()

    app = FastAPI(title="Spruce", version=__version__)
    app.state.settings = settings
    app.state.keeper = settings.keeper
    app.state.scanner = ScanRunner()
    app.state.busy = set()
    boot = keeper_connect(settings.keeper.database_path)
    try:
        migrate(boot)
        ids = ensure_instance(boot, settings.keeper)
        mark_interrupted_scans(boot, ids["library_id"])
        from keeper.proposals import drop_photos_video_plans

        drop_photos_video_plans(boot)
        boot.commit()
    finally:
        boot.close()

    def store():
        return open_store(settings.database_path)

    def keeper_db():
        conn = keeper_connect(app.state.keeper.database_path)
        migrate(conn)
        ensure_instance(conn, app.state.keeper)
        return conn

    def current_user(request: Request, conn: sqlite3.Connection):
        session_id = read_signed_session(settings.session_secret, request.cookies.get("spruce_session"))
        return session_row(conn, session_id)

    def render(request: Request, name: str, context: dict, status: int = 200):
        payload = {
            "request": request,
            "version": __version__,
            "theme": request.cookies.get("spruce_theme", "light"),
            **context,
        }
        return TEMPLATES.TemplateResponse(request, name, payload, status_code=status)

    def require_user(request: Request, conn: sqlite3.Connection):
        row = current_user(request, conn)
        if row is None:
            return None, RedirectResponse("/login", status_code=303)
        return row, None

    def check_csrf(row, form) -> bool:
        return row is not None and tokens_equal(str(form.get("csrf") or ""), row["csrf_token"])

    @app.middleware("http")
    async def secure(request: Request, call_next):
        response = await call_next(request)
        for key, value in SECURITY_HEADERS.items():
            response.headers.setdefault(key, value)
        response.headers.setdefault("Cache-Control", "no-store")
        return response

    @app.get("/health")
    def health():
        return {"status": "ok", "version": __version__, "name": "spruce"}

    @app.get("/favicon.svg")
    def favicon():
        return Response((WEB / "static" / "favicon.svg").read_text(encoding="utf-8"), media_type="image/svg+xml")

    @app.get("/theme/{mode}")
    def theme(mode: str, request: Request):
        chosen = mode if mode in {"light", "dark"} else "light"
        target = safe_next(request.query_params.get("next", ""), "/cleanup")
        response = RedirectResponse(target, status_code=303)
        response.set_cookie("spruce_theme", chosen, max_age=60 * 60 * 24 * 365, samesite="lax", httponly=False)
        return response

    @app.get("/setup", response_class=HTMLResponse)
    def setup_page(request: Request):
        conn = store()
        try:
            if user_count(conn):
                return RedirectResponse("/login", status_code=303)
            csrf = _login_csrf(request)
            response = render(request, "setup.html", {"csrf": csrf, "error": request.query_params.get("error", "")})
            response.set_cookie("spruce_login_csrf", csrf, httponly=True, samesite="lax")
            return response
        finally:
            conn.close()

    @app.post("/setup")
    async def setup_save(request: Request):
        form = await request.form()
        conn = store()
        try:
            if user_count(conn):
                return RedirectResponse("/login", status_code=303)
            if not tokens_equal(str(form.get("csrf") or ""), request.cookies.get("spruce_login_csrf") or ""):
                return RedirectResponse("/setup?error=Reload+the+page+and+try+again.", status_code=303)
            username = str(form.get("username") or "").strip()
            password = str(form.get("password") or "")
            if not USER_RE.fullmatch(username) or len(password) < 10:
                return RedirectResponse("/setup?error=Use+a+short+username+and+a+password+of+at+least+10+characters.", status_code=303)
            user_id = create_user(conn, username, password)
            session_id, _csrf = create_session(conn, user_id)
        finally:
            conn.close()
        response = RedirectResponse("/settings", status_code=303)
        _set_session(response, settings, session_id)
        return response

    @app.get("/login", response_class=HTMLResponse)
    def login_page(request: Request):
        conn = store()
        try:
            if user_count(conn) == 0:
                return RedirectResponse("/setup", status_code=303)
            if current_user(request, conn) is not None:
                return RedirectResponse("/cleanup", status_code=303)
            csrf = _login_csrf(request)
            response = render(request, "login.html", {"csrf": csrf, "error": request.query_params.get("error", "")})
            response.set_cookie("spruce_login_csrf", csrf, httponly=True, samesite="lax")
            return response
        finally:
            conn.close()

    @app.post("/login")
    async def login_save(request: Request):
        form = await request.form()
        conn = store()
        try:
            key = request.client.host if request.client else "local"
            if not login_allowed(conn, key):
                return RedirectResponse("/login?error=Too+many+attempts.+Wait+a+minute.", status_code=303)
            if not tokens_equal(str(form.get("csrf") or ""), request.cookies.get("spruce_login_csrf") or ""):
                return RedirectResponse("/login?error=Reload+the+page+and+try+again.", status_code=303)
            username = str(form.get("username") or "").strip()
            password = str(form.get("password") or "")
            user = user_by_name(conn, username)
            if user is None or not verify_password(user["password_hash"], password):
                record_login_failure(conn, key)
                return RedirectResponse("/login?error=That+username+or+password+was+not+accepted.", status_code=303)
            clear_login_failures(conn, key)
            session_id, _csrf = create_session(conn, user["id"])
        finally:
            conn.close()
        response = RedirectResponse("/cleanup", status_code=303)
        _set_session(response, settings, session_id)
        return response

    @app.post("/logout")
    async def logout(request: Request):
        form = await request.form()
        conn = store()
        try:
            row = current_user(request, conn)
            if row is not None and check_csrf(row, form):
                delete_session(conn, row["id"])
        finally:
            conn.close()
        response = RedirectResponse("/login", status_code=303)
        response.delete_cookie("spruce_session")
        return response

    @app.get("/", response_class=HTMLResponse)
    @app.get("/cleanup", response_class=HTMLResponse)
    def cleanup_page(request: Request):
        return _cleanup(request)

    @app.get("/rename")
    @app.get("/fix")
    def cleanup_alias(request: Request):
        query = request.url.query
        return RedirectResponse("/cleanup" + (f"?{query}" if query else ""), status_code=303)

    @app.post("/cleanup/scan")
    @app.post("/library/scan")
    async def cleanup_scan(request: Request):
        form = await request.form()
        return _start_scan(request, form, tool="")

    @app.post("/cleanup/fix")
    @app.post("/library/fix")
    async def cleanup_fix(request: Request):
        form = await request.form()
        conn = store()
        kconn = keeper_db()
        try:
            row, denied = require_user(request, conn)
            if denied:
                return denied
            if not check_csrf(row, form):
                return HTMLResponse("The page had gone stale. Reload it and try again.", status_code=403)
            kind = _kind(form.get("kind") or request.query_params.get("kind") or "movie")
            look = _look(form.get("look") or "")
            if _job_running(kconn) or app.state.scanner.running():
                return RedirectResponse(cleanup_url(kind, look, error="A job is already running."), status_code=303)
            from keeper.apply_batch import create_batch, start_batch
            from keeper.proposals import collect_fix_ids, library_fix_summary

            ids = ensure_instance(kconn, app.state.keeper)
            library_fix_summary(kconn, ids["library_id"], kind, 0, app.state.keeper)
            duplicate_paths = set()
            applied_dupes = 0
            from keeper.timeutil import utcnow

            for card in _duplicate_cards(kconn, kind, app.state.keeper):
                for path in card.get("paths") or []:
                    duplicate_paths.add(path)
                duplicate_paths.add(card.get("incoming_path") or "")
                duplicate_paths.add(card.get("existing_path") or "")
                label = str(card.get("match_label") or "")
                if "Exact" not in label or not card.get("ready"):
                    continue
                keep = str(card.get("keep_id") or "")
                drops = [str(item) for item in (card.get("drop_ids") or []) if item and item != keep]
                if not drops:
                    drop = str(card.get("file_id") or "")
                    if drop and drop != keep:
                        drops = [drop]
                for drop in drops:
                    if not drop or not keep or drop == keep:
                        continue
                    try:
                        _trash_photo_or_file(kconn, drop, keep, row["username"])
                    except KeeperError:
                        continue
                    kconn.execute(
                        "UPDATE proposals SET status = 'applied', applied_at = ? WHERE file_id = ? AND status IN ('pending', 'approved')",
                        (utcnow(), drop),
                    )
                    applied_dupes += 1
            if applied_dupes:
                kconn.commit()
            ready_ids = set()
            for item in _cleanup_cards(kconn, kind, "ready"):
                if not item.get("ready"):
                    continue
                reason = str(item.get("reason") or "")
                path = item.get("path") or ""
                if reason.startswith("Quarantine:") or path not in duplicate_paths or reason.startswith("Exact copy"):
                    ready_ids.add(item["id"])
            rows = []
            for proposal_id in ready_ids:
                chosen = kconn.execute(
                    """
                    SELECT p.id, p.reason, p.confidence, p.status
                    FROM proposals p JOIN files f ON f.id = p.file_id
                    WHERE p.id = ? AND p.status IN ('pending', 'approved') AND f.missing = 0
                    """,
                    (proposal_id,),
                ).fetchone()
                if chosen is not None:
                    rows.append(chosen)
            targets = collect_fix_ids(rows)
            if not targets:
                if applied_dupes:
                    return RedirectResponse(cleanup_url(kind, look, notice="Sprucing up ready items."), status_code=303)
                return RedirectResponse(cleanup_url(kind, look, notice="Nothing ready to fix."), status_code=303)
            batch_id = create_batch(kconn, row["username"], targets, label=f"Applying renames")
            start_batch(app.state.keeper, batch_id)
            return RedirectResponse(cleanup_url(kind, look, notice="Sprucing up ready items."), status_code=303)
        finally:
            kconn.close()
            conn.close()

    @app.get("/dupes")
    @app.get("/dupe")
    def dupes_page(request: Request):
        kind = request.query_params.get("kind", "")
        extra = {}
        for key in ("notice", "error", "page", "look"):
            value = request.query_params.get(key, "")
            if value:
                extra[key] = value
        return RedirectResponse(dupes_target(kind, **extra), status_code=303)

    @app.post("/dupes/scan")
    async def dupes_scan(request: Request):
        form = await request.form()
        return _start_scan(request, form, tool="dupe")

    @app.post("/dupes/resolve")
    async def dupes_resolve(request: Request):
        form = await request.form()
        conn = store()
        kconn = keeper_db()
        try:
            row, denied = require_user(request, conn)
            if denied:
                return denied
            if not check_csrf(row, form):
                return HTMLResponse("The page had gone stale. Reload it and try again.", status_code=403)
            kind = str(form.get("kind") or "")
            action = str(form.get("action") or "")
            proposal_id = str(form.get("proposal_id") or "")
            file_id = str(form.get("file_id") or "")
            keep_id = str(form.get("keep_id") or "")
            drop_ids = [str(item) for item in form.getlist("drop_id") if ID_RE.fullmatch(str(item))]
            try:
                if proposal_id and ID_RE.fullmatch(proposal_id) and not drop_ids:
                    from keeper.plex_apply import trash_leftover_copy

                    keep = {"existing": "existing", "incoming": "incoming", "trash": "trash"}.get(action, "")
                    trash_leftover_copy(app.state.keeper, kconn, proposal_id, row["username"], keep=keep)
                elif drop_ids and keep_id and ID_RE.fullmatch(keep_id) and action in {"keep-group", "trash", "existing", "incoming"}:
                    for drop_id in drop_ids:
                        if drop_id == keep_id:
                            continue
                        _trash_photo_or_file(kconn, drop_id, keep_id, row["username"])
                elif file_id and ID_RE.fullmatch(file_id) and keep_id and ID_RE.fullmatch(keep_id) and action in {"trash", "existing", "incoming"}:
                    drop_id, held_id = (file_id, keep_id) if action != "incoming" else (keep_id, file_id)
                    _trash_photo_or_file(kconn, drop_id, held_id, row["username"])
                else:
                    raise KeeperError("Choose which copy to keep.")
                notice = "The duplicate was moved to trash."
                error = ""
            except KeeperError as exc:
                notice = ""
                error = str(exc)
            return RedirectResponse(dupes_target(kind, notice=notice, error=error), status_code=303)
        finally:
            kconn.close()
            conn.close()

    @app.get("/history", response_class=HTMLResponse)
    def history_page(request: Request):
        conn = store()
        kconn = keeper_db()
        try:
            row, denied = require_user(request, conn)
            if denied:
                return denied
            entries = _history(kconn, settings.timezone)
            page, pages, window = _page(entries, request.query_params.get("page"))
            window = [
                {**item, "from_path": display_library_path(item.get("from_path") or ""), "to_path": display_library_path(item.get("to_path") or "")}
                for item in window
            ]
            return render(
                request,
                "history.html",
                {
                    "user": row,
                    "csrf": row["csrf_token"],
                    "section": "history",
                    "entries": window,
                    "page": page,
                    "pages": pages,
                    "total": len(entries),
                    "notice": request.query_params.get("notice", ""),
                    "error": request.query_params.get("error", ""),
                    "progress": _progress(kconn),
                },
            )
        finally:
            kconn.close()
            conn.close()

    @app.post("/history/undo")
    async def history_undo(request: Request):
        form = await request.form()
        conn = store()
        kconn = keeper_db()
        try:
            row, denied = require_user(request, conn)
            if denied:
                return denied
            if not check_csrf(row, form):
                return HTMLResponse("The page had gone stale. Reload it and try again.", status_code=403)
            from keeper.plex_apply import undo_proposal

            ids = [item for item in form.getlist("proposal_id") if ID_RE.fullmatch(str(item))]
            undone = 0
            error = ""
            for proposal_id in ids:
                try:
                    undone += undo_proposal(app.state.keeper, kconn, proposal_id, row["username"])
                except KeeperError as exc:
                    error = str(exc)
            notice = f"Undid {undone}." if undone else ""
            if not undone and not error:
                error = "Nothing was undone."
            query = []
            if notice:
                query.append("notice=" + quote(notice))
            if error:
                query.append("error=" + quote(error))
            return RedirectResponse("/history" + (("?" + "&".join(query)) if query else ""), status_code=303)
        finally:
            kconn.close()
            conn.close()

    @app.get("/settings", response_class=HTMLResponse)
    def settings_page(request: Request):
        conn = store()
        kconn = keeper_db()
        try:
            row, denied = require_user(request, conn)
            if denied:
                return denied
            libraries = []
            saved = _read_libraries(app.state.keeper)
            configured = {item.key: item for item in libraries_for(app.state.keeper) if item.key}
            for key, label in (
                ("movies", "Movies"),
                ("tv", "TV Shows"),
                ("books", "Books"),
                ("music", "Music"),
                ("audiobooks", "Audiobooks"),
                ("photos", "Photos"),
            ):
                item = saved.get(key) or {}
                path = str(item.get("path") or "")
                if not path and not settings.desktop:
                    live = configured.get(key)
                    if live is not None and live.enabled:
                        path = str(live.root)
                libraries.append(
                    {
                        "key": key,
                        "name": label,
                        "path": path,
                        "writable": bool(item.get("writable")),
                    }
                )
            tmdb_set = bool(get_setting(conn, "tmdb_api_key") or settings.keeper.tmdb_api_key)
            hardcover_set = bool(read_token(app.state.keeper.data_dir) or token_source(app.state.keeper.data_dir))
            backup = read_backup_status(app.state.keeper.data_dir)
            from keeper.preferences import SUBTITLE_CHOICES, read_preferences

            prefs = read_preferences(app.state.keeper.data_dir)
            return render(
                request,
                "settings.html",
                {
                    "user": row,
                    "csrf": row["csrf_token"],
                    "section": "settings",
                    "libraries": libraries,
                    "tmdb_set": tmdb_set,
                    "hardcover_set": hardcover_set,
                    "hardcover_label": "Hardcover connected" if hardcover_set else "Hardcover is not connected",
                    "backup": backup,
                    "notice": request.query_params.get("notice", ""),
                    "error": request.query_params.get("error", ""),
                    "progress": _progress(kconn),
                    "desktop": settings.desktop,
                    "path_example": _path_example("movies"),
                    "path_examples": {key: _path_example(key) for key in ("movies", "tv", "books", "music", "audiobooks", "photos")},
                    "subtitle_choices": SUBTITLE_CHOICES,
                    "subtitle_language": prefs["subtitle_language"],
                },
            )
        finally:
            kconn.close()
            conn.close()

    @app.post("/settings/libraries")
    async def settings_libraries(request: Request):
        form = await request.form()
        conn = store()
        try:
            row, denied = require_user(request, conn)
            if denied:
                return denied
            if not check_csrf(row, form):
                return HTMLResponse("The page had gone stale. Reload it and try again.", status_code=403)
            saved = {}
            for key in ("movies", "tv", "books", "music", "audiobooks", "photos"):
                path = str(form.get(f"path_{key}") or "").strip()
                writable = str(form.get(f"writable_{key}") or "") == "1"
                if path:
                    checked = _safe_library_path(
                        path,
                        None if settings.desktop else app.state.keeper.library_root,
                        data_dir=settings.data_dir if settings.desktop else None,
                    )
                    if checked is None:
                        return RedirectResponse("/settings?error=That+folder+path+is+not+allowed.", status_code=303)
                    saved[key] = {"path": str(checked), "host": str(checked), "writable": writable}
            _write_libraries(app.state.keeper, saved)
            return RedirectResponse("/settings?notice=Library+folders+saved.", status_code=303)
        finally:
            conn.close()

    @app.post("/settings/subtitles")
    async def settings_subtitles(request: Request):
        form = await request.form()
        conn = store()
        try:
            row, denied = require_user(request, conn)
            if denied:
                return denied
            if not check_csrf(row, form):
                return HTMLResponse("The page had gone stale. Reload it and try again.", status_code=403)
            from keeper.preferences import write_preferences

            write_preferences(app.state.keeper.data_dir, {"subtitle_language": str(form.get("subtitle_language") or "en")})
            return RedirectResponse("/settings?notice=Subtitle+language+saved.", status_code=303)
        finally:
            conn.close()

    @app.post("/settings/keys")
    async def settings_keys(request: Request):
        form = await request.form()
        conn = store()
        try:
            row, denied = require_user(request, conn)
            if denied:
                return denied
            if not check_csrf(row, form):
                return HTMLResponse("The page had gone stale. Reload it and try again.", status_code=403)
            tmdb = str(form.get("tmdb_api_key") or "").strip()
            hardcover = str(form.get("hardcover_token") or "").strip()
            if tmdb:
                put_setting(conn, "tmdb_api_key", tmdb)
                os.environ["TMDB_API_KEY"] = tmdb
            if hardcover:
                save_token(app.state.keeper.data_dir, hardcover)
            if str(form.get("remove_hardcover") or "") == "1":
                remove_token(app.state.keeper.data_dir)
            if tmdb:
                app.state.keeper = replace(app.state.keeper, tmdb_api_key=tmdb)
            return RedirectResponse("/settings?notice=Catalog+keys+saved.", status_code=303)
        finally:
            conn.close()

    @app.post("/settings/rescan")
    async def settings_rescan(request: Request):
        form = await request.form()
        form = dict(form)
        form["fresh"] = "1"
        form["next"] = "/settings"
        return _start_scan(request, form, tool="", fresh=True)

    @app.post("/settings/empty-folders")
    async def settings_empty(request: Request):
        form = await request.form()
        conn = store()
        kconn = keeper_db()
        try:
            row, denied = require_user(request, conn)
            if denied:
                return denied
            if not check_csrf(row, form):
                return HTMLResponse("The page had gone stale. Reload it and try again.", status_code=403)
            from keeper.empty_folders import empty_libraries, find_empty_folders, trash_empty_folders

            found = []
            for library in empty_libraries(app.state.keeper, ""):
                prefix = f"{library.key}/" if library.key else ""
                for item in find_empty_folders(library.root, kind=library.kind):
                    found.append({**item, "path": prefix + item["relative"]})
            moved = 0
            if found:
                moved, _undo = trash_empty_folders(app.state.keeper, kconn, row["username"], [item["path"] for item in found], found)
            return RedirectResponse(f"/settings?notice=Moved+{moved}+empty+folders+to+trash.", status_code=303)
        except KeeperError as exc:
            return RedirectResponse("/settings?error=" + quote(str(exc)), status_code=303)
        finally:
            kconn.close()
            conn.close()

    @app.post("/settings/backup")
    @app.post("/library/backup")
    async def settings_backup(request: Request):
        form = await request.form()
        conn = store()
        try:
            row, denied = require_user(request, conn)
            if denied:
                return denied
            if not check_csrf(row, form):
                return HTMLResponse("The page had gone stale. Reload it and try again.", status_code=403)
            status = run_backup_cycle(app.state.keeper.database_path, app.state.keeper.data_dir / "backups")
            if not status.get("last_restore_ok"):
                return RedirectResponse("/settings?error=The+backup+failed+its+integrity+check.", status_code=303)
            return RedirectResponse("/settings?notice=Backup+saved+and+integrity+checked.", status_code=303)
        finally:
            conn.close()

    @app.post("/settings/restore")
    async def settings_restore(request: Request):
        form = await request.form()
        conn = store()
        try:
            row, denied = require_user(request, conn)
            if denied:
                return denied
            if not check_csrf(row, form):
                return HTMLResponse("The page had gone stale. Reload it and try again.", status_code=403)
            name = str(form.get("backup_name") or "").strip()
            if not re.fullmatch(r"keeper-[A-Za-z0-9.-]+\.sqlite3", name):
                return RedirectResponse("/settings?error=Choose+a+backup+file.", status_code=303)
            source = (app.state.keeper.data_dir / "backups" / name).resolve()
            root = (app.state.keeper.data_dir / "backups").resolve()
            if not source.is_file() or not source.is_relative_to(root):
                return RedirectResponse("/settings?error=That+backup+is+not+available.", status_code=303)
            if not prove_restore(source):
                return RedirectResponse("/settings?error=That+backup+failed+its+integrity+check.", status_code=303)
            backup_database(source, app.state.keeper.database_path)
            return RedirectResponse("/settings?notice=Database+restored.", status_code=303)
        finally:
            conn.close()

    @app.get("/progress")
    @app.get("/library/scan/status")
    def progress(request: Request):
        conn = store()
        kconn = keeper_db()
        try:
            row, denied = require_user(request, conn)
            if denied:
                return JSONResponse({"error": "Sign in."}, status_code=401)
            response = JSONResponse(_progress(kconn))
            _refresh_session(response, settings, request)
            return response
        finally:
            kconn.close()
            conn.close()

    @app.post("/progress/cancel")
    @app.post("/library/job/cancel")
    @app.post("/library/scan/cancel")
    async def progress_cancel(request: Request):
        form = await request.form()
        conn = store()
        kconn = keeper_db()
        try:
            row, denied = require_user(request, conn)
            if denied:
                return denied
            if not check_csrf(row, form):
                return HTMLResponse("The page had gone stale. Reload it and try again.", status_code=403)
            app.state.scanner.request_cancel()
            if not app.state.scanner.running():
                ids = ensure_instance(kconn, app.state.keeper)
                mark_interrupted_scans(kconn, ids["library_id"])
            from keeper.apply_batch import active_job, cancel_job

            job = active_job(kconn)
            if job is not None:
                cancel_job(kconn, job["id"])
            return RedirectResponse(safe_next(str(form.get("next") or ""), "/cleanup"), status_code=303)
        finally:
            kconn.close()
            conn.close()

    def _cleanup(request: Request):
        conn = store()
        kconn = keeper_db()
        try:
            row, denied = require_user(request, conn)
            if denied:
                return denied
            kind = _kind(request.query_params.get("kind") or "movie")
            look = _look(request.query_params.get("look") or "")
            all_cards = _cleanup_cards(kconn, kind, "")
            duplicates = _duplicate_cards(kconn, kind, app.state.keeper)
            lookalikes = _lookalike_groups(kconn, app.state.keeper) if kind == "photo" else []
            all_items = _library_items(all_cards, duplicates, "")
            ready = sum(1 for item in all_items if item.get("section") == "Ready to spruce")
            review = sum(1 for item in all_items if item.get("section") == "Needs review")
            duplicates_n = sum(1 for item in all_items if item.get("section") == "Duplicates")
            counts = {
                "all": ready + review + duplicates_n + len(lookalikes),
                "ready": ready,
                "review": review + len(lookalikes),
                "duplicates": duplicates_n,
            }
            items = _library_items(all_cards, duplicates, look)
            waiting = counts["all"]
            page, pages, window = _page(items, request.query_params.get("page"))
            window = [_display_item(item) for item in window]
            lookalikes = [_display_lookalike(item) for item in lookalikes]
            library = _library_for_kind(app.state.keeper, kind)
            photos = next((item for item in libraries_for(app.state.keeper) if item.kind == "photo"), None)
            return render(
                request,
                "cleanup.html",
                {
                    "user": row,
                    "csrf": row["csrf_token"],
                    "section": "cleanup",
                    "kind": kind,
                    "look": look,
                    "library_scope": KIND_LIBRARY.get(kind, "") or "",
                    "kinds": KIND_LABELS,
                    "items": window,
                    "ready": ready,
                    "counts": counts,
                    "tab_counts": _tab_counts(kconn, app.state.keeper),
                    "lookalikes": lookalikes,
                    "photos_deletes": bool(photos and photos.dedupe_trash),
                    "page": page,
                    "pages": pages,
                    "total": len(items),
                    "writable": bool(library and library.writable),
                    "configured": bool(library and library.enabled),
                    "notice": _banner_notice(kconn, request.query_params.get("notice", ""), kind),
                    "last_scan": _last_scan_line(kconn, kind, waiting),
                    "error": _banner_error(kconn, request.query_params.get("error", "")),
                    "progress": _progress(kconn),
                    "cleanup_url": cleanup_url,
                },
            )
        finally:
            kconn.close()
            conn.close()

    def _latest_scan_error(kconn) -> str:
        ids = ensure_instance(kconn, app.state.keeper)
        scan = latest_scan(kconn, ids["library_id"])
        if scan is None or scan["status"] != "failed":
            return ""
        return str(scan["error"] or "The scan stopped with a problem.")

    def _banner_notice(kconn, notice: str, kind: str = "") -> str:
        if notice != "Scan started.":
            return notice
        if _latest_scan_error(kconn):
            return ""
        if app.state.scanner.running():
            return notice
        ids = ensure_instance(kconn, app.state.keeper)
        scan = latest_scan(kconn, ids["library_id"])
        if scan is None or scan["status"] != "completed":
            return notice
        return _scan_finished_notice(kconn, kind or "movie", scan, app.state.keeper)

    def _banner_error(kconn, error: str) -> str:
        return error or _latest_scan_error(kconn)

    def _dupes_scope_error(scope: str) -> str:
        libraries = [item for item in libraries_for(app.state.keeper) if item.enabled]
        if scope:
            named = [item for item in libraries if item.key]
            if not named:
                return ""
            match = next((item for item in named if item.key == scope), None)
            if match is None or not match.root.is_dir():
                return "That folder is not inside the library."
            return ""
        if not any(item.root.is_dir() for item in libraries):
            return "No folder is hooked up for this scan."
        return ""

    def _start_scan(request: Request, form, tool: str, fresh: bool = False):
        conn = store()
        kconn = keeper_db()
        try:
            row, denied = require_user(request, conn)
            if denied:
                return denied
            if not check_csrf(row, form):
                return HTMLResponse("The page had gone stale. Reload it and try again.", status_code=403)
            nxt = safe_next(str(form.get("next") or ""), "/cleanup")
            if app.state.scanner.running() or _job_running(kconn):
                joiner = "&" if "?" in nxt else "?"
                return RedirectResponse(nxt + joiner + "error=A+scan+is+already+running.", status_code=303)
            kind = str(form.get("kind") or "")
            tab_scope = KIND_LIBRARY.get(kind, "") or ""
            if tab_scope:
                scope = tab_scope
            elif "scope" in form:
                scope = str(form.get("scope") or "")
            else:
                scope = ""
            if scope and (".." in scope or scope.startswith("/") or "\\" in scope or scope not in {"", "movies", "tv", "books", "music", "audiobooks", "photos"}):
                joiner = "&" if "?" in nxt else "?"
                return RedirectResponse(nxt + joiner + "error=That+folder+is+not+inside+the+library.", status_code=303)
            scan_tool = "" if tool in {"", "dupe"} else tool
            blocked = _dupes_scope_error(scope) if tool in {"", "dupe"} else ""
            if blocked:
                joiner = "&" if "?" in nxt else "?"
                return RedirectResponse(nxt + joiner + "error=" + quote(blocked), status_code=303)
            fresh = fresh or str(form.get("fresh") or "") == "1"
            _apply_saved_keys(conn)
            cache = settings.data_dir if tool in {"", "dupe"} else None
            started = app.state.scanner.start(app.state.keeper, scope=scope, tool=scan_tool, fresh=fresh, thumb_cache=cache)
            notice = "Scan started." if started else "A scan is already running."
            joiner = "&" if "?" in nxt else "?"
            return RedirectResponse(nxt + joiner + "notice=" + quote(notice), status_code=303)
        finally:
            kconn.close()
            conn.close()

    def _apply_saved_keys(conn) -> None:
        key = get_setting(conn, "tmdb_api_key")
        if key:
            os.environ["TMDB_API_KEY"] = key
            app.state.keeper = replace(app.state.keeper, tmdb_api_key=key)

    def _progress(kconn) -> dict:
        ids = ensure_instance(kconn, app.state.keeper)
        reconcile_scans(kconn, ids["library_id"], app.state.scanner.running())
        scan = latest_scan(kconn, ids["library_id"])
        from keeper.apply_batch import active_job, batch_status

        job = active_job(kconn)
        if job is not None:
            status = batch_status(kconn, job["id"]) or {}
            done = int(status.get("done") or 0)
            total = int(status.get("total") or 0)
            return {
                "running": status.get("status") in {"queued", "running"},
                "stage": status.get("label") or "Applying renames",
                "current": status.get("current") or status.get("label") or "",
                "done": done,
                "total": total,
                "percent": percent_complete(done, total) or 0,
                "elapsed": _elapsed(job["created_at"] if "created_at" in job.keys() else ""),
                "started": job["created_at"] if "created_at" in job.keys() else "",
                "error": "",
            }
        if scan is not None and scan["status"] == "failed":
            message = str(scan["error"] or "The scan stopped with a problem.")
            return {
                "running": False,
                "stage": "Scan stopped",
                "current": message,
                "done": 0,
                "total": 0,
                "percent": 0,
                "elapsed": "",
                "error": message,
            }
        if scan is None or scan["status"] != "running":
            return {"running": False, "stage": "", "current": "", "done": 0, "total": 0, "percent": 0, "elapsed": "", "error": ""}
        meter = scan_meter(scan)
        stage = STAGE_LABELS.get(scan["stage"] or "", "Indexing files")
        return {
            "running": True,
            "stage": stage,
            "current": scan["current_path"] or "",
            "done": meter["done"],
            "total": meter["total"],
            "percent": meter["percent"] or 0,
            "elapsed": _elapsed(scan["started_at"] or ""),
            "error": "",
        }

    def _trash_photo_or_file(kconn, file_id: str, keep_id: str, actor: str) -> None:
        row = kconn.execute("SELECT * FROM files WHERE id = ?", (file_id,)).fetchone()
        if row is None or row["missing"]:
            raise KeeperError("That file is no longer in the library.")
        if keep_id and keep_id == file_id:
            raise KeeperError("Choose the duplicate to trash, not the copy you are keeping.")
        from keeper.plex_apply import library_for_path, _move_to_trash
        from keeper.paths import resolve_under
        from keeper.plex_apply import inside_relative

        library = library_for_path(app.state.keeper, row["relative_path"])
        if library is None:
            raise KeeperError("That folder is not configured.")
        if library.kind == "photo":
            from keeper.plex_apply import trash_exact_photo_duplicate

            if not keep_id:
                raise KeeperError("Choose which copy to keep.")
            trash_exact_photo_duplicate(app.state.keeper, kconn, keep_id, file_id, actor)
            return
        if not library.writable:
            raise KeeperError("This folder is still read-only.")
        path = resolve_under(library.root, inside_relative(library, row["relative_path"]))
        from keeper.capture_dates import apply_duplicate_stamp, plan_duplicate_stamp

        stamp = plan_duplicate_stamp(app.state.keeper, kconn, file_id, keep_id)
        _move_to_trash(library, path, kconn, file_id, actor, allow_video=True)
        kconn.execute("UPDATE files SET missing = 1 WHERE id = ?", (file_id,))
        apply_duplicate_stamp(app.state.keeper, kconn, stamp)

    @app.post("/cleanup/confirm")
    async def cleanup_confirm(request: Request):
        form = await request.form()
        conn = store()
        kconn = keeper_db()
        try:
            row, denied = require_user(request, conn)
            if denied:
                return denied
            if not check_csrf(row, form):
                return HTMLResponse("The page had gone stale. Reload it and try again.", status_code=403)
            kind = _kind(form.get("kind") or "movie")
            look = _look(form.get("look") or "")
            proposal_id = str(form.get("proposal_id") or "")
            if not ID_RE.fullmatch(proposal_id):
                return RedirectResponse(cleanup_url(kind, look, error="That suggestion is not waiting."), status_code=303)
            if _job_running(kconn) or app.state.scanner.running():
                return RedirectResponse(cleanup_url(kind, look, error="A job is already running."), status_code=303)
            chosen = kconn.execute(
                "SELECT id, status FROM proposals WHERE id = ? AND status = 'pending'",
                (proposal_id,),
            ).fetchone()
            if chosen is None:
                return RedirectResponse(cleanup_url(kind, look, error="That suggestion is not waiting."), status_code=303)
            from keeper.apply_batch import create_batch, start_batch

            batch_id = create_batch(kconn, row["username"], [proposal_id], label="Applying renames")
            start_batch(app.state.keeper, batch_id)
            return RedirectResponse(cleanup_url(kind, look, notice="Applying the confirmed name."), status_code=303)
        finally:
            kconn.close()
            conn.close()

    def _library_file(file_id: str):
        if not ID_RE.fullmatch(file_id or ""):
            return None
        kconn = keeper_db()
        try:
            ids = ensure_instance(kconn, app.state.keeper)
            row = kconn.execute(
                """
                SELECT id, relative_path, sha256, media_type, size_bytes, mtime, exif_datetime, width, height
                FROM files WHERE id = ? AND library_id = ? AND missing = 0
                """,
                (file_id, ids["library_id"]),
            ).fetchone()
            return dict(row) if row is not None else None
        finally:
            kconn.close()

    def _thumb_response(file_id: str, compare: bool = False):
        from keeper.thumbs import cache_compare, cache_thumbnail, placeholder_jpeg

        row = _library_file(file_id)
        if row is None:
            return Response(content=placeholder_jpeg(), media_type="image/jpeg", status_code=404, headers={"Cache-Control": "no-store"})
        maker = cache_compare if compare else cache_thumbnail
        if compare and row["media_type"] != "photo":
            return Response(content=placeholder_jpeg(), media_type="image/jpeg", status_code=404, headers={"Cache-Control": "no-store"})
        path = maker(
            settings.data_dir,
            app.state.keeper.library_root,
            row["relative_path"],
            row["sha256"] or "",
            row["media_type"],
            settings=app.state.keeper,
        )
        if path is None:
            return Response(content=placeholder_jpeg(), media_type="image/jpeg", headers={"Cache-Control": "no-store"})
        return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})

    @app.get("/library/files/{file_id}/thumbnail")
    def library_thumbnail(request: Request, file_id: str):
        conn = store()
        try:
            user = current_user(request, conn)
        finally:
            conn.close()
        if user is None:
            return JSONResponse({"error": "Sign in first."}, status_code=401)
        return _thumb_response(file_id)

    @app.get("/library/files/{file_id}/compare")
    def library_compare(request: Request, file_id: str):
        conn = store()
        try:
            user = current_user(request, conn)
        finally:
            conn.close()
        if user is None:
            return JSONResponse({"error": "Sign in first."}, status_code=401)
        return _thumb_response(file_id, compare=True)

    @app.get("/library/files/{file_id}/preview", response_class=HTMLResponse)
    def library_preview(request: Request, file_id: str):
        conn = store()
        try:
            row, denied = require_user(request, conn)
            if denied:
                return denied
            found = _library_file(file_id)
            if found is None:
                return render(request, "preview.html", {"user": row, "csrf": row["csrf_token"], "section": "cleanup", "missing": True, "name": "", "path": "", "file_id": "", "size_label": "", "when_label": "", "dimension_label": ""}, 404)
            from doyle.keeper_mod import file_facts

            return render(
                request,
                "preview.html",
                {
                    "user": row,
                    "csrf": row["csrf_token"],
                    "section": "cleanup",
                    "missing": False,
                    "file_id": found["id"],
                    "name": Path(found["relative_path"]).name,
                    "path": display_library_path(found["relative_path"]),
                    **file_facts(found),
                },
            )
        finally:
            conn.close()

    @app.get("/media/video/{file_id}")
    def media_video(request: Request, file_id: str):
        conn = store()
        try:
            user = current_user(request, conn)
        finally:
            conn.close()
        if user is None:
            return JSONResponse({"error": "Sign in first."}, status_code=401)
        found = _library_file(file_id)
        if found is None or not _video_preview(found["relative_path"]):
            return JSONResponse({"error": "That video is not in the library."}, status_code=404)
        from keeper.errors import PathSafetyError
        from keeper.media_path import resolve_media_path

        try:
            path = resolve_media_path(app.state.keeper, found["relative_path"])
        except (PathSafetyError, OSError, ValueError):
            return JSONResponse({"error": "That video is not in the library."}, status_code=404)
        if not path.is_file():
            return JSONResponse({"error": "That video is not in the library."}, status_code=404)
        media_type = _video_media_type(path)
        return FileResponse(
            path,
            media_type=media_type,
            headers={"Cache-Control": "private, max-age=3600", "Accept-Ranges": "bytes"},
        )

    @app.get("/library/series-info", response_class=HTMLResponse)
    def library_series_info(request: Request):
        conn = store()
        try:
            row, denied = require_user(request, conn)
            if denied:
                return denied
            from keeper.book_fix import preview_series_writes

            jobs = preview_series_writes(app.state.keeper)
            return render(request, "series_info.html", {"user": row, "csrf": row["csrf_token"], "section": "cleanup", "jobs": jobs, "notice": request.query_params.get("notice", "")})
        finally:
            conn.close()

    @app.get("/library/series-unsure", response_class=HTMLResponse)
    def library_series_unsure(request: Request):
        conn = store()
        try:
            row, denied = require_user(request, conn)
            if denied:
                return denied
            from keeper.book_fix import load_series_unsure

            return render(
                request,
                "series_unsure.html",
                {"user": row, "csrf": row["csrf_token"], "section": "cleanup", "items": load_series_unsure(app.state.keeper), "notice": request.query_params.get("notice", "")},
            )
        finally:
            conn.close()

    @app.post("/library/series-unsure/apply")
    async def library_series_unsure_apply(request: Request):
        form = await request.form()
        conn = store()
        try:
            row, denied = require_user(request, conn)
            if denied:
                return denied
            if not check_csrf(row, form):
                return HTMLResponse("The page had gone stale. Reload it and try again.", status_code=403)
            relative = str(form.get("relative") or "").replace("\\", "/").strip("/")
            index = " ".join(str(form.get("index") or "").split())
            back = "/library/series-info" if str(form.get("next") or "") == "preview" else "/library/series-unsure"
            if not relative or ".." in relative.split("/") or len(relative) > 400 or not relative.casefold().endswith(".epub"):
                return RedirectResponse(f"{back}?notice=That+book+could+not+be+updated.", status_code=303)
            from keeper.book_fix import apply_folder_series

            result = apply_folder_series(app.state.keeper, relative, index)
            notice = "Series info written." if result == "written" else ("Series info was already set." if result == "already" else "That book could not be updated. Type a series number.")
            return RedirectResponse(f"{back}?notice={quote(notice)}", status_code=303)
        finally:
            conn.close()

    @app.get("/library/old-subs", response_class=HTMLResponse)
    def library_old_subs(request: Request):
        conn = store()
        kconn = keeper_db()
        try:
            row, denied = require_user(request, conn)
            if denied:
                return denied
            return render(
                request,
                "old_subs.html",
                {"user": row, "csrf": row["csrf_token"], "section": "cleanup", "progress": _progress(kconn), "notice": request.query_params.get("notice", "")},
            )
        finally:
            kconn.close()
            conn.close()

    @app.post("/library/move-subs")
    async def library_move_subs(request: Request):
        form = await request.form()
        conn = store()
        kconn = keeper_db()
        try:
            row, denied = require_user(request, conn)
            if denied:
                return denied
            if not check_csrf(row, form):
                return HTMLResponse("The page had gone stale. Reload it and try again.", status_code=403)
            if str(form.get("confirm") or "") != "yes":
                return RedirectResponse("/cleanup?error=That+was+not+confirmed.", status_code=303)
            if _job_running(kconn) or app.state.scanner.running():
                return JSONResponse({"ok": False, "error": "A job is already running."}, status_code=409)
            from keeper.apply_batch import create_batch, start_each
            from keeper.errors import InvalidState
            from keeper.orphan_subs import CLEANUP_JOB_LABEL, apply_subtitle_folder, cleanup_summary, list_cleanup_folders

            folders = list_cleanup_folders(app.state.keeper)
            if not folders:
                return RedirectResponse("/cleanup?notice=No+old+subtitle+folders.", status_code=303)
            batch_id = create_batch(kconn, row["username"], folders, label=CLEANUP_JOB_LABEL)
            tally = {"english": 0, "trashed": 0, "no_home": []}

            def _one(settings_, conn_, item_id, actor):
                outcome = apply_subtitle_folder(settings_, conn_, item_id, actor)
                tally["english"] += outcome["english"]
                tally["trashed"] += outcome["trashed"]
                if outcome["no_home"]:
                    tally["no_home"].append(outcome["no_home"])
                if outcome["error"]:
                    raise InvalidState(outcome["error"])

            def _done(_settings, _conn, _removed, failures=None):
                return cleanup_summary(tally["english"], tally["trashed"], failures, tally["no_home"])

            start_each(app.state.keeper, batch_id, _one, _done)
            if "application/json" in request.headers.get("accept", ""):
                return JSONResponse({"ok": True, "batch_id": batch_id, "total": len(folders)})
            return RedirectResponse("/cleanup?notice=Cleaning+up+old+subtitle+folders.", status_code=303)
        finally:
            kconn.close()
            conn.close()

    @app.post("/library/photos/lookalikes")
    async def library_lookalikes(request: Request):
        form = await request.form()
        conn = store()
        kconn = keeper_db()
        try:
            row, denied = require_user(request, conn)
            if denied:
                return denied
            if not check_csrf(row, form):
                return HTMLResponse("The page had gone stale. Reload it and try again.", status_code=403)
            photos = next((item for item in libraries_for(app.state.keeper) if item.kind == "photo"), None)
            if photos is None or not photos.dedupe_trash:
                return RedirectResponse("/cleanup?kind=photo&notice=Photos+is+not+mounted+for+changes,+so+these+photos+stay+where+they+are.", status_code=303)
            kept = form.getlist("keep") if hasattr(form, "getlist") else [form.get("keep")]
            kept_ids = {str(item).split(":", 1)[-1] for item in kept if item}
            groups = kconn.execute(
                """
                SELECT g.id, m.file_id, f.relative_path
                FROM duplicate_groups g
                JOIN duplicate_members m ON m.group_id = g.id
                JOIN files f ON f.id = m.file_id
                WHERE g.kind = 'near' AND f.missing = 0 AND f.media_type = 'photo'
                """
            ).fetchall()
            by_group: dict[str, list] = {}
            for item in groups:
                by_group.setdefault(item["id"], []).append(item)
            trash = []
            for members in by_group.values():
                chosen = [member for member in members if member["file_id"] in kept_ids]
                if not chosen or len(chosen) == len(members):
                    continue
                trash.extend(member for member in members if member["file_id"] not in kept_ids)
            if str(form.get("confirm") or "") != "yes":
                return render(
                    request,
                    "lookalike_confirm.html",
                    {
                        "user": row,
                        "csrf": row["csrf_token"],
                        "section": "cleanup",
                        "trash": [{**dict(item), "relative_path": display_library_path(item["relative_path"])} for item in trash],
                        "kept": [str(item) for item in kept if item],
                    },
                )
            if not trash:
                return RedirectResponse("/cleanup?kind=photo&notice=Nothing+to+remove.+Kept+photos+stay.", status_code=303)
            from keeper.apply_batch import create_batch, start_each
            from keeper.plex_apply import trash_lookalike_photo

            ids = [member["file_id"] for member in trash]

            def _one(settings_, conn_, item_id, actor):
                trash_lookalike_photo(settings_, conn_, item_id, actor)

            def _finish(_settings, _conn, removed, failures=None):
                failed = len(failures or [])
                text = f"Moved {removed} look-alike photos to the trash."
                if failed:
                    text += f" {failed} failed."
                return text

            batch_id = create_batch(kconn, row["username"], ids, label=f"Removing {len(ids)} look-alikes")
            start_each(app.state.keeper, batch_id, _one, _finish)
            return RedirectResponse("/cleanup?kind=photo&notice=Moving+look-alike+photos+to+trash.", status_code=303)
        finally:
            kconn.close()
            conn.close()

    app.mount("/static", StaticFiles(directory=str(WEB / "static")), name="static")
    return app


def _login_csrf(request: Request) -> str:
    import secrets

    return request.cookies.get("spruce_login_csrf") or secrets.token_urlsafe(24)


def _set_session(response: RedirectResponse, settings: Settings, session_id: str) -> None:
    response.set_cookie(
        "spruce_session",
        sign_session(settings.session_secret, session_id),
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
        max_age=_SESSION_MAX_AGE,
    )


def _refresh_session(response, settings: Settings, request: Request) -> None:
    cookie = request.cookies.get("spruce_session")
    if not cookie:
        return
    response.set_cookie(
        "spruce_session",
        cookie,
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
        max_age=_SESSION_MAX_AGE,
    )


_SESSION_MAX_AGE = 60 * 60 * 24 * 7


def _kind(value: str) -> str:
    return value if value in KIND_LABELS else "movie"


def _look(value: str) -> str:
    if value in {"ready", "high"}:
        return "ready"
    if value == "review":
        return "review"
    if value == "duplicates":
        return "duplicates"
    return ""


def _page(rows, raw_page):
    try:
        page = int(raw_page or "1")
    except ValueError:
        page = 1
    total = len(rows)
    pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(max(1, page), pages)
    start = (page - 1) * PAGE_SIZE
    return page, pages, rows[start : start + PAGE_SIZE]


def _job_running(kconn) -> bool:
    from keeper.apply_batch import active_job

    return active_job(kconn) is not None


def _elapsed(started: str) -> str:
    if not started:
        return ""
    try:
        began = datetime.strptime(started, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return ""
    seconds = max(0, int((datetime.now(timezone.utc) - began).total_seconds()))
    return f"{seconds // 60}m {seconds % 60}s"


def _tab_file_count(kconn, kind: str) -> int:
    scope = KIND_LIBRARY.get(kind, "")
    if not scope:
        return 0
    row = kconn.execute(
        """
        SELECT COUNT(*) AS n FROM files
        WHERE missing = 0 AND (lower(relative_path) = lower(?) OR lower(relative_path) LIKE lower(?))
        """,
        (scope, scope + "/%"),
    ).fetchone()
    return int(row["n"] if row is not None else 0)


def _tab_completed_scan(kconn, kind: str):
    scope = KIND_LIBRARY.get(kind, "")
    return kconn.execute(
        """
        SELECT * FROM scans
        WHERE status = 'completed' AND (scope = '' OR lower(scope) = lower(?))
        ORDER BY finished_at DESC, started_at DESC, rowid DESC
        LIMIT 1
        """,
        (scope,),
    ).fetchone()


def _scan_finished_notice(kconn, kind: str, scan, settings=None) -> str:
    label = KIND_LABELS.get(kind, "this library")
    seen = int(scan["files_seen"] or 0)
    scope = str(scan["scope"] or "")
    tab_scope = KIND_LIBRARY.get(kind, "")
    if scope and tab_scope and scope.casefold() != tab_scope.casefold():
        seen = _tab_file_count(kconn, kind)
    if kind == "photo":
        waiting = len(_duplicate_cards(kconn, "photo", settings))
        if settings is not None:
            waiting += len(_lookalike_groups(kconn, settings))
    else:
        waiting = len(_library_items(_cleanup_cards(kconn, kind, ""), _duplicate_cards(kconn, kind, settings), ""))
    checked = f"{seen:,}"
    if waiting:
        noun = "item" if waiting == 1 else "items"
        return f"Scan finished — checked {checked} files in {label}, {waiting} {noun} waiting."
    return f"Scan finished — checked {checked} files in {label}, no issues found."


def _last_scan_line(kconn, kind: str, waiting: int) -> str:
    if waiting:
        return ""
    scan = _tab_completed_scan(kconn, kind)
    if scan is None:
        return ""
    when = local_time(scan["finished_at"] or scan["started_at"] or "")
    files = int(scan["files_seen"] or 0)
    scope = str(scan["scope"] or "")
    tab_scope = KIND_LIBRARY.get(kind, "")
    if not scope or (tab_scope and scope.casefold() != tab_scope.casefold()):
        files = _tab_file_count(kconn, kind)
    return f"Last scanned {when} · {files} files checked · all clean"


def _library_items(cards: list[dict], duplicates: list[dict], look: str) -> list[dict]:
    taken = set()
    for card in duplicates:
        for path in card.get("paths") or []:
            if path:
                taken.add(path)
        if card.get("incoming_path"):
            taken.add(card["incoming_path"])
        if card.get("existing_path"):
            taken.add(card["existing_path"])
    ready = []
    review = []
    for card in cards:
        if card.get("duplicate") or card["path"] in taken:
            continue
        row = dict(card)
        row["row"] = "rename"
        if card["ready"]:
            row["section"] = "Ready to spruce"
            ready.append(row)
        else:
            row["section"] = "Needs review"
            review.append(row)
    dupes = []
    for card in duplicates:
        row = dict(card)
        row["row"] = "duplicate"
        if card.get("ready"):
            row["section"] = "Ready to spruce"
            ready.append(row)
        else:
            row["section"] = "Duplicates"
            dupes.append(row)
    if look == "ready":
        return ready
    if look == "review":
        return review
    if look == "duplicates":
        return dupes
    return ready + dupes + review


def _tab_counts(kconn, settings) -> dict[str, int]:
    counts = {}
    for kind in KIND_LABELS:
        if kind == "photo":
            counts[kind] = len(_library_items(_cleanup_cards(kconn, "photo", ""), _duplicate_cards(kconn, "photo", settings), "")) + len(_lookalike_groups(kconn, settings))
            continue
        cards = _cleanup_cards(kconn, kind, "")
        duplicates = _duplicate_cards(kconn, kind, settings)
        counts[kind] = len(_library_items(cards, duplicates, ""))
    return counts


def _cleanup_cards(kconn, kind: str, look: str) -> list[dict]:
    from keeper.fields import PLAN_VERSION

    clauses = [
        "p.status = 'pending'",
        "f.missing = 0",
        "(f.media_type != 'book' OR p.book_json IS NULL OR p.book_json = '' OR json_extract(p.book_json, '$.plan_version') = ?)",
    ]
    params: list = [PLAN_VERSION]
    if kind == "movie":
        clauses.append(
            "((f.media_type IN ('movie', 'video') AND lower(f.relative_path) NOT LIKE 'tv/%' AND lower(f.relative_path) NOT LIKE 'tv shows/%'"
            " AND lower(f.relative_path) NOT LIKE 'photos/%' AND lower(f.relative_path) NOT LIKE 'photo/%')"
            " OR (p.reason LIKE 'Quarantine:%' AND (lower(f.relative_path) LIKE 'movies/%' OR lower(f.relative_path) LIKE 'movie/%')))"
        )
    elif kind == "tv":
        clauses.append(
            "(((f.media_type = 'tv' OR f.media_type = 'video') AND (lower(f.relative_path) LIKE 'tv/%' OR lower(f.relative_path) LIKE 'tv shows/%'))"
            " OR (p.reason LIKE 'Quarantine:%' AND (lower(f.relative_path) LIKE 'tv/%' OR lower(f.relative_path) LIKE 'tv shows/%')))"
        )
    elif kind == "photo":
        clauses.append(
            "p.reason LIKE 'Quarantine:%' AND (lower(f.relative_path) LIKE 'photos/%' OR lower(f.relative_path) LIKE 'photo/%')"
        )
    else:
        clauses.append("f.media_type = ?")
        params.append(kind)
    rows = kconn.execute(
        f"""
        SELECT p.id, p.dest_relative_path, p.reason, p.confidence, f.relative_path, f.media_type, f.size_bytes, f.mtime
        FROM proposals p JOIN files f ON f.id = p.file_id
        WHERE {' AND '.join(clauses)}
        ORDER BY f.relative_path
        """,
        params,
    ).fetchall()
    cards = []
    for row in rows:
        reason = _clean_reason(str(row["reason"] or ""))
        ready = (
            row["confidence"] == "high"
            and not reason.startswith("Couldn't identify")
            and "needs a look" not in reason.casefold()
        )
        if look == "ready" and not ready:
            continue
        if look == "review" and ready:
            continue
        quarantine = reason.startswith("Quarantine:")
        cards.append(
            {
                "id": row["id"],
                "path": row["relative_path"],
                "dest": row["dest_relative_path"],
                "quarantine": quarantine,
                "reason": re.sub(r"\s*\[\[(?:tmdb|poster):.+?\]\]", "", reason),
                "ready": ready,
                "size": filesize(int(row["size_bytes"] or 0)),
                "mtime": row["mtime"] or "",
                "duplicate": _duplicate_sides(row, reason, kconn),
            }
        )
    return cards


def _library_for_kind(settings, kind: str):
    wanted = KIND_LIBRARY.get(kind, "")
    found = libraries_for(settings)
    match = next((item for item in found if item.key == wanted), None)
    if match is not None:
        return match
    mixed = next((item for item in found if item.key == "" and item.enabled), None)
    return mixed


def _clean_reason(reason: str) -> str:
    text = re.sub(r"\s*\[\[(?:tmdb|poster):.+?\]\]", "", str(reason or ""))
    parts = [part.strip() for part in re.split(r"(?<=\.)\s+", text) if part.strip()]
    kept = []
    for part in parts:
        if kept and part == kept[-1]:
            continue
        kept.append(part)
    return " ".join(kept)


def display_library_path(path: str) -> str:
    """Show the same library prefix on Now and After for every tab."""
    text = str(path or "").replace("\\", "/")
    if not text:
        return ""
    head, sep, tail = text.partition("/")
    shown = DISPLAY_PREFIX.get(head.casefold())
    if not shown:
        return text
    return shown + (sep + tail if sep else "")


def _display_item(item: dict) -> dict:
    row = dict(item)
    for key in ("path", "dest", "incoming_path", "existing_path"):
        if row.get(key):
            row[key] = display_library_path(row[key])
    return row


def _display_lookalike(item: dict) -> dict:
    row = dict(item)
    members = []
    for member in row.get("members") or []:
        copy = dict(member)
        if copy.get("relative_path"):
            copy["relative_path"] = display_library_path(copy["relative_path"])
        members.append(copy)
    row["members"] = members
    return row


def _prefix_case(path: str, sample: str) -> str:
    left = str(path or "").replace("\\", "/").split("/", 1)
    right = str(sample or "").replace("\\", "/").split("/", 1)
    if left and right and left[0].casefold() == right[0].casefold():
        return right[0] + (f"/{left[1]}" if len(left) > 1 else "")
    return path


def _fact_labels(size_bytes, mtime, exif_datetime=None, width=None, height=None) -> tuple[str, str]:
    from doyle.keeper_mod import file_facts

    facts = file_facts(
        {
            "size_bytes": size_bytes or 0,
            "mtime": mtime or "",
            "exif_datetime": exif_datetime,
            "width": width,
            "height": height,
        }
    )
    return facts["size_label"], facts["when_label"]


def _disk_facts(settings, relative: str) -> tuple[str, str]:
    if settings is None or not relative:
        return "", ""
    try:
        from keeper.inventory import _iso_mtime
        from keeper.media_path import resolve_media_path

        path = resolve_media_path(settings, relative)
        if not path.is_file():
            return "", ""
        stat = path.stat()
        return _fact_labels(stat.st_size, _iso_mtime(stat.st_mtime))
    except Exception:
        return "", ""


def _rank_duplicate_sides(kconn, row, sides, kind: str) -> dict:
    """Rank a title-matched pair and put the quality reason on the winner."""
    from keeper.quality import badge_for, choose_best, quality_reason

    incoming = {
        "file_id": row["file_id"],
        "relative_path": row["relative_path"],
        "size_bytes": row["size_bytes"],
        "media_type": row["media_type"],
            "width": 0,
        "height": 0,
        "mtime": row["mtime"] if "mtime" in row.keys() else "",
    }
    existing_id = (sides or {}).get("existing_id") or ""
    existing = {
        "file_id": existing_id or "existing",
        "relative_path": (sides or {}).get("existing_path") or "",
        "size_bytes": 0,
        "media_type": row["media_type"],
        "width": 0,
        "height": 0,
        "mtime": "",
    }
    if kconn is not None:
        found = kconn.execute(
            "SELECT id, relative_path, size_bytes, media_type, width, height, mtime FROM files WHERE id = ?",
            (row["file_id"],),
        ).fetchone()
        if found is not None:
            incoming.update({key: found[key] for key in ("relative_path", "size_bytes", "media_type", "width", "height", "mtime")})
        if existing_id:
            other = kconn.execute(
                "SELECT id, relative_path, size_bytes, media_type, width, height, mtime FROM files WHERE id = ?",
                (existing_id,),
            ).fetchone()
            if other is not None:
                existing.update({key: other[key] for key in ("relative_path", "size_bytes", "media_type", "width", "height", "mtime")})
                existing["file_id"] = other["id"]
    exact = str(row["reason"] or "").startswith("Exact copy of ")
    winner_id = choose_best([incoming, existing], kind, exact=exact)
    keep_incoming = winner_id == incoming["file_id"]
    winner = incoming if keep_incoming else existing
    loser = existing if keep_incoming else incoming
    reason = quality_reason(winner, loser, kind)
    return {
        "keep_incoming": keep_incoming,
        "reason": reason,
        "incoming_reason": reason if keep_incoming else "",
        "existing_reason": "" if keep_incoming else reason,
        "incoming_badge": badge_for(incoming, winner_id, exact=exact),
        "existing_badge": badge_for(existing, winner_id, exact=exact),
    }


def _duplicate_sides(row, reason: str, kconn=None, settings=None) -> dict | None:
    match = re.search(r"Possible duplicate of (.+?)\. Choose which copy", reason or "")
    kept = ""
    if match:
        kept = match.group(1)
    else:
        match = re.search(r" at (.+)\. Keep the renamed copy, trash this one\?$", reason or "")
        if match:
            kept = match.group(1)
        elif str(reason or "").startswith("Exact copy of "):
            kept = str(reason)[len("Exact copy of ") :].rstrip(".")
    if not kept:
        return None
    incoming_path = row["relative_path"]
    existing_path = _prefix_case(kept, incoming_path)
    existing_id = ""
    existing_size = ""
    existing_when = ""
    if kconn is not None:
        other = kconn.execute(
            """
            SELECT f.id, f.relative_path, f.size_bytes, f.mtime, f.exif_datetime, f.width, f.height,
                   p.dest_relative_path
            FROM files f
            LEFT JOIN proposals p ON p.file_id = f.id
            WHERE f.missing = 0
              AND (lower(f.relative_path) = lower(?) OR lower(p.dest_relative_path) = lower(?))
            ORDER BY CASE WHEN lower(f.relative_path) = lower(?) THEN 0 ELSE 1 END
            LIMIT 1
            """,
            (kept, kept, kept),
        ).fetchone()
        if other is not None:
            existing_id = other["id"]
            if str(other["relative_path"] or "").casefold() == kept.casefold():
                existing_path = other["relative_path"]
            else:
                existing_path = _prefix_case(kept, other["relative_path"] or incoming_path)
            existing_size, existing_when = _fact_labels(
                other["size_bytes"], other["mtime"], other["exif_datetime"], other["width"], other["height"]
            )
        if not existing_size:
            source = other["relative_path"] if other is not None else kept
            existing_size, existing_when = _disk_facts(settings, source)
            if not existing_size:
                existing_size, existing_when = _disk_facts(settings, kept)
    if not existing_size:
        existing_size = "Size not recorded"
    if not existing_when:
        existing_when = "Date not recorded"
    incoming_size, incoming_when = _fact_labels(row["size_bytes"], row["mtime"])
    return {
        "incoming_path": incoming_path,
        "incoming_size": incoming_size,
        "incoming_when": incoming_when,
        "existing_path": existing_path,
        "existing_size": existing_size,
        "existing_when": existing_when,
        "existing_id": existing_id,
    }


def _duplicate_kind(media: str, path: str) -> str:
    from keeper.quality import library_kind

    folded = str(path or "").replace("\\", "/").casefold()
    first = folded.split("/", 1)[0]
    if first in {"photos", "photo", "movies", "movie", "tv", "tv shows", "books", "book", "music", "audiobooks", "audiobook"}:
        return library_kind(path, media)
    if media in KIND_LABELS:
        return media
    if folded.startswith(("tv/", "tv shows/")):
        return "tv"
    return "movie"


_VIDEO_SUFFIXES = (
    ".mov", ".qt", ".mp4", ".3gp", ".3g2", ".m4v", ".avi", ".mkv", ".webm", ".wmv", ".mpg", ".mpeg", ".m2ts",
)
_VIDEO_TYPES = {
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".mov": "video/mp4",
    ".qt": "video/mp4",
    ".webm": "video/webm",
    ".mkv": "video/x-matroska",
    ".avi": "video/x-msvideo",
    ".wmv": "video/x-ms-wmv",
    ".mpg": "video/mpeg",
    ".mpeg": "video/mpeg",
    ".3gp": "video/3gpp",
    ".3g2": "video/3gpp2",
    ".m2ts": "video/mp2t",
}


def _video_preview(path: str) -> bool:
    name = str(path or "").casefold()
    return name.endswith(_VIDEO_SUFFIXES) or name.endswith(".heic.qt")


def _video_media_type(path) -> str:
    """Chromium plays MP4 and QuickTime clips reliably when they are served as video/mp4."""
    try:
        with path.open("rb") as handle:
            header = handle.read(12)
    except OSError:
        header = b""
    if len(header) >= 12 and header[4:8] == b"ftyp":
        return "video/mp4"
    name = path.name.casefold()
    if name.endswith((".mp4", ".m4v", ".mov", ".qt", ".heic.qt")):
        return "video/mp4"
    return _VIDEO_TYPES.get(path.suffix.casefold(), "application/octet-stream")


def _image_preview(path: str, media: str) -> bool:
    name = str(path or "").casefold()
    if name.endswith(".heic.qt"):
        return False
    return media == "photo" and name.endswith((".jpg", ".jpeg", ".png", ".gif", ".webp", ".tif", ".tiff", ".bmp", ".heic", ".heif"))


def _file_badge(path: str, media: str) -> str:
    name = str(path or "").casefold()
    if name.endswith((".mov", ".qt", ".mp4", ".3gp", ".3g2", ".m4v", ".avi", ".mkv", ".webm", ".wmv", ".heic.qt", ".mpg", ".mpeg")):
        return "Video"
    if media == "photo":
        return ""
    return "File"


def _exact_group_card(keep, extras: list, *, exact: bool) -> dict:
    from keeper.quality import badge_for, quality_reason

    members = [keep, *extras]
    mapped = _duplicate_kind(keep["media_type"], keep["relative_path"] or "")
    shown = []
    for member in members:
        facts_path = member["relative_path"] or ""
        media = member["media_type"] or ""
        from doyle.keeper_mod import file_facts

        facts = file_facts(member)
        is_keep = member["file_id"] == keep["file_id"]
        rival = extras[0] if is_keep else keep
        shown.append(
            {
                "file_id": member["file_id"],
                "path": facts_path,
                "size": facts["size_label"],
                "when": facts["when_label"],
                "dims": facts["dimension_label"],
                "video": _video_preview(facts_path),
                "preview": _image_preview(facts_path, media),
                "badge": badge_for(member, keep["file_id"], exact=exact),
                "reason": quality_reason(keep, rival, mapped) if is_keep else "",
                "keep": is_keep,
                "drop_ids": [item["file_id"] for item in members if item["file_id"] != member["file_id"]],
            }
        )
    return {
        "grouped": True,
        "proposal_id": "",
        "file_id": keep["file_id"],
        "keep_id": keep["file_id"],
        "kind": mapped,
        "incoming_path": extras[0]["relative_path"],
        "existing_path": keep["relative_path"],
        "paths": [member["relative_path"] for member in members],
        "drop_ids": [member["file_id"] for member in extras],
        "members": shown,
        "match_label": "Ready to spruce · Exact (bytes)",
        "ready": True,
        "keep_incoming": False,
        "reason": quality_reason(keep, extras[0], mapped),
    }


def _duplicate_cards(kconn, kind: str, settings=None) -> list[dict]:
    from doyle.keeper_mod import file_facts
    from keeper.quality import badge_for, choose_best, quality_reason

    cards = []
    groups = kconn.execute(
        """
        SELECT g.id, g.kind, m.file_id, f.relative_path, f.media_type, f.size_bytes, f.mtime, f.sha256,
               f.exif_datetime, f.width, f.height
        FROM duplicate_groups g
        JOIN duplicate_members m ON m.group_id = g.id
        JOIN files f ON f.id = m.file_id
        WHERE f.missing = 0 AND (g.kind IN ('exact', 'pixel') OR (g.kind = 'near' AND g.confidence = 'certain'))
        ORDER BY g.id, f.relative_path
        """
    ).fetchall()
    grouped: dict[str, list] = {}
    for row in groups:
        grouped.setdefault(row["id"], []).append(row)
    grouped_ids: set[str] = set()
    for members in grouped.values():
        if len(members) < 2:
            continue
        grouped_ids.update(member["file_id"] for member in members)
        group_kind = members[0]["kind"]
        mapped_keep = _duplicate_kind(members[0]["media_type"], members[0]["relative_path"] or "")
        keep_id = choose_best(members, mapped_keep, exact=members[0]["kind"] == "exact")
        keep = next(member for member in members if member["file_id"] == keep_id)
        extras = []
        for extra in members:
            if extra["file_id"] == keep_id:
                continue
            mapped = _duplicate_kind(extra["media_type"], extra["relative_path"] or "")
            if kind and mapped != kind:
                continue
            if _duplicate_kind(keep["media_type"], keep["relative_path"] or "") != mapped:
                continue
            extras.append(extra)
        exact = group_kind == "exact"
        if exact and len(extras) >= 2:
            cards.append(_exact_group_card(keep, extras, exact=True))
            continue
        for extra in extras:
            mapped = _duplicate_kind(extra["media_type"], extra["relative_path"] or "")
            incoming_facts = file_facts(extra)
            existing_facts = file_facts(keep)
            exact = group_kind == "exact"
            cards.append(
                {
                    "proposal_id": "",
                    "file_id": extra["file_id"],
                    "keep_id": keep["file_id"],
                    "kind": mapped,
                    "incoming_path": extra["relative_path"],
                    "incoming_size": incoming_facts["size_label"],
                    "incoming_when": incoming_facts["when_label"],
                    "incoming_dims": incoming_facts["dimension_label"],
                    "existing_path": keep["relative_path"],
                    "existing_size": existing_facts["size_label"],
                    "existing_when": existing_facts["when_label"],
                    "existing_dims": existing_facts["dimension_label"],
                    "reason": quality_reason(keep, extra, mapped),
                    "incoming_reason": "",
                    "existing_reason": quality_reason(keep, extra, mapped),
                    "keep_incoming": False,
                    "incoming_badge": badge_for(extra, keep_id, exact=exact),
                    "existing_badge": badge_for(keep, keep_id, exact=exact),
                    "match_label": "Ready to spruce · Exact (bytes)" if exact else "Ready to spruce · same picture",
                    "preview": _image_preview(extra["relative_path"], extra["media_type"]),
                    "incoming_video": _video_preview(extra["relative_path"]),
                    "existing_video": _video_preview(keep["relative_path"]),
                    "file_badge": "" if _image_preview(extra["relative_path"], extra["media_type"]) or _video_preview(extra["relative_path"]) else _file_badge(extra["relative_path"], extra["media_type"]),
                    "keep_badge": "" if _image_preview(keep["relative_path"], keep["media_type"]) or _video_preview(keep["relative_path"]) else _file_badge(keep["relative_path"], keep["media_type"]),
                    "ready": True,
                }
            )
    rows = kconn.execute(
        """
        SELECT p.id, p.reason, p.dest_relative_path, f.id AS file_id, f.relative_path, f.media_type, f.size_bytes, f.mtime
        FROM proposals p JOIN files f ON f.id = p.file_id
        WHERE p.status = 'pending' AND f.missing = 0
          AND (
            p.reason LIKE 'Possible duplicate of %'
            OR p.reason LIKE 'Exact copy of %'
            OR p.reason LIKE '%Keep the renamed copy, trash this one?%'
            OR p.reason LIKE '%Delete the leftover copy?%'
          )
        ORDER BY f.relative_path
        """
    ).fetchall()
    for row in rows:
        if row["file_id"] in grouped_ids:
            continue
        media = row["media_type"]
        path = row["relative_path"] or ""
        mapped = _duplicate_kind(media, path)
        if kind and mapped != kind and not (kind == "movie" and media == "video" and mapped == "movie"):
            continue
        sides = _duplicate_sides(row, row["reason"] or "", kconn, settings)
        ranked = _rank_duplicate_sides(kconn, row, sides, mapped)
        incoming_size, incoming_when = _fact_labels(row["size_bytes"], row["mtime"])
        cards.append(
            {
                "proposal_id": row["id"],
                "file_id": row["file_id"],
                "keep_id": (sides or {}).get("existing_id") or "",
                "kind": mapped,
                "incoming_path": row["relative_path"],
                "incoming_size": incoming_size,
                "incoming_when": incoming_when,
                "existing_path": (sides or {}).get("existing_path") or _prefix_case(row["dest_relative_path"], row["relative_path"]),
                "existing_size": (sides or {}).get("existing_size") or "Size not recorded",
                "existing_when": (sides or {}).get("existing_when") or "Date not recorded",
                "reason": ranked["reason"],
                "incoming_reason": ranked["incoming_reason"],
                "existing_reason": ranked["existing_reason"],
                "incoming_badge": ranked["incoming_badge"],
                "existing_badge": ranked["existing_badge"],
                "keep_incoming": ranked["keep_incoming"],
                "match_label": "Exact (bytes)" if str(row["reason"] or "").startswith("Exact copy of ") else "Duplicate",
                "preview": _image_preview(row["relative_path"], media),
                "incoming_video": _video_preview(row["relative_path"]),
                "existing_video": _video_preview((sides or {}).get("existing_path") or ""),
                "file_badge": "" if _image_preview(row["relative_path"], media) or _video_preview(row["relative_path"]) else _file_badge(row["relative_path"], media),
                "keep_badge": "" if _image_preview((sides or {}).get("existing_path") or "", media) or _video_preview((sides or {}).get("existing_path") or "") else _file_badge((sides or {}).get("existing_path") or "", media),
                "ready": str(row["reason"] or "").startswith("Exact copy of "),
            }
        )
    return cards


def _lookalike_groups(kconn, settings) -> list[dict]:
    from doyle.keeper_mod import dupe_groups

    ids = ensure_instance(kconn, settings)
    from keeper.quality import badge_for, quality_reason

    groups = []
    for item in dupe_groups(kconn, ids["library_id"]):
        if item["group"]["kind"] != "near" or item["group"]["confidence"] == "certain":
            continue
        members = [
            member
            for member in item["members"]
            if str(member.get("relative_path") or "").replace("\\", "/").casefold().startswith(("photos/", "photo/"))
        ]
        if len(members) < 2:
            continue
        keep_id = item.get("keep_id") or ""
        winner = next((member for member in members if member["file_id"] == keep_id), members[0])
        enriched = []
        for member in members:
            copy = dict(member)
            copy["badge"] = badge_for(member, winner["file_id"], exact=False)
            copy["keep"] = member["file_id"] == winner["file_id"]
            copy["reason"] = ""
            copy["video"] = _video_preview(member.get("relative_path") or "")
            enriched.append(copy)
        losers = [member for member in members if member["file_id"] != winner["file_id"]]
        if losers:
            rival = max(losers, key=lambda member: (int(member.get("width") or 0) * int(member.get("height") or 0), int(member.get("size_bytes") or 0)))
            winner_reason = quality_reason(winner, rival, "photo")
            for copy in enriched:
                if copy["keep"]:
                    copy["reason"] = winner_reason
        groups.append({**item, "members": enriched, "keep_id": winner["file_id"]})
    return groups


def _history(kconn, zone_name: str) -> list[dict]:
    try:
        rows = kconn.execute(
            """
            SELECT j.id, j.at, j.action, j.proposal_id, j.from_path, j.to_path, j.actor
            FROM plex_journal j
            WHERE j.action IN ('move', 'trash')
              AND NOT EXISTS (
                SELECT 1 FROM plex_journal later
                WHERE later.proposal_id = j.proposal_id AND later.action = 'undo' AND later.id > j.id
              )
            ORDER BY j.id DESC
            """
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    entries = []
    for row in rows:
        entries.append(
            {
                "id": row["proposal_id"],
                "action": "Renamed" if row["action"] == "move" else "Trashed",
                "from_path": row["from_path"],
                "to_path": row["to_path"],
                "when": local_time(row["at"], zone_name),
                "actor": row["actor"],
            }
        )
    return entries


def _read_libraries(keeper) -> dict:
    path = keeper.data_dir / "libraries.json"
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _write_libraries(keeper, payload: dict) -> None:
    path = keeper.data_dir / "libraries.json"
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def _path_example(key: str = "movies") -> str:
    folder = {
        "movies": "Movies",
        "tv": "TV Shows",
        "books": "Books",
        "music": "Music",
        "audiobooks": "Audiobooks",
        "photos": "Photos",
    }.get(key, "Movies")
    if os.name == "nt":
        return "D:\\Media\\" + folder
    if sys.platform == "darwin":
        return "/Volumes/Media/" + folder
    return "/media/" + key


def _contains(parent: Path, child: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
    except ValueError:
        return False
    return True


def _safe_library_path(raw: str, library_root: Path | None = None, data_dir: Path | None = None) -> Path | None:
    from spruce.library_paths import normalize_library_path

    cleaned = normalize_library_path(raw)
    if cleaned is None:
        return None
    path = Path(cleaned).expanduser()
    if not path.is_absolute():
        return None
    try:
        resolved = path.resolve()
    except OSError:
        return None
    if not resolved.is_dir():
        return None
    if data_dir is not None and (_contains(data_dir, resolved) or _contains(resolved, data_dir)):
        return None
    if library_root is not None and not resolved.is_relative_to(library_root.resolve()):
        return None
    return resolved
