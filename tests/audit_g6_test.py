"""Audit group 6: AI OCR number guard, multi-page images, lossless verification,
target-size fallback, thin images, and a ceiling on the images the app creates.

* #8  The AI OCR clean-up may fix a misread ("l00" -> "100", "S100" -> "$100")
      but never change what a number says: its sign or brackets, currency, %,
      decimal point, or the kind of separator (date, time, range).
* #21 Multi-page TIFFs and animated WebPs keep every page in Image -> PDF,
      Convert, Resize, Watermark and Compress when the output format can hold
      them; otherwise the log says "only page 1 of N was kept".
* #23 Lossless verification compares every channel (colour, alpha, palette
      colours), not just alpha.
* #24 Target size: when the target can't be reached, the smallest encoding
      tried is written — never the full-size original.
* #25 Compressing a 1-pixel-wide image with a maximum dimension doesn't crash.
* #41 A resize that would make a gigantic image is refused before anything is
      allocated; a huge PDF page / SVG is rendered at a lower resolution.

Run:  python tests/audit_g6_test.py   (or via tests/run_suite.py)
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path

if not os.environ.get("MICO360_SETTINGS_FILE"):
    os.environ["MICO360_SETTINGS_FILE"] = os.path.join(
        tempfile.mkdtemp(prefix="mico360_g6_"), "DocToolkit.ini")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

failures: list[str] = []


def check(name, ok, detail=""):
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f": {detail}" if detail else ""))
    if not ok:
        failures.append(name)


class _Report:
    def __init__(self):
        self.lines: list[str] = []

    def __call__(self, msg, *a, **k):
        self.lines.append(str(msg))

    cancelled = staticmethod(lambda: False)

    def progress(self, *a):
        pass

    def text(self) -> str:
        return "\n".join(self.lines)


def frames_of(path) -> int:
    from PIL import Image
    with Image.open(path) as im:
        return getattr(im, "n_frames", 1) or 1


# ---------------------------------------------------------------------------
# #8 — AI OCR corrections may not change what a number means
# ---------------------------------------------------------------------------
def test_ocr_numbers():
    print("--- #8 AI OCR number guard ---")
    from mico360.core.ocr_ai import is_safe_correction as safe
    rejected = [
        ("Balance -100.00", "Balance 100.00"), ("Balance (100.00)", "Balance 100.00"),
        ("Due -50", "Due 50"), ("Amount 1,234", "Amount 1.234"),
        ("Amount 1,234.50", "Amount 1.234,50"), ("Total 1,000,000", "Total 1,000.000"),
        ("Total $100.00", "Total £100.00"), ("Total $100.00", "Total €100.00"),
        ("Rate 5%", "Rate 5"), ("Price 12.50", "Price 12:50"),
        ("Range 10-20 days", "Range 10 20 days"), ("Date 01/02/2026", "Date 01-02-2026"),
        # already rejected before — keep rejecting
        ("Price 12.50", "Price 1250"), ("Value 3.5 kg", "Value 35 kg"),
        ("Amount 100", "Amount 1000"), ("Credit 100.00 CR", "Credit 100.00 DR"),
        ("Rate 5%", "Rate 5‰"), ("Amount 1e5", "Amount 105"),
        ("Amount ١٢٣", "Amount 123"), ("Amount 123", "Amount ١٢٣"),
        ("Amount ١٢٣", "Amount ١٢٤"), ("Invoice total: 1,000 USD", "Invoice total: 9,000 USD"),
    ]
    accepted = [
        ("Total l00 units", "Total 100 units"), ("Year 2O26", "Year 2026"),
        ("Invoice O12345", "Invoice 012345"), ("Total 100.O0", "Total 100.00"),
        ("Total: S100", "Total: $100"), ("Balance —100.00", "Balance -100.00"),
        ("Balance ~100.00", "Balance -100.00"), ("Price 12,50", "Price 12.50"),
        ("Amount 1 234.00", "Amount 1,234.00"), ("100 . 00", "100.00"),
        ("the rnay be", "the may be"), ("fi1ter it", "filter it"),
        ("Range 10-20", "Range 10–20"), ("Tbe quick brown f0x", "The quick brown fox"),
        ("Amount 1 234", "Amount 1234"),
    ]
    bad = [f"{o!r}->{f!r}" for o, f in rejected if safe(o, f)]
    check("number-changing 'corrections' are rejected", not bad, "; ".join(bad))
    bad = [f"{o!r}->{f!r}" for o, f in accepted if not safe(o, f)]
    check("genuine OCR fixes are still accepted", not bad, "; ".join(bad))


# ---------------------------------------------------------------------------
# #21 — every page of a multi-page TIFF / animated WebP
# ---------------------------------------------------------------------------
def test_multi_page(work: Path):
    print("--- #21 multi-page images ---")
    import fitz
    from PIL import Image
    from mico360.core import processors as P

    cols = [(255, 0, 0), (0, 0, 255), (0, 200, 0)]
    tif = work / "two.tif"
    f2 = [Image.new("RGB", (200, 150), c) for c in cols[:2]]
    f2[0].save(tif, save_all=True, append_images=f2[1:])
    web = work / "anim.webp"
    f3 = [Image.new("RGB", (200, 150), c) for c in cols]
    f3[0].save(web, save_all=True, append_images=f3[1:], duration=[100, 200, 300],
               loop=0, lossless=True)
    check("fixtures: 2-page TIFF, 3-frame WebP",
          frames_of(tif) == 2 and frames_of(web) == 3)

    for src, n in ((tif, 2), (web, 3)):
        tag = src.suffix[1:].upper()
        o = work / f"out_{src.stem}"
        r = _Report()
        out = P.image_to_pdf([src], o / "pdf", {"combine": True}, r)[0]
        with fitz.open(out) as d:
            check(f"{tag}: Image -> PDF makes one page per frame", d.page_count == n,
                  str(d.page_count))
        for fmt in ("tiff", "webp"):
            r = _Report()
            out = P.image_convert(src, o / f"c_{fmt}", {"format": fmt}, r)[0]
            check(f"{tag}: Convert -> {fmt.upper()} keeps all {n} frames",
                  frames_of(out) == n, f"{frames_of(out)}")
        for fmt in ("png", "jpg", "bmp"):
            r = _Report()
            out = P.image_convert(src, o / f"c_{fmt}", {"format": fmt}, r)[0]
            check(f"{tag}: Convert -> {fmt.upper()} says only page 1 of {n} was kept",
                  frames_of(out) == 1 and f"only page 1 of {n} was kept" in r.text(),
                  r.text()[-160:])
        r = _Report()
        out = P.image_resize(src, o / "rs", {"mode": "percent", "percent": 50}, r)[0]
        with Image.open(out) as im:
            sizes = set()
            for i in range(getattr(im, "n_frames", 1)):
                im.seek(i)
                sizes.add(im.size)
        check(f"{tag}: Resize resizes every frame", frames_of(out) == n
              and sizes == {(100, 75)}, f"{frames_of(out)} {sizes}")
        r = _Report()
        out = P.image_watermark(src, o / "wm", {"text": "X", "opacity": 100,
                                                "color": "white"}, r)[0]
        check(f"{tag}: Watermark stamps every frame", frames_of(out) == n,
              str(frames_of(out)))
        with Image.open(out) as im:
            im.seek(n - 1)
            last = im.convert("RGB")
        check(f"{tag}: the last frame is really watermarked (white text on colour)",
              (255, 255, 255) in [c for _, c in last.getcolors(1 << 16) or []]
              or max(last.getextrema()[1]) > 240, "")
        for lv in ("medium", "target"):
            r = _Report()
            out = P.image_compress(src, o / f"cw_{lv}", {"level": lv, "format": "webp",
                                                         "target_kb": 50}, r)[0]
            check(f"{tag}: Compress ({lv}) to WebP keeps all {n} frames",
                  out.suffix == ".webp" and frames_of(out) == n, f"{frames_of(out)}")
            r = _Report()
            out = P.image_compress(src, o / f"cj_{lv}", {"level": lv, "format": "jpg",
                                                         "target_kb": 50}, r)[0]
            check(f"{tag}: Compress ({lv}) to JPG says only page 1 of {n} was kept",
                  f"only page 1 of {n} was kept" in r.text(), r.text()[-160:])
        r = _Report()
        out = P.image_compress(src, o / "ll", {"level": "lossless"}, r)[0]
        check(f"{tag}: lossless compress keeps all {n} frames", frames_of(out) == n)

    # Animated WebP keeps its timing.
    out = P.image_resize(web, work / "timing", {"mode": "percent", "percent": 50},
                         _Report())[0]
    with Image.open(out) as im:
        durs = []
        for i in range(im.n_frames):
            im.seek(i)
            im.load()
            durs.append(im.info.get("duration"))
        loop = im.info.get("loop")
    check("animated WebP keeps frame durations and loop", durs == [100, 200, 300]
          and loop == 0, f"{durs} loop={loop}")

    # One-page images: no note, one frame.
    one = work / "one.png"
    Image.new("RGB", (60, 40), "red").save(one)
    r = _Report()
    out = P.image_convert(one, work / "one", {"format": "tiff"}, r)[0]
    check("a one-page image converts as before, with no note",
          frames_of(out) == 1 and "only page" not in r.text(), r.text())


# ---------------------------------------------------------------------------
# #23 — lossless verification compares every channel
# ---------------------------------------------------------------------------
def test_verify_identical(work: Path):
    print("--- #23 lossless verification ---")
    from PIL import Image
    from mico360.core import processors as P
    d = work / "verify"
    d.mkdir()

    def pair(name, a, b, **kw):
        pa, pb = d / f"{name}_a.png", d / f"{name}_b.png"
        a.save(pa, **kw.get("ka", {}))
        b.save(pb, **kw.get("kb", {}))
        return P.verify_image_identical(pa, pb)

    def pal(colour, transparency=None):
        im = Image.new("P", (8, 8), 0)
        im.putpalette(list(colour) + [0, 0, 0] * 255)
        if transparency is not None:
            im.info["transparency"] = transparency
        return im

    different = {
        "opaque RGBA red vs blue": pair("o", Image.new("RGBA", (8, 8), (255, 0, 0, 255)),
                                        Image.new("RGBA", (8, 8), (0, 0, 255, 255))),
        "RGBA alpha 128 red vs blue": pair("h", Image.new("RGBA", (8, 8), (255, 0, 0, 128)),
                                           Image.new("RGBA", (8, 8), (0, 0, 255, 128))),
        "LA dark vs light": pair("la", Image.new("LA", (8, 8), (20, 255)),
                                 Image.new("LA", (8, 8), (230, 255))),
        "RGB red vs RGBA blue": pair("mx", Image.new("RGB", (8, 8), (255, 0, 0)),
                                     Image.new("RGBA", (8, 8), (0, 0, 255, 255))),
        "P same indices, red vs blue palette": pair("p", pal((255, 0, 0)), pal((0, 0, 255))),
        "P transparent index vs opaque": pair("pt", pal((255, 0, 0), 0), pal((255, 0, 0)),
                                              ka={"transparency": 0}),
    }
    bad = [k for k, v in different.items() if v]
    check("visibly different images are NOT reported identical", not bad, ", ".join(bad))

    a = Image.new("P", (8, 8), 0)
    a.putpalette([255, 0, 0, 0, 0, 255] + [0, 0, 0] * 254)
    b = Image.new("P", (8, 8), 1)
    b.putpalette([0, 0, 255, 255, 0, 0] + [0, 0, 0] * 254)
    check("the same colours under different palette indices ARE identical",
          pair("pi", a, b))
    check("16-bit grey compared exactly",
          not pair("i16", Image.new("I;16", (8, 8), 1000), Image.new("I;16", (8, 8), 1001))
          and pair("i16s", Image.new("I;16", (8, 8), 1000), Image.new("I;16", (8, 8), 1000)))

    # Colour hidden under alpha 0 can't be seen: still identical.
    ha = Image.new("RGBA", (8, 8), (255, 0, 0, 0))
    hb = Image.new("RGBA", (8, 8), (0, 255, 0, 0))
    check("fully transparent pixels compare equal whatever colour they hide",
          pair("inv", ha, hb))

    # A real lossless compress round trip still passes.
    import numpy as np
    y, x = np.mgrid[0:120, 0:160]
    rgba = np.stack([x % 256, y % 256, (x * y) % 256, np.where(x < 40, 0, 200)], -1)
    src = d / "alpha_src.png"
    Image.fromarray(rgba.astype("uint8"), "RGBA").save(src, compress_level=0)
    r = _Report()
    out = P.image_compress(src, d / "ll", {"level": "lossless"}, r)[0]
    check("a lossless compress round trip verifies identical",
          P.verify_image_identical(src, out) and "verified identical" in r.text()
          and out.stat().st_size < src.stat().st_size, r.text()[-120:])
    webp = d / "alpha_src.webp"
    Image.open(src).save(webp, lossless=True)
    check("a lossless WebP of an RGBA image verifies identical",
          P.verify_image_identical(src, webp))


# ---------------------------------------------------------------------------
# #24 — target size writes the smallest attempt, not the full-size original
# ---------------------------------------------------------------------------
def test_target_fallback(work: Path):
    print("--- #24 target-size fallback ---")
    import numpy as np
    from PIL import Image
    from mico360.core import processors as P

    noise = Image.fromarray(np.random.default_rng(1).integers(
        0, 256, (800, 800, 3), dtype=np.uint8))
    src = work / "noise.png"
    noise.save(src)
    seen: list[tuple[int, tuple[int, int]]] = []
    real = P._encode_image

    def _spy(im, ext, q, timing=None):
        data = real(im, ext, q, timing)
        first = im[0] if isinstance(im, list) else im
        seen.append((len(data), first.size))
        return data
    # Raise the shrink floor so 1 KB is out of reach (as 5 KB was for a 6000 px
    # noise image): the old code then re-encoded the full-size original.
    floor = P._TARGET_MIN_SIDE
    P._encode_image, P._TARGET_MIN_SIDE = _spy, 300
    try:
        r = _Report()
        out = P.image_compress(src, work / "tgt", {"level": "target", "target_kb": 1}, r)[0]
    finally:
        P._encode_image, P._TARGET_MIN_SIDE = real, floor
    best = min(seen)
    with Image.open(out) as im:
        size = im.size
    nbytes = out.stat().st_size
    check("unreachable target: output is the smallest encoding tried",
          nbytes == best[0] and size == best[1], f"{nbytes} B {size} vs best {best}")
    check("unreachable target: output is not the full-size image",
          size[0] < 800 and size[1] < 800, str(size))
    note = next((ln for ln in r.lines if ln.startswith("Note:")), "")
    check("the note says what was achieved", "couldn't reach 1.0 KB" in note
          and f"{size[0]}×{size[1]}" in note and "smallest achieved" in note, note)

    # Reachable by shrinking: lands at or under the target, and says it scaled.
    r = _Report()
    out = P.image_compress(src, work / "tgt2", {"level": "target", "target_kb": 12}, r)[0]
    check("a target reachable by shrinking is met",
          out.stat().st_size <= 12 * 1024, f"{out.stat().st_size} B")
    check("the log says the image was scaled",
          any(ln.startswith("Scaled to ") for ln in r.lines), r.text()[-200:])
    summary = next((ln for ln in r.lines if "→" in ln), "")
    check("the savings wording is unchanged ('N% smaller')",
          summary.endswith("% smaller)"), summary)

    # Direct call: impossible target -> the smallest attempt, at the 24 px floor.
    r = _Report()
    n, (w, h) = P._image_compress_to_target(noise, work / "direct.jpg", ".jpg", 50, r)
    check("an impossible target writes the smallest attempt (near the 24 px floor)",
          n == (work / "direct.jpg").stat().st_size and min(w, h) < 40, f"{n} B {w}x{h}")


# ---------------------------------------------------------------------------
# #25 — very thin images
# ---------------------------------------------------------------------------
def test_thin_images(work: Path):
    print("--- #25 thin images ---")
    from PIL import Image
    from mico360.core import processors as P
    for w, h in ((1, 1000), (1000, 1), (5, 1000)):
        src = work / f"thin_{w}x{h}.png"
        Image.new("RGB", (w, h), (10, 120, 200)).save(src)
        for lv in ("medium", "target"):
            try:
                out = P.image_compress(src, work / f"thin_{lv}",
                                       {"level": lv, "max_dimension": 100,
                                        "target_kb": 5}, _Report())[0]
                with Image.open(out) as im:
                    ok, detail = max(im.size) <= 100 and min(im.size) >= 1, str(im.size)
            except Exception as exc:
                ok, detail = False, f"{type(exc).__name__}: {exc}"
            check(f"{w}×{h} compresses ({lv}, max 100 px)", ok, detail)


# ---------------------------------------------------------------------------
# #41 — a ceiling on the images the app creates
# ---------------------------------------------------------------------------
def test_output_ceiling(work: Path):
    print("--- #41 output size ceiling ---")
    import fitz
    from PIL import Image
    from mico360.core import processors as P
    from mico360.core.util import ProcessError

    calls: list[tuple[int, int]] = []
    real_resize = Image.Image.resize

    def _spy_resize(self, size, *a, **k):
        calls.append(tuple(size))
        if size[0] * size[1] > P.MAX_OUTPUT_PIXELS:
            raise AssertionError("an oversize image was allocated")
        return real_resize(self, size, *a, **k)
    Image.Image.resize = _spy_resize
    try:
        strip = work / "strip.png"
        Image.new("L", (10, 2000), 128).save(strip)
        cases = {
            "width-only keep-aspect (height uncapped)": (strip, {"width": 60000}),
            "60000 × 60000 without aspect": (strip, {"width": 60000, "height": 60000,
                                                     "keep_aspect": False}),
        }
        big = work / "big.png"
        Image.new("L", (2300, 2300), 128).save(big)
        cases["1000 % of 2300 × 2300"] = (big, {"mode": "percent", "percent": 1000})
        for name, (src, opt) in cases.items():
            calls.clear()
            try:
                P.image_resize(src, work / "rs41", opt, _Report())
                ok, detail = False, "no error"
            except ProcessError as exc:
                ok, detail = ("too large" in str(exc) and "GB" in str(exc)
                              and not calls), str(exc)
            check(f"resize refused before allocating: {name}", ok, detail)
        calls.clear()
        out = P.image_resize(big, work / "rs41ok", {"mode": "percent", "percent": 10},
                             _Report())[0]
        check("a normal resize still works", Image.open(out).size == (230, 230))
    finally:
        Image.Image.resize = real_resize

    # PDF -> image / OCR render: a 200-inch page at 600 dpi is rendered at a
    # lower dpi; an A4 page keeps 600 dpi. get_pixmap is stubbed: nothing big.
    pdf = work / "pages.pdf"
    d = fitz.open()
    d.new_page(width=14400, height=14400)          # 200 × 200 inches
    d.new_page(width=595, height=842)              # A4
    d.save(str(pdf))
    d.close()
    asked: list[float] = []
    real_pix = fitz.Page.get_pixmap

    def _spy_pix(self, *a, **k):
        if "dpi" in k:
            asked.append(k["dpi"])
        else:
            asked.append(k["matrix"].a * 72)
        return real_pix(self, dpi=8)
    fitz.Page.get_pixmap = _spy_pix
    try:
        r = _Report()
        P.pdf_to_image(pdf, work / "p2i", {"dpi": 600, "format": "png"}, r)
        big_dpi, a4_dpi = asked[0], asked[1]
        check("PDF -> image: a 200-inch page renders at a lower dpi",
              big_dpi < 600 and (200 * big_dpi) ** 2 <= P.MAX_OUTPUT_PIXELS,
              f"{big_dpi} dpi")
        check("PDF -> image: the log says so", any("very large" in ln for ln in r.lines),
              r.text())
        check("PDF -> image: an A4 page keeps 600 dpi", a4_dpi == 600, str(a4_dpi))
        asked.clear()
        with fitz.open(str(pdf)) as doc:
            _, dpi_big = P._render_page_image(doc[0], 600)
            _, dpi_a4 = P._render_page_image(doc[1], 400)
        check("OCR render: a 200-inch page at 600 dpi is lowered, A4 at 400 dpi is not",
              dpi_big < 600 and asked[0] == dpi_big and dpi_a4 == 400 and asked[1] == 400
              and (200 * dpi_big) ** 2 <= P._OCR_MAX_PIXELS,
              f"{dpi_big} / {dpi_a4}")

        # SVG: width 20000 on a 1:100 SVG would be 20000 × 2,000,000.
        svg = work / "tall.svg"
        svg.write_text('<svg xmlns="http://www.w3.org/2000/svg" width="100" '
                       'height="10000"><rect width="100" height="10000" '
                       'fill="red"/></svg>', encoding="utf-8")
        asked.clear()
        r = _Report()
        P.svg_to_image(svg, work / "svg", {"width": 20000, "format": "png"}, r)
        scale = asked[0] / 72
        check("SVG -> image: a very tall SVG is rendered smaller to fit the cap",
              (100 * scale) * (10000 * scale) <= P.MAX_OUTPUT_PIXELS
              and any("very large" in ln for ln in r.lines), f"scale {scale:.2f}")
        asked.clear()
        P.svg_to_image(svg, work / "svg2", {"width": 50, "format": "png"}, _Report())
        check("SVG -> image: a normal width is unchanged", abs(asked[0] / 72 - 0.5) < 1e-9,
              str(asked[0] / 72))
    finally:
        fitz.Page.get_pixmap = real_pix


def main() -> int:
    work = Path(tempfile.mkdtemp(prefix="mico360_g6_run_"))
    try:
        test_ocr_numbers()
        test_multi_page(work)
        test_verify_identical(work)
        test_target_fallback(work)
        test_thin_images(work)
        test_output_ceiling(work)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print()
    if failures:
        print(f"{len(failures)} check(s) FAILED: {', '.join(failures)}")
        return 1
    print("Audit group 6 checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
