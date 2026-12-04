"""On-demand provisioning of the LibreOffice conversion engine.

The installer ships WITHOUT LibreOffice (≈1 GB) to stay small. The engine is
downloaded once, on first use (or from Settings), into a user-writable folder
that survives app updates — so a user only ever pays the ~340 MB download once.

Windows only (MSI admin-install, no admin needed). On macOS/Linux the app uses an
installed LibreOffice; this module's download is a no-op there.

Trust: the MSI is only ever extracted after Windows confirms its Authenticode
signature is valid and was made by The Document Foundation — a cached file is
never trusted by its size. Downloads refuse an HTTPS → HTTP redirect.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from mico360.core.util import ProcessError
from mico360.logging_setup import get_logger
from mico360.paths import user_data_dir

log = get_logger("mico360.engines")

# Pinned LibreOffice build. Kept as a constant so it's easy to bump.
LO_VERSION = "26.2.3"
LO_MSI_URL = (f"https://download.documentfoundation.org/libreoffice/stable/"
              f"{LO_VERSION}/win/x86_64/LibreOffice_{LO_VERSION}_Win_x86-64.msi")
LO_DOWNLOAD_PAGE = "https://www.libreoffice.org/download/download-libreoffice/"
# Whoever signs the official Windows installers. Checked (with a Valid
# Authenticode status) instead of a pinned hash, so a version bump still works.
LO_SIGNER = "The Document Foundation"

_CHUNK = 1 << 20          # 1 MB reads — fewer iterations on a fast link
_MAX_ROUNDS = 60          # connection attempts per download, at most
_MAX_BYTES = 1536 << 20   # 1.5 GiB: far above the ~340 MB MSI, stops a runaway server
_MSIEXEC_TIMEOUT = 1800   # seconds
_provision_lock = threading.Lock()
_bg_extract: threading.Thread | None = None   # msiexec left to finish after a cancel


class EngineCancelled(ProcessError, RuntimeError):
    """The user cancelled while an engine or model was being downloaded / set
    up. A ProcessError, so a batch records the file as skipped (cancelled) —
    callers must let it propagate rather than fall back to another engine. Also
    a RuntimeError, for code that already treated a cancel that way."""

    def __init__(self, message: str = "Cancelled") -> None:
        super().__init__(message)


class _InsecureRedirect(RuntimeError):
    pass


def _cancel_requested(is_cancelled) -> bool:
    try:
        return bool(is_cancelled and is_cancelled())
    except Exception:  # noqa: BLE001 - a broken probe must not break a download
        return False


def _raise_if_cancelled(is_cancelled) -> None:
    if _cancel_requested(is_cancelled):
        raise EngineCancelled()


def engine_root() -> Path:
    """Where an on-demand LibreOffice is installed (user-writable, persists)."""
    return user_data_dir() / "engines" / "libreoffice"


def engine_soffice() -> Path:
    return engine_root() / "program" / "soffice.exe"


def is_engine_installed() -> bool:
    return engine_soffice().exists()


# --- download -------------------------------------------------------------
class _NoDowngradeRedirect(urllib.request.HTTPRedirectHandler):
    """Follow redirects (mirrors, CDNs), but never from HTTPS to plain HTTP."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old = urllib.parse.urlsplit(req.full_url).scheme.lower()
        new = urllib.parse.urlsplit(newurl).scheme.lower()
        if old == "https" and new != "https":
            try:
                fp.close()
            except Exception:  # noqa: BLE001
                pass
            raise _InsecureRedirect(
                "the download server redirected to an insecure (non-HTTPS) "
                "address, so the download was stopped")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _urlopen(req, timeout: float = 30):
    """urlopen() through an opener that refuses HTTPS → HTTP redirects."""
    return urllib.request.build_opener(_NoDowngradeRedirect).open(req, timeout=timeout)


def _total_from_content_range(value) -> int | None:
    """'bytes 0-99/1234' or 'bytes */1234' -> 1234 (None if unknown)."""
    if value and "/" in value:
        tail = str(value).rsplit("/", 1)[-1].strip()
        if tail.isdigit():
            return int(tail)
    return None


def _size(p: Path) -> int:
    try:
        return p.stat().st_size
    except OSError:
        return 0


def _download(url: str, dest: Path, report=None, is_cancelled=None,
              max_bytes: int = _MAX_BYTES) -> None:
    """Resumable download with progress, reusing a ``.part`` file across retries.

    Always terminates: a clean end of body with no known length is the end of
    the file; a 416 (or an empty 206) answering a resume means the ``.part`` is
    already complete; and both the number of connection attempts and the bytes
    received are capped. Raises :class:`EngineCancelled` on cancel (the
    ``.part`` is kept so a retry resumes)."""
    part = dest.with_suffix(dest.suffix + ".part")
    dest.parent.mkdir(parents=True, exist_ok=True)
    headers = {"User-Agent": "MICO360-Doc-Toolkit"}
    total: int | None = None
    stuck = 0
    received = 0
    rounds = 0
    while True:
        _raise_if_cancelled(is_cancelled)
        existing = _size(part) if part.exists() else 0
        if total is not None and existing >= total > 0:
            break
        rounds += 1
        if rounds > _MAX_ROUNDS:
            raise RuntimeError(
                "The download didn't finish after many attempts. Check your "
                "connection and try again.")
        h = dict(headers)
        if existing:
            h["Range"] = f"bytes={existing}-"
        eof = False            # this round's body ended cleanly
        got = 0                # bytes received this round
        try:
            req = urllib.request.Request(url, headers=h)
            with _urlopen(req, timeout=30) as resp:  # noqa: S310
                ranged = getattr(resp, "status", 200) == 206
                if existing and not ranged:        # server ignored Range → restart
                    existing = 0
                rng_total = _total_from_content_range(resp.headers.get("Content-Range"))
                if rng_total is not None:
                    total = rng_total
                elif total is None or not ranged:
                    length = int(resp.headers.get("Content-Length") or 0)
                    total = (existing + length) if length else None
                if total is not None and total > max_bytes:
                    raise RuntimeError("the download is larger than expected")
                done = existing
                last = time.monotonic()
                with open(part, "ab" if existing else "wb") as fh:
                    while True:
                        _raise_if_cancelled(is_cancelled)
                        chunk = resp.read(_CHUNK)
                        if not chunk:
                            eof = True
                            break
                        fh.write(chunk)
                        got += len(chunk)
                        received += len(chunk)
                        done += len(chunk)
                        if received > max_bytes or done > max_bytes:
                            raise RuntimeError("the download is larger than expected")
                        now = time.monotonic()
                        if report is not None and (now - last) >= 0.2:
                            last = now
                            fn = getattr(report, "progress", None)
                            if fn and total:
                                try:
                                    fn(done, total)
                                except Exception:
                                    pass
        except RuntimeError:                     # cancel, insecure redirect, cap
            raise
        except urllib.error.HTTPError as exc:
            if exc.code == 416 and existing:
                # Range not satisfiable: the .part is already complete — unless
                # the server says the file has a different length.
                full = _total_from_content_range(
                    exc.headers.get("Content-Range") if exc.headers else None)
                if full is None or full == existing:
                    total = existing
                    break
                part.unlink(missing_ok=True)     # bogus partial → start clean
                continue
            if exc.code in (404, 410):
                raise RuntimeError(f"the file wasn't found on the server (HTTP {exc.code})")
            log.info("engine download retry: %s", exc)
        except Exception as exc:  # network blip — resume
            log.info("engine download retry: %s", exc)
        new = _size(part) if part.exists() else 0
        if total and new >= total:
            break
        if total is None and eof and new > 0:
            # No length known: the server closing the body cleanly is the end of
            # the file (an empty 206 answering a resume included). Integrity is
            # checked by the caller (signature / SHA-256).
            break
        if new <= existing or got == 0:
            stuck += 1
            if stuck > 6:
                raise RuntimeError(
                    "The engine download kept stalling. Check your connection, or "
                    "install LibreOffice manually and set its path in Settings.")
            time.sleep(min(1.0 + stuck, 5.0))
        else:
            stuck = 0
    os.replace(part, dest)


# --- signature ------------------------------------------------------------
# A constant script: the file path reaches PowerShell through an environment
# variable, never spliced into the command text.
_SIG_SCRIPT = (
    "$ErrorActionPreference = 'Stop'; "
    "$s = Get-AuthenticodeSignature -LiteralPath $env:MICO360_SIGNED_FILE; "
    "$subj = ''; if ($s.SignerCertificate) { $subj = $s.SignerCertificate.Subject }; "
    "Write-Output ([string]$s.Status); Write-Output $subj"
)


def _powershell_exe() -> str:
    root = os.environ.get("SystemRoot") or r"C:\Windows"
    exe = Path(root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    return str(exe) if exe.exists() else "powershell.exe"


def _signer_matches(subject: str) -> bool:
    """True if the certificate subject's CN or O is exactly LO_SIGNER."""
    pat = r'(?:^|,)\s*(?:CN|O)=("?)' + re.escape(LO_SIGNER) + r'\1\s*(?:,|$)'
    return re.search(pat, subject or "") is not None


def _verify_msi_signature(msi: Path) -> tuple[bool, str]:
    """(ok, reason): the MSI's Authenticode signature must be Valid and made by
    The Document Foundation. Windows only."""
    if not sys.platform.startswith("win"):
        return False, "signature checking is only available on Windows"
    env = dict(os.environ)
    env["MICO360_SIGNED_FILE"] = str(msi)
    try:
        p = subprocess.run(
            [_powershell_exe(), "-NoProfile", "-NonInteractive", "-Command", _SIG_SCRIPT],
            env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
            timeout=180, creationflags=0x08000000)       # CREATE_NO_WINDOW
    except Exception as exc:  # noqa: BLE001
        return False, f"the signature couldn't be checked ({exc})"
    lines = [ln.strip() for ln in (p.stdout or "").splitlines() if ln.strip()]
    if p.returncode != 0 or not lines:
        return False, "the signature couldn't be checked"
    status, subject = lines[0], (lines[1] if len(lines) > 1 else "")
    if status != "Valid":
        return False, f"its signature is not valid ({status})"
    if not _signer_matches(subject):
        return False, f"it isn't signed by {LO_SIGNER}"
    return True, ""


def _fetch_verified_msi(msi: Path, report=None, is_cancelled=None) -> None:
    """Make ``msi`` a signature-verified LibreOffice installer: use a cached
    copy only if it verifies, otherwise delete it and download once more.
    Raises (and leaves no file behind) if a fresh download still fails."""
    part = msi.with_suffix(msi.suffix + ".part")
    reason = ""
    for attempt in (1, 2):
        _raise_if_cancelled(is_cancelled)
        if attempt == 2 or not msi.exists():
            if attempt == 2:
                part.unlink(missing_ok=True)     # the partial may be the bad source
            _download(LO_MSI_URL, msi, report, is_cancelled)
        _raise_if_cancelled(is_cancelled)
        if report:
            report("Checking the conversion engine's digital signature…")
        ok, reason = _verify_msi_signature(msi)
        if ok:
            return
        log.warning("LibreOffice installer %s rejected (attempt %d): %s",
                    msi, attempt, reason)
        try:
            msi.unlink()
        except OSError:
            pass
    raise RuntimeError(
        f"the downloaded conversion engine was rejected because {reason}. It was "
        "deleted and not installed. Try again later, or install LibreOffice from "
        "libreoffice.org and set its path in Settings")


# --- install --------------------------------------------------------------
def _finish_in_background(proc, extract: Path, msi: Path | None) -> None:
    """Let a running msiexec finish on its own, then remove its output (and the
    MSI it was reading). Killing msiexec mid-way can leave the Windows Installer
    service busy, which makes the next install fail, so it is never killed."""
    global _bg_extract

    def _wait() -> None:
        try:
            proc.wait()
        except Exception:  # noqa: BLE001
            pass
        shutil.rmtree(extract, ignore_errors=True)
        if msi is not None:
            try:
                msi.unlink()
            except OSError:
                pass

    t = threading.Thread(target=_wait, name="mico360-msiexec-cleanup", daemon=True)
    _bg_extract = t
    t.start()


def _wait_for_background(is_cancelled=None) -> None:
    """Wait for an msiexec left running by an earlier cancel (it may still be
    reading the same cached MSI) before starting a new download/extraction."""
    t = _bg_extract
    while t is not None and t.is_alive():
        _raise_if_cancelled(is_cancelled)
        t.join(0.5)


def _background_busy() -> bool:
    t = _bg_extract
    return t is not None and t.is_alive()


def _swap_in(lo_root: Path) -> None:
    """Install the extracted engine at engine_root(), keeping any existing
    engine until the new one is fully in place (restored if the swap fails)."""
    target = engine_root()
    target.parent.mkdir(parents=True, exist_ok=True)
    new = target.with_name(target.name + ".new")
    old = target.with_name(target.name + ".old")
    shutil.rmtree(new, ignore_errors=True)
    shutil.rmtree(old, ignore_errors=True)
    shutil.move(str(lo_root), str(new))
    if not (new / "program" / "soffice.exe").exists():
        shutil.rmtree(new, ignore_errors=True)        # no half-staged engine
        raise RuntimeError("engine staging failed")
    had_old = target.exists()
    if had_old:
        try:
            os.replace(target, old)
        except OSError as exc:
            shutil.rmtree(new, ignore_errors=True)
            raise RuntimeError("the current engine is in use; close any open "
                               f"conversion and try again ({exc})")
    try:
        os.replace(new, target)
    except OSError:
        if had_old:
            try:
                os.replace(old, target)               # put the old engine back
            except OSError:
                log.warning("could not restore the previous engine", exc_info=True)
        shutil.rmtree(new, ignore_errors=True)
        raise RuntimeError("engine staging failed")
    shutil.rmtree(old, ignore_errors=True)


def _extract_msi(msi: Path, report=None, is_cancelled=None) -> None:
    """Admin-install (no admin) the MSI into a staging folder and swap the
    engine into engine_root() only once that succeeded.

    msiexec is polled so a cancel is noticed promptly. On cancel (or timeout)
    msiexec is NOT killed — that can leave the Windows Installer service busy —
    it finishes in the background and its output is then deleted."""
    extract = Path(tempfile.mkdtemp(prefix="mico360_lo_x"))
    if report:
        report("Installing the conversion engine (one-time)…")
    handed_off = False
    try:        # the ~1 GB extraction folder is removed on success AND failure
        proc = subprocess.Popen(
            ["msiexec.exe", "/a", str(msi), "/qn", f"TARGETDIR={extract}"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + _MSIEXEC_TIMEOUT
        while True:
            try:
                rc = proc.wait(timeout=0.5)
                break
            except subprocess.TimeoutExpired:
                pass
            if _cancel_requested(is_cancelled):
                _finish_in_background(proc, extract, msi)
                handed_off = True
                raise EngineCancelled()
            if time.monotonic() > deadline:
                _finish_in_background(proc, extract, msi)
                handed_off = True
                raise RuntimeError("engine install timed out")
        if rc != 0:
            raise RuntimeError(f"engine install failed (msiexec {rc})")
        found = next((f for f in extract.rglob("soffice.exe")), None)
        if not found:
            raise RuntimeError("engine files were not found after install")
        _swap_in(found.parent.parent)      # the dir that contains program/ + share/
    finally:
        if not handed_off:
            shutil.rmtree(extract, ignore_errors=True)


def _acquire(lock: threading.Lock, is_cancelled=None) -> None:
    """Take ``lock``, but keep noticing a cancel while another thread holds it."""
    while not lock.acquire(timeout=0.5):
        _raise_if_cancelled(is_cancelled)


def download_engine(report=None, is_cancelled=None, force: bool = False) -> str:
    """Download + install LibreOffice on demand (Windows). Returns the soffice
    path. Serialised so a batch only ever downloads once. Raises on failure, and
    :class:`EngineCancelled` on cancel.

    ``force`` re-downloads even when an engine is installed (Settings →
    "Re-download engine"): the cached MSI is discarded first, and the old engine
    is only replaced once the new one is fully extracted."""
    if not sys.platform.startswith("win"):
        raise RuntimeError("On-demand engine download is Windows-only.")
    _acquire(_provision_lock, is_cancelled)
    try:
        _raise_if_cancelled(is_cancelled)
        if is_engine_installed() and not force:
            return str(engine_soffice())
        _wait_for_background(is_cancelled)
        tmp = Path(tempfile.gettempdir()) / f"LibreOffice_{LO_VERSION}.msi"
        if force:
            try:
                tmp.unlink()
            except OSError:
                pass
        if report:
            report("Re-downloading the conversion engine (~340 MB)…" if force else
                   "First-time setup: downloading the conversion engine "
                   "(~340 MB, one time)…")
        try:
            _fetch_verified_msi(tmp, report, is_cancelled)
            _extract_msi(tmp, report, is_cancelled)
        except EngineCancelled:
            raise      # keep the verified MSI / .part so a retry needn't refetch
        except Exception:
            _drop(tmp)
            raise
        _drop(tmp)     # after success the MSI is dead weight
        if report:
            report("Conversion engine ready ✓")
        return str(engine_soffice())
    finally:
        _provision_lock.release()


def _drop(msi: Path) -> None:
    """Delete the cached MSI, unless an msiexec left running is still using it
    (its background cleanup deletes it afterwards)."""
    if _background_busy():
        return
    try:
        msi.unlink()
    except OSError:
        pass


def ensure_libreoffice(report=None, is_cancelled=None, auto: bool | None = None):
    """Return a usable LibreOffice path, downloading it on demand if needed and
    permitted. Returns None if it isn't available and can't/shouldn't be fetched
    (the caller then shows its 'needs LibreOffice' guidance).

    The batch's cancel flag is taken from ``report.cancelled`` when not given.
    A cancel raises :class:`EngineCancelled` (a ProcessError) — it is never
    turned into None, which would make the caller fall back to another engine."""
    if is_cancelled is None:
        is_cancelled = getattr(report, "cancelled", None)
    from mico360.core.deps import find_libreoffice
    found = find_libreoffice()
    if found:
        return found
    if auto is None:
        try:
            from mico360.config import settings
            auto = settings.auto_download_engine
        except Exception:
            auto = True
    if not auto or not sys.platform.startswith("win"):
        return None
    try:
        return download_engine(report, is_cancelled)
    except EngineCancelled:
        raise
    except Exception as exc:  # noqa: BLE001
        if _cancel_requested(is_cancelled):
            raise EngineCancelled() from exc
        if report:
            report(f"Couldn't set up the conversion engine ({exc}).")
        log.warning("engine provisioning failed: %s", exc)
        return None
