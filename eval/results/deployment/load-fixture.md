# Load on the Compose stack with the fixture engine

Measured on 2026-12-25 with [`tools/load/load_test.py`](../../../tools/load/load_test.py) for ticket 23. **Every check passed.** The numbers are in [`raw/load-fixture/`](raw/load-fixture/).

**What it does not show:** the fixture engine makes its text up, so nothing here says anything about OCR, its speed or the memory of real GPU workers. The soak took three minutes and only tried the script out. The script has since got a stricter rule for memory, without the page cache, and judges nothing in less than about ten minutes. The runs with real OCR, among them one of an hour, are in [the validation of release 0.1.0](release-0.1.0.md).

## The stack

`compose.yaml` with `compose.fixture.yaml`: PostgreSQL, Valkey and RustFS, with the images of commit `2066fb9`, which have none of the later changes of tickets 22, 23 and 40. Each worker has 2 CPUs at most (`gpu-worker`: 4). Docker Desktop on WSL 2, on a machine with 24 cores that other containers also used.

## Results

| What | Result |
|---|---|
| **Scaling:** 16 documents of ten pages, five outputs each | 100.6 s with one worker of each role, 52.5 s with two, 24.5 s with four. All 48 jobs completed, with the same text |
| **Caps:** 25 simultaneous jobs from keys with caps of 2, 4 and 8, each with one free slot | 3 accepted, 22 refused with `too_many_concurrent_jobs` |
| The same keys, submitting for 15 s from more clients than slots | At most 2, 4 and 8 unfinished jobs, seen by polling every 0.1 s |
| **Order:** 11 jobs of three keys, queued in turns | One worker of each role: started and read exactly in that order. Four of each: a job started at most 0.03 s before an earlier one |
| **Request rate:** 100 requests at once with 30 a minute | 30 allowed, 70 refused with `rate_limited` and `Retry-After` |
| **Storage:** 8 simultaneous uploads with room for 3 | 3 stored, 5 refused with `storage_quota_exceeded` |
| File size and pages over the key's limit | `file_too_large`, and a job that failed with `too_many_pages` |
| **Reuse:** the same document from 9 keys | 8 jobs completed at once from the first result; 5 artifact files for all 9 jobs |
| Deleting these jobs one by one, the original first | The others kept their files each time; after the last, no file was left |
| **Expiry:** 100 jobs made to expire while 4 others ran | Rows gone 19 s after the restart of the CPU worker began; 600 files deleted, no deletion failed, and the other 4 jobs completed |
| **Soak**, 3 minutes, 2 rounds | No container restarted, ran out of memory or kept growing |

## A fault of the script, not of the service

An earlier trial opened a new connection for every request and used up the 16,384 outgoing ports of Windows after about five minutes. The script now shares its connections, and stops when more than 3,000 are in TIME_WAIT. In the trial after that there were 467 at most, a number that levelled off after two minutes.
