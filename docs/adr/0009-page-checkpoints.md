# 0009: Checkpoints of a parse, one object for each page

- Status: Accepted
- Date: 2026-12-23

## Context

Reading a document can take hours, and a crash, an engine outage or a restarted worker used to throw all of it away. A worker that seems dead can still be running, so two workers can write at the same time. The engine's version leaves out tuning such as the number of threads, but the canonical document records it.

## Decision

1. **A checkpoint is the engine's result for one page**, unchanged. A resumed parse puts the document together from results in the same way as an uninterrupted one, so languages, warnings and text lines come out the same. Pages that were blank or had native text need no checkpoint.
2. **Checkpoints are objects in storage**, one for each page, under `work/checkpoints/`. They hold document content, which stays out of the database.
3. **Every attempt has keys of its own**, like the other things that stages pass on. An attempt reads the checkpoints of all attempts and writes only its own.
4. **Each checkpoint names its [pipeline version](../../GLOSSARY.md#pipeline-version)**, and others are ignored. An engine that does not say its version makes no checkpoints.
5. **The engine's metadata must match as well.** What the engine is configured as now shows only in the next page that it reads. If that differs from the checkpoints in use, the document starts again without them. The new page is kept, so it is not read twice.
6. **Pages that the engine failed on have no checkpoint** and are read again. The failure may have been the first sign of the outage that interrupted the parse, and before checkpoints a new attempt gave such pages another chance too.
7. **A job's checkpoints are deleted by listing them.** The database does not record them, so nothing can be missed, and no schema change was needed. They stay until the job ends, like the page images, so that the GPU worker does not spend time on deleting.
8. **A worker that loses its claim deletes the job's work objects only if the job has ended.** Until then it leaves everything, also what it stored too late: whoever ends the job deletes that. It used to delete the one object that it stored last. That was wrong when it had lost the claim to itself, because the database had committed the end of the stage and only the answer was lost: the next stage needed that object.

## Consequences

- An attempt is still used up by a crash or an unexpected error, but it only has to read the pages that are missing.
- If a checkpoint cannot be stored, the parse goes on without it.
- Every page costs one more write, and resuming costs one to three reads for each page that was done.
- The bucket needs one more lifecycle rule. The service warns until `ocrd-v2 storage lifecycle --apply` has added it.
- Checkpoints do not count against the storage quota, like the other temporary files of a running job.
