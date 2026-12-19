import json
import logging
import re
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

from keeper import __version__
from keeper.apply import apply_approved, approve, reject, reopen, undo
from keeper.backup import read_backup_status
from keeper.audit import list_audit, write_audit
from keeper.bulk import ACTIONS, create_nonce, matching_ids, run_bulk, take_nonce
from keeper.auth import LoginGuard, issue_session, new_login_csrf, read_session, tokens_equal
from keeper.config import Settings, assert_roots, load_settings
from keeper.db import connect
from keeper.duplicates import list_duplicate_groups
from keeper.errors import HashMismatch, InvalidState, KeeperError, NotApproved, OutputConflict, SourceChanged
from keeper.jobs import claim_next, complete_job, fail_job
from keeper.learning import clear_learning, list_learning, rename_suggestion, style_for_prompt
from keeper.logging_setup import log_event
from keeper.migrate import migrate
from keeper.paths import PathSafetyError, resolve_under
from keeper.proposals import apply_caption, safe_filename
from keeper.queries import (
    dashboard_counts,
    get_proposal,
    inventory_page,
    latest_scan,
    library_ids,
    list_proposals,
)
from keeper.runner import ScanRunner
from keeper.scan import ensure_instance, mark_interrupted_scans
from keeper.thumbs import ensure_thumbnail, placeholder_jpeg

log = logging.getLogger("keeper.http")
WEB = Path(__file__).resolve().parent / "web"
TEMPLATES = Jinja2Templates(directory=str(WEB / "templates"))
PAGE_SIZE = 24
MEDIA_TYPES = {"", "photo", "movie", "tv", "video", "document", "subtitle", "other"}
PROPOSAL_STATES = {"", "pending", "approved", "applied", "rejected"}
ID_RE = re.compile(r"^[A-Za-z0-9-]{8,80}$")
WORKER_NAME_RE = re.compile(r"^[A-Za-z0-9_. -]{1,40}$")

NOTICES = {
    "applied": "The copy is in the output folder and its SHA-256 matches the original.",
    "rejected": "Rejected. Nothing was written.",
    "undone": "The copy was removed. The proposal is waiting again.",
    "reopened": "The proposal is waiting for a decision again.",
    "scan_started": "Scan started. This page refreshes until it finishes.",
    "scan_busy": "A scan is already running.",
    "retry": "The copy was checked and saved.",
    "renamed": "The filename was saved. Nothing was copied yet.",
    "cleared": "What Keeper learned from your choices was cleared from this library.",
}
ERRORS = {
    "not_approved": "Nothing was copied. Approve the proposal first.",
    "hash": "The copy did not match the original, so it was removed. The original is unchanged.",
    "conflict": "That output path already has a different file. Nothing was overwritten.",
    "changed": "The original file changed since the scan. Scan again before copying.",
    "state": "That action does not fit the proposal's current state.",
    "login": "That token was not accepted.",
    "locked": "Too many attempts. Wait a minute and try again.",
    "bulk_used": "That confirmation was already used. Nothing else was copied.",
    "bulk_empty": "Nothing matched that filter.",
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


def filesize(value: int) -> str:
    size = float(value or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            if unit == "B":
                return f"{int(size)} B"
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{int(value)} B"


TEMPLATES.env.filters["filesize"] = filesize
TEMPLATES.env.filters["short_hash"] = lambda value: (value or "")[:12]


class CaptionIn(BaseModel):
    description: str = Field(min_length=1, max_length=4000)
    suggested_filename: str = Field(min_length=1, max_length=180)
    model: str = Field(min_length=1, max_length=120)
    tags: list[str] = Field(default_factory=list, max_length=8)
    detected_text: str = Field(default="", max_length=500)
    confidence: float | None = None


class FailIn(BaseModel):
    error: str = Field(min_length=1, max_length=1000)


def create_app(settings: Settings | None = None, tmdb=None) -> FastAPI:
    settings = settings or load_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        assert_roots(settings)
        app.state.settings = settings
        app.state.tmdb = tmdb
        app.state.guard = LoginGuard()
        app.state.scanner = ScanRunner()
        conn = connect(settings.database_path)
        try:
            migrate(conn)
            ids = ensure_instance(conn, settings)
            from keeper.apply_batch import interrupt_orphaned_jobs

            mark_interrupted_scans(conn, ids["library_id"])
            interrupt_orphaned_jobs(conn)
        finally:
            conn.close()
        yield

    app = FastAPI(title="Keeper", version=__version__, lifespan=lifespan)
    app.state.settings = settings

    @app.middleware("http")
    async def secure(request: Request, call_next):
        try:
            response = await call_next(request)
        finally:
            conn = getattr(request.state, "conn", None)
            if conn is not None:
                conn.close()
        for key, value in SECURITY_HEADERS.items():
            response.headers.setdefault(key, value)
        response.headers.setdefault("Cache-Control", "no-store")
        return response

    @app.get("/health")
    def health():
        return {"status": "ok", "version": __version__, "channel": settings.channel}

    @app.get("/login")
    def login_page(request: Request):
        if _session_csrf(request):
            return RedirectResponse("/", status_code=303)
        token = new_login_csrf()
        response = _render(request, "login.html", {"login_csrf": token})
        response.set_cookie(
            "keeper_login_csrf",
            token,
            httponly=True,
            samesite="strict",
            secure=settings.cookie_secure,
            max_age=1800,
            path="/",
        )
        return response

    @app.post("/login")
    def login_submit(request: Request, token: str = Form(""), csrf: str = Form("")):
        client = request.client.host if request.client else "local"
        if not app.state.guard.allowed(client):
            return _render(request, "login.html", {"login_csrf": csrf, "error": ERRORS["locked"]}, status_code=429)
        cookie = request.cookies.get("keeper_login_csrf", "")
        if not tokens_equal(csrf, cookie) or not tokens_equal(token, settings.dashboard_token):
            app.state.guard.record_failure(client)
            write_login_failure(settings)
            fresh = new_login_csrf()
            response = _render(
                request,
                "login.html",
                {"login_csrf": fresh, "error": ERRORS["login"]},
                status_code=401,
            )
            response.set_cookie(
                "keeper_login_csrf",
                fresh,
                httponly=True,
                samesite="strict",
                secure=settings.cookie_secure,
                max_age=1800,
                path="/",
            )
            return response
        app.state.guard.record_success(client)
        session, _csrf = issue_session(settings.session_secret)
        response = RedirectResponse("/", status_code=303)
        response.set_cookie(
            "keeper_session",
            session,
            httponly=True,
            samesite="strict",
            secure=settings.cookie_secure,
            max_age=12 * 60 * 60,
            path="/",
        )
        response.delete_cookie("keeper_login_csrf", path="/")
        return response

    @app.post("/logout")
    def logout(request: Request, csrf: str = Form("")):
        if not _require(request):
            return RedirectResponse("/login", status_code=303)
        if not tokens_equal(csrf, request.state.csrf):
            return _forbidden(request)
        response = RedirectResponse("/login", status_code=303)
        response.delete_cookie("keeper_session", path="/")
        return response

    @app.get("/settings")
    def settings_page(request: Request):
        if not _require(request):
            return RedirectResponse("/login", status_code=303)
        conn = _db(request)
        household_id, library_id = library_ids(settings)
        return _render(request, "settings.html", {"learning": list_learning(conn, household_id, library_id)})

    @app.post("/settings/clear")
    def settings_clear(request: Request, csrf: str = Form("")):
        if not _require(request):
            return RedirectResponse("/login", status_code=303)
        if not tokens_equal(csrf, request.state.csrf):
            return _forbidden(request)
        conn = _db(request)
        household_id, library_id = library_ids(settings)
        clear_learning(conn, household_id, library_id, actor="dashboard")
        return RedirectResponse("/settings?notice=cleared", status_code=303)

    @app.post("/proposals/{proposal_id}/rename")
    def rename_proposal(request: Request, proposal_id: str, csrf: str = Form(""), filename: str = Form("")):
        if not _require(request):
            return RedirectResponse("/login", status_code=303)
        if not tokens_equal(csrf, request.state.csrf):
            return _forbidden(request)
        if not ID_RE.fullmatch(proposal_id):
            return _missing(request)
        conn = _db(request)
        try:
            rename_suggestion(conn, proposal_id, filename, actor="dashboard")
        except (InvalidState, ValueError):
            return RedirectResponse(f"/proposals/{proposal_id}?error=state", status_code=303)
        return RedirectResponse(f"/proposals/{proposal_id}?notice=renamed", status_code=303)

    @app.get("/")
    def home(request: Request):
        if not _require(request):
            return RedirectResponse("/login", status_code=303)
        conn = _db(request)
        _household, library_id = library_ids(settings)
        scan = latest_scan(conn, library_id)
        return _render(
            request,
            "home.html",
            {
                "counts": dashboard_counts(conn, library_id),
                "scan": scan,
                "refresh": bool(scan and scan["status"] == "running"),
                "audit": list_audit(conn, household_id=_household, limit=8),
                "backup": read_backup_status(settings.data_dir),
            },
        )

    @app.post("/scans")
    def start_scan(request: Request, csrf: str = Form("")):
        if not _require(request):
            return RedirectResponse("/login", status_code=303)
        if not tokens_equal(csrf, request.state.csrf):
            return _forbidden(request)
        started = app.state.scanner.start(settings, app.state.tmdb)
        notice = "scan_started" if started else "scan_busy"
        return RedirectResponse(f"/?notice={notice}", status_code=303)

    @app.get("/inventory")
    def inventory(request: Request, q: str = "", type: str = "", page: int = 1):
        if not _require(request):
            return RedirectResponse("/login", status_code=303)
        query = q.strip()[:200]
        media = type if type in MEDIA_TYPES else ""
        page = _page(page)
        conn = _db(request)
        _household, library_id = library_ids(settings)
        rows, total = inventory_page(
            conn,
            library_id,
            query=query,
            media_type=media,
            limit=PAGE_SIZE,
            offset=(page - 1) * PAGE_SIZE,
        )
        return _render(
            request,
            "inventory.html",
            {
                "rows": rows,
                "total": total,
                "q": query,
                "media_type": media,
                "page": page,
                "pages": max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE),
            },
        )

    @app.get("/duplicates")
    def duplicates(request: Request):
        if not _require(request):
            return RedirectResponse("/login", status_code=303)
        conn = _db(request)
        _household, library_id = library_ids(settings)
        return _render(request, "duplicates.html", {"groups": list_duplicate_groups(conn, library_id)})

    @app.get("/proposals")
    def proposals(
        request: Request,
        status: str = "pending",
        page: int = 1,
        type: str = "",
        confidence: str = "",
        dupes: str = "",
        needs: str = "",
    ):
        if not _require(request):
            return RedirectResponse("/login", status_code=303)
        filters = _proposal_filters(status, type, confidence, dupes, needs)
        page = _page(page)
        conn = _db(request)
        _household, library_id = library_ids(settings)
        rows, total = list_proposals(
            conn,
            library_id,
            filters["status"],
            PAGE_SIZE,
            (page - 1) * PAGE_SIZE,
            media_type=filters["type"],
            confidence=filters["confidence"],
            dupes=filters["dupes"],
            needs_review=filters["needs"],
        )
        return _render(
            request,
            "proposals.html",
            {
                "rows": rows,
                "total": total,
                "page": page,
                "pages": max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE),
                **filters,
            },
        )

    @app.get("/proposals/{proposal_id}")
    def proposal_detail(request: Request, proposal_id: str):
        if not _require(request):
            return RedirectResponse("/login", status_code=303)
        if not ID_RE.fullmatch(proposal_id):
            return _missing(request)
        conn = _db(request)
        household_id, library_id = library_ids(settings)
        row = get_proposal(conn, library_id, proposal_id)
        if row is None:
            return _missing(request)
        return _render(
            request,
            "proposal.html",
            {"proposal": row, "events": list_audit(conn, household_id=household_id, subject_id=proposal_id)},
        )

    @app.post("/proposals/{proposal_id}/approve")
    def approve_proposal(request: Request, proposal_id: str, csrf: str = Form("")):
        return _act(request, proposal_id, csrf, "approve")

    @app.post("/proposals/{proposal_id}/apply")
    def apply_proposal(request: Request, proposal_id: str, csrf: str = Form("")):
        return _act(request, proposal_id, csrf, "apply")

    @app.post("/proposals/{proposal_id}/reject")
    def reject_proposal(request: Request, proposal_id: str, csrf: str = Form("")):
        return _act(request, proposal_id, csrf, "reject")

    @app.post("/proposals/{proposal_id}/undo")
    def undo_proposal(request: Request, proposal_id: str, csrf: str = Form("")):
        return _act(request, proposal_id, csrf, "undo")

    @app.post("/proposals/{proposal_id}/reopen")
    def reopen_proposal(request: Request, proposal_id: str, csrf: str = Form("")):
        return _act(request, proposal_id, csrf, "reopen")

    @app.post("/proposals/bulk")
    def bulk_preview(
        request: Request,
        csrf: str = Form(""),
        action: str = Form(""),
        all_filter: str = Form(""),
        status: str = Form("pending"),
        type: str = Form(""),
        confidence: str = Form(""),
        dupes: str = Form(""),
        needs: str = Form(""),
        proposal_id: list[str] = Form(default=[]),
    ):
        if not _require(request):
            return RedirectResponse("/login", status_code=303)
        if not tokens_equal(csrf, request.state.csrf):
            return _forbidden(request)
        if action not in ACTIONS:
            return RedirectResponse("/proposals?error=state", status_code=303)
        filters = _proposal_filters(status, type, confidence, dupes, needs)
        conn = _db(request)
        household_id, library_id = library_ids(settings)
        if all_filter == "1":
            ids = matching_ids(
                conn,
                library_id,
                status=filters["status"],
                media_type=filters["type"],
                confidence=filters["confidence"],
                dupes=filters["dupes"],
                needs_review=filters["needs"],
            )
        else:
            ids = [item for item in proposal_id if ID_RE.fullmatch(item)][:500]
        if not ids:
            return RedirectResponse("/proposals?error=bulk_empty", status_code=303)
        try:
            nonce = create_nonce(
                conn,
                household_id=household_id,
                library_id=library_id,
                action=action,
                ids=ids,
            )
        except KeeperError:
            return RedirectResponse("/proposals?error=bulk_empty", status_code=303)
        verb = {"approve": "Approve and copy", "reject": "Reject", "undo": "Undo"}[action]
        return _render(
            request,
            "bulk.html",
            {"nonce": nonce, "count": len(ids), "verb": verb, "action": action, **filters},
        )

    @app.post("/proposals/bulk/commit")
    def bulk_commit(request: Request, csrf: str = Form(""), nonce: str = Form("")):
        if not _require(request):
            return RedirectResponse("/login", status_code=303)
        if not tokens_equal(csrf, request.state.csrf):
            return _forbidden(request)
        if not ID_RE.fullmatch(nonce):
            return RedirectResponse("/proposals?error=bulk_used", status_code=303)
        conn = _db(request)
        _household, library_id = library_ids(settings)
        taken = take_nonce(conn, library_id, nonce)
        if taken is None:
            return RedirectResponse("/proposals?error=bulk_used", status_code=303)
        action, ids = taken
        done, failed = run_bulk(conn, settings, action, ids)
        return RedirectResponse(f"/proposals?notice=bulk&done={done}&failed={failed}", status_code=303)

    @app.get("/files/{file_id}/thumbnail")
    def thumbnail(request: Request, file_id: str):
        if not _require(request):
            return RedirectResponse("/login", status_code=303)
        if not ID_RE.fullmatch(file_id):
            return Response(content=placeholder_jpeg(), media_type="image/jpeg")
        conn = _db(request)
        _household, library_id = library_ids(settings)
        row = conn.execute(
            "SELECT relative_path, sha256, media_type FROM files WHERE id = ? AND library_id = ?",
            (file_id, library_id),
        ).fetchone()
        if row is None:
            return Response(content=placeholder_jpeg(), media_type="image/jpeg")
        path = ensure_thumbnail(settings, row["relative_path"], row["sha256"], row["media_type"])
        if path is None:
            return Response(content=placeholder_jpeg(), media_type="image/jpeg", headers={"Cache-Control": "no-store"})
        return FileResponse(path, media_type="image/jpeg")

    @app.post("/api/worker/jobs/claim")
    def worker_claim(request: Request):
        _worker(request)
        conn = _db(request)
        job = claim_next(conn, _worker_name(request))
        if job is None:
            return Response(status_code=204)
        return {"job": _job_json(job)}

    @app.get("/api/worker/files/{file_id}/content")
    def worker_file(request: Request, file_id: str):
        _worker(request)
        if not ID_RE.fullmatch(file_id):
            raise HTTPException(status_code=404, detail="File not found.")
        conn = _db(request)
        _household, library_id = library_ids(settings)
        row = conn.execute(
            "SELECT * FROM files WHERE id = ? AND library_id = ? AND missing = 0",
            (file_id, library_id),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="File not found.")
        try:
            from keeper.media_path import resolve_media_path

            path = resolve_media_path(settings, row["relative_path"])
        except PathSafetyError as exc:
            raise HTTPException(status_code=404, detail="File not found.") from exc
        if not path.is_file():
            raise HTTPException(status_code=404, detail="File not found.")
        return FileResponse(
            path,
            filename=Path(row["relative_path"]).name,
            media_type="application/octet-stream",
            headers={"X-Content-SHA256": row["sha256"]},
        )

    @app.post("/api/worker/jobs/{job_id}/result")
    def worker_result(request: Request, job_id: str, body: CaptionIn):
        _worker(request)
        if not ID_RE.fullmatch(job_id):
            raise HTTPException(status_code=404, detail="Job not found.")
        conn = _db(request)
        job = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if job is None:
            raise HTTPException(status_code=404, detail="Job not found.")
        file_row = conn.execute("SELECT extension FROM files WHERE id = ?", (job["file_id"],)).fetchone()
        try:
            suggested = safe_filename(body.suggested_filename, file_row["extension"] if file_row else ".jpg")
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="Suggested filename is not usable.") from exc
        confidence = body.confidence
        if confidence is not None:
            confidence = max(0.0, min(1.0, float(confidence)))
        try:
            complete_job(
                conn,
                job_id,
                _worker_name(request),
                {
                    "description": body.description.strip(),
                    "suggested_filename": suggested,
                    "model": body.model,
                    "tags": [tag.strip()[:40] for tag in body.tags if tag.strip()],
                    "detected_text": body.detected_text.strip(),
                    "confidence": confidence,
                },
            )
        except InvalidState as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        apply_caption(
            conn,
            job["file_id"],
            body.description,
            suggested,
            body.model,
            tags=", ".join(tag.strip()[:40] for tag in body.tags if tag.strip()),
            detected_text=body.detected_text.strip(),
            confidence=confidence,
        )
        return {"status": "done"}

    @app.get("/api/worker/style")
    def worker_style(request: Request):
        _worker(request)
        conn = _db(request)
        household_id, library_id = library_ids(settings)
        return style_for_prompt(conn, household_id, library_id)

    @app.post("/api/worker/jobs/{job_id}/fail")
    def worker_fail(request: Request, job_id: str, body: FailIn):
        _worker(request)
        if not ID_RE.fullmatch(job_id):
            raise HTTPException(status_code=404, detail="Job not found.")
        conn = _db(request)
        try:
            fail_job(conn, job_id, _worker_name(request), body.error.strip())
        except InvalidState as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"status": "failed"}

    app.mount("/static", StaticFiles(directory=str(WEB / "static")), name="static")
    return app


def create_default_app() -> FastAPI:
    return create_app(load_settings())


def _db(request: Request):
    if not hasattr(request.state, "conn"):
        request.state.conn = connect(request.app.state.settings.database_path)
    return request.state.conn


def _session_csrf(request: Request) -> str | None:
    return read_session(request.app.state.settings.session_secret, request.cookies.get("keeper_session"))


def _require(request: Request) -> bool:
    csrf = _session_csrf(request)
    if not csrf:
        return False
    request.state.csrf = csrf
    request.state.signed_in = True
    return True


def _worker(request: Request) -> None:
    header = request.headers.get("authorization", "")
    token = header[7:] if header.lower().startswith("bearer ") else ""
    if not tokens_equal(token, request.app.state.settings.worker_token):
        raise HTTPException(status_code=401, detail="Worker token was not accepted.")


def _worker_name(request: Request) -> str:
    name = request.headers.get("x-worker-name", "money").strip() or "money"
    if not WORKER_NAME_RE.fullmatch(name):
        return "worker"
    return name


def _act(request: Request, proposal_id: str, csrf: str, action: str):
    if not _require(request):
        return RedirectResponse("/login", status_code=303)
    if not tokens_equal(csrf, request.state.csrf):
        return _forbidden(request)
    if not ID_RE.fullmatch(proposal_id):
        return _missing(request)
    conn = _db(request)
    settings = request.app.state.settings
    try:
        if action == "approve":
            approve(conn, settings, proposal_id, actor="dashboard")
            notice = "applied"
        elif action == "apply":
            apply_approved(conn, settings, proposal_id, actor="dashboard")
            notice = "retry"
        elif action == "reject":
            reject(conn, proposal_id, actor="dashboard")
            notice = "rejected"
        elif action == "undo":
            undo(conn, settings, proposal_id, actor="dashboard")
            notice = "undone"
        elif action == "reopen":
            reopen(conn, proposal_id, actor="dashboard")
            notice = "reopened"
        else:
            return _missing(request)
    except NotApproved:
        notice_error = "not_approved"
    except HashMismatch:
        notice_error = "hash"
    except OutputConflict:
        notice_error = "conflict"
    except SourceChanged:
        notice_error = "changed"
    except (InvalidState, KeeperError):
        notice_error = "state"
    else:
        return RedirectResponse(f"/proposals/{proposal_id}?notice={notice}", status_code=303)
    return RedirectResponse(f"/proposals/{proposal_id}?error={notice_error}", status_code=303)


def _render(request: Request, name: str, extra: dict, status_code: int = 200):
    settings: Settings = request.app.state.settings
    household = settings.household_name
    try:
        if (settings.data_dir / "instance.json").exists() and hasattr(request.state, "conn"):
            household_id, _library = library_ids(settings)
            row = request.state.conn.execute(
                "SELECT name FROM households WHERE id = ?",
                (household_id,),
            ).fetchone()
            if row:
                household = row["name"]
    except (OSError, json.JSONDecodeError, KeyError):
        pass
    context = {
        "csrf": getattr(request.state, "csrf", ""),
        "signed_in": bool(getattr(request.state, "signed_in", False)),
        "household_name": household,
        "version": __version__,
        "channel": settings.channel,
        "notice": _notice(request),
        "error": ERRORS.get(request.query_params.get("error", ""), ""),
        "refresh": False,
        "login_csrf": "",
    }
    context.update(extra)
    if extra.get("error"):
        context["error"] = extra["error"]
    return TEMPLATES.TemplateResponse(request, name, context, status_code=status_code)


def _forbidden(request: Request):
    return _render(
        request,
        "error.html",
        {"message": "The form token was missing or stale. Reload the page and try again."},
        status_code=403,
    )


def _missing(request: Request):
    return _render(request, "error.html", {"message": "That page is not here."}, status_code=404)


def _notice(request: Request) -> str:
    code = request.query_params.get("notice", "")
    if code == "bulk":
        done = _bounded(request.query_params.get("done"))
        failed = _bounded(request.query_params.get("failed"))
        return (
            f"Finished {done}. {failed} could not be completed. "
            "Each copy was checked against its original, and each one was logged."
        )
    return NOTICES.get(code, "")


def _bounded(raw) -> int:
    try:
        return max(0, min(int(raw), 10000))
    except (TypeError, ValueError):
        return 0


def _proposal_filters(status: str, media_type: str, confidence: str, dupes: str, needs: str) -> dict:
    return {
        "status": status if status in PROPOSAL_STATES else "pending",
        "type": media_type if media_type in MEDIA_TYPES else "",
        "confidence": confidence if confidence in {"", "high", "review"} else "",
        "dupes": dupes if dupes in {"", "exact", "near", "any", "none"} else "",
        "needs": needs == "1",
    }


def _page(value: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return 1
    return max(1, min(number, 10000))


def _job_json(job) -> dict:
    return {
        "id": job["job_id"],
        "kind": job["kind"],
        "file": {
            "id": job["file_id"],
            "relative_path": job["relative_path"],
            "sha256": job["sha256"],
            "media_type": job["media_type"],
            "size": job["size_bytes"],
            "width": job["width"],
            "height": job["height"],
            "exif_datetime": job["exif_datetime"],
            "extension": job["extension"],
        },
    }


def write_login_failure(settings: Settings) -> None:
    try:
        conn = connect(settings.database_path)
        try:
            household_id, library_id = library_ids(settings)
            write_audit(
                conn,
                household_id=household_id,
                library_id=library_id,
                actor="dashboard",
                action="auth.login_failed",
                detail={},
            )
        finally:
            conn.close()
    except (OSError, json.JSONDecodeError, KeyError):
        log_event(log, logging.WARNING, "Login failed before the database was ready", "auth.login_failed")
