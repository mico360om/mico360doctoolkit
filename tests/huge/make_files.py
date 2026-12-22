"""Makes the 500 MB+ worst-case files: python make_files.py FOLDER [NAME ...]
(run_huge.py calls this for the files it is missing.)

Every file is written in a streaming way (low memory) and is over 500 MB
(decimal and, where the format allows, also over 500 MiB), except deep.svg."""
import io
import os
import sys
import time
import zipfile
import zlib
from pathlib import Path

import numpy as np

MB = 1024 * 1024
TARGET = 510 * MB
rng = np.random.default_rng(7)


def noise_jpeg(w, h, q=92, sub=0):
    from PIL import Image
    a = rng.integers(0, 256, (h, w, 3), np.uint8)
    b = io.BytesIO()
    Image.fromarray(a).save(b, "JPEG", quality=q, subsampling=sub)
    return b.getvalue()


class Pdf:
    """A minimal streaming PDF writer (objects are written as they come)."""

    def __init__(self, path):
        self.f = open(path, "wb", buffering=8 * MB)
        self.pos = 0
        self.off = {}
        self.n = 2                       # 1 = catalog, 2 = pages
        self.kids = []
        self.w(b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n")

    def w(self, b):
        self.f.write(b)
        self.pos += len(b)

    def obj(self, body, num=None):
        if num is None:
            self.n += 1
            num = self.n
        self.off[num] = self.pos
        self.w(b"%d 0 obj\n" % num + body + b"\nendobj\n")
        return num

    def stream(self, d, data):
        self.n += 1
        self.off[self.n] = self.pos
        self.w(b"%d 0 obj\n<< %s /Length %d >>\nstream\n" % (self.n, d, len(data)))
        self.w(data)
        self.w(b"\nendstream\nendobj\n")
        return self.n

    def close(self, extra=b""):
        self.obj(b"<< /Type /Pages /Count %d /Kids [%s] >>" % (
            len(self.kids), b" ".join(b"%d 0 R" % k for k in self.kids)), 2)
        self.obj(b"<< /Type /Catalog /Pages 2 0 R %s >>" % extra, 1)
        start = self.pos
        self.w(b"xref\n0 %d\n0000000000 65535 f \n" % (self.n + 1))
        self.w(b"".join(b"%010d 00000 n \n" % self.off[i] for i in range(1, self.n + 1)))
        self.w(b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
            self.n + 1, start))
        self.f.close()


def scan_pdf(p):
    """~55 colour A4 scans at 300 dpi, a different ~9.5 MB JPEG on each page."""
    d = Pdf(p)
    while d.pos < TARGET:
        j = noise_jpeg(2480, 3508)
        im = d.stream(b"/Type /XObject /Subtype /Image /Width 2480 /Height 3508 "
                      b"/ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /DCTDecode", j)
        c = d.stream(b"", b"q 595 0 0 842 0 0 cm /I Do Q")
        d.kids.append(d.obj(b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents "
                            b"%d 0 R /Resources << /XObject << /I %d 0 R >> >> >>" % (c, im)))
    d.close()


def oneimg_pdf(p):
    """One page holding ONE 530 MB Flate image (13300 x 13300)."""
    d = Pdf(p)
    z = zlib.compressobj(0)
    parts = []
    for _ in range(133):
        parts.append(z.compress(rng.integers(0, 256, 13300 * 100 * 3, np.uint8).tobytes()))
    parts.append(z.flush())
    im = d.stream(b"/Type /XObject /Subtype /Image /Width 13300 /Height 13300 "
                  b"/ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /FlateDecode",
                  b"".join(parts))
    c = d.stream(b"", b"q 800 0 0 800 0 0 cm /I Do Q")
    d.kids.append(d.obj(b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 800 800] /Contents "
                        b"%d 0 R /Resources << /XObject << /I %d 0 R >> >> >>" % (c, im)))
    d.close()


def text_pdf(p):
    """~13,000 text pages with uncompressed 40 KB contents: 26,000+ objects."""
    d = Pdf(p)
    f = d.obj(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    line = b"0 -11 Td (Row %05d of page %05d: invoice total 12,345.67 USD, ref AB-%06d) Tj\n"
    k = 0
    while d.pos < TARGET:
        k += 1
        body = b"BT /F 8 Tf 40 820 Td\n" + b"".join(
            line % (i, k, (k * 97 + i) % 999999) for i in range(70)) + b"ET\n"
        body += b"0.5 w\n" + b"".join(b"%d %d m %d %d l S\n" % (
            40 + i % 500, 20 + i % 40, 41 + (i * 7) % 500, 60) for i in range(1700))
        c = d.stream(b"", body)
        d.kids.append(d.obj(b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents "
                            b"%d 0 R /Resources << /Font << /F %d 0 R >> >> >>" % (c, f)))
    d.close()


def objects_pdf(p):
    """600,000 small stream objects (a CAD / GIS style export) on 200 pages."""
    d = Pdf(p)
    pad = os.urandom(600).hex().encode()
    for k in range(200):
        forms = []
        for i in range(3000):
            forms.append(d.stream(b"/Type /XObject /Subtype /Form /BBox [0 0 9 9]",
                                  b"%% %d.%d %s\n0 0 m %d %d l S" % (
                                      k, i, pad[:780], i % 9, k % 9)))
        res = b" ".join(b"/X%d %d 0 R" % (i, o) for i, o in enumerate(forms))
        c = d.stream(b"", b"".join(b"q 1 0 0 1 %d %d cm /X%d Do Q\n" % (
            i % 580, (i * 7) % 830, i) for i in range(3000)))
        d.kids.append(d.obj(b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents "
                            b"%d 0 R /Resources << /XObject << %s >> >> >>" % (c, res)))
    d.close()


def attach_pdf(p):
    """20 small pages plus one 510 MB attachment."""
    d = Pdf(p)
    f = d.obj(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    for k in range(20):
        c = d.stream(b"", b"BT /F 20 Tf 60 700 Td (Page %d of the report) Tj ET" % (k + 1))
        d.kids.append(d.obj(b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents "
                            b"%d 0 R /Resources << /Font << /F %d 0 R >> >> >>" % (c, f)))
    e = d.stream(b"/Type /EmbeddedFile", os.urandom(TARGET))
    s = d.obj(b"<< /Type /Filespec /F (data.bin) /UF (data.bin) /EF << /F %d 0 R >> >>" % e)
    d.close(b"/Names << /EmbeddedFiles << /Names [(data.bin) %d 0 R] >> >>" % s)


def a0_pdf(p):
    """A0 drawings scanned at 300 dpi: 139-megapixel pages, 9 MB+ each."""
    from PIL import Image, ImageDraw, ImageFont
    d = Pdf(p)
    w, h = 9933, 14043
    font = ImageFont.truetype("C:/Windows/Fonts/arial.ttf", 60)
    k = 0
    while d.pos < TARGET:
        k += 1
        small = rng.integers(150, 256, (h // 3, w // 3), np.uint8)
        im = Image.fromarray(small).resize((w, h), Image.NEAREST)
        dr = ImageDraw.Draw(im)
        for i in range(12):
            dr.rectangle((300, 500 + i * 900, 5200, 640 + i * 900), fill=255)
            dr.text((320, 530 + i * 900), f"DRAWING {k} DETAIL {i} SCALE 1:{50 + i}",
                    font=font, fill=0)
        b = io.BytesIO()
        im.save(b, "JPEG", quality=88)
        i = d.stream(b"/Type /XObject /Subtype /Image /Width %d /Height %d /ColorSpace "
                     b"/DeviceGray /BitsPerComponent 8 /Filter /DCTDecode" % (w, h), b.getvalue())
        c = d.stream(b"", b"q 2384 0 0 3370 0 0 cm /I Do Q")
        d.kids.append(d.obj(b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 2384 3370] /Contents "
                            b"%d 0 R /Resources << /XObject << /I %d 0 R >> >> >>" % (c, i)))
    d.close()


def multipage_tif(p):
    """A 500 MB+ JPEG-compressed colour TIFF of A4 scans at 300 dpi (many pages)."""
    from PIL import Image, TiffImagePlugin
    pages = []
    for _ in range(4):
        small = rng.integers(60, 256, (1754, 1240, 3), np.uint8)
        pages.append(Image.fromarray(small).resize((2480, 3508), Image.BILINEAR))
    k = 0
    with TiffImagePlugin.AppendingTiffWriter(str(p), True) as tf:
        while True:
            pages[k % 4].save(tf, "TIFF", compression="jpeg", quality=75, dpi=(300, 300))
            tf.newFrame()
            k += 1
            if k % 10 == 0 and tf.f.tell() > 0 and os.path.getsize(p) > TARGET:
                break
    print("pages", k)


def manypages_tif(p):
    """A 500 MB+ multi-page TIFF with 250 ordinary scans: 8.7 GB of pixels."""
    from PIL import Image, TiffImagePlugin
    pages = []
    for i in range(4):
        small = rng.integers(200, 256, (877, 620, 3), np.uint8)
        b = io.BytesIO()
        Image.fromarray(small).resize((2480, 3508), Image.BILINEAR).save(
            b, "TIFF", compression="jpeg", quality=60, dpi=(300, 300))
        pages.append(b)
    k = 0
    with TiffImagePlugin.AppendingTiffWriter(str(p), True) as tf:
        while k % 50 or os.path.getsize(p) < TARGET:
            pages[k % 4].seek(0)
            tf.write(pages[k % 4].read())
            tf.newFrame()
            k += 1
    print("pages", k)


def _square():
    return 13300                          # 176.9 MP: just under Pillow's hard limit


def rgb_tif(p):
    from PIL import Image
    n = _square()
    Image.fromarray(rng.integers(0, 256, (n, n, 3), np.uint8)).save(p, "TIFF", dpi=(300, 300))


def rgb_bmp(p):
    from PIL import Image
    n = _square()
    Image.fromarray(rng.integers(0, 256, (n, n, 3), np.uint8)).save(p, "BMP")


def rgb_png(p):
    from PIL import Image
    n = _square()
    Image.fromarray(rng.integers(0, 256, (n, n, 3), np.uint8)).save(p, "PNG", compress_level=0)


def rgb_jpg(p):
    from PIL import Image
    n = _square()
    Image.fromarray(rng.integers(0, 256, (n, n, 3), np.uint8)).save(
        p, "JPEG", quality=100, subsampling=0)


def over_tif(p):
    """207 megapixels (14400 x 14400): over Pillow's 179-megapixel limit."""
    n = 14400
    with open(p, "wb") as f:              # uncompressed 1-strip RGB TIFF, by hand
        import struct
        size = n * n * 3
        f.write(b"II*\0" + struct.pack("<I", 8))
        ents = [(256, 4, 1, n), (257, 4, 1, n), (258, 3, 3, 8 + 2 + 12 * 9 + 4),
                (259, 3, 1, 1), (262, 3, 1, 2), (273, 4, 1, 200), (277, 3, 1, 3),
                (278, 4, 1, n), (279, 4, 1, size)]
        f.write(struct.pack("<H", 9))
        for t, ty, c, v in ents:
            f.write(struct.pack("<HHII", t, ty, c, v))
        f.write(struct.pack("<I", 0) + struct.pack("<HHH", 8, 8, 8))
        f.write(b"\0" * (200 - f.tell()))
        row = rng.integers(0, 256, n * 3 * 100, np.uint8).tobytes()
        for _ in range(n // 100):
            f.write(row)


def big_csv(p):
    line = "{0},Customer {0},2026-01-{1:02d},{2}.50,Dubai Marina branch,PAID,INV-{0:08d}\n"
    with open(p, "w", encoding="utf-8", buffering=8 * MB, newline="") as f:
        f.write("id,name,date,amount,branch,status,invoice\n")
        k = 0
        while f.tell() < TARGET:
            f.write("".join(line.format(k + i, i % 28 + 1, i) for i in range(50000)))
            k += 50000
    print("rows", k)


_CT = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Types xmlns='
       '"http://schemas.openxmlformats.org/package/2006/content-types">%s</Types>')


def big_xlsx(p):
    """1,000,000 rows of cells: 510 MB+ of sheet XML, stored uncompressed."""
    buf = io.BytesIO()
    import openpyxl
    wb = openpyxl.Workbook()
    wb.active["A1"] = 1
    wb.save(buf)
    src = zipfile.ZipFile(buf)
    with zipfile.ZipFile(p, "w", zipfile.ZIP_STORED, allowZip64=True) as z:
        for n in src.namelist():
            if n != "xl/worksheets/sheet1.xml":
                z.writestr(n, src.read(n))
        with z.open("xl/worksheets/sheet1.xml", "w", force_zip64=True) as f:
            f.write(b'<?xml version="1.0"?><worksheet xmlns="http://schemas.openxmlformats.org/'
                    b'spreadsheetml/2006/main"><sheetData>')
            size = 0
            k = 0
            while size < TARGET and k < 1_040_000:
                rows = []
                for i in range(k + 1, k + 10001):
                    rows.append('<row r="%d">%s</row>' % (i, "".join(
                        '<c r="%s%d" t="inlineStr"><is><t>Cell %d %s value</t></is></c>'
                        % (c, i, i, c) for c in "ABCDEFGH")))
                b = "".join(rows).encode()
                f.write(b)
                size += len(b)
                k += 10000
            f.write(b"</sheetData></worksheet>")
    print("rows", k)


def big_docx(p):
    """A photo report: a Word file with 510 MB+ of pictures."""
    import docx
    from docx.shared import Inches
    d = docx.Document()
    size = 0
    k = 0
    while size < TARGET:
        k += 1
        j = noise_jpeg(2480, 3508)
        size += len(j)
        d.add_paragraph(f"Photo {k}")
        d.add_picture(io.BytesIO(j), width=Inches(5))
    d.save(str(p))
    print("pictures", k)


def big_pptx(p):
    from pptx import Presentation
    from pptx.util import Inches
    d = Presentation()
    size = 0
    k = 0
    while size < TARGET:
        k += 1
        j = noise_jpeg(2480, 3508)
        size += len(j)
        s = d.slides.add_slide(d.slide_layouts[5])
        s.shapes.title.text = f"Slide {k}"
        s.shapes.add_picture(io.BytesIO(j), Inches(1), Inches(1), height=Inches(5))
    d.save(str(p))
    print("slides", k)


def paths_svg(p):
    """A map-style SVG: 510 MB of path data."""
    with open(p, "w", buffering=8 * MB) as f:
        f.write('<svg xmlns="http://www.w3.org/2000/svg" width="2000" height="2000">\n')
        k = 0
        while f.tell() < TARGET:
            f.write("".join(
                '<path d="M%d %d L%d %d L%d %d Z" fill="#%06x" stroke="black"/>\n' % (
                    (k + i) % 2000, i % 2000, (i * 7) % 2000, (i * 3) % 2000,
                    (i * 5) % 2000, (k + i * 11) % 2000, (k + i * 977) % 0xFFFFFF)
                for i in range(20000)))
            k += 20000
        f.write("</svg>\n")
    print("paths", k)


def deep_svg(p):
    """Small but deeply nested (300,000 groups): a stack-overflow test."""
    n = 300_000
    Path(p).write_text('<svg xmlns="http://www.w3.org/2000/svg" width="100" height="100">'
                       + "<g>" * n + '<rect width="50" height="50"/>' + "</g>" * n + "</svg>")


KINDS = {
    "scan.pdf": scan_pdf, "oneimg.pdf": oneimg_pdf, "text.pdf": text_pdf,
    "objects.pdf": objects_pdf, "attach.pdf": attach_pdf, "a0.pdf": a0_pdf,
    "pages.tif": multipage_tif, "many.tif": manypages_tif, "rgb.tif": rgb_tif, "rgb.bmp": rgb_bmp,
    "rgb.png": rgb_png, "rgb.jpg": rgb_jpg, "over.tif": over_tif, "big.csv": big_csv,
    "big.xlsx": big_xlsx, "big.docx": big_docx, "big.pptx": big_pptx,
    "paths.svg": paths_svg, "deep.svg": deep_svg,
}

if __name__ == "__main__":
    out = Path(sys.argv[1])
    out.mkdir(parents=True, exist_ok=True)
    for kind in sys.argv[2:] or KINDS:
        t = time.time()
        KINDS[kind](out / (kind + ".part"))      # so a half-made file is never used
        os.replace(out / (kind + ".part"), out / kind)
        print(f"{kind:12s} {os.path.getsize(out / kind) / 1e6:8.1f} MB  {time.time() - t:5.1f}s",
              flush=True)
