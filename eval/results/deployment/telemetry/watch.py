"""Prints, with the time, every change of the GPU worker's readiness, of vLLM and of the given jobs.

    python watch.py <seconds> <job ID>...    as ../telemetry-rtx-5090.md uses it

The containers are those of the Compose project COMPOSE_PROJECT_NAME. The readiness is asked inside the
worker's container, about once a second.
"""

import os
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime

from load import job

PROBE = """
import json, sys, time, urllib.error, urllib.request
end = time.monotonic() + float(sys.argv[1])
while time.monotonic() < end:
    try:
        reply = urllib.request.urlopen('http://127.0.0.1:8001/readyz', timeout=20)
    except urllib.error.HTTPError as error:
        reply = error
    engine = json.load(reply)['dependencies']['engine']['status']
    print('GPU worker: /readyz', reply.status, 'engine', engine, flush=True)
    time.sleep(1)
"""
VLLM = "{{.State.Status}} {{.State.Health.Status}}"
PROJECT = os.environ.get("COMPOSE_PROJECT_NAME", "ocrd-t33")
seen = {}


def note(what, state):
    if seen.get(what) != state:
        seen[what] = state
        print(datetime.now(UTC).strftime("%H:%M:%S"), what, state, flush=True)


def readiness(process):
    for line in process.stdout:
        note(*line.strip().split(": ", 1))


worker = subprocess.Popen(
    ["docker", "exec", "-i", f"{PROJECT}-gpu-worker-1", "python3", "-c", PROBE, sys.argv[1]],
    stdout=subprocess.PIPE,
    text=True,
)
threading.Thread(target=readiness, args=(worker,), daemon=True).start()
end = time.monotonic() + float(sys.argv[1])
while time.monotonic() < end:
    found = subprocess.run(
        ["docker", "inspect", "--format", VLLM, f"{PROJECT}-vllm-1"], capture_output=True, text=True
    )
    note("vLLM", found.stdout.strip() or "not created")
    for identifier in sys.argv[2:]:
        note(identifier[:12], job(identifier))
    time.sleep(1)
worker.terminate()  # the clock of a container can be slower than ours, by 6 % on WSL 2
worker.wait(30)
