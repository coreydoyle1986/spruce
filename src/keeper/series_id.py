"""Ranked evidence for a book's series and index.

Strongest first: the EPUB's own OPF, an ISBN from the OPF or the filename
looked up on Open Library, Wikidata, then the filename. A folder the file is
already in counts as local evidence. High means two sources agree on the
series and the index, or the OPF has both and nothing contradicts it.
"""

import re
from dataclasses import dataclass
from pathlib import PurePosixPath

_NUMBER_WORDS = {
    "one": "1", "two": "2", "three": "3", "four": "4", "five": "5", "six": "6",
    "seven": "7", "eight": "8", "nine": "9", "ten": "10", "eleven": "11", "twelve": "12",
    "thirteen": "13", "fourteen": "14", "fifteen": "15", "sixteen": "16",
    "seventeen": "17", "eighteen": "18", "nineteen": "19", "twenty": "20",
}
_ROMAN = {
    "i": "1", "ii": "2", "iii": "3", "iv": "4", "v": "5", "vi": "6", "vii": "7",
    "viii": "8", "ix": "9", "x": "10", "xi": "11", "xii": "12", "xiii": "13",
    "xiv": "14", "xv": "15", "xvi": "16", "xvii": "17", "xviii": "18", "xix": "19", "xx": "20",
}
_SMALL = {"of", "a", "an", "the", "and", "in", "on", "to", "for"}
_RANK = {"opf": 0, "hardcover": 1, "folder": 2, "filename": 3, "openlibrary": 4, "wikidata": 5}
_DISPLAY = {"hardcover": 0, "wikidata": 1, "openlibrary": 2}


@dataclass(frozen=True)
class Clue:
    source: str
    series: str
    index: str


def placeholder_series(name: str) -> bool:
    """none, n/a, and punctuation are not a series folder."""
    folded = re.sub(r"[^a-z0-9]+", "", str(name or "").casefold())
    return folded in {"", "none", "na", "null", "unknown", "n", "nil"}


_META_SERIES = re.compile(
    r"(?i)\b(?:reading\s+order|suggested|authors|companion|guide|universe|chronological|"
    r"publication\s+order|omnibus|collection|box\s*set|compilation)\b"
)


def meta_series(name: str) -> bool:
    """A reading-order or universe list is not the story's series."""
    return bool(_META_SERIES.search(name or ""))


def display_series_name(name: str) -> str:
    """Folder name for a series: no author prefix and no trailing index."""
    text = _strip_series_label(name)
    text = " ".join(text.replace("_", " ").split()).strip(" :-–—")
    return text


def parse_catalog_series_entries(name: str) -> list[tuple[str, str]]:
    """Every series in a concatenated catalog string, each with its own index."""
    text = _strip_author_prefix(" ".join(str(name or "").split()))
    if not text or placeholder_series(text):
        return []
    book = re.match(r"(?i)^(?P<name>.+?),\s*book\s+(?P<index>\d+(?:\.\d+)?)\s*$", text)
    if book:
        return [(book.group("name").strip(" ,:-"), book.group("index"))]
    marker = re.compile(
        r"(?i)(?:\(\s*#\s*(\d+(?:\.\d+)?)\s*\)|,\s*#\s*(\d+(?:\.\d+)?)|(?<![\w#])#\s*(\d+(?:\.\d+)?))"
    )
    matches = list(marker.finditer(text))
    entries: list[tuple[str, str]] = []
    if matches:
        cursor = 0
        for match in matches:
            series_name = text[cursor:match.start()].strip(" ,:-")
            index = match.group(1) or match.group(2) or match.group(3) or ""
            pieces = [piece.strip(" ,:-") for piece in series_name.split(",") if piece.strip(" ,:-")]
            for extra in pieces[:-1]:
                if not placeholder_series(extra):
                    entries.append((extra, ""))
            if pieces and not placeholder_series(pieces[-1]):
                entries.append((pieces[-1], index))
            cursor = match.end()
        tail = text[cursor:].strip(" ,:-")
        if tail and not placeholder_series(tail):
            entries.append((tail, ""))
    else:
        for chunk in re.split(r"\s*,\s*", text):
            chunk = chunk.strip(" ,:-")
            if chunk and not placeholder_series(chunk):
                entries.append((chunk, ""))
    main = [item for item in entries if not meta_series(item[0])]
    listed = [item for item in entries if meta_series(item[0])]
    return main + listed


def catalog_series_pair(name: str) -> tuple[str, str]:
    """First real series and the index written on that same series, not a later one's."""
    entries = parse_catalog_series_entries(name)
    if not entries:
        return "", ""
    return entries[0]


def mangled_series(name: str) -> str:
    """A concatenated catalog string is not one folder. Keep the first clean series."""
    return catalog_series_pair(name)[0]


def _without_trailing_title(series: str, title: str) -> str:
    """A series field sometimes repeats the book title after the series name."""
    text = " ".join(str(series or "").replace("_", " ").split()).strip(" -_")
    tail = [word for word in str(title or "").replace("_", " ").split() if word]
    words = text.split()
    if tail and len(words) > len(tail) and [word.casefold() for word in words[-len(tail):]] == [word.casefold() for word in tail]:
        text = " ".join(words[:-len(tail)]).strip(" -_")
    return text


def _strip_author_prefix(name: str) -> str:
    """'Last, First - Series' and 'First Last - Series' are the series, not the author."""
    text = " ".join(str(name or "").replace("_", " ").split())
    text = re.sub(r"(?i)^[^,\d]{2,60},\s+[^-\d]{2,60}\s+-\s+", "", text)
    text = re.sub(r"(?i)^(?:[A-Z][\w'.-]*\s+){1,4}-\s+", "", text)
    return text.strip(" :-–—")


def _strip_series_label(name: str) -> str:
    """Author prefix and a trailing index are not part of the series name."""
    text = _strip_author_prefix(name)
    stripped = re.sub(
        r"(?i)\s+(?:#\s*|(?:book|bk|volume|vol\.?|part)\s+)?\d{1,3}(?:\.\d+)?\s*$",
        "",
        text,
    ).strip(" :-–—")
    return stripped or text


def normalize_file_series(name: str) -> str:
    """Drop an author prefix, a trailing index, and a generic series-type suffix."""
    text = _strip_series_label(name)
    if placeholder_series(text):
        return ""
    return series_key(text)


def canonical_series(name: str) -> str:
    """One folder. Trailing Series, Saga, Trilogy and Cycle are not part of the name."""
    if placeholder_series(name):
        return ""
    text = mangled_series(name)
    text = re.sub(r"(?i)\b[0-9a-f]{32}\b", " ", text)
    text = " ".join(text.replace("_", " ").split())
    text = re.sub(r"\s*\(([^)]+)\)", lambda match: "" if _person_paren(match.group(1)) else match.group(0), text)
    text = re.sub(
        r"\s*\([^)]*(?:alternate\s+split|omnibus|collection|chronological|publication\s+order|universe|box\s*set)[^)]*\)",
        " ",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(r"(?i)\b(series|ser|saga|trilogy|duology|tetralogy|cycle|chronicles|chronicle|bk)\b", "", text)
    text = re.sub(r"(?i)\bbook\s+(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)\b", "", text)
    words = [word for word in text.split() if word.strip(" ,;-")]
    titled = []
    for index, word in enumerate(words):
        if index and word.casefold() in _SMALL:
            titled.append(word.casefold())
        elif any(char.isupper() for char in word[1:]):
            titled.append(word.strip(" ,;-"))
        else:
            core = word.strip(" ,;-")
            titled.append(core[:1].upper() + core[1:].lower() if core else core)
    return " ".join(part for part in titled if part).strip(" ,;-")


def _person_paren(inner: str) -> bool:
    """'(First Last)' is the author, not part of the series name."""
    words = [word for word in inner.replace(".", " ").split() if word]
    if not 2 <= len(words) <= 4:
        return False
    if any(char.isdigit() for char in inner):
        return False
    if re.search(r"(?i)\b(book|vol|volume|part|novel|omnibus|saga|trilogy)\b", inner):
        return False
    return all(word[:1].isupper() for word in words)


_IMPRINT_SERIES = re.compile(
    r"(?i)\b(?:masterworks|classics|library|collection|omnibus|anthology|editions|press|publishing|publisher)\b"
)


def imprint_series(name: str, publisher: str = "") -> bool:
    """A publisher shelf is not the story's series."""
    if _IMPRINT_SERIES.search(name or ""):
        return True
    return bool(publisher and series_key(name) and series_key(name) == series_key(publisher))


def series_related(left: str, right: str) -> bool:
    """True when two series names are the same, or one is a longer form of the other."""
    a = series_key(left).split()
    b = series_key(right).split()
    if not a or not b:
        return False
    if a == b:
        return True
    if len(a) <= len(b) and b[: len(a)] == a:
        return True
    return len(b) <= len(a) and a[: len(b)] == b


_ACRONYM_SKIP = {"the", "of", "a", "an", "and", "in", "to", "for"}


def _series_words(name: str) -> list[str]:
    text = re.sub(r"[^A-Za-z0-9]+", " ", str(name or ""))
    return [word for word in text.split() if word]


def series_initialism(short: str, long: str) -> bool:
    """True when short is the initials of the words in long.

    Small words may be kept or skipped, and a leading article may be dropped.
    The short name has to be one token of at least two letters.
    """
    token = re.sub(r"[^A-Za-z]", "", str(short or ""))
    if len(token) < 2 or not token.isalpha() or len(_series_words(short)) != 1:
        return False
    words = _series_words(long)
    if len(words) < 2:
        return False
    variants = [words]
    skipped = [word for word in words if word.casefold() not in _ACRONYM_SKIP]
    if skipped and skipped != words:
        variants.append(skipped)
    if words[0].casefold() in {"the", "a", "an"}:
        rest = words[1:]
        if rest:
            variants.append(rest)
            skipped_rest = [word for word in rest if word.casefold() not in _ACRONYM_SKIP]
            if skipped_rest and skipped_rest != rest:
                variants.append(skipped_rest)
    folded = token.casefold()
    for variant in variants:
        initials = "".join(word[0] for word in variant if word)
        if len(initials) >= 2 and initials.casefold() == folded:
            return True
    return False


def series_names_agree(left: str, right: str, left_index: str = "", right_index: str = "") -> bool:
    """Same series, a longer form, or an acronym when both series numbers agree."""
    if not left or not right:
        return False
    if series_key(left) and series_key(left) == series_key(right):
        return True
    if series_related(left, right):
        return True
    if not left_index or not right_index:
        return False
    if _slot_index(left_index) != _slot_index(right_index):
        return False
    return series_initialism(left, right) or series_initialism(right, left)


def _slot_index(value: str) -> str:
    text = str(value or "").strip().lstrip("0")
    if text.endswith(".0"):
        text = text[:-2]
    return text or ("0" if str(value or "").strip() else "")


def shorter_series_name(left: str, right: str) -> str:
    """The name with fewer significant words. Articles do not count."""
    if len(series_key(left).split()) <= len(series_key(right).split()):
        return left
    return right


def series_key(name: str) -> str:
    """Articles, an author prefix, a trailing index, and a saga word do not make a second series."""
    words = canonical_series(_strip_series_label(name)).casefold().split()
    while words and words[0] in {"a", "an", "the"}:
        words = words[1:]
    while words and words[-1] in {
        "saga", "trilogy", "duology", "tetralogy", "series", "ser", "cycle", "sequence",
        "chronicles", "chronicle", "books", "book", "bk",
    }:
        words.pop()
    return " ".join(words)


def _index(token: str) -> str:
    from keeper.epub import clean_series_index

    raw = str(token or "").strip().strip(".")
    word = _NUMBER_WORDS.get(raw.casefold()) or _ROMAN.get(raw.casefold())
    if word:
        return word
    return clean_series_index(raw.replace("_", "."))


def _numeric_index(token: str) -> str:
    value = _index(token)
    if re.fullmatch(r"\d+(?:\.\d+)?", value):
        return value
    return ""


def _title_case(text: str) -> str:
    words = [word for word in str(text or "").replace(":", " ").split() if word]
    titled = []
    for index, word in enumerate(words):
        if index and word.casefold() in _SMALL:
            titled.append(word.casefold())
        elif any(char.isupper() for char in word[1:]):
            titled.append(word)
        else:
            titled.append(word[:1].upper() + word[1:].lower())
    return " ".join(titled)


def _plain(text: str) -> str:
    return (
        (text or "")
        .replace("\u2019", "'")
        .replace("\u2018", "'")
        .replace("\u201c", '"')
        .replace("\u201d", '"')
    )


def _underscores(text: str) -> str:
    """A spaced underscore splits a title from what follows. A tight one marks a prefix."""
    text = _plain(text)
    text = re.sub(r"(?<=\d)_(?=\d)", ".", text)
    text = re.sub(r"\s+_\s+", " :: ", text)
    return text.replace("_", " : ")


def _fix_initials(text: str) -> str:
    """A single letter before '_' is an initial. 'J_R_ Quinn' becomes 'J. R. Quinn'."""
    previous = None
    while previous != text:
        previous = text
        text = re.sub(r"\b([A-Za-z])_", r"\1. ", text)
    text = re.sub(r"\b([A-Za-z])\.(?=[A-Za-z])", r"\1. ", text)
    return re.sub(r"\s+", " ", text).strip()


def _series_number_prefix(series: str) -> str:
    """'<Series> 7:', '<Series> #7:', and '<Series> Book 7 -' in front of a title."""
    words = [re.escape(word) for word in str(series or "").split() if word]
    if not words:
        return ""
    return rf"(?:{' '.join(words)})\s+(?:(?:book|bk|#)\s*)?\d+(?:\.\d+)?\s*(?:[:_\-–—]\s+|\s+)"


def strip_known_series(title: str, series: str) -> str:
    """Drop a known series name that sits in front of Book N, and a leading index."""
    text = re.sub(r"(?i)^\d{1,3}\s*[-–.]\s+", "", title or "").strip()
    prefix = _series_number_prefix(series)
    if prefix:
        stripped = re.sub(rf"(?i)^{prefix}", "", text).strip(" -:")
        if stripped and stripped.casefold() != text.casefold():
            text = stripped
    words = [re.escape(word) for word in str(series or "").split() if word]
    if words:
        series_re = r"\s+".join(words)
        text = re.sub(
            rf"(?i)\s+{series_re}\s*[,:\-–]*\s*(?:book|bk|#)\s*\d+(?:\.\d+)?\b",
            "",
            text,
        )
    return " ".join(text.split()).strip(" -:") or (title or "")


def strip_leading_author(title: str, author: str) -> str:
    """Drop 'Last, First - ' or 'First Last - ' when it repeats the book's author."""
    text = " ".join(str(title or "").split())
    raw = " ".join(str(author or "").split())
    if not text or not raw:
        return text
    forms = [raw]
    shown = normalize_author(raw)
    if shown:
        forms.append(shown)
    parts = (shown or raw).replace(",", " ").split()
    if len(parts) >= 2 and "," not in (shown or raw):
        forms.append(f"{parts[-1]}, {' '.join(parts[:-1])}")
    seen: set[str] = set()
    for form in forms:
        key = form.casefold()
        if not form or key in seen:
            continue
        seen.add(key)
        for separator in (" - ", " — ", " – "):
            prefix = form + separator
            if text.casefold().startswith(prefix.casefold()):
                text = text[len(prefix):].strip(" -")
    return text


def clean_catalog_query(title: str, author: str) -> tuple[str, str, list[str]]:
    """Title, author, and a second title to try when the first is Series: Book.

    'Quinn, Ada' becomes 'Ada Quinn'. A bracketed repeat of the name is
    dropped. '(Sample Cycle Book 2)' is not part of the title. A series
    glued to the front or the back is removed before the catalog is asked.
    """
    shown_author = normalize_author(_fix_initials(author or "")) or " ".join(_fix_initials(author or "").split())
    extras_seed: list[str] = []
    prepared = strip_leading_author(re.sub(r"(?<=[A-Za-z])_(?=[A-Za-z])", " ", _fix_initials(title or "")), shown_author or author)
    text = _uninvert_title(re.sub(r"\s+_+\s*|_+\s+", " : ", prepared))
    text = re.sub(r"(?i)^\[[^\]]+\]\s*[•·|:–\-]+\s*", "", text)
    text = re.sub(r"(?i)^\d{1,3}\s*[-–.]\s+", "", text).strip()
    parsed_title, parsed_series, parsed_index = parse_title_patterns(text)
    if parsed_title and parsed_series and (parsed_index or re.search(r"\([^)]+\)\s*$", title or "")):
        full = text
        if parsed_index:
            numbered = f"{parsed_series} {parsed_index}: {parsed_title}"
            if numbered.casefold() not in {full.casefold(), parsed_title.casefold()}:
                extras_seed.append(numbered)
        if full.casefold() != parsed_title.casefold():
            extras_seed.append(full)
        text = parsed_title
    else:
        stripped = comparable_book_title(text)
        text = stripped or text
    text = _uninvert_title(text)
    text = " ".join(text.split())
    text = re.sub(
        r"\s*\(([^)]*)\)",
        lambda match: "" if re.search(r"(?i)\b(book|vol\.?|volume|#|series)\b", match.group(1)) else match.group(0),
        text,
    )
    text = " ".join(text.split()).strip(" :-")
    extras: list[str] = []
    if ":" in text:
        from keeper.epub import _marketing_phrase

        left, right = [part.strip() for part in text.split(":", 1)]
        if right and _marketing_phrase(right) and left:
            text = left
        elif left and len(right.split()) >= 3:
            if text.casefold() != left.casefold():
                extras.append(text)
            text = left
        elif right and left and right.casefold() != text.casefold():
            extras.append(right)
            if left.casefold() != text.casefold():
                extras.append(left)
    for extra in extras_seed:
        if extra and extra.casefold() not in {text.casefold(), *(item.casefold() for item in extras)}:
            extras.append(extra)
    without_novel = re.sub(r"(?i)\s+a(?:\s+[\w']+){0,4}\s+novel\s*$", "", text).strip(" -:")
    if without_novel and without_novel.casefold() != text.casefold():
        extras.append(without_novel)
    return text, shown_author, extras


def comparable_book_title(title: str) -> str:
    """Title without a trailing Book N and without a leading series number."""
    text = " ".join(str(title or "").replace("_", " ").split())
    previous = None
    while text and text != previous:
        previous = text
        text = re.sub(r"(?i)(?:\s*[:\-–]\s*)?\b(?:book|bk)\s*#?\s*\d{1,3}\s*$", "", text).strip(" :-")
        text = re.sub(
            r"(?i)^(?!(?:19|20)\d{2}\b)(?:[A-Za-z][\w'’.-]*\s+){1,8}\d{1,3}\s*[-–:]\s+",
            "",
            text,
        ).strip()
    return " ".join(text.split()).strip(" :-")


def normalize_author(raw: str) -> str:
    """One display form. 'Last, First', initials, and several authors joined by ; & or and."""
    from keeper.epub import display_author

    text = re.sub(r"\s*\[[^\]]*\]", "", _plain(raw or ""))
    text = _fix_initials(text)
    text = re.sub(r"\s+", " ", text).strip(" ,")
    if not text or re.fullmatch(r"(?i)n\.?\s*p\.?", text):
        return ""
    chunks = re.split(r"\s*(?:;|&|\band\b)\s*", text)
    names = []
    for chunk in chunks:
        chunk = chunk.strip(" ,")
        if not chunk or re.fullmatch(r"(?i)n\.?\s*p\.?", chunk):
            continue
        shown = display_author("", chunk) or chunk
        shown = re.sub(r"\s+", " ", shown).strip(" ,")
        if shown:
            names.append(shown)
    shown = " & ".join(names)
    from keeper.epub import _space_initials

    return _space_initials(shown)


def filename_isbn(filename: str) -> str:
    match = re.search(r"(?i)(?:isbn(?:-?1?3)?\s*)?(97[89]\d{10})\b", filename or "")
    return match.group(1) if match else ""


def _strip_title_noise(text: str) -> tuple[str, str]:
    """Drop a subtitle. '(A Something Novel)' is a series hint, not part of the title."""
    hint = ""
    novel = re.search(r"(?i)\s*\((?:a\s+)?(?P<name>.+?)\s+novel\)\s*$", text)
    if novel:
        hint = canonical_series(novel.group("name"))
        text = text[: novel.start()].strip()
    text = re.sub(
        r"(?i)\s*[:,]?\s*(?:a novel|a fantasy litrpg adventure|a litrpg adventure)\b",
        "",
        text,
    ).strip(" _-")
    return text, hint


def _uninvert_title(text: str) -> str:
    """A comma-inverted title puts the last word first: 'Swords, A Storm of'."""
    bare = re.match(r"(?i)^(?P<head>[A-Za-z][\w' -]+?)\s*,\s*(?P<lead>The|A|An)\s*$", (text or "").strip())
    if bare and "," not in bare.group("head"):
        return _title_case(f"{bare.group('lead')} {bare.group('head')}")
    swapped = re.match(r"(?i)^(?P<head>[A-Za-z][\w']*)\s*,\s*(?P<lead>A|The)\s+(?P<tail>.+?\s+of)\s*$", text.strip())
    if swapped:
        return _title_case(f"{swapped.group('lead')} {swapped.group('tail')} {swapped.group('head')}")
    flipped = re.match(r"(?i)^(?P<head>[A-Za-z][\w']*)\s*,\s*(?P<lead>The|A)\s+(?P<tail>.+)$", text.strip())
    if flipped and len(flipped.group("head").split()) == 1:
        return _title_case(f"{flipped.group('lead')} {flipped.group('tail')} {flipped.group('head')}")
    return text


def _dangling(title: str) -> bool:
    return bool(re.search(r"(?i)\b(?:of|the|a|an|and|or)$", (title or "").strip()))


def parse_title_patterns(raw: str) -> tuple[str, str, str]:
    """Title, series, and index from a filename field. No particular book is special."""
    text, hint = _strip_title_noise(raw or "")
    text = " ".join(_underscores(text).split())
    text = re.sub(r"(?i)^\d{1,3}\s*[-–.]\s+", "", text).strip()
    if re.search(r"(?i)\bbook\s+#?\s*\d", text):
        def _aside(match: re.Match) -> str:
            return match.group(0) if re.search(r"(?i)\bbook\s+#?\s*\d", match.group(0)) else ""

        text = re.sub(r"\s*\([^)]*$", _aside, text)
        text = re.sub(r"(?i)\s*\([^)]*(?:saga|trilogy|series|cycle)[^)]*\)\s*$", _aside, text)
        text = text.strip()

    def pack(title: str, series: str, index: str) -> tuple[str, str, str]:
        chosen = series or hint
        shown = _uninvert_title(title) if title else ""
        return _title_case(shown) if shown else "", canonical_series(chosen) if chosen else "", _index(index) if index else ""

    spaced = re.match(r"(?i)^(?P<title>.+?)\s+::\s+(?P<rest>.+)$", text)
    if spaced:
        rest = spaced.group("rest").strip()
        numbered = re.match(r"(?i)^(?P<series>.+?)\s+book\s+#?\s*(?P<index>\d+(?:\.\d+)?)\s*$", rest)
        if numbered:
            return pack(spaced.group("title"), numbered.group("series"), numbered.group("index"))
        if len(rest.split()) > 6:
            return pack(spaced.group("title"), "", "")
        if rest and not re.search(r"\d", rest):
            return pack(spaced.group("title"), rest, "")
    bracket = re.match(r"(?i)^\[(?P<series>[^\]]+?)\]\s*[•·|:–\-]+\s*(?P<title>.+)$", text)
    if bracket:
        label = bracket.group("series").strip()
        index = ""
        numbered_label = re.match(r"(?i)^(?P<name>.+?)\s+(?P<index>\d{1,3})$", label)
        if numbered_label:
            label, index = numbered_label.group("name"), numbered_label.group("index")
        return pack(bracket.group("title"), label, index)
    lead_book = re.match(
        r"(?i)^(?P<series>.+?)\s+(?:book|bk)\s+#?\s*(?P<index>\d{1,3})\s*[:\-–]\s*(?P<title>.+)$",
        text,
    )
    if lead_book:
        return pack(lead_book.group("title"), lead_book.group("series"), lead_book.group("index"))
    lead = re.match(
        r"(?i)^(?P<series>.+?)\s+(?P<index>\d{1,2}(?:\.\d+)?)\s+-\s+(?P<title>.+)$",
        text,
    )
    if lead and not re.search(r"(?i)\bbook\b", lead.group("series")):
        return pack(lead.group("title"), lead.group("series"), lead.group("index"))
    _words = "|".join(_NUMBER_WORDS)
    word_parens = re.match(
        rf"(?i)^(?P<title>.+?)\s+\((?P<series>.+?)(?:\s*[:_]\s*|\s+)(?:book|volume|part)\s+(?P<index>{_words}|\d+(?:\.\d+)?)\)?\s*$",
        text,
    )
    if word_parens:
        return pack(word_parens.group("title"), word_parens.group("series"), word_parens.group("index"))
    in_parens = re.match(
        r"(?i)^(?P<title>.+?)\s+\((?P<series>.+?)\s*,?\s+(?:book\s+#?\s*|#\s*)(?P<index>\d+(?:\.\d+)?)\)?\s*$",
        text,
    )
    if in_parens:
        return pack(in_parens.group("title"), in_parens.group("series"), in_parens.group("index"))
    book_middle = re.match(
        r"(?i)^(?P<left>.+?)\s+:\s+(?P<middle>.+?)\s+:\s+book\s+(?P<index>[A-Za-z0-9.]+)\s*$",
        text,
    )
    if book_middle:
        left, middle = book_middle.group("left").strip(" :"), book_middle.group("middle").strip(" :")
        index = _index(book_middle.group("index"))
        if middle.casefold().startswith("the ") or "series" in middle.casefold():
            return _title_case(left), canonical_series(middle), index
        return _title_case(middle), canonical_series(left), index
    branded = re.match(
        r"(?i)^(?P<brand>.+?)\s+:\s+(?P<book>.+?)\s+book\s+#?\s*(?P<index>\d+(?:\.\d+)?)\s*$",
        text,
    )
    if branded:
        book = branded.group("book").strip(" :")
        brand = branded.group("brand").strip(" :")
        if len(book.split()) == 1 and len(brand.split()) == 2:
            return pack(book, brand, branded.group("index"))
        return pack(brand, book, branded.group("index"))
    open_paren = re.match(r"(?i)^(?P<title>.+?)\s+\((?P<series>[^)]+)$", text)
    if open_paren and "book" not in open_paren.group("series").casefold():
        return pack(open_paren.group("title"), open_paren.group("series"), "")
    colon = re.match(r"(?i)^(?P<left>.+?)\s*:\s+(?P<right>.+)$", text)
    if colon and "book" not in colon.group("right").casefold() and not re.search(r"\d", colon.group("left").split()[-1]):
        right = colon.group("right")
        from keeper.epub import _marketing_phrase

        if _marketing_phrase(right):
            return pack(colon.group("left"), hint, "")
        if re.search(r"(?i)\b(?:trilogy|saga|novella|series|cycle)\b", right):
            return pack(colon.group("left"), right, "")
        if len(right.split()) <= 4 and len(colon.group("left").split()) <= 6 and not _marketing_phrase(right):
            return pack(right, colon.group("left"), "")
        if len(right.split()) > 6:
            return pack(colon.group("left"), hint, "")
    numbered = re.match(r"(?i)^(?P<series>.+?)\s+(?P<index>\d+(?:\.\d+)?)\s+:\s+(?P<title>.+)$", text)
    if numbered:
        return _title_case(numbered.group("title")), canonical_series(numbered.group("series")), _index(numbered.group("index"))
    comma_book = re.match(
        r"(?i)^(?P<title>.+?)\s+:\s+(?P<series>.+?),\s*book\s+(?P<index>[A-Za-z0-9.]+)\s*$",
        text,
    )
    if comma_book:
        return _title_case(comma_book.group("title")), canonical_series(comma_book.group("series")), _index(comma_book.group("index"))
    comma_named = re.match(
        r"(?i)^(?P<title>.+?),\s+(?P<series>.+?)\s+:\s+book\s+(?P<index>[A-Za-z0-9.]+)\s*$",
        text,
    )
    if comma_named:
        return _title_case(comma_named.group("title")), canonical_series(comma_named.group("series")), _index(comma_named.group("index"))
    hash_form = re.match(r"(?i)^(?P<title>.+?)\s+\((?P<series>[^)#]+?)\s*#\s*(?P<index>\d+(?:\.\d+)?)\)\s*$", text)
    if hash_form:
        return _title_case(hash_form.group("title")), canonical_series(hash_form.group("series")), _index(hash_form.group("index"))
    parenthetical = re.match(r"(?i)^(?P<title>.+?)\s+\((?P<series>[^)]+)\)\s*$", text)
    if parenthetical and "series" not in parenthetical.group("title").casefold():
        return _title_case(parenthetical.group("title")), canonical_series(parenthetical.group("series")), ""
    series_word = re.match(r"(?i)^(?P<left>.+)\s+series,\s*book\s+(?P<index>[A-Za-z0-9.]+)\s*$", text)
    if series_word:
        words = series_word.group("left").split()
        if len(words) >= 4:
            return _title_case(" ".join(words[:-2])), canonical_series(" ".join(words[-2:])), _index(series_word.group("index"))
    dash_book = re.match(
        r"(?i)^(?P<title>.+?)\s+-\s+(?P<series>.+?),\s*book\s+(?P<index>\d+(?:\.\d+)?)\s*$",
        text,
    )
    if dash_book:
        return pack(dash_book.group("title"), dash_book.group("series"), dash_book.group("index"))
    words_book = re.match(r"(?i)^(?P<body>.+?)\s+(?:book|bk)\s+#?\s*(?P<index>\d{1,3})\s*$", text)
    if words_book:
        body = words_book.group("body").strip()
        if ":" in body:
            left, right = [part.strip(" :-") for part in body.split(":", 1)]
            if left and right:
                return pack(left, right, words_book.group("index"))
        words = body.split()
        if len(words) >= 5:
            return pack(" ".join(words[:2]), " ".join(words[2:]), words_book.group("index"))
        if len(words) >= 3:
            series_len = 2 if len(words) >= 4 else 1
            return pack(" ".join(words[:-series_len]), " ".join(words[-series_len:]), words_book.group("index"))
    book_tail = re.match(r"(?i)^(?P<series>.+?),\s*book\s+(?P<index>[A-Za-z0-9.]+)\s*$", text)
    if book_tail:
        return pack("", book_tail.group("series"), book_tail.group("index"))
    shown = _uninvert_title(text)
    if hint and not re.search(r"\d", shown):
        return pack(shown, hint, "")
    return pack(shown, "", "")


def series_candidates(field: str) -> list[tuple[str, str]]:
    """Every series named in a ';'-separated field, not only the first or the last."""
    raw = " ".join(_plain(field or "").split())
    parts = [part.strip(" ,") for part in re.split(r"\s*;\s*", raw) if part.strip(" ,")]
    found: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for part in parts or ([raw] if raw else []):
        name, index, _year = parse_series_field(_strip_author_prefix(part if ";" not in part else part))
        if not name:
            continue
        key = (series_key(name), index or "")
        if key in seen or not key[0]:
            continue
        seen.add(key)
        found.append((name, index or ""))
    return found


def parse_series_field(field: str) -> tuple[str, str, int | None]:
    text = _fix_initials(" ".join(_plain(field).split()))
    if not text:
        return "", "", None
    text = re.sub(r"\b((?:19|20)\d{2})-\d{2}-\d{2}\b", r"\1", text)
    text = re.sub(r"\b((?:19|20)\d{2});(?:19|20)\d{2}\b", r"\1", text)
    text = re.sub(r"(?i)\b(first edition|\d+(?:st|nd|rd|th)\s+edition|edition|place of publication not identified|anonymous|n\.?\s*p\.?)\b", " ", text)
    text = re.sub(r"(?i),?\s*(?:new york|london)(?:\s*,\s*[A-Za-z]{2})?\b", " ", text)
    years = re.findall(r"\b(?:19|20)\d{2}\b", text)
    year = int(years[0]) if years else None
    text = re.sub(r"\b(?:19|20)\d{2}\b", " ", text)
    text = re.sub(r"\s+", " ", text).strip(" ,;")
    if ";" in text:
        best: tuple[float, str, str, int | None] | None = None
        for part in text.split(";"):
            name, index, part_year = parse_series_field(part)
            if not name:
                continue
            try:
                number = float(index) if index else 9999
            except ValueError:
                number = 9999
            if best is None or (number <= 40 and (best[0] > 40 or number < best[0])):
                best = (number, name, index, part_year or year)
        if best is not None:
            return best[1], best[2], best[3]
    text = re.sub(r"(?i)\bv[._\s]+(?=\d)", "", text).strip(" ,;")
    if not text:
        return "", "", year
    if re.search(r"(?i)\b(llc|ltd|inc|press|publishing|publisher|imprint|agency|books|house|source|originals|group)\b", text) and not re.search(r"\d", text):
        return "", "", year
    if _numeric_index(text):
        return "", _numeric_index(text), year
    numbered = re.match(
        r"(?i)^(?P<series>.+?)\s*(?:#\s*|,\s*|(?:book|volume|part)\s+)(?P<index>\d+(?:[._]\d+)?|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty)(?:\s*,\s*\d+(?:[._]\d+)?)?\s*$",
        text,
    )
    if numbered:
        return canonical_series(numbered.group("series")), _index(numbered.group("index").replace("_", ".")), year
    trailing = re.match(
        r"(?i)^(?P<series>.+?)\s+(?P<index>\d+(?:[._]\d+)?|one|two|three|four|five|six|seven|eight|nine|ten)\s*$",
        text,
    )
    if trailing and not re.search(r"(?i)\b(?:isbn|md5|archive)\b", trailing.group("series")):
        return canonical_series(trailing.group("series")), _index(trailing.group("index")), year
    if re.search(r"(?i)\b(?:isbn|md5|archive)\b", text):
        return "", "", year
    return canonical_series(text), "", year


def _series_author_lead(segment: str) -> tuple[str, str, str] | None:
    """'First Last - Series 02' is the author and the series, not the title."""
    from keeper.epub import looks_like_person

    match = re.match(
        r"(?i)^(?P<who>.+?)\s+-\s+(?P<series>.+?)\s+(?P<index>\d{1,2}(?:\.\d+)?)\s*$",
        (segment or "").strip(),
    )
    if match is None:
        return None
    who = normalize_author(match.group("who"))
    if not who or not looks_like_person(who):
        return None
    return who, canonical_series(match.group("series")), match.group("index")


def _comma_article_title(text: str) -> str:
    """'Noun, A Rest' and 'Noun, The' are inverted titles."""
    raw = (text or "").strip()
    if not re.match(r"(?i)^[^,]+,\s*(?:a|an|the)\b", raw):
        return ""
    flipped = _uninvert_title(raw)
    if flipped.casefold() == raw.casefold():
        return ""
    return flipped


def _author_first(field: str) -> tuple[str, str] | None:
    """'Last, First - Series 03' or 'Last, First - Series 02 - Title'."""
    match = re.match(r"^(?P<who>[^,]+,\s*[^-\d][^:]*?)\s+-\s+(?P<rest>.+)$", field.strip())
    if match is None or "," not in match.group("who"):
        return None
    who = normalize_author(match.group("who"))
    if not who:
        return None
    return who, match.group("rest").strip()


def filename_clue(filename: str) -> tuple[str, str, str, str, int | None] | None:
    """Title, series, index, author, year. None when the name has no structure to read."""
    from keeper.epub import looks_junk

    stem = PurePosixPath(str(filename or "")).stem
    stem = re.sub(r"\s*\(\d+\)\s*$", "", stem).strip()
    if " -- " not in stem and not re.search(r"(?i)(book\s+\w+|series|_)", stem):
        return None
    author = ""
    year = None
    series = ""
    index = ""
    title_raw = stem
    if " -- " in stem:
        parts = [part.strip() for part in stem.split(" -- ") if part.strip()]
        if parts and "archive" in parts[-1].casefold() and "anna" in parts[-1].casefold():
            parts = parts[:-1]
        if len(parts) < 2:
            return None
        title_raw = parts[0]
        author = normalize_author(parts[1]) if len(parts) > 1 else ""
        named = _series_author_lead(parts[0])
        if named and len(parts) >= 2:
            author, series, index = named
            title_raw = _uninvert_title(parts[1])
            if title_raw == parts[1].strip() and "," in parts[1] and not re.search(r"\d", parts[1]):
                head, tail = [piece.strip() for piece in parts[1].split(",", 1)]
                if head and tail:
                    title_raw = _title_case(f"{tail} {head}")
            if len(parts) > 2 and re.fullmatch(r"(?:19|20)\d{2}", parts[2].strip()):
                year = int(parts[2].strip())
            title, pattern_series, pattern_index = parse_title_patterns(title_raw)
            if pattern_series and not series:
                series = pattern_series
            if pattern_index and not index:
                index = pattern_index
            title = _uninvert_title(title or title_raw)
            title = re.sub(r"\b[0-9a-fA-F]{32}\b", "", title or "").strip()
            if title and not looks_junk(title):
                return title, series, _index(index) if index else "", author, year
        flipped = _comma_article_title(parts[1]) if len(parts) > 1 else ""
        if named and flipped:
            author, series, index = named
            title_raw = flipped
        led = None if named and flipped else _author_first(title_raw)
        if led is not None:
            author = led[0] or author
            embedded = re.match(
                r"(?i)^(?P<series>.+?)\s+(?P<index>\d{1,2}(?:\.\d+)?)\s*(?:-\s*(?P<title>.+))?$",
                led[1],
            )
            if embedded:
                series = canonical_series(embedded.group("series"))
                index = embedded.group("index")
                title_raw = embedded.group("title") or ""
            else:
                title_raw = led[1]
            if len(parts) > 1 and _uninvert_title(parts[1]) != parts[1]:
                title_raw = parts[1]
        field_series, field_index, field_year = parse_series_field(parts[2] if len(parts) > 2 else "")
        if field_series:
            series = field_series
        if field_index:
            index = field_index
        if field_year:
            year = field_year
        if author and series and series_key(series) == series_key(author):
            series, index = "", ""
    title, pattern_series, pattern_index = parse_title_patterns(title_raw)
    if pattern_series and series and title and series_key(series) == series_key(title):
        series = pattern_series
        if pattern_index:
            index = pattern_index
    elif pattern_series and (not series or not index):
        series = pattern_series
    elif pattern_series and series and series_key(pattern_series) == series_key(series):
        series = canonical_series(pattern_series) or series
    if pattern_index and not index:
        index = pattern_index
    title = _uninvert_title(title)
    title = re.sub(r"\b[0-9a-fA-F]{32}\b", "", title or "").strip()
    if not title or looks_junk(title):
        return None
    if re.search(r"(?i)anna.?s archive|isbn|md5", title):
        return None
    return title, series, _index(index) if index else "", author, year


def kept_numbered_series(meta) -> tuple[str, str]:
    """Folder or OPF series and index, when no catalog names a different literary series."""
    from keeper.wikidata import non_book_series

    folder = " ".join(str(getattr(meta, "folder_series", "") or "").split())
    folder_index = str(getattr(meta, "folder_index", "") or "").strip()
    opf = " ".join(str(getattr(meta, "opf_series", "") or getattr(meta, "file_series", "") or "").split())
    opf_index = str(getattr(meta, "opf_index", "") or getattr(meta, "file_index", "") or "").strip()
    literary = []
    for raw in (
        getattr(meta, "hc_series", ""),
        getattr(meta, "ol_series", ""),
        getattr(meta, "wd_series", ""),
    ):
        name = " ".join(str(raw or "").split())
        if name and series_key(name) and not non_book_series(name):
            literary.append(name)

    def conflicts(name: str) -> bool:
        if not name or not series_key(name) or non_book_series(name):
            return True
        return any(series_key(other) != series_key(name) for other in literary)

    if folder and folder_index and not conflicts(folder):
        if opf and series_key(opf) and not non_book_series(opf) and series_key(opf) != series_key(folder):
            return "", ""
        return folder, folder_index
    if opf and opf_index and not conflicts(opf):
        return opf, opf_index
    return "", ""


def folder_clue(relative: str) -> tuple[str, str]:
    """Books/Series/05 - Title.epub is evidence of that series and index."""
    parts = [part for part in str(relative or "").replace("\\", "/").split("/") if part]
    if len(parts) < 3:
        return "", ""
    library, folder, leaf = parts[0], parts[-2], parts[-1]
    if library.casefold() not in {"books", "book"}:
        return "", ""
    if folder.casefold() in {"books", "book"}:
        return "", ""
    match = re.match(r"(?i)^(\d+(?:\.\d+)?)\s+-\s+", PurePosixPath(leaf).stem)
    index = _index(match.group(1)) if match else ""
    return " ".join(folder.split()), index


def clues_for(meta) -> list[Clue]:
    found = []
    if meta.opf_series:
        found.append(Clue("opf", canonical_series(meta.opf_series), _index(meta.opf_index)))
    if getattr(meta, "hc_series", ""):
        name, embedded = catalog_series_pair(meta.hc_series)
        found.append(Clue("hardcover", canonical_series(name) or name, _index(embedded or meta.hc_index)))
    if meta.folder_series:
        found.append(Clue("folder", " ".join(str(meta.folder_series).split()), _index(meta.folder_index)))
    if meta.name_series:
        found.append(Clue("filename", canonical_series(meta.name_series), _index(meta.name_index)))
    if meta.ol_series:
        name, embedded = catalog_series_pair(meta.ol_series)
        found.append(Clue("openlibrary", canonical_series(name) or name, _index(embedded or meta.ol_index)))
    if meta.wd_series:
        name, embedded = catalog_series_pair(meta.wd_series)
        found.append(Clue("wikidata", canonical_series(name) or name, _index(embedded or meta.wd_index)))
    return [clue for clue in found if clue.series]


def apply_series_decision(meta) -> bool:
    """Set the series from agreeing evidence. Return True when this decided confidence."""
    clues = clues_for(meta)
    if not clues and not meta.series:
        return False
    clusters: dict[str, list[Clue]] = {}
    for clue in clues:
        key = series_key(clue.series)
        for other in clues:
            if other is clue or not clue.index or clue.index != other.index:
                continue
            if series_initialism(clue.series, other.series):
                key = series_key(other.series) or key
                break
        clusters.setdefault(key, []).append(clue)
    best = None
    for group in clusters.values():
        sources = {clue.source for clue in group}
        if len(sources) < 2 or not any(clue.index for clue in group):
            continue
        if best is None or len(sources) > len({clue.source for clue in best}):
            best = group
    if best is not None:
        votes: dict[str, set[str]] = {}
        for clue in best:
            if clue.index:
                votes.setdefault(clue.index, set()).add(clue.source)
        ranked_indexes = sorted(votes, key=lambda item: (-len(votes[item]), item))
        if len(ranked_indexes) > 1 and len(votes[ranked_indexes[0]]) == len(votes[ranked_indexes[1]]):
            best = None
    if best is not None:
        ranked = sorted(
            best,
            key=lambda clue: (_DISPLAY.get(clue.source, 3), _RANK.get(clue.source, 9)),
        )
        display = ranked[0]
        chosen_index = ranked_indexes[0]
        previous = meta.series
        meta.series = display.series
        meta.series_index = chosen_index
        if not previous or series_key(previous) != series_key(display.series) or not meta.series_source:
            meta.series_source = {"opf": "file", "folder": "file", "filename": "filename", "hardcover": "hardcover"}.get(display.source, display.source)
        names = ", ".join(sorted({clue.source for clue in best}))
        meta.notes.append(f"Series {display.series} {chosen_index} is confirmed by {names}.")
        outliers = [
            clue
            for clue in clues
            if not series_names_agree(clue.series, display.series, clue.index, chosen_index)
        ]
        if outliers:
            meta.notes.append("A source named a different series and was set aside.")
        meta.needs_look = False
        return True
    hardcover = next((clue for clue in clues if clue.source == "hardcover" and clue.index), None)
    opposed = {}
    for clue in clues:
        if hardcover and not series_names_agree(clue.series, hardcover.series, clue.index, hardcover.index):
            opposed.setdefault(series_key(clue.series), set()).add(clue.source)
    if hardcover is not None and getattr(meta, "hc_sure", False) and not any(len(sources) >= 2 for sources in opposed.values()):
        meta.series = hardcover.series
        meta.series_index = hardcover.index
        meta.series_source = "hardcover"
        meta.notes.append(f"Series {hardcover.series} {hardcover.index} is confirmed by hardcover.")
        meta.needs_look = False
        return True
    explicit = [clue for clue in clues if clue.source in {"filename", "opf", "folder"} and clue.index]
    if explicit and all(
        series_names_agree(clue.series, explicit[0].series, clue.index, explicit[0].index) for clue in clues
    ):
        indexes = {clue.index for clue in clues if clue.index}
        if len(indexes) == 1:
            meta.series = explicit[0].series
            meta.series_index = next(iter(indexes))
            meta.series_source = {"opf": "file", "folder": "file", "filename": "filename"}.get(explicit[0].source, explicit[0].source)
            file_only = {clue.source for clue in explicit} <= {"filename", "folder"} and not any(
                getattr(meta, name, "") for name in ("ol_series", "hc_series", "wd_series", "opf_series")
            )
            if file_only:
                meta.grammar_only = True
                meta.needs_look = True
                meta.notes.append("The filename is the only source for this series, so this needs a look.")
                return False
            meta.notes.append(f"Series {meta.series} {meta.series_index} is confirmed by {explicit[0].source}.")
            meta.needs_look = False
            return True
    opf = next((clue for clue in clues if clue.source == "opf" and clue.index), None)
    if opf is not None:
        contradicted = any(
            not series_names_agree(clue.series, opf.series, clue.index or opf.index, opf.index)
            or (clue.index and clue.index != opf.index)
            for clue in clues
            if clue.source != "opf"
        )
        support = [
            clue
            for clue in clues
            if clue.source != "opf"
            and series_names_agree(clue.series, opf.series, clue.index or opf.index, opf.index)
            and (not clue.index or not opf.index or clue.index == opf.index)
        ]
        if support and not contradicted:
            meta.series = opf.series
            meta.series_index = opf.index
            meta.series_source = "file"
            meta.notes.append(f"Series {opf.series} {opf.index} agrees with {support[0].source}.")
            meta.needs_look = False
            return True
        if not contradicted:
            meta.series = opf.series
            meta.series_index = opf.index
            meta.series_source = "file"
            meta.needs_look = True
            meta.notes.append("The series is only in the book, so this needs a look.")
            return False
    if meta.series:
        meta.series = canonical_series(meta.series) or meta.series
    return False


def _strong_series_slot(meta, series: str, index: str) -> bool:
    """Hardcover or Wikidata places this book in this series slot."""
    for name, number in (
        (getattr(meta, "hc_series", ""), getattr(meta, "hc_index", "")),
        (getattr(meta, "wd_series", ""), getattr(meta, "wd_index", "")),
    ):
        if name and number and series_names_agree(str(name), series, str(number), index):
            return True
    return False


def _restore_series_after_collision(meta) -> None:
    """Drop a weak slot claim. Keep a series that Hardcover or Wikidata actually named."""
    hc_series = str(getattr(meta, "hc_series", "") or "")
    hc_index = str(getattr(meta, "hc_index", "") or "")
    wd_series = str(getattr(meta, "wd_series", "") or "")
    wd_index = str(getattr(meta, "wd_index", "") or "")
    if hc_series:
        meta.series = hc_series
        meta.series_index = hc_index
        meta.series_source = "hardcover"
    elif wd_series:
        meta.series = wd_series
        meta.series_index = wd_index
        meta.series_source = "wikidata"
    else:
        meta.series = ""
        meta.series_index = ""
        meta.series_source = ""
    meta.notes = [note for note in meta.notes if "share this series number" not in note]


def resolve_series_slot_collisions(metas: list) -> None:
    """A lower-authority slot claim yields to Hardcover or Wikidata.

    When one book is confirmed in the slot and the other book's claim is only
    from the file or Open Library, the unconfirmed book loses that series.
    Two strong claims for the same slot stay in Needs review.
    """
    from keeper.epub import _author_key, _fold

    def author_of(meta) -> str:
        return _author_key(getattr(meta, "author", "")) or _fold(getattr(meta, "author", ""))

    groups: dict[tuple[str, str, str], list] = {}
    for meta in metas:
        if getattr(meta, "omnibus", False) or not meta.series or not meta.series_index:
            continue
        key = (author_of(meta), series_key(meta.series), _slot_index(meta.series_index) or "0")
        groups.setdefault(key, []).append(meta)
    for members in groups.values():
        titles = {_fold(meta.title) for meta in members if meta.title}
        if len(titles) < 2:
            continue
        series = members[0].series
        index = str(members[0].series_index)
        strong = [meta for meta in members if _strong_series_slot(meta, series, index)]
        strong_titles = {_fold(meta.title) for meta in strong if meta.title}
        if len(strong_titles) != 1:
            continue
        for meta in members:
            if meta in strong:
                meta.notes = [note for note in meta.notes if "share this series number" not in note]
                continue
            _restore_series_after_collision(meta)


def flag_series_collisions(metas: list) -> None:
    """Two different books on one series number both need a look."""
    from keeper.epub import _author_key, _fold

    resolve_series_slot_collisions(metas)

    def author_of(meta) -> str:
        return _author_key(getattr(meta, "author", "")) or _fold(getattr(meta, "author", ""))

    groups: dict[tuple[str, str, str], list] = {}
    for meta in metas:
        if getattr(meta, "omnibus", False) or not meta.series or not meta.series_index:
            continue
        key = (author_of(meta), series_key(meta.series), str(meta.series_index).lstrip("0") or "0")
        groups.setdefault(key, []).append(meta)
    for members in groups.values():
        titles = {_fold(meta.title) for meta in members if meta.title}
        if len(titles) < 2:
            continue
        for meta in members:
            meta.needs_look = True
            if not any("share this series number" in note for note in meta.notes):
                meta.notes.append("Two different books share this series number, so this needs a look.")


def corroborate_library(metas: list) -> None:
    """Other books by the same author are a source. A series that is really a title is not."""
    from keeper.epub import _author_key, _fold

    def author_of(meta) -> str:
        return _author_key(getattr(meta, "author", "")) or _fold(getattr(meta, "author", ""))

    titles: dict[tuple[str, str], list] = {}
    for meta in metas:
        if getattr(meta, "omnibus", False):
            continue
        key = author_of(meta)
        title_key = series_key(getattr(meta, "title", ""))
        if key and title_key:
            titles.setdefault((key, title_key), []).append(meta)
    for meta in metas:
        if getattr(meta, "omnibus", False) or not meta.series:
            continue
        key = (author_of(meta), series_key(meta.series))
        for host in titles.get(key, []):
            if host is meta or not host.series:
                continue
            if series_key(host.series) == key[1]:
                continue
            meta.series = host.series
            if not meta.series_index and host.series_index and series_key(meta.title) == series_key(host.title):
                meta.series_index = host.series_index
            meta.notes.append(
                f"Series {host.series} matches the other books by this author."
            )
            break
    for meta in metas:
        if getattr(meta, "omnibus", False) or not meta.series:
            continue
        if series_key(meta.series) != series_key(meta.title):
            continue
        others: dict[str, str] = {}
        for other in metas:
            if other is meta or author_of(other) != author_of(meta) or not other.series:
                continue
            if series_key(other.series) == series_key(other.title):
                continue
            key = series_key(other.series)
            previous = next((item for item in others if series_related(item, key) or series_related(key, item)), "")
            if previous:
                if len(key.split()) < len(previous.split()):
                    name = others.pop(previous)
                    others[key] = shorter_series_name(other.series, name)
                continue
            others[key] = other.series
        if len(others) != 1:
            continue
        series_name = next(iter(others.values()))
        index = str(meta.series_index or "")
        taken = any(
            other is not meta
            and author_of(other) == author_of(meta)
            and series_key(other.series) == series_key(series_name)
            and str(other.series_index or "") == index
            and index
            and _fold(other.title) != _fold(meta.title)
            for other in metas
        )
        if taken or not index:
            continue
        meta.series = series_name
        meta.series_source = "library"
        meta.notes.append(f"Series {series_name} {index} matches the other books by this author.")
    named: dict[str, dict[str, str]] = {}
    for meta in metas:
        if getattr(meta, "omnibus", False) or not meta.series:
            continue
        named.setdefault(author_of(meta), {}).setdefault(series_key(meta.series), meta.series)
    for meta in metas:
        if getattr(meta, "omnibus", False) or meta.series:
            continue
        title_key = series_key(getattr(meta, "title", ""))
        index = _numeric_index(getattr(meta, "name_index", "") or getattr(meta, "series_index", "") or getattr(meta, "file_index", ""))
        series = named.get(author_of(meta), {}).get(title_key, "")
        if not title_key or not index or not series:
            continue
        meta.series = series
        meta.series_index = index
        meta.series_source = meta.series_source or "library"
        meta.notes.append(f"Series {series} {index} follows the other books by this author.")
    for meta in metas:
        if getattr(meta, "omnibus", False) or not meta.series:
            continue
        if any("other books by this author" in note for note in meta.notes):
            continue
        if any(
            other is not meta
            and author_of(other) == author_of(meta)
            and other.series
            and series_key(other.series) == series_key(meta.series)
            for other in metas
        ):
            meta.notes.append(f"Series {meta.series} matches the other books by this author.")
    for meta in metas:
        if getattr(meta, "hc_sure", False) and getattr(meta, "hc_series", "") and getattr(meta, "hc_index", ""):
            meta.series = meta.hc_series
            meta.series_index = meta.hc_index
            meta.series_source = "hardcover"
    resolve_series_slot_collisions(metas)
    _repair_years(metas, author_of)
    groups: dict[tuple[str, str], list] = {}
    for meta in metas:
        if getattr(meta, "omnibus", False) or not meta.series or not author_of(meta):
            continue
        groups.setdefault((author_of(meta), series_key(meta.series)), []).append(meta)
    for group in groups.values():
        if len(group) < 2:
            continue
        titles_at: dict[str, set[str]] = {}
        for meta in group:
            if meta.series_index:
                titles_at.setdefault(str(meta.series_index), set()).add(_fold(meta.title))
        for meta in group:
            if not meta.series_index:
                meta.needs_look = True
                if not any("number was not" in note for note in meta.notes):
                    meta.notes.append("The series number was not in the file, so this needs a look.")
                continue
            shared = titles_at.get(str(meta.series_index), set())
            if len(shared) > 1:
                meta.needs_look = True
                if not any("share this series number" in note for note in meta.notes):
                    meta.notes.append("Two different books share this series number, so this needs a look.")
                continue
            stated = bool(meta.name_series or meta.opf_series or meta.ol_series or meta.wd_series or meta.series_source == "library")
            if not stated:
                continue
            if any("confirmed by" in note or "nothing contradicts" in note for note in meta.notes) and not meta.needs_look:
                continue
            meta.needs_look = False
            meta.notes.append(f"Series {meta.series} {meta.series_index} is confirmed by your library.")
    for meta in metas:
        if getattr(meta, "omnibus", False) or not meta.series:
            continue
        if series_key(meta.series) != series_key(meta.title):
            continue
        backed = any(
            other is not meta
            and author_of(other) == author_of(meta)
            and series_key(other.series) == series_key(meta.series)
            and series_key(other.title) != series_key(meta.series)
            for other in metas
        )
        if backed:
            continue
        meta.needs_look = True
        if not any("same as the title" in note for note in meta.notes):
            meta.notes.append("The series name is the same as the title, so this needs a look.")
    for meta in metas:
        _drop_subtitle_series(meta)
    authors_with_series = {author_of(meta) for meta in metas if meta.series and author_of(meta)}
    for meta in metas:
        if getattr(meta, "omnibus", False):
            continue
        if not meta.series:
            shelf_name, shelf_index = kept_numbered_series(meta)
            if shelf_name:
                meta.series = shelf_name
                meta.series_index = meta.series_index or shelf_index
                meta.series_source = meta.series_source or "file"
                meta.catalog_no_series = False
        if meta.series:
            continue
        if author_of(meta) and author_of(meta) in authors_with_series:
            if getattr(meta, "catalog_no_series", False):
                continue
            meta.needs_look = True
            if not any("has a series in the library" in note for note in meta.notes):
                meta.notes.append("This author has a series in the library, so a book with no series needs a look.")
            continue
        if getattr(meta, "catalog_no_series", False):
            meta.needs_look = False
            meta.notes = [note for note in meta.notes if "Only one source confirms" not in note]
            if not any("catalog record has no series" in note for note in meta.notes):
                meta.notes.append("A catalog record has no series, and this author has no other series in the library.")
    from keeper.epub import polish_book_title
    from collections import Counter

    peers = Counter(
        series_key(getattr(meta, "folder_series", "") or "")
        for meta in metas
        if series_key(getattr(meta, "folder_series", "") or "")
    )
    taken: dict[str, set[str]] = {}
    for meta in metas:
        key = series_key(getattr(meta, "folder_series", "") or "")
        number = str(getattr(meta, "folder_index", "") or getattr(meta, "series_index", "") or "")
        if key and number:
            taken.setdefault(key, set()).add(number)
    known = {key for key, count in peers.items() if count >= 1}
    folder_names: dict[str, str] = {}
    for meta in metas:
        exact = " ".join(str(getattr(meta, "folder_series", "") or "").split())
        key = series_key(exact)
        if key and key not in folder_names:
            folder_names[key] = exact
    for meta in metas:
        key = series_key(getattr(meta, "folder_series", "") or "")
        if key and peers[key] >= 2:
            meta.library_series_peers = True
        meta.known_library_series = known
        meta.library_folder_names = folder_names
        own = str(getattr(meta, "folder_index", "") or "")
        others = set(taken.get(key, set()))
        if own:
            others.discard(own)
        meta.folder_taken_indexes = others
        polish_book_title(meta)


def match_title_in_series(title: str, books: list[tuple[str, str, str]]) -> tuple[str, str, str] | None:
    """Find this title in a series list. A subtitle after a colon matches on its own."""
    from keeper.hardcover import _subtitle_score, _title_score

    best = None
    best_score = 0.0
    for book_title, index, series_name in books:
        from keeper.identify import catalog_completion

        score = max(_title_score(title, book_title), _subtitle_score(title, book_title))
        if catalog_completion(title, book_title):
            score = max(score, 0.92)
        wanted = series_key(title.split(":")[-1] if ":" in title else title)
        found = series_key(book_title.split(":")[-1] if ":" in book_title else book_title)
        if wanted and wanted == found:
            score = max(score, 0.9)
        if score > best_score:
            best = (book_title, index, series_name)
            best_score = score
    if best is None or best_score < 0.8:
        return None
    return best


def _drop_subtitle_series(meta) -> None:
    """A long filename subtitle is not a series, so the card says no series was found."""
    if meta.series_index or meta.opf_series or getattr(meta, "hc_series", "") or meta.ol_series or meta.wd_series:
        return
    words = (meta.series or "").split()
    if len(words) >= 5 or (words and words[0].casefold() in {"how", "what", "why", "when"}):
        meta.series = ""
        meta.series_source = ""
        meta.name_series = ""


def _repair_years(metas: list, author_of) -> None:
    """Record the previous main-line year so an impossible earlier vote can be dropped."""
    groups: dict[tuple[str, str], list] = {}
    for meta in metas:
        if meta.series and meta.series_index and author_of(meta):
            groups.setdefault((author_of(meta), series_key(meta.series)), []).append(meta)
    for group in groups.values():
        ordered = sorted(group, key=lambda item: _index_value(item.series_index))
        previous = None
        for meta in ordered:
            if _side_story_index(meta.series_index):
                continue
            if isinstance(previous, int):
                meta.min_series_year = previous
            if isinstance(meta.year, int) and (previous is None or meta.year >= previous):
                previous = meta.year if previous is None else max(previous, meta.year)


def _side_story_index(value: str) -> bool:
    """A prequel or a .5 side story is not part of the main publication order."""
    try:
        number = float(str(value or "").strip())
    except (TypeError, ValueError):
        return False
    if number < 1:
        return True
    doubled = number * 2
    return abs(doubled - round(doubled)) < 1e-6 and abs(number - round(number)) > 1e-6


def _index_value(value: str) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 9999.0


def evidence_lines(meta) -> list[str]:
    lines = []
    for clue in clues_for(meta):
        index = f" {clue.index}" if clue.index else ""
        lines.append(f"{clue.source}: {clue.series}{index}")
    if not lines:
        lines.append("no series evidence")
    return lines
