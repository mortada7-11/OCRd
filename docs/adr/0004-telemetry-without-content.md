# 0004: Telemetry that cannot hold document content

- Status: Accepted
- Date: 2026-12-22

## Context

Operators need traces, logs and metrics from every service: the API, the workers, the web UI and the MCP server. The service handles private documents, and its telemetry goes to systems with other readers and longer retention than the 7 days a document may be kept. So telemetry must not hold document content, personal data, secrets or presigned URLs.

Content gets into telemetry mostly by accident, through text that nobody wrote for the log. Validation errors quote the values they refuse, libraries log what they were working on, and automatic instrumentation records URLs, client addresses and exception messages. FastAPI instruments itself once a tracer provider is set, exception messages included.

## Decision

1. **We instrument the service ourselves.** Automatic instrumentation is not used, and what FastAPI and the MCP SDK bring along is turned off. The SDK's spans would hold error messages, and whatever name a client gives a tool. Spans carry only the attributes in `names.py`, and an error is recorded as its code or class.
2. **Logs let through what is known to be safe.** Only listed fields are written. An exception's message is written only for listed classes, which are about servers and settings. Messages of other libraries are withheld, with the place in the code instead. Patterns that remove secrets are a second line of defence.
3. **The trace travels on the job's row**, as a W3C `traceparent`, not in the queue. The queue may lose and repeat entries, and webhooks do not pass through it.
4. **Names are an interface.** Dashboards and alerts depend on the names of metrics, labels, log fields and spans. They are defined in `src/ocrd_v2/telemetry/` and documented in `observability/telemetry.md`. Tests pin those of the metrics, and keep the documentation, dashboards and alerts in step with the code.
5. **Metric labels come from fixed lists.** Per-key detail is in the logs, under the key prefix (ADR 0001).
6. **Readiness decides what a worker takes.** Jobs stay queued while a dependency of their stage is down, instead of failing one after the other. A job that is running when the engine or LibreOffice goes down waits for up to an hour in total. It fails when the engine goes down for the third time while it reads the job's document. Nobody can tell from one outage whether the document caused it, and one that does could bring the engine down for the whole hour. Each time also interrupts every other job on that server, whereas a third outage by chance costs one job. Losing LibreOffice does not count: each conversion has a LibreOffice of its own, so it harms no other job.

## Consequences

- Some errors are harder to diagnose, because the message is missing. The class, the traceback and the field that failed validation are still logged.
- A new error class or library is withheld until someone lists it. That is the safe direction to be wrong in.
- Failed sign-ins to the web UI are logged without the address they came from. The web UI slows down guessing by address itself, and a reverse proxy's log has the addresses for whoever wants to block them.
- New calls to outside systems get no spans unless we add them.
- A CPU worker without LibreOffice takes no documents unless `OCRD_OFFICE_CONVERSION=optional` says that this is intended.
