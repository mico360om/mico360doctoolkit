"""Open input PDFs with PyMuPDF, repairing a pattern MuPDF wrongly calls a
"compression bomb".

MuPDF won't unpack more image data than the image needs once that is over
100 MB, and reports any excess as "compression bomb detected". MuPDF 1.27
then fails the whole page (and text extraction, image extraction and saving),
while 1.28 quietly leaves the image out. Some PDF writers break this rule
harmlessly. AutoCAD's PDF plotter, for one, stores big, mostly blank plot
images as Flate + ASCII85 and pads the last ASCII85 group, so the data runs a
couple of bytes long. Every PyMuPDF-based tool then failed on a perfectly good
drawing.

:func:`open_pdf` re-encodes such images, in memory, as plain Flate data. MuPDF
reads Flate image data only as far as the image needs, so the check is never
reached, and the pixels are byte-for-byte the same. The file on disk is not
touched.
"""
from __future__ import annotations

import base64
import binascii
import re
import zlib

from mico360.logging_setup import get_logger

log = get_logger("mico360.pdf_open")

# MuPDF refuses to unpack more than max(the image's own size, 100 MiB) of data
# (MIN_BOMB in its stream reader), so data under 100 MiB can never trip the
# check. Repair from a bit lower, in case that floor is ever lowered.
_REPAIR_FROM = 64 << 20
# An image bigger than this can't be rendered anyway: leave it to MuPDF rather
# than unpack gigabytes here.
_REPAIR_UP_TO = 1 << 30

# A85 / AHx last in the chain is what makes MuPDF unpack the whole stream up
# front (and check it). With an image codec last (Flate, DCT, JPX...) it reads
# only what the image needs. The repair handles chains of these filters only.
_A85 = {"/ASCII85Decode", "/A85"}
_AHX = {"/ASCIIHexDecode", "/AHx"}
_FLATE = {"/FlateDecode", "/Fl"}
_A85_CHARS = bytes(range(33, 118))          # '!'..'u'
_HEX_CHARS = b"0123456789abcdefABCDEF"
_WHITESPACE = b" \t\r\n\x0c\x00"
_NAME = re.compile(r"/[^\s/\[\]<>()]+")

# Colour channels per colour space; others count as unknown.
_CHANNELS = {"/DeviceGray": 1, "/G": 1, "/CalGray": 1, "/Indexed": 1, "/I": 1,
             "/Separation": 1, "/DeviceRGB": 3, "/RGB": 3, "/CalRGB": 3,
             "/Lab": 3, "/DeviceCMYK": 4, "/CMYK": 4}


def open_pdf(path):
    """``fitz.open(path)``, with the images described above repaired when the
    file is a PDF. Use it for every input PDF a tool reads with PyMuPDF."""
    import fitz
    doc = fitz.open(str(path))
    try:
        repair_overlong_images(doc)
    except Exception:                        # never stop a tool over a repair
        log.warning("couldn't check %s for oversized image data", path, exc_info=True)
    return doc


def repair_overlong_images(doc) -> int:
    """Re-encode, in *doc* (an open PyMuPDF document), every large image that
    MuPDF would refuse as a "compression bomb" as plain Flate data. Returns how
    many were re-encoded. Usually none: only image dictionaries are read, and
    only an image of over 64 MB with ASCII85 / ASCIIHex data is unpacked."""
    if not getattr(doc, "is_pdf", False) or getattr(doc, "needs_pass", False):
        return 0
    fixed = 0
    for xref in range(1, doc.xref_length()):
        try:
            data = _overlong_image_data(doc, xref)
            if data is None:
                continue
            doc.update_stream(xref, data)    # Flate-compressed, /Filter set to match
            doc.xref_set_key(xref, "DecodeParms", "null")
            fixed += 1
            log.info("re-encoded image %d (%d MB) that MuPDF would refuse to unpack",
                     xref, len(data) >> 20)
        except Exception:                    # one bad object mustn't stop the rest
            log.debug("image %d: repair skipped", xref, exc_info=True)
    return fixed


def _key(doc, xref: int, name: str) -> tuple[str, str]:
    try:
        return doc.xref_get_key(xref, name)
    except Exception:
        return ("null", "null")


def _channels(doc, xref: int) -> int | None:
    """Colour channels of image *xref*, or None when not worked out here."""
    kind, cs = _key(doc, xref, "ColorSpace")
    if kind == "xref":                       # an indirect colour space
        try:
            cs = doc.xref_object(int(cs.split()[0]), compressed=True)
        except Exception:
            return None
    names = _NAME.findall(cs)
    if not names:
        return None
    if names[0] == "/ICCBased":
        ref = re.search(r"(\d+)\s+\d+\s+R", cs)
        n = _key(doc, int(ref.group(1)), "N") if ref else ("null", "")
        return int(n[1]) if n[0] == "int" else None
    return _CHANNELS.get(names[0])


def _overlong_image_data(doc, xref: int) -> bytes | None:
    """The decoded data of image *xref* if it is longer than the image needs
    and big enough for MuPDF to refuse it, else None (the image is then left
    exactly as it is)."""
    if _key(doc, xref, "Subtype") != ("name", "/Image"):
        return None
    kind, value = _key(doc, xref, "Filter")
    if kind not in ("name", "array"):
        return None
    chain = _NAME.findall(value)
    if not chain or chain[-1] not in _A85 | _AHX:
        return None
    if any(f not in _A85 | _AHX | _FLATE for f in chain):
        return None
    # Decode parameters mean a predictor or similar: not handled here.
    parms_kind, parms = _key(doc, xref, "DecodeParms")
    if parms_kind in ("dict", "xref") or "<<" in parms or " R" in parms:
        return None
    try:
        w = int(_key(doc, xref, "Width")[1])
        h = int(_key(doc, xref, "Height")[1])
    except ValueError:
        return None
    if _key(doc, xref, "ImageMask")[1] == "true":
        n, bpc = 1, 1
    else:
        bpc_kind, bpc = _key(doc, xref, "BitsPerComponent")
        bpc = int(bpc) if bpc_kind == "int" else 8
        n = _channels(doc, xref)
    # The size the image needs; with the channels unknown, an upper bound
    # (4, CMYK) to decide whether to look, and only the floor to compare with.
    need = ((w * (n or 4) * bpc + 7) // 8) * h
    if need + (1 << 20) < _REPAIR_FROM or need > _REPAIR_UP_TO:
        return None
    allowed = max(need if n else 0, _REPAIR_FROM)
    # Room for ASCII expansion, but a real bomb mustn't fill memory: past the
    # limit the image is left to MuPDF.
    limit = need * 3 + (1 << 20)
    data = doc.xref_stream_raw(xref)
    for i, name in enumerate(chain):
        last = i == len(chain) - 1
        if name in _FLATE:
            data = _inflate(data, limit)
        elif name in _A85:
            data = _a85_clean(data)
            # Count before decoding: data that fits needs no repair.
            if last and data is not None and _a85_length(data) <= allowed:
                return None
            data = _a85_decode(data) if data is not None else None
        else:
            data = _ahx_clean(data)
            if last and data is not None and len(data) // 2 <= allowed:
                return None
            data = binascii.unhexlify(data) if data is not None else None
        if data is None or len(data) >= limit:
            return None
    return data if len(data) > allowed else None


def _inflate(data: bytes, limit: int) -> bytes | None:
    try:
        return zlib.decompressobj().decompress(data, limit)   # junk after the end is ignored, as MuPDF does
    except zlib.error:
        return None


def _ahx_clean(data: bytes) -> bytes | None:
    end = data.find(b">")
    data = (data[:end] if end >= 0 else data).translate(None, _WHITESPACE)
    if data.translate(None, _HEX_CHARS):
        return None                          # not valid hex
    return data + b"0" if len(data) % 2 else data   # a missing last digit is 0


def _a85_clean(data: bytes) -> bytes | None:
    """ASCII85 text as bare 5-character groups (plus a short last group), or
    None when it isn't valid ASCII85."""
    end = data.find(b"~>")
    data = (data[:end] if end >= 0 else data).translate(None, _WHITESPACE)
    if data.startswith(b"<~"):
        data = data[2:]
    data = data.replace(b"z", b"!!!!!")      # 'z' stands for four zero bytes
    return None if data.translate(None, _A85_CHARS) else data


def _a85_length(clean: bytes) -> int:
    full, rem = divmod(len(clean), 5)
    return full * 4 + max(0, rem - 1)


def _a85_decode(clean: bytes) -> bytes | None:
    """Decode text from :func:`_a85_clean`. base64.a85decode is pure Python
    (about 16 s for a 134 MB image), so whole groups go through numpy (0.3 s)."""
    full, rem = divmod(len(clean), 5)
    try:
        import numpy as np
    except Exception:                        # pragma: no cover - numpy ships with the app
        try:
            return base64.a85decode(clean)
        except ValueError:
            return None
    out = bytearray()
    step = 1 << 22                           # groups per pass: ~16 MB arrays
    top = np.uint32(0xFFFFFFFF)
    for start in range(0, full, step):
        count = min(step, full - start)
        g = np.frombuffer(clean, np.uint8, count=count * 5, offset=start * 5)
        g = g.reshape(count, 5)
        v = g[:, 0].astype(np.uint32) - 33   # the first four digits fit in 32 bits
        for k in (1, 2, 3):
            v *= 85
            v += g[:, k]
            v -= 33
        last = g[:, 4].astype(np.uint32) - 33
        if (v > (top - last) // 85).any():
            return None                      # a group over 2^32: not valid ASCII85
        v *= 85
        v += last
        out += v.astype(">u4").tobytes()
    if rem > 1:                              # a short last group of rem-1 bytes
        try:
            out += base64.a85decode(clean[full * 5:])
        except ValueError:
            return None
    return bytes(out)
