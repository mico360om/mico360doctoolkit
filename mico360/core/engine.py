"""Multi-threaded batch execution built on QThreadPool.

A :class:`BatchController` turns a tool + a list of inputs into work units and
runs them concurrently, emitting Qt signals the UI binds to for live progress.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Signal

from mico360.core import isolate
from mico360.core.tools import AGGREGATE, Tool
from mico360.core.util import (
    OutputGuard,
    ProcessError,
    auto_worker_count,
    begin_reservations,
    commit_reservations,
    end_reservations,
    explain_failure,
    gil_enabled,
    is_nonempty,
    require_free_space,
    rollback_reservations,
    source_problem,
    terminate_child_processes,
    tidy_message,
)

from mico360.logging_setup import get_logger

log = get_logger("mico360.engine")

# Output types that are never valid at 0 bytes (text formats like .md/.txt can
# legitimately be empty for a blank document, so they aren't listed).
_NEVER_EMPTY_EXTS = {".pdf", ".png", ".jpg", ".jpeg", ".webp", ".tif", ".tiff",
                     ".gif", ".bmp", ".heic", ".heif", ".svg", ".docx", ".pptx",
                     ".xlsx"}

# PyMuPDF is only safe to use from several threads because it holds the GIL
# for each call. On a free-threaded Python with the GIL off, run one unit at a
# time instead (see util.gil_enabled).
_GIL = gil_enabled()
if not _GIL:     # pragma: no cover - not a configuration we ship
    log.warning("Python is running without the GIL — batches run one file at "
                "a time, because PyMuPDF is not thread-safe without it.")


@dataclass
class UnitResult:
    label: str
    ok: bool
    outputs: list[Path] = field(default_factory=list)
    message: str = ""
    skipped: bool = False
    sources: list[Path] = field(default_factory=list)   # input file(s) this unit covered
    index: int = -1                                      # position in the batch
    warnings: list[str] = field(default_factory=list)    # done, but not all of it


class _WorkerSignals(QObject):
    log = Signal(str, str)            # (unit label, message)
    progress = Signal(int, float)     # (unit index, fraction 0..1) — sub-unit progress
    finished = Signal(object)         # UnitResult


class _Worker(QRunnable):
    def __init__(self, tool: Tool, item, out_dir: Path, options: dict,
                 cancel: threading.Event, index: int = 0,
                 guard: OutputGuard | None = None):
        super().__init__()
        self.tool = tool
        self.item = item             # Path (per-file) or list[Path] (aggregate)
        self.out_dir = out_dir
        self.options = options
        self.cancel = cancel
        self.index = index
        # Knows the batch's inputs and the output names already handed out, so
        # no output lands on an input file or on another unit's output.
        self.guard = guard or OutputGuard(item if isinstance(item, list) else [item])
        self.warnings: list[str] = []
        self.signals = _WorkerSignals()
        if isinstance(item, list):
            self.label = f"{len(item)} files"
        else:
            self.label = item.name

    def _make_report(self):
        """A report callable that also carries ``.progress(current, total)``,
        ``.cancelled()`` and ``.warn(message)`` attributes so processors can
        report fine-grained progress, bail out promptly when the user cancels
        mid-run, and flag a result that only partly did what was asked."""
        sig, label, idx, cancel = self.signals, self.label, self.index, self.cancel
        warnings = self.warnings

        def report(message):
            sig.log.emit(label, message)

        def progress(current, total):
            frac = (current / total) if total else 0.0
            sig.progress.emit(idx, max(0.0, min(1.0, frac)))

        def warn(message):
            warnings.append(str(message))
            sig.log.emit(label, f"Warning: {message}")

        report.progress = progress           # functions allow attribute assignment
        report.cancelled = cancel.is_set     # processors poll this in long loops
        report.warn = warn
        return report

    def _cancelled(self, srcs) -> UnitResult:
        return UnitResult(self.label, False, skipped=True, message="Cancelled",
                          sources=srcs, index=self.index)

    def run(self) -> None:
        srcs = list(self.item) if isinstance(self.item, list) else [self.item]
        if self.cancel.is_set():
            self.signals.finished.emit(self._cancelled(srcs))
            return
        report = self._make_report()
        # Track every output this unit is handed, so a failure or a cancel can
        # be undone completely: partial files removed, replaced files put back.
        begin_reservations(self.guard, owner=self.cancel)
        committed = False
        try:
            # Low-storage guard: fail fast with a clear message instead of a
            # cryptic mid-write error (or a corrupt half-written file) when the
            # output volume is nearly full. Estimate need from the input size —
            # most tools produce output no larger than their input plus margin.
            try:
                need = sum(s.stat().st_size for s in srcs if s.exists())
            except OSError:
                need = 0
            # An unusable output folder (missing drive, offline share, no
            # permission) is named as such, not blamed on the input file.
            why = self.guard.folder_problem(self.out_dir)
            if why:
                raise ProcessError(why)
            require_free_space(self.out_dir, need, self.label)
            # A missing, empty or mislabelled file gets one clear sentence here
            # rather than whatever the PDF / image / Office library would raise.
            any_file = "*" in self.tool.accept
            for s in srcs:
                why = source_problem(s, any_file)
                if why:
                    raise ProcessError(why)
            # A runner checks for cancel between its work steps, so one that
            # returns normally has finished its work: that is a success even if
            # Cancel was pressed meanwhile.
            # (A big file is worked on in a helper process: core/isolate.py.)
            outputs = list(isolate.run_unit(self.tool, self.item, self.out_dir,
                                            self.options, report) or [])
            # A binary output that is still 0 bytes means an engine failed
            # silently (the placeholder was never filled) — that's a failure,
            # not a success, even when the unit's other outputs are fine.
            # (An empty *source* can legitimately give an empty result, e.g.
            # File Properties on a 0-byte file.)
            empty = [o for o in outputs
                     if Path(o).suffix.lower() in _NEVER_EMPTY_EXTS
                     and not is_nonempty(o)]
            if empty and any(is_nonempty(s) for s in srcs):
                if len(empty) == len(outputs):
                    raise ProcessError("The conversion produced an empty file — the "
                                       "engine may have failed silently. Please "
                                       "try again.")
                raise ProcessError(
                    f"{len(empty)} of the {len(outputs)} output files came out "
                    f"empty (e.g. '{Path(empty[0]).name}') — the engine may have "
                    "failed silently. Please try again.")
            commit_reservations(outputs)     # drop the backups of replaced files
            committed = True
            self.signals.finished.emit(UnitResult(self.label, True, outputs,
                                                  sources=srcs, index=self.index,
                                                  warnings=list(self.warnings)))
        except ProcessError as exc:
            rollback_reservations()          # incl. a half-written output
            if self.cancel.is_set():   # cancelled mid-loop -> skipped, not failed
                self.signals.finished.emit(self._cancelled(srcs))
                return
            log.warning("%s failed: %s", self.label, exc)
            self.signals.finished.emit(UnitResult(
                self.label, False, message=tidy_message(str(exc), srcs),
                sources=srcs, index=self.index))
        except Exception as exc:  # pragma: no cover - defensive
            rollback_reservations()
            if self.cancel.is_set():   # cancelled mid-write -> skipped, not failed
                self.signals.finished.emit(self._cancelled(srcs))
                return
            # A locked, damaged or vanished file reads as that — not as
            # "Unexpected error: ValueError: document closed or encrypted".
            known = explain_failure(exc, srcs)
            if known:
                log.warning("%s failed: %s [%s: %s]", self.label, known,
                            type(exc).__name__, exc)
            else:
                log.exception("Unexpected error processing %s", self.label)
            self.signals.finished.emit(UnitResult(
                self.label, False,
                message=known or tidy_message(f"Unexpected error: {exc}", srcs),
                sources=srcs, index=self.index))
        except BaseException as exc:  # noqa: BLE001 - e.g. a library's sys.exit()
            # Without a result the batch never reaches its total: the page
            # stayed on "Working…" for good and the rest of the queue never ran.
            rollback_reservations()
            log.error("%s stopped with %s", self.label, type(exc).__name__, exc_info=True)
            self.signals.finished.emit(UnitResult(
                self.label, False,
                message=f"Unexpected error: the file's processing stopped "
                        f"({type(exc).__name__}).",
                sources=srcs, index=self.index))
        finally:
            if not committed:
                rollback_reservations()      # e.g. a BaseException; no-op if done
            end_reservations()


_preloaded: set[str] = set()

# Libraries with native code that the processors import lazily, per tool. The
# first import used to happen inside a pool thread, and loading native code
# there while the GUI thread ran Python's garbage collector now and then
# crashed the process (access violations seen with cryptography via pypdf,
# and with OpenCV via pdf2docx's table detection).
_ALWAYS = ("pypdf", "cryptography.hazmat.primitives.ciphers")
_OCR = ("numpy", "cv2", "onnxruntime", "rapidocr_onnxruntime")
_PDF2DOCX = ("pdf2docx", "pdf2docx.converter", "pdf2docx.layout.Layout",
             "pdf2docx.table.TablesConstructor", "pdf2docx.common.algorithm",
             "pdf2docx.image.ImagesExtractor")
_IMAGING = ("PIL.ImageCms", "pillow_heif")
_PRELOAD = {
    "pdf_convert": _PDF2DOCX + _OCR + ("docx", "pptx", "openpyxl", "pdfplumber"),
    "pdf_ocr": _OCR + _IMAGING,
    "to_markdown": ("docx", "pptx", "openpyxl", "pdfplumber"),
    "office_to_pdf": ("docx", "reportlab", "reportlab.pdfgen.canvas"),
    "image_compress": _IMAGING,
    "image_convert": _IMAGING,
    "image_resize": _IMAGING,
    "image_watermark": _IMAGING,
    "image_to_pdf": _IMAGING,
    "image_to_svg": _IMAGING + ("vtracer",),
}


def _preload_libraries(tool_id: str = "") -> None:
    """Import the libraries a run of ``tool_id`` needs — and their native code —
    on the calling GUI thread, before any worker starts (once per module)."""
    for name in _ALWAYS + _PRELOAD.get(tool_id, ()):
        if name in _preloaded:
            continue
        _preloaded.add(name)
        try:
            __import__(name)
        except Exception:            # optional / not installed: the tool reports it
            pass


class BatchController(QObject):
    """Owns a run: dispatches workers, tracks progress, aggregates results."""

    started = Signal(int)                       # total units
    unit_started = Signal(str)                  # label
    unit_finished = Signal(object)              # UnitResult
    progress = Signal(int, int)                 # done, total
    fine_progress = Signal(float)               # overall percent 0..100 (sub-unit aware)
    log = Signal(str, str)                      # (label, message)
    finished = Signal(dict)                     # summary; the pool is idle by then

    def __init__(self, max_workers: int = 0, parent: QObject | None = None):
        super().__init__(parent)
        self.pool = QThreadPool(self)
        # Auto (0) scales with CPU *and* available RAM so heavy tools don't
        # thrash or OOM a low-resource machine; an explicit setting wins.
        self.pool.setMaxThreadCount(
            1 if not _GIL else
            max_workers if max_workers > 0 else auto_worker_count())
        self._cancel = threading.Event()
        self._total = 0
        self._done = 0
        self._results: list[UnitResult] = []
        self._start_time = 0.0
        self._outputs: list[Path] = []
        self._unit_frac: dict[int, float] = {}   # per-unit completion fraction

    @property
    def output_paths(self) -> list[Path]:
        return self._outputs

    def cancel(self) -> None:
        """Stop the run: queued files are skipped at once, running ones stop at
        their next check, and helper processes (Ghostscript, LibreOffice) are
        killed rather than left to finish a multi-minute job on their own.
        Only THIS batch's helpers: other tool pages may be running their own."""
        self._cancel.set()
        terminate_child_processes(self._cancel)

    @property
    def running(self) -> bool:
        return self._done < self._total

    def wait_done(self, timeout_ms: int) -> bool:
        """Wait (at most ``timeout_ms``) for the workers to wind down."""
        return self.pool.waitForDone(timeout_ms)

    def start(self, tool: Tool, inputs: list[Path], out_dir: Path, options: dict,
              same_as_source: bool = False) -> None:
        self._cancel.clear()   # never inherit a prior cancellation
        units: list = [inputs] if tool.mode == AGGREGATE else list(inputs)
        self._total = len(units)
        self._done = 0
        self._results = []
        self._outputs = []
        self._unit_frac = {}
        self._start_time = time.monotonic()
        self.started.emit(self._total)
        if self._total == 0:
            self._emit_summary()
            return
        _preload_libraries(getattr(tool, "id", ""))
        # Let processors adjust output naming when writing next to the source.
        options = {**options, "same_as_source": same_as_source}
        # Shared by every unit: no output may land on ANY input of the batch,
        # nor on an output another unit of the batch was already given.
        guard = OutputGuard(inputs)
        for i, item in enumerate(units):
            if same_as_source:
                base = item.parent if isinstance(item, Path) else item[0].parent
            else:
                base = out_dir
            worker = _Worker(tool, item, base, dict(options), self._cancel, index=i,
                             guard=guard)
            worker.signals.log.connect(self.log)
            worker.signals.progress.connect(self._on_unit_progress)
            worker.signals.finished.connect(self._on_unit_done)
            label = item.name if isinstance(item, Path) else f"{len(item)} files"
            self.unit_started.emit(label)
            self.pool.start(worker)

    def _emit_fine(self) -> None:
        if self._total:
            pct = 100.0 * sum(self._unit_frac.values()) / self._total
            self.fine_progress.emit(max(0.0, min(100.0, pct)))

    def _on_unit_progress(self, index: int, frac: float) -> None:
        # Ignore late ticks for an already-finished unit.
        if self._unit_frac.get(index, 0.0) < 1.0:
            self._unit_frac[index] = frac
            self._emit_fine()

    def _on_unit_done(self, result: UnitResult) -> None:
        self._done += 1
        self._unit_frac[result.index] = 1.0
        self._emit_fine()
        self._results.append(result)
        self._outputs.extend(result.outputs)
        self.unit_finished.emit(result)
        self.progress.emit(self._done, self._total)
        if self._done >= self._total:
            # Every file has reported, but the pool thread that sent the last
            # report is still finishing: Qt is about to delete that _Worker,
            # and its signals object with it, on the pool thread. Whoever
            # listens for `finished` may delete this controller at once (the
            # tool page does, and so do the tests), and the controller and the
            # worker's signals object are wired to each other. PySide runs C++
            # destructors without holding Python's lock, so the two teardowns
            # could overlap on two threads, and now and then that crashed the
            # whole app with an access violation right after a batch finished
            # (seen with lossless Compress PDF). Let the pool wind down first:
            # no work is left, so this takes milliseconds, and waitForDone lets
            # the pool thread run Python meanwhile. The bound only keeps the
            # window from freezing for good if something unforeseen holds a
            # thread up.
            self.pool.waitForDone(30_000)
            self._emit_summary()

    def _emit_summary(self) -> None:
        ok = sum(1 for r in self._results if r.ok)
        failed = sum(1 for r in self._results if not r.ok and not r.skipped)
        skipped = sum(1 for r in self._results if r.skipped)
        summary = {
            "total": self._total,
            "ok": ok,
            "failed": failed,
            "skipped": skipped,
            "elapsed": time.monotonic() - self._start_time,
            "outputs": list(self._outputs),
            "errors": [(r.label, r.message) for r in self._results
                       if not r.ok and not r.skipped],
            # Units that succeeded but couldn't do everything asked of them.
            "warned": sum(1 for r in self._results if r.ok and r.warnings),
            "warnings": [(r.label, w) for r in self._results if r.ok
                         for w in r.warnings],
            "cancelled": self._cancel.is_set(),
        }
        self.finished.emit(summary)
