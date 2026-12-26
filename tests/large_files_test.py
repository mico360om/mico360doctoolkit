"""Files too big for comfort (December 2026): up to 700 MB on an 8 GB computer.

* A big file is worked on in a helper process (core/isolate.py): the window
  stays live, Cancel is immediate, and a helper that dies fails that one file
  only — with a replaced file put back and nothing left behind.
* An attachment of over 75 MB survives Merge, Split, Extract, Protect and Edit
  Metadata; Split doesn't write it into every part.
* An image of over 100 MB that can't be compressed isn't dropped by Compress.
* A multi-page image too big to hold in memory is read one page at a time, with
  the same result.
* Many thousands of small objects don't send the duplicate search into the hours.
* Running out of memory or disk space is said in plain words.

The files here are made on the fly and stay under 130 MB, so the suite needs
about a minute. MICO360_ISOLATE=always sends small files through the helper.

Run:  python tests/large_files_test.py
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path

WORK = Path(tempfile.mkdtemp(prefix="mico360_large_"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MICO360_SETTINGS_FILE", str(WORK / "settings.ini"))
# Temp files of this run only, so "nothing left behind" can be checked.
TMP = WORK / "tmp"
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

from mico360.core import isolate, pdf_open, processors as P, util  # noqa: E402
from mico360.core.engine import BatchController  # noqa: E402
from mico360.core.tools import TOOLS_BY_ID  # noqa: E402
from mico360.core.util import ProcessError  # noqa: E402

failures: list[str] = []


def check(name, ok, detail=""):
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f": {detail}" if detail != "" else ""))
    if not ok:
        failures.append(name)


class _Report:
    def __init__(self):
        self.lines, self.warnings = [], []

    def __call__(self, msg):
        self.lines.append(str(msg))

    def warn(self, msg):
        self.warnings.append(str(msg))


def run(tool_id, inputs, out, at=(), **options):
    """One batch through the app's engine. ``at``: (seconds, function) to call
    while it runs. Returns (summary, outputs, longest time the window's thread
    was held up, seconds taken)."""
    tool = TOOLS_BY_ID[tool_id]
    opts = {o.key: o.default for o in tool.options} | options
    c = BatchController(2)
    box, outs, beat = {}, [], {"last": time.perf_counter(), "gap": 0.0}

    def tick():
        now = time.perf_counter()
        beat["gap"], beat["last"] = max(beat["gap"], now - beat["last"]), now

    timer = QTimer()
    timer.timeout.connect(tick)
    c.unit_finished.connect(lambda r: outs.extend(r.outputs))
    c.finished.connect(lambda s: (box.update(s), app.quit()))
    t0 = time.perf_counter()

    def go():
        c.start(tool, [Path(p) for p in inputs], Path(out), opts)
        beat.update(last=time.perf_counter(), gap=0.0)
        timer.start(20)
        for seconds, fn in at:
            QTimer.singleShot(int(seconds * 1000), lambda f=fn: f(c))

    QTimer.singleShot(0, go)
    QTimer.singleShot(120_000, app.quit)
    app.exec()
    tick()
    return box, sorted(outs), beat["gap"], time.perf_counter() - t0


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


def small_pdf(path, pages=4, text="Page"):
    d = fitz.open()
    for i in range(pages):
        d.new_page().insert_text((72, 72), f"{text} {i + 1}")
    d.set_toc([[1, "Start", 1]])
    d.save(str(path))
    d.close()
    return path


def many_objects_pdf(path, forms, pages=40, different=True, notes=False):
    """A PDF of *forms* small stream objects, all of one length: like a CAD
    drawing or a tagged document. ``different`` False: only 10 distinct ones,
    and with ``notes`` a comment in each, so they are alike only once cleaned."""
    parts, offsets, pos = [b"%PDF-1.7\n"], [], 9

    def add(body: bytes):
        nonlocal pos
        offsets.append(pos)
        data = b"%d 0 obj\n%s\nendobj\n" % (len(offsets), body)
        parts.append(data)
        pos += len(data)

    first_form, per = 3 + 2 * pages, forms // pages
    kids = b" ".join(b"%d 0 R" % (3 + 2 * i) for i in range(pages))
    add(b"<</Type/Catalog/Pages 2 0 R>>")
    add(b"<</Type/Pages/Count %d/Kids[%s]>>" % (pages, kids))
    for i in range(pages):
        names = [(b"F%d" % k, first_form + i * per + k) for k in range(per)]
        res = b"".join(b"/%s %d 0 R" % n for n in names)
        add(b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 600 800]/Contents %d 0 R"
            b"/Resources<</XObject<<%s>>>>>>" % (4 + 2 * i, res))
        body = b"\n".join(b"/%s Do" % n[0] for n in names)
        add(b"<</Length %d>>stream\n%s\nendstream" % (len(body), body))
    for k in range(per * pages):
        body = b"%d %d m %08d 9 l S" % (100 + k % 500 * different, 100 + k % 700 * different,
                                        k if different else k % 10)
        body = b"%%%08d\n" % k * notes + body
        add(b"<</Type/XObject/Subtype/Form/BBox[0 0 600 800]/Length %d>>stream\n%s\nendstream"
            % (len(body), body))
    xref = b"xref\n0 %d\n0000000000 65535 f \n" % (len(offsets) + 1)
    xref += b"".join(b"%010d 00000 n \n" % o for o in offsets)
    parts.append(xref + b"trailer<</Size %d/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF"
                 % (len(offsets) + 1, pos))
    path.write_bytes(b"".join(parts))
    return path


# -------------------------------------------------------------------------
def helper_gives_the_same_result() -> None:
    a, b = small_pdf(WORK / "a.pdf"), small_pdf(WORK / "b.pdf", 2, "Other")
    photo = WORK / "photo.png"
    Image.effect_noise((400, 300), 60).convert("RGB").save(photo)
    jobs = [("pdf_split", [a], {"mode": "each"}), ("pdf_merge", [a, b], {}),
            ("pdf_organize", [a, b], {"operation": "rotate", "angle": 90}),
            ("image_convert", [photo], {"format": "jpg"}),
            ("pdf_convert", [a], {"target": "image"})]
    for tool_id, inputs, options in jobs:
        got = {}
        for mode in ("never", "always"):
            os.environ["MICO360_ISOLATE"] = mode
            out = WORK / f"same_{tool_id}_{mode}"
            s, outs, _gap, _t = run(tool_id, inputs, out, **options)
            pages = []
            for p in outs:
                with fitz.open(str(p)) as d:
                    pages += [pg.get_pixmap(dpi=30).samples for pg in d]
            got[mode] = (s.get("ok"), s.get("failed"),
                         [str(p.relative_to(out)) for p in outs], pages)
        check(f"{tool_id}: same files and content from the helper",
              got["never"] == got["always"] and got["always"][0], got["always"][2])

    # A second run gets new names, as in the app: the app itself hands them out.
    s, outs, _gap, _t = run("image_convert", [photo], WORK / "same_image_convert_always",
                            format="jpg")
    check("a name already taken isn't reused", outs and outs[0].name != "photo.jpg",
          [p.name for p in outs])
    # A refusal reaches the user word for word.
    s, _o, _gap, _t = run("pdf_organize", [a], WORK / "refuse", operation="delete",
                          del_pages="1-4")
    check("a tool's own message comes through",
          "That would delete every page" in str(s.get("errors")), s.get("errors"))
    check("no helper folder left behind", not leftovers(), leftovers())


def window_stays_live_and_cancel_is_immediate() -> None:
    big = many_objects_pdf(WORK / "slow.pdf", 120_000)
    os.environ["MICO360_ISOLATE"] = "never"
    _s, _o, gap, took = run("pdf_compress", [big], WORK / "live0", level="lossless")
    print(f"    (worked on in the app: {took:.1f}s, window held up for {gap:.1f}s)")
    os.environ["MICO360_ISOLATE"] = "always"
    s, outs, gap, took = run("pdf_compress", [big], WORK / "live1", level="lossless")
    check("compressed in a helper", s.get("ok") == 1 and len(outs) == 1, s.get("errors"))
    check("the window is never held up for a second", gap < 1.0, f"{gap:.2f}s of {took:.1f}s")

    pressed = {}

    def cancel(c):
        pressed["at"] = time.perf_counter()
        c.cancel()
    out = WORK / "cancel"
    s, outs, _gap, _t = run("pdf_compress", [big], out, at=[(1.2, cancel)], level="lossless")
    late = time.perf_counter() - pressed["at"]
    check("Cancel takes effect at once", s.get("cancelled") and late < 2.0, f"{late:.2f}s")
    check("Cancel leaves no output and no temp files",
          not [p for p in out.rglob("*") if p.is_file()] and not leftovers(), leftovers())


def closing_the_window() -> None:
    import json

    from mico360.ui.main_window import MainWindow
    os.environ["MICO360_ISOLATE"] = "always"
    folder = WORK / "closing"
    folder.mkdir()
    big = many_objects_pdf(folder / "drawing.pdf", 120_000)
    w = MainWindow()
    w.show()
    w.on_activation(json.dumps({"files": [str(big)], "tool": "pdf_compress"}))

    def wait(until, seconds=20.0):
        end = time.perf_counter() + seconds
        while not until() and time.perf_counter() < end:
            app.processEvents()
            time.sleep(0.01)
        return until()

    def working():
        with util._children_lock:
            return [p for p in util._children if p.poll() is None]
    wait(lambda: w._current_tool_page() and w._current_tool_page().items)
    page = w._current_tool_page()
    # A file that isn't a preview: end the preview's helper first.
    page._stop_big_preview()
    wait(lambda: not working())
    page.start()
    started = wait(working)
    wait(lambda: False, 1.5)
    t0 = time.perf_counter()
    w.close()
    took = time.perf_counter() - t0
    check("closing the window during a big job ends the helper at once",
          started and wait(lambda: not working(), 3) and took < 3, f"{took:.2f}s")
    wait(lambda: not leftovers(), 3)
    check("...and leaves the source as it was and nothing else",
          [p.name for p in folder.rglob("*") if p.is_file()] == ["drawing.pdf"]
          and not leftovers(), [p.name for p in folder.rglob("*")] + leftovers())


def a_helper_that_dies() -> None:
    big = many_objects_pdf(WORK / "dying.pdf", 120_000)
    os.environ["MICO360_ISOLATE"] = "always"
    out = WORK / "dies"
    out.mkdir()
    old = out / f"{big.stem}_compressed.pdf"
    good = small_pdf(WORK / "good.pdf")
    # Learn the output name, then put a file of the user's there to replace.
    _s, outs, _g, _t = run("pdf_compress", [good], out, level="lossless")
    old = out / outs[0].name.replace(good.stem, big.stem)
    old.write_bytes(b"the earlier version")

    real_send, done = isolate._Channel.send, []

    def kill_when_working(c):
        # The big file is the unit still at work once the small one is finished.
        with util._children_lock:
            procs = [p for p in list(util._children) if p.poll() is None]
        if not done and len(procs) == 1 and named:
            done.append(procs[0])
            procs[0].kill()
        elif not done:
            QTimer.singleShot(50, lambda: kill_when_working(c))

    named = []                                # output names handed to the big file

    def send(self, *message):
        if message[0] == "value" and big.stem in str(message[1]):
            named.append(message[1])
        return real_send(self, *message)
    isolate._Channel.send = send
    try:
        s, outs, _g, _t = run("pdf_compress", [big, good], out,
                              at=[(0.1, kill_when_working)], level="lossless",
                              overwrite=True)
    finally:
        isolate._Channel.send = real_send
    errors = str(s.get("errors"))
    check("a helper that dies fails that file, in plain words",
          s.get("failed") == 1 and "stopped unexpectedly" in errors
          and "Traceback" not in errors, errors[:200])
    check("...and the other file is done", s.get("ok") == 1, s.get("ok"))
    check("...and the file it was replacing is put back",
          old.read_bytes() == b"the earlier version")
    check("...and nothing is left behind", not leftovers(), leftovers())

    real = isolate._Helper

    def blocked(*_a, **_k):
        raise isolate._HelperUnavailable("blocked by a policy")
    isolate._Helper = blocked
    try:
        s, _o, _g, _t = run("pdf_compress", [good], WORK / "nohelper", level="lossless")
    finally:
        isolate._Helper = real
    check("no helper available: the file is still done, in the app", s.get("ok") == 1,
          s.get("errors"))


def which_files_are_big() -> None:
    os.environ["MICO360_ISOLATE"] = "auto"
    tool, small = TOOLS_BY_ID["pdf_compress"], small_pdf(WORK / "small.pdf")
    check("a small file is worked on in the app", not isolate.wants_helper(tool, small, {}))
    big = WORK / "size.pdf"
    with open(big, "wb") as fh:
        fh.truncate(isolate.HEAVY_BYTES)
    check("a big file goes to a helper", isolate.wants_helper(tool, big, {}))
    wide = WORK / "wide.png"
    Image.new("1", (12000, 8000)).save(wide)
    check("so does a small file with very many pixels",
          isolate.wants_helper(TOOLS_BY_ID["image_convert"], wide, {}),
          f"{wide.stat().st_size} bytes")
    check("AI clean-up stays in the app",
          not isolate.wants_helper(TOOLS_BY_ID["pdf_ocr"], big, {"ocr_use_ai": True}))
    big.unlink()

    # Two big files at once only while memory covers both.
    gate, real = isolate._MemoryGate(), util.available_memory_bytes
    util.available_memory_bytes = lambda: 10 << 30
    try:
        waited = []
        with gate.slot(6 << 30, lambda: False, lambda: None):
            try:
                with gate.slot(6 << 30, lambda: bool(waited), lambda: waited.append(1)):
                    pass
            except ProcessError:
                pass
        check("a second big file waits when memory is short", waited == [1])
        with gate.slot(40 << 30, lambda: False, lambda: waited.append(2)):
            pass
        check("one big file is always tried", waited == [1])
    finally:
        util.available_memory_bytes = real


# -------------------------------------------------------------------------
def big_attachment() -> None:
    data, src = os.urandom(80_000_000), WORK / "attached.pdf"
    d = fitz.open()
    for i in range(4):
        d.new_page().insert_text((72, 72), f"Page {i + 1}")
    d.embfile_add("data.bin", data)
    d.save(str(src))
    d.close()
    other = small_pdf(WORK / "other.pdf")

    def kept(path):
        with fitz.open(str(path)) as d:
            if d.needs_pass:
                d.authenticate("x")
            return d.embfile_count() == 1 and d.embfile_get(0) == data

    runs = {
        "Merge": lambda o, r: P.pdf_merge([src, other], o, {}, r),
        "Rotate": lambda o, r: P.pdf_organize(
            src, o, {"operation": "rotate", "angle": 90, "pages": "all"}, r),
        "Extract": lambda o, r: P.pdf_organize(
            src, o, {"operation": "extract", "ext_pages": "1"}, r),
        "Protect": lambda o, r: P.pdf_protect(
            src, o, {"operation": "protect", "password": "x"}, r),
        "Edit Metadata": lambda o, r: P.pdf_metadata(src, o, {"title": "New"}, r),
    }
    for name, fn in runs.items():
        out, r = WORK / f"att_{name}", _Report()
        try:
            check(f"{name} keeps an 80 MB attachment", kept(fn(out, r)[0]), r.warnings)
        except ProcessError as exc:
            check(f"{name} keeps an 80 MB attachment", False, exc)
        shutil.rmtree(out, ignore_errors=True)

    out, r = WORK / "att_split", _Report()
    outs = P.pdf_split(src, out, {"mode": "each"}, r)
    total = sum(p.stat().st_size for p in outs)
    check("Split writes a big attachment once, and says so",
          len(outs) == 4 and kept(outs[0]) and total < 90_000_000
          and "first part only" in " ".join(r.warnings), f"{total / 1e6:.0f} MB; {r.warnings}")
    shutil.rmtree(out, ignore_errors=True)

    # The same for an associated file (PDF/A-3), and for the organizer's splits.
    from pypdf import PdfReader, PdfWriter
    from pypdf.generic import ArrayObject, NameObject
    P._allow_big_pdfs(src.stat().st_size)
    w = PdfWriter(clone_from=PdfReader(str(src)))
    spec = w._root_object["/Names"].get_object()["/EmbeddedFiles"].get_object()
    while "/Names" not in spec:
        spec = spec["/Kids"][0].get_object()
    w._root_object[NameObject("/AF")] = ArrayObject([spec["/Names"][1]])
    with open(src, "wb") as fh:
        w.write(fh)
    outs = P.pdf_split(src, out, {"mode": "each"}, _Report())
    total = sum(p.stat().st_size for p in outs)
    check("...also when it is an associated file", len(outs) == 4 and kept(outs[0])
          and total < 90_000_000, f"{total / 1e6:.0f} MB")
    shutil.rmtree(out, ignore_errors=True)
    r = _Report()
    plan = {"n_src": 4, "groups": [[{"src": i, "rotate": 0}] for i in range(4)]}
    outs = P.pdf_organize(src, out, {"operation": "visual", "plan": plan}, r)
    total = sum(p.stat().st_size for p in outs)
    check("...and with the visual organizer's split points", len(outs) == 4 and kept(outs[0])
          and total < 90_000_000 and "first part only" in " ".join(r.warnings),
          f"{total / 1e6:.0f} MB")
    shutil.rmtree(out, ignore_errors=True)
    src.unlink()

    # A small one still goes into every part, and one that can't be copied is named.
    d = fitz.open(str(other))
    d.embfile_add("note.txt", b"hello")
    small = WORK / "note.pdf"
    d.save(str(small))
    d.close()
    r = _Report()
    outs = P.pdf_split(small, WORK / "att_small", {"mode": "each"}, r)
    counts = []
    for p in outs:
        with fitz.open(str(p)) as d:
            counts.append(d.embfile_count())
    check("a small attachment is in every part", counts == [1, 1, 1, 1] and not r.warnings,
          counts)
    real, P._attachment_data_kept = P._attachment_data_kept, lambda _spec: False
    try:
        r = _Report()
        P.pdf_organize(small, WORK / "att_lost", {"operation": "extract", "ext_pages": "1"}, r)
    finally:
        P._attachment_data_kept = real
    check("an attachment that couldn't be copied is reported by name",
          "note.txt" in " ".join(r.warnings), r.warnings)


def incompressible_image() -> None:
    side = 6000                               # 108 MB of pixels: over MuPDF's 100 MB
    png = WORK / "noise.png"
    Image.frombytes("RGB", (side, side), os.urandom(side * side * 3)).save(
        png, compress_level=1)
    pdf = P.image_to_pdf([png], WORK / "noise", {}, _Report())[0]
    png.unlink()

    def grey(path):
        with pdf_open.open_pdf(path) as d:
            s = d[0].get_pixmap(dpi=20).samples
            return sum(s) / len(s)
    check("a 108 MB noisy image can be read", 100 < grey(pdf) < 200, round(grey(pdf)))
    r = _Report()
    out = P.pdf_compress(pdf, WORK / "noise_out", {"level": "medium"}, r)[0]
    check("Compress doesn't drop it", out.stat().st_size > 100_000 and 100 < grey(out) < 230,
          f"{out.stat().st_size} bytes, mean {grey(out):.0f}")

    # Should an image still go missing, the original is kept.
    real = pdf_open.repair_overlong_images
    pdf_open.repair_overlong_images = lambda _doc: 0
    try:
        try:
            ok, why = P.verify_pdf_integrity(pdf, small_pdf(WORK / "blank.pdf", 1, ""),
                                             "structural")
        except RuntimeError as exc:
            # MuPDF up to 1.27 refuses the whole page instead of leaving the
            # image out: the file then fails, which keeps the original as well.
            ok, why = "compression bomb" not in str(exc), [f"image: {exc}"]
        check("a vanished image fails the check after compressing",
              not ok and any("image" in w for w in why), why)
    finally:
        pdf_open.repair_overlong_images = real
    pdf.unlink()


def pages_one_at_a_time() -> None:
    src = WORK / "many.tif"
    pages = [Image.effect_noise((300, 200), 50).convert("RGB") for i in range(6)]
    pages[0].save(src, save_all=True, append_images=pages[1:], compression="raw")
    jobs = {
        "Convert to TIFF": lambda o, r: P.image_convert(src, o, {"format": "tiff"}, r),
        "Convert to WebP": lambda o, r: P.image_convert(src, o, {"format": "webp"}, r),
        "Resize": lambda o, r: P.image_resize(src, o, {"mode": "percent", "percent": 50}, r),
        "Watermark": lambda o, r: P.image_watermark(src, o, {"text": "DRAFT"}, r),
        "Compress to WebP": lambda o, r: P.image_compress(
            src, o, {"level": "medium", "format": "webp"}, r),
    }
    real = P._FRAMES_IN_MEMORY
    for name, fn in jobs.items():
        got = []
        for limit in (real, 0):               # all in memory, then one at a time
            P._FRAMES_IN_MEMORY = limit
            try:
                out = fn(WORK / f"pages_{name}_{limit}", _Report())[0]
            finally:
                P._FRAMES_IN_MEMORY = real
            with Image.open(out) as im:
                frames = []
                for i in range(getattr(im, "n_frames", 1)):
                    im.seek(i)
                    frames.append((im.size, im.convert("RGB").tobytes()))
            got.append(frames)
        check(f"{name}: page by page gives the same pages",
              got[0] == got[1] and len(got[0]) == 6, (len(got[0]), len(got[1])))

    photo = WORK / "photo.tif"                # JPEG inside: must not swell to lossless
    pages[0].save(photo, save_all=True, append_images=pages[1:], compression="jpeg")
    sizes = []
    for limit in (real, 0):
        P._FRAMES_IN_MEMORY = limit
        try:
            sizes.append(P.image_watermark(photo, WORK / f"photo_{limit}", {"text": "DRAFT"},
                                           _Report())[0].stat().st_size)
        finally:
            P._FRAMES_IN_MEMORY = real
    check("a TIFF of JPEG pages keeps its compression", sizes[1] < sizes[0] * 1.1, sizes)

    pages[2] = pages[2].resize((210, 297))
    mixed = WORK / "mixed.tif"
    pages[0].save(mixed, save_all=True, append_images=pages[1:])
    for limit in (real, 0):
        P._FRAMES_IN_MEMORY = limit
        try:
            why = P.image_convert(mixed, WORK / "mixed", {"format": "webp"}, _Report())
        except Exception as exc:
            why = str(exc)
        finally:
            P._FRAMES_IN_MEMORY = real
        check("pages of different sizes: WebP is refused in plain words",
              "different sizes" in str(why), why)


def image_comparison() -> None:
    a = Image.effect_noise((3000, 3000), 60).convert("RGBA")
    b = a.copy()
    check("identical images compare equal", P._same_pixels(a, b))
    r, g, bl, al = b.getpixel((2999, 2999))
    b.putpixel((2999, 2999), (r, g, bl, al - 1))
    check("one different last pixel (alpha only) is seen", not P._same_pixels(a, b))
    check("a different size is seen", not P._same_pixels(a, a.crop((0, 0, 3000, 2999))))


def picture_too_big_to_trace() -> None:
    import vtracer
    if not hasattr(vtracer, "convert_file"):
        # Before 1.0 the tracer has no limit on pixels, so nothing is embedded.
        print("[SKIP] a picture too big to trace: this vtracer has no pixel limit")
        return
    src, r = WORK / "wide.png", _Report()     # 135 megapixels, one colour
    Image.new("L", (13_500, 10_000), 200).save(src, compress_level=1)
    out = P.image_to_svg(src, WORK / "traced", {"mode": "trace"}, r)[0]
    check("a picture too big to trace is embedded, and the app says so plainly",
          out.stat().st_size > 1000 and len(r.warnings) == 1
          and "134 megapixels" in r.warnings[0] and "embedded" in r.warnings[0]
          and str(WORK) not in r.warnings[0], r.warnings)


def plain_words() -> None:
    src = Path("big.pdf")
    for exc, want in ((MemoryError(), "memory available"),
                      (OSError(28, "No space left on device"), "disk filled up"),
                      (RuntimeError("code=1: malloc (531000000 bytes) failed"),
                       "memory available"),
                      (ValueError("odd"), "Couldn't read 'big.pdf' (odd).")):
        msg = str(P._cant_read(src, exc))
        check(f"{type(exc).__name__} in plain words", want in msg and "()" not in msg, msg)
    if sys.platform.startswith("win"):
        m = util._win_mem_status()
        check("free memory never exceeds what Windows will hand out",
              util.available_memory_bytes() <= m.ullAvailPageFile + (512 << 20))


def tables_row_by_row() -> None:
    rows = [["Name", "Note"], ["a|b", "x\ny"], [], ["", " "], ["only"], ["1", "2", "3"]]
    want = ("| Name | Note |  |\n| --- | --- | --- |\n| a\\|b | x y |  |\n"
            "| only |  |  |\n| 1 | 2 | 3 |")
    got = P._grid_to_md(iter(rows))
    check("a table built row by row reads the same", got == want, repr(got))
    check("an empty table is empty", P._grid_to_md(iter([[], [""]])) == "")


def very_large_pages_in_ocr() -> None:
    d = fitz.open()
    d.new_page(width=2384, height=3370)       # A0
    a0 = WORK / "a0.pdf"
    d.save(str(a0))
    d.close()
    size = P._ocr_page_bytes(a0, [0], 300)
    small = P._ocr_page_bytes(small_pdf(WORK / "a4.pdf"), [0], 300)
    check("OCR knows how big a page will be", P._OCR_MAX_PIXELS * 3 >= size > small,
          f"A0 {size >> 20} MB, A4 {small >> 20} MB")

    # Reading a page takes about 150 MB a megapixel (380 on the GPU): an A0 scan
    # at 300 dpi would take over 20 GB. It is read at fewer dpi; A3 and A4 aren't.
    d = fitz.open()
    for w, h in ((2384, 3370), (1191, 1684), (842, 1191), (595, 842)):    # A0 A2 A3 A4
        d.new_page(width=w, height=h)
    got = [P._ocr_render_dpi(d[0], 300), P._ocr_render_dpi(d[1], 300),
           P._ocr_render_dpi(d[2], 300), P._ocr_render_dpi(d[3], 400)]
    pixels = [d[i].rect.width * d[i].rect.height * (got[i] / 72) ** 2 for i in range(4)]
    check("OCR reads an A0 or A2 scan at fewer dpi, an A3 at 300 and an A4 at 400 as asked",
          got[0] < got[1] < 300 and got[2:] == [300, 400]
          and all(p <= P._OCR_MAX_PIXELS for p in pixels) and pixels[0] > 18e6,
          f"{got}, {[round(p / 1e6, 1) for p in pixels]} MP")

    # A page that doesn't fit in the free memory is read again, smaller.
    seen: list = []

    def reads(limit, error=MemoryError("Unable to allocate 1.56 GiB")):
        def lines(engine, img, dpi, min_score=0.5, report=None):
            seen.append((dpi, img.shape[0] * img.shape[1]))
            if img.shape[0] * img.shape[1] > limit:
                raise error
            return [("TEXT", (dpi, 0.0, 1.0, 1.0))]
        return lines
    real = P._ocr_image_lines
    try:
        P._ocr_image_lines = reads(2_000_000)
        out = P._ocr_page_lines(None, d[3], 300)             # A4: 8.7 megapixels at 300 dpi
        check("a page that runs out of memory is read again at fewer dpi, not refused",
              out and out[0][0] == "TEXT" and [s[0] for s in seen] == [300, 210, 147, 102]
              and seen[-1][1] <= 2_000_000 and out[0][1][0] == 102, str(seen))
        seen.clear()
        P._ocr_image_lines = reads(0)
        try:
            P._ocr_page_lines(None, d[3], 300)
            stopped = "no error"
        except MemoryError:
            stopped = "MemoryError"
        check("…and gives up below 100 dpi, with the memory error",
              stopped == "MemoryError" and seen[-1][0] == P._OCR_MIN_DPI and len(seen) == 5,
              f"{stopped} {seen}")
        seen.clear()
        wrapped = ValueError("ONNXRuntime inferece failed.")
        wrapped.__cause__ = RuntimeError("[ONNXRuntimeError] : 1 : FAIL : bad allocation")
        P._ocr_image_lines = reads(2_000_000, wrapped)
        out = P._ocr_page_lines(None, d[3], 300)
        check("…the same for the recogniser's own 'bad allocation'",
              bool(out) and len(seen) == 4, str(seen))
        seen.clear()
        P._ocr_image_lines = reads(0, ValueError("not about memory"))
        try:
            P._ocr_page_lines(None, d[3], 300)
            stopped = "no error"
        except ValueError:
            stopped = "ValueError"
        check("…while any other error is not tried again", stopped == "ValueError"
              and len(seen) == 1, f"{stopped} {seen}")
    finally:
        P._ocr_image_lines = real
        d.close()


def long_office_conversions() -> None:
    import subprocess
    src, limits = WORK / "long.csv", []
    csv_file = WORK / "s.csv"
    csv_file.write_text("a,b\n1,2\n", encoding="utf-8")
    with open(src, "wb") as f:
        f.truncate(120 << 20)

    def slow(args, timeout=600, owner=None, temp=None):
        limits.append(timeout)
        raise subprocess.TimeoutExpired(args, timeout)
    real, P.run_subprocess = P.run_subprocess, slow
    try:
        P._run_libreoffice("soffice", src, WORK, WORK / "long.pdf", _Report())
        why = ""
    except RuntimeError as exc:
        why = str(exc)
    finally:
        P.run_subprocess = real
        src.unlink()
    real = P._run_libreoffice, P._office_com_to_pdf, P.ensure_libreoffice
    P._run_libreoffice = P._office_com_to_pdf = lambda *a: (_ for _ in ()).throw(
        RuntimeError("it stopped without writing a PDF"))
    P.ensure_libreoffice = lambda report: "soffice"
    try:
        P.excel_to_pdf(csv_file, WORK, {}, _Report())
        said = ""
    except P.ProcessError as exc:
        said = str(exc)
    finally:
        P._run_libreoffice, P._office_com_to_pdf, P.ensure_libreoffice = real
    check("LibreOffice failing on a file isn't called 'not installed'",
          "couldn't be converted" in said and "Install" not in said, said)
    check("a big spreadsheet gets more than 5 minutes", limits == [900], limits)
    check("...and a plain message if that isn't enough",
          "15 minutes" in why and "soffice" not in why, why)


def folder_still_in_use() -> None:
    folder = WORK / "held"
    folder.mkdir()
    t0 = time.perf_counter()
    with open(folder / "in-use.bin", "wb"):   # as by a process that is just ending
        util.remove_folder(folder)
        took = time.perf_counter() - t0
    end = time.monotonic() + 10
    while folder.exists() and time.monotonic() < end:
        time.sleep(0.05)
    check("a folder still in use is deleted once it is free, without holding up the app",
          took < 3 and not folder.exists(), f"{took:.1f} s")


def cancelled_libreoffice_leaves_nothing() -> None:
    """Ended early, LibreOffice leaves its temporary files where they are."""
    src = WORK / "cancel.csv"
    src.write_text("a,b\n1,2\n", encoding="utf-8")
    code = ("import pathlib, tempfile, time; "
            "f = open(pathlib.Path(tempfile.gettempdir()) / 'lu123.tmp', 'wb'); "
            "f.write(b'x' * 99999); f.flush(); time.sleep(60)")
    real, places = (P.run_subprocess, P.ensure_libreoffice), []

    def stand_in(_args, **how):
        places.append(how["temp"])
        return real[0]([sys.executable, "-c", code], **how)
    seen = []

    def no_office(*_a, **_k):
        # If the stand-in stops early (a PC under load), the app would go on to
        # Microsoft Office: a test must never open the user's real Excel.
        raise RuntimeError("Microsoft Office is not used in this test")
    office, P._office_com_to_pdf = P._office_com_to_pdf, no_office
    P.run_subprocess, P.ensure_libreoffice = stand_in, lambda report: "soffice"
    try:
        s, _o, _g, took = run("office_to_pdf", [src], WORK / "lo", at=[
            (3.0, lambda c: (seen.extend(places[0].iterdir()), c.cancel()))])
    finally:
        P.run_subprocess, P.ensure_libreoffice = real
        P._office_com_to_pdf = office
    check("Cancel ends LibreOffice", s.get("cancelled") and took < 6, f"{took:.1f} s")
    check("...and removes the temporary files it left",
          [p.name for p in seen] == ["lu123.tmp"] and not seen[0].exists()
          and not list(TMP.glob("**/lu*.tmp")) and not list(TMP.glob("mico360_lo_*")),
          [p.name for p in TMP.iterdir()])


def ending_our_own_office() -> None:
    """Cancel can end the private Office program the app started, and only that."""
    import subprocess
    if not sys.platform.startswith("win"):
        return

    class App:
        UserControl = False
    real = P._OfficeProcess.__init__

    def fake(self, pid):                      # a process of ours stands in for Excel
        import ctypes
        from ctypes import wintypes
        self._k32 = ctypes.WinDLL("kernel32")
        self._k32.OpenProcess.restype = wintypes.HANDLE
        self._handle = wintypes.HANDLE(self._k32.OpenProcess(0x100001, False, pid))
    P._OfficeProcess.__init__ = fake
    batch = threading.Event()
    util.begin_reservations(util.OutputGuard(), owner=batch)
    sleeper = [sys.executable, "-c", "import time; time.sleep(60)"]
    ours, users = subprocess.Popen(sleeper), subprocess.Popen(sleeper)
    try:
        with P._endable(App(), lambda: ours.pid):
            check("while Office works, Cancel can reach it",
                  util.terminate_child_processes(batch) == 1)
        check("...and ends it at once", ours.wait(5) is not None)
        app = App()
        app.UserControl = True
        with P._endable(app, lambda: users.pid):
            util.terminate_child_processes(batch)
        time.sleep(0.3)
        check("an Office the user opened is never ended", users.poll() is None)
        stays = subprocess.Popen(sleeper)
        P._OfficeProcess(stays.pid).see_off(1)
        check("one that ignores Quit is ended after a while", stays.wait(5) is not None)
    finally:
        P._OfficeProcess.__init__ = real
        util.end_reservations()
        users.kill()


def csv_longer_than_a_sheet() -> None:
    src, rows = WORK / "rows.csv", P._SHEET_ROWS
    real, P._office_to_pdf = P._office_to_pdf, lambda *a: []     # LibreOffice takes minutes
    try:
        for n, warned in ((rows, False), (rows + 5, True)):
            src.write_bytes(b"1\n" * n)
            r = _Report()
            P.excel_to_pdf(src, WORK, {}, r)
            check(f"a CSV of {n:,} rows: warned about lost rows is {warned}",
                  any(f"{n:,} rows" in w for w in r.warnings) == warned, r.warnings)
        src.write_bytes(b'"a\nb"\n' * (rows // 2 + 5))           # two lines, one row
        check("line breaks inside a cell aren't rows", P._csv_rows(src) == rows // 2 + 5)
        src.write_text("a,b\n1," + "x" * 200_000 + "\n", encoding="utf-8")
        md = P.to_markdown(src, WORK / "cell", {}, _Report())[0]
        check("a cell of 200,000 characters is no problem", md.stat().st_size > 200_000)
    finally:
        P._office_to_pdf = real


def many_small_objects() -> None:
    src = many_objects_pdf(WORK / "objects.pdf", 12_000)
    t0 = time.perf_counter()
    out = P.pdf_compress(src, WORK / "objects", {"level": "lossless"}, _Report())[0]
    took = time.perf_counter() - t0
    with fitz.open(str(out)) as d:
        pages = d.page_count
    check("12,000 different objects don't take a minute", took < 15 and pages == 40,
          f"{took:.1f}s")
    src = many_objects_pdf(WORK / "alike.pdf", 12_000, different=False)
    d = fitz.open(str(src))
    t0 = time.perf_counter()
    P._save_pdf(d, WORK / "alike_out.pdf", garbage=4, deflate=True)
    took = time.perf_counter() - t0
    d.close()
    with fitz.open(str(WORK / "alike_out.pdf")) as d:
        left = d.xref_length()
        same = d[39].get_pixmap(dpi=40).samples
    with fitz.open(str(src)) as d:
        same = same == d[39].get_pixmap(dpi=40).samples
    check("duplicates are still removed when there are many", left < 200 and same and took < 15,
          f"{left} objects left, {took:.1f}s")
    src = many_objects_pdf(WORK / "notes.pdf", 12_000, different=False, notes=True)
    t0 = time.perf_counter()
    out = P.pdf_compress(src, WORK / "notes", {"level": "lossless"}, _Report())[0]
    took = time.perf_counter() - t0
    with fitz.open(str(out)) as d:
        left = d.xref_length()
    check("...also those that are only alike once cleaned", left < 200 and took < 15,
          f"{left} objects left, {took:.1f}s")


def big_preview() -> None:
    from mico360.core.preview import render
    os.environ["MICO360_ISOLATE"] = "auto"
    a = small_pdf(WORK / "shown.pdf")
    here, there = render(a, (200, 200)), isolate.preview(a, (200, 200))
    check("the helper draws the same preview", there is not None and here == there)
    bad = WORK / "bad.pdf"
    bad.write_bytes(b"%PDF-1.7\nnot really")
    check("no preview of a damaged file, and no error", isolate.preview(bad, (200, 200)) is None)
    t0 = time.perf_counter()
    check("a preview is given up after its time limit",
          isolate.preview(a, (200, 200), timeout=0.01) is None
          and time.perf_counter() - t0 < 5)
    check("previews leave nothing behind", not leftovers(), leftovers())


def main() -> int:
    only = sys.argv[1:]
    try:
        for fn in (helper_gives_the_same_result,
                   window_stays_live_and_cancel_is_immediate, closing_the_window,
                   a_helper_that_dies,
                   which_files_are_big, big_attachment, incompressible_image,
                   pages_one_at_a_time, image_comparison, picture_too_big_to_trace, plain_words, tables_row_by_row,
                   very_large_pages_in_ocr, many_small_objects,
                   csv_longer_than_a_sheet, long_office_conversions,
                   folder_still_in_use, cancelled_libreoffice_leaves_nothing,
                   ending_our_own_office, big_preview):
            if only and fn.__name__ not in only:
                continue
            print(f"--- {fn.__name__}")
            t0 = time.perf_counter()
            fn()
            print(f"    ({time.perf_counter() - t0:.1f}s)")
    finally:
        os.environ.pop("MICO360_ISOLATE", None)
        shutil.rmtree(WORK, ignore_errors=True)
    print(f"\n{len(failures)} failed" + (": " + ", ".join(failures) if failures else ""))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
