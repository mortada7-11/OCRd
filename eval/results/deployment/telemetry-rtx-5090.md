# The telemetry against real servers

Checked on 2026-12-24 for ticket 33: the metrics, traces, logs, alerts and dashboards with a real Prometheus, OpenTelemetry Collector, Tempo, Loki and Grafana, and the GPU worker's readiness with a real vLLM.

## In short

- **Everything in `observability/` works as it is.** All its files were mounted unchanged, and nothing had to be fixed.
- An exemplar of a page's OCR time led to its trace, and the trace to its log lines.
- The Collector took traces and logs over gRPC and over HTTP, and refused none.
- The GPU worker was not ready 2 s after vLLM was stopped, took no new job, and went on by itself 54 s after vLLM was started again.
- Grafana needs no internet for the dashboards.

## What ran

| | |
|---|---|
| Machine | RTX 5090 (32 GB), Windows 11, Docker Desktop with Engine 29.10.2 on WSL 2 |
| OCRd | The Compose stack with images of commit `e08b22b`, vLLM 0.19.0 and PaddleOCR-VL-1.8. vLLM had 0.2 of the GPU's memory, because other GPU programs may need the rest; everything else had its default |
| Monitoring | Prometheus 3.17.0, Collector 0.167.0, Tempo 3.1.2, Loki 3.7.11, Grafana 13.4.1, dcgm-exporter 4.10.0, pinned by digest in [`compose.monitoring.yaml`](telemetry/compose.monitoring.yaml) |
| Export | The GPU worker over gRPC (port 4317), the API, the CPU worker, the web UI and the MCP server over HTTP (port 4318) |

The code of ticket 39 came after this. It changes how long a worker waits for the answer of a check, and was tested on the GPU there. The [validation of release 0.1.0](release-0.1.0.md#outage-of-vllm) repeated the outage with it.

## How to repeat it

In Git Bash, in `deploy/`, with the images built and the models in place:

```bash
export MSYS_NO_PATHCONV=1
t=../eval/results/deployment/telemetry
cp .env.example .env
cat >> .env <<'END'
COMPOSE_PROJECT_NAME=ocrd-t33
COMPOSE_PATH_SEPARATOR=:
COMPOSE_FILE=compose.yaml:../eval/results/deployment/telemetry/compose.monitoring.yaml
OCRD_API_PORT=55300
OCRD_WEB_PORT=55301
OCRD_MCP_PORT=55302
OCRD_S3_PORT=55303
OCRD_VLLM_GPU_MEMORY_UTILIZATION=0.2
END
./init-secrets.sh
COMPOSE_PROFILES=rustfs docker compose up -d --no-build   # without vLLM and the GPU exporter
python $t/load.py jobs           # these wait for vLLM
python $t/load.py agent
python $t/load.py limits
$t/engine-outage.sh              # starts vLLM, stops it during a document, starts it again
python $t/follow_exemplar.py     # from an exemplar to its trace and log lines
python $t/dashboards.py          # runs every query of the dashboards through Grafana
docker compose -p ocrd-t33 --profile '*' down -v
```

Set `OCRD_IMAGE_TAG` and `OCRD_MODELS_DIR` too, if they are not the defaults. Prometheus is on port 55330 and Grafana on 55331. The commands above are cleaned up: the run itself used `;` as the separator in `COMPOSE_FILE`.

## Prometheus

All seven targets were up while vLLM ran: `ocrd-api`, `ocrd-web`, `ocrd-mcp`, both workers through DNS, `ocrd-vllm` and `ocrd-gpu`.

**Exemplar to trace.** Through Grafana's datasources, with `follow_exemplar.py`, while the ten pages were read:

```text
13 exemplars. The newest: 14.138027803986915 s at 192.168.192.6:8001
trace_id b1734a7c2b404a81a962e23a6db283f5 span_id d991a72b7bc694eb
the exemplar's span is ocr.page of ocrd-worker
  ocrd-api: 1 x POST /v1/jobs
  ocrd-api: 1 x job.submit
  ocrd-worker: 1 x job.ingest
  ocrd-worker: 1 x job.parse
  ocrd-worker: 3 x job.queue
  ocrd-worker: 8 x ocr.page
  ocrd-worker: 6 x storage.get
  ocrd-worker: 7 x storage.put
log lines: {'ocrd-api': 2, 'ocrd-worker': 2}
```

The trace ID is the one that the client had sent as `traceparent`. In the browser, a click on a dot of "Time for a page" and on "Query with Tempo" opened such a trace with its `ocr.page` span marked, and "Logs for this trace" opened the API's lines in Loki.

**Garbage collection.**

| Query | Result |
|---|---|
| `ocrd_gc_last_success_timestamp_seconds` | `1798144024.61` (20:27:04 UTC), from the CPU worker only. It had started seconds before |
| `ocrd_gc_failures_total` | 0 for all five kinds in all processes. After a job was deleted while RustFS was stopped: 1 for `kind="job"` at the API |

**Alerts** that fired, all for a reason:

| Alert | Fired (UTC) | Why |
|---|---|---|
| `OcrdDeletionFailing` | from 20:31:25 | The deletion above. It looks back two hours |
| `OcrdDependencyDown` (engine) | 20:33:55 to 21:18:10 | vLLM did not run yet |
| `OcrdQueueStuck` (parse) | 20:59:55 to 21:18:10 | Jobs had waited since 20:29, so it came after its 30 minutes |

The outage of 2 minutes was too short for an alert.

## Collector

Its own counters at the end, from its port 8888:

| | gRPC | HTTP |
|---|---|---|
| Spans accepted | 73 | 3542 |
| Log records accepted | 26 | 3436 |
| Refused or failed | 0 | 0 |

All 3615 spans had gone to Tempo, and 3456 of the 3462 log records to Loki. The last 6 were probably still in the queue; that was not checked.

## Readiness of the GPU worker

`/readyz` was asked once a second in the worker's container. The full log is [`engine-outage.txt`](telemetry/engine-outage.txt).

| UTC | What happened |
|---|---|
| 20:29 to 21:16 | No vLLM. `/readyz` answers 503 with `engine` as `unavailable`. Five jobs wait for the parse stage; the worker takes none |
| 21:16:05 | vLLM is started |
| 21:18:08 | `/readyz` answers 200. The worker reads the waiting jobs, one after the other |
| 21:20:04 | vLLM is stopped, during a document of ten pages |
| 21:20:06 | `/readyz` answers 503 |
| 21:20:08 | The document's job waits for the engine, with 2 pages done |
| 21:20:06 | A new job is submitted. It is not taken: its trace shows 1 min 57 s in the queue |
| 21:21:07 | vLLM is started again |
| 21:22:01 | `/readyz` answers 200, and both jobs go on by themselves |
| 21:24:09 | The document is complete. It kept its 2 pages |

In Prometheus, `ocrd_dependency_up{dependency="engine"}` went to 1, 0 and 1 with the scrapes at 21:18:30, 21:20:30 and 21:22:15.

## Dashboards

Grafana loaded the three dashboards and the datasources, and `dashboards.py` ran every query without an error. In the browser, all three dashboards showed plausible values, among them the row of the MCP server, which no running Grafana had shown before. "Workers busy", also new, returned its three series, but its graph was not looked at.

- **vLLM and GPU panels show real values.** The names of vLLM 0.19.0 and dcgm-exporter 4.10.0 are right. GPU memory followed vLLM's stop and start (7.0 GB at most, with all programs), and power went up to 64 W.
- **"Utilization" stayed at 0 %** in every sample, although vLLM worked. `nvidia-smi` on Windows also said 0 %. vLLM worked only for moments, so this may be true, or a limit of WSL. It says nothing about Linux.
- **"KV cache in use" and "Preemptions" stayed at about 0**, because the load was small.
- "Failures" and "Storage errors" showed no bar for a single first failure, as [the README](../../../observability/README.md#reading-the-dashboards) says. The counters had it.

**Without internet:** a second Grafana that could not resolve outside names ran all queries, and one dashboard was opened in the browser. Grafana 13 tries to download plugins at every start and logs an error for each. It does not need them: the image contains those for Prometheus, Tempo and Loki.

## Not shown

- Lost outputs in the panel "Failures": no output failed, so that query only ran without a result.
- A webhook, and the web UI under load: nobody opened its pages in this run.
- Authentication or TLS between the services and the monitoring.
- Several workers of one kind, and days of operation.

At the first start, Docker Desktop published no ports for some containers, among them those of the API and the MCP server. They had them after a restart, and it did not happen again. The cause was not looked for.
