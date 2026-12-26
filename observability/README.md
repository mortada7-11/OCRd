# Monitoring OCRd with Prometheus, Tempo, Loki and Grafana

These files connect OCRd to a monitoring stack that you run elsewhere. OCRd does not install or start any part of that stack.

| File | What it is |
|---|---|
| [telemetry.md](telemetry.md) | The names of all metrics, log fields and spans, and the rules for labels. |
| `prometheus/prometheus.yml` | Example: scrapes the API, the workers, the web UI, the MCP server, vLLM and the GPUs. |
| `prometheus/ocrd-alerts.yml` | [Alerts](#alerts), with their tests in `ocrd-alerts.test.yml`. |
| `otel-collector/config.yaml` | Example: takes traces and logs over OTLP, and passes them to Tempo and Loki. |
| `grafana/provisioning/` | The datasources, and the provider that loads the dashboards. |
| `grafana/dashboards/` | The dashboards: overview, workers and GPU, API keys and limits. |

Metrics go straight from the services to Prometheus. Traces and logs go through the Collector.

## Set it up

1. **Services.** Set these for the API, every worker, the web UI and the MCP server:

   ```bash
   OCRD_ENVIRONMENT=production
   OTEL_EXPORTER_OTLP_ENDPOINT=http://<collector>:4318
   ```

   Start the workers with `--http-host 0.0.0.0`, or Prometheus cannot reach them from another host or container. `/metrics` needs no key, so keep these ports on an internal network.

   In the Docker Compose deployment, set the variables in `deploy/.env`. Its workers already listen on all addresses, but need [a way out](../docs/deployment.md#webhooks-and-telemetry) to a Collector on another host.
2. **Collector.** Replace the Tempo and Loki endpoints in `otel-collector/config.yaml`. **Its ports 4317, 4318 and 13133 listen on all addresses, without authentication or encryption.** Anyone who reaches the first two can write false traces and logs, so keep them on an internal network and do not publish them on the host. Behind a network that you do not trust, set up [TLS and authentication](https://opentelemetry.io/docs/security/config-best-practices/) in the Collector. It uses the exporter names `otlp_grpc` and `otlp_http`; older Collectors call them `otlp` and `otlphttp`.
3. **Prometheus.** `prometheus/prometheus.yml` has the service names and ports of the Docker Compose deployment in `deploy/`, and works as it is if Prometheus is on the networks `public`, `backend` and `inference`. Otherwise replace the targets, or copy its jobs into your own configuration. Keep the job names, because the dashboards and alerts use them. Remove `ocrd-web`, `ocrd-mcp` or `ocrd-gpu` if you do not run the web UI, the MCP server or dcgm-exporter. Start Prometheus with `--enable-feature=exemplar-storage`, or the graphs have no links to traces.
4. **Grafana.** Replace the URLs in `grafana/provisioning/datasources/ocrd.yaml`. Then copy:
   - `grafana/provisioning/` to `/etc/grafana/provisioning/`
   - `grafana/dashboards/` to `/var/lib/grafana/dashboards/ocrd-v2/`

Nothing here is downloaded at run time, so it also works without internet access. Grafana 13 itself tries to download plugins when it starts, and logs errors if it cannot. The dashboards do not need them.

**If your Grafana already has these datasources**, leave out `datasources/ocrd.yaml`. The dashboards find their datasources by the UIDs `prometheus`, `tempo` and `loki`. If yours have other UIDs, replace the values of `"uid"` in the three JSON files. To link metrics, traces and logs, copy the `jsonData` settings too.

**Send the logs over OTLP.** The dashboards look for the fields where Loki puts those of OTLP logs, in structured metadata. If you collect stderr instead, add `| json` to the queries, and set the label `service_name` from the field `service`.

## Reading the dashboards

- The dots on the graphs of durations are exemplars. Click one to open its trace, and a span to see its log lines.
- Counts are estimates: Prometheus extrapolates between scrapes, so 2 failures can show as 2.3. It also misses the very first event of a new combination of labels. The logs are exact.
- The metrics never say which API key did something. The last row of the API keys dashboard shows that, from the logs. Type a key prefix at the top to see only that key.
- The panels for vLLM and the GPUs are empty without the scrape jobs `ocrd-vllm` and `ocrd-gpu`.

## Alerts

| Alert | Meaning |
|---|---|
| `OcrdTargetDown` | A process of the API, the workers, the web UI or the MCP server cannot be scraped. Of several workers behind one DNS name, one that stops is no longer a target and raises no alert: see "Workers running" on the dashboard. |
| `OcrdDependencyDown` | A process cannot use the database, the queue, storage, LibreOffice or the OCR engine. |
| `OcrdNoEngineWorker` | No GPU worker is running, so no document is parsed. Jobs do not fail because of that: they wait until one runs, or until they expire. |
| `OcrdQueueStuck` | Jobs wait for a stage, but no worker makes progress with it. It fires 30 minutes after the first job began to wait, or an hour after the last progress, whichever is later. Progress is a job that completed the stage. For `parse`, so is every page that was read, because one document can take hours. In an outage of the engine it follows `OcrdDependencyDown`, which comes after five minutes. |
| `OcrdJobsFailing` | Jobs fail through a fault of the service, not of the document. |
| `OcrdOutputsFailing` | Jobs lose an output through a fault of the service. They end as `partially_completed`, or as `failed` if nothing else was produced. |
| `OcrdPagesFailing` | Jobs lose pages because the OCR engine fails on them. They end as `partially_completed`, or as `failed` if nothing else was read. |
| `OcrdJobsExpiring` | Jobs expired before they were finished, also while no CPU worker ran. It can also fire for an hour when Prometheus first scrapes a worker that had counted such jobs before. |
| `OcrdRequestsFailing` | The API, the web UI or the MCP server answers more than 5% of its requests with 5xx, or cuts them off. |
| `OcrdToolCallsFailing` | More than 5% of the agents' tool calls fail because the API or the MCP server does. Calls that are refused do not count. |
| `OcrdDeletionFailing`, `OcrdDeletionLate`, `OcrdDeletionNotRunning` | Expired documents may still be there. |

## Changing these files

`tests/test_observability.py` fails when a query uses a metric, label, log field or span that does not exist, when a metric is on no dashboard, when a query about requests does not tell the services apart, when a service is not scraped, and when [telemetry.md](telemetry.md) differs from the code.

To change a dashboard, edit it in Grafana, copy its JSON model over the file, and set `"id"` to `null`.

The tests run the first two of these commands where `promtool` is installed, as in the [development environment](../eval/agents/dev-environment.md) on Linux, and skip them elsewhere. After changing a configuration, run them from this directory:

```bash
docker run --rm -v "$PWD/prometheus:/c:ro" -w /c --entrypoint promtool prom/prometheus:v3.17.0 check config prometheus.yml
docker run --rm -v "$PWD/prometheus:/c:ro" -w /c --entrypoint promtool prom/prometheus:v3.17.0 test rules ocrd-alerts.test.yml
docker run --rm -v "$PWD/otel-collector:/c:ro" otel/opentelemetry-collector-contrib:0.167.0 validate --config=/c/config.yaml
```

On 2026-12-24 all of these files ran unchanged with the Compose deployment, vLLM 0.19.0 on a GPU, Prometheus 3.17.0, Collector 0.167.0, Tempo 3.1.2, Loki 3.7.11, Grafana 13.4.1 and dcgm-exporter 4.10.0. The [report](../eval/results/deployment/telemetry-rtx-5090.md) has the commands, the results and what was not tried.
