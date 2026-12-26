"""Regenerate the searchable-PDF assets in ``src/ocrd_v2/assets/``.

Needs the ``dev`` extra (fontTools) plus Pillow with LittleCMS. Run
``python tools/build_searchable_pdf_assets.py``; the output is byte-for-byte
reproducible.

``glyphless.ttf``: the invisible text layer uses one glyph for every character
code (the ToUnicode CMap carries the text), like Tesseract's ``pdf.ttf``:

- GID 0 ``.notdef`` (never referenced by the exporter; PDF/A forbids it)
- GID 1 ``box``: a rectangle filling the 500 x 1000 advance/em box, so viewers
  get character boxes covering the line box. It is never painted: the text
  layer uses text render mode 3 (invisible).
- GID 2 `space`: a 250 x 1000 box for U+0020. Kept at half width so that
  even at the exporter's maximum horizontal stretch (200%) a space stays under
  0.6 em, the width at which pdf.js treats a space as a gap and splits words
  into separate items (which it then leaves in visual order for Arabic).

``srgb.icc``: the sRGB IEC61966-2.1 profile used as the PDF/A output intent.
LittleCMS writes an ICC v4.4 header stamped with the current date; the header
version is pinned to 4.2 (ICC.1:2004-10, the edition PDF/A-2 references; the
profile only uses tag types valid in 4.2) and the date is fixed.
"""

from __future__ import annotations

import struct
from pathlib import Path

from fontTools.fontBuilder import FontBuilder
from fontTools.pens.ttGlyphPen import TTGlyphPen
from PIL import ImageCms

ASSETS = Path(__file__).resolve().parents[1] / "src" / "ocrd_v2" / "assets"

UNITS_PER_EM = 1000
ADVANCE = 500  # must match GLYPH_ADVANCE in ocrd_v2.searchable_pdf (PDF/A width consistency)
SPACE_ADVANCE = 250  # must match SPACE_ADVANCE in ocrd_v2.searchable_pdf
FONT_TIMESTAMP = 0  # head.created/modified (seconds since 1904-01-01)

ICC_VERSION_4_2 = bytes.fromhex("04200000")
ICC_DATE = struct.pack(">6H", 2026, 1, 1, 0, 0, 0)


def box_glyph(width: int):
    pen = TTGlyphPen(None)
    pen.moveTo((0, 0))
    pen.lineTo((0, UNITS_PER_EM))
    pen.lineTo((width, UNITS_PER_EM))
    pen.lineTo((width, 0))
    pen.closePath()
    return pen.glyph()


def build_glyphless_font() -> bytes:
    builder = FontBuilder(UNITS_PER_EM, isTTF=True)
    builder.setupGlyphOrder([".notdef", "box", "space"])
    builder.setupCharacterMap({})
    builder.setupGlyf(
        {".notdef": TTGlyphPen(None).glyph(), "box": box_glyph(ADVANCE), "space": box_glyph(SPACE_ADVANCE)}
    )
    builder.setupHorizontalMetrics(
        {".notdef": (ADVANCE, 0), "box": (ADVANCE, 0), "space": (SPACE_ADVANCE, 0)}
    )
    builder.setupHorizontalHeader(ascent=UNITS_PER_EM, descent=0)
    builder.setupNameTable(
        {"familyName": "OcrdGlyphless", "styleName": "Regular", "psName": "OcrdGlyphless"}
    )
    builder.setupOS2(
        sTypoAscender=UNITS_PER_EM, sTypoDescender=0, usWinAscent=UNITS_PER_EM, usWinDescent=0
    )
    builder.setupPost()
    builder.updateHead(created=FONT_TIMESTAMP, modified=FONT_TIMESTAMP)
    path = ASSETS / "glyphless.ttf.tmp"
    builder.save(str(path))
    data = path.read_bytes()
    path.unlink()
    return data


def build_srgb_icc() -> bytes:
    profile = bytearray(ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes())
    profile[8:12] = ICC_VERSION_4_2
    profile[24:36] = ICC_DATE
    profile[84:100] = bytes(16)  # profile ID: zero means "not computed"
    return bytes(profile)


if __name__ == "__main__":
    ASSETS.mkdir(parents=True, exist_ok=True)
    for name, data in (("glyphless.ttf", build_glyphless_font()), ("srgb.icc", build_srgb_icc())):
        target = ASSETS / name
        target.write_bytes(data)
        print(f"Wrote {target} ({len(data)} bytes)")
