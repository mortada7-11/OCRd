"""OCRd local document parsing library and CLI."""

__version__ = "0.1.0"

from .canonical import (
    SCHEMA_VERSION,
    SUPPORTED_SCHEMA_VERSIONS,
    Block,
    CanonicalDocument,
    CanonicalDocumentError,
    EngineMetadata,
    Page,
    SourceMetadata,
    TextLine,
    canonical_document_json_schema,
    validate_canonical_document,
)
from .engine_port import (
    EnginePageResult,
    EnginePort,
    EngineRequest,
    EngineResult,
    FixtureEngine,
    NormalizedPage,
)
from .errors import (
    ConfigurationError,
    EncryptedInputError,
    EngineContractError,
    EngineUnavailableError,
    ExportError,
    InputLimitError,
    InvalidInputError,
    OcrdError,
    OfficeConversionError,
    OfficeConversionTimeoutError,
    OfficeConverterUnavailableError,
    PdfRendererUnavailableError,
    UnsupportedInputError,
)
from .exporters import canonical_to_json, canonical_to_txt
from .ingest import normalize_image, sniff_image_mime
from .limits import IngestLimits
from .markdown_exporter import FigureAsset, MarkdownExport, canonical_to_markdown
from .office_ingest import MINIMUM_LIBREOFFICE_VERSION, OfficeConversion, OfficeConverter
from .paddle_engine import PaddleOCREngine
from .pdfa import pdfa_2b_problems
from .pipeline import (
    ParsedDocument,
    parse_bytes,
    parse_bytes_with_pages,
    parse_image,
    parse_image_with_pages,
)
from .reflowed_pdf import canonical_to_reflowed_pdf
from .searchable_pdf import canonical_to_searchable_pdf

__all__ = [
    "MINIMUM_LIBREOFFICE_VERSION",
    "SCHEMA_VERSION",
    "SUPPORTED_SCHEMA_VERSIONS",
    "Block",
    "CanonicalDocument",
    "CanonicalDocumentError",
    "ConfigurationError",
    "EncryptedInputError",
    "EngineContractError",
    "EngineMetadata",
    "EnginePageResult",
    "EnginePort",
    "EngineRequest",
    "EngineResult",
    "EngineUnavailableError",
    "ExportError",
    "FigureAsset",
    "FixtureEngine",
    "IngestLimits",
    "InputLimitError",
    "InvalidInputError",
    "MarkdownExport",
    "NormalizedPage",
    "OcrdError",
    "OfficeConversion",
    "OfficeConversionError",
    "OfficeConversionTimeoutError",
    "OfficeConverter",
    "OfficeConverterUnavailableError",
    "PaddleOCREngine",
    "Page",
    "ParsedDocument",
    "PdfRendererUnavailableError",
    "SourceMetadata",
    "TextLine",
    "UnsupportedInputError",
    "canonical_document_json_schema",
    "canonical_to_json",
    "canonical_to_markdown",
    "canonical_to_reflowed_pdf",
    "canonical_to_searchable_pdf",
    "canonical_to_txt",
    "normalize_image",
    "parse_bytes",
    "parse_bytes_with_pages",
    "parse_image",
    "parse_image_with_pages",
    "pdfa_2b_problems",
    "sniff_image_mime",
    "validate_canonical_document",
]
