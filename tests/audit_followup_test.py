"""Follow-ups to the audit fixes.

* PDF → PowerPoint page pictures obey the 500-megapixel render cap (a huge
  page is rendered at a lower DPI instead of allocating gigabytes).
* Settings: "Re-download engine" only appears for the app's own engine; a
  LibreOffice installed on the computer shows "Download engine now", and the
  button is only enabled on Windows (the download is Windows-only).
* A multi-page TIFF saved as WebP shows each page for 2 s instead of flashing
  through them in 0 ms; a real animation keeps its own frame timing.
* docx2pdf is gone; pywin32 is required explicitly on Windows.

Run:  python tests/audit_followup_test.py   (or via tests/run_suite.py)
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

if not os.environ.get("MICO360_SETTINGS_FILE"):
    os.environ["MICO360_SETTINGS_FILE"] = os.path.join(
        tempfile.mkdtemp(prefix="mico360_followup_"), "DocToolkit.ini")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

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

    def warn(self, msg, *a, **k):
        self.lines.append(str(msg))


def test_pptx_render_cap(work: Path) -> None:
    import fitz
    from mico360.core import processors as P

    # A 200-inch square page: at 150 dpi it would be 30000² = 900 MP.
    src = work / "huge.pdf"
    doc = fitz.open()
    doc.new_page(width=200 * 72, height=200 * 72)
    doc.save(src)
    doc.close()

    seen: list[int] = []
    real = fitz.Page.get_pixmap

    def spy(self, *a, **k):
        seen.append(int(k.get("dpi") or 0))
        return real(self, dpi=2)            # tiny stand-in: nothing big is allocated

    fitz.Page.get_pixmap = spy
    rep = _Report()
    try:
        out = P.pdf_to_pptx(src, work / "out", {"mode": "image"}, rep)
    finally:
        fitz.Page.get_pixmap = real
    from pptx import Presentation
    prs = Presentation(str(out[0]))
    check("a 200-inch page gives a valid 56-inch slide (PowerPoint's maximum)",
          prs.slide_width == prs.slide_height == 56 * 914400, f"{prs.slide_width} EMU")
    check("the log explains the slide was scaled to fit",
          any("PowerPoint slides must be 1–56 in" in ln for ln in rep.lines))

    # A tiny 0.5-inch page (a label) gets a 1-inch slide, not a crash.
    tiny = work / "tiny.pdf"
    doc = fitz.open()
    doc.new_page(width=36, height=36)
    doc.save(tiny)
    doc.close()
    out_t = P.pdf_to_pptx(tiny, work / "out_t", {"mode": "image"}, _Report())
    pt = Presentation(str(out_t[0]))
    check("a 0.5-inch page gives a 1-inch slide (PowerPoint's minimum)",
          pt.slide_width == pt.slide_height == 914400, f"{pt.slide_width} EMU")
    check("slide size keeps the page's shape when it can",
          tuple(round(v, 6) for v in P._pptx_slide_size_pt(100 * 72, 50 * 72))
          == (56 * 72, 28 * 72),
          str(P._pptx_slide_size_pt(100 * 72, 50 * 72)))
    biggest = max(seen) if seen else 0
    px = (200 * biggest) ** 2
    check("PDF → PowerPoint renders a 200-inch page under the 500 MP cap",
          seen and px <= P.MAX_OUTPUT_PIXELS, f"dpi used {seen}, ≈{px / 1e6:.0f} MP")

    # A normal A4 page keeps the full 150 dpi.
    a4 = work / "a4.pdf"
    doc = fitz.open()
    doc.new_page()
    doc.save(a4)
    doc.close()
    page = fitz.open(a4)[0]
    check("a normal A4 page still renders at 150 dpi",
          P._fit_render_dpi(page, 150) == 150, str(P._fit_render_dpi(page, 150)))


def test_engine_label() -> None:
    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    from mico360.core import deps, engines
    from mico360.ui import settings_page as SP

    real_find, real_installed = deps.find_libreoffice, engines.is_engine_installed
    sp = SP.SettingsPage()
    cases = {
        # (LibreOffice found, it is the app's own engine) -> expected button text
        (True, True): "Re-download engine",
        (True, False): "Download engine now",
        (False, False): "Download engine now" if sys.platform.startswith("win") else None,
    }
    try:
        for (found, own), want in cases.items():
            deps.find_libreoffice = (lambda: "C:/LO/program/soffice.exe") if found else (lambda: None)
            engines.is_engine_installed = (lambda o=own: o)
            sp._refresh_engine_status()
            text = sp.btn_engine.text()
            if want is not None:
                check(f"engine button (found={found}, own engine={own}) reads '{want}'",
                      text == want, text)
            if found:
                check(f"engine button enabled only on Windows (found={found}, own={own})",
                      sp.btn_engine.isEnabled() == sys.platform.startswith("win"))
        deps.find_libreoffice = lambda: "C:/LO/program/soffice.exe"
        engines.is_engine_installed = lambda: False
        sp._refresh_engine_status()
        check("a computer-installed LibreOffice is described as such",
              "installed on this computer" in sp.engine_status.text(), sp.engine_status.text())
    finally:
        deps.find_libreoffice, engines.is_engine_installed = real_find, real_installed
        sp.deleteLater()


def test_webp_timing(work: Path) -> None:
    from PIL import Image
    from mico360.core import processors as P

    tif = work / "pages.tif"
    pages = [Image.new("RGB", (120, 80), c) for c in ("red", "green", "blue")]
    pages[0].save(tif, save_all=True, append_images=pages[1:])
    out = P.image_convert(tif, work / "conv", {"format": "webp"}, _Report())
    im = Image.open(out[0])
    durations = []
    for i in range(getattr(im, "n_frames", 1)):
        im.seek(i)
        im.load()                     # Pillow fills in a WebP frame's duration on load
        durations.append(im.info.get("duration"))
    check("a 3-page TIFF → WebP keeps 3 pages", len(durations) == 3, str(durations))
    check("each page shows for 2 s (not 0 ms)", all(d == 2000 for d in durations), str(durations))

    # A real animation keeps its own timing.
    anim = work / "anim.webp"
    frames = [Image.new("RGB", (60, 60), c) for c in ("red", "blue")]
    frames[0].save(anim, save_all=True, append_images=frames[1:], duration=[150, 300], loop=0)
    out2 = P.image_convert(anim, work / "conv2", {"format": "webp"}, _Report())
    im2 = Image.open(out2[0])
    got = []
    for i in range(im2.n_frames):
        im2.seek(i)
        im2.load()
        got.append(im2.info.get("duration"))
    check("an animated WebP keeps its own frame durations", got == [150, 300], str(got))


def test_dependencies() -> None:
    req = (ROOT / "requirements.txt").read_text(encoding="utf-8")
    specs = [(ROOT / "build" / n).read_text(encoding="utf-8")
             for n in ("mico360.spec", "mico360_onefile.spec")]
    check("docx2pdf is no longer a requirement", "docx2pdf" not in req)
    check("docx2pdf is no longer bundled", all("docx2pdf" not in s for s in specs))
    check("pywin32 is required explicitly on Windows",
          any(ln.startswith("pywin32") and "win32" in ln for ln in req.splitlines()))


def main() -> int:
    work = Path(tempfile.mkdtemp(prefix="mico360_followup_work_"))
    test_pptx_render_cap(work)
    test_engine_label()
    test_webp_timing(work)
    test_dependencies()
    print()
    if failures:
        print(f"{len(failures)} check(s) FAILED: {', '.join(failures)}")
        return 1
    print("Audit follow-up checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
