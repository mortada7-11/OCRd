# Validation of release 0.1.0 in the Compose stack

Measured on 2026-12-25 for ticket 23, with real OCR. The scores of the OCR and the checks of the PDFs are in [`../release/`](../release/README.md); this page has the load, the soaks and the outage of vLLM.

- **The soak of one hour with real OCR passed**, and so did 15 minutes with the CUDA image: no container restarted, ran out of memory or kept growing by the rule of the script.
- **It took a fix.** In the first soak the memory of the API kept growing. `compose.yaml` now prevents that; the images did not change.
- Scaling, order, limits, reuse and expiry hold under load with real OCR.
- The GPU worker recovers by itself from an outage of vLLM.

## What ran

| | |
|---|---|
| Images | `ocrd-v2/*:dbe703d`, built from commit `dbe703d`, the CUDA one too. Later commits change nothing that goes into an image |
| Machine | RTX 5090 (32 GB), Windows 11, Docker Desktop on WSL 2, 24 cores. Shared: other GPU programs held 11.4 GB, and other containers ran all the time |
| Stack | `compose.yaml` with PostgreSQL, Valkey, RustFS and vLLM 0.19.0, one worker of each role unless it says otherwise. vLLM's share: 0.3 and 0.2 with the default image, 0.135 with `compose.cuda.yaml` |
| Smoke test | Passed on both images: with the default one in 2 s for the Word document and 15 s for the scan |

## Load, with the CUDA image

`load_test.py all`: every check passed. Peak of the GPU's memory with four GPU workers: 26,099 MiB, other programs included.

| What | Result |
|---|---|
| **Scaling:** 16 documents of ten pages, five outputs each | 138.3 s with one worker of each role, 89.1 s with two, 58.6 s with four: 4164, 6464 and 9825 pages an hour. All 48 jobs completed, with the same text for each number of workers |
| **Caps:** 25 simultaneous jobs from keys with caps of 2, 4 and 8, each with one free slot | 3 accepted, 22 refused |
| The same keys, submitting for 15 s from more clients than slots | At most 2, 4 and 8 unfinished jobs |
| **Order** of 11 jobs of three keys | Exactly that of submission with one worker of each role; with four, a job started at most 0.001 s before an earlier one |
| **Limits** | 30 of 100 requests allowed with 30 a minute; file size, pages and storage refused as they should be |
| **Reuse:** the same document from 9 keys | 8 jobs completed at once; 5 artifact files for all 9, gone with the last job |
| **Expiry:** 100 jobs while 4 others ran | Rows gone after 19 s, 600 files deleted, no deletion failed, the 4 jobs completed |

## Soaks

Each round has reuse, order, caps, limits and eight documents of ten pages, all with new names. The memory is what each container holds at rest between pages, without the page cache, as the median of each quarter of the run.

| Container | Limit, MiB | CUDA, 15 minutes | Default image, 60 minutes |
|---|---:|---|---|
| `api` | 4096 | 116, 121, 118, 116; peak 173 | 118, 121, 124, 127; peak 131 |
| `cpu-worker` | 8192 | 219, 272, 277, 279; peak 306 | 218, 239, 248, 257; peak 278 |
| `gpu-worker` | 10240 | 2499, 2441, 2441, 2456; peak 2656 | 1215, 1176, 1188, 1204; peak 2634 |
| `mcp` | 1024 | 66, 66, 66, 66; peak 66 | 66, 66, 66, 66; peak 70 |
| `postgres` | 1024 | 48, 50, 50, 50; peak 67 | 49, 49, 51, 51; peak 59 |
| `rustfs` | 2048 | 120, 155, 157, 159; peak 185 | 110, 111, 112, 121; peak 164 |
| `valkey` | 512 | 3, 3, 3, 3; peak 3 | 3, 3, 3, 3; peak 5 |
| `vllm` | 24576 | 3554, 3554, 3554, 3554; peak 3554 | 3586, 3586, 3586, 3586; peak 3586 |
| `web` | 1536 | 45, 45, 45, 45; peak 50 | 45, 45, 45, 45; peak 48 |

- **One hour, default image** (21:57 to 22:57 UTC): 3 rounds, about 270 pages with OCR, every check passed. A trial of `dedupe`, `fifo` and `limits` passed before it, with four workers of each role in `fifo`: a job started at most 0.024 s before an earlier one.
- **15 minutes, CUDA image:** 8 rounds, about 720 pages with OCR, every check passed.
- **The CPU worker still grew slowly:** by 18 MiB in the last half hour, from 239 to 257 MiB. That is less than the script counts as growth. If it never levelled off, the limit of 8 GB would be reached after about nine days; an hour cannot tell.
- At most 431 connections of the PC were in TIME_WAIT.

The numbers are in [`raw/release-0.1.0/`](raw/release-0.1.0/).

## Defect: the memory of the API grew under load

The first soak with the CUDA image failed: the API held 274, 284, 299 and 315 MiB in the quarters of 15 minutes, and would have reached its 4 GB within three days if it had gone on. It grew only while many clients submitted at once.

- **Cause:** glibc gives each thread an arena of its own and keeps there what the thread frees. The API's threads come and go with the load. It is the [defect of the GPU workers](rtx-5090-32gb.md#defect-the-memory-of-a-gpu-worker-grew-with-every-page) again.
- **Shown by** two fresh containers with the same traffic at the same time, about 2100 rounds of upload, list and submit in seven bursts. MiB after each burst:

  | | 1 | 2 | 3 | 4 | 5 | 6 | 7 |
  |---|---:|---:|---:|---:|---:|---:|---:|
  | As it was | 198 | 223 | 230 | 232 | 237 | 239 | 241 |
  | `MALLOC_ARENA_MAX=2` | 127 | 128 | 130 | 130 | 130 | 130 | 130 |

- **Fixed** in `compose.yaml`, which now sets `MALLOC_ARENA_MAX=2` for the API too. The images did not change. The soaks in the table above ran with it. The load run with four workers, the scores, the PDF checks, `tests_gpu/` and the outage ran before it; the smoke test was repeated on both images.
- **Not known:** whether the memory would have levelled off by itself below the limit. No API was ever killed.

## Outage of vLLM

[Ticket 33](telemetry-rtx-5090.md#readiness-of-the-gpu-worker) ran this on images without the fix of ticket 39. Repeated with [`engine-outage.sh`](telemetry/engine-outage.sh) and the default image, the worker again recovered by itself. [The log](telemetry/engine-outage-0.1.0.txt):

| UTC | What happened |
|---|---|
| 20:24:07 | No vLLM: `/readyz` answers 503, and four jobs wait for the engine |
| 20:24:12 | vLLM is started; the worker is ready at 20:26:19 and reads them |
| 20:27:52 | vLLM is stopped, during a document of ten pages |
| 20:27:58 | `/readyz` answers 503; it took 2 s in ticket 33. At 20:28:01 the document waits, with 2 pages done |
| 20:28:54 | vLLM is started again |
| 20:29:47 | `/readyz` answers 200, and the document goes on by itself |
| 20:32:08 | The document is complete. It kept its 2 pages |

The job that was submitted while vLLM was down completed too. The log lacks that, because `watch.py` broke off at its end: it waited for a process in a container, whose clock was 6 % slower than that of Windows. That is fixed, and the job's state was asked for separately.

## Not shown

- **Days of operation.** In an hour the script finds growth of about 150 MiB an hour in a GPU worker, or 50 in a small service, but nothing slower.
- A card with 8 GB, a host without Windows, and more than one GPU.
- vLLM's use of the GPU: `nvidia-smi` always said 0 % here.
- Scaling with the default image: only its memory, order, limits and reuse were tested.
