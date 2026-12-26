# Deploying with Docker Compose

`deploy/` holds a reference deployment for one Linux host. It is made for a host without internet access: everything is collected on a connected machine, carried over and installed from files. The [README](../README.md) explains each setting of the services; this page covers the stack around them.

- [What runs](#what-runs)
- [What you need](#what-you-need)
- [Minimum requirements](#minimum-requirements)
- [Install](#install)
- [Check it: the smoke test](#check-it-the-smoke-test)
- [Settings and secrets](#settings-and-secrets)
- [HTTPS and reverse proxy](#https-and-reverse-proxy)
- [Scale and tune](#scale-and-tune)
- [Webhooks and telemetry](#webhooks-and-telemetry)
- [Update](#update)
- [Look after it](#look-after-it)
- [How documents are isolated](#how-documents-are-isolated)

## What runs

| Service | What it does | Networks | Published port |
|---|---|---|---|
| `api` | The HTTP API | `backend`, `public` | 8000 |
| `web` | The web UI | `public` | 8080 |
| `mcp` | The MCP server for agents | `public` | 8090 |
| `cpu-worker` | Ingests and exports documents, converts Word documents, delivers webhooks, deletes what has expired | `backend` | |
| `gpu-worker` | Runs the layout and overlay models, on the CPU unless [`compose.cuda.yaml`](#layout-and-overlay-on-the-gpu) is in use, and sends the rest to vLLM | `backend`, `inference` | |
| `vllm` | Keeps the primary OCR model loaded on the GPU | `inference` | |
| `postgres`, `valkey` | The database and the queue | `backend` | |
| `rustfs` | S3-compatible storage | `backend`, `public` | 9000, for presigned URLs |

`backend` and `inference` are internal networks on which the host has no address: a container that is only on them can reach the other containers there, but not the host, its network or the internet. The services on `public` can reach all of these. Ports are published on 127.0.0.1 unless `OCRD_BIND_ADDRESS` says otherwise.

Three one-off services run at every start, and the others wait for them. `migrate` upgrades the database, `bucket` creates the S3 bucket and its lifecycle rules, and `web-key` gives the web UI its own admin key the first time. They show as `Exited (0)` afterwards.

`vllm`, `rustfs` and `second-gpu` are Compose profiles, so they can be left out ([other setups](#other-setups)).

## What you need

**The target**, an x86-64 Linux host:

- Docker Engine 28 or newer with the Compose plugin 2.24.4 or newer, and `bash`. Older engines cannot keep containers from reaching the host over an internal network, and those before 25.0.5 also pass on DNS requests from there ([CVE-2024-29018](https://github.com/moby/moby/security/advisories/GHSA-mq39-4gv4-mvpx)).
- An NVIDIA GPU, RAM, CPU cores and disk as in [Minimum requirements](#minimum-requirements).
- A driver that supports CUDA 12.9 (`nvidia-smi` shows the version), and the [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html), set up with `sudo nvidia-ctk runtime configure --runtime=docker`.

Docker and the NVIDIA packages must be installed from files as well if the host has no internet access. That is outside this page.

**The connected machine**, only to build: x86-64 Linux with Docker, `bash` and `curl`, and about 70 GB of free disk: 40 for Docker, 13 for the bundle, and room to build. It needs no GPU. In WSL, write the bundle to a directory of WSL itself. On a Windows drive under `/mnt`, `docker save` failed with `cannot allocate memory` on the archive of vLLM.

## Minimum requirements

For one GPU worker. At the 24 s a page below, it reads an estimated 150 pages an hour:

| | Minimum | Measured | Margin |
|---|---|---|---|
| GPU memory | 8 GB, NVIDIA | vLLM takes 4.3 GB with the default settings, and keeps it | The rest was free or used by a desktop. A smaller card has not been tried |
| RAM | 12 GB | All containers together: 3.2 GB idle, 4.5 to 5 GB at work, 6.0 GB at most | Estimated: 1 GB for the system, 2 GB for the file cache, and a third on top |
| CPU | 4 cores | 24 s a page with 4 cores for the GPU worker, 28 s with 2. vLLM and everything else together need about an eighth of a core meanwhile | Estimated: 2 cores for the GPU worker, 2 for Word documents, exports and previews |
| Disk | 80 GB, SSD | Images 40 GB (vLLM alone 32), models 2 GB, bundle 13 GB | Estimated: 5 GB for an older version of our images, and 20 GB for documents |

**For each further GPU worker**, add 4 GB of RAM (measured: up to 3.1 GB) and 2 to 4 cores. On [another machine](../eval/results/deployment/rtx-5090-32gb.md) with 24 cores, two workers read 1.9 times as many pages as one, four 3.1 times, and eight with 2 cores each 4.1 times (1085 an hour). They needed up to 3.4 GB each.

**Disk for documents:** about 60 scanned pages with all outputs took 89 MB, so 1.5 MB a page. That is 5 GB for seven days with 500 pages a day. Documents with more pixels need more.

This was measured on 2026-12-23 and 24, on a desktop with a Ryzen 7 7800X3D (8 cores) and an RTX 3060 Ti (8 GB), with Docker in a WSL 2 virtual machine of 7.3 GB, and with simple generated A4 pages at 150 dpi, at most ten in a document. [The report](../eval/results/deployment/rtx-3060-ti-8gb.md) has the numbers, how the load behaves, and what was not shown. Not measured:

- **Large documents and files.** The default limits allow 1000 pages and 256 MB, and the containers up to 54 GB of memory together. [Memory](#memory) says what each limit is for. If you expect such documents, plan by the limits, not by the table.
- **GPUs between 8 and 32 GB.** The [values for 32 GB](#the-gpu) were measured later, on an RTX 5090. A larger GPU alone will not make this faster: even with eight GPU workers, that one was at 3 % on average.

**Do not run more GPU workers than fit into the RAM.** The limits of the containers do not protect a host whose RAM is smaller than their sum. With two GPU workers in 7.3 GB, the kernel killed the workers again and again, one job failed, and a program outside Docker was killed too. On a small host, also lower `OCRD_GPU_WORKER_MEMORY`, but not below `3500m`: at `2800m`, ordinary pages got the worker killed.

## Install

### 1. Build the bundle on the connected machine

```bash
git clone <this repository> && cd OCRd
deploy/bundle.sh /path/to/bundle
```

This builds the images, pulls the third-party ones by digest, downloads the models at their pinned revisions, and checks the models against `deploy/models.sha256`. The last line it prints is the SHA-256 of the bundle's list of checksums. Send that to the target separately from the bundle, for example by phone: it is what proves that the bundle was not changed on the way.

### 2. Carry it over and install it

Copy the directory to where it will stay, such as `/opt/ocrd/2026-12-23`. The stack mounts files from it.

```bash
cd /opt/ocrd/2026-12-23
sha256sum SHA256SUMS          # compare with the value from the connected machine
cd deploy
./install.sh
```

`install.sh` checks every file, loads the images, and makes `.env` and the files in `secrets/`. It starts nothing and contacts nothing. Run it as a user who may use Docker. It worked only if its last line begins with `Installed`.

Later bundles usually come without the models. Move them to a place of their own before the first start, so that every version finds them there:

```bash
mv models /opt/ocrd/models    # and set OCRD_MODELS_DIR=/opt/ocrd/models in .env
```

Do not edit the files of the bundle, or `install.sh` refuses it the next time. To change the stack beyond `.env`, write a Compose file of your own beside them and add it to `COMPOSE_FILE`.

### 3. Allow bubblewrap, if the host uses AppArmor

Ubuntu and Debian do (`cat /sys/module/apparmor/parameters/enabled` prints `Y`). Docker's default AppArmor profile stops the sandbox around LibreOffice, so load the one for the CPU workers:

```bash
sudo cp apparmor-cpu-worker /etc/apparmor.d/ocrd-cpu-worker
sudo apparmor_parser -r /etc/apparmor.d/ocrd-cpu-worker
```

and set `OCRD_CPU_WORKER_APPARMOR=ocrd-cpu-worker` in `.env`. The host loads the profile again at every boot.

### 4. Choose the settings, then start

Look through `.env`. For a GPU with 32 GB, set the [values for it](#the-gpu). Then:

```bash
docker compose up -d --wait
docker compose ps
```

The first start takes one to a few minutes, because vLLM checks and loads its model. The first page after that can take about 20 seconds longer than later ones, because vLLM is still preparing something at its first request. If `--wait` reports an unhealthy service, `docker compose logs <service>` says why.

### 5. Create your own admin key, and retire the bootstrap key

The web UI is at `http://127.0.0.1:8080`. The user is `admin` and the password is in `secrets/web_admin_password`. Create an admin key for yourself there and keep it in a password manager. The bootstrap key has then done its work: revoke it in the web UI, and empty its file so that no start brings it back.

```bash
chmod u+w secrets/bootstrap_admin_key && : > secrets/bootstrap_admin_key
```

## Check it: the smoke test

```bash
cd deploy
./smoke.sh
# After retiring the bootstrap key, with a key that has the parse, read and delete scopes:
SMOKE_API_KEY=ocrd_... ./smoke.sh
```

It first reports which containers can reach the internet. `cpu-worker`, `gpu-worker`, `vllm`, `postgres` and `valkey` must not. It fails if a container can reach the host over an internal network. It then takes a Word document and a scanned page through the API: upload, job, and all five kinds of artifact. It checks each artifact's SHA-256, that the Word document went through LibreOffice, and that OCR read the title of the scan. Any failure ends it with an error. The jobs are deleted afterwards. Every run sends the documents under new names, so that it never gets an [earlier result](../README.md#retries-and-reused-results) instead of a new one.

The same steps by hand, with a key in `$TOKEN`:

```bash
api=http://127.0.0.1:8000 file=report.docx
auth="Authorization: Bearer $TOKEN" json="Content-Type: application/json"

# 1. Declare the file, send it, and have it checked. The last answer has the source's ID.
curl -sS -H "$auth" -H "$json" $api/v1/uploads -d "{\"filename\": \"$file\",
  \"size_bytes\": $(stat -c %s "$file"), \"sha256\": \"$(sha256sum "$file" | cut -d' ' -f1)\"}"
curl -sS -H "$auth" -T "$file" $api/v1/uploads/<upload id>/content
curl -sS -H "$auth" -X POST $api/v1/uploads/<upload id>/finalize

# 2. Start a job, and ask for it until `status` is no longer `queued` or `running`.
curl -sS -H "$auth" -H "$json" $api/v1/jobs -d '{"source_id": "<source id>", "outputs": ["txt", "pdf_searchable"]}'
curl -sS -H "$auth" $api/v1/jobs/<job id>

# 3. List the artifacts and download one.
curl -sS -H "$auth" $api/v1/jobs/<job id>/artifacts
curl -sS -H "$auth" -o out.txt $api/v1/jobs/<job id>/artifacts/<artifact id>/content
```

### Prove that nothing needs the internet

On a connected machine, `compose.isolated.yaml` cuts every container off from other networks:

```bash
docker compose down           # keeps the data
export COMPOSE_FILE=compose.yaml:compose.isolated.yaml     # and :compose.offline.yaml, if installed from a bundle
docker compose up -d --wait
./smoke.sh --isolated
docker compose down && unset COMPOSE_FILE
```

`--isolated` also fails if any container can reach the internet. The published ports do not work in this mode. Do not skip `down`, neither before nor after: Compose 5.7 changes the network of a running stack without giving the containers their names back, and then nothing finds `api`.

The colons in `COMPOSE_FILE` are for Linux. When you test on Windows, Compose expects semicolons, unless you add `COMPOSE_PATH_SEPARATOR=:` to `.env`.

### Without a GPU

`compose.fixture.yaml` replaces OCR with made-up text, to try everything else on any machine with Docker. Never use it for real documents.

```bash
cd deploy
cp .env.example .env          # then set COMPOSE_PROFILES=rustfs
                              # and COMPOSE_FILE=compose.yaml:compose.fixture.yaml
docker compose build
./init-secrets.sh
docker compose up -d --wait && ./smoke.sh
```

## Settings and secrets

`.env.example` lists every setting of the stack with its default. After changing `.env`, run `docker compose up -d`, which restarts only what changed.

Secrets are files in `secrets/`, so that they do not show in `docker inspect` or in a process's environment. `init-secrets.sh` makes the missing ones with random values and never changes one that exists. The directory is closed to other users of the host. The files in it are readable for all, because the containers run as other users.

| File | What it is | To change it |
|---|---|---|
| `postgres_password` | The database password | It counts only when the database is first made. Later, also run `docker compose exec postgres psql -U ocrd -c '\password'`. |
| `web_admin_password` | The login of the web UI, at least 12 characters | Edit it and restart `web`. |
| `bootstrap_admin_key` | The first admin API key | See [step 5](#5-create-your-own-admin-key-and-retire-the-bootstrap-key). |
| `rustfs_access_key`, `rustfs_secret_key` | The login of RustFS | Edit them and `s3_credentials`, then restart everything. |
| `vllm_api_key` | The key of a [vLLM server elsewhere](#other-setups), if it asks for one; otherwise empty | Edit it and restart `gpu-worker`. |
| `s3_credentials` | The same login, or that of another S3 server, for the API and the workers | As above. |
| `rustfs_sse_master_key` | Encrypts the stored documents | Do not: documents stored with the old key become unreadable. |

Back up `secrets/` and `.env` in a safe place.

To replace the web UI's API key, delete it, let `web-key` make another, and revoke the old one in the web UI:

```bash
docker compose run --rm --no-deps --entrypoint rm web-key /var/lib/ocrd/web-key/api-key
docker compose up -d --force-recreate web-key web
```

### Other setups

- **S3 storage elsewhere:** take `rustfs` out of `COMPOSE_PROFILES`, set `OCRD_S3_ENDPOINT_URL` and `OCRD_S3_BUCKET`, and put the credentials in `secrets/s3_credentials`. The workers also need `compose.egress.yaml` ([a way out](#webhooks-and-telemetry)) to reach it. Before the first start, create the bucket yourself, and its lifecycle rules with `docker compose run --rm --no-deps api storage lifecycle --apply`.
- **Local storage:** take `rustfs` out and set `OCRD_STORAGE_BACKEND=local`. Files go to the `storage` volume. There are no presigned URLs.
- **vLLM elsewhere:** take `vllm` out, set `OCRD_VLLM_URL`, and add `compose.egress.yaml` ([a way out](#webhooks-and-telemetry)), also if the server is on the same host. If it asks for a key, put that in `secrets/vllm_api_key`. The server must be started with `eval/scripts/serve_paddleocr_vl.sh`; the workers refuse any other server. The GPU workers here still need the other models.

## HTTPS and reverse proxy

API keys and passwords cross the network with every request, so put HTTPS in front of every port that other machines use. With nginx on the same host:

```nginx
# In each server block: listen 443 ssl; server_name ...; and the certificate.
proxy_set_header Host $http_host;
proxy_set_header X-Forwarded-For $remote_addr;
proxy_set_header X-Forwarded-Proto $scheme;
proxy_request_buffering off;
proxy_read_timeout 300s;
client_max_body_size 257m;                       # OCRD_MAX_FILE_BYTES, plus 1 MiB for the form

# api.example.com
location / { proxy_pass http://127.0.0.1:8000; }
location = /metrics { return 404; }              # these two need no key
location = /readyz { return 404; }

# ocr.example.com, the web UI
location / { proxy_pass http://127.0.0.1:8080; }
location = /metrics { return 404; }
location = /readyz { return 404; }

# mcp.example.com
location / { proxy_pass http://127.0.0.1:8090; proxy_buffering off; }
location = /readyz { return 404; }

# files.example.com, for presigned URLs. Their signature covers the Host header.
location / { proxy_pass http://127.0.0.1:9000; }
```

- Keep `OCRD_BIND_ADDRESS=127.0.0.1`, so that nobody can go around the proxy.
- Set `OCRD_S3_PUBLIC_ENDPOINT_URL=https://files.example.com`. Without it, presigned URLs name an address that exists only inside the stack.
- Set `FORWARDED_ALLOW_IPS` to the address from which the proxy's connections arrive in the containers, or all clients share one limit on requests without a key, and one on failed sign-ins. For a proxy on the host, that is the gateway of the `public` network:

  ```bash
  docker network inspect ocrd-v2_public --format '{{(index .IPAM.Config 0).Gateway}}'
  ```

  Docker can choose another after `docker compose down`, so check it again then.

## Scale and tune

### Workers

Workers take jobs from the queue whenever they are free, and the API only adds to it. It stays responsive while every worker is busy. Add workers in `.env`, then run `docker compose up -d`:

```bash
OCRD_CPU_WORKERS=2
OCRD_GPU_WORKERS=4
```

- Each worker handles one document at a time.
- **GPU workers need CPU cores, more than GPU time**, unless [their models run on the GPU too](#layout-and-overlay-on-the-gpu). They run the overlay model, which finds the text lines for searchable PDFs, on the CPU. A page took [24 seconds](../eval/results/deployment/rtx-3060-ti-8gb.md) on a desktop with a fast processor, of which the GPU worked for one or two; earlier runs took 30 to 60. One worker is therefore far too slow to keep a GPU busy. Add GPU workers that share the one vLLM server until the CPU or the RAM is full. Each uses up to `OCRD_GPU_WORKER_CPUS` cores (4). With 2 cores, and `OCRD_PADDLE_CPU_THREADS=2`, one was only 18 % slower, and with 8 no faster, so on a host with few cores prefer more small workers.
- Add CPU workers when jobs wait for the ingest or export stage. One must always run, because CPU workers also delete expired documents.
- `ocrd_queue_depth` and `ocrd_queue_wait_seconds` in the [metrics](../README.md#monitoring) show where jobs wait, and `docker stats` shows what is busy.

### The GPU

The defaults suit 8 GB. For 32 GB, start with these values:

| Setting | 8 GB (default) | 32 GB | What it does |
|---|---|---|---|
| `OCRD_VLLM_GPU_MEMORY_UTILIZATION` | 0.55 | 0.85 | The share of GPU memory that vLLM takes |
| `OCRD_VLLM_MAX_NUM_SEQS` | 8 | 32 | How many text regions it reads at once |
| `OCRD_VL_REC_MAX_CONCURRENCY` | 8 | 32 | How many regions each GPU worker sends at once, at most 32 |
| `OCRD_VLLM_MAX_NUM_BATCHED_TOKENS` | 16384 | 16384 | Tokens in one step; more favours throughput |
| `OCRD_VLLM_MAX_MODEL_LEN` | 16384 | 16384 | The longest input and output of one region |

For sizes between, raise the first two together. The values for 32 GB were [measured on an RTX 5090](../eval/results/deployment/rtx-5090-32gb.md): vLLM took 27.2 GiB.

**The share is one of the whole card, and that much must be free.** Check with `nvidia-smi` before the start, if other programs use the GPU. It also means that the default of 0.55 takes 18 GB of a card with 32 GB, not the 4.3 GB that it takes of one with 8. A smaller share is enough there too: eight GPU workers used less than 1 % of the KV cache. If vLLM stops with an out-of-memory error, lower the first value; if it says that there is no memory for cache blocks, raise it. The model stays loaded, and no request ever swaps it.

#### Layout and overlay on the GPU

By default only vLLM uses the GPU, and the layout and overlay models run on the CPU. `compose.cuda.yaml` moves them to the GPU, with an image that has the CUDA build of Paddle. The text is the same but for one letter in the ten pages of [the benchmark](../eval/results/layout-device/rtx-5090.md), and a page takes about 1 second instead of 12. **Use it if the card has the memory; keep the default on 8 GB** ([ADR 0002](adr/0002-phase-0-engine-overlay-choice.md) has the reasons).

Each GPU worker needs GPU memory of its own beside vLLM, and keeps what its largest page took until it is restarted. Measured on an RTX 5090:

| Pages | One worker |
|---|---:|
| PDF and Word documents in A4, which are read at 150 dpi | 2.5 GB |
| Images in A4 at 300 dpi | 5.8 GB |
| Images in A3 at 300 dpi | 6.9 GB |
| The largest image that the overlay does not shrink, 4000 x 4000 pixels | 9.2 GB |

vLLM took 4.4 GB with a share of 0.135 of 32 GB, and that was enough for four GPU workers. For another card, divide 4.3 by its size in GB. **The rows below are calculated from these numbers, with 1 GB left free, except where it says measured:**

| Card | Share for vLLM | GPU workers with images up to A4 at 300 dpi | Only PDF and Word documents in A4 |
|---|---|---|---|
| 8 GB | 0.55 | none: 5.8 GB do not fit into the 3.6 GB that are left. **Keep the default** | one, but one larger image makes its job fail, so this is not advised |
| 12 GB | 0.36 | 1 | 2 |
| 16 GB | 0.27 | 1 | 4 |
| 24 GB | 0.18 | 3 | 7 |
| 32 GB | 0.135 | 4 | 4 measured, 10 calculated |

Leave room for a desktop or other programs on the same card. If the memory runs out, the page fails, and the log says `PP-OCR overlay failed`.

To turn it on, build or [bundle](#1-build-the-bundle-on-the-connected-machine) the image, and set in `.env`:

```bash
COMPOSE_FILE=compose.yaml:compose.cuda.yaml     # and compose.offline.yaml, if it is there
OCRD_VLLM_GPU_MEMORY_UTILIZATION=0.135          # for 32 GB
OCRD_GPU_WORKERS=2
OCRD_CPU_WORKERS=2
```

- On a connected machine, `docker compose build` makes the image `gpu-worker-cuda`. For a bundle, name the part `cuda` too: `deploy/bundle.sh /path/to/bundle ocrd third-party vllm models cuda`. The image takes 17.5 GB of disk, and 6.5 GB of the bundle.
- **CPU workers become the limit.** With one CPU worker, four GPU workers read no more than two: about 5600 pages an hour. With four CPU workers they read 10,500. One GPU worker with one CPU worker read 3800. These were short runs with ten pages in each document.
- Set `OCRD_LAYOUT_DEVICE=cpu` or `OCRD_OVERLAY_DEVICE=cpu` to keep one of them on the CPU. It rarely pays: the overlay takes nearly all of the time and most of the memory. The layout alone needs 1.0 GB on the GPU, and saves 1 to 2 of about 12 seconds a page.
- The image needs the same driver as vLLM (CUDA 12.9). It does not start without a GPU, not even with both devices set to `cpu`.
- The first documents after a start take 20 to 25 seconds longer, while the models load.

Not measured: a card with less than 32 GB, dense or handwritten pages, and days of operation.

### A second GPU

Add `second-gpu` to `COMPOSE_PROFILES`. It starts a second vLLM server on GPU 1 (`OCRD_VLLM_2_GPU`) with as many GPU workers of its own as the first has.
#### On another host

Another host can run GPU workers with a vLLM server of its own. They need the database, the queue and RustFS of the main host. The queue has no password and none of these connections is encrypted, so first set up a private link that only the two hosts share, such as WireGuard.

1. On the main host, add `compose.remote-workers.yaml` to `COMPOSE_FILE`, set `OCRD_WORKERS_BIND_ADDRESS` to its address on that link, such as 10.8.0.1, and run `docker compose up -d`.
2. On the other host, copy `secrets/postgres_password` and `secrets/s3_credentials` from the main host into `deploy/secrets/`, then [install](#2-carry-it-over-and-install-it) the same bundle.
3. In its `.env`, set:

   ```bash
   COMPOSE_PROFILES=vllm
   COMPOSE_FILE=compose.yaml:compose.egress.yaml:compose.offline.yaml
   OCRD_DATABASE_URL=postgresql+psycopg://ocrd@10.8.0.1/ocrd
   OCRD_REDIS_URL=redis://10.8.0.1:6379/0
   OCRD_S3_ENDPOINT_URL=http://10.8.0.1:9000
   ```

4. Start only these two there: `docker compose up -d --no-deps vllm gpu-worker`.

For an update, stop the workers there before the main host's version, and start the new version there after it.

### Memory

Temporary files are kept in memory and count against a container's limit. That keeps document content out of the containers' files and deletes it at every restart. No container may use swap, so the host does not write that memory to its disk either. This needs a kernel that limits swap: `docker info` warns `No swap limit support` otherwise, and the host's swap must then be off or encrypted.

| Service | Limit | What decides it |
|---|---|---|
| `api` | 4 GB | Uploads in progress (`OCRD_API_TMP`), and each finalize, which reads the whole file: `OCRD_MAX_FILE_BYTES` (256 MiB) times those at once |
| `cpu-worker` | 8 GB each | Every page image of one document at once, and LibreOffice |
| `gpu-worker` | 10 GB each | The models, up to 3.4 GB at the peak for one page, and the images of one document. 1.2 to 1.4 GB between pages |
| `vllm` | 24 GB | Loading the model, 4.7 GB at the peak with the file cache. 2.7 GB afterwards |
| `web` | 1.5 GB | Uploads in progress (`OCRD_WEB_TMP`), and two Markdown previews at once, each up to 512 MB |
| `mcp` | 1 GB | `OCRD_MCP_MAX_INLINE_BYTES`: about 25 times that, plus 120 MB. The server refuses more submissions at once |

If you raise `OCRD_MAX_FILE_BYTES` or `OCRD_MAX_PAGES`, raise the limits of the API, the web UI and the workers too. A worker that runs out of memory is killed and started again, and its job is tried again, up to three times.

`compose.yaml` sets `MALLOC_ARENA_MAX=2` for the GPU workers and the API. Without it, the memory of a GPU worker [grows with every page](../eval/results/deployment/rtx-5090-32gb.md#defect-the-memory-of-a-gpu-worker-grew-with-every-page) until it is killed, and that of the API [with every burst of requests](../eval/results/deployment/release-0.1.0.md#defect-the-memory-of-the-api-grew-under-load). Set it too for either of them outside this stack.

## Webhooks and telemetry

The workers have no way out of the stack. Webhooks, which CPU workers deliver, and an OpenTelemetry collector on another host need one. So do [S3 storage or vLLM elsewhere](#other-setups).

1. Add `compose.egress.yaml` to `COMPOSE_FILE`. It explains what it opens.
2. For webhooks, set `OCRD_WEBHOOK_ALLOWED_NETWORKS` to the network of the receivers. Without internet access they have private addresses, which are refused otherwise. Name only that network: a wider one would let clients of the API send requests to your database.
3. For telemetry, set `OTEL_EXPORTER_OTLP_ENDPOINT`. The API, the workers, the web UI and the MCP server all use it.
4. Limit where the containers can go with the host's firewall, in the `DOCKER-USER` chain.

Receivers with a certificate of a private authority need that authority in the CPU workers: mount a PEM file and set `SSL_CERT_FILE`, in a Compose file of your own that you add to `COMPOSE_FILE`.

Prometheus can collect `/metrics` from `api:8000`, from `web:8080`, from `mcp:8090`, from each worker on port 8001, and from `vllm:8000`. [`observability/`](../observability/README.md) has a configuration with these addresses, alerts, and dashboards for Grafana. Run Prometheus as a service on the networks `public`, `backend` and `inference`; only the last one reaches vLLM. It finds the workers through DNS (`dns_sd_configs` with the names `cpu-worker` and `gpu-worker`). With a [second GPU](#a-second-gpu), add `gpu-worker-2` and `vllm-2:8000`.

## Update

Security updates for LibreOffice, Ubuntu and the Python packages reach the target only in new images. Rebuild at least monthly, and whenever LibreOffice or a third-party image has a security release.

On the connected machine:

1. Get the version to install (`git pull`).
2. For newer packages, set `UBUNTU_SNAPSHOT` in `deploy/Dockerfile` to today's date and run `deploy/requirements/update.sh`. Run the tests, and commit both.
3. For newer third-party images, change the tag and digest in `deploy/compose.yaml` and the tag in `deploy/compose.offline.yaml`. `docker buildx imagetools inspect <image>:<tag>` prints a digest without pulling. PostgreSQL's major version cannot be changed this way: its data must be exported and imported.
4. Build a bundle with only the parts that changed. For OCRd and its packages, that is `ocrd`:

   ```bash
   deploy/bundle.sh /path/to/bundle ocrd
   ```

On the target, install it beside the old version:

```bash
old=/opt/ocrd/2026-12-23/deploy new=/opt/ocrd/2027-01-20/deploy
sudo cp -a $old/.env $old/secrets $new/     # and the Compose files of your own, if you have any
cd $new && ./install.sh &&
  (umask 077 && cd $old && docker compose exec -T postgres pg_dump -U ocrd ocrd > $new/before-update.sql) &&
  (cd $old && docker compose down) &&       # waits for running stages, up to 10 minutes
  docker compose up -d --wait &&
  ./smoke.sh
```

- Each command runs only if the one before it worked. If `install.sh` fails, the old version is still running.
- Run `docker compose` for the old version in its own directory, as above. With `--project-directory` it would combine the old `.env` with the new `compose.yaml`.
- If the models are still in the old version's directory, move them first: run `docker compose down` there, [move them](#2-carry-it-over-and-install-it), set `OCRD_MODELS_DIR` in the old `.env`, and start the old version again.
- A bundle with new models goes with new code. Move them to another directory than the old ones, and name it in the new `.env` before `install.sh` runs.
- `before-update.sql` holds file names, hashes of API keys and webhook secrets. Only you can read it. Delete it once the new version works.
- Compare `.env` with the new `.env.example` for new settings.
- `down` keeps the data, which is in named volumes. **Never add `-v`**: it deletes them.
- The services must be down while the database is upgraded, so do not skip `down`. Queued jobs continue afterwards. An interrupted OCR stage goes on with the next page if the release version and the engine are the same, and else starts again.
- With S3 storage elsewhere, run `docker compose run --rm --no-deps api storage lifecycle --apply` once after an update, in case the new version needs more [lifecycle rules](../README.md#retention). The API logs a warning if any are missing.
- [Earlier results](../README.md#retries-and-reused-results) are still reused after an update that keeps the release version and the pinned OCR packages and models, for example one that only brings a newer LibreOffice. They expire after at most `CACHE_TTL_DAYS`. To have a document parsed again sooner, delete its old jobs first.
- Once the new version works, remove the old images with `docker image rm`, and the old directory.

To go back, stop the new version and start the old one from its directory. If the new version has upgraded the database, the old one refuses to start until the dump is restored. Everything since the dump is then lost:

```bash
cd $new && docker compose down
cd $old && docker compose up -d --wait postgres
docker compose exec -T postgres psql -U ocrd -c 'DROP SCHEMA public CASCADE; CREATE SCHEMA public'
docker compose exec -T postgres psql -v ON_ERROR_STOP=1 -U ocrd < $new/before-update.sql
docker compose up -d --wait
```

## Look after it

- `docker compose ps` shows each service's health, which comes from its `/readyz`. Docker does not restart an unhealthy container, because that rarely helps: usually something that it depends on is down. The exception is a GPU worker whose log says that the engine could not be initialized: run `docker compose restart gpu-worker`.
- While vLLM or LibreOffice is down, jobs that need it stay in the queue. A job that was running [waits](../README.md#workers) and continues by itself, so restarting `vllm` costs no jobs. One that has waited for an hour in total fails, and so does one during which vLLM went down three times.
- Logs are JSON lines, kept in five files of 20 MB for each container. They hold no document content.
- Documents are deleted after `CACHE_TTL_DAYS`. The database also holds the API keys, so back it up with `pg_dump` as above, and keep the `umask`: the dump is as confidential as the database.

## How documents are isolated

Workers open documents that may be hostile.

- Every container runs without root's capabilities, cannot gain privileges, and has limits on memory and processes. All but `vllm` have a read-only file system, and all of ours run as user 10001.
- The workers are on internal networks only, unless you [open a way out](#webhooks-and-telemetry). They can reach the services there, which are the API, the database, the queue, storage and vLLM, but neither the host nor anything beyond it.
- LibreOffice cannot even reach those. Each conversion runs in bubblewrap, inside the CPU worker's container, with no network, no view of the worker's files or processes, a directory of its own, and limits on time, memory and file size. Macros and external links are off.
- Bubblewrap needs five system calls that Docker's default seccomp profile blocks: `clone` with namespaces, `mount`, `pivot_root`, `umount2` and `unshare`. `seccomp-cpu-worker.json` is Docker's profile plus these five, for the CPU workers only. The cost is that a process that has broken into a worker can also create user namespaces, which have had bugs in the kernel: keep the host's kernel up to date. The alternative would be LibreOffice in the same network as the database.
