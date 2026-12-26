"""Searchable PDF exporter: original page rasters plus an invisible text layer.

Reads only the canonical document and the normalized (8-bit) page images. Each
page image is embedded losslessly as the page's full appearance (stamps, figures and
layout included); on top of it the page's overlay ``text_lines`` (Phase 0: the
PP-OCRv6 line-box path, ADR 0002) are written as invisible (render mode 3),
selectable text in reading order. Pages without text lines fall back to
lines approximated from block boxes (``approximate_text_lines``).

Text is shown with an embedded one-glyph font whose ToUnicode CMap maps every
character code back to its logical Unicode character, so extraction returns
exactly the canonical text: no Arabic shaping or presentation forms. Each
line's glyphs are placed in the order the reference extractor (PDFium) turns
back into logical order (``bidi.text_layer_order``); the stored canonical text
is never reordered.
"""

from __future__ import annotations

import io
import math
import struct
from dataclasses import dataclass
from importlib.resources import files
from typing import Any, Mapping, Sequence

import pikepdf
from pikepdf import Array, Dictionary, Name
from PIL import Image

from .bidi import is_right_to_left, text_layer_order
from .canonical import (
    CanonicalDocument,
    Page,
    TextLine,
    approximate_text_lines,
    validate_canonical_document,
)
from .engine_port import NormalizedPage
from .errors import ExportError
from .pdfa import PAGE_SIZE_LIMITS_PT, pdfa_2b_problems

DEFAULT_DPI = 300.0
"""Page image resolution assumed when neither ``dpi`` nor the image metadata gives one."""

GLYPH_ADVANCE = 500
"""Advance width of the glyphless font's glyph for every character but the space, in 1/1000 em."""

SPACE_ADVANCE = 250
"""Advance width of the space glyph: under pdf.js's 0.6 em word-gap threshold even at _MAX_STRETCH."""

# Image dpi metadata outside this range is ignored: 72/96 dpi are what editors and
# screenshots write when no scan resolution is known.
_PLAUSIBLE_SCAN_DPI = (100.0, 4800.0)
_GLYPH_HEIGHT = 0.8  # fraction of the line box height covered by glyph boxes
_MAX_STRETCH = 200.0  # maximum horizontal scaling (percent) used to fill a line box
_MIN_FONT_SIZE = 0.01  # for degenerate (zero-height) line boxes
_ROW_GAP = 0.01  # points between consecutive rows' glyph bands (content numbers have 3 decimals)
# PDFium's text-object box can extend past the em box (1.5% of the font size
# measured in PDFium 159); bands are kept apart as if it were this fraction.
_OBJECT_BOX_MARGIN = 0.05
# PDFium batches consecutive text objects whose baselines are within half the
# larger (stretched) glyph width: 0.5 em at the maximum stretch.
_BATCH_BASELINE_DISTANCE = GLYPH_ADVANCE / 1000 * _MAX_STRETCH / 100 / 2
_FONT_NAME = "OcrdGlyphless"
_BOX_GID, _SPACE_GID = 1, 2  # glyph ids in glyphless.ttf
_PRODUCER = "OCRd-V2 searchable PDF exporter"
_SRGB = "sRGB IEC61966-2.1"
_MAX_CODES = 0xFFFF
_BFCHAR_CHUNK = 100  # PDF limit on entries per beginbfchar block


def _advance(char: str) -> int:
    return SPACE_ADVANCE if char == " " else GLYPH_ADVANCE


def _asset(name: str) -> bytes:
    return files("ocrd_v2").joinpath("assets", name).read_bytes()


def _pdf_number(value: float) -> str:
    """Compact fixed-point number for content streams (deterministic)."""
    text = f"{value:.3f}".rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


# --- invisible text font -------------------------------------------------------


class _TextLayerFont:
    """Type0/Identity-H font over the glyphless TTF; codes are allocated per character."""

    def __init__(self) -> None:
        self._codes: dict[str, int] = {}

    def encode(self, text: str) -> str:
        """Hex string of 2-byte codes (CID 0, the .notdef glyph, is never used)."""
        out = []
        for char in text:
            code = self._codes.get(char)
            if code is None:
                if len(self._codes) >= _MAX_CODES:
                    raise ExportError("too many distinct characters for the PDF text layer")
                code = self._codes[char] = len(self._codes) + 1
            out.append(f"{code:04X}")
        return "".join(out)

    def _to_unicode(self) -> bytes:
        entries = [
            f"<{code:04X}> <{char.encode('utf-16-be').hex().upper()}>"
            for char, code in self._codes.items()
        ]
        blocks = []
        for start in range(0, len(entries), _BFCHAR_CHUNK):
            chunk = entries[start : start + _BFCHAR_CHUNK]
            blocks.append(f"{len(chunk)} beginbfchar\n" + "\n".join(chunk) + "\nendbfchar")
        return (
            "/CIDInit /ProcSet findresource begin\n12 dict begin\nbegincmap\n"
            "/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def\n"
            "/CMapName /Adobe-Identity-UCS def\n/CMapType 2 def\n"
            "1 begincodespacerange\n<0000> <FFFF>\nendcodespacerange\n"
            + "\n".join(blocks)
            + "\nendcmap\nCMapName currentdict /CMap defineresource pop\nend\nend\n"
        ).encode("ascii")

    def build(self, pdf: pikepdf.Pdf) -> pikepdf.Object:
        font_program = _asset("glyphless.ttf")
        font_file = pikepdf.Stream(pdf, font_program)
        font_file.Length1 = len(font_program)
        descriptor = Dictionary(
            Type=Name.FontDescriptor,
            FontName=Name("/" + _FONT_NAME),
            Flags=4,  # symbolic
            FontBBox=Array([0, 0, GLYPH_ADVANCE, 1000]),
            ItalicAngle=0,
            Ascent=1000,
            Descent=0,
            CapHeight=1000,
            StemV=80,
            FontFile2=pdf.make_indirect(font_file),
        )
        # Code 0 keeps .notdef but is never shown; the space gets the narrow glyph.
        gids = [_SPACE_GID if char == " " else _BOX_GID for char in self._codes]
        cid_to_gid = struct.pack(f">{len(gids) + 1}H", 0, *gids)
        widths = Array([self._codes[" "], Array([SPACE_ADVANCE])]) if " " in self._codes else Array()
        cid_font = Dictionary(
            Type=Name.Font,
            Subtype=Name.CIDFontType2,
            BaseFont=Name("/" + _FONT_NAME),
            CIDSystemInfo=Dictionary(
                Registry=pikepdf.String("Adobe"), Ordering=pikepdf.String("Identity"), Supplement=0
            ),
            FontDescriptor=pdf.make_indirect(descriptor),
            DW=GLYPH_ADVANCE,
            W=widths,
            CIDToGIDMap=pdf.make_indirect(pikepdf.Stream(pdf, cid_to_gid)),
        )
        return pdf.make_indirect(
            Dictionary(
                Type=Name.Font,
                Subtype=Name.Type0,
                BaseFont=Name("/" + _FONT_NAME),
                Encoding=Name("/Identity-H"),
                DescendantFonts=Array([pdf.make_indirect(cid_font)]),
                ToUnicode=pdf.make_indirect(pikepdf.Stream(pdf, self._to_unicode())),
            )
        )


# --- page raster -----------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Raster:
    width: int
    height: int
    dpi: tuple[float, float] | None
    colors: int
    data: bytes
    is_jpeg: bool = False


def _decode_raster(page_image: NormalizedPage) -> _Raster:
    """Get the normalized raster, reusing its JPEG scan when one is available."""
    page_number = page_image.index + 1
    try:
        with Image.open(io.BytesIO(page_image.image_bytes)) as image:
            image.load()
            dpi = image.info.get("dpi")
            source_mode = image.mode
            mode = "L" if source_mode in ("1", "L") else "RGB"
            valid_dpi = None
            low, high = _PLAUSIBLE_SCAN_DPI
            if dpi and all(low <= float(value) <= high for value in dpi[:2]):
                # PNG stores pixels per metre as integers (150 dpi reads as 149.99).
                valid_dpi = (round(float(dpi[0]), 1), round(float(dpi[1]), 1))
            if page_image.source_jpeg is not None:
                with Image.open(io.BytesIO(page_image.source_jpeg)) as jpeg:
                    if (
                        jpeg.format == "JPEG"
                        and jpeg.size == image.size
                        and jpeg.mode in ("L", "RGB")
                    ):
                        return _Raster(
                            width=jpeg.width,
                            height=jpeg.height,
                            dpi=valid_dpi,
                            colors=1 if jpeg.mode == "L" else 3,
                            data=page_image.source_jpeg,
                            is_jpeg=True,
                        )
            pixels = None if source_mode.startswith(("I", "F")) else image.convert(mode)
    except Exception as exc:
        raise ExportError(f"cannot decode the image of page {page_number}: {exc}") from exc
    if pixels is None:
        # Converting 16/32-bit samples to 8 bits clips them (a 16-bit page turns white).
        raise ExportError(
            f"the image of page {page_number} is {source_mode}; searchable PDF pages embed "
            "8-bit images (normalize_image produces them)"
        )
    buffer = io.BytesIO()
    pixels.save(buffer, format="PNG")
    png = buffer.getvalue()
    idat = []
    offset = 8
    while offset < len(png):  # PNG chunks: length, type, data, CRC
        (length,) = struct.unpack(">I", png[offset : offset + 4])
        kind = png[offset + 4 : offset + 8]
        if kind == b"IDAT":
            idat.append(png[offset + 8 : offset + 8 + length])
        offset += 12 + length
    return _Raster(
        width=pixels.width,
        height=pixels.height,
        dpi=valid_dpi,
        colors=1 if mode == "L" else 3,
        data=b"".join(idat),
    )


def _image_xobject(pdf: pikepdf.Pdf, raster: _Raster) -> pikepdf.Object:
    image = pikepdf.Stream(
        pdf,
        raster.data,
        Type=Name.XObject,
        Subtype=Name.Image,
        Width=raster.width,
        Height=raster.height,
        ColorSpace=Name.DeviceGray if raster.colors == 1 else Name.DeviceRGB,
        BitsPerComponent=8,
        Filter=Name.DCTDecode if raster.is_jpeg else Name.FlateDecode,
    )
    if not raster.is_jpeg:
        image.DecodeParms = Dictionary(
            Predictor=15, Colors=raster.colors, BitsPerComponent=8, Columns=raster.width
        )
    return image


# --- pages ----------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _LineBox:
    """A text line's box in PDF points (origin bottom-left)."""

    text: str
    left: float
    right: float
    bottom: float
    top: float

    @property
    def height(self) -> float:
        return self.top - self.bottom


def _line_boxes(
    lines: list[TextLine], *, scale_x: float, scale_y: float, page_height_pt: float
) -> list[_LineBox]:
    return [
        _LineBox(
            text=line.text,
            left=line.bbox[0] * scale_x,
            right=line.bbox[2] * scale_x,
            bottom=page_height_pt - line.bbox[3] * scale_y,
            top=page_height_pt - line.bbox[1] * scale_y,
        )
        for line in lines
        if line.text.strip()
    ]


def _same_row(a: _LineBox, b: _LineBox) -> bool:
    overlap = min(a.top, b.top) - max(a.bottom, b.bottom)
    return overlap >= 0.5 * min(a.height, b.height)


def _extraction_order(row: list[_LineBox]) -> list[_LineBox]:
    """The order PDFium reads a row's lines in: by x, reversed for a right-to-left row."""
    physical = sorted(row, key=lambda box: (box.left, box.right))
    right_to_left = is_right_to_left(" ".join(box.text for box in physical))
    return physical[::-1] if right_to_left else physical


def _rows(boxes: list[_LineBox]) -> list[list[_LineBox]]:
    """Group consecutive (reading-order) lines that share a visual row.

    PDFium joins text objects on one baseline into a single line (ordered by x)
    before applying its bidi rule, so a row's glyph order must be computed for
    the whole row. A line joins the row only if PDFium would then still read the
    row's lines in reading order; otherwise it starts a row of its own.
    """
    rows: list[list[_LineBox]] = []
    for box in boxes:
        candidate = [*rows[-1], box] if rows and _same_row(rows[-1][-1], box) else None
        if candidate and _extraction_order(candidate) == candidate:
            rows[-1] = candidate
        else:
            rows.append([box])
    return rows


@dataclass(slots=True)
class _GlyphBand:
    """Vertical span of a row's glyph boxes in PDF points: baseline to baseline + font size."""

    bottom: float
    top: float

    @property
    def middle(self) -> float:
        return (self.bottom + self.top) / 2


def _glyph_bands(rows: list[list[_LineBox]]) -> list[_GlyphBand]:
    """Each row's glyph band: the central _GLYPH_HEIGHT of the row, kept apart from its neighbours."""
    bands = []
    for row in rows:
        bottom = min(box.bottom for box in row)
        height = max(box.top for box in row) - bottom
        margin = height * (1 - _GLYPH_HEIGHT) / 2
        bands.append(_GlyphBand(bottom + margin, bottom + height - margin))
    for _ in range(len(bands)):  # shrinking a band can affect its other neighbour
        if not any([_separate(first, second) for first, second in zip(bands, bands[1:])]):
            break
    return bands


def _separate(first: _GlyphBand, second: _GlyphBand) -> bool:
    """Shrink two consecutive rows' bands so PDFium ends the line between them.

    PDFium ends a line when consecutive text objects' boxes do not overlap
    vertically, but first batches objects whose baselines are within half a
    (stretched) glyph width and re-sorts them by x. So overlapping bands are
    split in the middle of the overlap (on a tie the row read first keeps the
    upper part), then the upper band's baseline is raised until the baselines
    are far enough apart. Returns whether a band changed.
    """
    upper, lower = (first, second) if first.middle >= second.middle else (second, first)
    before = (upper.bottom, lower.top)
    m = _OBJECT_BOX_MARGIN
    lower_box_top = lower.top + m * (lower.top - lower.bottom)
    upper_box_bottom = upper.bottom - m * (upper.top - upper.bottom)
    if lower_box_top > upper_box_bottom - _ROW_GAP:
        split = (max(lower.bottom, upper.bottom) + min(lower.top, upper.top)) / 2
        # Solved so the boxes, margin included, end _ROW_GAP / 2 either side of the split.
        upper.bottom = max(upper.bottom, (split + _ROW_GAP / 2 + m * upper.top) / (1 + m))
        lower.top = min(lower.top, (split - _ROW_GAP / 2 + m * lower.bottom) / (1 + m))
    # upper.bottom - lower.bottom > k * (upper.top - upper.bottom); the lower band is
    # thinner than that distance already.
    k = _BATCH_BASELINE_DISTANCE
    upper.bottom = max(upper.bottom, (lower.bottom + k * upper.top) / (1 + k) + _ROW_GAP)
    return (upper.bottom, lower.top) != before


def _row_ops(row: list[_LineBox], band: _GlyphBand, font: _TextLayerFont) -> list[str]:
    """Show a row's lines at their boxes, on the band's shared baseline.

    The row's logical text joins its lines in the order the extractor will read
    them (left-to-right, or right-to-left for a right-to-left row); its glyph
    order is split across the lines' boxes from left to right, each but the last
    ending with the joining space so no space is generated. In a row mixing
    directions a box can therefore show glyphs of its neighbour: extraction is
    exact, selection highlights may be shifted between the row's boxes.
    """
    physical = sorted(row, key=lambda box: (box.left, box.right))
    glyphs = text_layer_order(" ".join(box.text for box in _extraction_order(row)))
    size = max(band.top - band.bottom, _MIN_FONT_SIZE)
    baseline = band.bottom
    ops: list[str] = []
    start = 0
    for position, box in enumerate(physical):
        count = len(box.text) + (1 if position < len(physical) - 1 else 0)
        part = glyphs[start : start + count]
        start += count
        natural_w = sum(_advance(char) for char in part) / 1000.0 * size
        box_w = max(box.right - box.left, 0.0)
        # Capped so stretched glyphs cannot make the extractor merge rows.
        horizontal = min(max(100.0 * box_w / natural_w, 0.1), _MAX_STRETCH)
        shown_w = natural_w * horizontal / 100.0
        x = box.right - shown_w if is_right_to_left(box.text) else box.left
        ops.append(
            f"/F0 {_pdf_number(size)} Tf {_pdf_number(horizontal)} Tz "
            f"1 0 0 1 {_pdf_number(x)} {_pdf_number(baseline)} Tm <{font.encode(part)}> Tj"
        )
    return ops


def _text_layer_ops(
    lines: list[TextLine],
    font: _TextLayerFont,
    *,
    scale_x: float,
    scale_y: float,
    page_height_pt: float,
) -> list[str]:
    boxes = _line_boxes(lines, scale_x=scale_x, scale_y=scale_y, page_height_pt=page_height_pt)
    rows = _rows(boxes)
    return [op for row, band in zip(rows, _glyph_bands(rows)) for op in _row_ops(row, band, font)]


def _page_size_pt(raster: _Raster, dpi: float | None, *, page_number: int) -> tuple[float, float]:
    """The page image's size in points at ``dpi``, else its own resolution, else DEFAULT_DPI."""
    dpi_x, dpi_y = (dpi, dpi) if dpi else (raster.dpi or (DEFAULT_DPI, DEFAULT_DPI))
    width_pt, height_pt = raster.width * 72.0 / dpi_x, raster.height * 72.0 / dpi_y
    low, high = PAGE_SIZE_LIMITS_PT
    if not (low <= width_pt <= high and low <= height_pt <= high):
        raise ExportError(
            f"page {page_number} would be {width_pt:.1f} x {height_pt:.1f} pt at "
            f"{dpi_x:g} x {dpi_y:g} dpi; PDF pages must be {low:g} to {high:g} pt per side"
        )
    return width_pt, height_pt


def _text_lines_for_text_layer(page: Page) -> list[TextLine]:
    if page.text_lines:
        return page.text_lines_in_reading_order()
    return approximate_text_lines(page.blocks)


def canonical_to_searchable_pdf(
    document: CanonicalDocument | Mapping[str, Any],
    *,
    page_images: Sequence[NormalizedPage],
    pdfa: bool = False,
    dpi: float | None = None,
) -> bytes:
    """Render a searchable PDF: each page image plus an invisible logical-Unicode text layer.

    ``page_images`` must contain the normalized image of every canonical page
    (matched by ``index``). The PDF page size is the image size at ``dpi``, else
    the image's own resolution metadata, else :data:`DEFAULT_DPI`. Line boxes
    (canonical page pixels) are scaled onto the page. Output is deterministic.
    """
    if dpi is not None and not (math.isfinite(dpi) and dpi > 0):
        raise ExportError(f"searchable PDF dpi must be a positive number, got {dpi!r}")
    validated = validate_canonical_document(document)
    images = {image.index: image for image in page_images}
    pdf = pikepdf.new()
    font = _TextLayerFont()
    for page in validated.pages:
        page_image = images.get(page.index)
        if page_image is None:
            raise ExportError(f"searchable PDF needs the page image for page {page.index + 1}")
        raster = _decode_raster(page_image)
        width_pt, height_pt = _page_size_pt(raster, dpi, page_number=page.index + 1)
        ops = [f"q {_pdf_number(width_pt)} 0 0 {_pdf_number(height_pt)} 0 0 cm /Im0 Do Q"]
        text_ops = _text_layer_ops(
            _text_lines_for_text_layer(page),
            font,
            scale_x=width_pt / page.width,
            scale_y=height_pt / page.height,
            page_height_pt=height_pt,
        )
        if text_ops:
            ops += ["BT", "3 Tr", *text_ops, "ET"]
        pdf_page = pdf.add_blank_page(page_size=(width_pt, height_pt))
        pdf_page.Resources = Dictionary(XObject=Dictionary(Im0=_image_xobject(pdf, raster)))
        pdf_page.Contents = pdf.make_stream("\n".join(ops).encode("ascii"))
    font_dict = font.build(pdf)  # built last: the ToUnicode CMap needs every character
    for pdf_page in pdf.pages:
        pdf_page.Resources.Font = Dictionary(F0=font_dict)
    pdf.docinfo[Name.Title] = validated.source.name
    pdf.docinfo[Name.Producer] = _PRODUCER
    if pdfa:
        _make_pdfa_2b(pdf)
    output = io.BytesIO()
    pdf.save(output, deterministic_id=True, min_version="1.7")
    pdf_bytes = output.getvalue()
    if pdfa and (problems := pdfa_2b_problems(pdf_bytes)):
        raise ExportError("searchable PDF is not PDF/A-2b: " + "; ".join(problems))
    return pdf_bytes


def _make_pdfa_2b(pdf: pikepdf.Pdf) -> None:
    """Add the PDF/A-2b output intent (sRGB) and XMP identification (no timestamps)."""
    profile = pikepdf.Stream(pdf, _asset("srgb.icc"))
    profile.N = 3
    pdf.Root.OutputIntents = Array(
        [
            Dictionary(
                Type=Name.OutputIntent,
                S=Name.GTS_PDFA1,
                OutputConditionIdentifier=pikepdf.String(_SRGB),
                Info=pikepdf.String(_SRGB),
                DestOutputProfile=pdf.make_indirect(profile),
            )
        ]
    )
    with pdf.open_metadata(set_pikepdf_as_editor=False) as metadata:
        metadata.load_from_docinfo(pdf.docinfo)
        metadata["pdfaid:part"] = "2"
        metadata["pdfaid:conformance"] = "B"
