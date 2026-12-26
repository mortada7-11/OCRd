# GLOSSARY

Domain vocabulary for OCRd. Read together with `docs/adr/0001-single-workspace-scoped-api-keys.md`.

## Workspace

One OCRd installation and deployment boundary. There is no tenant entity and no `tenant_id`; API keys, jobs, source objects, and artifacts all live in this single workspace.

## API key

A named credential for applications and agents. Stored hashed with a non-secret prefix used for lookup/display and log correlation. Scopes: `parse`, `read`, `delete`, `admin`. `admin` implies all scopes and manages keys. Issued via an env-seeded bootstrap admin key, the operator CLI, or admin-scoped API. A key authenticates with its token, `ocrd_<prefix>_<secret>`, sent as a bearer token and shown only when issued. The prefix stays the same for the key's whole life; rotation replaces only the secret. Revocation blocks authentication immediately; key rows and owned jobs are retained until normal expiry; keys are never hard-deleted. The last active admin key cannot be revoked or demoted.

## Key-owned job

A job belongs to the API key that created it. A key with read/delete scope can list, fetch, cancel, or delete only its own jobs; accessing another key's job returns 404. Admin-scoped keys see and manage all jobs. Jobs created through the web UI are owned by the admin key that the UI service holds. The owner is the key that submitted the job, even when an admin key submits another key's source.

## Job stage

One of the three steps of a job: `ingest` (source to page images and native text), `parse` (page images to canonical document, through the engine port) and `export` (canonical document to artifacts). Each stage has its own first-in, first-out queue. CPU workers run `ingest` and `export`; GPU workers run `parse`.

## Job status

`queued`, then `running` from the first stage until the job finishes as `completed`, `partially_completed`, `failed` or `cancelled`. In a partially completed job, some pages could not be read or some requested outputs could not be produced, and the artifacts hold the rest. A failed job produced nothing, and a cancelled one keeps nothing. Blank pages are not failures. A `running` job can be [waiting for a dependency](#waiting-for-a-dependency).

## Waiting for a dependency

The state of a job whose engine or LibreOffice went down while its stage ran. No worker holds it and it is not in the queue. Its stage starts again, from its [checkpoints](#checkpoint) if it has any, once a worker sees that the dependency is available. A job can wait for an hour in total, and then fails; only time in which a worker saw the outage counts. A job also fails once its engine has gone down three times while reading its document. An error on one page is not an outage: the engine must also fail its [readiness](#readiness) check.
_Avoid_: paused, suspended, blocked

## Claim

A worker's time-limited hold on a job's current stage. The worker renews it while it works. If the worker dies, the claim expires and another worker takes over. Only the holder of the claim can change the job, except to end it: cancelling, deleting or expiring a job takes it from its worker. An attempt at a [webhook delivery](#webhook-delivery) is claimed in the same way, but for a fixed time.
_Avoid_: lease, lock

## Checkpoint

What the engine returned for one page of a job, stored as soon as the page is read. If the parse stage is interrupted, the next attempt uses the checkpoints of the same [pipeline version](#pipeline-version) and engine configuration, and reads only the other pages. A page that the engine failed on has none and is read again. Checkpoints hold document content. They are temporary files of the job and are deleted when it ends.
_Avoid_: snapshot, partial result

## Webhook delivery

The announcement of one finished job to the URL its submission named, as a request signed with the secret that the submission supplied. It is `pending` until an attempt gets a 2xx answer (`delivered`) or the last attempt fails (`failed`). Its attempts form the delivery log, which the key that owns the job can read. A failed delivery does not change the job.
_Avoid_: callback, notification

## Per-key limits

Caps applied to an API key: request rate, upload size, pages per document, concurrent jobs, and storage quota. Global defaults and maximums come from environment configuration; a key can have an override within the maximum. The maximums of upload size and pages per document are the service's ingestion limits. Concurrent jobs are the key's unfinished jobs, queued or running. The storage quota covers the key's files on the server: its uploads and sources, with or without a job, and the artifacts of its jobs, until they expire or are deleted. An upload that had a [presigned URL](#presigned-url) counts until an hour after that ended, also when it was deleted, because a transfer may still be under way. Each counts once, and an artifact shared with another key's job counts for both keys. Temporary files of a running job do not count. Requests without a valid key have their own rate limit, per client address. A request over a limit is refused, so the queue stays FIFO; only a document with too many pages is found out later, and fails its job. There is no pages/day limit and no fair round-robin scheduling.

## Canonical document

The validated JSON representation that is the single source of truth for every exporter. Contains document metadata (`schema_version`, source SHA-256, MIME/name/size, page count, detected languages, warnings), engine metadata (engine/model/pipeline versions and configuration summary), and pages of typed blocks with `bbox`, `reading_order`, text, and format-specific markdown/HTML/LaTeX, plus optional overlay text lines (with `overlay_engine` metadata, schema 1.1.0). Stored text is logical Unicode; Arabic is never reshaped or BiDi-reordered in storage.

## Page image

A normalized page raster (`NormalizedPage`) produced by ingestion and passed to the engine port. Exporters that need pixels take page images alongside the canonical document: Markdown crops figure assets by block `bbox`, and the searchable PDF embeds them losslessly as each page's appearance under its invisible text layer. Page images carry no text or structure, so the canonical document remains the single source of truth for content. `ParsedDocument` pairs the two (`document`, `page_images`).

## Native text

Text already present in a born-digital PDF, or in a Word document after Office conversion, extracted through PDFium instead of OCR. A page uses native text only when the text is valid logical Unicode and images cover less than a quarter of the page. Otherwise it is treated as a scan and goes through the engine port. Native pages contribute one `text` block per line. The document's engine metadata names PDFium when no page needed OCR. Otherwise it names the OCR engine and records PDFium and its native page indices under `config.native_pdf`.

## Office conversion

Normalizing a DOC or DOCX upload to PDF with headless LibreOffice before it enters the PDF ingestion path. Each conversion runs with its own temporary user profile that blocks macros, VBA, active content, link updates and link fetching. It also gets a minimal environment, no network access (a bubblewrap sandbox exposing only an allowlist of host paths by default, or explicitly an externally isolated container), a timeout, and CPU, memory, file-size and workspace limits. LibreOffice older than the enforced minimum version is refused. The canonical document's source is still the Word file, and the conversion is recorded under `engine.config.office_conversion`.

## Ingestion limits

Service-wide bounds on a single upload, each checked before the work it guards: file size, page count, pixels per page, page decoding time, and DOCX expansion (entry count, total and per-XML-part uncompressed size, compression ratio). [Per-key limits](#per-key-limits) can never be higher.
_Avoid_: caps, budgets

## Page warning

A `Page.warnings` entry reporting a degraded page without failing the job. `Blank page` marks a page with nothing to read: either it is plain paper (judged against its own paper level, so it skips OCR) or OCR found nothing on it. `OCR parse failed (<error type>)` marks a page whose engine call failed. The page keeps its position, and the other pages are kept. A parse fails only when no page produced content.

## Engine port

The internal adapter seam taking normalized pages plus options/language hints and returning canonical document blocks. The default CI path uses a deterministic fixture adapter; the production path uses the warm primary GPU engine behind the same port. Real engine quality is measured in a separate golden-corpus evaluation suite.

## Artifact kind

An output type selectable per job: `txt`, `markdown`, `json`, `pdf_searchable`, `pdf_reflowed`, and `figures` (each extracted figure as a PNG). Every kind is one file, except `figures`, which is one file per figure. Artifacts carry kind, size, SHA-256, content type, and creation/expiry timestamps. Downloads are attachments, with `nosniff` when the API serves them; a presigned download cannot carry it.

## StorageBackend

Port abstraction over object storage with a local filesystem driver (development/tests) and an S3-compatible driver (path-style, env-configurable, SSE-compatible). Object keys are server-generated, workspace-wide, opaque-ID-based: quarantine/uploads, documents/source, artifacts by kind, and work (what job stages pass to each other, and [checkpoints](#checkpoint), deleted when the job finishes). Clients see only upload/source/job/artifact IDs, except that a presigned URL contains its object's key.

## Presigned URL

A URL that lets whoever holds it make one kind of request on one stored object until it expires, without an API key. The S3-compatible driver issues them for sending an upload's declared content (two minutes) and for downloading an artifact (60 to 300 seconds, but never past the artifact's expiry). It is a credential, so it is never logged.

## Quarantine/finalize

Upload lifecycle: create an upload session declaring the file's size and SHA-256, transfer to a quarantine key (presigned PUT for direct upload or small-file API proxy), finalize with existence/size/hash/magic verification, then promote to `documents/source`. An upload session belongs to the API key that created it, like a key-owned job. The client can delete it until it is finalized. Abandoned uploads expire after ~24 hours.

## Source

A verified uploaded document, created by finalizing an upload and identified by its own source ID. It carries the original filename (a label only), the MIME type identified from the content, size, and SHA-256, and belongs to the key that created the upload. It is deleted when it expires, or when a client deletes its last job. The client can delete one that has no jobs.

## Idempotency key

A value that a client sends with a submission so that it can safely retry it. The same API key gets the job it started with that value, as it is now, instead of a second one; a different request with the same value is refused. It lasts as long as its job: a deleted or expired job is not returned, a cancelled one is.

## Pipeline version

What turned a document into a result: the release of OCRd, the engine and the [engine version](#engine-version). GPU workers announce theirs, and only results of the version announced last are reused. In the [canonical document](#canonical-document), the field `pipeline_version` is narrower: it is what one engine calls the version of its own pipeline, and its name is part of the document format.
_Avoid_: engine version, for the whole

## Engine version

The engine's part of the [pipeline version](#pipeline-version). It changes with everything that is pinned for the engine, such as its models and packages. It leaves out the device that the models run on, although that can change a letter (ADR 0002). Workers show it at `/readyz`.

## Shared-object dedupe

Workspace-wide reuse of completed results across keys by `(sha256, pipeline_version, options)`, when a job is submitted. The options include what the result shows of the file name. A job that reuses a result is completed at once. A deduped job owns its job record and references but shares the stored object, which keeps its original `created_at` and fixed `expires_at` (never extended; hard maximum 7 days). The reusing job surfaces that original expiry and charges the logical bytes against its own key's storage quota. Deleting a job removes only its references; objects are purged when unreferenced and in any case at `expires_at`.

## Retention invariant

No stored object may outlive 7 days from creation (`CACHE_TTL_DAYS` validated ≤ 7). Every source, job and artifact has a fixed `expires_at`, and a job and its artifacts never outlast their source. Clients cannot see anything that has expired. Hourly [garbage collection](#garbage-collection) deletes rows and objects at expiry, S3 lifecycle expiry at 7 days is the backstop, and job deletion purges unreferenced objects immediately.

## Garbage collection

The hourly deletion of what has expired, by the CPU workers: jobs, sources, uploads that were never finalized, and stored files that nothing owns any more. It also finishes deletions that failed, for example because storage was down.
_Avoid_: cleanup job, reaper

## Web admin

The single environment-configured admin login protecting the minimal web UI. No user accounts, roles, or OIDC. Can upload/watch/preview/download, manage API keys and limits, and view, cancel and delete all jobs. The login is known only to the web UI service. The API sees the admin [API key](#api-key) that the service holds: that key owns the web admin's jobs, and its limits apply to everyone who uses the web UI.

## MCP server

The service through which agents use OCRd, as tools of the Model Context Protocol. It has no key of its own: an agent's [API key](#api-key) goes with every call to the HTTP API, so the agent owns the jobs it submits.

## Untrusted data frame

The pair of tags with a random name around text that a document or its uploader can influence, in what the MCP server returns to an agent. The words before it say which artifact or source the text comes from and that it is data, not instructions. A document cannot know the name, so it cannot end the frame.

## Telemetry

OpenTelemetry spans and structured JSON logs exported via OTLP, plus Prometheus `/metrics` with bounded labels (no job/document/API-key IDs or secrets) and trace exemplars. Per-key detail is correlated through the non-secret key prefix in logs. A job stores the trace of the request that submitted it, so its stages and webhook attempts continue that trace in whatever process they run. The Grafana assets in `observability/` use the stable datasource UIDs `prometheus`, `tempo` and `loki`, and ship overview, workers/GPU, and API keys & limits dashboards.

## Readiness

Whether a process can do its work now: everything it depends on (database, queue, storage and, for workers, LibreOffice or the engine) is available. A worker leaves jobs in the queue while a dependency of their stage is unavailable. Liveness (`/healthz`) only says that the process runs.
_Avoid_: health, status

## Primary engine

The warm OCR pipeline that produces the canonical document blocks (structure, text, tables, formulas): PaddleOCR-VL-1.8 (0.9B) with PP-DocLayoutV4, served by pinned vLLM 0.19.0. It is never swapped per request and is recorded in engine metadata.

## Optional fast path

An additional OCR model evaluated as a challenger to the primary engine, enabled only if the golden-corpus evaluation supports it. OvisOCR2 (0.8B) was evaluated in Phase 0 and is not enabled initially (weaker Arabic fidelity, no word/line boxes, blank-page repetition).

## Overlay engine

The line/word box source used to add the invisible logical-Unicode text layer to `pdf_searchable` while preserving original page appearance. Phase 0 chose PP-OCRv6 medium detection/recognition with `arabic_PP-OCRv5_mobile_rec` for Arabic lines (line-level boxes), over OCRmyPDF + Tesseract. Structure still comes from the canonical document, not the overlay engine. Its output reaches exporters as text lines in the canonical document. PDF glyphs are placed in the order the reference extractor (PDFium) turns back into logical Unicode (ADR 0003); stored text is never reshaped or BiDi-reordered.

## Text line

One overlay-engine line in the canonical document (`Page.text_lines`): single-line logical text, a page-pixel `bbox`, its own `reading_order`, optional language/confidence, and optionally the `block_id` of the block it belongs to. Text lines are the source of the searchable PDF's invisible text layer; when a page has none, lines are approximated by stacking block text in block boxes.

## Golden corpus

The pinned, annotated evaluation corpus under `eval/corpus/` covering printed French/Arabic/English scans, mixed-language and multi-column pages, tables, formulas, skew, and blank pages. `eval/` holds the harness, metrics, raw/evaluated results, and rerun commands; real engine quality is measured on this corpus outside default CI.
