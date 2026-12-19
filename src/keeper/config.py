import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path

from keeper.errors import ConfigError

_PLACEHOLDER_BITS = ("replace-with", "change-me", "changeme", "your-token", "placeholder")
_ALL_INTERFACES = {"0.0.0.0", "::", "[::]", "*"}
_MIN_SECRET = 16


@dataclass(frozen=True)
class Settings:
    household_name: str
    household_id: str | None
    library_name: str
    library_id: str | None
    library_root: Path
    output_root: Path
    data_dir: Path
    dashboard_token: str
    worker_token: str
    session_secret: str
    tmdb_api_key: str | None
    channel: str
    listen_host: str
    port: int
    publish_addr: str
    enforce_library_readonly: bool
    allow_container_bind: bool
    near_dupe_threshold: int
    log_level: str
    cookie_secure: bool
    openlibrary_enabled: bool = True
    wikidata_enabled: bool = True

    @property
    def database_path(self) -> Path:
        return self.data_dir / "keeper.sqlite3"

    @property
    def version(self) -> str:
        from keeper import __version__

        return __version__


def load_settings(environ: dict[str, str] | None = None) -> Settings:
    env = os.environ if environ is None else environ
    library = _required_path(env, "KEEPER_LIBRARY_ROOT")
    output = _required_path(env, "KEEPER_OUTPUT_ROOT")
    data = _required_path(env, "KEEPER_DATA_DIR")
    dashboard = _secret(env, "KEEPER_DASHBOARD_TOKEN")
    worker = _secret(env, "KEEPER_WORKER_TOKEN")
    session = _secret(env, "KEEPER_SESSION_SECRET")
    if dashboard == worker or dashboard == session or worker == session:
        raise ConfigError("Dashboard token, worker token, and session secret must be three different values.")
    channel = env.get("KEEPER_CHANNEL", "stable").strip().lower()
    if channel not in {"stable", "dev"}:
        raise ConfigError("KEEPER_CHANNEL must be stable or dev.")
    listen = env.get("KEEPER_LISTEN_HOST", "127.0.0.1").strip()
    publish = env.get("KEEPER_PUBLISH_ADDR", "127.0.0.1").strip()
    allow_container = _flag(env, "KEEPER_ALLOW_CONTAINER_BIND")
    _check_publish(publish)
    if listen in _ALL_INTERFACES and not allow_container:
        raise ConfigError(
            "Refusing to listen on every interface. Use Docker Compose, which publishes the port on the NAS LAN address only."
        )
    try:
        port = int(env.get("KEEPER_PORT", "8480"))
    except ValueError as exc:
        raise ConfigError("KEEPER_PORT must be a number.") from exc
    if not 1 <= port <= 65535:
        raise ConfigError("KEEPER_PORT must be between 1 and 65535.")
    try:
        threshold = int(env.get("KEEPER_NEAR_DUPE_THRESHOLD", "10"))
    except ValueError as exc:
        raise ConfigError("KEEPER_NEAR_DUPE_THRESHOLD must be a number.") from exc
    if not 0 <= threshold <= 64:
        raise ConfigError("KEEPER_NEAR_DUPE_THRESHOLD must be between 0 and 64.")
    tmdb = env.get("TMDB_API_KEY", "").strip() or None
    if tmdb and _looks_placeholder(tmdb):
        raise ConfigError("TMDB_API_KEY still looks like a placeholder.")
    household_id = env.get("KEEPER_HOUSEHOLD_ID", "").strip() or None
    library_id = env.get("KEEPER_LIBRARY_ID", "").strip() or None
    return Settings(
        household_name=env.get("KEEPER_HOUSEHOLD_NAME", "Home").strip() or "Home",
        household_id=household_id,
        library_name=env.get("KEEPER_LIBRARY_NAME", "Main library").strip() or "Main library",
        library_id=library_id,
        library_root=library,
        output_root=output,
        data_dir=data,
        dashboard_token=dashboard,
        worker_token=worker,
        session_secret=session,
        tmdb_api_key=tmdb,
        channel=channel,
        listen_host=listen,
        port=port,
        publish_addr=publish,
        enforce_library_readonly=_flag(env, "KEEPER_ENFORCE_LIBRARY_READONLY"),
        allow_container_bind=allow_container,
        near_dupe_threshold=threshold,
        log_level=env.get("KEEPER_LOG_LEVEL", "INFO").strip() or "INFO",
        cookie_secure=_flag(env, "KEEPER_COOKIE_SECURE"),
        openlibrary_enabled=_openlibrary_enabled(env),
        wikidata_enabled=_wikidata_enabled(env),
    )


def _openlibrary_enabled(env: dict[str, str]) -> bool:
    raw = env.get("OPENLIBRARY_ENABLED", "1").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def _wikidata_enabled(env: dict[str, str]) -> bool:
    raw = env.get("WIKIDATA_ENABLED", "1").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def assert_roots(settings: Settings) -> None:
    library = settings.library_root
    output = settings.output_root
    if not library.is_dir():
        raise ConfigError(f"Library root does not exist or is not a directory: {library}")
    output.mkdir(parents=True, exist_ok=True)
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    lib = library.resolve()
    out = output.resolve()
    data = settings.data_dir.resolve()
    if lib == out or _nested(out, lib) or _nested(lib, out):
        raise ConfigError("The output folder must sit outside the original library.")
    if lib == data or _nested(data, lib) or _nested(lib, data):
        raise ConfigError("The data folder must sit outside the original library.")
    if settings.enforce_library_readonly:
        from keeper.libraries import libraries_for

        sources = [item for item in libraries_for(settings) if item.enabled and item.root.is_dir()]
        if sources and any(item.key for item in sources):
            for item in sources:
                if item.writable:
                    continue
                if item.kind == "photo" and item.dedupe_trash:
                    from keeper.logging_setup import log_event

                    log_event(
                        logging.getLogger("keeper.config"),
                        logging.INFO,
                        "Photos is mounted read-write for exact-duplicate trash only. Renames and other writes stay off.",
                        "photos.dedupe_trash",
                    )
                    continue
                assert_library_readonly(item.root)
        else:
            assert_library_readonly(lib)


def assert_library_readonly(root: Path) -> None:
    probe = root / ".keeper-write-probe"
    try:
        fd = os.open(probe, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except OSError:
        return
    os.close(fd)
    os.unlink(probe)
    raise ConfigError(
        "The original library is writable. Mount it read-only (:ro) so Keeper cannot change it."
    )


def _nested(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
    except ValueError:
        return False
    return path != parent


def _required_path(env: dict[str, str], name: str) -> Path:
    raw = env.get(name, "").strip()
    if not raw:
        raise ConfigError(f"{name} is required.")
    return Path(raw).expanduser()


def _secret(env: dict[str, str], name: str) -> str:
    value = env.get(name, "").strip()
    if len(value) < _MIN_SECRET or _looks_placeholder(value):
        raise ConfigError(
            f"{name} must be a random value at least {_MIN_SECRET} characters long. "
            "Generate one with: python -c \"import secrets; print(secrets.token_urlsafe(32))\""
        )
    return value


def _looks_placeholder(value: str) -> bool:
    lowered = value.lower()
    if lowered in {"secret", "password", "token", "changeme"}:
        return True
    return any(bit in lowered for bit in _PLACEHOLDER_BITS)


def _flag(env: dict[str, str], name: str) -> bool:
    return env.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def _check_publish(addr: str) -> None:
    if addr in _ALL_INTERFACES or not addr:
        raise ConfigError(
            "KEEPER_PUBLISH_ADDR cannot be 0.0.0.0 or every interface. "
            "Set it to this NAS's LAN address, for example 192.168.1.20, and do not forward the port on your router."
        )
    if not re.fullmatch(r"[A-Za-z0-9_.:-]+", addr):
        raise ConfigError("KEEPER_PUBLISH_ADDR contains unexpected characters.")
