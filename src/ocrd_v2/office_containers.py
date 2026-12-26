"""Structural checks of Word containers (DOC as OLE2, DOCX as ZIP) before conversion."""

from __future__ import annotations

import io
import re
import zipfile
import zlib
from dataclasses import dataclass

import olefile  # type: ignore[import-untyped]

from .errors import EncryptedInputError, InputLimitError, InvalidInputError
from .limits import IngestLimits, env_name, format_bytes, limit_error


@dataclass(frozen=True, slots=True)
class OfficeFormat:
    mime: str
    extension: str
    label: str


DOC = OfficeFormat("application/msword", ".doc", "DOC")
DOCX = OfficeFormat(
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document", ".docx", "DOCX"
)
OFFICE_FORMATS: dict[str, OfficeFormat] = {fmt.mime: fmt for fmt in (DOC, DOCX)}
"""Accepted Word formats by MIME type, in the order error messages list them."""


@dataclass(frozen=True, slots=True)
class NotWordContainer:
    """A ZIP or OLE2 container that is not an accepted Word document."""

    label: str
    """What it is instead, for error messages (for example ``macro-enabled Office document``)."""


ZIP_MAGIC = b"PK\x03\x04"
OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_DOCX_MAIN_PART = re.compile(
    rb"""ContentType\s*=\s*["']application/vnd\.openxmlformats-officedocument"""
    rb"""\.wordprocessingml\.document\.main\+xml["']"""
)
_CONTENT_TYPES_LIMIT = 1 << 20
_ZIP_EOCD = b"PK\x05\x06"
_ZIP64_EOCD_LOCATOR = b"PK\x06\x07"
_ZIP64_EOCD = b"PK\x06\x06"
_ZIP_EOCD_SEARCH = 22 + 0xFFFF  # the record plus the longest archive comment
_ZIP_CENTRAL_ENTRY_ALLOWANCE = 1024
"""Central-directory bytes allowed per entry (46 fixed bytes plus name, extra field and comment)."""
_ZIP_RATIO_GRACE = 1 << 20
"""Entries declaring at most this many uncompressed bytes are exempt from the ratio check."""
_XML_PARTS = (".xml", ".rels", ".vml")
_TYPE_DECLARATION = re.compile(rb"<(?:[\w.-]+:)?(Default|Override)\b([^>]*)>")
_ATTRIBUTE = re.compile(rb"""([\w.:-]+)\s*=\s*(?:"([^"]*)"|'([^']*)')""")
_FIB_FLAGS = slice(0x0A, 0x0C)
"""16-bit flags in the File Information Block at the start of a DOC's ``WordDocument`` stream."""
_FIB_ENCRYPTED = 0x0100
_REMOVE_PASSWORD = "remove the password and upload it again"


def inspect_office_container(
    data: bytes, limits: IngestLimits
) -> OfficeFormat | NotWordContainer | None:
    """Classify ZIP and OLE2 content by its structure, reading as little as possible.

    Returns the Word format of accepted content, :class:`NotWordContainer` for another
    ZIP or OLE2 container, or None when the content is neither. DOCX is a ZIP package
    whose content types declare a WordprocessingML main document (not DOCM, templates,
    or other OOXML). DOC is an OLE2 compound file with a top-level ``WordDocument`` stream.

    Raises :class:`EncryptedInputError` for password-protected documents,
    :class:`InputLimitError` for DOCX packages over the expansion limits in ``limits``,
    and :class:`InvalidInputError` for corrupt containers.
    """
    if data.startswith(ZIP_MAGIC):
        return _inspect_zip(data, limits)
    if data.startswith(OLE2_MAGIC):
        return _inspect_ole2(data)
    return None


def _corrupt_zip(detail: object) -> InvalidInputError:
    return InvalidInputError(
        f"The file is a ZIP container, as DOCX files are, but it is corrupt or truncated: {detail}"
    )


def _zip_directory_size(data: bytes) -> tuple[int, int]:
    """(entry count, central directory bytes) declared by the end-of-central-directory records.

    ``zipfile`` trusts a ZIP64 record whenever its locator precedes the classic record,
    whatever the classic record says, so the larger of the two declarations counts.
    """
    eocd = data.rfind(_ZIP_EOCD, max(0, len(data) - _ZIP_EOCD_SEARCH))
    if eocd < 0 or eocd + 22 > len(data):
        raise _corrupt_zip("no end-of-central-directory record")
    entries = int.from_bytes(data[eocd + 10 : eocd + 12], "little")
    size = int.from_bytes(data[eocd + 12 : eocd + 16], "little")
    locator = eocd - 20
    if locator < 0 or data[locator : locator + 4] != _ZIP64_EOCD_LOCATOR:
        if entries == 0xFFFF or size == 0xFFFFFFFF:
            raise _corrupt_zip("no ZIP64 end-of-central-directory locator")
        return entries, size
    record = int.from_bytes(data[locator + 8 : locator + 16], "little")
    if data[record : record + 4] != _ZIP64_EOCD or record + 56 > len(data):
        raise _corrupt_zip("no ZIP64 end-of-central-directory record")
    entries64 = int.from_bytes(data[record + 32 : record + 40], "little")
    size64 = int.from_bytes(data[record + 40 : record + 48], "little")
    # 0xFFFF and 0xFFFFFFFF in the classic record mean "see the ZIP64 record".
    return (
        max(entries64, 0 if entries == 0xFFFF else entries),
        max(size64, 0 if size == 0xFFFFFFFF else size),
    )


def _check_zip_directory(data: bytes, limits: IngestLimits) -> None:
    """Check the declared entry count and central directory size before ``zipfile`` reads it."""
    entries, directory_size = _zip_directory_size(data)
    if entries > limits.max_zip_entries:
        raise _too_many_entries(f"The DOCX package declares {entries:,} entries", limits)
    if directory_size > limits.max_zip_entries * _ZIP_CENTRAL_ENTRY_ALLOWANCE:
        raise _too_many_entries(
            f"The DOCX package's directory is {format_bytes(directory_size)}, more than"
            f" {limits.max_zip_entries:,} entries can need",
            limits,
        )


def _too_many_entries(finding: str, limits: IngestLimits) -> InputLimitError:
    return limit_error(
        "zip_too_many_entries",
        f"{finding}; the limit is {limits.max_zip_entries:,} entries.",
        env_name("max_zip_entries"),
    )


def _check_zip_expansion(infos: list[zipfile.ZipInfo], limits: IngestLimits) -> None:
    """Check the sizes the archive declares; the sandbox's limits bound what it really holds."""
    if len(infos) > limits.max_zip_entries:
        raise _too_many_entries(f"The DOCX package has {len(infos):,} entries", limits)
    total = 0
    for info in infos:
        total += info.file_size
        ratio = info.file_size / max(info.compress_size, 1)
        if info.file_size > _ZIP_RATIO_GRACE and ratio > limits.max_zip_ratio:
            raise limit_error(
                "zip_ratio_too_high",
                f"A part of the DOCX package expands {ratio:,.0f} times ({format_bytes(info.file_size)}"
                f" from {format_bytes(info.compress_size)}), more than the {limits.max_zip_ratio:g}:1"
                " limit; it may be a ZIP bomb.",
                env_name("max_zip_ratio"),
            )
    if total > limits.max_zip_uncompressed_bytes:
        raise limit_error(
            "zip_too_large",
            f"The DOCX package expands to {format_bytes(total)}, more than the"
            f" {format_bytes(limits.max_zip_uncompressed_bytes)} limit.",
            env_name("max_zip_uncompressed_bytes"),
        )


def _xml_parts(infos: list[zipfile.ZipInfo], types: bytes) -> list[zipfile.ZipInfo]:
    """Parts that are XML by name, or by the content type ``[Content_Types].xml`` declares.

    LibreOffice finds parts through relationships, not types, so a part declared with
    a non-XML type is bounded only by the total size limit and the sandbox's limits.
    """
    defaults: dict[str, bytes] = {}
    overrides: dict[str, bytes] = {}
    for kind, attributes in _TYPE_DECLARATION.findall(types):
        values = {name.lower(): a or b for name, a, b in _ATTRIBUTE.findall(attributes)}
        content_type = values.get(b"contenttype", b"").lower()
        if kind == b"Default":
            defaults[values.get(b"extension", b"").decode("latin-1").lower()] = content_type
        else:
            overrides[values.get(b"partname", b"").decode("latin-1").lower()] = content_type
    found = []
    for info in infos:
        name = info.filename.lower()
        base = name.rsplit("/", 1)[-1]
        extension = base.rpartition(".")[2] if "." in base else ""
        declared = (overrides.get("/" + name.lstrip("/"), b""), defaults.get(extension, b""))
        if name.endswith(_XML_PARTS) or any(t.endswith(b"xml") or b"vml" in t for t in declared):
            found.append(info)
    return found


def _check_xml_parts(infos: list[zipfile.ZipInfo], types: bytes, limits: IngestLimits) -> None:
    for info in _xml_parts(infos, types):
        if info.file_size > limits.max_xml_part_bytes:
            raise limit_error(
                "xml_part_too_large",
                f"An XML part of the DOCX package is {format_bytes(info.file_size)} uncompressed, more"
                f" than the {format_bytes(limits.max_xml_part_bytes)} limit.",
                env_name("max_xml_part_bytes"),
            )


def _inspect_zip(data: bytes, limits: IngestLimits) -> OfficeFormat | NotWordContainer:
    _check_zip_directory(data, limits)
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            infos = archive.infolist()
            _check_zip_expansion(infos, limits)
            try:
                part = archive.open("[Content_Types].xml")
            except KeyError:
                return NotWordContainer("ZIP archive")
            with part:
                types = part.read(_CONTENT_TYPES_LIMIT)  # the only part decompressed
    except (zipfile.BadZipFile, zlib.error, OSError, EOFError, RuntimeError, NotImplementedError, ValueError) as exc:
        raise _corrupt_zip(exc) from exc
    _check_xml_parts(infos, types, limits)
    if _DOCX_MAIN_PART.search(types):
        return DOCX
    if b"macroEnabled" in types:
        return NotWordContainer("macro-enabled Office document")
    return NotWordContainer("ZIP-based document that is not a Word DOCX file")


def _is_stream(ole: olefile.OleFileIO, name: str) -> bool:
    """Whether ``name`` is a stream at the top level of the compound file."""
    return bool(ole.exists(name)) and ole.get_type(name) == olefile.STGTY_STREAM


def _inspect_ole2(data: bytes) -> OfficeFormat | NotWordContainer:
    try:
        with olefile.OleFileIO(io.BytesIO(data)) as ole:
            if _is_stream(ole, "EncryptionInfo") and _is_stream(ole, "EncryptedPackage"):
                raise EncryptedInputError(
                    f"This Office document is password-protected (encrypted); {_REMOVE_PASSWORD}."
                )
            if not _is_stream(ole, "WordDocument"):
                return NotWordContainer("OLE2 compound file that is not a Word DOC file")
            with ole.openstream("WordDocument") as stream:
                fib = stream.read(_FIB_FLAGS.stop)
    except EncryptedInputError:
        raise
    except Exception as exc:  # olefile reports malformed structures with many exception types
        raise InvalidInputError(
            f"The file is an OLE2 compound file, as DOC files are, but its structure is corrupt: {exc}"
        ) from exc
    if len(fib) < _FIB_FLAGS.stop:
        raise InvalidInputError("The DOC file is corrupt: its WordDocument stream is truncated.")
    if int.from_bytes(fib[_FIB_FLAGS], "little") & _FIB_ENCRYPTED:
        raise EncryptedInputError(f"This Word DOC document is password-protected; {_REMOVE_PASSWORD}.")
    return DOC
