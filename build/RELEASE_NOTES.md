## MICO360 Doc Toolkit v7.8.0

**Very large files no longer freeze the app, and nothing gets lost on the way.**

**New features**
- Very large files (from about 48 MB, tested up to 727 MB) are worked on by a separate helper, so the window stays responsive and Cancel stops them at once. If one file can't be done, the app and your other files carry on.
- If the app is closed by force, or the computer loses power, while a file is being replaced, the earlier version is put back the next time the app starts.

**Bugs fixed**
- Merge, Split, Extract and Protect PDF keep attachments of any size; before, those over 75 MB were left out without a word.
- Compress PDF keeps very large pictures; before, a page with one picture of over 100 MB could come out blank.
- Large drawings (for example AutoCAD plots) that the PDF engine refused to read now open in every PDF tool.
- CSV → PDF tells you when a file has more rows than a spreadsheet can hold, and PDF → Word names any page it couldn't convert.
- With "Overwrite same-named files" on, the same file queued twice, or two tools writing to one folder at the same time, no longer lose or damage each other's results.
- A missing drive, an offline network folder or a folder you can't write to is reported as a problem with the output folder, not with your file.
- A batch no longer stays on "Working…" for good when one file stops unexpectedly: that file is reported and the rest carry on.
- Cancel during an Office → PDF conversion stops it instead of starting it again with Microsoft Word, and leaves no hidden Excel or temporary files behind.
- Long TIFFs, big CSV files and PDF → Excel no longer run out of memory, and memory, disk-space and size limits are explained in plain words.
- Searchable PDF reads scans larger than about A3 (A2 to A0 drawings, posters) instead of refusing them for lack of memory, and a page that doesn't fit in the free memory is read again at a smaller size instead of failing the file.
- Searchable PDF no longer fails on very thin images, warns when no text was recognised, and stops within a few seconds of Cancel.
- Image → SVG fails with a clear message on a damaged image instead of making an SVG with a broken picture, and says so when it had to embed the picture instead of tracing it.
- Compress Image converts CMYK photos correctly to PNG, and tells you when the Lossless level ignores the chosen format or size.
- Edit Metadata's privacy scrub works on PDFs that have no document information at all.
- Add Page Numbers: in "n / N", N is the last number printed, so numbering from 5 on a 6-page PDF reads 5 / 10 to 10 / 10.
- AI clean-up of OCR text can no longer respell names, codes, words in capitals or units; it may only fix characters that OCR misreads.
- Fixed a rare crash right after a batch finished.

**Improvements**
- Long PDFs convert faster to Word, Excel and Markdown, with progress for every page in Word; multi-page TIFF → PDF is faster too.
- A batch of scans in Searchable PDF uses about a third of the memory it did.
- Every PDF tool gives the same clear message for a password-protected file.
- Long folder paths and option names are shortened with "…" instead of being cut off, and long option labels wrap.
- The Home page rearranges its tiles in a narrow window, Help scrolls as one page, and links are easier to read in the dark theme.

_Windows: the installer updates in place — your settings and favourites are kept. macOS: open the `.dmg` and drag the app to Applications._
