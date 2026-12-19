import hashlib
from pathlib import Path

from PIL import Image


def sha256_file(path: Path, chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            block = handle.read(chunk_size)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def dhash(image: Image.Image) -> int:
    gray = image.convert("L").resize((9, 8), Image.Resampling.LANCZOS)
    pixels = list(gray.tobytes())
    bits = 0
    for row in range(8):
        for col in range(8):
            left = pixels[row * 9 + col]
            right = pixels[row * 9 + col + 1]
            bits = (bits << 1) | (1 if left > right else 0)
    return bits


def hamming(left: int, right: int) -> int:
    return (left ^ right).bit_count()


def phash_hex(image: Image.Image) -> str:
    return f"{dhash(image):016x}"


def pixel_hash(image: Image.Image) -> str | None:
    """Identity of the decoded pixels after the camera orientation is applied.

    Mode, size, and the pixel bytes are hashed. A file Pillow cannot decode
    returns nothing, so it is never guessed into a group.
    """
    from PIL import ImageOps

    try:
        turned = ImageOps.exif_transpose(image)
        if turned is None:
            return None
        turned.load()
    except (OSError, ValueError, SyntaxError):
        return None
    digest = hashlib.sha256()
    digest.update(turned.mode.encode("ascii", "replace"))
    digest.update(b"\0")
    width, height = turned.size
    digest.update(f"{width}x{height}".encode("ascii"))
    digest.update(b"\0")
    digest.update(turned.tobytes())
    return digest.hexdigest()
