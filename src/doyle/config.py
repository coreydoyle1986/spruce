"""Map the previous settings loader onto Spruce so carried-over tests can boot."""

from pathlib import Path

from spruce.config import Settings, load_settings as spruce_load


def load_settings(environ: dict) -> Settings:
    data = environ.get("DOYLE_DATA_DIR") or environ.get("SPRUCE_DATA_DIR") or "./data"
    secret = environ.get("DOYLE_SESSION_SECRET") or environ.get("SPRUCE_SESSION_SECRET") or ("s" * 32)
    mapped = {
        "SPRUCE_DATA_DIR": data,
        "SPRUCE_SESSION_SECRET": secret,
        "SPRUCE_LISTEN_HOST": environ.get("DOYLE_LISTEN_HOST", "127.0.0.1"),
        "SPRUCE_BIND_ADDR": environ.get("DOYLE_PUBLISH_ADDR", "127.0.0.1"),
        "SPRUCE_PORT": environ.get("SPRUCE_PORT", "8490"),
        "KEEPER_LIBRARY_ROOT": environ.get("KEEPER_LIBRARY_ROOT", str(Path(data) / "library-root")),
        "KEEPER_OUTPUT_ROOT": environ.get("KEEPER_OUTPUT_ROOT", str(Path(data) / "output")),
        "KEEPER_DATA_DIR": environ.get("KEEPER_DATA_DIR", str(Path(data) / "keeper")),
    }
    settings = spruce_load(mapped)
    settings.bootstrap_path = Path(data) / "bootstrap.json"
    return settings
