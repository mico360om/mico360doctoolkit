"""Small pictures of a file for the queue's preview pane."""
from __future__ import annotations

from pathlib import Path


def render(path, box: tuple[int, int]) -> tuple[int, int, bytes] | None:
    """The first page / image of *path* as (width, height, RGBA pixels) fitting
    *box*. PDF and SVG via PyMuPDF, images (incl. HEIC) via Pillow."""
    path = Path(path)
    if path.suffix.lower() in (".pdf", ".svg"):
        return _render_document(path, box)
    return _render_image(path, box)


def _render_document(path: Path, box):
    import fitz

    from mico360.core.pdf_open import open_pdf
    doc = open_pdf(path)                     # repairs what MuPDF would refuse
    try:
        if not doc.page_count:
            return None
        page = doc[0]
        r = page.rect
        scale = min(box[0] / max(1.0, r.width), box[1] / max(1.0, r.height))
        scale = max(0.05, min(scale, 4.0))
        pm = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
        return pm.width, pm.height, bytes(fitz.Pixmap(pm, 1).samples)
    finally:
        doc.close()


def _render_image(path: Path, box):
    from PIL import Image, ImageOps
    with Image.open(str(path)) as im:
        # Shrink first: a JPEG is then decoded at a fraction of its size, and
        # the steps below work on a small picture (a 177-megapixel photo took
        # 4 s and 1.4 GB). The square box leaves room to turn it afterwards.
        if im.mode in ("RGB", "L", "CMYK", "YCbCr"):
            im.thumbnail((max(box), max(box)))
        # Honour the photo's rotation tag, as the tools do — a phone photo
        # previewed sideways looked wrong.
        im = ImageOps.exif_transpose(im).convert("RGBA")
        im.thumbnail(box)
        return im.width, im.height, im.tobytes("raw", "RGBA")
