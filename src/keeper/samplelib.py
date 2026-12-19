"""Build a tiny library with exact dupes, near-dupe photos, movies, TV, and documents."""

import os
import shutil
from datetime import datetime, timezone
from pathlib import Path

from PIL import Image


def build_sample_library(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    photos = root / "photos"
    photos.mkdir(exist_ok=True)
    (photos / "copies").mkdir(exist_ok=True)
    (root / "movies").mkdir(exist_ok=True)
    (root / "tv").mkdir(exist_ok=True)
    (root / "videos").mkdir(exist_ok=True)
    (root / "docs").mkdir(exist_ok=True)
    (root / "misc").mkdir(exist_ok=True)

    original = photos / "IMG_0001.jpg"
    _save_photo(_scene(shift=0), original, exif=True)
    shutil.copyfile(original, photos / "copies" / "IMG_0001_copy.jpg")
    _save_photo(_scene(shift=0), photos / "IMG_0001_near.jpg", exif=True, quality=55)
    beach = photos / "beach.png"
    _stripes().save(beach, format="PNG")
    stamp = datetime(2023, 8, 1, 12, 0, tzinfo=timezone.utc).timestamp()
    os.utime(beach, (stamp, stamp))

    (root / "movies" / "The.Matrix.1999.1080p.BluRay.mkv").write_bytes(b"matrix-video-bytes-v1")
    (root / "movies" / "The.Matrix.1999.1080p.BluRay.srt").write_text(
        "1\n00:00:01,000 --> 00:00:02,000\nWelcome to the real world.\n",
        encoding="utf-8",
    )
    (root / "movies" / "Inception (2010).mp4").write_bytes(b"inception-video-bytes")
    (root / "tv" / "The.Office.S02E05.mkv").write_bytes(b"office-s02e05")
    (root / "tv" / "Breaking.Bad.S01E01.Pilot.mkv").write_bytes(b"breaking-bad-pilot")
    (root / "videos" / "clip-untitled.mp4").write_bytes(b"untitled-clip")
    (root / "docs" / "notes.txt").write_text("Taxes live in the blue folder.\n", encoding="utf-8")
    (root / "docs" / "manual.pdf").write_bytes(b"%PDF-1.1\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\nmanual\n")
    (root / "misc" / "readme.dat").write_bytes(b"misc-bytes")


def _scene(shift: int) -> Image.Image:
    image = Image.new("RGB", (96, 96))
    pixels = image.load()
    for y in range(96):
        for x in range(96):
            pixels[x, y] = (
                min(255, 20 + x + shift),
                min(255, 40 + y // 2),
                min(255, 80 + shift // 2),
            )
    for y in range(30, 60):
        for x in range(30, 70):
            pixels[x, y] = (min(255, 180 + shift), 60, 40)
    return image


def _stripes() -> Image.Image:
    image = Image.new("RGB", (96, 96), (10, 120, 200))
    pixels = image.load()
    for y in range(96):
        for x in range(96):
            if (x // 8) % 2 == 0:
                pixels[x, y] = (240, 220, 40)
            else:
                pixels[x, y] = (10, 40, 140)
    return image


def _save_photo(image: Image.Image, path: Path, *, exif: bool, quality: int = 90) -> None:
    extra = {}
    if exif:
        payload = Image.Exif()
        payload[36867] = "2024:06:15 14:30:00"
        payload[271] = "TestCam"
        payload[272] = "Model X"
        extra["exif"] = payload.tobytes()
    image.save(path, format="JPEG", quality=quality, **extra)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Write the Keeper sample library.")
    parser.add_argument("--dest", type=Path, default=Path("sample-library"))
    args = parser.parse_args()
    build_sample_library(args.dest)
    print(args.dest)
