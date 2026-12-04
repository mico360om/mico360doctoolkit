"""Image tools keep colours and animation timing.

* Colour profiles: Convert (JPEG / WebP / PNG / TIFF), Resize and Watermark
  embed the source's ICC profile, so an Adobe RGB photo looks the same; BMP
  (which can't carry a profile) and CMYK sources get their pixels converted to
  sRGB instead of silently changing colour. Untagged images stay untagged.
* Lossless Compress keeps each frame's own duration and the loop count of an
  animated WebP (100/700/1500 ms used to become 100/100/100), and a timing
  change is never reported as "verified identical".

Run:  python tests/image_color_timing_test.py   (or via tests/run_suite.py)
"""
from __future__ import annotations

import io
import os
import sys
import tempfile
from pathlib import Path

if not os.environ.get("MICO360_SETTINGS_FILE"):
    os.environ["MICO360_SETTINGS_FILE"] = os.path.join(
        tempfile.mkdtemp(prefix="mico360_color_"), "DocToolkit.ini")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

failures: list[str] = []
COLOR_DIR = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "spool" / "drivers" / "color"
ADOBE = COLOR_DIR / "AdobeRGB1998.icc"
FOGRA = COLOR_DIR / "CoatedFOGRA39.icc"
PATCHES = [(0, 180, 70), (180, 80, 170), (220, 130, 50)]


def check(name, ok, detail=""):
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f": {detail}" if detail else ""))
    if not ok:
        failures.append(name)


class _Report:
    def __init__(self):
        self.lines = []

    def __call__(self, msg, *a, **k):
        self.lines.append(str(msg))

    cancelled = staticmethod(lambda: False)

    def progress(self, *a):
        pass


def patches_image(mode="RGB"):
    from PIL import Image
    im = Image.new(mode, (300, 100))
    for i, c in enumerate(PATCHES):
        im.paste(c, (i * 100, 0, i * 100 + 100, 100))
    return im


def as_seen(path: Path):
    """The (x=50+100i, y=50) colours a colour-managed viewer shows, in sRGB."""
    from PIL import Image, ImageCms
    im = Image.open(path)
    im.load()
    icc = im.info.get("icc_profile")
    if im.mode not in ("RGB", "CMYK"):
        im = im.convert("RGB")
    if icc:
        im = ImageCms.profileToProfile(im, ImageCms.ImageCmsProfile(io.BytesIO(icc)),
                                       ImageCms.createProfile("sRGB"), outputMode="RGB")
    elif im.mode != "RGB":
        im = im.convert("RGB")
    return [im.getpixel((50 + 100 * i, 50)) for i in range(3)], icc


def close(a, b, tol):
    return all(max(abs(x - y) for x, y in zip(p, q)) <= tol for p, q in zip(a, b))


def colour_checks(work: Path) -> None:
    from PIL import Image, ImageCms
    from mico360.core import processors as P
    R = _Report()
    adobe = ADOBE.read_bytes()
    src = work / "adobe.png"
    patches_image().save(src, icc_profile=adobe)
    expected, _ = as_seen(src)
    naive = PATCHES
    check("fixture: Adobe RGB really looks different from the raw numbers",
          not close(expected, naive, 8), f"{expected} vs {naive}")

    for fmt, tol in (("jpg", 6), ("webp", 6), ("png", 1), ("tiff", 1), ("heic", 8)):
        out = P.image_convert(src, work / f"conv_{fmt}", {"format": fmt}, R)[0]
        seen, icc = as_seen(out)
        check(f"Convert → {fmt.upper()}: profile embedded, colours unchanged",
              icc == adobe and close(seen, expected, tol), f"{seen} vs {expected}")

    out = P.image_convert(src, work / "conv_bmp", {"format": "bmp"}, R)[0]
    seen, icc = as_seen(out)
    check("Convert → BMP (no profile support): pixels converted to sRGB",
          icc is None and close(seen, expected, 2), f"{seen} vs {expected}")

    jpg = work / "adobe.jpg"
    patches_image().save(jpg, quality=95, icc_profile=adobe)
    exp_jpg, _ = as_seen(jpg)
    out = P.image_resize(jpg, work / "resize", {"mode": "percent", "percent": 50}, R)[0]
    im = Image.open(out)
    icc = im.info.get("icc_profile")
    seen = [ImageCms.profileToProfile(im.convert("RGB"), ImageCms.ImageCmsProfile(io.BytesIO(icc)),
                                      ImageCms.createProfile("sRGB")).getpixel((25 + 50 * i, 25))
            for i in range(3)] if icc else None
    check("Resize JPEG: profile kept, colours unchanged",
          icc == adobe and close(seen, exp_jpg, 6), f"{seen} vs {exp_jpg}")

    out = P.image_watermark(jpg, work / "wm", {"wm_type": "text", "text": "X", "opacity": 1,
                                               "font_size": 8}, R)[0]
    seen, icc = as_seen(out)
    check("Watermark JPEG: profile kept, colours unchanged",
          icc == adobe and close(seen, exp_jpg, 6), f"{seen} vs {exp_jpg}")

    if FOGRA.exists():
        fogra = FOGRA.read_bytes()
        cmyk = Image.new("CMYK", (300, 100))
        for i, c in enumerate([(100, 0, 100, 0), (0, 100, 0, 0), (0, 50, 100, 0)]):
            cmyk.paste(tuple(int(v * 2.55) for v in c), (i * 100, 0, i * 100 + 100, 100))
        cj = work / "cmyk.jpg"
        cmyk.save(cj, quality=95, icc_profile=fogra)
        exp_c, _ = as_seen(cj)
        out = P.image_convert(cj, work / "conv_cmyk", {"format": "png"}, R)[0]
        seen, icc = as_seen(out)
        check("Convert CMYK JPEG → PNG: colours converted through its profile",
              close(seen, exp_c, 3), f"{seen} vs {exp_c}")
        out = P.image_watermark(cj, work / "wm_cmyk", {"wm_type": "text", "text": "X",
                                                       "opacity": 1, "font_size": 8}, R)[0]
        seen, icc = as_seen(out)
        check("Watermark CMYK JPEG: colours converted, not shifted",
              close(seen, exp_c, 6), f"{seen} vs {exp_c}")

    plain = work / "plain.png"
    patches_image().save(plain)
    out = P.image_convert(plain, work / "conv_plain", {"format": "jpg"}, R)[0]
    seen, icc = as_seen(out)
    check("An untagged image stays untagged and unchanged",
          icc is None and close(seen, PATCHES, 6), f"{seen}")


def timing_checks(work: Path) -> None:
    from PIL import Image
    from mico360.core import processors as P
    R = _Report()
    src = work / "timing.webp"
    frames = [Image.new("RGB", (64, 64), c) for c in ("red", "green", "blue")]
    frames[0].save(src, save_all=True, append_images=frames[1:], duration=[100, 700, 1500],
                   loop=3, lossless=True)

    def timing(path):
        im = Image.open(path)
        d = []
        for i in range(im.n_frames):
            im.seek(i)
            im.load()
            d.append(im.info.get("duration"))
        return d, im.info.get("loop")

    out = P.image_compress(src, work / "lossless", {"level": "lossless", "format": "keep"}, R)[0]
    d, loop = timing(out)
    check("Lossless WebP keeps every frame's duration (100, 700, 1500 ms)",
          d == [100, 700, 1500], str(d))
    check("Lossless WebP keeps the loop count", loop == 3, str(loop))

    bad = work / "flattened.webp"
    frames[0].save(bad, save_all=True, append_images=frames[1:], duration=100, loop=3,
                   lossless=True)
    check("Changed timing is never 'verified identical'",
          not P.verify_image_identical(src, bad))
    check("Identical animation is still verified identical", P.verify_image_identical(src, src))


def main() -> int:
    work = Path(tempfile.mkdtemp(prefix="mico360_color_work_"))
    if ADOBE.exists():
        colour_checks(work)
    else:
        print(f"(colour checks skipped: {ADOBE} not on this system)")
    timing_checks(work)
    print()
    if failures:
        print(f"{len(failures)} check(s) FAILED: {', '.join(failures)}")
        return 1
    print("Image colour + timing checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
