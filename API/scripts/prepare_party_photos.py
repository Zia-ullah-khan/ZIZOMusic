"""Resize party photos to 1080p JPEGs for the TV slideshow.

Originals are never modified: every image is read from SRC and written as a new
optimized JPEG into DST. iPhone .HEIC files are supported when pillow-heif is
installed.

Usage:
    python scripts/prepare_party_photos.py                     # ./party_raw -> ./party_1080p
    python scripts/prepare_party_photos.py ~/Pictures/party    # custom source
    python scripts/prepare_party_photos.py SRC DST --force

Environment:
    ZIZO_PARTY_RAW_DIR     default source directory
    ZIZO_PARTY_PHOTOS_DIR  default destination directory (same var the API reads)
"""

import argparse
import os
import sys

try:
    from PIL import Image, ImageOps
except ImportError:  # pragma: no cover - dependency hint
    sys.exit("Pillow is required: pip install Pillow")

try:
    import pillow_heif

    pillow_heif.register_heif_opener()
    HEIF_READY = True
except ImportError:
    HEIF_READY = False

MAX_SIZE = (1920, 1080)
JPEG_QUALITY = 82
SOURCE_EXTENSIONS = {
    ".jpg",
    ".jpeg",
    ".png",
    ".webp",
    ".bmp",
    ".tif",
    ".tiff",
    ".gif",
    ".heic",
    ".heif",
}
HEIF_EXTENSIONS = {".heic", ".heif"}

DEFAULT_SRC = os.environ.get("ZIZO_PARTY_RAW_DIR", "./party_raw")
DEFAULT_DST = os.environ.get("ZIZO_PARTY_PHOTOS_DIR", "./party_1080p")


def iter_source_files(src):
    for root, _dirs, files in os.walk(src):
        for name in sorted(files):
            if name.startswith("."):
                continue
            if os.path.splitext(name)[1].lower() in SOURCE_EXTENSIONS:
                yield os.path.join(root, name)


def output_name(src_root, path, taken):
    """Flat, collision-free .jpg name derived from the path relative to SRC."""
    relative = os.path.relpath(path, src_root)
    stem = os.path.splitext(relative)[0]
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in stem)
    safe = safe.strip("_") or "photo"
    candidate = f"{safe}.jpg"
    counter = 2
    while candidate.lower() in taken:
        candidate = f"{safe}_{counter}.jpg"
        counter += 1
    taken.add(candidate.lower())
    return candidate


def convert(path, destination):
    with Image.open(path) as image:
        # Phone photos carry rotation in EXIF only; bake it in so the TV,
        # which ignores EXIF on <img>, shows them the right way up.
        image = ImageOps.exif_transpose(image)
        if image.mode in ("RGBA", "LA", "P"):
            background = Image.new("RGB", image.size, (7, 7, 8))
            converted = image.convert("RGBA")
            background.paste(converted, mask=converted.split()[-1])
            image = background
        elif image.mode != "RGB":
            image = image.convert("RGB")

        image.thumbnail(MAX_SIZE, Image.LANCZOS)
        image.save(
            destination,
            "JPEG",
            quality=JPEG_QUALITY,
            optimize=True,
            progressive=True,
        )
        return image.size


def main():
    parser = argparse.ArgumentParser(description="Resize party photos to 1080p JPEGs.")
    parser.add_argument("src", nargs="?", default=DEFAULT_SRC, help=f"source directory (default {DEFAULT_SRC})")
    parser.add_argument("dst", nargs="?", default=DEFAULT_DST, help=f"destination directory (default {DEFAULT_DST})")
    parser.add_argument("--force", action="store_true", help="re-encode photos that already exist in dst")
    args = parser.parse_args()

    src = os.path.abspath(args.src)
    dst = os.path.abspath(args.dst)

    if not os.path.isdir(src):
        sys.exit(f"Source directory not found: {src}")
    if os.path.normcase(src) == os.path.normcase(dst):
        sys.exit("Source and destination must differ, so originals are never overwritten.")

    os.makedirs(dst, exist_ok=True)

    sources = list(iter_source_files(src))
    if not sources:
        sys.exit(f"No images found in {src}")

    if not HEIF_READY and any(os.path.splitext(p)[1].lower() in HEIF_EXTENSIONS for p in sources):
        print("NOTE: .HEIC files found but pillow-heif is not installed; they will be skipped.")
        print("      pip install pillow-heif")

    taken = set()
    written = skipped = failed = 0

    for path in sources:
        extension = os.path.splitext(path)[1].lower()
        if extension in HEIF_EXTENSIONS and not HEIF_READY:
            skipped += 1
            continue

        target = os.path.join(dst, output_name(src, path, taken))
        if os.path.exists(target) and not args.force:
            skipped += 1
            continue

        try:
            width, height = convert(path, target)
        except Exception as error:
            failed += 1
            print(f"FAILED {os.path.relpath(path, src)}: {type(error).__name__}: {error}")
            continue

        written += 1
        print(f"{os.path.relpath(path, src)} -> {os.path.basename(target)} ({width}x{height})")

    print(f"\nDone. {written} written, {skipped} skipped, {failed} failed.")
    print(f"Photos ready in: {dst}")
    print("Start the API with ZIZO_PARTY_PHOTOS_DIR set to that path (or leave the default).")


if __name__ == "__main__":
    main()
