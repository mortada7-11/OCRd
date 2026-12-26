# 0005: Fixed expiry times, and deleting files before rows

- Status: Accepted
- Date: 2026-12-22

## Context

No stored object may outlive 7 days, clients can delete a job at any time, and a job can be running, or its storage unavailable, when that happens. Deleting touches two systems, the database and object storage, which cannot change together. ADR 0001 decided that expiry times are fixed and that shared objects never live longer than their original.

## Decision

1. **`expires_at` is stored when something is created and never moved later.** `CACHE_TTL_DAYS` only applies to what is created afterwards. The API decides it; workers copy the job's time to its artifacts.
2. **A job never outlasts its source.** It expires after the retention time or with its source, whichever is first. Parsing a document again on day 6 gives results that last one day. The alternative, letting results outlive the document, would keep its text for up to 14 days after the upload.
3. **What has expired does not exist for clients**, even before it is deleted. An hourly deletion is then precise enough. Workers follow the same rule: an expired job is not run, not announced to its webhook, and does not count as a concurrent job.
4. **A source is deleted with its last job**, when a client deletes that. Clients have no other way to delete a document, and one that stayed behind would keep counting against the quota. (Ticket 28: clients can now delete a source that has no jobs. One that has jobs is still deleted only with the last, so that no job loses its document. Ticket 36: a job that expires no longer takes its source with it. It can expire first, because `CACHE_TTL_DAYS` was lowered or it reuses an older result, and the source would then be gone before the `expires_at` that its upload answered with.)
5. **Deleting is expiring early.** The job expires in the database first, which hides it and takes it from its worker. Then its files are deleted, then its rows. A failure at any point leaves a row that garbage collection finds, so nothing is forgotten and no transaction waits for storage. Deleted rows get an expiry time long past instead of the current time, because a simultaneous submission may have read the clock just before. (Ticket 28: this also holds for an upload that a client deletes. It has no `expires_at`, so its creation time is moved instead. If its row were only deleted together with its files, a transfer that ends just before the commit would still see it, and leave a file that nothing counts.) An upload that expired by itself goes the same way: a finalize that began in time must not record a source after its files were deleted.
6. **CPU workers collect garbage**, from a thread, as they deliver webhooks. There is no extra process to run or to forget. Collections need no coordination: every step can be repeated.
7. **Files without a row are swept by age**: 7 days, or one day in quarantine. Only files whose names have the form of the service's own keys are swept, because an operator may choose a directory or bucket that is already in use. The S3 lifecycle rules are a second, independent limit.
8. **A missing lifecycle rule is a warning, not a startup error.** The service enforces retention without it, and some S3-compatible servers have no lifecycle rules.

## Consequences

- Submitting a document again after deleting its only job needs a new upload.
- The `parse` scope is enough to delete uploads and sources without jobs: a key can undo what it uploaded. Everything that has been submitted needs `delete`.
- What has expired or was deleted no longer counts against the quota, even if its files could not be deleted yet: the key can do nothing about them. An upload is different. It counts until its content is deleted, which every new upload or job of the key tries again.
- A presigned URL can store its content after the upload was deleted, or after its source was: the URL works for two minutes, and a transfer that began in time may end much later. The upload therefore records until when that can happen (`presigned_until`), which is one hour after its last URL ends. A deleted upload counts until then. Its content is deleted once more at the end, and its row last. An hour is how often garbage is collected, and enough for the largest file (256 MiB) at 600 kbit/s. It also covers a storage server whose clock is behind that of the service (ticket 36 measured up to 4 seconds in a container).
- The price is paid by keys that use presigned URLs and delete documents soon: each one counts for up to 62 minutes after its URL was requested. It counts with its declared size, which is all that the URL can store. Uploads that went through the API free their room at once.
- Three gaps remain. Two last for up to a day, until the file is swept: a transfer that takes longer than that hour, and a second copy of a document that was finalized and still counts, which a URL can store. The third begins when a source is deleted, but its file cannot be, for example because storage is down. The source then no longer counts, and its upload counts again only once a collection has deleted the source, about an hour later if storage works by then. What a URL of that upload stores meanwhile counts for nothing.
- An admin who deletes the last job of another key's source deletes that source.
- Files that expired stay on disk for up to about an hour, or longer while no CPU worker runs. With S3, the lifecycle rules then apply.
- Every hour, each CPU worker lists all stored objects.
- Nobody notices by themselves that nothing is deleted any more. Two metrics show it: failed deletions, and the time of the last collection without a failure.
