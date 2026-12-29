# OCRd

Open-source, self-hosted document parsing service. This repository currently contains the local parsing library/CLI, the HTTP API and its workers (API keys, document uploads and parsing jobs), a [web UI](#web-ui), an [MCP server](#mcp-server) for agents, and the [checks of a release](#release-checks): the evaluation of the OCR on a golden corpus, checks of the PDFs, and load tests. [Deploying with Docker Compose](docs/deployment.md) runs all of it on one Linux host, also without internet access. [ARCHITECTURE.md](ARCHITECTURE.md) maps the code.

This project's own code is under the [MIT licence](LICENSE); the third-party software and models that come with it keep [their own licences](NOTICE.md).

## Contents

| Topic | Where |
|---|---|
| Deploy, scale, update | [Deploying with Docker Compose](docs/deployment.md) |
| Command line and Python library | [Local parsing](#local-parsing-pdf-tiff-jpeg-png-doc-docx) |
| HTTP API and its OpenAPI schema (`/docs`, `/openapi.json`) | [HTTP API and API keys](#http-api-and-api-keys), [presigned URLs](#presigned-urls), [webhooks](#webhooks) |
| API keys and their limits | [HTTP API and API keys](#http-api-and-api-keys) |
| Reused results, deletion, retention | [Retries and reused results](#retries-and-reused-results), [cancelling and deleting jobs](#cancelling-and-deleting-jobs), [retention](#retention) |
| Workers | [Workers](#workers) |
| Metrics, logs, traces, alerts and dashboards | [Monitoring](#monitoring), [`observability/`](observability/README.md) |
| Web UI | [Web UI](#web-ui) |
| Tools for agents | [MCP server](#mcp-server) |
| The OCR engine without Docker | [Run the primary OCR engine](#run-the-primary-ocr-engine) |
| Evaluation, PDF checks, load tests | [Release checks](#release-checks) |
| Development and test suites | [Development environment](eval/agents/dev-environment.md), [ARCHITECTURE.md](ARCHITECTURE.md) |
| What does not work yet, and what comes next | [Known problems](#known-problems-with-arabic-documents), [planned](#planned) |

## Known problems with Arabic documents

Version 0.1.0 has these faults. Fixing them comes next. Until then, check the results of such documents against the original.

- **Tables from scans can come out mirrored.** The text of the cells is right, but the first column is stored last. This affects JSON, TXT, Markdown and the reflowed PDF.
- **Columns of scans can be read in the wrong order**, the left one before the right one. Text of two columns can also end up in one block, and in one test page the end of a paragraph was missing.
- **Lam-alef can be swapped in PDFs that already contain text:** `الاستخدام` is then stored as `االستخدام`. This affects every output, and a search does not find the word. It depends on how the PDF was made.
- **Text that begins with a Latin word is set from left to right** in the reflowed PDF and in the previews of the web UI, also when the rest of it is Arabic. The stored text is right.

In the searchable PDF of a scan, columns and tables are not affected: its text lies where it is on the page.

## Planned

After those fixes, in this order:

1. **A choice of OCR engines.** PaddleOCR-VL stays the default. You will be able to use a model behind an OpenAI-compatible endpoint in your own network, Tesseract for machines without a GPU, or an engine installed as a Python package.
2. **User accounts and a redesigned web UI.** Each person signs in with an account of their own and sees only their own jobs. The new interface comes in English, French and Arabic, with a layout from right to left for Arabic.

## Local parsing (PDF, TIFF, JPEG, PNG, DOC, DOCX)

Requires Python 3.12+. Install the package in a virtualenv:

```bash
python -m venv .venv
. .venv/bin/activate
pip install -e .          # parsing library and CLI only
pip install -e ".[dev]"   # plus the API service packages and the test tools
```

The core install has no web dependencies. The API service and its `serve`, `worker`, `db`, `storage` and `keys` commands need the `api` extra (see [HTTP API and API keys](#http-api-and-api-keys)), the `web` command needs the `web` extra (see [Web UI](#web-ui)), and the `mcp` command the `mcp` extra (see [MCP server](#mcp-server)).

Parse a document into canonical JSON, UTF-8 TXT, Markdown, searchable PDF, and/or reflowed PDF (the default OCR engine is the deterministic fixture adapter used in CI):

```bash
# Choose output paths explicitly
ocrd-v2 parse scan.png --json out/canonical.json --txt out/text.txt --markdown out/doc.md

# Or write <stem>.json and <stem>.txt (the default selection) into a directory
ocrd-v2 parse report.pdf --out-dir out
ocrd-v2 parse scan.png --out-dir out --outputs json,markdown --language fra --language ara

# Searchable PDF (<stem>.searchable.pdf), optionally PDF/A-2b
ocrd-v2 parse scan.png --out-dir out --outputs pdf_searchable --pdfa
ocrd-v2 parse scan.png --pdf-searchable out/archive.pdf --dpi 150   # untagged 150 dpi scan

# Reflowed PDF (<stem>.reflowed.pdf)
ocrd-v2 parse scan.png --out-dir out --outputs pdf_reflowed
ocrd-v2 parse scan.png --pdf-reflowed out/document.pdf
```

- Magic bytes identify PDF, TIFF, JPEG, PNG, DOC, and DOCX even when the filename extension is wrong. Multi-page PDFs and TIFFs retain their original page order. PDF pages are rendered at 150 dpi; image normalization corrects EXIF orientation and scales 16-bit grayscale scans to 8-bit.
- PDF pages with usable native text skip OCR. Each line of native text becomes a positioned `text` block in PDFium's order. Native extraction does not detect headings, tables or formulas, and it does not detect languages. Pages without usable text, or where images cover at least a quarter of the page (a scan with a native stamp or footer, for example), go through the configured OCR engine. The document `engine` is `pdfium` when no page needed OCR; otherwise it is the OCR engine, with PDFium and its page indices under `engine.config.native_pdf`.
- A page counts as blank when, relative to its own paper level, it has no dark ink and almost no faint marks. Off-white or gray paper still counts as blank. This applies to JPEG and PNG inputs too. Blank pages skip OCR and get a `Blank page` page warning, as does any page where OCR finds nothing.
- If OCR fails on a page with an expected engine error, the page keeps its position and gets an `OCR parse failed (<error type>)` page warning, and the other pages remain usable. Parsing fails only when no page produced content. Unexpected exceptions and engine metadata changing between pages are not downgraded to warnings.
- For born-digital PDFs, the searchable PDF is built from the 150 dpi page renders, not the original vector pages.
- JSON validates against the canonical document schema; TXT is UTF-8 in block `reading_order` with explicit `===== Page N =====` page markers.
- Stored text is logical Unicode. Arabic is never reshaped, converted to presentation forms, or BiDi-reordered in storage; the validator rejects Arabic presentation forms.
- Markdown is rendered from canonical blocks in `reading_order`: headings, paragraphs, lists, GFM tables (or sanitized HTML tables), `$$` display LaTeX, and figure image references. Each page starts with `<!-- page N -->`; pages are separated by `<div class="page-break"></div>`. Headers (e.g. FM/TO/OBJ/REF message headers), footers (signature blocks), and page numbers are kept, one line per OCR line, using Markdown hard breaks.
- Figures are cropped from the normalized page image by `bbox` and written as PNGs under `<md-stem>_figures/` next to the Markdown file. On re-runs, stale `page-NNN-figure-NN.png` files from earlier runs are removed; other files in that directory are left alone. Without a page image, a `_[Figure: …]_` placeholder is emitted.
- Engine Markdown/HTML is sanitized by `ocrd_v2.sanitize.sanitize_markdown`, which is idempotent, so a renderer can safely re-sanitize exported Markdown:
  - HTML is reduced to an inert allowlist: table markup, `br`, `pre`/`code`, basic inline formatting, and the page-break `div`. The only attributes kept are numeric `colspan`/`rowspan`/`span`, and unbalanced tags are closed.
  - Every other `<` is escaped, except http(s)/mailto autolinks.
  - Link and reference-definition destinations that aren't http(s)/mailto/relative become `#`. They are checked after entity and backslash decoding.
  - Code spans containing `<` become `<code>` with entity-encoded content.
  - `<`/`>` inside math become `\lt`/`\gt`.
- Plain `text` (no engine Markdown) is escaped so OCR'd characters render literally and can't become Markdown structure. Formula LaTeX is placed in `$$` with `$` escaped and blank lines collapsed, so it can't close the fence.

Hostile input and limits:

- Content is identified by magic bytes against an allowlist (JPEG, PNG, TIFF, PDF, DOC, DOCX); anything else raises `UnsupportedInputError` naming what was found. Corrupt or truncated files that look like a supported type raise `InvalidInputError`. Password-protected or encrypted PDFs, DOCs and DOCXs raise `EncryptedInputError` (a subclass of `UnsupportedInputError`) asking to remove the password and upload again. A PDF with only an owner password (printing or copying restrictions) opens normally.
- Each limit below is checked before the work it guards and raises `InputLimitError`, whose `code` names the limit. Set each with its environment variable, or pass `limits=IngestLimits(...)` to the parse functions (and to `normalize_image`, `normalize_pdf` or `sniff_document_mime`, which also read the environment by default). The converted-PDF limit is a converter setting instead: `OfficeConverter(max_pdf_bytes=...)`.

  | `code` | Limit (environment variable) | Default | Checked |
  |---|---|---|---|
  | `file_too_large` | `OCRD_MAX_FILE_BYTES` | 256 MiB | before the file is read |
  | `too_many_pages` | `OCRD_MAX_PAGES` | 1,000 | PDF pages (including converted Word documents) and TIFF frames, before any is rendered |
  | `page_too_large` | `OCRD_MAX_PAGE_PIXELS` | 89,478,485 | each page's pixel count, from headers, before decoding (image-bomb guard). Pillow's own cap of 178,956,970 pixels still applies to JPEG, PNG and TIFF, so higher settings only affect PDFs |
  | `ingest_timeout` | `OCRD_MAX_INGEST_SECONDS` | 600 | time spent decoding or rendering pages, checked before each page |
  | `zip_too_many_entries` | `OCRD_MAX_ZIP_ENTRIES` | 10,000 | DOCX entries, from the end-of-central-directory records (classic and ZIP64, whichever declares more) before the directory is parsed |
  | `zip_too_large` | `OCRD_MAX_ZIP_UNCOMPRESSED_BYTES` | 1 GiB | total declared uncompressed size of a DOCX |
  | `zip_ratio_too_high` | `OCRD_MAX_ZIP_RATIO` | 100 | compression ratio of any DOCX entry over 1 MiB (ZIP-bomb guard) |
  | `xml_part_too_large` | `OCRD_MAX_XML_PART_BYTES` | 256 MiB | uncompressed size of any XML part: named `.xml`, `.rels` or `.vml`, or declared with an XML content type in `[Content_Types].xml` |
  | `converted_pdf_too_large` | `OCRD_SOFFICE_MAX_PDF_BYTES` | 512 MiB | the PDF LibreOffice wrote, before it is read; in bubblewrap at most one byte more than the limit leaves the sandbox |

  ZIP checks use the sizes the archive declares and decompress only `[Content_Types].xml`. LibreOffice finds parts through relationships, not content types, so a part declared as non-XML is bounded only by the total-size limit. The converter's memory, CPU and workspace limits (below) bound what an archive that lies can do.
- The decoding deadline cannot interrupt a single page render, and a crash inside PDFium or Pillow takes the process down with it. Hard time, memory and process limits for parsing come from the worker container (ticket 22).
- Errors carry a stable `code` for API responses and metrics: `unsupported_input`, `encrypted_input`, `invalid_input`, the limit codes above, `office_conversion_failed`, `office_conversion_timeout`, `office_converter_unavailable` (including an invalid `OCRD_SOFFICE_*` or `OCRD_OFFICE_SANDBOX` setting, so readiness checks see it) and `configuration_error` (an invalid `OCRD_MAX_*` setting).

Word documents (DOC, DOCX):

- Requires LibreOffice 24.2.7 or later and bubblewrap 0.9 or later. On Ubuntu 24.04, run `sudo apt-get install --no-install-recommends libreoffice-writer-nogui bubblewrap`. Arabic pages also need an Arabic-capable system font, such as `fonts-hosny-amiri` or `fonts-dejavu-core`.
- `soffice --version` runs inside the sandbox once per process for each `soffice` command and sandbox mode; an older LibreOffice raises `OfficeConverterUnavailableError`. 24.2.7 is the last 24.2 release; upstream support for 24.2 ended in November 2024, and Ubuntu 24.04 still ships security fixes for it. The version check cannot see a distribution's backported fixes, so keep the package updated, or use an upstream-supported release line (26.8 as of December 2026). The JSON PDF export options need 7.4 and the `DisableActiveContent` setting needs 24.2.
- Legacy `.doc` and `.docx` are converted to PDF with `soffice --headless --convert-to pdf`. The resulting PDF then goes through the PDF path above: pages with usable native text skip OCR, and scanned pages go through the OCR engine. Scans are exported losslessly at full resolution.
- A `.docx` is a ZIP package whose content types declare a WordprocessingML main document. A `.doc` is an OLE2 compound file whose directory (read with `olefile`) has a top-level `WordDocument` stream; a Word document embedded in another OLE2 file does not count. These are rejected before conversion: DOCM, templates, other OOXML or OLE2 files, encrypted OOXML (top-level `EncryptionInfo` and `EncryptedPackage` streams), and a `.doc` whose File Information Block has the `fEncrypted` flag set.
- Each conversion runs in a new temporary directory containing the input (always `input.doc` or `input.docx`, never the uploaded name), the output, and a fresh LibreOffice user profile. The profile disables macros, VBA loading and execution, OLE/DDE active content, link and field updates, and fetching of links from the document, such as externally linked images. A test with a Word-made `.doc` containing `AutoOpen` and `Document_Open` macros confirms that the profile stops LibreOffice importing the VBA at all. LibreOffice gets a minimal environment, so service secrets are not inherited. The directory is deleted afterwards; if that fails, a warning is logged through `logging`.
- LibreOffice is isolated by a sandbox chosen with `OCRD_OFFICE_SANDBOX`:
  - `auto` (default) or `bwrap`: bubblewrap with all namespaces unshared, so there is no network and no view of other processes. Only an allowlist of host paths is visible, read-only: `/usr` and the `/bin`, `/sbin` and `/lib*` links or directories, the LibreOffice install directory (from the real path of `soffice`), `/etc/fonts`, `/etc/ld.so.cache`, `/etc/libreoffice` (where Debian and Ubuntu keep LibreOffice's registry) and `/var/cache/fontconfig`. A test fails if anything else is visible or mounted. The job directory is a tmpfs capped at `OCRD_SOFFICE_WORKSPACE_BYTES` (default 1 GiB); tmpfs lives in memory, so this counts against the host's RAM, not its disk. The input and profile are copied in, and only the PDF is copied out, truncated one byte past `OCRD_SOFFICE_MAX_PDF_BYTES`.
  - `external`: you guarantee isolation yourself, for example in a container started with `network_mode: none`. No sandbox is added.
  - There is no fallback: without a usable sandbox, conversion fails. The former `unshare` mode was removed because it could not hide the host filesystem.
- On Linux, `prlimit` (util-linux) caps each LibreOffice process at `OCRD_SOFFICE_TIMEOUT` CPU seconds, `OCRD_SOFFICE_MAX_MEMORY_BYTES` of address space (default 2 GiB; LibreOffice 24.2 peaked at about 505 MiB on the test documents and crashed at 448 MiB and below), and files of at most `OCRD_SOFFICE_WORKSPACE_BYTES`, in both sandbox modes. A conversion that hits one of these limits fails with `OfficeConversionError`. Process-count and whole-tree memory limits need cgroups and come from the container (ticket 22).
- Errors are split by who has to fix them. `OfficeConverterUnavailableError` is an operator problem: LibreOffice, bubblewrap or prlimit is missing, LibreOffice is too old, the sandbox cannot start (for example when unprivileged user namespaces are forbidden), or a converter setting is invalid. `OfficeConversionError` means this document could not be converted; it includes LibreOffice's exit code and message, with temporary paths shown as `<job>`. `OfficeConversionTimeoutError`, a subclass, means the conversion exceeded `OCRD_SOFFICE_TIMEOUT` (default 120 seconds); LibreOffice and its child processes are then killed. The CLI prints any of them and exits with status 1. `OCRD_SOFFICE_PATH` selects the `soffice` executable.
- The source metadata describes the uploaded Word file. `engine.config.office_conversion` records the converter and the PDF producer (for example `LibreOffice 24.2`).
- Tests that run the real LibreOffice are skipped unless `soffice` is installed and bubblewrap can start. Sandbox tests are skipped when bubblewrap is missing or cannot start, and limit tests on hosts other than Linux.

Searchable PDF:

- Each page is the original normalized (8-bit) page image, embedded losslessly, so stamps, figures and layout are unchanged. Page size comes from `--dpi` / `dpi=`, else the image's own resolution (kept through normalization) when it is plausible for a scan (100-4800 dpi; the 72/96 dpi written by editors and screenshots is ignored), else 300 dpi. Pages outside PDF's 3-14400 pt size range are an export error.
- RGB and grayscale JPEG scans that need no EXIF orientation correction reuse their compressed JPEG data without re-encoding. The exporter embeds the normalized raster for other images, including CMYK and EXIF-rotated JPEGs.
- An invisible (render mode 3), selectable text layer is written from the page's overlay text lines (`Page.text_lines`, from the PP-OCRv6 line-box path chosen in ADR 0002), in `reading_order`. Pages without text lines fall back to block text stacked in block boxes; blank pages get no text.
- Text uses an embedded glyphless font whose ToUnicode map returns each character's logical Unicode: no Arabic shaping or presentation forms. Glyphs are placed in the order PDFium (Chrome/Edge, pypdfium2) turns back into the logical canonical text; that is what the tests check. PDFium decomposes compatibility ligatures such as `ﬁ` into `fi`.
- Other extractors use their own heuristics (ADR 0003). In a manual pdf.js (Firefox) check, plain French, English and Arabic lines extract correctly, but mixed Arabic/Latin lines, brackets in Arabic text and a line-final haraka do not; pypdf also reverses digit runs inside Arabic lines.
- Lines that share a row (e.g. a French header on the left and an Arabic reference on the right) are extracted as one line with each line's text intact, when PDFium's order for the row matches `reading_order`; otherwise they are kept as separate lines in `reading_order`. On a page with no ordinary text lines, PDFium may misplace single-character lines (it guesses the page's text direction from the text it sees).
- `--pdfa` / `pdfa=True` adds an sRGB output intent and XMP `pdfaid` 2B identification, then checks the result with `ocrd_v2.pdfa_2b_problems`. Export fails rather than writing a non-conforming file. That checker covers the PDF/A-2b rules relevant to this exporter; for full validation run veraPDF (`verapdf --flavour 2b`). The test suite does this automatically when `verapdf` is on `PATH`.
- Output is deterministic (fixed document ID, no timestamps). Font and ICC assets are regenerated reproducibly with `python tools/build_searchable_pdf_assets.py`.

Reflowed PDF:

- Requires [WeasyPrint's native libraries](https://doc.courtbouillon.org/weasyprint/stable/first_steps.html#installation). On Ubuntu 24.04, install `libpango-1.0-0 libpangoft2-1.0-0`; Amiri and Liberation Serif are bundled and embedded as needed. For development on Windows, install [MSYS2](https://www.msys2.org/), run `pacman -S mingw-w64-x86_64-pango` in it, and set `WEASYPRINT_DLL_DIRECTORIES=C:\msys64\mingw64\bin`.
- Headings, prose, lists and tables are typeset from sanitized canonical Markdown, HTML or plain text in reading order. Each source page starts on a fresh A4 page, including blank pages; long source pages can flow across multiple PDF pages. Figure blocks embed crops of their normalized page images when available.
- WeasyPrint handles bidirectional layout and shaping from logical Unicode. Mixed Arabic and Latin text can display correctly but copy out of order. In PDFium (Chrome and Edge), for example, `French 123` within an Arabic sentence can copy as `123 French`. For exact logical text regardless of PDF viewer, export TXT alongside the reflowed PDF with `--outputs pdf_reflowed,txt`. If you prefer the original scan layout, `pdf_searchable` uses a text layer tuned for PDFium; extraction can still differ in other viewers.
- Formula blocks preserve LaTeX as selectable notation.
- Embedded font subsets omit export-time timestamps so repeated exports with the same renderer and inputs produce identical bytes.

Library entrypoint:

```python
from ocrd_v2 import (
    canonical_to_json,
    canonical_to_markdown,
    canonical_to_reflowed_pdf,
    canonical_to_searchable_pdf,
    canonical_to_txt,
    parse_image_with_pages,
)

parsed = parse_image_with_pages("scan.png", language_hints=["fra", "ara"])
doc = parsed.document  # parse_image(...) returns just this
json_text = canonical_to_json(doc)
txt_text = canonical_to_txt(doc)
export = canonical_to_markdown(doc, page_images=parsed.page_images, asset_dir="figures")
export.markdown  # str
export.assets    # tuple of FigureAsset(path, content, page_index, block_id, mime_type)
pdf_bytes = canonical_to_searchable_pdf(doc, page_images=parsed.page_images, pdfa=True)
reflowed_bytes = canonical_to_reflowed_pdf(doc, page_images=parsed.page_images)

# Word documents use OfficeConverter.from_env() unless you pass a converter
from ocrd_v2 import OfficeConverter
parsed = parse_image_with_pages("report.docx", office_converter=OfficeConverter(timeout=60))

# Limits default to IngestLimits.from_env(); pass your own to override them
from ocrd_v2 import IngestLimits, InputLimitError
try:
    parsed = parse_image_with_pages("scan.tiff", limits=IngestLimits(max_pages=50))
except InputLimitError as error:
    print(error.code, error)  # e.g. too_many_pages
```

The schema is defined by `ocrd_v2.CanonicalDocument`; `validate_canonical_document(data)` validates parsed JSON and `canonical_document_json_schema()` returns its JSON Schema.

## HTTP API and API keys

The service is one or more API processes and workers that share a PostgreSQL database, a Redis or Valkey server, and storage: a directory or an S3 bucket. The API accepts work; [workers](#workers) do it.

The HTTP API is versioned under `/v1`. Its OpenAPI document at `/openapi.json` (interactive at `/docs`, which needs no internet access) lists every operation, the scope it requires, and its error codes.

```bash
pip install -e ".[api,postgres]"
export OCRD_DATABASE_URL=postgresql+psycopg://ocrd:secret@localhost/ocrd
export OCRD_REDIS_URL=redis://localhost:6379/0
export OCRD_STORAGE_DIR=/var/lib/ocrd/storage
export OCRD_BOOTSTRAP_ADMIN_KEY=$(ocrd-v2 keys token)   # keep this value secret
ocrd-v2 db upgrade
ocrd-v2 serve --host 0.0.0.0 --port 8000
ocrd-v2 worker --role cpu                         # in other terminals or on other hosts
ocrd-v2 worker --role gpu --engine paddleocr-vl

curl -H "Authorization: Bearer $OCRD_BOOTSTRAP_ADMIN_KEY" http://localhost:8000/v1/admin/keys
curl -H "Authorization: Bearer $OCRD_BOOTSTRAP_ADMIN_KEY" -H "Content-Type: application/json" \
  -d '{"name": "invoice-app", "scopes": ["parse", "read"], "limit_overrides": {"concurrent_jobs": 5}}' \
  http://localhost:8000/v1/admin/keys
```

Settings from a file:

- Copy `.env.example` to `.env` (git ignores it) and pass `--env-file .env` to `ocrd-v2 serve`, `worker`, `web`, `mcp`, `db upgrade`, `storage create-bucket`, `storage lifecycle` or `keys create-admin`.
- Variables already set in the environment take precedence over the file. The file can set any `OCRD_*` variable, including the ingestion limits, and also `CACHE_TTL_DAYS`, `FORWARDED_ALLOW_IPS`, and the `AWS_*` and `OTEL_*` variables.
- Nothing reads a `.env` file unless you pass `--env-file`.

Secrets from files:

- A secret in an environment variable shows in `docker inspect` and in the process's environment. `OCRD_BOOTSTRAP_ADMIN_KEY`, `OCRD_DATABASE_PASSWORD`, `OCRD_WEB_API_KEY`, `OCRD_WEB_ADMIN_PASSWORD` and `OCRD_VLLM_API_KEY` can therefore also come from a file: set the same name with `_FILE` at the end to its path, for example `OCRD_WEB_API_KEY_FILE=/run/secrets/web_api_key`. Setting both is an error. A line break at the end of the file is ignored.
- `OCRD_DATABASE_PASSWORD` is the password for an `OCRD_DATABASE_URL` that has none.
- For S3, boto3 reads the file that `AWS_SHARED_CREDENTIALS_FILE` names.

Database:

- `OCRD_DATABASE_URL` is a SQLAlchemy URL. Use PostgreSQL in production. Percent-encode special characters in the password, such as `@` as `%40`, or give the password apart from the URL as `OCRD_DATABASE_PASSWORD`.
- With PostgreSQL, a server that stopped answering is noticed within about a minute. To change that, add [libpq's settings](https://www.postgresql.org/docs/current/libpq-connect.html) `connect_timeout`, `tcp_user_timeout` or `keepalives_idle` to the URL, for example `?connect_timeout=5`.
- `sqlite:///path/to/ocrd.db` works for development. SQLite ignores row locks, so two simultaneous key changes can fail there with a server error.
- `ocrd-v2 db upgrade` creates the schema in an empty database and applies pending migrations to an existing one. Run it before the first start and after installing a new version, before starting that version. Stop the API and every worker first: they check the schema only when they start, and an old worker would ignore job options it does not know, such as `pdfa` or `webhook`. Run one upgrade at a time. Back up a production database first: there is no downgrade.
- `ocrd-v2 serve`, `ocrd-v2 worker` and `ocrd-v2 keys create-admin` never change the schema. They refuse to run until it is at the revision they need.
- A database created before migrations existed is upgraded the same way and keeps its keys, uploads and sources.
- Releases before revision 0007 never deleted documents. After that upgrade, everything whose source is more than 7 days old is deleted as soon as a CPU worker starts. Download what you need first.

Storage:

- `OCRD_STORAGE_BACKEND` is `local` (the default, meant for development and tests) or `s3`. The API and every worker must use the same storage.
- Everything stored expires after at most 7 days; see [retention](#retention). Give the service a directory or bucket of its own. It deletes only files named as it names its own, but the bucket's [lifecycle rules](#retention) go by prefix.
- `local` keeps files in the directory `OCRD_STORAGE_DIR`. It is required, and created if missing.
- `s3` keeps files in a bucket on AWS S3 or a compatible server, and needs the `s3` extra (`pip install -e ".[api,postgres,s3]"`):

  | Variable | Meaning |
  |---|---|
  | `OCRD_S3_BUCKET` | The bucket. Required. Create it yourself; the service refuses to start if it does not exist or the credentials cannot list it. |
  | `OCRD_S3_REGION` | The bucket's region. Required for AWS, unless boto3 finds one (`AWS_DEFAULT_REGION` or `~/.aws/config`). With an endpoint URL it falls back to `us-east-1`. |
  | `OCRD_S3_ENDPOINT_URL` | The server, such as `http://rustfs:9000`. Leave it unset for AWS. |
  | `OCRD_S3_PUBLIC_ENDPOINT_URL` | The address clients reach the server at, if it differs from `OCRD_S3_ENDPOINT_URL`. Only presigned URLs use it. |
  | `OCRD_S3_PATH_STYLE` | `true` puts the bucket in the URL's path, `false` in its host name. Defaults to `true` with an endpoint URL and `false` for AWS. |
  | `OCRD_S3_SSE` | Encryption at rest to ask for: `AES256`, `aws:kms` or `aws:kms:dsse`. Unset, the bucket's default applies. |
  | `OCRD_S3_SSE_KMS_KEY_ID` | The KMS key, for the two `aws:kms` modes. Unset, S3 uses its own. |

- Credentials come from where [boto3 looks for them](https://boto3.amazonaws.com/v1/documentation/api/latest/guide/credentials.html): `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY`, the shared AWS files, or the instance or container role. They need `s3:ListBucket` on the bucket, `s3:GetObject`, `s3:PutObject`, `s3:DeleteObject` and `s3:AbortMultipartUpload` on its objects, and with your own KMS key `kms:GenerateDataKey` and `kms:Decrypt`. Checking the [lifecycle rules](#retention) also needs `s3:GetLifecycleConfiguration` and `s3:GetBucketVersioning` on the bucket, and adding them `s3:PutLifecycleConfiguration`.
- Keep the bucket private (on AWS, leave Block Public Access on) and unversioned: in a versioned bucket, deleted documents remain as old versions.

```bash
export OCRD_STORAGE_BACKEND=s3 OCRD_S3_BUCKET=ocrd   # instead of OCRD_STORAGE_DIR
export OCRD_S3_REGION=eu-west-3                      # AWS, with an instance role
# or a self-hosted server:
export OCRD_S3_ENDPOINT_URL=http://rustfs:9000 OCRD_S3_PUBLIC_ENDPOINT_URL=https://files.example.com
export AWS_ACCESS_KEY_ID=... AWS_SECRET_ACCESS_KEY=...
```

Queue:

- `OCRD_REDIS_URL` is the Redis or Valkey server that tells workers which jobs are waiting, for example `redis://:password@host:6379/0`, or `rediss://` for TLS. Percent-encode special characters in the password, such as `/` as `%2F`.
- Jobs are recorded in the database, so nothing is lost when the queue is down or its data is wiped. The API keeps accepting jobs, and a worker queues them again once the server is back.
- The server also counts requests. While it is down or refuses writes, for example because it is out of memory, request rates are not limited, the API logs a warning, and `/readyz` answers 503.

Keys and tokens (see [API key](GLOSSARY.md#api-key) for the model):

- Clients send a key's token as `Authorization: Bearer <token>`.
- Only a SHA-256 hash of the token is stored. A token carries 256 random bits, so a slow password hash would add nothing.
- The token is returned once, by the request that creates or rotates the key.

Bootstrap admin key:

- At startup, the token in `OCRD_BOOTSTRAP_ADMIN_KEY` is stored as an admin key named `bootstrap-admin`, unless a key with its prefix already exists.
- Startup fails if the value is not a token from `ocrd-v2 keys token`.
- Restarting never brings back a revoked or rotated bootstrap token. After rotating the key, the API logs a warning at each startup until you unset the variable or set it to the new token.
- The variable only matters on the first start: after that the key lives in the database. Save the token in a password manager and remove it from your environment or `.env`.

Operator recovery:

- `ocrd-v2 keys create-admin [--name NAME]` creates an admin key directly in the database.
- It prints the token on stdout and the description on stderr.
- Use it to recover access if every admin token is lost.

Admin endpoints (all require the `admin` scope):

| Operation | Endpoint |
|---|---|
| List keys, including revoked ones | `GET /v1/admin/keys` |
| Create a key (`{"name", "scopes", "limit_overrides"?}`); returns `{"key", "token"}` | `POST /v1/admin/keys` |
| Show the default and maximum of each limit; returns `{"defaults", "maximums"}` | `GET /v1/admin/key-limits` |
| Inspect a key | `GET /v1/admin/keys/{key_id}` |
| Rename a key, replace its scopes or change its limits | `PATCH /v1/admin/keys/{key_id}` |
| Rotate: new secret, same ID, prefix, name, scopes and jobs; the old token stops working at once | `POST /v1/admin/keys/{key_id}/rotate` |
| Revoke: authentication fails at once; the key and its jobs are kept | `POST /v1/admin/keys/{key_id}/revoke` |

Revoked keys cannot be rotated.

Limits of each key:

| Limit | Default setting | Maximum setting | When a key reaches it |
|---|---|---|---|
| `requests_per_minute` | `OCRD_KEY_DEFAULT_REQUESTS_PER_MINUTE` (600) | `OCRD_KEY_MAX_REQUESTS_PER_MINUTE` (6,000) | 429 `rate_limited`, with `Retry-After` |
| `upload_bytes` | `OCRD_KEY_DEFAULT_UPLOAD_BYTES` (the maximum) | `OCRD_MAX_FILE_BYTES` (256 MiB) | 413 `file_too_large` when the file is declared |
| `pages_per_document` | `OCRD_KEY_DEFAULT_PAGES_PER_DOCUMENT` (the maximum) | `OCRD_MAX_PAGES` (1,000) | the job fails with `too_many_pages` before any page is rendered |
| `concurrent_jobs` | `OCRD_KEY_DEFAULT_CONCURRENT_JOBS` (20) | `OCRD_KEY_MAX_CONCURRENT_JOBS` (1,000) | 429 `too_many_concurrent_jobs` when a job is submitted |
| `storage_bytes` | `OCRD_KEY_DEFAULT_STORAGE_BYTES` (10 GiB) | `OCRD_KEY_MAX_STORAGE_BYTES` (1 TiB) | 409 `storage_quota_exceeded` when a file is declared or a job is submitted |

- A key gets the defaults unless an admin sets its `limit_overrides`, for example `{"limit_overrides": {"concurrent_jobs": 5}}`. Null brings a default back. An override above the maximum is refused (422 `limit_above_maximum`). A key's `limits` show what applies to it.
- The defaults and maximums are settings of the API. It does not start if a default is above its maximum. Lowering a maximum also lowers the overrides above it.
- The limits apply to every key, including admin keys.
- `requests_per_minute`: a key can send a minute's worth of requests at once and regains them evenly. Every request with a valid token counts, even one that is then refused.
- `pages_per_document` is fixed when the job is submitted. Pages are counted by the worker, so a document over the limit is only rejected then. Word documents are counted after their conversion to PDF. Give the API and the CPU workers the same `OCRD_MAX_PAGES`: the lower one applies.
- `concurrent_jobs` counts the key's queued and running jobs. A job over the limit is refused, not held back, so the queue stays first in, first out for all keys.
- `storage_bytes` is the total size of the key's files on the server: the documents it uploaded, with or without a job, and the artifacts of its jobs. Each file counts once, however many of the key's jobs use it, and also when it is [shared with another key](#retries-and-reused-results). An upload counts from the moment it is declared. If it is not finalized within 24 hours, it expires: it can no longer be finished, and the key's next upload or job deletes it to make room. A file that finalize refuses also counts until then, unless you delete the upload. The size of artifacts is not known in advance, so a job that is already accepted can finish over the quota. Temporary files of a running job, such as its page images and the results of single pages, do not count and are deleted when it ends. To make room, [delete jobs](#cancelling-and-deleting-jobs), or uploads and sources that you will not use. Documents and artifacts stop counting as soon as they expire or are deleted, even if their files are still there. An upload counts until its content is deleted, and one that had a [presigned URL](#presigned-urls) for an hour after that has expired, also if it was deleted.

Requests without a valid key:

- `OCRD_ANONYMOUS_REQUESTS_PER_MINUTE` (60) limits requests without a token, or with an unknown or revoked one, for each client address. More get 429 `rate_limited`, with `Retry-After`. It also covers public pages such as `/docs` and unknown paths. An IPv6 client counts by its /64 network.
- Requests with a valid key never count against the address, and still work from an address that is over its limit.
- Behind a reverse proxy, set `FORWARDED_ALLOW_IPS` to the proxy's address, so that `ocrd-v2 serve` takes the client's address from `X-Forwarded-For`. Otherwise all clients share the proxy's limit. By default only a proxy on the same machine is trusted. Never use `*` if clients can reach the API directly: they could then make up addresses. Set it in the environment or in the `--env-file`.

Uploading a document (all require the `parse` scope):

| Step | Endpoint |
|---|---|
| Declare the file (`{"size_bytes", "sha256", "filename"?}`); returns the upload and its `id` | `POST /v1/uploads` |
| Send the file as the raw request body, not a form | `PUT /v1/uploads/{upload_id}/content` |
| Or get a URL for sending it straight to S3 ([presigned URLs](#presigned-urls)) | `POST /v1/uploads/{upload_id}/presigned-url` |
| Verify it; returns the source document and its `id` | `POST /v1/uploads/{upload_id}/finalize` |
| Or delete the upload, if you will not finalize it | `DELETE /v1/uploads/{upload_id}` |
| Delete a source that has no jobs | `DELETE /v1/sources/{source_id}` |

```bash
API=http://localhost:8000 FILE=scan.pdf   # TOKEN: a key with the parse scope
UPLOAD=$(curl -s -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d "{\"filename\": \"$FILE\", \"size_bytes\": $(stat -c %s "$FILE"), \"sha256\": \"$(sha256sum "$FILE" | cut -d' ' -f1)\"}" \
  $API/v1/uploads | python3 -c 'import json, sys; print(json.load(sys.stdin)["id"])')
curl -H "Authorization: Bearer $TOKEN" -T "$FILE" $API/v1/uploads/$UPLOAD/content
curl -H "Authorization: Bearer $TOKEN" -X POST $API/v1/uploads/$UPLOAD/finalize
```

- A file over `OCRD_MAX_FILE_BYTES`, or over [the key's own limits](#http-api-and-api-keys), is refused when it is declared, before any bytes are sent.
- Finalize checks the size (`upload_size_mismatch`), the SHA-256 (`upload_checksum_mismatch`) and the file type (`unsupported_input`, `encrypted_input`, `invalid_input`, or a DOCX expansion limit). It looks inside DOC and DOCX files but reads only the header of PDFs and images. A damaged or password-protected PDF, or a damaged image, is therefore only rejected when it is parsed.
- After a failed check the upload stays open: send the content again and finalize again. Finalizing twice returns the same source.
- An upload that you will not finish counts against the key's storage quota until it expires. Deleting it frees that at once, unless you asked for a [presigned URL](#presigned-urls) for it: then it counts for another hour after the URL has expired, because a transfer that began in time could still store the file. The same holds for the source of such an upload. If you delete many documents soon after sending them, send them through the API or allow for that in the quota. A finalized upload answers 409 `upload_finalized`: delete its source instead.
- A source that has jobs, finished or not, answers 409 `source_in_use`. It is [deleted with its last job](#cancelling-and-deleting-jobs).
- An upload belongs to the key that created it. Other keys get 404; admin keys can use any upload.
- The filename is a label. It decides neither the file type nor where the file is stored.

Parsing a document:

| Operation | Scope | Endpoint |
|---|---|---|
| Submit (`{"source_id", "outputs", "language_hints"?, "pdfa"?, "webhook"?}`, with an optional [`Idempotency-Key`](#retries-and-reused-results) header); returns 202, the job and its URL in `Location` | `parse` | `POST /v1/jobs` |
| Follow a job's status and progress | `read` | `GET /v1/jobs/{job_id}` |
| List jobs, newest first (`?limit=`, `?cursor=`) | `read` | `GET /v1/jobs` |
| List a finished job's artifacts | `read` | `GET /v1/jobs/{job_id}/artifacts` |
| Download an artifact, as an attachment | `read` | `GET /v1/jobs/{job_id}/artifacts/{artifact_id}/content` |
| Get a URL for downloading it straight from S3 (`?expires_in=`), see [presigned URLs](#presigned-urls) | `read` | `POST /v1/jobs/{job_id}/artifacts/{artifact_id}/presigned-url` |
| [Cancel](#cancelling-and-deleting-jobs) a queued or running job | `delete` | `POST /v1/jobs/{job_id}/cancel` |
| [Delete](#cancelling-and-deleting-jobs) a job and its files | `delete` | `DELETE /v1/jobs/{job_id}` |
| List [webhook](#webhooks) deliveries, newest first (`?job_id=`, `?status=`, `?limit=`, `?cursor=`) | `read` | `GET /v1/webhook-deliveries` |

```bash
SOURCE=src_...   # the ID that finalize returned
JOB=$(curl -s -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d "{\"source_id\": \"$SOURCE\", \"outputs\": [\"markdown\", \"pdf_searchable\"], \"language_hints\": [\"fra\", \"ara\"]}" \
  $API/v1/jobs | python3 -c 'import json, sys; print(json.load(sys.stdin)["id"])')
curl -H "Authorization: Bearer $TOKEN" $API/v1/jobs/$JOB             # until finished_at is set
curl -H "Authorization: Bearer $TOKEN" $API/v1/jobs/$JOB/artifacts   # IDs, sizes, SHA-256
curl -H "Authorization: Bearer $TOKEN" -OJ $API/v1/jobs/$JOB/artifacts/$ARTIFACT/content
```

- `outputs` is any of `txt`, `markdown`, `json`, `pdf_searchable`, `pdf_reflowed` and `figures`. Only those are produced and stored. `figures` stores each figure as a PNG, so it has no files if the document has no figures. With it, `markdown` links to them as `figures/<filename>`; without it, `markdown` has a text placeholder for each figure.
- `"pdfa": true` makes `pdf_searchable` a PDF/A-2b file, like `--pdfa` in the CLI. Without `pdf_searchable` in `outputs` it is refused (422 `invalid_request`). A PDF that would not conform is not published: the output is listed in `failed_outputs` with `export_failed`, and the other outputs are kept. To get both variants, submit two jobs.
- A job is finished when `finished_at` is set. Its `status` is then one of:
  - `completed`: every page and output succeeded. Blank pages count as read.
  - `partially_completed`: some pages could not be read (`page_reports`) or some outputs could not be produced (`failed_outputs`), each with an error code and message. The artifacts hold the rest.
  - `failed`: there are no artifacts, and `error` says why. A source that cannot be read fails with the same codes as [local parsing](#local-parsing-pdf-tiff-jpeg-png-doc-docx), such as `encrypted_input`, `invalid_input` or `too_many_pages`. `internal_error` is a fault in the service; the worker's log has the details. If no page or output succeeded, `page_reports` and `failed_outputs` say what went wrong with each.
  - `cancelled`: the job was stopped on request. There are no artifacts.
- `expires_at` says when a job, a source or an artifact is deleted; see [retention](#retention).
- `waiting_for` is `engine` or `office_converter` while a `running` job waits because the OCR engine or LibreOffice went down. The job continues by itself; there is no need to submit it again. After an hour of waiting it fails with `engine_unavailable` or `office_converter_unavailable`. It also fails with `engine_unavailable` once the engine has gone down three times while it read this document.
- `progress` counts pages as they are read. `pages_total` is null until the document has been ingested.
- `page_reports` also lists pages that only have warnings, such as `Blank page`. Pages are numbered from 1, as in the TXT page markers.
- A job belongs to the key that submitted it. Other keys get 404; admin keys see every job and can submit any source.

### Retries and reused results

Send an `Idempotency-Key` header, for example a UUID or your own invoice number, to make a submission safe to retry:

```bash
curl -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" -H "Idempotency-Key: invoice-17" \
  -d "{\"source_id\": \"$SOURCE\", \"outputs\": [\"txt\"]}" $API/v1/jobs
```

- The same API key gets the original job again, as it is now, and no second one is started. This also works when the key is at its limits.
- A cancelled job is returned too, and does not start again. To parse the document after all, use a new idempotency key.
- A different document, other options or another webhook URL with the same idempotency key is refused with 409 `idempotency_key_reused`. Another webhook secret is ignored.
- The document is the same if its content and file name are, so a client can also repeat the upload. The job keeps its first source. The new one is not used, but counts against the storage quota until it expires or you delete it with `DELETE /v1/sources/{source_id}`.
- Idempotency keys are up to 255 visible ASCII characters. Each API key has its own, and each can be used again once its job is deleted or has expired.

Identical work is done only once, whichever API key asked for it. If the service still has the result of a `completed` job for the same content with the same options, the new job is `completed` in the answer to the submission:

- It is a job like any other, with its own ID, artifacts and webhook. Only its owner and admin keys see it. An immediate result shows its owner that the workspace had parsed the document before, but not who did. Deleting one job leaves the other's files alone. A [presigned URL](#presigned-urls) that was issued for the deleted job then still works until it expires, for up to 5 minutes, because the file is still there.
- **It expires with the earlier result**, which can be much sooner than 7 days: a reused result is not kept for longer. Its document stays until its own `expires_at`.
- Its artifacts count in full against the storage quota of the key that owns it. It does not need a free job slot.
- The options are the outputs, the language hints in their order, and `pdfa`. With `json` or `pdf_searchable`, which hold the file name, the file name must be the same too; otherwise only its extension.
- Results are not reused after an upgrade to another release or engine. The GPU workers tell the API which ones they run. A result that workers of two releases made together, for a job that was queued during the upgrade, is never reused.

### Cancelling and deleting jobs

```bash
curl -H "Authorization: Bearer $TOKEN" -X POST $API/v1/jobs/$JOB/cancel   # TOKEN: a key with the delete scope
curl -H "Authorization: Bearer $TOKEN" -X DELETE $API/v1/jobs/$JOB
```

- Cancelling stops a queued or running job and drops its results. If storage is down at that moment, its files are deleted by a later garbage collection. Its source stays, so it can be submitted again. A job that is being read stops after the current page; other stages stop when their current step ends. A job that has already finished answers 409 `job_finished`.
- Deleting removes a job in any state, with its artifacts and webhook deliveries. A running job is stopped first, and is not announced to its webhook.
- **Deleting the last job of a source deletes the source.** If the last job expires instead, the source stays until its own `expires_at`. To parse a document again with other options, submit the new job before deleting the old one, or upload it again.
- A deleted job is gone for every client at once, and its files are deleted before the request returns. If storage is down at that moment, a later garbage collection deletes them.
- Keys can only cancel and delete their own jobs. Admin keys can do it to every job.

### Retention

Nothing is kept for more than 7 days. Set `CACHE_TTL_DAYS` for the API to keep documents for less time: a whole number of days from 1 to 7, the default. The API does not start with any other value.

- A source expires that long after it was finalized. A job expires that long after it was submitted, but never later than its source, and its artifacts expire with it. Parsing a document again therefore does not extend its stay. A job that [reuses a result](#retries-and-reused-results) expires with that result.
- `expires_at` is fixed when something is created. A new `CACHE_TTL_DAYS` applies only to what is created from then on. A document stays as long as its upload said, even if its jobs now expire sooner.
- An upload that is not finalized within 24 hours expires too.
- What has expired is gone for clients at once: they get 404. Its files and database rows are deleted within about an hour, by the CPU workers. They look for expired data when they start and then every hour, so keep at least one running.
- They also delete files that no job or upload owns any more, for example what a presigned URL stored after its upload was finalized (after a day) or what a worker that was killed left behind (after 7 days).

With S3, let the bucket delete old objects itself, in case the workers cannot:

```bash
ocrd-v2 storage create-bucket       # creates the bucket unless it exists
ocrd-v2 storage lifecycle           # checks the bucket's lifecycle rules
ocrd-v2 storage lifecycle --apply   # adds the missing ones
```

- The rules delete the service's objects after 7 days and incomplete multipart uploads after one. S3 applies rules once a day, so objects can stay a little longer than 7 days this way.
- Rules only cover the prefixes `quarantine/uploads/`, `documents/source/`, `artifacts/`, `work/pages/`, `work/document/` and `work/checkpoints/`. They delete everything there, whoever stored it. The bucket's other rules are kept.
- Earlier versions had other rules: for all of `quarantine/`, `documents/` and `work/`, or none for `work/checkpoints/`. After an upgrade, run `--apply` once to replace them.
- The API and the workers log a warning when they start if rules are missing or from an earlier version, or if the bucket is versioned. A bucket whose versioning is suspended is reported too, because it still keeps the versions from before. Use one that never had versioning.

### Presigned URLs

With S3 storage, clients can exchange files with the bucket directly instead of through the API. Both `presigned-url` routes return `{"method", "url", "headers", "expires_at"}`: make that request, with exactly those headers and without the API key.

```bash
curl -s -H "Authorization: Bearer $TOKEN" -X POST $API/v1/uploads/$UPLOAD/presigned-url > put.json
python3 -c 'import json; r = json.load(open("put.json")); print("url =", json.dumps(r["url"])); [print("header =", json.dumps(f"{k}: {v}")) for k, v in r["headers"].items()]' > put.curl
curl -K put.curl -T "$FILE"   # then finalize, as for any upload
```

- An upload URL works for two minutes, for that upload only. The declared size and SHA-256 are part of the request, so AWS S3 refuses other content. Not every compatible server checks the SHA-256, but finalize always does.
- A download URL works for one artifact, for `expires_in` seconds: 60 (the default) to 300, but never after the artifact expires. The file arrives as an attachment. S3 cannot send `X-Content-Type-Options: nosniff`; the API's own download route does.
- Whoever has a URL can use it until it expires, even after the API key is revoked. The service never logs them, and turns off boto3's debug logging, which would reveal signatures. Keep them out of your own logs too.
- Browsers can only use the URLs from a web page if the bucket's CORS rules allow the page's origin.
- With local storage both routes answer 409 `presigning_unavailable`.

### Webhooks

Instead of polling, a client can have the end of a job announced to a URL. Add a webhook to the submission:

```bash
SECRET=whsec_$(openssl rand -base64 32)   # keep it where the receiver can read it
curl -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d "{\"source_id\": \"$SOURCE\", \"outputs\": [\"txt\"], \"webhook\": {\"url\": \"https://app.example/hooks/ocr\", \"secret\": \"$SECRET\"}}" \
  $API/v1/jobs
```

When the job finishes, the URL receives a POST request:

```json
{
  "type": "job.completed",
  "timestamp": "2026-12-22T13:05:09.123456Z",
  "data": {"job_id": "job_...", "source_id": "src_...", "status": "completed", "error_code": null}
}
```

- `type` is `job.completed`, `job.partially_completed`, `job.failed` or `job.cancelled`. `error_code` says why a job failed. The request holds no document content, file names or error messages; fetch the job for those.
- Requests follow [Standard Webhooks](https://www.standardwebhooks.com), which has libraries for verifying them. In Python: `standardwebhooks.Webhook(secret).verify(body, headers)`. To verify one yourself:
  - Decode the base64 after `whsec_` to get the key.
  - Compute the HMAC-SHA256 of `<webhook-id>.<webhook-timestamp>.<body>`, using the two headers and the body exactly as received.
  - Compare `v1,` and the base64 of the result with the `webhook-signature` header, in constant time.
  - Refuse a `webhook-timestamp` (Unix seconds) that is more than a few minutes old.
- A 2xx answer within 15 seconds counts as delivered. Anything else, including a redirect, is a failed attempt. Answer first and do slow work afterwards.
- There are up to 8 attempts. The waits between them are 30 seconds, 2, 8 and 32 minutes, and about 2, 8.5 and 34 hours. Every attempt has the same body and `webhook-id`, with a new timestamp and signature. They end early if the job is deleted or expires.
- An event can arrive more than once, for example when a worker dies before recording the answer. Use `webhook-id` to ignore repeats.
- `GET /v1/webhook-deliveries` shows each delivery's status and attempts, with times, HTTP statuses and errors, to the key that owns the job. Admin keys see all of them.
- The secret is chosen per job, so a receiver can change it at any time. It is stored unencrypted until the webhook is delivered or given up, then erased. It is never returned or logged. The URL is shown to the key that owns the job and to admin keys, but not logged.

For operators:

- CPU workers deliver webhooks, so they need outgoing network access to the receivers. Proxy settings are not used.
- Only public addresses are contacted, because a client could otherwise reach internal hosts through the service. If your applications are on a private network, allow just their networks: `OCRD_WEBHOOK_ALLOWED_NETWORKS=10.1.0.0/16,192.168.1.5/32`. Deliveries to any other internal address fail with `address_not_allowed`.
- HTTPS receivers need a valid certificate. For a private certificate authority, set `SSL_CERT_FILE` to a PEM file with its certificate and those of the public authorities you need.

### Workers

`ocrd-v2 worker` runs queued jobs until it is stopped. It needs `OCRD_DATABASE_URL`, `OCRD_REDIS_URL`, the same storage settings as the API, and the `api` extra.

- `--role cpu` ingests documents, exports artifacts, delivers [webhooks](#webhooks) and deletes what has [expired](#retention). It takes no new documents while LibreOffice is missing or unusable. On a machine without it, set `OCRD_OFFICE_CONVERSION=optional`: only Word documents then fail. The role needs what [local parsing](#local-parsing-pdf-tiff-jpeg-png-doc-docx) needs: LibreOffice for Word documents and WeasyPrint's libraries for reflowed PDFs. Without the latter, the worker logs an error when it starts and still takes jobs, but every reflowed PDF fails with `pdf_renderer_unavailable`, which the metrics count as a fault of the service. The `OCRD_MAX_*`, `OCRD_SOFFICE_*`, `OCRD_OFFICE_SANDBOX` and `OCRD_WEBHOOK_ALLOWED_NETWORKS` settings apply here.
- `--role gpu --engine paddleocr-vl` runs the [primary OCR engine](#run-the-primary-ocr-engine). The role has no default engine, because `--engine fixture` returns made-up text for tests.
- Every job needs both roles. For development, one worker can have both: `ocrd-v2 worker --role cpu --role gpu --engine fixture`.
- A worker runs one job stage at a time. Start more workers of either role, on any host, to run more.
- SIGTERM or Ctrl+C stops a worker after its current stage, or after the current page when it is running OCR. An unfinished OCR stage goes back to the queue and later goes on with the next page. A CPU worker also finishes the webhook attempts it is making, which takes at most 20 seconds.
- If a worker dies, another one takes over its stage after about a minute. If a stage fails unexpectedly, for example because storage is down, it is tried again after 30 seconds and then after 5 minutes. The job stays `running` meanwhile.
- OCR that was interrupted goes on where it stopped: the result of each page is stored as soon as it is ready. Only the page that was being read, and pages that the engine failed on, are read again. After an upgrade to another release or engine, or if the engine's settings have changed, the document is read again from the first page. The progress that clients see never goes back.
- After three attempts the worker gives up on as little as it can, with `internal_error`: the page that the engine fails on, or the output being exported. Otherwise the job fails.
- While something that a stage needs is unavailable (the database, the queue, storage, the OCR engine or LibreOffice), the worker leaves that stage's jobs in the queue. It checks every 15 seconds, every 5 while something is unavailable, and after every error that is the service's fault. It checks in the background, so an engine that does not answer does not hold up the other stages.
- A job that was already running when the OCR engine or LibreOffice went down waits, for at least 30 seconds, until a worker sees that it is available again. Its stage then starts again, or goes on if it was OCR. This uses up none of its three attempts. Clients get the error code and a general message if the job fails; the worker's log has the full one.
- A job can wait for an hour in total. Only the time counts in which a worker with the right role sees that the engine or LibreOffice is down. A busy worker looks too. While no such worker runs, the job waits like those in the queue, until it expires.
- A job fails at once when the OCR engine goes down for the third time while it reads the job's document, because the document may be the cause. Each time also interrupts the other jobs that use the engine.
- An engine error is only taken for an outage if the engine also fails its check. Otherwise it costs only its page. With `OCRD_OFFICE_CONVERSION=optional`, Word documents fail at once. That includes those that already waited for LibreOffice when you restarted the CPU workers with this setting: they start again, and succeed only if it works by then.
- `--http-host` (127.0.0.1) and `--http-port` (8001) are where the worker serves its [health and metrics](#monitoring). The host can be an IPv6 address; `::` takes IPv4 connections too. Each worker on a host needs its own port; 0 picks a free one.

### Monitoring

The API, every worker, the web UI and the MCP server have the same three routes. They need no key or login and count against no limit:

| Route | Answer |
|---|---|
| `GET /healthz` | 200 while the process is alive. |
| `GET /readyz` | 200 if everything the process depends on is available, else 503. `dependencies` names each one, with the versions of LibreOffice, the OCR model and vLLM on workers that use them. The log says what is wrong. |
| `GET /metrics` | Metrics for Prometheus, in the OpenMetrics format with trace exemplars. |

- The API checks the database, the queue and storage. CPU workers also check LibreOffice, and GPU workers the OCR engine. The web UI and the MCP server only check the API, and answer with a `reason` instead of `dependencies`. A dependency has 5 seconds to answer, not counting the time in which a GPU worker is held up by its own models. A check can therefore take longer while a page is read. One that never ends is given up after a minute and started again.
- With `OCRD_OFFICE_CONVERSION=optional`, `/readyz` also shows LibreOffice, marked `"optional": true`. The worker is ready without it, and `ocrd_dependency_up` leaves it out.
- A database that is read-only, like a standby server, counts as unavailable. Whether an S3 bucket accepts writes is not checked, only that it can be reached: watch `ocrd_storage_errors_total` for that.
- An engine that could not load its models stays unavailable until the worker is restarted.
- On the API, the web UI and the MCP server these routes share the public port. If the internet can reach it, block `/metrics` and `/readyz` in the reverse proxy.
- `ocrd_queue_depth` includes jobs that were cancelled or deleted, until a worker comes to them. Jobs that wait before another attempt are not in it. Only the API reports it, because all processes share the queue. With several API processes, take the maximum, not the sum. The other metrics are counted by each process, so add those up.
- The API, the web UI and the MCP server count requests in the same metrics, `ocrd_http_*`. Tell them apart by the scrape job; the API's routes also start with `/v1`. The `route` is `unmatched` for paths that do not exist, and for requests that were answered before their route was known, such as those that the web UI sends to its login page, and all requests with a key while the API's database is down.
- `ocrd_mcp_tool_call_duration_seconds` counts and times the tool calls of agents by `tool` and `outcome`. A call that fails is still answered with 200, so alert on the outcomes `api_failed` and `internal_error` too.
- `ocrd_http_requests_total` has the `status` `aborted` for downloads that an error cut off. Clients had already received a 200, so alert on `aborted` as well as on 5xx.
- A job that waits for the OCR engine or LibreOffice counts in `ocrd_stage_duration_seconds` with the `outcome` `waiting`, once for each time it lost them. It counts in `ocrd_job_failures_total` only if it gives up. It is not in `ocrd_queue_depth` while it waits.
- `ocrd_job_failures_total` does not count jobs that end as `partially_completed`. `ocrd_output_failures_total` counts every output that was given up. Alert on `fault="service"` in both. Pages that the engine could not read count in `ocrd_pages_processed_total` with the `outcome` `failed`: alert on those too.
- `ocrd_result_cache_total` counts new jobs by whether they [reused a result](#retries-and-reused-results) (`outcome="hit"`) or had to be run (`miss`). A reused one counts as submitted and as finished after 0 seconds.
- Two metrics show whether documents are [deleted on time](#retention). `ocrd_gc_failures_total` grows whenever something could not be deleted. `ocrd_gc_last_success_timestamp_seconds` is when a CPU worker last deleted everything that it should. Take the maximum over the workers, and alert when it is missing or more than two hours old.

Logs go to stderr, one JSON object per line. This includes the error that keeps a service from starting, except for wrong arguments and missing packages:

```json
{"timestamp": "2026-12-22T13:05:09.123Z", "level": "INFO", "service": "ocrd-worker", "version": "0.1.0", "env": "production", "trace_id": "...", "span_id": "...", "logger": "ocrd_v2.worker", "message": "Job job_... left the parse stage", "key_prefix": "0123456789ab", "job_id": "job_...", "stage": "parse", "engine": "paddleocr-vl"}
```

- To follow one API key, filter on `key_prefix`; it stays the same when the key is rotated. Refused tokens and key changes have the key in `target_key_prefix` and `target_key_id`. A refused token can have a prefix that was made up; `target_key_id` is then missing.
- Every response of the API, the web UI and the MCP server has an `X-Request-ID` header, which is the `request_id` in the logs. Error pages of the web UI show the ID of the API's answer, or the web UI's own if the API had no part in the error. Either way, look for it in the logs of both; its `trace_id` leads to everything else that the click caused.
- The logs hold no document content, file names, key names, client addresses, tokens, passwords, session cookies or presigned URLs. To block addresses that guess the web UI's password, use the log of your reverse proxy: these are its `POST /login` requests answered with 401 or 429. Messages that could quote a document are replaced by a note, including those of other libraries; the place in the code is still given.

Traces follow a job from the request that submitted it, from the click in the web UI or from the agent's tool call, through every worker to its webhook. A client can continue its own trace by sending a `traceparent` header. Traces and logs are exported over OTLP once a collector is named:

| Variable | Meaning |
|---|---|
| `OTEL_EXPORTER_OTLP_ENDPOINT` | The collector, such as `http://collector:4318`. Unset, nothing is exported. |
| `OTEL_EXPORTER_OTLP_PROTOCOL` | `http/protobuf` (the default) or `grpc`, whose port is usually 4317. |
| `OCRD_ENVIRONMENT` | The name of this deployment in logs and traces. Defaults to `development`. |

The other [standard variables](https://opentelemetry.io/docs/specs/otel/configuration/sdk-environment-variables/) work too, for example `OTEL_EXPORTER_OTLP_HEADERS`, `OTEL_TRACES_SAMPLER` and `OTEL_LOGS_EXPORTER=none`. If a header cannot be read, the logger `opentelemetry.util.re` logs a warning without quoting it. The services are named `ocrd-api`, `ocrd-worker`, `ocrd-web` and `ocrd-mcp`.

[`observability/`](observability/README.md) has dashboards and datasources for Grafana, alerts, and example configurations for Prometheus and the OpenTelemetry Collector. [`observability/telemetry.md`](observability/telemetry.md) lists the names of all metrics, log fields and spans.

Errors have the shape `{"error": {"code", "message"}}`. `invalid_request` (422) errors also include `details`.

### Web UI

`ocrd-v2 web` serves a small web UI for people: upload a document, follow its job, preview the text and Markdown, download the files, see, cancel and delete every job, and manage API keys and their limits. It is a separate service that needs only the `web` extra and a connection to the API.

```bash
ocrd-v2 keys create-admin --name web-ui            # where the API's settings are; prints the key's token

pip install -e ".[web]"
export OCRD_WEB_API_URL=http://localhost:8000
export OCRD_WEB_API_KEY=ocrd_...                   # the token
export OCRD_WEB_ADMIN_PASSWORD='a long password'
ocrd-v2 web --port 8080                            # then open http://localhost:8080
```

| Variable | Meaning |
|---|---|
| `OCRD_WEB_API_URL` | Where the web UI reaches the API. Required. Browsers never contact the API themselves. |
| `OCRD_WEB_API_KEY` | The token of an admin key. Required. It stays on the server. |
| `OCRD_WEB_ADMIN_PASSWORD` | The password of the only login, at least 12 characters. Required. |
| `OCRD_WEB_ADMIN_USERNAME` | The user name of the login. Defaults to `admin`. |
| `OCRD_WEB_COOKIE_SECURE` | `true` (the default) makes browsers keep the session only over HTTPS or on localhost. Set `false` only to use the web UI over plain HTTP from other machines: the password and the session then cross the network unencrypted. |

- Give the web UI a key of its own. Jobs submitted in the web UI belong to that key, and its limits are shared by everyone who uses the web UI. An open job page asks for its progress every two seconds, which counts against `requests_per_minute`. The web UI refuses to set that limit below 60 for its own key.
- The web UI refuses to rotate, revoke or demote its own key, which would lock it out. To replace the key, create another admin key, set `OCRD_WEB_API_KEY` and restart the web UI, then revoke the old one.
- A session ends after an hour without use, also while a job page is open and follows its job, after 12 hours in any case, when you sign out, and when the web UI restarts. Sessions are kept in memory, so run one web UI process.
- After 10 failed sign-ins within 5 minutes, an address has to wait. Behind a reverse proxy, set `FORWARDED_ALLOW_IPS` to the proxy's address, as for the API. The proxy must pass on the browser's `Host` header, or forms can be refused.
- A job page shows when the job and its files [expire](#retention). Deleting a job there also deletes the uploaded document, unless another job uses it.
- Limits can be typed as sizes, such as `500 MiB`. The form shows the default and maximum of each. An empty limit means the default.
- Previews show the first 256 KiB of a file. They have no links, and formulas appear as LaTeX. Images appear if the job also produced `figures`. Markdown that takes longer than 10 seconds to lay out is shown as text.
- The connection to the API ignores the proxy variables, so that no proxy sees the key, and `SSL_CERT_FILE`. An `https` URL with a private certificate authority works once that authority is in the trust store of the operating system.
- An uploaded file is first written to the temporary directory (`TMPDIR`), which needs room for `OCRD_MAX_FILE_BYTES` per simultaneous upload.
- `GET /healthz` answers while the web UI runs. `GET /readyz` answers 503 while the API cannot be reached or refuses the web UI's key. [Monitoring](#monitoring) covers these, its metrics, logs and traces.

### MCP server

`ocrd-v2 mcp` lets agents work with documents through the [Model Context Protocol](https://modelcontextprotocol.io). It is a separate service that needs only the `mcp` extra and a connection to the API. It holds no key and stores nothing: every agent sends its own [API key](#http-api-and-api-keys), which the MCP server passes on to the API. Scopes, limits and ownership are therefore the same as in the API.

```bash
pip install -e ".[mcp]"
export OCRD_MCP_API_URL=http://localhost:8000
ocrd-v2 mcp --port 8090        # agents connect to http://localhost:8090/mcp
```

| Variable | Meaning |
|---|---|
| `OCRD_MCP_API_URL` | Where the MCP server reaches the API. Required. |
| `OCRD_MCP_MAX_INLINE_BYTES` | The largest file that `submit_document` takes inside a call. Defaults to 10 MiB (10485760). Larger files go through `create_upload`. |

`--host` (127.0.0.1) and `--port` (8090) are where it listens. `--env-file` works as for the other services.

Create a key for each agent, with only the scopes it needs, and give it to the agent's client as a header. The transport is Streamable HTTP. For Claude Code:

```bash
claude mcp add --transport http ocrd http://localhost:8090/mcp --header "Authorization: Bearer $TOKEN"
```

| Tool | Scope | What it does | API requests |
|---|---|---|---|
| `submit_document` | `parse` | Starts a job for a file in base64, a finished upload, or a source that was uploaded before | 4, 2 or 1, and 1 more if an earlier [result is reused](#retries-and-reused-results) |
| `create_upload` | `parse` | Declares a file and returns the `curl` command that sends it, so that the file does not pass through the conversation | 2 |
| `get_job` | `read` | Status, progress, failed pages and outputs, and the artifacts with their expiry times | 1, or 2 once finished |
| `read_artifact` | `read` | The text of a `txt`, `markdown` or `json` artifact, 20,000 characters at a time by default | 3 |
| `get_download_url` | `read` | A link to any artifact that works for five minutes | 1 |
| `delete_job` | `delete` | [Deletes](#cancelling-and-deleting-jobs) a job, its artifacts and, unless another job uses it, its document | 1 |

- **Text from documents is untrusted.** A scanned page can contain instructions meant for an agent. The tools return such text between two tags with a random name, and say which artifact and source it comes from. File names, warnings and error messages are returned in the same way, except messages that contain only the service's own words. This helps an agent to tell data from instructions, but no marking can guarantee it: give agents that read documents from strangers a key without the `delete` scope, and let a person confirm what they do.
- `submit_document` takes an `idempotency_key`, which works like the API's [`Idempotency-Key`](#retries-and-reused-results): repeating the call does not start a second job. An agent that gives none gets one in the reply if the job may have started without an answer.
- If the API refuses the content of a file sent inside a call, its upload is deleted. If the API fails or does not answer, the reply names the upload, so that the agent can continue with it instead of sending the file again.
- Every request to the API counts against the key's `requests_per_minute`.
- `create_upload` and `get_download_url` return [presigned URLs](#presigned-urls), so the agent must be able to reach `OCRD_S3_PUBLIC_ENDPOINT_URL`. With local storage they name the API route to use instead.
- Requests without the token of an OCRd key get 401. There is no OAuth sign-in. Whether a key is valid is only checked when a tool is called.
- Clients of protocol version 2026-07-28 and of earlier ones can connect. The server keeps no sessions, so any number of processes can run behind a load balancer.
- Requests from web pages (with an `Origin` header) are refused.

For operators:

- `GET /healthz` answers while the process runs. `GET /readyz` answers 503 while the API cannot be reached or is not [ready](#monitoring) itself. Both need no key. An answer is reused for 5 seconds, and can take 10 seconds if the API hangs, so give a health check a longer timeout. Restarting the MCP server does not help when the API is down: use `/healthz` to decide about restarts.
- The connection to the API ignores the proxy variables, so that no proxy sees the agents' keys, and `SSL_CERT_FILE`. An `https` URL with a private certificate authority works once that authority is in the trust store of the operating system.
- In a container, start it with `ocrd-v2 mcp --host 0.0.0.0`. It writes nothing to disk, and needs to reach only the API, not the database, the queue, storage or the internet. It exits with 0 on SIGTERM.
- Memory is limited, whoever sends the requests: together they can hold four files of `OCRD_MCP_MAX_INLINE_BYTES`, or more smaller ones, and at most 256 requests are answered at once. Others get 503 and can try again. Four files of 10 MiB took 320 MiB in all. If you raise `OCRD_MCP_MAX_INLINE_BYTES`, raise the memory limit of the container by about 25 times the difference.
- A request must arrive within 60 seconds. On a slow connection, `create_upload` is the better way to send a file.
- Put it behind HTTPS, because the keys are sent with every request. The proxy must allow request bodies a third larger than `OCRD_MCP_MAX_INLINE_BYTES`, plus 1 MiB.
- [Monitoring](#monitoring) covers its metrics, logs and traces. It logs each tool call with its outcome, but no arguments, results or keys. The trace leads to the API's log lines, which have the agent's key prefix.

For developers:

- To require a scope on a new route, declare `key: Annotated[ApiKey, require_scope(Scope.READ)]`, importing from `ocrd_v2.api` and `ocrd_v2.api_keys`.
- To document the route's 401, 403 and 429 responses, add `ocrd_v2.api.errors.AUTH_RESPONSES`.
- After pulling changes, run `pip install -e ".[dev]"` if the dependencies changed, and `ocrd-v2 db upgrade --env-file .env` if there are new migrations. Until your development database is upgraded, `ocrd-v2 serve` stops with an error naming that command. This includes a database created before migrations existed; its data is kept.
- To change the database schema, edit the table declarations and add a migration in the same change. Point `OCRD_DATABASE_URL` at a development database, run `ocrd-v2 db upgrade`, then `alembic revision --autogenerate --rev-id <number> -m "<What it adds>"`, where `<number>` is the next free one in `src/ocrd_v2/migrations/versions/`, with four digits. Review the file it writes there and add it to the code map in [ARCHITECTURE.md](ARCHITECTURE.md). Never edit a migration that has been released.
- To run the API and migration tests against PostgreSQL, set `OCRD_TEST_DATABASE_URL` to an empty test database. The tests drop the service tables and the migration history after each test.
- To run the job and limit tests against Redis or Valkey instead of an in-memory imitation, set `OCRD_TEST_REDIS_URL` to an empty test database. It is flushed after each test.
- The S3 tests need a real server. They start [RustFS](https://github.com/rustfs/rustfs) if the `rustfs` command is installed, or use the server at `OCRD_TEST_S3_ENDPOINT_URL` ([development environment](eval/agents/dev-environment.md#tests) has the command); otherwise they are skipped. Each test creates a bucket and deletes it.

## Run the primary OCR engine

The `paddleocr-vl` adapter uses PaddleOCR-VL-1.8 on a warm vLLM 0.19.0 server.
PP-DocLayoutV4 produces the block layout and reading order. PP-OCRv6 detects
overlay lines, and the Arabic recognizer shares those line crops with the Latin
recognizer. See [ADR 0002](docs/adr/0002-phase-0-engine-overlay-choice.md) for
model choices and the known two-column reading-order limitation.

On Linux with Python 3.12 and an NVIDIA GPU, install the client and server in
separate environments. If you already have the Phase 0 environments and models,
you only need to install `.[paddle,dev]` into `~/ocrd-paddle-venv`.

```bash
python3.12 -m venv ~/ocrd-paddle-venv
P=~/ocrd-paddle-venv/bin
"$P/pip" install -e ".[paddle,dev]" "paddlepaddle==3.3.1"

python3.12 -m venv ~/ocrd-vllm19-venv
~/ocrd-vllm19-venv/bin/pip install "vllm==0.19.0"

"$P/hf" download PaddlePaddle/PaddleOCR-VL-1.8 \
  --revision 7ce6ff8e4aac449e61f6086641912161b09216ae \
  --local-dir "$HOME/models/PaddleOCR-VL-1.8"
while read -r model revision; do
  "$P/hf" download "PaddlePaddle/$model" --revision "$revision" \
    --local-dir "$HOME/.paddlex/official_models/$model" || break
done <<'MODELS'
PP-DocLayoutV4 d77d29861881a39d6ca2585a586c34d8e0caffb1
PP-OCRv6_medium_det 8e0f56fb2ef86b461d99cfc7ac5c137738985f61
PP-OCRv6_medium_rec e5a92bcbc5cc1b494628e458d267778f0704fd7c
arabic_PP-OCRv5_mobile_rec 33d91636a65dca87f5562cc48860332ae367ee1b
MODELS
```

Run `bash eval/scripts/serve_paddleocr_vl.sh` from the repo in its own terminal.
The launcher checks the installed vLLM version and the model weight SHA-256 before
starting, and advertises the checked revision and inference budget through its
served model ID. Use this launcher for the endpoint the adapter connects to.
Its 8 GB defaults reserve 55% of VRAM for vLLM and allow 8 concurrent sequences.
For the 32 GB target, launch with `GPU_MEM_UTIL=0.85 MAX_NUM_SEQS=32` and set
`OCRD_VL_REC_MAX_CONCURRENCY=32` on the client. `MAX_MODEL_LEN` and
`MAX_NUM_BATCHED_TOKENS` each default to 16384 and are tunable on the server.

```bash
P=~/ocrd-paddle-venv/bin
export PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK=True
"$P/ocrd-v2" parse scan.png --engine paddleocr-vl --out-dir out
"$P/python" -m pytest tests_gpu
```

For library calls, pass `engine=PaddleOCREngine.from_env()` (from `ocrd_v2`) to
`parse_image` or `parse_image_with_pages`. Reuse that instance across calls to keep
the local predictors warm. The adapter checks the server version/model and local
weight hashes at initialization. `OCRD_VLLM_URL` defaults to
`http://127.0.0.1:8118/v1`; set `OCRD_VLLM_API_KEY`, or
`OCRD_VLLM_API_KEY_FILE` to the path of a file with it, if the server requires a key.
`OCRD_PADDLE_MODELS_DIR` overrides the local Paddle model root. The optional GPU
suite uses the running server and the printed fixtures in `eval/corpus/pages`.

Layout and overlay default to CPU with oneDNN disabled to match Phase 0.
To run them on the GPU, install `paddlepaddle-gpu==3.3.1` for CUDA 12.9 in place
of `paddlepaddle` (`deploy/requirements/update.sh` has the address of the wheel), and
set `OCRD_LAYOUT_DEVICE` and `OCRD_OVERLAY_DEVICE` to `gpu:0`, each by itself if you
like. That is much faster, with the same quality on the
[golden corpus](eval/results/layout-device/rtx-5090.md), but every worker needs several GB
of GPU memory beside vLLM. The Compose deployment has an image for it:
[its guide](docs/deployment.md#the-gpu) says how much memory, and for which cards.
`OCRD_PADDLE_CPU_THREADS` sets the thread count for CPU predictors (default 4).

## Release checks

CI tests the code with the fixture engine. It cannot check the OCR itself, so do that before each release, on a machine with a GPU, with the images that will be released and a deployment that holds no documents:

1. `deploy/smoke.sh` parses a Word document and a scan, and checks the isolation of the containers ([guide](docs/deployment.md#check-it-the-smoke-test)).
2. `ocrd-eval release` reads the golden corpus with the deployed engine. A loss of quality against the [baseline](eval/release-baseline.json) blocks the release ([guide](eval/README.md#release-evaluation)).
3. `ocrd-eval check-pdfs` checks the PDFs that the deployment makes of the corpus, with veraPDF for PDF/A-2b.
4. `python -m pytest tests_gpu` tests the adapter against the running vLLM server ([how to set it up](#run-the-primary-ocr-engine)).
5. [`tools/load/load_test.py`](tools/load/load_test.py) checks scaling, limits, order, reuse and deletion under load, and with `soak` whether the memory of a container grows. **It changes the deployment and its database.**

[`eval/results/release/`](eval/results/release/) has the results so far. The choice of the engine and of the overlay is in [ADR 0002](docs/adr/0002-phase-0-engine-overlay-choice.md).
