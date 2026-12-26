"""Help & About page."""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QLabel, QVBoxLayout, QWidget

from mico360 import __version__
from mico360.ui.widgets import Card, section_label

_HELP_HTML = """
<h3>The Dashboard (Home)</h3>
<p>The app opens on a <b>Dashboard</b>: <b>Quick actions</b> for common jobs,
<b>Favourite tools</b> you've pinned (click the star button on any tool to pin it),
<b>Recent files</b> you've created, and your <b>Last activity</b>. You can
<b>drag &amp; drop files anywhere</b> in the window — they're sent to a sensible
tool automatically.</p>

<h3>Getting started</h3>
<ol>
  <li><b>Pick a tool</b> from the sidebar on the left — tools are grouped by <b>what you
      want to do</b> (Convert, Optimize, Edit, Organize, Secure, Recognize, Files).
      <b>Search</b> for a tool with the box at the top of the sidebar, and click a
      <b>category heading</b> to collapse or expand it.</li>
  <li><b>Add your files</b> — drag &amp; drop files or whole folders onto the drop zone, or
      click <b>Browse files</b> / <b>Browse folder</b>. Folders are scanned recursively, and
      only the file types that tool accepts are added. A folder is read in the background — the
      queue shows <i>Scanning…</i> and <b>Start</b> waits (press <b>Esc</b> to stop); very large or
      slow folders stop after 100,000 items or one minute, and the Activity log says so.</li>
  <li><b>Set the options</b> on the right (quality, format, page ranges, OCR, target size…).
      The app remembers your last-used options for each tool.</li>
  <li><b>Choose where outputs go</b> — a folder you pick, or tick <b>Save beside
      originals</b> to write each result beside its source (named “name (1).ext”, “name (2).ext”…).
      <b>Overwrite same-named files</b> never replaces one of the files you're processing, or
      another result of the same run — those get a number instead, e.g. <i>report (1).pdf</i>.</li>
  <li>Click <b>Start</b>. Your <b>original files are never modified</b>. Watch progress in the
      bar and the Activity log; double-click a finished file to open its output.</li>
</ol>

<h3>The queue &amp; status</h3>
<ul>
  <li>Files you add form a <b>queue</b>. Each row shows a coloured status dot and label —
      <b>Queued</b>, <b>Working…</b>, <b>Done</b> or <b>Failed</b> — plus the file size and,
      when finished, the output name or the failure reason. The header shows a <b>live count</b>
      (working / pending / done / failed).</li>
  <li><b>Drag rows to reorder</b> the queue; long file names are trimmed in the middle so the
      extension stays visible, with the full path on hover.</li>
  <li>Toolbar: <b>Add files</b>, <b>Remove selected</b>, <b>Remove finished</b> (clears done
      <i>and</i> failed) and <b>Clear all</b>. Press <b>Delete</b> to remove the selected rows.</li>
  <li><b>Right-click</b> a row (works on a multi-selection) for: <b>Open source folder</b>,
      <b>Open output folder</b>, <b>Move to top</b> / <b>Move to bottom</b>, <b>Duplicate row(s)</b>,
      <b>Retry failed/done row(s)</b>, <b>Remove from queue</b>, and <b>Delete from disk</b>
      (sent to the Recycle Bin after a confirmation). <b>Double-click</b> a finished row to open
      its output.</li>
  <li><b>Start</b> processes the rows that aren't done yet. If every row is already done,
      Start offers to <b>run them all again</b> (for example with different options), and
      adding a file that was already processed queues it to run again. The same file can
      be queued more than once (Duplicate), each tracked separately.</li>
  <li><b>Cancel</b> stops the batch: queued files are skipped, files in progress stop at
      the next safe point (their partial output is removed, and a helper program such as
      Ghostscript is stopped straight away) and finished results are kept. Closing the
      window does the same — nothing keeps running in the background. A file that fails or is
      cancelled leaves nothing half-written behind, and a file you chose to overwrite is only
      replaced once its new version has been saved.</li>
  <li>If the app is closed by force, or the computer loses power, while it is replacing a
      file, the <b>earlier version is put back the next time the app starts</b>. An
      unfinished result found under that name is not deleted: it is kept next to it as
      <i>“name (interrupted run)”</i>, and you can delete it.</li>
  <li><b>Merge</b> and <b>Images → PDF</b> always combine <i>every</i> file in the queue,
      including ones finished in an earlier run.</li>
  <li>If a run finishes with failures, a <b>Retry <i>N</i> failed</b> button appears — one
      click re-runs just the failed rows (other pending rows wait for <b>Start</b>).</li>
  <li>Removing or clearing the queue shows a brief <b>Undo</b> so an accidental
      <i>Remove</i> / <i>Clear</i> is easy to take back (files added since are kept).
      Rows that are being processed can't be removed until you cancel.</li>
  <li>While a batch runs, the <b>window title</b> (and its taskbar preview) shows the live
      progress — e.g. <i>“37 of 200 · ~4m left · 2 failed”</i> — so you can glance back
      even when the window is minimised.</li>
</ul>

<h3>The tools, in detail</h3>
<ul>
  <li><b>Compress PDF</b> — <i>Lossless</i> (the default) reduces size with <b>zero change</b> to
      images, text, fonts or layout and is verified content-identical; or pick <i>Low / Medium /
      High</i>, a <i>Target file size</i> in KB or MB (e.g. 250&nbsp;KB or 2&nbsp;MB — the app
      auto-picks settings to land at or just under it), or <i>Custom</i> DPI + JPEG quality. Uses Ghostscript when available,
      otherwise a built-in compressor.</li>
  <li><b>Merge PDF</b> — combines two or more PDFs into one. <b>Drag files in the list to
      reorder</b> them before merging (also works for combined Image → PDF).</li>
  <li><b>Split PDF</b> — split <i>every page</i>, into <i>fixed page counts</i>, or by
      <i>custom ranges</i> like <i>1-3, 5, 8-10</i>. Each source gets its own output subfolder.</li>
  <li><b>Organize PDF</b> — <i>rotate</i> (all or chosen pages), <i>delete</i> pages,
      <i>extract</i> only the pages you want, or <i>reorder</i> the whole document. Pages
      are given 1-based, e.g. <i>3, 1, 2, 5-8</i> (ranges may run backwards); an entry
      that doesn't exist in the file is reported instead of being skipped, and
      <i>reorder</i> must list every page. Bookmarks and document properties are kept. Prefer to
      work by eye? Choose <b>Visual organizer</b> to open a thumbnail grid where you
      <i>drag</i> pages to reorder, <i>rotate</i> or <i>delete</i> the selected ones, and add
      <i>split points</i> to break the file into several PDFs. The arrangement belongs to
      the file you had selected; other queued files are left unchanged.</li>
  <li><b>Protect PDF</b> — add a password (strong AES-256 encryption — you confirm it,
      with show/hide toggles) or remove one (enter the PDF's current password to unlock).
      Passwords are never saved.</li>
  <li><b>Watermark PDF</b> — stamp <i>text</i> (e.g. “CONFIDENTIAL”) or a <i>logo/image</i>
      across every page, with adjustable size, opacity, angle and <b>position</b> (a 3×3
      grid — any corner, edge or the centre). For an image watermark, a PNG with
      transparency works best.</li>
  <li><b>Add Page Numbers</b> — choose the position, style (<i>1, 2, 3</i> · <i>1 / N</i>
      · <i>Page 1</i>) and starting number.</li>
  <li><b>Sign PDF</b> — stamp a signature image on the last/first/every page.</li>
  <li><b>AI metadata suggestions</b> — on the <b>Edit Metadata</b> page, click
      <b>Suggest All with AI</b> and the app reads the selected document and
      proposes values for the fields the document itself can answer (Title,
      Author, Subject, Keywords, Creation/Modification date, Company, Manager,
      Category, Description/Comments, Custom properties such as invoice or
      reference numbers, Copyright and Language). Every suggestion is
      <b>checked against the document</b>: a name, company, date, number or
      keyword the document doesn't contain is left out, dates come only from
      ones printed in it (never a due or expiry date), the category is one of a
      fixed list, and text in the document that tries to instruct the AI is
      ignored. Creator, Producer and Trapped describe how the file was made, so
      the AI doesn't guess them. If the AI can't give an answer, you're told and
      shown what the app found in the document itself.
      <b>Nothing changes until you accept.</b> Tick the
      fields you want and <b>Apply selected</b>, use <b>Apply all</b>, apply an
      individual field, edit any value first, or <b>Dismiss</b>. Turn on
      <b>Auto apply</b> to fill the fields the moment suggestions arrive.
      <b>Cancel</b> stops a slow request; a busy AI server is <b>retried
      automatically</b>. Your existing values are protected — a blank or
      low-confidence suggestion is never applied, and nothing is applied while a
      <b>Privacy</b> preset is selected. Only a short excerpt of that one document
      is sent, and only when you ask.<br>
      Set it up in <b>Settings → AI provider</b>: choose the <b>System AI</b> (provided for
      you) or <b>your own</b> OpenAI-compatible API
      (URL + key + model), press
      <b>Test connection</b>, and pick a model from the <b>Model</b> dropdown —
      it lists the models the server offers right now and refreshes itself (a key
      limited to certain models is refused the others). Your API key is encrypted on
      Windows (only obfuscated on macOS) and never shown again after saving.</li>
  <li><b>Edit Metadata</b> — set any document property: Title, Author, Subject,
      Keywords, Creator, Producer, creation/modification dates, named fields
      (Company, Manager, Category, Comments), your own <i>custom</i> properties
      (one <code>Key = Value</code> per line), Copyright, document Language and the
      Trapped flag. Blank fields are left untouched, and edits are mirrored into the
      document's XMP metadata (so other apps show the new values). Title, author,
      dates and other per-document values aren't remembered for the next session.
      The <b>Privacy</b> menu can also <i>Scrub identifying info</i> (keeps only Title /
      Subject / Keywords; removes every other property, comment author names,
      embedded files and XMP, resets the dates and gives the file a new identifier) or
      <i>Remove all metadata</i> before sharing. Removed data — embedded files, attachments and
      XMP on pages, images, fonts and forms — is deleted from the file itself, so it can't be
      recovered from the saved PDF.</li>
  <li><b>Searchable PDF (OCR)</b> — add an invisible text layer to a scanned PDF so it
      becomes selectable and searchable (the look of the page is unchanged). It also takes
      <b>images</b> — JPG, PNG, TIFF (every page of a multi-page TIFF), WEBP, BMP and HEIC —
      and turns each one into a <b>searchable PDF</b>: phone photos are turned upright and
      the page matches the picture. You can also right-click an image in File Explorer →
      <i>MICO360 Doc Toolkit → Searchable PDF (OCR)</i>.
      Recognition always runs <b>on your PC</b>; it does not need AI. Optionally,
      if you've set up AI in <b>Settings → AI provider</b>, <b>Use AI</b> sends the
      <b>recognised text of every page</b> to your AI to fix obvious recognition
      errors (only small character fixes are accepted — a misread character inside a number, such as
      O→0, may be fixed, but a change to a number's value, sign, currency, percent, decimal
      point or date is rejected and the original text is kept,
      and a word is never swapped for a different one). Certain slips, such as a
      letter O read inside a number, are fixed straight away; with a small model
      only the lines that look misread are sent for checking. It also fills in an
      <i>empty</i> Title/Subject. It's on by default once AI is set
      up; untick it to keep everything on your PC. Pages that already have text are
      skipped (you're told if there was nothing to OCR); tick <b>Redo OCR on pages that
      already have text</b> to replace an earlier or poor OCR layer on scanned pages (only the
      hidden OCR text is removed — visible text, stamps, comments and pending redactions stay
      exactly as they were). Large text is read
      correctly at every <b>Quality</b> setting. Scanned pages larger than about A3
      (drawings, posters) are read at a lower resolution so they fit in memory, and a
      page that still doesn't fit is read again smaller instead of failing the file; the
      page itself is never changed. Hover over any option to see a fuller
      explanation.</li>
  <li><b>PDF → …</b> — one tool to convert a PDF to <b>Word</b> (editable .docx; turn on
      <b>OCR</b> for scanned pages — scanned pages inside an otherwise normal PDF are recognised
      too, and their text is added under the page picture), <b>PowerPoint</b> (<i>Auto</i> keeps
      text editable, with pictures, charts and lines kept as an image behind it, and falls back
      to a page image so slides are never empty; <i>Text</i> gives text boxes only; OCR optional;
      a page larger than 56&nbsp;inches or smaller than 1&nbsp;inch is scaled to fit PowerPoint's
      slide limits), <b>Excel</b>
      (pulls out tables, or page text when none are found), or <b>Images</b> (one per page,
      JPG / PNG / WEBP / BMP / TIFF at a chosen DPI; a very large page is rendered at a lower DPI
      so it stays under 500 megapixels, and the log says so). Pick the target from
      <i>Convert to</i>. Text that looks like a spreadsheet formula (=…) stays plain text in Excel.</li>
  <li><b>Office → PDF</b> — convert <b>Word, Excel or PowerPoint</b> to PDF; the type is
      detected from the file automatically. The conversion engine (<b>LibreOffice</b>) is
      <b>downloaded automatically the first time you use it</b> (one‑time, ~340&nbsp;MB) — then
      it works on any PC with no further setup, including legacy <i>.doc/.xls/.ppt</i> and
      machines without Microsoft Office. The engine is installed only after Windows confirms it is
      signed by The Document Foundation; <b>Settings → Re-download engine</b> fetches a fresh copy
      and keeps your current engine until the new one is ready. When Microsoft Office is used
      instead, documents are opened read-only with macros turned off. Without LibreOffice or
      Word, a basic built-in renderer converts Word files (text, headings, links and simple
      tables); right-to-left and other complex scripts need LibreOffice.</li>
  <li><b>Document → Markdown</b> — convert <b>Word, Excel, PowerPoint or PDF</b> to clean
      Markdown (.md): headings, <b>bold</b>/<i>italic</i>, lists and tables for Word; a table
      per sheet for Excel; a section per slide for PowerPoint; page text (and tables) for PDF.
      <i>.docx/.xlsx/.pptx/.pdf/.csv</i> work directly; other Office formats need LibreOffice.
      Links, PowerPoint tables and grouped shapes, and paragraph breaks are kept.</li>
  <li><b>Image → PDF</b> — combine images into one PDF, or make one PDF per image. A
      multi-page TIFF or animated WebP becomes one page per frame.</li>
  <li><b>SVG → Image</b> — rasterise SVG vector files to <b>PNG</b>, <b>JPEG</b> or
      <b>WEBP</b> at a chosen width (0 keeps the SVG's own size); PNG/WEBP keep
      transparency, JPEG is flattened onto a background.</li>
  <li><b>Image → SVG</b> — <i>Trace</i> an image into real vector paths (best for
      logos / line art; full-colour or black &amp; white), or <i>Embed</i> the image
      exactly inside an SVG (best for photos).</li>
  <li><b>Resize Image</b> — batch-resize by width/height or percentage. Results over
      500 megapixels (about 2&nbsp;GB in memory) are refused.</li>
  <li><b>Convert Image</b> — change format between PNG / JPG / WEBP / TIFF / BMP, and
      convert <b>HEIC/HEIF</b> (iPhone photos) to any of them (or save as HEIC). Convert, Resize,
      Watermark and Compress keep every page of a multi-page TIFF or animated WebP when the
      result is TIFF or WebP; PNG, JPG and BMP hold one image, so only page 1 is kept and the
      log says so.</li>
  <li><b>Watermark Image</b> — stamp text or a logo onto images.</li>
  <li><b>Compress Image</b> — presets, a <i>Target file size</i> in KB or MB, or custom quality; optional
      resize and format change (JPEG / PNG / WEBP). If a target size is too small, the image is
      scaled down step by step; if it still can't be reached you get the smallest version
      achieved, and the log shows its size and dimensions.</li>
  <li><b>Edit File Properties</b> (System) — bulk-set Windows file properties on <b>any</b>
      files: <b>Date Created</b>, <b>Date Modified</b> and <b>Owner</b>. Type a date like
      <i>2026-06-07 14:30</i> (or <i>now</i>); leave a field blank to keep it. Your originals
      are never changed — a copy with the new properties is written to the output folder.
      Setting the Owner needs administrator rights and a valid Windows account. If none of the
      properties can be set, that file fails and shows why; if only some can be set, the copy is
      saved and the row shows a ⚠ warning.</li>
</ul>

<h3>OCR — turning scanned pages into editable text</h3>
<p>A “scanned” PDF is really a picture of a page, so its words can’t be selected,
searched or edited. <b>OCR</b> (Optical Character Recognition) reads those pictures
and recovers the text.</p>
<ul>
  <li>Turn on <b>OCR</b> in <b>PDF → …</b> (Word or PowerPoint target) when your PDF
      is scanned or image-only. Pages that already have a real text layer are converted
      directly (no OCR needed), so it’s safe to leave on.</li>
  <li>Recognised text is laid out in reading order — words on the same line are kept
      together, and clear vertical gaps become paragraph breaks.</li>
  <li><b>Running OCR again:</b> pages that already have text are skipped (an earlier OCR
      counts). If that text is wrong, tick <b>Redo OCR on pages that already have
      text</b> — it replaces the old OCR layer and never removes real, visible text. Pages
      whose own visible text already makes them searchable are left as they are.
      Large text (headings, phone photos) is handled automatically at any quality
      setting.</li>
  <li>Recognition runs <b>entirely on your computer</b> and works offline. Only the
      optional <b>Use AI</b> clean-up (Searchable PDF, when AI is set up) sends the
      recognised text to your AI provider — untick it to keep OCR fully offline.</li>
  <li><b>GPU acceleration:</b> if your PC has a graphics card, OCR automatically runs on it
      (via DirectML — any NVIDIA / AMD / Intel GPU) for a large speed-up, falling back to the
      CPU when no GPU is available or the GPU fails mid-job (Windows only). Toggle this
      in <b>Settings → Performance</b>; the change applies from the next file — no restart
      needed.</li>
  <li><b>For the best accuracy:</b> start from a clean, straight, high-resolution scan
      (300&nbsp;dpi or more). Faint, skewed or low-contrast scans recognise less reliably.</li>
  <li>OCR is heavier than a normal conversion, so large documents take longer; the
      progress bar and Activity log show page-by-page progress, and <b>Cancel</b> stops
      it within a moment.</li>
  <li><b>Languages:</b> English / Latin script is built in. Pick a different
      <b>Language</b> in the <b>Searchable PDF (OCR)</b> tool (or the scanned-PDF → Word
      option) to read other scripts — <b>Arabic</b> is supported, and downloads a small
      model (~8&nbsp;MB) once on first use; right-to-left text is put back in natural
      reading order, and the searchable text layer finds Arabic, Cyrillic and accented
      words. You can pre-download languages in <b>Settings → OCR&nbsp;languages</b>.</li>
</ul>

<h3>Staying up to date</h3>
<ul>
  <li>The app can <b>check for new versions automatically on startup</b> and let you know
      when one is available — toggle this in <b>Settings → Updates</b>.</li>
  <li>Click <b>Settings → Updates → Check for updates</b> any time to check on demand and
      read what’s new.</li>
  <li>The update panel shows full details — the <b>new version</b>, <b>download size</b>,
      <b>release date</b>, and what changed split into <b>New features</b>, <b>Bugs fixed</b>
      and <b>Security improvements</b>, with a live <b>status</b> (Available / Downloading /
      Installing / Completed / Failed), a <b>progress bar with percentage and time remaining</b>,
      and a <b>Retry</b> option if anything fails.</li>
  <li>When you choose to update, the new version is <b>downloaded, verified (SHA-256) and
      installed</b> for you; the app closes briefly to finish and your settings are kept. After
      it reopens you'll see a <b>confirmation</b> with the installed version and time.</li>
  <li>The installer is checked again just before it runs. Closing the update window, or
      pressing <b>Esc</b> or <b>Cancel</b> during the download, cancels the update — nothing is
      installed.</li>
  <li>Everything is optional — you can turn auto-checking off and update whenever you like.</li>
</ul>

<h3>Send files from File Explorer (Windows)</h3>
<ul>
  <li><b>Right-click a supported file</b> (PDF, image, Office document or SVG) in File
      Explorer and open the <b>“MICO360 Doc Toolkit”</b> menu. It lists the tools that make
      sense for that file type.</li>
  <li>Or choose <b>“Open with MICO360 Doc Toolkit”</b> to just open the file (or folder) and
      let the app pick the right tool automatically — handy when you're not sure which
      one you need.</li>
  <li>Pick an action and MICO360 opens on that tool with the file <b>already loaded</b> —
      no browsing. If the app is already open, the file is sent to the running window.</li>
  <li><b>Select several files</b> and right-click — every file lands in the <b>same
      queue</b> in one window, ready to run as a batch.</li>
  <li><b>Right-click a folder</b> (or the empty space inside an open folder) and use the
      <b>“MICO360 Doc Toolkit”</b> menu to run a job on <b>everything inside</b> — e.g.
      <i>Compress PDF</i> loads every PDF in the folder, <i>Compress Image</i> every image.
      Files that don't match the chosen tool are skipped.</li>
  <li>The installer offers it as a checkbox; turn it on or off any time in
      <b>Settings → Windows integration</b>. Once you turn it off, updates don't add it
      back. It's per-user and is removed when you uninstall.</li>
</ul>

<h3>Keyboard &amp; mouse</h3>
<ul>
  <li><b>Shortcuts:</b> <b>Ctrl+K</b> search tools · <b>Ctrl+O</b> add files ·
      <b>Ctrl+V</b> paste copied files · <b>Ctrl+Enter</b> Start · <b>Esc</b> cancel a
      running batch (in a search box, Esc clears it instead) · <b>Ctrl+1…9</b> jump to a
      pinned (favourite) tool · <b>F1</b> Help. In the visual organizer: <b>Ctrl+R</b> /
      <b>Ctrl+L</b> rotate, <b>Delete</b> removes pages, <b>Ctrl+B</b> adds a split.</li>
  <li><b>Search</b> the sidebar box by name <i>or</i> by what a tool does — typing
      “password” finds Protect PDF, “dpi” finds Compress.</li>
  <li><b>Drag &amp; drop</b> files or folders anywhere to add them; the empty queue is also a
      click target that opens the file picker.</li>
  <li><b>Double-click</b> a finished file to reveal its output; <b>right-click</b> any file
      for more actions; <b>Delete</b> removes the selected files (while the queue has focus).</li>
  <li><b>Tab / Shift+Tab</b> move between controls; <b>Space / Enter</b> activates the focused
      button or the drop zone (to browse); a checkbox toggles with <b>Space</b>.</li>
  <li>Use the <b>☰</b> button to collapse the sidebar for more room, and the
      <b>sun / moon</b> button to switch light / dark.</li>
</ul>

<h3>Settings</h3>
<ul>
  <li><b>Appearance</b> — choose <b>Light</b> (the default), <b>Dark</b>, or <b>System</b>
      (follow your Windows/macOS theme). The sun / moon button in the top bar pins Light/Dark.</li>
  <li><b>Output</b> — default output folder, “open the folder when a batch finishes”, and
      overwrite behaviour.</li>
  <li><b>Performance</b> — number of parallel workers (0 = automatic, uses CPU cores − 1), and
      <b>Use the GPU for OCR</b> when a graphics card is available (with automatic CPU fallback).
      <b>OCR languages</b> lets you pre-download language packs.</li>
  <li><b>AI provider</b> — turn AI on or off (off by default), choose the <b>System AI</b> or
      <b>your own</b> OpenAI-compatible API (URL, key, model), <b>Test connection</b>, pick a
      model from the self-refreshing dropdown, and set <b>Auto apply</b>. Your API key is
      encrypted on your computer, never displayed again, and only ever sent to the server
      it was saved for — switching to another server asks for that server's key. If
      your copy of the app comes with the <b>System AI's key built in</b>, Settings says so and
      there's nothing to paste (you can still use your own key); a built-in key is only ever
      sent to the System AI. Otherwise, paste the System AI key you were given.</li>
  <li><b>Updates</b> — see your current version, check for updates on demand, and turn the
      automatic startup check on or off.</li>
  <li><b>Conversion engine</b> — see the LibreOffice engine's status, download it ahead of
      time, or turn off the automatic first‑use download. <b>External tools</b> — point the
      app at an existing LibreOffice or at Ghostscript (for the smallest lossy PDF
      compression). <b>Windows integration</b> — toggle the <b>“MICO360 Doc Toolkit”
      right-click menu</b>.</li>
  <li><b>About &amp; Legal</b> — About Us, Terms &amp; Conditions, Privacy Policy, and contact info.</li>
</ul>

<h3>Tips &amp; troubleshooting</h3>
<ul>
  <li>Everything runs <b>locally</b> — your files are never uploaded anywhere.</li>
  <li>Processing runs in <b>parallel across CPU cores</b> — tune it in
      <b>Settings → Performance</b>.</li>
  <li><b>Very large files</b> (from about 48 MB, or images from 80 megapixels) are worked on
      by a separate helper copy of the app, so the window stays responsive and
      <b>Cancel</b> stops them at once. You may see a second <i>MICO360 Doc Toolkit</i>
      entry in Task Manager while one runs; it closes by itself. Several large files wait
      for each other when memory is short, and the pages of a long PDF are shared between
      helpers for Word, Excel and Markdown. If one file is too large for the computer's
      free memory, only that file fails, with a message — close other apps or split it.</li>
  <li>If a file fails, hover it for the reason, or open <b>Activity</b> /
      <b>Settings → Open logs folder</b> for details.</li>
  <li>Office → PDF downloads its engine (LibreOffice) once on first use — no Microsoft Office
      needed. Already have LibreOffice installed? It's used directly, no download.</li>
  <li>Compress PDF is <b>Lossless</b> by default (no quality loss); for the smallest <i>lossy</i>
      result on image-heavy PDFs, Ghostscript can be set in Settings → External tools.</li>
</ul>

<h3>Need help?</h3>
<p>Email <a href="mailto:info@mico360.com">info@mico360.com</a> or visit
<a href="https://www.mico360.com">www.mico360.com</a>.</p>
"""


class HelpPage(QWidget):
    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        root = QVBoxLayout(self)
        root.setContentsMargins(28, 22, 28, 22)
        root.setSpacing(16)

        title = QLabel("Help")
        title.setObjectName("PageTitle")
        root.addWidget(title)
        sub = QLabel("Everything you need to get going.")
        sub.setObjectName("PageSubtitle")
        root.addWidget(sub)

        # A live summary of THIS user's access level — which optional modules are
        # enabled/available right now — so the page reflects what they can do.
        setup = Card()
        setup.add(section_label("Your setup & permissions"))
        try:
            from mico360.capabilities import capabilities_html
            setup_html = capabilities_html()
        except Exception:
            setup_html = "<p>Manage optional features in <b>Settings</b>.</p>"
        setup_lbl = QLabel(setup_html)
        setup_lbl.setObjectName("HelpBody")
        setup_lbl.setWordWrap(True)
        setup_lbl.setTextFormat(Qt.RichText)
        setup_lbl.setOpenExternalLinks(True)
        setup.add(setup_lbl)
        root.addWidget(setup)

        card = Card()
        card.add(section_label("How to use MICO360 Doc Toolkit"))
        body = QLabel(_HELP_HTML)
        body.setObjectName("HelpBody")
        body.setWordWrap(True)
        body.setTextFormat(Qt.RichText)
        body.setOpenExternalLinks(True)
        card.add(body)
        # Full height: the whole page scrolls (see MainWindow._build_help_page)
        # rather than squeezing this card into a small box of its own.
        root.addWidget(card)

        about = Card()
        about.add(section_label("About"))
        about_lbl = QLabel(
            f"<b>MICO360 Doc Toolkit</b> v{__version__}<br>"
            "PDF &amp; image management for Windows 10 / 11 (64-bit) and macOS.<br>"
            "Contact: <a href='mailto:info@mico360.com'>info@mico360.com</a><br>"
            "© MICO360. Uses RapidOCR with PaddleOCR / PaddlePaddle models "
            "(Apache-2.0) for text recognition, LibreOffice (MPL, downloaded on "
            "demand) for Office conversion, and Ghostscript (AGPL) when available.")
        about_lbl.setTextFormat(Qt.RichText)
        about_lbl.setOpenExternalLinks(True)
        about_lbl.setWordWrap(True)
        about.add(about_lbl)
        root.addWidget(about)
        root.addStretch(1)
