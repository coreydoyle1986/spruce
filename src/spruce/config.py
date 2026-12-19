"""Spruce settings. Library folders can also be saved later from Settings."""

import os
import secrets
from dataclasses import dataclass
from pathlib import Path

from keeper.config import Settings as KeeperSettings
from keeper.errors import ConfigError

_PLACEHOLDERS = ("replace-with", "change-me", "changeme", "your-token", "placeholder")
_ALL = {"0.0.0.0", "::", "[::]", "*"}


@dataclass
class Settings:
    data_dir: Path
    session_secret: str
    listen_host: str
    port: int
    publish_addr: str
    allow_container_bind: bool
    cookie_secure: bool
    timezone: str
    keeper: KeeperSettings
    desktop: bool = False

    @property
    def database_path(self) -> Path:
        return self.data_dir / "spruce.sqlite3"


def load_settings(environ: dict[str, str] | None = None) -> Settings:
    env = os.environ if environ is None else environ
    data = Path(env.get("SPRUCE_DATA_DIR") or env.get("KEEPER_DATA_DIR") or "./data").expanduser()
    data.mkdir(parents=True, exist_ok=True)
    secret = (env.get("SPRUCE_SESSION_SECRET") or env.get("KEEPER_SESSION_SECRET") or "").strip()
    if len(secret) < 16 or _placeholder(secret):
        secret_path = data / "session.secret"
        if secret_path.is_file():
            secret = secret_path.read_text(encoding="utf-8").strip()
        else:
            secret = secrets.token_urlsafe(32)
            secret_path.write_text(secret + "\n", encoding="utf-8")
            secret_path.chmod(0o600)
    listen = (env.get("SPRUCE_LISTEN_HOST") or env.get("KEEPER_LISTEN_HOST") or "127.0.0.1").strip()
    publish = (env.get("SPRUCE_BIND_ADDR") or env.get("KEEPER_BIND_ADDR") or "127.0.0.1").strip()
    allow = _flag(env, "SPRUCE_ALLOW_CONTAINER_BIND") or _flag(env, "KEEPER_ALLOW_CONTAINER_BIND")
    if listen in _ALL and not allow:
        raise ConfigError("Refusing to listen on every interface. Use Docker Compose on the NAS LAN address.")
    if publish in _ALL:
        raise ConfigError("SPRUCE_BIND_ADDR cannot be 0.0.0.0. Use the NAS LAN address.")
    try:
        port = int(env.get("SPRUCE_PORT") or env.get("KEEPER_PORT") or "8490")
    except ValueError as exc:
        raise ConfigError("SPRUCE_PORT must be a number.") from exc
    library_root = Path(env.get("KEEPER_LIBRARY_ROOT") or ("/libraries" if Path("/libraries").is_dir() else data / "library-root")).expanduser()
    output_root = Path(env.get("KEEPER_OUTPUT_ROOT") or (data / "output")).expanduser()
    library_root.mkdir(parents=True, exist_ok=True)
    output_root.mkdir(parents=True, exist_ok=True)
    token = secrets.token_urlsafe(24)
    worker = secrets.token_urlsafe(24)
    keeper = KeeperSettings(
        household_name=env.get("SPRUCE_HOUSEHOLD_NAME", "Home").strip() or "Home",
        household_id=None,
        library_name="Spruce",
        library_id=None,
        library_root=library_root,
        output_root=output_root,
        data_dir=data / "keeper",
        dashboard_token=token,
        worker_token=worker,
        session_secret=secret,
        tmdb_api_key=(env.get("TMDB_API_KEY") or "").strip() or None,
        channel="stable",
        listen_host=listen,
        port=port,
        publish_addr=publish,
        enforce_library_readonly=False,
        allow_container_bind=allow,
        near_dupe_threshold=10,
        log_level=env.get("SPRUCE_LOG_LEVEL", "INFO").strip() or "INFO",
        cookie_secure=_flag(env, "SPRUCE_COOKIE_SECURE"),
        openlibrary_enabled=env.get("OPENLIBRARY_ENABLED", "1").strip().lower() not in {"0", "false", "no", "off"},
        wikidata_enabled=env.get("WIKIDATA_ENABLED", "1").strip().lower() not in {"0", "false", "no", "off"},
    )
    keeper.data_dir.mkdir(parents=True, exist_ok=True)
    return Settings(
        data_dir=data,
        session_secret=secret,
        listen_host=listen,
        port=port,
        publish_addr=publish,
        allow_container_bind=allow,
        cookie_secure=_flag(env, "SPRUCE_COOKIE_SECURE"),
        timezone=env.get("SPRUCE_TIMEZONE", "UTC").strip() or "UTC",
        keeper=keeper,
        desktop=_flag(env, "SPRUCE_DESKTOP"),
    )


def _flag(env: dict[str, str], name: str) -> bool:
    return env.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def _placeholder(value: str) -> bool:
    lowered = value.lower()
    return any(bit in lowered for bit in _PLACEHOLDERS)
