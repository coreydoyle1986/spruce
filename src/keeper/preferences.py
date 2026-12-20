"""Persisted Spruce preferences. Missing file means the defaults."""

from __future__ import annotations

import json
from pathlib import Path

SUBTITLE_CHOICES = (
    ("en", "English"),
    ("es", "Spanish"),
    ("fr", "French"),
    ("de", "German"),
    ("it", "Italian"),
    ("pt", "Portuguese"),
    ("ja", "Japanese"),
    ("zh", "Chinese"),
    ("ko", "Korean"),
    ("nl", "Dutch"),
    ("ru", "Russian"),
    ("all", "Keep all"),
)
_CODES = {code for code, _label in SUBTITLE_CHOICES}


def preferences_path(data_dir) -> Path:
    return Path(data_dir) / "preferences.json"


def read_preferences(data_dir) -> dict:
    path = preferences_path(data_dir)
    if not path.is_file():
        return {"subtitle_language": "en"}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"subtitle_language": "en"}
    if not isinstance(payload, dict):
        return {"subtitle_language": "en"}
    language = str(payload.get("subtitle_language") or "en").strip().casefold()
    if language not in _CODES:
        language = "en"
    return {"subtitle_language": language}


def write_preferences(data_dir, payload: dict) -> dict:
    current = read_preferences(data_dir)
    language = str(payload.get("subtitle_language") or current["subtitle_language"]).strip().casefold()
    if language not in _CODES:
        language = "en"
    saved = {"subtitle_language": language}
    path = preferences_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(saved, indent=2) + "\n", encoding="utf-8")
    return saved


def subtitle_language(settings) -> str:
    data_dir = getattr(settings, "data_dir", None)
    if data_dir is None:
        return "en"
    return read_preferences(data_dir)["subtitle_language"]
