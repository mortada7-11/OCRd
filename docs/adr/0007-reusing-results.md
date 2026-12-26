# 0007: Reusing results, and idempotency keys

- Status: Accepted
- Date: 2026-12-23

## Context

ADR 0001 decided that completed results are reused across keys by `(sha256, pipeline_version, options)`, that jobs then share stored files, and that a file's expiry never moves. The API answers a submission, but only the GPU workers know which engine they run. Files are deleted outside the database (ADR 0005), so a file must not be deleted while a submission is starting to share it.

## Decision

1. **Reuse happens when a job is submitted.** The job is completed in the answer, and never waits in a queue. Two identical jobs that are both unfinished both run.
2. **GPU workers announce the pipeline version**: the release, the engine's name and the engine's `version`. It is kept in the `pipeline` table. A job records the version it was parsed with, and only results of the version announced last are reused. Workers repeat the announcement every 30 seconds, so after a rolling upgrade the version that stays wins. Results of an engine without a version are never reused, and neither are those of a job whose stages were run by different releases: the job records which release ingested it, and the later stages compare that with their own.
3. **What a result shows of the file name is part of the options.** The JSON holds the name, and the searchable PDF has it as its title. A job with one of these outputs only reuses a result for the same file name; otherwise one key would read another key's file names. For other outputs only the extension counts, because a wrong one causes a warning.
4. **Every job has its own `artifacts` rows.** `object_id` names the stored file, and jobs that share it have the same one. Each row carries the file's fixed `expires_at`. A reusing job expires with the file, or with its own source if that is sooner.
5. **No reference count, and no lock on the file.** A submission locks the job whose result it reuses (`FOR SHARE`) until its own rows are committed. A deletion first lets its rows expire, which waits for that lock, and only then looks for other rows that still need the file. If the last jobs of a file are deleted simultaneously, at least one of them finds it unused; deleting it twice does no harm.
6. **Idempotency keys belong to an API key and live as long as their job.** Submissions of one API key already wait for each other, so a retry always finds the original. The retry is compared with the job itself, not with a stored copy of the request. Its source may be another one with the same content and file name, because a client that repeats everything also repeats the upload. A cancelled job is returned as it is; a deleted or expired one is not returned.

## Consequences

- A reused result can expire soon after it was submitted. Its source stays until its own expiry time (since ticket 36), so the document can be submitted again.
- A key can tell from an immediate result that someone in the workspace parsed the same document in the last 7 days. ADR 0001 accepts that keys share the cache.
- **A change that alters results must change the release version** (`ocrd_v2.__version__`) or the engine's `version`. Otherwise results from before it are reused for up to 7 days. The one exception is the device of the layout and overlay models: it can change a letter, and results are reused all the same ([ADR 0002, amendment of 2026-12-25](0002-phase-0-engine-overlay-choice.md#amendment-2026-12-25-a-cuda-image-and-the-cpu-stays-the-default)).
- A retry that names another webhook secret is not refused, because the original secret may already be erased. The original one stays in use.
- A key whose page limit is lower than the pages of a result does not reuse it: its job runs, and fails as it would have.
- A retry that uploaded the document again leaves a second source, which counts against the quota until it expires or the client deletes it. The service does not delete it: if the answer to that retry is lost too, the next one names this source again, and would be refused.
- A reused result needs no free job slot, but does need room in the storage quota.
- A presigned download that was issued before its job was deleted can work for up to 5 more minutes if another job shares the file. Storage cannot revoke it, and it shows its holder nothing that they could not already download.
