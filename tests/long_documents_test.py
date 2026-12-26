"""Long documents (December 2026): PDF to Word, Excel and Markdown, TIFF to PDF.

* The pages of a long PDF are dealt out over several helper processes
  (core/isolate.map_pages), with the same result as one page after another.
* Every one of these conversions reports progress and can be cancelled.
* A page that can't be laid out for Word is named, not silently left out.
* A script that imports the app can't write to the user's real settings.

Run:  python tests/long_documents_test.py
"""
from __future__ import annotations

import os
import pickle
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

WORK = Path(tempfile.mkdtemp(prefix="mico360_long_"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MICO360_SETTINGS_FILE", str(WORK / "settings.ini"))
TMP = WORK / "tmp"                      # so "nothing left behind" can be checked
TMP.mkdir()
os.environ["TEMP"] = os.environ["TMP"] = os.environ["TMPDIR"] = str(TMP)
tempfile.tempdir = None
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
except Exception:
    pass

import pymupdf as fitz  # noqa: E402
from PIL import Image  # noqa: E402
from PySide6.QtCore import QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

app = QApplication.instance() or QApplication([])

from mico360 import config  # noqa: E402
from mico360.core import isolate, processors as P, util  # noqa: E402
from mico360.core.engine import BatchController  # noqa: E402
from mico360.core.tools import TOOLS_BY_ID  # noqa: E402
from mico360.core.util import ProcessError  # noqa: E402

failures: list[str] = []
PAGES = 120
JOBS = {
    "Markdown": lambda src, out, r: P.to_markdown(src, out, {}, r),
    "Excel": lambda src, out, r: P.pdf_to_excel(src, out, {}, r),
    "Word": lambda src, out, r: P.pdf_to_word(src, out, {}, r),
}


def check(name, ok, detail=""):
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f": {detail}" if detail != "" else ""))
    if not ok:
        failures.append(name)


class _Report:
    def __init__(self):
        self.lines, self.warnings, self.steps = [], [], []

    def __call__(self, msg):
        self.lines.append(str(msg))

    def warn(self, msg):
        self.warnings.append(str(msg))

    def progress(self, now, total):
        self.steps.append(now / total)


def report_pdf(path, pages=PAGES, tables=True):
    d = fitz.open()
    for k in range(pages):
        p = d.new_page()
        p.insert_text((60, 60), f"Report page {k + 1}", fontsize=16)
        if tables and k % 4 == 0:
            for r in range(4):
                for c in range(3):
                    q = fitz.Rect(60 + c * 95, 120 + r * 22, 155 + c * 95, 142 + r * 22)
                    p.draw_rect(q)
                    p.insert_text((q.x0 + 4, q.y1 - 7), f"P{k} R{r}C{c}", fontsize=8)
    d.save(str(path))
    d.close()
    return path


def contents(path: Path):
    """What is in the file, without the time stamps it carries."""
    if path.suffix == ".xlsx":
        import openpyxl
        return [(ws.title, [[c.value for c in row] for row in ws.iter_rows()])
                for ws in openpyxl.load_workbook(path)]
    if path.suffix == ".docx":
        return zipfile.ZipFile(path).read("word/document.xml")
    return path.read_bytes()


def leftovers(seconds=10):
    """Folders of helpers that are still there after a while: Windows frees the
    files of an ended process late on a busy PC, and the app then goes on
    deleting in the background."""
    end = time.monotonic() + seconds
    while True:
        left = [p.name for p in TMP.iterdir() if p.name.startswith("mico360_job_")]
        if not left or time.monotonic() > end:
            return left
        time.sleep(0.05)


class _Counted(isolate._Helper):
    started: list = []

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.started.append(self)


def pages_dealt_out() -> None:
    texts = report_pdf(WORK / "text.pdf", tables=False)
    src = report_pdf(WORK / "report.pdf")
    real = isolate._Helper
    isolate._Helper = _Counted
    try:
        for name, job, pdf in [(n, j, src) for n, j in JOBS.items()] + [
                ("Excel (text, no tables)", JOBS["Excel"], texts)]:
            got = []
            for mode in ("never", "auto"):
                os.environ["MICO360_ISOLATE"] = mode
                _Counted.started.clear()
                r = _Report()
                out = job(pdf, WORK / f"{name}_{mode}", r)[0]
                got.append((contents(out), len(_Counted.started), r))
            (one, none, r1), (many, helpers, r2) = got
            check(f"{name}: several helpers give the same file", one == many and helpers > 1
                  and none == 0, f"{none} and {helpers} helpers")
            check(f"{name}: progress moves with every page",
                  all(len(r.steps) >= PAGES and r.steps == sorted(r.steps)
                      and r.steps[-1] == 1 for r in (r1, r2)), (len(r1.steps), len(r2.steps)))
    finally:
        isolate._Helper = real
        os.environ["MICO360_ISOLATE"] = "auto"
    check("nothing is left behind", not leftovers(), leftovers())


def when_to_share() -> None:
    real, cores = util.available_memory_bytes, os.cpu_count
    os.cpu_count = lambda: 8
    try:
        util.available_memory_bytes = lambda: 16 << 30
        check("a short document is done in one go", isolate._page_helpers(99, 10 ** 6) < 2)
        check("a long one is shared out", isolate._page_helpers(100, 10 ** 6) == 4,
              isolate._page_helpers(100, 10 ** 6))
        util.available_memory_bytes = lambda: 1 << 30
        check("not when memory is short", isolate._page_helpers(5000, 10 ** 6) < 2)
        util.available_memory_bytes = lambda: 4 << 30
        check("not when the file itself needs that memory",
              isolate._page_helpers(5000, 10 ** 9) < 2)
    finally:
        util.available_memory_bytes, os.cpu_count = real, cores


    envs, start = [], subprocess.Popen

    def refused(*_a, env, **_k):
        envs.append(env)
        raise OSError("not in this test")
    subprocess.Popen = refused
    try:
        for background in (True, False):
            try:
                isolate._Helper(background=background)
            except isolate._HelperUnavailable:
                pass
    finally:
        subprocess.Popen = start
    # (numpy reserves 25 MB for each processor thread unless told not to.)
    check("helpers for pages don't reserve memory for maths they never do",
          [e.get("OPENBLAS_NUM_THREADS") for e in envs]
          == ["1", os.environ.get("OPENBLAS_NUM_THREADS")])


def helpers_that_fail() -> None:
    src, real = WORK / "report.pdf", isolate._Helper
    whole = contents(P.to_markdown(src, WORK / "whole", {}, _Report())[0])

    def blocked(*_a, **_k):
        raise isolate._HelperUnavailable("blocked by a policy")
    isolate._Helper = blocked
    try:
        got = contents(P.to_markdown(src, WORK / "blocked", {}, _Report())[0])
    finally:
        isolate._Helper = real
    check("no helper can start: done in the app, same file", got == whole)

    isolate._Helper = _Counted
    _Counted.started.clear()
    r = _Report()
    # Word, because its pages are too big to be waiting in the pipe already.
    r.progress = lambda now, total: _Counted.started[1].proc.kill() if now < total / 50 else None
    try:
        P.pdf_to_word(src, WORK / "dies", {}, r)
        why = "it went on"
    except ProcessError as exc:
        why = str(exc)
    finally:
        isolate._Helper = real
    check("a helper that dies halfway: said in plain words", "stopped unexpectedly" in why, why)
    # (The empty file that holds the name is the engine's to remove: see cancelling.)
    check("...and no incomplete file is written",
          not [p for p in (WORK / "dies").glob("*") if p.is_file() and p.stat().st_size])
    check("...and the other helpers are ended",
          all(h.proc.poll() is not None for h in _Counted.started))
    check("...and nothing of theirs is left behind", not leftovers(), leftovers())

    real_step = P._markdown_of_pages
    broken = WORK / "broken.pdf"
    broken.write_bytes(src.read_bytes())

    def gone(path, pages):                    # in the app; the helpers have the real one
        raise ProcessError("the app's own message")
        yield
    gone.__name__ = "_no_such_step"
    P._markdown_of_pages = gone
    try:
        P.to_markdown(broken, WORK / "broken", {}, _Report())
        why = "it went on"
    except ProcessError as exc:
        why = str(exc)
    finally:
        P._markdown_of_pages = real_step
    check("a page that fails gives the same message as without helpers",
          why == "the app's own message", why)


def cancel(tool_id, src, **options) -> tuple:
    """Cancel a batch at its first sign of progress; (summary, seconds it took,
    files left in the output folder)."""
    tool, out = TOOLS_BY_ID[tool_id], WORK / f"cancel_{tool_id}_{options.get('target', '')}"
    c, box, at = BatchController(1), {}, []
    c.finished.connect(lambda s: (box.update(s), app.quit()))

    def moved(pct):
        if pct > 0 and not at:
            at.append(time.perf_counter())
            c.cancel()
    c.fine_progress.connect(moved)
    QTimer.singleShot(0, lambda: c.start(tool, [src], out,
                                         {o.key: o.default for o in tool.options} | options))
    QTimer.singleShot(60_000, app.quit)
    app.exec()
    took = time.perf_counter() - at[0] if at else 99
    return box, took, [p.name for p in out.rglob("*") if p.is_file()]


def cancelling() -> None:
    src = WORK / "report.pdf"
    short = report_pdf(WORK / "short.pdf", 60)            # one page after another, in the app
    tif = WORK / "scan.tif"
    pages = [Image.effect_noise((1700, 2200), 40).convert("RGB")] * 12
    pages[0].save(tif, save_all=True, append_images=pages[1:], compression="jpeg")
    for name, args in {
        "PDF to Markdown": ("to_markdown", src, {}),
        "PDF to Excel": ("pdf_convert", src, {"target": "excel"}),
        "PDF to Word": ("pdf_convert", src, {"target": "word"}),
        "PDF to Word, short": ("pdf_convert", short, {"target": "word"}),
        "TIFF to PDF": ("image_to_pdf", tif, {}),
    }.items():
        box, took, files = cancel(args[0], args[1], **args[2])
        check(f"{name}: Cancel works at the first page", box.get("cancelled") and took < 3
              and not box.get("ok"), f"{took:.1f} s, {files}")
        check(f"{name}: ...and leaves no file", not files and not leftovers(),
              (files, leftovers()))


def word_with_scanned_pages() -> None:
    src = report_pdf(WORK / "mixed.pdf", 6, tables=False)
    doc = fitz.open(str(src))
    picture = doc[0].get_pixmap(dpi=200)
    for i in (2, 5):
        page = doc.new_page(i)
        page.insert_image(page.rect, pixmap=picture)
    doc.save(str(WORK / "scans.pdf"))
    doc.close()
    r = _Report()
    out = P.pdf_to_word(WORK / "scans.pdf", WORK / "scans", {"ocr": True}, r)[0]
    text = contents(out).decode()
    check("scanned pages are read into Word too", text.count("Text recognised on page") == 2
          and "page 3:" in text and "page 6:" in text, r.lines)
    check("...and the bar never goes back", r.steps == sorted(r.steps) and r.steps[-1] == 1
          and .5 in r.steps, r.steps)


def word_stays_quick() -> None:
    """Writing a page must not take longer the longer the document already is."""
    src = report_pdf(WORK / "ten.pdf", 10, tables=False)
    pages = [pickle.dumps(p, 5) for p in P._word_pages(src, range(10))]
    real, seen = isolate.map_pages, []

    def many(_step, _src, count, _report):
        for i in range(count):
            page = pickle.loads(pages[i % 10])
            make = page.make_docx
            page.make_docx = lambda word, make=make: (seen.append(len(word.paragraphs)),
                                                      make(word))
            yield page
    isolate.map_pages = many
    long = report_pdf(WORK / "sixty.pdf", 60, tables=False)
    try:
        text = contents(P.pdf_to_word(long, WORK / "sixty", {}, _Report())[0]).decode()
    finally:
        isolate.map_pages = real
    check("finished pages are put aside while the rest is written", max(seen) <= 2, max(seen))
    check("...and all are in the file, in order",
          [int(n) for n in re.findall(r"Report page (\d+)", text)]
          == [i % 10 + 1 for i in range(60)] and "w:lastId" not in text)


def word_pages_that_fail() -> None:
    src, real = report_pdf(WORK / "five.pdf", 5), P._word_pages

    def some(bad):
        def step(path, pages):
            for i, page in enumerate(real(path, pages)):
                yield None if i in bad else page
        return step
    try:
        r = _Report()
        P._word_pages = some({1, 3})
        text = contents(P.pdf_to_word(src, WORK / "some", {}, r)[0]).decode()
        check("a page Word can't have is named in a warning",
              len(r.warnings) == 1 and "2 page(s)" in r.warnings[0] and "2, 4" in r.warnings[0],
              r.warnings)
        check("...and the others are kept", all(f"page {n}" in text for n in (1, 3, 5)))
        P._word_pages = some(set(range(5)))
        try:
            P.pdf_to_word(src, WORK / "none", {}, _Report())
            why = "it went on"
        except ProcessError as exc:
            why = str(exc)
        check("no page at all: said in plain words", "None of the pages" in why, why)
    finally:
        P._word_pages = real
    check("a long list of pages is cut short",
          P._some_of(list(range(1, 15))) == "1, 2, 3, 4, 5, 6, 7, 8, 9, 10 and 4 more")


def tiff_pages_side_by_side() -> None:
    pages = [Image.effect_noise((500, 300), 20 + 9 * i).convert("RGB") for i in range(9)]
    src = WORK / "turned.tif"
    from PIL.TiffImagePlugin import ImageFileDirectory_v2
    tags = ImageFileDirectory_v2()
    tags[274] = 6                             # a scan lying on its side
    pages[0].save(src, save_all=True, append_images=pages[1:], tiffinfo=tags)
    got, real = [], os.cpu_count
    for cores in (1, 8):
        os.cpu_count = lambda n=cores: n
        r = _Report()
        try:
            out = P.image_to_pdf([src], WORK / f"tiff_{cores}", {}, r)[0]
        finally:
            os.cpu_count = real
        with fitz.open(str(out)) as d:
            got.append([(tuple(p.rect), p.get_pixmap(dpi=100).samples) for p in d])
        check(f"TIFF to PDF, {cores} core(s): progress moves with the pages",
              len(r.steps) >= 9 and r.steps == sorted(r.steps), r.steps)
    check("TIFF to PDF: pages packed side by side stay in order and unchanged",
          got[0] == got[1] and len(got[0]) == 9 and len({s for _r, s in got[0]}) == 9)
    check("...and upright", got[0][0][0][2] < got[0][0][0][3], got[0][0][0])


def comparing_pictures() -> None:
    noise = Image.effect_noise((400, 300), 60).convert("RGB")
    other = noise.copy()
    other.paste((1, 2, 3), (5, 5, 25, 25))

    def pdf(name, im, **save):
        d = fitz.open()
        im.save(WORK / f"{name}.jpg", quality=95)
        d.new_page().insert_image(fitz.Rect(50, 50, 450, 350), filename=str(WORK / f"{name}.jpg"))
        d.save(str(WORK / f"{name}.pdf"), **save)
        d.close()
        return fitz.open(str(WORK / f"{name}.pdf"))

    a, same, repacked, changed = (pdf("a", noise), pdf("same", noise),
                                  pdf("repacked", noise, ascii=True), pdf("changed", other))
    unpacked, real = [], fitz.Document.extract_image

    def counted(self, xref):
        unpacked.append(xref)
        return real(self, xref)
    fitz.Document.extract_image = counted
    try:
        def equal(b):
            unpacked.clear()
            return P._same_images(a, a[0].get_images(full=True), b, b[0].get_images(full=True))
        check("the same picture: seen without unpacking it", equal(same) and not unpacked)
        check("the same picture, stored another way: still the same", equal(repacked) and unpacked)
        check("a changed picture: noticed", not equal(changed))
    finally:
        fitz.Document.extract_image = real


def real_settings_are_safe() -> None:
    def used_by(*argv, **attrs):
        was = sys.argv
        sys.argv = [str(a) for a in argv]
        try:
            for k, v in attrs.items():
                setattr(sys, k, v)
            return config._test_settings_file()
        finally:
            sys.argv = was
            for k in attrs:
                delattr(sys, k)
    app_itself = [ROOT / "run.py", ROOT / "mico360" / "__main__.py", ROOT / "mico360" / "app.py"]
    check("the app itself uses the real settings",
          not any(used_by(p) for p in app_itself) and not used_by("x.exe", frozen=True))
    others = ["-c", "", ROOT / "tests" / "x_test.py", WORK / "script.py", ROOT / "build" / "x.py"]
    check("anything else gets a throw-away file", all(used_by(p) for p in others),
          [used_by(p) for p in others])

    env = {k: v for k, v in os.environ.items() if k != "MICO360_SETTINGS_FILE"}
    env["PYTHONPATH"] = str(ROOT)
    script = WORK / "script.py"
    script.write_text("from mico360.config import settings\nprint(settings.file_path())\n")
    got = subprocess.run([sys.executable, str(script)], env=env, capture_output=True, text=True,
                         stdin=subprocess.DEVNULL, timeout=60).stdout.strip()
    check("...also when really run as a script", Path(got).parent == TMP, got)


def main() -> int:
    only = sys.argv[1:]
    try:
        report_pdf(WORK / "report.pdf")
        for fn in (pages_dealt_out, when_to_share, helpers_that_fail, cancelling,
                   word_pages_that_fail, word_with_scanned_pages, word_stays_quick,
                   tiff_pages_side_by_side, comparing_pictures,
                   real_settings_are_safe):
            if only and fn.__name__ not in only:
                continue
            print(f"--- {fn.__name__}")
            t0 = time.perf_counter()
            # Sharing pages out depends on the free memory. These two are about
            # the sharing itself, so they mustn't fail on a PC that is busy with
            # other things at the moment (when_to_share covers a PC that is short).
            real_free = util.available_memory_bytes
            if fn in (pages_dealt_out, helpers_that_fail):
                util.available_memory_bytes = lambda: 16 << 30
            try:
                fn()
            finally:
                util.available_memory_bytes = real_free
            print(f"    ({time.perf_counter() - t0:.1f}s)")
    finally:
        os.environ.pop("MICO360_ISOLATE", None)
        shutil.rmtree(WORK, ignore_errors=True)
    print(f"\n{len(failures)} failed" + (": " + ", ".join(failures) if failures else ""))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
