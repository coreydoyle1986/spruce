import hashlib
import hmac
import secrets
import time


def tokens_equal(left: str, right: str) -> bool:
    if not isinstance(left, str) or not isinstance(right, str) or not left or not right:
        return False
    return hmac.compare_digest(left.encode(), right.encode())


def issue_session(secret: str, ttl_seconds: int = 12 * 60 * 60) -> tuple[str, str]:
    csrf = secrets.token_urlsafe(24)
    expires = int(time.time()) + ttl_seconds
    body = f"{expires}.{csrf}"
    signature = hmac.new(secret.encode(), body.encode(), hashlib.sha256).hexdigest()
    return f"{body}.{signature}", csrf


def read_session(secret: str, cookie: str | None) -> str | None:
    if not cookie or cookie.count(".") < 2:
        return None
    expires_text, csrf, signature = cookie.split(".", 2)
    if not expires_text.isdigit() or not csrf or not signature:
        return None
    body = f"{expires_text}.{csrf}"
    expected = hmac.new(secret.encode(), body.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature):
        return None
    if int(expires_text) < int(time.time()):
        return None
    return csrf


def new_login_csrf() -> str:
    return secrets.token_urlsafe(24)


class LoginGuard:
    """Slow down token guessing from other devices on the LAN."""

    def __init__(self, limit: int = 8, lock_seconds: int = 60):
        self.limit = limit
        self.lock_seconds = lock_seconds
        self._failures: dict[str, tuple[int, float]] = {}

    def allowed(self, key: str) -> bool:
        _count, locked_until = self._failures.get(key, (0, 0.0))
        return time.time() >= locked_until

    def record_failure(self, key: str) -> None:
        count, locked_until = self._failures.get(key, (0, 0.0))
        if time.time() >= locked_until:
            count = 0
        count += 1
        if count >= self.limit:
            self._failures[key] = (0, time.time() + self.lock_seconds)
        else:
            self._failures[key] = (count, 0.0)

    def record_success(self, key: str) -> None:
        self._failures.pop(key, None)
