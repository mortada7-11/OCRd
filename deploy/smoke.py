"""Parses a Word document and a scan through the running stack: upload, job, artifacts.

``smoke.sh`` runs it in the stack's `smoke` service. It needs only the standard library.
"""

import hashlib
import json
import os
import secrets
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

API = os.environ["SMOKE_API_URL"]
# The JSON and the searchable PDF hold the file name, see `parse`.
OUTPUTS = ["txt", "markdown", "json", "pdf_searchable", "pdf_reflowed"]
JOB_SECONDS = float(os.environ.get("SMOKE_JOB_SECONDS", "600"))
HERE = Path(__file__).parent
DOCUMENTS = [
    # (file, the engine that must have read it, text that must be in it)
    ("office-fr-ar.docx", "pdfium", "Rapport trimestriel"),  # converted by LibreOffice, no OCR
    ("01-french-article.png", None, os.environ["SMOKE_OCR_TEXT"]),
]


def token() -> str:
    key = os.environ.get("SMOKE_API_KEY") or Path(os.environ["SMOKE_API_KEY_FILE"]).read_text()
    if not key.strip():
        sys.exit("There is no API key: run `SMOKE_API_KEY=ocrd_... ./smoke.sh` with an admin key.")
    return key.strip()


def call(method: str, path: str, body: bytes | dict | None = None) -> bytes:
    headers = {"Authorization": f"Bearer {TOKEN}"}
    if isinstance(body, dict):
        headers["Content-Type"] = "application/json"
        body = json.dumps(body).encode()
    request = urllib.request.Request(API + path, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=120) as reply:
            return reply.read()
    except urllib.error.HTTPError as error:
        sys.exit(f"{method} {path} answered {error.code}: {error.read().decode()}")


def wait_until_ready() -> None:
    deadline = time.monotonic() + 120
    while True:
        try:
            with urllib.request.urlopen(f"{API}/readyz", timeout=10):
                return
        except OSError as error:
            if time.monotonic() > deadline:
                sys.exit(f"The API is not ready: {error}")
            time.sleep(1)


def parse(content: bytes, filename: str) -> dict:
    """Upload a document and run a job on it, and return the finished job.

    The document gets a new name every time. Otherwise the service could answer with the
    result of an earlier job, and the stack would pass without converting or reading anything.
    """
    declared = {
        "filename": f"{secrets.token_hex(4)}-{filename}",
        "size_bytes": len(content),
        "sha256": hashlib.sha256(content).hexdigest(),
    }
    upload = json.loads(call("POST", "/v1/uploads", declared))
    call("PUT", f"/v1/uploads/{upload['id']}/content", content)
    source = json.loads(call("POST", f"/v1/uploads/{upload['id']}/finalize"))
    job = json.loads(call("POST", "/v1/jobs", {"source_id": source["id"], "outputs": OUTPUTS}))
    deadline = time.monotonic() + JOB_SECONDS
    while job["finished_at"] is None:
        if time.monotonic() > deadline:
            sys.exit(
                f"{filename}: the job is still {job['status']} after {JOB_SECONDS:g} s. A worker"
                " that is not ready leaves it in the queue: see `docker compose ps` and"
                " `docker compose logs`."
            )
        time.sleep(1)
        job = json.loads(call("GET", f"/v1/jobs/{job['id']}"))
    return job


def check(filename: str, engine: str | None, text: str) -> None:
    started = time.monotonic()
    job = parse((HERE / filename).read_bytes(), filename)
    if job["status"] != "completed":
        sys.exit(f"{filename}: the job is {job['status']}: {json.dumps(job)}")
    artifacts = {}
    for item in json.loads(call("GET", f"/v1/jobs/{job['id']}/artifacts"))["artifacts"]:
        content = call("GET", f"/v1/jobs/{job['id']}/artifacts/{item['id']}/content")
        if hashlib.sha256(content).hexdigest() != item["sha256"]:
            sys.exit(f"{filename}: the {item['kind']} artifact does not match its SHA-256")
        artifacts[item["kind"]] = content
    if missing := set(OUTPUTS) - set(artifacts):
        sys.exit(f"{filename}: there are no {', '.join(sorted(missing))} artifacts")
    read_by = json.loads(artifacts["json"])["engine"]["name"]
    if engine not in (None, read_by):
        sys.exit(f"{filename}: read by {read_by} instead of {engine}")
    if text not in artifacts["txt"].decode():
        sys.exit(f"{filename}: the text does not contain {text!r}")
    call("DELETE", f"/v1/jobs/{job['id']}")
    sizes = ", ".join(f"{kind} {len(content)} B" for kind, content in artifacts.items())
    print(f"{filename}: read by {read_by} in {time.monotonic() - started:.0f} s ({sizes})")


if __name__ == "__main__":
    TOKEN = token()
    wait_until_ready()
    for document in DOCUMENTS:
        check(*document)
    print("The smoke test passed.")
