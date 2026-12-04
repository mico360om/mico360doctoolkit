"""Audit group 2: output safety, cancel and partial-result handling.

* No output ever lands on an input of the batch, even with "Overwrite
  same-named files" on (Merge with an input called merged.pdf, Metadata on
  X.pdf + X_metadata.pdf) — a numbered name is used instead. Two same-named
  inputs from different folders don't overwrite each other's result.
* Cancelling one batch stops only that batch's helper processes; closing the
  window (kill-all) still stops every one.
* Split "every N pages" and "ranges" stop when cancelled, and leave nothing.
* A failed or cancelled file leaves no partial output, and with Overwrite on
  the previous file of that name survives (it is replaced only on success).
* A unit with some empty outputs fails (and its files are removed).
* Edit File Properties: nothing applied -> the file fails with the reason and
  no copy is left; part applied -> "done with warnings" in the results.
* PyMuPDF thread safety: the GIL check.

Run:  python tests/audit_g2_test.py   (or via tests/run_suite.py)
"""
from __future__ import annotations

import dataclasses
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

if not os.environ.get("MICO360_SETTINGS_FILE"):
    os.environ["MICO360_SETTINGS_FILE"] = os.path.join(
        tempfile.mkdtemp(prefix="mico360_g2_"), "DocToolkit.ini")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

failures: list[str] = []
IS_WIN = sys.platform == "win32"
TMP = Path(tempfile.mkdtemp(prefix="mico360_g2_work_"))


def check(name, ok, detail=""):
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f": {detail}" if detail else ""))
    if not ok:
        failures.append(name)


def fresh(name: str) -> Path:
    d = TMP / name
    d.mkdir(parents=True)
    return d


def make_pdf(path: Path, pages: int, tag: str) -> Path:
    import fitz
    doc = fitz.open()
    for i in range(pages):
        doc.new_page().insert_text((72, 72), f"{tag} page {i + 1}")
    doc.save(str(path))
    doc.close()
    return path


def pdf_text(path: Path) -> str:
    import fitz
    with fitz.open(str(path)) as d:
        return " ".join(pg.get_text().strip() for pg in d)


def names(d: Path) -> list[str]:
    return sorted(p.name for p in d.iterdir())


def backups_under(d: Path) -> list[Path]:
    return [p for p in d.rglob("*") if p.name.endswith(".mico-bak")]


def run_batch(tool, inputs, out_dir, options, same_as_source=False,
              cancel_on_log=None, max_workers=1, timeout_s=90):
    """Run through the real BatchController, spinning a Qt event loop.
    *cancel_on_log*: press Cancel (from the worker, so deterministically) as
    soon as the tool logs a line starting with this text."""
    from PySide6.QtCore import QEventLoop, QTimer
    from mico360.core.engine import BatchController
    c = BatchController(max_workers=max_workers)
    res, units, logs = {}, [], []
    loop = QEventLoop()
    if cancel_on_log:
        real = tool.runner

        def runner(item, out_dir, opt, report):
            def rep(msg):
                report(msg)
                if str(msg).startswith(cancel_on_log):
                    c.cancel()
            for attr in ("progress", "cancelled", "warn"):
                setattr(rep, attr, getattr(report, attr))
            return real(item, out_dir, opt, rep)
        tool = dataclasses.replace(tool, runner=runner)
    c.log.connect(lambda label, msg: logs.append(msg))
    c.unit_finished.connect(units.append)
    c.finished.connect(lambda s: (res.update(s), loop.quit()))
    QTimer.singleShot(timeout_s * 1000, loop.quit)
    c.start(tool, inputs, out_dir, options, same_as_source)
    if not res:
        loop.exec()
    c.wait_done(5000)
    return res, units, logs


def fake_tool(base_id: str, runner, new_id: str):
    from mico360.core.tools import TOOLS_BY_ID
    return dataclasses.replace(TOOLS_BY_ID[base_id], id=new_id, runner=runner)


# ---------------------------------------------------------------- finding 3
def test_outputs_never_replace_inputs():
    from mico360.core.tools import TOOLS_BY_ID

    d = fresh("merge")
    a, b = make_pdf(d / "a.pdf", 1, "A"), make_pdf(d / "b.pdf", 1, "B")
    m = make_pdf(d / "merged.pdf", 2, "ORIGINALMERGED")
    res, _u, _l = run_batch(TOOLS_BY_ID["pdf_merge"], [a, b, m], d / "unused",
                            {"overwrite": True}, same_as_source=True)
    outs = res.get("outputs") or []
    check("merge (Overwrite on) beside originals: input merged.pdf untouched",
          "ORIGINALMERGED" in pdf_text(m) and "A page" not in pdf_text(m),
          pdf_text(m)[:60])
    check("merge: result gets a numbered name instead",
          res.get("ok") == 1 and [p.name for p in outs] == ["merged (1).pdf"],
          str([p.name for p in outs]))

    d = fresh("meta")
    x = make_pdf(d / "X.pdf", 1, "XSOURCE")
    xm = make_pdf(d / "X_metadata.pdf", 1, "ORIGINALXMETA")
    res, _u, _l = run_batch(TOOLS_BY_ID["pdf_metadata"], [x, xm], d,
                            {"overwrite": True, "title": "T"})
    outs = sorted(p.name for p in res.get("outputs") or [])
    check("metadata (Overwrite on, output = input folder): input X_metadata.pdf "
          "untouched", "ORIGINALXMETA" in pdf_text(xm), pdf_text(xm)[:60])
    check("metadata: both units ok with distinct, non-input names",
          res.get("ok") == 2 and outs == ["X_metadata (1).pdf",
                                          "X_metadata_metadata.pdf"], str(outs))
    check("metadata: 2nd unit read the real input",
          "ORIGINALXMETA" in pdf_text(d / "X_metadata_metadata.pdf"))

    # Two same-named inputs from different folders into one output folder.
    d = fresh("twins")
    (d / "one").mkdir()
    (d / "two").mkdir()
    s1 = make_pdf(d / "one" / "doc.pdf", 1, "FIRST")
    s2 = make_pdf(d / "two" / "doc.pdf", 1, "SECOND")
    out = d / "out"
    out.mkdir()
    old = make_pdf(out / "doc_metadata.pdf", 1, "OLDRESULT")
    res, _u, _l = run_batch(TOOLS_BY_ID["pdf_metadata"], [s1, s2], out,
                            {"overwrite": True, "title": "T"}, max_workers=2)
    texts = sorted(pdf_text(p) for p in res.get("outputs") or [])
    check("twins: both results kept (second didn't overwrite the first)",
          res.get("ok") == 2 and len(texts) == 2 and "FIRST" in texts[0]
          and "SECOND" in texts[1], str(names(out)))
    check("twins: Overwrite still replaces an older, non-input file",
          "OLDRESULT" not in pdf_text(old) and names(out) == ["doc_metadata (1).pdf",
                                                              "doc_metadata.pdf"],
          str(names(out)))
    check("twins: no backup left behind on success", not backups_under(d))

    # Normal naming is unchanged.
    d = fresh("normal")
    s = make_pdf(d / "r.pdf", 1, "R")
    res, _u, _l = run_batch(TOOLS_BY_ID["pdf_metadata"], [s], d / "o",
                            {"overwrite": False, "title": "T"})
    check("normal naming unchanged", [p.name for p in res.get("outputs") or []]
          == ["r_metadata.pdf"])

    # Images -> PDF named like an input PDF can't happen, but a merge whose
    # chosen output name is an input elsewhere in the batch: covered above.
    # Util level: a guarded unit never gets an input path back.
    from mico360.core import util
    util.begin_reservations(util.OutputGuard([m]))
    try:
        got = util.unique_path(m, overwrite=True)
        check("util: unique_path(overwrite) never returns a batch input",
              got != m and got.name == "merged (2).pdf", got.name)
    finally:
        util.rollback_reservations()
        util.end_reservations()


# --------------------------------------------------------------- finding 12
def test_cancel_kills_only_own_helpers():
    from mico360.core import util
    from mico360.core.engine import BatchController
    a, b = BatchController(), BatchController()
    res = {}

    def helper(name, owner):
        t0 = time.monotonic()
        cp = util.run_subprocess([sys.executable, "-c", "import time; time.sleep(8)"],
                                 timeout=30, owner=owner)
        res[name] = (cp.returncode, time.monotonic() - t0)

    ta = threading.Thread(target=helper, args=("A", a._cancel))
    tb = threading.Thread(target=helper, args=("B", b._cancel))
    ta.start(); tb.start()
    deadline = time.monotonic() + 10
    while len(util._children) < 2 and time.monotonic() < deadline:
        time.sleep(0.05)
    a.cancel()
    ta.join(15)
    check("cancel A: A's helper stopped at once",
          "A" in res and res["A"][0] != 0 and res["A"][1] < 5, str(res.get("A")))
    check("cancel A: B's helper still running", tb.is_alive() and "B" not in res)
    n = util.terminate_child_processes()       # window close: kill everything
    tb.join(15)
    check("kill-all (window close) stops the rest", n == 1 and res["B"][0] != 0,
          f"n={n} {res.get('B')}")

    # Launched after the batch was cancelled -> killed straight away.
    ev = threading.Event()
    ev.set()
    t0 = time.monotonic()
    cp = util.run_subprocess([sys.executable, "-c", "import time; time.sleep(8)"],
                             owner=ev)
    check("helper started after cancel is stopped at once",
          cp.returncode != 0 and time.monotonic() - t0 < 5)


# --------------------------------------------------------------- finding 13
def test_split_cancel():
    from mico360.core import processors as P
    from mico360.core.tools import TOOLS_BY_ID
    for mode, extra in (("every_n", {"every_n": 1}), ("ranges", {"ranges": "1,2,3"})):
        d = fresh(f"split_{mode}")
        src = make_pdf(d / "doc.pdf", 3, "S")
        flag = threading.Event()

        def report(msg, _f=flag):
            if msg.startswith("Wrote"):
                _f.set()
        report.cancelled = flag.is_set
        raised = False
        try:
            P.pdf_split(src, d / "out", {"mode": mode, **extra}, report)
        except P.ProcessError as exc:
            raised = "Cancelled" in str(exc)
        check(f"split {mode}: stops when cancelled", raised)

    for mode, extra in (("every_n", {"every_n": 1}), ("ranges", {"ranges": "1-400"}),
                        ("each", {})):
        if mode == "ranges":
            extra = {"ranges": ", ".join(str(i) for i in range(1, 201))}
        d = fresh(f"split_engine_{mode}")
        src = make_pdf(d / "big.pdf", 200, "B")
        res, units, _l = run_batch(TOOLS_BY_ID["pdf_split"], [src], d / "out",
                                   {"mode": mode, "overwrite": True, **extra},
                                   cancel_on_log="Wrote")
        left = list((d / "out").rglob("*")) if (d / "out").exists() else []
        check(f"split {mode} via engine: cancelled -> skipped, nothing left",
              res.get("skipped") == 1 and res.get("ok") == 0 and not left,
              f"ok={res.get('ok')} skipped={res.get('skipped')} left={len(left)}")


# --------------------------------------------------------------- finding 15
def test_failed_unit_leaves_nothing():
    from mico360.core.util import ProcessError, build_output_path

    def partial(src, out_dir, opt, report):
        out = build_output_path(src, out_dir, ".pdf", name_suffix="_compressed",
                                overwrite=opt.get("overwrite", False))
        with open(out, "wb") as fh:
            fh.write(b"%PDF-1.7\n% truncated\n")
        raise ProcessError("Ghostscript failed: simulated")

    def crash(src, out_dir, opt, report):
        out = build_output_path(src, out_dir, ".pdf", name_suffix="_compressed",
                                overwrite=opt.get("overwrite", False))
        out.write_bytes(b"%PDF-1.7\n% half\n")
        raise ValueError("boom")

    def good(src, out_dir, opt, report):
        out = build_output_path(src, out_dir, ".pdf", name_suffix="_compressed",
                                overwrite=opt.get("overwrite", False))
        make_pdf(out, 1, "NEWRESULT")
        return [out]

    for kind, runner in (("ProcessError", partial), ("unexpected error", crash)):
        tool = fake_tool("pdf_compress", runner, "g2_fail")
        for ow in (False, True):
            d = fresh(f"partial_{kind[:5]}_{ow}")
            src = make_pdf(d / "in.pdf", 1, "IN")
            out = d / "out"
            out.mkdir()
            prev = make_pdf(out / "in_compressed.pdf", 1, "PREVIOUSGOOD")
            res, _u, _l = run_batch(tool, [src], out, {"overwrite": ow})
            check(f"{kind}, overwrite={ow}: unit failed, no partial file, previous "
                  "result intact, no backup",
                  res.get("failed") == 1 and names(out) == ["in_compressed.pdf"]
                  and "PREVIOUSGOOD" in pdf_text(prev) and not backups_under(d),
                  str(names(out)))

    d = fresh("overwrite_ok")
    src = make_pdf(d / "in.pdf", 1, "IN")
    out = d / "out"
    out.mkdir()
    prev = make_pdf(out / "in_compressed.pdf", 1, "PREVIOUSGOOD")
    res, _u, _l = run_batch(fake_tool("pdf_compress", good, "g2_good"), [src], out,
                            {"overwrite": True})
    check("success with overwrite: replaced in place, no backup left",
          res.get("ok") == 1 and names(out) == ["in_compressed.pdf"]
          and "NEWRESULT" in pdf_text(prev), str(names(out)))

    # Unfilled overwrite target on "success": the original comes back.
    def no_write(src, out_dir, opt, report):
        build_output_path(src, out_dir, ".pdf", name_suffix="_compressed",
                          overwrite=True)
        return []
    d = fresh("unfilled")
    src = make_pdf(d / "in.pdf", 1, "IN")
    out = d / "out"
    out.mkdir()
    prev = make_pdf(out / "in_compressed.pdf", 1, "PREVIOUSGOOD")
    run_batch(fake_tool("pdf_compress", no_write, "g2_nowrite"), [src], out,
              {"overwrite": True})
    check("an overwrite target the tool never wrote gets its file back",
          "PREVIOUSGOOD" in pdf_text(prev) and not backups_under(d), str(names(out)))

    # Real processor, cancelled with Overwrite on: nothing left, old file kept.
    d = fresh("pdf2img_cancel")
    src = make_pdf(d / "big.pdf", 6, "B")
    out = d / "out"
    (out / "big").mkdir(parents=True)
    keep = out / "big" / "big_page1.png"               # an older result
    keep.write_bytes(b"KEEP")
    from mico360.core import processors as P
    res, _u, _l = run_batch(fake_tool("pdf_compress", P.pdf_to_image, "g2_p2i"),
                            [src], out,
                            {"overwrite": True, "format": "png", "dpi": 72},
                            cancel_on_log="Page 2/")
    check("pdf→image cancelled (Overwrite on): new subfolder removed, older "
          "files untouched", res.get("skipped") == 1 and names(out) == ["big"]
          and names(out / "big") == ["big_page1.png"] and keep.read_bytes() == b"KEEP",
          f"{res.get('skipped')} {names(out)}")


# --------------------------------------------------------------- finding 16
def test_mixed_empty_outputs_fail():
    from mico360.core.util import build_output_path

    def mixed(src, out_dir, opt, report):
        a = build_output_path(src, out_dir, ".pdf", name_suffix="_p1")
        b = build_output_path(src, out_dir, ".pdf", name_suffix="_p2")  # never filled
        make_pdf(a, 1, "P1")
        return [a, b]
    d = fresh("mixed")
    src = make_pdf(d / "in.pdf", 1, "IN")
    res, units, _l = run_batch(fake_tool("pdf_compress", mixed, "g2_mixed"), [src],
                               d / "out", {})
    left = names(d / "out") if (d / "out").exists() else []
    check("mixed empty/valid outputs: unit fails and its files are removed",
          res.get("failed") == 1 and "empty" in units[0].message and not left,
          f"{units[0].message!r} left={left}")


# --------------------------------------------------------------- finding 29
def test_file_properties():
    from mico360.core import processors as P
    from mico360.core.tools import TOOLS_BY_ID
    d = fresh("props")
    src = d / "data.bin"
    src.write_bytes(b"payload " * 100)
    out = d / "out"

    msgs = []
    raised = None
    try:
        P.set_file_properties(src, out, {"date_modified": "not-a-date"}, msgs.append)
    except P.ProcessError as exc:
        raised = str(exc)
    check("invalid date: fails before copying (no stray copy)",
          raised and not (out.exists() and any(out.iterdir())),
          str(names(out) if out.exists() else []))

    if IS_WIN:
        raised = None
        try:
            P.set_file_properties(src, out, {"owner": "NoSuchAccount_zzz"},
                                  msgs.append)
        except P.ProcessError as exc:
            raised = str(exc)
        check("owner only, can't be set: the file fails with the reason",
              raised and "owner" in raised.lower()
              and "administrator" in raised.lower(), str(raised))
        check("owner only, can't be set: no copy left",
              not (out.exists() and any(out.iterdir())))

        # Through the engine: part applied -> ok with a warning.
        res, units, _l = run_batch(TOOLS_BY_ID["file_properties"], [src], out,
                                   {"date_modified": "2024-01-02 03:04:05",
                                    "owner": "NoSuchAccount_zzz"})
        u = units[0]
        check("part applied: unit ok with a warning",
              u.ok and u.warnings and "owner" in u.warnings[0].lower(),
              f"ok={u.ok} warnings={u.warnings}")
        check("summary counts the warned unit", res.get("warned") == 1
              and res.get("warnings"), str(res.get("warned")))
        res, units, _l = run_batch(TOOLS_BY_ID["file_properties"], [src], out / "x",
                                   {"owner": "NoSuchAccount_zzz"})
        check("engine: nothing applied -> failed, no copy",
              res.get("failed") == 1 and not any((out / "x").rglob("*")),
              units[0].message)

    # Results list shows the warning.
    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    from mico360.core.engine import UnitResult
    from mico360.ui.tool_page import ToolPage
    page = ToolPage(TOOLS_BY_ID["file_properties"])
    page.add_paths([str(src)])
    page._run_items = list(page.items)
    page._on_unit_finished(UnitResult(src.name, True, [out / "data.bin"],
                                      sources=[src], index=0,
                                      warnings=["Couldn't set the owner."]))
    it = page.items[0]
    check("row: done, with the warning shown", it.state == "done" and "⚠" in it.msg
          and "owner" in it.msg, it.msg)
    page._on_finished({"total": 1, "ok": 1, "failed": 0, "skipped": 0,
                       "elapsed": 0.1, "outputs": [], "errors": [],
                       "warned": 1, "warnings": [(src.name, "x")],
                       "cancelled": False})
    check("chip: Done with warnings", page.header_chip.text() == "Done with warnings"
          and page.header_chip.property("chipState") == "ok",
          page.header_chip.text())
    check("status line mentions warnings", "with warnings" in page.status_lbl.text(),
          page.status_lbl.text())


# --------------------------------------------------------------- finding 38
def test_gil():
    from mico360.core import engine, util
    probe = getattr(sys, "_is_gil_enabled", lambda: True)()
    check("gil_enabled() matches the interpreter", util.gil_enabled() == bool(probe))
    from mico360.core.engine import BatchController
    if not util.gil_enabled():
        bc = BatchController(max_workers=4)
        check("no-GIL build: batches run one file at a time",
              bc.pool.maxThreadCount() == 1)
    else:
        bc = BatchController(max_workers=3)
        check("GIL build: worker count unchanged", bc.pool.maxThreadCount() == 3)
    _ = engine


def main() -> int:
    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    for t in (test_outputs_never_replace_inputs, test_cancel_kills_only_own_helpers,
              test_split_cancel, test_failed_unit_leaves_nothing,
              test_mixed_empty_outputs_fail, test_file_properties, test_gil):
        try:
            t()
        except Exception as exc:  # noqa: BLE001
            import traceback
            traceback.print_exc()
            check(f"{t.__name__} raised", False, repr(exc))
    import shutil
    shutil.rmtree(TMP, ignore_errors=True)
    print()
    if failures:
        print(f"{len(failures)} check(s) FAILED: {', '.join(failures)}")
        return 1
    print("All audit-g2 checks passed.")
    return 0


if __name__ == "__main__":
    _rc = main()
    sys.stdout.flush(); sys.stderr.flush()
    os._exit(_rc if isinstance(_rc, int) else 0)
