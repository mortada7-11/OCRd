# 0001: Single-workspace deployment with scoped API keys

- Status: Accepted
- Date: 2026-12-20

## Context

The original specification called for multi-tenancy, tenant administration, human user accounts and roles, optional OIDC, an audit log, per-tenant quotas, fair round-robin GPU scheduling, and cross-tenant isolation. That is substantial operational and schema surface for a self-hosted document parsing service whose immediate users are humans via a minimal UI, applications via a REST API, and agents via MCP.

The real need is to authenticate callers, constrain how much service each credential can consume, and keep one deployment's jobs and documents from accidentally leaking between applications.

## Decision

1. **One workspace per installation.** No tenant entity, no `tenant_id` columns, no tenant administration API, no cross-tenant 404 machinery.
2. **Named API keys with scopes.** Keys are stored hashed with a non-secret prefix for lookup/display. Scopes are `parse`, `read`, `delete`, and `admin`; `admin` implies all scopes and can manage keys. One bootstrap admin key is seeded from environment configuration (or an operator CLI command). Keys are never hard-deleted: revocation blocks authentication immediately while retaining the key row and its owned jobs until normal expiry.
3. **Key-owned jobs.** A job belongs to the API key that created it. Keys with read/delete scopes act only on their own jobs; admin-scoped keys see and manage all jobs. Accessing another key's job returns 404. Jobs created through the web UI are owned by the admin identity. (Ticket 12: that identity is the admin key the UI service holds, so every job is owned by an API key.)
4. **Per-key limits with global defaults.** Request rate, max upload size, max pages/document, concurrent jobs, and storage quota (logical bytes referenced by the key's live jobs) are configured as environment defaults and maximums, with per-key overrides within the maximum. Enforcement uses Redis token buckets/counters. There is no pages/day quota and no billing/usage accounting. (Ticket 13: only the request rate is kept in Redis. Concurrent jobs and storage are counted from the records in the database, which stay exact when Redis loses its data. The storage quota covers all of the key's files on the server, each counted once, including uploads without a job. Requests without a valid key are limited per client address.)
5. **FIFO queue with per-key concurrency cap.** The GPU queue is FIFO; a per-key concurrent-job cap prevents one key from flooding workers. No round-robin scheduler. (Ticket 13: the cap counts queued and running jobs, and a submission over it is refused.)
6. **Workspace-wide dedupe with fixed-expiry shared objects.** Completed results are reused across keys by `(sha256, pipeline_version, options)`. Stored objects keep a fixed `created_at`/`expires_at` set at creation (never extended beyond the 7-day hard maximum). A deduped job has its own record and artifact references, shares the stored object, surfaces the object's original `expires_at`, and charges the referenced logical bytes against the reusing key's storage quota. Deleting a job removes its references; unreferenced objects are purged immediately and objects are purged at `expires_at` regardless of later references. (Ticket 16: [ADR 0007](0007-reusing-results.md) says how, and why the options include the file name for some outputs.)
7. **Single web admin.** The minimal web UI is protected by one environment-configured admin login; no user table, roles, or OIDC.
8. **No audit log.** Structured logs with key prefixes capture key and job activity; no audit table or audit API.
9. **Observability positioning.** Prometheus labels stay bounded with aggregate rate-limit/quota rejection metrics and no job/document/API-key IDs or secrets. Per-key detail lives in structured logs via the non-secret key prefix. The Grafana provisioning package ships overview, workers/GPU, and API-keys-and-limits dashboards instead of a tenancy dashboard.

## Consequences

- **Simpler schema and API surface:** no tenant scoping on every query, no tenant/user/role/audit tables or endpoints; single-workspace entities and key ownership instead.
- **Isolation is capability-based, not tenant-based:** any key with read scope can read its own jobs; admin keys see everything. Applications using separate keys do not see each other's jobs, but they share the workspace's dedupe cache and can reuse objects via identical content. They cannot list or download another key's job.
- **Shared-object lifetime is a deliberate tradeoff:** a later deduped job may receive a shorter remaining retention window because the object keeps its original `expires_at`. This strictly enforces the 7-day retention invariant without duplicating storage.
- **Adding multi-tenancy later** would require a new decision and schema/API migration; it is intentionally out of scope until a concrete need arises.
- The specification has been revised to reflect these decisions; no tenant/user/role/OIDC/audit/fair-scheduling requirements remain.
