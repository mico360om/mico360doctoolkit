"""UI/UX and functional audit fixes (December 2026).

* The OCR AI clean-up may not respell names, codes or units — only undo a
  look-alike misread.
* Edit Metadata's scrub works on a PDF that has no Info dictionary.
* "1 / N" page numbers: N is the last number printed.
* Compress Image: a CMYK photo with a profile saves as PNG; Lossless says when
  it ignores Output format / Max width/height.
* An unusable output folder is named as such, not blamed on the input file.
* With Overwrite on, a name another unit is still writing is never handed out
  again, in the same batch or another.
* Cancel during OCR doesn't wait for every queued page.
* OCR that recognises nothing says so.
* Long combo captions end in "…"; long output paths keep drive and folder;
  dashboard tiles reflow with the width.

Run:  python tests/ui_ux_audit_test.py
"""
from __future__ import annotations

import io
import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MICO360_SETTINGS_FILE",
                      str(Path(tempfile.mkdtemp(prefix="mico360_uxaudit_ini_")) / "settings.ini"))
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
except Exception:
    pass

failures: list[str] = []


def check(name, ok, detail=""):
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f": {detail}" if detail else ""))
    if not ok:
        failures.append(name)


class _Report:
    def __init__(self):
        self.lines, self.warnings = [], []

    def __call__(self, msg):
        self.lines.append(str(msg))

    def warn(self, msg):
        self.warnings.append(str(msg))


def ai_guard() -> None:
    from mico360.core.ocr_ai import is_safe_correction as safe
    blocked = [
        ("Customer Khalid Rashid", "Customer Khaled Rashid"),
        ("Contact Mr Smyth today", "Contact Mr Smith today"),
        ("Smyth Holdings Ltd", "Smith Holdings Ltd"),
        ("Jon Steward signed", "John Stewart signed"),
        ("Supplier ACME LLC", "Supplier ACNE LLC"),
        ("Part AB-1200-X fitted", "Part AB-1200-K fitted"),
        ("Dose 50 mg daily", "Dose 50 g daily"),
        ("Dose 50mg daily", "Dose 50g daily"),
    ]
    allowed = [
        ("The cornpany will pay", "The company will pay"),
        ("Acme Cornpany Ltd", "Acme Company Ltd"),
        ("Invoice Nurnber 48213", "Invoice Number 48213"),
        ("TOTAI AMOUNT DUE", "TOTAL AMOUNT DUE"),
        ("Tbe report is ready", "The report is ready"),
        ("Total: S100", "Total: $100"),
        ("insta llation complete", "installation complete"),
    ]
    bad = [f"{o!r}->{f!r}" for o, f in blocked if safe(o, f)]
    check("AI may not respell names, company names, codes or units", not bad, "; ".join(bad))
    bad = [f"{o!r}->{f!r}" for o, f in allowed if not safe(o, f)]
    check("look-alike OCR fixes are still accepted", not bad, "; ".join(bad))


def pdf_fixes(td: Path) -> None:
    import fitz
    from pypdf import PdfReader

    from mico360.core import processors as P
    src = td / "noinfo.pdf"
    d = fitz.open()
    for i in range(6):
        d.new_page().insert_text((72, 72), f"page {i + 1}")
    d.save(src)
    d.close()
    check("fixture: the PDF has no Info dictionary", PdfReader(str(src)).trailer.get("/Info") is None)
    for privacy in ("all", "scrub"):
        try:
            outs = P.pdf_metadata(src, td / f"m_{privacy}", {"privacy": privacy}, _Report())
            check(f"metadata scrub '{privacy}' works without an Info dictionary",
                  len(outs) == 1 and outs[0].exists())
        except Exception as exc:
            check(f"metadata scrub '{privacy}' works without an Info dictionary", False,
                  f"{type(exc).__name__}: {exc}")
    r = _Report()
    outs = P.pdf_page_numbers(src, td / "pn", {"format": "n_of_total", "start": 5}, r)
    with fitz.open(outs[0]) as d:
        first, last = d[0].get_text(), d[-1].get_text()
        numbered = d.page_count
    check("'n / N' counts to the last number printed", "5 / 10" in first and "10 / 10" in last,
          f"{first.split()[-3:]} … {last.split()[-3:]}")
    check("…and the log gives the number of pages, not the last number",
          any(f"Numbered {numbered} page(s)" in ln for ln in r.lines), r.lines)

    enc = td / "locked.pdf"
    with fitz.open(src) as d:
        d.save(enc, encryption=fitz.PDF_ENCRYPT_AES_256, owner_pw="o", user_pw="u")
    try:
        P.pdf_organize(enc, td / "org", {"operation": "rotate", "angle": 90, "pages": "all"}, _Report())
        check("a locked PDF is reported as password-protected", False, "no error")
    except P.ProcessError as exc:
        check("a locked PDF is reported as password-protected",
              "is password-protected" in str(exc) and "corrupt" not in str(exc), str(exc)[:90])


def image_fixes(td: Path) -> None:
    from PIL import Image, ImageCms

    from mico360.core import processors as P
    srgb = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    # A CMYK profile isn't shipped with Pillow; the RGB one in a CMYK file is
    # enough to reach the code path (the profile can't describe the pixels).
    src = td / "cmyk.jpg"
    Image.new("CMYK", (120, 80), (0, 90, 90, 0)).save(src, icc_profile=srgb)
    for fmt in ("png", "jpg", "webp"):
        try:
            outs = P.image_compress(src, td / f"c_{fmt}", {"level": "medium", "format": fmt}, _Report())
            im = Image.open(outs[0])
            prof = im.info.get("icc_profile")
            space = (ImageCms.ImageCmsProfile(io.BytesIO(prof)).profile.xcolor_space.strip()
                     if prof else None)
            check(f"CMYK photo with a profile, Medium → {fmt}", im.mode in ("RGB", "RGBA")
                  and space in (None, "RGB"), f"{im.mode} {space}")
        except Exception as exc:
            check(f"CMYK photo with a profile, Medium → {fmt}", False, f"{type(exc).__name__}: {exc}")
    png = td / "p.png"
    Image.new("RGB", (900, 600), (10, 120, 200)).save(png)
    rep = _Report()
    outs = P.image_compress(png, td / "l1", {"level": "lossless", "format": "webp",
                                             "max_dimension": 300}, rep)
    check("Lossless keeps the format and size", outs[0].suffix == ".png"
          and Image.open(outs[0]).size == (900, 600))
    check("…and warns that both were not applied",
          len(rep.warnings) == 1 and "Output format and Max width/height" in rep.warnings[0],
          str(rep.warnings))
    rep = _Report()
    P.image_compress(png, td / "l2", {"level": "lossless", "format": "png", "max_dimension": 2000}, rep)
    check("Lossless with nothing to ignore gives no warning", not rep.warnings, str(rep.warnings))


def output_folder(td: Path) -> None:
    from mico360.core.util import OutputGuard, explain_failure, output_folder_problem
    check("a normal folder is fine (and created)", output_folder_problem(td / "new" / "out") == ""
          and (td / "new" / "out").is_dir())
    blocker = td / "afile"
    blocker.write_text("x")
    why = output_folder_problem(blocker / "sub")
    check("a file in the way is named", "a file is in the way" in why, why)
    if sys.platform.startswith("win"):
        why = output_folder_problem(Path("Q:/surely/missing"))
        check("a missing drive is the output folder's problem", "can't be reached" in why
              and "moved, renamed or deleted" not in why, why)
    g = OutputGuard([])
    calls = []
    import mico360.core.util as U
    real = U.output_folder_problem
    U.output_folder_problem = lambda f: calls.append(f) or "nope"
    try:
        g.folder_problem(td / "x")
        g.folder_problem(td / "x")
    finally:
        U.output_folder_problem = real
    check("the folder is checked once per batch", len(calls) == 1, str(len(calls)))
    msg = explain_failure(RuntimeError("code=2: cannot open file 'x.pdf': Permission denied"), ["a.pdf"])
    check("MuPDF 'Permission denied' reads as a permission problem", "permission" in msg, msg)
    msg = explain_failure(RuntimeError("code=5: Overly large image"), ["big.svg"])
    check("'Overly large image' reads as too many pixels", "too many pixels" in msg, msg)


def output_names(td: Path) -> None:
    """With Overwrite on, a name another unit is still writing is never handed
    out again — in the same batch or another — even while the file system
    briefly answers differently for that path (MuPDF deletes and re-creates
    the file it saves; os.path.realpath can then add a long-path prefix)."""
    import threading

    import mico360.core.util as U
    out = td / "names"
    out.mkdir()
    target = out / "doc_compressed.pdf"
    got: dict[str, Path] = {}
    first_holding, release = threading.Event(), threading.Event()

    def unit(tag, guard, hold=False):
        U.begin_reservations(guard)
        try:
            got[tag] = U.unique_path(target, True)
            if hold:
                first_holding.set()
                release.wait(10)
            U.commit_reservations([got[tag]])
        finally:
            U.end_reservations()

    batch = U.OutputGuard([])
    a = threading.Thread(target=unit, args=("a", batch, True))
    a.start()
    first_holding.wait(10)
    real_norm = U._norm
    U._norm = lambda p: "\\\\?\\" + real_norm(p)       # realpath's flaky answer
    try:
        for tag, guard in (("same batch", batch), ("other batch", U.OutputGuard([]))):
            t = threading.Thread(target=unit, args=(tag, guard))
            t.start()
            t.join(10)
    finally:
        U._norm = real_norm
        release.set()
        a.join(10)
    check("a name being written isn't handed out again in the same batch",
          got.get("a") == target and got.get("same batch") not in (None, target),
          f"{got.get('a', Path('?')).name} / {got.get('same batch', Path('?')).name}")
    check("…nor to another batch running at the same time",
          got.get("other batch") not in (None, target, got.get("same batch")),
          got.get("other batch", Path("?")).name)
    target.write_bytes(b"%PDF-1.4 earlier output")
    t = threading.Thread(target=unit, args=("later", U.OutputGuard([])))
    t.start()
    t.join(10)
    check("once written, the name can be overwritten again", got.get("later") == target,
          got.get("later", Path("?")).name)
    check("no backup files are left", not list(out.glob("*.mico-bak")),
          str([p.name for p in out.glob("*.mico-bak")]))


def ocr_cancel() -> None:
    """A queued OCR page checks Cancel when its turn comes, so cancelling a
    batch doesn't wait for every page already handed to the thread pool."""
    from mico360.core import processors as P

    class _Cancelled:
        def __call__(self, msg):
            pass

        def cancelled(self):
            return True

    class _Engine:
        ran = False

        def __call__(self, *a, **k):
            _Engine.ran = True
            return [], None

    try:
        P._ocr_image_lines(_Engine(), None, 300, report=_Cancelled())
        check("a queued OCR page stops on Cancel", False, "it ran")
    except P.ProcessError as exc:
        check("a queued OCR page stops on Cancel", str(exc) == "Cancelled" and not _Engine.ran,
              str(exc))


def ui_widgets() -> None:
    from PySide6.QtWidgets import QApplication

    from mico360.ui.widgets import ElidingComboBox, PathField
    app = QApplication.instance() or QApplication(sys.argv)
    cb = ElidingComboBox()
    cb.addItem("Lossless — no quality loss, verified identical (recommended)", "lossless")
    cb.resize(140, 30)
    cb.show()
    app.processEvents()
    img = cb.grab()
    check("an eliding combo paints without error", not img.isNull())
    check("…and keeps its full caption", cb.currentText().startswith("Lossless — no quality loss"))
    long_path = r"C:\Users\Someone\Documents\Very\Deeply\Nested\Output\Folder\MICO360 Doc Toolkit"
    pf = PathField(long_path)
    pf.resize(160, 30)
    pf.show()
    app.processEvents()
    check("a path field paints a long path without error", not pf.grab().isNull())
    check("…and text() is still the full path", pf.text() == long_path)

    from mico360.ui.dashboard_page import DashboardPage
    dash = DashboardPage()
    cols = {w: dash._columns_for(w) for w in (420, 640, 800, 960, 1400)}
    check("dashboard tiles reflow with the width", cols == {420: 1, 640: 2, 800: 3, 960: 4, 1400: 4},
          str(cols))
    dash.resize(640, 700)
    dash.show()
    app.processEvents()
    grid, tiles = dash._quick_grid
    positions = {grid.getItemPosition(grid.indexOf(t))[:2] for t in tiles}
    check("at 640 px the quick actions sit two to a row",
          max(c for _, c in positions) == 1, str(sorted(positions)))


def main() -> int:
    td = Path(tempfile.mkdtemp(prefix="mico360_uxaudit_"))
    ai_guard()
    pdf_fixes(td)
    image_fixes(td)
    output_folder(td)
    output_names(td)
    ocr_cancel()
    ui_widgets()
    print()
    if failures:
        print(f"{len(failures)} check(s) FAILED: {', '.join(failures)}")
        return 1
    print("UI/UX audit fixes: ALL PASSED")
    return 0


if __name__ == "__main__":
    _rc = main()
    sys.stdout.flush(); sys.stderr.flush()
    os._exit(_rc if isinstance(_rc, int) else 0)
