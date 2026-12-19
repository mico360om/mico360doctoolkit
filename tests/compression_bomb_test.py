"""MuPDF's false "compression bomb detected" on large plot images.

A field PDF (an AutoCAD plot) failed PDF → Images, Compress PDF and every other
PyMuPDF-based tool with "Unexpected error: code=7: compression bomb detected".
Its two big images (9414 × 14201, 134 MB unpacked) are stored as Flate +
ASCII85, and the last ASCII85 group is padded, so the data is 2 bytes longer
than the image. Over 100 MB, MuPDF refuses any excess: 1.27 fails the page,
1.28 silently leaves the image out. core/pdf_open.open_pdf re-encodes such
images as plain Flate when the PDF is opened.

Builds a PDF with the same shape, then checks the repair, the tools through the
real batch engine, and the plain-English message for any case left over.

Run:  python tests/compression_bomb_test.py
"""
from __future__ import annotations

import base64
import os
import random
import sys
import tempfile
import zlib
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

from PySide6.QtCore import QEventLoop, QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from mico360.core import pdf_open  # noqa: E402
from mico360.core.engine import BatchController  # noqa: E402
from mico360.core.tools import TOOLS_BY_ID  # noqa: E402
from mico360.core.util import explain_failure  # noqa: E402

failures: list[str] = []

# 10000 × 11000 gray = 110 MB unpacked: over MuPDF's 100 MiB floor. Rows are a
# multiple of 4 bytes, so each row is whole ASCII85 groups and the text can be
# built from one encoded row.
W, H = 10000, 11000
BAND = (2000, 3000)          # black columns; the rest is white


def check(name, ok, detail=""):
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f": {detail}" if detail else ""))
    if not ok:
        failures.append(name)


def _row() -> bytes:
    row = bytearray(b"\xff" * W)
    row[BAND[0]:BAND[1]] = b"\x00" * (BAND[1] - BAND[0])
    return bytes(row)


def write_plot_pdf(path: Path, *, extra: bytes = b"", hex_text: bool = False,
                   w: int = W, h: int = H) -> None:
    """One page filled by a gray image whose data is ``extra`` bytes too long,
    stored as Flate + ASCII85 (or Flate + ASCIIHex)."""
    row = _row()[:w]
    if hex_text:
        text = row.hex().encode() * h + extra.hex().encode() + b">"
        filters = b"[/FlateDecode /ASCIIHexDecode]"
    else:
        text = base64.a85encode(row) * h + base64.a85encode(extra) + b"~>"
        filters = b"[/FlateDecode /ASCII85Decode]"
    data = zlib.compress(text, 6)
    content = zlib.compress(b"q 612 0 0 792 0 0 cm /Im1 Do Q\n")
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /XObject << /Im1 5 0 R >> >> /Contents 4 0 R >>",
        b"<< /Length %d /Filter /FlateDecode >>\nstream\n" % len(content)
        + content + b"\nendstream",
        b"<< /Type /XObject /Subtype /Image /Width %d /Height %d "
        b"/ColorSpace /DeviceGray /BitsPerComponent 8 /Length %d /Filter %s "
        b"/DecodeParms [null null] >>\nstream\n" % (w, h, len(data), filters)
        + data + b"\nendstream",
    ]
    out = bytearray(b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for i, o in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + o + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    for off in offsets:
        out += b"%010d 00000 n \n" % off
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objs) + 1, xref)
    path.write_bytes(bytes(out))


def band_visible(pix) -> bool:
    """The rendered page shows the black band (the image wasn't dropped)."""
    y = pix.height // 2
    x_band = int((BAND[0] + BAND[1]) / 2 / W * pix.width)
    x_white = int(BAND[0] / 2 / W * pix.width)
    return pix.pixel(x_band, y)[0] < 64 and pix.pixel(x_white, y)[0] > 192


def run_batch(tool_id, inputs, out_dir, options):
    ctrl = BatchController(max_workers=1)
    loop = QEventLoop()
    box = {}
    ctrl.finished.connect(lambda s: (box.update(summary=s), loop.quit()))
    guard = QTimer(); guard.setSingleShot(True); guard.timeout.connect(loop.quit)
    guard.start(300_000)
    ctrl.start(TOOLS_BY_ID[tool_id], list(inputs), out_dir, dict(options), False)
    loop.exec()
    return box.get("summary")


def main() -> int:
    import fitz
    QApplication.instance() or QApplication(sys.argv)
    print(f"PyMuPDF {fitz.VersionBind}\n")

    # ---- the decoders -------------------------------------------------------
    rnd = random.Random(7)
    for n in (0, 1, 2, 3, 4, 5, 8, 1001, 65536 + 3):
        blob = bytes(rnd.randrange(256) for _ in range(n)) + b"\0" * 8 + b"\xff" * 5
        enc = base64.a85encode(blob, wrapcol=60) + b"~>"
        got = pdf_open._a85_decode(pdf_open._a85_clean(enc))
        if got != blob:
            check(f"ASCII85 decode matches the standard library ({n} bytes)", False)
            break
    else:
        check("ASCII85 decode matches the standard library (z groups, short "
              "last group, line breaks)", True)
    check("invalid ASCII85 is refused, not guessed at",
          pdf_open._a85_clean(b"abc{def~>") is None
          and pdf_open._a85_decode(pdf_open._a85_clean(b"uuuuu~>")) is None)

    # ---- the plain-English message for any case not repaired ----------------
    msg = explain_failure(RuntimeError("code=7: compression bomb detected"),
                          [Path("plan.pdf")])
    check("'compression bomb' reads as plain English",
          msg.startswith("'plan.pdf' contains an image") and "code=7" not in msg, msg)

    class DecompressionBombError(Exception):
        pass
    msg2 = explain_failure(DecompressionBombError("Image size exceeds limit, could "
                                                  "be decompression bomb DOS attack."),
                           [Path("a.png")])
    check("Pillow's too-many-pixels message is unchanged",
          msg2 == "'a.png' has too many pixels to process safely.", msg2)

    td = Path(tempfile.mkdtemp(prefix="mico360_bomb_"))
    try:
        plot = td / "plot.pdf"
        write_plot_pdf(plot, extra=b"\xff\xff")      # 2 bytes too long, like the field file
        exact = td / "exact.pdf"
        write_plot_pdf(exact)                        # same image, exact length

        # ---- what plain MuPDF does with it (informational) ------------------
        d = fitz.open(str(plot))
        try:
            pix = d[0].get_pixmap(dpi=36)
            how = "renders WITHOUT the image" if not band_visible(pix) else "renders fine"
        except Exception as exc:                     # noqa: BLE001
            how = f"fails: {exc}"
        finally:
            d.close()
        print(f"[INFO] unrepaired, this MuPDF {how}")

        # ---- the repair -----------------------------------------------------
        d = pdf_open.open_pdf(plot)
        try:
            check("the over-long image is re-encoded on opening",
                  d.xref_get_key(5, "Filter") == ("name", "/FlateDecode"),
                  str(d.xref_get_key(5, "Filter")))
            check("the page renders with the image",
                  band_visible(d[0].get_pixmap(dpi=36)))
            samples = fitz.Pixmap(d, 5).samples
            check("the image pixels are unchanged",
                  len(samples) == W * H and samples[:W] == _row()
                  and samples[-W:] == _row())
            d.extract_image(5)                       # raised before the repair
            check("image extraction works", True)
        finally:
            d.close()

        d = pdf_open.open_pdf(exact)
        try:
            check("an image of exactly the right length is left alone",
                  pdf_open.repair_overlong_images(d) == 0 and not d.is_dirty)
        finally:
            d.close()

        hexed = td / "hex.pdf"                       # 8400² = 70.6 MB: over 64 MiB
        write_plot_pdf(hexed, extra=b"\xff\xff", hex_text=True, w=8400, h=8400)
        d = fitz.open(str(hexed))
        try:
            check("Flate + ASCIIHex is repaired too", pdf_open.repair_overlong_images(d) == 1
                  and d.xref_get_key(5, "Filter") == ("name", "/FlateDecode"))
            check("…with its pixels unchanged",
                  fitz.Pixmap(d, 5).samples[:8400] == _row()[:8400])
        finally:
            d.close()

        normal = td / "normal.pdf"
        d = fitz.open(); d.new_page().insert_text((72, 72), "hello"); d.save(str(normal))
        d.close()
        d = pdf_open.open_pdf(normal)
        try:
            check("an ordinary PDF is left alone", not d.is_dirty)
        finally:
            d.close()

        # ---- the tools, through the real batch engine -----------------------
        out = td / "out"; out.mkdir()
        s = run_batch("pdf_convert", [plot], out,
                      {"target": "image", "format": "png", "dpi": 36, "overwrite": True})
        ok = bool(s) and s["ok"] == 1 and s["failed"] == 0
        check("PDF → Images succeeds", ok, s and str(s["errors"][:1]))
        if ok:
            pix = fitz.Pixmap(str(s["outputs"][0]))
            check("…and the image shows the plot", band_visible(pix))

        for level in ("lossless", "medium"):
            s = run_batch("pdf_compress", [plot], out, {"level": level, "overwrite": True})
            check(f"Compress PDF ({level}) succeeds",
                  bool(s) and s["ok"] == 1 and s["failed"] == 0,
                  s and str(s["errors"][:1]))
            if s and s["outputs"]:
                d = pdf_open.open_pdf(s["outputs"][0])
                try:
                    check(f"…and its output still shows the plot ({level})",
                          band_visible(d[0].get_pixmap(dpi=36)))
                finally:
                    d.close()
    finally:
        import shutil
        shutil.rmtree(td, ignore_errors=True)

    print()
    if failures:
        print(f"{len(failures)} check(s) FAILED: {', '.join(failures)}")
        return 1
    print("All compression-bomb checks passed.")
    return 0


if __name__ == "__main__":
    _rc = main()
    # Skip Qt's crash-prone offscreen teardown at interpreter shutdown
    # (a lingering C++ object can abort finalization with 0xC0000409,
    #  masking an otherwise-clean pass). Flush and exit with the result.
    import os as _os, sys as _sys
    _sys.stdout.flush(); _sys.stderr.flush()
    _os._exit(_rc if isinstance(_rc, int) else 0)
