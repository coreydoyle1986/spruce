import os
from pathlib import Path

from keeper.errors import PathSafetyError


def resolve_under(root: Path, relative: str) -> Path:
    """Resolve a relative path and require it to stay inside root.

    Symlinks are followed. A link that points outside root is rejected.
    """
    if not isinstance(relative, str):
        raise PathSafetyError("Path must be a string.")
    rel = relative.replace("\\", "/").strip()
    if not rel or rel.startswith("/") or rel.startswith("~") or ":" in rel.split("/")[0]:
        raise PathSafetyError("Path must stay inside the configured folder.")
    if "\x00" in rel:
        raise PathSafetyError("Path must stay inside the configured folder.")
    parts = tuple(piece for piece in rel.split("/") if piece != "")
    if not parts or any(piece in {".", ".."} for piece in parts):
        raise PathSafetyError("Path must stay inside the configured folder.")
    root_resolved = root.resolve()
    current = root_resolved
    for piece in parts:
        current = current / piece
        if current.is_symlink():
            raise PathSafetyError("Refusing to follow a symlink.")
    candidate = current.resolve()
    if candidate == root_resolved or not candidate.is_relative_to(root_resolved):
        raise PathSafetyError("Path must stay inside the configured folder.")
    return candidate


def casefold_relative(root: Path, relative: str) -> str:
    """Use the on-disk spelling of each folder. movies and Movies are the same place."""
    current = root
    parts = []
    for piece in str(relative or "").replace("\\", "/").split("/"):
        if not piece or piece in {".", ".."}:
            continue
        found = piece
        if current.is_dir():
            try:
                children = list(current.iterdir())
            except OSError:
                children = []
            for child in children:
                if child.name.casefold() == piece.casefold():
                    found = child.name
                    break
        parts.append(found)
        current = current / found
    return "/".join(parts)


def relative_posix(root: Path, path: Path) -> str:
    resolved_root = root.resolve()
    resolved = path.resolve()
    if not resolved.is_relative_to(resolved_root) or resolved == resolved_root:
        raise PathSafetyError("Path must stay inside the configured folder.")
    return resolved.relative_to(resolved_root).as_posix()


def open_library_file(root: Path, relative: str):
    """Open an original file for reading only."""
    path = resolve_under(root, relative)
    if path.is_symlink():
        raise PathSafetyError("Refusing to follow a symlink in the library.")
    return path.open("rb")


def unlink_output(output_root: Path, path: Path) -> None:
    root = output_root.resolve()
    resolved = path.resolve()
    if resolved == root or not resolved.is_relative_to(root):
        raise PathSafetyError("Refusing to delete a file outside the output folder.")
    if not resolved.is_file():
        raise PathSafetyError("Refusing to delete something that is not a file.")
    resolved.unlink()


def prune_empty_dirs(output_root: Path, start: Path) -> None:
    root = output_root.resolve()
    current = start.resolve()
    if current.is_file():
        current = current.parent
    while current != root and current.is_relative_to(root):
        try:
            next_up = current.parent
            if any(current.iterdir()):
                break
            current.rmdir()
        except OSError:
            break
        current = next_up


def assert_not_library_write(library_root: Path, path: Path) -> None:
    """Belt check used before any delete or create. Raises if path is in the library."""
    try:
        resolved = path.resolve()
        root = library_root.resolve()
    except OSError as exc:
        raise PathSafetyError("Could not check the path.") from exc
    if resolved == root or resolved.is_relative_to(root):
        raise PathSafetyError("Refusing to write inside the original library.")


def directory_is_writable(root: Path) -> bool:
    probe = root / ".keeper-write-probe"
    try:
        fd = os.open(probe, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except OSError:
        return False
    os.close(fd)
    os.unlink(probe)
    return True
