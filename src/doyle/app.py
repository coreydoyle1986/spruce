"""Small helpers carried over from the previous library UI tests."""

from spruce.app import create_app as _spruce_app


def create_app(settings, http=None, keeper_settings=None):
    if keeper_settings is not None:
        settings.keeper = keeper_settings
    return _spruce_app(settings)


def _fresh_notice(notice: str, scan) -> str:
    if notice == "A scan is already running." and (scan is None or scan["status"] != "running"):
        return ""
    return notice


def _sweep_empty(settings, conn, actor: str, key: str) -> int:
    from keeper.empty_folders import empty_libraries, find_empty_folders, trash_empty_folders
    from keeper.plex_apply import trash_duplicate_show_shells

    found = []
    for library in empty_libraries(settings, key):
        prefix = f"{library.key}/" if library.key else ""
        for row in find_empty_folders(library.root, kind=library.kind):
            found.append({**row, "path": prefix + row["relative"]})
    moved = 0
    if found:
        moved, _undo = trash_empty_folders(settings, conn, actor, [item["path"] for item in found], found)
    if key in {"tv", "all", ""}:
        moved += trash_duplicate_show_shells(settings, conn, actor)
    return moved
