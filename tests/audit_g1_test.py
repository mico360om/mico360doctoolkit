"""Audit group 1 fixes (processors.py).

* Privacy scrub ("scrub" / "all") leaves nothing it removed recoverable in the
  file: embedded files, attachment annotations, XMP (root, forms, fonts),
  private app data and associated files are gone from the bytes, not just
  unlinked.
* Redo OCR removes only the invisible text layer: visible text that overlaps
  it stays, pending Redact annotations are neither applied nor removed, and a
  page whose own visible text makes it searchable keeps its layer.
* Page numbers land in the chosen corner, upright, on rotated pages.
* PDF dates carry the UTC offset in force on that date (summer time).

Run:  python tests/audit_g1_test.py   (or via tests/run_suite.py)
"""
from __future__ import annotations

import os
import re
import sys
import tempfile
import zlib
from pathlib import Path

if not os.environ.get("MICO360_SETTINGS_FILE"):
    os.environ["MICO360_SETTINGS_FILE"] = os.path.join(
        tempfile.mkdtemp(prefix="mico360_auditg1_"), "DocToolkit.ini")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
except Exception:
    pass

failures: list[str] = []


def check(name, ok, detail=""):
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f": {detail}" if detail else ""))
    if not ok:
        failures.append(name)


TD = Path(tempfile.mkdtemp(prefix="mico360_auditg1_files_"))
quiet = lambda *a, **k: None  # noqa: E731


# --------------------------------------------------------------------------
# #1 privacy scrub
# --------------------------------------------------------------------------
def _new_obj(doc, body: str, stream: bytes | None = None) -> int:
    x = doc.get_new_xref()
    doc.update_object(x, body)
    if stream is not None:
        doc.update_stream(x, stream)
    return x


def _scrub_source_simple() -> tuple[Path, list[bytes]]:
    """What PyMuPDF writes: embedded file, file-attachment annotation, XMP,
    Info author — each with its own marker."""
    import fitz
    p = TD / "scrub_simple.pdf"
    d = fitz.open()
    pg = d.new_page()
    pg.insert_text((72, 72), "Hello visible body")
    d.embfile_add("secret.txt", b"EMBMARKER_ZZ_4711 payload", filename="secret.txt")
    pg.add_file_annot((100, 100), b"ANNOTATTACH_MARKER_99", "a.txt")
    d.set_xml_metadata(
        '<?xpacket begin=""?><x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF '
        'xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"><rdf:Description '
        'xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:creator>XMPMARKER_JOHN_DOE'
        '</dc:creator></rdf:Description></rdf:RDF></x:xmpmeta><?xpacket end="w"?>')
    d.set_metadata({"author": "INFOAUTHOR_MARKER", "title": "Kept Title"})
    d.save(str(p))
    d.close()
    return p, [b"EMBMARKER_ZZ_4711", b"ANNOTATTACH_MARKER_99",
               b"XMPMARKER_JOHN_DOE", b"INFOAUTHOR_MARKER"]


def _scrub_source_chained() -> tuple[Path, list[bytes]]:
    """Everything indirect (as Acrobat writes it): name tree -> filespec ->
    file stream chains, catalog /AF, a nested Form XObject with its own XMP and
    /PieceInfo, a font with XMP and an annotation with /AF."""
    import fitz
    p = TD / "scrub_chained.pdf"
    d = fitz.open()
    pg = d.new_page()
    pg.insert_text((72, 72), "Hello visible body")
    cat = d.pdf_catalog()

    def filespec(marker: bytes, name: str) -> int:
        emb = _new_obj(d, "<</Type/EmbeddedFile>>", marker)
        return _new_obj(d, f"<</Type/Filespec/F({name})/UF({name})/EF<</F {emb} 0 R>>>>")

    fs = filespec(b"CHAIN_EMB_MARKER", "c.txt")
    tree = _new_obj(d, f"<</Names[(c.txt) {fs} 0 R]>>")
    names = _new_obj(d, f"<</EmbeddedFiles {tree} 0 R>>")
    d.xref_set_key(cat, "Names", f"{names} 0 R")
    d.xref_set_key(cat, "AF", f"[{filespec(b'CATALOG_AF_MARKER', 'af.txt')} 0 R]")
    # nested form xobjects
    form_xmp = _new_obj(d, "<</Type/Metadata/Subtype/XML>>", b"<x>FORM_XMP_MARKER</x>")
    priv = _new_obj(d, "<<>>", b"PIECEINFO_MARKER")
    inner = _new_obj(d, f"<</Type/XObject/Subtype/Form/BBox[0 0 100 100]"
                        f"/Metadata {form_xmp} 0 R/PieceInfo<</App<</Private {priv} 0 R>>>>>>",
                     b"0 0 1 rg 0 0 10 10 re f")
    outer = _new_obj(d, f"<</Type/XObject/Subtype/Form/BBox[0 0 100 100]"
                        f"/Resources<</XObject<</In {inner} 0 R>>>>>>", b"q /In Do Q")
    res = int(d.xref_get_key(pg.xref, "Resources")[1].split()[0])
    d.xref_set_key(res, "XObject", f"<</Fx {outer} 0 R>>")
    cont = _new_obj(d, "<<>>", b"q /Fx Do Q")
    d.xref_set_key(pg.xref, "Contents",
                   "[" + " ".join(f"{x} 0 R" for x in pg.get_contents()) + f" {cont} 0 R]")
    # font XMP
    font = int(d.xref_get_key(res, "Font/helv")[1].split()[0])
    fxmp = _new_obj(d, "<</Type/Metadata/Subtype/XML>>", b"<x>FONT_XMP_MARKER</x>")
    d.xref_set_key(font, "Metadata", f"{fxmp} 0 R")
    # annotation with associated files
    an = pg.add_text_annot((200, 200), "note")
    d.xref_set_key(an.xref, "AF", f"[{filespec(b'ANNOT_AF_MARKER', 'n.txt')} 0 R]")
    root_xmp = _new_obj(d, "<</Type/Metadata/Subtype/XML>>", b"<x>ROOT_XMP_MARKER</x>")
    d.xref_set_key(cat, "Metadata", f"{root_xmp} 0 R")
    d.set_metadata({"author": "CHAIN_AUTHOR_MARKER", "title": "Kept Title"})
    d.save(str(p))
    d.close()
    return p, [b"CHAIN_EMB_MARKER", b"CATALOG_AF_MARKER", b"FORM_XMP_MARKER",
               b"PIECEINFO_MARKER", b"FONT_XMP_MARKER", b"ANNOT_AF_MARKER",
               b"ROOT_XMP_MARKER", b"CHAIN_AUTHOR_MARKER"]


def _markers_in(path: Path, markers: list[bytes]) -> list[str]:
    """Markers found in the raw bytes or in any inflated stream."""
    import fitz
    raw = path.read_bytes()
    blobs = [raw]
    for m in re.finditer(rb"stream\r?\n", raw):
        s = m.end()
        e = raw.find(b"endstream", s)
        try:
            blobs.append(zlib.decompress(raw[s:e]))
        except Exception:
            pass
    d = fitz.open(str(path))
    try:
        for x in range(1, d.xref_length()):
            try:
                if d.xref_is_stream(x):
                    blobs.append(d.xref_stream(x) or b"")
                blobs.append(d.xref_object(x).encode("latin-1", "replace"))
            except Exception:
                pass
    finally:
        d.close()
    return [m.decode() for m in markers if any(m in b for b in blobs)]


def test_privacy_scrub():
    import fitz
    from mico360.core import processors as P
    for maker in (_scrub_source_simple, _scrub_source_chained):
        src, markers = maker()
        check(f"{src.stem}: every marker is in the source",
              _markers_in(src, markers) == [m.decode() for m in markers],
              str(_markers_in(src, markers)))
        for preset in ("scrub", "all"):
            out = P.pdf_metadata(src, TD / f"{src.stem}_{preset}",
                                 {"privacy": preset, "overwrite": True}, quiet)[0]
            left = _markers_in(out, markers)
            check(f"{src.stem} / {preset}: nothing removed is left in the file",
                  not left, str(left))
            d = fitz.open(str(out))
            try:
                check(f"{src.stem} / {preset}: output opens, page text intact",
                      "Hello visible body" in d[0].get_text()
                      and not d.embfile_names() and not d.get_xml_metadata(),
                      d[0].get_text()[:40])
                title = (d.metadata or {}).get("title", "")
                check(f"{src.stem} / {preset}: title kept only by 'scrub'",
                      (title == "Kept Title") == (preset == "scrub"), repr(title))
            finally:
                d.close()


# --------------------------------------------------------------------------
# #2 Redo OCR
# --------------------------------------------------------------------------
def _scan_png() -> bytes:
    import io

    from PIL import Image
    b = io.BytesIO()
    Image.new("RGB", (612, 792), (250, 250, 250)).save(b, "PNG")
    return b.getvalue()


def _scan_page_with_layer(doc, big_visible=False, redact=False):
    import fitz
    p = doc.new_page(width=612, height=792)
    p.insert_image(p.rect, stream=_scan_png())
    p.insert_text((72, 100), "VISIBLESTAMP Bates 000123", fontsize=12)
    if big_visible:
        for k in range(20):
            p.insert_text((72, 400 + k * 14),
                          f"Visible body line {k} with real text content here", fontsize=10)
    # the old OCR layer, overlapping the visible stamp
    p.insert_text((60, 101), "OCRLAYER old recognised text line overlapping",
                  fontsize=13, render_mode=3)
    p.insert_text((72, 300), "OCRLAYER another hidden line elsewhere",
                  fontsize=12, render_mode=3)
    if redact:
        p.insert_text((80, 615), "KEEPME pending-redaction-review text", fontsize=10)
        p.add_redact_annot(fitz.Rect(72, 600, 300, 620))
    return p


def _set_content(doc, page, data: bytes):
    x = _new_obj(doc, "<<>>", data)
    doc.xref_set_key(page.xref, "Contents", f"{x} 0 R")


def _word_box(page, word):
    for w in page.get_text("words"):
        if w[4] == word:
            return tuple(round(v, 1) for v in w[:4])
    return None


def test_remove_invisible_text():
    import fitz
    from mico360.core import processors as P

    # Visible text overlapping the layer survives; a pending Redact annotation
    # is not applied (the text under it stays) and is still there.
    d = fitz.open()
    pg = _scan_page_with_layer(d, redact=True)
    n = P._remove_invisible_text(pg)
    t = pg.get_text()
    check("Redo: the invisible layer is removed", n >= 2 and "OCRLAYER" not in t, f"{n} {t!r}")
    check("Redo: visible text overlapping the layer survives", "VISIBLESTAMP Bates 000123" in t)
    check("Redo: text under a pending Redact annotation is not removed", "KEEPME" in t)
    check("Redo: the pending Redact annotation is still on the page",
          [a.type[1] for a in pg.annots()] == ["Redact"],
          str([a.type[1] for a in pg.annots()]))
    check("Redo: the scan image is untouched", len(pg.get_images()) == 1)
    d.close()

    # Render mode set before BT, saved and restored by q/Q; ' and " operators;
    # a hidden string directly followed by visible text on the same line.
    d = fitz.open()
    pg = d.new_page()
    pg.insert_text((10, 10), "x")             # gives the page a /helv font
    _set_content(d, pg, (
        b"q 3 Tr BT /helv 12 Tf 72 700 Td (HIDDENONE) Tj ET Q\n"
        b"BT /helv 12 Tf 72 680 Td (VISIBLEONE) Tj ET\n"
        b"3 Tr BT /helv 12 Tf 14 TL 72 660 Td (HIDDENTWO) ' 0 Tr (VISIBLETWO) ' ET\n"
        b"BT /helv 12 Tf 14 TL 72 600 Td 3 Tr 0.5 0 (HIDDENTHREE) \" 0 Tr (VISIBLETHREE) ' ET\n"
        b"BT /helv 12 Tf 72 500 Td 3 Tr (SAMELINEHIDDEN ) Tj 0 Tr (SAMELINEVISIBLE) Tj ET\n"))
    before = {w: _word_box(pg, w) for w in
              ("VISIBLEONE", "VISIBLETWO", "VISIBLETHREE", "SAMELINEVISIBLE")}
    P._remove_invisible_text(pg)
    t = pg.get_text()
    after = {w: _word_box(pg, w) for w in before}
    check("Redo: render mode set before BT is honoured, q/Q restores it",
          "HIDDENONE" not in t and "VISIBLEONE" in t, repr(t))
    check("Redo: hidden ' and \" strings are removed",
          "HIDDENTWO" not in t and "HIDDENTHREE" not in t, repr(t))
    check("Redo: visible text keeps its exact position", before == after,
          f"{before} -> {after}")
    check("Redo: a hidden string right before visible text on the same line is kept "
          "(removing it would move the visible text)", "SAMELINEHIDDEN" in t, repr(t))
    d.close()

    # A layer inside a Form XObject (as OCRmyPDF writes it) is removed when the
    # form belongs to this page alone; a form shared with another page is not.
    layer = fitz.open()
    lp = layer.new_page(width=612, height=792)
    lp.insert_text((72, 200), "FORMLAYER hidden words", render_mode=3)
    d = fitz.open()
    p1 = d.new_page(width=612, height=792)
    p1.insert_image(p1.rect, stream=_scan_png())
    p1.show_pdf_page(p1.rect, layer, 0)
    n = P._remove_invisible_text(p1)
    check("Redo: an invisible layer inside a page's own form is removed",
          n >= 1 and "FORMLAYER" not in p1.get_text(), f"{n} {p1.get_text()!r}")
    d.close()
    d = fitz.open()
    for _ in range(2):
        pg = d.new_page(width=612, height=792)
        pg.show_pdf_page(pg.rect, layer, 0)    # the same form on both pages
    shared = {x[0] for x in d[0].get_xobjects()} & {x[0] for x in d[1].get_xobjects()}
    if shared:
        P._remove_invisible_text(d[0])
        check("Redo: a form shared with another page is left alone",
              "FORMLAYER" in d[1].get_text(), repr(d[1].get_text()))
    d.close()
    layer.close()


def test_redo_flow():
    import fitz
    from mico360.core import processors as P
    saved = (P._make_ocr_engine, P._ocr_pages_concurrent)
    calls: list = []

    def fake_pages(src, todo, report, dpi, lang):
        calls.append(list(todo))
        return {i: [("NEWOCR text", (72, 280, 300, 300))] for i in todo}

    P._make_ocr_engine = lambda *a, **k: None
    P._ocr_pages_concurrent = fake_pages
    try:
        src = TD / "redo_mixed.pdf"
        d = fitz.open()
        _scan_page_with_layer(d, big_visible=True)     # real text + old layer
        _scan_page_with_layer(d, redact=True)          # scan + stamp + old layer
        d.save(str(src))
        d.close()
        out = P.pdf_ocr(src, TD / "redo_out", {"ocr_redo": True, "overwrite": True},
                        quiet)[0]
        check("Redo: only the scanned page is read again", calls == [[1]], str(calls))
        d = fitz.open(str(out))
        t0, t1 = d[0].get_text(), d[1].get_text()
        check("Redo: a page with real text keeps its searchable layer",
              "OCRLAYER" in t0 and "Visible body line 3" in t0 and "NEWOCR" not in t0)
        check("Redo: the scanned page gets a fresh layer, the old one is gone",
              "NEWOCR" in t1 and "OCRLAYER" not in t1, repr(t1))
        check("Redo: the scanned page's visible stamp survives",
              "VISIBLESTAMP Bates 000123" in t1)
        check("Redo: a pending Redact annotation is kept, not applied",
              "KEEPME" in t1 and [a.type[1] for a in d[1].annots()] == ["Redact"])
        d.close()
    finally:
        P._make_ocr_engine, P._ocr_pages_concurrent = saved


# --------------------------------------------------------------------------
# #22 page numbers on rotated pages
# --------------------------------------------------------------------------
def test_page_numbers_rotated():
    import fitz
    from mico360.core import processors as P
    src = TD / "rotated.pdf"
    d = fitz.open()
    for rot in (0, 90, 180, 270):
        d.new_page(width=595, height=842).set_rotation(rot)
    d.save(str(src))
    d.close()
    bad = []
    for pos, (h, v) in P._PN_POS.items():
        out = P.pdf_page_numbers(src, TD / f"pn_{pos}", {"position": pos,
                                                         "overwrite": True}, quiet)[0]
        d = fitz.open(str(out))
        try:
            for i, pg in enumerate(d):
                blocks = [b for b in pg.get_text("dict")["blocks"] if b.get("lines")]
                if not blocks:
                    bad.append(f"{pos} r{pg.rotation}: no number")
                    continue
                line = blocks[0]["lines"][0]
                bb = fitz.Rect(line["bbox"]) * pg.rotation_matrix   # visual space
                bb.normalize()
                vis = pg.rect
                # upright: the writing direction, seen by the reader, is left->right
                dx, dy = fitz.Point(line["dir"]) * fitz.Matrix(pg.rotation)
                ok = vis.contains(bb) and dx > 0.99 and abs(dy) < 0.01
                ok &= (bb.y1 < vis.height / 4) if v == "top" else (bb.y0 > vis.height * 3 / 4)
                if h == "left":
                    ok &= bb.x1 < vis.width / 4
                elif h == "right":
                    ok &= bb.x0 > vis.width * 3 / 4
                else:
                    ok &= abs((bb.x0 + bb.x1) / 2 - vis.width / 2) < 5
                if not ok:
                    bad.append(f"{pos} r{pg.rotation}: {tuple(round(c) for c in bb)} "
                               f"dir=({dx:.2f},{dy:.2f}) page {vis.width:.0f}x{vis.height:.0f}")
        finally:
            d.close()
    check("page numbers: right corner, upright, at every rotation and position",
          not bad, "; ".join(bad[:4]))


# --------------------------------------------------------------------------
# #36 PDF dates and summer time
# --------------------------------------------------------------------------
def test_pdf_date_dst():
    import datetime
    from zoneinfo import ZoneInfo
    from mico360.core import processors as P

    def local_in(zone):
        class LocalDT(datetime.datetime):        # a naive "local" time in *zone*
            def astimezone(self, tz=None):
                return self.replace(tzinfo=ZoneInfo(zone))
        return LocalDT

    summer, winter = (2026, 7, 1, 12, 0, 0), (2026, 1, 15, 12, 0, 0)
    zones = (("Europe/London", "+01'00'", "+00'00'"),
             ("America/New_York", "-04'00'", "-05'00'"),
             ("Asia/Karachi", "+05'00'", "+05'00'"))
    try:
        ZoneInfo(zones[0][0])
    except Exception:
        # Windows has no time-zone database of its own: Python needs the tzdata
        # package for these (the app itself only asks Windows for its own zone).
        print("[SKIP] PDF date offsets in other zones: no time-zone data "
              "(pip install tzdata)")
        zones = ()
    for zone, s_off, w_off in zones:
        L = local_in(zone)
        got_s, got_w = P._pdf_date(L(*summer)), P._pdf_date(L(*winter))
        check(f"PDF date offset in {zone} follows summer time",
              got_s == f"D:20260701120000{s_off}" and got_w == f"D:20260115120000{w_off}",
              f"{got_s} / {got_w}")
        aware = datetime.datetime(*summer, tzinfo=ZoneInfo(zone))
        check(f"an aware datetime in {zone} uses its own offset",
              P._pdf_date(aware).endswith(s_off), P._pdf_date(aware))
    now = datetime.datetime(*summer)
    off = now.astimezone().utcoffset()
    mins = int(off.total_seconds()) // 60
    want = f"{'+' if mins >= 0 else '-'}{abs(mins) // 60:02d}'{abs(mins) % 60:02d}'"
    check("a naive local datetime uses this machine's offset on that date",
          P._pdf_date(now).endswith(want), f"{P._pdf_date(now)} vs {want}")
    try:
        old = P._pdf_date(datetime.datetime(1950, 3, 1, 9, 30))
        ok = bool(re.fullmatch(r"D:19500301093000[+-]\d\d'\d\d'", old))
        check("a date before 1970 doesn't crash", ok, old)
        check("…and round-trips to XMP", P._pdf_date_to_xmp(old).startswith("1950-03-01T09:30:00"),
              P._pdf_date_to_xmp(old))
    except Exception as exc:  # noqa: BLE001
        check("a date before 1970 doesn't crash", False, repr(exc))


def main() -> int:
    for t in (test_privacy_scrub, test_remove_invisible_text, test_redo_flow,
              test_page_numbers_rotated, test_pdf_date_dst):
        try:
            t()
        except Exception as exc:  # noqa: BLE001
            import traceback
            traceback.print_exc()
            check(f"{t.__name__} ran without crashing", False, repr(exc))
    print()
    if failures:
        print(f"{len(failures)} check(s) FAILED: {', '.join(failures)}")
        return 1
    print("Audit group 1 checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
