# MICO360 Doc Toolkit  ·  v7.8.0

A modern desktop app for **Windows 10/11 and macOS** for PDF & image management —
a **Dashboard** home plus tools to compress, merge, split, organize (including a
drag-and-drop **visual page organizer**), protect, watermark, sign, number pages,
edit metadata, OCR, and convert between PDF, Office, image, SVG and Markdown
formats. Optional **AI** (metadata suggestions and OCR clean-up, with the System AI
or your own OpenAI-compatible API), a Windows **Explorer right-click menu**, a real
file queue, multi-threaded batches that adapt to low-memory machines, and
automatic updates.

![brand: maroon / black / white]

## ⬇ Download

- **Windows:** **[Download the Installer (.exe)](https://github.com/mico360om/mico360doctoolkit/releases/latest/download/MICO360-DocToolkit-Setup-Latest.exe)**
- **macOS:** **[Download the Disk Image (.dmg)](https://github.com/mico360om/mico360doctoolkit/releases/latest/download/MICO360-DocToolkit-macos-Latest.dmg)** — Apple Silicon (M1+); drag the app to Applications. Unsigned: first launch via right-click → *Open*.

Those links always serve the **latest** build directly. You can also grab a
specific version (and its `.sha256` checksum) from the
[Releases page](https://github.com/mico360om/mico360doctoolkit/releases/latest).
After installing, the app keeps itself up to date automatically.

> **v7.x** — **Visual page organizer** (drag, rotate, delete, split pages by eye),
> **low-resource resilience** (disk-space checks, memory-aware parallelism on Windows
> and macOS), an **Explorer right-click menu** for files, multi-selections and folders,
> optional **AI** metadata suggestions and OCR clean-up, and a round of reliability,
> privacy and accessibility fixes (see `build/RELEASE_NOTES.md`).
>
> **v6.9** — **Smaller installer + Arabic OCR.** The installer drops from ~480 MB to
> **~135 MB** (less than a third) — the LibreOffice engine is **downloaded once on first use** (and survives
> updates), so auto-updates are ~4× smaller. OCR now has a **Language** selector:
> English/Latin is built in and **Arabic** downloads a small model (~8 MB) on first use,
> with right-to-left text put back in reading order. Plus **thumbnail previews** in the
> queue, tools **grouped by job** (Convert / Optimize / Edit / Organize / Secure /
> Recognize / Files), a crisper layout at 1100–1200 px, and **opt-in, on-device crash
> reporting** (saved locally; nothing sent unless you choose to).
>
> **v6.5** — **A real file queue.** The drag-and-drop box is now a slim band so the
> file list gets most of the panel; an empty queue shows “0 files”, a populated one
> shows counts + pending/done/failed. Toolbar (Add files / Remove selected / Remove
> finished / Clear all) and a right-click menu (open source/output folder, move to
> top/bottom, duplicate, retry, remove, delete to Recycle Bin).
>
> **v6.4** — **GPU-accelerated OCR.** Making scanned PDFs searchable now runs on
> your **graphics card** when you have one — via **DirectML**, so it works on any
> NVIDIA/AMD/Intel GPU and is detected automatically per machine (≈5–9× faster
> than CPU, with automatic CPU fallback and a Settings toggle).
>
> **v6.3** — **Office conversion built in.** The Windows installer now **bundles the
> LibreOffice engine**, so Word/Excel/PowerPoint → PDF, PDF → Office, and
> Document → Markdown work on any PC with **zero setup** — including legacy
> `.doc`/`.xls`/`.ppt` files and PCs without Microsoft Office. (The installer is larger
> as a result.) Also: **Lossless compression with verified integrity.** Compress is now
> **Lossless** by default: it only strips redundancy and recompresses streams, then
> verifies the result is byte-for-byte identical in text, images, fonts, links,
> metadata, bookmarks and rendered pixels — if anything would change, the original is
> kept untouched. Lossy levels (Low/Medium/High/Target) stay available and are checked
> to preserve all text, links, bookmarks and attachments. Images get a lossless mode
> too (verified pixel-identical). Every other tool was audited to confirm it changes
> only what it's meant to and never silently drops content.
>
> **v5.7** — a **cleaner Convert section** (9 tools → 4): **PDF → …** (one tool to
> Word / PowerPoint / Excel / Images), **Office → PDF** (Word / Excel / PowerPoint,
> auto-detected), and **Document → Markdown** (now also Excel, PowerPoint & PDF).
>
> **v5.6.1** — **stable tool layout** (the panel no longer changes width when you
> switch tools), tidier output controls, and **better OCR text**: scanned lines
> reflow into real paragraphs with hyphenated words rejoined, plus a new OCR
> **Recognition quality** (200/300/400 dpi) control.
>
> **v5.6** — new **Word → Markdown**: bulk-convert Word documents to clean
> Markdown (`.md`) — headings, **bold**/*italic*, lists and tables preserved.
>
> **v5.4** — a new **Dashboard** home (quick actions, favourites, recent files,
> drop-anywhere); a **searchable, collapsible** sidebar; new PDF tools (**Rotate /
> Delete / Extract Pages, Add Page Numbers, Sign, Edit Metadata, Searchable OCR**);
> new conversions (**PDF→Excel, Excel→PDF, PowerPoint→PDF**); new image tools
> (**Resize, Convert, Watermark**); **Light/Dark/System** theme, **detailed progress
> with ETA**, and **toasts**.
>
> **v5.3** — **Watermark PDF** can now stamp a **logo / image** (not just text) —
> choose a picture, size, opacity and angle.
>
> **v5.2** — three new PDF tools: **Organize** (rotate / delete / extract / reorder
> pages), **Protect** (AES-256 password, or unlock), and **Watermark** (diagonal
> text) — plus **drag-to-reorder** files in Merge.
>
> **v5.1** — **better OCR** (higher-resolution recognition, low-confidence noise
> filtered out, text rebuilt in proper reading order, and the engine loaded once
> for faster batches) and an **expanded Help** (new OCR, auto-update and keyboard
> shortcut sections).
>
> **v5.0** — **built-in auto-update via GitHub Releases.** The app checks for new
> versions on startup (and on demand from **Settings → Updates**), shows the
> release notes, then downloads the installer, **verifies it with SHA-256**, and
> upgrades in place — keeping your settings. No new dependency (standard-library
> `urllib`). The latest GitHub release *is* the update manifest.
>
> **v4.0** — **follows your Windows light/dark theme** by default (and remembers
> your choice), a theme-aware white logo, **borderless checkboxes**, About Us /
> Terms / Privacy in Settings, a more detailed Help, and a **fast, lazy startup**
> that fixes app/system hangs on launch.
>
> **v3.2** — **OCR for scanned PDFs** (PDF→Word / PowerPoint now recognise text
> from image-only pages), **remembers your last-used options** per tool, optional
> **bundled Ghostscript** for stronger PDF compression, and a real **Inno Setup
> installer**.
>
> **v3.1** — Word→PDF works out of the box (engine chain), **compress to a
> target file size** (e.g. 250 KB), **PDF→PowerPoint** = editable text with an
> automatic page-image fallback (no more empty slides), and a **per-file status**
> system (done / failed / pending) that skips finished files until you hit *Redo*.
> Responsive interface: collapsible sidebar, reflowing panels, light/dark, chips.

## Features

| Tool | Notes |
|------|-------|
| **Compress PDF** | Low / Medium / High, **target file size**, or custom DPI + JPEG quality |
| **Merge PDF** | Combine many PDFs into one |
| **Split PDF** | Per page, fixed page-count, or custom ranges (`1-3, 5, 8-10`) |
| **Organize PDF** | Rotate, delete, extract, or reorder pages — or the **visual organizer** (drag / rotate / delete / split thumbnails) |
| **Add Page Numbers** | Position, style (`1` · `1 / N` · `Page 1`) and start number |
| **Sign PDF** | Stamp a signature image on the first / last / every page |
| **Edit Metadata** | Every document property, custom fields, copyright (XMP), language; Privacy *Scrub* / *Remove all*; optional **AI suggestions** |
| **Protect PDF** | Add an **AES-256** password, or unlock with the current one |
| **Watermark PDF** | Text **or logo/image** stamp — size, opacity, angle, colour |
| **PDF → …** | One tool: PDF to **Word** (editable, OCR optional), **PowerPoint**, **Excel** (tables), or **Images** |
| **Office → PDF** | **Word / Excel / PowerPoint → PDF**, type auto-detected (LibreOffice → MS Office → built-in fallback) |
| **Document → Markdown** | **Word / Excel / PowerPoint / PDF → `.md`** — headings, tables, slide sections, page text |
| **Searchable PDF (OCR)** | Scanned **PDFs or images** (JPG, PNG, multi-page TIFF, WEBP, BMP, HEIC) → searchable PDF with an invisible text layer (Latin built in, **Arabic** on demand; Unicode-safe); Fast/Balanced/High quality; GPU on Windows; optional **AI clean-up** |
| **Image → PDF** | One PDF each, or combined |
| **Compress Image** | Lossless (verified), presets, **target file size**, or custom quality + resize / format change |
| **Resize / Convert / Watermark Image** | Batch resize, format conversion (incl. **HEIC**), text or logo stamps |
| **SVG → Image / Image → SVG** | Rasterise SVGs, or trace / embed images as SVG |
| **Edit File Properties** | Bulk Date Created / Modified / Owner on any files |

Supported image formats: **JPG, JPEG, PNG, WEBP, BMP, TIFF, HEIC/HEIF** (plus SVG
for the SVG tools).

### Highlights
- **Responsive UI** — collapsible sidebar (auto-collapses on narrow windows),
  panels that reflow side-by-side → stacked, usable from small to maximized.
- **Drag & drop** files *and* folders (folders scanned recursively).
- **Bulk / batch** processing with a live progress bar, status chips and per-file results.
- **Multi-threaded** — uses all CPU cores (configurable in Settings).
- **Originals preserved** — outputs go to a folder you choose, or next to the source.
- **Light & dark** themes in the brand palette, switchable from the top bar.
- **Activity log** + rotating file logs for troubleshooting.
- **Privacy first** — everything runs locally; the only data that ever leaves your PC
  is what the optional AI features send to the AI provider *you* configure (see the
  in-app Privacy Policy).

## Run from source

```powershell
# Python 3.12+ (tested on 3.12 and 3.14)
py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt -c constraints.txt
python run.py
```

`constraints.txt` pins every library to the exact versions the test suite
passed with, so a new library release can't change the app by surprise. The
build scripts and the macOS CI install with it too; it explains how to update it.

> **Tip:** if your project folder is inside OneDrive/Dropbox, create the venv
> *outside* the synced folder to avoid file-lock errors during install.

### External engines (optional — the app works without them)
- **Ghostscript** — best PDF compression. Without it, a built-in PyMuPDF
  compressor is used automatically.
- **Word → PDF engine chain** — the app picks the best available, in order:
  1. **LibreOffice** (bundled in `vendor/`, or installed/auto-detected) — highest fidelity.
  2. **Microsoft Word** via COM, when Office is installed.
  3. **Built-in converter** (python-docx + reportlab) — text, headings, basic
     styling and tables; no external program required, so Word→PDF *always* works.

The app auto-detects engines on PATH / standard install dirs, or you can set exact
paths in **Settings → External tools**. For maximum fidelity with zero setup,
drop a portable LibreOffice under `vendor/libreoffice/` (see `vendor/README.md`)
and it will be bundled into the build.

## Build a Windows installer

```powershell
powershell -ExecutionPolicy Bypass -File build\build.ps1
```

This will:
1. create a build venv (under `%LOCALAPPDATA%`),
2. install deps + PyInstaller (and the DirectML GPU build of onnxruntime),
3. generate the app and right-click-menu icons, run the smoke test,
4. build `dist\MICO360DocToolkit\` (onedir),
5. compile `dist\installer\MICO360-DocToolkit-Setup-<version>.exe` (+ `.sha256`
   and a `-Latest` copy) with [Inno Setup 6](https://jrsoftware.org/isdl.php) —
   found on PATH or in its standard per-user / per-machine install folder.

**Test the compiled app** (not just the source) with its built-in self-test. It
imports every bundled library, runs every major tool on generated samples
(including OCR), and builds the whole UI offscreen. It never touches your
settings or downloads anything:

```powershell
dist\MICO360DocToolkit\MICO360DocToolkit.exe --selftest selftest.json
# exit code 0 = all passed; selftest.txt has a readable summary
```

The tested installer for the current version is also kept in the project's
`Installer\` folder (older ones under `Installer\previous\`; the folder is not
committed — releases are published on GitHub).

LibreOffice is downloaded on first use rather than bundled (set
`MICO360_BUNDLE_LIBREOFFICE=1` for a full offline build); drop Ghostscript into
`vendor/` to bundle it.

## Releasing & auto-update (GitHub manifest)

The app's auto-updater reads the repository's **latest GitHub Release** as its
manifest — the tag is the version (`vX.Y.Z`), the body is the release notes, and
the attached `Setup .exe` (+ a `.sha256` sidecar) is what gets installed.

1. Set your repo once in `mico360/updater.py`:
   ```python
   GITHUB_OWNER = "MICO360"
   GITHUB_REPO  = "MICO360-Doc-Toolkit"
   ```
2. Bump `__version__` in `mico360/__init__.py` and `AppVersion` in
   `build/installer.iss`, then cut a release:
   ```powershell
   powershell -ExecutionPolicy Bypass -File build\release.ps1
   ```
   This builds the installer, writes `<installer>.sha256`, and — if the GitHub
   CLI (`gh`) is authenticated — runs `gh release create vX.Y.Z` uploading both
   files. Without `gh`, it prints the exact manual steps.

On launch (and from **Settings → Updates**) the app calls the GitHub API, and if
a newer release exists it shows the notes, downloads the installer, verifies the
SHA-256, then runs it silently (`/SILENT /CLOSEAPPLICATIONS /RESTARTAPPLICATIONS`)
to upgrade in place and relaunch. Auto-check can be turned off in Settings.

## Project layout

```
mico360/
├── app.py              # bootstrap (QApplication)
├── config.py           # persistent settings (QSettings)
├── theme.py            # v2 design tokens + light/dark stylesheets
├── paths.py            # resource/user paths (source & frozen)
├── logging_setup.py    # rotating file log + Qt log bridge
├── core/
│   ├── tools.py        # declarative registry of every tool + its options
│   ├── processors.py   # the actual compress/convert/merge/split/OCR logic
│   ├── pdf_open.py     # opens input PDFs, repairing images MuPDF would refuse
│   ├── engine.py       # QThreadPool batch controller (multi-threaded)
│   ├── isolate.py      # works on big files (from 48 MB) in a helper process
│   ├── preview.py      # pictures for the queue's preview pane
│   ├── engines.py      # on-demand LibreOffice download
│   ├── ocr_models.py   # on-demand OCR language packs (pinned + verified)
│   ├── ai.py, ai_metadata.py, ocr_ai.py   # optional AI client + features
│   ├── crash.py        # local crash reports (redacted before sharing)
│   ├── deps.py         # Ghostscript / LibreOffice discovery
│   └── util.py         # output-path, disk/memory guards & subprocess helpers
├── shell_integration.py, single_instance.py, updater.py
└── ui/
    ├── main_window.py  # responsive shell: top bar + collapsible sidebar + pages
    ├── sidebar.py      # collapsible brand sidebar with grouped navigation
    ├── tool_page.py    # responsive tool page: drop zone, options, run, progress
    ├── options_widget.py, widgets.py, file_collector.py
    ├── settings_page.py, help_page.py, log_page.py
build/                  # make_icon.py, mico360.spec, installer.iss, build.ps1
tests/                  # smoke, ui_construct, compression_levels, full_coverage,
                        # functional_ui, responsive
└── huge/               # worst cases: files of 500 MB and more (run by hand)
```

## Testing

Run the whole suite (or named suites) with the runner. Each suite gets a timeout and
a **throw-away settings file**, so tests never touch your real
`%APPDATA%\MICO360\DocToolkit.ini`:

```powershell
python tests\run_suite.py                         # every tests\*_test.py
python tests\run_suite.py smoke bugfix_2026_09    # just these
python tests\run_suite.py --jobs 4                # four suites side by side
```

**Before a release, also run the worst cases:** every tool on files of 500 MB and more
(scans, one giant picture, 13,000 pages, 600,000 objects, a 535 MB attachment, Office
files, SVG…), each with 6 GB of memory at most. A job fails if the app crashes, the window
is held up for more than 2 s, Cancel takes more than 2 s, the source file changes or
anything is left behind. It needs Windows, 10 GB of disk space and about 20 minutes:

```powershell
pip install psutil
python tests\huge\run_huge.py                     # all 100 jobs
python tests\huge\run_huge.py scan-* text-to-md   # just these
```

The built app's own `--selftest` (see above) then proves that its helper process starts,
which only the built app can show.

Individual suites can still be run directly:

```powershell
$env:QT_QPA_PLATFORM = "offscreen"
python tests\smoke_test.py               # all processors on generated samples (happy path)
python tests\full_coverage_test.py       # every tool + edge cases + helpers
python tests\ui_construct.py             # builds the full UI + sidebar collapse/nav
python tests\compression_levels_test.py  # asserts Low/Medium/High actually differ
python tests\functional_ui_test.py       # drives real ToolPages end-to-end (per-file + aggregate)
python tests\responsive_test.py          # sidebar thresholds, theme sync, panel reflow
python tests\v3_features_test.py         # Word→PDF chain, target-size, editable PPTX + image fallback
python tests\v32_features_test.py        # remember-options + OCR for scanned PDFs
python tests\status_test.py              # per-file done/skip/redo status behaviour
python tests\qa_fixes_test.py            # atomic naming, error wrapping, aggregate output
python tests\progress_test.py            # real intra-file 0->100 progress (not a jump)
python tests\v4_features_test.py         # system-theme default, lazy startup, legal docs, logo
python tests\updater_test.py             # version compare, release parsing, download + SHA-256 verify
python tests\v51_features_test.py        # OCR engine caching, confidence filter, row reconstruction, Help
python tests\update_ui_test.py           # update check/dialog runs on the GUI thread (no crash)
python tests\v52_features_test.py        # Organize/Protect/Watermark PDF, page-spec parser, merge reorder
python tests\v54_features_test.py        # Rotate/Delete/Extract, page numbers, sign, metadata, OCR, Office, image tools
python tests\all_tools_test.py           # EVERY tool driven end-to-end through the real UI + engine
python tests\v54_behavior_test.py        # multi-file, save-next-to-source, file-option persistence, drop routing
python tests\v54_round4_test.py          # protect/unlock UI, cancellation, no-results search, fav integration
python tests\v54_ui_test.py              # Dashboard, drop routing, favourites, theme mode, toast
python tests\v54_functional_test.py      # new tools driven end-to-end through real UI widgets + engine
python tests\v54_edge_test.py            # error handling, corrupt input, real PDF->Excel table extraction
python tests\sidebar_test.py             # tool search + collapsible categories
python tests\v55_features_test.py        # consolidated Organize, Protect confirm/show-hide, Watermark position, posgrid/password kinds
python tests\v56_features_test.py        # bulk Word -> Markdown: headings, bold/italic, lists, tables + end-to-end UI run
python tests\ocr_quality_test.py         # OCR paragraph reflow + de-hyphenation, DPI quality option, end-to-end searchable PDF
python tests\consolidated_convert_test.py # PDF→… routing, Office→PDF auto-detect, Document→Markdown (Word/Excel/PPT/PDF)
python tests\responsive_dpi_test.py      # high-DPI PassThrough, multi-resolution window fitting, no-clip layout, multi-monitor
python tests\single_instance_test.py     # single-instance detection + activation messaging + reclaim
python tests\ui_polish_test.py           # empty-state file list, no-truncation tooltips, output-path tail
python tests\download_resume_test.py     # resumable update download via HTTP Range + SHA-256 verify
python tests\cross_platform_test.py      # per-OS installer pick (.dmg/.exe) + Finder/Explorer/xdg-open commands
python tests\feature_audit_test.py       # every tool + every option, validating OUTPUT correctness (not just "it ran")
python tests\bugfix_2026_09_test.py      # regressions for every fix in build\BUG_REPORT_2026-09-26.md
```

## Compatibility
Windows 10 / 11, 64-bit, and macOS on Apple Silicon (M1 or later). Python 3.12+
to run from source. The Explorer menu, GPU OCR and DPAPI key encryption are
Windows-only.

## Licensing
App © MICO360. Bundles/depends on Ghostscript (AGPL) and LibreOffice (MPL-2.0);
review their terms before commercial redistribution.
