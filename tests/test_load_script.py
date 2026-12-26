"""The judgements of tools/load/load_test.py. The script itself needs a running deployment."""

import csv
import importlib.util
import itertools
import json
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "tools" / "load" / "load_test.py"
spec = importlib.util.spec_from_file_location("load_test", SCRIPT)
load_test = importlib.util.module_from_spec(spec)
spec.loader.exec_module(load_test)


def an_hour(at_rest):
    """Samples of a worker every 10 s: some of them fall into the peak that each page has."""
    noise = [0, 1100, 40, 15, 1400, 25, 0, 30, 700]
    return [at_rest(n / 360) + noise[n % len(noise)] for n in range(360)]


@pytest.mark.parametrize(
    ("memory", "limit", "growing"),
    [
        (an_hour(lambda hour: 1400), 10240, False),
        # Reaches the limit in about a day and a half.
        (an_hour(lambda hour: 1400 + 250 * hour), 10240, True),
        # Caches that fill up during the first part of the run.
        (an_hour(lambda hour: 1400 + 250 * min(hour, 0.35)), 10240, False),
        # One step up, as from a larger document than before.
        (an_hour(lambda hour: 1400 + 200 * (hour > 0.6)), 10240, False),
        (an_hour(lambda hour: 20 + 20 * hour), 512, False),  # too little to tell from noise
        (an_hour(lambda hour: 1400 + 250 * hour), 10**6, False),  # would take months
    ],
)
def test_memory_that_will_reach_the_limit_is_told_from_memory_that_levels_off(memory, limit, growing):
    assert load_test.still_growing(memory, limit, hours=1) is growing


STORED = Path(__file__).parents[1] / "eval" / "results" / "deployment" / "raw"


def stored_memory(file, begin, end):
    """What each container of a recorded run held, with the time from ``begin`` to ``end``."""
    found = {}
    with open(STORED / "rtx-5090" / file, encoding="utf-8") as lines:
        for row in csv.DictReader(lines):
            if row["row"] == "c" and row["name"] != "sampler" and begin <= row["time_utc"][11:19] <= end:
                found.setdefault(row["name"], []).append(int(row["anon_mib"]) + int(row["shmem_mib"]))
    return found


@pytest.mark.parametrize("first", range(5))  # sampled every 2 s, and by the script every 10
def test_the_recorded_leak_of_the_gpu_workers_is_found_and_nothing_else_is(first):
    """The same load without MALLOC_ARENA_MAX, until the first worker was killed, and with it."""

    def growing(memory, hours):
        # The limit was 4 GB for the GPU workers. The others had more than 512 MB.
        return {
            name
            for name, used in memory.items()
            if load_test.still_growing(used[first::5], 4096 if "gpu" in name else 512, hours)
        }

    leaking = stored_memory("containers-multi2a.csv", "21:49:00", "21:59:30")
    fixed = stored_memory("containers-arena.csv", "18:17:40", "18:39:50")

    assert growing({n: m for n, m in leaking.items() if n != "vllm-1"}, 10.5 / 60) == {
        "gpu-worker-1", "gpu-worker-2"
    }
    assert growing({n: m for n, m in fixed.items() if n != "vllm-1"}, 22 / 60) == set()


def test_a_run_that_is_too_short_is_not_judged():
    assert load_test.at_rest_by_quarter([300.0, 900.0] * 23) == []
    assert load_test.at_rest_by_quarter([300.0, 900.0] * 24) == [300] * 4


def test_how_far_a_job_overtook_an_earlier_one():
    submitted = ["a", "b", "c", "d"]

    assert load_test.overtaking(submitted, {"a": 1.0, "b": 2.0, "c": 3.0, "d": 4.0}) == 0
    assert load_test.overtaking(submitted, {"a": 1.0, "b": 3.5, "c": 3.0, "d": 4.0}) == 0.5
    assert load_test.overtaking(submitted, {"a": 9.0, "b": 2.0, "c": 3.0, "d": 4.0}) == 7


def test_a_metric_is_added_up_over_its_other_labels():
    text = (
        "# TYPE ocrd_gc_failures counter\n"
        'ocrd_gc_failures_total{kind="job"} 2.0\n'
        'ocrd_gc_failures_total{kind="source"} 1.0 # {trace_id="1"} 1.0\n'
        'ocrd_result_cache_total{outcome="hit"} 7.0\n'
        'ocrd_result_cache_total{outcome="miss"} 9.0\n'
        "ocrd_jobs_submitted_total 16.0\n"
    )

    assert load_test.metric(text, "ocrd_gc_failures_total") == 3
    assert load_test.metric(text, "ocrd_result_cache_total", outcome="hit") == 7
    assert load_test.metric(text, "ocrd_jobs_submitted_total") == 16
    assert load_test.metric(text, "ocrd_not_there_total") == 0


def test_the_page_cache_does_not_count_as_memory_in_use():
    """RustFS's grew by over 100 MiB in 20 minutes of the recorded run. The kernel takes it back when it must."""
    stat = "anon 104857600\nfile 367001600\nshmem 52428800\nactive_file 314572800\n"
    host = "MemTotal:       65536000 kB\nMemFree:  1000 kB\n"

    assert load_test.memory_use(stat + "2147483648\n" + host) == (150, 2048)
    assert load_test.memory_use(stat + "max\n" + host) == (150, 64000)


class Clock:
    """Stands in for the module `time`: sleeping takes no time."""

    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


@pytest.fixture
def clock(monkeypatch):
    monkeypatch.setattr(load_test, "time", Clock())
    return load_test.time


def test_a_batch_may_take_long_as_long_as_pages_are_read(clock, monkeypatch):
    """One worker with the CPU models needs 40 minutes for these. The first to be asked for is the last
    in the queue, because the jobs are submitted at the same time."""
    pages_read = lambda: clock.now / 15

    def job(self, identifier):
        done = min(10, max(0, int(pages_read() - 10 * identifier)))
        finished = "2026-12-25T20:00:00Z" if done == 10 else None
        return {"status": "running", "finished_at": finished, "progress": {"pages_done": done}}

    monkeypatch.setattr(load_test.Client, "job", job)
    client = load_test.Client("http://127.0.0.1:1", "key")

    assert set(client.wait(reversed(range(16)))) == set(range(16))
    assert 2400 <= clock.now < 2500


def test_a_batch_that_stands_still_is_given_up(clock, monkeypatch):
    stuck = {"status": "running", "finished_at": None, "progress": {"pages_done": 3}}
    monkeypatch.setattr(load_test.Client, "job", lambda self, identifier: stuck)

    with pytest.raises(TimeoutError):
        load_test.Client("http://127.0.0.1:1", "key").wait(["a", "b"])
    assert clock.now < 3600


# --- the script as a whole, with stand-ins for Docker, the API and the scenarios ---


class FakeApi:
    """The admin's and the keys' requests of a clean-up, some of which fail."""

    def __init__(self):
        self.jobs, self.revoked, self.issued, self.failures = {}, [], 0, []

    def request(self, method, path, body=None, headers=None):
        if load_test.PortGuard.active is not None:
            load_test.PortGuard.active.check()
        token = headers["Authorization"].removeprefix("Bearer ")
        if (method, token) in self.failures:
            self.failures.remove((method, token))
            raise ConnectionResetError(method)
        answer = {}
        if (method, path) == ("POST", "/v1/admin/keys"):
            self.issued += 1
            answer = {"key": {"id": f"k{self.issued}"}, "token": f"t{self.issued}"}
        elif path.endswith("/revoke"):
            self.revoked.append(path.split("/")[-2])
        elif method == "DELETE":
            self.jobs[token].remove(path.split("/")[-1])
        elif path.startswith("/v1/jobs"):
            answer = {"jobs": [{"id": job} for job in self.jobs.get(token, [])]}
        return 200, {}, json.dumps(answer).encode()


@pytest.fixture
def api(monkeypatch):
    fake = FakeApi()
    monkeypatch.setattr(load_test, "connections", lambda address: fake)
    monkeypatch.setattr(load_test.Run, "compose", lambda self, *arguments, check=True: "")
    monkeypatch.setattr(load_test, "closed_connections", lambda: 0)
    return fake


@pytest.fixture
def script(api, tmp_path, monkeypatch):
    """Runs the script with these scenarios instead of its own; returns the exit code and the report."""
    (tmp_path / "admin-key").write_text("admin", encoding="utf-8")

    def run(**scenarios):
        for name, scenario in scenarios.items():
            monkeypatch.setattr(load_test, name, scenario)
        out = tmp_path / "results.json"
        code = load_test.main(
            [*scenarios, "--disposable", "--key-file", str(tmp_path / "admin-key"), "--out", str(out)]
        )
        return code, json.loads(out.read_text(encoding="utf-8"))

    return run


def test_a_run_that_was_stopped_for_the_ports_does_not_pass(script, monkeypatch):
    """Also if no request came after the guard had seen too many."""

    class Alarmed(load_test.PortGuard):
        def __init__(self):
            super().__init__(every=0.001, count=lambda: 5000)

    monkeypatch.setattr(load_test, "PortGuard", Alarmed)

    code, report = script(limits=lambda run: time.sleep(0.1), dedupe=lambda run: None)

    assert code == 1
    assert report["scenarios"] == ["limits"]
    assert any("5000 connections" in failure and "dedupe" in failure for failure in report["failed"])


def test_a_key_is_revoked_although_a_request_of_the_clean_up_failed(script, api):
    def scenario(run):
        run.key()
        run.key()
        api.jobs = {"t1": ["a"], "t2": ["b", "c"]}
        api.failures = [("DELETE", "t2"), ("GET", "t1"), ("POST", "admin")]

    code, report = script(limits=scenario)

    assert (code, report["failed"]) == (0, [])
    assert api.jobs == {"t1": [], "t2": []}
    assert sorted(api.revoked) == ["k1", "k2"]


def test_a_key_whose_jobs_cannot_be_deleted_is_revoked_and_reported(script, api):
    def scenario(run):
        run.key()
        api.jobs = {"t1": ["a"]}
        api.failures = [("DELETE", "t1")] * 100

    code, report = script(limits=scenario)

    assert api.revoked == ["k1"]
    assert code == 1 and any("cleaning up" in failure for failure in report["failed"])


def test_an_interrupted_run_cleans_up_and_writes_its_report(script, api):
    def scenario(run):
        run.key()
        api.jobs = {"t1": ["a"]}
        raise KeyboardInterrupt

    code, report = script(limits=scenario, dedupe=lambda run: pytest.fail("started another scenario"))

    assert code == 1 and any("interrupted" in failure for failure in report["failed"])
    assert api.jobs == {"t1": []} and api.revoked == ["k1"]


@pytest.fixture
def soak(api, tmp_path, monkeypatch):
    """Soaks for about a second, with a sample every few milliseconds; returns the run and the CSV file."""

    def run(round_, stats):
        def docker(*arguments):
            return "/w-1 running 0 false\n" if arguments[0] == "inspect" else stats()

        monkeypatch.setattr(load_test, "docker", docker)
        monkeypatch.setattr(load_test, "SAMPLE_SECONDS", 0.005)
        monkeypatch.setattr(load_test.Run, "scale", lambda self, workers: None)
        monkeypatch.setattr(load_test.Run, "compose", lambda self, *arguments, check=True: "w-1\n")
        monkeypatch.setattr(load_test, "soak_round", round_)
        running = load_test.Run("http://127.0.0.1:1", "admin")
        load_test.soak(running, 1 / 60, tmp_path / "soak.json")
        return running, (tmp_path / "soak.memory.csv").read_text(encoding="utf-8")

    return run


def stats_of(mebibytes):
    return f"anon {mebibytes * 2**20}\nshmem 0\n{4 * 2**30}\nMemTotal: 65536000 kB\n"


def test_a_soak_judges_the_memory_although_a_round_failed(soak):
    rounds = []

    def one_round(run):
        time.sleep(0.05)
        rounds.append(run)
        if len(rounds) == 2:
            raise TimeoutError("2 jobs made no progress")

    run, samples = soak(one_round, lambda: stats_of(300))

    assert [failure for failure in run.failed if "round 2 broke off" in failure] == run.failed
    assert len(rounds) > 2
    assert run.results["soak"]["memory"]["w-1"]["mib_at_rest_by_quarter"] == [300] * 4
    assert samples.count("w-1,") > 48


def test_a_soak_fails_for_a_container_that_keeps_growing(soak):
    begun = time.monotonic()

    run, _ = soak(lambda run: time.sleep(0.05), lambda: stats_of(300 + int(500 * (time.monotonic() - begun))))

    assert len(run.failed) == 1 and "w-1" in run.failed[0]


def test_a_paused_container_is_not_a_failed_sample(soak):
    """`fifo` pauses the workers for a while."""
    answers = itertools.cycle(["paused", "running", "running"])

    def stats():
        if next(answers) == "paused":
            message = "Error response from daemon: container 1f is paused, unpause the container before exec"
            raise subprocess.CalledProcessError(1, "docker", stderr=message)
        return stats_of(300)

    run, _ = soak(lambda run: time.sleep(0.05), stats)

    assert run.failed == []


@pytest.fixture
def server():
    """Answers every request, and records the ports that they came from."""
    ports = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            ports.append(self.client_address[1])
            refused = self.path == "/refused"
            body = json.dumps({"error": {"code": "too_many"}} if refused else {"path": self.path}).encode()
            self.send_response(429 if refused else 200)
            self.send_header("Retry-After", "7")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *arguments):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as running:
        running.daemon_threads = True
        threading.Thread(target=running.serve_forever, daemon=True).start()
        yield f"http://127.0.0.1:{running.server_port}", ports
        running.shutdown()


def test_requests_share_connections(server):
    """An hour of load with a connection for each request uses up the ports of the machine."""
    api, ports = server
    clients = [load_test.Client(api, "key-a"), load_test.Client(api, "key-b")]

    for _ in range(5):
        tasks = [lambda client=client: client.ask("GET", "/v1/jobs") for client in clients * 20]
        assert load_test.at_once(tasks, threads=8) == [{"path": "/v1/jobs"}] * 40

    assert len(ports) == 200
    assert len(set(ports)) <= 8


def test_a_refusal_has_its_code_and_headers_and_keeps_the_connection(server):
    api, ports = server
    client = load_test.Client(api, "key")

    [refused] = load_test.at_once([lambda: client.ask("GET", "/refused")])
    client.ask("GET", "/v1/jobs")

    assert (refused.status, refused.code, refused.headers["Retry-After"]) == (429, "too_many", "7")
    assert len(set(ports)) == 1


def test_the_load_stops_before_the_machine_runs_out_of_ports(server):
    api, ports = server
    client = load_test.Client(api, "key")
    closed = iter([10, 2999, 3001])

    with load_test.PortGuard(limit=3000, every=0.01, count=lambda: next(closed, 3001)) as guard:
        with pytest.raises(load_test.TooManyPortsError):
            while True:
                client.ask("GET", "/v1/jobs")
                time.sleep(0.001)
    sent = len(ports)

    assert guard.most == 3001
    client.ask("GET", "/v1/jobs")  # the guard is gone, so the script can clean up
    assert len(ports) == sent + 1


def test_connections_that_wait_to_be_forgotten_are_counted():
    assert load_test.closed_connections() >= 0
    windows = (
        "  TCP    127.0.0.1:50001        127.0.0.1:55300        TIME_WAIT\n"
        "  TCP    127.0.0.1:50002        127.0.0.1:55300        ESTABLISHED\n"
        "  TCP    0.0.0.0:135            0.0.0.0:0              LISTENING\n"
    )
    assert load_test.in_time_wait(windows) == 1
