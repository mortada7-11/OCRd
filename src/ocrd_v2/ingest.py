"""Magic-byte sniffing and image normalization."""

from __future__ import annotations

import io
import re

from PIL import Image, ImageOps, ImageSequence

from .canonical import EngineMetadata
from .engine_port import NormalizedPage
from .errors import InputLimitError, InvalidInputError, UnsupportedInputError
from .limits import Deadline, IngestLimits, check_page_count, check_page_pixels, resolve_limits
from .office_containers import (
    OFFICE_FORMATS,
    OLE2_MAGIC,
    ZIP_MAGIC,
    NotWordContainer,
    inspect_office_container,
)

_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_JPEG_PREFIX = b"\xff\xd8\xff"
_TIFF_MAGIC = (b"II*\x00", b"MM\x00*", b"II+\x00", b"MM\x00+")
_PDF_MAGIC = b"%PDF-"
_JPEG_SCAN_END = re.compile(rb"\xff+([^\x00\xff\xd0-\xd7])")
_IMAGE_FORMATS = {"image/png": "PNG", "image/jpeg": "JPEG", "image/tiff": "TIFF"}
# Accepted content by magic bytes, in the order error messages list them.
_SIGNATURES: tuple[tuple[str, str, tuple[bytes, ...]], ...] = (
    ("image/jpeg", "JPEG", (_JPEG_PREFIX,)),
    ("image/png", "PNG", (_PNG_MAGIC,)),
    ("image/tiff", "TIFF", _TIFF_MAGIC),
    ("application/pdf", "PDF", (_PDF_MAGIC,)),
)
_IMAGE_MIMES = frozenset(_IMAGE_FORMATS)
_DOCUMENT_MIMES = _IMAGE_MIMES | {"application/pdf"}

BLANK_PAGE_WARNING = "Blank page"
"""Page-level warning for a page with nothing to read."""


def _detected_label(data: bytes) -> str:
    if data.startswith(_PDF_MAGIC):
        return "PDF"
    if data.startswith(ZIP_MAGIC):
        return "ZIP archive"
    if data.startswith(OLE2_MAGIC):
        return "OLE2 compound file"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "GIF"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "WebP"
    if data.startswith(b"BM"):
        return "BMP"
    if not data:
        return "empty input"
    return f"unrecognized bytes {data[:8].hex()}"


def _sniff(
    data: bytes,
    accepted: frozenset[str],
    extra_labels: tuple[str, ...] = (),
    detected: str | None = None,
) -> str:
    for mime, _, prefixes in _SIGNATURES:
        if mime in accepted and data.startswith(prefixes):
            return mime
    labels = [label for mime, label, _ in _SIGNATURES if mime in accepted] + list(extra_labels)
    expected = ", ".join(labels[:-1]) + f", or {labels[-1]}"
    raise UnsupportedInputError(
        f"Unsupported input content ({detected or _detected_label(data)}); expected {expected}"
        " content identified by magic bytes, regardless of filename extension."
    )


def sniff_image_mime(data: bytes) -> str:
    """Return the real MIME type of JPEG, PNG, or TIFF content by magic bytes."""
    return _sniff(data, _IMAGE_MIMES)


def sniff_document_mime(data: bytes, *, limits: IngestLimits | None = None) -> str:
    """Return the real MIME type of JPEG, PNG, TIFF, PDF, DOC, or DOCX content by magic bytes.

    ZIP and OLE2 containers are inspected structurally (see
    :func:`~ocrd_v2.office_containers.inspect_office_container`) within ``limits``
    (default :meth:`IngestLimits.from_env`).
    """
    office = inspect_office_container(data, resolve_limits(limits))
    office_labels = tuple(fmt.label for fmt in OFFICE_FORMATS.values())
    if isinstance(office, NotWordContainer):
        return _sniff(data, _DOCUMENT_MIMES, extra_labels=office_labels, detected=office.label)
    if office is not None:
        return office.mime
    return _sniff(data, _DOCUMENT_MIMES, extra_labels=office_labels)


def _jpeg_without_metadata(data: bytes) -> bytes | None:
    """Keep JPEG coding segments and scans, dropping ancillary data and trailers."""
    parts = [data[:2]]  # SOI (already checked by sniff_image_mime)
    offset = 2
    while (marker := _JPEG_SCAN_END.match(data, offset)) is not None:
        code = marker[1][0]
        if code == 0xD9:  # EOI
            parts.append(marker[0])
            return b"".join(parts)
        length_at = marker.end()
        length = int.from_bytes(data[length_at : length_at + 2], "big")
        end = length_at + length
        if length < 2 or end > len(data):
            return None
        payload = data[length_at + 2 : end]
        # Keep the color interpretation markers, but drop JFIF thumbnails.
        if code == 0xE0 and payload.startswith(b"JFIF\0") and len(payload) >= 14:
            parts.append(b"\xff\xe0\x00\x10" + payload[:12] + b"\x00\x00")
        elif code == 0xEE and payload.startswith(b"Adobe") and len(payload) == 12:
            parts.append(data[offset:end])
        elif not (0xE0 <= code <= 0xEF or code == 0xFE):
            parts.append(data[offset:end])
        offset = end
        if code == 0xDA:  # SOS: skip stuffed bytes and restart markers in the scan
            scan_end = _JPEG_SCAN_END.search(data, offset)
            if scan_end is None:
                return None
            parts.append(data[offset : scan_end.start()])
            offset = scan_end.start()
    return None


def normalize_raster(
    image: Image.Image, index: int, *, source_jpeg: bytes | None = None
) -> NormalizedPage:
    """Orient and convert one decoded raster to the normalized 8-bit RGB PNG page."""
    image.load()
    normalized = ImageOps.exif_transpose(image)
    if normalized.mode.startswith("I"):
        # Scale 16-bit grayscale rather than clipping values above 255.
        normalized = normalized.convert("I").point(lambda v: v * (1 / 257) + 0.5).convert("L")
    if normalized.mode != "RGB":
        normalized = normalized.convert("RGB")
    width, height = normalized.size
    if width <= 0 or height <= 0:
        raise InvalidInputError(f"image has invalid dimensions {width}x{height}")
    buffer = io.BytesIO()
    # Keep the source resolution so physical page size survives (searchable PDF).
    dpi = image.info.get("dpi")
    normalized.save(buffer, format="PNG", **({"dpi": dpi} if dpi else {}))
    return NormalizedPage(
        index=index,
        width=width,
        height=height,
        image_bytes=buffer.getvalue(),
        source_jpeg=source_jpeg,
    )


def is_blank_page(page: NormalizedPage) -> bool:
    """Recognize plain paper with light scan noise and no visible ink.

    Levels are measured against the page's own paper (median gray level), so
    off-white and gray paper count as blank. No pixel may be 30 or more levels darker
    than the paper, and at most 0.1% may be 10 or more levels darker. Pages
    this misses still reach OCR, and an empty OCR result gets the same warning.
    """
    with Image.open(io.BytesIO(page.image_bytes)) as image, image.convert("L") as grayscale:
        levels = grayscale.histogram()
    total = page.width * page.height
    seen = 0
    for paper, count in enumerate(levels):
        seen += count
        if seen * 2 >= total:
            break
    ink = sum(levels[: max(paper - 29, 0)])
    faint = sum(levels[: max(paper - 9, 0)])
    return ink == 0 and faint * 1000 <= total


def blank_document_metadata() -> EngineMetadata:
    """Provenance for a document whose pages were all blank, so no engine ran."""
    return EngineMetadata(name="ingest", model="blank-page-detection", pipeline_version="ingest-2")


def _check_tiff_frames(image: Image.Image, limits: IngestLimits) -> None:
    """Count frames and check their sizes by reading only their headers (IFDs)."""
    count = 0
    for frame in ImageSequence.Iterator(image):
        count += 1
        check_page_count(count, limits, unit="TIFF frames")  # also ends IFD loops
        width, height = frame.size
        check_page_pixels(width, height, count, limits)
    image.seek(0)


def normalize_image(
    data: bytes, *, mime: str | None = None, limits: IngestLimits | None = None
) -> list[NormalizedPage]:
    """Decode image content to normalized RGB PNGs, one per TIFF frame or single scan.

    The frame count and every frame's dimensions are checked against ``limits``
    (default :meth:`IngestLimits.from_env`) from the headers before any pixels are decoded.
    """
    limits = resolve_limits(limits)
    sniffed = sniff_image_mime(data)
    if mime is not None and mime != sniffed:
        raise InvalidInputError(
            f"magic bytes indicate {sniffed}, but {mime} was declared"
        )
    expected_format = _IMAGE_FORMATS[sniffed]
    try:
        with Image.open(io.BytesIO(data)) as image:
            actual_format = (image.format or "").upper()
            if actual_format != expected_format:
                raise InvalidInputError(
                    f"magic bytes indicate {sniffed}, but image decoder found {actual_format}"
                )
            if actual_format == "TIFF":
                _check_tiff_frames(image, limits)
                deadline = Deadline(limits)
                pages = []
                for index, frame in enumerate(ImageSequence.Iterator(image)):
                    deadline.check(index + 1)
                    pages.append(normalize_raster(frame, index))
                return pages

            width, height = image.size
            check_page_pixels(width, height, 1, limits)
            source_jpeg = None
            if (
                actual_format == "JPEG"
                and image.mode in ("L", "RGB")
                and image.getexif().get(0x0112, 1) == 1  # EXIF Orientation
            ):
                source_jpeg = _jpeg_without_metadata(data)
            return [normalize_raster(image, 0, source_jpeg=source_jpeg)]
    except (InvalidInputError, InputLimitError):
        raise
    except Image.DecompressionBombError as exc:  # Pillow's own cap, at twice its default
        raise InputLimitError(
            "page_too_large", f"The image is too large to decode safely; it may be a decompression bomb: {exc}"
        ) from exc
    except Exception as exc:
        raise InvalidInputError(f"could not decode {sniffed} image content: {exc}") from exc
