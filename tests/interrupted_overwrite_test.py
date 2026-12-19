"""A run killed (or crashed) while it was replacing a file must not lose that
file: the next start puts it back from its hidden backup.

Before: "Overwrite same-named files" moved the old file to ".<name>.mico-bak"
and reserved the name; killing the app mid-file left a 0-byte file under the
name and the user's file only in the dot-file, and nothing ever put it back.

Run:  python tests/interrupted_overwrite_test.py
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

failures: list[str] = []
OLD = b"%PDF-1.4 the user's earlier result, which must survive\n"

# The child: one unit that takes over the existing output (as Overwrite does),
# writes half a file, says so, and then hangs until it is killed.
CHILD = r'''
import os, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from PySide6.QtCore import QEventLoop
from PySide6.QtWidgets import QApplication
from mico360.core.engine import BatchController
from mico360.core.tools import PER_FILE, Tool
from mico360.core.util import build_output_path
app = QApplication(sys.argv)
def runner(src, out_dir, opt, report):
    out = build_output_path(src, out_dir, ".pdf", name_suffix="_compressed", overwrite=True)
    out.write_bytes(b"%PDF-1.7 half a fi")
    print("READY", flush=True)
    time.sleep(120)
    return [out]
tool = Tool(id="t", name="t", icon="", tagline="", mode=PER_FILE, accept={".pdf"}, runner=runner)
c = BatchController(max_workers=1)
c.start(tool, [Path(sys.argv[2])], Path(sys.argv[3]), {})
QEventLoop().exec()
'''


def check(name, ok, detail=""):
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f": {detail}" if detail else ""))
    if not ok:
        failures.append(name)


def listing(d: Path) -> dict:
    return {p.name: p.stat().st_size for p in sorted(d.iterdir())}


def main() -> int:
    work = Path(tempfile.mkdtemp(prefix="mico360_interrupt_"))
    ini = work / "DocToolkit.ini"
    env = dict(os.environ, MICO360_SETTINGS_FILE=str(ini), QT_QPA_PLATFORM="offscreen")
    os.environ["MICO360_SETTINGS_FILE"] = str(ini)
    journal = work / "pending-backups.json"
    src = work / "plot.pdf"
    src.write_bytes(b"%PDF-1.4\n%%EOF\n")
    out = work / "out"
    out.mkdir()
    target = out / "plot_compressed.pdf"
    target.write_bytes(OLD)
    child = work / "child.py"
    child.write_text(CHILD, encoding="utf-8")

    # ---- kill the app in the middle of the file ------------------------------
    p = subprocess.Popen([sys.executable, str(child), str(ROOT), str(src), str(out)],
                         env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    ready = False
    t0 = time.monotonic()
    while time.monotonic() - t0 < 60:
        line = p.stdout.readline()
        if "READY" in line:
            ready = True
            break
        if not line and p.poll() is not None:
            break
    p.kill()
    p.wait()
    check("the child reached the middle of the file", ready)
    left = listing(out)
    check("after the kill, the name holds the half-written file",
          left.get("plot_compressed.pdf", 0) < len(OLD), str(left))
    check("…and the user's file is only in the hidden backup",
          left.get(".plot_compressed.pdf.mico-bak") == len(OLD), str(left))
    entries = json.loads(journal.read_text(encoding="utf-8")) if journal.exists() else []
    check("the backup is in the journal beside the settings file",
          any(e.get("bak", "").endswith(".plot_compressed.pdf.mico-bak") for e in entries),
          str(entries))

    # ---- the next start --------------------------------------------------------
    from mico360.core import util
    n = util.recover_interrupted_backups()
    check("the next start puts the file back", n == 1 and target.read_bytes() == OLD,
          f"restored={n} now={listing(out)}")
    check("…leaving no backup and no journal",
          listing(out) == {"plot_compressed.pdf": len(OLD)} and not journal.exists(),
          f"{listing(out)} journal={journal.exists()}")
    check("a second start finds nothing to do", util.recover_interrupted_backups() == 0)

    # ---- normal runs leave the journal empty -------------------------------------
    from PySide6.QtCore import QEventLoop, QTimer
    from PySide6.QtWidgets import QApplication

    from mico360.core.engine import BatchController
    from mico360.core.tools import PER_FILE, Tool
    QApplication.instance() or QApplication(sys.argv)

    def run(runner):
        tool = Tool(id="t", name="t", icon="", tagline="", mode=PER_FILE,
                    accept={".pdf"}, runner=runner)
        c = BatchController(max_workers=1)
        loop = QEventLoop()
        box = {}
        c.finished.connect(lambda s: (box.update(s=s), loop.quit()))
        QTimer.singleShot(30_000, loop.quit)
        c.start(tool, [src], out, {})
        loop.exec()
        return box.get("s")

    def good(s, out_dir, opt, report):
        o = util.build_output_path(s, out_dir, ".pdf", name_suffix="_compressed", overwrite=True)
        o.write_bytes(b"%PDF-1.7 the new result\n")
        return [o]

    def bad(s, out_dir, opt, report):
        o = util.build_output_path(s, out_dir, ".pdf", name_suffix="_compressed", overwrite=True)
        o.write_bytes(b"%PDF-1.7 half")
        raise util.ProcessError("engine failed")

    s = run(bad)
    check("a failed unit puts the old file back, journal empty",
          s and s["failed"] == 1 and target.read_bytes() == OLD and not journal.exists(),
          f"{listing(out)} journal={journal.exists()}")
    s = run(good)
    check("a successful unit keeps the new file, no backup, journal empty",
          s and s["ok"] == 1 and target.read_bytes() == b"%PDF-1.7 the new result\n"
          and listing(out) == {"plot_compressed.pdf": 24} and not journal.exists(),
          f"{listing(out)} journal={journal.exists()}")

    import shutil
    shutil.rmtree(work, ignore_errors=True)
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
