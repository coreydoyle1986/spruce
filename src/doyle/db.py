"""Carried-over tests import the shared SQLite connector from here."""

from contextlib import contextmanager

from keeper.db import connect


@contextmanager
def open_db(settings):
    if hasattr(settings, "keeper"):
        path = settings.keeper.database_path
    elif hasattr(settings, "database_path"):
        path = settings.database_path
    else:
        path = settings
    conn = connect(path)
    try:
        yield conn
    finally:
        conn.close()


__all__ = ["connect", "open_db"]
