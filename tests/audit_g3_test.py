"""Audit group 3 — download / install / update trust and cancellation.

* #4  The LibreOffice MSI is only extracted after its Authenticode signature is
      Valid and by The Document Foundation; a cached file is never trusted by its
      size; a bad one is deleted, re-downloaded once, then refused. Downloads
      refuse an HTTPS -> HTTP redirect.
* #5  An update installer is re-hashed before it's launched: a same-length
      tamper with a restored mtime is refused (and on Windows the file is locked
      against writers while it's hashed and started).
* #6  The AI key's protection is judged from what's stored (dpapi: / b64:); a
      DPAPI failure still saves, but the wording says "obfuscated". Both formats
      still unseal.
* #14 Engine / OCR-model provisioning honours the batch's cancel: no fallback
      conversion runs, msiexec is polled (and never killed), the .part is kept.
* #17 Engine downloads always terminate (no Content-Length, 416, empty 206,
      round and byte caps).
* #31 publish.ps1 / release.ps1 run gh's probing calls through a helper that
      can't throw on stderr under PowerShell 5.1.
* #33 "Re-download engine" really re-downloads; a failed one keeps the old engine.
* #37 Office COM conversion runs in a private instance with macros disabled.
* #39 macOS Trash passes file names to AppleScript as arguments, not code.

Everything is mocked: no network, no msiexec, no installer, no Office, no real
secrets. Run:  python tests/audit_g3_test.py   (or via tests/run_suite.py)
"""
from __future__ import annotations

import base64
import hashlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
import urllib.error
import urllib.request
from pathlib import Path, PurePosixPath

if not os.environ.get("MICO360_SETTINGS_FILE"):
    os.environ["MICO360_SETTINGS_FILE"] = os.path.join(
        tempfile.mkdtemp(prefix="mico360_g3_"), "DocToolkit.ini")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

WORK = Path(tempfile.mkdtemp(prefix="mico360_g3_work_"))
tempfile.tempdir = str(WORK / "tmp")          # MSI cache + extraction land here
(WORK / "tmp").mkdir()

failures: list[str] = []


def check(name, ok, detail=""):
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f": {detail}" if detail else ""))
    if not ok:
        failures.append(name)


def raises(fn, exc=Exception):
    try:
        fn()
    except exc as e:  # noqa: BLE001
        return e
    return None


# =========================================================================
# shared fakes for engines.py
# =========================================================================
class FakeResp:
    def __init__(self, body: bytes, status: int = 200, headers=None, chunk=None):
        self._b = io.BytesIO(body)
        self.status = status
        self.headers = dict(headers or {})
        self._chunk = chunk

    def read(self, n=-1):
        return self._b.read(self._chunk or n)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def http_error(code, headers=None):
    return urllib.error.HTTPError("https://x.invalid/f", code, "err", headers or {}, None)


class FakeProc:
    """msiexec stand-in: 'extracts' soffice.exe into TARGETDIR."""
    instances: list = []

    def __init__(self, argv, rc=0, block: threading.Event | None = None, **kw):
        self.argv = argv
        self.rc = rc
        self.block = block
        self.killed = False
        FakeProc.instances.append(self)
        if rc == 0:
            target = Path(next(a for a in argv if a.startswith("TARGETDIR="))[10:])
            prog = target / "LibreOffice" / "program"
            prog.mkdir(parents=True)
            (prog / "soffice.exe").write_text("NEW ENGINE")

    def wait(self, timeout=None):
        if self.block is not None and not self.block.is_set():
            if timeout is None:
                self.block.wait()
            else:
                self.block.wait(timeout)
                if not self.block.is_set():
                    raise subprocess.TimeoutExpired("msiexec", timeout)
        return self.rc

    def kill(self):
        self.killed = True

    terminate = kill


def fake_subprocess(popen):
    return types.SimpleNamespace(
        Popen=popen, run=subprocess.run, TimeoutExpired=subprocess.TimeoutExpired,
        DEVNULL=subprocess.DEVNULL)


def setup_engines():
    from mico360.core import engines
    eng_home = WORK / "userdata"
    eng_home.mkdir(exist_ok=True)
    engines.user_data_dir = lambda: eng_home
    engines.time.sleep = lambda s: None
    engines.sys = types.SimpleNamespace(platform="win32")   # the download is Windows-only
    return engines


def msi_path(engines) -> Path:
    return Path(tempfile.gettempdir()) / f"LibreOffice_{engines.LO_VERSION}.msi"


def reset_engine(engines):
    shutil.rmtree(engines.engine_root(), ignore_errors=True)
    for p in (msi_path(engines), msi_path(engines).with_suffix(".msi.part")):
        p.unlink(missing_ok=True)
    FakeProc.instances.clear()


# =========================================================================
# #4 — signature-verified MSI, no size trust, no HTTPS downgrade
# =========================================================================
def test_f4(engines):
    real_dl, real_sig, real_sp = engines._download, engines._verify_msi_signature, engines.subprocess
    calls = {"dl": 0, "sig": []}

    def fake_dl(url, dest, report=None, is_cancelled=None, **k):
        calls["dl"] += 1
        Path(dest).write_bytes(b"GENUINE-MSI")

    def sig_by_content(p):
        with open(p, "rb") as fh:
            data = fh.read(64).rstrip(bytes(1))
        calls["sig"].append(data)
        return (data == b"GENUINE-MSI"), ("" if data == b"GENUINE-MSI" else "its signature is not valid (NotSigned)")

    try:
        engines._download = fake_dl
        engines._verify_msi_signature = sig_by_content
        engines.subprocess = fake_subprocess(lambda argv, **k: FakeProc(argv))

        # Junk cache over 200 MiB: verified (fails), deleted, re-downloaded once.
        reset_engine(engines)
        with open(msi_path(engines), "wb") as fh:
            fh.write(b"NOT-AN-MSI")
            fh.truncate(201 * 1024 * 1024)
        out = engines.download_engine()
        check("#4 a big junk cached MSI is checked, not trusted by size",
              calls["sig"][:1] == [b"NOT-AN-MSI"], str(calls["sig"][:1]))
        check("#4 ...and is re-downloaded once, then the good file is installed",
              calls["dl"] == 1 and len(FakeProc.instances) == 1
              and FakeProc.instances[0].argv[2] == str(msi_path(engines))
              and Path(out).read_text() == "NEW ENGINE",
              f"dl={calls['dl']} procs={len(FakeProc.instances)}")
        check("#4 the MSI is deleted after a successful install",
              not msi_path(engines).exists())

        # Signature never valid: re-download once, then refuse; never extract.
        reset_engine(engines)
        calls.update(dl=0, sig=[])
        engines._verify_msi_signature = lambda p: (calls["sig"].append(1) or
                                                   (False, "its signature is not valid (HashMismatch)"))
        e = raises(engines.download_engine, RuntimeError)
        check("#4 an invalid signature is refused with a clear error",
              e is not None and "signature" in str(e) and "deleted" in str(e), str(e))
        check("#4 ...after exactly one re-download (2 downloads, 2 checks)",
              calls["dl"] == 2 and len(calls["sig"]) == 2, str(calls))
        check("#4 an invalid MSI never reaches msiexec", FakeProc.instances == [])
        check("#4 the rejected MSI is not left behind", not msi_path(engines).exists())
        check("#4 ensure_libreoffice turns the refusal into None (normal fallback)",
              _ensure_none(engines))

        # A valid cached MSI is used without downloading.
        reset_engine(engines)
        calls.update(dl=0, sig=[])
        engines._verify_msi_signature = sig_by_content
        msi_path(engines).write_bytes(b"GENUINE-MSI")
        engines.download_engine()
        check("#4 a valid cached MSI is verified and used (no download)",
              calls["dl"] == 0 and calls["sig"] == [b"GENUINE-MSI"]
              and len(FakeProc.instances) == 1)
    finally:
        engines._download, engines._verify_msi_signature = real_dl, real_sig
        engines.subprocess = real_sp
        reset_engine(engines)

    # The PowerShell check: path passed via the environment, never in the command.
    seen = {}

    def fake_run(argv, **kw):
        seen["argv"], seen["env"] = argv, kw.get("env") or {}
        return types.SimpleNamespace(returncode=0, stdout=seen.get("out", ""), stderr="")

    evil = WORK / "x'; Remove-Item -Recurse C:\\ ; '.msi"
    engines.subprocess = types.SimpleNamespace(run=fake_run, DEVNULL=subprocess.DEVNULL)
    try:
        seen["out"] = ("Valid\nCN=The Document Foundation, O=The Document Foundation, "
                       "L=Berlin, C=DE\n")
        ok, _ = engines._verify_msi_signature(evil)
        cmd = " ".join(seen["argv"])
        check("#4 signature check: Valid + Document Foundation signer passes", ok)
        check("#4 signature check: the file path is never in the PowerShell command",
              str(evil) not in cmd and "Remove-Item" not in cmd
              and seen["env"].get("MICO360_SIGNED_FILE") == str(evil)
              and "Get-AuthenticodeSignature -LiteralPath $env:MICO360_SIGNED_FILE" in cmd)
        for out, why in (("NotSigned\n\n", "unsigned"),
                         ("HashMismatch\nCN=The Document Foundation\n", "tampered"),
                         ("Valid\nCN=Evil Corp, O=Not The Document Foundation Ltd\n", "wrong signer"),
                         ("", "no output")):
            seen["out"] = out
            ok, reason = engines._verify_msi_signature(evil)
            check(f"#4 signature check rejects: {why}", not ok and reason, reason)
    finally:
        engines.subprocess = real_sp

    # HTTPS -> HTTP redirects are refused; HTTPS -> other HTTPS host is followed.
    h = engines._NoDowngradeRedirect()
    req = urllib.request.Request("https://download.documentfoundation.org/a.msi")
    e = raises(lambda: h.redirect_request(req, io.BytesIO(), 302, "Found", {},
                                          "http://mirror.example/a.msi"))
    check("#4 an HTTPS -> HTTP redirect is refused", isinstance(e, RuntimeError), repr(e))
    nr = h.redirect_request(req, io.BytesIO(), 302, "Found", {}, "https://mirror.example/a.msi")
    check("#4 an HTTPS -> HTTPS mirror redirect still works",
          nr is not None and nr.full_url == "https://mirror.example/a.msi")
    # ...and the refusal stops the download at once (no retry loop).
    real_open = engines._urlopen
    n = {"open": 0}

    def redirecting(req, timeout=30):
        n["open"] += 1
        raise engines._InsecureRedirect("insecure redirect")
    engines._urlopen = redirecting
    try:
        e = raises(lambda: engines._download("https://x.invalid/f", WORK / "redir.bin"))
        check("#4 an insecure redirect aborts the download immediately",
              e is not None and n["open"] == 1, f"{e!r} opens={n['open']}")
    finally:
        engines._urlopen = real_open


def _ensure_none(engines) -> bool:
    from mico360.core import deps
    real = deps.find_libreoffice
    deps.find_libreoffice = lambda: None
    try:
        return engines.ensure_libreoffice(auto=True) is None
    finally:
        deps.find_libreoffice = real


# =========================================================================
# #17 — downloads always terminate
# =========================================================================
BODY = b"0123456789" * 500       # 5000 bytes


def run_dl(engines, name, opener, seed: bytes | None = None, **kw):
    dest = WORK / f"f17_{name}.bin"
    part = dest.with_suffix(".bin.part")
    dest.unlink(missing_ok=True)
    part.unlink(missing_ok=True)
    if seed is not None:
        part.write_bytes(seed)
    state = {"n": 0, "ranges": []}

    def urlopen(req, timeout=30):
        state["n"] += 1
        if state["n"] > 200:
            raise RuntimeError("LOOP GUARD")
        state["ranges"].append(req.get_header("Range"))
        return opener(req, state)
    real = engines._urlopen
    engines._urlopen = urlopen
    try:
        err = raises(lambda: engines._download("https://x.invalid/f", dest, **kw))
    finally:
        engines._urlopen = real
    data = dest.read_bytes() if dest.exists() else None
    return err, data, state


def test_f17(engines):
    err, data, st = run_dl(engines, "nolen", lambda r, s: FakeResp(BODY))
    check("#17 no Content-Length: a clean EOF completes the download",
          err is None and data == BODY and st["n"] == 1, f"{err!r} n={st['n']}")

    err, data, st = run_dl(engines, "ignores_range", lambda r, s: FakeResp(BODY),
                           seed=BODY[:2000])
    check("#17 server ignores Range (200, no length): restarts and completes",
          err is None and data == BODY and st["n"] == 1, f"{err!r} n={st['n']}")

    def r416(req, s):
        if req.get_header("Range"):
            raise http_error(416)
        return FakeResp(BODY)
    err, data, st = run_dl(engines, "416", r416, seed=BODY)
    check("#17 416 on resume of an existing .part = already complete",
          err is None and data == BODY and st["n"] == 1, f"{err!r} n={st['n']}")

    def r416_len(req, s):
        raise http_error(416, {"Content-Range": f"bytes */{len(BODY)}"})
    err, data, _ = run_dl(engines, "416len", r416_len, seed=BODY)
    check("#17 416 whose Content-Range matches the .part = complete",
          err is None and data == BODY, repr(err))

    def r206_empty(req, s):
        if req.get_header("Range"):
            return FakeResp(b"", 206)
        return FakeResp(BODY)
    err, data, st = run_dl(engines, "206empty", r206_empty, seed=BODY)
    check("#17 an empty 206 answering a resume = already complete",
          err is None and data == BODY and st["n"] == 1, f"{err!r} n={st['n']}")

    # Interrupted first round, then a proper ranged resume.
    def flaky(req, s):
        rng = req.get_header("Range")
        if not rng:
            class Broken(FakeResp):
                def read(self, n=-1):
                    if self._b.tell() >= 1500:
                        raise ConnectionResetError("drop")
                    return self._b.read(500)
            return Broken(BODY, 200, {"Content-Length": str(len(BODY))})
        start = int(rng.split("=")[1].rstrip("-"))
        return FakeResp(BODY[start:], 206,
                        {"Content-Range": f"bytes {start}-{len(BODY) - 1}/{len(BODY)}"})
    err, data, st = run_dl(engines, "resume", flaky)
    check("#17 a dropped connection resumes with Range and completes",
          err is None and data == BODY and st["ranges"][1:] == ["bytes=1500-"],
          f"{err!r} {st['ranges']}")

    def dead(req, s):
        raise urllib.error.URLError("offline")
    err, data, st = run_dl(engines, "dead", dead)
    check("#17 an unreachable server gives up (bounded), not loops forever",
          isinstance(err, RuntimeError) and "LOOP GUARD" not in str(err)
          and st["n"] <= engines._MAX_ROUNDS, f"{err!r} n={st['n']}")

    def trickle(req, s):            # 1 byte per connection, forever
        class OneByte(FakeResp):
            def read(self, n=-1):
                if self._b.tell():
                    raise ConnectionResetError("drop")
                return self._b.read(1)
        return OneByte(b"xx", 200 if not req.get_header("Range") else 206,
                       {"Content-Range": "bytes 0-0/999999"} if req.get_header("Range") else {})
    err, data, st = run_dl(engines, "trickle", trickle)
    check("#17 the number of connection rounds is capped",
          isinstance(err, RuntimeError) and "LOOP GUARD" not in str(err)
          and st["n"] == engines._MAX_ROUNDS, f"{err!r} n={st['n']}")

    class Endless(FakeResp):
        def read(self, n=-1):
            return b"z" * 4096
    err, data, _ = run_dl(engines, "endless", lambda r, s: Endless(b""), max_bytes=100_000)
    check("#17 the total bytes received are capped",
          isinstance(err, RuntimeError) and "larger than expected" in str(err), repr(err))


# =========================================================================
# #14 — cancellation is honoured and never becomes a fallback conversion
# =========================================================================
def make_report(flip_after_reads: int | None = None):
    state = {"cancel": False, "msgs": []}

    def report(msg):
        state["msgs"].append(str(msg))
    report.cancelled = lambda: state["cancel"]
    report.progress = lambda c, t: None
    return report, state


def test_f14(engines):
    from mico360.core import deps, processors
    from mico360.core.util import ProcessError
    from mico360.config import settings

    reset_engine(engines)
    real_open, real_find = engines._urlopen, deps.find_libreoffice
    real_msw, real_py = processors._word_to_pdf_msword, processors._word_to_pdf_python
    report, state = make_report()
    reads = {"n": 0}

    class Slow(FakeResp):
        def read(self, n=-1):
            reads["n"] += 1
            if reads["n"] == 2:
                state["cancel"] = True        # the user presses Cancel mid-download
            return b"m" * 1000

    fallbacks = []
    engines._urlopen = lambda req, timeout=30: Slow(b"", 200, {"Content-Length": "10000000"})
    deps.find_libreoffice = lambda: None
    processors._word_to_pdf_msword = lambda *a, **k: fallbacks.append("word") or True
    processors._word_to_pdf_python = lambda *a, **k: fallbacks.append("builtin")
    settings.auto_download_engine = True
    src = WORK / "doc.docx"
    src.write_bytes(b"PK\x03\x04 not really")
    try:
        e = raises(lambda: processors.word_to_pdf(src, WORK / "out14", {}, report))
        check("#14 a cancel mid engine-download stops the job (cancel error)",
              isinstance(e, ProcessError) and str(e) == "Cancelled", repr(e))
        check("#14 ...with NO fallback conversion (Word / built-in)", fallbacks == [],
              str(fallbacks))
        check("#14 ...and stops promptly (no further reads)", reads["n"] <= 3, str(reads))
        check("#14 the partial download is kept for a later resume",
              msi_path(engines).with_suffix(".msi.part").exists())
        state["cancel"] = False
        # Office -> PDF path too (Excel / PowerPoint go through _office_to_pdf).
        real_com = processors._office_com_to_pdf
        processors._office_com_to_pdf = lambda *a, **k: fallbacks.append("office") or True
        try:
            state["cancel"] = True
            e = raises(lambda: processors._office_to_pdf(WORK / "x.xlsx", WORK / "out14",
                                                         {}, report, "Excel.Application"))
            check("#14 Office -> PDF: a cancel is not swallowed into MS Office",
                  isinstance(e, ProcessError) and str(e) == "Cancelled"
                  and fallbacks == [], f"{e!r} {fallbacks}")
        finally:
            processors._office_com_to_pdf = real_com
    finally:
        engines._urlopen, deps.find_libreoffice = real_open, real_find
        processors._word_to_pdf_msword, processors._word_to_pdf_python = real_msw, real_py

    # The batch engine records such a unit as skipped / cancelled, not failed.
    from mico360.core import engine as batch
    check("#14 the cancel error is a ProcessError (engine marks it skipped)",
          issubclass(engines.EngineCancelled, ProcessError)
          and issubclass(engines.EngineCancelled, RuntimeError))
    del batch

    # msiexec is polled: a cancel stops waiting at once, msiexec is not killed,
    # and its output + the MSI are cleaned up once it finishes on its own.
    reset_engine(engines)
    real_sig, real_sp = engines._verify_msi_signature, engines.subprocess
    gate = threading.Event()
    report, state = make_report()
    engines._verify_msi_signature = lambda p: (True, "")

    def popen(argv, **k):
        state["cancel_timer"] = threading.Timer(0.3, lambda: state.__setitem__("cancel", True))
        state["cancel_timer"].start()
        return FakeProc(argv, block=gate)
    engines.subprocess = fake_subprocess(popen)
    msi_path(engines).write_bytes(b"GENUINE-MSI")
    try:
        t0 = time.monotonic()
        e = raises(lambda: engines.download_engine(report, report.cancelled))
        took = time.monotonic() - t0
        proc = FakeProc.instances[0] if FakeProc.instances else None
        extract = Path(proc.argv[-1][10:]) if proc else None
        check("#14 cancel during msiexec stops waiting promptly",
              isinstance(e, engines.EngineCancelled) and took < 5, f"{e!r} {took:.1f}s")
        check("#14 ...without killing msiexec", proc is not None and not proc.killed)
        check("#14 ...and nothing is installed", not engines.is_engine_installed())
        check("#14 a new provisioning waits for the old msiexec (cancellable)",
              isinstance(raises(lambda: engines.download_engine(None, lambda: True)),
                         engines.EngineCancelled))
        gate.set()                                       # msiexec finishes later
        bg = engines._bg_extract
        if bg is not None:
            bg.join(5)
        check("#14 ...its extraction folder and the MSI are removed afterwards",
              extract is not None and not extract.exists()
              and not msi_path(engines).exists())
    finally:
        gate.set()
        engines._verify_msi_signature, engines.subprocess = real_sig, real_sp
        reset_engine(engines)

    # OCR language packs get the batch's cancel flag (report.cancelled).
    from mico360.core import ocr_models
    seen = {}
    real_el = ocr_models.ensure_language

    def fake_el(lang_id, report=None, is_cancelled=None):
        seen["is_cancelled"] = is_cancelled
        raise engines.EngineCancelled()
    ocr_models.ensure_language = fake_el
    real_gpu = processors._ocr_gpu_preference
    processors._ocr_gpu_preference = lambda: False
    processors._ocr_engines.pop("arabic", None)
    report, state = make_report()
    try:
        e = raises(lambda: processors._make_ocr_engine("arabic", report))
        if seen:
            check("#14 OCR model download receives the batch's cancel flag",
                  seen["is_cancelled"] is report.cancelled)
            check("#14 ...and a cancel propagates as the cancel error",
                  isinstance(e, engines.EngineCancelled), repr(e))
        else:
            print(f"[SKIP] OCR engine unavailable here: {e}")
    finally:
        ocr_models.ensure_language = real_el
        processors._ocr_gpu_preference = real_gpu
        processors._ocr_engines.pop("arabic", None)

    # ensure_language re-raises a cancel instead of wrapping it as a failure.
    lang = ocr_models.language("arabic")
    if ocr_models._keys_path(lang) is not None:
        real_md = ocr_models.model_dir
        ocr_models.model_dir = lambda l: WORK / "ocr" / l.id
        real_open = engines._urlopen
        engines._urlopen = lambda req, timeout=30: FakeResp(b"q" * 50_000, 200,
                                                            {"Content-Length": "50000"})
        try:
            e = raises(lambda: ocr_models.ensure_language("arabic", None, lambda: True))
            check("#14 ensure_language: a cancel stays a cancel (not 'couldn't download')",
                  isinstance(e, engines.EngineCancelled) and str(e) == "Cancelled", repr(e))
        finally:
            ocr_models.model_dir = real_md
            engines._urlopen = real_open


# =========================================================================
# #33 — Re-download engine
# =========================================================================
def test_f33(engines):
    real_dl, real_sig, real_sp = engines._download, engines._verify_msi_signature, engines.subprocess
    n = {"dl": 0}

    def fake_dl(url, dest, report=None, is_cancelled=None, **k):
        n["dl"] += 1
        Path(dest).write_bytes(b"FRESH-MSI")
    sigs = []
    engines._download = fake_dl
    engines._verify_msi_signature = lambda p: (sigs.append(Path(p).read_bytes()) or (True, ""))
    try:
        reset_engine(engines)
        so = engines.engine_soffice()
        so.parent.mkdir(parents=True)
        so.write_text("OLD ENGINE")
        engines.subprocess = fake_subprocess(lambda argv, **k: FakeProc(argv))
        engines.download_engine()
        check("#33 without force an installed engine is not re-downloaded",
              n["dl"] == 0 and so.read_text() == "OLD ENGINE")

        msi_path(engines).write_bytes(b"STALE-CACHED-MSI")
        out = engines.download_engine(force=True)
        check("#33 force=True deletes the cached MSI and downloads afresh",
              n["dl"] == 1 and sigs == [b"FRESH-MSI"], f"dl={n['dl']} sigs={sigs}")
        check("#33 force=True swaps the new engine in",
              Path(out).read_text() == "NEW ENGINE"
              and not engines.engine_root().with_name("libreoffice.old").exists()
              and not engines.engine_root().with_name("libreoffice.new").exists())

        so.write_text("OLD ENGINE")
        engines.subprocess = fake_subprocess(lambda argv, **k: FakeProc(argv, rc=1603))
        e = raises(lambda: engines.download_engine(force=True))
        check("#33 a failed forced re-download raises", isinstance(e, RuntimeError), repr(e))
        check("#33 ...and keeps the old engine", so.exists() and so.read_text() == "OLD ENGINE")
    finally:
        engines._download, engines._verify_msi_signature = real_dl, real_sig
        engines.subprocess = real_sp
        reset_engine(engines)

    import inspect
    from mico360.ui import settings_page
    src = inspect.getsource(settings_page.SettingsPage._download_engine)
    check("#33 the Settings button forces only when it says 'Re-download'",
          'startswith("Re-download")' in src and "force=force" in src)


# =========================================================================
# #5 — the update installer is re-hashed before launch
# =========================================================================
def test_f5():
    from mico360 import updater
    real_sp = updater.subprocess
    launched = []
    probe = {}

    def popen(args, **k):
        launched.append(args)
        try:                      # can anyone write the file while it's starting?
            with open(args[0], "r+b"):
                probe["writable"] = True
        except OSError:
            probe["writable"] = False
    updater.subprocess = types.SimpleNamespace(Popen=popen)
    d = WORK / "updates"
    d.mkdir()
    try:
        p = d / "Setup.exe"
        p.write_bytes(b"GOOD" * 1000)
        sha = hashlib.sha256(p.read_bytes()).hexdigest()
        updater._mark_verified(str(p), sha)
        st = os.stat(p)
        p.write_bytes(b"EVIL" * 1000)                          # same length
        os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))       # mtime restored
        check("#5 same-length tamper with restored mtime: is_verified is False",
              not updater.is_verified(str(p)) and not updater.is_verified(str(p), sha))
        e = raises(lambda: updater.apply_and_exit(str(p), sha))
        e2 = raises(lambda: updater.apply_and_exit(str(p)))
        check("#5 ...and apply_and_exit refuses it (nothing launched)",
              isinstance(e, RuntimeError) and isinstance(e2, RuntimeError) and launched == [])

        p.write_bytes(b"GOOD" * 1000)
        updater._mark_verified(str(p), sha)
        check("#5 an intact installer is verified", updater.is_verified(str(p), sha)
              and updater.is_verified(str(p)))
        check("#5 an explicit hash that differs from the recorded one is refused",
              not updater.is_verified(str(p), "0" * 64))
        updater.apply_and_exit(str(p), sha)
        check("#5 an intact installer is launched", len(launched) == 1
              and launched[0][0] == str(p))
        if sys.platform.startswith("win"):
            check("#5 Windows: the file can't be written while it's hashed and started",
                  probe.get("writable") is False, str(probe))
            with open(p, "r+b"):
                pass
            check("#5 ...and the lock is released afterwards", True)
        q = d / "Other.exe"
        q.write_bytes(b"unknown")
        check("#5 a file with no recorded or supplied hash is not verified",
              not updater.is_verified(str(q))
              and isinstance(raises(lambda: updater.apply_and_exit(str(q))), RuntimeError))
    finally:
        updater.subprocess = real_sp


# =========================================================================
# #6 — key protection follows what's stored
# =========================================================================
def test_f6():
    from mico360.core import ai
    from mico360 import capabilities
    from mico360.config import settings
    KEY = "sk-SYNTHETIC-TEST-KEY-0123456789"
    real = ai._dpapi
    try:
        ai._dpapi = lambda data, protect: None               # DPAPI fails
        sealed = ai.seal_key(KEY)
        check("#6 DPAPI failure still saves (b64:)", sealed.startswith("b64:"), sealed[:6])
        check("#6 ...status is basic", ai.key_protection_status(sealed) == "basic"
              and not ai.is_strongly_protected(sealed))
        note = ai.key_protection_note(sealed)
        check("#6 ...wording says obfuscated, not encrypted",
              "obfuscated" in note and "encrypted using" not in note, note)
        check("#6 b64: still unseals", ai.unseal_key(sealed) == KEY)
        settings.ai_api_key_sealed = sealed
        cap = capabilities._key_protection()
        check("#6 Privacy/capabilities text follows the stored value",
              "obfuscated" in cap and "encrypted with your Windows" not in cap, cap)
        check("#6 is_strongly_protected() (no arg) reads the saved key",
              ai.is_strongly_protected() is False)

        # Strong path with a reversible stand-in for DPAPI (no real secret).
        ai._dpapi = lambda data, protect: bytes(b ^ 0x5A for b in data)
        sealed2 = ai.seal_key(KEY)
        check("#6 DPAPI success stores dpapi:", sealed2.startswith("dpapi:"))
        check("#6 ...status strong", ai.key_protection_status(sealed2) == "strong"
              and ai.is_strongly_protected(sealed2))
        check("#6 dpapi: still unseals", ai.unseal_key(sealed2) == KEY)
        check("#6 the earlier b64: value still unseals alongside",
              ai.unseal_key("b64:" + base64.b64encode(KEY.encode()).decode()) == KEY)
        check("#6 nothing saved -> status none", ai.key_protection_status("") == "none")
    finally:
        ai._dpapi = real
    if sys.platform.startswith("win"):
        s = ai.seal_key("synthetic-roundtrip-value-42")
        check("#6 real DPAPI round-trip of a synthetic value",
              ai.unseal_key(s) == "synthetic-roundtrip-value-42")

    # The Settings page label shows the real state, and updates on save.
    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    from mico360.ui.settings_page import SettingsPage
    settings.ai_api_key_sealed = "b64:" + base64.b64encode(KEY.encode()).decode()
    sp = SettingsPage()
    check("#6 Settings note says obfuscated for a b64: key",
          "obfuscated" in sp.ai_key_note.text(), sp.ai_key_note.text())
    settings.ai_api_key_sealed = ""
    sp.deleteLater()


# =========================================================================
# #31 — gh probes can't throw under PowerShell 5.1
# =========================================================================
def test_f31():
    import re
    for name in ("publish.ps1", "release.ps1"):
        text = (ROOT / "build" / name).read_text(encoding="utf-8-sig")
        code = "\n".join(ln for ln in text.splitlines() if not ln.strip().startswith("#"))
        check(f"#31 {name} defines Invoke-NativeQuiet", "function Invoke-NativeQuiet" in code)
        check(f"#31 {name} probes gh through the helper",
              re.search(r"Invoke-NativeQuiet -Exe \S+ -ArgList @\(\"release\", \"view\"", code)
              is not None)
        bad = [ln.strip() for ln in code.splitlines()
               if re.match(r"\s*&\s", ln) and re.search(r"(2>\s*\$null|\*>\s*\$null)", ln)
               and "@ArgList" not in ln]
        check(f"#31 {name} has no other redirected native call under Stop", not bad, str(bad))
    pub = (ROOT / "build" / "publish.ps1").read_text(encoding="utf-8-sig")
    check("#31 publish.ps1 auth check uses the helper",
          'Invoke-NativeQuiet -Exe $Gh -ArgList @("auth", "status")' in pub)
    ps = shutil.which("powershell.exe")
    if not ps:
        print("[SKIP] Windows PowerShell not available: helper not executed")
        return
    m = re.search(r"(?ms)^function Invoke-NativeQuiet \{.*?^\}", pub)
    script = (m.group(0) + "\n$ErrorActionPreference = 'Stop'\n"
              "$a = Invoke-NativeQuiet -Exe 'cmd.exe' -ArgList @('/c', 'echo x 1>&2 & exit 1')\n"
              "$b = Invoke-NativeQuiet -Exe 'cmd.exe' -ArgList @('/c', 'echo x 1>&2 & exit 0')\n"
              "Write-Output \"$a,$b,$ErrorActionPreference\"\n")
    f = WORK / "helper.ps1"
    f.write_text(script, encoding="utf-8")
    r = subprocess.run([ps, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(f)],
                       capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=120)
    check("#31 helper: stderr + exit 1 -> 1, exit 0 -> 0, EAP restored (PS 5.1)",
          r.stdout.strip().splitlines()[-1:] == ["1,0,Stop"], (r.stdout + r.stderr)[-300:])


# =========================================================================
# #37 — Office COM: private instance, macros disabled before Open
# =========================================================================
class ComLog:
    def __init__(self):
        self.events = []


class FakeComObj:
    def __init__(self, log, name, on_call=None):
        object.__setattr__(self, "_log", log)
        object.__setattr__(self, "_name", name)
        object.__setattr__(self, "_on_call", on_call or {})

    def __setattr__(self, k, v):
        self._log.events.append(("set", f"{self._name}.{k}", v))

    def __getattr__(self, k):
        path = f"{self._name}.{k}"
        if k in ("Workbooks", "Presentations", "Documents", "WordBasic"):
            return FakeComObj(self._log, path, self._on_call)

        def call(*a, **kw):
            self._log.events.append(("call", path, a, kw))
            fn = self._on_call.get(k)
            return fn(*a, **kw) if fn else None
        return call


def install_fake_win32(log):
    created = []

    def write_pdf(path):
        Path(path).write_bytes(b"%PDF-1.4 fake")

    def dispatch_ex(name):
        def open_doc(*a, **kw):
            log.events.append(("open", name, a, kw))
            return FakeComObj(log, "doc", {
                "ExportAsFixedFormat": lambda *a, **k: write_pdf(a[1] if name.startswith("Excel") else a[0]),
                "SaveAs": lambda *a, **k: write_pdf(a[0]),
                "SaveAs2": lambda *a, **k: write_pdf(a[0])})
        app = FakeComObj(log, "app", {"Open": open_doc})
        created.append(app)
        log.events.append(("dispatchex", name))
        return app

    def dispatch(name):
        log.events.append(("dispatch", name))
        raise AssertionError("Dispatch (attach to the user's Office) must not be used")

    client = types.SimpleNamespace(DispatchEx=dispatch_ex, Dispatch=dispatch)
    w32 = types.ModuleType("win32com")
    w32.client = client
    pc = types.SimpleNamespace(CoInitialize=lambda: None, CoUninitialize=lambda: None)
    saved = {k: sys.modules.get(k) for k in ("win32com", "win32com.client", "pythoncom")}
    sys.modules.update({"win32com": w32, "win32com.client": client, "pythoncom": pc})
    return saved, created


def restore_modules(saved):
    for k, v in saved.items():
        if v is None:
            sys.modules.pop(k, None)
        else:
            sys.modules[k] = v


def _before_open(events, key):
    opened = next(i for i, e in enumerate(events) if e[0] == "open")
    return any(e[0] == "set" and e[1] == key and i < opened for i, e in enumerate(events)), \
        next((e[2] for e in events if e[0] == "set" and e[1] == key), None)


def test_f37():
    if not sys.platform.startswith("win"):
        print("[SKIP] Office COM checks are Windows-only")
        return
    from mico360.core import processors
    for app_name, ext in (("Excel.Application", ".xlsx"), ("PowerPoint.Application", ".pptx")):
        log = ComLog()
        saved, created = install_fake_win32(log)
        try:
            src = WORK / f"in{ext}"
            src.write_bytes(b"x")
            final = WORK / f"out_{ext[1:]}.pdf"
            ok = processors._office_com_to_pdf(app_name, src, final)
        finally:
            restore_modules(saved)
        ev = log.events
        short = app_name.split(".")[0]
        check(f"#37 {short}: converts via the mocked COM", ok is True)
        check(f"#37 {short}: uses DispatchEx (private instance), never Dispatch",
              ("dispatchex", app_name) in ev and not any(e[0] == "dispatch" for e in ev))
        before, val = _before_open(ev, "app.AutomationSecurity")
        check(f"#37 {short}: AutomationSecurity=3 set BEFORE opening", before and val == 3)
        op = next(e for e in ev if e[0] == "open")
        if short == "Excel":
            for k, want in (("app.EnableEvents", False), ("app.AskToUpdateLinks", False)):
                b, v = _before_open(ev, k)
                check(f"#37 Excel: {k.split('.')[1]}={want} before opening", b and v is want)
            check("#37 Excel: opened with UpdateLinks=0, ReadOnly=True",
                  op[3].get("UpdateLinks") == 0 and op[3].get("ReadOnly") is True, str(op[3]))
        else:
            check("#37 PowerPoint: opened ReadOnly, WithWindow=False",
                  op[3].get("ReadOnly") is True and op[3].get("WithWindow") is False, str(op[3]))
        check(f"#37 {short}: Quit is called on the instance it created",
              len(created) == 1 and sum(1 for e in ev if e[:2] == ("call", "app.Quit")) == 1)

    log = ComLog()
    saved, created = install_fake_win32(log)
    try:
        src = WORK / "in.docx"
        src.write_bytes(b"x")
        final = WORK / "out_docx.pdf"
        msgs = []
        ok = processors._word_to_pdf_msword(src, final, msgs.append)
    finally:
        restore_modules(saved)
    ev = log.events
    check("#37 Word: converts via the mocked COM (docx2pdf not used)",
          ok is True and final.exists())
    check("#37 Word: DispatchEx only (never attaches to the user's Word)",
          ("dispatchex", "Word.Application") in ev and not any(e[0] == "dispatch" for e in ev))
    for k, want in (("app.Visible", False), ("app.DisplayAlerts", 0),
                    ("app.AutomationSecurity", 3)):
        b, v = _before_open(ev, k)
        check(f"#37 Word: {k.split('.')[1]}={want} before opening", b and v == want, str(v))
    opened = next(i for i, e in enumerate(ev) if e[0] == "open")
    check("#37 Word: auto-macros disabled before opening",
          any(e[:2] == ("call", "app.WordBasic.DisableAutoMacros") and i < opened
              for i, e in enumerate(ev)))
    op = ev[opened]
    check("#37 Word: Documents.Open read-only, not added to recent, no conversion prompt",
          op[3].get("ReadOnly") is True and op[3].get("AddToRecentFiles") is False
          and op[3].get("ConfirmConversions") is False, str(op[3]))
    check("#37 Word: exports PDF (format 17)",
          any(e[:2] == ("call", "doc.ExportAsFixedFormat") and e[2][1] == 17 for e in ev))
    check("#37 Word: the document is closed without saving",
          any(e[:2] == ("call", "doc.Close") and e[2] == (0,) for e in ev))
    check("#37 Word: Quit only on its own instance",
          len(created) == 1 and sum(1 for e in ev if e[:2] == ("call", "app.Quit")) == 1)


# =========================================================================
# #39 — macOS Trash: names are argv, never AppleScript code
# =========================================================================
def test_f39():
    from mico360.core import platform_utils as pu
    seen = []
    real = pu.subprocess
    pu.subprocess = types.SimpleNamespace(
        run=lambda argv, **k: (seen.append(argv), types.SimpleNamespace(returncode=0))[1])
    names = ['/Users/u/Downloads/report".pdf',
             '/Users/u/Downloads/a\\" & (do shell script "touch /tmp/pwned") & "b.pdf',
             '/Users/u/Downloads/x & y \\ z.pdf']
    try:
        results = [pu._trash_mac(PurePosixPath(n)) for n in names]
    finally:
        pu.subprocess = real
    check("#39 returns True when osascript succeeds", all(results))
    for n, argv in zip(names, seen):
        scripts = [argv[i + 1] for i, a in enumerate(argv) if a == "-e"]
        check(f"#39 name never inside the -e script: {n[-24:]}",
              all(n not in s and "pwned" not in s for s in scripts))
        check(f"#39 name arrives as an argv item after '--': {n[-24:]}",
              argv[0] == "osascript" and argv[-2:] == ["--", n])
    check("#39 the script reads its argv", any("on run argv" == a for a in seen[0]))


def main() -> int:
    engines = setup_engines()
    test_f4(engines)
    test_f17(engines)
    test_f14(engines)
    test_f33(engines)
    test_f5()
    test_f6()
    test_f31()
    test_f37()
    test_f39()
    print()
    if failures:
        print(f"{len(failures)} audit-g3 check(s) FAILED: {', '.join(failures)}")
        return 1
    print("All audit-g3 checks passed.")
    return 0


if __name__ == "__main__":
    code = main()
    shutil.rmtree(WORK, ignore_errors=True)
    sys.exit(code)
