"""Draw the Spruce tree icon and write PNG, ICO, and an iconset for ICNS."""

from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "packaging" / "icons"


def draw(size: int) -> Image.Image:
    image = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    scale = size / 64

    def pts(points):
        return [(x * scale, y * scale) for x, y in points]

    draw.rounded_rectangle((0, 0, size - 1, size - 1), radius=14 * scale, fill="#F7FAF8")
    draw.polygon(pts([(16, 12), (20, 8), (24, 12), (20, 16)]), fill="#7ED9A8")
    draw.polygon(pts([(32, 10), (22, 26), (27, 26), (32, 20)]), fill="#164636")
    draw.polygon(pts([(32, 10), (42, 26), (37, 26), (32, 20)]), fill="#2FB379")
    draw.polygon(pts([(27, 26), (16, 38), (23, 38), (32, 31), (32, 20)]), fill="#164636")
    draw.polygon(pts([(37, 26), (48, 38), (41, 38), (32, 31), (32, 20)]), fill="#2FB379")
    draw.polygon(pts([(23, 38), (12, 50), (24, 50), (32, 43), (32, 31)]), fill="#12382C")
    draw.polygon(pts([(41, 38), (52, 50), (40, 50), (32, 43), (32, 31)]), fill="#2FB379")
    draw.polygon(pts([(24, 50), (32, 43), (40, 50), (36, 50), (32, 46), (28, 50)]), fill="#F7FAF8")
    return image


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    sizes = (16, 32, 48, 64, 128, 256, 512, 1024)
    images = {size: draw(size) for size in sizes}
    images[256].save(OUT / "spruce.png")
    images[256].save(OUT / "spruce.ico", sizes=[(size, size) for size in (16, 32, 48, 64, 128, 256)])
    iconset = OUT / "spruce.iconset"
    iconset.mkdir(exist_ok=True)
    for size in (16, 32, 128, 256, 512):
        images[size].save(iconset / f"icon_{size}x{size}.png")
        images[size * 2].save(iconset / f"icon_{size}x{size}@2x.png")
    print(OUT)


if __name__ == "__main__":
    main()
