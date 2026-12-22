"""Work on a big file in a helper process.

PyMuPDF and several other engines hold Python's lock for the whole of a call,
and on a 500 MB file one call can take over a minute. Run on a worker *thread*,
such a call froze the window ("Not responding") for as long, Cancel could only
take effect once it returned, and an engine that ran out of memory or crashed
took the whole app down with it.

A big file is therefore handed to a helper: a second copy of the program
(:data:`WORKER_FLAG`) that does nothing but run that one unit.

* The window stays live, because the lock being held is another process's.
* Cancel, and closing the window, simply end the helper.
* If the helper dies, that one file fails with a plain message. The app and the
  other files carry on.

Output names are still handed out by the *app*: the helper asks for each one
over the pipe. So the rules in core/util.py (never write over an input, put a
replaced file back if the unit fails...) hold even when the helper is killed.

Small files run in the app as before: starting a helper takes about a second.

The pages of a long document can also be dealt out over several helpers
(:func:`map_pages`), because one process reads them one after another.
"""
from __future__ import annotations

import logging
import os
import pickle
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
from contextlib import ExitStack, contextmanager
from pathlib import Path

from mico360.core import util
from mico360.core.util import ProcessError, explain_failure
from mico360.logging_setup import get_logger

log = get_logger("mico360.isolate")

WORKER_FLAG = "--worker"

# A unit is "big" from this much input, or from an image of this many pixels
# (a 5 MB PNG can hold a 170-megapixel image).
HEAVY_BYTES = 48 * 1024 * 1024
HEAVY_PIXELS = 80_000_000

# These never need a helper of ours: Office -> PDF already runs in LibreOffice /
# Office, and File Properties only copies the file.
_IN_APP = {"office_to_pdf", "file_properties"}
_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff",
               ".heic", ".heif"}
_NATIVE_MD = {".pdf", ".docx", ".xlsx", ".pptx", ".csv"}      # no LibreOffice needed


class _HelperUnavailable(Exception):
    """The helper process couldn't be started at all."""


# =========================================================================
# What counts as big, and how much memory it may need
# =========================================================================
def _size(path) -> int:
    try:
        return os.stat(str(path)).st_size
    except OSError:
        return 0


def _pixels(path) -> int:
    """Pixels of an image's largest page, from its header alone (0: unknown)."""
    if Path(path).suffix.lower() not in _IMAGE_EXTS:
        return 0
    try:
        import warnings

        from PIL import Image
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            with Image.open(str(path)) as im:
                return im.width * im.height
    except Exception:
        return 0


def is_heavy(paths) -> bool:
    """True when this input is big enough to be worked on in a helper."""
    paths = list(paths)
    return (sum(_size(p) for p in paths) >= HEAVY_BYTES
            or any(_pixels(p) >= HEAVY_PIXELS for p in paths))


def wants_helper(tool, item, options: dict) -> bool:
    """Whether to run this unit in a helper process. ``MICO360_ISOLATE`` set to
    ``never`` / ``always`` overrides the size rule (tests, troubleshooting)."""
    mode = os.environ.get("MICO360_ISOLATE", "auto").lower()
    if mode == "never" or getattr(tool, "id", "") in _IN_APP:
        return False
    from mico360.core import processors
    runner = getattr(tool, "runner", None)
    if runner is None or getattr(processors, getattr(runner, "__name__", ""), None) is not runner:
        return False                         # not one of the app's own tools
    if options.get("ocr_use_ai"):
        return False                         # talks to the AI provider as it goes
    paths = item if isinstance(item, list) else [item]
    if tool.id == "to_markdown" and Path(paths[0]).suffix.lower() not in _NATIVE_MD:
        return False
    return mode == "always" or is_heavy(paths)


def memory_needed(paths) -> int:
    """A cautious estimate of the memory one unit needs, in bytes: about four
    times a document's size (measured: 2-4x), or 20 bytes per image pixel."""
    need = 400 << 20
    for p in paths:
        px = _pixels(p)
        need += px * 20 if px else _size(p) * 4
    return need


class _MemoryGate:
    """Lets several big files run side by side only while the computer's free
    memory covers them all; the others wait. One big file always may run."""

    def __init__(self):
        self._cond = threading.Condition()
        self._held: list[int] = []
        self._budget = 0.0

    @contextmanager
    def slot(self, need: int, cancelled, on_wait):
        told = False
        with self._cond:
            while self._held and sum(self._held) + need > self._budget:
                if cancelled():
                    raise ProcessError("Cancelled")
                if not told:
                    told = True
                    on_wait()
                self._cond.wait(0.25)
            if not self._held:
                free = util.available_memory_bytes()
                self._budget = float("inf") if free is None else free * 0.8
            self._held.append(need)
        try:
            yield
        finally:
            with self._cond:
                self._held.remove(need)
                self._cond.notify_all()


_gate = _MemoryGate()


# =========================================================================
# The pipe between the app and its helper
# =========================================================================
class _Channel:
    """Whole messages (tuples) over a pair of binary pipes."""

    def __init__(self, reader, writer):
        self._r, self._w = reader, writer
        self._lock = threading.Lock()

    def send(self, *message) -> None:
        data = pickle.dumps(message, pickle.HIGHEST_PROTOCOL)
        with self._lock:
            self._w.write(struct.pack("<Q", len(data)) + data)
            self._w.flush()

    def recv(self) -> tuple:
        head = self._r.read(8)
        if len(head) < 8:
            raise EOFError
        n = struct.unpack("<Q", head)[0]
        data = self._r.read(n)
        if len(data) < n:
            raise EOFError
        return pickle.loads(data)            # only ever our own helper's data


def _new_kill_job(proc):
    """Put *proc* in a Windows job that ends it, and everything it starts
    (Ghostscript, LibreOffice), as soon as the returned handle is closed — by
    us, or by Windows if the app itself is killed. None when not possible."""
    if not sys.platform.startswith("win"):
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class _Basic(ctypes.Structure):
            _fields_ = [("t1", ctypes.c_int64), ("t2", ctypes.c_int64),
                        ("LimitFlags", wintypes.DWORD), ("s1", ctypes.c_size_t),
                        ("s2", ctypes.c_size_t), ("n", wintypes.DWORD),
                        ("a", ctypes.c_size_t), ("p", wintypes.DWORD),
                        ("c", wintypes.DWORD)]

        class _Extended(ctypes.Structure):
            _fields_ = [("Basic", _Basic), ("Io", ctypes.c_uint64 * 6),
                        ("m1", ctypes.c_size_t), ("m2", ctypes.c_size_t),
                        ("m3", ctypes.c_size_t), ("m4", ctypes.c_size_t)]

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateJobObjectW.restype = wintypes.HANDLE
        job = k32.CreateJobObjectW(None, None)
        if not job:
            return None
        info = _Extended()
        info.Basic.LimitFlags = 0x2000       # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        ok = (k32.SetInformationJobObject(wintypes.HANDLE(job), 9, ctypes.byref(info),
                                          ctypes.sizeof(info))
              and k32.AssignProcessToJobObject(wintypes.HANDLE(job),
                                               wintypes.HANDLE(int(proc._handle))))
        if not ok:
            k32.CloseHandle(wintypes.HANDLE(job))
            return None
        return job
    except Exception:
        log.debug("no job object for the helper", exc_info=True)
        return None


def _close_kill_job(job) -> None:
    if job:
        import ctypes
        from ctypes import wintypes
        ctypes.WinDLL("kernel32").CloseHandle(wintypes.HANDLE(job))


class _Helper:
    """One helper process and its pipe; a context manager that always leaves
    nothing behind (process, its own helpers, temp files)."""

    def __init__(self, owner=None, background=False):
        self._scratch = Path(tempfile.mkdtemp(prefix="mico360_job_"))
        self._errors = self._scratch / "helper-errors.txt"
        env = dict(os.environ)
        # Temp files of a helper that is ended early are removed with this folder.
        env["TEMP"] = env["TMP"] = env["TMPDIR"] = str(self._scratch)
        env["PYTHONWARNINGS"] = "ignore"
        from mico360.config import settings
        env["MICO360_SETTINGS_FILE"] = settings.file_path()     # the app's, always
        if background:
            # numpy reserves 25 MB for every processor thread, for maths that
            # reading pages never does: 800 MB a helper on a 32-thread PC.
            env["OPENBLAS_NUM_THREADS"] = "1"
        kw: dict = {}
        if getattr(sys, "frozen", False):
            cmd = [sys.executable, WORKER_FLAG]
        else:
            cmd = [sys.executable, "-m", "mico360.core.isolate", WORKER_FLAG]
            root = str(Path(__file__).resolve().parents[2])
            env["PYTHONPATH"] = os.pathsep.join(
                p for p in (root, env.get("PYTHONPATH", "")) if p)
        if sys.platform.startswith("win"):
            kw["creationflags"] = 0x08000000      # CREATE_NO_WINDOW
            if background:                        # several at once: let others go first
                kw["creationflags"] |= subprocess.BELOW_NORMAL_PRIORITY_CLASS
        else:
            kw["start_new_session"] = True        # its own group, ended as one
        self._job = None
        try:
            with open(self._errors, "wb") as err:
                self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                                             stdout=subprocess.PIPE, stderr=err,
                                             env=env, **kw)
        except OSError as exc:
            shutil.rmtree(self._scratch, ignore_errors=True)
            raise _HelperUnavailable(str(exc)) from exc
        util.register_child(self.proc, owner)
        self._job = _new_kill_job(self.proc)
        self.channel = _Channel(self.proc.stdout, self.proc.stdin)

    def __enter__(self):
        return self

    def exit_code(self):
        """The code of a helper that stopped by itself (None: still running)."""
        try:
            return self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            return None

    def error_text(self) -> str:
        try:
            return self._errors.read_text(encoding="utf-8", errors="replace")[-4000:].strip()
        except OSError:
            return ""

    def __exit__(self, *_exc):
        try:
            if self.proc.poll() is None:
                self.proc.kill()
        except OSError:
            pass
        _close_kill_job(self._job)
        if not sys.platform.startswith("win"):
            import signal
            try:
                os.killpg(self.proc.pid, signal.SIGKILL)
            except OSError:
                pass
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass
        for pipe in (self.proc.stdin, self.proc.stdout):
            try:
                pipe.close()
            except OSError:
                pass
        util.unregister_child(self.proc)
        util.remove_folder(self._scratch)
        return False


# =========================================================================
# The app's side
# =========================================================================
# What a helper may ask the app to do for it (all in core/util.py).
_ALLOCATORS = ("build_output_path", "unique_path", "unique_dir")


def _died_message(sources) -> str:
    names = [Path(s).name for s in sources]
    what = f"'{names[0]}'" if len(names) == 1 else "These files"
    return (f"{what} couldn't be processed: the engine stopped unexpectedly. The file "
            "is probably too large or complex for this computer's free memory, or it "
            "is damaged. The app and your other files aren't affected. Close other "
            "apps, or split the file into smaller parts, then try again.")


def run_unit(tool, item, out_dir: Path, options: dict, report) -> list[Path]:
    """Run one unit of *tool*: in a helper process when it is big, else here."""
    if not wants_helper(tool, item, options):
        return tool.runner(item, out_dir, options, report)
    sources = item if isinstance(item, list) else [item]
    cancelled = getattr(report, "cancelled", None) or (lambda: False)
    with _gate.slot(memory_needed(sources), cancelled, lambda: report(
            "Waiting for other large files to finish, so memory doesn't run out…")):
        try:
            return _run_in_helper(tool, item, out_dir, options, report, sources, cancelled)
        except _HelperUnavailable as exc:
            # E.g. blocked by security software: better a busy window than no result.
            log.warning("no helper process (%s); working on %s in the app", exc,
                        Path(sources[0]).name)
        return tool.runner(item, out_dir, options, report)


def _run_in_helper(tool, item, out_dir, options, report, sources, cancelled) -> list[Path]:
    owner = getattr(util._tls, "owner", None)
    progress = getattr(report, "progress", None) or (lambda _c, _t: None)
    warn = getattr(report, "warn", None) or report
    with _Helper(owner) as helper:
        ready = False
        try:
            # Cancelled while the helper was starting: the sweep that ends this
            # batch's helpers may have run before it was registered.
            if cancelled():
                raise ProcessError("Cancelled")
            ch = helper.channel
            ch.send("tool", {"tool": tool.id, "item": item, "out_dir": out_dir,
                             "options": options})
            while True:
                kind, *args = ch.recv()
                if kind == "ready":
                    ready = True
                elif kind == "log":
                    report(args[0])
                elif kind == "progress":
                    progress(*args)
                elif kind == "warn":
                    warn(args[0])
                elif kind == "record":
                    log.log(args[0], "[helper] %s", args[1])
                elif kind == "call":
                    name, a, kw = args
                    try:
                        if name not in _ALLOCATORS:
                            raise RuntimeError(f"unknown request {name!r}")
                        ch.send("value", getattr(util, name)(*a, **kw))
                    except (ProcessError, OSError, RuntimeError) as exc:
                        ch.send("raise", exc)
                elif kind == "done":
                    return args[0]
                elif kind == "fail":
                    message, details = args
                    if details:
                        log.error("Unexpected error processing %s\n%s",
                                  Path(sources[0]).name, details)
                    raise ProcessError(message)
        except (EOFError, BrokenPipeError, ConnectionError, OSError) as exc:
            if cancelled():
                raise ProcessError("Cancelled") from exc
            code = helper.exit_code()
            if not ready:
                raise _HelperUnavailable(
                    f"exit code {code}: {helper.error_text()[-300:]}") from exc
            log.error("the helper for %s stopped (exit code %s)\n%s",
                      Path(sources[0]).name, code, helper.error_text())
            raise ProcessError(_died_message(sources)) from exc


# From this many pages on, sharing them out saves more than starting the
# helpers costs.
PAGES_WORTH_SHARING = 100
_MAX_PAGE_HELPERS = 6


def _page_helpers(count: int, size: int) -> int:
    """How many helpers to deal *count* pages out to (below 2: do it here)."""
    if (count < PAGES_WORTH_SHARING
            or os.environ.get("MICO360_ISOLATE", "auto").lower() == "never"):
        return 0
    n = min(_MAX_PAGE_HELPERS, (os.cpu_count() or 1) // 2)
    free = util.available_memory_bytes()
    if free is not None:
        # Half of what is free, at 300 MB each; together they may also come to
        # hold the document's contents twice (as read, and unpacked).
        n = min(n, (free // 2 - size * 2) // (300 << 20))
    return n


def map_pages(step, src: Path, count: int, report):
    """The results of ``step(src, pages)``, a generator in core/processors.py
    with one result per page, for pages 0 to *count* - 1 in order.

    A long document's pages are dealt out like cards over several helpers, so
    each gets its share of the difficult ones. A helper that is ahead waits by
    itself: the pipe to it is full. Use with ``contextlib.closing``."""
    n = _page_helpers(count, _size(src))
    if n < 2:
        yield from step(src, range(count))
        return
    owner = getattr(util._tls, "owner", None)
    cancelled = getattr(report, "cancelled", None) or (lambda: False)
    at, ready = 0, False
    with ExitStack() as running:
        try:
            helpers = [running.enter_context(_Helper(owner, background=True))
                       for _ in range(n)]
            for k, helper in enumerate(helpers):
                helper.channel.send("pages", {"step": step.__name__, "path": Path(src),
                                              "pages": range(k, count, n)})
            while at < count:
                if cancelled():
                    raise ProcessError("Cancelled")
                kind, *args = helpers[at % n].channel.recv()
                if kind == "page":
                    ready = True
                    yield args[0]
                    at += 1
                elif kind == "record":
                    log.log(args[0], "[helper] %s", args[1])
                elif kind in ("fail", "done"):
                    break                    # let it fail here, with its own message
        except (_HelperUnavailable, EOFError, OSError) as exc:
            if cancelled():
                raise ProcessError("Cancelled") from exc
            if ready:
                helper = helpers[at % n]
                log.error("a helper for the pages of %s stopped (exit code %s)\n%s",
                          Path(src).name, helper.exit_code(), helper.error_text())
                raise ProcessError(_died_message([src])) from exc
            log.warning("no helpers for the pages of %s (%s)", Path(src).name, exc)
    if at < count:
        yield from step(src, range(at, count))


def preview(path, box: tuple[int, int], owner=None, timeout: float = 30.0):
    """:func:`mico360.core.preview.render` in a helper, given up after
    *timeout* seconds. None when there is no preview to show."""
    try:
        with _Helper(owner) as helper:
            timer = threading.Timer(timeout, helper.proc.kill)
            timer.daemon = True
            timer.start()
            try:
                if owner is not None and owner.is_set():
                    return None
                helper.channel.send("preview", {"path": Path(path), "box": box})
                while True:
                    kind, *args = helper.channel.recv()
                    if kind == "done":
                        return args[0]
                    if kind == "fail":
                        return None
            finally:
                timer.cancel()
    except (_HelperUnavailable, EOFError, OSError):
        return None


# =========================================================================
# The helper's side
# =========================================================================
class _Forward(logging.Handler):
    """Hands log records to the app: only one process may write the log file."""

    def __init__(self, channel):
        super().__init__(logging.INFO)
        self._channel = channel

    def emit(self, record) -> None:
        try:
            self._channel.send("record", record.levelno, self.format(record))
        except Exception:
            pass


def _open_channel() -> _Channel:
    """Take over stdin / stdout for the pipe. Anything an engine prints goes to
    the error file instead, where it can't garble a message."""
    reader, writer = os.dup(0), os.dup(1)
    os.dup2(2, 1)
    null = os.open(os.devnull, os.O_RDONLY)
    os.dup2(null, 0)
    os.close(null)
    return _Channel(os.fdopen(reader, "rb"), os.fdopen(writer, "wb"))


def _do_tool(ch: _Channel, req: dict) -> None:
    from mico360.core.tools import TOOLS_BY_ID

    asking = threading.Lock()

    def ask(name, args, kwargs):
        with asking:
            ch.send("call", name, args, kwargs)
            kind, value = ch.recv()
        if kind == "raise":
            raise value
        return value

    util.set_allocator(ask)

    def report(message):
        ch.send("log", str(message))

    report.progress = lambda current, total: ch.send("progress", current, total)
    report.warn = lambda message: ch.send("warn", str(message))
    report.cancelled = lambda: False         # Cancel ends this process instead
    item = req["item"]
    outputs = TOOLS_BY_ID[req["tool"]].runner(item, req["out_dir"], req["options"], report)
    ch.send("done", list(outputs or []))


def _do_pages(ch: _Channel, req: dict) -> None:
    from mico360.core import processors
    for result in getattr(processors, req["step"])(req["path"], req["pages"]):
        ch.send("page", result)
    ch.send("done", None)


def _do_preview(ch: _Channel, req: dict) -> None:
    from mico360.core.preview import render
    ch.send("done", render(req["path"], req["box"]))


def worker_main() -> int:
    """Entry point of a helper process: do the one job sent over stdin."""
    import faulthandler
    import traceback

    ch = _open_channel()
    try:
        faulthandler.enable(file=2)          # a native crash leaves its trace
    except Exception:
        pass
    if sys.platform.startswith("win"):
        try:                                 # no "has stopped working" box
            import ctypes
            ctypes.windll.kernel32.SetErrorMode(0x0001 | 0x0002)
        except Exception:
            pass
    root = logging.getLogger("mico360")
    root.handlers[:] = [_Forward(ch)]
    root.propagate = False
    kind, req = ch.recv()
    ch.send("ready")
    item = req.get("item", req.get("path"))
    sources = item if isinstance(item, list) else [item]
    try:
        {"tool": _do_tool, "pages": _do_pages, "preview": _do_preview}[kind](ch, req)
    except ProcessError as exc:
        ch.send("fail", str(exc), "")
    except BaseException as exc:             # noqa: BLE001 - reported to the app
        details = traceback.format_exc()
        ch.send("fail", explain_failure(exc, sources) or f"Unexpected error: {exc}", details)
    return 0


if __name__ == "__main__":
    # Not this module object but the importable one, so there is one of each class.
    from mico360.core import isolate
    isolate.worker_main()
    os._exit(0)                              # skip library teardown: the job is done
