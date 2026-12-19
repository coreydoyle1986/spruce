"""Spruce accounts, sessions, and saved settings. SQL is always parameterized."""

import hashlib
import hmac
import secrets
import sqlite3
from pathlib import Path

from argon2 import PasswordHasher
from argon2.exceptions import VerificationError, VerifyMismatchError

from keeper.db import connect
from keeper.timeutil import utcnow

_hasher = PasswordHasher()

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    csrf_token TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (user_id) REFERENCES users(id)
);
CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS login_guard (
    key TEXT PRIMARY KEY,
    failures INTEGER NOT NULL,
    locked_until REAL NOT NULL
);
"""


def open_store(path: Path) -> sqlite3.Connection:
    conn = connect(path)
    conn.executescript(SCHEMA)
    return conn


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return bool(_hasher.verify(password_hash, password))
    except (VerifyMismatchError, VerificationError):
        return False


def user_count(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT COUNT(*) FROM users").fetchone()[0])


def create_user(conn: sqlite3.Connection, username: str, password: str) -> str:
    user_id = secrets.token_hex(16)
    conn.execute(
        "INSERT INTO users (id, username, password_hash, created_at) VALUES (?, ?, ?, ?)",
        (user_id, username, hash_password(password), utcnow()),
    )
    return user_id


def user_by_name(conn: sqlite3.Connection, username: str):
    return conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()


def user_by_id(conn: sqlite3.Connection, user_id: str):
    return conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()


def create_session(conn: sqlite3.Connection, user_id: str) -> tuple[str, str]:
    session_id = secrets.token_urlsafe(32)
    csrf = secrets.token_urlsafe(24)
    conn.execute(
        "INSERT INTO sessions (id, user_id, csrf_token, created_at) VALUES (?, ?, ?, ?)",
        (session_id, user_id, csrf, utcnow()),
    )
    return session_id, csrf


def session_row(conn: sqlite3.Connection, session_id: str):
    if not session_id:
        return None
    return conn.execute(
        """
        SELECT sessions.id, sessions.csrf_token, users.id AS user_id, users.username
        FROM sessions JOIN users ON users.id = sessions.user_id
        WHERE sessions.id = ?
        """,
        (session_id,),
    ).fetchone()


def delete_session(conn: sqlite3.Connection, session_id: str) -> None:
    conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))


def get_setting(conn: sqlite3.Connection, key: str, default: str = "") -> str:
    row = conn.execute("SELECT value FROM app_settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def put_setting(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO app_settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


def login_allowed(conn: sqlite3.Connection, key: str) -> bool:
    import time

    row = conn.execute("SELECT locked_until FROM login_guard WHERE key = ?", (key,)).fetchone()
    return row is None or time.time() >= float(row["locked_until"])


def record_login_failure(conn: sqlite3.Connection, key: str, limit: int = 8, lock_seconds: int = 60) -> None:
    import time

    row = conn.execute("SELECT failures, locked_until FROM login_guard WHERE key = ?", (key,)).fetchone()
    failures = 0 if row is None or time.time() >= float(row["locked_until"]) else int(row["failures"])
    failures += 1
    locked = time.time() + lock_seconds if failures >= limit else 0
    conn.execute(
        """
        INSERT INTO login_guard (key, failures, locked_until) VALUES (?, ?, ?)
        ON CONFLICT(key) DO UPDATE SET failures = excluded.failures, locked_until = excluded.locked_until
        """,
        (key, 0 if locked else failures, locked),
    )


def clear_login_failures(conn: sqlite3.Connection, key: str) -> None:
    conn.execute("DELETE FROM login_guard WHERE key = ?", (key,))


def sign_session(secret: str, session_id: str) -> str:
    signature = hmac.new(secret.encode(), session_id.encode(), hashlib.sha256).hexdigest()
    return f"{session_id}.{signature}"


def read_signed_session(secret: str, cookie: str | None) -> str:
    if not cookie or cookie.count(".") != 1:
        return ""
    session_id, signature = cookie.split(".", 1)
    expected = hmac.new(secret.encode(), session_id.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature):
        return ""
    return session_id
