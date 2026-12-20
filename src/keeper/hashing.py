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


def _dct_1d(vector: list[float]) -> list[float]:
    size = len(vector)
    out = []
    for freq in range(size):
        total = 0.0
        for index, value in enumerate(vector):
            total += value * _COS[freq][index]
        out.append(total)
    return out


def _cos_table(size: int) -> list[list[float]]:
    import math

    return [
        [math.cos((math.pi / size) * (index + 0.5) * freq) for index in range(size)]
        for freq in range(size)
    ]


_COS = _cos_table(32)


def dct_phash(image: Image.Image) -> int:
    """64-bit perceptual hash from the low-frequency DCT of a 32×32 gray image."""
    gray = image.convert("L").resize((32, 32), Image.Resampling.LANCZOS)
    pixels = list(gray.tobytes())
    rows = [_dct_1d([float(pixels[row * 32 + col]) for col in range(32)]) for row in range(32)]
    columns = [_dct_1d([rows[row][col] for row in range(32)]) for col in range(32)]
    coeffs = []
    for freq_y in range(8):
        for freq_x in range(8):
            if freq_x == 0 and freq_y == 0:
                continue
            coeffs.append(columns[freq_x][freq_y])
    ordered = sorted(coeffs)
    median = ordered[len(ordered) // 2]
    bits = 0
    for value in coeffs:
        bits = (bits << 1) | (1 if value > median else 0)
    return bits


def mean_chroma(image: Image.Image) -> int:
    """Mean max(R,G,B) - min(R,G,B) on a small thumbnail. Low values are grayscale."""
    small = image.convert("RGB").resize((32, 32), Image.Resampling.LANCZOS)
    total = 0
    count = 0
    for red, green, blue in small.getdata():
        total += max(red, green, blue) - min(red, green, blue)
        count += 1
    if not count:
        return 0
    return int(round(total / count))


def is_grayscale(chroma) -> bool:
    try:
        value = int(chroma)
    except (TypeError, ValueError):
        return False
    return value <= 12


def same_color_mode(left, right) -> bool:
    """Color photos pair only with color photos. Grayscale pairs only with grayscale."""
    if left is None or right is None or left == "" or right == "":
        return True
    return is_grayscale(left) == is_grayscale(right)


def color_sig(image: Image.Image) -> str:
    """Compact RGB histogram used as a look-alike sanity check."""
    small = image.convert("RGB").resize((16, 16), Image.Resampling.LANCZOS)
    bins = [0] * 24
    for red, green, blue in small.getdata():
        bins[min(7, red // 32)] += 1
        bins[8 + min(7, green // 32)] += 1
        bins[16 + min(7, blue // 32)] += 1
    return "".join(f"{value:03x}" for value in bins)


def color_similarity(left: str, right: str) -> float:
    if not left or not right or len(left) != len(right) or len(left) % 2:
        return 0.0
    a = [int(left[index : index + 2], 16) for index in range(0, len(left), 2)]
    b = [int(right[index : index + 2], 16) for index in range(0, len(right), 2)]
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = sum(x * x for x in a) ** 0.5
    norm_b = sum(y * y for y in b) ** 0.5
    if not norm_a or not norm_b:
        return 0.0
    return dot / (norm_a * norm_b)


def aspect_close(width_a, height_a, width_b, height_b, tolerance: float) -> bool:
    try:
        wa, ha, wb, hb = int(width_a or 0), int(height_a or 0), int(width_b or 0), int(height_b or 0)
    except (TypeError, ValueError):
        return False
    if min(wa, ha, wb, hb) <= 0:
        return False
    left = wa / ha
    right = wb / hb
    return abs(left - right) / max(left, right) <= tolerance


def hamming(left: int, right: int) -> int:
    return (left ^ right).bit_count()


def phash_hex(image: Image.Image) -> str:
    return f"{dhash(image):016x}"


def dct_phash_hex(image: Image.Image) -> str:
    return f"{dct_phash(image):016x}"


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
