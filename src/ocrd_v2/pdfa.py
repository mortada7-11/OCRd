"""Structural PDF/A-2b checks (ISO 19005-2, level B) for searchable PDF output.

This is not a full PDF/A validator (use veraPDF for that); it checks the
requirements that apply to what the searchable PDF exporter writes, so a
regression is caught at export time and in default CI:

- header version 1.x (at most 1.7) followed by a binary comment line
- no encryption; a trailer ``/ID``
- a catalog XMP metadata stream (unfiltered) identifying ``pdfaid:part`` 2 and
  ``pdfaid:conformance`` B, with document info entries matching their XMP
  counterparts
- a ``GTS_PDFA1`` output intent with an embedded ICC profile matching the
  colour space of every page image
- page sizes of 3 to 14400 pt per side
- every font embedded; Type 2 CIDFonts with a ``CIDToGIDMap``; no text-showing
  operator (``Tj``, ``TJ``, ``'``, ``"``) in a page content stream showing CID 0
  (``.notdef``) of an Identity-H font (form XObjects are not inspected)
- no LZW compression, interpolated images, JavaScript, or embedded files
"""

from __future__ import annotations

import io
import re

import pikepdf
from pikepdf import Name

_HEADER = re.compile(rb"^%PDF-1\.([0-7])\r?\n%[\x80-\xff]{4}")
_INFO_TO_XMP = {"/Title": "dc:title", "/Author": "dc:creator", "/Producer": "pdf:Producer"}
_ICC_SIGNATURE_OFFSET = 36

PAGE_SIZE_LIMITS_PT = (3.0, 14400.0)
"""Smallest and largest page side PDF/A-2 allows (ISO 32000-1 Annex C), in points."""


def _filters(stream: pikepdf.Object) -> list[str]:
    value = stream.get("/Filter")
    if value is None:
        return []
    return [str(item) for item in value] if isinstance(value, pikepdf.Array) else [str(value)]


def _metadata_problems(pdf: pikepdf.Pdf) -> list[str]:
    stream = pdf.Root.get("/Metadata")
    if stream is None:
        return ["catalog has no XMP /Metadata stream (pdfaid identification missing)"]
    problems = []
    if _filters(stream):
        problems.append("XMP metadata stream must not be filtered")
    metadata = pdf.open_metadata()
    if metadata.get("pdfaid:part") != "2" or metadata.get("pdfaid:conformance") != "B":
        problems.append("XMP pdfaid:part/pdfaid:conformance must be 2/B")
    for key, xmp_key in _INFO_TO_XMP.items():
        info_value = pdf.docinfo.get(key)
        if info_value is None:
            continue
        xmp_value = metadata.get(xmp_key)
        if isinstance(xmp_value, list):
            xmp_value = xmp_value[0] if len(xmp_value) == 1 else None
        if str(info_value) != (str(xmp_value) if xmp_value is not None else None):
            problems.append(f"document info {key} does not match XMP {xmp_key}")
    return problems


def _output_intent_problems(pdf: pikepdf.Pdf) -> list[str]:
    intents = [
        intent for intent in pdf.Root.get("/OutputIntents", []) if intent.get("/S") == Name.GTS_PDFA1
    ]
    if len(intents) != 1:
        return ["exactly one GTS_PDFA1 OutputIntent is required"]
    profile = intents[0].get("/DestOutputProfile")
    if profile is None:
        return ["GTS_PDFA1 OutputIntent has no DestOutputProfile ICC stream"]
    data = profile.read_bytes()
    if data[_ICC_SIGNATURE_OFFSET : _ICC_SIGNATURE_OFFSET + 4] != b"acsp":
        return ["OutputIntent DestOutputProfile is not an ICC profile"]
    components = int(profile.get("/N", 0))
    problems = []
    for page_number, page in enumerate(pdf.pages, start=1):
        xobjects = page.get("/Resources", pikepdf.Dictionary()).get("/XObject", pikepdf.Dictionary())
        for image in (obj for obj in xobjects.values() if obj.get("/Subtype") == Name.Image):
            space = image.get("/ColorSpace")
            # DeviceGray is allowed with any output intent; RGB/CMYK need a matching one.
            needed = {"/DeviceRGB": 3, "/DeviceCMYK": 4}.get(str(space))
            if needed is not None and needed != components:
                problems.append(
                    f"page {page_number} image {space} does not match the {components}-component OutputIntent"
                )
    return problems


def _font_problems(pdf: pikepdf.Pdf) -> list[str]:
    problems = []
    for page_number, page in enumerate(pdf.pages, start=1):
        fonts = page.get("/Resources", pikepdf.Dictionary()).get("/Font", pikepdf.Dictionary())
        for name, font in fonts.items():
            descendants = font.get("/DescendantFonts", [font])
            for target in descendants:
                descriptor = target.get("/FontDescriptor")
                if descriptor is None or not any(
                    key in descriptor for key in ("/FontFile", "/FontFile2", "/FontFile3")
                ):
                    problems.append(f"page {page_number} font {name} is not embedded")
                if target.get("/Subtype") == Name.CIDFontType2 and "/CIDToGIDMap" not in target:
                    problems.append(f"page {page_number} font {name} has no CIDToGIDMap")
            if font.get("/Encoding") == Name("/Identity-H"):
                problems += _notdef_problems(page, str(name), page_number)
    return problems


def _shown_strings(operator: str, operands: list) -> list[bytes]:
    """The strings a text-showing operator (Tj, TJ, ', ") shows."""
    if operator in ("Tj", "'"):
        return [bytes(operands[0])]
    if operator == '"':
        return [bytes(operands[2])]
    if operator == "TJ":
        return [bytes(item) for item in operands[0] if isinstance(item, pikepdf.String)]
    return []


def _notdef_problems(page: pikepdf.Page, font_name: str, page_number: int) -> list[str]:
    current = None
    for instruction in pikepdf.parse_content_stream(page):
        if not isinstance(instruction, pikepdf.ContentStreamInstruction):
            continue  # inline image
        operands, operator = instruction.operands, str(instruction.operator)
        if operator == "Tf":
            current = str(operands[0])
        elif current == font_name:
            for codes in _shown_strings(operator, list(operands)):
                if any(codes[i : i + 2] == b"\x00\x00" for i in range(0, len(codes) - 1, 2)):
                    return [f"page {page_number} shows the .notdef glyph (CID 0) of font {font_name}"]
    return []


def _page_size_problems(pdf: pikepdf.Pdf) -> list[str]:
    low, high = PAGE_SIZE_LIMITS_PT
    problems = []
    for page_number, page in enumerate(pdf.pages, start=1):
        x0, y0, x1, y1 = (float(value) for value in page.mediabox)
        if not (low <= abs(x1 - x0) <= high and low <= abs(y1 - y0) <= high):
            problems.append(f"page {page_number} size must be {low:g} to {high:g} pt per side")
    return problems


def _object_problems(pdf: pikepdf.Pdf) -> list[str]:
    problems = set()
    for obj in pdf.objects:
        if not isinstance(obj, (pikepdf.Dictionary, pikepdf.Stream)):
            continue
        if isinstance(obj, pikepdf.Stream) and "/LZWDecode" in _filters(obj):
            problems.add("LZW compression is not allowed")
        if obj.get("/Subtype") == Name.Image and bool(obj.get("/Interpolate", False)):
            problems.add("images must not request interpolation")
        if obj.get("/S") == Name.JavaScript:
            problems.add("JavaScript actions are not allowed")
    names = pdf.Root.get("/Names", pikepdf.Dictionary())
    if "/JavaScript" in names:
        problems.add("JavaScript name tree is not allowed")
    if "/EmbeddedFiles" in names:
        problems.add("embedded files are not allowed in this profile")
    return sorted(problems)


def pdfa_2b_problems(pdf_bytes: bytes) -> list[str]:
    """Return PDF/A-2b requirement violations found in ``pdf_bytes`` (empty if none)."""
    problems = []
    if not _HEADER.match(pdf_bytes[:32]):
        problems.append("header must be %PDF-1.0 to %PDF-1.7 followed by a binary comment")
    with pikepdf.open(io.BytesIO(pdf_bytes)) as pdf:
        if pdf.is_encrypted:
            problems.append("encryption is not allowed")
        if "/ID" not in pdf.trailer:
            problems.append("trailer has no /ID")
        problems += _metadata_problems(pdf)
        problems += _output_intent_problems(pdf)
        problems += _page_size_problems(pdf)
        problems += _font_problems(pdf)
        problems += _object_problems(pdf)
    return problems
