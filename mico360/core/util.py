"""Shared helpers for processors: output-path resolution, byte formatting."""
from __future__ import annotations

import errno
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

# Output-name allocation runs on multiple QThreadPool workers writing to a shared
# directory. A plain "does it exist? then use it" is a TOCTOU race — two workers
# can pick the same free name and clobber each other. We allocate atomically:
# under a lock we *reserve* the chosen name by creating an empty placeholder
# file (O_EXCL), which the processor then overwrites. This guarantees uniqueness.
_alloc_lock = threading.Lock()


class ProcessError(Exception):
    """Raised when a processing operation fails for a user-actionable reason."""


# In a helper process (core/isolate.py) output names are handed out by the app
# itself, which tracks them for the whole batch: this then forwards the request.
_allocator = None


def set_allocator(fn) -> None:
    """Send every output-name request to ``fn(name, args, kwargs)`` instead."""
    global _allocator
    _allocator = fn


def in_helper() -> bool:
    """Whether this is a helper process working on one big file."""
    return _allocator is not None


# Office formats that are ZIP packages inside (an older or password-protected
# one is an OLE file instead, and is left for the conversion engine to judge).
_ZIP_DOCS = {".docx", ".xlsx", ".pptx", ".odt", ".ods", ".odp"}
_OLE_MAGIC = b"\xd0\xcf\x11\xe0"


def source_problem(path, any_file: bool = False) -> str:
    """Why a source file can't be processed, or "" when it looks fine.

    Checked before a tool runs, so a missing, empty or mislabelled file gets
    one clear sentence instead of whatever the PDF / image / Office library
    happens to raise. ``any_file`` is for tools that take every kind of file
    (Edit File Properties), where only "it must exist" applies.
    """
    p = Path(path)
    name = p.name
    try:
        if not p.is_file():
            return (f"'{name}' can't be found — it was moved, renamed or deleted "
                    "after you added it.")
        size = p.stat().st_size
    except OSError as exc:
        return f"'{name}' can't be opened ({exc.strerror or type(exc).__name__})."
    if any_file:
        return ""
    if size == 0:
        return f"'{name}' is empty (0 bytes), so there is nothing to process."
    ext = p.suffix.lower()
    if ext != ".pdf" and ext not in _ZIP_DOCS:
        return ""
    try:
        with open(p, "rb") as fh:
            head = fh.read(1024)
    except PermissionError:
        return (f"'{name}' can't be read — it is open in another program, or you "
                "don't have permission to open it.")
    except OSError as exc:
        return f"'{name}' can't be read ({exc.strerror or type(exc).__name__})."
    if ext == ".pdf":
        if b"%PDF-" not in head:
            return (f"'{name}' isn't a PDF inside — it is damaged, or it is another "
                    "kind of file that was renamed to .pdf.")
        return ""
    if head.startswith(_OLE_MAGIC):
        return ""
    import zipfile
    if not zipfile.is_zipfile(p):
        return (f"'{name}' isn't a valid {ext} document — it is damaged or "
                "incomplete, or it is another kind of file that was renamed.")
    return ""


def tidy_message(message: str, sources=()) -> str:
    """A failure message with the sources' full paths shortened to file names.
    Library errors quote the whole path (often with doubled backslashes), which
    buries the actual reason in the results list."""
    out = str(message)
    for s in sources or []:
        p = Path(s)
        full = str(p)
        for form in (full.replace("\\", "\\\\"), full, p.as_posix()):
            if form and form != p.name:
                out = out.replace(form, p.name)
    return out


# How the engines word "out of memory" when it isn't a Python MemoryError.
_NO_MEMORY = ("bad allocation", "bad_alloc", "malloc of", "malloc (",
              "calloc (", "realloc (", "std::bad", "cannot allocate memory",
              "not enough memory")


def resource_problem(exc: BaseException, subject: str) -> str:
    """One plain sentence when *exc* means the computer ran out of memory or disk
    space, or the image is over the pixel limit; "" for any other error."""
    text = f"{type(exc).__name__}: {exc}".lower()
    if isinstance(exc, MemoryError) or any(k in text for k in _NO_MEMORY):
        return (f"{subject} is too large to process with the memory available. "
                "Close other apps, or try a lower quality setting.")
    if (getattr(exc, "errno", None) == errno.ENOSPC
            or getattr(exc, "winerror", None) in (39, 112)
            or "no space left" in text or "not enough space on the disk" in text):
        return (f"The disk filled up while working on {subject}. Free up space or "
                "pick another output folder, then try again.")
    if "too large for x265" in text:
        return (f"{subject} has too many pixels for HEIC, which holds at most 142 "
                "megapixels. Choose another format, or resize the image first.")
    if "decompressionbomb" in text or "overly large image" in text \
            or "could be decompression bomb" in text:
        return f"{subject} has too many pixels to process safely."
    return ""


def explain_failure(exc: BaseException, sources=()) -> str:
    """A plain-language reason for a known kind of technical failure, or ""
    when the error isn't one we recognise (the caller then reports it as
    unexpected). Lets a locked, damaged or vanished file read as that, rather
    than as "ValueError: document closed or encrypted"."""
    names = [Path(s).name for s in (sources or [])]
    raw = str(exc)
    named = next((n for n in names if n and n in raw), None)
    if named or len(names) == 1:
        subject = f"'{named or names[0]}'"
    else:
        subject = "One of the files"
    text = f"{type(exc).__name__}: {raw}".lower()
    if isinstance(exc, FileNotFoundError):
        return (f"{subject} can't be found — it was moved, renamed or deleted "
                "after you added it.")
    if isinstance(exc, PermissionError) or "permission denied" in text:
        return (f"{subject} can't be read or written — it is open in another "
                "program, or you don't have permission for that folder.")
    why = resource_problem(exc, subject)
    if why:
        return why
    # MuPDF's "compression bomb detected": a stream unpacks to far more data
    # than expected. The usual harmless cause is repaired on opening (see
    # core/pdf_open.py); this is for any other kind.
    if "compression bomb" in text:
        return (f"{subject} contains an image or page data that unpacks to an "
                "unusually large size, so the PDF engine refused to read it. "
                "Save or print it to a new PDF from the program that made it, "
                "then try again.")
    if "password" in text or "encrypted" in text:
        return (f"{subject} is password-protected. Remove the password first "
                "(Protect PDF → Remove the password), then try again.")
    if any(k in text for k in ("is no pdf", "filedataerror", "emptyfileerror",
                               "failed to open file", "broken document",
                               "cannot open broken", "no objects found")):
        return (f"{subject} isn't a valid PDF — it is damaged, or it is another "
                "kind of file that was renamed to .pdf.")
    if any(k in text for k in ("unidentifiedimageerror", "cannot identify image",
                               "image file is truncated", "broken data stream",
                               "broken png", "not a jpeg")):
        return (f"{subject} isn't a valid image — it is damaged or incomplete, "
                "or it is another kind of file that was renamed.")
    if "badzipfile" in text or "not a zip file" in text or "packagenotfound" in text:
        return (f"{subject} isn't a valid Office document — it is damaged or "
                "incomplete.")
    return ""


# Outputs handed out to the unit running on the current worker thread, so the
# engine can undo a failed / cancelled unit completely: remove every file it
# started (a half-written PDF or a 0-byte placeholder with a real-looking name
# is worse than no file at all) and put back any file it was about to replace.
_tls = threading.local()

# Suffix of the hidden copy an "Overwrite same-named files" target is moved to
# while its unit runs. Put back if the unit fails, deleted once it succeeds.
BACKUP_SUFFIX = ".mico-bak"


def _norm(path) -> str:
    """A comparable form of *path*: absolute, links resolved, case-folded where
    the file system ignores case."""
    try:
        return os.path.normcase(os.path.realpath(str(path)))
    except (OSError, ValueError):
        return os.path.normcase(os.path.abspath(str(path)))


def _name_key(path) -> str:
    """A comparable form of an output name this module hands out, computed
    without touching the disk. :func:`_norm` resolves the path through the file
    system, and on Windows that can briefly give a different answer (a long-
    path prefix) while another thread deletes and re-creates that very file
    — MuPDF does so when it saves — so a claim could go unrecognised."""
    return os.path.normcase(os.path.abspath(str(path)))


# Output names a unit is still writing, in any batch: none may be handed out
# again — not even with "Overwrite same-named files" on — until that unit has
# committed or rolled back, so two batches at once can't take over (and lose)
# each other's half-written files. Guarded by _inflight_lock.
_inflight: set[str] = set()
_inflight_lock = threading.Lock()


def _is_inflight(path) -> bool:
    with _inflight_lock:
        return _name_key(path) in _inflight


def _file_key(path):
    """(device, inode) of an existing file, to spot the same file reached by a
    different name (a hard link, a short 8.3 name…). None when unknown."""
    try:
        st = os.stat(str(path))
    except (OSError, ValueError):
        return None
    return (st.st_dev, st.st_ino) if st.st_ino else None


class OutputGuard:
    """What one batch must never write over, consulted whenever an output name
    is handed out: the batch's own input files, and every output name already
    handed out in this batch (so with "Overwrite same-named files" on, two
    same-named inputs from different folders can't overwrite each other's
    result — the second gets a numbered name instead)."""

    def __init__(self, inputs=()):
        self._raw = [Path(p) for p in (inputs or [])]
        self._inputs: set[str] | None = None   # resolved lazily, off the GUI thread
        self._keys: set = set()
        self._claimed: set[str] = set()
        self._lock = threading.Lock()

    def _ensure(self) -> None:
        with self._lock:
            if self._inputs is not None:
                return
            self._inputs = {_norm(p) for p in self._raw}
            self._keys = {k for k in (_file_key(p) for p in self._raw) if k}

    def is_input(self, path) -> bool:
        self._ensure()
        if _norm(path) in self._inputs:
            return True
        if self._keys:
            k = _file_key(path)
            return k is not None and k in self._keys
        return False

    def is_claimed(self, path) -> bool:
        with self._lock:
            return _name_key(path) in self._claimed

    def claim(self, path) -> None:
        with self._lock:
            self._claimed.add(_name_key(path))

    def folder_problem(self, folder) -> str:
        """:func:`output_folder_problem` for *folder*, checked once per batch
        (an offline network share can take ~20 s to time out)."""
        key = _norm(folder)
        with self._lock:
            known = getattr(self, "_folders", None)
            if known is None:
                known = self._folders = {}
            if key in known:
                return known[key]
        why = output_folder_problem(folder)
        with self._lock:
            self._folders[key] = why
        return why


def output_folder_problem(folder) -> str:
    """One plain sentence when *folder* can't be used for output, "" when it
    can. Creates it when missing. A typo'd drive, an offline network share or
    a file in the way is then reported as the output folder's problem, instead
    of surfacing later as "the input file can't be found" or an unexpected
    error."""
    p = Path(folder)
    try:
        p.mkdir(parents=True, exist_ok=True)
    except FileExistsError:
        return (f"The output folder '{p}' can't be created: a file is in the way. "
                "Pick another output folder.")
    except PermissionError:
        return (f"You don't have permission to create the output folder '{p}'. "
                "Pick another output folder.")
    except OSError as exc:
        return (f"The output folder '{p}' can't be reached — the drive or network "
                f"location isn't available ({exc.strerror or exc}). Reconnect it or "
                "pick another output folder.")
    if not p.is_dir():
        return f"The output folder '{p}' isn't a folder. Pick another output folder."
    return ""


def begin_reservations(guard: OutputGuard | None = None, owner=None) -> None:
    """Start tracking the outputs handed out on this thread (engine, per unit).
    *guard* knows the batch's inputs and the names already handed out; *owner*
    (the batch's cancel Event) tags helper processes so that cancelling one
    batch stops only that batch's helpers."""
    _tls.paths = []
    _tls.backups = {}
    _tls.dirs = []
    _tls.guard = guard
    _tls.owner = owner
    _tls.inflight = []


def end_reservations() -> None:
    """Stop tracking on this thread (after a commit or a rollback), and free
    the names this unit was writing for other units to use."""
    held = getattr(_tls, "inflight", None) or []
    if held:
        with _inflight_lock:
            for key in held:
                _inflight.discard(key)
    _tls.inflight = []
    _tls.paths = None
    _tls.backups = {}
    _tls.dirs = []
    _tls.guard = None
    _tls.owner = None


def _tracking() -> bool:
    return getattr(_tls, "paths", None) is not None


def _track(path: Path) -> None:
    tracked = getattr(_tls, "paths", None)
    if tracked is not None and path not in tracked:
        tracked.append(path)
    if tracked is not None:
        key = _name_key(path)
        with _inflight_lock:
            _inflight.add(key)
        held = getattr(_tls, "inflight", None)
        if held is None:
            held = _tls.inflight = []
        held.append(key)
    guard = getattr(_tls, "guard", None)
    if guard is not None:
        guard.claim(path)


def _track_dir(d: Path) -> None:
    dirs = getattr(_tls, "dirs", None)
    if dirs is not None and _tracking():
        dirs.append(d)


def _force_unlink(path) -> bool:
    """Delete a file, clearing a read-only flag if that is what stops it."""
    try:
        os.unlink(str(path))
        return True
    except FileNotFoundError:
        return True
    except PermissionError:
        try:
            import stat
            os.chmod(str(path), stat.S_IWRITE | stat.S_IREAD)
            os.unlink(str(path))
            return True
        except OSError:
            return False
    except OSError:
        return False


def _backup_name(path: Path) -> Path:
    cand = path.parent / f".{path.name}{BACKUP_SUFFIX}"
    i = 1
    while os.path.lexists(cand):
        cand = path.parent / f".{path.name}.{i}{BACKUP_SUFFIX}"
        i += 1
    return cand


def _warn(msg: str, *args) -> None:
    from mico360.logging_setup import get_logger
    get_logger("mico360.util").warning(msg, *args)


def _restore_backup(path: Path, bak: Path) -> None:
    try:
        if os.path.lexists(path):
            _force_unlink(path)
        os.replace(str(bak), str(path))
        _journal_update(remove=bak)
    except OSError as exc:
        _warn("couldn't restore %s from %s: %s", path, bak.name, exc)


# A hard kill or a native crash in the middle of a unit skips its rollback: the
# file it was replacing then sits only in its hidden backup, with a 0-byte or
# half-written file under its name. The backups in flight are listed in a small
# journal beside the settings file, and the next start puts them back.
_JOURNAL_NAME = "pending-backups.json"
_journal_lock = threading.RLock()


def _journal_file() -> Path | None:
    try:
        from mico360.config import settings
        return Path(settings.file_path()).with_name(_JOURNAL_NAME)
    except Exception:
        return None


def _journal_read(jf: Path) -> list:
    import json
    try:
        entries = json.loads(jf.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [e for e in entries if isinstance(e, dict)] if isinstance(entries, list) else []


def _journal_write(jf: Path, entries: list) -> None:
    import json
    try:
        if entries:
            tmp = jf.with_name(jf.name + ".tmp")
            tmp.write_text(json.dumps(entries), encoding="utf-8")
            os.replace(str(tmp), str(jf))
        elif os.path.lexists(jf):
            os.unlink(str(jf))
    except OSError as exc:
        _warn("couldn't update %s: %s", jf, exc)


def _journal_update(add=None, remove=None) -> None:
    """Record a backup about to be made (``add`` = (path, backup)), or forget
    one that was put back or is no longer needed (``remove`` = backup)."""
    jf = _journal_file()
    if jf is None:
        return
    with _journal_lock:
        entries = _journal_read(jf)
        if remove is not None:
            entries = [e for e in entries if e.get("bak") != str(remove)]
        if add is not None:
            entries.append({"path": str(add[0]), "bak": str(add[1])})
        _journal_write(jf, entries)


INTERRUPTED_MARK = " (interrupted run)"


def _make_way(path: Path) -> bool:
    """Clear *path* for the file that is being put back, without destroying
    what is there now. An empty file is the interrupted run's placeholder and is
    deleted. Anything else is usually that run's half-written output, but it
    could just as well be a file the user saved under that name since, and the
    two can't be told apart: it is kept beside it as 'name (interrupted
    run).ext'. False when the name couldn't be cleared."""
    if not os.path.lexists(path):
        return True
    try:
        if os.path.isfile(path) and os.path.getsize(path) == 0:
            return _force_unlink(path)
        keep = path.with_name(f"{path.stem}{INTERRUPTED_MARK}{path.suffix}")
        i = 2
        while os.path.lexists(keep):
            keep = path.with_name(f"{path.stem}{INTERRUPTED_MARK} ({i}){path.suffix}")
            i += 1
        os.replace(str(path), str(keep))
        _warn("kept what was under %s as %s", path, keep.name)
        return True
    except OSError as exc:
        _warn("couldn't clear %s to put its earlier version back: %s", path, exc)
        return False


def recover_interrupted_backups() -> int:
    """Put back the files an interrupted run (the app killed, or crashed, while
    a unit was replacing them) left only in their hidden backup. Call once at
    start-up, before any batch runs. Returns how many were put back. Nothing
    that is found under a file's name is deleted, see :func:`_make_way`."""
    jf = _journal_file()
    if jf is None or not os.path.lexists(jf):
        return 0
    restored = 0
    with _journal_lock:
        for e in _journal_read(jf):
            path, bak = Path(str(e.get("path", ""))), Path(str(e.get("bak", "")))
            if not e.get("bak") or not os.path.lexists(bak):
                continue
            if not _make_way(path):
                continue                     # stays in the journal for the next start
            _restore_backup(path, bak)
            if not os.path.lexists(bak):
                restored += 1
                _warn("put back %s, which an interrupted run had been replacing", path)
        # Keep only what couldn't be put back (a drive that isn't there now…).
        _journal_write(jf, [e for e in _journal_read(jf)
                            if e.get("bak") and os.path.lexists(str(e["bak"]))])
    return restored


def commit_reservations(outputs=()) -> None:
    """The unit succeeded: the files it replaced aren't needed any more, so
    their backups are deleted. A replace target that was never written (still
    empty and not a reported output) gets its original file back instead."""
    reported = {_norm(o) for o in (outputs or [])}
    for path, bak in list((getattr(_tls, "backups", None) or {}).items()):
        if is_nonempty(path) or _norm(path) in reported:
            if not _force_unlink(bak):
                _warn("couldn't remove the backup %s", bak)
            # Forget it either way: the new file is the one to keep now.
            _journal_update(remove=bak)
        else:
            _restore_backup(path, bak)
    _tls.backups = {}
    _tls.dirs = []
    if _tracking():
        _tls.paths = []


def rollback_reservations() -> int:
    """The unit failed or was cancelled: delete EVERY output it started, whole
    or partial, put back the files it was about to replace, and remove output
    subfolders it created if they are now empty. Returns how many files were
    removed. Safe to call more than once."""
    removed = 0
    for p in getattr(_tls, "paths", None) or []:
        try:
            if os.path.lexists(p) and not os.path.isdir(p) and _force_unlink(p):
                removed += 1
        except OSError:
            pass
    for path, bak in list((getattr(_tls, "backups", None) or {}).items()):
        _restore_backup(path, bak)
    for d in reversed(getattr(_tls, "dirs", None) or []):
        try:
            d.rmdir()                      # only succeeds if it is empty
        except OSError:
            pass
    _tls.backups = {}
    _tls.dirs = []
    if _tracking():
        _tls.paths = []
    return removed


def discard_empty_reservations() -> int:
    """Delete this thread's reserved placeholders that are still empty (kept
    for callers of the older API — the engine uses :func:`rollback_reservations`).
    Returns how many were removed."""
    removed = 0
    backups = getattr(_tls, "backups", None) or {}
    for p in getattr(_tls, "paths", None) or []:
        try:
            if p.exists() and p.stat().st_size == 0:
                p.unlink()
                removed += 1
                if p in backups:
                    _restore_backup(p, backups.pop(p))
        except OSError:
            pass
    for bak in backups.values():
        _force_unlink(bak)
        _journal_update(remove=bak)
    _tls.backups = {}
    if _tracking():
        _tls.paths = []
    return removed


def is_nonempty(path) -> bool:
    """True if *path* exists and has content (a reserved placeholder is 0 bytes,
    so ``exists()`` alone can't tell "produced" from "never written")."""
    try:
        return Path(path).stat().st_size > 0
    except OSError:
        return False


def _reserve(path: Path) -> bool:
    """Atomically create *path* as an empty placeholder. False if it exists."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.close(fd)
        _track(path)
        return True
    except FileExistsError:
        return False
    except OSError:
        # Fall back to a non-atomic check if the FS rejects O_EXCL.
        if path.exists():
            return False
        _track(path)
        return True


def _take_over(path: Path) -> bool:
    """Claim *path* for "Overwrite same-named files" inside a tracked unit:
    move the file already there aside to a hidden backup (put back if the unit
    fails, deleted once it succeeds), then reserve the name. False when the
    name can't be taken (a folder, or a file another program holds open)."""
    bak = None
    try:
        if os.path.lexists(path):
            if os.path.isdir(path):
                return False
            bak = _backup_name(path)
            # Journal first: a crash right after the move must still find it.
            _journal_update(add=(path, bak))
            os.replace(str(path), str(bak))
    except OSError:
        if bak is not None:
            _journal_update(remove=bak)
        return False
    if _reserve(path):
        if bak is not None:
            _tls.backups[path] = bak
        return True
    if bak is not None:
        _restore_backup(path, bak)
    return False


def unique_path(path: Path, overwrite: bool) -> Path:
    """Return ``path`` or, if it exists and overwrite is off, a ' (n)' variant.

    Reserves the chosen name atomically so parallel workers never collide.
    Inside a batch (see :func:`begin_reservations`) an output never lands on
    one of the batch's input files or on a name already handed out in the
    same batch — even with *overwrite* on, such a name gets the ' (n)' variant
    — and an existing file is only really replaced once its unit succeeds.
    """
    if _allocator is not None:
        return _allocator("unique_path", (path, overwrite), {})
    path = Path(path)
    stem, suffix, parent = path.stem, path.suffix, path.parent
    guard = getattr(_tls, "guard", None)
    with _alloc_lock:
        if overwrite:
            if not _tracking():
                return path                # a direct call outside the engine
            blocked = (_is_inflight(path) or guard is not None
                       and (guard.is_input(path) or guard.is_claimed(path)))
            if not blocked and _take_over(path):
                return path
        elif not _is_inflight(path) and _reserve(path):
            return path
        i = 1
        while True:
            cand = parent / f"{stem} ({i}){suffix}"
            if not _is_inflight(cand) and _reserve(cand):
                return cand
            i += 1


def gil_enabled() -> bool:
    """False only on a free-threaded ("no-GIL") Python with the GIL off.

    PyMuPDF (fitz) holds the GIL for the whole of each call in the builds we
    ship, so batch workers and GUI previews can never be inside MuPDF at the
    same moment. Without the GIL that guarantee is gone — the engine checks
    this and runs one file at a time instead."""
    probe = getattr(sys, "_is_gil_enabled", None)
    try:
        return True if probe is None else bool(probe())
    except Exception:
        return True


def unique_dir(base: Path) -> Path:
    """Create and return *base* as a fresh directory, or a ' (n)' variant if it
    already exists — so per-source output subfolders never collide."""
    if _allocator is not None:
        return _allocator("unique_dir", (base,), {})
    with _alloc_lock:
        try:
            base.mkdir(parents=True, exist_ok=False)
            _track_dir(base)
            return base
        except FileExistsError:
            pass
        i = 1
        while True:
            cand = base.parent / f"{base.name} ({i})"
            try:
                cand.mkdir(parents=True, exist_ok=False)
                _track_dir(cand)
                return cand
            except FileExistsError:
                i += 1


def build_output_path(
    src: Path,
    out_dir: Path,
    new_suffix: str,
    *,
    name_suffix: str = "",
    overwrite: bool = False,
    numbered: bool = False,
) -> Path:
    """Compute an output path inside *out_dir* for a given source file.

    new_suffix: target extension, e.g. ".pdf" (leading dot required).
    name_suffix: text inserted before the extension, e.g. "_compressed".
    numbered:   when True (used for "save next to the original files"), keep the
                original name and append " (n)" with the smallest free n >= 1 —
                e.g. ``report (1).pdf`` — so the original is never overwritten and
                no descriptive suffix is added. ``name_suffix`` is ignored.

    The chosen name is reserved atomically (parallel-worker safe).
    """
    if _allocator is not None:
        return _allocator("build_output_path", (src, out_dir, new_suffix), {
            "name_suffix": name_suffix, "overwrite": overwrite, "numbered": numbered})
    out_dir.mkdir(parents=True, exist_ok=True)
    if numbered:
        with _alloc_lock:
            i = 1
            while True:
                cand = out_dir / f"{src.stem} ({i}){new_suffix}"
                if not _is_inflight(cand) and _reserve(cand):
                    return cand
                i += 1
    target = out_dir / f"{src.stem}{name_suffix}{new_suffix}"
    if _same_file(target, src):
        # Never hand back the SOURCE itself as the output: e.g. converting a
        # JPEG to JPEG into its own folder with Overwrite on would silently
        # replace the original with the re-encoded copy.
        target = out_dir / f"{src.stem}_new{new_suffix}"
    return unique_path(target, overwrite)


def _same_file(a, b) -> bool:
    try:
        if _norm(a) == _norm(b):
            return True
        ka = _file_key(a)
        return ka is not None and ka == _file_key(b)
    except Exception:
        return False


def human_size(num_bytes: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if abs(num_bytes) < 1024.0:
            return f"{num_bytes:3.1f} {unit}"
        num_bytes /= 1024.0
    return f"{num_bytes:.1f} TB"


def size_change(before: float, after: float) -> str:
    """How a file's size changed, in words: "90% smaller", "4% larger" or
    "same size". (A signed "+90%" read as if the file had grown.)"""
    if not before:
        return "same size"
    pct = round((1 - after / before) * 100)
    if pct > 0:
        return f"{pct}% smaller"
    if pct < 0:
        return f"{-pct}% larger"
    return "same size"


# =========================================================================
# Low-resource guards: disk space + memory-aware concurrency
# =========================================================================
# Headroom kept free on the output volume so a job doesn't fill the disk to the
# brim (leaving room for the OS, temp files and filesystem metadata). Kept small
# so it never blocks a modest job on a low-storage device — the check adds this
# to the input size, and most tools produce output no larger than their input.
DISK_MARGIN = 20 * 1024 * 1024        # 20 MB


def free_disk_bytes(path) -> int | None:
    """Free bytes on the volume that would hold *path* (walking up to the first
    existing ancestor). None if it can't be determined."""
    import shutil
    try:
        p = Path(path)
        for _ in range(40):
            if p.exists():
                break
            if p.parent == p:
                break
            p = p.parent
        return int(shutil.disk_usage(str(p)).free)
    except Exception:
        return None


def require_free_space(out_dir, need_bytes: int, label: str = "") -> None:
    """Raise ProcessError if the output volume has less than *need_bytes* free
    (plus a safety margin). A no-op when free space can't be measured, so it
    never blocks work on exotic filesystems."""
    free = free_disk_bytes(out_dir)
    if free is None:
        return
    need = int(need_bytes) + DISK_MARGIN
    if free < need:
        what = f" for {label}" if label else ""
        raise ProcessError(
            f"Not enough free disk space{what}: about {human_size(need)} is "
            f"needed but only {human_size(free)} is free on the output drive. "
            f"Free up space or pick another output folder.")


def _win_mem_status():
    """The Win32 MEMORYSTATUSEX struct, or None off Windows / on failure."""
    if not sys.platform.startswith("win"):
        return None
    try:
        import ctypes

        class _MemStatus(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        m = _MemStatus()
        m.dwLength = ctypes.sizeof(_MemStatus)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m)):
            return m
    except Exception:
        return None
    return None


def available_memory_bytes() -> int | None:
    """Best-effort *available* RAM in bytes (no third-party deps). On Windows
    never more than the system will still hand out: with other apps' reservations
    counted, a PC with 45 GB of free RAM could refuse anything over 27 GB.
    None if it can't be determined — notably on macOS, where the OS keeps most
    RAM as reclaimable cache so a cheap "free" reading is misleading; callers
    fall back to :func:`total_memory_bytes` there."""
    try:
        m = _win_mem_status()
        if m is not None:
            return int(min(m.ullAvailPhys, m.ullAvailPageFile))
        names = getattr(os, "sysconf_names", {})
        if "SC_AVPHYS_PAGES" in names and "SC_PAGE_SIZE" in names:   # Linux
            return int(os.sysconf("SC_AVPHYS_PAGES") * os.sysconf("SC_PAGE_SIZE"))
    except Exception:
        return None
    return None


def total_memory_bytes() -> int | None:
    """Best-effort *total* physical RAM in bytes (no third-party deps). Works on
    Windows, macOS and Linux. None if it can't be determined."""
    try:
        m = _win_mem_status()
        if m is not None:
            return int(m.ullTotalPhys)
        names = getattr(os, "sysconf_names", {})
        if "SC_PHYS_PAGES" in names and "SC_PAGE_SIZE" in names:     # macOS + Linux
            return int(os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE"))
    except Exception:
        return None
    return None


def auto_worker_count(cpu: int | None = None, avail_mem_bytes: int | None = -1,
                      per_worker_bytes: int = 1_100_000_000,
                      hard_max: int = 8) -> int:
    """Pick a sensible worker count for parallel file processing, scaling down
    on low-RAM machines so heavy tools (OCR, big PDFs/images) don't thrash or
    hit MemoryError. Never returns less than 1.

    ``avail_mem_bytes`` defaults to a live reading; pass an explicit value (or
    None to skip the RAM cap) in tests.
    """
    cpu = cpu or os.cpu_count() or 4
    n = min(max(1, cpu - 1), hard_max)
    if avail_mem_bytes == -1:                       # auto-detect
        mem = available_memory_bytes()
        if mem is None:                             # macOS has no cheap "avail"
            mem = total_memory_bytes()              # → scale by total RAM instead
    else:
        mem = avail_mem_bytes
    if mem is not None and mem > 0:
        n = min(n, max(1, int(mem // per_worker_bytes)))
    return max(1, n)


# Helper processes (Ghostscript, LibreOffice…) currently running, each mapped
# to the batch that started it (its cancel Event, or None outside a batch), so
# Cancel stops only that batch's helpers and closing the window stops them all
# instead of waiting for a multi-minute conversion to finish on its own.
_children: dict = {}
_children_lock = threading.Lock()


def register_child(proc, owner=None) -> None:
    """Let :func:`terminate_child_processes` stop *proc*, started for *owner*."""
    with _children_lock:
        _children[proc] = owner


def unregister_child(proc) -> None:
    with _children_lock:
        _children.pop(proc, None)


def _removed(folder: Path, seconds: float) -> bool:
    end = time.monotonic() + seconds
    while True:
        shutil.rmtree(folder, ignore_errors=True)
        if not folder.exists():
            return True
        if time.monotonic() > end:
            return False
        time.sleep(0.05)


def remove_folder(folder: Path) -> None:
    """Delete the *folder* a child process worked in. Windows frees the files of
    a process that was ended a moment late, so this tries for a second, then
    goes on in the background."""
    if not _removed(folder, 1.0):
        threading.Thread(target=_removed, args=(folder, 60.0), daemon=True).start()


def run_subprocess(cmd: list[str], timeout: int = 600, owner=None,
                   temp: Path | None = None) -> subprocess.CompletedProcess:
    """Run a child process without flashing a console window on Windows. Its
    temporary files go to the folder *temp*, if given.

    The process is registered under *owner* — by default the batch running on
    this thread (see :func:`begin_reservations`) — for
    :func:`terminate_child_processes`."""
    if owner is None:
        owner = getattr(_tls, "owner", None)
    creationflags = 0
    startupinfo = None
    if sys.platform.startswith("win"):
        creationflags = 0x08000000  # CREATE_NO_WINDOW
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        creationflags=creationflags,
        startupinfo=startupinfo,
        env=dict(os.environ, TEMP=str(temp), TMP=str(temp), TMPDIR=str(temp)) if temp else None,
    )
    register_child(proc, owner)
    # Cancelled while this helper was being launched: the cancel sweep may
    # already have run, so stop it here rather than let it run to the end.
    is_set = getattr(owner, "is_set", None)
    if is_set is not None and is_set():
        try:
            proc.kill()
        except OSError:
            pass
    try:
        try:
            out, err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            raise
    finally:
        unregister_child(proc)
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)


def terminate_child_processes(owner=None) -> int:
    """Stop helper processes started by :func:`run_subprocess`: only those of
    the batch *owner* (used when one batch is cancelled — other tool pages may
    be running batches of their own), or every one when *owner* is None (used
    when the window closes). Returns how many were hit."""
    with _children_lock:
        procs = [p for p, o in _children.items() if owner is None or o is owner]
    n = 0
    for p in procs:
        try:
            if p.poll() is None:
                p.kill()
                n += 1
        except OSError:
            pass
    return n


def discard_reservations() -> int:
    """Delete EVERY output this thread's unit reserved, whole or partial, and
    put back any file it was replacing (see :func:`rollback_reservations`)."""
    return rollback_reservations()
