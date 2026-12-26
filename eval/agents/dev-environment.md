# Development environment

Development happens on Windows, with WSL for what only runs on Linux. Run the check first and install only what it reports missing, without asking about each item. Python packages are listed in [`pyproject.toml`](../../pyproject.toml); this file covers the rest.

## Check

From the repository root, in PowerShell:

```powershell
.venv\Scripts\python.exe -c "import redis, fakeredis, lupa, alembic, boto3, psycopg, weasyprint, prometheus_client, opentelemetry.sdk, grpc, python_multipart, fastapi, jinja2, httpx2, mcp, trustme, mypy; print('Windows OK')"
wsl -d Ubuntu-24.04 -e bash -c 'soffice --version && bwrap --version && verapdf --version | head -1 && rustfs --version | head -1 && promtool --version | head -1 && ~/.venvs/ocrd-v2/bin/python -c import\ redis,fakeredis,lupa,alembic,boto3,psycopg,weasyprint,prometheus_client,opentelemetry.sdk,grpc,python_multipart,fastapi,jinja2,httpx2,mcp,trustme,mypy && echo WSL OK'
docker info --format '{{.ServerVersion}}'
docker compose version
wsl -d Ubuntu-24.04 -e docker compose version
```

The environment is ready when both `OK` lines, a Docker version and two Compose versions appear. The checks of the Compose files in `tests/test_deployment.py` need `docker compose` 2.24.4 or newer, but no running engine, and are skipped without it. In WSL it comes from Docker Desktop: turn on Settings > Resources > WSL integration for Ubuntu-24.04. An import error after pulling changes means `pyproject.toml` has new dependencies: rerun the `pip install` line of that environment.

## Windows

Needs Python 3.12 or later, [uv](https://docs.astral.sh/uv/), Git, and Docker Desktop. Reflowed PDFs also need Pango from MSYS2 (README, "WeasyPrint's native libraries").

```powershell
uv venv .venv    # only if .venv is missing
uv pip install --python .venv\Scripts\python.exe -e ".[dev,postgres]" mypy
```

`uv` creates `.venv` without pip, so `python -m pip` fails in it.

## WSL (Ubuntu 24.04)

If `wsl -l -v` does not list Ubuntu-24.04, run `wsl --install -d Ubuntu-24.04`; the user must then choose a Linux user name and password.

```powershell
wsl -d Ubuntu-24.04 -u root -e bash tools/setup-wsl.sh
wsl -d Ubuntu-24.04 -e bash -c 'python3 -m venv ~/.venvs/ocrd-v2 && ~/.venvs/ocrd-v2/bin/pip install -q -e .[dev,postgres] mypy'
```

- [`tools/setup-wsl.sh`](../../tools/setup-wsl.sh) installs LibreOffice, bubblewrap, Pango, fonts, Java, veraPDF, RustFS and `promtool`, the tool of Prometheus that tests the alerts. `-u root` is needed because `sudo` asks for a password.
- The virtual environment lives in the Linux home directory, apart from the Windows `.venv`, and uses the source in the Windows checkout.

## Tests

[CI](../../.github/workflows/ci.yml) runs the default suite on every push to `main` and every pull request, in three parts, with the fixture engine, SQLite and local storage. The others are apart from it: `full` and the harness's tests start by hand ("Run workflow" on the Actions page), and the last three run on a machine that has what they need.

| Suite | Where it is | Needs | In CI |
|---|---|---|---|
| Default | `tests/` | Nothing else: tests whose tools or servers are missing are skipped | Every push, with LibreOffice and bubblewrap |
| Default, nothing skipped | `tests/` with the servers below | PostgreSQL, Valkey, RustFS (S3), veraPDF, `promtool` | By hand: `full` |
| Tests of the evaluation harness | `eval/tests/` | `pip install -e . -e 'eval[dev]'`, then `python -m pytest` in `eval/` | By hand: `evaluation-harness` |
| Engine adapter | `tests_gpu/` | PaddleOCR, the models and a vLLM server (see [GPU](#gpu)) | No |
| Evaluation on the golden corpus | `ocrd-eval release` and `check-pdfs` ([guide](../README.md#release-evaluation)) | A running deployment with a GPU | No: a manual step of each release |
| Load | [`tools/load/load_test.py`](../../tools/load/load_test.py) | A disposable deployment, with the fixture engine or a GPU | No |

CI installs the packages of [`deploy/requirements/tests.txt`](../../deploy/requirements/tests.txt), which has the versions of the images. After changing dependencies, run `deploy/requirements/update.sh`. If a test fails only in CI, install that file with `pip install --require-hashes -r`, on Linux and Python 3.12.

How to run the default suite here:

| What | Command | Expect |
|---|---|---|
| Windows suite | `.venv\Scripts\python.exe -m pytest -q` | Passes; tests that need Linux, an S3 server or `promtool` are skipped, and without `docker compose` those of the Compose files |
| Linux suite | `wsl -d Ubuntu-24.04 -e bash -c '~/.venvs/ocrd-v2/bin/python -m pytest -q -p no:cacheprovider'` | Passes; nothing skipped if WSL has `docker compose` |
| Clean Linux suite | The container in [`tools/linux-tests/Dockerfile`](../../tools/linux-tests/Dockerfile) | Passes; only the tests of the Compose files are skipped, because it has no `docker compose` |
| Types | `python -m mypy src` in either environment | On Windows, only the `killpg` and `SIGKILL` errors in `office_ingest.py` |

To run the service tests against real servers, start disposable ones:

```powershell
docker run -d --rm --name ocrd-test-postgres -e POSTGRES_PASSWORD=test -p 127.0.0.1:55432:5432 postgres:17
docker run -d --rm --name ocrd-test-valkey -p 127.0.0.1:56379:6379 valkey/valkey:8
docker run -d --rm --name ocrd-test-rustfs -e RUSTFS_ACCESS_KEY=ocrd-test -e RUSTFS_SECRET_KEY=ocrd-test-secret -e RUSTFS_SSE_S3_MASTER_KEY=b2NyZC10ZXN0LXNzZS1tYXN0ZXIta2V5LTAxMjM0NTY= -p 127.0.0.1:59000:9000 rustfs/rustfs:1.1.0
$env:OCRD_TEST_DATABASE_URL = 'postgresql+psycopg://postgres:test@127.0.0.1:55432/postgres'
$env:OCRD_TEST_REDIS_URL = 'redis://127.0.0.1:56379/0'
$env:OCRD_TEST_S3_ENDPOINT_URL = 'http://127.0.0.1:59000'
```

The keys are the ones in `tests/s3_server.py`. Stop the containers when done: `docker stop ocrd-test-postgres ocrd-test-valkey ocrd-test-rustfs`.

## GPU

Only `tests_gpu/` and real OCR need the PaddleOCR and vLLM environments, which are large. Set them up when a task needs them, from "Run the primary OCR engine" in the [README](../../README.md).

## Keeping this current

When a change needs a new system package or tool, add it to `tools/setup-wsl.sh` and `tools/linux-tests/Dockerfile` in the same change, and to the check above.
