import logging
import threading
from pathlib import Path

from keeper.config import Settings
from keeper.db import connect
from keeper.logging_setup import log_event
from keeper.scan import scan_library
from keeper.tmdb import HttpTmdbClient

log = logging.getLogger("keeper.runner")


class ScanRunner:
    def __init__(self):
        self._lock = threading.Lock()
        self.thread: threading.Thread | None = None
        self._cancel = threading.Event()

    def running(self) -> bool:
        return self.thread is not None and self.thread.is_alive()

    def request_cancel(self) -> None:
        self._cancel.set()

    def start(
        self,
        settings: Settings,
        tmdb=None,
        scope: str = "",
        tool: str = "",
        thumb_cache: Path | None = None,
        fresh: bool = False,
    ) -> bool:
        with self._lock:
            if self.running():
                return False
            self.thread = None
            self._cancel.clear()
            self.thread = threading.Thread(
                target=_run,
                args=(settings, tmdb, scope, tool, self._cancel, thumb_cache, fresh),
                name="keeper-scan",
                daemon=True,
            )
            self.thread.start()
            return True


def _record_failed_scan(conn, settings: Settings, scope: str, tool: str, message: str) -> None:
    """Keep a scan that failed before it wrote its own row visible on the page."""
    from keeper.scan import ensure_instance
    from keeper.timeutil import utcnow

    try:
        ids = ensure_instance(conn, settings)
    except Exception:
        return
    latest = conn.execute(
        "SELECT id, status FROM scans WHERE library_id = ? ORDER BY started_at DESC, rowid DESC LIMIT 1",
        (ids["library_id"],),
    ).fetchone()
    now = utcnow()
    if latest is not None and latest["status"] == "running":
        conn.execute(
            "UPDATE scans SET status = 'failed', stage = 'failed', finished_at = ?, error = ? WHERE id = ?",
            (now, message, latest["id"]),
        )
        return
    if latest is not None and latest["status"] == "failed":
        return
    import uuid

    conn.execute(
        """
        INSERT INTO scans (
            id, household_id, library_id, status, stage, files_seen, files_total,
            files_hashed, scope, current_path, tool, started_at, finished_at, error
        ) VALUES (?, ?, ?, 'failed', 'failed', 0, 0, 0, ?, '', ?, ?, ?, ?)
        """,
        (str(uuid.uuid4()), ids["household_id"], ids["library_id"], scope, tool, now, now, message),
    )


def _database_scan_running(settings: Settings) -> bool:
    from keeper.db import connect as open_db
    from keeper.scan import ensure_instance, scan_is_running

    conn = open_db(settings.database_path)
    try:
        ids = ensure_instance(conn, settings)
        return scan_is_running(conn, ids["library_id"])
    except Exception:
        return False
    finally:
        conn.close()


def _run(
    settings: Settings,
    tmdb,
    scope: str = "",
    tool: str = "",
    cancel=None,
    thumb_cache: Path | None = None,
    fresh: bool = False,
) -> None:
    from keeper.migrate import migrate

    owns_client = False
    client = tmdb
    if client is None and settings.tmdb_api_key:
        client = HttpTmdbClient(settings.tmdb_api_key)
        owns_client = True
    conn = connect(settings.database_path)
    try:
        migrate(conn)
        summary = scan_library(
            conn,
            settings,
            tmdb=client,
            scope=scope,
            tool=tool,
            cancel=cancel,
            thumb_cache=thumb_cache,
            fresh=fresh,
        )
        log_event(
            log,
            logging.INFO,
            "Background scan finished",
            "scan.completed",
            files_seen=summary.files_seen,
            proposals_created=summary.proposals_created,
        )
    except Exception as exc:
        message = (str(exc).strip() or exc.__class__.__name__)[:400]
        _record_failed_scan(conn, settings, scope, tool, message)
        log_event(log, logging.ERROR, "Background scan failed", "scan.failed", error=message)
    finally:
        conn.close()
        if owns_client and client is not None:
            client.close()
