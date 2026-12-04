"""Audit group 5: document conversions keep their content.

* PDF → Excel: PDF text such as "=1+1" stays text, never becomes a formula.
* PDF → PowerPoint: pictures / drawings on text pages are kept (behind the
  editable text, without drawing the text twice); a scan where OCR finds
  nothing still gets its page picture instead of an empty slide.
* PDF → Word with OCR: in a mixed document the image-only pages are OCR'd
  and their text lands on the right page.
* Built-in Word → PDF: Chinese / Cyrillic text renders (system Unicode fonts);
  Arabic gets a clear "may not be shaped" warning; hyperlink text is kept.
* DOCX → Markdown: no LibreOffice for a normal .docx; hyperlinks become
  [text](url); paragraphs are separated by a blank line, lists stay tight.
* PowerPoint → Markdown: tables and grouped shapes are included.
* Markdown tables: an escaped "|" doesn't add a column; line breaks inside a
  cell don't split the row (Word, CSV, Excel and PDF tables).

No network, no LibreOffice, no Microsoft Office: those are mocked.

Run:  python tests/audit_g5_test.py   (or via tests/run_suite.py)
"""
from __future__ import annotations

import io
import os
import sys
import tempfile
from pathlib import Path

if not os.environ.get("MICO360_SETTINGS_FILE"):
    os.environ["MICO360_SETTINGS_FILE"] = os.path.join(
        tempfile.mkdtemp(prefix="mico360_g5_"), "DocToolkit.ini")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

failures: list[str] = []


def check(name, ok, detail=""):
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f": {detail}" if detail else ""))
    if not ok:
        failures.append(name)


class _Report:
    def __init__(self):
        self.lines: list[str] = []

    def __call__(self, msg, *a, **k):
        self.lines.append(str(msg))

    cancelled = staticmethod(lambda: False)

    def progress(self, *a):
        pass


def _add_hyperlink(par, url, text, bold=False):
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    rid = par.part.relate_to(
        url, "http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink",
        is_external=True)
    h = OxmlElement("w:hyperlink")
    h.set(qn("r:id"), rid)
    r = OxmlElement("w:r")
    if bold:
        rpr = OxmlElement("w:rPr")
        rpr.append(OxmlElement("w:b"))
        r.append(rpr)
    t = OxmlElement("w:t")
    t.text = text
    t.set(qn("xml:space"), "preserve")
    r.append(t)
    h.append(r)
    par._p.append(h)


def main() -> int:
    import docx
    import fitz
    from openpyxl import Workbook, load_workbook
    from PIL import Image
    from pptx import Presentation
    from pptx.enum.shapes import MSO_SHAPE_TYPE
    from pptx.util import Inches

    from mico360.core import processors as P
    from mico360.core.util import ProcessError

    work = Path(tempfile.mkdtemp(prefix="mico360_g5_work_"))
    out = work / "out"
    out.mkdir()

    # Nothing may provision LibreOffice, launch Word or load OCR models.
    lo_calls: list = []

    def fake_lo(*a, **k):
        lo_calls.append(1)
        return None

    P.ensure_libreoffice = fake_lo
    P._word_to_pdf_msword = lambda *a, **k: False
    P._make_ocr_engine = lambda *a, **k: object()

    photo = work / "photo.png"
    Image.new("RGB", (200, 120), (200, 30, 30)).save(photo)

    # ------------------------------------------------------------ #7 Excel
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import LETTER
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle
    tpdf = work / "formulas_table.pdf"
    t = Table([["Name", "Formula", "Amount"], ["a", "=1+1", "123"],
               ["b", '=HYPERLINK("http://x","y")', "4.5"]])
    t.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 1, colors.black)]))
    SimpleDocTemplate(str(tpdf), pagesize=LETTER).build([t])
    xpdf = work / "formulas_text.pdf"
    d = fitz.open()
    pg = d.new_page()
    pg.insert_text((72, 72), "=1+1")
    pg.insert_text((72, 100), "=SUM(A1:A2)")
    pg.insert_text((72, 128), "42")
    d.save(str(xpdf))
    d.close()
    for pdf, expect in ((tpdf, {"=1+1", '=HYPERLINK("http://x","y")', "123"}),
                        (xpdf, {"=1+1", "=SUM(A1:A2)", "42"})):
        res = P.pdf_to_excel(pdf, out, {"overwrite": True}, _Report())
        wb = load_workbook(res[0])
        cells = [c for ws in wb.worksheets for row in ws.iter_rows() for c in row
                 if c.value not in (None, "")]
        formulas = [c.coordinate for c in cells if c.data_type == "f"]
        values = {c.value for c in cells}
        check(f"PDF→Excel ({pdf.stem}): no cell is a formula", not formulas, str(formulas))
        check(f"PDF→Excel ({pdf.stem}): values unchanged (numbers stay text)",
              expect <= values and all(isinstance(v, str) for v in values), str(values))

    # ------------------------------------------------------------ #18 PowerPoint
    spdf = work / "slides.pdf"
    d = fitz.open()
    pg = d.new_page()
    pg.insert_text((72, 72), "Quarterly report " * 20, fontsize=10)
    pg.draw_rect(fitz.Rect(72, 300, 300, 400), color=(0, 0, 1), fill=(0, 0.6, 0))
    pg.insert_image(fitz.Rect(320, 300, 520, 420), filename=str(photo))
    pg2 = d.new_page()                                # scan: image only
    pg2.insert_image(pg2.rect, filename=str(photo))
    pg3 = d.new_page()                                # text only
    pg3.insert_text((72, 72), "Plain text page " * 20, fontsize=10)
    d.save(str(spdf))
    d.close()

    ocr_pages: list[int] = []

    def no_lines(engine, page, *a, **k):
        ocr_pages.append(page.number)
        return []

    real_page_lines = P._ocr_page_lines
    P._ocr_page_lines = no_lines
    try:
        for ocr in (False, True):
            res = P.pdf_to_pptx(spdf, out, {"overwrite": True, "mode": "auto", "ocr": ocr},
                                _Report())
            prs = Presentation(str(res[0]))
            slides = list(prs.slides)
            kinds = [[sh.shape_type for sh in s.shapes] for s in slides]
            s1 = kinds[0]
            check(f"PPTX (ocr={ocr}): text page has text box(es) AND a picture",
                  MSO_SHAPE_TYPE.TEXT_BOX in s1 and MSO_SHAPE_TYPE.PICTURE in s1, str(s1))
            check(f"PPTX (ocr={ocr}): the picture is behind the text",
                  s1 and s1[0] == MSO_SHAPE_TYPE.PICTURE, str(s1))
            check(f"PPTX (ocr={ocr}): image-only page gets a picture",
                  MSO_SHAPE_TYPE.PICTURE in kinds[1], str(kinds[1]))
            check(f"PPTX (ocr={ocr}): no slide is empty", all(kinds), str(kinds))
            check(f"PPTX (ocr={ocr}): a text-only page gets no extra picture",
                  MSO_SHAPE_TYPE.PICTURE not in kinds[2], str(kinds[2]))
            if not ocr:
                # The background picture must not contain the text (no double text):
                # the text line sits at y≈62-75pt; the drawings start at 300pt.
                pic = next(sh for sh in slides[0].shapes
                           if sh.shape_type == MSO_SHAPE_TYPE.PICTURE)
                im = Image.open(io.BytesIO(pic.image.blob)).convert("L")
                sx = im.height / 842.0      # fitz's default page is A4 (842 pt tall)
                band = im.crop((int(72 * sx), int(58 * sx), int(540 * sx), int(80 * sx)))
                check("PPTX: the background picture has the text removed",
                      band.getextrema()[0] > 200, str(band.getextrema()))
                bottom = im.crop((int(80 * sx), int(310 * sx), int(290 * sx), int(390 * sx)))
                check("PPTX: the background picture keeps the drawing",
                      bottom.getextrema()[1] < 200, str(bottom.getextrema()))
        check("PPTX: OCR ran only on the image-only page", set(ocr_pages) == {1}, str(ocr_pages))
        # "text" mode stays text-only (small and fully editable).
        res = P.pdf_to_pptx(spdf, out, {"overwrite": True, "mode": "text"}, _Report())
        k = [sh.shape_type for sh in list(Presentation(str(res[0])).slides)[0].shapes]
        check("PPTX text mode: still text boxes only", k and
              all(x == MSO_SHAPE_TYPE.TEXT_BOX for x in k), str(k))
    finally:
        P._ocr_page_lines = real_page_lines

    # An already-OCR'd scan (invisible text over a picture) gets no background,
    # which would otherwise show every line twice.
    opdf = work / "ocrd_scan.pdf"
    d = fitz.open()
    pg = d.new_page()
    pg.insert_image(pg.rect, filename=str(photo))
    pg.insert_text((72, 72), "Hidden OCR words " * 20, fontsize=10, render_mode=3)
    d.save(str(opdf))
    d.close()
    res = P.pdf_to_pptx(opdf, out, {"overwrite": True, "mode": "auto"}, _Report())
    k = [sh.shape_type for sh in list(Presentation(str(res[0])).slides)[0].shapes]
    check("PPTX: an OCR'd scan isn't given a duplicate-text background",
          MSO_SHAPE_TYPE.PICTURE not in k and MSO_SHAPE_TYPE.TEXT_BOX in k, str(k))

    # ------------------------------------------------------------ #19 Word OCR
    ocr_calls: list[list[int]] = []

    def fake_pages(src, indices, report, dpi=300, lang="latin"):
        ocr_calls.append(list(indices))
        return {i: [(f"Scanned words on page {i + 1}", (72, 72, 300, 90))] for i in indices}

    full_docx: list = []
    real_concurrent, real_full = P._ocr_pages_concurrent, P._ocr_pdf_to_docx
    P._ocr_pages_concurrent = fake_pages
    P._ocr_pdf_to_docx = lambda *a, **k: (full_docx.append(a), Path(a[1]).write_bytes(b"x"))
    try:
        mpdf = work / "mixed.pdf"
        d = fitz.open()
        d.new_page().insert_textbox(fitz.Rect(72, 72, 540, 700), "Cover page text. " * 20)
        pg = d.new_page()
        pg.insert_image(pg.rect, filename=str(photo))
        d.new_page().insert_textbox(fitz.Rect(72, 72, 540, 700), "Closing page text. " * 20)
        d.save(str(mpdf))
        d.close()
        rep = _Report()
        res = P.pdf_to_word(mpdf, out, {"overwrite": True, "ocr": True}, rep)
        check("PDF→Word mixed: OCR called for page index 1 only", ocr_calls == [[1]],
              str(ocr_calls))
        dd = docx.Document(str(res[0]))
        texts = [p.text for p in dd.paragraphs]
        joined = "\n".join(texts)
        check("PDF→Word mixed: the recognised text is in the document",
              "Scanned words on page 2" in joined)
        i_cover = next(i for i, t in enumerate(texts) if "Cover page" in t)
        i_scan = next(i for i, t in enumerate(texts) if "Scanned words" in t)
        i_close = next(i for i, t in enumerate(texts) if "Closing page" in t)
        check("PDF→Word mixed: it lands on page 2 (between pages 1 and 3)",
              i_cover < i_scan < i_close, f"{i_cover} {i_scan} {i_close}")
        check("PDF→Word mixed: the log says how many pages were OCR'd",
              any("1 image-only page(s) were OCR'd" in ln for ln in rep.lines), str(rep.lines))
        check("PDF→Word mixed: the full-OCR path was not used", not full_docx)

        # OCR unavailable: the layout conversion is kept, the scan stays a picture.
        def broken(*a, **k):
            raise ProcessError("OCR engine is not available in this build.")

        P._ocr_pages_concurrent = broken
        rep = _Report()
        res = P.pdf_to_word(mpdf, out, {"overwrite": True, "ocr": True}, rep)
        check("PDF→Word mixed: an OCR failure keeps the converted document",
              res[0].exists() and any("kept as pictures" in ln for ln in rep.lines),
              str(rep.lines))
        P._ocr_pages_concurrent = fake_pages

        # Pages can't be matched (one Word section, three PDF pages): the text
        # is appended at the end, clearly labelled, instead of a wrong page.
        odd = work / "one_section.docx"
        dx = docx.Document()
        dx.add_paragraph("Body text.")
        dx.save(odd)
        rep = _Report()
        P._docx_add_ocr_text(odd, {1: [("Late words", (72, 72, 200, 90))]}, 3, False, rep)
        texts = [p.text for p in docx.Document(str(odd)).paragraphs]
        check("PDF→Word unmatched pages: labelled text appended at the end",
              texts[-2:] == ["Page 2 (recognised text)", "Late words"]
              and any("end of the document" in ln for ln in rep.lines), str(texts))

        ocr_calls.clear()
        tpdf2 = work / "alltext.pdf"
        d = fitz.open()
        d.new_page().insert_textbox(fitz.Rect(72, 72, 540, 700), "Only text here. " * 20)
        d.save(str(tpdf2))
        d.close()
        P.pdf_to_word(tpdf2, out, {"overwrite": True, "ocr": True}, _Report())
        check("PDF→Word all-text: OCR not called", not ocr_calls and not full_docx)

        ipdf = work / "allimage.pdf"
        d = fitz.open()
        pg = d.new_page()
        pg.insert_image(pg.rect, filename=str(photo))
        d.save(str(ipdf))
        d.close()
        P.pdf_to_word(ipdf, out, {"overwrite": True, "ocr": True}, _Report())
        check("PDF→Word all-image: the existing full-OCR path is used",
              len(full_docx) == 1 and not ocr_calls)
    finally:
        P._ocr_pages_concurrent, P._ocr_pdf_to_docx = real_concurrent, real_full

    # ------------------------------------------------------------ #20 / #27 built-in PDF
    wdoc = work / "scripts.docx"
    dx = docx.Document()
    dx.add_paragraph("English line")
    dx.add_paragraph("Chinese: 你好世界")
    dx.add_paragraph("Cyrillic: Привет мир")
    p = dx.add_paragraph("See ")
    _add_hyperlink(p, "https://example.com/manual", "the manual", bold=True)
    p.add_run(" for details.")
    tbl = dx.add_table(rows=1, cols=2)
    tbl.cell(0, 0).text = "单元格"
    tbl.cell(0, 1).text = "Ячейка"
    dx.save(wdoc)
    rep = _Report()
    res = P.word_to_pdf(wdoc, out, {"overwrite": True}, rep)
    d = fitz.open(res[0])
    text = "".join(pg.get_text() for pg in d)
    links = [ln.get("uri") for pg in d for ln in pg.get_links()]
    d.close()
    have_fonts = bool(P._builtin_pdf_fonts())
    check("built-in PDF: the basic renderer is reported",
          any("basic built-in renderer" in ln for ln in rep.lines), str(rep.lines))
    check("built-in PDF: hyperlink text is kept", "See the manual for details." in text,
          repr(text))
    check("built-in PDF: the hyperlink still points at its address",
          "https://example.com/manual" in links, str(links))
    if have_fonts:
        for word in ("你好世界", "Привет мир", "单元格", "Ячейка"):
            check(f"built-in PDF: '{word}' round-trips", word in text, repr(text))
    else:
        print("[SKIP] no Unicode system fonts found; script round-trip not checked")

    adoc = work / "arabic.docx"
    dx = docx.Document()
    dx.add_paragraph("Arabic: مرحبا بالعالم")
    dx.save(adoc)
    rep = _Report()
    P.word_to_pdf(adoc, out, {"overwrite": True}, rep)
    check("built-in PDF: Arabic gets a right-to-left warning",
          any("right-to-left" in ln and "LibreOffice" in ln for ln in rep.lines),
          str(rep.lines))

    # ------------------------------------------------------------ #26 LibreOffice
    plain = work / "plain.docx"
    dx = docx.Document()
    dx.add_paragraph("hi")
    dx.save(plain)
    lo_calls.clear()
    P.to_markdown(plain, out, {"overwrite": True}, _Report())
    check("DOCX→MD: a valid .docx never asks for LibreOffice", not lo_calls, str(lo_calls))
    for name, data in (("legacy.doc", b"\xd0\xcf\x11\xe0 not really"),
                       ("broken.docx", b"this is not a zip file")):
        f = work / name
        f.write_bytes(data)
        lo_calls.clear()
        try:
            P.to_markdown(f, out, {"overwrite": True}, _Report())
            raised = False
        except ProcessError:
            raised = True
        check(f"DOCX→MD: {name} asks for LibreOffice once (then fails cleanly)",
              len(lo_calls) == 1 and raised, f"calls={len(lo_calls)} raised={raised}")

    # ------------------------------------------------------------ #27 / #34 Markdown
    mdoc = work / "md.docx"
    dx = docx.Document()
    dx.add_paragraph("First paragraph.")
    dx.add_paragraph("Second paragraph.")
    p = dx.add_paragraph("See ")
    _add_hyperlink(p, "https://example.com/manual", "the manual")
    p.add_run(" for details.")
    p = dx.add_paragraph()
    _add_hyperlink(p, "https://example.com/b", "bold link", bold=True)
    dx.add_paragraph("Item A", style="List Bullet")
    dx.add_paragraph("Item B", style="List Bullet")
    dx.add_heading("Heading", 1)
    dx.add_paragraph("After heading.")
    dx.save(mdoc)
    md = P.to_markdown(mdoc, out, {"overwrite": True}, _Report())[0].read_text(encoding="utf-8")
    check("DOCX→MD: hyperlink becomes [text](url)",
          "See [the manual](https://example.com/manual) for details." in md, repr(md))
    check("DOCX→MD: bold inside a hyperlink is kept",
          "[**bold link**](https://example.com/b)" in md, repr(md))
    check("DOCX→MD: paragraphs separated by a blank line",
          "First paragraph.\n\nSecond paragraph." in md, repr(md))
    check("DOCX→MD: a list stays tight", "- Item A\n- Item B" in md, repr(md))
    check("DOCX→MD: blank line before and after the list and heading",
          "for details.\n\n[**bold link**]" in md and "\n\n- Item A" in md
          and "Item B\n\n# Heading\n\nAfter heading." in md, repr(md))

    # ------------------------------------------------------------ #28 PowerPoint→MD
    prs = Presentation()
    s = prs.slides.add_slide(prs.slide_layouts[5])
    s.shapes.title.text = "Slide title"
    tb = s.shapes.add_table(2, 2, Inches(1), Inches(2), Inches(4), Inches(1)).table
    tb.cell(0, 0).text = "H1"
    tb.cell(0, 1).text = "H2"
    tb.cell(1, 0).text = "TABLEVAL"
    tb.cell(1, 1).text = "v2"
    grp = s.shapes.add_group_shape()
    grp.shapes.add_textbox(Inches(1), Inches(4), Inches(3), Inches(1)).text_frame.text = \
        "GROUPED TEXT"
    s.shapes.add_textbox(Inches(5), Inches(5), Inches(2), Inches(1)).text_frame.text = "plain box"
    deck = work / "deck.pptx"
    prs.save(deck)
    md = P.to_markdown(deck, out, {"overwrite": True}, _Report())[0].read_text(encoding="utf-8")
    check("PPTX→MD: table rendered as a Markdown table",
          "| H1 | H2 |\n| --- | --- |\n| TABLEVAL | v2 |" in md, repr(md))
    check("PPTX→MD: grouped text included", "- GROUPED TEXT" in md, repr(md))
    check("PPTX→MD: plain text box included", "- plain box" in md, repr(md))
    check("PPTX→MD: reading order kept",
          md.find("TABLEVAL") < md.find("GROUPED TEXT") < md.find("plain box"), repr(md))

    # ------------------------------------------------------------ #35 tables
    def table_rows_ok(text: str) -> bool:
        rows = [ln for ln in text.splitlines() if ln.startswith("|")]
        return bool(rows) and all(ln.endswith("|") for ln in rows)

    tdoc = work / "pipes.docx"
    dx = docx.Document()
    t = dx.add_table(rows=2, cols=2)
    t.cell(0, 0).text = "a|b"
    t.cell(0, 1).text = "h2"
    t.cell(1, 0).text = "line1\nline2"
    t.cell(1, 1).text = "x"
    dx.save(tdoc)
    md = P.to_markdown(tdoc, out, {"overwrite": True}, _Report())[0].read_text(encoding="utf-8")
    check("MD table: header 'a|b' → separator has 2 columns",
          "| a\\|b | h2 |\n| --- | --- |\n| line1 line2 | x |" in md, repr(md))
    grid = P._grid_to_md([["a|b", "h2"], ["line1\nline2", "x\r\ny"]])
    check("MD grid: newlines inside cells folded to spaces",
          grid == "| a\\|b | h2 |\n| --- | --- |\n| line1 line2 | x y |", repr(grid))

    csvf = work / "multi.csv"
    csvf.write_text('h1,h2\n"multi\nline",x\n"p|q",y\n', encoding="utf-8")
    md = P.to_markdown(csvf, out, {"overwrite": True}, _Report())[0].read_text(encoding="utf-8")
    check("CSV→MD: one line per row", table_rows_ok(md) and "| multi line | x |" in md, repr(md))

    xf = work / "multi.xlsx"
    wb = Workbook()
    wb.active.append(["h1", "h2"])
    wb.active.append(["two\nlines", "z"])
    wb.save(xf)
    md = P.to_markdown(xf, out, {"overwrite": True}, _Report())[0].read_text(encoding="utf-8")
    check("Excel→MD: one line per row", table_rows_ok(md) and "| two lines | z |" in md,
          repr(md))

    pf = work / "multi_table.pdf"
    t = Table([["Head A", "Head B"], ["two\nlines", "z"], ["plain", "q"]])
    t.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 1, colors.black)]))
    SimpleDocTemplate(str(pf), pagesize=LETTER).build([t])
    md = P.to_markdown(pf, out, {"overwrite": True}, _Report())[0].read_text(encoding="utf-8")
    check("PDF→MD: table cells with line breaks stay on one row",
          table_rows_ok(md) and "| two lines | z |" in md, repr(md))

    print()
    if failures:
        print(f"{len(failures)} check(s) FAILED: {', '.join(failures)}")
        return 1
    print("Audit group 5 checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
