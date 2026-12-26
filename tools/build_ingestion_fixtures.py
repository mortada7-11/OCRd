"""Regenerate the ingestion fixture documents in ``tests/fixtures/ingestion/``.

Needs the package installed with WeasyPrint's native libraries (see README,
"Reflowed PDF"). Run ``python tools/build_ingestion_fixtures.py`` from the
repository root. Fixture content is fixed, and the reflowed PDF is deterministic
for a given WeasyPrint version.

- ``born-digital-fr-ar.pdf``: a two-page born-digital PDF written by WeasyPrint
  (the reflowed PDF exporter), with embedded subset fonts and real ToUnicode maps.
  Page 1 is French with diacritics, page 2 is Arabic. Each line is in a single
  script, because PDF viewers disagree on copying mixed-script lines (ADR 0003).
- ``scanner-g4.tiff``: a two-page bilevel CCITT Group 4 TIFF at 150 dpi, the
  usual output of document scanners, made from golden-corpus pages 01 (French)
  and 03 (Arabic).
- ``office-fr-ar.docx``: a born-digital two-page Word document. Page 1 is French
  with diacritics, page 2 is right-to-left Arabic.
- ``office-scan.docx``: a one-page Word document holding only a bilevel 150 dpi
  scan of golden-corpus page 01, the way scanners and phone apps wrap scans.
- ``office-mixed.doc``: a legacy binary Word 97 document. Page 1 is a scan of
  golden-corpus page 03; page 2 is French native text. It is converted from DOCX
  by LibreOffice (``soffice`` on PATH); LibreOffice 24.2.7 rebuilds it byte for
  byte, but other LibreOffice versions may not.

The DOCX files are written directly (fixed ZIP timestamps), so they are reproducible.

``office-macro.doc`` is hand-made and not rebuilt here. It was made in Microsoft 365 Word,
following ticket 24's steps: one visible line plus benign ``AutoOpen`` and ``Document_Open``
VBA macros that only insert marker text.
"""

from __future__ import annotations

import io
import os
import struct
import subprocess
import tempfile
import zipfile
from pathlib import Path
from xml.sax.saxutils import escape

from PIL import Image

from ocrd_v2 import (
    SCHEMA_VERSION,
    Block,
    CanonicalDocument,
    EngineMetadata,
    Page,
    SourceMetadata,
    canonical_to_reflowed_pdf,
)

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "tests" / "fixtures" / "ingestion"
HOSTILE = OUT / "hostile"
CORPUS_PAGES = ROOT / "eval" / "corpus" / "pages"

BORN_DIGITAL_PAGES = (
    (
        ("heading", "Rapport trimestriel", "fra"),
        ("paragraph", "Les résultats du trimestre sont présentés ci-dessous.", "fra"),
        ("paragraph", "Élément clé : la qualité de la reconnaissance.", "fra"),
    ),
    (
        ("heading", "التقرير الفصلي", "ara"),
        ("paragraph", "تعرض النتائج أدناه بالتفصيل", "ara"),
    ),
)


def _born_digital_source() -> CanonicalDocument:
    pages = []
    for index, blocks in enumerate(BORN_DIGITAL_PAGES):
        pages.append(
            Page(
                index=index,
                width=1240,
                height=1754,
                blocks=[
                    Block(
                        id=f"p{index}-b{order}",
                        type=kind,
                        bbox=[100.0, 100.0 + 80 * order, 1140.0, 160.0 + 80 * order],
                        reading_order=order,
                        text=text,
                        language=language,
                    )
                    for order, (kind, text, language) in enumerate(blocks)
                ],
            )
        )
    return CanonicalDocument(
        schema_version=SCHEMA_VERSION,
        document_id="doc_ingestion_fixture",
        source=SourceMetadata(sha256="0" * 64, mime="image/png", name="fixture.png", size_bytes=1),
        page_count=len(pages),
        engine=EngineMetadata(name="fixture", model="fixture", pipeline_version="fixture"),
        pages=pages,
    )


def build_born_digital_pdf(path: Path) -> None:
    path.write_bytes(canonical_to_reflowed_pdf(_born_digital_source()))


def _bilevel(name: str) -> Image.Image:
    with Image.open(CORPUS_PAGES / name) as page:
        return page.convert("L").point(lambda v: 255 if v >= 160 else 0).convert("1")


def build_scanner_tiff(path: Path) -> None:
    frames = [_bilevel(name) for name in ("01-french-article.png", "03-arabic-article.png")]
    frames[0].save(
        path, format="TIFF", save_all=True, append_images=frames[1:], compression="group4", dpi=(150, 150)
    )


_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_WP = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"
_A = "http://schemas.openxmlformats.org/drawingml/2006/main"
_PIC = "http://schemas.openxmlformats.org/drawingml/2006/picture"
_EMU_PER_MM = 36000
_A4_TWIPS = (11906, 16838)
_MARGIN_TWIPS = 567  # 1 cm
_PRINTABLE_MM = (190, 277)

FRENCH_PARAGRAPHS = (
    "Rapport trimestriel",
    "Les résultats du trimestre sont présentés ci-dessous.",
    "Élément clé : la qualité de la reconnaissance.",
)
ARABIC_PARAGRAPHS = ("التقرير الفصلي", "تعرض النتائج أدناه بالتفصيل")


def docx_paragraph(text: str, *, rtl: bool = False, page_break_before: bool = False) -> str:
    """One WordprocessingML paragraph of logical-order text."""
    ppr = ("<w:pageBreakBefore/>" if page_break_before else "") + ("<w:bidi/>" if rtl else "")
    rpr = '<w:rtl/><w:lang w:bidi="ar-SA"/>' if rtl else '<w:lang w:val="fr-FR"/>'
    return (
        f"<w:p><w:pPr>{ppr}<w:spacing w:before=\"0\" w:after=\"120\"/></w:pPr>"
        f"<w:r><w:rPr>{rpr}</w:rPr><w:t xml:space=\"preserve\">{escape(text)}</w:t></w:r></w:p>"
    )


def docx_picture(rel_id: str, size_px: tuple[int, int], *, shape_id: int = 1) -> str:
    """An inline embedded picture (relationship ``rel_id``) scaled to the printable width."""
    width_mm, height_mm = _PRINTABLE_MM
    cx = width_mm * _EMU_PER_MM
    cy = min(round(cx * size_px[1] / size_px[0]), height_mm * _EMU_PER_MM)
    return (
        '<w:p><w:pPr><w:spacing w:before="0" w:after="0"/></w:pPr><w:r><w:drawing>'
        f'<wp:inline distT="0" distB="0" distL="0" distR="0"><wp:extent cx="{cx}" cy="{cy}"/>'
        f'<wp:docPr id="{shape_id}" name="Scan {shape_id}"/>'
        f'<a:graphic><a:graphicData uri="{_PIC}"><pic:pic>'
        f'<pic:nvPicPr><pic:cNvPr id="{shape_id}" name="scan"/><pic:cNvPicPr/></pic:nvPicPr>'
        f'<pic:blipFill><a:blip r:embed="{rel_id}"/><a:stretch><a:fillRect/></a:stretch></pic:blipFill>'
        f'<pic:spPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="{cx}" cy="{cy}"/></a:xfrm>'
        '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></pic:spPr>'
        "</pic:pic></a:graphicData></a:graphic></wp:inline></w:drawing></w:r></w:p>"
    )


def docx_bytes(body: str, *, media: dict[str, bytes] | None = None) -> bytes:
    """A minimal A4 DOCX package; ``media`` maps relationship IDs to PNG bytes."""
    media = media or {}
    rels = "".join(
        f'<Relationship Id="{rid}" Type="{_R}/image" Target="media/{rid}.png"/>' for rid in media
    )
    width, height = _A4_TWIPS
    margin = _MARGIN_TWIPS
    document = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<w:document xmlns:w="{_W}" xmlns:r="{_R}" xmlns:wp="{_WP}" xmlns:a="{_A}" xmlns:pic="{_PIC}">'
        f"<w:body>{body}<w:sectPr><w:pgSz w:w=\"{width}\" w:h=\"{height}\"/>"
        f'<w:pgMar w:top="{margin}" w:right="{margin}" w:bottom="{margin}" w:left="{margin}"'
        ' w:header="0" w:footer="0"'
        ' w:gutter="0"/></w:sectPr></w:body></w:document>'
    )
    parts = {
        "[Content_Types].xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Default Extension="png" ContentType="image/png"/>'
            '<Override PartName="/word/document.xml" ContentType="application/'
            'vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>'
        ).encode(),
        "_rels/.rels": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            f'<Relationship Id="rId1" Type="{_R}/officeDocument" Target="word/document.xml"/>'
            "</Relationships>"
        ).encode(),
        "word/document.xml": document.encode(),
        "word/_rels/document.xml.rels": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            f"{rels}</Relationships>"
        ).encode(),
        **{f"word/media/{rid}.png": png for rid, png in media.items()},
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, content in parts.items():
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, content)
    return buffer.getvalue()


def _scan_png(name: str) -> tuple[bytes, tuple[int, int]]:
    image = _bilevel(name)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG", dpi=(150, 150), optimize=True)
    return buffer.getvalue(), image.size


def build_born_digital_docx(path: Path) -> None:
    body = "".join(docx_paragraph(text) for text in FRENCH_PARAGRAPHS)
    body += "".join(
        docx_paragraph(text, rtl=True, page_break_before=order == 0)
        for order, text in enumerate(ARABIC_PARAGRAPHS)
    )
    path.write_bytes(docx_bytes(body))


def build_scan_docx(path: Path) -> None:
    png, size = _scan_png("01-french-article.png")
    path.write_bytes(docx_bytes(docx_picture("rId1", size), media={"rId1": png}))


def _docx_to_doc(docx: bytes, path: Path) -> None:
    """Write ``docx`` converted to Word 97 by LibreOffice to ``path``."""
    with tempfile.TemporaryDirectory() as raw:
        work = Path(raw)
        source = work / f"{path.stem}.docx"
        source.write_bytes(docx)
        subprocess.run(
            [
                "soffice", f"-env:UserInstallation={(work / 'profile').as_uri()}",
                "--headless", "--norestore", "--convert-to", "doc:MS Word 97",
                "--outdir", str(work), str(source),
            ],
            check=True,
            capture_output=True,
            timeout=120,
        )
        path.write_bytes((work / f"{path.stem}.doc").read_bytes())


def build_mixed_doc(path: Path) -> None:
    png, size = _scan_png("03-arabic-article.png")
    body = docx_picture("rId1", size) + "".join(
        docx_paragraph(text, page_break_before=order == 0)
        for order, text in enumerate(FRENCH_PARAGRAPHS)
    )
    _docx_to_doc(docx_bytes(body, media={"rId1": png}), path)


def build_doc_mentioning_encryption(path: Path) -> None:
    # The Arabic word makes LibreOffice store the text as UTF-16, the encoding OLE2
    # stream names use, so a byte search for the stream name finds the text.
    body = docx_paragraph("Ce rapport cite EncryptedPackage et EncryptionInfo : تقرير")
    _docx_to_doc(docx_bytes(body), path)
    if "EncryptedPackage".encode("utf-16-le") not in path.read_bytes():
        raise SystemExit(f"{path.name}: LibreOffice did not store the text as UTF-16")


FIXTURE_PASSWORD = "ocrd-fixture"
# Loads OCRD_SOURCE and stores it to OCRD_TARGET with OCRD_FILTER and a password.
_SAVE_WITH_PASSWORD = f"""
Sub Main
  Dim load(0) As New com.sun.star.beans.PropertyValue
  load(0).Name = "Hidden" : load(0).Value = True
  doc = StarDesktop.loadComponentFromURL(Environ("OCRD_SOURCE"), "_blank", 0, load())
  Dim save(1) As New com.sun.star.beans.PropertyValue
  save(0).Name = "FilterName" : save(0).Value = Environ("OCRD_FILTER")
  save(1).Name = "Password" : save(1).Value = "{FIXTURE_PASSWORD}"
  doc.storeToURL(Environ("OCRD_TARGET"), save())
  doc.close(True)
  StarDesktop.terminate()
End Sub
"""


def _basic_module(name: str, code: str) -> str:
    """A LibreOffice Basic module file (``.xba``)."""
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE script:module PUBLIC'
        ' "-//OpenOffice.org//DTD OfficeDocument 1.0//EN" "module.dtd">\n'
        '<script:module xmlns:script="http://openoffice.org/2000/script"'
        f' script:name="{name}" script:language="StarBasic">{escape(code)}</script:module>\n'
    )


def build_password_protected(source: Path, targets: dict[Path, str]) -> None:
    """Save ``source`` with a password through each LibreOffice filter in ``targets``.

    Uses a Basic macro in a throwaway LibreOffice profile, because password
    protection is a save option that ``--convert-to`` cannot set. The encryption
    salt is random, so these files differ on every build.
    """
    with tempfile.TemporaryDirectory() as raw:
        work = Path(raw)
        profile = ["soffice", f"-env:UserInstallation={(work / 'profile').as_uri()}", "--headless", "--norestore"]
        subprocess.run([*profile, "--terminate_after_init"], check=True, capture_output=True, timeout=120)
        module = work / "profile" / "user" / "basic" / "Standard" / "Module1.xba"
        module.write_text(_basic_module("Module1", _SAVE_WITH_PASSWORD), encoding="utf-8")
        for target, filter_name in targets.items():
            output = work / target.name
            env = {
                **os.environ,
                "OCRD_SOURCE": source.resolve().as_uri(),
                "OCRD_FILTER": filter_name,
                "OCRD_TARGET": output.as_uri(),
            }
            subprocess.run(
                [*profile, "macro:///Standard.Module1.Main"], check=True, capture_output=True, timeout=120, env=env
            )
            target.write_bytes(output.read_bytes())


_SECTOR = 512
_FREE, _END_OF_CHAIN, _FAT_SECTOR, _NO_STREAM = 0xFFFFFFFF, 0xFFFFFFFE, 0xFFFFFFFD, 0xFFFFFFFF
_MINI_STREAM_CUTOFF = 4096
OleTree = dict[str, "bytes | OleTree"]


def ole2_bytes(tree: OleTree) -> bytes:
    """A minimal OLE2 compound file (version 3) holding ``tree``.

    Names map to stream contents or to nested storages. Streams are padded to the
    mini-stream cutoff, so every stream lives in regular sectors and no mini stream
    is needed. Only for fixtures: siblings form a chain rather than a red-black tree.
    """
    entries: list[tuple[str, int, bytes, list[int]]] = [("Root Entry", 5, b"", [])]

    def add(name: str, node: bytes | OleTree) -> int:
        index = len(entries)
        entries.append((name, 0, b"", []))
        if isinstance(node, dict):
            entries[index] = (name, 1, b"", [add(key, value) for key, value in node.items()])
        else:
            entries[index] = (name, 2, node.ljust(_MINI_STREAM_CUTOFF, b"\0"), [])
        return index

    entries[0] = ("Root Entry", 5, b"", [add(key, value) for key, value in tree.items()])
    right = {kid: nxt for _, _, _, kids in entries for kid, nxt in zip(kids, kids[1:])}
    dir_sectors = -(-len(entries) // 4)
    fat = [_FAT_SECTOR] + [n + 2 for n in range(dir_sectors - 1)] + [_END_OF_CHAIN]
    starts: dict[int, int] = {}
    for index, (_, kind, data, _) in enumerate(entries):
        if kind == 2:
            starts[index] = len(fat)
            count = len(data) // _SECTOR
            fat += [len(fat) + n + 1 for n in range(count - 1)] + [_END_OF_CHAIN]
    if len(fat) > _SECTOR // 4:
        raise ValueError("fixture too large for one FAT sector")
    entry = struct.Struct("<64sHBBIII16sIQQIQ")  # one 128-byte directory entry
    directory = b"".join(
        entry.pack(
            (raw := name.encode("utf-16-le") + b"\0\0"), len(raw), kind, 1,  # black node
            _NO_STREAM, right.get(index, _NO_STREAM), kids[0] if kids else _NO_STREAM,
            bytes(16), 0, 0, 0, starts.get(index, _END_OF_CHAIN if kind == 5 else 0), len(data),
        )
        for index, (name, kind, data, kids) in enumerate(entries)
    )
    unused = entry.pack(b"", 0, 0, 0, _NO_STREAM, _NO_STREAM, _NO_STREAM, bytes(16), 0, 0, 0, 0, 0)
    directory += unused * (dir_sectors * 4 - len(entries))
    header = struct.pack(
        "<8s16sHHHHH6sIIIIIIIII", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", bytes(16), 0x3E, 3, 0xFFFE, 9, 6,
        bytes(6), 0, 1, 1, 0, _MINI_STREAM_CUTOFF, _END_OF_CHAIN, 0, _END_OF_CHAIN, 0,
    ) + struct.pack("<109I", 0, *[_FREE] * 108)
    fat_sector = struct.pack(f"<{_SECTOR // 4}I", *fat, *[_FREE] * (_SECTOR // 4 - len(fat)))
    streams = b"".join(data for _, kind, data, _ in entries if kind == 2)
    return header + fat_sector + directory + streams


_UNENCRYPTED_FIB = b"\xec\xa5\xc1\x00" + bytes(6) + b"\x00\x02"  # wIdent, nFib, flags (no fEncrypted)


def build_nested_word_ole(path: Path) -> None:
    """A spreadsheet-like OLE2 file with a Word document embedded below the top level."""
    path.write_bytes(
        ole2_bytes(
            {
                "Workbook": b"\x09\x08\x10\x00\x00\x06\x05\x00",  # BIFF8 BOF record
                "MBD0049A3C1": {"WordDocument": _UNENCRYPTED_FIB, "1Table": b"\x00"},
            }
        )
    )


def build_workbook_ole(path: Path) -> None:
    path.write_bytes(ole2_bytes({"Workbook": b"\x09\x08\x10\x00\x00\x06\x05\x00"}))


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    HOSTILE.mkdir(parents=True, exist_ok=True)
    build_born_digital_pdf(OUT / "born-digital-fr-ar.pdf")
    build_scanner_tiff(OUT / "scanner-g4.tiff")
    build_born_digital_docx(OUT / "office-fr-ar.docx")
    build_scan_docx(OUT / "office-scan.docx")
    build_mixed_doc(OUT / "office-mixed.doc")
    build_password_protected(
        OUT / "office-fr-ar.docx",
        {HOSTILE / "password.doc": "MS Word 97", HOSTILE / "password.docx": "MS Word 2007 XML"},
    )
    build_doc_mentioning_encryption(HOSTILE / "mentions-encrypted-package.doc")
    build_nested_word_ole(HOSTILE / "nested-word-document.xls")
    build_workbook_ole(HOSTILE / "workbook.xls")
    for path in sorted([*OUT.glob("*.*"), *HOSTILE.iterdir()]):
        print(f"{path.relative_to(ROOT)}: {path.stat().st_size} bytes")


if __name__ == "__main__":
    main()
