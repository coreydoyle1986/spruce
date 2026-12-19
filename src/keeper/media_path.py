"""Open a catalogued file in whichever library folder actually holds it."""

from pathlib import Path

from keeper.paths import assert_not_library_write, resolve_under
from keeper.plex_apply import inside_relative, library_for_path


def resolve_media_path(settings, relative: str) -> Path:
    """Resolve a stored relative path, including a library that is not under the shared root."""
    library = library_for_path(settings, relative)
    if library is not None and library.key:
        return resolve_under(library.root, inside_relative(library, relative))
    return resolve_under(settings.library_root, relative)


def assert_not_media_write(settings, path: Path) -> None:
    """Refuse a write inside the shared library root or any named library folder."""
    from keeper.libraries import libraries_for

    assert_not_library_write(settings.library_root, path)
    for library in libraries_for(settings):
        if library.key:
            assert_not_library_write(library.root, path)
