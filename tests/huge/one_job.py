"""Runs one job of run_huge.py through the app's real batch engine and records
what happened.

* The whole process is put in a Windows job with a hard memory limit
  ("cap_gb"), so a runaway tool can't hurt the PC, and the app's own reading of
  free memory is limited to match (an 8 GB computer).
* A 20 ms timer runs on the window's thread: the longest gap between two ticks
  is how long the window would have been frozen.
"""
import ctypes
import faulthandler
import json
import os
import shutil
import sys
import time
from ctypes import wintypes
from pathlib import Path

spec = json.loads(sys.argv[1])
result_path = Path(spec["result"])
CAP = int(spec["cap_gb"] * 1024 ** 3)
faulthandler.enable()

k32 = ctypes.WinDLL("kernel32", use_last_error=True)


class _Basic(ctypes.Structure):
    _fields_ = [("a", ctypes.c_int64), ("b", ctypes.c_int64), ("LimitFlags", wintypes.DWORD),
                ("c", ctypes.c_size_t), ("d", ctypes.c_size_t), ("e", wintypes.DWORD),
                ("f", ctypes.c_size_t), ("g", wintypes.DWORD), ("h", wintypes.DWORD)]


class _Ext(ctypes.Structure):
    _fields_ = [("Basic", _Basic), ("Io", ctypes.c_uint64 * 6),
                ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcess", ctypes.c_size_t), ("PeakJob", ctypes.c_size_t)]


k32.CreateJobObjectW.restype = wintypes.HANDLE
k32.GetCurrentProcess.restype = wintypes.HANDLE
job = k32.CreateJobObjectW(None, None)
info = _Ext()
info.Basic.LimitFlags = 0x200 | 0x2000        # job memory limit + kill children on close
info.JobMemoryLimit = CAP
assert k32.SetInformationJobObject(wintypes.HANDLE(job), 9, ctypes.byref(info), ctypes.sizeof(info))
assert k32.AssignProcessToJobObject(wintypes.HANDLE(job), wintypes.HANDLE(k32.GetCurrentProcess()))


def job_peak():
    x = _Ext()
    k32.QueryInformationJobObject(wintypes.HANDLE(job), 9, ctypes.byref(x), ctypes.sizeof(x), None)
    return x.PeakJob


sys.path.insert(0, spec["app"])
work = Path(spec["work"])
os.environ["MICO360_SETTINGS_FILE"] = str(work / "s.ini")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
tmp = work / "tmp"
tmp.mkdir(exist_ok=True)
os.environ["TEMP"] = os.environ["TMP"] = str(tmp)

import psutil  # noqa: E402
from PySide6.QtCore import QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

app = QApplication([])
from mico360.core import processors, util  # noqa: E402
from mico360.core.engine import BatchController  # noqa: E402
from mico360.core.tools import TOOLS_BY_ID  # noqa: E402

os.environ["HUGE_TEST_MEMORY"] = str(CAP)     # read by site/sitecustomize.py in helpers
os.environ["PYTHONPATH"] = str(Path(__file__).resolve().parent / "site")
me = psutil.Process()
_real = util.available_memory_bytes


def _avail():
    used = me.memory_info().pagefile
    r = _real()
    return max(0, min(r if r is not None else CAP, CAP - used))


util.available_memory_bytes = _avail
processors.available_memory_bytes = _avail

tool = TOOLS_BY_ID[spec["tool"]]
opts = {o.key: o.default for o in tool.options}
opts.update(spec.get("options", {}))
inputs = [Path(p) for p in spec["inputs"]]
sizes = [(p.stat().st_size, p.stat().st_mtime_ns) for p in inputs]
out = work / "out"
shutil.rmtree(out, ignore_errors=True)
out.mkdir()

res = {"ended": "crashed"}
result_path.write_text(json.dumps(res), encoding="utf-8")      # what stays if the process dies
beat = {"last": time.perf_counter(), "gap": 0.0, "n": 0}


def tick():
    now = time.perf_counter()
    beat["gap"] = max(beat["gap"], now - beat["last"])
    beat["last"] = now
    beat["n"] += 1


timer = QTimer()
timer.timeout.connect(tick)
timer.start(20)
c = BatchController()
box, results = {}, []
c.unit_finished.connect(results.append)
t0 = time.perf_counter()


def done(s):
    box["s"] = s
    box["dt"] = time.perf_counter() - t0
    app.quit()


c.finished.connect(done)
cancel_after = spec.get("cancel_after")
if cancel_after:
    def _cancel():
        box["cancelled_at"] = time.perf_counter()
        c.cancel()
    QTimer.singleShot(int(cancel_after * 1000), _cancel)
QTimer.singleShot(0, lambda: (tick(), beat.update(gap=0.0), c.start(tool, inputs, out, opts)))
app.exec()
tick()
s = box.get("s") or {}
outs = [p for r in results for p in r.outputs]
res.update(
    ended="ok" if s.get("ok") == s.get("total") else
          ("cancelled" if s.get("cancelled") else "failed"),
    seconds=round(box.get("dt", 0), 1), freeze=round(beat["gap"], 2),
    peak_mb=round(job_peak() / 2 ** 20), ok=s.get("ok"), failed=s.get("failed"),
    errors=[m[:400] for _l, m in s.get("errors", [])],
    warnings=[w[:300] for _l, w in s.get("warnings", [])],
    out_mb=round(sum(p.stat().st_size for p in outs if p.exists()) / 1e6, 1),
    source_unchanged=[(p.stat().st_size, p.stat().st_mtime_ns) for p in inputs] == sizes,
    left_behind=[p.name for d in (out, tmp) for p in d.rglob("*")
                 if p.is_file() and p not in outs][:5])
if "cancelled_at" in box:
    res["cancel_took"] = round(t0 + box["dt"] - box["cancelled_at"], 1)
result_path.write_text(json.dumps(res), encoding="utf-8")
os._exit(0)
