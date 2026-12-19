"""Pick the people who wrote a book, and ignore other contributor roles."""

import re

_AUTHOR = re.compile(r"(?i)\b(?:authors?|aut|writers?|creators?)\b")
_OTHER = re.compile(
    r"(?i)\b(?:illustrat\w*|translators?|editors?|narrators?|forewords?|"
    r"introductions?|afterwords?|cover artists?|inkers?|pencillers?|colorists?|letterers?)\b"
)


def contributor_authors(pairs: list[tuple[str, str]]) -> list[str]:
    """Names with an author role. Illustrators and the like drop out when an author is present.

    A name with no role is kept. A list that is only illustrators, translators,
    editors, narrators, or forewords returns nothing.
    """
    authors: list[str] = []
    untagged: list[str] = []
    for name, role in pairs:
        text = " ".join(str(name or "").split())
        if not text:
            continue
        label = str(role or "").strip()
        if label and _OTHER.search(label) and not _AUTHOR.search(label):
            continue
        if label and _AUTHOR.search(label):
            authors.append(text)
        else:
            untagged.append(text)
    chosen = authors + [name for name in untagged if name.casefold() not in {item.casefold() for item in authors}]
    found: list[str] = []
    seen: set[str] = set()
    for name in chosen:
        key = name.casefold()
        if key in seen:
            continue
        seen.add(key)
        found.append(name)
    return found


def join_authors(names: list[str]) -> str:
    return " & ".join(name for name in names if name)
