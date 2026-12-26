# Architecture

This page maps OCRd: the ways into it, how a document and an API request flow through it, and where each part of the code lives. Terms follow [GLOSSARY.md](GLOSSARY.md). Decisions and their reasons live in [docs/adr/](docs/adr/). Settings and usage live in the [README](README.md).

`tests/test_architecture.py` fails when a module under `src/ocrd_v2/` has no row in the code map, or when this page names a Python file that does not exist.

## App map

| Way in | Entry point | What it offers |
|---|---|---|
| `ocrd-v2` CLI | `src/ocrd_v2/cli.py` (`main`); also `python -m ocrd_v2` through `src/ocrd_v2/__main__.py` | `parse` turns a file into the chosen artifact kinds. `serve` runs the HTTP API. `worker` runs parsing jobs. `db upgrade` creates or upgrades the database schema. `storage create-bucket` creates the S3 bucket, and `storage lifecycle` checks or adds its lifecycle rules. `keys token` and `keys create-admin` are operator commands for API keys. `web` runs the web UI, and `mcp` the MCP server. |
| Python library | `src/ocrd_v2/__init__.py` | The parse functions and what they use: the canonical document, the engine port, exporters, ingestion limits, Office conversion and errors. `__all__` in that file is the list. |
| HTTP API | `src/ocrd_v2/api/app.py` (`create_app`), started by `ocrd-v2 serve` | Routes under `/v1`, authenticated by API key. The OpenAPI document at `/openapi.json` lists every route and the scope it requires, and `/docs` shows it. The routes manage API keys, take and delete uploads, run, cancel and delete parsing jobs, and list webhook deliveries. Health, readiness and metrics are outside `/v1` and need no key. |
| Worker | `src/ocrd_v2/worker.py` (`Worker`), started by `ocrd-v2 worker` | Runs the stages of queued jobs. With the CPU role the command also delivers webhooks ([webhook flow](#webhook-flow)) and deletes what has expired ([removal flow](#removal-flow)). It serves only its health, readiness and metrics. |
| Web UI | `src/ocrd_v2/web/app.py` (`create_app`), started by `ocrd-v2 web` | Pages behind the [admin login](GLOSSARY.md#web-admin): upload, jobs, previews, downloads, cancelling and deleting, and API keys. It is a separate service that calls the HTTP API ([web UI flow](#web-ui-flow)). |
| MCP server | `src/ocrd_v2/mcp_server/app.py` (`create_app`), started by `ocrd-v2 mcp` | Tools for agents: submit, follow, read, download and delete. It is a separate service that calls the HTTP API with the agent's own key ([MCP flow](#mcp-flow)). |

The tickets that comments and reports name by number are not part of this repository.

The core install covers the library and `ocrd-v2 parse`. The [README's install section](README.md#local-parsing-pdf-tiff-jpeg-png-doc-docx) says which extra the other ways in need.

## Document flow

`parse_bytes_with_pages` in `src/ocrd_v2/pipeline.py` runs steps 1 to 5: `ingest_document` does steps 1 and 2 and finds each page's native text, and `recognize_document` does the rest. `parse_image_with_pages` checks a file's size, reads the file and calls it. Workers call the two halves separately ([job flow](#job-flow)).

1. **Check and identify.** `check_file_size` (`src/ocrd_v2/limits.py`) applies the file-size limit. `sniff_document_mime` (`src/ocrd_v2/ingest.py`) identifies the content by magic bytes. It first calls `inspect_office_container` (`src/ocrd_v2/office_containers.py`), which recognizes DOC and DOCX and applies the DOCX expansion limits.
2. **Normalize to page images.**
   - Images: `normalize_image` (`src/ocrd_v2/ingest.py`).
   - PDF: `normalize_pdf` (`src/ocrd_v2/pdf_ingest.py`) renders each page and extracts native text.
   - DOC and DOCX: `OfficeConverter.convert` (`src/ocrd_v2/office_ingest.py`) performs the Office conversion to PDF, which then takes the PDF path.
3. **Read each page.** A page with usable [native text](GLOSSARY.md#native-text) uses it. A blank page skips OCR. Every other page goes to the engine port: `EnginePort.parse` (`src/ocrd_v2/engine_port.py`) takes an `EngineRequest` and returns an `EngineResult` of canonical blocks and text lines. [Page warning](GLOSSARY.md#page-warning) defines how blank and failed pages are reported.
4. **Check engine results.** The pipeline checks each `EngineResult` against the engine port contract. A violation on one page becomes a page warning. It reaches the caller as `EngineContractError` only when no page produced content, or when the engine metadata changes between pages.
5. **Assemble.** The pipeline builds and validates the canonical document (`src/ocrd_v2/canonical.py`). It returns a `ParsedDocument`: the document plus its page images.
6. **Export.** Each exporter takes the canonical document, plus page images where it needs pixels:
   - TXT and JSON: `src/ocrd_v2/exporters.py`.
   - Markdown: `src/ocrd_v2/markdown_exporter.py`.
   - Searchable PDF: `src/ocrd_v2/searchable_pdf.py`.
   - Reflowed PDF: `src/ocrd_v2/reflowed_pdf.py`.

Engine adapters:

- `FixtureEngine` (`src/ocrd_v2/engine_port.py`) is deterministic. It is the default when a caller passes no engine, in the library and in the CLI, so such a parse returns fixture content, not OCR. It is also the engine of the default test suite.
- `PaddleOCREngine` (`src/ocrd_v2/paddle_engine.py`) runs the primary engine and the overlay engine ([ADR 0002](docs/adr/0002-phase-0-engine-overlay-choice.md)). PP-DocLayoutV4 and the overlay engine run in the client process. PaddleOCR-VL runs on a warm vLLM server.

## API request flow

`RequestTelemetry` (`src/ocrd_v2/telemetry/request_telemetry.py`) wraps all of this: it gives the request an ID and a span, and records how it was answered ([telemetry](#telemetry)).

1. **Authenticate.** The `IdentifyCaller` middleware (`src/ocrd_v2/api/auth.py`) runs before routing. It passes the token to `ApiKeyStore.authenticate` (`src/ocrd_v2/api_keys.py`), which applies the [API key](GLOSSARY.md#api-key) rules. `RateLimiter` (`src/ocrd_v2/rate_limiter.py`) then counts the request against the key's rate or, without a valid key, against the client address's. Health probes and scrapes skip both.
2. **Authorize.** A route declares its scope with `require_scope(Scope.X)`. `authenticated_key` refuses a request without a valid key, and checks the key against that scope.
3. **Handle.** The route calls the module that owns the rules and tables: `src/ocrd_v2/api/admin_keys.py` calls `ApiKeyStore`, `src/ocrd_v2/api/uploads.py` calls `UploadService` (`src/ocrd_v2/uploads.py`), `src/ocrd_v2/api/jobs.py` calls `JobService` (`src/ocrd_v2/jobs.py`) and `Retention` (`src/ocrd_v2/retention.py`), `src/ocrd_v2/api/sources.py` calls `Retention`, and `src/ocrd_v2/api/webhooks.py` calls `WebhookLog` (`src/ocrd_v2/webhooks.py`). `src/ocrd_v2/database.py` supplies the database engine and the shared table metadata.
4. **Report errors.** `ApiKeyStore`, `UploadService`, `JobService`, `Retention` and `authenticated_key` raise errors from `src/ocrd_v2/errors.py`. `install_error_handlers` (`src/ocrd_v2/api/errors.py`) turns the errors it knows into HTTP statuses and the error envelope. Any other error becomes a 500, which `RequestTelemetry` answers with the request's ID. `IdentifyCaller` answers a request over its rate itself, before those handlers apply.

At startup, `create_app` opens the database, which must be at the latest schema revision, and storage. It then seeds the bootstrap admin key if one is configured ([README](README.md#http-api-and-api-keys)).

### Upload flow

An upload follows the [quarantine/finalize](GLOSSARY.md#quarantinefinalize) lifecycle:

1. **Create.** `UploadService.create` checks the declared size against the service's and the key's file-size limits and the key's storage quota, and stores the session with its declared SHA-256. It locks the key's row first, so simultaneous uploads cannot pass the quota together. Before that, `delete_expired_uploads` makes room by deleting the key's uploads that were not finalized within 24 hours.
2. **Transfer.** The content route buffers the request body, spilling to a temporary file, and stops once it is longer than declared. `UploadService.store_content` checks that the upload is still open and puts it in quarantine through the `StorageBackend` port (`src/ocrd_v2/storage.py`). With S3 storage, a client can instead ask for a [presigned URL](GLOSSARY.md#presigned-url) (`UploadService.presign_content`) and send the content to quarantine itself.
3. **Finalize.** `UploadService.finalize` checks the stored size and SHA-256 and identifies the content with `sniff_document_mime`. It does not decode pages; that happens when the document is parsed. It writes the bytes it checked to the source key, records the [source](GLOSSARY.md#source), and deletes the quarantined object.

Until then, `UploadService.delete` can delete the upload. It expires first, then its objects are deleted, then its row. `store_content` and `finalize` look at the row again after they have stored something, and delete that if the upload is gone, so nothing stays that the quota does not count. Only a transfer with a presigned URL can still store content: the URL works for two minutes, and the transfer may take an hour (`TRANSFER_TIME`). The row therefore records until when that can happen (`presigned_until`), and is deleted, with whatever arrived, only after that.

### Job flow

A [job](GLOSSARY.md#key-owned-job) goes through three [stages](GLOSSARY.md#job-stage). Each stage reads its input from storage and stores its result there, so any worker of the right role can run it:

1. **Submit.** `JobService.submit` checks that the key may use the source and is within its concurrent-job limit and storage quota, records the job with the key's page limit in the `jobs` table, and queues it for ingest. It makes room and locks the key's row first, as an upload does, so simultaneous submissions cannot pass a limit together. A retry with the same [idempotency key](GLOSSARY.md#idempotency-key) gets the original job, and a job whose [result can be reused](#result-reuse) is completed at once.
2. **Ingest** (CPU worker). `ingest_document` turns the source into page images and native text. `src/ocrd_v2/page_bundle.py` packs them into one object.
3. **Parse** (GPU worker). `recognize_document` runs the engine port on the pages that need OCR and reports progress after each page. The engine's result for each page is stored first, as a [checkpoint](GLOSSARY.md#checkpoint), and an attempt that follows an interrupted one [goes on from there](#resuming-a-parse). The canonical document is stored at the end.
4. **Export** (CPU worker). `export_artifact` (`src/ocrd_v2/artifacts.py`) produces each requested output. The artifacts of an output are recorded just before their files are stored, so that every file can be found and deleted, and the output is marked as exported right after, so a crash costs only the one being exported. Clients see the artifacts once `JobClaims.finish_export` has set the final status. The objects passed between stages and the checkpoints are then deleted (`delete_work` in `src/ocrd_v2/job_claims.py`).

The database is the record of every job. The Redis lists in `src/ocrd_v2/job_queue.py` only tell workers where to look, and may lose or repeat an entry. `JobClaims` (`src/ocrd_v2/job_claims.py`) makes that safe: a worker must [claim](GLOSSARY.md#claim) a stage before running it, and `JobClaims.recover`, which every worker calls regularly, queues jobs that were lost.

Expected errors (`OcrdError`) fail the job, or only the page or output they concern, with their own code. The messages of errors that are the operator's concern, such as an unavailable engine, are logged and replaced.

An engine or LibreOffice that goes down is not such an error. `Worker` asks `Readiness` whether an engine error was an outage or concerns only its page. In an outage `JobClaims.wait_for` lets the job [wait](GLOSSARY.md#waiting-for-a-dependency), as if the attempt had not been made. After `MAX_ENGINE_LOSSES` outages of the engine during one job, the worker fails it instead.

Every worker regularly checks its dependencies and tells the waiting jobs what it sees, from a thread of its own (`DependencyWatch` in `src/ocrd_v2/dependency_watch.py`), because a stage can take hours. `JobClaims.resume` queues the jobs whose dependency is available, or optional for this worker. `JobClaims.note_outage` adds to the waiting time of those whose dependency is down, so time in which no worker looked does not count. Between two jobs, `JobClaims.claim_overdue` gives a worker the jobs to fail because they have waited for `MAX_WAIT_SECONDS`.

Any other error, and an object missing from storage, makes the worker try the stage again after a wait (`MAX_ATTEMPTS` in `src/ocrd_v2/job_claims.py`, `RETRY_SECONDS` in `src/ocrd_v2/worker.py`). On the last attempt it gives up only the page the engine failed on or the output being exported, where it can, with `internal_error`. An unexpected error inside an exporter costs that output at once, because the same document would fail again.

### Resuming a parse

`JobCheckpoints` (`src/ocrd_v2/checkpoints.py`) stores and finds the checkpoints of a job ([ADR 0009](docs/adr/0009-page-checkpoints.md)). `recognize_document` asks it for each page before it asks the engine, and handles both results in the same way, so the canonical document does not depend on interruptions. Only checkpoints of the worker's own [pipeline version](GLOSSARY.md#pipeline-version) count. If the next page shows that the engine is configured differently now, `recognize_document` starts again without those of the other configuration. `JobClaims.report_progress` never lets the number of pages done go back.

### Result reuse

`JobService.submit` looks for a completed job with the same `reuse_key` (the document and the options) and the current [pipeline version](GLOSSARY.md#pipeline-version), whichever key owns it ([ADR 0007](docs/adr/0007-reusing-results.md)). The new job gets artifacts of its own, whose `object_id` names the files of the original. The worker that parses says which pipeline version is current (`JobClaims.announce_pipeline`) and records it on every job it parses. A job whose stages were run by different releases, as can happen during an update, has none, and its result is never reused.

A file is deleted once no artifact that has not expired names it. `objects_in_use` in `src/ocrd_v2/result_reuse.py` decides that for `Retention` and `Worker`. It is safe because `submit` locks the job it reuses, and because whoever deletes a file first lets its own artifact expire in the database.

### Removal flow

`Retention` (`src/ocrd_v2/retention.py`) ends jobs early and deletes what has expired ([ADR 0005](docs/adr/0005-retention-and-deletion.md)). Every source, job and artifact gets its `expires_at` when it is created, and `JobService` and `UploadService` treat anything past it as not found.

- **Cancel.** `Retention.cancel` finishes the job as `cancelled`, records its webhook delivery, and lets its artifacts expire. The worker's next `JobClaims` call then raises `ClaimLostError`, which happens after every page while parsing.
- **Delete.** `Retention.delete` works in three steps: the job and its artifacts expire, and the job loses its claim and its signing secret; its files are deleted, except those that [another job shares](#result-reuse); its rows are deleted. Its source goes the same way unless another live job uses it. If a file cannot be deleted, the rows stay for garbage collection. `Retention.delete_source` does the same for a source that has no live job, and refuses any other. If a presigned URL still works for the source's upload, that becomes a deleted upload, which counts until the URL ends.
- **Collect.** `GarbageCollector` runs in a thread that `ocrd-v2 worker --role cpu` starts. Every hour, `Retention.collect_garbage` puts what has expired through the same steps, except that a job that expires does not take its source with it. It deletes abandoned uploads, and what the stages of ended jobs passed on, unless the worker that ended the job has recorded that it did (`forget_work` in `src/ocrd_v2/job_claims.py`). It also sweeps storage for files that are too old to belong to anything. Several workers can do this at once.

A worker that loses its claim to a cancellation or deletion deletes whatever it stored too late, except files that another job has come to share. One that loses it otherwise deletes what the stages passed on only if the job has ended (`JobClaims.has_ended`). While the job goes on, another stage may need any of that, also when no other worker is involved: the database can commit the end of a stage and its answer be lost. Whoever ends the job then deletes everything.

Deletions are counted where they are committed, so those on request count as well as those of the garbage collection. A collection without a failure sets `ocrd_gc_last_success_timestamp_seconds`; only processes that collect report it.

### Webhook flow

A job can be submitted with a URL and a signing secret. The end of the job is then announced there as a [webhook delivery](GLOSSARY.md#webhook-delivery):

1. **Record.** Whoever finishes a job calls `record_webhook_delivery` (`src/ocrd_v2/webhooks.py`) in the same transaction, whatever the final status, so no announcement is lost: `JobClaims` for a worker, `Retention.cancel`, and `JobService.submit` when a job [reuses a result](#result-reuse).
2. **Claim.** `WebhookDeliverer` (`src/ocrd_v2/webhook_delivery.py`) runs in background threads that `ocrd-v2 worker --role cpu` starts next to its `Worker`. It asks the database for due deliveries every few seconds; the queue is not involved. `WebhookOutbox.claim_due` logs the attempt before it is made, and prefers keys with few attempts running, so that one receiver that hangs does not hold up the others. If the worker dies, the next attempt is due once the claim ends.
3. **Send.** `WebhookSender` checks the address, connects to exactly that address, and makes one signed request.
4. **Settle.** `WebhookOutbox.record` logs the outcome, and schedules the next attempt or ends the delivery and erases the secret.

### Web UI flow

The web UI is a separate service that knows the rest of the system only through the public HTTP API. `RequestTelemetry` wraps its requests too.

1. **Admit.** The `AccessControl` middleware (`src/ocrd_v2/web/access.py`) refuses forms that other sites submit, and sends requests without a session to the login page. `AdminLogin` checks the login, slows down guessing, and keeps the sessions in memory.
2. **Ask the API.** `ApiClient` (`src/ocrd_v2/web/api_client.py`) sends every request with the admin API key that the service holds. Each request carries the trace of the browser's request in a `traceparent` header. `ApiConnection` (`src/ocrd_v2/api_connection.py`), which the MCP server's client is built on too, turns refusals and failures into `ApiError`, which becomes an error page or a message on the form, with the API's request ID. What the web UI refuses by itself, such as a form without a file, is a `UiError` instead.
3. **Render.** Templates escape every value. `render_markdown` (`src/ocrd_v2/web/preview.py`) turns a job's Markdown into the only HTML that is not escaped. `MarkdownPreviews` runs it in a process of its own, because hostile Markdown can keep the parsers busy for minutes. That process gets none of the service's settings, has limits on its time and, on Linux, its memory, and ends by itself if nobody is left to stop it. On Linux it also cannot open files or connections, and the server hides its own memory and environment from it, so a document that takes over a parser cannot read the API key. Only a few run at once. Markdown that cannot be rendered, or that waits too long for its turn, is shown as text.

An upload goes through the API's [upload flow](#upload-flow): the service writes the file to a temporary file, computes its SHA-256, and then declares, transfers and finalizes it and submits the job. If the transfer or finalize fails, it deletes the upload. If only the job is refused, the form keeps the source, so the file is not sent again; choosing another file deletes it. While a job runs, `static/app.js` renews its progress from the UI, which asks the API.

### MCP flow

The MCP server is a separate service, like the web UI, but it holds no key ([ADR 0006](docs/adr/0006-mcp-server.md)). `RequestTelemetry` wraps its requests too.

1. **Admit.** The `RequireKey` middleware (`src/ocrd_v2/mcp_server/access.py`) refuses requests without a token that has the form of an API key. `LimitBodies` (`src/ocrd_v2/mcp_server/request_bodies.py`) limits the memory that all requests hold together, because nobody has checked their keys yet. The MCP SDK then speaks the protocol and checks a call's arguments.
2. **Ask the API.** A tool (`src/ocrd_v2/mcp_server/tools.py`) makes its requests through `ApiClient.called_by` with the token of the call, so the API authenticates, authorizes and counts every one. Refusals become `ApiError`, and then a tool error with the API's code.
3. **Reply.** `src/ocrd_v2/mcp_server/replies.py` writes the answer. Whatever a document or its uploader can influence goes into an [untrusted data frame](GLOSSARY.md#untrusted-data-frame). So does the message of an error, unless its code is on the list of those that contain only the service's own words.

A small file can be submitted inside a call; the server then takes it through the API's [upload flow](#upload-flow), deletes the upload if its content is refused, and names it in the reply if the API fails halfway. Every submission carries an [idempotency key](GLOSSARY.md#idempotency-key), the agent's or a new one. For other files, `create_upload` gives the agent a presigned URL.

### Telemetry

Everything an operator sees is made in `src/ocrd_v2/telemetry/` ([ADR 0004](docs/adr/0004-telemetry-without-content.md)):

- **Requests.** `RequestTelemetry` gives each request to the API, the web UI and the MCP server its ID, span, metrics and log line.
- **Tool calls.** The MCP server answers a failed call with 200, so `MeasuredServer` (`src/ocrd_v2/mcp_server/tool_telemetry.py`) gives each call a span, metrics and a log line of its own. It replaces the spans of the MCP SDK, which can hold content.
- **Traces.** `ApiConnection` sends the span of the web UI or the MCP server to the API as a W3C `traceparent` header. `JobService.submit` stores its span on the job in the same form. `Worker` and `WebhookDeliverer` continue it, so one trace covers a job in every process. The queue holds only job IDs.
- **Calls to storage, the engine and LibreOffice** are measured by the wrappers in `src/ocrd_v2/telemetry/instrumented.py`, which `create_app` and `Worker` put around them, and `src/ocrd_v2/cli.py` around the storage that garbage collection uses. The core library does not know about telemetry.
- **Logs.** Modules log through `logging`. `bound` adds the job, stage and key prefix to every line inside a block, and `JsonFormatter` decides what may be written.
- **Readiness.** `Readiness` checks the dependencies of a process. Those of the API and the workers are in `src/ocrd_v2/telemetry/service_checks.py`. The API and the workers' HTTP listener answer `/readyz` with it, and `Worker` takes jobs only for stages whose dependencies are available. It also decides whether a running job [waits](#job-flow). The web UI only asks whether the API accepts its key, and the MCP server whether the API is ready.

`telemetry` in `src/ocrd_v2/telemetry/setup.py` turns on JSON logs and OTLP export for `serve`, `worker`, `web` and `mcp`. It also logs the error that ends one of them.

`observability/` holds what an operator's own monitoring stack needs: Grafana dashboards and datasources, alerts, and example configurations for Prometheus and the OpenTelemetry Collector. `observability/telemetry.md` documents every name. `tests/test_observability.py` reads the names from the code and fails when the dashboards, the alerts or that page fall behind, so a new metric, log field or span is added there in the same change.

## Code map

### Entry points and shared code

| Module | Responsibility |
|---|---|
| `src/ocrd_v2/cli.py` | The `ocrd-v2` command: argument parsing, output selection and writing, and the service commands. |
| `src/ocrd_v2/__main__.py` | Runs the CLI for `python -m ocrd_v2`. |
| `src/ocrd_v2/__init__.py` | The public library API. |
| `src/ocrd_v2/errors.py` | The `OcrdError` hierarchy: expected failures, each with a stable `code`. `SERVICE_FAULTS` lists those that say nothing about the document. |
| `src/ocrd_v2/limits.py` | `IngestLimits`, and the file-size, page-count, page-pixel and decoding-time checks. Also reads number and boolean settings from the environment. |
| `src/ocrd_v2/secret_settings.py` | Reads a secret from its environment variable, or from the file that `<name>_FILE` names. |
| `src/ocrd_v2/api_connection.py` | How the web UI and the MCP server call the HTTP API: safe URLs, spans, errors, and one answer about its readiness for all who ask. |
| `src/ocrd_v2/api_tokens.py` | The form of an API key's token. |
| `src/ocrd_v2/client_address.py` | Which network a client address belongs to, for the limits per client of the API and the web UI. |

### Ingestion

| Module | Responsibility |
|---|---|
| `src/ocrd_v2/ingest.py` | Magic-byte sniffing, image normalization and blank-page detection. |
| `src/ocrd_v2/pdf_ingest.py` | PDF page rendering and native text extraction with PDFium. |
| `src/ocrd_v2/office_containers.py` | Structural checks that recognize DOC (OLE2) and DOCX (ZIP), including the DOCX expansion limits. |
| `src/ocrd_v2/office_ingest.py` | Office conversion: sandboxed LibreOffice, its profile, its resource limits and the converted-PDF limit. |

### Engine

| Module | Responsibility |
|---|---|
| `src/ocrd_v2/engine_port.py` | The engine port contract (`EnginePort`, `NormalizedPage`, `EngineRequest`, `EngineResult`), what a worker also needs of an engine (`ServiceEngine`), and `FixtureEngine`. |
| `src/ocrd_v2/paddle_engine.py` | The adapter for the primary engine and the overlay engine. |

### Canonical document and pipeline

| Module | Responsibility |
|---|---|
| `src/ocrd_v2/canonical.py` | The canonical document schema (`CanonicalDocument`, `Page`, `Block`, `TextLine`), its validation, and `approximate_text_lines` for pages without text lines. |
| `src/ocrd_v2/pipeline.py` | The parse functions, and the two steps they are made of: ingestion, then recognition (per-page routing, the engine port and assembly). |

### Exporters

| Module | Responsibility |
|---|---|
| `src/ocrd_v2/artifacts.py` | The artifact kinds a job can produce, and the files, names and content types of each. |
| `src/ocrd_v2/exporters.py` | TXT and canonical JSON. |
| `src/ocrd_v2/markdown_exporter.py` | Markdown, with figure assets. |
| `src/ocrd_v2/figures.py` | Figure crops from page images, shared by the Markdown and reflowed PDF exporters. |
| `src/ocrd_v2/sanitize.py` | Sanitization of engine Markdown, HTML and LaTeX, and escaping of plain text. The Markdown exporter and `PaddleOCREngine` use it. |
| `src/ocrd_v2/searchable_pdf.py` | The searchable PDF: page images with an invisible text layer. |
| `src/ocrd_v2/bidi.py` | Glyph order for one visual row of the searchable PDF's text layer ([ADR 0003](docs/adr/0003-searchable-pdf-text-layer.md)), and the base direction of a text in the reflowed PDF and the web UI's previews. |
| `src/ocrd_v2/pdfa.py` | PDF/A-2b checks for the searchable PDF. |
| `src/ocrd_v2/reflowed_pdf.py` | The reflowed PDF, typeset by WeasyPrint. Blocks with Markdown go through the Markdown exporter; HTML-only blocks are cleaned with `nh3`; formulas appear as LaTeX; figures as crops. |

`src/ocrd_v2/assets/` holds the fonts and the ICC profile the PDF exporters embed.

### API service and workers

| Module | Responsibility |
|---|---|
| `src/ocrd_v2/api/__init__.py` | The public API-service interface: `create_app`, `ApiSettings`, `require_scope`. |
| `src/ocrd_v2/api/app.py` | The application factory and its settings. It opens the database, storage and queue, and seeds the bootstrap admin key. |
| `src/ocrd_v2/api/docs.py` | The interactive documentation at `/docs`: Swagger UI, from the pinned files in `src/ocrd_v2/api/static/`. |
| `src/ocrd_v2/api/health.py` | The health, readiness and metrics routes. |
| `src/ocrd_v2/api/auth.py` | Bearer authentication, request rates and scope checks. |
| `src/ocrd_v2/api/admin_keys.py` | The admin routes for API keys, and for the defaults and maximums of their limits. |
| `src/ocrd_v2/api/uploads.py` | The upload routes: create, content transfer, presigned transfer, finalize and delete. |
| `src/ocrd_v2/api/sources.py` | The route that deletes a source without jobs. |
| `src/ocrd_v2/api/jobs.py` | The job routes: submit, status, list, cancel, delete, and artifact list, download and presigned download. |
| `src/ocrd_v2/api/presigned.py` | The response that carries a presigned request, for uploads and artifacts. |
| `src/ocrd_v2/api/webhooks.py` | The route that lists webhook deliveries. |
| `src/ocrd_v2/api/errors.py` | The error envelope, the API's own request error codes, and the mapping from errors to HTTP statuses. |
| `src/ocrd_v2/api_keys.py` | API keys and the `api_keys` table: tokens, scopes, issue, rotation, revocation, the last-admin rule, limit overrides and bootstrap seeding. |
| `src/ocrd_v2/key_limits.py` | [Per-key limits](GLOSSARY.md#per-key-limits): their settings, and which values apply to a key. |
| `src/ocrd_v2/rate_limiter.py` | The request rates of keys, and of client addresses without one, as token buckets in Redis. |
| `src/ocrd_v2/uploads.py` | Upload sessions and sources, with the `uploads` and `sources` tables: ownership, verification, promotion, and deleting uploads that are not finalized. |
| `src/ocrd_v2/job_records.py` | The `jobs` and `artifacts` tables, and the types of their rows, which every module below shares. |
| `src/ocrd_v2/jobs.py` | Jobs and artifacts as clients see them: ownership, submission, idempotency keys, the concurrent-job and storage limits, listing and downloads. |
| `src/ocrd_v2/result_reuse.py` | [Result reuse](#result-reuse), with the `pipeline` table: finding a result, sharing its files, and which files are still in use. |
| `src/ocrd_v2/job_claims.py` | Jobs as workers see them: claims, progress, moving between stages, waiting for a dependency, results and recovery. |
| `src/ocrd_v2/retention.py` | Cancelling and deleting jobs, deleting sources without jobs, and the hourly garbage collection of everything that has expired. |
| `src/ocrd_v2/job_queue.py` | The `JobQueue` port, its Redis driver, the job stages, and connecting to Redis. |
| `src/ocrd_v2/worker.py` | The worker: its roles, what each stage does, and which errors are retried. |
| `src/ocrd_v2/dependency_watch.py` | What a worker knows about its dependencies: the latest check, when to make another, and the thread that makes the regular ones. |
| `src/ocrd_v2/webhooks.py` | Webhook deliveries and their attempts, with the `webhook_deliveries` and `webhook_attempts` tables: recording, claims, the retry schedule and the log that clients read. It also erases a job's signing secret once its delivery ends. |
| `src/ocrd_v2/webhook_delivery.py` | The threads that deliver webhooks, and the signed HTTP request with its address checks. |
| `src/ocrd_v2/pagination.py` | Pages and cursors of lists that are read newest first. |
| `src/ocrd_v2/checkpoints.py` | The engine's results for the pages of a job, from which an interrupted parse goes on. |
| `src/ocrd_v2/page_bundle.py` | The file that carries an ingested document and its page images from the ingest stage to the later ones. |
| `src/ocrd_v2/storage.py` | The `StorageBackend` port, its local filesystem driver, the object key layout, and the choice of driver (`OCRD_STORAGE_BACKEND`). |
| `src/ocrd_v2/s3_storage.py` | The S3-compatible driver: its settings, creating the bucket and checking it at startup, encryption, presigned requests and lifecycle rules. |
| `src/ocrd_v2/database.py` | The metadata database: `OCRD_DATABASE_URL`, the engine, the shared table metadata, applying migrations and checking the schema revision. |
| `src/ocrd_v2/migrations/env.py` | The Alembic environment that runs the migrations, for `upgrade_database` and for the `alembic` command that writes new ones. |
| `src/ocrd_v2/migrations/versions/0001_initial_schema.py` | Creates `api_keys`, `uploads` and `sources`, or adopts them from a database made before migrations existed. |
| `src/ocrd_v2/migrations/versions/0002_add_jobs_and_artifacts.py` | Creates `jobs` and `artifacts`. |
| `src/ocrd_v2/migrations/versions/0003_add_job_pdfa.py` | Adds the PDF/A option to `jobs`. |
| `src/ocrd_v2/migrations/versions/0004_add_key_limits.py` | Adds the limit overrides to `api_keys`, and the page limit to `jobs`. |
| `src/ocrd_v2/migrations/versions/0005_add_webhooks.py` | Adds the webhook columns to `jobs`, and creates `webhook_deliveries` and `webhook_attempts`. |
| `src/ocrd_v2/migrations/versions/0006_add_job_traceparent.py` | Adds the trace of the submitting request to `jobs`. |
| `src/ocrd_v2/migrations/versions/0007_add_expiry_times.py` | Adds `expires_at` to `sources`, `jobs` and `artifacts`. |
| `src/ocrd_v2/migrations/versions/0008_add_job_waits.py` | Adds to `jobs` what a job waits for and how long it has waited. |
| `src/ocrd_v2/migrations/versions/0009_add_idempotency_and_reuse.py` | Adds the idempotency key, reuse key and pipeline version to `jobs`, the shared file to `artifacts`, and the `pipeline` table. |
| `src/ocrd_v2/migrations/versions/0010_count_outages_and_releases.py` | Adds to `jobs` when its outage was last seen, how often it lost the engine, and which release ingested its document. |
| `src/ocrd_v2/migrations/versions/0011_index_job_sources_and_date_presigned_urls.py` | Adds the index on the source of a job, and to `uploads` when the last presigned URL ends. |

### Telemetry

| Module | Responsibility |
|---|---|
| `src/ocrd_v2/telemetry/__init__.py` | Says where the names are. |
| `src/ocrd_v2/telemetry/names.py` | The names of spans, their attributes and log fields. |
| `src/ocrd_v2/telemetry/metrics.py` | Every metric with its labels, and the functions that record them. |
| `src/ocrd_v2/telemetry/tracing.py` | Making spans, and carrying a trace from the web UI and the MCP server to the API and the workers. |
| `src/ocrd_v2/telemetry/request_telemetry.py` | The middleware of the API, the web UI and the MCP server that gives requests an ID, and traces, measures and logs them. |
| `src/ocrd_v2/telemetry/logs.py` | JSON log lines: their identifiers, and what is kept out of them. |
| `src/ocrd_v2/telemetry/setup.py` | Logging and OTLP export for a process, from the `OTEL_*` variables. |
| `src/ocrd_v2/telemetry/instrumented.py` | Measuring wrappers for storage, the engine and Office conversion. |
| `src/ocrd_v2/telemetry/health.py` | The probe paths and readiness. |
| `src/ocrd_v2/telemetry/service_checks.py` | The checks of the database, the queue and storage, and the metric of the queue's length. Apart from `src/ocrd_v2/telemetry/health.py`, because the web UI and the MCP server have none of their packages. |
| `src/ocrd_v2/telemetry/worker_http.py` | The HTTP listener that serves a worker's health, readiness and metrics. |

### Web UI

| Module | Responsibility |
|---|---|
| `src/ocrd_v2/web/__init__.py` | The public interface of the web UI service: `create_app`, `WebSettings`. |
| `src/ocrd_v2/web/app.py` | The application factory, its settings, and the health and metrics routes. |
| `src/ocrd_v2/web/access.py` | The admin login, its sessions and failed attempts, the check for other sites' forms, and the security headers. |
| `src/ocrd_v2/web/api_client.py` | Requests to the HTTP API with the UI's key, and what its errors mean to the UI. |
| `src/ocrd_v2/web/jobs.py` | The upload form, the job list, progress, previews and downloads, and cancelling and deleting jobs. |
| `src/ocrd_v2/web/keys.py` | The API key pages: create, change, rotate and revoke, and how limits are typed. It protects the UI's own key. |
| `src/ocrd_v2/web/preview.py` | Markdown to safe HTML, for previews, with limits on time, memory and how many are rendered at once. |
| `src/ocrd_v2/web/forms.py` | Reading submitted forms, with a size limit. |
| `src/ocrd_v2/web/pages.py` | Rendering templates, their filters, the problems that pages show, and the error pages. |

`src/ocrd_v2/web/templates/` holds the pages, and `src/ocrd_v2/web/static/` the script, style sheet and icon.

### MCP server

| Module | Responsibility |
|---|---|
| `src/ocrd_v2/mcp_server/__init__.py` | The public interface of the MCP server: `create_app`, `McpSettings`. |
| `src/ocrd_v2/mcp_server/app.py` | The application factory, its settings, and the health and metrics routes. |
| `src/ocrd_v2/mcp_server/access.py` | Finding the API key token in a request, and refusing requests without one. |
| `src/ocrd_v2/mcp_server/request_bodies.py` | Limits on the bodies of requests: their size, their time, and the memory that all of them hold. |
| `src/ocrd_v2/mcp_server/api_client.py` | Requests to the HTTP API with a caller's key. |
| `src/ocrd_v2/mcp_server/tools.py` | The tools: their descriptions, their arguments and the requests they make. |
| `src/ocrd_v2/mcp_server/tool_telemetry.py` | Tracing, measuring and logging every tool call, and how it ended. |
| `src/ocrd_v2/mcp_server/replies.py` | What the tools answer, and the frame around untrusted text. |

## Boundaries

- **The core library has no web dependencies.** `src/ocrd_v2/api/`, `src/ocrd_v2/api_keys.py`, `src/ocrd_v2/rate_limiter.py`, `src/ocrd_v2/uploads.py`, `src/ocrd_v2/job_records.py`, `src/ocrd_v2/jobs.py`, `src/ocrd_v2/result_reuse.py`, `src/ocrd_v2/job_claims.py`, `src/ocrd_v2/job_queue.py`, `src/ocrd_v2/worker.py`, `src/ocrd_v2/dependency_watch.py`, `src/ocrd_v2/retention.py`, `src/ocrd_v2/webhooks.py`, `src/ocrd_v2/webhook_delivery.py`, `src/ocrd_v2/pagination.py`, `src/ocrd_v2/database.py` and `src/ocrd_v2/migrations/` need the `api` extra. `src/ocrd_v2/s3_storage.py` needs the `s3` extra and is imported only when S3 storage is configured. `src/ocrd_v2/web/` needs the `web` extra, and `src/ocrd_v2/mcp_server/` the `mcp` extra. `src/ocrd_v2/telemetry/` needs the `api`, the `web` or the `mcp` extra: all have its packages, and only `src/ocrd_v2/telemetry/service_checks.py` uses others of the `api` extra. Only `src/ocrd_v2/telemetry/names.py` needs none of them. `src/ocrd_v2/api_connection.py` needs `httpx2` and the packages of telemetry, which the `web` and `mcp` extras have. The CLI imports them only inside the service commands. `tests/test_cli.py` runs `parse` with every web package blocked.
- **The web UI is an ordinary client of the API.** `src/ocrd_v2/web/` does not import the API service's modules or need its packages; it shares only `src/ocrd_v2/telemetry/`, `src/ocrd_v2/api_tokens.py`, `src/ocrd_v2/client_address.py` and core modules with it, and `src/ocrd_v2/api_connection.py` with the MCP server. It holds no business rules, and reaches no database, queue or storage. Its API key never reaches the browser. `tests/test_cli.py` starts each service without the other's packages.
- **The MCP server is an ordinary client of the API too.** The same holds for `src/ocrd_v2/mcp_server/`, which has no key at all: it only passes on the token of the call it is answering, and only one that has the form of an OCRd key.
- **Agents get untrusted text only inside a frame.** Outside a frame, `src/ocrd_v2/mcp_server/replies.py` writes only what the service itself made: IDs, codes, numbers, times and artifact names. Tools return text without structured output, because a client could show an agent that instead, without the frame.
- **The canonical document is the only content exporters take.** Page images supply pixels, never text or structure. Exporters import the `NormalizedPage` type, but they do not call ingestion or the engine port.
- **The engine port is the only way to OCR.** The pipeline checks everything an adapter returns against the contract.
- **Stored text is logical Unicode.** In this code, only `src/ocrd_v2/bidi.py` reorders characters, and only to place glyphs in the searchable PDF. WeasyPrint does its own bidirectional layout for the reflowed PDF.
- **Engine output is untrusted.** The Markdown exporter sanitizes engine Markdown, HTML and LaTeX with `src/ocrd_v2/sanitize.py`. The reflowed PDF exporter also cleans block HTML with `nh3`. TXT and JSON carry engine content unsanitized, so anything that renders them must sanitize it. The web UI escapes them, cleans previewed Markdown again with `nh3` (`src/ocrd_v2/web/preview.py`), and sends a content security policy that allows only its own script.
- **Only migrations change the schema.** `ocrd-v2 db upgrade` is the only command that runs them; `open_database` refuses a database that is not at the latest revision. Modules declare their tables for queries, and `tests/test_migrations.py` checks that the migrations produce exactly those tables.
- **Telemetry holds no content, personal data or secrets.** `src/ocrd_v2/telemetry/logs.py` writes only the fields in `LogField`, withholds messages that can quote a document, and removes what looks like a secret. Spans record an error's code or class, never its message. The telemetry of FastAPI and of the MCP SDK is off, because it records both. Metric labels hold only values from fixed lists.
- **The API never decodes documents.** It only identifies uploads. Rendering, OCR and exporting hostile content happen in workers.
- **Only the holder of a claim changes a running job, except to end it.** `Retention` ends a job that is cancelled, deleted or expired, and so takes it from its worker ([ADR 0005](docs/adr/0005-retention-and-deletion.md)). Every update in `src/ocrd_v2/job_claims.py` that a stage makes checks the claim and that the job has not expired. The exceptions concern jobs that nobody holds, and check that instead: `claim` and `claim_overdue` take such a job, and `resume` and `note_outage` change one that waits for a dependency. `forget_work` only marks jobs that have ended. `announce_pipeline` changes no job. Each attempt at a stage stores its result under its own key, so a worker that was presumed dead cannot overwrite the work of its replacement. The same holds for checkpoints, which later attempts only read. Artifacts are the exception: they share keys, but every export of a document gives the same bytes. Artifacts of an earlier attempt that the last one did not make are expired, and garbage collection deletes them.
- **Rows outlive their files.** A row is deleted only after the files it names, so a failed deletion can always be repeated. Only `src/ocrd_v2/retention.py` deletes jobs, sources and artifacts.
- **The database decides what counts against a limit.** Concurrent jobs and storage are counted from its records. Only request rates live in Redis, and they are not enforced while Redis is down.
- **Webhook URLs are untrusted.** Only `WebhookSender` in `src/ocrd_v2/webhook_delivery.py` contacts them, and only at public addresses or in `OCRD_WEBHOOK_ALLOWED_NETWORKS`. Neither they nor their signing secrets are logged; `connect` in `src/ocrd_v2/database.py` keeps query parameters out of database errors.
- **Key, upload, job and webhook rules live outside HTTP.** `src/ocrd_v2/api_keys.py`, `src/ocrd_v2/uploads.py`, `src/ocrd_v2/jobs.py`, `src/ocrd_v2/retention.py` and `src/ocrd_v2/webhooks.py` do not import FastAPI. `src/ocrd_v2/api/` translates between HTTP and them.
- **The storage port is the only way to stored objects.** Keys come only from the `*_key` functions in `src/ocrd_v2/storage.py`, which take server-generated IDs, and so does the only prefix, that of a job's checkpoints (`checkpoint_prefix`). A sweep and `delete_all` delete only what `is_stored_key` recognizes as one of these keys, because others may use the same directory or bucket. Clients see a key only inside a presigned URL, and filenames never reach keys.
- **Presigned URLs are credentials.** Only the S3 driver makes them. `PresignedRequest` leaves the URL out of its `repr`, and the driver turns off boto3's debug logging, which holds signatures. `tests/test_presigned_transfers.py` checks that none reach the logs.
- **HTTP statuses are assigned in one place.** Errors in `src/ocrd_v2/errors.py` carry stable codes. `src/ocrd_v2/api/errors.py` adds the API's request error codes and is the only module that assigns HTTP statuses to errors. `src/ocrd_v2/api/health.py` answers 503 itself while a dependency is unavailable, which is a report and not an error. `CanonicalDocumentError` in `src/ocrd_v2/canonical.py` is a `ValueError`, not an `OcrdError`. `ServiceFailedError` is not one either and has no code: it only tells the CLI that `telemetry` has logged the error that ended the service.
- **Settings come from `OCRD_*` environment variables.** `IngestLimits.from_env`, `KeyLimitSettings.from_env`, `AnonymousLimits.from_env`, `OfficeConverter.from_env`, `PaddleOCREngine.from_env`, `ApiSettings.from_env`, `database_url_from_env`, `redis_url_from_env`, `storage_settings_from_env`, `S3Settings.from_env`, `WebhookSender.from_env`, `WebSettings.from_env`, `McpSettings.from_env`, `needs_office` and `telemetry` read them. There are four exceptions: `ApiSettings.from_env` reads the retention time from `CACHE_TTL_DAYS`, OpenTelemetry reads the `OTEL_*` variables, boto3 finds the S3 credentials, for example in `AWS_*` variables, and uvicorn reads the trusted proxies from `FORWARDED_ALLOW_IPS`. The README lists the variables. `secret_from_env` (`src/ocrd_v2/secret_settings.py`) reads those that hold a secret.

## Tests and tools

- `tests/`: the default suite, one `test_<area>.py` file per area. HTTP contract tests drive the API through `create_app` (`tests/test_api_keys.py`, `tests/test_uploads.py`, `tests/test_deleting_uploads.py`, and `tests/test_jobs.py`, `tests/test_key_limits.py`, `tests/test_presigned_transfers.py`, `tests/test_retention.py`, `tests/test_idempotency.py`, `tests/test_result_reuse.py`, `tests/test_webhooks.py`, `tests/test_outages.py`, `tests/test_resuming.py` and `tests/test_telemetry.py`, which also run workers). `tests/test_web_login.py`, `tests/test_web_jobs.py`, `tests/test_web_keys.py` and `tests/test_web_telemetry.py` drive the web UI in front of the same API, and `tests/test_mcp_server.py` and `tests/test_mcp_telemetry.py` the MCP server through the SDK's client. They share fixtures in `tests/conftest.py`, which build the database through the migrations. `tests/storage_contract.py` is the contract suite each storage driver runs. `tests/s3_server.py` provides the real S3-compatible server for the S3 tests. `tests/engine_spies.py` holds engine port test doubles. `tests/web_helpers.py` signs in to the web UI and reads its pages. `tests/mcp_helpers.py` is an agent that uses the MCP server. `tests/telemetry_helpers.py` reads metrics, log lines and spans as an operator would. `tests/verapdf.py` runs veraPDF on an exported PDF. `tests/test_observability.py` checks the files in `observability/`, and runs the tests of the alerts with `promtool`. `tests/fixtures/` holds document fixtures, most generated by `tools/build_ingestion_fixtures.py`.
- `tests_gpu/`: tests of the primary engine against a running vLLM server.
- `eval/`: the golden corpus, the evaluation harness and its results. A release must not score below `eval/release-baseline.json`; see `eval/README.md`.
- `deploy/`: the Docker Compose deployment for a host without internet access ([guide](docs/deployment.md)). `deploy/Dockerfile` builds one image for each kind of service, and a second one for the GPU workers, `gpu-worker-cuda`, which `deploy/compose.cuda.yaml` uses to run the layout and overlay models on the GPU. `deploy/compose.yaml` runs the services with vLLM, PostgreSQL, Valkey and RustFS, and the scripts carry everything to the host, install it and check it. `deploy/requirements/` pins the Python packages of the images and, in `tests.txt`, those of CI, and `deploy/models.sha256` the model files. `tests/test_deployment.py` checks what Compose makes of these files, and `tests/test_vllm_launcher.py` the script that starts vLLM. `tests/test_notices.py` checks that `NOTICE.md` names what all of this ships.
- `tools/`: builders for test fixtures and PDF assets. `tools/load/load_test.py` puts a disposable deployment under load and checks scaling, limits, reuse, deletion and the memory of the containers. `tools/linux-tests/` runs the default suite on Linux, including the tests that need LibreOffice, bubblewrap, veraPDF, RustFS or `promtool`. `tools/setup-wsl.sh` installs the same tools in WSL.
