# Load of the Compose deployment on an RTX 3060 Ti (8 GB)

Measured on 2026-12-23 and 24 for ticket 22. What an operator needs from it is in [Minimum requirements](../../../docs/deployment.md#minimum-requirements).

## In short

- **The CPU sets the speed, not the GPU.** One GPU worker reads a page in 24 s. The GPU works for one or two of them. The rest is the overlay model, on 3 to 4 CPU cores.
- **RAM sets how many workers fit.** The stack itself needed up to 6.0 GiB with one GPU worker. Each further one takes up to 3 GiB. Two did not fit into the 7.3 GiB here, and a document failed.
- **vLLM takes 4.3 GiB of GPU memory** with the 8 GB settings, and keeps it. By itself it read the text of about 4 of these pages per second, about a hundred times what one worker sends.
- **A killed worker and a stopped vLLM cost time, but no finished page.**

## What was measured, and on what

| | |
|---|---|
| Machine | Ryzen 7 7800X3D (8 cores, SMT off), 15 GB of RAM, RTX 3060 Ti with 8 GB, SSD |
| System | Windows 11, driver 621.47, Docker Desktop 29.9.3 and Compose 5.7.1 on WSL 2 (kernel 6.18.33). **The virtual machine has 7.3 GiB of RAM, 2 GiB of swap and all 8 cores** |
| Software | The images of commit `b3f2b8f`, vLLM 0.19.0, PaddleOCR-VL-1.8, installed from a bundle. The last smoke run used images with the fix for SIGTERM |
| Settings | The 8 GB defaults: 0.55 of the GPU's memory, 8 sequences, 16,384 tokens. One worker of each role. The GPU worker had 4 cores and 4 threads, and a memory limit of 10 GB at first, 2800 MB in the two runs with an outage, and 3500 MB after that |
| Documents | `eval/corpus/corpus.pdf`: ten generated A4 scans at 150 dpi in French, English and Arabic, one of them blank, with 3 to 8 blocks each. "6 pages" are its first six. All five outputs |

**What else was running:** the Windows desktop with browsers and other programs, which used 1.0 to 1.1 GiB of GPU memory, and Docker's own services. Something on the desktop also kept the GPU at 20 to 25 % and 22 W at its lowest clock (210 MHz) until about 00:16. The GPU was at 3 % and 14 W afterwards, with vLLM still loaded. So the mean GPU load below says little; the samples with a high clock (over 1000 MHz) show the work of vLLM. Another agent ran tests until 23:39. The phases that this affects are marked; the later ones are free of it.

**How:** every 2 s, the cgroup counters of each container and `nvidia-smi`; every 10 s, the host. "Memory" is `anon` + `shmem`, which the kernel cannot take back. The peaks come from `memory.peak`, which misses nothing but also counts file cache. The samples are in [`raw/`](raw/), with the times of the phases ([`phases.txt`](raw/phases.txt), in UTC) and the peaks ([`peaks.txt`](raw/peaks.txt)).

## Phases

Memory in MiB: median / highest sample. "Other" is the sum of the seven other containers. The GPU's memory includes the desktop.

| Phase | Time | Host CPU, mean / max | GPU worker: cores | GPU worker: memory | vLLM: memory | Other: memory | GPU samples over 1000 MHz | GPU memory | Power, mean / max | Highest temperature | Containers' disk, read / written |
|---|---|---|---|---|---|---|---|---|---|---|---|
| First start ¹ | 94 s | 41 / 71 % | 0.1 | 96 / 106 | 1438 / 2589 | 389 / 394 | 10 of 45 | 954 → 5215 | 38 / 181 W | 64 °C | 9.0 GB / 170 MB |
| Idle after the start ¹ | 156 s | 22 / 39 % | 0.0 | 96 / 96 | 2482 / 2812 | 394 / 404 | 0 of 75 | 5213–5381 | 22 / 24 W | 42 °C | 0.7 GB / 0 |
| Smoke 1, first page of a worker ¹ | 55 s | 54 / 97 % | 1.8 | 914 / 2203 | 2732 / 2734 | 443 / 466 | 4 of 27 | 5291–5521 | 27 / 64 W | 33 °C | 3.0 GB / 10 MB |
| Smoke 2 ¹ | 35 s | 40 / 51 % | 2.3 | 1234 / 1763 | 2734 / 2734 | 450 / 455 | 3 of 17 | 5324–5509 | 31 / 64 W | 33 °C | 0.8 GB / 7 MB |
| One document, 6 pages | 151 s | 44 / 70 % | 3.1 | 1481 / 2317 | 2802 / 2803 | 440 / 466 | 7 of 74 | 5393–5425 | 29 / 78 W | 34 °C | 3.0 GB / 13 MB |
| Two documents, two workers | 312 s | 64 / 100 % | 1.8 + 1.0 | 1225 / 2518 and 366 / 2323 | 2803 / 2807 | 497 / 522 | 9 of 109 | 5429–5445 | 29 / 84 W | 34 °C | **31.9 GB** / 26 MB |
| 6 pages, worker killed once | 258 s | 48 / 93 % | 2.2 | 1200 / 2208 | 2803 / 2813 | 475 / 506 | 7 of 127 | 5445–5453 | 26 / 84 W | 31 °C | 4.3 GB / 13 MB |
| vLLM down | 61 s | 18 / 39 % | 0.05 | 1369 / 1462 | – | 479 / 481 | 0 of 30 | 1106 | 13 / 13 W | 30 °C | 0 / 0 |
| Idle, worker just started | 60 s | 6 / 15 % | 0.0 | 93 / 94 | 2692 / 2692 | 495 / 511 | 0 of 30 | 5423 | 22 / 22 W | 28 °C | 0 / 3 MB |
| 10 pages | 215 s | 49 / 73 % | 3.1 | 1478 / 2861 | 2692 / 2695 | 494 / 550 | 10 of 105 | 5423–5441 | 28 / 79 W | 33 °C | 3.1 GB / 25 MB |
| The same 10 pages again | 209 s | 56 / 90 % | 3.1 | 1732 / 2930 | 2695 / 2700 | 553 / 565 | 10 of 103 | 5441–5453 | 29 / 80 W | 32 °C | 3.3 GB / 17 MB |
| 6 pages, 8 cores and threads | 160 s | 77 / 100 % | 5.9 | 1399 / 2680 | 2695 / 2695 | 531 / 560 | 7 of 78 | 5453–5455 | 28 / 78 W | 32 °C | 1.2 GB / 13 MB |
| 6 pages, 2 cores and threads | 182 s | 29 / 49 % | 1.7 | 1372 / 2794 | 2695 / 2695 | 524 / 569 | 9 of 89 | 5455 | 20 / 59 W | 35 °C | 1.5 GB / 14 MB |
| Previews in the web UI ² | 19 s | 22 / 25 % | 0.0 | 1366 / 1367 | 2695 / 2695 | 707 / 1078 | 0 of 10 | 5455 | 13 / 13 W | 31 °C | 0.1 GB / 0 |
| vLLM alone, 1 to 32 regions at once | 140 s | 26 / 66 % | 0.0 | 1422 / 1424 | 2703 / 2727 | 530 / 534 | 63 of 69 | 5455–5463 | 128 / 156 W | 72 °C | 0 / 1 MB |
| Idle after everything | 47 s | 11 / 18 % | 0.0 | 1367 / 1367 | 2726 / 2726 | 528 / 533 | 0 of 24 | 5461–5463 | 14 / 14 W | 42 °C | 0 / 2 MB |

¹ The other agent's tests ran at times: do not use the host's CPU of these rows. ² Too short for a mean; the peak of `web` below is exact.

All containers together held 3.2 GiB when idle with a fresh worker, 4.5 GiB when idle after work, 4.6 to 4.9 GiB while reading, and **6.0 GiB (6164 MiB) at most** with one GPU worker.

### Exact peaks (`memory.peak`, with file cache)

| Container | Highest peak | Default limit | Killed for memory |
|---|---|---|---|
| `vllm` | 4774 MiB, while loading the model | 24 GB | no |
| `gpu-worker` | 3192 MiB, over 20 pages with a limit of 3500 MB | 10 GB | twice with a limit of 2800 MB; five times by the whole VM with two workers |
| `web` | 675 MiB, two previews of a table with 43,000 rows. 181 MiB with ordinary previews, 90 MiB without | 1536 MB | no |
| `cpu-worker` | 492 MiB, with LibreOffice | 8 GB | no |
| `rustfs` | 443 MiB | 2 GB | no |
| `api` | 254 MiB | 4 GB | no |
| `mcp` | 146 MiB, without any tool call | 1 GB | no |
| `postgres` | 142 MiB | 1 GB | no |
| `valkey` | 33 MiB | 512 MB | no |

The documents were small. The API's, the CPU worker's and the MCP server's peaks say nothing about files of 256 MB or 1000 pages.

### Seconds per page

| GPU worker | Pages 2 to 6 | Page 1, with loading the models | CPU time per page |
|---|---|---|---|
| 2 cores, 2 threads | 28.2 s | 36 s | 52 s |
| 4 cores, 4 threads (default) | 24.0 s | 30 s ³ | 78 s |
| 8 cores, 8 threads | 25.0 s | 31 s | 156 s |

³ From the first run of 10 pages. One run each. The pages took between 19 and 31 s; the blank one took no time.

### vLLM alone

The 39 text regions of the ten pages, sent again and again for 30 s, without the layout and overlay models:

| Regions at once | Regions per second | Latency, median / 95 % | As pages of this corpus |
|---|---|---|---|
| 1 | 7.5 | 0.12 / 0.28 s | 1.9 per second |
| 8 | 15.6 | 0.47 / 1.29 s | 4.0 per second |
| 16 | 15.3 | 1.00 / 1.73 s | 3.9 per second |
| 32 | 15.4 | 1.99 / 2.90 s | 3.9 per second |

vLLM reads at most 8 at once (`max-num-seqs`), so more only wait. Its KV cache was never more than 1.4 % full.

## How it behaves

**While a page is read, the load moves from the GPU to the CPU and stays there.** In the two runs of 10 pages, each of the 18 pages with text shows as one burst with a high clock: 16 in a single sample, 2 in two. That is at most 2 to 4 s, at up to 80 W. After that the GPU goes back to 210 MHz, while the worker keeps 3 to 3.6 of its 4 cores busy for about 20 s. The CPU worker, the API, the database, the queue and storage together use less than a tenth of a core meanwhile.

**More cores for one worker do not help.** Eight cores were no faster than four and took twice the CPU time. Two cores took only 18 % longer than four. Per core, small workers therefore do more. This was measured with one worker at a time.

**vLLM takes its GPU memory once.** It grew by 4261 MiB while it started and gave back 4355 MiB when it stopped at the end. In between, the GPU's memory moved by at most 40 MiB from phase to phase, the desktop included. No request loads or removes a model. Loading peaked at 181 W.

**Growth over time: none that matters in this hour, but the runs were too short to rule it out.**
- `vllm` stayed within 50 MiB.
- `gpu-worker` holds 0.1 GiB until its first page, about 1.2 GiB after it, and 1.5 to 1.8 GiB after 10 and 20 pages. On top come peaks of up to 1.5 GiB that last a few seconds.
- `cpu-worker` went from 106 to about 200 MiB over some 50 pages, and back to 182.
- Whether the two workers level off takes a run of hours.

**Two documents at once failed here, for lack of RAM.** With two GPU workers the VM ran out of memory five times, once already during the warm-up. The kernel killed a worker each time.
- One document needed 311 s instead of 150. The other failed after 296 s with `internal_error`, because three attempts had each lost their worker.
- One of the five times the kernel also killed a process outside Docker, the session bus of the WSL user. The limits of the containers add up to far more than the RAM, so they did not prevent this.
- So this is no measurement of throughput with two workers. That stays open.

**What gives way first when memory runs out,** in this order:
1. **File cache.** The containers read 32 GB from the disk in 312 s, ten times as much as one document needs, because the kernel dropped the files of running programs and read them again. The VM also swapped up to 0.7 GB. Containers may not swap, so that was other programs.
2. **Health checks.** Workers logged `The engine did not answer in 5 s`, although vLLM was up.
3. **The biggest process**, a GPU worker. Docker starts it again at once, and its job goes on about a minute later, unless that was the third time.

The CPU limit itself hardly slowed anything: 2.4 s of throttling in 151 s.

**False alarms of the health check also come without a lack of memory.** With one worker and vLLM idle, the same message came about once every few minutes while a page was being read, and was withdrawn after at most 5 s. The check runs in the worker's own process, which is probably too busy to answer; that was not proven here. (Ticket 39 has since proven it and fixed the alarms.) It did not affect any job. `ocrd_dependency_up` shows it as a short outage.

**A killed GPU worker** was back after 7 s. Its job stood still for about a minute, until its claim had expired, and went on at the page that was interrupted. The document took 256 s instead of 150.

**A stopped vLLM** freed 4.3 GiB of GPU memory and 2.7 GiB of RAM. The job showed that it was waiting within 7 s, and the worker used no CPU. vLLM was ready again about 45 s after its start, and the job went on by itself. In this run the worker was also killed twice by its limit of 2800 MB, so its total of 403 s says nothing about the outage alone.

**Starting** took 95 s the first time and 70 s with the files in the cache. vLLM decides that: checking and reading the weights, then 25 s of compiling and warming up. The GPU worker loads its models with its first page, which takes about 6 s more.

## What follows for the size of a machine

**Measured here**

- GPU memory: 4.3 GiB for vLLM, on a card with 8 GB that also drove a desktop.
- RAM: 6.0 GiB for all containers with one GPU worker, without file cache and without the system. It ran in 7.3 GiB, with 0.3 GiB left at times, which is too close.
- A GPU worker: up to 3.1 GiB. 2800 MB was too little, 3500 MB was enough for these pages.
- CPU: 24 s per page with 4 cores for the GPU worker, 28 s with 2.
- Disk: Docker's data grew by 40 GB for all images, of which vLLM is 32 GB. The models take 2.1 GB, the bundle 13 GB. About 60 pages of scans with their outputs took 89 MB in RustFS.

**Estimated from it**

- 12 GB of RAM for one GPU worker: 6.0 for the containers, 1 for the system, 2 for file cache, and a third on top. Each further GPU worker: 4 GB.
- 150 pages an hour with one GPU worker (3600 / 24). More workers should add up while each has 2 to 4 cores and its memory. Two at once have not been measured successfully.
- By the numbers of vLLM alone, dozens of GPU workers could share this card. The CPU and RAM of one host end long before that. Real pages with more text cost the GPU more than these.

**Not shown**

- The values for 32 GB (0.85, 32, 32). The 8 GB settings should also run on a larger card, since they ask for a share of its memory that is then larger. Nothing here suggests that a larger GPU makes this deployment faster, because the GPU was idle most of the time.
- Large documents, dense pages, many users at once, days of operation, and a host with Linux on the hardware.
