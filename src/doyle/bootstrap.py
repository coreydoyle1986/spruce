"""Create the first Spruce account from a bootstrap file used by carried-over tests."""

import json

from spruce.store import create_user, open_store, user_count


def consume_bootstrap(settings) -> None:
    path = getattr(settings, "bootstrap_path", None)
    if path is None or not path.is_file():
        return
    payload = json.loads(path.read_text(encoding="utf-8"))
    conn = open_store(settings.database_path)
    try:
        if user_count(conn) == 0:
            create_user(conn, payload["username"], payload["password"])
    finally:
        conn.close()
    path.unlink(missing_ok=True)
