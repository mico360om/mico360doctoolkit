#!/usr/bin/env python
"""Every tool on files of 500 MB and more, as on a PC with 6 GB to spare.

    python tests/huge/run_huge.py                      # all jobs: about 20 minutes
    python tests/huge/run_huge.py scan-* text-to-md    # just these
    python tests/huge/run_huge.py --list
    python tests/huge/run_huge.py --app C:\\other\\checkout   # another version of the app

Run it before a release. It isn't part of run_suite.py: it needs Windows,
``pip install psutil``, 10 GB of disk space for the files (made on the first
run, in --folder) and 8 GB or more of free memory. Jobs run side by side as far as the
free memory allows.

A job passes when
* it ends as expected (most: with a result; some: refused or cancelled),
* the window was never held up for more than 2 s,
* Cancel took no more than 2 s,
* memory stayed under the limit of the job (Windows enforces it),
* the source file is unchanged and nothing was left behind.

Exit code 0 only when every job passed. The figures are in results.json.
"""
from __future__ import annotations

import argparse
import ctypes
import fnmatch
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
MAX_FREEZE = MAX_CANCEL = 2.0                  # seconds
RESERVE = 3.0                                  # GB always left for everything else
JOBS: list[dict] = []


def job(name, tool, inputs, expect="ok", limit=300, cap=6, cancel_after=None, **options):
    """``limit``: seconds until the job counts as stuck. ``cap``: GB of memory."""
    JOBS.append(dict(name=name, tool=tool, options=options, expect=expect, limit=limit,
                     inputs=inputs if isinstance(inputs, list) else [inputs], cap_gb=cap,
                     cancel_after=cancel_after))


PW = dict(operation="protect", password="x1", confirm_password="x1")

# --- 55 colour scans, 547 MB
for name, tool, options in (
        ("lossless", "pdf_compress", dict(level="lossless")),
        ("medium", "pdf_compress", dict(level="medium")),
        ("target", "pdf_compress", dict(level="target", target_kb=20000)),
        ("split", "pdf_split", dict(mode="each")),
        ("organize", "pdf_organize", dict(operation="rotate", angle=90)),
        ("protect", "pdf_protect", PW),
        ("watermark", "pdf_watermark", dict(text="DRAFT")),
        ("numbers", "pdf_page_numbers", {}),
        ("metadata", "pdf_metadata", dict(title="Big")),
        ("to-image", "pdf_convert", dict(target="image")),
        ("to-pptx", "pdf_convert", dict(target="pptx")),
        ("to-word", "pdf_convert", dict(target="word")),
        ("to-excel", "pdf_convert", dict(target="excel")),
        ("to-md", "to_markdown", {}),
        ("props", "file_properties", dict(date_created="2026-01-02 10:00"))):
    job("scan-" + name, tool, "scan.pdf", **options)
job("scan-merge", "pdf_merge", ["scan.pdf", "text.pdf"])
# --- one 530 MB picture in a PDF
job("oneimg-lossless", "pdf_compress", "oneimg.pdf", level="lossless")
job("oneimg-medium", "pdf_compress", "oneimg.pdf", level="medium")
job("oneimg-rotate", "pdf_organize", "oneimg.pdf", operation="rotate", angle=90)
job("oneimg-protect", "pdf_protect", "oneimg.pdf", **PW)
job("oneimg-to-image", "pdf_convert", "oneimg.pdf", target="image")
job("oneimg-metadata", "pdf_metadata", "oneimg.pdf", title="Big")
# --- 13,533 pages of text and thin lines
job("text-lossless", "pdf_compress", "text.pdf", level="lossless")
job("text-split", "pdf_split", "text.pdf", mode="every_n", every_n=500)
job("text-watermark", "pdf_watermark", "text.pdf", text="DRAFT")
job("text-to-md", "to_markdown", "text.pdf", limit=1500)
job("text-to-excel", "pdf_convert", "text.pdf", "cancelled", target="excel", cancel_after=100)
job("text-to-word", "pdf_convert", "text.pdf", "cancelled", target="word", cancel_after=100)
job("text-cancel", "pdf_compress", "text.pdf", "cancelled", level="lossless", cancel_after=3)
# --- 600,000 small objects
job("objects-lossless", "pdf_compress", "objects.pdf", level="lossless")
job("objects-rotate", "pdf_organize", "objects.pdf", operation="rotate", angle=90)
job("objects-metadata", "pdf_metadata", "objects.pdf", title="Big")
job("objects-cancel", "pdf_compress", "objects.pdf", "cancelled", level="lossless",
    cancel_after=5)
# --- a 535 MB attachment
job("attach-split", "pdf_split", "attach.pdf", mode="each")
job("attach-lossless", "pdf_compress", "attach.pdf", level="lossless")
job("attach-protect", "pdf_protect", "attach.pdf", **PW)
# --- A0 drawings at 300 dpi
job("a0-ocr", "pdf_ocr", "a0.pdf", quality="balanced")
job("a0-medium", "pdf_compress", "a0.pdf", level="medium")
job("a0-to-image", "pdf_convert", "a0.pdf", limit=900, target="image", dpi=300)
# --- images: 177 megapixels, 207 megapixels (over the limit), 60 and 250 pages
for file, to in (("rgb.tif", "png"), ("rgb.bmp", "png"), ("rgb.png", "jpg"), ("rgb.jpg", "png"),
                 ("over.tif", "png"), ("pages.tif", "tiff"), ("many.tif", "tiff")):
    what = "refused" if file == "over.tif" else "ok"
    stem = file.replace(".", "-")
    job(stem + "-lossless", "image_compress", file, what, limit=900, level="lossless")
    if file != "many.tif":
        job(stem + "-medium", "image_compress", file, what, limit=900, level="medium",
            format="webp" if file == "pages.tif" else "keep")
    job(stem + "-resize", "image_resize", file, what, mode="percent", percent=50)
    job(stem + "-convert", "image_convert", file, what, format=to)
    job(stem + "-watermark", "image_watermark", file, what, limit=600, text="DRAFT")
    job(stem + "-topdf", "image_to_pdf", file, what, limit=900)
job("many-webp", "image_compress", "many.tif", "cancelled", level="medium", format="webp",
    cancel_after=60)
job("rgb-target", "image_compress", "rgb.jpg", level="target", target_kb=5000)
job("rgb-svg-trace", "image_to_svg", "rgb.png", mode="trace")
job("rgb-svg-embed", "image_to_svg", "rgb.png", mode="embed")
job("rgb-heic", "image_convert", "rgb.png", "refused", format="heic")
job("pages-ocr", "pdf_ocr", "pages.tif", "cancelled", quality="balanced", cancel_after=60)
# --- spreadsheets, Word, PowerPoint
job("csv-md", "to_markdown", "big.csv")
job("xlsx-md", "to_markdown", "big.xlsx", limit=600)
job("docx-md", "to_markdown", "big.docx")
job("pptx-md", "to_markdown", "big.pptx")
job("docx-pdf", "office_to_pdf", "big.docx")
job("pptx-pdf", "office_to_pdf", "big.pptx")
job("csv-pdf", "office_to_pdf", "big.csv", limit=1500, cap=16)     # needs 10 GB
job("csv-pdf-cancel", "office_to_pdf", "big.csv", "cancelled", cancel_after=60)
job("xlsx-pdf-cancel", "office_to_pdf", "big.xlsx", "cancelled", cancel_after=60)
# --- SVG: 7.6 million shapes, and 300,000 nested groups
job("svg-paths", "svg_to_image", "paths.svg", "cancelled", cancel_after=60)
job("svg-deep", "svg_to_image", "deep.svg", "refused")
# --- several big files in one batch
BATCH = ["scan.pdf", "text.pdf", "oneimg.pdf", "a0.pdf", "attach.pdf"]
job("batch-protect", "pdf_protect", BATCH, **PW)
job("batch-lossless", "pdf_compress", BATCH, limit=600, level="lossless")
job("batch-images", "image_convert", ["rgb.tif", "rgb.bmp", "rgb.png", "rgb.jpg"], format="png")


def verdict(j: dict, d: dict) -> list[str]:
    """What is wrong with a job's result (nothing: it passed)."""
    bad = []
    ended = "refused" if d["ended"] == "failed" and j["expect"] == "refused" else d["ended"]
    if ended != j["expect"]:
        bad.append(f"ended as '{ended}', not '{j['expect']}'")
    if d.get("freeze", 0) > MAX_FREEZE:
        bad.append(f"the window was held up for {d['freeze']} s")
    if d.get("cancel_took", 0) > MAX_CANCEL:
        bad.append(f"Cancel took {d['cancel_took']} s")
    if d.get("source_unchanged") is False:
        bad.append("THE SOURCE FILE CHANGED")
    if d.get("left_behind"):
        bad.append(f"left behind: {d['left_behind']}")
    if ended == "refused" and any(w in str(d.get("errors")) for w in (
            "Traceback", "Unexpected error", "Error:", "Exception")):
        bad.append("the refusal isn't in plain words")
    return bad


def free_gb() -> float:
    class Info(ctypes.Structure):
        _fields_ = [("cb", ctypes.c_ulong)] + [(n, ctypes.c_size_t) for n in (
            "total", "limit", "peak", "phys", "avail", "cache", "kt", "kp", "kn", "page")] + [
            ("h", ctypes.c_ulong), ("p", ctypes.c_ulong), ("t", ctypes.c_ulong)]
    i = Info()
    i.cb = ctypes.sizeof(Info)
    ctypes.windll.psapi.GetPerformanceInfo(ctypes.byref(i), i.cb)
    return min(i.limit - i.total, i.avail) * i.page / 2 ** 30


def used_gb(pid: int) -> float:
    import psutil
    try:
        q = psutil.Process(pid)
        return sum(x.memory_info().pagefile for x in [q, *q.children(recursive=True)]) / 2 ** 30
    except psutil.Error:
        return 0


def make_missing(files: set[str], folder: Path) -> None:
    todo = sorted(f for f in files if not (folder / f).exists())
    if not todo:
        return
    print(f"Making {len(todo)} file(s) of 500 MB or more in {folder}...", flush=True)
    if shutil.disk_usage(folder).free < (len(todo) * 0.75 + 5) * 1e9:
        raise SystemExit("Not enough disk space there. Choose another --folder.")
    for i in range(0, len(todo), 5):
        running = [subprocess.Popen([sys.executable, str(HERE / "make_files.py"), str(folder), f],
                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
                   for f in todo[i:i + 5]]
        if any([p.wait() for p in running]):
            raise SystemExit("A file couldn't be made; see the message above.")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("jobs", nargs="*", help="names or patterns (default: all)")
    ap.add_argument("--list", action="store_true", help="only list the jobs")
    ap.add_argument("--side-by-side", type=int, default=5, help="jobs at the same time, at most")
    ap.add_argument("--folder", type=Path, help="where the files go",
                    default=Path(tempfile.gettempdir()) / "mico360-huge-files")
    ap.add_argument("--app", type=Path, default=HERE.parent.parent, help="the checkout to test")
    a = ap.parse_args()
    todo = [j for j in JOBS if not a.jobs or any(fnmatch.fnmatch(j["name"], p) for p in a.jobs)]
    if a.list or not todo:
        print("\n".join(j["name"] for j in (todo or JOBS)))
        return 0 if a.list else 2
    if sys.platform != "win32":
        raise SystemExit("These jobs need Windows: that is what limits their memory.")
    import psutil  # noqa: F401  (say so now if it is missing)
    a.folder.mkdir(parents=True, exist_ok=True)
    make_missing({f for j in todo for f in j["inputs"]}, a.folder)

    book = a.folder / "results.json"
    try:
        known = json.loads(book.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        known = {}
    for j in todo:                              # what it is likely to need
        peak = known.get(j["name"], {}).get("peak_mb")
        j["need"] = min(j["cap_gb"], peak / 1024 * 1.4 + 0.5) if peak else j["cap_gb"]
    running, failed, total, t0 = [], [], len(todo), time.time()
    while todo or running:
        for r in list(running):
            p, j, started, work, result = r
            stuck = p.poll() is None and time.time() - started > j["limit"]
            if p.poll() is None and not stuck:
                continue
            if stuck:
                p.kill()                        # its Windows job ends its helpers too
            p.wait()
            running.remove(r)
            d = json.loads(result.read_text(encoding="utf-8")) if result.exists() else {
                "ended": "crashed"}
            if stuck:
                d["ended"] = f"still running after {j['limit']} s"
            bad = verdict(j, d)
            if d["ended"] == "crashed":
                bad.append((work / "errors.txt").read_text(errors="replace")[-400:])
            shown = "refused" if d["ended"] == "failed" and not bad else d["ended"]
            print(f"{'FAIL' if bad else 'PASS'}  {j['name']:<20} {shown:<10} "
                  f"{d.get('seconds', '-'):>6} s  held up {d.get('freeze', '-'):>5} s  "
                  f"peak {d.get('peak_mb', '-'):>5} MB"
                  + (f"  cancelled in {d['cancel_took']} s" if "cancel_took" in d else "")
                  + "".join("\n      " + b for b in bad)
                  + "".join("\n      " + str(m)[:200] for m in
                            (d.get("errors", []) + d.get("warnings", []))[:3]), flush=True)
            if bad:
                failed.append(j["name"])
            if a.app.resolve() == HERE.parent.parent:
                known[j["name"]] = d
                book.write_text(json.dumps(known, indent=1), encoding="utf-8")
            for _ in range(20):
                shutil.rmtree(work, ignore_errors=True)
                if not work.exists():
                    break
                time.sleep(0.2)
        if todo and len(running) < a.side_by_side:
            promised = sum(max(0, j["need"] - used_gb(p.pid)) for p, j, *_ in running)
            room = free_gb() - promised - RESERVE
            j = next((j for j in todo if j["need"] <= room), None)
            if j is None and not running:
                print("Not enough free memory for:", ", ".join(j["name"] for j in todo))
                failed += [j["name"] for j in todo]
                break
            if j:
                todo.remove(j)
                work = Path(tempfile.mkdtemp(prefix="job_", dir=a.folder))
                result = work / "result.json"
                spec = dict(j, work=str(work), result=str(result), app=str(a.app.resolve()),
                            inputs=[str(a.folder / f) for f in j["inputs"]])
                with open(work / "errors.txt", "w") as err:
                    p = subprocess.Popen([sys.executable, str(HERE / "one_job.py"),
                                          json.dumps(spec)], stdout=err, stderr=err,
                                         stdin=subprocess.DEVNULL,
                                         env=dict(os.environ, PYTHONIOENCODING="utf-8"))
                running.append((p, j, time.time(), work, result))
                continue
        time.sleep(0.3)
    print(f"\n{total - len(failed)} of {total} passed in {(time.time() - t0) / 60:.1f} minutes"
          + (". Failed: " + ", ".join(failed) if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
