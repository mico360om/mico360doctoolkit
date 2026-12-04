"""Organize / Merge / Split keep a PDF's document-level content.

Rebuilding a PDF page by page used to drop what lives at document level: the
embedded attachments, the XMP metadata and the page labels (e.g. i, ii, A-1),
while reporting success. Every page-rebuilding tool now carries them over,
with page labels following their pages to the new positions.

Run:  python tests/pdf_document_parts_test.py   (or via tests/run_suite.py)
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

if not os.environ.get("MICO360_SETTINGS_FILE"):
    os.environ["MICO360_SETTINGS_FILE"] = os.path.join(
        tempfile.mkdtemp(prefix="mico360_docparts_"), "DocToolkit.ini")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

failures: list[str] = []
XMP_MARK = "DOCPARTS-XMP-MARKER"


def check(name, ok, detail=""):
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f": {detail}" if detail else ""))
    if not ok:
        failures.append(name)


class _Report:
    def __call__(self, *a, **k):
        pass

    cancelled = staticmethod(lambda: False)

    def progress(self, *a):
        pass


def make_pdf(path: Path, attachment: str, tag: str) -> Path:
    """3 pages, text 'P1-<tag>'..; an attachment; XMP; labels i, ii, A-1."""
    import fitz
    doc = fitz.open()
    for i in range(3):
        doc.new_page().insert_text((72, 72), f"P{i + 1}-{tag}")
    doc.embfile_add(attachment, f"attachment of {tag}".encode(), desc=f"notes for {tag}")
    doc.set_xml_metadata(
        '<?xpacket begin="" id="W5M0MpCehiHzreSzNTczkc9d"?>'
        '<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF '
        'xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
        '<rdf:Description rdf:about="" xmlns:dc="http://purl.org/dc/elements/1.1/">'
        f'<dc:description>{XMP_MARK}-{tag}</dc:description></rdf:Description>'
        '</rdf:RDF></x:xmpmeta><?xpacket end="w"?>')
    doc.set_page_labels([
        {"startpage": 0, "prefix": "", "style": "r", "firstpagenum": 1},
        {"startpage": 2, "prefix": "A-", "style": "D", "firstpagenum": 1},
    ])
    doc.save(path)
    doc.close()
    return path


def inspect(path: Path) -> dict:
    import fitz
    d = fitz.open(path)
    info = dict(
        pages=[d[i].get_text().strip() for i in range(d.page_count)],
        labels=[d[i].get_label() for i in range(d.page_count)],
        attachments=sorted(d.embfile_names()),
        desc={n: d.embfile_info(n).get("description") for n in d.embfile_names()},
        data={n: d.embfile_get(n) for n in d.embfile_names()},
        xmp=d.get_xml_metadata() or "",
    )
    d.close()
    return info


def main() -> int:
    from mico360.core import processors as P

    work = Path(tempfile.mkdtemp(prefix="mico360_docparts_work_"))
    src = make_pdf(work / "rich.pdf", "terms.txt", "A")
    base = inspect(src)
    check("fixture: labels i, ii, A-1", base["labels"] == ["i", "ii", "A-1"], str(base["labels"]))
    R = _Report()

    def keeps_all(name, out, want_pages, want_labels):
        got = inspect(out)
        check(f"{name}: pages in the right order", got["pages"] == want_pages, str(got["pages"]))
        check(f"{name}: attachment kept with its content and description",
              got["attachments"] == ["terms.txt"]
              and got["data"].get("terms.txt") == b"attachment of A"
              and got["desc"].get("terms.txt") == "notes for A",
              f"{got['attachments']} {got['desc']}")
        check(f"{name}: XMP metadata kept", f"{XMP_MARK}-A" in got["xmp"], got["xmp"][:80])
        check(f"{name}: page labels follow their pages", got["labels"] == want_labels,
              str(got["labels"]))

    # The reported case: Organize → Reorder 3,1,2
    out = P.pdf_organize(src, work / "reorder", {"operation": "reorder", "order": "3,1,2"}, R)[0]
    keeps_all("Reorder 3,1,2", out, ["P3-A", "P1-A", "P2-A"], ["A-1", "i", "ii"])

    out = P.pdf_organize(src, work / "delete", {"operation": "delete", "del_pages": "2"}, R)[0]
    keeps_all("Delete page 2", out, ["P1-A", "P3-A"], ["i", "A-1"])

    out = P.pdf_organize(src, work / "extract", {"operation": "extract", "ext_pages": "2-3"}, R)[0]
    keeps_all("Extract 2-3", out, ["P2-A", "P3-A"], ["ii", "A-1"])

    plan = {"n_src": 3, "target": str(src), "groups": [[{"src": 0}, {"src": 1}, {"src": 2}]]}
    out = P.pdf_organize(src, work / "visual", {"operation": "visual", "plan": plan}, R)[0]
    keeps_all("Visual organizer, unchanged layout", out, ["P1-A", "P2-A", "P3-A"],
              ["i", "ii", "A-1"])

    plan2 = {"n_src": 3, "target": str(src), "groups": [[{"src": 2}], [{"src": 0}, {"src": 1}]]}
    outs = P.pdf_organize(src, work / "visual2", {"operation": "visual", "plan": plan2}, R)
    keeps_all("Visual organizer split, part 1", outs[0], ["P3-A"], ["A-1"])
    keeps_all("Visual organizer split, part 2", outs[1], ["P1-A", "P2-A"], ["i", "ii"])

    outs = P.pdf_split(src, work / "split", {"mode": "ranges", "ranges": "1-3"}, R)
    keeps_all("Split range covering every page", outs[0], ["P1-A", "P2-A", "P3-A"],
              ["i", "ii", "A-1"])
    outs = P.pdf_split(src, work / "split_each", {"mode": "each"}, R)
    keeps_all("Split each page, page 3", outs[2], ["P3-A"], ["A-1"])

    out = P.pdf_organize(src, work / "rotate", {"operation": "rotate", "angle": 90}, R)[0]
    keeps_all("Rotate (already whole-document)", out, ["P1-A", "P2-A", "P3-A"],
              ["i", "ii", "A-1"])

    # Merge: attachments from both files (a repeated name is kept, renamed), the
    # first file's XMP, and each file's own page labels.
    src_b = make_pdf(work / "second.pdf", "terms.txt", "B")
    out = P.pdf_merge([src, src_b], work / "merge", {"output_name": "merged"}, R)[0]
    got = inspect(out)
    check("Merge: every page, in order",
          got["pages"] == ["P1-A", "P2-A", "P3-A", "P1-B", "P2-B", "P3-B"], str(got["pages"]))
    check("Merge: both attachments kept (same name → renamed, not lost)",
          got["attachments"] == ["terms.txt", "terms.txt (2)"]
          and sorted(got["data"].values()) == [b"attachment of A", b"attachment of B"],
          str(got["attachments"]))
    check("Merge: the first file's XMP metadata kept", f"{XMP_MARK}-A" in got["xmp"])
    check("Merge: each file keeps its page labels",
          got["labels"] == ["i", "ii", "A-1", "i", "ii", "A-1"], str(got["labels"]))

    # A PDF without labels or attachments stays exactly as before: no labels added.
    import fitz
    plain = work / "plain.pdf"
    d = fitz.open()
    for i in range(3):
        d.new_page().insert_text((72, 72), f"Q{i + 1}")
    d.save(plain)
    d.close()
    out = P.pdf_organize(plain, work / "plain_out", {"operation": "reorder", "order": "3,1,2"}, R)[0]
    got = inspect(out)
    check("A plain PDF gets no page labels or attachments added",
          got["labels"] == ["", "", ""] and got["attachments"] == [], str(got))

    print()
    if failures:
        print(f"{len(failures)} check(s) FAILED: {', '.join(failures)}")
        return 1
    print("PDF document-parts checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
