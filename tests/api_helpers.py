"""Helpers shared by the HTTP contract tests; the fixtures are in ``conftest.py``."""

import hashlib
import io
import re

import httpx2
from PIL import Image, ImageDraw

BOOTSTRAP = "ocrd_0123456789ab_" + "B" * 43


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def create_key(client, name: str, scopes: list[str]) -> dict:
    """Issue a key through the admin API: ``{"key": {...}, "token": ...}``."""
    response = client.post(
        "/v1/admin/keys", json={"name": name, "scopes": scopes}, headers=bearer(BOOTSTRAP)
    )
    assert response.status_code == 201, response.text
    return response.json()


def write_env_file(path, **values: str):
    path.write_text("".join(f"{name}={value}\n" for name, value in values.items()), encoding="utf-8")
    return path


def upload_source(client, headers, content: bytes, filename: str | None = "scan.png") -> str:
    """Upload and finalize ``content``, and return its source ID."""
    declared = {
        "filename": filename,
        "size_bytes": len(content),
        "sha256": hashlib.sha256(content).hexdigest(),
    }
    created = client.post("/v1/uploads", json=declared, headers=headers)
    assert created.status_code == 201, created.text
    path = f"/v1/uploads/{created.json()['id']}"
    sent = client.put(f"{path}/content", content=content, headers=headers)
    assert sent.status_code == 204, sent.text
    finalized = client.post(f"{path}/finalize", headers=headers)
    assert finalized.status_code == 200, finalized.text
    return finalized.json()["id"]


class LosesAnswer(httpx2.ASGITransport):
    """An API that does what it is asked, but whose answer to one request never arrives."""

    def __init__(self, app, method: str, path: str) -> None:
        super().__init__(app=app)
        self._lost = (method, re.compile(path))

    async def handle_async_request(self, request):
        response = await super().handle_async_request(request)
        if self._lost and self._lost[0] == request.method and self._lost[1].search(request.url.path):
            self._lost = None
            raise httpx2.ReadTimeout("no answer")
        return response


def scan(size: tuple[int, int] = (300, 400), ink: str = "Scan") -> Image.Image:
    image = Image.new("RGB", size, (245, 240, 230))
    ImageDraw.Draw(image).text((20, 20), ink, fill="black")
    return image


def png(image: Image.Image | None = None) -> bytes:
    buffer = io.BytesIO()
    (image or scan()).save(buffer, format="PNG")
    return buffer.getvalue()


def tiff(*pages: Image.Image) -> bytes:
    buffer = io.BytesIO()
    pages[0].save(buffer, format="TIFF", save_all=True, append_images=pages[1:])
    return buffer.getvalue()


def submit(client, headers, source_id: str, outputs=("txt",), **options):
    body = {"source_id": source_id, "outputs": list(outputs), **options}
    return client.post("/v1/jobs", json=body, headers=headers)


def start_job(client, headers, content: bytes | None = None, outputs=("txt",), **options) -> str:
    """Upload ``content``, submit a job for it and return the job's ID."""
    source_id = upload_source(client, headers, png() if content is None else content)
    response = submit(client, headers, source_id, outputs, **options)
    assert response.status_code == 202, response.text
    return response.json()["id"]


def get_job(client, headers, job_id: str) -> dict:
    response = client.get(f"/v1/jobs/{job_id}", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def error_of(response, status: int) -> dict:
    assert response.status_code == status, response.text
    return response.json()["error"]
