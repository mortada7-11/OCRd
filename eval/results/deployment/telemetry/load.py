"""Gives the stack of ../telemetry-rtx-5090.md something to measure. Needs only the standard library.

    python load.py jobs [--wait]     a Word document, two scans, and one document that cannot be read
    python load.py long              the corpus as one PDF, ten pages
    python load.py agent             tool calls to the MCP server: two that work, two that fail
    python load.py limits            a key that runs into each of its limits, and requests without one
    python load.py job <job ID>      the state of a job
    python load.py delete <job ID>

The key comes from deploy/secrets/ and is not printed.
"""

import base64
import hashlib
import json
import secrets
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
API, MCP = "http://127.0.0.1:55300", "http://127.0.0.1:55302/mcp"
ADMIN = (ROOT / "deploy/secrets/bootstrap_admin_key").read_text().strip()
WORD = ROOT / "tests/fixtures/ingestion/office-fr-ar.docx"
PAGES = ROOT / "eval/corpus/pages"
OUTPUTS = ["txt", "markdown", "json", "pdf_searchable", "pdf_reflowed"]


def request(method, url, body=None, key=ADMIN, **headers):
    """The status, the headers and the body of the answer, whatever the status is."""
    if key:
        headers["Authorization"] = f"Bearer {key}"
    if isinstance(body, dict):
        headers["Content-Type"] = "application/json"
        body = json.dumps(body).encode()
    try:
        reply = urllib.request.urlopen(
            urllib.request.Request(url, data=body, headers=headers, method=method), timeout=120
        )
    except urllib.error.HTTPError as error:
        reply = error
    with reply:
        return reply.status, reply.headers, reply.read()


def upload(path, key=ADMIN):
    """The ID of the source, or the code of the error."""
    content = path.read_bytes()
    declared = {
        "filename": f"{secrets.token_hex(4)}-{path.name}",
        "size_bytes": len(content),
        "sha256": hashlib.sha256(content).hexdigest(),
    }
    status, _, body = request("POST", f"{API}/v1/uploads", declared, key)
    if status >= 400:
        return error_code(body)
    identifier = json.loads(body)["id"]
    request("PUT", f"{API}/v1/uploads/{identifier}/content", content, key)
    status, _, body = request("POST", f"{API}/v1/uploads/{identifier}/finalize", None, key)
    return json.loads(body)["id"] if status < 400 else error_code(body)


def error_code(body):
    return json.loads(body)["error"]["code"]


def submit(source, key=ADMIN, outputs=OUTPUTS):
    """The job, or the code of the error, with the trace that this client starts."""
    trace = secrets.token_hex(16)
    status, _, body = request(
        "POST",
        f"{API}/v1/jobs",
        {"source_id": source, "outputs": outputs},
        key,
        traceparent=f"00-{trace}-{secrets.token_hex(8)}-01",
    )
    return (json.loads(body)["id"] if status < 400 else error_code(body)), trace


def job(identifier):
    found = json.loads(request("GET", f"{API}/v1/jobs/{identifier}")[2])
    return {name: found[name] for name in ("status", "stage", "waiting_for", "progress") if name in found}


def jobs(wait):
    broken = Path(__file__).with_name("broken.pdf")
    broken.write_bytes(b"%PDF-1.7\nnot a document")
    try:
        documents = [WORD, PAGES / "01-french-article.png", PAGES / "03-arabic-article.png", broken]
        submitted = [(path.name, *submit(upload(path))) for path in documents]
    finally:
        broken.unlink()
    for name, identifier, trace in submitted:
        print(name, identifier, "trace", trace)
    while wait and any(
        identifier.startswith("job_") and job(identifier)["status"] in ("queued", "running")
        for _, identifier, _ in submitted
    ):
        time.sleep(2)
    for name, identifier, _ in submitted:
        print(name, job(identifier) if identifier.startswith("job_") else identifier)


def agent():
    def call(tool, arguments):
        message = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        }
        accept = {"Accept": "application/json, text/event-stream"}
        status, _, body = request("POST", MCP, message, **accept, **{"MCP-Protocol-Version": "2025-06-18"})
        print(tool, status, body.decode()[:160].replace("\n", " "))

    page = base64.b64encode((PAGES / "02-english-article.png").read_bytes()).decode()
    call("submit_document", {"content_base64": page, "filename": f"{secrets.token_hex(4)}.png"})
    call("create_upload", {"filename": "a.png", "size_bytes": 10, "sha256": "0" * 64})
    call("get_job", {"job_id": "job_" + "0" * 32})
    call("no_such_tool", {})


def limits():
    def key(**overrides):
        body = {"name": "telemetry-check", "scopes": ["parse", "read"], "limit_overrides": overrides}
        issued = json.loads(request("POST", f"{API}/v1/admin/keys", body)[2])
        return issued["key"]["id"], issued["token"]

    page = PAGES / "10-blank.png"
    issued = [
        key(concurrent_jobs=1),
        key(pages_per_document=1),
        key(storage_bytes=1000),
        key(upload_bytes=1000),
        key(requests_per_minute=3),
    ]
    one_job, one_page, storage, small, slow = (token for _, token in issued)
    source = upload(PAGES / "06-table.png", one_job)
    print("concurrent jobs:", [submit(source, one_job)[0], submit(upload(page, one_job), one_job)[0]])
    print("pages:", submit(upload(ROOT / "eval/corpus/corpus.pdf", one_page), one_page)[0])
    print("storage:", upload(page, storage))
    print("file size:", upload(page, small))
    statuses = [request("GET", f"{API}/v1/jobs", key=slow)[0] for _ in range(6)]
    print("rate:", statuses)
    print("scope:", request("GET", f"{API}/v1/admin/keys", key=one_job)[0])
    made_up = "ocrd_" + "a" * 12 + "_" + "b" * 43
    print("wrong key:", {request("GET", f"{API}/v1/jobs", key=made_up)[0] for _ in range(3)})
    print("no key:", {request("GET", f"{API}/v1/jobs", key=None)[0] for _ in range(70)})
    for identifier, _ in issued:
        request("POST", f"{API}/v1/admin/keys/{identifier}/revoke")


if __name__ == "__main__":
    match sys.argv[1:]:
        case ["jobs", *rest]:
            jobs(wait="--wait" in rest)
        case ["long"]:
            print(*submit(upload(ROOT / "eval/corpus/corpus.pdf")))
        case ["agent"]:
            agent()
        case ["limits"]:
            limits()
        case ["job", identifier]:
            print(job(identifier))
        case ["delete", identifier]:
            print(request("DELETE", f"{API}/v1/jobs/{identifier}")[0])
        case _:
            sys.exit(__doc__)
