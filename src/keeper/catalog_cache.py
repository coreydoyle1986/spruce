"""Disk cache stamps for catalog lookups.

A miss from an older app version is ignored. A miss from this version expires
after a week so a temporary failure is not permanent.
"""

import time

CACHE_VERSION = 4
MISS_TTL_SECONDS = 7 * 24 * 60 * 60


def stamp(payload: dict, *, app_version: str) -> dict:
    payload["cache_version"] = CACHE_VERSION
    payload["app_version"] = app_version
    payload["cached_at"] = time.time()
    return payload


def usable(saved: dict, *, app_version: str, require_cover: bool = False) -> bool:
    """True when this file is still worth trusting."""
    if not isinstance(saved, dict) or "found" not in saved:
        return False
    if saved.get("found"):
        if require_cover and "cover_url" not in saved:
            return False
        version = saved.get("cache_version")
        # Unstamped fixture files stay readable. A stamped row from before the
        # multi-series catalog cache is fetched again.
        return version is None or version == CACHE_VERSION
    if saved.get("app_version") != app_version:
        return False
    try:
        age = time.time() - float(saved.get("cached_at") or 0)
    except (TypeError, ValueError):
        return False
    return 0 <= age <= MISS_TTL_SECONDS
