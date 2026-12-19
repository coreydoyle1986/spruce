"""Write title, author, series, and an optional cover into an EPUB.

Unchanged entries keep their compressed bytes. The mimetype entry stays
first and uncompressed. The original file is never edited in place here.
"""

import re
import struct
import urllib.parse
import zipfile
import zlib
from io import BytesIO
from pathlib import Path, PurePosixPath
from xml.etree import ElementTree as ET

from keeper.epub import EpubUnsafe, _local, _xml, file_as_name
from keeper.errors import InvalidState

_OPF = "http://www.idpf.org/2007/opf"
_DC = "http://purl.org/dc/elements/1.1/"
_MIMETYPE = b"application/epub+zip"
_MAX_COVER = 5_000_000

ET.register_namespace("", _OPF)
ET.register_namespace("dc", _DC)
ET.register_namespace("opf", _OPF)


def epub_has_cover(path: Path) -> bool:
    try:
        with zipfile.ZipFile(path) as archive:
            root = _xml(archive, _opf_name(archive))
    except (EpubUnsafe, zipfile.BadZipFile, OSError, KeyError):
        return False
    return _tree_has_cover(root)


def extract_cover(path: Path) -> bytes | None:
    try:
        with zipfile.ZipFile(path) as archive:
            opf_name = _opf_name(archive)
            root = _xml(archive, opf_name)
            for href in _cover_candidates(root):
                data = _image_bytes(archive, opf_name, href)
                if data and cover_thumbnail(data):
                    return data
    except (EpubUnsafe, zipfile.BadZipFile, OSError, KeyError):
        return None
    return _named_cover(path)


def _named_cover(path: Path) -> bytes | None:
    """A cover image that the OPF did not point at, named like a cover."""
    try:
        with zipfile.ZipFile(path) as archive:
            for name in archive.namelist():
                folded = name.casefold()
                if "cover" not in folded or not folded.endswith((".jpg", ".jpeg", ".png")):
                    continue
                data = archive.read(name)
                if cover_thumbnail(data):
                    return data
    except (EpubUnsafe, zipfile.BadZipFile, OSError, KeyError):
        return None
    return None


def cover_thumbnail(data: bytes | None) -> bytes | None:
    """Decode a cover and return a small JPEG. Unreadable or tiny images are refused."""
    if not data or len(data) < 24 or len(data) > _MAX_COVER:
        return None
    try:
        from PIL import Image
    except ImportError:
        return bytes(data) if data.startswith(b"\xff\xd8\xff") else None
    try:
        with Image.open(BytesIO(data)) as image:
            image.load()
            if image.width < 20 or image.height < 20:
                return None
            frame = image.convert("RGB")
            frame.thumbnail((160, 240))
            out = BytesIO()
            frame.save(out, format="JPEG", quality=80)
            payload = out.getvalue()
    except Exception:
        return None
    return payload if payload.startswith(b"\xff\xd8\xff") else None


def validate_cover(data: bytes) -> str:
    if not isinstance(data, (bytes, bytearray)) or len(data) < 24 or len(data) > _MAX_COVER:
        raise InvalidState("That cover is not a usable picture.")
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    raise InvalidState("That cover is not a JPEG or PNG.")


def rewrite_book(source: Path, dest: Path, record: dict, cover: bytes | None, *, replace_cover: bool) -> None:
    """Write a new EPUB at dest. source is left untouched."""
    with zipfile.ZipFile(source) as archive:
        opf_name = _opf_name(archive)
        root = _xml(archive, opf_name)
        original = {info.filename: _compressed(archive, info) for info in archive.infolist()}
        infos = {info.filename: info for info in archive.infolist()}
    had_cover = _tree_has_cover(root)
    media = None
    if cover and (replace_cover or not had_cover):
        media = validate_cover(cover)
    _apply_metadata(root, record, media, replace_cover=replace_cover, had_cover=had_cover)
    opf_bytes = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    cover_name = "cover.jpg" if media == "image/jpeg" else "cover.png"
    if media and had_cover and replace_cover:
        existing = _cover_href(root)
        if existing:
            cover_name = existing
    dest.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(dest, "w") as out:
        _write_stored(out, "mimetype", _MIMETYPE)
        for name, info in infos.items():
            if name == "mimetype" or name == opf_name:
                continue
            if media and had_cover and replace_cover and name == cover_name:
                _write_stored(out, name, bytes(cover))
                continue
            payload, info_copy = original[name]
            _write_raw(out, info_copy, payload)
        if media and not (had_cover and replace_cover):
            _write_stored(out, cover_name, bytes(cover))
        _write_deflated(out, opf_name, opf_bytes)


def _apply_metadata(root, record: dict, media: str | None, *, replace_cover: bool, had_cover: bool) -> None:
    metadata = _first(root, "metadata")
    manifest = _first(root, "manifest")
    if metadata is None:
        raise EpubUnsafe("The book has no metadata.")
    from keeper.names import usable_text

    title = usable_text(record.get("title") or "")
    author = usable_text(record.get("author") or "")
    if title:
        _set_text(metadata, "title", title, _DC)
    if author:
        creator = _primary_creator(metadata)
        if creator is None:
            creator = ET.SubElement(metadata, f"{{{_DC}}}creator")
        creator.text = author
        creator.set(f"{{{_OPF}}}file-as", file_as_name(author))
        creator.set("id", creator.get("id") or "doyle-author")
        _set_refine(metadata, creator.get("id"), "file-as", file_as_name(author))
        _set_refine(metadata, creator.get("id"), "role", "aut")
    year = record.get("year")
    if isinstance(year, int):
        _set_text(metadata, "date", str(year), _DC)
    series = usable_text(record.get("series") or "")
    index = str(record.get("series_index") or "").strip()
    if index and not usable_text(index) and not re.fullmatch(r"\d+(?:\.\d+)?", index):
        index = ""
    if series:
        _named_meta(metadata, "calibre:series", series)
        if index:
            _named_meta(metadata, "calibre:series_index", index)
        _set_collection(metadata, series, index)
    if media and (not had_cover or replace_cover):
        href = "cover.jpg" if media == "image/jpeg" else "cover.png"
        if had_cover and replace_cover and _cover_href(root):
            href = _cover_href(root)
        _ensure_cover_item(manifest, href, media)
        _named_meta(metadata, "cover", "cover-image")


def _tree_has_cover(root) -> bool:
    for el in root.iter():
        if _local(el.tag) == "item" and "cover-image" in (el.attrib.get("properties") or "").split():
            return True
        if _local(el.tag) == "meta" and el.attrib.get("name") == "cover" and el.attrib.get("content"):
            return True
    return False


def _cover_candidates(root) -> list[str]:
    ids = []
    hrefs = []
    for el in root.iter():
        local = _local(el.tag)
        if local == "meta" and (el.attrib.get("name") or "").casefold() == "cover":
            content = el.attrib.get("content") or ""
            if content:
                ids.append(content)
        elif local == "item":
            props = (el.attrib.get("properties") or "").split()
            item_id = (el.attrib.get("id") or "").casefold()
            if "cover-image" in props or item_id in {"cover", "cover-image"}:
                hrefs.append(el.attrib.get("href") or "")
        elif local == "reference" and (el.attrib.get("type") or "").casefold() == "cover":
            hrefs.append(el.attrib.get("href") or "")
    for el in root.iter():
        if _local(el.tag) == "item" and el.attrib.get("id") in ids:
            hrefs.insert(0, el.attrib.get("href") or "")
    found = []
    for href in hrefs:
        if href and href not in found:
            found.append(href)
    return found


def _image_bytes(archive: zipfile.ZipFile, opf_name: str, href: str) -> bytes | None:
    target = _resolve_href(opf_name, href)
    member = _find_member(archive, target)
    if member is None:
        return None
    data = archive.read(member)
    if member.lower().endswith((".xhtml", ".html", ".htm")):
        for src in _html_images(data):
            nested = _image_bytes(archive, member, src)
            if nested:
                return nested
        return None
    return data


def _html_images(data: bytes) -> list[str]:
    text = data.decode("utf-8", "ignore")
    found = re.findall(r"(?is)(?:src|href)\s*=\s*['\"]([^'\"]+)['\"]", text)
    return [item for item in found if re.search(r"\.(?:jpe?g|png|gif|webp)(?:$|\?)", item, re.IGNORECASE)]


def _resolve_href(base_name: str, href: str) -> str:
    text = urllib.parse.unquote(str(href or "").split("?", 1)[0].replace("\\", "/"))
    base = PurePosixPath(base_name).parent
    parts = []
    for part in (base / text).as_posix().split("/"):
        if part in {"", "."}:
            continue
        if part == "..":
            if not parts:
                raise EpubUnsafe("The cover path leaves the book.")
            parts.pop()
            continue
        parts.append(part)
    if not parts:
        raise EpubUnsafe("The cover path leaves the book.")
    return "/".join(parts)


def _find_member(archive: zipfile.ZipFile, name: str) -> str | None:
    wanted = name.replace("\\", "/").lstrip("/")
    names = [info.filename.replace("\\", "/") for info in archive.infolist()]
    if wanted in names:
        return wanted
    folded = wanted.casefold()
    for candidate in names:
        if candidate.casefold() == folded:
            return candidate
    return None


def _cover_href(root) -> str:
    cover_id = ""
    for el in root.iter():
        if _local(el.tag) == "meta" and el.attrib.get("name") == "cover":
            cover_id = el.attrib.get("content") or ""
    for el in root.iter():
        if _local(el.tag) != "item":
            continue
        if "cover-image" in (el.attrib.get("properties") or "").split() or el.attrib.get("id") == cover_id:
            return el.attrib.get("href") or ""
    return ""


def _ensure_cover_item(manifest, href: str, media: str) -> None:
    if manifest is None:
        return
    for el in list(manifest):
        if _local(el.tag) == "item" and (el.attrib.get("id") == "cover-image" or el.attrib.get("href") == href):
            el.set("href", href)
            el.set("media-type", media)
            el.set("properties", "cover-image")
            el.set("id", el.get("id") or "cover-image")
            return
    item = ET.SubElement(manifest, f"{{{_OPF}}}item")
    item.set("id", "cover-image")
    item.set("href", href)
    item.set("media-type", media)
    item.set("properties", "cover-image")


def _set_collection(metadata, series: str, index: str) -> None:
    ident = "doyle-series"
    found = None
    for el in list(metadata):
        if _local(el.tag) == "meta" and el.attrib.get("property") == "belongs-to-collection":
            found = el
            break
    if found is None:
        found = ET.SubElement(metadata, f"{{{_OPF}}}meta")
        found.set("property", "belongs-to-collection")
        found.set("id", ident)
    found.text = series
    found.set("id", found.get("id") or ident)
    _set_refine(metadata, found.get("id"), "collection-type", "series")
    if index:
        _set_refine(metadata, found.get("id"), "group-position", index)


def _set_refine(metadata, ident: str, prop: str, value: str) -> None:
    if not ident:
        return
    for el in list(metadata):
        if _local(el.tag) != "meta":
            continue
        if el.attrib.get("refines") == f"#{ident}" and el.attrib.get("property") == prop:
            el.text = value
            return
    el = ET.SubElement(metadata, f"{{{_OPF}}}meta")
    el.set("refines", f"#{ident}")
    el.set("property", prop)
    el.text = value


def _named_meta(metadata, name: str, content: str) -> None:
    for el in list(metadata):
        if _local(el.tag) == "meta" and el.attrib.get("name") == name:
            el.set("content", content)
            return
    el = ET.SubElement(metadata, f"{{{_OPF}}}meta")
    el.set("name", name)
    el.set("content", content)


def _set_text(parent, local: str, text: str, ns: str):
    for child in list(parent):
        if _local(child.tag) == local:
            child.text = text
            return child
    el = ET.SubElement(parent, f"{{{ns}}}{local}")
    el.text = text
    return el


def _primary_creator(metadata):
    creators = [el for el in list(metadata) if _local(el.tag) == "creator"]
    for el in creators:
        role = el.attrib.get(f"{{{_OPF}}}role") or el.attrib.get("role") or ""
        if role.casefold() in {"aut", "author"}:
            return el
    return creators[0] if creators else None


def _first(root, local: str):
    for el in root.iter():
        if _local(el.tag) == local:
            return el
    return None


def _safe_zip_name(name: str) -> str:
    text = str(name or "").replace("\\", "/").lstrip("/")
    parts = [part for part in text.split("/") if part not in {"", "."}]
    if not parts or any(part == ".." for part in parts):
        raise EpubUnsafe("The cover path leaves the book.")
    return "/".join(parts)


def _opf_name(archive: zipfile.ZipFile) -> str:
    from keeper.epub import _opf_name as named

    return named(archive)


def _compressed(archive: zipfile.ZipFile, info: zipfile.ZipInfo) -> tuple[bytes, zipfile.ZipInfo]:
    archive.fp.seek(info.header_offset)
    header = archive.fp.read(30)
    if len(header) != 30 or header[:4] != b"PK\x03\x04":
        raise EpubUnsafe("The book archive is not a normal zip.")
    name_len, extra_len = struct.unpack_from("<HH", header, 26)
    archive.fp.seek(name_len + extra_len, 1)
    payload = archive.fp.read(info.compress_size)
    if len(payload) != info.compress_size:
        raise EpubUnsafe("The book archive is incomplete.")
    return payload, info


def _write_stored(out: zipfile.ZipFile, name: str, data: bytes) -> None:
    info = zipfile.ZipInfo(filename=name)
    info.compress_type = zipfile.ZIP_STORED
    info.flag_bits = 0
    info.external_attr = 0
    info.CRC = zipfile.crc32(data) & 0xFFFFFFFF
    info.file_size = len(data)
    info.compress_size = len(data)
    info.extra = b""
    _write_raw(out, info, data)


def _write_deflated(out: zipfile.ZipFile, name: str, data: bytes) -> None:
    info = zipfile.ZipInfo(filename=name)
    info.compress_type = zipfile.ZIP_DEFLATED
    info.flag_bits = 0
    info.extra = b""
    compressor = zlib.compressobj(wbits=-15)
    compressed = compressor.compress(data) + compressor.flush()
    info.CRC = zipfile.crc32(data) & 0xFFFFFFFF
    info.file_size = len(data)
    info.compress_size = len(compressed)
    _write_raw(out, info, compressed)


def _write_raw(out: zipfile.ZipFile, info: zipfile.ZipInfo, payload: bytes) -> None:
    info.flag_bits = info.flag_bits & ~0x08
    info.extra = b""
    out._didModify = True
    if out._seekable:
        out.fp.seek(out.start_dir)
    info.header_offset = out.fp.tell()
    out.fp.write(info.FileHeader(zip64=False))
    out.fp.write(payload)
    out.filelist.append(info)
    out.NameToInfo[info.filename] = info
    out.start_dir = out.fp.tell()
