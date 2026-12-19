"""Where discarded files are parked. New moves use .spruce-trash.

An older .doyle-trash folder is still skipped and can be restored from history.
"""

from pathlib import Path

TRASH_NAME = ".spruce-trash"
LEGACY_TRASH_NAME = ".doyle-trash"
TRASH_NAMES = frozenset({TRASH_NAME, LEGACY_TRASH_NAME})


def in_trash(path) -> bool:
    return any(part in TRASH_NAMES for part in Path(path).parts)


def trash_dir(root: Path) -> Path:
    return Path(root) / TRASH_NAME
