"""Audit group 4: background work that finished on the wrong thread, closing
things mid-flight, big folder imports, and GPU OCR settings.

* Engine / OCR-language downloads finish on the GUI thread: the progress dialog
  closes, and a failed download still says why.
* Leaving Settings during "Test connection" no longer raises; the result still
  arrives and re-enables the button.
* Esc, the title-bar close and Cancel during an update download never install
  the update or quit the app; a normal finish still installs.
* Folder import: the scan stops at an entry ceiling / time budget / cancel and
  says so, queued files aren't resolved again on every import, and a folder is
  read off the GUI thread (the event loop keeps running, Start waits).
* GPU OCR: turning the setting off (or on) applies to the next file without a
  restart, and after one session falls back to the CPU, the sessions still on
  DirectML are never Run() concurrently.

Everything slow or risky is mocked: no network, no installer, no real quit.

Run:  python tests/audit_g4_test.py   (or via tests/run_suite.py)
"""
from __future__ import annotations

import gc
import os
import shutil
import sys
import tempfile
import threading
import time
import types
from pathlib import Path

if not os.environ.get("MICO360_SETTINGS_FILE"):
    os.environ["MICO360_SETTINGS_FILE"] = os.path.join(
        tempfile.mkdtemp(prefix="mico360_g4_"), "DocToolkit.ini")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

failures: list[str] = []


def check(name, ok, detail=""):
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f": {detail}" if detail else ""))
    if not ok:
        failures.append(name)


def pump(ms: int) -> None:
    from PySide6.QtCore import QEventLoop, QTimer
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


def wait_for(pred, ms: int = 8000) -> bool:
    t0 = time.monotonic()
    while not pred() and (time.monotonic() - t0) * 1000 < ms:
        pump(20)
    return bool(pred())


# --------------------------------------------------------------------------
# #9  downloads: completion on the GUI thread, dialog closes
# --------------------------------------------------------------------------
def test_downloads(app) -> None:
    print("--- Downloads finish on the GUI thread ---")
    from PySide6.QtCore import QThread, QTimer, qInstallMessageHandler
    from PySide6.QtWidgets import QMessageBox, QProgressDialog
    from mico360.core import engines, ocr_models
    from mico360.ui import settings_page as SPm

    qt_msgs: list[str] = []
    prev_handler = qInstallMessageHandler(lambda _t, _c, m: qt_msgs.append(m))
    boxes: list = []
    real_info, real_warn = QMessageBox.information, QMessageBox.warning
    QMessageBox.information = staticmethod(
        lambda *a, **k: boxes.append(("info", QThread.currentThread() is app.thread())))
    QMessageBox.warning = staticmethod(
        lambda *a, **k: boxes.append(("warn", QThread.currentThread() is app.thread())))
    real_dl, real_ens = engines.download_engine, ocr_models.ensure_language
    fail = {"on": False}

    def fake_engine(rep=None, is_cancelled=None, *a, **k):
        rep("Downloading…")
        rep.progress(50, 100)
        time.sleep(0.2)
        if fail["on"]:
            raise RuntimeError("server said no")
        return r"C:\fake\soffice.exe"

    def fake_lang(lid, rep=None, is_cancelled=None, *a, **k):
        rep("Downloading…")
        rep.progress(1, 2)
        time.sleep(0.2)
        if fail["on"]:
            raise RuntimeError("server said no")
        return {"model_path": "x", "keys_path": "y", "rtl": False}

    engines.download_engine = fake_engine
    ocr_models.ensure_language = fake_lang
    try:
        sp = SPm.SettingsPage()
        for name, run, refresh in (
                ("engine", sp._download_engine, "_refresh_engine_status"),
                ("OCR language", sp._download_ocr_language, "_refresh_ocr_lang_status")):
            if name == "OCR language" and sp.ocr_lang_combo.count() == 0:
                check("an OCR language is offered for download", False)
                continue
            for failing in (False, True):
                fail["on"] = failing
                boxes.clear()
                seen: dict = {}
                orig = getattr(sp, refresh)

                def spy(orig=orig, seen=seen):
                    seen["gui"] = QThread.currentThread() is app.thread()
                    orig()
                setattr(sp, refresh, spy)
                hung = {"v": False}

                def unstick(hung=hung):          # safety net: never hang the suite
                    for w in app.topLevelWidgets():
                        if isinstance(w, QProgressDialog) and w.isVisible():
                            hung["v"] = True
                            w.reject()
                guard = QTimer()
                guard.setSingleShot(True)
                guard.timeout.connect(unstick)
                guard.start(6000)
                t0 = time.monotonic()
                run()
                dt = time.monotonic() - t0
                guard.stop()
                wait_for(lambda seen=seen: "gui" in seen, 3000)
                label = f"{name} download ({'failing' if failing else 'ok'})"
                check(f"{label}: the dialog closes by itself (exec returns)",
                      not hung["v"] and dt < 5, f"{dt:.2f}s hung={hung['v']}")
                check(f"{label}: completion runs on the GUI thread",
                      seen.get("gui") is True, str(seen))
                want = "warn" if failing else "info"
                check(f"{label}: the user is told the outcome on the GUI thread",
                      boxes == [(want, True)], str(boxes))
                setattr(sp, refresh, orig)
        check("no 'Thread tried to wait on itself' warning",
              not any("wait on itself" in m for m in qt_msgs),
              str([m for m in qt_msgs if "hread" in m][:3]))
        sp.deleteLater()
        pump(50)
    finally:
        engines.download_engine, ocr_models.ensure_language = real_dl, real_ens
        QMessageBox.information, QMessageBox.warning = real_info, real_warn
        qInstallMessageHandler(prev_handler)


# --------------------------------------------------------------------------
# #10  leaving Settings while "Test connection" runs
# --------------------------------------------------------------------------
def test_leave_settings_during_test(app) -> None:
    print("--- Leaving Settings during Test connection ---")
    from mico360.core import ai as ai_core
    from mico360.ui.settings_page import SettingsPage

    gate = threading.Event()
    real_test = ai_core.test_connection
    ai_core.test_connection = lambda cfg: (gate.wait(20), (True, "Connected."))[1]
    errors: list = []
    real_hook = sys.excepthook
    sys.excepthook = lambda t, v, tb: errors.append(v)
    try:
        sp = SettingsPage()
        sp.show()
        pump(30)
        sp._save_ai = lambda: True
        sp._test_ai()
        check("the test is running (button disabled)",
              sp._test_thread is not None and not sp.btn_ai_test.isEnabled())
        raised = None
        t0 = time.monotonic()
        try:
            sp.hide()                       # navigating away from Settings
            pump(30)
            sp._stop_model_work()           # (also via closeEvent)
        except Exception as exc:            # noqa: BLE001
            raised = exc
        dt = time.monotonic() - t0
        check("hiding Settings mid-test raises nothing",
              raised is None and not errors, repr(raised or errors))
        check("...and doesn't wait for the test to finish", dt < 1.5, f"{dt:.2f}s")
        check("the button stays disabled while the test still runs",
              sp._test_thread is not None and not sp.btn_ai_test.isEnabled())
        sp._test_ai()                       # a second test is still refused
        check("a second test can't start while one is running",
              "Testing" in sp.ai_status.text())
        sp.show()
        gate.set()
        wait_for(lambda: sp._test_thread is None, 5000)
        check("the result still arrives and re-enables the button",
              sp._test_thread is None and sp.btn_ai_test.isEnabled()
              and "Connected" in sp.ai_status.text(), sp.ai_status.text()[:60])
        check("nothing reached the crash handler", not errors, repr(errors))
        sp.hide()
        sp.deleteLater()
        pump(30)
    finally:
        gate.set()
        ai_core.test_connection = real_test
        sys.excepthook = real_hook


# --------------------------------------------------------------------------
# #11  closing the update dialog mid-download
# --------------------------------------------------------------------------
def test_update_dialog_dismiss(app) -> None:
    print("--- Update dialog: Esc / close / Cancel mid-download ---")
    from PySide6.QtCore import QEvent, Qt
    from PySide6.QtGui import QKeyEvent
    from PySide6.QtWidgets import QApplication, QWidget
    import mico360.updater as U
    from mico360.config import settings
    from mico360.ui import update_ui
    from mico360.updater import UpdateInfo

    calls = {"apply": 0, "quit": 0}
    gate = {"ev": threading.Event()}

    def fake_download(info, dest_dir=None, progress=None, is_cancelled=None):
        ev = gate["ev"]
        while not ev.is_set():
            # A finished download ignores a late cancel: the race we guard.
            time.sleep(0.01)
        return os.path.join(tempfile.gettempdir(), "Fake-Setup.exe")

    saved = (U.download, U.is_verified, U.apply_and_exit, QApplication.quit)
    U.download = fake_download
    U.is_verified = lambda p, s=None: True
    U.apply_and_exit = lambda p, s=None: calls.__setitem__("apply", calls["apply"] + 1)
    QApplication.quit = staticmethod(lambda: calls.__setitem__("quit", calls["quit"] + 1))
    info = UpdateInfo("9.9.9", "http://x/Setup.exe", "Setup.exe", "a" * 64, "", "http://x")
    parent = QWidget()
    try:
        def scenario(name, dismiss):
            gate["ev"] = threading.Event()
            calls.update(apply=0, quit=0)
            d = update_ui.UpdateDialog(info, parent)
            d.show()
            pump(30)
            d._start_download()
            pump(80)
            if dismiss is not None:
                dismiss(d)
                pump(50)
            gate["ev"].set()                # the download now completes anyway
            wait_for(lambda: calls["apply"] or not d._thread.isRunning(), 3000)
            pump(150)
            return d

        d = scenario("esc", lambda d: QApplication.sendEvent(
            d, QKeyEvent(QEvent.KeyPress, Qt.Key_Escape, Qt.NoModifier)))
        check("Esc mid-download: closes, cancels, no install, no quit",
              not d.isVisible() and d._worker._cancel
              and calls == {"apply": 0, "quit": 0}, str(calls))
        d = scenario("close", lambda d: d.close())
        check("Title-bar close mid-download: no install, no quit",
              not d.isVisible() and calls == {"apply": 0, "quit": 0}, str(calls))
        d = scenario("cancel", lambda d: d.btn_later.click())
        check("Cancel mid-download: no install, no quit",
              calls == {"apply": 0, "quit": 0}, str(calls))
        check("...and the dialog says the update was cancelled",
              d.isVisible() and "cancel" in d.error.text().lower(), d.error.text())
        d.close()
        settings.pending_update = {}
        d = scenario("normal", None)
        check("a normal finish still installs and quits",
              calls == {"apply": 1, "quit": 1}, str(calls))
        settings.pending_update = {}
        d.close()
    finally:
        gate["ev"].set()
        U.download, U.is_verified, U.apply_and_exit, QApplication.quit = saved
        pump(100)


# --------------------------------------------------------------------------
# #30  folder import: bounded scan, cached dedupe keys, off the GUI thread
# --------------------------------------------------------------------------
def test_folder_import(app, td: Path) -> None:
    print("--- Folder import ---")
    from mico360.ui import file_collector as fc

    # (a) 50,000 unsupported entries: the walk stops at the ceiling.
    root = td / "huge"
    root.mkdir()
    real_walk = os.walk

    def fake_walk(top, *a, **k):            # a synthetic 500 x 100 tree
        if os.path.normcase(str(top)) != os.path.normcase(str(root)):
            yield from real_walk(top, *a, **k)
            return
        yield str(root), [f"d{d:03}" for d in range(500)], []
        for d in range(500):
            yield os.path.join(str(root), f"d{d:03}"), [], [f"f{i}.xyz" for i in range(100)]
    fc.os.walk = fake_walk
    try:
        t0 = time.monotonic()
        files, st = fc.collect_files_detailed([str(root)], {".pdf"}, scan_limit=20_000)
        dt = time.monotonic() - t0
        check("50k unsupported files: the scan stops at the entry ceiling",
              st.stopped == "scan_limit" and st.scanned == 20_000 and not files,
              f"stopped={st.stopped} scanned={st.scanned} unsupported={st.unsupported}")
        check("...quickly", dt < 5, f"{dt:.2f}s")
        check("...and says so", "stopped scanning" in st.summary(), st.summary())
        files, st = fc.collect_files_detailed([str(root)], {".pdf"})
        check("the default ceiling also bounds an all-unsupported tree",
              st.scanned <= fc.MAX_SCANNED and st.unsupported <= fc.MAX_SCANNED
              and (st.stopped == "scan_limit") == (50_501 > fc.MAX_SCANNED),
              f"scanned={st.scanned} max={fc.MAX_SCANNED}")
        files, st = fc.collect_files_detailed([str(root)], {".pdf"}, time_budget=0.000001)
        check("a time budget stops the scan early and says so",
              st.stopped == "time" and "took too long" in st.summary(), st.summary())
        files, st = fc.collect_files_detailed([str(root)], {".pdf"},
                                              is_cancelled=lambda: True)
        check("a cancelled scan stops", st.stopped == "cancelled", st.stopped)
    finally:
        fc.os.walk = real_walk

    # A real (small) tree honours the ceiling too.
    small = td / "small"
    for d in range(3):
        (small / f"s{d}").mkdir(parents=True)
        for i in range(400):
            (small / f"s{d}" / f"x{i}.xyz").touch()
    files, st = fc.collect_files_detailed([str(small)], {".pdf"}, scan_limit=500)
    check("a real folder walk stops at the ceiling",
          st.stopped == "scan_limit" and st.scanned == 500, f"{st.scanned} {st.stopped}")
    files, st = fc.collect_files_detailed([str(small)], {".xyz"})
    check("below the ceiling nothing changes", len(files) == 1200 and not st.stopped_early,
          f"{len(files)} {st.stopped}")

    # (b) re-adding 5,000 queued files doesn't resolve the queue again.
    from mico360.core.tools import TOOLS_BY_ID
    from mico360.ui import tool_page as TP
    acc = td / "acc"
    acc.mkdir()
    N = 5000
    for i in range(N):
        (acc / f"f{i:04}.pdf").touch()
    page = TP.ToolPage(TOOLS_BY_ID["pdf_compress"])
    page.add_paths([str(acc)])
    check("5,000 files are queued", len(page.items) == N, str(len(page.items)))
    check("each queued row caches its dedupe key",
          all(it.key is not None for it in page.items))
    calls = {"n": 0}
    real_key = TP.ToolPage._dedupe_key

    def counting_key(p):
        calls["n"] += 1
        return real_key(p)
    TP.ToolPage._dedupe_key = staticmethod(counting_key)
    try:
        found, st = fc.collect_entries([str(acc)], page.tool.accept)
        page.log_view.clear()
        t0 = time.monotonic()
        page._merge_found(found, st)
        dt = time.monotonic() - t0
    finally:
        TP.ToolPage._dedupe_key = staticmethod(real_key)
    check("re-adding 5,000 duplicates resolves no queued file again",
          calls["n"] == 0, f"{calls['n']} resolve(s)")
    check("re-adding 5,000 duplicates is fast", dt < 1.0, f"{dt:.2f}s")
    check("...and says they're already queued",
          "already in the queue" in page.log_view.toPlainText()
          and len(page.items) == N, page.log_view.toPlainText()[-80:])
    # Rows built elsewhere (no cached key) still dedupe.
    page.items = [TP.QueueItem(path=acc / "f0000.pdf")]
    page.log_view.clear()
    page.add_paths([str(acc / "f0000.pdf")])
    check("a row without a cached key still dedupes", len(page.items) == 1)

    # (c) importing a folder from the UI doesn't block the event loop.
    from PySide6.QtCore import QTimer
    page2 = TP.ToolPage(TOOLS_BY_ID["pdf_compress"])
    page2.add_paths([str(td / "small" / "s0" / "x0.xyz")])   # unsupported: no-op
    ticks: list[float] = []
    timer = QTimer()
    timer.setInterval(10)
    timer.timeout.connect(lambda: ticks.append(time.monotonic()))
    timer.start()
    page2.log_view.clear()
    t0 = time.monotonic()
    page2.import_paths([str(acc)])
    call_s = time.monotonic() - t0
    scanning = page2._scans > 0
    label_busy = "Scanning" in page2.count_lbl.text()
    start_off = not page2.btn_start.isEnabled()
    toasts: list = []
    page2.toast.connect(lambda m, k: toasts.append(m))
    page2.start()                       # refused while the folder is read
    refused = page2.controller is None and any("Still reading" in t for t in toasts)
    scan_ticks: list[float] = []
    while page2._scans and time.monotonic() - t0 < 30:
        pump(10)
        if page2._scans:
            scan_ticks = list(ticks)
    timer.stop()
    gaps = [b - a for a, b in zip(scan_ticks, scan_ticks[1:])]
    check("a folder import returns immediately", call_s < 0.3, f"{call_s:.2f}s")
    check("while scanning: 'Scanning…' shows and Start is disabled",
          scanning and label_busy and start_off,
          f"{scanning} {page2.count_lbl.text()!r} start_enabled={not start_off}")
    check("Start waits for the scan", refused, str(toasts))
    check("the event loop keeps running during the scan",
          len(scan_ticks) >= 5 and (max(gaps) if gaps else 0) < 0.5,
          f"{len(scan_ticks)} ticks, max gap {max(gaps) if gaps else 0:.2f}s")
    log = page2.log_view.toPlainText()
    check("the scanned files are added, with the usual message",
          len(page2.items) == N and f"Added {N} file(s)." in log
          and "No supported files" not in log, log[-120:])
    check("Start is enabled again afterwards", page2.btn_start.isEnabled())

    # Esc cancels a scan that is still reading.
    real_collect = TP.collect_entries

    def slow_collect(*a, **k):
        time.sleep(0.3)
        return real_collect(*a, **k)
    TP.collect_entries = slow_collect
    try:
        page3 = TP.ToolPage(TOOLS_BY_ID["pdf_compress"])
        page3.import_paths([str(acc)])
        page3.cancel_if_running()
        wait_for(lambda: page3._scans == 0, 15000)
        check("Esc cancels a folder scan; nothing is added and it says so",
              not page3.items and "cancelled" in page3.log_view.toPlainText()
              and page3.btn_start.isEnabled(), page3.log_view.toPlainText()[-80:])
    finally:
        TP.collect_entries = real_collect
    # Plain files are still added synchronously.
    page4 = TP.ToolPage(TOOLS_BY_ID["pdf_compress"])
    page4.import_paths([str(acc / "f0001.pdf"), str(acc / "f0002.pdf")])
    check("plain files are added right away", len(page4.items) == 2)
    for p in (page, page2, page3, page4):
        p.deleteLater()
    pump(50)


# --------------------------------------------------------------------------
# #32 / #40  GPU OCR: setting applies live; partial fallback keeps the lock
# --------------------------------------------------------------------------
def test_gpu_ocr() -> None:
    print("--- GPU OCR: live setting, partial fallback ---")
    import numpy as np

    violations: list = []
    peak = {"cpu": 0}
    cpu_active = {"n": 0}
    lk = threading.Lock()

    class FakeSess:
        def __init__(self, model_path, sess_options=None, providers=None, **kw):
            self.name = model_path
            self.providers = [p[0] if isinstance(p, tuple) else p
                              for p in (providers or ["CPUExecutionProvider"])]
            self.on_dml = "DmlExecutionProvider" in self.providers
            self.active = 0
            self.fail_once = False

        def get_providers(self):
            return self.providers

        def run(self, *a, **k):
            if self.on_dml and self.fail_once:
                self.fail_once = False
                raise RuntimeError("DML device removed (simulated)")
            with lk:
                self.active += 1
                if self.on_dml and self.active > 1:
                    violations.append(self.name)
                if not self.on_dml:
                    cpu_active["n"] += 1
                    peak["cpu"] = max(peak["cpu"], cpu_active["n"])
            time.sleep(0.01)
            with lk:
                self.active -= 1
                if not self.on_dml:
                    cpu_active["n"] -= 1
            return [0]

    ort = types.ModuleType("onnxruntime")
    ort.InferenceSession = FakeSess
    ort.ExecutionMode = types.SimpleNamespace(ORT_SEQUENTIAL=1)
    ort.get_available_providers = lambda: ["DmlExecutionProvider", "CPUExecutionProvider"]
    ru = types.ModuleType("rapidocr_onnxruntime.utils")
    ru.InferenceSession = FakeSess
    pkg = types.ModuleType("rapidocr_onnxruntime")
    pkg.utils = ru

    class FakeRapidOCR:
        def __init__(self):
            self.sessions = [ru.InferenceSession(n, sess_options=types.SimpleNamespace(),
                                                 providers=["CPUExecutionProvider"])
                             for n in ("det", "cls", "rec")]

        def __call__(self, img, use_cls=True):
            for s in self.sessions:
                s.run(None, {})
            return [], 0
    pkg.RapidOCR = FakeRapidOCR
    keys = ("onnxruntime", "rapidocr_onnxruntime", "rapidocr_onnxruntime.utils")
    saved_mods = {k: sys.modules.get(k) for k in keys}
    sys.modules.update({"onnxruntime": ort, "rapidocr_onnxruntime": pkg,
                        "rapidocr_onnxruntime.utils": ru})

    from mico360.config import settings
    from mico360.core import processors as P
    saved_pref = settings.ocr_use_gpu
    saved_state = (dict(P._ocr_engines), P._ocr_engines_gpu, P._ocr_active_provider)
    P._ocr_engines.clear()
    P._ocr_engines_gpu = None
    P._ocr_active_provider = "CPU"
    img = np.zeros((60, 60, 3), np.uint8)

    def burst(engine, n=6, reps=4):
        ts = [threading.Thread(target=lambda: [P._ocr_image_lines(engine, img, 300)
                                               for _ in range(reps)]) for _ in range(n)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()

    def on_dml(engine):
        return [isinstance(s, P._GpuFallbackSession) and not s._on_cpu
                for s in engine.sessions]
    try:
        # --- #32: the setting applies without a restart ----------------------
        settings.ocr_use_gpu = True
        eng1 = P._make_ocr_engine()
        check("GPU on: the engine's sessions run on DirectML",
              on_dml(eng1) == [True] * 3 and P.ocr_active_provider() == "GPU (DirectML)",
              str(on_dml(eng1)))
        check("the engine is cached while the setting is unchanged",
              P._make_ocr_engine() is eng1)
        settings.ocr_use_gpu = False
        eng2 = P._make_ocr_engine()
        check("GPU turned off: the next file gets a new CPU engine (no restart)",
              eng2 is not eng1 and on_dml(eng2) == [False] * 3
              and all(not getattr(s, "on_dml", True) for s in eng2.sessions),
              str(on_dml(eng2)))
        check("...while the old GPU engine is still in use, inference stays locked",
              P._ocr_must_serialise())
        violations.clear()
        burst(eng1)
        check("...and the old engine's DirectML sessions never run concurrently",
              not violations, str(violations[:5]))
        del eng1
        gc.collect()
        check("once the old engine is gone, CPU OCR runs unlocked again",
              not P._ocr_must_serialise() and P.ocr_active_provider() == "CPU")
        peak["cpu"] = 0
        burst(eng2)
        check("CPU-only OCR stays concurrent (unchanged)", peak["cpu"] > 1,
              f"peak {peak['cpu']}")
        settings.ocr_use_gpu = True
        eng3 = P._make_ocr_engine()
        check("GPU turned back on: the next file is on DirectML again",
              on_dml(eng3) == [True] * 3, str(on_dml(eng3)))

        # --- #40: one session falls back; the others stay locked -------------
        violations.clear()
        burst(eng3)
        check("all on GPU: no concurrent DirectML Run()", not violations,
              str(violations[:5]))
        det, cls, rec = eng3.sessions
        rec._sess.fail_once = True
        P._ocr_image_lines(eng3, img, 300)     # rec fails on DirectML -> CPU
        check("after a partial fallback: rec on CPU, det/cls still on DirectML",
              rec._on_cpu and not det._on_cpu and not cls._on_cpu)
        check("...the provider still reports the GPU", P.ocr_active_provider() != "CPU",
              P.ocr_active_provider())
        check("...and inference stays serialised", P._ocr_must_serialise())
        violations.clear()
        burst(eng3)
        check("after a partial fallback: zero concurrent DirectML Run()",
              not violations, str(sorted(set(violations))))
        det._sess.fail_once = True
        cls._sess.fail_once = True
        P._ocr_image_lines(eng3, img, 300)
        check("once every session fell back, the provider says CPU",
              P.ocr_active_provider() == "CPU" and not P._ocr_must_serialise(),
              P.ocr_active_provider())
        del eng2, eng3, det, cls, rec
    finally:
        settings.ocr_use_gpu = saved_pref
        P._ocr_engines.clear()
        P._ocr_engines.update(saved_state[0])
        P._ocr_engines_gpu, P._ocr_active_provider = saved_state[1], saved_state[2]
        for k, v in saved_mods.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v
        gc.collect()


def main() -> int:
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    td = Path(tempfile.mkdtemp(prefix="mico360_g4_tree_"))
    try:
        test_downloads(app)
        test_leave_settings_during_test(app)
        test_update_dialog_dismiss(app)
        test_folder_import(app, td)
        test_gpu_ocr()
    finally:
        shutil.rmtree(td, ignore_errors=True)

    print()
    if failures:
        print(f"{len(failures)} check(s) FAILED: {', '.join(failures)}")
        return 1
    print("Audit group 4 checks passed.")
    return 0


if __name__ == "__main__":
    _rc = main()
    # Skip Qt's offscreen teardown at interpreter shutdown (a lingering C++
    # object can crash finalization and mask a clean pass), as other suites do.
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(_rc)
