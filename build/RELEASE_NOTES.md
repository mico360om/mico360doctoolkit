## MICO360 Doc Toolkit v7.7.0

**A big reliability release: your files, colours and pages are kept exactly as they should be.**

**Bugs fixed**
- Organize, Split and Merge PDF now keep a document's attachments, XMP metadata and page labels (e.g. i, ii, A-1) — page labels follow their pages when you reorder.
- Redo OCR now removes only the hidden OCR text: visible text, stamps, comments and pending redactions are never touched, and pages that are already searchable stay as they are.
- The privacy scrub in Edit Metadata now deletes removed attachments and XMP from the file itself, so they can't be recovered.
- With "Overwrite same-named files" on, an output can no longer replace one of the files you are processing, or another result of the same run.
- A file that fails or is cancelled no longer leaves a half-written output behind, and a file you chose to overwrite is only replaced once its new version is saved.
- Image tools keep the photo's colour profile, so Adobe RGB and other wide-colour images no longer look washed out after Convert, Resize or Watermark; CMYK photos are colour-converted correctly.
- Lossless compression keeps each frame's timing in animated WebP images.
- Multi-page TIFF and animated WebP images keep all their pages in Image → PDF, Convert, Resize, Watermark and Compress (or tell you when a format can hold only one).
- Target-size compression always gives you the smallest result it reached, and very thin images no longer fail.
- PDF → Word reads scanned pages inside an otherwise normal PDF; PDF → PowerPoint keeps pictures and drawings, and handles very large or very small pages.
- PDF → Excel keeps text that starts with "=" as text instead of turning it into a formula.
- Document → Markdown keeps links, paragraph breaks, PowerPoint tables and grouped shapes, and no longer downloads LibreOffice for a normal Word file.
- The built-in Word → PDF fallback shows Chinese, Cyrillic and other non-Latin text instead of empty boxes.
- Page numbers are placed correctly on rotated pages; PDF dates carry the right daylight-saving offset.
- Cancel stops every split mode and every engine download, and cancelling one tool no longer stops another tool's run.
- The app no longer freezes when a download finishes, crashes when you leave Settings during "Test connection", or crashes when it is closed while checking for updates.
- Closing the update window or pressing Esc during a download cancels the update instead of installing it.
- Adding a very large folder no longer freezes the window: it is read in the background and you can press Esc to stop.
- File Properties shows a failure, or a warning, when a property couldn't be changed.
- Fixed occasional crashes when a tool started its first run.
- Very large files (tested up to 727 MB) no longer freeze the window, and Cancel stops them at once. If one file can't be done, the app and your other files carry on.
- Merge, Split, Extract and Protect PDF keep attachments of any size; before, those over 75 MB were left out without a word.
- Compress PDF keeps very large pictures; before, a page with one picture of over 100 MB could come out blank.
- CSV → PDF tells you when a file has more rows than a spreadsheet can hold, and PDF → Word names any page it couldn't convert.

**Security improvements**
- Microsoft Office conversion opens documents read-only with macros turned off, and no longer closes your own Word window.
- The LibreOffice conversion engine is installed only after Windows confirms it is signed by The Document Foundation.
- Updates are checked again just before they are installed.
- On macOS, deleting a file with an unusual name can no longer run anything else.
- Settings says honestly how your AI key is stored (encrypted on Windows, obfuscated on macOS).

**Improvements**
- The File Explorer right-click menu is now called "MICO360 Doc Toolkit", like the app.
- Turning GPU OCR on or off applies from the next file — no restart needed.
- The AI connection follows the latest MICO360 AI platform: clearer messages when the server is busy or a limit is reached, and longer waits for OCR clean-up.
- Long PDFs convert faster to Word, Excel and Markdown, with progress for every page in Word; multi-page TIFF → PDF is faster too.
- "Re-download engine" really re-downloads the engine, keeping the current one until the new one is ready.

_Windows: the installer updates in place — your settings and favourites are kept. macOS: open the `.dmg` and drag the app to Applications._
