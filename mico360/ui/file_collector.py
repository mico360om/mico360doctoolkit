"""Expand a set of dropped/selected paths into a de-duplicated file list.

Import has to survive whatever the user drops on it: a folder with 100k files,
a network share that disappears mid-walk, permission-denied subfolders, symlink
loops, over-long paths. Nothing here may raise — problems are counted and
reported so the caller can tell the user what was skipped, and the import always
returns whatever it could collect.
"""
from __future__ import annotations

import os
import time
from pathlib import Path

# Hard ceiling on one import. Far more than any real batch, but low enough that
# dropping a huge tree (or C:\ by accident) can't hang the UI or exhaust memory.
MAX_FILES = 20000
# Ceiling on the entries *looked at* in one import, supported or not. MAX_FILES
# only counts accepted files, so a tree of unsupported files (a source tree, a
# photo library dropped on the PDF page, a whole drive) was walked to the end.
MAX_SCANNED = 100_000
# Wall-clock budget for one import: a slow network share stops here instead of
# walking for minutes. Whatever was found so far is kept.
SCAN_SECONDS = 60.0

# System / temp clutter that lives inside folders but is never a real document:
# Office lock files ("~$report.docx" — tiny, unreadable while Word has the file
# open), Explorer/macOS metadata. Skipped silently when walking a folder.
_JUNK_NAMES = {"desktop.ini", "thumbs.db", "ehthumbs.db", ".ds_store"}


def _is_junk(name: str) -> bool:
    low = name.lower()
    return low in _JUNK_NAMES or name.startswith("~$") or name.startswith("._")


class CollectStats:
    """What happened during a collect: how many files were unsupported, how many
    were unreadable, whether the cap was hit, and whether the scan stopped
    early (too many entries, out of time, or cancelled)."""

    __slots__ = ("unsupported", "unreadable", "truncated", "scanned", "stopped")

    def __init__(self) -> None:
        self.unsupported = 0     # right there, wrong type for this tool
        self.unreadable = 0      # permission denied / vanished / bad path
        self.truncated = False   # stopped at MAX_FILES
        self.scanned = 0         # entries looked at (files + folders)
        self.stopped = ""        # "" | "scan_limit" | "time" | "cancelled"

    @property
    def stopped_early(self) -> bool:
        """True if the import didn't look at everything it was given."""
        return self.truncated or bool(self.stopped)

    def summary(self) -> str:
        """A short, user-facing note about what was skipped (empty if nothing)."""
        bits = []
        if self.unsupported:
            bits.append(f"{self.unsupported} unsupported file(s) skipped")
        if self.unreadable:
            bits.append(f"{self.unreadable} unreadable file(s) skipped")
        if self.truncated:
            bits.append(f"stopped at the {MAX_FILES:,}-file limit")
        if self.stopped == "scan_limit":
            bits.append(f"stopped scanning after {self.scanned:,} items "
                        "(the folder is too large to import whole)")
        elif self.stopped == "time":
            bits.append("stopped scanning because the folder took too long to read")
        elif self.stopped == "cancelled":
            bits.append("import cancelled")
        return "; ".join(bits)


def dedupe_key(p: Path):
    """A stable identity for de-duplication that never raises."""
    try:
        return p.resolve()
    except OSError:
        return os.path.normcase(os.path.abspath(str(p)))


def collect_entries(paths, accept: set[str], limit: int = MAX_FILES, *,
                    scan_limit: int = MAX_SCANNED,
                    time_budget: float | None = SCAN_SECONDS,
                    is_cancelled=None) -> tuple[list[tuple[Path, object]], CollectStats]:
    """Walk files and folders, returning ([(file, dedupe_key), ...], stats).

    Folders are traversed recursively. Order is preserved; duplicates removed.
    Unreadable folders/files are skipped rather than raising. The walk stops
    early, keeping what it found, after ``limit`` accepted files, after
    ``scan_limit`` entries looked at, after ``time_budget`` seconds, or once
    ``is_cancelled()`` returns True; ``stats`` says which.
    """
    accept = {e.lower() for e in accept}
    any_file = "*" in accept
    seen: set = set()
    result: list[tuple[Path, object]] = []
    stats = CollectStats()
    deadline = (time.monotonic() + time_budget) if time_budget else None

    def keep_going() -> bool:
        """Count one entry; False once the scan must stop."""
        if stats.scanned >= scan_limit:
            stats.stopped = "scan_limit"
        elif deadline is not None and time.monotonic() > deadline:
            stats.stopped = "time"
        elif is_cancelled is not None and is_cancelled():
            stats.stopped = "cancelled"
        else:
            stats.scanned += 1
        return not stats.stopped

    def add(p: Path) -> bool:
        """Returns False once the cap is reached."""
        if len(result) >= limit:
            stats.truncated = True
            return False
        if not (any_file or p.suffix.lower() in accept):
            stats.unsupported += 1
            return True
        k = dedupe_key(p)
        if k in seen:
            return True
        seen.add(k)
        result.append((p, k))
        return True

    for raw in paths:
        if not keep_going():
            return result, stats
        try:
            p = Path(raw)
            is_dir = p.is_dir()
            is_file = p.is_file()
        except OSError:          # bad path, dead network drive, name too long
            stats.unreadable += 1
            continue

        if is_dir:
            # os.walk with onerror=ignore never raises on protected folders, and
            # streams results instead of materialising the whole tree first.
            # followlinks=False keeps symlink loops from spinning forever.
            for root, dirs, files in os.walk(str(p), onerror=lambda _e: None,
                                             followlinks=False):
                if root != str(p) and not keep_going():   # each subfolder
                    return result, stats
                dirs.sort()
                for name in sorted(files):
                    if not keep_going():
                        return result, stats
                    if _is_junk(name):
                        continue
                    if not add(Path(root) / name):
                        return result, stats
        elif is_file:
            if p.name.startswith("~$"):       # an Office lock file, not the doc
                stats.unsupported += 1
                continue
            if not add(p):
                return result, stats
        else:
            stats.unreadable += 1     # vanished between drop and read
    return result, stats


def collect_files_detailed(paths, accept: set[str], limit: int = MAX_FILES,
                           **kw) -> tuple[list[Path], CollectStats]:
    """Like collect_entries, but just the files: returns (files, stats)."""
    entries, stats = collect_entries(paths, accept, limit, **kw)
    return [p for p, _k in entries], stats


def collect_files(paths, accept: set[str]) -> list[Path]:
    """Back-compatible wrapper: just the files (see collect_files_detailed)."""
    return collect_files_detailed(paths, accept)[0]
