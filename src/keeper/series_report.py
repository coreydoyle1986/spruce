"""Dry-run the series each book would get, and the evidence behind it.

    python -m keeper.series_report /path/to/books
"""

import os
import sys
from pathlib import Path

from keeper.epub import book_relative_path, read_epub, settle_confidence
from keeper.series_id import evidence_lines, folder_clue


def load_book(path: Path, relative: str = "", *, online=None):
    """Read one book and ask the outside sources. Clustering happens after the whole library."""
    meta = read_epub(path)
    series, index = folder_clue(relative or path.name)
    if series:
        meta.folder_series = series
        meta.folder_index = index
    note = ""
    if online is not None:
        from keeper.epub import apply_hardcover, apply_open_library, apply_wikidata
        from keeper.hardcover import HardcoverUnreachable
        from keeper.openlibrary import OpenLibraryUnreachable
        from keeper.proposals import _open_library_hit
        from keeper.wikidata import WikidataUnreachable

        hc = online.get("hardcover")
        if hc is not None and (meta.title or meta.author):
            try:
                hc_hit = hc.lookup(title=meta.title, author=meta.author)
            except HardcoverUnreachable:
                hc_hit = None
                note = "Hardcover did not answer."
            if hc_hit is not None:
                apply_hardcover(meta, hc_hit)
        try:
            hit = _open_library_hit(online["openlibrary"], meta)
        except OpenLibraryUnreachable:
            hit = None
            note = "Open Library did not answer."
        if hit is not None:
            apply_open_library(meta, hit)
        try:
            wiki = online["wikidata"].lookup(title=meta.title, author=meta.author)
        except WikidataUnreachable:
            wiki = None
            meta.wiki_failed = True
            note = (note + " Wikidata returned 429." if note else "Wikidata returned 429.").strip()
        if wiki is not None:
            apply_wikidata(meta, wiki)
    settle_confidence(meta)
    if note:
        meta.notes.append(note)
    return meta


def format_book(relative: str, meta) -> str:
    dest = book_relative_path(meta)
    confidence = "high" if meta.series and not meta.needs_look else "review"
    evidence = "; ".join(evidence_lines(meta))
    note = next(
        (
            item
            for item in meta.notes
            if "did not answer" in item or "429" in item or "disagree on the year" in item
        ),
        "",
    )
    return (
        f"{relative}\n"
        f"  series: {meta.series or 'none'}\n"
        f"  index: {meta.series_index or 'none'}\n"
        f"  confidence: {confidence}\n"
        f"  target: {dest}\n"
        f"  evidence: {evidence}"
        + (f"\n  note: {note}" if note else "")
    )


def describe_book(path: Path, relative: str = "", *, online=None) -> str:
    meta = load_book(path, relative, online=online)
    return format_book(relative or path.name, meta)


def _hit_rates(metas: list) -> str:
    total = len(metas) or 1
    opf = sum(1 for meta in metas if meta.opf_series)
    isbn = sum(1 for meta in metas if meta.ol_series and meta.ol_isbn)
    library = sum(1 for meta in metas if meta.ol_series and not meta.ol_isbn)
    wiki = sum(1 for meta in metas if meta.wd_series)
    hardcover = sum(1 for meta in metas if meta.hc_series)
    filename_only = sum(
        1
        for meta in metas
        if meta.name_series and not meta.opf_series and not meta.ol_series and not meta.wd_series
    )
    def line(label: str, count: int) -> str:
        return f"  {label}: {count}/{len(metas)} ({count / total:.0%})"

    return "\n".join(
        [
            f"Hit rates ({len(metas)} books)",
            line("OPF", opf),
            line("Hardcover", hardcover),
            line("ISBN", isbn),
            line("Open Library", library),
            line("Wikidata", wiki),
            line("filename-only", filename_only),
        ]
    )


def report_tree(root: Path, *, online=None) -> str:
    root = Path(root)
    paths = sorted(path for path in root.rglob("*") if path.suffix.lower() == ".epub" and ".series-cache" not in path.parts)
    if not paths:
        return "No EPUB files."
    loaded = []
    for path in paths:
        relative = path.relative_to(root).as_posix()
        loaded.append((relative, load_book(path, relative, online=online)))
    from keeper.proposals import _unify_series_folders
    from keeper.series_id import corroborate_library

    metas = [meta for _relative, meta in loaded]
    _unify_series_folders(metas)
    corroborate_library(metas)
    blocks = [format_book(relative, meta) for relative, meta in loaded]
    blocks.append(_hit_rates([meta for _relative, meta in loaded]))
    return "\n\n".join(blocks)


def _cache_dir() -> Path:
    """Cache lives outside the library so a read-only NAS folder still works."""
    base = os.environ.get("DOYLE_DATA_DIR")
    root = Path(base) if base else Path.home() / ".cache" / "doyle"
    return root / "series-cache"


def _online_clients(cache: Path):
    from keeper.openlibrary import CachingOpenLibrary, HttpOpenLibrary
    from keeper.wikidata import CachingWikidata, HttpWikidata

    from keeper.hardcover import CachingHardcover, HttpHardcover, read_token

    clients = {
        "openlibrary": CachingOpenLibrary(cache, HttpOpenLibrary(min_interval=0.4)),
        "wikidata": CachingWikidata(cache, HttpWikidata(min_interval=0.4, timeout=8, retry_cap=5)),
    }
    token = read_token()
    if token:
        clients["hardcover"] = CachingHardcover(cache, HttpHardcover(token, min_interval=1.05))
    return clients


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    online = False
    if "--online" in args:
        online = True
        args = [arg for arg in args if arg != "--online"]
    if len(args) != 1:
        print("Usage: python -m keeper.series_report <folder> [--online]", file=sys.stderr)
        return 2
    root = Path(args[0])
    if not root.is_dir():
        print(f"That folder is not there: {root}", file=sys.stderr)
        return 1
    clients = None
    if online:
        clients = _online_clients(_cache_dir())
    try:
        print(report_tree(root, online=clients))
    finally:
        if clients is not None:
            clients["openlibrary"].close()
            clients["wikidata"].close()
            if clients.get("hardcover") is not None:
                clients["hardcover"].close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
