# Names of metrics, log fields and spans

Dashboards, alerts and saved queries depend on these names, so they are stable: changing one is a breaking change ([ADR 0004](../docs/adr/0004-telemetry-without-content.md)). `tests/test_observability.py` compares this page with the code.

## Cardinality

Prometheus keeps a time series for every combination of label values. So:

- **Every label takes its values from a short, fixed list.** [Label values](#label-values) says what bounds each one.
- **No metric label holds an ID, a key prefix, a file name, an address, a path or anything else that a client chose.** Requests are labelled with the route, `/v1/jobs/{job_id}`, never with the path. Clients' own words become `other` or `unmatched`.
- **IDs and key prefixes belong in logs and spans.** To get from a metric to a job, follow an exemplar to its trace. To follow an API key, filter the logs on `key_prefix`.
- **In Loki, only the service, its instance and the environment are labels.** Keep `job_id`, `request_id`, `trace_id` and `key_prefix` in structured metadata, where Loki puts them by default when logs arrive over OTLP.
- **Nothing holds document content, personal data, API key tokens, webhook secrets or presigned URLs**, in metrics, logs or spans.

When you add a metric, field or span, add it here and to a [dashboard](README.md). The tests fail until you do.

## Metrics

Each process counts its own work, so add the values up over all instances. The exceptions are in the last column. Histograms have the suffixes `_bucket`, `_sum` and `_count`. Most counters and all histograms carry exemplars with `trace_id` and `span_id`.

| Metric | Type | Labels | Meaning |
|---|---|---|---|
| `ocrd_http_requests_total` | counter | `method`, `route`, `status` | HTTP requests answered, by the API, the web UI or the MCP server. All use this metric: tell them apart by the scrape job, `ocrd-api`, `ocrd-web` or `ocrd-mcp`. A tool call that fails is still answered with 200. Health probes and scrapes are not counted. |
| `ocrd_http_request_duration_seconds` | histogram | `method`, `route` | Time to answer an HTTP request, including sending the body. For the same services, as above. |
| `ocrd_mcp_tool_call_duration_seconds` | histogram | `tool`, `outcome` | Time the MCP server took for a tool call, with its requests to the API. `_count` counts the calls. Alert on the outcomes `api_failed` and `internal_error`. |
| `ocrd_jobs_submitted_total` | counter | | Jobs accepted. |
| `ocrd_jobs_finished_total` | counter | `status` | Jobs finished, by final status. A job that reused a result counts as submitted and finished at once. |
| `ocrd_job_failures_total` | counter | `stage`, `fault`, `reason` | Failed jobs, by the stage they failed in and the error code. Alert on `fault="service"`. |
| `ocrd_output_failures_total` | counter | `output`, `fault`, `reason` | Outputs that were given up, by the error code. The job is then only partially completed, or failed if nothing else was produced. Alert on `fault="service"` here too. |
| `ocrd_job_duration_seconds` | histogram | `status` | Time from a job's submission to its end: 0 if it reused a result. |
| `ocrd_result_cache_total` | counter | `outcome` | New jobs, by whether they [reused the result](../README.md#retries-and-reused-results) of an identical one. |
| `ocrd_queue_depth` | gauge | `stage` | Jobs waiting for a worker, and jobs that were cancelled or deleted, until a worker comes to them. A job that waits for another attempt, or for the engine or LibreOffice to come back, is not among them. Every API process reports the same queue: use `max by (stage)`. Absent while Redis is down. |
| `ocrd_queue_wait_seconds` | histogram | `stage` | Time a job waited for a worker to start a stage, at the first attempt. |
| `ocrd_stage_duration_seconds` | histogram | `stage`, `outcome` | Time a worker spent on one attempt at a stage. |
| `ocrd_stages_running` | gauge | `stage` | Stages that workers are running now: 0 or 1 for each worker. |
| `ocrd_pages_processed_total` | counter | `mime`, `language`, `outcome` | Pages of parsed documents. |
| `ocrd_page_ocr_duration_seconds` | histogram | `engine`, `outcome` | Time the engine took for one page. |
| `ocrd_office_conversion_duration_seconds` | histogram | `outcome` | Time LibreOffice took to convert a Word document. |
| `ocrd_export_duration_seconds` | histogram | `output`, `outcome` | Time to produce one output, without storing it. |
| `ocrd_storage_operation_duration_seconds` | histogram | `operation`, `backend` | Time a storage operation took. A `get` ends when the object is opened. |
| `ocrd_storage_errors_total` | counter | `operation`, `backend` | Storage operations that failed. A missing object is not a failure. |
| `ocrd_limit_rejections_total` | counter | `limit`, `caller` | Requests and documents refused at a [per-key limit](../GLOSSARY.md#per-key-limits). |
| `ocrd_webhook_attempts_total` | counter | `outcome` | Attempts to deliver a webhook. |
| `ocrd_webhook_deliveries_total` | counter | `status` | Webhooks that need no more attempts. |
| `ocrd_gc_deleted_total` | counter | `kind` | Things deleted because they expired, on request, or because nothing owned them. |
| `ocrd_gc_failures_total` | counter | `kind` | Failed attempts to delete something, by garbage collection, on request, or by whoever no longer needed a file. A later garbage collection tries again. A thing that cannot be deleted counts again every hour, for every CPU worker. |
| `ocrd_gc_last_success_timestamp_seconds` | gauge | | When a CPU worker last deleted everything that it should, in Unix time. Any CPU worker does the work of all: use `max`. Absent until a worker has succeeded once. |
| `ocrd_dependency_up` | gauge | `dependency` | 1 if the dependency was available when the process last checked, else 0. Workers check by themselves, the API when `/readyz` is asked. The web UI and the MCP server do not report it, and neither do workers for a LibreOffice that is optional. |
| `ocrd_build_info` | info | `version` | Always 1; the label is the running version. |

On Linux, each process also reports the standard `process_*` metrics: CPU time, memory, open files and start time.

The dashboards also show metrics of other software. The names are those of vLLM 0.19.0 (`vllm:*`) and of NVIDIA's dcgm-exporter from version 4.9 (`DCGM_FI_*`); earlier exporters used other names and units.

## Label values

| Label | Metrics | Values |
|---|---|---|
| `method` | `ocrd_http_requests_total`, `ocrd_http_request_duration_seconds` | `GET`, `HEAD`, `POST`, `PUT`, `PATCH`, `DELETE`, `OPTIONS` or `other`. |
| `route` | `ocrd_http_requests_total`, `ocrd_http_request_duration_seconds` | A route of the service, with placeholders for IDs. `unmatched` if no route serves the request, or if it was answered before one was looked for: requests to the API over the rate, those with a key while the API's database is down, those that the web UI sends to its login page, and those to the MCP server without a key. |
| `status` | `ocrd_http_requests_total` | The HTTP status, or `aborted` if an error cut the answer off after a status had been sent. |
| `status` | `ocrd_jobs_finished_total`, `ocrd_job_duration_seconds` | `completed`, `partially_completed`, `failed`, `cancelled`; `deleted` or `expired` if that happened before the job had a final status. `expired` is a fault of the service: the job waited or ran for too long. |
| `stage` | `ocrd_queue_depth`, `ocrd_queue_wait_seconds`, `ocrd_stage_duration_seconds`, `ocrd_stages_running`, `ocrd_job_failures_total` | `ingest`, `parse`, `export`. |
| `outcome` | `ocrd_stage_duration_seconds` | `completed`, `failed` (the job failed), `retried` (an unexpected error; it is tried again), `waiting` (the engine or LibreOffice went down; it starts again once that is back), `handed_back` (the worker was stopped), `cancelled` (the job was cancelled or deleted, or it expired), `lost` (the worker stopped responding and another one took over). |
| `tool` | `ocrd_mcp_tool_call_duration_seconds` | `submit_document`, `create_upload`, `get_job`, `read_artifact`, `get_download_url`, `delete_job`; `unknown` if the client named a tool that does not exist. |
| `outcome` | `ocrd_mcp_tool_call_duration_seconds` | `ok`, `invalid_arguments` (the MCP server refused the call itself, also because there is no such tool), `refused` (the API refused it, for example because of the key's scopes or limits), `api_failed` (the API failed or could not be reached), `internal_error` (the MCP server failed), `cancelled` (the client went away, or the server was stopped). |
| `outcome` | `ocrd_result_cache_total` | `hit` (a result was reused) or `miss` (the job had to be run). |
| `fault` | `ocrd_job_failures_total`, `ocrd_output_failures_total` | `service` or `document`. |
| `reason` | `ocrd_job_failures_total`, `ocrd_output_failures_total` | An error code from `src/ocrd_v2/errors.py`. |
| `mime` | `ocrd_pages_processed_total` | The MIME type of a supported file type, or `other`. |
| `language` | `ocrd_pages_processed_total` | `ara`, `eng`, `fra`, `mixed`, `other` or `unknown`. Pages with native text are always `unknown`, because only OCR tells the language. |
| `outcome` | `ocrd_pages_processed_total` | How the page was read: `ocr`, `native`, `blank` or `failed`. |
| `engine` | `ocrd_page_ocr_duration_seconds` | `paddleocr-vl`, or `fixture` in tests. |
| `outcome` | `ocrd_page_ocr_duration_seconds`, `ocrd_office_conversion_duration_seconds`, `ocrd_export_duration_seconds` | `ok`, or an error code from `src/ocrd_v2/errors.py`. |
| `output` | `ocrd_export_duration_seconds`, `ocrd_output_failures_total` | `txt`, `markdown`, `json`, `pdf_searchable`, `pdf_reflowed`, `figures`. |
| `operation` | `ocrd_storage_operation_duration_seconds`, `ocrd_storage_errors_total` | `put`, `get`, `size`, `exists`, `delete`, `sweep`. |
| `backend` | `ocrd_storage_operation_duration_seconds`, `ocrd_storage_errors_total` | `local` or `s3`. |
| `limit` | `ocrd_limit_rejections_total` | The error code: `rate_limited`, `too_many_concurrent_jobs`, `storage_quota_exceeded`, `file_too_large` or `too_many_pages`. |
| `caller` | `ocrd_limit_rejections_total` | `key` for a valid API key, or `anonymous`. |
| `outcome` | `ocrd_webhook_attempts_total` | `delivered`, or why not: `host_not_found`, `address_not_allowed`, `connection_failed`, `tls_failed`, `timed_out`, `invalid_response`, `unsuccessful_response`. |
| `status` | `ocrd_webhook_deliveries_total` | `delivered`, `failed`. |
| `kind` | `ocrd_gc_deleted_total`, `ocrd_gc_failures_total` | `upload` (never finalized), `source`, `job`, `artifact`, `file` (a stored file that nothing owned). |
| `dependency` | `ocrd_dependency_up` | `database`, `queue`, `storage`, `office_converter`, `engine`. |
| `version` | `ocrd_build_info` | The running version of OCRd. |

## Log fields

Every line on stderr is a JSON object. Fields that do not apply are left out.

Over OTLP, `message` is the body of the record, `level` its severity, and `timestamp`, `trace_id` and `span_id` its own fields. `service`, `version` and `env` are the resource attributes `service.name`, `service.version` and `deployment.environment.name`. The rest are attributes with the names below. In Loki these are the label `service_name` and structured metadata, with the level in `severity_text`.

| Field | Meaning |
|---|---|
| `timestamp` | When it was logged, in UTC. |
| `level` | `DEBUG`, `INFO`, `WARNING`, `ERROR` or `CRITICAL`. |
| `logger` | The Python module that logged it. |
| `message` | What happened. |
| `service` | `ocrd-api`, `ocrd-worker`, `ocrd-web` or `ocrd-mcp`. |
| `version` | The running version of OCRd. |
| `env` | The deployment, from `OCRD_ENVIRONMENT`. |
| `trace_id` | The trace that the line belongs to. |
| `span_id` | The span that the line belongs to. |
| `exception` | The traceback of an error. Its message is left out if it could quote a document. |
| `source` | Where in another library's code a message comes from that was withheld. |
| `request_id` | The request, as in the response header `X-Request-ID`. |
| `key_prefix` | The API key that sent the request or owns the job. Not a secret, and the same after a rotation. The MCP server does not log it, because only the API checks keys: follow `trace_id` to the API's lines. |
| `job_id` | The job. |
| `stage` | The job stage that a worker was running. |
| `engine` | The OCR engine of the parse stage. |
| `method` | The HTTP method. |
| `route` | The route, with placeholders for IDs, or `unmatched`. |
| `status` | The HTTP status. |
| `duration_ms` | How long the request or the tool call took, in milliseconds. |
| `error_code` | The stable code of an error. |
| `scope` | The scope that a refused request needed. |
| `target_key_id` | The key that was managed, or that a refused token claims to be. Left out if there is no such key. |
| `target_key_prefix` | The prefix of that key. A refused token's is shown even if there is no such key, so anyone can make one up. Left out only if the token does not have the form of a key. |
| `scopes` | The scopes given to a key. |
| `changed` | What was changed about a key. |
| `delivery_id` | The webhook delivery. |
| `attempt` | The attempt at the delivery. |
| `dependency` | The dependency that became unavailable or recovered. |
| `tool` | The MCP tool that was called, or `unknown`. |
| `outcome` | How the tool call ended, as in the metric. `error_code` has the reason. |

## Spans

One trace covers a job, from the request that submitted it, the click in the web UI or the agent's tool call, to its webhook. The services are `ocrd-api`, `ocrd-worker`, `ocrd-web` and `ocrd-mcp`. Health probes and scrapes make no spans, and neither do the requests to the API with which the web UI and the MCP server answer their readiness probes. A client continues its own trace with a `traceparent` header; the MCP server does not read one in the `_meta` of a message.

| Span | Covers |
|---|---|
| `{method} {route}` | One HTTP request to the API, the web UI or the MCP server, for example `POST /v1/jobs`. |
| `api.request` | One request of the web UI or the MCP server to the API, until the answer begins. The API's span of that request is its child. |
| `tool.call` | One call of an MCP tool, with its requests to the API. |
| `upload.create` | Declaring an upload. |
| `upload.store` | Receiving an upload's content. |
| `upload.finalize` | Checking an upload and making it a source. |
| `job.submit` | Accepting a job. The parent of the spans below up to `webhook.attempt`. |
| `job.queue` | From when a job was queued for a stage until a worker took it. |
| `job.ingest` | One attempt at the ingest stage. |
| `job.parse` | One attempt at the parse stage. |
| `job.export` | One attempt at the export stage. |
| `office.convert` | Converting a Word document to PDF. |
| `ocr.page` | Layout and OCR of one page. |
| `document.export` | Producing one output. |
| `webhook.attempt` | One attempt to deliver a webhook. |
| `retention.collect` | One garbage collection. It belongs to no job. |
| `storage.put` | Storing an object. |
| `storage.get` | Opening an object, without reading it. |
| `storage.size` | Asking for the size of an object. |
| `storage.exists` | Asking whether an object exists. |
| `storage.delete` | Deleting an object. |
| `storage.sweep` | Listing the objects under a prefix and deleting the old ones. |

## Span attributes

A failed span has the status `error` and says why in `error.type`. Error messages are never recorded.

| Attribute | Meaning |
|---|---|
| `http.request.method` | The HTTP method. |
| `http.route` | The route, with placeholders for IDs. |
| `http.response.status_code` | The HTTP status. |
| `error.type` | The code of an expected error, or the class of any other. |
| `ocrd.request_id` | The request, as in `X-Request-ID`. |
| `ocrd.key_prefix` | The API key that owns the job. |
| `ocrd.job_id` | The job. |
| `ocrd.stage` | The job stage. |
| `ocrd.attempt` | The attempt at the stage or the delivery. |
| `ocrd.outcome` | How the attempt or the tool call ended, with the values of `outcome` above. |
| `ocrd.engine` | The OCR engine. |
| `ocrd.page` | The page, counted from 1. |
| `ocrd.mime` | The type of the Word document. |
| `ocrd.output` | The output that is produced. |
| `ocrd.storage.backend` | `local` or `s3`. |
| `ocrd.tool` | The MCP tool that was called, or `unknown`. |
