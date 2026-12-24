"""Old movie folders that kept a Subs directory after the video was renamed."""

import os
import re
import uuid
from pathlib import Path, PurePosixPath

from keeper.media_parse import parse_media_filename
from keeper.proposals import _segment_key, library_inside
from keeper.samples import is_sample_path

_VIDEO = {".mkv", ".mp4", ".avi", ".m4v", ".mov", ".ts", ".wmv"}
_SUB = {".srt", ".sub", ".idx", ".ass", ".ssa", ".vtt"}
_SYSTEM_DIRS = {"@eadir", "#recycle", "@tmp", ".trash", ".trash-1000"}
_LANG = {
    "english": "en",
    "eng": "en",
    "french": "fr",
    "fre": "fr",
    "fra": "fr",
    "spanish": "es",
    "spa": "es",
    "german": "de",
    "ger": "de",
    "deu": "de",
    "italian": "it",
    "ita": "it",
    "japanese": "ja",
    "jpn": "ja",
    "chinese": "zh",
    "chi": "zh",
    "zho": "zh",
    "portuguese": "pt",
    "por": "pt",
    "russian": "ru",
    "rus": "ru",
    "korean": "ko",
    "kor": "ko",
    "dutch": "nl",
    "nld": "nl",
    "dut": "nl",
    "polish": "pl",
    "pol": "pl",
    "swedish": "sv",
    "swe": "sv",
    "danish": "da",
    "dan": "da",
    "norwegian": "no",
    "nor": "no",
    "nob": "nb",
    "nno": "nn",
    "finnish": "fi",
    "fin": "fi",
    "arabic": "ar",
    "ara": "ar",
    "hindi": "hi",
    "hin": "hi",
    "turkish": "tr",
    "tur": "tr",
    "indonesian": "id",
    "ind": "id",
    "vietnamese": "vi",
    "vie": "vi",
    "hebrew": "he",
    "heb": "he",
    "ukrainian": "uk",
    "ukr": "uk",
    "greek": "el",
    "ell": "el",
    "gre": "el",
    "thai": "th",
    "tha": "th",
    "czech": "cs",
    "ces": "cs",
    "cze": "cs",
    "estonian": "et",
    "est": "et",
    "croatian": "hr",
    "hrv": "hr",
    "hungarian": "hu",
    "hun": "hu",
    "icelandic": "is",
    "isl": "is",
    "ice": "is",
    "lithuanian": "lt",
    "lit": "lt",
    "latvian": "lv",
    "lav": "lv",
    "malay": "ms",
    "msa": "ms",
    "may": "ms",
    "romanian": "ro",
    "ron": "ro",
    "rum": "ro",
    "slovak": "sk",
    "slk": "sk",
    "slo": "sk",
    "slovenian": "sl",
    "slv": "sl",
    "serbian": "sr",
    "srp": "sr",
    "bulgarian": "bg",
    "bul": "bg",
    "catalan": "ca",
    "cat": "ca",
    "filipino": "tl",
    "fil": "tl",
    "tagalog": "tl",
    "tgl": "tl",
    "tamil": "ta",
    "tam": "ta",
    "telugu": "te",
    "tel": "te",
    "bengali": "bn",
    "ben": "bn",
    "urdu": "ur",
    "urd": "ur",
    "persian": "fa",
    "fas": "fa",
    "per": "fa",
    "malayalam": "ml",
    "mal": "ml",
    "kannada": "kn",
    "kan": "kn",
    "marathi": "mr",
    "mar": "mr",
    "gujarati": "gu",
    "guj": "gu",
    "punjabi": "pa",
    "pan": "pa",
    "burmese": "my",
    "mya": "my",
    "bur": "my",
    "khmer": "km",
    "khm": "km",
    "lao": "lo",
    "georgian": "ka",
    "kat": "ka",
    "geo": "ka",
    "armenian": "hy",
    "hye": "hy",
    "arm": "hy",
    "azerbaijani": "az",
    "aze": "az",
    "kazakh": "kk",
    "kaz": "kk",
    "uzbek": "uz",
    "uzb": "uz",
    "mongolian": "mn",
    "mon": "mn",
    "nepali": "ne",
    "nep": "ne",
    "sinhala": "si",
    "sin": "si",
    "bosnian": "bs",
    "bos": "bs",
    "macedonian": "mk",
    "mkd": "mk",
    "mac": "mk",
    "albanian": "sq",
    "sqi": "sq",
    "alb": "sq",
    "basque": "eu",
    "eus": "eu",
    "baq": "eu",
    "galician": "gl",
    "glg": "gl",
    "welsh": "cy",
    "cym": "cy",
    "wel": "cy",
    "irish": "ga",
    "gle": "ga",
    "maltese": "mt",
    "mlt": "mt",
    "afrikaans": "af",
    "afr": "af",
    "swahili": "sw",
    "swa": "sw",
    "amharic": "am",
    "amh": "am",
    "somali": "so",
    "som": "so",
}


_ENGLISH_WORDS = {
    "the", "and", "you", "that", "was", "for", "are", "with", "his", "they", "this", "have",
    "from", "not", "but", "what", "your", "all", "can", "her", "she", "there", "their", "would",
    "about", "which", "when", "them", "been", "will", "into", "just", "like", "know", "then",
    "dont", "don't", "its", "it's", "out", "him", "who", "get", "now", "how", "did", "got",
    "yes", "okay", "right", "come", "going", "want", "here", "one", "because", "back",
}


def language_of_file(path) -> str:
    """en, other, or '' when the subtitle does not say and the words do not decide.

    The filename is checked first. Otherwise the first lines of text are read.
    A .idx file can say 'id: en'. Anything still undecided is left blank.
    """
    path = Path(path)
    named = subtitle_language(path.name)
    if named:
        return named
    if path.suffix.lower() == ".idx":
        return _idx_language(path)
    if path.suffix.lower() not in {".srt", ".ass", ".ssa", ".vtt"}:
        return ""
    try:
        raw = path.read_bytes()[:24000]
    except OSError:
        return ""
    if not raw or (b"\x00" in raw[:120] and not raw.startswith((b"\xff\xfe", b"\xfe\xff"))):
        return ""
    words = _cue_words(_decode_text(raw))
    if len(words) < 8:
        return ""
    hits = sum(1 for word in words if word in _ENGLISH_WORDS)
    if hits / len(words) >= 0.12:
        return "en"
    return "other"


def _decode_text(raw: bytes) -> str:
    if raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
        return raw.decode("utf-16", errors="replace")
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig", errors="replace")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode("cp1252", errors="replace")
    return text


def _cue_words(text: str) -> list[str]:
    lines = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.isdigit() or "-->" in line:
            continue
        if line.startswith(("WEBVTT", "NOTE", "STYLE", "[Script")):
            continue
        line = re.sub(r"<[^>]+>", " ", line)
        line = re.sub(r"\{[^}]+\}", " ", line)
        lines.append(line)
        if len(lines) >= 200:
            break
    return [word.casefold() for word in re.findall(r"[A-Za-z']+", " ".join(lines)) if len(word) > 1]


def _idx_language(path) -> str:
    try:
        raw = path.read_bytes()[:6000]
    except OSError:
        return ""
    if b"\x00" in raw[:40]:
        return ""
    text = _decode_text(raw)
    if re.search(r"(?im)^id:\s*en(g|glish)?\s*$", text):
        return "en"
    if re.search(r"(?im)^id:\s*[a-z]{2,3}\s*$", text):
        return "other"
    return ""


_SUB_EXTENSIONS = {"srt", "ass", "ssa", "vtt", "sub", "idx"}
_SUB_FLAGS = {"forced", "sdh", "hi", "cc"}
_SUB_SKIP = {"und", "mul", "zxx"}


def _subtitle_stem(filename: str) -> str:
    low = str(filename or "").replace("\\", "/").casefold()
    base = PurePosixPath(low).name
    ext = PurePosixPath(base).suffix.lower().lstrip(".")
    if ext in _SUB_EXTENSIONS:
        return base[: -(len(ext) + 1)]
    return PurePosixPath(base).stem


def _token_lang(token: str) -> str:
    """A language code or full language name. Flags and title words are not codes."""
    raw = str(token or "").casefold().strip()
    if not raw or raw in _SUB_FLAGS or raw in _SUB_SKIP or raw.isdigit():
        return ""
    if re.fullmatch(r"en[-_ ]?(?:us|gb)", raw):
        return "en"
    if raw in {"en", "eng"} or _LANG.get(raw) == "en":
        return "en"
    if raw in _LANG:
        return _LANG[raw]
    if re.fullmatch(r"[a-z]{2}", raw):
        return raw
    return ""


def _trailing_lang(stem: str) -> str:
    """Language tag in the dot suffix, closest to the extension. Title words do not count."""
    parts = str(stem or "").split(".")
    if len(parts) < 2:
        return ""
    for part in reversed(parts[1:]):
        token = part.casefold()
        if token.isdigit() or token in _SUB_FLAGS or token in _SUB_SKIP:
            continue
        code = _token_lang(token)
        if code:
            return code
        break
    return ""


def _bare_stem_lang(stem: str) -> str:
    """2_eng.srt and spa.srt are language tags. A movie title is not."""
    bare = re.sub(r"^\d+[_\-. ]+", "", str(stem or "").strip())
    parts = [part for part in re.split(r"[\s._\-]+", bare) if part]
    while parts and parts[-1] in _SUB_FLAGS:
        parts.pop()
    if not parts:
        return ""
    if len(parts) == 1:
        token = parts[0]
        if len(token) <= 3 or token in _LANG:
            return _token_lang(token)
        return ""
    joined = " ".join(parts)
    if re.fullmatch(r"en[-_ ]?(?:us|gb)", joined):
        return "en"
    return ""


def _name_after_year(stem: str) -> str:
    """A full language name after (YYYY). A name inside the title is left alone."""
    match = re.search(r"\((?:19|20)\d{2}\)", str(stem or ""))
    if match is None:
        return ""
    tail = stem[match.end() :]
    best_at = -1
    best = ""
    for name, iso in _LANG.items():
        if len(name) < 4:
            continue
        found = re.search(rf"(^|[^a-z0-9]){re.escape(name)}([^a-z0-9]|$)", tail)
        if found is not None and found.start() >= best_at:
            best_at = found.start()
            best = iso
    return best


def subtitle_lang_code(filename: str) -> str:
    """ISO language code from the filename, or '' when the name does not say.

    Two- and three-letter codes match only a trailing dot suffix (``.tur.srt``,
    ``.may.dut.srt``, ``.eng.3.srt``) or a stem that is itself a language tag
    (``2_eng.srt``, ``spa.srt``). A word inside a title, including before ``(YYYY)``,
    is not a language code. Full language names match after ``(YYYY)`` or as the
    whole subtitle name.
    """
    stem = _subtitle_stem(filename)
    return _trailing_lang(stem) or _bare_stem_lang(stem) or _name_after_year(stem)


def subtitle_language(filename: str) -> str:
    """'en', 'other', or '' when the name does not say which language it is.

    English includes en, eng, english, en-US, and en-GB, plus SDH, CC, and forced
    on those names. A file with no language token is unknown, not English.
    """
    code = subtitle_lang_code(filename)
    if not code:
        return ""
    return "en" if code == "en" else "other"


def subtitle_suffix(filename: str) -> str:
    """Plex language suffix from a name such as English (CC).eng.srt or 2_English.srt."""
    low = filename.casefold()
    ext = PurePosixPath(filename).suffix.lower() or ".srt"
    forced = ".forced" if re.search(r"(^|[^a-z])forced([^a-z]|$)", low) else ""
    if re.search(r"(^|[^a-z])sdh([^a-z]|$)", low):
        flag = ".sdh"
    elif re.search(r"(^|[^a-z])cc([^a-z]|$)|closed captions?", low):
        flag = ".cc"
    else:
        flag = ""
    code = subtitle_lang_code(filename) or "und"
    return f".{code}{flag}{forced}{ext}"


def plan_orphan_subs(files, conn=None, tmdb=None) -> dict[str, tuple[str, str, str]]:
    """One card per old folder that still has subtitles and no video."""
    groups: dict[str, list] = {}
    videos: dict[str, dict] = {}
    for row in files:
        if row["media_type"] not in {"movie", "video", "tv", "subtitle", "other"}:
            continue
        inside = library_inside(row["relative_path"])
        parts = [part for part in inside.split("/") if part]
        if not parts:
            continue
        top = parts[0]
        if top.casefold() in {"needs review", ".doyle-trash", ".spruce-trash"}:
            continue
        suffix = PurePosixPath(parts[-1]).suffix.lower()
        if row["media_type"] in {"movie", "video", "tv"} and suffix in _VIDEO and not is_sample_path(row["relative_path"]):
            videos.setdefault(top.casefold(), row)
            groups.setdefault(top, []).append(row)
        elif suffix in _SUB and len(parts) >= 2:
            groups.setdefault(top, []).append(row)
    history = _history(conn)
    plans = {}
    for folder, rows in groups.items():
        subs = [row for row in rows if PurePosixPath(row["relative_path"]).suffix.lower() in _SUB]
        vids = [row for row in rows if PurePosixPath(row["relative_path"]).suffix.lower() in _VIDEO]
        if not subs or vids:
            continue
        subs.sort(key=lambda row: row["relative_path"])
        parsed = parse_media_filename(folder + ".mkv")
        target, why, unmatched = _match_folder(folder, parsed, videos, history, tmdb)
        lead = subs[0]
        if target is None:
            plans[lead["id"]] = (
                f"Needs Review/{PurePosixPath(lead['relative_path']).name}",
                f"Unmatched subtitles in {folder}. {unmatched}",
                "review",
            )
            continue
        title = _clean_title(target["relative_path"])
        count = len(subs)
        word = "subtitle" if count == 1 else "subtitles"
        dest_dir = str(PurePosixPath(target["relative_path"]).parent)
        sample = f"{dest_dir}/{title}{subtitle_suffix(PurePosixPath(subs[0]['relative_path']).name)}"
        plans[lead["id"]] = (
            sample,
            f"Move {count} {word} to {dest_dir}/ and delete old folder. {why}",
            "review",
        )
    return plans


def _match_folder(folder, parsed, videos, history, tmdb):
    """History, then TMDB id, then one clean folder within a year."""
    hist = history.get(folder.casefold())
    if hist is not None:
        return hist, "Matched from the rename history.", ""
    episode = _episode_match(folder, parsed, videos)
    if episode is not None:
        return episode, "Matched the episode.", ""
    match = _search_tmdb(tmdb, parsed)
    if match is not None:
        hits = _by_tmdb(videos, match)
        if len(hits) == 1:
            return hits[0], f"Matched on TMDB id {match.tmdb_id}.", ""
        if len(hits) > 1:
            return None, "", "More than one movie matches this TMDB id."
    hits = _within_one_year(videos, parsed)
    if len(hits) == 1:
        return hits[0], "Matched the title with a year within one.", ""
    if len(hits) > 1:
        return None, "", "More than one movie has this title within one year."
    return None, "", "No renamed movie matched this folder."


def _episode_match(folder, parsed, videos):
    if parsed is None or parsed.kind != "tv" or parsed.season is None:
        return None
    episode = f"s{int(parsed.season):02d}e{int(parsed.episode or 0):02d}"
    for row in videos.values():
        if episode in row["relative_path"].casefold() and _words_overlap(folder, row["relative_path"]):
            return row
    return None


def _search_tmdb(tmdb, parsed):
    if tmdb is None or parsed is None or not parsed.title:
        return None
    years = []
    if isinstance(parsed.year, int):
        years.extend([parsed.year, parsed.year - 1, parsed.year + 1, None])
    else:
        years.append(None)
    tried = set()
    for year in years:
        if year in tried:
            continue
        tried.add(year)
        try:
            match = tmdb.search_movie(parsed.title, year)
        except Exception:
            return None
        if match is not None and getattr(match, "tmdb_id", None):
            return match
    return None


def _by_tmdb(videos, match) -> list:
    from keeper.proposals import plex_safe_title

    year = match.year if isinstance(match.year, int) else None
    title = plex_safe_title(match.title)
    want = _segment_key(f"{title} ({year})" if year else title)
    hits = []
    seen = set()
    for row in videos.values():
        parent = _parent_name(row["relative_path"])
        if parent.casefold() in seen:
            continue
        if _segment_key(parent) != want:
            continue
        seen.add(parent.casefold())
        hits.append(row)
    return hits


def _within_one_year(videos, parsed) -> list:
    from keeper.proposals import _words

    if parsed is None or not parsed.title or not isinstance(parsed.year, int):
        return []
    wanted = _words(parsed.title)
    hits = []
    seen = set()
    for row in videos.values():
        parent = _parent_name(row["relative_path"])
        if parent.casefold() in seen:
            continue
        other = parse_media_filename(parent + ".mkv")
        if other is None or not other.title or not isinstance(other.year, int):
            continue
        if abs(other.year - parsed.year) > 1 or _words(other.title) != wanted:
            continue
        if _segment_key(parent) != _segment_key(f"{other.title} ({other.year})"):
            continue
        seen.add(parent.casefold())
        hits.append(row)
    return hits


def _parent_name(relative: str) -> str:
    inside = library_inside(relative)
    parent = PurePosixPath(inside).parent
    return parent.name if str(parent) not in {"", "."} else PurePosixPath(inside).name


def apply_orphan_folder(settings, conn, proposal_id: str, actor: str) -> None:
    """Move the folder's subtitles next to the renamed movie, then trash the old folder."""
    import os
    from pathlib import Path

    from keeper.errors import InvalidState, PathSafetyError
    from keeper.hashing import sha256_file
    from keeper.paths import resolve_under
    from keeper.plex_apply import _display_relative, _journal, _move_to_trash, inside_relative, library_for_path
    from keeper.timeutil import utcnow

    prop = conn.execute("SELECT * FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
    if prop is None or prop["status"] not in {"pending", "approved"}:
        raise InvalidState("That subtitle move is not waiting.")
    file_row = conn.execute("SELECT * FROM files WHERE id = ?", (prop["file_id"],)).fetchone()
    if file_row is None:
        raise InvalidState("That subtitle is no longer in the library.")
    where = file_row["relative_path"]
    library = library_for_path(settings, where)
    if library is None or library.kind == "photo" or not library.writable:
        raise InvalidState(f"{where}: This folder is still read-only.")
    from keeper.paths import casefold_relative

    try:
        src = resolve_under(library.root, casefold_relative(library.root, inside_relative(library, where)))
    except PathSafetyError as exc:
        raise InvalidState(f"{where}: The subtitle is not inside this library.") from exc
    old = _old_folder(library.root, src)
    if old is None:
        raise InvalidState(f"{where}: The old folder is no longer there.")
    dest_dir_text = _dest_dir(prop["reason"], prop["dest_relative_path"])
    try:
        dest_inside = casefold_relative(library.root, inside_relative(library, dest_dir_text))
        dest_dir = resolve_under(library.root, dest_inside)
    except PathSafetyError as exc:
        raise InvalidState(f"{where}: The renamed folder is not inside this library.") from exc
    if not dest_dir.is_dir():
        raise InvalidState(f"{where}: The renamed movie folder is not there yet.")
    title = PurePosixPath(dest_dir_text).name
    moved = 0
    english, _other, _unknown = _classify_subs(iter_files(old))
    for path in english:
        if _same_bytes(dest_dir, path):
            continue
        name = f"{title}{subtitle_suffix(path.name)}"
        target = dest_dir / name
        if target.exists():
            if target.is_file() and sha256_file(target) == sha256_file(path):
                continue
            stem = PurePosixPath(name).stem
            suffix = PurePosixPath(name).suffix
            number = 2
            while target.exists():
                target = dest_dir / f"{stem}.{number}{suffix}"
                number += 1
        _journal(
            conn,
            "move",
            proposal_id,
            library.key or "library",
            _display_relative(library, path),
            _display_relative(library, target),
            actor,
        )
        try:
            os.rename(path, target)
        except OSError as exc:
            from keeper.plex_apply import _move_error

            raise InvalidState(f"{where}: {_move_error(exc)}") from exc
        moved += 1
    _move_to_trash(library, old, conn, proposal_id, actor)
    conn.execute(
        "UPDATE proposals SET status = 'applied', applied_at = ? WHERE id = ?",
        (utcnow(), proposal_id),
    )


def _child_dirs(root):
    found = []
    root = Path(root)
    for dirpath, dirnames, _filenames in os.walk(root, followlinks=False):
        dirnames[:] = [
            name
            for name in dirnames
            if not name.startswith(".")
            and name.casefold() not in _SYSTEM_DIRS
            and not (Path(dirpath) / name).is_symlink()
        ]
        for name in list(dirnames):
            found.append(Path(dirpath) / name)
    return found


def iter_files(root):
    """Files under a folder. os.walk, never glob, so a '[' in the name is literal."""
    root = Path(root)
    if not root.exists() or root.is_symlink():
        return
    if root.is_file():
        yield root
        return
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [
            name
            for name in dirnames
            if not name.startswith(".")
            and name.casefold() not in _SYSTEM_DIRS
            and not (Path(dirpath) / name).is_symlink()
        ]
        for name in filenames:
            yield Path(dirpath) / name


def _real_video(path) -> bool:
    if not path.is_file() or path.suffix.lower() not in _VIDEO:
        return False
    if any(part.casefold() in _SYSTEM_DIRS or part.startswith(".") for part in path.parts):
        return False
    return not is_sample_path(path.as_posix())


def _classify_subs(paths):
    """English subtitles to move. Everything else stays and is trashed with the folder."""
    files = [path for path in paths if path.is_file() and path.suffix.lower() in _SUB and not path.name.startswith(".")]
    idx = {path.stem.casefold(): language_of_file(path) for path in files if path.suffix.lower() == ".idx"}
    english, other = [], []
    for path in files:
        kind = language_of_file(path)
        if not kind and path.suffix.lower() == ".sub":
            kind = idx.get(path.stem.casefold(), "")
        if kind == "en":
            english.append(path)
        else:
            other.append(path)
    return english, other, []


def _place_subtitle(settings, conn, library, proposal_id, actor, dest_dir, title, path, where) -> None:
    import os

    from keeper.errors import InvalidState
    from keeper.hashing import sha256_file
    from keeper.plex_apply import _display_relative, _journal, _move_error

    if _same_bytes(dest_dir, path):
        return
    name = f"{title}{subtitle_suffix(path.name)}"
    if subtitle_language(path.name) == "":
        name = f"{title}.en{path.suffix.lower()}"
    target = dest_dir / name
    if target.exists():
        if target.is_file() and sha256_file(target) == sha256_file(path):
            return
        stem = PurePosixPath(name).stem
        suffix = PurePosixPath(name).suffix
        number = 2
        while target.exists():
            target = dest_dir / f"{stem}.{number}{suffix}"
            number += 1
    _journal(
        conn,
        "move",
        proposal_id,
        library.key or "library",
        _display_relative(library, path),
        _display_relative(library, target),
        actor,
    )
    try:
        os.rename(path, target)
    except OSError as exc:
        raise InvalidState(f"{where}: {_move_error(exc)}") from exc


def _same_bytes(dest_dir, path) -> bool:
    from keeper.hashing import sha256_file

    try:
        digest = sha256_file(path)
    except OSError:
        return False
    try:
        names = list(dest_dir.iterdir())
    except OSError:
        return False
    for existing in names:
        if not existing.is_file():
            continue
        try:
            if sha256_file(existing) == digest:
                return True
        except OSError:
            continue
    return False


def _old_folder(root, src):
    from pathlib import Path

    root = root.resolve()
    current = src.resolve().parent
    top = None
    while current != root and str(current).startswith(str(root)):
        top = current
        current = current.parent
    from keeper.trash import in_trash

    if top is None or top == root or in_trash(top):
        return None
    for path in iter_files(top):
        if _real_video(path):
            return None
    return top


def _dest_dir(reason: str, dest: str) -> str:
    match = re.search(r"subtitles? to (.+)/ and delete old folder", reason or "")
    if match:
        return match.group(1)
    return str(PurePosixPath(dest).parent)


def _clean_title(relative: str) -> str:
    folder = PurePosixPath(library_inside(relative)).parent.name
    return re.sub(r"\.(?:mp4|mkv|avi|m4v|mov|ts|wmv)$", "", folder, flags=re.IGNORECASE)


def _words_overlap(folder: str, relative: str) -> bool:
    from keeper.proposals import _words

    left = set(_words(folder))
    right = set(_words(relative))
    return bool(left & right)


def _history(conn) -> dict[str, dict]:
    """Old release-folder name to the video it was renamed to."""
    if conn is None:
        return {}
    found = {}
    try:
        rows = conn.execute(
            "SELECT from_path, to_path FROM plex_journal WHERE action = 'move'"
        ).fetchall()
    except Exception:
        return {}
    for row in rows:
        to_path = row["to_path"] or ""
        if PurePosixPath(to_path).suffix.lower() not in _VIDEO:
            continue
        parent = PurePosixPath(library_inside(row["from_path"] or "")).parent
        name = parent.name if str(parent) not in {"", "."} else ""
        if not name:
            continue
        found[name.casefold()] = {"relative_path": to_path}
    return found


def find_subtitle_folders(root: Path, problems: list | None = None) -> list[Path]:
    """Highest folder that has a subtitle and no real movie anywhere inside.

    A Subs directory under a release folder is not listed on its own. The library
    root and .doyle-trash are never listed. A sample clip is not a movie.
    """
    root = Path(root)
    if not root.is_dir():
        return []
    info: dict[Path, dict] = {}

    def _on_error(err) -> None:
        if problems is not None:
            problems.append(getattr(err, "filename", "") or str(err))

    for dirpath, dirnames, filenames in os.walk(root, followlinks=False, onerror=_on_error):
        dirnames[:] = [
            name
            for name in dirnames
            if name not in {".doyle-trash", ".spruce-trash"}
            and not name.startswith(".")
            and name.casefold() not in _SYSTEM_DIRS
            and not (Path(dirpath) / name).is_symlink()
        ]
        current = Path(dirpath)
        video = False
        sub = False
        for name in filenames:
            if name.startswith("."):
                continue
            suffix = Path(name).suffix.lower()
            if suffix in _VIDEO and not is_sample_path(str(Path(dirpath) / name)):
                video = True
            elif suffix in _SUB:
                sub = True
        info[current] = {"video": video, "sub": sub}
    for path in sorted(info, key=lambda item: len(item.parts), reverse=True):
        parent = path.parent
        if parent not in info:
            continue
        info[parent]["video"] = info[parent]["video"] or info[path]["video"]
        info[parent]["sub"] = info[parent]["sub"] or info[path]["sub"]
    found = []
    for path, data in info.items():
        from keeper.trash import in_trash

        if path == root or not data["sub"] or data["video"] or in_trash(path):
            continue
        parent = path.parent
        if parent in info and parent != root and info[parent]["sub"] and not info[parent]["video"]:
            continue
        found.append(path)
    found.sort(key=lambda item: item.name.casefold())
    return found


def _report_sentence(report: dict | None) -> str:
    if not report:
        return (
            "Old subtitle folders: 0 found, 0 with a movie, 0 to trash. "
            "English to move: 0. Other languages trashed with the folder: 0."
        )
    other = int(report.get("other") or 0) + int(report.get("unknown") or 0)
    return (
        f"Old subtitle folders: {report['found']} found, {report['matched']} with a movie, "
        f"{report['unmatched']} to trash. English to move: {report['english']}. "
        f"Other languages trashed with the folder: {other}."
    )


def _ancestor_movie(folder: Path, root: Path):
    """The video sitting in a parent of this folder, ignoring thumbnail clips."""
    root = Path(root).resolve()
    try:
        current = folder.resolve().parent
    except OSError:
        return None
    while current != root and str(current).startswith(str(root)):
        try:
            names = list(current.iterdir())
        except OSError:
            return None
        for path in names:
            if _real_video(path):
                return path, current
        current = current.parent
    return None


def _one_title(name: str, videos: dict):
    """The only movie folder whose words equal this release name."""
    from keeper.proposals import same_title

    parsed = parse_media_filename(name + ".mkv")
    if parsed is None or not parsed.title:
        return None
    hits = []
    seen = set()
    for row in videos.values():
        parent = _parent_name(row["relative_path"])
        if parent.casefold() in seen:
            continue
        other = parse_media_filename(parent + ".mkv")
        if other is None or not other.title or not same_title(parsed.title, other.title):
            continue
        seen.add(parent.casefold())
        hits.append(row)
    if len(hits) == 1:
        return hits[0]
    return None


def _decide_folder(settings, library, folder: Path, videos, history, tmdb) -> dict:
    files, english, _other, _unknown = _inventory(folder)
    ancestor = _ancestor_movie(folder, library.root)
    target_row = None
    target_text = ""
    reason = ""
    if ancestor is not None:
        video_path, movie_dir = ancestor
        target_row = {"relative_path": _from_library_root(settings, video_path)}
        target_text = _from_library_root(settings, movie_dir)
        reason = "The movie is in the parent folder."
    else:
        name = _release_name(folder)
        parsed = parse_media_filename(name + ".mkv")
        target, why, miss = _match_folder(name, parsed, videos, history, tmdb)
        if target is None:
            target = _one_title(name, videos)
            why = "Matched the only movie with this title." if target is not None else ""
        if target is not None:
            target_row = target
            target_text = str(PurePosixPath(target["relative_path"]).parent)
            reason = why or "Matched."
        else:
            reason = miss or "No movie to put these with. The folder will be trashed."
    if english and target_row is not None:
        status = "move"
    else:
        status = "trash"
        if english:
            reason = "No movie to put these with. The folder will be trashed."
        else:
            reason = "No English subtitles. The folder will be trashed."
    return {
        "status": status,
        "reason": reason,
        "target": target_text,
        "target_row": target_row,
        "files": files,
        "english": english,
    }


def run_subtitle_folder_pass(conn, settings, tmdb=None, *, keys: list[str] | None = None) -> str:
    """Walk Movies and TV on disk and record every old subtitle folder.

    This does not depend on the rename history or on which files the proposal
    list kept. A folder the file list missed still gets a card.
    """
    from keeper.libraries import libraries_for
    from keeper.scan import ensure_instance
    from keeper.timeutil import utcnow

    ids = ensure_instance(conn, settings)
    wanted = {item.casefold() for item in keys} if keys else None
    found = matched = unmatched = 0
    english_n = other_n = unknown_n = 0
    now = utcnow()
    for library in libraries_for(settings):
        if library.kind not in {"movie", "tv"} or not library.enabled or not library.root.is_dir():
            continue
        if wanted is not None and library.key.casefold() not in wanted:
            continue
        try:
            conn.execute("DELETE FROM subtitle_folder_reports WHERE library_key = ?", (library.key,))
        except Exception:
            return ""
        videos = _disk_videos(settings, library)
        for extra in _case_siblings(library.root):
            videos.update(_disk_videos(settings, library, extra))
        history = _history(conn)
        roots = [library.root, *_case_siblings(library.root)]
        for root in roots:
            problems: list[str] = []
            folders = find_subtitle_folders(root, problems)
            for problem in problems:
                found += 1
                unmatched += 1
                _report(
                    conn, library.key, problem, "skipped", "Could not read this folder.", now, "", []
                )
            for folder in folders:
                relative = _from_library_root(settings, folder)
                action = _decide_folder(settings, library, folder, videos, history, tmdb)
                files = action["files"]
                _report(
                    conn,
                    library.key,
                    relative,
                    action["status"],
                    action["reason"],
                    now,
                    action["target"],
                    files,
                )
                if action["target_row"] is not None:
                    _ensure_card(
                        conn,
                        settings,
                        ids,
                        library,
                        folder,
                        action["target_row"],
                        action["reason"],
                        "",
                    )
                else:
                    _ensure_card(conn, settings, ids, library, folder, None, "", action["reason"])
    report = subtitle_report(conn, "movies" if any(item.kind == "movie" for item in libraries_for(settings)) else (keys[0] if keys else "movies"))
    if wanted and len(wanted) == 1:
        report = subtitle_report(conn, next(iter(wanted))) or report
    return _report_sentence(report)


def subtitle_report(conn, key: str) -> dict | None:
    """The latest pass, for the line under the scan summary and the review page."""
    import json

    try:
        rows = conn.execute(
            """
            SELECT folder, status, reason, target, files_json FROM subtitle_folder_reports
            WHERE library_key = ? ORDER BY folder
            """,
            (key,),
        ).fetchall()
    except Exception:
        try:
            rows = conn.execute(
                """
                SELECT folder, status, reason, '' AS target, '[]' AS files_json
                FROM subtitle_folder_reports
                WHERE library_key = ? ORDER BY folder
                """,
                (key,),
            ).fetchall()
        except Exception:
            return None
    if not rows:
        return None
    parsed = []
    english = other = unknown = 0
    for row in rows:
        try:
            files = json.loads(row["files_json"] or "[]")
        except json.JSONDecodeError:
            files = []
        for item in files:
            kind = item.get("language") or ""
            if kind == "en":
                english += 1
            elif kind == "other":
                other += 1
            elif kind == "unknown":
                unknown += 1
        parsed.append(
            {
                "folder": row["folder"],
                "status": row["status"],
                "reason": row["reason"],
                "target": row["target"] or "",
                "files": files,
            }
        )
    matched_rows = [item for item in parsed if item["status"] in {"move", "matched"}]
    unmatched = [item for item in parsed if item not in matched_rows]
    return {
        "found": len(parsed),
        "matched": len(matched_rows),
        "unmatched": len(unmatched),
        "unmatched_rows": unmatched,
        "rows": parsed,
        "english": english,
        "other": other,
        "unknown": unknown,
    }


def _release_name(folder: Path) -> str:
    """The release folder's own name, or a year-bearing folder inside it."""
    own = parse_media_filename(folder.name + ".mkv")
    if own is not None and own.title and isinstance(own.year, int):
        return folder.name
    for child in _child_dirs(folder):
        if child.name.startswith("."):
            continue
        parsed = parse_media_filename(child.name + ".mkv")
        if parsed is not None and parsed.title and isinstance(parsed.year, int):
            return child.name
    return folder.name


def _case_siblings(root: Path) -> list[Path]:
    """A Movies folder next to movies, when both really exist."""
    parent = Path(root).parent
    found = []
    try:
        children = list(parent.iterdir())
    except OSError:
        return found
    here = Path(root).resolve()
    for child in children:
        if not child.is_dir() or child.is_symlink():
            continue
        if child.name.casefold() != Path(root).name.casefold():
            continue
        try:
            if child.resolve() == here:
                continue
        except OSError:
            continue
        found.append(child)
    return found


def _inventory(folder: Path) -> tuple[list[dict], int, int, int]:
    files = []
    english = other = unknown = 0
    for path in iter_files(folder):
        if path.name.startswith("."):
            continue
        lang = ""
        if path.suffix.lower() in _SUB:
            kind = language_of_file(path)
            if kind == "en":
                english += 1
                lang = "en"
            elif kind == "other":
                other += 1
                lang = "other"
            else:
                unknown += 1
                lang = "unknown"
        try:
            size = path.stat().st_size
        except OSError:
            size = 0
        if len(files) < 80:
            files.append(
                {"name": path.name, "ext": path.suffix.lower(), "size": size, "language": lang}
            )
    return files, english, other, unknown


def movie_folder_choices(settings, key: str) -> list[str]:
    """Existing movie folders, for the Move to… list. No glob."""
    from keeper.libraries import libraries_for

    library = next((item for item in libraries_for(settings) if item.key == key), None)
    if library is None or not library.root.is_dir():
        return []
    found = []
    for dirpath, dirnames, filenames in os.walk(library.root, followlinks=False):
        dirnames[:] = [
            name
            for name in dirnames
            if not name.startswith(".")
            and name.casefold() not in _SYSTEM_DIRS
            and name not in {".doyle-trash", ".spruce-trash"}
            and not (Path(dirpath) / name).is_symlink()
        ]
        if any(_real_video(Path(dirpath) / name) for name in filenames):
            found.append(_from_library_root(settings, Path(dirpath)))
    found.sort(key=str.casefold)
    return found


def _disk_videos(settings, library, root=None) -> dict:
    videos = {}
    root = Path(root) if root is not None else library.root
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [
            name
            for name in dirnames
            if name not in {".doyle-trash", ".spruce-trash"}
            and not name.startswith(".")
            and name.casefold() not in _SYSTEM_DIRS
            and not (Path(dirpath) / name).is_symlink()
        ]
        for name in filenames:
            if name.startswith("."):
                continue
            if not _real_video(Path(dirpath) / name):
                continue
            relative = _from_library_root(settings, Path(dirpath) / name)
            inside = library_inside(relative)
            parts = [part for part in inside.split("/") if part]
            if not parts:
                continue
            videos.setdefault(parts[0].casefold(), {"relative_path": relative, "id": ""})
    return videos


def _from_library_root(settings, path: Path) -> str:
    """Catalog path for a file on disk. Named libraries keep their key prefix."""
    from keeper.libraries import libraries_for

    resolved = path.resolve()
    libraries = libraries_for(settings)
    for library in libraries:
        if not library.key:
            continue
        try:
            inner = resolved.relative_to(library.root.resolve()).as_posix()
        except (OSError, ValueError):
            continue
        if inner in {"", "."}:
            return library.key
        return f"{library.key}/{inner}"
    try:
        return resolved.relative_to(Path(settings.library_root).resolve()).as_posix()
    except (OSError, ValueError):
        pass
    for library in libraries:
        if not library.key:
            continue
        try:
            root = library.root.resolve()
            beside = resolved.relative_to(root.parent)
        except (OSError, ValueError):
            continue
        if beside.parts and beside.parts[0].casefold() == root.name.casefold():
            inner = "/".join(beside.parts[1:])
            return library.key if not inner else f"{library.key}/{inner}"
    return resolved.relative_to(Path(settings.library_root).resolve()).as_posix()


def _report(conn, key: str, folder: str, status: str, reason: str, now: str, target: str = "", files: list | None = None) -> None:
    import json

    payload = json.dumps(files or [])
    try:
        conn.execute(
            """
            INSERT INTO subtitle_folder_reports (
                library_key, folder, status, reason, found_at, target, files_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (key, folder, status, reason, now, target, payload),
        )
    except Exception:
        conn.execute(
            """
            INSERT INTO subtitle_folder_reports (library_key, folder, status, reason, found_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (key, folder, status, reason, now),
        )


def _ensure_card(conn, settings, ids, library, folder: Path, target, why: str, miss: str) -> None:
    """One card for this folder when the proposal list did not already make one."""
    from keeper.inventory import inspect_file, upsert_file
    from keeper.timeutil import utcnow

    lead = _lead_subtitle(folder)
    if lead is None:
        return
    relative = _from_library_root(settings, lead)
    prefix = _from_library_root(settings, folder)
    like = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "/%"
    existing = conn.execute(
        """
        SELECT p.id, p.reason, p.status FROM proposals p
        JOIN files f ON f.id = p.file_id
        WHERE p.status IN ('pending', 'approved', 'applied', 'rejected')
          AND (f.relative_path = ? OR f.relative_path LIKE ? ESCAPE '\\')
          AND (
            p.reason LIKE '%delete old folder%'
            OR p.reason LIKE 'Unmatched subtitles%'
            OR p.reason LIKE 'Language unknown%'
          )
        LIMIT 1
        """,
        (prefix, like),
    ).fetchone()
    if existing is not None and (target is None or not str(existing["reason"] or "").startswith("Unmatched")):
        return
    item = inspect_file(lead, relative, hashed=False)
    file_id, _changed = upsert_file(conn, (ids["household_id"], ids["library_id"]), item)
    row = conn.execute("SELECT * FROM files WHERE id = ?", (file_id,)).fetchone()
    if row is None:
        return
    if target is None:
        dest = f"Needs Review/{lead.name}"
        count_reason = f"Unmatched subtitles in {folder.name}. {miss}"
        confidence = "review"
    else:
        subs = [path for path in iter_files(folder) if path.suffix.lower() in _SUB]
        title = _clean_title(target["relative_path"])
        dest_dir = str(PurePosixPath(target["relative_path"]).parent)
        dest = f"{dest_dir}/{title}{subtitle_suffix(lead.name)}"
        word = "subtitle" if len(subs) == 1 else "subtitles"
        count_reason = f"Move {len(subs)} {word} to {dest_dir}/ and delete old folder. {why}"
        confidence = "review"
    from keeper.proposals import _should_create

    if existing is not None and existing["status"] == "pending":
        conn.execute(
            "UPDATE proposals SET dest_relative_path = ?, reason = ?, confidence = ? WHERE id = ?",
            (dest, count_reason, confidence, existing["id"]),
        )
        return
    if not _should_create(conn, row, dest):
        return
    conn.execute(
        """
        INSERT INTO proposals (
            id, household_id, library_id, file_id, status, dest_relative_path,
            reason, confidence, source_sha256, created_at, book_json
        ) VALUES (?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?, '')
        """,
        (
            str(uuid.uuid4()),
            ids["household_id"],
            ids["library_id"],
            row["id"],
            dest,
            count_reason,
            confidence,
            row["sha256"] or "",
            utcnow(),
        ),
    )


def _lead_subtitle(folder: Path):
    found = [
        path
        for path in iter_files(folder)
        if not path.name.startswith(".") and path.suffix.lower() in _SUB
    ]
    if not found:
        return None
    found.sort(key=lambda path: path.as_posix().casefold())
    return found[0]


def move_folder_to(settings, conn, source_rel: str, dest_rel: str, actor: str) -> str:
    """Move the English subtitles in one old folder next to a movie the person picked."""
    import uuid

    from keeper.errors import InvalidState
    from keeper.plex_apply import _move_to_trash, inside_relative, library_for_path
    from keeper.paths import casefold_relative, resolve_under
    from keeper.errors import PathSafetyError

    library = library_for_path(settings, source_rel)
    if library is None or not library.writable:
        raise InvalidState("That folder is still read-only.")
    try:
        src = resolve_under(library.root, casefold_relative(library.root, inside_relative(library, source_rel)))
        dest = resolve_under(library.root, casefold_relative(library.root, inside_relative(library, dest_rel)))
    except PathSafetyError as exc:
        raise InvalidState("That folder is not inside this library.") from exc
    if not src.is_dir() or not dest.is_dir():
        raise InvalidState("The movie folder is not there.")
    if any(_real_video(path) for path in iter_files(src)):
        raise InvalidState("That folder still has a movie in it. Nothing was moved.")
    title = Path(dest_rel).name
    english, _other, unknown = _classify_subs(iter_files(src))
    marker = str(uuid.uuid4())
    for path in english:
        _place_subtitle(settings, conn, library, marker, actor, dest, title, path, source_rel)
    if unknown:
        return f"Moved {len(english)} English subtitles. {len(unknown)} have no language, so the folder stayed."
    _move_to_trash(library, src, conn, marker, actor)
    return f"Moved {len(english)} English subtitles and removed the old folder."


def decide_unknown(settings, conn, folder_rel: str, filename: str, action: str, actor: str) -> str:
    """Keep one unknown subtitle as English, or trash just that file."""
    import uuid

    from keeper.errors import InvalidState, PathSafetyError
    from keeper.paths import casefold_relative, resolve_under
    from keeper.plex_apply import _move_to_trash, inside_relative, library_for_path

    if action not in {"keep", "trash"}:
        raise InvalidState("Choose Keep or Trash.")
    library = library_for_path(settings, folder_rel)
    if library is None or not library.writable:
        raise InvalidState("That folder is still read-only.")
    try:
        folder = resolve_under(library.root, casefold_relative(library.root, inside_relative(library, folder_rel)))
    except PathSafetyError as exc:
        raise InvalidState("That folder is not inside this library.") from exc
    target_file = None
    for path in iter_files(folder):
        if path.name == filename:
            target_file = path
            break
    if target_file is None:
        raise InvalidState("That subtitle is no longer in the folder.")
    marker = str(uuid.uuid4())
    if action == "trash":
        _move_to_trash(library, target_file, conn, marker, actor)
    else:
        row = conn.execute(
            "SELECT target FROM subtitle_folder_reports WHERE folder = ? AND target != '' ORDER BY id DESC LIMIT 1",
            (folder_rel,),
        ).fetchone()
        dest_rel = row["target"] if row else ""
        if not dest_rel:
            raise InvalidState("Pick a movie folder before keeping this subtitle.")
        try:
            dest = resolve_under(library.root, casefold_relative(library.root, inside_relative(library, dest_rel)))
        except PathSafetyError as exc:
            raise InvalidState("The movie folder is not inside this library.") from exc
        _place_subtitle(settings, conn, library, marker, actor, dest, Path(dest_rel).name, target_file, folder_rel)
    _trash_if_finished(library, folder, conn, marker, actor)
    return "Kept as English." if action == "keep" else "Moved that subtitle to trash."


_EPISODE_CODE = re.compile(
    r"(?i)(?<![a-z0-9])s(?P<s>\d{1,2})[\s._-]*e(?P<e>\d{1,3})(?:[\s._-]*e(?P<e2>\d{1,3}))?(?!\d)"
)


def _episode_label(text: str) -> str:
    match = _EPISODE_CODE.search(text or "")
    if not match:
        return ""
    label = f"S{int(match.group('s')):02d}E{int(match.group('e')):02d}"
    if match.group("e2"):
        label += f"-E{int(match.group('e2')):02d}"
    return label


_NOT_A_SHOW = {"english", "french", "spanish", "german", "subtitle", "subtitles", "subs", "eng", "en"}


def _nearby_title(name: str) -> str:
    from keeper.proposals import generic_title

    if Path(name).suffix.lower() in _SUB and not _episode_label(name):
        return ""
    parsed = parse_media_filename(name if Path(name).suffix else f"{name}.mkv")
    if parsed is None or not parsed.title or generic_title(parsed.title):
        return ""
    if parsed.title.casefold() in _NOT_A_SHOW:
        return ""
    compact = re.sub(r"[^a-z0-9]", "", parsed.title.casefold())
    if re.fullmatch(r"s\d{1,2}e\d{1,3}(?:e\d{1,3})?", compact):
        return ""
    return parsed.title


def _episode_index(settings, library) -> dict:
    """Show words and SxxEyy, pointing at the episode file."""
    from keeper.proposals import token_sequence

    index: dict[tuple, Path] = {}
    root = library.root
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [
            name
            for name in dirnames
            if name not in {".doyle-trash", ".spruce-trash"}
            and not name.startswith(".")
            and name.casefold() not in _SYSTEM_DIRS
            and not (Path(dirpath) / name).is_symlink()
        ]
        for name in filenames:
            path = Path(dirpath) / name
            if name.startswith(".") or not _real_video(path):
                continue
            label = _episode_label(name)
            title = _nearby_title(name) or _nearby_title(Path(dirpath).name)
            if not label or not title:
                continue
            index.setdefault((token_sequence(title), label), path)
    return index


def _subtitle_clues(path: Path, stop: Path) -> tuple[str, str]:
    title = ""
    label = ""
    current = path
    while True:
        if not label:
            label = _episode_label(current.name)
        if not title:
            title = _nearby_title(current.name)
        if current == stop or current.parent == current:
            break
        current = current.parent
    return title, label


def _place_episode_subs(settings, conn, library, folder: Path, actor: str, relative: str) -> int:
    """Move each English subtitle next to the episode with the same SxxEyy."""
    import uuid

    from keeper.proposals import token_sequence

    index = _episode_index(settings, library)
    english, _other, _unknown = _classify_subs(iter_files(folder))
    marker = str(uuid.uuid4())
    placed = 0
    for path in english:
        title, label = _subtitle_clues(path, folder)
        if not title or not label:
            continue
        wanted = token_sequence(title)
        video = index.get((wanted, label))
        if video is None or not video.is_file():
            continue
        _place_subtitle(settings, conn, library, marker, actor, video.parent, video.stem, path, relative)
        placed += 1
    return placed


CLEANUP_JOB_LABEL = "Cleaning up old subtitle folders"


def list_cleanup_folders(settings) -> list[str]:
    """Relative paths of old subtitle folders the cleanup job will walk, one each."""
    from keeper.libraries import libraries_for

    folders = []
    for library in libraries_for(settings):
        if library.kind not in {"movie", "tv"} or not library.writable or not library.root.is_dir():
            continue
        for folder in find_subtitle_folders(library.root):
            folders.append(_from_library_root(settings, folder))
    return folders


def _library_for_relative(settings, relative: str):
    from keeper.libraries import libraries_for

    legacy = Path(settings.library_root) / relative
    if legacy.exists():
        full = legacy.resolve()
    else:
        from keeper.media_path import resolve_media_path

        try:
            full = resolve_media_path(settings, relative)
        except Exception:
            full = legacy.resolve()
    for library in libraries_for(settings):
        if library.kind not in {"movie", "tv"} or not library.writable or not library.root.is_dir():
            continue
        try:
            full.relative_to(library.root.resolve())
        except ValueError:
            continue
        return library, full
    return None, full


def apply_subtitle_folder(settings, conn, relative: str, actor: str, tmdb=None, videos=None, history=None) -> dict:
    """Clean one old subtitle folder. The same rules as the full pass, one folder at a time."""
    import uuid

    from keeper.errors import InvalidState, PathSafetyError
    from keeper.paths import casefold_relative, resolve_under
    from keeper.plex_apply import _move_to_trash, inside_relative

    outcome = {"english": 0, "trashed": 0, "no_home": "", "error": ""}
    library, folder = _library_for_relative(settings, relative)
    if library is None or not folder.is_dir():
        return outcome
    if any(_real_video(path) for path in iter_files(folder)):
        outcome["error"] = f"A video is still in {relative}."
        return outcome
    if videos is None:
        videos = _disk_videos(settings, library)
    if history is None:
        history = _history(conn)
    if library.kind == "tv":
        placed = _place_episode_subs(settings, conn, library, folder, actor, relative)
        outcome["english"] += placed
        if placed == 0 and _classify_subs(iter_files(folder))[0]:
            outcome["no_home"] = relative
        try:
            _move_to_trash(library, folder, conn, str(uuid.uuid4()), actor)
            outcome["trashed"] = 1
        except InvalidState as exc:
            outcome["error"] = str(exc).strip() or f"Could not trash {relative}."
        return outcome
    action = _decide_folder(settings, library, folder, videos, history, tmdb)
    marker = str(uuid.uuid4())
    if action["status"] == "move" and action["target"]:
        try:
            dest = resolve_under(
                library.root,
                casefold_relative(library.root, inside_relative(library, action["target"])),
            )
        except PathSafetyError:
            dest = None
        if dest is not None and dest.is_dir():
            title = Path(action["target"]).name
            english, _other, _unknown = _classify_subs(iter_files(folder))
            for path in english:
                _place_subtitle(settings, conn, library, marker, actor, dest, title, path, relative)
                outcome["english"] += 1
        else:
            outcome["no_home"] = relative
    elif action["english"]:
        outcome["no_home"] = relative
    try:
        _move_to_trash(library, folder, conn, marker, actor)
        outcome["trashed"] = 1
    except InvalidState as exc:
        outcome["error"] = str(exc).strip() or f"Could not trash {relative}."
    return outcome


def cleanup_summary(english: int, trashed: int, failures: list | None, no_home: list | None) -> str:
    """'Moved N English subtitles, trashed M folders, K failed with reasons'."""
    failed = list(failures or [])
    missing = [item for item in (no_home or []) if item]
    count = len(failed)
    if count:
        reasons = "; ".join((item.get("reason") or "failed") for item in failed[:8])
        text = (
            f"Moved {english} English subtitles, trashed {trashed} folders, "
            f"{count} failed with reasons: {reasons}"
        )
    else:
        text = f"Moved {english} English subtitles, trashed {trashed} folders, 0 failed."
    if missing:
        text += " No movie for: " + "; ".join(missing[:12]) + "."
    return text


def cleanup_old_subtitle_folders(settings, conn, actor: str, tmdb=None, on_folder=None) -> str:
    """Move English subtitles, then trash every old subtitle folder. One pass."""
    from keeper.libraries import libraries_for

    english_moved = 0
    trashed = 0
    no_home = []
    failures = []
    for library in libraries_for(settings):
        if library.kind not in {"movie", "tv"} or not library.writable or not library.root.is_dir():
            continue
        videos = _disk_videos(settings, library)
        history = _history(conn)
        for folder in find_subtitle_folders(library.root):
            relative = _from_library_root(settings, folder)
            if on_folder is not None:
                on_folder(relative)
            outcome = apply_subtitle_folder(
                settings, conn, relative, actor, tmdb, videos=videos, history=history
            )
            english_moved += outcome["english"]
            trashed += outcome["trashed"]
            if outcome["no_home"]:
                no_home.append(outcome["no_home"])
            if outcome["error"]:
                failures.append({"id": relative, "reason": outcome["error"]})
    return cleanup_summary(english_moved, trashed, failures, no_home)


def _trash_if_finished(library, folder, conn, marker: str, actor: str) -> None:
    from keeper.plex_apply import _move_to_trash

    if not folder.is_dir():
        return
    _english, _other, unknown = _classify_subs(iter_files(folder))
    if unknown or _english:
        return
    if any(_real_video(path) for path in iter_files(folder)):
        return
    _move_to_trash(library, folder, conn, marker, actor)
