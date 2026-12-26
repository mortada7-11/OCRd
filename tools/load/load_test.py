"""Puts a disposable Compose deployment under load, and checks that the service keeps its rules.

    python tools/load/load_test.py --disposable [--out results.json] SCENARIO...

    scaling   the same documents with 1, 2 and 4 workers of each role: faster, and nothing lost
    fifo      several keys at once: every cap on concurrent jobs is exact, and jobs start in order
    limits    request rate, file size, pages and storage, some with simultaneous requests
    dedupe    the same document from many keys is read once, and its files go with the last job
    gc        expired jobs, documents and files are deleted while other jobs run
    soak      dedupe, fifo, limits and longer documents for --minutes, with every container's memory
    all       the first five

The deployment is the one that `docker compose` finds in deploy/, so COMPOSE_FILE and
COMPOSE_PROJECT_NAME apply. The script pauses, restarts and scales its workers and changes its
database. Never run it where there are documents that somebody needs: --disposable says that there are
none. It needs RustFS or another S3 server as storage, and only the standard library. It removes its
jobs and revokes its keys at the end. The exit code is 1 if a check failed.

With compose.fixture.yaml no GPU is needed; the text is then made up, and the memory of the GPU workers
says nothing about real OCR. With real OCR on the CPU, one worker reads about 250 pages an hour: `scaling`
then takes over an hour, and `soak` ends up to 20 minutes after --minutes, with the round that it has begun.

`soak` fails if a container's memory at rest grows steadily and would reach the container's limit within
three days. In an hour it finds growth from about 150 MiB an hour in a worker that holds 1.4 GiB, and from
50 in a small service. A run of less than 15 minutes is a trial, which can be too short to judge that.

The script stops if more than 3,000 TCP connections of this machine are in TIME_WAIT, whoever made them.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import re
import secrets
import statistics
import subprocess
import sys
import threading
import time
import urllib.parse
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "deploy"
CORPUS = ROOT / "eval" / "corpus"
LONG = CORPUS / "corpus.pdf"  # ten scanned pages
SHORT = CORPUS / "pages" / "10-blank.png"
OUTPUTS = ["txt", "markdown", "json", "pdf_searchable", "pdf_reflowed"]
NAMED = ["json"]
"""The quickest output that holds the file name. A job for `txt` alone would get the result of an earlier
one with the same content, whatever the name."""
STALLED_SECONDS = 900  # longer than one worker with the CPU models takes for a document
SAMPLE_SECONDS = 10
WINDOW = 6  # samples: a minute, in which every worker is between two pages at least once
MEMORY_FILES = ("/sys/fs/cgroup/memory.stat", "/sys/fs/cgroup/memory.max", "/proc/meminfo")
COUNT_OBJECTS = """
import collections, boto3, botocore.config
from ocrd_v2.s3_storage import S3Settings
settings = S3Settings.from_env()
config = botocore.config.Config(s3={"addressing_style": "path"})
client = boto3.client("s3", endpoint_url=settings.endpoint_url, config=config,
                      region_name=settings.region or "us-east-1")
pages = client.get_paginator("list_objects_v2").paginate(Bucket=settings.bucket)
counts = collections.Counter(o["Key"].split("/")[0] for page in pages for o in page.get("Contents", []))
print(*(f"{name}={count}" for name, count in counts.items()))
"""
PRINT_METRICS = (
    "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8001/metrics').read().decode())"
)


# --- judgements, tested in tests/test_load_script.py ---------------------------------------------


def at_rest_by_quarter(memory: Sequence[float]) -> list[float]:
    """What a container holds between two pages, in each quarter of the run; empty if that was too short.

    It is the lowest sample of each minute, because a page needs up to 1.5 GiB more for some seconds.
    """
    quarter = len(memory) // 4
    if quarter < 2 * WINDOW:
        return []
    lowest = [
        [min(memory[start : start + WINDOW]) for start in range(n * quarter, (n + 1) * quarter - WINDOW + 1, WINDOW)]
        for n in range(4)
    ]
    return [statistics.median(values) for values in lowest]


def still_growing(memory: Sequence[float], limit: float, hours: float) -> bool:
    """Whether a container will reach its limit within three days, if it goes on like this.

    The first quarter is left out, because a service fills its pools and caches when it starts. Growth
    counts if it is larger than the noise (5 % and 24 MiB within half of the run), and steady: something
    that levels off or happens once grows in only one of the two steps between the other quarters.
    """
    if not (levels := at_rest_by_quarter(memory)):
        return False
    _, second, third, last = levels
    growth = last - second
    if growth <= max(24, 0.05 * second) or min(third - second, last - third) < growth / 5:
        return False
    return (limit - last) / (growth / (hours / 2)) < 72


def overtaking(submitted: Sequence[str], started: dict[str, float]) -> float:
    """By how many seconds a job started before one that was submitted earlier, at worst."""
    worst, latest = 0.0, float("-inf")
    for job in submitted:
        worst = max(worst, latest - started[job])
        latest = max(latest, started[job])
    return worst


def metric(text: str, name: str, **labels: str) -> float:
    """The sum of a metric's samples that have these labels."""
    total = 0.0
    for found in re.finditer(rf"^{name}(?:\{{(.*?)\}})? (\S+)", text, re.MULTILINE):
        if all(f'{label}="{value}"' in (found[1] or "") for label, value in labels.items()):
            total += float(found[2])
    return total


def memory_use(files: str) -> tuple[float, float]:
    """What a container holds and its limit, in MiB, from its MEMORY_FILES.

    `docker stats` would add the page cache, which grows with every file and is given back when needed.
    Without a limit of its own, the container has the memory of the host.
    """
    lines = [line.split() for line in files.splitlines()]
    values = {line[0]: line[1] for line in lines if len(line) > 1}
    [limit] = [line[0] for line in lines if len(line) == 1]
    held = (int(values["anon"]) + int(values["shmem"])) / 2**20
    return held, int(values["MemTotal:"]) / 2**10 if limit == "max" else int(limit) / 2**20


# --- the deployment ------------------------------------------------------------------------------


class Refused(Exception):
    """The API answered with an error."""

    def __init__(self, status: int, code: str, headers: Any) -> None:
        super().__init__(f"{status} {code}")
        self.status, self.code, self.headers = status, code, headers


class TooManyPortsError(Exception):
    """The run stopped, because this machine was running out of ports for outgoing connections."""


def in_time_wait(listing: str) -> int:
    """How many connections in the output of `netstat -an` are closed but still occupy their port."""
    return sum(line.split()[-1:] == ["TIME_WAIT"] for line in listing.splitlines())


def closed_connections() -> int:
    """The same, of this machine now."""
    if sys.platform == "win32":
        command = ["netstat", "-an", "-p", "TCP"]
        return in_time_wait(subprocess.run(command, capture_output=True, text=True, check=True).stdout)
    tables = [Path("/proc/net/tcp"), Path("/proc/net/tcp6")]
    lines = [line.split() for table in tables if table.exists() for line in table.read_text().splitlines()]
    return sum(line[3] == "06" for line in lines)


class PortGuard:
    """While the block runs, requests fail once too many ports of this machine are occupied.

    Windows has 16,384 for outgoing connections and keeps each for minutes after its connection has
    ended. When none is left, no other program of the machine can connect to anything.
    """

    active: PortGuard | None = None

    def __init__(
        self, limit: int = 3000, every: float = 2.0, count: Callable[[], int] = closed_connections
    ) -> None:
        self.limit, self.most = limit, 0
        self._every, self._count = every, count
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._watch, daemon=True)

    def _watch(self) -> None:
        while not self._stop.wait(self._every):
            try:
                self.most = max(self.most, self._count())
            except (OSError, subprocess.SubprocessError):
                self.most = self.limit + 1  # without a count nobody knows, so stop

    def __enter__(self) -> PortGuard:
        PortGuard.active = self
        self._thread.start()
        return self

    def __exit__(self, *error: object) -> None:
        PortGuard.active = None
        self._stop.set()
        self._thread.join()

    def check(self) -> None:
        if self.most > self.limit:
            raise TooManyPortsError(f"{self.most} connections in TIME_WAIT; the limit is {self.limit}")


class Connections:
    """Open connections to the API, for all clients and threads: one for each request would use up the
    ports of this machine."""

    IDLE_SECONDS = 2.0  # the API closes a connection that has been idle for 5

    def __init__(self, api: str) -> None:
        self._address = urllib.parse.urlsplit(api)
        self._idle: list[tuple[float, http.client.HTTPConnection]] = []
        self._lock = threading.Lock()

    def request(
        self, method: str, path: str, body: bytes | None = None, headers: dict[str, str] | None = None
    ) -> tuple[int, Any, bytes]:
        """The status, the headers and the body of the answer."""
        if PortGuard.active is not None:
            PortGuard.active.check()
        connection = self._take()
        try:
            connection.request(method, path, body, headers or {})
            reply = connection.getresponse()
            content = reply.read()
        except BaseException:
            connection.close()
            raise
        with self._lock:
            self._idle.append((time.monotonic(), connection))
        return reply.status, reply.headers, content

    def _take(self) -> http.client.HTTPConnection:
        with self._lock:
            while self._idle:
                since, connection = self._idle.pop()
                if time.monotonic() - since < self.IDLE_SECONDS:
                    return connection
                connection.close()
        secure = self._address.scheme == "https"
        kind = http.client.HTTPSConnection if secure else http.client.HTTPConnection
        return kind(self._address.netloc, timeout=120)


_connections: dict[str, Connections] = {}


def connections(api: str) -> Connections:
    return _connections.setdefault(api, Connections(api))


class Client:
    """One API key."""

    def __init__(self, api: str, token: str) -> None:
        self._connections, self._token = connections(api), token
        self.sources: list[str] = []

    def send(self, method: str, path: str, body: bytes | dict[str, Any] | None = None) -> bytes:
        headers = {"Authorization": f"Bearer {self._token}"}
        if isinstance(body, dict):
            headers["Content-Type"] = "application/json"
            body = json.dumps(body).encode()
        status, answered, content = self._connections.request(method, path, body, headers)
        if status >= 400:
            raise Refused(status, json.loads(content)["error"]["code"], answered)
        return content

    def ask(self, method: str, path: str, body: bytes | dict[str, Any] | None = None) -> Any:
        return json.loads(self.send(method, path, body))

    def upload(self, content: bytes, filename: str) -> str:
        """The ID of the source."""
        digest = hashlib.sha256(content).hexdigest()
        declared = {"filename": filename, "size_bytes": len(content), "sha256": digest}
        upload = self.ask("POST", "/v1/uploads", declared)["id"]
        self.send("PUT", f"/v1/uploads/{upload}/content", content)
        self.sources.append(self.ask("POST", f"/v1/uploads/{upload}/finalize")["id"])
        return self.sources[-1]

    def submit(self, source: str, outputs: Sequence[str] = OUTPUTS) -> dict[str, Any]:
        return self.ask("POST", "/v1/jobs", {"source_id": source, "outputs": list(outputs)})

    def job(self, identifier: str) -> dict[str, Any]:
        return self.ask("GET", f"/v1/jobs/{identifier}")

    def unfinished(self) -> list[str]:
        jobs = self.ask("GET", "/v1/jobs?limit=100")["jobs"]
        return [job["id"] for job in jobs if job["finished_at"] is None]

    def wait(self, identifiers: Iterable[str]) -> dict[str, dict[str, Any]]:
        """The jobs, once all have finished. They may take any time, but not stand still."""
        waiting, done = list(identifiers), {}
        progress, since = None, time.monotonic()
        while waiting:
            job = self.job(waiting[0])
            if job["finished_at"] is not None:
                done[waiting.pop(0)] = job
                since = time.monotonic()
            elif time.monotonic() - since > STALLED_SECONDS:
                # The first one may be the last in the queue, so look at all of them.
                jobs = [self.job(identifier) for identifier in waiting]
                seen = [(job["status"], job["progress"]["pages_done"]) for job in jobs]
                if seen == progress:
                    raise TimeoutError(f"{len(waiting)} jobs made no progress in {STALLED_SECONDS} s")
                progress, since = seen, time.monotonic()
            else:
                time.sleep(0.5)
        return done

    def text_of(self, identifier: str) -> str:
        """The SHA-256 of the job's text, after comparing every file with the SHA-256 that the API names."""
        items = self.ask("GET", f"/v1/jobs/{identifier}/artifacts")["artifacts"]
        for item in items:
            content = self.send("GET", f"/v1/jobs/{identifier}/artifacts/{item['id']}/content")
            if hashlib.sha256(content).hexdigest() != item["sha256"]:
                raise ValueError(f"{item['kind']} of {identifier} does not match its SHA-256")
        digests = {item["kind"]: item["sha256"] for item in items}
        if set(digests) != set(OUTPUTS):
            raise ValueError(f"{identifier} has only the artifacts {sorted(digests)}")
        return digests["txt"]


class Run:
    """The deployment, the keys that this run made, and what it found."""

    def __init__(self, api: str, admin_token: str) -> None:
        self._api = api
        self._admin = Client(api, admin_token)
        self._keys: dict[str, Client] = {}
        self.results: dict[str, Any] = {}
        self.failed: list[str] = []

    def check(self, holds: bool, what: str) -> None:
        print(("  ok      " if holds else "  FAILED  ") + what, flush=True)
        if not holds:
            self.failed.append(what)

    def key(self, **limits: int) -> Client:
        body = {
            "name": "load-test",
            "scopes": ["parse", "read", "delete"],
            "limit_overrides": {"requests_per_minute": 6000, **limits},
        }
        issued = self._admin.ask("POST", "/v1/admin/keys", body)
        self._keys[issued["key"]["id"]] = client = Client(self._api, issued["token"])
        return client

    def id_of(self, client: Client) -> str:
        return next(identifier for identifier, known in self._keys.items() if known is client)

    def clean_up(self) -> None:
        """Deletes the jobs of every key and revokes it. What fails is tried again, twice; then the
        key is revoked even if its jobs are still there."""
        self.resume()
        for last in (False, False, True):
            failure = None
            for identifier, client in list(self._keys.items()):
                try:
                    try:
                        self._delete_everything(identifier, client)
                    except Exception as error:
                        failure = error
                        if not last:
                            continue
                    self._admin.send("POST", f"/v1/admin/keys/{identifier}/revoke")
                    del self._keys[identifier]
                except Exception as error:
                    failure = error
            if failure is None:
                return
        raise failure

    def _delete_everything(self, identifier: str, client: Client) -> None:
        # A key that ran into its request limit gets tokens again only slowly.
        allowed = {"limit_overrides": {"requests_per_minute": 6000}}
        self._admin.send("PATCH", f"/v1/admin/keys/{identifier}", allowed)
        while jobs := client.ask("GET", "/v1/jobs?limit=100")["jobs"]:
            for job in jobs:
                client.send("DELETE", f"/v1/jobs/{job['id']}")
        for source in client.sources:  # those that never had a job
            try:
                client.send("DELETE", f"/v1/sources/{source}")
            except Refused as error:
                if error.status != 404:
                    raise

    # Docker Compose

    def compose(self, *arguments: str, check: bool = True) -> str:
        done = subprocess.run(
            ["docker", "compose", *arguments],
            cwd=DEPLOY, capture_output=True, text=True, encoding="utf-8", check=False,
        )
        if check and done.returncode:
            raise RuntimeError(f"docker compose {' '.join(arguments[:3])}: {done.stderr.strip().splitlines()[-1:]}")
        return done.stdout

    def scale(self, workers: int) -> None:
        roles = ("cpu-worker", "gpu-worker")
        # Docker takes paused workers for unhealthy, and `up --wait` would give up on them at once.
        deadline = time.monotonic() + 90
        while set(self.compose("ps", "--format", "{{.Health}}", *roles).split()) != {"healthy"}:
            if time.monotonic() > deadline:
                raise TimeoutError("the workers are not healthy")
            time.sleep(1)
        counts = [f"--scale={role}={workers}" for role in roles]
        options = ("--detach", "--wait", "--no-build", "--no-deps", "--no-recreate")
        self.compose("up", *options, *counts, *roles)

    @contextmanager
    def paused_workers(self) -> Iterator[None]:
        """Nothing leaves the queue meanwhile."""
        self.compose("pause", "cpu-worker", "gpu-worker")
        try:
            yield
        finally:
            self.resume()

    def resume(self) -> None:
        self.compose("unpause", "cpu-worker", "gpu-worker", check=False)

    def objects(self) -> Counter[str]:
        """How many files the storage holds, by what they are."""
        listed = self.compose("exec", "-T", "api", "python", "-c", COUNT_OBJECTS)
        pairs = (pair.split("=") for pair in listed.split())
        return Counter({name: int(count) for name, count in pairs})

    def objects_once_they_are(self, expected: Counter[str]) -> Counter[str]:
        """The same, after waiting a little for workers to delete what a finished job leaves behind."""
        deadline = time.monotonic() + 15
        while (found := self.objects()) != expected and time.monotonic() < deadline:
            time.sleep(1)
        return found

    def sql(self, statement: str) -> str:
        command = ["psql", "-U", "ocrd", "-v", "ON_ERROR_STOP=1", "-Atc", statement]
        return self.compose("exec", "-T", "postgres", *command).strip()

    def cache_hits(self) -> float:
        _, _, content = connections(self._api).request("GET", "/metrics")
        return metric(content.decode(), "ocrd_result_cache_total", outcome="hit")

    def failed_deletions(self) -> float:
        total = 0.0
        for container in self.compose("ps", "-q", "cpu-worker").split():
            total += metric(docker("exec", container, "python", "-c", PRINT_METRICS), "ocrd_gc_failures_total")
        return total


def docker(*arguments: str) -> str:
    return subprocess.run(["docker", *arguments], capture_output=True, text=True, check=True).stdout


def at_once(tasks: Iterable[Callable[[], Any]], threads: int = 16) -> list[Any]:
    """The results of the tasks, or the errors with which the API refused them."""

    def attempt(task: Callable[[], Any]) -> Any:
        try:
            return task()
        except Refused as error:
            return error

    with ThreadPoolExecutor(threads) as pool:
        return list(pool.map(attempt, tasks))


def refusals(answers: Iterable[Any]) -> Counter[str]:
    return Counter(answer.code for answer in answers if isinstance(answer, Refused))


def seconds(moment: str) -> float:
    return datetime.fromisoformat(moment).timestamp()


def new_name(suffix: str) -> str:
    """A name of its own keeps the service from answering with the result of an earlier job."""
    return f"{secrets.token_hex(6)}{suffix}"


# --- scenarios -----------------------------------------------------------------------------------


def scaling(run: Run, documents: int) -> None:
    content = LONG.read_bytes()
    measured = {}
    for workers in (1, 2, 4):
        run.scale(workers)
        key = run.key(concurrent_jobs=documents)
        sources = at_once(lambda: key.upload(content, new_name(".pdf")) for _ in range(documents))
        started = time.monotonic()
        jobs = at_once(lambda source=source: key.submit(source)["id"] for source in sources)
        finished = key.wait(jobs).values()
        wall = time.monotonic() - started
        statuses = dict(Counter(job["status"] for job in finished))
        texts = set(at_once(lambda job=job: key.text_of(job) for job in jobs))
        pages = sum(job["progress"]["pages_done"] for job in finished)
        measured[workers] = {"seconds": round(wall, 1), "pages_an_hour": round(pages / wall * 3600)}
        run.check(statuses == {"completed": documents}, f"{workers} workers of each role: {statuses}")
        run.check(
            pages == 10 * documents and len(texts) == 1,
            f"{pages} pages in {wall:.1f} s, {len(texts)} different texts",
        )
    run.scale(1)
    run.results["scaling"] = {"documents": documents, "by_workers": measured}
    share = measured[4]["seconds"] / measured[1]["seconds"]
    run.check(share < 0.6, f"four workers of each role take {share:.0%} of the time of one")


def fifo(run: Run, workers: int) -> None:
    run.scale(workers)
    content = SHORT.read_bytes()
    caps = [2, 4, 8]
    keys = [run.key(concurrent_jobs=cap) for cap in caps]
    sources = [at_once([lambda key=key: key.upload(content, new_name(".png"))] * 12) for key in keys]
    with run.paused_workers():
        # One after the other, taking turns, so that the order of submission is certain. Each key
        # keeps one slot free.
        order = []
        for turn in range(max(caps) - 1):
            for key, cap, mine in zip(keys, caps, sources):
                if turn < cap - 1:
                    order.append((key, key.submit(mine[turn], NAMED)["id"]))
        # Then all the others at the same time.
        tasks = [
            lambda key=key, source=source: key.submit(source, NAMED)["id"]
            for key, cap, mine in zip(keys, caps, sources)
            for source in mine[cap - 1 :]
        ]
        answers = at_once(tasks, threads=len(tasks))
        refused = refusals(answers)
        run.check(
            refused == {"too_many_concurrent_jobs": len(tasks) - len(keys)},
            f"{len(tasks)} simultaneous jobs for {len(keys)} free slots: refused {dict(refused)}",
        )
        active = [len(key.unfinished()) for key in keys]
        run.check(active == caps, f"unfinished jobs of each key: {active}, with caps of {caps}")
    jobs = [job for _, job in order]
    started = {job: seconds(key.wait([job])[job]["started_at"]) for key, job in order}
    lead = overtaking(jobs, started)
    # Workers that take jobs at the same moment can record their starts in either order.
    allowed = 0 if workers == 1 else 1
    run.check(lead <= allowed, f"{workers} workers of each role: a job overtook another by {lead:.3f} s at most")
    if workers == 1:
        log = run.compose("logs", "gpu-worker")
        parsed = [job for job in re.findall(r"Job (job_\w+) left the parse stage", log) if job in started]
        run.check(parsed == jobs, "the GPU worker read the documents in the order of submission")

    # The caps hold while jobs come and go, too.
    most = under_pressure(keys, caps, content)
    run.check(most == caps, f"most unfinished jobs of each key under load: {most}, with caps of {caps}")
    run.results.setdefault("fifo", []).append({"workers": workers, "overtaken_by_s": lead, "most_active": most})


def under_pressure(keys: list[Client], caps: list[int], content: bytes) -> list[int]:
    """Each key keeps submitting for a while; returns the most unfinished jobs that each had."""
    end = time.monotonic() + 15
    most = [0] * len(keys)

    def submit(key: Client) -> None:
        while time.monotonic() < end:
            source = key.upload(content, new_name(".png"))
            while time.monotonic() < end:
                try:
                    key.submit(source, NAMED)
                    break
                except Refused as error:
                    if error.code != "too_many_concurrent_jobs":
                        raise
                    time.sleep(0.05)

    def watch(index: int) -> None:
        while time.monotonic() < end:
            most[index] = max(most[index], len(keys[index].unfinished()))
            time.sleep(0.1)

    with ThreadPoolExecutor(32) as pool:
        running = [pool.submit(watch, index) for index in range(len(keys))]
        # More clients than slots, so that they compete for the last one.
        running += [pool.submit(submit, key) for key, cap in zip(keys, caps) for _ in range(cap + 1)]
        for task in running:
            task.result()
    for key in keys:
        key.wait(key.unfinished())
    return most


def limits(run: Run) -> None:
    content = SHORT.read_bytes()

    slow = run.key(requests_per_minute=30)
    begun = time.monotonic()
    answers = at_once([lambda: slow.ask("GET", "/v1/jobs")] * 100)
    regained = (time.monotonic() - begun) * 30 / 60
    refused = [answer for answer in answers if isinstance(answer, Refused)]
    allowed = len(answers) - len(refused)
    run.check(30 <= allowed <= 31 + regained, f"100 requests with 30 a minute: {allowed} allowed")
    run.check(
        all(answer.code == "rate_limited" and int(answer.headers["Retry-After"]) > 0 for answer in refused),
        f"the others: {dict(refusals(refused))}, each with Retry-After",
    )

    small = run.key(upload_bytes=len(content) - 1)
    codes = refusals(at_once([lambda: small.upload(content, new_name(".png"))]))
    run.check(codes == {"file_too_large": 1}, f"a file one byte over the limit: {dict(codes)}")

    short = run.key(pages_per_document=9)
    job = short.submit(short.upload(LONG.read_bytes(), new_name(".pdf")))["id"]
    error = short.wait([job])[job]["error"] or {}
    run.check(error.get("code") == "too_many_pages", f"ten pages with nine allowed: {error.get('code')}")

    room_for_three = run.key(storage_bytes=len(content) * 3 + 1)
    codes = refusals(at_once([lambda: room_for_three.upload(content, new_name(".png"))] * 8, threads=8))
    run.check(
        codes == {"storage_quota_exceeded": 5}, f"eight simultaneous uploads with room for three: {dict(codes)}"
    )
    run.results.setdefault("limits", []).append({"allowed_of_100_requests": allowed})


def dedupe(run: Run, others: int = 8) -> None:
    content, name = LONG.read_bytes(), new_name(".pdf")
    first, *rest = [run.key() for _ in range(others + 1)]
    before = run.objects()
    original = first.submit(first.upload(content, name))["id"]
    first.wait([original])
    text = first.text_of(original)
    hits = run.cache_hits()

    sources = at_once(lambda key=key: key.upload(content, name) for key in rest)
    answers = at_once(
        [lambda key=key, source=source: key.submit(source) for key, source in zip(rest, sources)],
        threads=others,
    )
    hits = run.cache_hits() - hits
    done = sum(answer["status"] == "completed" for answer in answers)
    run.check(done == others == hits, f"the same document from {others} other keys: {done} completed at once, {hits:.0f} hits")
    expected = before + Counter({"artifacts": len(OUTPUTS), "documents": others + 1})
    stored = run.objects_once_they_are(expected)
    run.check(stored == expected, f"files for {others + 1} jobs: {dict(stored - before)}")

    jobs = [(first, original), *((key, answer["id"]) for key, answer in zip(rest, answers))]
    kept = True
    while jobs:  # the original first: the others must keep its files
        key, job = jobs.pop(0)
        key.send("DELETE", f"/v1/jobs/{job}")
        kept = kept and all(key.text_of(job) == text for key, job in jobs)
    run.check(kept, "after each deletion, the jobs that were left still had all their files")
    after = run.objects_once_they_are(before)
    run.check(after == before, f"files after the last deletion: {dict(after)}, before the first job: {dict(before)}")
    run.results.setdefault("dedupe", []).append({"jobs": others + 1, "hits": hits, "files": dict(stored - before)})


def gc(run: Run, documents: int = 100) -> None:
    content = SHORT.read_bytes()
    before = run.objects()
    old, busy = run.key(concurrent_jobs=documents), run.key()
    sources = at_once([lambda: old.upload(content, new_name(".png"))] * documents)
    jobs = at_once(lambda source=source: old.submit(source)["id"] for source in sources)
    old.wait(jobs)
    stored = run.objects()
    # Other work, which must not notice anything.
    long = [busy.upload(LONG.read_bytes(), new_name(".pdf")) for _ in range(4)]
    running = [busy.submit(source)["id"] for source in long]

    owner = run.id_of(old)
    past = "expires_at = expires_at - interval '30 days'"
    run.sql(
        f"begin; update artifacts set {past} where job_id in (select id from jobs where key_id = '{owner}');"
        f" update sources set {past} where key_id = '{owner}';"
        f" update jobs set {past} where key_id = '{owner}'; commit"
    )
    codes = refusals(at_once([lambda: old.job(jobs[0])]))
    run.check(codes == {"job_not_found": 1}, f"an expired job is gone at once: {dict(codes)}")
    count = "select (select count(*) from jobs where key_id = '{0}') + (select count(*) from sources where key_id = '{0}')"
    begun = time.monotonic()
    run.compose("restart", "cpu-worker")  # it collects when it starts, and then every hour
    while (rows := int(run.sql(count.format(owner)))) and time.monotonic() - begun < 300:
        time.sleep(1)
    took = time.monotonic() - begun
    run.check(rows == 0, f"{documents} expired jobs and their documents: {rows} rows left after {took:.0f} s")
    statuses = dict(Counter(job["status"] for job in busy.wait(running).values()))
    texts = {busy.text_of(job) for job in running}
    run.check(statuses == {"completed": 4} and len(texts) == 1, f"jobs that ran meanwhile: {statuses}")
    for job in running:
        busy.send("DELETE", f"/v1/jobs/{job}")
    after = run.objects_once_they_are(before)
    run.check(after == before, f"files: {dict(before)} before, {dict(stored)} when stored, {dict(after)} afterwards")
    failures = run.failed_deletions()
    run.check(failures == 0, f"deletions that failed: {failures:.0f}")
    run.results["gc"] = {"jobs": documents, "files_deleted": (stored - before).total(), "seconds": round(took, 1)}


class MemorySampler:
    """While the block runs, reads what each container holds."""

    def __init__(self, names: Sequence[str]) -> None:
        self.samples: dict[str, list[tuple[float, float]]] = {name: [] for name in names}  # second, MiB
        self.limits: dict[str, float] = {}
        self.missed = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._sample, daemon=True)

    def _sample(self) -> None:
        begun = time.monotonic()
        while not self._stop.wait(SAMPLE_SECONDS):
            for name, samples in self.samples.items():
                try:
                    held, self.limits[name] = memory_use(docker("exec", name, "cat", *MEMORY_FILES))
                    samples.append((time.monotonic() - begun, held))
                except subprocess.CalledProcessError as error:
                    self.missed += "is paused" not in (error.stderr or "")  # by `fifo`
                except (OSError, ValueError, KeyError):
                    self.missed += 1

    def __enter__(self) -> MemorySampler:
        self._thread.start()
        return self

    def __exit__(self, *error: object) -> None:
        self._stop.set()
        self._thread.join()


def soak(run: Run, minutes: float, out: Path | None) -> None:
    run.scale(1)
    sampler = MemorySampler(run.compose("ps", "--format", "{{.Name}}").split())
    end = time.monotonic() + minutes * 60
    rounds = 0
    try:
        with sampler:
            while time.monotonic() < end:
                rounds += 1
                print(f"-- round {rounds}, {(end - time.monotonic()) / 60:.0f} minutes left", flush=True)
                try:
                    soak_round(run)
                except Exception as error:  # the next rounds still show what happens to the memory
                    run.check(False, f"round {rounds} broke off: {type(error).__name__}: {error}")
                run.clean_up()
    finally:
        run.results["soak"] = {"minutes": minutes, "rounds": rounds, "memory": judge_memory(run, sampler, minutes)}
        if out:
            rows = [f"{name},{s:.0f},{mib:.1f}" for name, used in sampler.samples.items() for s, mib in used]
            out.with_suffix(".memory.csv").write_text("container,second,mib\n" + "\n".join(rows) + "\n")
        inspected = "{{.Name}} {{.State.Status}} {{.RestartCount}} {{.State.OOMKilled}}"
        states = docker("inspect", "-f", inspected, *sampler.samples)
        odd = [state for state in states.splitlines() if not state.endswith(" running 0 false")]
        run.check(not odd, f"containers that stopped, restarted or ran out of memory: {odd}")


def soak_round(run: Run) -> None:
    dedupe(run)
    fifo(run, 1)
    limits(run)
    key, content = run.key(), LONG.read_bytes()
    sources = [key.upload(content, new_name(".pdf")) for _ in range(8)]
    jobs = [key.submit(source)["id"] for source in sources]
    statuses = dict(Counter(job["status"] for job in key.wait(jobs).values()))
    run.check(statuses == {"completed": 8}, f"eight documents of ten pages: {statuses}")


def judge_memory(run: Run, sampler: MemorySampler, minutes: float) -> dict[str, Any]:
    run.check(not sampler.missed, f"samples of the memory that failed: {sampler.missed}")
    memory = {}
    for name, samples in sampler.samples.items():
        held = [mib for _, mib in samples]
        levels = [round(level) for level in at_rest_by_quarter(held)]
        if levels:
            limit, hours = sampler.limits[name], (samples[-1][0] - samples[0][0]) / 3600
            what = f"{name}: {levels} MiB at rest by quarter, {max(held):.0f} at most, limit {limit:.0f}"
            run.check(not still_growing(held, limit, hours), what)
        elif minutes >= 15:
            run.check(False, f"{name}: {len(held)} samples are too few to judge")
        else:
            print(f"  -       {name}: not judged, the run was too short", flush=True)
        memory[name] = {
            "mib_at_rest_by_quarter": levels,
            "mib_peak": round(max(held, default=0)),
            "mib_limit": round(sampler.limits.get(name, 0)),
            "samples": len(held),
        }
    return memory


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    names = ["scaling", "fifo", "limits", "dedupe", "gc", "soak", "all"]
    parser.add_argument("scenarios", nargs="+", choices=names, metavar="SCENARIO")
    parser.add_argument("--disposable", action="store_true", required=True)
    parser.add_argument("--api", default="http://127.0.0.1:8000")
    parser.add_argument("--key-file", type=Path, default=DEPLOY / "secrets" / "bootstrap_admin_key")
    parser.add_argument("--documents", type=int, default=16, help="for scaling, of ten pages each")
    parser.add_argument("--minutes", type=float, default=60, help="for soak")
    parser.add_argument("--out", type=Path, help="where to write the measurements, as JSON")
    arguments = parser.parse_args(argv)

    def both(run: Run) -> None:
        fifo(run, 1)
        fifo(run, 4)
        run.scale(1)

    steps: dict[str, Callable[[Run], None]] = {
        "scaling": lambda run: scaling(run, arguments.documents),
        "fifo": both,
        "limits": limits,
        "dedupe": dedupe,
        "gc": gc,
        "soak": lambda run: soak(run, arguments.minutes, arguments.out),
    }
    chosen = names[:5] if "all" in arguments.scenarios else arguments.scenarios
    run = Run(arguments.api, arguments.key_file.read_text(encoding="utf-8").strip())
    began = datetime.now().astimezone().isoformat(timespec="seconds")
    most, ran = 0, []
    for name in chosen:
        print(f"== {name}", flush=True)
        ran.append(name)
        interrupted = False
        begun = time.monotonic()
        with PortGuard() as guard:
            try:
                steps[name](run)
            except Exception as error:  # the other scenarios can still say something
                run.check(False, f"{name} broke off: {type(error).__name__}: {error}")
            except KeyboardInterrupt:
                run.check(False, f"{name} was interrupted")
                interrupted = True
        most = max(most, guard.most)
        try:
            run.clean_up()
        except Exception as error:
            run.check(False, f"cleaning up after {name} broke off: {type(error).__name__}: {error}")
        print(f"   {time.monotonic() - begun:.0f} s, {guard.most} connections in TIME_WAIT at most", flush=True)
        if guard.most > guard.limit:
            left = ", ".join(chosen[len(ran) :]) or "nothing"
            run.check(False, f"stopped at {guard.most} connections in TIME_WAIT, {left} not run")
        if interrupted or guard.most > guard.limit:
            break
    if arguments.out:
        report = {"started": began, "scenarios": ran, "failed": run.failed, "time_wait_peak": most, **run.results}
        arguments.out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"{len(run.failed)} checks failed" if run.failed else "Every check passed")
    return 1 if run.failed else 0


if __name__ == "__main__":
    sys.exit(main())
