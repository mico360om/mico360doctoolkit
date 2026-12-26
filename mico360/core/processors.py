"""Processing functions for every tool.

Each function has one of two signatures:

  per-file   : fn(src: Path, out_dir: Path, opt: dict, report) -> list[Path]
  aggregate  : fn(srcs: list[Path], out_dir: Path, opt: dict, report) -> list[Path]

``report(msg)`` writes a line to the activity log. Functions raise
``ProcessError`` with a user-readable message on failure.
"""
from __future__ import annotations

import math
import os
import subprocess
import threading
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Callable

from mico360.logging_setup import get_logger
from mico360.core.deps import find_ghostscript
from mico360.core.engines import ensure_libreoffice
# Every input PDF is opened with open_pdf, not fitz.open: it repairs large
# images that MuPDF would otherwise refuse as a "compression bomb".
from mico360.core.pdf_open import open_pdf, repair_overlong_images
from mico360.core.util import (
    ProcessError,
    _same_file,
    available_memory_bytes,
    build_output_path,
    human_size,
    size_change,
    in_helper,
    register_child,
    remove_folder,
    is_nonempty,
    resource_problem,
    run_subprocess,
    unique_dir,
    unique_path,
    unregister_child,
)

log = get_logger("mico360.processors")

Report = Callable[[str], None]

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff",
              ".heic", ".heif"}

# Teach Pillow to read/write HEIC/HEIF (Apple photos). Registered once at import;
# a harmless no-op if the optional plugin isn't installed.
try:
    import pillow_heif as _pillow_heif
    _pillow_heif.register_heif_opener()
except Exception:  # pragma: no cover - optional dependency
    pass


def _clampi(value, lo: int, hi: int, default: int) -> int:
    """Coerce *value* to an int within [lo, hi]. Guards against out-of-range
    numbers that bypass the UI spinboxes (e.g. a hand-edited settings file)."""
    try:
        return max(lo, min(hi, int(value)))
    except (TypeError, ValueError):
        return default


def _progress(report: Report, current: int, total: int) -> None:
    """Report fine-grained progress within a unit, if the caller supports it.

    The engine's report callable carries a ``.progress`` attribute; plain test
    callbacks don't, so we degrade gracefully to a no-op."""
    fn = getattr(report, "progress", None)
    if fn is not None:
        try:
            fn(current, total)
        except Exception:  # pragma: no cover - never let progress break a job
            pass


def _progress_frac(report: Report, frac: float) -> None:
    """Report a 0..1 completion fraction within a unit (degrades to a no-op).
    Lets one operation map its progress into a sub-range of the unit's bar."""
    fn = getattr(report, "progress", None)
    if fn is not None:
        try:
            fn(int(max(0.0, min(1.0, frac)) * 1000), 1000)
        except Exception:  # pragma: no cover
            pass


def _second_half(report: Report) -> Report:
    """*report* for the second of two steps: its progress moves the bar from
    the middle to the end."""
    def half(message):
        report(message)
    half.progress = lambda current, total: _progress_frac(report, 0.5 + current / total / 2)
    for name in ("cancelled", "warn"):
        if hasattr(report, name):
            setattr(half, name, getattr(report, name))
    return half


def _check_cancel(report: Report) -> None:
    """Raise ProcessError('Cancelled') if the user cancelled the batch — lets
    long per-page loops stop promptly instead of running to completion."""
    fn = getattr(report, "cancelled", None)
    if fn is not None and fn():
        raise ProcessError("Cancelled")


# =========================================================================
# PDF compression
# =========================================================================
# Ghostscript distiller presets keyed by our Low/Medium/High compression labels.
_GS_PRESET = {"low": "/printer", "medium": "/ebook", "high": "/screen"}
# Target image resolution / JPEG quality used by the built-in PyMuPDF fallback
# so the Low/Medium/High choice produces meaningfully different sizes even when
# Ghostscript is unavailable.
_FALLBACK_DPI = {"low": 200, "medium": 130, "high": 90}
_FALLBACK_QUALITY = {"low": 80, "medium": 60, "high": 45}


def _cant_read(src: Path, exc: BaseException, verb: str = "read") -> ProcessError:
    """The error for a file a library couldn't take: too little memory, a full
    disk or too many pixels is said plainly (a MemoryError has no text at all,
    which gave "Couldn't read 'x' ()"), anything else keeps the library's reason."""
    why = resource_problem(exc, f"'{src.name}'")
    return ProcessError(why or f"Couldn't {verb} '{src.name}' ({exc}).")


def _unreadable_pdf(src: Path, exc: BaseException) -> ProcessError:
    """The error for a PDF that can't be read: a locked one says so and how to
    unlock it, anything else keeps the library's reason."""
    why = resource_problem(exc, f"'{src.name}'")
    if why:
        return ProcessError(why)
    if "decrypt" in f"{type(exc).__name__} {exc}".lower():
        return ProcessError(
            f"'{src.name}' is password-protected. Remove the password first "
            "(Protect PDF → Remove the password), then try again.")
    return ProcessError(f"Couldn't read '{src.name}' — it may be corrupt or "
                        f"password-protected ({exc}).")


def _require_readable_pdf(src: Path) -> None:
    """Fail fast with a friendly message when a PDF can't be opened.

    PyMuPDF raises technical errors (``FileDataError: Failed to open file …``)
    for corrupt or password-protected files. Tools that read with pypdf get a
    clear message from :func:`_open_reader`; this gives the PyMuPDF-based paths
    the same courtesy instead of surfacing library jargon to the user."""
    import fitz
    try:
        doc = fitz.open(str(src))
    except Exception as exc:
        raise _unreadable_pdf(src, exc)
    try:
        if getattr(doc, "needs_pass", False):
            raise ProcessError(f"'{src.name}' is password-protected. Remove the "
                               "password first, then try again.")
    finally:
        doc.close()


# MuPDF looks for duplicate objects (garbage=3 / 4) by comparing each object with
# every other one: 10,000 small streams of one length took 36 s, and every tool that
# saves this way froze on a drawing or tagged document with many more. Up to this
# many objects the search is always quick enough.
_DEDUPE_FREELY = 2000


def _save_pdf(doc, out, garbage: int, **options) -> None:
    """``doc.save(out, garbage=..., **options)``, with the search for duplicate
    objects left out when it would find little or take too long."""
    if doc.xref_length() > _DEDUPE_FREELY and not _dedupe_pays(doc, garbage):
        doc.save(str(out), garbage=2, **options)
        # clean=True rewrote the contents in *doc* too, which can make objects alike.
        if not options.pop("clean", False) or not _dedupe_pays(doc, garbage):
            return
    doc.save(str(out), garbage=garbage, **options)


def _dedupe_pays(doc, garbage: int) -> bool:
    """Whether MuPDF's search would make this file at least 1% smaller within
    about a minute (3 s in the app itself, where it would hold up the window)."""
    import hashlib
    from collections import Counter
    seen: set = set()
    alike: Counter = Counter()       # dictionary -> different streams that have it
    n, size, spare, pairs = doc.xref_length(), 0, 0, 0
    limit = 60 if in_helper() else 3
    for xref in range(1, n):
        try:
            text = doc.xref_object(xref, compressed=True).encode("utf-8", "replace")
            data = doc.xref_stream_raw(xref) if doc.xref_is_stream(xref) else None
        except Exception:
            continue
        size += len(text) + len(data or b"")
        head = hashlib.md5(text, usedforsecurity=False).digest()
        key = head if data is None else head + hashlib.md5(
            data, usedforsecurity=False).digest()
        if key not in seen:
            seen.add(key)
            if data is not None and garbage >= 4:
                pairs += alike[head]
                alike[head] += 1
            # Measured: 0.04 us to tell two objects apart, 0.7 us when only their
            # data differs.
            if n * len(seen) * 4e-8 + pairs * 7e-7 > limit:
                return False
        elif data is None or garbage >= 4:     # 3 never compares stream data
            spare += len(text) + len(data or b"")
    return spare * 100 >= size


def _allow_big_pdfs(*sizes: int) -> None:
    """Let pypdf read files of *sizes* bytes.

    pypdf stops at any stream of over 75 MB and any list of over 100,000 items,
    to protect servers from hostile uploads. Here the file is the user's own,
    and the limit did harm: a PDF with one bigger image failed, and Merge, Split,
    Extract and Protect quietly left out a bigger attachment. No stream or list
    can be larger than the file it is in, so that is the limit instead."""
    size = max(sizes, default=0)
    try:
        from pypdf import overwrite_configuration
        from pypdf._configuration import Configuration
    except ImportError:                      # an older pypdf: module constants
        from pypdf import filters
        old = getattr(filters, "MAX_DECLARED_STREAM_LENGTH", None)
        if old is not None and old < size:
            filters.MAX_DECLARED_STREAM_LENGTH = size
        return
    base = Configuration()
    want = {"maximum_declared_stream_length": size, "array_maximum_element_count": size // 2,
            "dictionary_maximum_element_count": size // 4,
            "page_tree_maximum_entries": size // 16, "outline_maximum_entries": size // 16,
            "form_fields_maximum_entries": size // 16}
    overwrite_configuration(base, **{k: max(v, getattr(base, k)) for k, v in want.items()
                                     if hasattr(base, k)})


def _pdf_reader(src: Path):
    """``PdfReader(src)`` that takes a PDF of any size."""
    from pypdf import PdfReader
    try:
        _allow_big_pdfs(src.stat().st_size)
    except OSError:
        pass                                 # the reader reports a missing file
    return PdfReader(str(src))


def pdf_compress(src: Path, out_dir: Path, opt: dict, report: Report) -> list[Path]:
    level = opt.get("level", "lossless")
    _require_readable_pdf(src)      # clear error instead of a raw library one
    out = build_output_path(src, out_dir, ".pdf", name_suffix="_compressed",
                            overwrite=opt.get("overwrite", False),
                            numbered=opt.get("same_as_source", False))
    before = src.stat().st_size

    # Lossless (default): reduce size with a strict content-integrity guarantee.
    if level == "lossless":
        _pdf_compress_lossless(src, out, before, report)
        return [out]

    if level == "target":
        target_bytes = max(1, int(opt.get("target_kb", 250))) * 1024
        _pdf_compress_to_target(src, out, target_bytes, before, report)
        _enforce_structural_integrity(src, out, report, prog_base=0.5, prog_span=0.5)
        return [out]

    gs = find_ghostscript()
    if gs:
        args = [
            gs, "-sDEVICE=pdfwrite", "-dCompatibilityLevel=1.5",
            "-dNOPAUSE", "-dBATCH", "-dQUIET", "-dSAFER",
            "-dDetectDuplicateImages=true", "-dCompressFonts=true",
            "-dSubsetFonts=true",
        ]
        if level == "custom":
            dpi = _clampi(opt.get("dpi", 150), 36, 600, 150)
            jpegq = _clampi(opt.get("jpeg_quality", 75), 10, 100, 75)
            args += [
                "-dPDFSETTINGS=/printer",
                "-dDownsampleColorImages=true", "-dColorImageDownsampleType=/Bicubic",
                f"-dColorImageResolution={dpi}",
                "-dDownsampleGrayImages=true", "-dGrayImageDownsampleType=/Bicubic",
                f"-dGrayImageResolution={dpi}",
                "-dDownsampleMonoImages=true", f"-dMonoImageResolution={max(dpi, 300)}",
                "-dAutoFilterColorImages=false", "-dColorImageFilter=/DCTEncode",
                f"-dJPEGQ={jpegq}",
            ]
        else:
            args.append(f"-dPDFSETTINGS={_GS_PRESET.get(level, '/ebook')}")
        # Ghostscript treats "%d"/"%o"… in OutputFile as a per-page format, so a
        # name like "sale 20%off.pdf" would scatter stray files. "%%" is a
        # literal percent sign.
        args += ["-sOutputFile=" + str(out).replace("%", "%%"), str(src)]

        report(f"Ghostscript compressing ({level})…")
        try:
            proc = run_subprocess(args)
        except subprocess.TimeoutExpired:
            raise ProcessError(
                "Compression timed out (over 10 minutes). Try a lower compression "
                "level, or split very large PDFs first.")
        if proc.returncode != 0 or not is_nonempty(out):
            raise ProcessError(
                "Ghostscript failed: " + (proc.stderr or proc.stdout or "unknown error").strip()[:300]
            )
    else:
        report(f"Compressing with the built-in engine ({level})…")
        _pymupdf_compress(src, out, level, opt, report)

    after = out.stat().st_size
    report(f"{human_size(before)} → {human_size(after)} ({size_change(before, after)})")
    if after >= before:
        report("Note: file was already well-optimized; little/no size reduction.")
    # Lossy levels re-encode images by design; make sure nothing ELSE was lost.
    # The compress step filled the first half of the bar; verify fills the rest.
    _enforce_structural_integrity(src, out, report, prog_base=0.5, prog_span=0.5)
    return [out]


def _pymupdf_compress(src: Path, out: Path, level: str, opt: dict, report: Report) -> None:
    """Built-in fallback used when Ghostscript is unavailable.

    Downsamples and re-encodes embedded raster images to a resolution / JPEG
    quality chosen by the compression *level* (text and vector content are kept
    intact), then rebuilds the file: garbage-collects unused objects, deflates
    streams/fonts, subsets fonts and cleans content. This makes the Low / Medium
    / High choice produce visibly different sizes. Ghostscript (bundled) remains
    the recommended engine for the most aggressive size reduction.
    """
    if level == "custom":
        dpi_target = _clampi(opt.get("dpi", 150), 36, 600, 150)
        quality = _clampi(opt.get("jpeg_quality", 75), 10, 100, 75)
    else:
        dpi_target = _FALLBACK_DPI.get(level, _FALLBACK_DPI["medium"])
        quality = _FALLBACK_QUALITY.get(level, _FALLBACK_QUALITY["medium"])

    doc = open_pdf(src)
    _progress_frac(report, 0.05)
    try:
        # PyMuPDF >= 1.24 can downsample/recompress images in place. Only images
        # whose effective resolution exceeds the target are touched, so we never
        # upscale or bloat already-small images.
        if hasattr(doc, "rewrite_images"):
            report("Recompressing images (can take a moment on large PDFs)…")
            try:
                # rewrite_images requires dpi_target < dpi_threshold: any image
                # above the threshold is downsampled to the target. Using
                # target + 1 means "normalize everything above the target DPI".
                doc.rewrite_images(
                    dpi_threshold=dpi_target + 1, dpi_target=dpi_target,
                    quality=quality, lossy=True, lossless=True,
                )
            except Exception as exc:  # pragma: no cover - version/feature guard
                report(f"Image recompression unavailable ({exc}); rebuilding only.")
        _progress_frac(report, 0.35)
        report("Rebuilding the PDF…")
        _save_pdf(doc, out, garbage=4, deflate=True, deflate_images=True,
                  deflate_fonts=True, clean=True)
        _progress_frac(report, 0.5)
    finally:
        doc.close()


def _links_signature(page) -> list:
    out = []
    for ln in page.get_links():
        frm = ln.get("from")
        rect = tuple(round(v, 1) for v in frm) if frm is not None else None
        out.append((ln.get("kind"), ln.get("uri"), ln.get("page"),
                    ln.get("file"), rect))
    return sorted(str(x) for x in out)


# Above this page count, the per-page rendered-pixel hash (the most expensive
# strict check) is skipped: image bytes, text, fonts, links and structure already
# prove content was preserved, and rendering every page is what makes verifying a
# large PDF slow. Keeps big-file compression responsive without weakening safety.
_VERIFY_RENDER_MAX_PAGES = 25


def _lost_image(doc, page, new_page) -> bool:
    """Whether an image of *page* is missing from *new_page* because the engine
    couldn't read it. (It leaves such an image out without an error. One that is
    listed but never drawn is dropped on purpose, and can be read.)"""
    images = page.get_images(full=True)
    if len(new_page.get_images(full=True)) >= len(images):
        return False
    for im in images:
        try:
            data = doc.extract_image(im[0]).get("image")
        except Exception:
            return True
        if not isinstance(data, bytes) or not data:
            return True
    return False


def _same_images(a, images_a, b, images_b) -> bool:
    """Whether a page's images hold the same data in both documents. Compared
    as they are stored first: unpacking one 530 MB picture takes 20 seconds."""
    import hashlib

    def digests(doc, images, stored: bool) -> list:
        return sorted(
            (hashlib.sha1(doc.xref_stream_raw(im[0]) if stored
                          else doc.extract_image(im[0])["image"]).hexdigest(),
             str(im[2:9]) if stored else "") for im in images)
    try:
        if digests(a, images_a, True) == digests(b, images_b, True):
            return True
    except Exception:
        log.debug("couldn't compare the images as stored", exc_info=True)
    return digests(a, images_a, False) == digests(b, images_b, False)


def verify_pdf_integrity(src_path, out_path, mode: str = "strict", report=None,
                         prog_base: float = 0.0, prog_span: float = 1.0):
    """Confirm a processed PDF preserved the original's content.

    Returns ``(ok: bool, differences: list[str])``.

    * ``mode="strict"`` (lossless compression) — EVERYTHING must match: page
      count, text, links, bookmarks, attachments, fonts, metadata, image bytes,
      and (on smaller PDFs) the rendered appearance of every page.
    * ``mode="structural"`` (lossy compression) — the things that must never be
      lost must match: page count, text, links, bookmarks, attachments, and no
      image may have gone missing.

    Progress is reported per page into the sub-range ``[prog_base, prog_base +
    prog_span]`` so a long verification of a big file keeps the bar moving.
    """
    import hashlib
    strict = mode == "strict"
    diffs: list[str] = []
    a = open_pdf(src_path)
    b = open_pdf(out_path)
    try:
        n = a.page_count
        if n != b.page_count:
            return False, [f"page count changed {n} → {b.page_count}"]
        if a.get_toc(simple=True) != b.get_toc(simple=True):
            diffs.append("bookmarks / outline changed")
        try:
            if sorted(a.embfile_names()) != sorted(b.embfile_names()):
                diffs.append("embedded files / attachments changed")
        except Exception:
            log.debug("attachment comparison failed (integrity check continues)", exc_info=True)
        if strict:
            for k in ("title", "author", "subject", "keywords", "creator", "producer"):
                if (a.metadata.get(k) or "") != (b.metadata.get(k) or ""):
                    diffs.append(f"metadata '{k}' changed")
        # On large PDFs, skip the heavy rendered-pixel comparison (see above).
        render_check = strict and n <= _VERIFY_RENDER_MAX_PAGES
        for i in range(n):
            _check_cancel(report)
            pa, pb = a[i], b[i]
            if pa.get_text("text") != pb.get_text("text"):
                diffs.append(f"page {i + 1}: text changed")
            if _links_signature(pa) != _links_signature(pb):
                diffs.append(f"page {i + 1}: links / annotations changed")
            if not strict and _lost_image(a, pa, pb):
                diffs.append(f"page {i + 1}: an image couldn't be read")
            if strict:
                fa = sorted(f[3] for f in pa.get_fonts(full=True))
                fb = sorted(f[3] for f in pb.get_fonts(full=True))
                if fa != fb:
                    diffs.append(f"page {i + 1}: fonts changed")
                ia, ib = pa.get_images(full=True), pb.get_images(full=True)
                if len(ia) != len(ib):
                    diffs.append(f"page {i + 1}: image count {len(ia)} → {len(ib)}")
                elif not _same_images(a, ia, b, ib):
                    diffs.append(f"page {i + 1}: image data changed")
                if render_check:
                    ra = hashlib.sha1(pa.get_pixmap(dpi=_fit_render_dpi(pa, 100)).samples).hexdigest()
                    rb = hashlib.sha1(pb.get_pixmap(dpi=_fit_render_dpi(pb, 100)).samples).hexdigest()
                    if ra != rb:
                        diffs.append(f"page {i + 1}: rendered appearance changed")
            if report is not None:
                _progress_frac(report, prog_base + (i + 1) / max(1, n) * prog_span)
    finally:
        a.close()
        b.close()
    return (len(diffs) == 0), diffs


def _pdf_compress_lossless(src: Path, out: Path, before: int, report: Report) -> None:
    """Reduce size with ZERO content change: garbage-collect unused objects and
    deflate streams/fonts, but never touch image data, text, links or metadata.
    The result is verified to be content-identical to the original; if it isn't
    (or if it wouldn't be smaller), the original is kept verbatim."""
    import shutil
    report("Lossless compression — preserving 100% of content…")
    _progress_frac(report, 0.05)
    doc = open_pdf(src)
    try:
        doc.set_metadata(dict(doc.metadata))   # keep all metadata exactly
        _save_pdf(doc, out, garbage=4, deflate=True, deflate_images=False,
                  deflate_fonts=True, clean=True)
    finally:
        doc.close()

    report("Verifying the result is identical to the original…")
    # Compression took the first ~20% of the bar; the verify fills the rest so a
    # large file's (slower) check keeps the percentage moving instead of freezing.
    ok, diffs = verify_pdf_integrity(src, out, mode="strict", report=report,
                                     prog_base=0.2, prog_span=0.8)
    if not ok:
        report("Integrity check flagged a difference — keeping the original "
               f"unchanged ({'; '.join(diffs[:3])}).")
        shutil.copyfile(str(src), str(out))
        return
    after = out.stat().st_size
    if after >= before:
        shutil.copyfile(str(src), str(out))     # no gain → keep original (no bloat)
        report(f"Already optimally packed — kept the original ({human_size(before)}); "
               "content verified identical ✓")
        return
    report(f"{human_size(before)} → {human_size(after)} "
           f"({(1 - after / before) * 100:.0f}% smaller) — content verified identical ✓")


def _enforce_structural_integrity(src: Path, out: Path, report: Report,
                                  prog_base: float = 0.5, prog_span: float = 0.5) -> None:
    """After a *lossy* compression, make sure nothing other than image quality was
    lost (text, links, bookmarks, attachments, page count). If something was,
    keep the original so the user never loses content."""
    import shutil
    report("Verifying text, links, bookmarks & attachments were kept…")
    ok, diffs = verify_pdf_integrity(src, out, mode="structural", report=report,
                                     prog_base=prog_base, prog_span=prog_span)
    if ok:
        report("Integrity check ✓ — text, links, bookmarks & attachments preserved.")
        return
    report("⚠ This compression would have changed content beyond image quality ("
           + "; ".join(diffs[:3]) + ") — kept the original to guarantee zero data loss.")
    shutil.copyfile(str(src), str(out))


def _pdf_compress_to_target(src: Path, out: Path, target_bytes: int,
                            before: int, report: Report) -> None:
    """Compress a PDF to land at or just under *target_bytes*.

    Binary-searches a strength scale (image DPI + JPEG quality, applied via
    PyMuPDF's in-place image rewriter) for the gentlest setting whose output is
    still <= target, so quality is maximised without exceeding the size limit.
    All other settings are chosen automatically.
    """
    report(f"Targeting <= {human_size(target_bytes)} (auto-selecting settings)…")

    def produce(scale: int | None) -> int:
        # scale None = lossless rebuild (highest quality, no image re-encoding).
        # scale 0..100: higher = higher dpi/quality = larger file.
        _check_cancel(report)             # each probe is a full rewrite
        doc = open_pdf(src)
        try:
            if scale is not None and hasattr(doc, "rewrite_images"):
                dpi = int(40 + scale / 100 * (250 - 40))
                quality = int(20 + scale / 100 * (88 - 20))
                try:
                    doc.rewrite_images(dpi_threshold=dpi + 1, dpi_target=dpi,
                                       quality=quality, lossy=True, lossless=True)
                except Exception:  # pragma: no cover
                    pass
            _save_pdf(doc, out, garbage=4, deflate=True, deflate_images=True,
                      deflate_fonts=True, clean=True)
        finally:
            doc.close()
        return out.stat().st_size

    # The search fills the first half of the bar; verification fills the rest.
    _TOTAL_STEPS = 10  # 1 lossless probe + up to 8 search probes + 1 final write

    # Best quality first: if a plain lossless rebuild already fits, keep it.
    if produce(None) <= target_bytes:
        _progress_frac(report, 0.5)
        achieved = out.stat().st_size
        report(f"{human_size(before)} → {human_size(achieved)} ({size_change(before, achieved)}, lossless)")
        return
    _progress_frac(report, 0.5 / _TOTAL_STEPS)

    lo, hi, best = 0, 100, None
    for step in range(8):  # ~log2(100) probes
        if lo > hi:
            break
        mid = (lo + hi) // 2
        size = produce(mid)
        _progress_frac(report, 0.5 * (2 + step) / _TOTAL_STEPS)
        if size <= target_bytes:
            best = mid
            lo = mid + 1
        else:
            hi = mid - 1
    # Materialise the chosen setting (last probe may not be the best one).
    final_scale = best if best is not None else 0
    achieved = produce(final_scale)
    _progress_frac(report, 0.5)

    report(f"{human_size(before)} → {human_size(achieved)} ({size_change(before, achieved)})")
    if achieved > target_bytes:
        report("Note: the target is smaller than this PDF's text/vector content "
               "allows — produced the smallest possible instead.")


# =========================================================================
# Merge PDFs (aggregate)
# =========================================================================
_BAD_NAME_CHARS = set('<>:"/\\|?*')
_RESERVED_NAMES = {"CON", "PRN", "AUX", "NUL",
                   *(f"COM{i}" for i in range(1, 10)),
                   *(f"LPT{i}" for i in range(1, 10))}


def _safe_output_name(name, default: str) -> str:
    """A user-typed output base name made safe for a single file name: no path
    separators (so it can't escape the output folder or create subfolders), no
    ':' (which on NTFS would write into a hidden alternate data stream), no
    control characters, no trailing dots/spaces, no reserved device names, and
    no duplicated '.pdf' extension."""
    s = "".join(ch for ch in str(name or "")
                if ch not in _BAD_NAME_CHARS and ord(ch) >= 32).strip()
    if s.lower().endswith(".pdf"):
        s = s[:-4]
    s = s.strip(" .")
    if not s:
        return default
    if s.split(".")[0].upper() in _RESERVED_NAMES:
        s = f"{s}_"
    return s[:150]


def _string_metadata(reader) -> dict:
    """The document-info dictionary of a pypdf reader as plain strings."""
    try:
        md = reader.metadata or {}
        return {str(k): str(v) for k, v in md.items()
                if str(k).startswith("/") and v is not None}
    except Exception:
        return {}


def pdf_merge(srcs: list[Path], out_dir: Path, opt: dict, report: Report) -> list[Path]:
    from pypdf import PdfReader, PdfWriter

    if len(srcs) < 2:
        raise ProcessError("Select at least two PDF files to merge.")
    _allow_big_pdfs(*(s.stat().st_size for s in srcs if s.exists()))
    # Open and validate EVERY input before reserving the output name, so a bad
    # file fails cleanly without leaving an empty placeholder behind.
    readers = []
    for s in srcs:
        _check_cancel(report)
        try:
            reader = PdfReader(str(s))
            _ = len(reader.pages)        # forces decryption of owner-only PDFs
        except Exception as exc:
            raise _unreadable_pdf(s, exc)
        readers.append((s, reader))

    name = _safe_output_name(opt.get("output_name"), "merged")
    out_dir.mkdir(parents=True, exist_ok=True)
    out = unique_path(out_dir / f"{name}.pdf", opt.get("overwrite", False))

    writer = PdfWriter()
    total = 0
    for i, (s, reader) in enumerate(readers):
        _check_cancel(report)
        report(f"Adding {s.name}")
        writer.append(reader)             # keeps each file's bookmarks
        total += len(reader.pages)
        _progress(report, i + 1, len(readers))
    meta = _string_metadata(readers[0][1])   # title/author of the first file
    if meta:
        writer.add_metadata(meta)
    # Attachments from every file, the first file's XMP, and each file's page
    # labels — a plain append() drops all three.
    _carry_document_parts(writer, [(r, list(range(len(r.pages)))) for _s, r in readers],
                          report)
    with open(out, "wb") as fh:
        writer.write(fh)
    report(f"Merged {len(srcs)} files / {total} pages → {out.name}")
    return [out]


# =========================================================================
# Split PDF (per-file → many outputs)
# =========================================================================
def pdf_split(src: Path, out_dir: Path, opt: dict, report: Report) -> list[Path]:
    try:
        reader = _pdf_reader(src)
        n = len(reader.pages)
    except Exception as exc:
        raise _unreadable_pdf(src, exc)
    mode = opt.get("mode", "each")
    overwrite = opt.get("overwrite", False)
    # Unique subfolder per source so two same-named PDFs from different folders
    # don't write into the same "stem/" directory and collide.
    dest = unique_dir(out_dir / src.stem)
    outputs: list[Path] = []

    parts = {"each": n, "every_n": math.ceil(n / max(1, int(opt.get("every_n", 1) or 1))),
             "ranges": len(_spec_tokens(opt.get("ranges", "")))}.get(mode, 1)
    attach_once = _attach_once(reader, parts, report)

    def write_pages(indices: list[int], label: str) -> None:
        w = _subset_writer(reader, indices, report,   # keeps bookmarks + metadata
                           attachments=not (attach_once and outputs))
        p = unique_path(dest / f"{src.stem}_{label}.pdf", overwrite)
        with open(p, "wb") as fh:
            w.write(fh)
        outputs.append(p)
        report(f"Wrote {p.name}")

    if mode == "each":
        for i in range(n):
            _check_cancel(report)
            write_pages([i], f"page{i + 1}")
            _progress(report, i + 1, n)
    elif mode == "every_n":
        step = max(1, int(opt.get("every_n", 1)))
        for start in range(0, n, step):
            _check_cancel(report)
            idx = list(range(start, min(start + step, n)))
            write_pages(idx, f"p{idx[0] + 1}-{idx[-1] + 1}")
            _progress(report, idx[-1] + 1, n)
    elif mode == "ranges":
        ranges = _parse_ranges(opt.get("ranges", ""), n)
        for j, (label, idx) in enumerate(ranges):
            _check_cancel(report)
            write_pages(idx, label)
            _progress(report, j + 1, len(ranges) or 1)
        if not outputs:
            raise ProcessError("No valid page ranges were provided (e.g. '1-3, 5, 8-10').")
    else:
        raise ProcessError(f"Unknown split mode: {mode}")
    return outputs


_DASHES = str.maketrans({"–": "-", "—": "-", "−": "-", "‒": "-"})


def _spec_tokens(spec: str) -> list[str]:
    """Split a page spec into tokens; en/em dashes and a minus sign count as
    range hyphens (people paste "2–4" from documents)."""
    return [c for c in (spec or "").translate(_DASHES).replace(" ", "").split(",") if c]


def _bad_pages_error(bad: list[str], n: int) -> ProcessError:
    shown = ", ".join(bad[:6]) + ("…" if len(bad) > 6 else "")
    return ProcessError(
        f"These page entries aren't valid for this {n}-page PDF: {shown}. "
        f"Use page numbers from 1 to {n}, e.g. 1-3, 5, 8.")


def _parse_ranges(spec: str, n: int) -> list[tuple[str, list[int]]]:
    """Split ranges like ``1-3, 5, 8-10`` → [(label, 0-based pages)]. Invalid
    or out-of-range entries raise instead of being silently skipped."""
    out: list[tuple[str, list[int]]] = []
    bad: list[str] = []
    for chunk in _spec_tokens(spec):
        if "-" in chunk[1:]:
            a, _, b = chunk.partition("-")
            try:
                start, end = int(a), int(b)
            except ValueError:
                bad.append(chunk)
                continue
            if not 1 <= start <= end <= n:
                bad.append(chunk)
                continue
            out.append((f"p{start}-{end}", list(range(start - 1, end))))
        else:
            try:
                p = int(chunk)
            except ValueError:
                bad.append(chunk)
                continue
            if not 1 <= p <= n:
                bad.append(chunk)
                continue
            out.append((f"page{p}", [p - 1]))
    if bad:
        raise _bad_pages_error(bad, n)
    return out


# =========================================================================
# Page-spec helpers shared by Organize PDF (1-based input → 0-based indices)
# =========================================================================
def _page_list(spec: str, n: int, default_all: bool = False) -> list[int]:
    """Parse a page spec like ``3, 1, 2, 5-8`` into an *ordered* list of 0-based
    indices (preserving the given order, ranges allowed in either direction).
    Empty / 'all' → every page when ``default_all`` else []. Invalid or
    out-of-range entries raise a ProcessError naming them — they are never
    silently dropped (that used to lose pages without a word)."""
    raw = (spec or "").strip().lower()
    if raw in ("", "all"):
        return list(range(n)) if default_all else []
    out: list[int] = []
    bad: list[str] = []
    for chunk in _spec_tokens(raw):
        if "-" in chunk[1:]:  # a range (a leading '-' would be a stray sign)
            a, _, b = chunk.partition("-")
            try:
                start, end = int(a), int(b)
            except ValueError:
                bad.append(chunk)
                continue
            if not (1 <= start <= n and 1 <= end <= n):
                bad.append(chunk)
                continue
            rng = range(start, end + 1) if start <= end else range(start, end - 1, -1)
            out.extend(p - 1 for p in rng)
        else:
            try:
                p = int(chunk)
            except ValueError:
                bad.append(chunk)
                continue
            if not 1 <= p <= n:
                bad.append(chunk)
                continue
            out.append(p - 1)
    if bad:
        raise _bad_pages_error(bad, n)
    return out


def _page_set(spec: str, n: int, default_all: bool = False) -> set:
    return set(_page_list(spec, n, default_all=default_all))


# =========================================================================
# Organize PDF — rotate / delete / extract / reorder pages
# =========================================================================
def _subset_writer(reader, pages: list[int], report: Report | None = None,
                   attachments: bool = True):
    """A writer holding ``pages`` of ``reader`` in the given order (duplicates
    allowed), keeping the bookmarks that point at those pages, the document
    metadata (Info and XMP), embedded attachments and the pages' labels — a
    bare add_page() loop silently dropped all of them."""
    from pypdf import PdfWriter
    writer = PdfWriter()
    try:
        writer.append(reader, pages=list(pages))
    except Exception:
        writer = PdfWriter()
        for i in pages:
            writer.add_page(reader.pages[i])
    meta = _string_metadata(reader)
    if meta:
        writer.add_metadata(meta)
    _carry_document_parts(writer, [(reader, list(pages))], report, attachments)
    return writer


# --- document-level parts a page-by-page rebuild would lose ------------------
_LABEL_STYLES = ("/D", "/R", "/r", "/A", "/a")


def _label_rules(reader) -> list[tuple[int, dict]]:
    """The /PageLabels number tree as sorted (first page index, label dict)."""
    try:
        tree = reader.trailer["/Root"].get("/PageLabels")
    except Exception:
        return []
    if tree is None:
        return []
    rules: list[tuple[int, dict]] = []
    stack, seen = [tree.get_object()], set()
    while stack:
        node = stack.pop()
        if id(node) in seen:
            continue
        seen.add(id(node))
        nums = node.get("/Nums")
        if nums is not None:
            nums = nums.get_object()
            for k in range(0, len(nums) - 1, 2):
                try:
                    rules.append((int(nums[k]), nums[k + 1].get_object()))
                except Exception:
                    pass
        for kid in node.get("/Kids", []) or []:
            stack.append(kid.get_object())
    return sorted(rules, key=lambda r: r[0])


def _page_label_spec(rules, index: int):
    """(style, prefix, number) of page ``index`` (0-based) under ``rules``;
    ``None`` style means 'prefix only'. Pages before the first rule have no
    label, which readers show as the page number."""
    rule = None
    for start, d in rules:
        if start <= index:
            rule = (start, d)
        else:
            break
    if rule is None:
        return ("/D", None, index + 1)
    start, d = rule
    style = d.get("/S")
    style = str(style) if style is not None and str(style) in _LABEL_STYLES else None
    prefix = d.get("/P")
    prefix = str(prefix) if prefix is not None else None
    try:
        first = max(1, int(d.get("/St", 1)))
    except Exception:
        first = 1
    if style is None and prefix is None:
        style = "/D"
    return (style, prefix, first + (index - start))


def _embedded_files(reader) -> list[tuple[str, object]]:
    """(name, file specification) pairs from the /EmbeddedFiles name tree."""
    try:
        names = reader.trailer["/Root"].get("/Names")
        tree = names.get_object().get("/EmbeddedFiles") if names is not None else None
    except Exception:
        return []
    if tree is None:
        return []
    out: list[tuple[str, object]] = []
    stack, seen = [tree.get_object()], set()
    while stack:
        node = stack.pop()
        if id(node) in seen:
            continue
        seen.add(id(node))
        arr = node.get("/Names")
        if arr is not None:
            arr = arr.get_object()
            for k in range(0, len(arr) - 1, 2):
                out.append((str(arr[k]), arr[k + 1]))
        for kid in node.get("/Kids", []) or []:
            stack.append(kid.get_object())
    return out


def _clone_into(obj, writer):
    """``obj`` copied into ``writer``; an indirect reference when it was one."""
    try:
        c = obj.clone(writer)
    except Exception:
        c = obj.get_object().clone(writer)
    ref = getattr(c, "indirect_reference", None)
    return ref if ref is not None else c


def _attachment_data_kept(spec) -> bool:
    """Whether a copied file specification still holds its file's data."""
    from pypdf.generic import StreamObject
    try:
        ef = spec.get_object().get("/EF")
        if ef is None:
            return True                      # a link to an outside file: no data
        ef = ef.get_object()
        return any(isinstance(ef[k].get_object(), StreamObject)
                   for k in ("/F", "/UF", "/DOS", "/Mac", "/Unix") if k in ef)
    except Exception:
        return False


# Splitting copies the files attached to a PDF into every part, up to this much
# extra in all; beyond it (a 500 MB attachment x 20 pages = 10 GB) once only.
_ATTACHMENT_COPIES_MAX = 200 * 1024 * 1024


def _attachment_bytes(reader) -> int:
    """Size, as stored, of all the files attached to a PDF."""
    total = 0
    for _name, spec in _embedded_files(reader):
        try:
            ef = spec.get_object()["/EF"].get_object()
            total += len(next(iter(ef.values())).get_object()._data)
        except Exception:
            log.debug("couldn't size an attachment", exc_info=True)
    return total


def _attach_once(reader, parts: int, report: Report) -> bool:
    """Whether a PDF cut into *parts* files keeps its attachments in the first
    one only (and says so), because copies in all of them would be too much."""
    attached = _attachment_bytes(reader) if parts > 1 else 0
    if attached * (parts - 1) <= _ATTACHMENT_COPIES_MAX:
        return False
    _report_warning(report, f"The files attached to this PDF ({human_size(attached)}) are "
                            f"kept in the first part only. A copy in all {parts} parts "
                            f"would take {human_size(attached * parts)}.")
    return True


def _carry_document_parts(writer, sources, report: Report | None = None,
                          attachments: bool = True) -> None:
    """Copy what lives at document level — not on pages — into ``writer``:
    embedded attachments (with their descriptions and dates), the XMP metadata
    stream and the catalog's associated files of the FIRST source, and page
    labels remapped to where each page now sits.

    ``sources`` is a list of (reader, [page indices in output order]); their
    pages appear in ``writer`` in that order, one source after the other. Any
    part that can't be copied is skipped — the pages themselves are never at
    risk — but a lost attachment is reported as a warning."""
    from pypdf.generic import (ArrayObject, DictionaryObject, NameObject,
                               create_string_object)
    root = writer._root_object
    first_reader = sources[0][0] if sources else None

    # XMP metadata and associated files (/AF, PDF/A-3) of the first document.
    # (/AF points at attachments, so it goes where they go.)
    for key in ("/Metadata", "/AF") if attachments else ("/Metadata",):
        try:
            val = first_reader.trailer["/Root"].get(key) if first_reader else None
            if val is not None and key not in root:
                root[NameObject(key)] = _clone_into(val, writer)
        except Exception:
            log.debug("couldn't carry %s", key, exc_info=True)

    # Embedded attachments from every source; a repeated name gets " (2)" etc.
    lost: list[str] = []
    try:
        entries, used = [], set()
        for reader, _pages in sources if attachments else ():
            for name, spec in _embedded_files(reader):
                lost.append(name)            # until its copy is seen to be whole
                base, k, final = name, 2, name
                while final in used:
                    final = f"{base} ({k})"
                    k += 1
                copy = _clone_into(spec, writer)
                if not _attachment_data_kept(copy):
                    continue
                lost.pop()
                used.add(final)
                entries.append((final, copy))
        if entries:
            entries.sort(key=lambda e: e[0])
            arr = ArrayObject()
            for name, spec in entries:
                arr.append(create_string_object(name))
                arr.append(spec)
            names = root.get("/Names")
            names = names.get_object() if names is not None else None
            if names is None:
                names = DictionaryObject()
                root[NameObject("/Names")] = writer._add_object(names)
            names[NameObject("/EmbeddedFiles")] = writer._add_object(
                DictionaryObject({NameObject("/Names"): arr}))
    except MemoryError:
        raise
    except Exception:
        log.warning("couldn't carry attachments", exc_info=True)
        lost = lost or ["attachments"]
    if lost and report is not None:
        shown = ", ".join(f"'{n}'" for n in lost[:3]) + ("…" if len(lost) > 3 else "")
        _report_warning(report, "Not every file attached to the PDF could be copied, so "
                                f"it is missing from the result: {shown}.")

    # Page labels: each output page keeps the label it had in its source.
    try:
        specs, any_labels = [], False
        for reader, pages in sources:
            rules = _label_rules(reader)
            any_labels = any_labels or bool(rules)
            specs.extend(_page_label_spec(rules, i) for i in pages)
        if any_labels and specs:
            if "/PageLabels" in root:
                del root["/PageLabels"]
            run_start = 0
            for i in range(1, len(specs) + 1):
                prev = specs[i - 1]
                if i < len(specs):
                    cur = specs[i]
                    if cur[0] == prev[0] and cur[1] == prev[1] and cur[2] == prev[2] + 1:
                        continue
                style, prefix, num = specs[run_start]
                writer.set_page_label(run_start, i - 1, style=style, prefix=prefix,
                                      start=num)
                run_start = i
    except Exception:
        log.debug("couldn't carry page labels", exc_info=True)


def pdf_organize(src: Path, out_dir: Path, opt: dict, report: Report) -> list[Path]:
    from pypdf import PdfWriter

    try:
        reader = _pdf_reader(src)
        n = len(reader.pages)
    except Exception as exc:
        raise _unreadable_pdf(src, exc)
    op = opt.get("operation", "rotate")

    if op == "rotate":
        angle = _clampi(opt.get("angle", 90), -270, 270, 90)
        if angle % 90 != 0:
            raise ProcessError("Rotation must be a multiple of 90°.")
        targets = _page_set(opt.get("pages", "all"), n, default_all=True)
        # Clone the whole document so bookmarks, metadata, form fields and
        # attachments survive — only the chosen pages' /Rotate changes.
        writer = PdfWriter(clone_from=reader)
        for i in range(n):
            if i in targets:
                writer.pages[i].rotate(angle)
            _progress(report, i + 1, n)
        suffix = "_rotated"
    elif op == "delete":
        remove = _page_set(opt.get("del_pages", ""), n)
        if not remove:
            raise ProcessError("Enter the page(s) to delete, e.g. 2, 5-7.")
        kept = [i for i in range(n) if i not in remove]
        if not kept:
            raise ProcessError("That would delete every page.")
        writer = _subset_writer(reader, kept, report)
        suffix = "_pages-removed"
    elif op in ("extract", "reorder"):
        key = "ext_pages" if op == "extract" else "order"
        order = _page_list(opt.get(key, ""), n)
        if not order:
            raise ProcessError("Enter the pages, e.g. 3, 1, 2, 5-8.")
        if op == "reorder":
            # "Reorder" promises the same document in a new order — refuse to
            # quietly drop pages the user didn't list.
            missing = sorted(set(range(n)) - set(order))
            if missing:
                shown = ", ".join(str(i + 1) for i in missing[:10])
                if len(missing) > 10:
                    shown += "…"
                raise ProcessError(
                    f"Reorder needs every page listed, in the order you want. "
                    f"Missing: {shown}. (To keep only some pages, use "
                    f"“Extract pages” instead.)")
        writer = _subset_writer(reader, order, report)
        suffix = "_extracted" if op == "extract" else "_reordered"
    elif op == "visual":
        return _organize_visual(src, out_dir, opt, report, n)
    else:
        raise ProcessError(f"Unknown operation: {op}")

    out = build_output_path(src, out_dir, ".pdf", name_suffix=suffix,
                            overwrite=opt.get("overwrite", False),
                            numbered=opt.get("same_as_source", False))
    with open(out, "wb") as fh:
        writer.write(fh)
    report(f"Saved {len(writer.pages)} page(s) → {out.name}")
    return [out]


def _organize_visual(src: Path, out_dir: Path, opt: dict, report: Report,
                     n: int) -> list[Path]:
    """Apply a visual-organizer plan: reorder + per-page rotation + deletions,
    with optional split points that produce several output files.

    plan = {"n_src": int, "groups": [[{"src": int, "rotate": int}, ...], ...]}
    One group per output file; pages absent from every group are dropped.
    """
    plan = opt.get("plan") or {}
    groups = [g for g in (plan.get("groups") or []) if g]
    if not groups:
        raise ProcessError("Open the visual organizer and arrange the pages first "
                           "(Action → Visual organizer).")
    target = plan.get("target") or ""
    if target and not _same_file(target, src):
        # The arrangement belongs to one file; applying it to every queued file
        # of the same length would silently reorder/split unrelated documents.
        raise ProcessError(
            f"The visual arrangement was made for '{Path(target).name}', so "
            f"'{src.name}' was left unchanged. Select this file and open the "
            "visual organizer to arrange it.")
    n_src = plan.get("n_src")
    if n_src is not None and int(n_src) != n:
        raise ProcessError(
            f"The visual layout was built for a {n_src}-page file, but "
            f"'{src.name}' has {n} page(s). Re-open the visual organizer for this "
            f"file. (The visual organizer works on one file at a time.)")
    for g in groups:
        for item in g:
            i = int(item.get("src", -1))
            if not (0 <= i < n):
                raise ProcessError("The visual layout refers to a page that isn't "
                                   "in this file — re-open the organizer.")

    total = sum(len(g) for g in groups)
    multi = len(groups) > 1
    outputs: list[Path] = []
    done = 0
    attach_once = multi and _attach_once(_pdf_reader(src), len(groups), report)
    for part, g in enumerate(groups, start=1):
        _check_cancel(report)
        # A fresh reader per output keeps per-page rotation from leaking across
        # files when the same source page appears more than once.
        rg = _pdf_reader(src)
        # Keeps bookmarks to the kept pages and the document metadata.
        writer = _subset_writer(rg, [int(item["src"]) for item in g], report,
                                attachments=not (attach_once and outputs))
        for k, item in enumerate(g):
            rot = int(item.get("rotate", 0)) % 360
            if rot:
                writer.pages[k].rotate(rot)
            done += 1
            _progress(report, done, total)
        suffix = f"_part{part}" if multi else "_organized"
        out = build_output_path(src, out_dir, ".pdf", name_suffix=suffix,
                                overwrite=opt.get("overwrite", False),
                                numbered=opt.get("same_as_source", False))
        with open(out, "wb") as fh:
            writer.write(fh)
        outputs.append(out)
        report(f"Saved {len(writer.pages)} page(s) → {out.name}")
    if multi:
        report(f"Split into {len(outputs)} file(s).")
    return outputs


# =========================================================================
# Protect / Unlock PDF — add or remove a password
# =========================================================================
def pdf_protect(src: Path, out_dir: Path, opt: dict, report: Report) -> list[Path]:
    from pypdf import PdfWriter

    op = opt.get("operation", "protect")
    pw = opt.get("password", "") or ""
    try:
        reader = _pdf_reader(src)
    except Exception as exc:
        raise _cant_read(src, exc, "read")

    if reader.is_encrypted:
        try:
            ok = bool(int(reader.decrypt(pw)))
        except Exception:
            ok = False
        if not ok:
            if op == "unlock":
                raise ProcessError("Incorrect password — couldn't unlock this PDF.")
            raise ProcessError("This PDF is already password-protected. Unlock it "
                               "with its current password first.")
    elif op == "unlock":
        report(f"'{src.name}' isn't password-protected — saving a copy.")

    if op == "protect":
        if not pw:
            raise ProcessError("Enter a password to protect the PDF.")
        confirm = opt.get("confirm_password", None)
        if confirm is not None and confirm != pw:
            raise ProcessError("The passwords don't match — please re-enter them.")

    # Clone the whole document (not just its pages) so bookmarks, links, form
    # fields, metadata and page labels survive protecting / unlocking.
    try:
        writer = PdfWriter(clone_from=reader)
    except MemoryError as exc:
        raise _cant_read(src, exc)
    except Exception:
        log.debug("whole-document copy failed; copying page by page", exc_info=True)
        try:
            writer = _subset_writer(reader, list(range(len(reader.pages))), report)
        except Exception as exc:
            raise _cant_read(src, exc)

    if op == "protect":
        # Prefer strong AES-256 (needs `cryptography`); fall back to the
        # dependency-free RC4-128 so protection always works — but say so.
        try:
            writer.encrypt(user_password=pw, algorithm="AES-256")
        except Exception:
            log.debug("AES-256 unavailable", exc_info=True)
            try:
                writer.encrypt(user_password=pw, algorithm="RC4-128")
            except Exception:
                writer.encrypt(pw)
            report("Strong AES-256 encryption isn't available on this system — "
                   "used older RC4-128 encryption instead, which is weaker.")
        suffix = "_protected"
    else:
        suffix = "_unlocked"

    out = build_output_path(src, out_dir, ".pdf", name_suffix=suffix,
                            overwrite=opt.get("overwrite", False),
                            numbered=opt.get("same_as_source", False))
    with open(out, "wb") as fh:
        writer.write(fh)
    report(f"{'Protected' if op == 'protect' else 'Unlocked'} → {out.name}")
    return [out]


# =========================================================================
# Watermark PDF — overlay diagonal text on every page
# =========================================================================
_WM_COLORS = {
    "gray": (0.5, 0.5, 0.5), "red": (0.78, 0.12, 0.12),
    "blue": (0.13, 0.27, 0.62), "black": (0.0, 0.0, 0.0),
}


def _anchor_xy(position: str, pw: float, ph: float, w: float, h: float,
               margin: float = 28.0) -> tuple[float, float]:
    """Top-left (x, y) for a w×h watermark placed at *position* on a pw×ph page."""
    parts = (position or "center").split("-")
    vert = parts[0] if parts[0] in ("top", "middle", "bottom") else "middle"
    horiz = parts[1] if len(parts) > 1 else "center"
    if horiz == "left":
        x = margin
    elif horiz == "right":
        x = pw - margin - w
    else:
        x = (pw - w) / 2.0
    if vert == "top":
        y = margin
    elif vert == "bottom":
        y = ph - margin - h
    else:
        y = (ph - h) / 2.0
    return x, y


def _visual_to_page(page, box):
    """Map a rectangle given in the page's *visual* coordinates (as a reader
    sees it, with /Rotate applied — which is what ``page.rect`` describes) to the
    unrotated coordinates PyMuPDF draws in. Pair with ``rotate=page.rotation``
    on insert_image / morph so stamps land in the right corner, upright, on
    rotated pages too."""
    import fitz
    r = fitz.Rect(box) * page.derotation_matrix
    r.normalize()
    return r


def pdf_watermark(src: Path, out_dir: Path, opt: dict, report: Report) -> list[Path]:
    """Stamp a watermark on every page — either text or a logo/image, at a
    chosen position."""
    _require_readable_pdf(src)
    opacity = _clampi(opt.get("opacity", 20), 1, 100, 20) / 100.0
    rotation = _clampi(opt.get("rotation", 45), -180, 180, 45)
    position = opt.get("position", "center")
    if opt.get("wm_type", "text") == "image":
        return _pdf_watermark_image(src, out_dir, opt, report, opacity, rotation,
                                    position)

    import fitz
    text = (opt.get("text") or "").strip()
    if not text:
        raise ProcessError("Enter the watermark text.")
    size = _clampi(opt.get("font_size", 48), 6, 400, 48)
    color = _WM_COLORS.get(opt.get("color", "gray"), (0.5, 0.5, 0.5))

    try:
        doc = open_pdf(src)
    except Exception as exc:
        raise _cant_read(src, exc, "open")
    try:
        for i, page in enumerate(doc):
            _check_cancel(report)
            rect = page.rect                      # visual (rotation applied)
            tl = fitz.get_text_length(text, fontname="helv", fontsize=size)
            x, y = _anchor_xy(position, rect.width, rect.height, tl, size)
            # Position in visual space, then draw in unrotated space and add the
            # page's own rotation so the text reads upright on rotated pages.
            pivot = fitz.Point(x + tl / 2.0, y + size / 2.0) * page.derotation_matrix
            tw = fitz.TextWriter(_visual_to_page(page, rect), color=color)
            tw.append(fitz.Point(pivot.x - tl / 2.0, pivot.y + size * 0.3), text,
                      fontsize=size)
            morph = (pivot, fitz.Matrix(rotation + page.rotation))
            tw.write_text(page, opacity=opacity, morph=morph, overlay=True)
            _progress(report, i + 1, doc.page_count)
        out = build_output_path(src, out_dir, ".pdf", name_suffix="_watermarked",
                                overwrite=opt.get("overwrite", False),
                                numbered=opt.get("same_as_source", False))
        pages = doc.page_count
        _save_pdf(doc, out, garbage=3, deflate=True)
    finally:
        doc.close()
    report(f"Watermarked {pages} page(s) → {out.name}")
    return [out]


def _pdf_watermark_image(src: Path, out_dir: Path, opt: dict, report: Report,
                         opacity: float, rotation: int,
                         position: str = "center") -> list[Path]:
    """Overlay a logo/image (PNG transparency honoured) at *position* on every page."""
    import os
    import tempfile

    import fitz
    from PIL import Image

    raw = (opt.get("image_path") or "").strip()
    if not raw:
        raise ProcessError("Choose a logo / image for the watermark.")
    imgpath = Path(raw)
    if not imgpath.exists():
        raise ProcessError(f"Watermark image not found: {raw}")
    try:
        logo = _upright(Image.open(imgpath)).convert("RGBA")
    except Exception as exc:
        raise ProcessError(f"Couldn't open image '{imgpath.name}' ({exc}).")

    # Apply opacity to the alpha channel; rotate (transparent corners) if asked.
    if opacity < 1.0:
        logo.putalpha(logo.split()[3].point(lambda a: int(a * opacity)))
    if rotation % 360:
        logo = logo.rotate(rotation, expand=True, resample=Image.BICUBIC)
    scale = _clampi(opt.get("scale", 40), 5, 100, 40) / 100.0
    ratio = (logo.height / logo.width) if logo.width else 1.0

    fd, tmp = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    try:
        logo.save(tmp, "PNG")
        try:
            doc = open_pdf(src)
        except Exception as exc:
            raise _cant_read(src, exc, "open")
        try:
            for i, page in enumerate(doc):
                _check_cancel(report)
                rect = page.rect
                w = rect.width * scale
                h = w * ratio
                x, y = _anchor_xy(position, rect.width, rect.height, w, h)
                box = fitz.Rect(x, y, x + w, y + h)          # visual space
                page.insert_image(_visual_to_page(page, box), filename=tmp,
                                  overlay=True, keep_proportion=True,
                                  rotate=page.rotation)
                _progress(report, i + 1, doc.page_count)
            out = build_output_path(src, out_dir, ".pdf", name_suffix="_watermarked",
                                    overwrite=opt.get("overwrite", False),
                                    numbered=opt.get("same_as_source", False))
            pages = doc.page_count
            _save_pdf(doc, out, garbage=3, deflate=True)
        finally:
            doc.close()
    finally:
        try:
            os.remove(tmp)
        except OSError:
            log.debug("temp file cleanup failed", exc_info=True)
    report(f"Watermarked {pages} page(s) with {imgpath.name} → {out.name}")
    return [out]


# =========================================================================
# PDF → Word
# =========================================================================
def _some_of(numbers: list[int], most: int = 10) -> str:
    """"3, 7, 12" — with "and N more" after the first *most*."""
    text = ", ".join(str(n) for n in numbers[:most])
    return text + (f" and {len(numbers) - most} more" if len(numbers) > most else "")


def _word_pages(src: Path, pages):
    """Each of *pages* laid out by pdf2docx and ready for Word; None for one it
    can't handle (for isolate.map_pages). These are the steps of the library's
    ``Converter.parse``, taken page by page: it takes each step for the whole
    document first, so there was no progress, no Cancel, and every page was
    held in memory."""
    from pdf2docx import Converter
    from pdf2docx.font.Fonts import Fonts
    from pdf2docx.page.Page import Page
    from pdf2docx.page.RawPageFactory import RawPageFactory
    cv = Converter(str(src))
    try:
        # pdf2docx opens the PDF itself: give its document the same repair
        # open_pdf does, or a large plot image fails the whole conversion.
        repair_overlong_images(cv.fitz_doc)
        how = cv.default_settings
        fonts = Fonts.extract(cv.fitz_doc)
        for i in pages:
            page = Page(id=i, skip_parsing=False)
            try:
                raw = RawPageFactory.create(page_engine=cv.fitz_doc[i])
                raw.restore(**how)
                raw.clean_up(**how)
                raw.process_font(fonts)
                page.width, page.height = raw.width, raw.height
                page.float_images.extend(raw.blocks.floating_image_blocks)
                raw.margin = page.margin = raw.calculate_margin(**how)
                page.sections.extend(raw.parse_section(**how))
                page.parse(**how)
            except MemoryError:
                raise
            except Exception:
                log.warning("pdf2docx couldn't lay out page %d", i + 1, exc_info=True)
                page = None
            yield page
    finally:
        cv.close()


def pdf_to_word(src: Path, out_dir: Path, opt: dict, report: Report) -> list[Path]:
    out = build_output_path(src, out_dir, ".docx", overwrite=opt.get("overwrite", False),
                            numbered=opt.get("same_as_source", False))

    # Scanned / image-only PDF + OCR enabled -> recognise text into a docx.
    image_pages: list[int] = []
    npages = 0
    if bool(opt.get("ocr", False)):
        doc = open_pdf(src)
        try:
            npages = doc.page_count
            image_pages = [i for i, p in enumerate(doc) if not _page_has_text(p)]
        finally:
            doc.close()
        if npages and len(image_pages) == npages:
            _ocr_pdf_to_docx(src, out, report, str(opt.get("ocr_lang", "latin")))
            return [out]

    try:
        import pdf2docx  # noqa: F401
        from docx import Document
        from docx.oxml import OxmlElement
        from docx.oxml.ns import qn
    except Exception as exc:  # pragma: no cover
        raise ProcessError(f"pdf2docx is not available: {exc}")
    from mico360.core.isolate import map_pages
    report("Converting layout to Word…")
    if not npages:
        doc = open_pdf(src)
        npages = doc.page_count
        doc.close()
    word, lost = Document(), []
    # Finished pages are put aside: pdf2docx and python-docx search the whole
    # document again and again, slower with each page. Only the highest id in
    # them stays behind, so that the next picture gets a new one.
    body, finished, p_tag = word.element.body, OxmlElement("w:finished"), qn("w:p")
    last_id = OxmlElement("w:lastId")
    body.addnext(last_id)
    share = 0.5 if image_pages else 1.0      # of the bar; the rest is for the OCR
    with closing(map_pages(_word_pages, src, npages, report)) as pages:
        for i, page in enumerate(pages):
            _check_cancel(report)
            try:
                if page is not None:
                    page.make_docx(word)
            except MemoryError:
                raise
            except Exception:
                log.warning("page %d couldn't be written to Word", i + 1, exc_info=True)
                page = None
            if page is None:
                lost.append(i + 1)
            keep, paragraphs = len(body) - 1, 2      # the next page looks at the last two
            while keep and paragraphs:
                keep -= 1
                paragraphs -= body[keep].tag == p_tag
            last_id.set("id", str(word.part.next_id - 1))
            finished.extend(body[:keep])
            _progress_frac(report, share * (i + 1) / npages)
    if len(lost) == npages:
        raise ProcessError("None of the pages could be converted to Word. Try PDF → Images, "
                           "or run Searchable PDF (OCR) on the file first.")
    body[0:0] = list(finished)
    word.element.remove(last_id)
    word.save(str(out))
    if not is_nonempty(out):
        raise ProcessError("Conversion produced no output.")
    if lost:
        _report_warning(report, f"{len(lost)} page(s) couldn't be converted and are missing "
                                f"or incomplete in the Word file: {_some_of(lost)}.")
    if image_pages:
        # Mixed document: some pages are scans. pdf2docx keeps them as pictures;
        # recognise their text too so it's editable/searchable in Word.
        lang = str(opt.get("ocr_lang", "latin"))
        report(f"OCR {len(image_pages)} image-only page(s)…")
        try:
            page_lines = _ocr_pages_concurrent(src, image_pages, _second_half(report),
                                               lang=lang)
            _docx_add_ocr_text(out, page_lines, npages, _ocr_lang_is_rtl(lang), report)
        except Exception as exc:            # noqa: BLE001
            _check_cancel(report)           # a cancel still stops the batch
            if isinstance(exc, ProcessError) and str(exc) == "Cancelled":
                raise
            # The layout conversion already worked: keep it, scans as pictures.
            log.warning("OCR of image-only pages failed", exc_info=True)
            report(f"Couldn't OCR the image-only page(s) ({exc}) — they are kept "
                   "as pictures.")
        else:
            report(f"{len(image_pages)} image-only page(s) were OCR'd.")
    return [out]


def _docx_add_ocr_text(out: Path, page_lines: dict, npages: int, rtl: bool,
                       report: Report) -> None:
    """Add OCR'd text for some pages to a pdf2docx-made .docx.

    pdf2docx starts every PDF page with a "new page" section break, so when the
    number of those matches the PDF's page count the text goes at the end of
    its own page, under that page's picture (with a short italic label). If
    the mapping can't be trusted (e.g. pdf2docx skipped a page), the text is
    appended at the end instead, labelled "Page N (recognised text)" so it is
    never put on the wrong page silently."""
    import docx
    from docx.oxml.ns import qn

    document = docx.Document(str(out))
    body = document.element.body
    sects = body.xpath("./w:p/w:pPr/w:sectPr | ./w:sectPr")

    def new_page(sp) -> bool:
        t = sp.find(qn("w:type"))
        v = t.get(qn("w:val")) if t is not None else None
        return v in (None, "nextPage", "evenPage", "oddPage")

    ends = [sects[k - 1] for k in range(1, len(sects)) if new_page(sects[k])]
    if sects:
        ends.append(sects[-1])
    mapped = len(ends) == npages

    def make_paras(i: int, label: str) -> list:
        paras = _rows_to_paragraphs(_ocr_rows(page_lines.get(i, []), rtl=rtl))
        made = []
        lp = document.add_paragraph()
        lp.add_run(label).italic = True
        made.append(lp._p)
        for text in (paras or ["(No text recognised on this page.)"]):
            made.append(document.add_paragraph(text)._p)
        return made

    for i in sorted(page_lines):
        if mapped:
            made = make_paras(i, f"Text recognised on page {i + 1}:")
            end = ends[i]
            if end.getparent() is body:
                continue                     # last page: already at the end
            holder = end.getparent().getparent()       # the w:p carrying the break
            if not holder.findall(qn("w:r")):
                for p in made:               # empty break paragraph: go before it
                    holder.addprevious(p)
            else:
                anchor = holder              # break paragraph has content: go
                for p in made:               # after it and move the break along
                    anchor.addnext(p)
                    anchor = p
                end.getparent().remove(end)
                made[-1].get_or_add_pPr().append(end)
        else:
            document.add_page_break()
            make_paras(i, f"Page {i + 1} (recognised text)")
    if not mapped:
        report("Couldn't match Word pages to PDF pages — recognised text was "
               "added at the end of the document.")
    document.save(str(out))


def _ocr_pdf_to_docx(src: Path, out: Path, report: Report,
                     lang: str = "latin") -> None:
    """OCR every page of a scanned PDF into an editable .docx (python-docx)."""
    import docx

    _make_ocr_engine(lang, report)
    rtl = _ocr_lang_is_rtl(lang)
    pdf = open_pdf(src)
    try:
        npages = pdf.page_count
    finally:
        pdf.close()
    report(f"OCR {npages} page(s)…")
    # OCR all pages in parallel, then build the document in page order.
    page_lines = _ocr_pages_concurrent(src, list(range(npages)), report, lang=lang)

    document = docx.Document()
    for i in range(npages):
        # Reconstruct visual rows, then reflow them into readable paragraphs
        # (merge wrapped lines, de-hyphenate, break on real gaps/indents).
        rows = _ocr_rows(page_lines.get(i, []), rtl=rtl)
        paras = _rows_to_paragraphs(rows)
        if i:
            document.add_page_break()
        if not paras:
            document.add_paragraph("(No text recognised on this page.)")
        for para in paras:
            document.add_paragraph(para)
    document.save(str(out))
    if not is_nonempty(out):
        raise ProcessError("OCR produced no output.")


# =========================================================================
# OCR helpers (scanned / image-only pages → editable text)
# =========================================================================
# OCR is recognised at this DPI (higher = more accurate on small text, slower).
_OCR_DPI = 300
# Detections below this confidence are discarded as noise.
_OCR_MIN_SCORE = 0.5
# The RapidOCR engine loads several ONNX models; build it once per language and
# reuse it across every page and file in a batch instead of paying that cost per
# file. The detector/classifier are shared (script-agnostic); only the recogniser
# differs between languages.
_ocr_engines: dict = {}        # lang_id -> RapidOCR engine
_ocr_engine_lock = threading.Lock()
# Serialises GPU inference across EVERY thread (pages within a file and the
# batch engine's concurrent files). A DirectML session Run() from two threads
# at once crashes the process outright, so this lock is a correctness
# requirement, not an optimisation. Unused on CPU (which is thread-safe).
_ocr_infer_lock = threading.Lock()
# Caps CPU inference across EVERY thread too. A batch OCRs several files at
# once and each file several pages at once; uncapped, a batch of scans ran up
# to 8 x 8 inferences together, which on a 32-thread PC was 1.5x SLOWER than
# one file at a time and used 2.5x the memory. The cap matches what a single
# file already uses, so one file is no slower and a batch no longer thrashes.
_OCR_CPU_SLOTS = threading.BoundedSemaphore(
    max(2, min(8, (__import__("os").cpu_count() or 4) // 2)))
_ocr_active_provider = "CPU"   # set when the engine is built; for status reporting
# The effective GPU choice (user preference AND DirectML present) the cached
# engines were built with. When the setting changes, the cache is dropped and
# engines are rebuilt on next use — no restart needed (see _make_ocr_engine).
_ocr_engines_gpu: bool | None = None
# Every DirectML-backed session wrapper that is still alive. RapidOCR builds
# three sessions per engine (detector / classifier / recogniser) and each falls
# back to the CPU on its own, so "one session fell back" must NOT be read as
# "the GPU is no longer in use": while any session here is still on DirectML,
# inference stays serialised (see _ocr_must_serialise).
import weakref as _weakref  # noqa: E402  (only used for the set below)
_ocr_gpu_sessions = _weakref.WeakSet()


def _ocr_gpu_sessions_live() -> bool:
    """True while any OCR session is still running on DirectML."""
    try:
        return any(not s._on_cpu for s in list(_ocr_gpu_sessions))
    except Exception:          # never let a bookkeeping error unlock the GPU
        return True


def _ocr_must_serialise() -> bool:
    """Inference must take ``_ocr_infer_lock`` (and pages run one at a time)
    whenever a DirectML session could be Run() — concurrent Run() on DirectML
    crashes the process."""
    return _ocr_active_provider != "CPU" or _ocr_gpu_sessions_live()


def _ocr_gpu_preference() -> bool:
    """User setting: use the GPU for OCR when one is available (default on)."""
    try:
        from mico360.config import settings
        return bool(settings.ocr_use_gpu)
    except Exception:
        return True


def _dml_available() -> bool:
    """True if onnxruntime exposes the DirectML provider (Windows GPU build).
    This is a capability check only — whether a usable GPU exists is decided at
    session-creation time, with CPU fallback."""
    try:
        import onnxruntime as ort
        return "DmlExecutionProvider" in ort.get_available_providers()
    except Exception:
        return False


class _GpuFallbackSession:
    """Wraps a DirectML ONNX session. If the GPU fails *during inference*
    (driver reset, device removed, out of video memory), rebuild the session on
    the CPU and retry, instead of failing the page — and every page after it."""

    def __init__(self, sess, make_cpu):
        self._sess = sess
        self._make_cpu = make_cpu
        self._on_cpu = False
        _ocr_gpu_sessions.add(self)

    def run(self, *a, **kw):
        try:
            return self._sess.run(*a, **kw)
        except Exception:
            if self._on_cpu:
                raise
            global _ocr_active_provider
            log.warning("GPU OCR failed during inference; switching to CPU",
                        exc_info=True)
            self._sess = self._make_cpu()
            self._on_cpu = True
            _ocr_gpu_sessions.discard(self)
            # Only report "CPU" once no session is left on the GPU: the other
            # sessions of this engine may still be on DirectML.
            if not _ocr_gpu_sessions_live():
                _ocr_active_provider = "CPU"
            return self._sess.run(*a, **kw)

    def __getattr__(self, name):
        return getattr(self._sess, name)


def _patch_rapidocr_gpu() -> None:
    """Make RapidOCR build its ONNX sessions on the GPU via DirectML — any
    Direct3D-12 GPU (NVIDIA / AMD / Intel, discrete or integrated) — with an
    automatic CPU fallback. RapidOCR 1.2.x only knows CUDA, so we intercept
    onnxruntime session creation and prepend DmlExecutionProvider.

    Fully machine-agnostic: nothing here assumes a specific GPU. On a PC where
    DirectML can't create a session (no usable GPU / driver), each model quietly
    falls back to CPU. Idempotent."""
    try:
        import onnxruntime as ort
        from onnxruntime import ExecutionMode
        from rapidocr_onnxruntime import utils as _ru
    except Exception:
        return
    if getattr(_ru, "_mico360_gpu_patched", False):
        return
    _real_session = ort.InferenceSession

    def _make_session(model_path, sess_options=None, providers=None, **kw):
        global _ocr_active_provider
        if not _ocr_gpu_preference():
            # GPU OCR was switched off after the patch went in: build exactly
            # what RapidOCR asked for (CPU), so the setting applies right away.
            return _real_session(model_path, sess_options=sess_options,
                                 providers=providers, **kw)
        if sess_options is not None:
            # DirectML requires a non-mem-pattern, sequential session.
            try:
                sess_options.enable_mem_pattern = False
                sess_options.execution_mode = ExecutionMode.ORT_SEQUENTIAL
            except Exception:
                log.debug("OCR session option not accepted by this onnxruntime", exc_info=True)
        gpu_eps = [("DmlExecutionProvider", {"device_id": 0}), "CPUExecutionProvider"]
        try:
            sess = _real_session(model_path, sess_options=sess_options,
                                 providers=gpu_eps, **kw)
        except Exception:
            # No usable GPU on this machine — fall back to whatever RapidOCR asked
            # for (CPU). Never let GPU selection break OCR.
            sess = _real_session(model_path, sess_options=sess_options,
                                 providers=providers, **kw)
        try:
            on_gpu = "DmlExecutionProvider" in sess.get_providers()
        except Exception:
            on_gpu = False
            log.debug("could not read OCR execution provider", exc_info=True)
        if not on_gpu:
            return sess
        _ocr_active_provider = "GPU (DirectML)"
        return _GpuFallbackSession(sess, lambda: _real_session(
            model_path, sess_options=sess_options,
            providers=["CPUExecutionProvider"], **kw))

    _ru.InferenceSession = _make_session
    _ru._mico360_gpu_patched = True


def _make_ocr_engine(lang: str = "latin", report=None, is_cancelled=None):
    """Return a cached RapidOCR engine for ``lang`` (models load once), or raise
    ProcessError.

    Latin (English & Western scripts) uses the built-in recogniser. A non-Latin
    language (e.g. Arabic) keeps the same script-agnostic text *detector* but
    swaps in that language's downloaded recogniser + character dictionary; the
    model is fetched once on first use.

    If the machine has a usable GPU and the user hasn't disabled it, the ONNX
    models run on the GPU via DirectML (with CPU fallback); otherwise plain CPU.
    The decision is made fresh from the running machine — never hard-coded.
    Changing the GPU setting takes effect on the next file: engines built for
    the other setting are dropped and rebuilt (no restart needed)."""
    global _ocr_active_provider, _ocr_engines_gpu
    from mico360.core import ocr_models

    lang_id = ocr_models.language(lang).id
    want_gpu = bool(_ocr_gpu_preference() and _dml_available())
    cached = _ocr_engines.get(lang_id)
    if cached is not None and _ocr_engines_gpu == want_gpu:
        return cached
    with _ocr_engine_lock:
        if _ocr_engines_gpu != want_gpu:
            if _ocr_engines:
                log.info("GPU OCR setting changed; rebuilding the OCR engine(s)")
            # Safe while OCR is running: a page being read right now holds its
            # own reference to the old engine and finishes on it (its DirectML
            # sessions stay tracked, so inference stays serialised until they
            # are gone); every later file gets an engine for the new setting.
            _ocr_engines.clear()
            _ocr_engines_gpu = want_gpu
        cached = _ocr_engines.get(lang_id)
        if cached is not None:
            return cached
        try:
            from rapidocr_onnxruntime import RapidOCR
        except Exception as exc:  # pragma: no cover - optional dependency
            raise ProcessError(
                "OCR engine is not available in this build. " + str(exc))
        if not _ocr_engines:
            _ocr_active_provider = "CPU"
        if want_gpu:
            _patch_rapidocr_gpu()
        engine = RapidOCR()
        # Provision + swap in a non-Latin language pack (downloads on first use).
        pack = ocr_models.ensure_language(lang_id, report, is_cancelled or getattr(report, "cancelled", None))
        if pack is not None:
            from rapidocr_onnxruntime.ch_ppocr_v3_rec import TextRecognizer
            engine.text_recognizer = TextRecognizer({
                "model_path": pack["model_path"],
                "keys_path": pack["keys_path"],
                "use_cuda": False,
                "rec_batch_num": 6,
                "rec_img_shape": [3, 48, 320],
            })
            engine._mico360_rtl = bool(pack["rtl"])
        _ocr_engines[lang_id] = engine
    return engine


def _ocr_lang_is_rtl(lang: str) -> bool:
    from mico360.core import ocr_models
    return bool(ocr_models.language(lang).rtl)


def ocr_active_provider() -> str:
    """Human-readable label of the OCR backend in use ('GPU (DirectML)' or
    'CPU'). Only meaningful after the engine has been built at least once."""
    return _ocr_active_provider


_TEXT_SHOW_OPS = {b"Tj", b"TJ", b"'", b'"'}
# Operators that set the text position from the line matrix — after one of
# these, where earlier text ended no longer matters.
_TEXT_LINE_OPS = {b"Td", b"TD", b"T*", b"Tm", b"'", b'"', b"BT", b"ET"}


def _strip_invisible_ops(data: bytes, tr: int = 0, on_do=None):
    """Drop the text-showing operators that draw with text render mode 3
    (invisible) from a content stream. ``tr`` is the render mode in force on
    entry (a form inherits its caller's); ``on_do(name, tr)`` is called for
    every ``Do``. Nothing else changes: drawing, images, visible text and the
    text state stay as they are. A hidden string directly followed — on the
    same line — by visible text is kept, because removing it would shift that
    visible text. Returns ``(new_bytes or None if unchanged, count)``."""
    from pypdf.generic import ContentStream, DecodedStreamObject
    s = DecodedStreamObject()
    s.set_data(data)
    cs = ContentStream(s, None)
    ops = cs.operations
    trs: list[int] = []
    stack: list[int] = []
    for operands, op in ops:
        if op == b"q":
            stack.append(tr)
        elif op == b"Q":
            if stack:
                tr = stack.pop()
        elif op == b"Tr" and operands:
            try:
                tr = int(operands[0])
            except (TypeError, ValueError):
                pass
        elif op == b"Do" and on_do is not None and operands:
            on_do(str(operands[0]), tr)
        trs.append(tr)
    # visible_next[i]: visible text follows op i on the same line (before any
    # operator that re-positions from the line start) — scanned back to front.
    visible_next = [False] * len(ops)
    follows = False
    for i in range(len(ops) - 1, -1, -1):
        visible_next[i] = follows
        op = ops[i][1]
        if op in _TEXT_LINE_OPS:
            follows = False
        elif op in (b"Tj", b"TJ") and trs[i] != 3:
            follows = True
    new_ops, removed = [], 0
    for i, (operands, op) in enumerate(ops):
        if op in _TEXT_SHOW_OPS and trs[i] == 3:
            if not visible_next[i]:
                removed += 1
                if op == b"'":            # ' = T* + Tj: keep the line move
                    new_ops.append(([], b"T*"))
                elif op == b'"':          # " = Tw, Tc, T* + Tj
                    if len(operands) >= 3:
                        new_ops.append(([operands[0]], b"Tw"))
                        new_ops.append(([operands[1]], b"Tc"))
                    new_ops.append(([], b"T*"))
                continue
        new_ops.append((operands, op))
    if not removed:
        return None, 0
    cs.operations = new_ops
    return cs.get_data(), removed


def _form_page_users(doc) -> dict:
    """xref of each Form XObject -> how many pages use it (directly or nested)."""
    users: dict = {}
    for p in doc:
        try:
            for x in {xo[0] for xo in p.get_xobjects()}:
                users[x] = users.get(x, 0) + 1
        except Exception:
            log.debug("could not list form xobjects", exc_info=True)
    return users


def _remove_invisible_text(page, form_users: dict | None = None) -> int:
    """Delete the page's *invisible* text (render mode 3 — what OCR adds on top
    of a scan) so the page can be recognised again. Only the text-showing
    operators drawn in render mode 3 are dropped from the page's content (and
    from Form XObjects used by this page alone); visible text, drawings,
    images and annotations — including pending Redact annotations — are never
    touched. Returns how many text-showing operators were removed."""
    try:
        if not any(s.get("type") == 3 for s in page.get_texttrace()):
            return 0
    except Exception:
        log.debug("text trace unavailable", exc_info=True)
        return 0
    doc = page.parent
    try:
        forms: dict = {}
        for xref, name, invoker, _bbox in page.get_xobjects():
            forms.setdefault(invoker, {})[name] = xref
    except Exception:
        forms = {}
    if forms and form_users is None:
        form_users = _form_page_users(doc)
    done: set = set()
    total = [0]

    def process(data: bytes, tr: int, invoker: int):
        def on_do(name, tr_now):
            xref = forms.get(invoker, {}).get(name.lstrip("/"))
            # A form shared with other pages is left alone: changing it would
            # strip their text layer too.
            if xref is None or xref in done or (form_users or {}).get(xref, 0) > 1:
                return
            done.add(xref)
            try:
                new = process(doc.xref_stream(xref) or b"", tr_now, xref)
                if new is not None:
                    for key in ("Filter", "DecodeParms"):
                        doc.xref_set_key(xref, key, "null")
                    doc.update_stream(xref, new)
            except Exception:
                log.debug("could not clean form xobject %s", xref, exc_info=True)
        new, n = _strip_invisible_ops(data, tr, on_do)
        total[0] += n
        return new

    try:
        new = process(page.read_contents() or b"", 0, 0)
        if new is not None:
            # A fresh stream for this page only: the old ones may be shared.
            xref = doc.get_new_xref()
            doc.update_object(xref, "<<>>")
            doc.update_stream(xref, new)
            doc.xref_set_key(page.xref, "Contents", f"{xref} 0 R")
    except Exception:
        log.debug("could not remove the invisible text layer", exc_info=True)
        return 0
    return total[0]


def _hidden_text_chars(page) -> int:
    """How many characters the page draws invisibly (render mode 3)."""
    try:
        return sum(len(s.get("chars", ())) for s in page.get_texttrace()
                   if s.get("type") == 3)
    except Exception:
        log.debug("text trace unavailable", exc_info=True)
        return 0


def _page_has_text(page, threshold: int = 8, visible_only: bool = False) -> bool:
    """True if the page is already searchable. A scanned page that merely
    carries a small text stamp (fax header line, Bates number, "Page 3 of 9")
    still needs OCR, so a short text on a page that is mostly one big image
    doesn't count. With ``visible_only`` an invisible (OCR) text layer is
    ignored: "would this page still count as text without its old layer?"."""
    if visible_only:
        try:
            txt = "".join(chr(c[0]) for s in page.get_texttrace()
                          if s.get("type") != 3 for c in s.get("chars", ())
                          if c[0] > 0).strip()
        except Exception:
            log.debug("text trace unavailable", exc_info=True)
            return True                  # can't tell: treat it as real text
    else:
        txt = page.get_text("text").strip()
    if len(txt) < threshold:
        return False
    if len(txt) >= 200:                  # real body text
        return True
    # An invisible text layer (render mode 3) is exactly what OCR adds: the
    # page is already searchable, however few words it has. (Without this, a
    # short OCR'd page looked like "a scan with a stamp" and OCR ran again,
    # doubling the text layer.)
    if not visible_only and _hidden_text_chars(page) >= threshold:
        return True
    try:
        import fitz
        area = abs(page.rect)
        for info in page.get_image_info():
            if area and abs(fitz.Rect(info["bbox"])) >= 0.5 * area:
                return False             # a scan with a stamp → OCR it
    except Exception:
        pass
    return True


# Fonts able to carry non-WinAnsi OCR text (Arabic, Cyrillic, Polish ł, Czech č,
# Turkish ş…) in the invisible layer. Base-14 "helv" can't, which turned those
# characters into garbage and made the "searchable" PDF unsearchable. Glyph
# coverage is verified before a font is used.
_OCR_FONT_FILES = (
    r"C:\Windows\Fonts\segoeui.ttf", r"C:\Windows\Fonts\arial.ttf",
    r"C:\Windows\Fonts\tahoma.ttf",
    "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
    "/Library/Fonts/Arial Unicode.ttf",
    "/System/Library/Fonts/Supplemental/Tahoma.ttf",
    "/System/Library/Fonts/Supplemental/Arial.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
)
_OCR_BUILTIN_FONTS = ("china-s", "japan", "korea", "china-t")
_ocr_font_cache: dict = {}


def _ocr_font_obj(key: str, fontfile: str | None):
    import fitz
    if key not in _ocr_font_cache:
        try:
            _ocr_font_cache[key] = (fitz.Font(fontfile=fontfile) if fontfile
                                    else fitz.Font(key))
        except Exception:
            _ocr_font_cache[key] = None
    return _ocr_font_cache[key]


def _ocr_text_font(chars: set) -> tuple[str, str | None]:
    """(fontname, fontfile) for insert_text that can encode every character in
    *chars*. Returns ("", None) when no available font covers them."""
    import os
    try:
        "".join(chars).encode("cp1252")
        return "helv", None               # plain WinAnsi → the Base-14 font
    except UnicodeEncodeError:
        pass
    cands = [(p, p) for p in _OCR_FONT_FILES if os.path.exists(p)]
    cands += [(name, None) for name in _OCR_BUILTIN_FONTS]
    for key, ff in cands:
        f = _ocr_font_obj(key, ff)
        if f is not None and all(f.has_glyph(ord(c)) for c in chars):
            return ("ocrtext", ff) if ff else (key, None)
    return "", None


def _ocr_fit_fontsize(text: str, box_w: float, box_h: float, fontname: str,
                      font=None) -> float:
    """Font size for an invisible OCR line: from the line's height, then shrunk
    so the text fits the recognised box's width. Sizing from height alone made
    long lines run past the page edge, and text beyond the edge can't be
    searched or copied — the last words of long lines were lost."""
    import fitz
    fs = max(4.0, box_h * 0.9)
    try:
        if font is not None:
            width = font.text_length(text, fontsize=fs)
        else:
            width = fitz.get_text_length(text, fontname=fontname or "helv", fontsize=fs)
    except Exception:
        return fs
    if width > box_w > 0:
        fs = max(2.0, fs * box_w / width)
    return fs


def _is_rtl(text: str) -> bool:
    """True when a line is mostly right-to-left script (Arabic / Hebrew)."""
    rtl = ltr = 0
    for c in text:
        o = ord(c)
        if 0x0590 <= o <= 0x08FF or 0xFB1D <= o <= 0xFDFF or 0xFE70 <= o <= 0xFEFF:
            rtl += 1
        elif c.isalpha():
            ltr += 1
    return rtl > ltr


def _norm_extract_text(u: str) -> str:
    """How a glyph's text should come back out of the PDF: Arabic presentation
    forms as their base letters (what people type and search for) and a
    no-break space as a plain space."""
    import unicodedata
    out = []
    for c in u:
        o = ord(c)
        if 0xFB50 <= o <= 0xFDFF or 0xFE70 <= o <= 0xFEFF:
            out.append(unicodedata.normalize("NFKC", c))
        elif c == " ":
            out.append(" ")
        else:
            out.append(c)
    return "".join(out)


def _parse_tounicode(cm: str) -> dict[int, str]:
    """Glyph code → text for a ToUnicode CMap (bfchar + bfrange forms)."""
    import re

    def _dec(h: str) -> str:
        return bytes.fromhex(h).decode("utf-16-be", "replace")

    gmap: dict[int, str] = {}
    for blk in re.findall(r"beginbfchar(.*?)endbfchar", cm, re.S):
        for g, u in re.findall(r"<([0-9a-fA-F]+)>\s*<([0-9a-fA-F]+)>", blk):
            gmap[int(g, 16)] = _dec(u)
    for blk in re.findall(r"beginbfrange(.*?)endbfrange", cm, re.S):
        for lo, hi, rest in re.findall(
                r"<([0-9a-fA-F]+)>\s*<([0-9a-fA-F]+)>\s*(\[[^\]]*\]|<[0-9a-fA-F]+>)", blk):
            lo_i, hi_i = int(lo, 16), int(hi, 16)
            if rest.startswith("["):
                for k, u in enumerate(re.findall(r"<([0-9a-fA-F]+)>", rest)):
                    gmap[lo_i + k] = _dec(u)
            else:
                start = bytes.fromhex(rest[1:-1])
                base = int.from_bytes(start, "big")
                for k in range(hi_i - lo_i + 1):
                    gmap[lo_i + k] = (base + k).to_bytes(len(start), "big").decode(
                        "utf-16-be", "replace")
    return gmap


def _build_tounicode(gmap: dict[int, str]) -> bytes:
    items = sorted(gmap.items())
    body = []
    for i in range(0, len(items), 100):
        chunk = items[i:i + 100]
        body.append(f"{len(chunk)} beginbfchar")
        body += [f"<{g:04x}> <{u.encode('utf-16-be').hex()}>" for g, u in chunk]
        body.append("endbfchar")
    return ("/CIDInit /ProcSet findresource begin\n12 dict begin\nbegincmap\n"
            "/CIDSystemInfo <</Registry(Adobe)/Ordering(UCS)/Supplement 0>> def\n"
            "/CMapName /Adobe-Identity-UCS def\n/CMapType 2 def\n"
            "1 begincodespacerange\n<0000> <FFFF>\nendcodespacerange\n"
            + "\n".join(body)
            + "\nendcmap\nCMapName currentdict /CMap defineresource pop\nend\nend\n"
            ).encode("latin-1")


def _normalize_tounicode(doc, pages) -> None:
    """Rewrite the ToUnicode maps of the fonts on *pages* so the invisible OCR
    text extracts and searches as normal text. A glyph shared by several code
    points (an Arabic letter and its isolated form, space and NBSP) is otherwise
    mapped back to the "wrong" one: Arabic came out as unsearchable
    presentation forms and spaces as NBSP."""
    import re
    seen: set = set()
    for pno in pages:
        for f in doc.get_page_fonts(pno, full=True):
            xref = f[0]
            if xref in seen:
                continue
            seen.add(xref)
            try:
                m = re.search(r"/ToUnicode (\d+) 0 R", doc.xref_object(xref))
                if not m:
                    continue
                tx = int(m.group(1))
                gmap = _parse_tounicode(doc.xref_stream(tx).decode("latin-1"))
                fixed = {g: _norm_extract_text(u) for g, u in gmap.items()}
                if fixed != gmap:
                    doc.update_stream(tx, _build_tounicode(fixed))
            except Exception:
                log.debug("couldn't normalise a ToUnicode map", exc_info=True)


# Reading a page takes far more memory than its picture: the recogniser keeps
# several float copies of it, and its own working memory grows with the page.
# Measured with RapidOCR 1.2 (the Windows build), which reads the page at full
# size: about 150 MB per megapixel on the CPU and 380 MB on the GPU, so an A0
# scan at 300 dpi (139 megapixels) needed over 20 GB and was refused. A page
# over this size is read at fewer dpi instead; an A3 page at 300 dpi and an A4
# page at 400 dpi are under it. Only the reading is affected: the page in the
# result is the original.
_OCR_MAX_PIXELS = 20_000_000
_OCR_MIN_DPI = 100            # a page that still doesn't fit in memory at this fails


def _ocr_render_dpi(page, dpi: int) -> int:
    """*dpi*, lowered for a page that would be over ``_OCR_MAX_PIXELS``."""
    r = page.rect
    px = max(1.0, abs(r.width) * dpi / 72.0) * max(1.0, abs(r.height) * dpi / 72.0)
    if px > _OCR_MAX_PIXELS:
        dpi = max(1, int(dpi * (_OCR_MAX_PIXELS / px) ** 0.5))
    return _fit_render_dpi(page, dpi)


def _render_page_image(page, dpi: int = _OCR_DPI):
    """Rasterise a page to an RGB numpy array for OCR. Returns (image, dpi)."""
    import numpy as np

    dpi = _clampi(dpi, 72, 600, _OCR_DPI)
    fit = _ocr_render_dpi(page, dpi)        # a huge page: fewer dpi, not GBs
    if fit < dpi:
        log.warning("OCR: page is very large — rendering at %d dpi instead of %d", fit, dpi)
        dpi = fit
    pix = page.get_pixmap(dpi=dpi)
    img = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, pix.n)
    if pix.n == 4:
        img = np.ascontiguousarray(img[:, :, :3])
    elif pix.n == 1:
        img = np.ascontiguousarray(np.repeat(img, 3, axis=2))
    return img, dpi


_OCR_MAX_ASPECT = 50   # RapidOCR scales the long side to 2000 px and rounds to
                       # 32-px steps: past ~125:1 the short side becomes 0 and
                       # it raises. Pad very thin images to at most this ratio.


def _pad_thin_image(img):
    """Pad a very thin strip with white on the bottom / right so RapidOCR can
    resize it. Text coordinates are unchanged (the content stays top-left)."""
    import numpy as np

    h, w = img.shape[:2]
    need = -(-max(h, w) // _OCR_MAX_ASPECT)        # ceil(long side / ratio)
    if min(h, w) >= need:
        return img
    pad = ((0, need - h), (0, 0)) if h < w else ((0, 0), (0, need - w))
    pad += ((0, 0),) * (img.ndim - 2)
    return np.pad(img, pad, mode="constant", constant_values=255)


def _run_ocr_engine(engine, img):
    """Invoke the OCR engine, tolerating older RapidOCR builds without use_cls."""
    img = _pad_thin_image(img)
    try:
        result, _ = engine(img, use_cls=True)
    except TypeError:                        # older RapidOCR without the kwarg
        result, _ = engine(img)
    return result


# The recogniser reads lines best when the text is roughly 20-50 px tall. Large
# text (headings, phone photos, zoomed scans — or any page rendered at 300-400
# dpi) made the detector split lines and drop characters: "RECEIPT page 1"
# came back as "RECEIPT r" + "page". Lines taller than _OCR_MAX_TEXT_PX trigger
# a second pass on a downscaled image that brings them to _OCR_TARGET_TEXT_PX.
_OCR_MAX_TEXT_PX = 90
_OCR_TARGET_TEXT_PX = 48
_OCR_MAX_DET_SIDE = 2600      # a huge page with nothing found also gets a smaller retry


def _ocr_line_height_px(result) -> float:
    """Median height (pixels) of the recognised lines; 0 when there are none."""
    hs = []
    for box, text, _score in (result or []):
        if str(text).strip():
            ys = [float(pt[1]) for pt in box]
            hs.append(max(ys) - min(ys))
    hs.sort()
    return hs[len(hs) // 2] if hs else 0.0


def _ocr_result_quality(result) -> float:
    """How much confident text a pass produced (characters x confidence)."""
    total = 0.0
    for _box, text, score in (result or []):
        try:
            total += len(str(text).strip()) * float(score if score is not None else 0.5)
        except (TypeError, ValueError):
            total += len(str(text).strip()) * 0.5
    return total


def _ocr_run_adaptive(engine, img):
    """Run OCR; if the text is too large for the model (or nothing was found on
    a very large image), run again on a downscaled copy and keep the better
    reading. Returns (result, scale) — *scale* maps the result's pixel
    coordinates back onto *img* (1.0 = no rescale)."""
    result = _run_ocr_engine(engine, img)
    h_img, w_img = img.shape[:2]
    med = _ocr_line_height_px(result)
    factor = 1.0
    if med > _OCR_MAX_TEXT_PX:
        factor = _OCR_TARGET_TEXT_PX / med
    elif not result and max(h_img, w_img) > _OCR_MAX_DET_SIDE:
        factor = 1800.0 / max(h_img, w_img)
    if factor >= 0.95:
        return result, 1.0
    try:
        import cv2
        small = cv2.resize(img, (max(1, int(w_img * factor)), max(1, int(h_img * factor))),
                           interpolation=cv2.INTER_AREA)
        second = _run_ocr_engine(engine, small)
    except Exception:
        log.debug("downscaled OCR pass failed", exc_info=True)
        return result, 1.0
    # The rescaled pass ran at a size the model is built for, so trust it —
    # unless it clearly found less text. (Comparing raw scores favoured the
    # oversized pass, whose split lines carry extra junk characters.)
    if _ocr_result_quality(second) >= 0.8 * _ocr_result_quality(result):
        return second, factor
    return result, 1.0


def _ocr_image_lines(engine, img, dpi: int,
                     min_score: float = _OCR_MIN_SCORE,
                     report: Report | None = None) -> list[tuple[str, tuple]]:
    """Run OCR on an already-rendered image; return [(text, (x0,y0,x1,y1))] in
    PDF points. Drops detections below ``min_score`` so noise stays out.

    Angle classification (``use_cls``) is requested so upside-down / 180°-rotated
    lines on a scan are still read in the correct orientation.

    On the GPU, inference is serialised process-wide by ``_ocr_infer_lock``: a
    DirectML ONNX session cannot be Run() from several threads at once (it
    faults the process, not a Python exception). Serialising *here* — the one
    place the engine is actually invoked — covers pages within a file AND the
    batch engine running several files at the same time. The GPU is a serial
    resource anyway, so this costs no real throughput. CPU inference is
    thread-safe and stays concurrent, up to ``_OCR_CPU_SLOTS`` at a time.

    With *report*, a page that was waiting for its turn checks for Cancel
    before it starts, so cancelling doesn't wait for every queued page.
    """
    if _ocr_must_serialise():
        with _ocr_infer_lock:
            if report is not None:
                _check_cancel(report)
            result, factor = _ocr_run_adaptive(engine, img)
    else:
        with _OCR_CPU_SLOTS:
            if report is not None:
                _check_cancel(report)
            result, factor = _ocr_run_adaptive(engine, img)
    scale = 72.0 / (dpi * factor)
    lines: list[tuple[str, tuple]] = []
    for box, text, score in (result or []):
        t = str(text).strip()
        if not t:
            continue
        try:
            if score is not None and float(score) < min_score:
                continue
        except (TypeError, ValueError):
            log.debug("unreadable OCR confidence score", exc_info=True)
        xs = [float(p[0]) for p in box]
        ys = [float(p[1]) for p in box]
        lines.append((t, (min(xs) * scale, min(ys) * scale,
                          max(xs) * scale, max(ys) * scale)))
    return lines


def _ocr_page_lines(engine, page, dpi: int = _OCR_DPI,
                    min_score: float = _OCR_MIN_SCORE) -> list[tuple[str, tuple]]:
    """OCR one page; return [(text, (x0, y0, x1, y1))] with coords in PDF points.
    Renders at ``dpi`` (clamped) for accuracy and filters low-confidence noise.
    A page that doesn't fit in the free memory is read again at fewer dpi,
    down to ``_OCR_MIN_DPI``, instead of failing the file."""
    while True:
        img, used_dpi = _render_page_image(page, dpi)
        try:
            return _ocr_image_lines(engine, img, used_dpi, min_score)
        except Exception as exc:
            if used_dpi <= _OCR_MIN_DPI or not _is_out_of_memory(exc):
                raise
        del img                              # free it before the smaller one
        dpi = max(_OCR_MIN_DPI, int(used_dpi * 0.7))       # half the pixels
        log.warning("OCR ran out of memory on a page; reading it again at %d dpi", dpi)


# Rough peak working memory of one concurrent CPU OCR inference on a large page.
_OCR_BYTES_PER_WORKER = 900 * 1024 * 1024


def _ocr_page_bytes(src: Path, indices: list[int], dpi: int) -> int:
    """Bytes of the largest of these pages as an RGB image at *dpi*."""
    doc = open_pdf(src)
    try:
        largest = 0
        for i in indices:
            r = doc[i].rect
            use = _ocr_render_dpi(doc[i], dpi) / 72.0
            largest = max(largest, int(abs(r.width) * use * abs(r.height) * use * 3))
        return largest
    finally:
        doc.close()


def _ocr_pages_concurrent(src: Path, indices: list[int],
                          report: Report,
                          dpi: int = _OCR_DPI,
                          lang: str = "latin") -> dict[int, list[tuple[str, tuple]]]:
    """OCR many pages of one PDF in parallel and return {page_index: lines}.

    The slow part — model inference — is concurrent (RapidOCR/onnxruntime is
    thread-safe and ~2.5× faster under concurrency), while rasterising stays on
    one thread (a fitz document is not thread-safe). Output is byte-identical to
    OCRing page-by-page; only the speed differs. Memory is bounded by processing
    in chunks. Used for a *single* file — the batch engine already parallelises
    across files, but pages within one file were previously sequential.
    """
    import concurrent.futures
    import os

    engine = _make_ocr_engine(lang, report)
    if not indices:
        return {}
    cpu = os.cpu_count() or 4
    workers = max(1, min(len(indices), max(2, cpu // 2), 8))
    # On the GPU, run one page at a time: DirectML ONNX sessions are NOT safe for
    # concurrent Run() across threads (it crashes), and the GPU is the serial
    # resource anyway — serial GPU is still far faster than concurrent CPU.
    # CPU keeps its multi-thread speedup. (Checked per session: after a partial
    # fallback some of the engine's sessions may still be on DirectML.)
    if _ocr_must_serialise():
        workers = 1
    # Each concurrent CPU inference needs its own working memory (large pages at
    # 300-400 dpi): don't start more than the free RAM comfortably allows.
    # The largest page that is read (_OCR_MAX_PIXELS) is 60 MB of pixels by
    # itself, and is copied a few times on the way to the recogniser.
    page_bytes = _ocr_page_bytes(src, indices, dpi)
    avail = available_memory_bytes()
    if avail:
        workers = max(1, min(workers, int(
            avail // (_OCR_BYTES_PER_WORKER + 4 * page_bytes))))

    def _serial(todo: list[int], out: dict) -> dict:
        doc = open_pdf(src)
        try:
            for i in todo:
                _check_cancel(report)
                out[i] = _ocr_page_lines(engine, doc[i], dpi)
                _progress(report, len(out), len(indices))
            return out
        finally:
            doc.close()

    if workers == 1:
        return _serial(list(indices), {})

    results: dict[int, list] = {}
    chunk = workers * 2 if page_bytes < 64 << 20 else workers
    imgs: dict = {}
    doc = open_pdf(src)
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
            done = 0
            for start in range(0, len(indices), chunk):
                _check_cancel(report)
                batch = indices[start:start + chunk]
                imgs.clear()                 # free the last pages before these
                imgs.update((i, _render_page_image(doc[i], dpi)) for i in batch)  # (1 thread)
                for i, lines in zip(batch, ex.map(
                        lambda i: _ocr_image_lines(engine, *imgs[i], report=report),
                        batch)):
                    results[i] = lines
                done += len(batch)
                _progress(report, done, len(indices))
    except Exception as exc:
        if not _is_out_of_memory(exc):
            raise
        # Running several pages at once ran out of memory ("bad allocation"):
        # finish the remaining pages one at a time instead of failing the file.
        log.warning("OCR ran low on memory with %d workers; continuing serially", workers)
        report("Low on memory — continuing OCR one page at a time.")
    else:
        return results
    finally:
        imgs.clear()                         # the pages that filled the memory
        try:
            doc.close()
        except Exception:
            pass
    # Out here, not in the handler: the error it holds keeps a page's pixels alive.
    return _serial([i for i in indices if i not in results], results)


def _is_out_of_memory(exc: BaseException) -> bool:
    """True for an allocation failure anywhere in the chain (MemoryError, or
    onnxruntime's "bad allocation" wrapped by RapidOCR)."""
    seen = 0
    while exc is not None and seen < 6:
        if isinstance(exc, MemoryError) or "bad allocation" in str(exc).lower() \
                or "bad_alloc" in str(exc).lower():
            return True
        exc = exc.__cause__ or exc.__context__
        seen += 1
    return False


def _ocr_rows(lines: list[tuple[str, tuple]],
              rtl: bool = False) -> list[tuple[str, float, float, float]]:
    """Group OCR fragments into visual rows for clean, readable output.

    Fragments whose vertical centres are within a tolerance of each other are
    treated as one line and joined in reading order. Returns
    ``[(row_text, x_left, y_top, row_height)]`` ordered top→bottom. For a
    right-to-left script (``rtl``) fragments on a row are joined right→left so
    the recovered text reads naturally.
    """
    if not lines:
        return []
    items = []  # (text, x0, y0, height, y_center)
    for text, (x0, y0, x1, y1) in lines:
        items.append((text, x0, y0, max(1.0, y1 - y0), (y0 + y1) / 2.0))
    heights = sorted(it[3] for it in items)
    med_h = heights[len(heights) // 2] or 10.0
    tol = max(4.0, med_h * 0.6)

    items.sort(key=lambda it: it[4])  # by vertical centre
    rows: list[list] = [[items[0]]]
    centre = items[0][4]
    for it in items[1:]:
        if abs(it[4] - centre) <= tol:
            rows[-1].append(it)
        else:
            rows.append([it])
        centre = sum(c[4] for c in rows[-1]) / len(rows[-1])

    out: list[tuple[str, float, float, float]] = []
    for row in rows:
        row.sort(key=lambda it: it[1], reverse=rtl)  # reading order (RTL = right→left)
        text = " ".join(c[0] for c in row).strip()
        if not text:
            continue
        out.append((text, min(c[1] for c in row),
                    min(c[2] for c in row), max(c[3] for c in row)))
    return out


def _rows_to_paragraphs(rows: list[tuple[str, float, float, float]]) -> list[str]:
    """Reflow visual OCR rows into readable paragraphs.

    Consecutive rows with normal line spacing are merged into one paragraph;
    a larger vertical gap, or a clearly indented new line, starts a new one.
    Words split across a line break with a trailing hyphen are re-joined
    (``inter-\\nnational`` → ``international``). Produces clean, editable prose
    instead of one stranded paragraph per scanned line.
    """
    if not rows:
        return []
    heights = sorted(h for _, _, _, h in rows)
    med_h = heights[len(heights) // 2] or 10.0
    lefts = sorted(x for _, x, _, _ in rows)
    base_left = lefts[len(lefts) // 4]            # typical left margin (robust)

    paras: list[str] = []
    cur = ""
    prev_bottom = None
    for text, x_left, y_top, height in rows:
        gap = (y_top - prev_bottom) if prev_bottom is not None else 0.0
        indented = (x_left - base_left) > med_h * 1.2
        new_para = prev_bottom is not None and (gap > med_h * 0.8 or indented)
        if new_para and cur:
            paras.append(cur)
            cur = ""
        if not cur:
            cur = text
        elif cur.endswith("-") and len(cur) >= 2 and cur[-2].isalpha():
            cur = cur[:-1] + text.lstrip()        # de-hyphenate across the break
        else:
            cur = cur + " " + text
        prev_bottom = y_top + height
    if cur:
        paras.append(cur)
    return paras


# =========================================================================
# PDF → PowerPoint  (one slide per page)
# =========================================================================
_PPTX_MIN_PT, _PPTX_MAX_PT = 72.0, 56 * 72.0    # PowerPoint: slides are 1–56 inches


def _pptx_slide_size_pt(w: float, h: float) -> tuple[float, float]:
    """A slide size (points) PowerPoint accepts for a w×h-point page: scaled as
    a whole to fit 1–56 inches, keeping the shape; only an extreme shape (more
    than 56:1) is squared off at the limits."""
    w, h = max(1.0, float(w)), max(1.0, float(h))
    k = 1.0
    if max(w, h) > _PPTX_MAX_PT:
        k = _PPTX_MAX_PT / max(w, h)
    if min(w, h) * k < _PPTX_MIN_PT:
        k = _PPTX_MIN_PT / min(w, h)
    return (min(_PPTX_MAX_PT, max(_PPTX_MIN_PT, w * k)),
            min(_PPTX_MAX_PT, max(_PPTX_MIN_PT, h * k)))


def pdf_to_pptx(src: Path, out_dir: Path, opt: dict, report: Report) -> list[Path]:
    """Turn each PDF page into a slide.

    ``mode`` controls how:
      * ``auto``  (default) — extract editable text boxes where the page has a
        real text layer, with the page's pictures and drawings kept as one
        picture behind them; for image-only / scanned pages, OCR them (if
        enabled) or drop in the rendered page image so the slide is never
        empty (also when OCR recognises nothing).
      * ``text``  — editable text boxes only (small, fully editable; pictures
        and drawings are left out).
      * ``image`` — render every page as an exact image (pixel-perfect look,
        not editable).

    ``ocr`` (bool) — when a page has no text layer, recognise its text so it
    still becomes editable text boxes instead of a flat image.
    """
    import tempfile

    import fitz
    from pptx import Presentation
    from pptx.dml.color import RGBColor
    from pptx.util import Emu, Pt

    _require_readable_pdf(src)
    mode = opt.get("mode", "auto")
    ocr = bool(opt.get("ocr", False))
    ocr_engine = None
    out = build_output_path(src, out_dir, ".pptx", overwrite=opt.get("overwrite", False),
                            numbered=opt.get("same_as_source", False))
    doc = open_pdf(src)
    prs = Presentation()
    blank = prs.slide_layouts[6]
    EMU_PER_PT = 12700  # 914400 EMU per inch / 72 pt per inch

    # Pages can differ in size (the slide size comes from page 1): map each
    # page onto the slide with one uniform scale, centred, so nothing is
    # stretched or pushed off-slide.
    fit = {"s": 1.0, "dx": 0.0, "dy": 0.0}

    def set_fit(page) -> None:
        sw = prs.slide_width / EMU_PER_PT
        sh = prs.slide_height / EMU_PER_PT
        pr = page.rect
        s_ = min(sw / max(1.0, pr.width), sh / max(1.0, pr.height))
        fit.update(s=s_, dx=(sw - pr.width * s_) / 2.0, dy=(sh - pr.height * s_) / 2.0)

    def emu_x(v):
        return Emu(int((fit["dx"] + v * fit["s"]) * EMU_PER_PT))

    def emu_y(v):
        return Emu(int((fit["dy"] + v * fit["s"]) * EMU_PER_PT))

    def emu_len(v):
        return Emu(int(v * fit["s"] * EMU_PER_PT))

    def add_text_boxes(slide, page) -> int:
        import math
        boxes = 0
        rot_m = page.rotation_matrix       # text bboxes are in unrotated space
        for block in page.get_text("dict").get("blocks", []):
            if block.get("type", 0) != 0:
                continue  # 0 = text block
            for line in block.get("lines", []):
                spans = [s for s in line.get("spans", []) if s.get("text", "").strip()]
                if not spans:
                    continue
                text = "".join(s.get("text", "") for s in spans)
                ux0, uy0, ux1, uy1 = line["bbox"]
                dx_, dy_ = line.get("dir", (1.0, 0.0))
                # Direction the line reads on the slide (clockwise degrees).
                angle = (math.degrees(math.atan2(dy_, dx_)) + page.rotation) % 360
                snap = round(angle / 90.0) * 90 % 360
                if abs(((angle - snap + 180) % 360) - 180) < 1.0:
                    angle = snap
                vis = fitz.Rect(ux0, uy0, ux1, uy1) * rot_m
                vis.normalize()
                if angle in (0, 180):
                    tb = slide.shapes.add_textbox(
                        emu_x(vis.x0), emu_y(vis.y0),
                        emu_len(max(2, vis.width)), emu_len(max(8, vis.height)))
                else:
                    # Rotated text: a box of the line's own size, spun about the
                    # centre of where the line appears on the page.
                    along_x = abs(dx_) >= abs(dy_)
                    w = max(2.0, (ux1 - ux0) if along_x else (uy1 - uy0))
                    h = max(8.0, (uy1 - uy0) if along_x else (ux1 - ux0))
                    cx, cy = (vis.x0 + vis.x1) / 2.0, (vis.y0 + vis.y1) / 2.0
                    tb = slide.shapes.add_textbox(emu_x(cx - w / 2), emu_y(cy - h / 2),
                                                  emu_len(w), emu_len(h))
                if angle:
                    tb.rotation = float(angle)
                tf = tb.text_frame
                tf.word_wrap = False
                tf.margin_left = tf.margin_right = 0
                tf.margin_top = tf.margin_bottom = 0
                run = tf.paragraphs[0].add_run()
                run.text = text
                s0 = spans[0]
                run.font.size = Pt(max(6.0, float(s0.get("size", 12)) * fit["s"]))
                flags = int(s0.get("flags", 0))
                run.font.bold = bool(flags & 16)
                run.font.italic = bool(flags & 2)
                col = int(s0.get("color", 0))
                run.font.color.rgb = RGBColor((col >> 16) & 255, (col >> 8) & 255, col & 255)
                boxes += 1
        return boxes

    def add_ocr_boxes(slide, lines) -> int:
        # OCR ran on the rendered (already rotated) page, so coords are visual.
        for text, (x0, y0, x1, y1) in lines:
            tb = slide.shapes.add_textbox(emu_x(x0), emu_y(y0),
                                          emu_len(max(2, x1 - x0)),
                                          emu_len(max(8, y1 - y0)))
            tf = tb.text_frame
            tf.word_wrap = False
            tf.margin_left = tf.margin_right = 0
            tf.margin_top = tf.margin_bottom = 0
            run = tf.paragraphs[0].add_run()
            run.text = text
            run.font.size = Pt(max(7.0, min(40.0, (y1 - y0) * 0.85 * fit["s"])))
        return len(lines)

    def add_graphics_background(slide, page, i, tmp) -> bool:
        """Put the page's pictures and drawings (charts, logos, photos, table
        lines) on the slide as one picture *behind* the editable text boxes.

        The picture is rendered from a throw-away copy of the page with all
        text removed (a whole-page redaction that keeps images and line art),
        so the text is never drawn twice."""
        try:
            photos = page.get_image_info()
            if not photos and not page.get_drawings():
                return False
            # An OCR'd scan (text mostly invisible, render mode 3): its picture
            # *is* the text, so a background would show every line twice.
            trace = page.get_texttrace()
            hidden = sum(len(s.get("chars", ())) for s in trace if s.get("type") == 3)
            if hidden and hidden * 2 >= sum(len(s.get("chars", ())) for s in trace):
                return False
        except Exception:                   # noqa: BLE001
            return False
        one = fitz.open()
        try:
            one.insert_pdf(doc, from_page=i, to_page=i)
            p = one[0]
            rot = p.rotation
            if rot:
                p.set_rotation(0)           # redact in unrotated page space
            p.add_redact_annot(p.rect, fill=False, cross_out=False)
            p.apply_redactions(images=fitz.PDF_REDACT_IMAGE_NONE,
                               graphics=fitz.PDF_REDACT_LINE_ART_NONE)
            if rot:
                p.set_rotation(rot)
            pix = p.get_pixmap(dpi=_fit_render_dpi(p, 150))
            if pix.is_unicolor:             # e.g. only a white background box
                return False
            img_path = Path(tmp) / f"bg{i}.{'jpg' if photos else 'png'}"
            if photos:
                pix.save(str(img_path), jpg_quality=80)   # photos: JPEG keeps it small
            else:
                pix.save(str(img_path))                   # line art: PNG stays crisp
        except Exception:                   # noqa: BLE001
            return False                    # keep the text-only slide
        finally:
            one.close()
        slide.shapes.add_picture(str(img_path), emu_x(0), emu_y(0),
                                 width=emu_len(page.rect.width),
                                 height=emu_len(page.rect.height))
        return True

    try:
        if doc.page_count:
            r0 = doc[0].rect
            sw_pt, sh_pt = _pptx_slide_size_pt(r0.width, r0.height)
            if (round(sw_pt), round(sh_pt)) != (round(r0.width), round(r0.height)):
                report(f"The page is {r0.width / 72:.1f}×{r0.height / 72:.1f} in; "
                       "PowerPoint slides must be 1–56 in, so slides are "
                       f"{sw_pt / 72:.1f}×{sh_pt / 72:.1f} in and the content is scaled to fit.")
            prs.slide_width = Emu(int(sw_pt * EMU_PER_PT))
            prs.slide_height = Emu(int(sh_pt * EMU_PER_PT))
        with tempfile.TemporaryDirectory() as tmp:
            for i, page in enumerate(doc):
                _check_cancel(report)
                _progress(report, i, doc.page_count)
                slide = prs.slides.add_slide(blank)
                set_fit(page)
                has_text = _page_has_text(page)
                if mode == "image":
                    pass  # always render the page image (below)
                elif has_text:
                    # Graphics first so they sit underneath the text boxes.
                    bg = mode != "text" and add_graphics_background(slide, page, i, tmp)
                    n = add_text_boxes(slide, page)
                    report(f"Slide {i + 1}/{doc.page_count} — {n} editable text box(es)"
                           + (" over the page's pictures and drawings" if bg else ""))
                    continue
                elif ocr:
                    if ocr_engine is None:
                        ocr_engine = _make_ocr_engine(opt.get("ocr_lang", "latin"), report)
                    lines = _ocr_page_lines(ocr_engine, page)
                    if lines:
                        n = add_ocr_boxes(slide, lines)
                        report(f"Slide {i + 1}/{doc.page_count} — {n} OCR text box(es)")
                        continue
                    if mode == "text":
                        report(f"Slide {i + 1}/{doc.page_count} — OCR found no text")
                        continue
                    # Nothing recognised: keep the page as a picture (below).
                elif mode == "text":
                    report(f"Slide {i + 1}/{doc.page_count} — no text layer "
                           "(turn on OCR for scanned pages)")
                    continue
                # mode == image, or auto/text fallback to a page image
                pix = page.get_pixmap(dpi=_fit_render_dpi(page, 150))
                img_path = Path(tmp) / f"p{i}.png"
                pix.save(str(img_path))
                slide.shapes.add_picture(str(img_path), emu_x(0), emu_y(0),
                                         width=emu_len(page.rect.width),
                                         height=emu_len(page.rect.height))
                report(f"Slide {i + 1}/{doc.page_count} — page image")
            prs.save(str(out))
    finally:
        doc.close()
    return [out]


# =========================================================================
# Word → PDF   (engine chain: LibreOffice → MS Word → built-in fallback)
# =========================================================================
def word_to_pdf(src: Path, out_dir: Path, opt: dict, report: Report) -> list[Path]:
    """Convert a Word document to PDF, trying the best available engine.

    Order: bundled/installed LibreOffice (highest fidelity, cross-platform) →
    Microsoft Word via COM (Windows, exact) → a built-in pure-Python renderer
    (text, headings, basic styling and tables) so it always produces a PDF even
    with nothing installed.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    final = build_output_path(src, out_dir, ".pdf", overwrite=opt.get("overwrite", False),
                              numbered=opt.get("same_as_source", False))
    errors: list[str] = []

    soffice = ensure_libreoffice(report)
    if soffice:
        try:
            _word_to_pdf_libreoffice(soffice, src, out_dir, final, report)
            return [final]
        except Exception as exc:  # noqa: BLE001
            errors.append(f"LibreOffice: {exc}")
    # Cancel stops LibreOffice by killing it, which lands here as a failure:
    # stop, rather than convert the whole file again with the next engine.
    _check_cancel(report)

    try:
        if _word_to_pdf_msword(src, final, report):
            return [final]
    except Exception as exc:  # noqa: BLE001
        errors.append(f"Microsoft Word: {exc}")
    _check_cancel(report)

    try:
        _word_to_pdf_python(src, final, report)
        return [final]
    except Exception as exc:  # noqa: BLE001
        errors.append(f"Built-in: {exc}")

    raise ProcessError("Word→PDF failed with every engine. " + " | ".join(errors))


# External Office automation — LibreOffice (headless) and Microsoft Office (COM)
# — is effectively single-instance: concurrent / rapid invocations collide on a
# profile or COM lock and HANG. We serialise every Office conversion with one
# lock, and give each LibreOffice run its own throw-away UserInstallation profile.
# Reliable for a whole batch of Office files, even with a quickstarter running.
_office_lock = threading.Lock()


def _lo_run(args: list, src: Path, profile: Path):
    """Run LibreOffice on *src*, which gets 5 minutes and 5 s more per MB: a
    500 MB spreadsheet needs far longer than 5 minutes, but a hang has to end.
    Its temporary files go into its *profile* folder: ended early, it leaves them."""
    temp = profile / "temp"
    temp.mkdir()
    limit = 300 + 5 * ((src.stat().st_size if src.exists() else 0) >> 20)
    try:
        return run_subprocess(args, timeout=limit, temp=temp)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"it hadn't finished after {limit // 60} minutes. Try splitting "
                           "the file into smaller ones") from None


def _run_libreoffice(soffice: str, src: Path, out_dir: Path, final: Path,
                     report: Report, label: str = "LibreOffice") -> None:
    import shutil
    import tempfile

    import os

    report(f"{label} converting to PDF…")
    profile = Path(tempfile.mkdtemp(prefix="mico360_lo_"))
    # LibreOffice always writes "<outdir>/<stem>.pdf" and silently overwrites an
    # existing file of that name. Point it at a PRIVATE staging folder — never
    # the real output folder — so a user's existing report.pdf (or an earlier
    # output in this batch with the same stem) can't be clobbered. Stage on the
    # output volume when possible so the final move is an atomic rename.
    try:
        stage = tempfile.mkdtemp(prefix=".mico360_lo_out_", dir=str(out_dir))
    except OSError:
        stage = tempfile.mkdtemp(prefix="mico360_lo_out_")
    args = [soffice, "--headless", "--norestore", "--invisible", "--nodefault",
            "--nolockcheck", f"-env:UserInstallation={profile.as_uri()}",
            "--convert-to", "pdf", "--outdir", stage, str(src)]
    try:
        with _office_lock:
            proc = _lo_run(args, src, profile)
        produced = Path(stage) / f"{src.stem}.pdf"
        if (proc.returncode != 0 or not produced.exists()
                or produced.stat().st_size == 0):
            # stdout only repeats the command: a crash or a lack of memory says nothing.
            raise RuntimeError((proc.stderr or "").strip()[:200]
                               or "it stopped without writing a PDF")
        # `final` is our reserved, collision-free name: replace only that file.
        try:
            os.replace(str(produced), str(final))
        except OSError:                       # staging fell back to another drive
            shutil.copyfile(str(produced), str(final))
    finally:
        remove_folder(profile)
        remove_folder(Path(stage))


def _word_to_pdf_libreoffice(soffice: str, src: Path, out_dir: Path,
                             final: Path, report: Report) -> None:
    _run_libreoffice(soffice, src, out_dir, final, report)


# Office automation constants.
_MSO_AUTOMATION_SECURITY_FORCE_DISABLE = 3   # no macros / VBA in opened files
_WD_ALERTS_NONE = 0
_WD_DO_NOT_SAVE_CHANGES = 0
_WD_EXPORT_FORMAT_PDF = 17                   # also wdFormatPDF for SaveAs2


class _OfficeProcess:
    """An Office program with the two methods Cancel needs to end it."""

    def __init__(self, hwnd: int) -> None:
        import ctypes
        from ctypes import wintypes
        pid = wintypes.DWORD()
        ctypes.windll.user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
        self._k32 = ctypes.WinDLL("kernel32")
        self._k32.OpenProcess.restype = wintypes.HANDLE
        # SYNCHRONIZE | PROCESS_TERMINATE
        self._handle = wintypes.HANDLE(self._k32.OpenProcess(0x100001, False, pid))
        if not pid.value or not self._handle:
            raise OSError("no such process")

    def poll(self):
        return None if self._k32.WaitForSingleObject(self._handle, 0) == 0x102 else 0

    def kill(self) -> None:
        self._k32.TerminateProcess(self._handle, 1)

    def see_off(self, seconds: int = 30) -> None:
        """End it if it is still there this long after its work: Office now and
        then ignores Quit and stays in the background."""
        self._k32.WaitForSingleObject(self._handle, seconds * 1000)
        self.kill()                          # does nothing once it has ended
        self._k32.CloseHandle(self._handle)


@contextmanager
def _endable(app, window):
    """Let Cancel and closing the app end *app*, a private Office program, while
    it works: a call into Office can't be interrupted, and a 500 MB spreadsheet
    keeps Excel busy for many minutes. ``window()`` gives its window handle."""
    import mico360.core.util as util
    owner, proc = getattr(util._tls, "owner", None), None
    try:
        if app.UserControl is False:         # never one the user opened
            proc = _OfficeProcess(int(window()))
    except Exception:
        log.debug("Office can't be ended early", exc_info=True)
    if proc is None:
        yield
        return
    register_child(proc, owner)
    try:
        if owner is not None and owner.is_set():       # cancelled while it started
            proc.kill()
        yield
    finally:
        unregister_child(proc)
        threading.Thread(target=proc.see_off, daemon=True).start()


def _word_com_export(win32, src: Path, final: Path) -> None:
    """Export ``src`` to PDF with a PRIVATE, hidden Word instance (DispatchEx,
    never the user's running Word) that has macros and auto-macros disabled and
    opens the file read-only. Only that instance is closed afterwards."""
    app = None
    doc = None
    try:
        app = win32.DispatchEx("Word.Application")
        app.Visible = False
        app.DisplayAlerts = _WD_ALERTS_NONE
        # Set BEFORE opening anything: no document macro may run.
        app.AutomationSecurity = _MSO_AUTOMATION_SECURITY_FORCE_DISABLE
        try:
            app.WordBasic.DisableAutoMacros(1)     # AutoOpen & co.
        except Exception:
            log.debug("Word: DisableAutoMacros unavailable", exc_info=True)
        doc = app.Documents.Open(str(src.resolve()), ConfirmConversions=False,
                                 ReadOnly=True, AddToRecentFiles=False)
        out = str(final.resolve())
        with _endable(app, lambda: doc.ActiveWindow.Hwnd):
            try:
                doc.ExportAsFixedFormat(out, _WD_EXPORT_FORMAT_PDF)
            except Exception:
                log.debug("Word: ExportAsFixedFormat failed; trying SaveAs2",
                          exc_info=True)
                doc.SaveAs2(out, FileFormat=_WD_EXPORT_FORMAT_PDF)
    finally:
        if doc is not None:
            try:
                doc.Close(_WD_DO_NOT_SAVE_CHANGES)
            except Exception:
                log.debug("Word: document did not close cleanly", exc_info=True)
        if app is not None:          # our own instance only
            try:
                app.Quit(_WD_DO_NOT_SAVE_CHANGES)
            except Exception:
                log.debug("Word did not quit cleanly", exc_info=True)


def _word_to_pdf_msword(src: Path, final: Path, report: Report) -> bool:
    """Use Microsoft Word via COM (Windows). Returns False if pywin32 isn't
    present. Runs in a private, macro-disabled Word instance (see
    :func:`_word_com_export`); docx2pdf is no longer used because it attaches
    to — and then quits — the user's own running Word."""
    import sys
    if not sys.platform.startswith("win"):
        return False
    try:
        import win32com.client as win32
    except Exception:
        return False
    com_inited = False
    try:
        import pythoncom  # from pywin32; required for COM in a worker thread
        pythoncom.CoInitialize()
        com_inited = True
    except Exception:
        log.debug("COM initialisation failed (Office automation)", exc_info=True)
    try:
        report("Microsoft Word converting to PDF…")
        with _office_lock:          # serialise COM Office automation
            _word_com_export(win32, src, final)
    finally:
        if com_inited:
            try:
                pythoncom.CoUninitialize()
            except Exception:
                log.debug("COM teardown failed", exc_info=True)
    if not is_nonempty(final):
        raise RuntimeError("Word produced no output")
    return True


# Unicode TrueType fonts for the built-in Word→PDF renderer, per platform:
# (regular, bold, italic, bold-italic) — the first set whose regular font exists
# wins. reportlab's own Helvetica only covers Latin-1, so without these any
# Greek / Cyrillic / CJK text came out as empty boxes.
_BUILTIN_FONT_SETS = {
    "base": [
        ("{win}/arial.ttf", "{win}/arialbd.ttf", "{win}/ariali.ttf", "{win}/arialbi.ttf"),
        ("{win}/segoeui.ttf", "{win}/segoeuib.ttf", "{win}/segoeuii.ttf", "{win}/segoeuiz.ttf"),
        ("/System/Library/Fonts/Supplemental/Arial.ttf",
         "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
         "/System/Library/Fonts/Supplemental/Arial Italic.ttf",
         "/System/Library/Fonts/Supplemental/Arial Bold Italic.ttf"),
        ("/Library/Fonts/Arial.ttf", "/Library/Fonts/Arial Bold.ttf",
         "/Library/Fonts/Arial Italic.ttf", "/Library/Fonts/Arial Bold Italic.ttf"),
        ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
         "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
         "/usr/share/fonts/truetype/dejavu/DejaVuSans-Oblique.ttf",
         "/usr/share/fonts/truetype/dejavu/DejaVuSans-BoldOblique.ttf"),
        ("/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
         "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
         "/usr/share/fonts/truetype/liberation/LiberationSans-Italic.ttf",
         "/usr/share/fonts/truetype/liberation/LiberationSans-BoldItalic.ttf"),
    ],
    "cjk": [
        ("{win}/msyh.ttc", "{win}/msyhbd.ttc", None, None),
        ("{win}/simsun.ttc", None, None, None),
        ("{win}/msgothic.ttc", None, None, None),
        ("/System/Library/Fonts/Supplemental/Arial Unicode.ttf", None, None, None),
        ("/Library/Fonts/Arial Unicode.ttf", None, None, None),
        ("/usr/share/fonts/truetype/wqy/wqy-microhei.ttc", None, None, None),
        ("/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf", None, None, None),
    ],
    "hangul": [
        ("{win}/malgun.ttf", "{win}/malgunbd.ttf", None, None),
        ("/System/Library/Fonts/Supplemental/AppleGothic.ttf", None, None, None),
        ("/System/Library/Fonts/Supplemental/Arial Unicode.ttf", None, None, None),
        ("/usr/share/fonts/truetype/nanum/NanumGothic.ttf", None, None, None),
    ],
}
_builtin_fonts: list | None = None     # [(family_name, set_of_codepoints)], base first
_builtin_fonts_lock = threading.Lock()


def _builtin_pdf_fonts() -> list:
    """Register the OS's Unicode fonts with reportlab (once) and return
    ``[(family, codepoints)]`` in fallback order (base Latin/Greek/Cyrillic
    font first, then CJK, then Hangul). Empty if none are available — the
    renderer then keeps using Helvetica, as before."""
    global _builtin_fonts
    with _builtin_fonts_lock:
        if _builtin_fonts is not None:
            return _builtin_fonts
        import os

        from reportlab.lib.fonts import addMapping
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.ttfonts import TTFont

        win = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts")
        found: list = []

        def load(name: str, path: str | None):
            if not path:
                return None
            path = path.format(win=win)
            if not os.path.isfile(path):
                return None
            try:
                font = TTFont(name, path, subfontIndex=0) if path.lower().endswith(".ttc") \
                    else TTFont(name, path)
                pdfmetrics.registerFont(font)
                return font
            except Exception:                   # noqa: BLE001 (e.g. CFF outlines)
                log.debug("font %s not usable", path, exc_info=True)
                return None

        for key, sets in _BUILTIN_FONT_SETS.items():
            fam = f"Mico{key.title()}"
            for paths in sets:
                regular = load(fam, paths[0])
                if regular is None:
                    continue
                names = [fam]
                for suffix, path in zip(("-Bold", "-Italic", "-BoldItalic"), paths[1:]):
                    names.append(fam + suffix if load(fam + suffix, path) else None)
                bold = names[1] or fam
                italic = names[2] or fam
                bold_italic = names[3] or (names[1] and bold) or italic
                for b, i, n in ((0, 0, fam), (1, 0, bold), (0, 1, italic), (1, 1, bold_italic)):
                    addMapping(fam, b, i, n)
                found.append((fam, set(regular.face.charToGlyph)))
                break
        _builtin_fonts = found
        return found


def _rtl_or_complex(ch: str) -> str:
    """'rtl' for Hebrew/Arabic, 'complex' for scripts that need shaping
    (Indic, Thai, Khmer, Myanmar…), '' otherwise."""
    o = ord(ch)
    if 0x0590 <= o <= 0x08FF or 0xFB1D <= o <= 0xFDFF or 0xFE70 <= o <= 0xFEFF:
        return "rtl"
    if 0x0900 <= o <= 0x0DFF or 0x0E00 <= o <= 0x0EFF or 0x1000 <= o <= 0x109F \
            or 0x1780 <= o <= 0x17FF:
        return "complex"
    return ""


def _word_to_pdf_python(src: Path, final: Path, report: Report,
                        unicode_fonts: bool = True) -> None:
    """Pure-Python fallback: render the document's text with python-docx +
    reportlab. Preserves paragraphs, headings, bold/italic, hyperlink text and
    simple tables — not exact layout, but always works with no external
    program. Uses the OS's Unicode fonts (Arial / YaHei / Malgun …) so Greek,
    Cyrillic and CJK text render; right-to-left and other scripts that need
    shaping can't be shaped here, which is reported."""
    import html

    import docx  # python-docx
    from docx.table import Table as _Tbl
    from docx.text.hyperlink import Hyperlink as _Link
    from docx.text.paragraph import Paragraph as _Par
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import LETTER
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import inch
    from reportlab.platypus import (
        Paragraph,
        SimpleDocTemplate,
        Spacer,
        Table,
        TableStyle,
    )

    report("Converting with the basic built-in renderer (text, headings and simple "
           "tables only — install LibreOffice for faithful layout)…")
    document = docx.Document(str(src))
    try:
        fonts = _builtin_pdf_fonts() if unicode_fonts else []
    except Exception:                       # noqa: BLE001
        log.debug("Unicode fonts unavailable for the built-in renderer", exc_info=True)
        fonts = []
    base_font = fonts[0][0] if fonts and fonts[0][0] == "MicoBase" else None
    seen = {"rtl": False, "complex": False, "missing": 0}
    styles = getSampleStyleSheet()
    body_style = ParagraphStyle("body", parent=styles["Normal"], fontSize=11, leading=15)
    if base_font:
        body_style.fontName = base_font

    def heading_style(level: int) -> ParagraphStyle:
        size = max(12, 22 - 2 * level)
        st = ParagraphStyle(f"h{level}", parent=styles["Normal"], fontSize=size,
                            leading=size + 4, spaceBefore=8, spaceAfter=4,
                            textColor=colors.HexColor("#1A1A1A"))
        if base_font:
            st.fontName = base_font
        return st

    def font_for(ch: str) -> str | None:
        """Family that has a glyph for *ch* (None = the paragraph's own font)."""
        kind = _rtl_or_complex(ch)
        if kind:
            seen[kind] = True
        o = ord(ch)
        if ch.isspace() or (not base_font and o < 256):
            return None
        for fam, cps in fonts:
            if o in cps:
                return None if fam == base_font else fam
        seen["missing"] += 1
        return None

    def fontize(text: str) -> str:
        """Escape *text* and wrap stretches that the base font can't draw in a
        <font> tag naming a font that can (e.g. Chinese → Microsoft YaHei)."""
        out, cur, buf = [], None, []
        for ch in text:
            f = font_for(ch)
            if f != cur and buf:
                seg = html.escape("".join(buf))
                out.append(f'<font face="{cur}">{seg}</font>' if cur else seg)
                buf = []
            cur = f
            buf.append(ch)
        if buf:
            seg = html.escape("".join(buf))
            out.append(f'<font face="{cur}">{seg}</font>' if cur else seg)
        return "".join(out)

    def run_text(r) -> str:
        t = fontize(r.text or "")
        if not t:
            return ""
        if r.bold:
            t = f"<b>{t}</b>"
        if r.italic:
            t = f"<i>{t}</i>"
        if r.underline:
            t = f"<u>{t}</u>"
        return t

    def run_markup(par: _Par) -> str:
        # iter_inner_content() also yields hyperlinks, whose runs para.runs skips
        # (their text used to vanish from the PDF).
        parts = []
        for item in par.iter_inner_content():
            if isinstance(item, _Link):
                t = "".join(run_text(r) for r in item.runs)
                url = _hyperlink_url(item)
                if t and url:
                    t = (f'<a href="{html.escape(url, quote=True)}" color="#1155CC">'
                         f"{t}</a>")
                parts.append(t)
            else:
                parts.append(run_text(item))
        return "".join(parts) or fontize(par.text or "")

    def para_flowable(markup: str, plain: str, style) -> Paragraph:
        try:
            return Paragraph(markup, style)
        except Exception:                   # noqa: BLE001 — odd markup: plain text
            return Paragraph(fontize(plain), style)

    flow: list = []
    # Walk the body in document order so paragraphs and tables stay interleaved.
    parent = document.element.body
    for child in parent.iterchildren():
        if child.tag.endswith("}p"):
            par = _Par(child, document)
            text = run_markup(par)
            if not text.strip():
                flow.append(Spacer(1, 6))
                continue
            name = (par.style.name or "").lower() if par.style else ""
            if name.startswith("heading") or name == "title":
                try:
                    level = int(name.split()[-1])
                except (ValueError, IndexError):
                    level = 1
                flow.append(para_flowable(text, par.text, heading_style(level)))
            else:
                flow.append(para_flowable(text, par.text, body_style))
        elif child.tag.endswith("}tbl"):
            tbl = _Tbl(child, document)
            data = [[para_flowable("<br/>".join(run_markup(p) for p in c.paragraphs),
                                   c.text or "", body_style) for c in row.cells]
                    for row in tbl.rows]
            if data:
                t = Table(data, hAlign="LEFT")
                t.setStyle(TableStyle([
                    ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#B0B0B0")),
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                    ("LEFTPADDING", (0, 0), (-1, -1), 5),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 5),
                    ("TOPPADDING", (0, 0), (-1, -1), 3),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
                ]))
                flow.append(t)
                flow.append(Spacer(1, 8))

    if not flow:
        flow.append(Paragraph("(This document contained no extractable text.)", body_style))

    doc = SimpleDocTemplate(str(final), pagesize=LETTER,
                            leftMargin=0.9 * inch, rightMargin=0.9 * inch,
                            topMargin=0.9 * inch, bottomMargin=0.9 * inch)
    try:
        doc.build(flow)
    except Exception:                       # noqa: BLE001
        if not fonts:
            raise
        # A system font that reportlab can't embed must not fail a conversion
        # that worked before: redo it with the standard fonts.
        log.warning("built-in renderer: retrying without Unicode fonts", exc_info=True)
        _word_to_pdf_python(src, final, report, unicode_fonts=False)
        return
    if not is_nonempty(final):
        raise RuntimeError("no output produced")
    if seen["rtl"]:
        report("Warning: right-to-left text (Arabic/Hebrew) may not be shaped correctly "
               "in the basic renderer — install LibreOffice for faithful output.")
    if seen["complex"]:
        report("Warning: this script needs letter shaping, which the basic renderer "
               "can't do — install LibreOffice for faithful output.")
    if seen["missing"]:
        report(f"Warning: {seen['missing']} character(s) have no installed font and may "
               "show as boxes — install LibreOffice for faithful output.")


# =========================================================================
# PDF → Image  (per-file → one image per page)
# =========================================================================
def pdf_to_image(src: Path, out_dir: Path, opt: dict, report: Report) -> list[Path]:
    _require_readable_pdf(src)
    fmt = opt.get("format", "png").lower()
    dpi = _clampi(opt.get("dpi", 150), 72, 600, 150)
    overwrite = opt.get("overwrite", False)
    ext = {"jpg": ".jpg", "jpeg": ".jpg", "png": ".png", "webp": ".webp",
           "tiff": ".tiff", "bmp": ".bmp"}.get(fmt, ".png")
    dest = unique_dir(out_dir / src.stem)
    doc = open_pdf(src)
    outputs: list[Path] = []
    try:
        for i, page in enumerate(doc):
            _check_cancel(report)
            use = _fit_render_dpi(page, dpi)
            if use < dpi:
                report(f"Page {i + 1} is very large — rendered at {use} dpi instead "
                       f"of {dpi} to keep the image under "
                       f"{MAX_OUTPUT_PIXELS // 1_000_000} megapixels.")
            pix = page.get_pixmap(dpi=use)
            p = unique_path(dest / f"{src.stem}_page{i + 1}{ext}", overwrite)
            if ext == ".png":
                pix.save(str(p))  # native, keeps any alpha
            else:
                # PyMuPDF's pix.save only handles a few formats; use Pillow for
                # jpg / webp / bmp / tiff to guarantee correct encoding.
                import io

                from PIL import Image
                img = Image.open(io.BytesIO(pix.tobytes("png"))).convert("RGB")
                if ext == ".jpg":
                    img.save(p, quality=int(opt.get("jpeg_quality", 90)), optimize=True)
                else:
                    img.save(p)
            outputs.append(p)
            report(f"Page {i + 1}/{doc.page_count} → {p.name}")
            _progress(report, i + 1, doc.page_count)
    finally:
        doc.close()
    return outputs


# =========================================================================
# Image → PDF  (aggregate; one-per-image OR combined)
# =========================================================================
# =========================================================================
# SVG ⇄ image
# =========================================================================
_SVG_IMG_FMT = {"png": "PNG", "jpg": "JPEG", "jpeg": "JPEG", "webp": "WEBP"}


def svg_to_image(src: Path, out_dir: Path, opt: dict, report: Report) -> list[Path]:
    """Rasterise an SVG to a PNG / JPEG / WEBP image at a chosen width.

    Rendered with PyMuPDF (thread-safe, no GUI needed). Width 0 keeps the SVG's
    own size; a transparent background is kept for PNG/WEBP, and JPEG (which has
    no transparency) is flattened onto the chosen background colour."""
    import fitz
    from PIL import Image

    out_dir.mkdir(parents=True, exist_ok=True)
    fmt = str(opt.get("format", "png")).lower()
    pil_fmt = _SVG_IMG_FMT.get(fmt, "PNG")
    ext = ".jpg" if pil_fmt == "JPEG" else f".{fmt}"
    width = _clampi(opt.get("width", 1024), 0, 20000, 1024)
    bg = str(opt.get("background", "transparent")).lower()

    try:
        doc = fitz.open(str(src))
    except Exception as exc:
        raise _cant_read(src, exc)
    try:
        if doc.page_count == 0:
            raise ProcessError(f"'{src.name}' has no drawable content.")
        page = doc[0]
        native_w = page.rect.width or 1.0
        scale = (width / native_w) if width else 1.0
        scale = max(0.01, scale)
        fit = _fit_render_scale(native_w, page.rect.height or 1.0, scale)
        if fit < scale:                   # a tall / huge SVG: keep it under the cap
            report(f"The SVG is very large at that width — rendering at "
                   f"{int(native_w * fit)}px wide instead, to keep the image under "
                   f"{MAX_OUTPUT_PIXELS // 1_000_000} megapixels.")
            scale = fit
        report(f"Rendering SVG at {int(native_w * scale)}px wide…")
        pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=True)
        mode = "RGBA" if pix.alpha else "RGB"
        img = Image.frombytes(mode, (pix.width, pix.height), pix.samples)
    finally:
        doc.close()

    if pil_fmt == "JPEG" or bg == "white":
        canvas = Image.new("RGB", img.size, (255, 255, 255))
        if img.mode == "RGBA":
            canvas.paste(img, mask=img.split()[3])
        else:
            canvas.paste(img)
        img = canvas
    elif img.mode == "RGBA" and pil_fmt not in ("PNG", "WEBP"):
        img = img.convert("RGB")

    out = build_output_path(src, out_dir, ext, overwrite=opt.get("overwrite", False),
                            numbered=opt.get("same_as_source", False))
    save_kw = {"optimize": True} if pil_fmt == "PNG" else (
        {"quality": 92} if pil_fmt in ("JPEG", "WEBP") else {})
    img.save(str(out), pil_fmt, **save_kw)
    report(f"SVG → {pil_fmt} ({img.width}×{img.height}) → {out.name}")
    return [out]


def _image_to_svg_embed(src: Path, out: Path) -> None:
    """Wrap the raster image, unchanged, inside an SVG (exact, lossless)."""
    import base64

    import io

    from PIL import Image
    with Image.open(str(src)) as im:
        w, h = im.size
        rotated = _exif_orientation(im) not in (None, 1)
        if rotated:
            # A phone photo with an EXIF rotation: SVG renderers don't agree on
            # honouring it, so embed the pixels the way they're meant to look
            # (lossless PNG of the upright image) with matching dimensions.
            up = _upright(im)
            w, h = up.size
            buf = io.BytesIO()
            up.save(buf, "PNG")
            data, mime = buf.getvalue(), "image/png"
    if not rotated:
        mime = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                ".webp": "image/webp", ".gif": "image/gif",
                ".bmp": "image/bmp"}.get(src.suffix.lower())
        if mime:
            data = src.read_bytes()
        else:  # normalise odd formats (e.g. TIFF) to PNG so browsers can show them
            buf = io.BytesIO()
            with Image.open(str(src)) as im:
                im.save(buf, "PNG")
            data, mime = buf.getvalue(), "image/png"
    b64 = base64.b64encode(data).decode("ascii")
    out.write_text(
        f'<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" '
        f'viewBox="0 0 {w} {h}">\n'
        f'  <image width="{w}" height="{h}" '
        f'xlink:href="data:{mime};base64,{b64}" '
        f'xmlns:xlink="http://www.w3.org/1999/xlink"/>\n'
        f'</svg>\n', encoding="utf-8")


def image_to_svg(src: Path, out_dir: Path, opt: dict, report: Report) -> list[Path]:
    """Convert a raster image to SVG.

    * ``trace`` (default) vectorises the image into real SVG paths (best for
      logos / line art / flat graphics) using vtracer.
    * ``embed`` wraps the original image, unchanged, inside an SVG (exact —
      good for photos, where tracing looks poor)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    mode = str(opt.get("mode", "trace")).lower()
    # A damaged image must fail here: embedding (the tracer's fallback too)
    # reads only the header, so it turned a truncated file into an SVG with a
    # broken picture inside, reported as done.
    from PIL import Image
    try:
        with Image.open(str(src)) as probe:
            probe.load()
    except Image.DecompressionBombError:
        raise                                # explained as "too many pixels"
    except Exception as exc:
        raise ProcessError(f"Couldn't read the image '{src.name}' — it may be damaged "
                           f"({exc}).")
    out = build_output_path(src, out_dir, ".svg", overwrite=opt.get("overwrite", False),
                            numbered=opt.get("same_as_source", False))

    if mode == "embed":
        report("Embedding the image inside an SVG (exact)…")
        _image_to_svg_embed(src, out)
        report(f"Image → SVG (embedded) → {out.name}")
        return [out]

    # Trace to vector paths.
    try:
        import vtracer
    except Exception:
        _report_warning(report, "The vector tracer is unavailable, so the image was "
                                "embedded inside the SVG instead of traced.")
        _image_to_svg_embed(src, out)
        report(f"Image → SVG (embedded) → {out.name}")
        return [out]

    import tempfile

    from PIL import Image
    bw = str(opt.get("colors", "color")).lower() == "bw"
    report("Tracing the image to vector paths" + (" (black & white)…" if bw else "…"))
    # vtracer reads from a file. We always hand it a fresh PNG: for B&W we
    # threshold to two tones FIRST (vtracer's own colour options can't be passed
    # safely on this Python build), and otherwise normalise to RGBA PNG.
    import shutil
    workdir = Path(tempfile.mkdtemp(prefix="mico360_svg_"))
    work = workdir / (src.stem + ".png")
    try:
        with Image.open(str(src)) as raw:
            im = _upright(raw)
            if bw:
                im.convert("L").point(lambda p: 0 if p < 128 else 255).convert(
                    "RGB").save(str(work), "PNG")
            else:
                im.convert("RGBA").save(str(work), "PNG")
        # IMPORTANT: pass NO keyword args — on this build the kwarg path crashes
        # the native tracer. The defaults are full-colour smooth (spline) tracing.
        # vtracer 1.0 renamed convert_image_to_svg_py to convert_file.
        convert = (getattr(vtracer, "convert_image_to_svg_py", None)
                   or vtracer.convert_file)
        convert(str(work), str(out))
    except Exception as exc:
        # The tracer reads at most 512 MB of pixels, whatever the PC's memory.
        why = ("it has too many pixels: at most 134 megapixels can be traced"
               if "limit exceeded" in str(exc).lower() else exc)
        _report_warning(report, f"Tracing failed ({why}), so the image was embedded "
                                "inside the SVG instead.")
        _image_to_svg_embed(src, out)
        report(f"Image → SVG (embedded) → {out.name}")
        return [out]
    finally:
        shutil.rmtree(workdir, ignore_errors=True)   # don't leak a temp copy
    report(f"Image → SVG (vector trace{', B&W' if bw else ''}) → {out.name}")
    return [out]


# --- shared image helpers ---------------------------------------------------
def _exif_orientation(im) -> int | None:
    try:
        return im.getexif().get(0x0112)
    except Exception:
        return None


def _upright(im):
    """Apply the EXIF Orientation tag to the pixels (phone photos) so the result
    displays the right way up everywhere — including formats/viewers that ignore
    EXIF (PDF, many web tools). Safe no-op for images without the tag."""
    try:
        from PIL import ImageOps
        out = ImageOps.exif_transpose(im)
        return out if out is not None else im
    except Exception:
        return im


def _flatten_rgb(im, bg=(255, 255, 255)):
    """RGB copy of ``im`` with any transparency composited onto ``bg`` (white).
    A plain ``convert("RGB")`` exposes whatever colour hides behind transparent
    pixels (often black), which looks broken in JPEGs and PDFs."""
    from PIL import Image
    if im.mode in ("RGBA", "LA", "PA") or (im.mode == "P" and "transparency" in im.info):
        rgba = im.convert("RGBA")
        base = Image.new("RGB", rgba.size, bg)
        base.paste(rgba, mask=rgba.split()[-1])
        return base
    return im if im.mode == "RGB" else im.convert("RGB")


def _image_dpi(im) -> float | None:
    try:
        dpi = im.info.get("dpi")
        if dpi and float(dpi[0]) > 0:
            return float(dpi[0])
    except Exception:
        pass
    return None


# --- multi-page images (TIFF pages, animated WebP / PNG frames) --------------
_MULTI_PAGE_FMTS = {"tif", "tiff", "webp"}    # output formats that hold several


def _page_count(im) -> int:
    """How many pages / frames *im* really has. A camera JPEG opened as MPO
    carries a preview or depth map as a 2nd frame — that's not a page."""
    if (getattr(im, "format", None) or "").upper() == "MPO":
        return 1
    try:
        return max(1, int(getattr(im, "n_frames", 1) or 1))
    except Exception:
        return 1


_FRAMES_IN_MEMORY = 512 << 20      # more than this: decode the pages one at a time


class _Pages:
    """The pages of a large multi-page image, decoded one at a time as they are
    asked for. A list of them all doesn't fit in memory: a 250-page colour scan
    is a 570 MB file and 8.7 GB of pixels."""

    def __init__(self, im, count: int, report: Report | None = None, steps: tuple = ()):
        self._im, self._count, self._report, self._steps = im, count, report, steps

    def __len__(self) -> int:
        return self._count

    def __getitem__(self, i: int):
        self._im.seek(i)
        f = _upright(self._im)
        f = self._im.copy() if f is self._im else f
        for step in self._steps:
            f = step(f)
        return f

    def __iter__(self):
        return (self[i] for i in range(self._count))

    def mapped(self, step) -> "_Pages":
        return _Pages(self._im, self._count, self._report, (*self._steps, step))

    def writing(self, i: int) -> None:
        """Called as page *i* is about to be written: Cancel and progress."""
        if self._report is not None:
            _check_cancel(self._report)
            _progress(self._report, i, self._count)


class _RestOfPages:
    """Pages 2, 3... of a :class:`_Pages` as one multi-frame image, the way
    Pillow's animated-WebP writer reads its ``append_images``."""

    def __init__(self, pages: _Pages):
        self._pages, self._now = pages, None
        self.n_frames = len(pages) - 1

    def seek(self, i: int) -> None:
        self._now = None                     # free the last page first
        self._pages.writing(i + 1)
        self._now = self._pages[i + 1]

    def load(self):
        return self._now.load()

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self._now, name)


def _each_frame(frames, step):
    """``step(frame)`` for every frame: now for a list, when read for _Pages."""
    return frames.mapped(step) if isinstance(frames, _Pages) else [step(f) for f in frames]


def _read_frames(im, all_frames: bool = True, report: Report | None = None):
    """The pages / frames of *im*, each upright (EXIF orientation applied),
    plus the animation timing ({"duration": [...], "loop": n}) to carry over
    to an animated WebP. With ``all_frames`` False (or a one-page image) only
    the first one is returned, exactly as before multi-page support. Many large
    pages come as a :class:`_Pages`, which reads each one when it is needed."""
    n = _page_count(im) if all_frames else 1
    if n <= 1:
        return [_upright(im)], {}
    big = n * im.width * im.height * 4 > _FRAMES_IN_MEMORY
    frames, durations = [], []
    for i in range(n):
        im.seek(i)
        if big:
            if (im.format or "").upper() != "TIFF":
                im.load()                    # WebP fills in the duration on load
        else:
            f = _upright(im)
            frames.append(f if f is not im else im.copy())
        durations.append(im.info.get("duration"))
    if big:
        frames = _Pages(im, n, report)
    im.seek(0)
    timing: dict = {}
    if any(durations):
        timing["duration"] = [int(d or 0) for d in durations]
    if "loop" in im.info:
        timing["loop"] = im.info["loop"]
    return frames, timing


def _report_pages_dropped(report: Report, src: Path, n: int, fmt: str) -> None:
    """Say plainly that a multi-page source lost pages in a one-page format."""
    if n > 1:
        report(f"Note: '{src.name}' has {n} pages — only page 1 of {n} was kept "
               f"({fmt.upper().lstrip('.')} holds a single image). Choose TIFF or "
               "WebP, or use Image → PDF, to keep all pages.")


# --- a ceiling on the images the app itself creates -------------------------
# Pillow's decompression-bomb guard covers images we *read*; this covers the
# ones we *make* (resize up to 1000 %, rendering a huge PDF page or SVG).
MAX_OUTPUT_PIXELS = 500_000_000          # ≈ 2 GiB held as RGBA


def _check_output_pixels(w: int, h: int, what: str = "image") -> None:
    """Refuse — before anything is allocated — a user-chosen size that would
    make an image of more than MAX_OUTPUT_PIXELS."""
    if int(w) * int(h) > MAX_OUTPUT_PIXELS:
        gb = int(w) * int(h) * 4 / 1024 ** 3
        raise ProcessError(f"The {what} would be {int(w)}×{int(h)} pixels (≈{gb:.1f} GB "
                           "in memory) — too large. Choose a smaller size.")


def _fit_render_scale(width_pt: float, height_pt: float, scale: float) -> float:
    """*scale* (pixels per point), lowered if needed so that rendering a
    width_pt × height_pt page stays within MAX_OUTPUT_PIXELS."""
    px = max(1.0, width_pt * scale) * max(1.0, height_pt * scale)
    if px <= MAX_OUTPUT_PIXELS:
        return scale
    return scale * (MAX_OUTPUT_PIXELS / px) ** 0.5 * 0.999


def _fit_render_dpi(page, dpi: int) -> int:
    """*dpi*, lowered for a very large PDF page so its image fits the cap."""
    r = page.rect
    fit = _fit_render_scale(abs(r.width), abs(r.height), dpi / 72.0) * 72.0
    return dpi if fit >= dpi else max(1, int(fit))


_A4_LONG_IN = 11.69      # never make an image page longer than A4's long side


def _side_by_side(pages, work, size: int):
    """``work(page)`` for each of *pages*, in order, a few at a time: Pillow lets
    other threads run while it compresses. *size* is the memory one page takes."""
    from collections import deque
    from concurrent.futures import ThreadPoolExecutor
    free = available_memory_bytes()
    n = min(4, (os.cpu_count() or 1) // 2,
            4 if free is None else free // 4 // max(1, size * 3))
    if n < 2:
        yield from map(work, pages)
        return
    with ThreadPoolExecutor(n) as pool:
        waiting = deque()
        try:
            for page in pages:
                waiting.append(pool.submit(work, page))
                if len(waiting) >= n:
                    yield waiting.popleft().result()
            while waiting:
                yield waiting.popleft().result()
        finally:
            for job in waiting:
                job.cancel()


def _add_image_page(doc, path: Path, report: Report | None = None) -> int:
    """Append an image to a PyMuPDF document: one page, or one page per page /
    frame of a multi-page TIFF or animated WebP. Returns the pages added.

    One image is decoded at a time (memory stays bounded for big batches), the
    page is sized from the image's real DPI (capped so a 4000 px photo becomes an
    A4-sized page, not a 55-inch one), photos are turned upright and
    transparency lands on white. A JPEG that needs no rotation is embedded as
    its original bytes — no re-encoding, no quality loss."""
    import io

    from PIL import Image

    def _insert(data: bytes, w: int, h: int, dpi) -> None:
        real = dpi if (dpi and 100 <= dpi <= 1200) else 150.0
        eff = max(real, max(w, h) / _A4_LONG_IN)
        page = doc.new_page(width=w * 72.0 / eff, height=h * 72.0 / eff)
        page.insert_image(page.rect, stream=data)

    def _encoded(raw, fmt: str):
        im = _flatten_rgb(_upright(raw))
        buf = io.BytesIO()
        if fmt in ("JPEG", "MPO", "HEIF", "WEBP"):
            im.save(buf, "JPEG", quality=92, optimize=True)
        else:
            im.save(buf, "PNG", optimize=True)
        return buf.getvalue(), im.width, im.height

    with Image.open(path) as raw:
        dpi = _image_dpi(raw)
        fmt = (raw.format or "").upper()
        n = _page_count(raw)
        if n > 1:
            def _pages():
                for i in range(n):
                    if report is not None:
                        _check_cancel(report)
                        _progress_frac(report, 0.9 * i / n)      # then the saving
                    raw.seek(i)
                    page = _upright(raw)         # needs the file's own tags
                    yield (raw.copy() if page is raw else page), _image_dpi(raw) or dpi

            with closing(_side_by_side(
                    _pages(), lambda p: (*_encoded(p[0], fmt), p[1]),
                    raw.width * raw.height * 4)) as done:
                for page in done:
                    _insert(*page)
            return n
        w, h = raw.size
        if fmt == "JPEG" and _exif_orientation(raw) in (None, 1) \
                and raw.mode in ("RGB", "L"):
            data = path.read_bytes()
        else:
            data, w, h = _encoded(raw, fmt)
    _insert(data, w, h, dpi)
    return 1


def image_to_pdf(srcs: list[Path], out_dir: Path, opt: dict, report: Report) -> list[Path]:
    import fitz
    from PIL import Image
    Image.init()          # register every plugin (HEIC, WebP…) before opening

    out_dir.mkdir(parents=True, exist_ok=True)
    overwrite = opt.get("overwrite", False)
    combine = opt.get("combine", True)
    imgs = [s for s in srcs if s.suffix.lower() in IMAGE_EXTS]
    if not imgs:
        raise ProcessError("No supported image files were provided.")

    def _write(paths: list[Path], out: Path) -> None:
        doc = fitz.open()
        try:
            for j, p in enumerate(paths):
                _check_cancel(report)
                try:
                    _add_image_page(doc, p, report if len(paths) == 1 else None)
                except ProcessError:
                    raise
                except Exception as exc:
                    raise _cant_read(p, exc)
                if len(paths) > 1:
                    _progress(report, j + 1, len(paths))
            _save_pdf(doc, out, garbage=3, deflate=True)
        finally:
            doc.close()

    if combine:
        name = _safe_output_name(opt.get("output_name"), "images")
        out = unique_path(out_dir / f"{name}.pdf", overwrite)
        _write(imgs, out)
        report(f"Combined {len(imgs)} images → {out.name}")
        return [out]

    outputs: list[Path] = []
    numbered = opt.get("same_as_source", False)
    for j, p in enumerate(imgs):
        _check_cancel(report)
        # For "save next to source" in this aggregate tool, each PDF must land
        # beside its OWN image — not all beside the first one (the engine passes
        # a single base dir for aggregate units).
        dest = p.parent if numbered else out_dir
        out = build_output_path(p, dest, ".pdf", overwrite=overwrite, numbered=numbered)
        _write([p], out)
        outputs.append(out)
        report(f"{p.name} → {out.name}")
        _progress(report, j + 1, len(imgs))
    return outputs


# =========================================================================
# Image compression
# =========================================================================
_IMG_QUALITY = {"low": 85, "medium": 65, "high": 45}


def _visible_rgba(im):
    """*im* as RGBA, with every fully transparent pixel set to (0, 0, 0, 0):
    the colour hidden under alpha 0 can't be seen, and lossless WebP is free
    to change it."""
    from PIL import Image
    im = im.convert("RGBA")
    alpha = im.getchannel("A")
    if alpha.getextrema()[0] == 0:
        clear = Image.new("RGBA", im.size, (0, 0, 0, 0))
        im = Image.composite(im, clear, alpha.point(lambda a: 255 if a else 0))
    return im


def _same_pixels(fa, fb) -> bool:
    """Every channel of every pixel matches — colour AND alpha (Pillow 12's
    ``getbbox()`` on a difference image looks at alpha only for RGBA/LA).
    Compared a strip at a time: whole copies of a 177-megapixel image took 5 GB."""
    if fa.size != fb.size:
        return False
    w, h = fa.size
    step = max(1, 4_000_000 // max(1, w))
    return all(_same_strip(fa.crop(box), fb.crop(box)) for box in (
        (0, y, w, min(h, y + step)) for y in range(0, h, step)))


def _same_strip(fa, fb) -> bool:
    alpha_or_palette = {"RGBA", "LA", "PA", "P", "RGBa", "La"}
    if fa.mode == fb.mode and fa.mode not in alpha_or_palette:
        return fa.tobytes() == fb.tobytes()          # 16-bit, I, F, RGB, L, CMYK…
    single = {"1", "L", "I", "F", "I;16", "I;16L", "I;16B", "I;16N"}
    if fa.mode in single and fb.mode in single:      # e.g. I;16 vs I
        mode = "F" if "F" in (fa.mode, fb.mode) else "I"
        return fa.convert(mode).tobytes() == fb.convert(mode).tobytes()
    return _visible_rgba(fa).tobytes() == _visible_rgba(fb).tobytes()


def verify_image_identical(src_path, out_path) -> bool:
    """True if two images have the same frame count, dimensions, pixels (every
    frame, not just the first; every channel, alpha and palette colours
    included), resolution and EXIF orientation — used to confirm a lossless
    image operation changed nothing."""
    from PIL import Image
    try:
        a = Image.open(str(src_path))
        b = Image.open(str(out_path))
    except Exception:
        return False
    try:
        na = getattr(a, "n_frames", 1) or 1
        nb = getattr(b, "n_frames", 1) or 1
        if na != nb or a.size != b.size:
            return False
        da, db = _image_dpi(a), _image_dpi(b)
        if da and (not db or round(da) != round(db)):
            return False                    # resolution was lost
        if (_exif_orientation(a) or 1) != (_exif_orientation(b) or 1):
            return False                    # it would display rotated / flipped
        for i in range(na):
            a.seek(i)
            b.seek(i)
            a.load()
            b.load()
            if not _same_pixels(a, b):
                return False
            if na > 1 and (a.info.get("duration") or 0) != (b.info.get("duration") or 0):
                return False                # animation timing changed
        if na > 1 and (a.info.get("loop") or 0) != (b.info.get("loop") or 0):
            return False                    # plays a different number of times
        return True
    except Exception:
        return False
    finally:
        a.close()
        b.close()


def _animation_timing(im, frames: int) -> dict:
    """Every frame's own duration and the loop count of an animated image —
    without them Pillow writes all frames with the first frame's duration
    (100, 700, 1500 ms became 100, 100, 100)."""
    if frames <= 1:
        return {}
    durations = []
    try:
        for i in range(frames):
            im.seek(i)
            im.load()                       # WebP fills in a frame's duration on load
            durations.append(int(im.info.get("duration") or 0))
        loop = int(im.info.get("loop") or 0)
    finally:
        im.seek(0)
        im.load()
    return {"duration": durations, "loop": loop}


def _image_compress_lossless(src: Path, im, out_dir: Path, opt: dict,
                             before: int, report: Report) -> list[Path]:
    """Re-pack an image with ZERO pixel change. Same format, lossless codec
    settings. JPEG/BMP have no lossless gain → the original is kept verbatim.
    The result is verified pixel-identical to the original."""
    import shutil
    report("Lossless image compression — preserving every pixel…")
    ext = src.suffix.lower()
    out = build_output_path(src, out_dir, ext, name_suffix="_compressed",
                            overwrite=opt.get("overwrite", False),
                            numbered=opt.get("same_as_source", False))
    # Keep everything that makes the file "the same image": every frame of a
    # multi-page TIFF / animated WebP, the resolution (DPI), the colour profile
    # and EXIF (incl. the orientation tag — pixels are NOT rotated here).
    frames = getattr(im, "n_frames", 1) or 1
    meta = {k: im.info[k] for k in ("dpi", "icc_profile", "exif") if im.info.get(k)}
    saved = False
    try:
        if ext == ".png":
            if frames > 1:
                raise ValueError("animated PNG — kept as-is")
            im.save(out, format="PNG", optimize=True, **meta)
            saved = True
        elif ext == ".webp":
            im.save(out, format="WEBP", lossless=True, method=6,
                    save_all=frames > 1, **_animation_timing(im, frames),
                    **{k: v for k, v in meta.items() if k != "dpi"})
            saved = True
        elif ext in (".tif", ".tiff"):
            im.save(out, format="TIFF", compression="tiff_deflate",
                    save_all=frames > 1, **meta)
            saved = True
    except Exception as exc:
        report(f"Lossless re-pack unavailable ({exc}); keeping the original.")
        saved = False
    # JPEG/BMP (or any failure): copy the original — no lossless gain is possible.
    if not saved:
        shutil.copyfile(str(src), str(out))
    # Verify identical pixels; if not (or no size gain), keep the original.
    if not verify_image_identical(src, out) or out.stat().st_size >= before:
        shutil.copyfile(str(src), str(out))
        report(f"Already optimally packed — kept the original ({human_size(before)}); "
               "pixels verified identical ✓")
        return [out]
    after = out.stat().st_size
    report(f"{human_size(before)} → {human_size(after)} "
           f"({(1 - after / before) * 100:.0f}% smaller) — pixels verified identical ✓")
    return [out]


def image_compress(src: Path, out_dir: Path, opt: dict, report: Report) -> list[Path]:
    from PIL import Image

    if src.suffix.lower() not in IMAGE_EXTS:
        raise ProcessError(f"Unsupported image type: {src.suffix}")
    level = opt.get("level", "lossless")
    # The "quality" spinbox only applies in custom mode; for the Low/Medium/High
    # presets use the level's own quality so the choice actually takes effect.
    # (values() always reports the hidden spinbox, so we must branch on level.)
    if level == "custom":
        quality = _clampi(opt.get("quality", 65), 5, 100, 65)
    else:
        quality = _IMG_QUALITY.get(level, 65)
    out_format = opt.get("format", "keep")
    max_dim = _clampi(opt.get("max_dimension", 0), 0, 20000, 0)
    overwrite = opt.get("overwrite", False)
    before = src.stat().st_size

    try:
        im = Image.open(src)
        im.load()
    except Exception as exc:
        if "decompressionbomb" in type(exc).__name__.lower():
            raise ProcessError(f"'{src.name}' has too many pixels to process safely "
                               "(it is larger than about 180 megapixels).")
        raise ProcessError(f"Couldn't open '{src.name}' — it may be corrupt or not "
                           f"a supported image ({exc}).")

    # Lossless (default): re-pack with zero pixel change, verified identical.
    if level == "lossless":
        # It never changes the format or the size, so say so rather than
        # silently ignoring what was picked for those two.
        same_fmt = {"jpg": (".jpg", ".jpeg"), "png": (".png",), "webp": (".webp",)}
        ignored = []
        if out_format != "keep" and src.suffix.lower() not in same_fmt.get(out_format, ()):
            ignored.append("Output format")
        if max_dim and max(im.size) > max_dim:
            ignored.append("Max width/height")
        if ignored:
            _report_warning(report, f"{' and '.join(ignored)} not applied: the Lossless "
                                    "level keeps the original format and size. Pick "
                                    "Low, Medium or High to change them.")
        return _image_compress_lossless(src, im, out_dir, opt, before, report)

    if out_format == "keep":
        ext = src.suffix.lower()
        if ext in (".tif", ".tiff", ".bmp", ".heic", ".heif"):
            ext = ".jpg"  # no usable lossy 'quality' in these formats; convert
    else:
        ext = {"jpg": ".jpg", "png": ".png", "webp": ".webp"}.get(out_format, ".jpg")
    if level == "target" and ext not in (".jpg", ".jpeg", ".webp"):
        ext = ".jpg"  # need a lossy format to hit an arbitrary size

    # Lossy from here on: bake the EXIF orientation into the pixels so phone
    # photos come out the right way up (the tag itself isn't carried over).
    # Every page / frame is kept when the output can hold them (WebP); for a
    # one-image format the log says which page was kept.
    icc = im.info.get("icc_profile")
    pages = _page_count(im)
    frames, timing = _read_frames(im, ext == ".webp", report)
    im = frames[0]

    # Optional downscale
    if max_dim and max(im.size) > max_dim:
        def _smaller(f):
            r = max_dim / max(f.size)
            return f.resize((max(1, int(f.width * r)), max(1, int(f.height * r))),
                            Image.LANCZOS)
        frames = _each_frame(frames, _smaller)
        im = frames[0]
        report(f"Resized to {im.width}x{im.height}")

    # --- compress-to-target-size ---------------------------------------
    if level == "target":
        target_bytes = max(1, int(opt.get("target_kb", 250))) * 1024
        out = build_output_path(src, out_dir, ext, name_suffix="_compressed",
                                overwrite=overwrite,
                                numbered=opt.get("same_as_source", False))
        after, (aw, ah) = _image_compress_to_target(
            frames if len(frames) > 1 else im, out, ext, target_bytes, report, timing)
        if (aw, ah) != im.size and after <= target_bytes:
            report(f"Scaled to {aw}×{ah} to reach the target size")
        report(f"{human_size(before)} → {human_size(after)} ({size_change(before, after)})")
        if after > target_bytes:
            report(f"Note: couldn't reach {human_size(target_bytes)} — the smallest "
                   f"achieved is {human_size(after)} at {aw}×{ah} (lowest quality).")
        if len(frames) < pages:
            _report_pages_dropped(report, src, pages, ext)
        return [out]

    out = build_output_path(src, out_dir, ext, name_suffix="_compressed", overwrite=overwrite,
                            numbered=opt.get("same_as_source", False))
    # Keep the colour profile when it fits the pixels as saved; otherwise (e.g.
    # a CMYK photo saved as PNG or JPEG) convert the pixels to sRGB instead of
    # failing or tagging RGB pixels with a CMYK profile.
    source_icc, fmt = icc, ext.lstrip(".")
    icc = _colour_managed(frames[0], fmt, source_icc)[1]
    frames = _each_frame(frames, lambda f: _colour_managed(f, fmt, source_icc)[0])
    im = frames[0]
    save_kwargs: dict = {}
    if ext in (".jpg", ".jpeg"):
        im = _flatten_rgb(im)          # transparency → white, not black
        save_kwargs = {"quality": quality, "optimize": True, "progressive": True}
    elif ext == ".webp":
        save_kwargs = {"quality": quality, "method": 6}
    elif ext == ".png":
        if im.mode not in ("RGBA", "RGB", "P", "L"):
            im = im.convert("RGBA")
        save_kwargs = {"optimize": True}
    if icc:
        save_kwargs["icc_profile"] = icc      # keep colours accurate
    if len(frames) > 1:                       # animated / multi-page WebP
        save_kwargs.update(save_all=True, append_images=_other_frames(frames),
                           **_webp_timing(timing))
    with _webp_page_sizes():
        im.save(out, **save_kwargs)

    after = out.stat().st_size
    report(f"{human_size(before)} → {human_size(after)} ({size_change(before, after)})")
    if len(frames) < pages:
        _report_pages_dropped(report, src, pages, ext)
    return [out]


@contextmanager
def _webp_page_sizes():
    """Say what is wrong when the pages don't fit in one WebP, instead of the
    library's "ERROR adding frame: Invalid frame dimensions."."""
    try:
        yield
    except RuntimeError as exc:
        if "frame dimensions" not in str(exc):
            raise
        raise ProcessError("The pages of this image have different sizes, which a WebP "
                           "file can't hold. Choose TIFF, or use Image → PDF.") from exc


def _other_frames(frames) -> list:
    """Every frame but the first, for a writer's ``append_images``."""
    return [_RestOfPages(frames)] if isinstance(frames, _Pages) else frames[1:]


def _encode_image(im, ext: str, quality: int, timing: dict | None = None) -> bytes:
    """Encode *im* to *ext* at *quality* in memory and return the bytes. *im*
    may be a list of frames, saved as one animated / multi-page WebP."""
    import io

    frames = im if isinstance(im, (list, _Pages)) else [im]
    buf = io.BytesIO()
    work = frames[0]
    if ext in (".jpg", ".jpeg"):
        work = _flatten_rgb(work)       # transparency → white, not black
        work.save(buf, "JPEG", quality=quality, optimize=True, progressive=True)
    elif ext == ".webp" and len(frames) > 1:
        with _webp_page_sizes():
            work.save(buf, "WEBP", quality=quality, method=6, save_all=True,
                      append_images=_other_frames(frames), **_webp_timing(timing))
    elif ext == ".webp":
        work.save(buf, "WEBP", quality=quality, method=6)
    else:  # pragma: no cover - target only uses lossy formats
        work.save(buf, "PNG", optimize=True)
    return buf.getvalue()


_TARGET_MIN_SIDE = 24     # target size: never shrink the short side below this


def _image_compress_to_target(im, out: Path, ext: str, target_bytes: int,
                              report: Report, timing: dict | None = None):
    """Save *im* (an image, or a list of WebP frames) as the highest-quality
    encoding that stays <= target_bytes, downscaling in 20 % steps — down to a
    24 px short side — when even the lowest quality is too big.

    If the target can't be reached at all, the smallest encoding produced
    along the way is written (never the full-size original). Returns
    ``(bytes written, (width, height))``."""
    from PIL import Image

    frames = im if isinstance(im, (list, _Pages)) else [im]
    w0, h0 = frames[0].size
    report(f"Targeting <= {human_size(target_bytes)} (auto-selecting quality)…")
    steps, s = 1, 0.8                         # attempts: 1.0, 0.8, 0.64 … to the floor
    while min(int(w0 * s), int(h0 * s)) >= _TARGET_MIN_SIDE:
        steps, s = steps + 1, s * 0.8
    best: tuple[bytes, tuple[int, int]] | None = None
    smallest: tuple[bytes, tuple[int, int]] | None = None
    scale = 1.0
    for attempt in range(steps):
        _check_cancel(report)
        _progress(report, attempt, steps)
        work = frames if scale == 1.0 else _each_frame(frames, lambda f, k=scale: f.resize(
            (max(1, int(f.width * k)), max(1, int(f.height * k))), Image.LANCZOS))
        size = work[0].size
        tried: dict[int, bytes] = {}

        def _enc(q: int) -> bytes:
            if q not in tried:
                tried[q] = _encode_image(work if len(work) > 1 else work[0], ext, q,
                                         timing)
            return tried[q]
        lowest = _enc(5)
        if smallest is None or len(lowest) < len(smallest[0]):
            smallest = (lowest, size)
        if len(lowest) > target_bytes:
            scale *= 0.8                      # too big even at q=5 -> shrink
            continue
        lo, hi, found = 5, 95, None
        while lo <= hi:                       # binary search quality
            q = (lo + hi) // 2
            _check_cancel(report)
            data = _enc(q)
            if len(data) <= target_bytes:
                found = data
                lo = q + 1
            else:
                hi = q - 1
        best = (found if found is not None else lowest, size)
        break
    data, size = best if best is not None else smallest
    out.write_bytes(data)
    _progress(report, steps, steps)
    return len(data), size


# =========================================================================
# v5.4 — dedicated page tools, page numbers, sign, metadata, searchable OCR
# =========================================================================
def _open_reader(src: Path):
    try:
        reader = _pdf_reader(src)
        return reader, len(reader.pages)
    except Exception as exc:
        raise _unreadable_pdf(src, exc)


def _write_pdf(writer, src: Path, out_dir: Path, opt: dict, suffix: str,
               report: Report) -> list[Path]:
    out = build_output_path(src, out_dir, ".pdf", name_suffix=suffix,
                            overwrite=opt.get("overwrite", False),
                            numbered=opt.get("same_as_source", False))
    with open(out, "wb") as fh:
        writer.write(fh)
    report(f"Saved {len(writer.pages)} page(s) → {out.name}")
    return [out]


def pdf_rotate(src: Path, out_dir: Path, opt: dict, report: Report) -> list[Path]:
    from pypdf import PdfWriter
    reader, n = _open_reader(src)
    angle = _clampi(opt.get("angle", 90), -270, 270, 90)
    if angle % 90 != 0:
        raise ProcessError("Rotation must be a multiple of 90°.")
    targets = _page_set(opt.get("pages", "all"), n, default_all=True)
    try:        # clone the whole document: bookmarks, links, forms, metadata
        writer = PdfWriter(clone_from=reader)
    except Exception:
        writer = _subset_writer(reader, list(range(n)))
    for i in range(n):
        if i in targets:
            writer.pages[i].rotate(angle)
        _progress(report, i + 1, n)
    return _write_pdf(writer, src, out_dir, opt, "_rotated", report)


def pdf_delete(src: Path, out_dir: Path, opt: dict, report: Report) -> list[Path]:
    reader, n = _open_reader(src)
    remove = _page_set(opt.get("pages", ""), n)
    if not remove:
        raise ProcessError("Enter the page(s) to delete, e.g. 2, 5-7.")
    kept = [i for i in range(n) if i not in remove]
    if not kept:
        raise ProcessError("That would delete every page.")
    writer = _subset_writer(reader, kept)
    _progress(report, 1, 1)
    return _write_pdf(writer, src, out_dir, opt, "_pages-removed", report)


def pdf_extract(src: Path, out_dir: Path, opt: dict, report: Report) -> list[Path]:
    reader, n = _open_reader(src)
    order = _page_list(opt.get("pages", ""), n)
    if not order:
        raise ProcessError("Enter the pages to extract, e.g. 1-5, 10, 15-20.")
    writer = _subset_writer(reader, order)
    _progress(report, 1, 1)
    return _write_pdf(writer, src, out_dir, opt, "_extracted", report)


# (halign, valign) for each named position
_PN_POS = {
    "bottom-center": ("center", "bottom"), "bottom-right": ("right", "bottom"),
    "bottom-left": ("left", "bottom"), "top-center": ("center", "top"),
    "top-right": ("right", "top"), "top-left": ("left", "top"),
}


def pdf_page_numbers(src: Path, out_dir: Path, opt: dict, report: Report) -> list[Path]:
    import fitz
    _require_readable_pdf(src)
    fmt = opt.get("format", "n")
    halign, valign = _PN_POS.get(opt.get("position", "bottom-center"),
                                 ("center", "bottom"))
    size = _clampi(opt.get("font_size", 11), 6, 72, 11)
    start = _clampi(opt.get("start", 1), 1, 1000000, 1)
    margin = 28
    try:
        doc = open_pdf(src)
    except Exception as exc:
        raise _cant_read(src, exc, "open")
    try:
        # "n / N": N is the last number printed, so numbering that starts at
        # 5 on a 6-page PDF reads 5 / 10 … 10 / 10, not 5 / 6 … 10 / 6.
        pages = doc.page_count
        total = start + pages - 1
        for i, page in enumerate(doc):
            _check_cancel(report)
            num = start + i
            label = ({"n_of_total": f"{num} / {total}", "page_n": f"Page {num}"}
                     .get(fmt, str(num)))
            rect = page.rect
            tlen = fitz.get_text_length(label, fontname="helv", fontsize=size)
            if halign == "left":
                x = margin
            elif halign == "right":
                x = rect.width - margin - tlen
            else:
                x = (rect.width - tlen) / 2.0
            y = margin + size if valign == "top" else rect.height - margin
            # (x, y) is in the page's *visual* space (what a reader sees); on a
            # page with /Rotate, map it to the unrotated space PyMuPDF draws in
            # and turn the text with the page so it reads upright.
            page.insert_text(fitz.Point(x, y) * page.derotation_matrix, label,
                             fontsize=size, fontname="helv", color=(0, 0, 0),
                             rotate=page.rotation)
            _progress(report, i + 1, pages)
        out = build_output_path(src, out_dir, ".pdf", name_suffix="_numbered",
                                overwrite=opt.get("overwrite", False),
                                numbered=opt.get("same_as_source", False))
        _save_pdf(doc, out, garbage=3, deflate=True)
    finally:
        doc.close()
    report(f"Numbered {pages} page(s) → {out.name}")
    return [out]


def pdf_sign(src: Path, out_dir: Path, opt: dict, report: Report) -> list[Path]:
    """Stamp a signature/image onto a chosen page (or all pages)."""
    import fitz

    raw = (opt.get("image_path") or "").strip()
    if not raw:
        raise ProcessError("Choose a signature image.")
    sigpath = Path(raw)
    if not sigpath.exists():
        raise ProcessError(f"Signature image not found: {raw}")
    halign, valign = _PN_POS.get(opt.get("position", "bottom-right"),
                                 ("right", "bottom"))
    width_pct = _clampi(opt.get("width", 25), 5, 100, 25) / 100.0
    which = opt.get("page", "last")  # last | first | all
    margin = 24
    try:
        doc = open_pdf(src)
    except Exception as exc:
        raise _cant_read(src, exc, "open")
    try:
        import io

        from PIL import Image
        try:
            with Image.open(sigpath) as im:
                sig = _upright(im)            # phone photo of a signature
                ratio = (sig.height / sig.width) if sig.width else 0.4
                buf = io.BytesIO()
                sig.save(buf, "PNG")          # PNG keeps any transparency
                sigdata = buf.getvalue()
        except Exception as exc:
            raise ProcessError(f"Couldn't open the signature image ({exc}).")
        if which == "first":
            pages = [0]
        elif which == "all":
            pages = list(range(doc.page_count))
        else:
            pages = [doc.page_count - 1]
        for n, pidx in enumerate(pages):
            _check_cancel(report)
            page = doc[pidx]
            rect = page.rect
            w = rect.width * width_pct
            h = w * ratio
            x0 = (margin if halign == "left"
                  else rect.width - margin - w if halign == "right"
                  else (rect.width - w) / 2.0)
            y0 = (margin if valign == "top" else rect.height - margin - h)
            box = fitz.Rect(x0, y0, x0 + w, y0 + h)          # visual space
            page.insert_image(_visual_to_page(page, box), stream=sigdata,
                              overlay=True, keep_proportion=True,
                              rotate=page.rotation)
            _progress(report, n + 1, len(pages))
        out = build_output_path(src, out_dir, ".pdf", name_suffix="_signed",
                                overwrite=opt.get("overwrite", False),
                                numbered=opt.get("same_as_source", False))
        _save_pdf(doc, out, garbage=3, deflate=True)
    finally:
        doc.close()
    report(f"Signed → {out.name}")
    return [out]


def _pdf_date(dt) -> str:
    """Format a datetime as a PDF date string: ``D:YYYYMMDDHHmmSS+HH'mm'``."""
    import time
    # The offset in force *on that date* (summer time included). A naive
    # datetime is local time; Windows can't convert dates before 1970
    # (OSError), so those fall back to the standard offset.
    try:
        delta = dt.utcoffset() if dt.tzinfo is not None else dt.astimezone().utcoffset()
        off = int(delta.total_seconds())
    except (OSError, OverflowError, ValueError, AttributeError):
        off = -time.timezone       # seconds east of UTC
    sign = "+" if off >= 0 else "-"
    hh, mm = divmod(abs(off) // 60, 60)
    return dt.strftime("D:%Y%m%d%H%M%S") + f"{sign}{hh:02d}'{mm:02d}'"


_XMP_NS = {
    "x": "adobe:ns:meta/",
    "rdf": "http://www.w3.org/1999/02/22-rdf-syntax-ns#",
    "dc": "http://purl.org/dc/elements/1.1/",
    "pdf": "http://ns.adobe.com/pdf/1.3/",
    "xmp": "http://ns.adobe.com/xap/1.0/",
    "xmpRights": "http://ns.adobe.com/xap/1.0/rights/",
}
# XMP property -> (namespace prefix, local name, container kind)
_XMP_FIELDS = {
    "title": ("dc", "title", "alt"), "subject": ("dc", "description", "alt"),
    "author": ("dc", "creator", "seq"), "rights": ("dc", "rights", "alt"),
    "keywords": ("pdf", "Keywords", "text"), "producer": ("pdf", "Producer", "text"),
    "creator": ("xmp", "CreatorTool", "text"), "create_date": ("xmp", "CreateDate", "text"),
    "modify_date": ("xmp", "ModifyDate", "text"), "metadata_date": ("xmp", "MetadataDate", "text"),
    "marked": ("xmpRights", "Marked", "text"),
}


def _pdf_date_to_xmp(value: str) -> str:
    """'D:20260607143000+04'00'' -> '2026-06-07T14:30:00+04:00' ('' if unparsable)."""
    import re
    m = re.match(r"D?:?(\d{4})(\d{2})?(\d{2})?(\d{2})?(\d{2})?(\d{2})?"
                 r"(Z|[+-]\d{2}'?\d{2}'?)?", str(value or ""))
    if not m:
        return ""
    y, mo, d, hh, mi, ss, tz = m.groups()
    out = f"{y}-{mo or '01'}-{d or '01'}T{hh or '00'}:{mi or '00'}:{ss or '00'}"
    if tz and tz != "Z":
        t = tz.replace("'", "")
        out += f"{t[:3]}:{t[3:5]}"
    elif tz == "Z":
        out += "Z"
    return out


def _merge_xmp(existing: bytes | None, fields: dict) -> bytes:
    """Update the XMP packet in place: set the given properties (removing any
    older copy, in element or attribute form) and keep everything else — e.g.
    the PDF/A identification, which a replaced packet used to lose."""
    import xml.etree.ElementTree as ET
    for k, v in _XMP_NS.items():
        ET.register_namespace(k, v)
    rdf = _XMP_NS["rdf"]
    root = None
    if existing:
        try:
            txt = existing.decode("utf-8", "replace")
            # Keep the packet's own prefixes (pdfaid:, xmpMM:, …) on output
            # instead of ElementTree's ns0:, ns1:.
            import re
            for pfx, uri in re.findall(r'xmlns:([A-Za-z_][\w.-]*)="([^"]+)"', txt):
                try:
                    ET.register_namespace(pfx, uri)
                except ValueError:
                    pass
            start = txt.find("<x:xmpmeta")
            if start < 0:
                start = txt.find("<rdf:RDF")
            end_tag = "</x:xmpmeta>" if "<x:xmpmeta" in txt else "</rdf:RDF>"
            end = txt.rfind(end_tag)
            if start >= 0 and end > start:
                root = ET.fromstring(txt[start:end + len(end_tag)])
        except ET.ParseError:
            root = None
    if root is None:
        root = ET.Element(f"{{{_XMP_NS['x']}}}xmpmeta")
        ET.SubElement(root, f"{{{rdf}}}RDF")
    rdf_el = root if root.tag == f"{{{rdf}}}RDF" else root.find(f"{{{rdf}}}RDF")
    if rdf_el is None:
        rdf_el = ET.SubElement(root, f"{{{rdf}}}RDF")
    descs = rdf_el.findall(f"{{{rdf}}}Description")
    if not descs:
        d = ET.SubElement(rdf_el, f"{{{rdf}}}Description")
        d.set(f"{{{rdf}}}about", "")
        descs = [d]
    target = descs[0]
    for key, value in fields.items():
        if value is None or key not in _XMP_FIELDS:
            continue
        pfx, local, kind = _XMP_FIELDS[key]
        tag = f"{{{_XMP_NS[pfx]}}}{local}"
        for d in descs:                                 # drop every older copy
            for el in d.findall(tag):
                d.remove(el)
            if tag in d.attrib:
                del d.attrib[tag]
        if value == "":
            continue                                    # "" = remove only
        el = ET.SubElement(target, tag)
        if kind == "text":
            el.text = str(value)
        else:
            box = ET.SubElement(el, f"{{{rdf}}}{'Alt' if kind == 'alt' else 'Seq'}")
            li = ET.SubElement(box, f"{{{rdf}}}li")
            if kind == "alt":
                li.set("{http://www.w3.org/XML/1998/namespace}lang", "x-default")
            li.text = str(value)
    body = ET.tostring(root, encoding="unicode")
    return ('<?xpacket begin="\ufeff" id="W5M0MpCehiHzreSzNTczkc9d"?>' + body
            + '<?xpacket end="w"?>').encode("utf-8")


def _scrub_document(writer, keep_info: set, report: Report) -> list[str]:
    """Remove identifying data beyond the Info dictionary: custom Info keys,
    annotation authors, embedded files, page/image XMP, private app data and
    the file identifier. Returns what was removed (for the report)."""
    import os
    from pypdf.generic import ArrayObject, ByteStringObject, NameObject
    removed: list[str] = []
    info = writer._info.get_object() if writer._info is not None else {}
    for k in list(info.keys()):
        if k not in keep_info:
            try:
                del info[k]
            except Exception:
                pass
    root = writer._root_object
    names = root.get("/Names")
    names = names.get_object() if names is not None else None
    if names is not None and "/EmbeddedFiles" in names:
        del names[NameObject("/EmbeddedFiles")]
        removed.append("embedded files")
    for k in ("/AF", "/PieceInfo", "/SpiderInfo"):
        if k in root:
            del root[NameObject(k)]
    authors = 0
    for page in writer.pages:
        for k in ("/Metadata", "/PieceInfo"):
            if k in page:
                del page[NameObject(k)]
        for a in (page.get("/Annots") or []):
            try:
                ann = a.get_object()
            except Exception:
                continue
            for k in ("/T", "/RC", "/CreationDate", "/M", "/NM"):
                if k in ann:
                    del ann[NameObject(k)]
                    authors += k == "/T"
            if ann.get("/Subtype") == "/FileAttachment" and "/FS" in ann:
                del ann[NameObject("/FS")]
    # XMP, private app data and associated files can also sit on images, nested
    # forms, fonts, annotations and their appearance streams — strip them from
    # every object in the file (the root's own XMP is the caller's choice).
    _strip_private_keys(writer)
    if authors:
        removed.append(f"{authors} comment author name(s)")
    # A fresh file identifier (the old one can link copies of a document).
    try:
        _set_file_id(writer, ArrayObject([ByteStringObject(os.urandom(16)),
                                          ByteStringObject(os.urandom(16))]))
    except Exception:
        log.debug("couldn't set a new file identifier", exc_info=True)
    return removed


# pypdf keeps the trailer's /ID in a private attribute that pypdf 7 renamed
# (_ID → _file_identifiers); setting the old name there silently did nothing.
_ID_ATTRS = ("_file_identifiers", "_ID")


def _file_id(writer):
    for name in _ID_ATTRS:
        if hasattr(writer, name):
            return getattr(writer, name)
    return None


def _set_file_id(writer, value) -> None:
    names = [n for n in _ID_ATTRS if hasattr(writer, n)] or ["_ID"]
    for name in names:
        setattr(writer, name, value)


def _strip_private_keys(writer) -> None:
    """Delete /Metadata, /PieceInfo and /AF from every dictionary in the file
    except the catalog (the root XMP is removed — or kept — by the caller)."""
    from pypdf.generic import ArrayObject, DictionaryObject, NameObject
    keys = (NameObject("/Metadata"), NameObject("/PieceInfo"), NameObject("/AF"))
    root = writer._root_object

    def walk(obj, depth=0):
        if depth > 64:
            return
        if isinstance(obj, DictionaryObject):
            if obj is not root:
                for k in keys:
                    if k in obj:
                        del obj[k]
            children = obj.values()
        elif isinstance(obj, ArrayObject):
            children = obj
        else:
            return
        for v in children:           # direct (inline) children only
            if isinstance(v, (DictionaryObject, ArrayObject)):
                walk(v, depth + 1)

    for obj in list(writer._objects):
        try:
            walk(obj)
        except Exception:
            log.debug("could not scrub a PDF object", exc_info=True)


def _drop_unreferenced(writer) -> int:
    """Remove every object no longer reachable from the trailer, so data the
    scrub unlinked (embedded files, XMP, …) isn't still sitting in the output
    bytes. Returns how many objects were dropped."""
    from pypdf.generic import ArrayObject, DictionaryObject, IndirectObject
    objs = writer._objects
    keep = [False] * len(objs)
    stack = [writer._root_object, getattr(writer, "_info", None), _file_id(writer),
             getattr(writer, "_encrypt_entry", None)]
    while stack:
        o = stack.pop()
        if o is None:
            continue
        if isinstance(o, IndirectObject):
            if o.pdf is not writer:
                continue
            i = o.idnum - 1
            if not 0 <= i < len(objs) or keep[i]:
                continue
            keep[i] = True
            o = objs[i]
        else:
            ref = getattr(o, "indirect_reference", None)
            if (isinstance(ref, IndirectObject) and ref.pdf is writer
                    and 0 <= ref.idnum - 1 < len(objs)
                    and objs[ref.idnum - 1] is o):
                if keep[ref.idnum - 1]:
                    continue
                keep[ref.idnum - 1] = True
        if isinstance(o, DictionaryObject):
            stack.extend(o.values())
        elif isinstance(o, ArrayObject):
            stack.extend(o)
    dropped = 0
    for i, o in enumerate(objs):
        if o is not None and not keep[i]:
            objs[i] = None
            dropped += 1
    return dropped


def pdf_metadata(src: Path, out_dir: Path, opt: dict, report: Report) -> list[Path]:
    """Edit the full set of PDF document properties — the standard Info dictionary
    (title/author/subject/keywords/creator/producer/dates/trapped), custom
    properties (company/manager/category/comments), the copyright (XMP), the
    document language and the title-bar preference — or strip everything out.

    Cloning the source preserves every field you don't touch; only what you fill
    in is changed."""
    from pypdf import PdfWriter
    from pypdf.generic import (BooleanObject, DictionaryObject, NameObject,
                               create_string_object)

    reader, _ = _open_reader(src)
    try:
        writer = PdfWriter(clone_from=reader)   # preserve the whole document
    except Exception as exc:
        raise _cant_read(src, exc, "open")
    root = writer._root_object

    out = build_output_path(src, out_dir, ".pdf", name_suffix="_metadata",
                            overwrite=opt.get("overwrite", False),
                            numbered=opt.get("same_as_source", False))

    # --- privacy presets (one-shot scrub; ignores the edit fields) -----------
    privacy = str(opt.get("privacy", "") or "")
    if privacy in ("all", "scrub"):
        import datetime
        if privacy == "all":
            extra = _scrub_document(writer, set(), report)
            for key in ("/Metadata", "/Lang"):
                if key in root:
                    try:
                        del root[key]
                    except Exception:
                        log.debug("could not remove PDF root key", exc_info=True)
            msg = "Removed all metadata"
        else:  # scrub: keep only Title/Subject/Keywords (+Trapped), reset dates
            extra = _scrub_document(
                writer, {"/Title", "/Subject", "/Keywords", "/Trapped"}, report)
            if writer._info is None:        # the PDF had no Info dictionary at all
                writer.add_metadata({})
            info = writer._info.get_object()
            stamp = create_string_object(_pdf_date(datetime.datetime.now()))
            info[NameObject("/CreationDate")] = stamp
            info[NameObject("/ModDate")] = stamp
            if "/Metadata" in root:
                try:
                    del root["/Metadata"]
                except Exception:
                    log.debug("could not remove XMP metadata stream", exc_info=True)
            msg = "Scrubbed identifying metadata (kept Title/Subject/Keywords)"
        if extra:
            msg += "; also removed " + ", ".join(extra)
        # Unlinked data must not stay behind as orphaned objects in the file.
        try:
            _drop_unreferenced(writer)
        except Exception:
            log.debug("orphan sweep failed; using pypdf's", exc_info=True)
            try:
                writer.compress_identical_objects(remove_duplicates=False,
                                                  remove_unreferenced=True)
            except TypeError:          # pypdf < 6
                writer.compress_identical_objects(remove_identicals=False,
                                                  remove_orphans=True)
        with open(out, "wb") as fh:
            writer.write(fh)
        report(f"{msg} → {out.name}")
        return [out]

    # --- Info dictionary: standard + custom string fields --------------------
    str_fields = {
        "/Title": "title", "/Author": "author", "/Subject": "subject",
        "/Keywords": "keywords", "/Creator": "creator", "/Producer": "producer",
        "/Company": "company", "/Manager": "manager", "/Category": "category",
        "/Comments": "comments",
    }
    meta: dict = {}
    changed: list[str] = []
    for pdfkey, optkey in str_fields.items():
        val = opt.get(optkey, None)
        if val is not None and str(val).strip() != "":
            meta[NameObject(pdfkey)] = create_string_object(str(val))
            changed.append(optkey)

    # Dates (accept '2026-06-07 14:30', 'now', …) → PDF date strings.
    for pdfkey, optkey in (("/CreationDate", "creation_date"),
                           ("/ModDate", "mod_date")):
        dt = _parse_dt(opt.get(optkey))
        if dt is not None:
            meta[NameObject(pdfkey)] = create_string_object(_pdf_date(dt))
            changed.append(optkey)

    # Trapped is a name object (/True /False /Unknown).
    tr = str(opt.get("trapped", "") or "").strip()
    if tr in ("True", "False", "Unknown"):
        meta[NameObject("/Trapped")] = NameObject("/" + tr)
        changed.append("trapped")

    # Arbitrary custom properties — one "Key = Value" per line (Acrobat's Custom tab).
    reserved = set(str_fields) | {"/CreationDate", "/ModDate", "/Trapped"}
    for line in str(opt.get("custom", "") or "").splitlines():
        line = line.strip()
        if not line or "=" not in line:
            continue
        rawk, val = line.split("=", 1)
        key = rawk.strip().lstrip("/").strip()
        if not key or ("/" + key) in reserved:   # don't shadow the named fields
            continue
        meta[NameObject("/" + key)] = create_string_object(val.strip())
        changed.append(key)

    if meta:
        try:
            writer.add_metadata(meta)        # merges — untouched fields are kept
        except Exception as exc:
            raise ProcessError(f"Couldn't write metadata ({exc}).")

    # --- document language (catalog /Lang, accessibility) --------------------
    lang = str(opt.get("language", "") or "").strip()
    if lang:
        root[NameObject("/Lang")] = create_string_object(lang)
        changed.append("language")

    # --- show Title (not file name) in the window title bar ------------------
    if opt.get("show_title"):
        vp = root.get("/ViewerPreferences")
        vp = vp.get_object() if vp is not None else None
        if not isinstance(vp, DictionaryObject):
            vp = DictionaryObject()
            root[NameObject("/ViewerPreferences")] = vp
        vp[NameObject("/DisplayDocTitle")] = BooleanObject(True)
        changed.append("show_title")

    # --- XMP: keep it in step with the Info dictionary ------------------------
    # Readers such as Acrobat show XMP over Info, so an edit that left the old
    # XMP in place still showed the old author. Merge — never replace — so the
    # rest of the packet (e.g. PDF/A identification) survives.
    copyright_text = str(opt.get("copyright", "") or "").strip()
    existing = None
    if "/Metadata" in root:
        try:
            existing = root["/Metadata"].get_object().get_data()
        except Exception:
            existing = None
    info_now = writer._info.get_object() if writer._info is not None else {}
    xmp_fields: dict = {}
    for key, pdfkey in (("title", "/Title"), ("author", "/Author"),
                        ("subject", "/Subject"), ("keywords", "/Keywords"),
                        ("creator", "/Creator"), ("producer", "/Producer")):
        if key in changed:
            xmp_fields[key] = str(info_now.get(pdfkey, ""))
    for key, pdfkey, optkey in (("create_date", "/CreationDate", "creation_date"),
                                ("modify_date", "/ModDate", "mod_date")):
        if optkey in changed:
            xmp_fields[key] = _pdf_date_to_xmp(str(info_now.get(pdfkey, "")))
    if copyright_text:
        xmp_fields["rights"] = copyright_text
        xmp_fields["marked"] = "True"
        changed.append("copyright")
    if xmp_fields and (existing is not None or copyright_text):
        import datetime
        from pypdf.generic import DecodedStreamObject
        xmp_fields["metadata_date"] = _pdf_date_to_xmp(_pdf_date(datetime.datetime.now()))
        st = DecodedStreamObject()
        st.set_data(_merge_xmp(existing, xmp_fields))
        st[NameObject("/Type")] = NameObject("/Metadata")
        st[NameObject("/Subtype")] = NameObject("/XML")
        root[NameObject("/Metadata")] = writer._add_object(st)

    with open(out, "wb") as fh:
        writer.write(fh)
    report(f"Updated metadata ({', '.join(changed) or 'no changes'}) → {out.name}")
    return [out]


# =========================================================================
# Bulk file-property editor (filesystem: Date Created / Modified / Owner)
# =========================================================================
_DT_FORMATS = (
    "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d",
    "%m/%d/%Y %H:%M:%S", "%m/%d/%Y %H:%M", "%m/%d/%Y",
    "%d/%m/%Y %H:%M", "%d/%m/%Y", "%d-%m-%Y",
)


def _parse_dt(value):
    """Parse a user-typed date/time. Empty → None (leave unchanged). 'now'/'today'
    → the current time. Raises ProcessError on an unrecognised format."""
    import datetime
    s = (value or "").strip()
    if not s:
        return None
    if s.lower() in ("now", "today"):
        return datetime.datetime.now()
    hits = []
    for fmt in _DT_FORMATS:
        try:
            dt = datetime.datetime.strptime(s, fmt)
        except ValueError:
            continue
        if fmt.startswith("%Y"):
            return dt                         # ISO is never ambiguous
        if dt not in hits:
            hits.append(dt)
    if len(hits) == 1:
        return hits[0]
    if len(hits) > 1:
        # 03/04/2026 is 3 April in most of the world and March 4 in the US;
        # silently picking one writes a wrong date into the file.
        a_, b_ = hits[0], hits[1]
        raise ProcessError(
            f"The date '{s}' is ambiguous — it could be {a_:%d %B %Y} or "
            f"{b_:%d %B %Y}. Please type it as year-month-day, e.g. "
            f"{a_:%Y-%m-%d}.")
    raise ProcessError(
        f"Couldn't understand the date '{s}'. Use e.g. 2026-06-07 or "
        "2026-06-07 14:30.")


def _set_creation_time(path: Path, dt) -> bool:
    """Set a file's creation time (Windows only). Returns False off-Windows."""
    import sys
    if sys.platform != "win32":
        return False
    import pywintypes
    import win32con
    import win32file
    handle = win32file.CreateFile(
        str(path), win32con.GENERIC_WRITE,
        win32con.FILE_SHARE_READ | win32con.FILE_SHARE_WRITE
        | win32con.FILE_SHARE_DELETE,
        None, win32con.OPEN_EXISTING, win32con.FILE_ATTRIBUTE_NORMAL, None)
    try:
        win32file.SetFileTime(handle, pywintypes.Time(dt), None, None)  # creation only
    finally:
        handle.Close()
    return True


def _set_owner(path: Path, account: str) -> tuple[bool, str]:
    """Set the NTFS owner to ``account`` (Windows; needs admin/SeRestore).
    Returns (ok, error_message)."""
    import sys
    if sys.platform != "win32":
        return False, "owner can only be set on Windows"
    try:
        import win32security
        sid, _domain, _type = win32security.LookupAccountName(None, account)
        sd = win32security.GetFileSecurity(
            str(path), win32security.OWNER_SECURITY_INFORMATION)
        sd.SetSecurityDescriptorOwner(sid, False)
        win32security.SetFileSecurity(
            str(path), win32security.OWNER_SECURITY_INFORMATION, sd)
        return True, ""
    except Exception as exc:  # noqa: BLE001
        # pywin32 errors carry a readable reason in .strerror.
        return False, str(getattr(exc, "strerror", None) or exc).strip().rstrip(".")


def _report_warning(report: Report, message: str) -> None:
    """Flag a result that succeeded only in part. The engine's report carries
    ``.warn`` (the row then reads "done with warnings"); a plain callback just
    gets the message as a log line."""
    fn = getattr(report, "warn", None)
    if fn is not None:
        fn(message)
    else:
        report(f"Warning: {message}")


def set_file_properties(src: Path, out_dir: Path, opt: dict,
                        report: Report) -> list[Path]:
    """Bulk-apply Windows file properties (Date Created, Date Modified, Owner) to
    a copy of each selected file — the original is never changed, and the copy's
    *content* is byte-identical (only the file properties differ).

    If none of the requested properties can be set, the file fails (and no copy
    is left behind); if only some can, it succeeds with a warning."""
    import os
    import shutil

    # Check everything typed BEFORE copying: a bad date must not leave a copy.
    created = _parse_dt(opt.get("date_created"))
    modified = _parse_dt(opt.get("date_modified"))
    owner = (opt.get("owner") or "").strip()
    requested = created is not None or modified is not None or bool(owner)

    out_dir.mkdir(parents=True, exist_ok=True)
    out = build_output_path(src, out_dir, src.suffix or "",
                            overwrite=opt.get("overwrite", False),
                            numbered=opt.get("same_as_source", False))
    shutil.copy2(src, out)   # exact bytes + original times as the starting point

    changed: list[str] = []
    problems: list[str] = []

    # Date Modified first (os.utime sets access+modify; keep access as-is).
    if modified is not None:
        try:
            st = out.stat()
            os.utime(out, (st.st_atime, modified.timestamp()))
            changed.append("Date Modified")
        except (OSError, ValueError, OverflowError) as exc:
            problems.append(f"Couldn't set Date Modified "
                            f"({getattr(exc, 'strerror', None) or exc}).")

    # Date Created (Windows only) — set after, so it can't clobber the above.
    if created is not None:
        try:
            if _set_creation_time(out, created):
                changed.append("Date Created")
            else:
                problems.append("Date Created can only be set on Windows.")
        except Exception as exc:  # noqa: BLE001
            problems.append(f"Couldn't set Date Created "
                            f"({getattr(exc, 'strerror', None) or exc}).")

    # Owner (Windows; needs admin).
    if owner:
        ok, err = _set_owner(out, owner)
        if ok:
            changed.append(f"Owner={owner}")
        else:
            problems.append(
                f"Couldn't set the owner to '{owner}' ({err}). Setting the owner "
                "usually needs administrator rights, and the name must be a "
                "Windows account on this PC.")

    if requested and not changed:
        # Nothing asked for was applied: an unchanged copy is not a result.
        try:
            out.unlink()
        except OSError:
            pass
        raise ProcessError("None of the file properties could be set, so no copy "
                           "was saved. " + " ".join(problems))
    for p in problems:
        _report_warning(report, p)
    if changed:
        report("Set " + ", ".join(changed) + f"  →  {out.name}")
    else:
        report(f"No properties entered — copied unchanged → {out.name}")
    return [out]


# OCR recognition DPI by quality preset (higher = sharper on small text, slower).
_OCR_QUALITY_DPI = {"fast": 200, "balanced": _OCR_DPI, "high": 400}


def _ocr_dpi_from_opt(opt: dict) -> int:
    return _OCR_QUALITY_DPI.get(str(opt.get("quality", "balanced")), _OCR_DPI)


_OCR_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff",
                   ".heic", ".heif"}


def _image_file_to_pdf(src: Path, dest: Path, report: Report) -> int:
    """Turn a scanned image (or every page of a multi-page TIFF) into a PDF,
    one page per frame: upright, at its real size, transparency on white.
    Returns the page count."""
    import fitz
    from PIL import Image, ImageSequence
    try:
        with Image.open(src) as im:
            frames = getattr(im, "n_frames", 1)
    except Exception as exc:
        raise ProcessError(f"Couldn't read the image '{src.name}' — it may be damaged "
                           f"or not a supported image ({exc}).")
    doc = fitz.open()
    try:
        if frames <= 1:
            _add_image_page(doc, src)
        else:
            tmp = dest.parent
            with Image.open(src) as im:
                for n, frame in enumerate(ImageSequence.Iterator(im)):
                    _check_cancel(report)
                    fp = tmp / f"frame_{n:04d}.png"
                    f = frame.copy()
                    dpi = im.info.get("dpi")
                    f.save(fp, "PNG", **({"dpi": dpi} if dpi else {}))
                    _add_image_page(doc, fp)
        _save_pdf(doc, dest, garbage=3, deflate=True)
        return doc.page_count
    finally:
        doc.close()


def pdf_ocr(src: Path, out_dir: Path, opt: dict, report: Report) -> list[Path]:
    """Make a scanned PDF — or a scanned image (JPG, PNG, TIFF incl. multi-page,
    WEBP, BMP, HEIC) — searchable: the output is a PDF with an invisible OCR
    text layer over the original page images."""
    import shutil
    import tempfile

    if src.suffix.lower() in _OCR_IMAGE_EXTS:
        tmpdir = Path(tempfile.mkdtemp(prefix="mico360_ocrimg_"))
        try:
            work = tmpdir / f"{src.stem}.pdf"
            pages = _image_file_to_pdf(src, work, report)
            report(f"Image → PDF ({pages} page{'s' if pages != 1 else ''}), now recognising text…")
            return _pdf_ocr_run(work, src, out_dir, opt, report)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)
    return _pdf_ocr_run(src, src, out_dir, opt, report)


def _pdf_ocr_run(src: Path, orig: Path, out_dir: Path, opt: dict,
                 report: Report) -> list[Path]:
    """OCR the PDF at *src*; output is named after (and placed beside, when
    "Save beside originals" is on) the file the user queued, *orig*."""
    import fitz

    lang = str(opt.get("ocr_lang", "latin"))
    # Ensure OCR (and the language pack) is available — raises a clear error /
    # downloads the model on first use before we start rasterising pages.
    _make_ocr_engine(lang, report)
    report(f"OCR engine ready on {ocr_active_provider()}.")
    dpi = _ocr_dpi_from_opt(opt)
    try:
        doc = open_pdf(src)
    except Exception as exc:
        raise _cant_read(src, exc, "open")
    try:
        redo = bool(opt.get("ocr_redo"))
        todo, replaced = [], 0
        form_users = None
        for i in range(doc.page_count):
            page = doc[i]
            if not _page_has_text(page):
                todo.append(i)
            elif (redo and _hidden_text_chars(page)
                  and not _page_has_text(page, visible_only=True)):
                # A scan with an old OCR layer: drop that layer, read it again.
                # A page whose own visible text makes it searchable is left
                # exactly as it is, its layer included — it isn't re-read.
                if form_users is None:
                    form_users = _form_page_users(doc)
                if _remove_invisible_text(page, form_users):
                    todo.append(i)
                    replaced += 1
        kept = doc.page_count - len(todo)
        if not todo:
            # Nothing to recognise: every page already carries (visible or OCR)
            # text. Say so plainly instead of "succeeding" with an unchanged copy.
            raise ProcessError(
                f"Every page of '{orig.name}' already has text, so there was "
                "nothing to OCR." + ("" if redo else
                                     " If that text is wrong or incomplete (for example, "
                                     "from an earlier OCR), turn on \"Redo OCR on pages "
                                     "that already have text\" and run it again."))
        report(f"OCR {len(todo)} page(s)…"
               + (f"  ({replaced} with an old text layer replaced)" if replaced else "")
               + (f"  ({kept} already searchable)" if kept else ""))
        # OCR the image-only pages in parallel, then write text in page order.
        page_lines = _ocr_pages_concurrent(src, todo, report, dpi, lang)
        # Optional AI pass: clean up the recognised text and derive metadata.
        # Recognition already ran locally; only the text is sent for correction.
        ai_meta = _ocr_ai_pass(src, opt, page_lines, report) if opt.get("ocr_use_ai") else None
        _check_cancel(report)     # Cancel during the AI step → no half-done file
        added = skipped = 0
        embedded = False
        for i in todo:
            tw = None
            for text, (x0, y0, x1, y1) in page_lines.get(i, []):
                chars = {c for c in text if not c.isspace()}
                fontname, fontfile = _ocr_text_font(chars)
                if not fontname:
                    skipped += 1          # never write garbage into the layer
                    continue
                fontsize = _ocr_fit_fontsize(text, x1 - x0, y1 - y0, fontname,
                                             _ocr_font_obj(fontfile or fontname, fontfile)
                                             if fontname != "helv" else None)
                # OCR boxes are in the page's *visual* orientation (the page is
                # rendered as the reader sees it). On a page with /Rotate the text
                # must be placed in unrotated coordinates and turned with the page
                # — otherwise search hits and selections land in the wrong place,
                # running the wrong way.
                rot = doc[i].rotation % 360
                start = fitz.Point(x0, y1)
                if rot:
                    start = start * doc[i].derotation_matrix
                if fontname == "helv":
                    if tw is not None:        # flush first: keep reading order
                        tw.write_text(doc[i], render_mode=3)
                        tw = None
                    # render_mode=3 → invisible text (selectable/searchable only)
                    doc[i].insert_text(start, text, fontsize=fontsize,
                                       fontname="helv", render_mode=3, rotate=rot)
                elif rot:
                    # Rotated page: one writer per line, turned about its start.
                    tw1 = fitz.TextWriter(doc[i].rect)
                    tw1.append(start, text,
                               font=_ocr_font_obj(fontfile or fontname, fontfile),
                               fontsize=fontsize, right_to_left=_is_rtl(text))
                    tw1.write_text(doc[i], render_mode=3, morph=(start, fitz.Matrix(rot)))
                    embedded = True
                else:
                    # Unicode text (Arabic, Cyrillic, ł/č/ş…): TextWriter keeps
                    # right-to-left lines in logical (searchable) order.
                    if tw is None:
                        tw = fitz.TextWriter(doc[i].rect)
                    tw.append(start, text,
                              font=_ocr_font_obj(fontfile or fontname, fontfile),
                              fontsize=fontsize, right_to_left=_is_rtl(text))
                    embedded = True
                added += 1
            if tw is not None:
                tw.write_text(doc[i], render_mode=3)
        if skipped:
            report(f"{skipped} line(s) use characters no installed font can "
                   "represent and were left out of the text layer.")
        if embedded:
            try:
                doc.subset_fonts()        # embed only the glyphs actually used
            except Exception:
                log.debug("font subsetting unavailable", exc_info=True)
            _normalize_tounicode(doc, todo)   # base letters + real spaces
        if ai_meta:                          # write AI-derived document metadata
            # Only Title / Subject (what the option promises), and only where the
            # file has none — never overwrite the source's real metadata, never
            # invent an Author.
            md = dict(doc.metadata or {})
            filled = [f for f in ("title", "subject")
                      if ai_meta.get(f) and not (md.get(f) or "").strip()]
            for fld in filled:
                md[fld] = ai_meta[fld]
            if filled:
                try:
                    doc.set_metadata(md)
                    report("AI filled in the document's " + " and ".join(filled)
                           + " (it had none).")
                except Exception:            # noqa: BLE001 — metadata is a nicety
                    log.debug("could not set AI metadata on the OCR output",
                              exc_info=True)
        out = build_output_path(orig, out_dir, ".pdf", name_suffix="_searchable",
                                overwrite=opt.get("overwrite", False),
                                numbered=opt.get("same_as_source", False))
        _save_pdf(doc, out, garbage=3, deflate=True)
    finally:
        doc.close()
    report(f"Added a searchable text layer ({added} snippets) → {out.name}")
    if not added:
        # Done, but say so: a blank, very faint or undecodable scan gives a
        # copy that still can't be searched.
        _report_warning(report, "No text was recognised on the scanned pages, so "
                                "the new file isn't searchable. The scan may be "
                                "blank, too faint or damaged.")
    return [out]


def _ocr_ai_pass(src: Path, opt: dict, page_lines: dict, report: Report):
    """Best-effort AI step for OCR: clean up the recognised text in-place (in
    ``page_lines``) and return a metadata dict (title/author/subject) derived
    from the corrected text, or None. Never raises; degrades to plain OCR."""
    if not any(page_lines.values()):
        return None
    from mico360.core import ai as _ai
    cfg = _ai.load_config()
    ok, why = cfg.is_usable()
    if not ok:
        report(f"AI step skipped — {why}")
        return None
    is_cancelled = getattr(report, "cancelled", None)
    from mico360.core import ocr_ai
    import urllib.parse
    host = urllib.parse.urlsplit(cfg.effective_base_url).hostname or "the AI server"
    n_pages = sum(1 for v in page_lines.values() if v)
    report(f"AI: sending the recognised text of {n_pages} page(s) to {host} "
           "for clean-up (turn off \"Use AI\" to keep everything on this PC)…")
    budget = ocr_ai.LineBudget()             # single-line requests, whole document
    for i, lines in list(page_lines.items()):
        if is_cancelled is not None and is_cancelled():
            return None
        texts = [t for t, _bbox in lines]
        fixed = ocr_ai.cleanup_lines(cfg, texts, is_cancelled, budget=budget)
        page_lines[i] = [(fixed[j] or texts[j], lines[j][1])
                         for j in range(len(lines))]
    if is_cancelled is not None and is_cancelled():
        return None
    # Derive metadata from the cleaned text (reuses the metadata prompt).
    excerpt = "\n".join(t for lines in page_lines.values()
                        for t, _bbox in lines).strip()[:6000]
    if not excerpt:
        return None
    try:
        from mico360.core import ai_metadata
        report("AI: reading the document for title & subject…")
        return ai_metadata.suggest_metadata(src, cfg, excerpt=excerpt,
                                             cancel=ocr_ai.cancel_event(is_cancelled))
    except Exception as exc:                 # noqa: BLE001
        report(f"AI metadata skipped ({type(exc).__name__}).")
        return None


# =========================================================================
# v5.4 — Office conversions (PDF↔Excel, Excel→PDF, PowerPoint→PDF)
# =========================================================================
def _sanitize_sheet(name: str) -> str:
    for ch in r"[]:*?/\\":
        name = name.replace(ch, " ")
    return (name.strip() or "Sheet")[:31]


def _xl_append_text(ws, values) -> None:
    """Append a row of text cells. openpyxl stores any string that starts with
    '=' as a formula, so PDF text such as "=1+1" or "=HYPERLINK(...)" would be
    run by Excel; keep those cells as plain text (with Excel's quote prefix)."""
    ws.append(values)
    # (Finding the last row means looking at every cell so far: only when needed.)
    if not any(isinstance(v, str) and v.startswith("=") for v in values):
        return
    for cell in ws[ws.max_row]:
        if isinstance(cell.value, str) and cell.value.startswith("="):
            cell.data_type = "s"
            cell.quotePrefix = True


def _tables_on_pages(src: Path, pages):
    """The tables of each of *pages* (for isolate.map_pages)."""
    import pdfplumber
    with pdfplumber.open(str(src)) as pdf:
        for i in pages:
            page = pdf.pages[i]
            yield page.extract_tables() or []
            page.close()                     # else every page read stays in memory


def _lines_on_pages(src: Path, pages):
    """The text lines of each of *pages* (for isolate.map_pages)."""
    import pdfplumber
    with pdfplumber.open(str(src)) as pdf:
        for i in pages:
            page = pdf.pages[i]
            yield (page.extract_text() or "").splitlines()
            page.close()


def pdf_to_excel(src: Path, out_dir: Path, opt: dict, report: Report) -> list[Path]:
    """Extract tables from a PDF into an .xlsx (one sheet per table); falls back
    to page text when no tables are detected."""
    import pdfplumber
    from openpyxl import Workbook

    from mico360.core.isolate import map_pages

    out = build_output_path(src, out_dir, ".xlsx", overwrite=opt.get("overwrite", False),
                            numbered=opt.get("same_as_source", False))
    wb = Workbook()
    wb.remove(wb.active)
    tables_found = 0
    try:
        with pdfplumber.open(str(src)) as pdf:
            total = len(pdf.pages)
        with closing(map_pages(_tables_on_pages, src, total, report)) as found:
            for pi, tables in enumerate(found):
                _check_cancel(report)
                report(f"Scanning page {pi + 1}/{total} for tables…")
                for ti, table in enumerate(tables):
                    ws = wb.create_sheet(_sanitize_sheet(f"P{pi + 1}_T{ti + 1}"))
                    for row in table:
                        _xl_append_text(ws, [("" if c is None else str(c)) for c in row])
                    tables_found += 1
                _progress(report, pi + 1, total)
        if not tables_found:
            report("No tables detected — exporting page text instead.")
            with closing(map_pages(_lines_on_pages, src, total, report)) as found:
                for pi, lines in enumerate(found):
                    _check_cancel(report)
                    ws = wb.create_sheet(_sanitize_sheet(f"Page {pi + 1}"))
                    for line in lines:
                        _xl_append_text(ws, [line])
    except ProcessError:
        raise
    except Exception as exc:
        raise _cant_read(src, exc, "read")
    if not wb.sheetnames:
        wb.create_sheet("Empty")
    wb.save(str(out))
    report(f"{tables_found} table(s) → {out.name}" if tables_found
           else f"Text export → {out.name}")
    return [out]


def _lo_convert_to_pdf(soffice: str, src: Path, out_dir: Path, final: Path,
                       report: Report) -> None:
    _run_libreoffice(soffice, src, out_dir, final, report)


def _office_com_to_pdf(app_name: str, src: Path, final: Path) -> bool:
    """Use Microsoft Office (Excel/PowerPoint) via COM if installed."""
    try:
        import win32com.client as win32
    except Exception:
        return False
    import pythoncom
    pythoncom.CoInitialize()
    app = wb = pres = None
    try:
        with _office_lock:          # serialise COM Office automation
            app = win32.DispatchEx(app_name)
            src_s, final_s = str(src.resolve()), str(final.resolve())
            # Set BEFORE opening anything: no macro / VBA in the file may run.
            if app_name.startswith("Excel"):
                try:
                    app.Visible = False
                except Exception:
                    log.debug("could not hide the Office window", exc_info=True)
                app.DisplayAlerts = False
                app.AutomationSecurity = _MSO_AUTOMATION_SECURITY_FORCE_DISABLE
                app.EnableEvents = False             # no Workbook_Open & co.
                app.AskToUpdateLinks = False
                with _endable(app, lambda: app.Hwnd):
                    wb = app.Workbooks.Open(src_s, UpdateLinks=0, ReadOnly=True)
                    wb.ExportAsFixedFormat(0, final_s)   # 0 = xlTypePDF
                    wb.Close(False)
            else:  # PowerPoint
                app.AutomationSecurity = _MSO_AUTOMATION_SECURITY_FORCE_DISABLE
                pres = app.Presentations.Open(src_s, ReadOnly=True,
                                              WithWindow=False)
                pres.SaveAs(final_s, 32)             # 32 = ppSaveAsPDF
                pres.Close()
        return is_nonempty(final)
    finally:
        try:
            if app is not None:
                app.Quit()
        except Exception:
            log.debug("Office application did not quit cleanly", exc_info=True)
        # Let go of Office before COM closes: otherwise it can't tell that we are
        # done with it, and stays in the background for minutes.
        app = wb = pres = None
        pythoncom.CoUninitialize()


def _office_to_pdf(src: Path, out_dir: Path, opt: dict, report: Report,
                   com_app: str) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    final = build_output_path(src, out_dir, ".pdf", overwrite=opt.get("overwrite", False),
                              numbered=opt.get("same_as_source", False))
    errors: list[str] = []
    soffice = ensure_libreoffice(report)
    if soffice:
        try:
            _lo_convert_to_pdf(soffice, src, out_dir, final, report)
            return [final]
        except Exception as exc:  # noqa: BLE001
            errors.append(f"LibreOffice: {exc}")
    _check_cancel(report)            # a cancelled LibreOffice run isn't a reason to try Office
    try:
        report("Trying Microsoft Office…")
        if _office_com_to_pdf(com_app, src, final):
            return [final]
    except Exception as exc:  # noqa: BLE001
        errors.append(f"MS Office: {exc}")
    _check_cancel(report)
    if soffice:
        raise ProcessError(
            f"'{src.name}' couldn't be converted to PDF. It may be too large for this "
            "computer's memory, or damaged: try splitting it into smaller files.\n"
            f"Details: {'; '.join(errors)}")
    raise ProcessError(
        "Converting to PDF needs LibreOffice (recommended) or Microsoft Office. "
        "Install LibreOffice or set its path in Settings → External tools."
        + (f"\nDetails: {'; '.join(errors)}" if errors else ""))


def excel_to_pdf(src: Path, out_dir: Path, opt: dict, report: Report) -> list[Path]:
    outs = _office_to_pdf(src, out_dir, opt, report, "Excel.Application")
    if src.suffix.lower() == ".csv":
        rows = _csv_rows(src)
        if rows > _SHEET_ROWS:
            _report_warning(report, f"Only the first {_SHEET_ROWS:,} of the {rows:,} rows are in the "
                                    "PDF: a spreadsheet can't hold more. Split the file to get them all.")
    return outs


# LibreOffice and Excel both drop the rows of a longer CSV without a word.
_SHEET_ROWS = 1_048_576


def _csv_rows(src: Path) -> int:
    """How many rows a CSV file has; its number of lines, which is quick to
    count, if that already fits a sheet."""
    lines = 1
    with open(src, "rb") as f:
        while chunk := f.read(1 << 20):
            lines += chunk.count(b"\n")
    if lines <= _SHEET_ROWS:
        return lines
    import csv
    csv.field_size_limit(1 << 30)
    try:
        with open(src, encoding="utf-8-sig", errors="replace", newline="") as f:
            return sum(1 for _ in csv.reader(f))
    except csv.Error:
        return lines


def pptx_to_pdf(src: Path, out_dir: Path, opt: dict, report: Report) -> list[Path]:
    return _office_to_pdf(src, out_dir, opt, report, "PowerPoint.Application")


# Input extension families (kept local so processors never imports the UI/tools).
_WORD_EXTS = {".doc", ".docx", ".odt", ".rtf"}
_EXCEL_EXTS = {".xlsx", ".xls", ".ods", ".csv"}
_PPT_EXTS = {".pptx", ".ppt", ".odp"}


def office_to_pdf(src: Path, out_dir: Path, opt: dict, report: Report) -> list[Path]:
    """Convert a Word, Excel or PowerPoint file to PDF — the type is detected
    automatically from the file, so one tool handles all three."""
    ext = src.suffix.lower()
    if ext in _WORD_EXTS:
        return word_to_pdf(src, out_dir, opt, report)
    if ext in _EXCEL_EXTS:
        return excel_to_pdf(src, out_dir, opt, report)
    if ext in _PPT_EXTS:
        return pptx_to_pdf(src, out_dir, opt, report)
    raise ProcessError(
        f"'{src.name}' isn't a Word, Excel or PowerPoint file.")


def pdf_convert(src: Path, out_dir: Path, opt: dict, report: Report) -> list[Path]:
    """Convert a PDF to another format chosen by ``target``
    (word / pptx / excel / image), routing to the matching converter. The
    per-target options live under distinct keys in the combined tool, so they
    are mapped back to what each converter expects."""
    target = str(opt.get("target", "word"))
    if target == "word":
        return pdf_to_word(src, out_dir, {**opt, "ocr": bool(opt.get("word_ocr"))}, report)
    if target == "pptx":
        return pdf_to_pptx(src, out_dir, {**opt, "ocr": bool(opt.get("pptx_ocr"))}, report)
    if target == "excel":
        return pdf_to_excel(src, out_dir, opt, report)
    if target == "image":
        return pdf_to_image(src, out_dir, opt, report)
    raise ProcessError(f"Unknown conversion target '{target}'.")


# =========================================================================
# Word → Markdown  (bulk .docx → .md)
# =========================================================================
def _lo_convert_to(soffice: str, src: Path, to_ext: str) -> Path:
    """Convert ``src`` to a temporary file of type ``to_ext`` (e.g. 'docx',
    'xlsx', 'pptx') via LibreOffice. Returns the produced file's path."""
    import tempfile

    to_ext = to_ext.lstrip(".")
    tmpdir = Path(tempfile.mkdtemp(prefix="mico360_md_"))
    profile = Path(tempfile.mkdtemp(prefix="mico360_lo_"))
    args = [soffice, "--headless", "--norestore", "--invisible", "--nodefault",
            "--nolockcheck", f"-env:UserInstallation={profile.as_uri()}",
            "--convert-to", to_ext, "--outdir", str(tmpdir), str(src)]
    import shutil
    try:
        try:
            with _office_lock:
                proc = _lo_run(args, src, profile)
        finally:
            remove_folder(profile)
        produced = tmpdir / f"{src.stem}.{to_ext}"
        if proc.returncode != 0 or not is_nonempty(produced):
            raise RuntimeError((proc.stderr or proc.stdout or "no output").strip()[:200])
    except BaseException:
        # The caller only cleans up the folder of a file it got back.
        shutil.rmtree(tmpdir, ignore_errors=True)
        raise
    return produced


def _lo_convert_to_docx(soffice: str, src: Path) -> Path:
    """Convert a .doc/.odt/.rtf to a temporary .docx via LibreOffice."""
    return _lo_convert_to(soffice, src, "docx")


def _md_escape(text: str) -> str:
    # Light escaping so literal Markdown characters survive as text.
    return text.replace("\\", "\\\\").replace("|", "\\|")


def _run_to_md(run) -> str:
    t = run.text
    if not t:
        return ""
    t = t.replace("\\", "\\\\")
    bold = bool(run.bold)
    italic = bool(run.italic)
    name = (run.font.name or "").lower()
    if "mono" in name or "courier" in name or "consol" in name:
        return f"`{t}`"
    if bold and italic:
        return f"***{t}***"
    if bold:
        return f"**{t}**"
    if italic:
        return f"*{t}*"
    return t


def _hyperlink_url(link) -> str:
    """External address of a python-docx Hyperlink (with any #fragment);
    "" for a link that only jumps inside the document."""
    try:
        address = link.address or ""
    except Exception:                       # noqa: BLE001
        address = ""
    if not address:
        return ""
    frag = getattr(link, "fragment", "") or ""
    return f"{address}#{frag}" if frag and "#" not in address else address


def _runs_to_md(para) -> str:
    """Inline content of a paragraph -> Markdown with **bold** / *italic* /
    `code`, and hyperlinks as [text](url) (their text used to vanish because
    ``para.runs`` skips runs inside a ``w:hyperlink``)."""
    from docx.text.hyperlink import Hyperlink
    out = []
    for item in para.iter_inner_content():
        if isinstance(item, Hyperlink):
            t = "".join(_run_to_md(r) for r in item.runs)
            if not t:
                continue
            url = _hyperlink_url(item)
            if url:
                t = t.replace("[", "\\[").replace("]", "\\]")
                if any(ch in url for ch in " ()<>"):
                    url = "<" + url.replace(" ", "%20").replace("<", "%3C").replace(">", "%3E") + ">"
                t = f"[{t}]({url})"
            out.append(t)
        else:
            out.append(_run_to_md(item))
    return "".join(out).strip() or para.text.strip()


def _para_to_md(para) -> str:
    style = (para.style.name or "").lower() if para.style else ""
    text = _runs_to_md(para)
    if not text:
        return ""
    if style.startswith("heading"):
        try:
            level = int("".join(c for c in style if c.isdigit()) or "1")
        except ValueError:
            level = 1
        return f"{'#' * max(1, min(6, level))} {text}"
    if style in ("title",):
        return f"# {text}"
    if style in ("subtitle",):
        return f"## {text}"
    if style.startswith("quote") or style == "intense quote":
        return f"> {text}"
    # Lists: numbered vs bulleted (numbering present on the paragraph).
    is_list = "list" in style
    numbered = "number" in style
    try:
        from docx.oxml.ns import qn
        if para._p.pPr is not None and para._p.pPr.find(qn("w:numPr")) is not None:
            is_list = True
            fmt = para._p.pPr.find(qn("w:numPr"))
            ilvl = fmt.find(qn("w:ilvl"))
            numbered = numbered or ("number" in style)
            indent = int(ilvl.get(qn("w:val"))) if ilvl is not None else 0
        else:
            indent = 0
    except Exception:
        indent = 0
    if is_list:
        pad = "  " * max(0, indent)
        return f"{pad}{'1.' if numbered else '-'} {text}"
    return text


def _table_to_md(table) -> list[str]:
    grid = []
    for r in table.rows:
        cells = []
        for c in r.cells:
            text = " ".join(p.text for p in c.paragraphs)
            cells.append(" ".join(_md_escape(text).split()))   # collapse whitespace
        grid.append(cells)
    if not grid:
        return []
    # Column count from the real cells (an escaped "\|" inside a cell is not a
    # column border); pad short rows so every row has the same width.
    ncol = max(1, max(len(r) for r in grid))
    rows = ["| " + " | ".join(r + [""] * (ncol - len(r))) + " |" for r in grid]
    sep = "| " + " | ".join(["---"] * ncol) + " |"
    return [rows[0], sep] + rows[1:]


def _docx_to_markdown(path: Path) -> str:
    import re

    import docx
    from docx.oxml.ns import qn
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    doc = docx.Document(str(path))
    list_item = re.compile(r"^\s*(?:[-*+]|\d+\.) ")
    # (kind, markdown) per block; kind is "list", "table" or "text".
    blocks: list[tuple[str, str]] = []
    for child in doc.element.body.iterchildren():
        if child.tag == qn("w:p"):
            md = _para_to_md(Paragraph(child, doc))
            if md.strip():
                blocks.append(("list" if list_item.match(md) else "text", md))
        elif child.tag == qn("w:tbl"):
            rows = _table_to_md(Table(child, doc))
            if rows:
                blocks.append(("table", "\n".join(rows)))
    # Blocks are separated by a blank line (a single newline would merge two
    # paragraphs into one); items of the same list stay together.
    parts: list[str] = []
    prev = None
    for kind, md in blocks:
        if parts:
            parts.append("\n" if (prev == kind == "list") else "\n\n")
        parts.append(md)
        prev = kind
    return "".join(parts).strip() + "\n"


def word_to_md(src: Path, out_dir: Path, opt: dict, report: Report) -> list[Path]:
    """Convert a Word document to Markdown (.md)."""
    try:
        import docx
        _ = docx.Document
    except Exception as exc:  # pragma: no cover
        raise ProcessError(f"python-docx is not available: {exc}")

    work = src
    cleanup: Path | None = None
    # LibreOffice is only needed for non-.docx input or to repair a bad .docx;
    # a normal .docx must not trigger finding / downloading it.
    if src.suffix.lower() != ".docx":
        soffice = ensure_libreoffice(report)
        if not soffice:
            raise ProcessError(
                f"'{src.name}' isn't a .docx. Converting .doc/.odt/.rtf to Markdown "
                "needs LibreOffice (install it or set its path in Settings → "
                "External tools), or save the file as .docx first.")
        report("Converting to .docx via LibreOffice…")
        try:
            work = _lo_convert_to_docx(soffice, src)
            cleanup = work.parent
        except Exception as exc:
            raise _cant_read(src, exc, "read")

    try:
        report("Converting to Markdown…")
        try:
            md = _docx_to_markdown(work)
        except Exception as exc:
            # The file has a .docx name but python-docx can't open it (corrupt or
            # mis-named — e.g. a legacy .doc or RTF saved with a .docx extension).
            # If LibreOffice is available, let it repair/normalise the file into a
            # clean .docx and retry, so the batch doesn't fail on a quirky file.
            soffice = ensure_libreoffice(report) if cleanup is None else None
            if soffice:
                report("File needs repair — normalising via LibreOffice…")
                try:
                    work = _lo_convert_to_docx(soffice, src)
                    cleanup = work.parent
                    md = _docx_to_markdown(work)
                except Exception as exc2:
                    raise ProcessError(
                        f"Couldn't convert '{src.name}' to Markdown ({exc2}).")
            else:
                raise ProcessError(
                    f"Couldn't convert '{src.name}' to Markdown ({exc}).")
    finally:
        if cleanup is not None:
            import shutil
            shutil.rmtree(cleanup, ignore_errors=True)

    out = build_output_path(src, out_dir, ".md", overwrite=opt.get("overwrite", False),
                            numbered=opt.get("same_as_source", False))
    out.write_text(md, encoding="utf-8")
    report(f"Markdown written → {out.name}")
    return [out]


def _grid_to_md(rows, report: Report | None = None) -> str:
    """Render rows of cell strings (a list, or any iterable of them) as a
    GitHub-flavoured Markdown table (first row = header). Each row is turned
    into its line as it is read: a list of every cell of a 500 MB spreadsheet
    needs well over 6 GB."""
    import re
    lines: list[str] = []
    counts: list[int] = []
    for i, r in enumerate(rows):
        if report is not None and i % 5000 == 0:
            _check_cancel(report)
        # A line break inside a cell would end the table row: fold it to a space.
        cells = [re.sub(r"\s*[\r\n]+\s*", " ", c or "") if c else "" for c in r]
        if any(c.strip() for c in cells):
            lines.append(" | ".join(_md_escape(c) for c in cells))
            counts.append(len(cells))
    if not lines:
        return ""
    ncol = max(counts)
    for i, n in enumerate(counts):           # pad short rows to the widest
        lines[i] = "| " + lines[i] + " | " * (ncol - n) + " |"
    lines.insert(1, "| " + " | ".join(["---"] * ncol) + " |")
    return "\n".join(lines)


def _excel_to_markdown(src: Path, report: Report) -> str:
    """Workbook → Markdown: one '## Sheet' section with a table per sheet."""
    ext = src.suffix.lower()
    if ext == ".csv":
        import csv
        csv.field_size_limit(1 << 30)        # else a cell of over 128 KB is an error
        with src.open("r", encoding="utf-8", errors="replace", newline="") as f:
            table = _grid_to_md(csv.reader(f), report)
        return f"# {src.stem}\n\n{table}\n"

    work, cleanup = src, None
    if ext != ".xlsx":
        soffice = ensure_libreoffice(report)
        if not soffice:
            raise ProcessError(
                f"Converting {ext} to Markdown needs LibreOffice (install it or set "
                "its path in Settings → External tools), or save it as .xlsx / .csv.")
        report("Converting to .xlsx via LibreOffice…")
        try:
            work = _lo_convert_to(soffice, src, "xlsx")
            cleanup = work.parent
        except Exception as exc:
            raise _cant_read(src, exc, "read")
    try:
        from openpyxl import load_workbook
        wb = load_workbook(str(work), read_only=True, data_only=True)
        parts: list[str] = [f"# {src.stem}"]
        for ws in wb.worksheets:
            table = _grid_to_md((["" if c is None else str(c) for c in row]
                                 for row in ws.iter_rows(values_only=True)), report)
            parts.append(f"## {ws.title}\n\n{table}" if table else f"## {ws.title}\n\n_(empty)_")
        wb.close()
        return "\n\n".join(parts).strip() + "\n"
    finally:
        if cleanup is not None:
            import shutil
            shutil.rmtree(cleanup, ignore_errors=True)


def _pptx_to_markdown(src: Path, report: Report) -> str:
    """Deck → Markdown: one '## Slide N' heading per slide, text as bullets."""
    ext = src.suffix.lower()
    work, cleanup = src, None
    if ext != ".pptx":
        soffice = ensure_libreoffice(report)
        if not soffice:
            raise ProcessError(
                f"Converting {ext} to Markdown needs LibreOffice (install it or set "
                "its path in Settings → External tools), or save it as .pptx.")
        report("Converting to .pptx via LibreOffice…")
        try:
            work = _lo_convert_to(soffice, src, "pptx")
            cleanup = work.parent
        except Exception as exc:
            raise _cant_read(src, exc, "read")
    try:
        from pptx import Presentation
        from pptx.shapes.group import GroupShape
        prs = Presentation(str(work))
        parts: list[str] = [f"# {src.stem}"]
        for i, slide in enumerate(prs.slides, 1):
            title_shape = None
            try:
                title_shape = slide.shapes.title
            except Exception:
                title_shape = None
            title = (title_shape.text.strip() if title_shape and title_shape.text else "")
            title_id = getattr(title_shape, "shape_id", None)
            parts.append(f"## Slide {i}" + (f": {title}" if title else ""))
            # Chunks in shape (reading) order: runs of bullet lines, and tables.
            chunks: list[str] = []
            lines: list[str] = []

            def walk(shapes) -> None:
                for shape in shapes:
                    if isinstance(shape, GroupShape):
                        walk(shape.shapes)          # text inside grouped shapes
                        continue
                    if getattr(shape, "has_table", False):
                        grid = [[cell.text for cell in row.cells]
                                for row in shape.table.rows]
                        table = _grid_to_md(grid)
                        if table:
                            if lines:
                                chunks.append("\n".join(lines))
                                lines.clear()
                            chunks.append(table)
                        continue
                    if not getattr(shape, "has_text_frame", False):
                        continue
                    if title_id is not None and getattr(shape, "shape_id", None) == title_id:
                        continue
                    for para in shape.text_frame.paragraphs:
                        txt = "".join(r.text for r in para.runs).strip() or para.text.strip()
                        if txt:
                            lines.append("  " * max(0, para.level) + "- " + txt)

            walk(slide.shapes)
            if lines:
                chunks.append("\n".join(lines))
            parts.append("\n\n".join(chunks) if chunks else "_(no text)_")
        return "\n\n".join(parts).strip() + "\n"
    finally:
        if cleanup is not None:
            import shutil
            shutil.rmtree(cleanup, ignore_errors=True)


def _markdown_of_pages(src: Path, pages):
    """The Markdown parts of each of *pages* (for isolate.map_pages)."""
    doc = open_pdf(src)
    try:
        for i in pages:
            page, parts = doc[i], []
            tables_md: list[str] = []
            try:                                  # PyMuPDF table detection (best-effort)
                for tab in page.find_tables().tables:
                    grid = [["" if c is None else str(c) for c in row]
                            for row in tab.extract()]
                    md = _grid_to_md(grid)
                    if md:
                        tables_md.append(md)
            except Exception:
                log.debug("table could not be rendered to Markdown", exc_info=True)
            text = (page.get_text("text") or "").strip()
            if text:
                # Blank-line-separate the visual blocks for readable paragraphs.
                blocks = [b.strip() for b in text.split("\n\n") if b.strip()]
                parts.append("\n\n".join(blocks) if blocks else text)
            elif not tables_md:
                parts.append("_(no selectable text — this page looks scanned; run "
                             "Searchable PDF (OCR) on it first.)_")
            yield parts + tables_md
    finally:
        doc.close()


def _pdf_to_markdown(src: Path, report: Report) -> str:
    """PDF → Markdown: page text as paragraphs, with detected tables rendered as
    Markdown tables. Image-only (scanned) pages are flagged so the user knows to
    OCR them first."""
    from mico360.core.isolate import map_pages
    parts: list[str] = [f"# {src.stem}"]
    doc = open_pdf(src)
    count = doc.page_count
    doc.close()
    with closing(map_pages(_markdown_of_pages, src, count, report)) as found:
        for i, page_parts in enumerate(found):
            _check_cancel(report)
            if count > 1:
                parts.append(f"## Page {i + 1}")
            parts.extend(page_parts)
            _progress(report, i + 1, count)
    return "\n\n".join(parts).strip() + "\n"


def to_markdown(src: Path, out_dir: Path, opt: dict, report: Report) -> list[Path]:
    """Convert a Word / Excel / PowerPoint / PDF file to Markdown (.md). The
    source type is detected automatically from the file."""
    ext = src.suffix.lower()
    if ext in _WORD_EXTS:
        return word_to_md(src, out_dir, opt, report)   # handles .docx + LO fallback

    report("Converting to Markdown…")
    if ext == ".pdf":
        md = _pdf_to_markdown(src, report)
    elif ext in _EXCEL_EXTS:
        md = _excel_to_markdown(src, report)
    elif ext in _PPT_EXTS:
        md = _pptx_to_markdown(src, report)
    else:
        raise ProcessError(f"Can't convert '{src.name}' to Markdown.")

    out = build_output_path(src, out_dir, ".md", overwrite=opt.get("overwrite", False),
                            numbered=opt.get("same_as_source", False))
    out.write_text(md, encoding="utf-8")
    report(f"Markdown written → {out.name}")
    return [out]


# =========================================================================
# v5.4 — dedicated image tools: Resize, Convert, Watermark
# =========================================================================
# --- colour profiles (ICC) ----------------------------------------------------
_ICC_FORMATS = ("jpg", "jpeg", "webp", "png", "tif", "tiff", "heic", "heif")


def _icc_space(icc: bytes) -> str | None:
    """'RGB', 'GRAY' or 'CMYK' — the colour space an ICC profile describes —
    or None when the profile can't be read."""
    try:
        import io

        from PIL import ImageCms
        return ImageCms.ImageCmsProfile(io.BytesIO(icc)).profile.xcolor_space.strip().upper()
    except Exception:
        return None


def _icc_fits(space: str | None, mode: str) -> bool:
    """Can a profile of ``space`` describe pixels of ``mode`` as saved?"""
    if space == "RGB":
        return mode in ("RGB", "RGBA", "RGBX", "P")
    if space == "GRAY":
        return mode in ("L", "LA", "I", "I;16")
    if space == "CMYK":
        return mode == "CMYK"
    return False


def _saved_mode(im, fmt: str) -> str:
    """The pixel mode ``_save_image`` writes ``im`` in for ``fmt``."""
    if fmt in ("jpg", "jpeg"):
        return "RGB"
    if fmt == "webp":
        return "RGBA" if im.mode in ("RGBA", "LA", "PA") else "RGB"
    if fmt == "png":
        return im.mode if im.mode in ("RGBA", "RGB", "P", "L") else "RGBA"
    if fmt in ("heic", "heif"):
        return im.mode if im.mode in ("RGB", "RGBA", "L") else "RGB"
    return im.mode


def _to_srgb(im, icc: bytes):
    """``im`` with its pixel values converted from ``icc`` to sRGB, so it looks
    the same in viewers that assume sRGB (BMP can't carry a profile; a CMYK
    profile can't describe the RGB pixels a PNG/WebP/JPEG is written with)."""
    import io

    from PIL import ImageCms
    alpha = im.mode in ("RGBA", "LA", "PA") or (im.mode == "P" and "transparency" in im.info)
    src_mode = {"P": "RGBA" if alpha else "RGB", "LA": "RGBA", "PA": "RGBA",
                "I;16": "L", "I": "L", "1": "L"}.get(im.mode, im.mode)
    if src_mode != im.mode:
        im = im.convert(src_mode)
    if im.mode == "L" and _icc_space(icc) == "RGB":     # grey pixels, RGB profile
        im = im.convert("RGB")
    out_mode = "RGBA" if im.mode == "RGBA" else "RGB"
    if im.mode == "CMYK":
        out_mode = "RGB"
    src = ImageCms.ImageCmsProfile(io.BytesIO(icc))
    dst = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB"))
    out = ImageCms.profileToProfile(im, src, dst, outputMode=out_mode,
                                    renderingIntent=ImageCms.Intent.PERCEPTUAL)
    out.info = {k: v for k, v in im.info.items() if k != "icc_profile"}
    return out


def _colour_managed(im, fmt: str, icc: bytes | None):
    """(image, profile to embed): keep the profile when ``fmt`` can carry it
    and it fits the pixels as saved; otherwise convert the pixels to sRGB so
    the colours still look right, and embed nothing."""
    if not icc:
        return im, None
    if fmt in _ICC_FORMATS and _icc_fits(_icc_space(icc), _saved_mode(im, fmt)):
        return im, icc
    try:
        return _to_srgb(im, icc), None
    except Exception:
        log.debug("couldn't convert the colour profile to sRGB", exc_info=True)
        return im, None


def _save_image(im, out: Path, fmt: str, quality: int = 90, icc: bytes | None = None) -> None:
    """Save *im* to *out* in *fmt* (jpg/png/webp/tiff/bmp), handling mode and
    the colour profile: ``icc`` (default: the image's own) is embedded, or the
    pixels are converted to sRGB when *fmt* can't carry it — so colours never
    silently change (an Adobe RGB photo saved untagged looks washed out)."""
    fmt = fmt.lower()
    im, icc = _colour_managed(im, fmt, im.info.get("icc_profile") if icc is None else icc)
    extra = {"icc_profile": icc} if icc else {}
    if fmt in ("jpg", "jpeg"):
        im = _flatten_rgb(im)          # transparency → white, not black
        im.save(out, "JPEG", quality=quality, optimize=True, progressive=True, **extra)
    elif fmt == "webp":
        im.save(out, "WEBP", quality=quality, method=6, **extra)
    elif fmt == "png":
        if im.mode not in ("RGBA", "RGB", "P", "L"):
            im = im.convert("RGBA")
        im.save(out, "PNG", optimize=True, **extra)
    elif fmt in ("tif", "tiff"):
        im.save(out, "TIFF", **extra)
    elif fmt == "bmp":
        if im.mode not in ("RGB", "L", "P"):
            im = _flatten_rgb(im)
        im.save(out, "BMP")
    elif fmt in ("heic", "heif"):
        if im.mode not in ("RGB", "RGBA", "L"):
            im = im.convert("RGB")
        im.save(out, "HEIF", quality=quality, **extra)
    else:
        im.save(out)


_PAGE_FRAME_MS = 2000   # how long each page shows when pages become an animated WebP


def _webp_timing(timing: dict | None) -> dict:
    """Frame timing for an animated WebP. Pages (e.g. of a TIFF) carry none:
    without it the WebP would flash through them in 0 ms, so each page shows
    for 2 s, looping. A real animation keeps its own durations and loop."""
    timing = dict(timing or {})
    if not timing.get("duration"):
        timing["duration"] = _PAGE_FRAME_MS
        timing.setdefault("loop", 0)
    return timing


def _save_image_frames(frames, out: Path, fmt: str, quality: int = 90,
                       timing: dict | None = None, icc: bytes | None = None) -> None:
    """Save one image, or several pages / frames as a multi-page TIFF or an
    animated WebP (frame durations and loop carried over). ``icc`` is the
    source's colour profile: embedded, or applied to the pixels (sRGB) when
    the format can't carry it."""
    fmt = fmt.lower()
    if icc is None:
        icc = frames[0].info.get("icc_profile")
    if len(frames) == 1 or fmt not in _MULTI_PAGE_FMTS:
        _save_image(frames[0], out, fmt, quality, icc=icc or b"")
        return
    keep = _colour_managed(frames[0], fmt, icc)[1]
    frames = _each_frame(frames, lambda f: _colour_managed(f, fmt, icc)[0])
    extra = {"icc_profile": keep} if keep else {}
    if fmt == "webp":
        with _webp_page_sizes():
            frames[0].save(out, "WEBP", quality=quality, method=6, save_all=True,
                           append_images=_other_frames(frames),
                           **_webp_timing(timing), **extra)
    elif isinstance(frames, _Pages):
        _save_tiff_pages(frames, out, extra)
    else:
        frames[0].save(out, "TIFF", save_all=True, append_images=frames[1:], **extra)


def _save_tiff_pages(pages: _Pages, out: Path, extra: dict) -> None:
    """Write a multi-page TIFF one page at a time. Pages that would be stored
    uncompressed are deflated (lossless): a classic TIFF can't pass 4 GB, which
    120 colour pages at 300 dpi would."""
    from PIL.TiffImagePlugin import AppendingTiffWriter
    with AppendingTiffWriter(str(out), True) as tif:
        for i, page in enumerate(pages):
            pages.writing(i)
            how = str(page.info.get("compression") or "raw")
            pack = {"compression": "tiff_deflate"} if (
                how == "raw" or (how == "jpeg" and page.mode not in
                                 ("RGB", "RGBA", "L", "CMYK"))) else {}
            page.save(tif, "TIFF", **pack, **extra)
            tif.newFrame()


_IMG_EXT = {"jpg": ".jpg", "jpeg": ".jpg", "png": ".png", "webp": ".webp",
            "tiff": ".tiff", "tif": ".tiff", "bmp": ".bmp",
            "heic": ".heic", "heif": ".heic"}


def image_resize(src: Path, out_dir: Path, opt: dict, report: Report) -> list[Path]:
    from PIL import Image

    if src.suffix.lower() not in IMAGE_EXTS:
        raise ProcessError(f"Unsupported image type: {src.suffix}")
    ext = src.suffix.lower()
    if ext not in IMAGE_EXTS:
        ext = ".png"
    try:
        im = Image.open(src)
        im.load()
        pages = _page_count(im)
        # phone photos: width/height as displayed; every page of a multi-page
        # TIFF / animated WebP when the output keeps them
        frames, timing = _read_frames(im, ext.lstrip(".") in _MULTI_PAGE_FMTS, report)
    except Exception as exc:
        raise _cant_read(src, exc, "open")
    mode = opt.get("mode", "dimensions")
    if mode == "percent":
        pct = _clampi(opt.get("percent", 50), 1, 1000, 50) / 100.0
    else:
        tw = _clampi(opt.get("width", 0), 0, 60000, 0)
        th = _clampi(opt.get("height", 0), 0, 60000, 0)
        keep = bool(opt.get("keep_aspect", True))
        if not tw and not th:
            raise ProcessError("Enter a width and/or height (px).")

    def _new_size(w: int, h: int) -> tuple[int, int]:
        if mode == "percent":
            return max(1, int(w * pct)), max(1, int(h * pct))
        if tw and th and not keep:
            return tw, th
        if tw and th:
            r = min(tw / w, th / h)
            return max(1, int(w * r)), max(1, int(h * r))
        if tw:
            return tw, max(1, int(h * tw / w))
        return max(1, int(w * th / h)), th

    def _resized(f):
        return f.resize(_new_size(*f.size), Image.LANCZOS)

    # Refuse a giant result before allocating (large pages: as each is read).
    for f in frames[:1] if isinstance(frames, list) and len(frames) == 1 else (
            frames if isinstance(frames, list) else [frames[0]]):
        _check_output_pixels(*_new_size(*f.size), "resized image")
    w, h = frames[0].size
    nw, nh = _new_size(w, h)
    frames = _each_frame(frames, _resized)
    out = build_output_path(src, out_dir, ext, name_suffix="_resized",
                            overwrite=opt.get("overwrite", False),
                            numbered=opt.get("same_as_source", False))
    _save_image_frames(frames, out, ext.lstrip("."),
                       _clampi(opt.get("quality", 90), 5, 100, 90), timing,
                       icc=im.info.get("icc_profile") or b"")
    many = f", {len(frames)} pages" if len(frames) > 1 else ""
    report(f"{w}×{h} → {nw}×{nh}{many}  ({out.name})")
    if len(frames) < pages:
        _report_pages_dropped(report, src, pages, ext)
    return [out]


def image_convert(src: Path, out_dir: Path, opt: dict, report: Report) -> list[Path]:
    from PIL import Image

    if src.suffix.lower() not in IMAGE_EXTS:
        raise ProcessError(f"Unsupported image type: {src.suffix}")
    fmt = opt.get("format", "png")
    ext = _IMG_EXT.get(fmt, ".png")
    try:
        im = Image.open(src)
        im.load()
        pages = _page_count(im)
        frames, timing = _read_frames(im, str(fmt).lower() in _MULTI_PAGE_FMTS, report)
    except Exception as exc:
        raise _cant_read(src, exc, "open")
    out = build_output_path(src, out_dir, ext, overwrite=opt.get("overwrite", False),
                            numbered=opt.get("same_as_source", False))
    _save_image_frames(frames, out, fmt, _clampi(opt.get("quality", 90), 5, 100, 90),
                       timing, icc=im.info.get("icc_profile") or b"")
    many = f", {len(frames)} pages" if len(frames) > 1 else ""
    report(f"{src.suffix.lstrip('.').upper()} → {ext.lstrip('.').upper()}{many}  "
           f"({out.name})")
    if len(frames) < pages:
        _report_pages_dropped(report, src, pages, ext)
    return [out]


def _load_font(size: int):
    from PIL import ImageFont
    for name in ("arial.ttf", "Arial.ttf", "DejaVuSans.ttf",
                 r"C:\Windows\Fonts\arial.ttf", r"C:\Windows\Fonts\segoeui.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except Exception:
            continue
    return ImageFont.load_default()


def image_watermark(src: Path, out_dir: Path, opt: dict, report: Report) -> list[Path]:
    """Stamp text or a logo across the centre of an image (every page of a
    multi-page TIFF / every frame of an animated WebP)."""
    from PIL import Image

    if src.suffix.lower() not in IMAGE_EXTS:
        raise ProcessError(f"Unsupported image type: {src.suffix}")
    ext = src.suffix.lower()
    try:
        im = Image.open(src)
        pages = _page_count(im)
        frames, timing = _read_frames(im, ext.lstrip(".") in _MULTI_PAGE_FMTS, report)
        icc = im.info.get("icc_profile") or b""
        if icc and _icc_space(icc) != "RGB":
            # A CMYK / grey profile can't describe the RGBA the stamp is drawn
            # in: convert the colours to sRGB first, so they don't shift.
            try:
                _to_srgb(frames[0], icc)     # raises here if it can't be done
                frames = _each_frame(frames, lambda f, profile=icc: _to_srgb(f, profile))
                icc = b""
            except Exception:
                log.debug("couldn't colour-manage the watermark source", exc_info=True)
        frames = _each_frame(frames, lambda f: f.convert("RGBA"))
    except Exception as exc:
        raise _cant_read(src, exc, "open")
    opacity = _clampi(opt.get("opacity", 25), 1, 100, 25) / 100.0
    rotation = _clampi(opt.get("rotation", 30), -180, 180, 30)

    if opt.get("wm_type", "text") == "image":
        raw = (opt.get("image_path") or "").strip()
        if not raw or not Path(raw).exists():
            raise ProcessError("Choose a logo / image for the watermark.")
        try:
            logo_src = _upright(Image.open(raw)).convert("RGBA")
        except Exception as exc:
            raise ProcessError(f"Couldn't open logo ({exc}).")
        scale = _clampi(opt.get("scale", 40), 5, 100, 40) / 100.0

        def _stamp(base):
            bw, bh = base.size
            overlay = Image.new("RGBA", base.size, (0, 0, 0, 0))
            tw = max(1, int(bw * scale))
            th = max(1, int(logo_src.height * tw / logo_src.width))
            _check_output_pixels(tw, th, "scaled watermark logo")
            logo = logo_src.resize((tw, th), Image.LANCZOS)
            if opacity < 1.0:
                logo.putalpha(logo.split()[3].point(lambda a: int(a * opacity)))
            if rotation % 360:
                logo = logo.rotate(rotation, expand=True, resample=Image.BICUBIC)
            overlay.alpha_composite(logo, ((bw - logo.width) // 2,
                                           (bh - logo.height) // 2))
            return Image.alpha_composite(base, overlay)
    else:
        from PIL import ImageDraw
        text = (opt.get("text") or "").strip()
        if not text:
            raise ProcessError("Enter the watermark text.")
        col = {"gray": (128, 128, 128), "red": (200, 30, 30),
               "blue": (33, 70, 160), "black": (0, 0, 0),
               "white": (255, 255, 255)}.get(opt.get("color", "gray"),
                                             (128, 128, 128))
        alpha = int(opacity * 255)

        def _stamp(base):
            bw, bh = base.size
            size = _clampi(opt.get("font_size", max(24, bw // 12)), 6, 2000,
                           max(24, bw // 12))
            font = _load_font(size)
            tmp = Image.new("RGBA", base.size, (0, 0, 0, 0))
            d = ImageDraw.Draw(tmp)
            try:
                box = d.textbbox((0, 0), text, font=font)
                tw, th = box[2] - box[0], box[3] - box[1]
            except Exception:
                tw, th = d.textlength(text, font=font), size
            d.text(((bw - tw) / 2, (bh - th) / 2), text, font=font, fill=col + (alpha,))
            if rotation % 360:
                tmp = tmp.rotate(rotation, expand=False, resample=Image.BICUBIC)
            return Image.alpha_composite(base, tmp)

    def _stamped(f):
        _check_cancel(report)
        out_img = _stamp(f)
        return out_img.convert("RGB") if ext in (".jpg", ".jpeg", ".bmp") else out_img

    out_frames = _each_frame(frames, _stamped)
    out = build_output_path(src, out_dir, ext if ext in IMAGE_EXTS else ".png",
                            name_suffix="_watermarked",
                            overwrite=opt.get("overwrite", False),
                            numbered=opt.get("same_as_source", False))
    _save_image_frames(out_frames, out, (ext.lstrip(".") or "png"),
                       _clampi(opt.get("quality", 90), 5, 100, 90), timing, icc=icc)
    many = f" ({len(out_frames)} pages)" if len(out_frames) > 1 else ""
    report(f"Watermarked{many} → {out.name}")
    if len(out_frames) < pages:
        _report_pages_dropped(report, src, pages, ext)
    return [out]
