"""Regression checks for the stability audit of December 2026.

* Cancel during an Office → PDF conversion stops it: killing LibreOffice used
  to read as "LibreOffice failed", so the unit went on to convert the whole
  file again with Microsoft Word (and reported it done).
* A unit that ends with a BaseException (a library calling sys.exit()) still
  reports: the batch used to hang on "Working…" and skip the rest of the queue.
* A failed LibreOffice conversion to a temporary file leaves no temp folder.
* Image → SVG fails on a damaged image instead of embedding the broken bytes.

Run:  python tests/stability_audit_test.py
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

from PySide6.QtCore import QEventLoop, QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from mico360.core import processors  # noqa: E402
from mico360.core.engine import BatchController  # noqa: E402
from mico360.core.tools import PER_FILE, TOOLS_BY_ID, Tool  # noqa: E402
from mico360.core.util import ProcessError  # noqa: E402

failures: list[str] = []


def check(name, ok, detail=""):
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f": {detail}" if detail else ""))
    if not ok:
        failures.append(name)


def run_batch(tool, inputs, out_dir, options=None):
    c = BatchController(max_workers=1)
    loop = QEventLoop()
    box = {}
    c.finished.connect(lambda s: (box.update(s=s), loop.quit()))
    QTimer.singleShot(30_000, loop.quit)
    c.start(tool, list(inputs), out_dir, dict(options or {}))
    loop.exec()
    return box.get("s")


class _Report:
    """A report whose Cancel is pressed while the first engine runs."""

    def __init__(self):
        self.cancel = False
        self.lines = []

    def __call__(self, msg):
        self.lines.append(msg)

    def cancelled(self):
        return self.cancel

    def progress(self, *_):
        pass

    def warn(self, msg):
        self.lines.append("warn: " + msg)


def main() -> int:
    QApplication.instance() or QApplication(sys.argv)
    td = Path(tempfile.mkdtemp(prefix="mico360_stab_"))
    saved = {n: getattr(processors, n) for n in (
        "ensure_libreoffice", "_word_to_pdf_libreoffice", "_word_to_pdf_msword",
        "_word_to_pdf_python", "_lo_convert_to_pdf", "_office_com_to_pdf", "run_subprocess")}
    try:
        # ---- Cancel during Office → PDF ----------------------------------------
        calls = []
        rep = _Report()

        def lo_killed(*a, **k):
            calls.append("libreoffice")
            rep.cancel = True                       # Cancel pressed meanwhile …
            raise RuntimeError("no output")          # … which kills LibreOffice

        processors.ensure_libreoffice = lambda report=None: "soffice.exe"
        processors._word_to_pdf_libreoffice = lo_killed
        processors._lo_convert_to_pdf = lo_killed
        processors._word_to_pdf_msword = lambda *a, **k: calls.append("word") or True
        processors._word_to_pdf_python = lambda *a, **k: calls.append("builtin")
        processors._office_com_to_pdf = lambda *a, **k: calls.append("office") or True
        for name, ext in (("Word", ".docx"), ("Excel", ".xlsx"), ("PowerPoint", ".pptx")):
            calls.clear()
            rep.cancel = False
            src = td / f"in{ext}"
            src.write_bytes(b"PK\x03\x04 not really")
            try:
                processors.office_to_pdf(src, td / "out", {"overwrite": True}, rep)
                raised = None
            except ProcessError as exc:
                raised = str(exc)
            check(f"Cancel during LibreOffice stops a {name} file (no other engine runs)",
                  raised == "Cancelled" and calls == ["libreoffice"], f"{raised} {calls}")

        # Not cancelled: the fallback chain still works as before.
        calls.clear()

        def lo_fails(*a, **k):
            calls.append("libreoffice")
            raise RuntimeError("no output")
        processors._word_to_pdf_libreoffice = lo_fails
        rep = _Report()
        src = td / "plain.docx"
        src.write_bytes(b"PK\x03\x04 not really")
        try:
            processors.word_to_pdf(src, td / "out", {"overwrite": True}, rep)
            ok = True
        except Exception as exc:                     # noqa: BLE001
            ok = str(exc)
        check("without Cancel, a LibreOffice failure still falls back to Word",
              ok is True and calls == ["libreoffice", "word"], f"{ok} {calls}")

        # ---- a failed conversion to a temporary file leaves no folder -----------
        tmp = Path(tempfile.gettempdir())

        def md_dirs():
            return {p.name for p in tmp.iterdir() if p.name.startswith("mico360_md_")}
        before = md_dirs()
        processors.run_subprocess = lambda *a, **k: subprocess.CompletedProcess(a, 1, "", "boom")
        try:
            processors._lo_convert_to("soffice.exe", td / "x.doc", "docx")
            raised = False
        except RuntimeError:
            raised = True
        check("a failed LibreOffice conversion leaves no mico360_md_ temp folder",
              raised and md_dirs() == before, str(sorted(md_dirs() - before)))
    finally:
        for n, f in saved.items():
            setattr(processors, n, f)

    # ---- BaseException in a unit ------------------------------------------------
    def runner(item, out_dir, opt, report):
        if item.name == "b.pdf":
            raise SystemExit(3)
        return []
    tool = Tool(id="t", name="t", icon="", tagline="", mode=PER_FILE, accept={".pdf"},
                runner=runner)
    srcs = []
    for n in ("a.pdf", "b.pdf", "c.pdf"):
        p = td / n
        p.write_bytes(b"%PDF-1.4\n%%EOF\n")
        srcs.append(p)
    s = run_batch(tool, srcs, td / "o")
    check("a unit ending in SystemExit fails that file and the batch finishes",
          bool(s) and s["total"] == 3 and s["ok"] == 2 and s["failed"] == 1,
          str(s and {k: s[k] for k in ("total", "ok", "failed")}))

    # ---- Image → SVG on a damaged image ------------------------------------------
    from PIL import Image
    good = td / "good.png"
    Image.new("RGB", (64, 64), (0, 128, 255)).save(good)
    bad = td / "bad.png"
    bad.write_bytes(good.read_bytes()[:120])
    for mode in ("trace", "embed"):
        out = td / f"svg_{mode}"
        s = run_batch(TOOLS_BY_ID["image_to_svg"], [bad], out, {"mode": mode})
        left = sorted(p.name for p in out.iterdir()) if out.exists() else []
        check(f"Image → SVG ({mode}) fails on a truncated PNG and leaves no file",
              bool(s) and s["failed"] == 1 and not left and "damaged" in s["errors"][0][1],
              f"{s and s['errors']} {left}")
        s = run_batch(TOOLS_BY_ID["image_to_svg"], [good], out, {"mode": mode})
        check(f"…and still converts a good PNG ({mode})", bool(s) and s["ok"] == 1,
              str(s and s["errors"]))

    import shutil
    shutil.rmtree(td, ignore_errors=True)
    print()
    if failures:
        print(f"{len(failures)} check(s) FAILED: {', '.join(failures)}")
        return 1
    print("All checks passed.")
    return 0


if __name__ == "__main__":
    rc = main()
    sys.stdout.flush()
    os._exit(rc)
