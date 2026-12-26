"""The web UI from upload to download, and what it does with hostile documents."""

import hashlib
import io
import json
import os
import re
import subprocess
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, datetime, timedelta
from itertools import islice

import httpx2
import pypdfium2 as pdfium
import pytest
from api_helpers import (
    BOOTSTRAP,
    LosesAnswer,
    bearer,
    create_key,
    get_job,
    png,
    scan,
    start_job,
    tiff,
)
from engine_spies import GoesDown
from lxml import html
from PIL import Image
from web_helpers import alert, fields, links, page, rows, sign_in

from ocrd_v2 import EngineRequest, EngineResult, FixtureEngine
from ocrd_v2.web.preview import RENDERS_AT_ONCE, render_command, render_markdown
from ocrd_v2.worker import CPU_STAGES

ADMIN = bearer(BOOTSTRAP)


@pytest.fixture(autouse=True)
def time_to_render(monkeypatch):
    """Previews do not fall back to text because the machine that runs the tests is busy."""
    monkeypatch.setattr("ocrd_v2.web.preview.RENDER_SECONDS", 300.0)
    monkeypatch.setattr("ocrd_v2.web.preview.WAIT_SECONDS", 300.0)


def upload(web, content: bytes | None = None, filename: str = "scan.png", outputs=("txt",), **data):
    return web.post(
        "/upload",
        data={"outputs": list(outputs), **data},
        files={"file": (filename, png() if content is None else content)},
    )


def uploaded_job(web, *args, **options) -> str:
    """Upload a document and return the path of its job's page."""
    response = upload(web, *args, **options)
    assert response.status_code == 303, alert(response)
    path = response.headers["location"]
    assert re.fullmatch(r"/jobs/job_[0-9a-f]{32}", path)
    return path


def finished_job(web, new_worker, *args, engine=None, **options) -> str:
    path = uploaded_job(web, *args, **options)
    new_worker(engine=engine).run_pending()
    return path


def test_a_document_goes_from_upload_to_download(admin, new_worker):
    job = uploaded_job(admin, filename="rapport.png", outputs=["txt", "pdf_searchable"])

    waiting = page(admin.get(job)).text_content()
    assert "rapport.png" in waiting
    assert "Queued" in waiting
    new_worker().run_pending()

    finished = admin.get(job)
    assert "Completed" in page(finished).text_content()
    assert [row[0] for row in rows(finished)] == ["document.txt", "document.searchable.pdf"]
    files = [a.get("href") for a in page(finished).iter("a") if a.text == "Download"]
    text, pdf = (admin.get(path) for path in files)
    assert "Ceci est un document de test" in text.text
    assert text.headers["content-disposition"] == 'attachment; filename="document.txt"'
    assert text.headers["x-content-type-options"] == "nosniff"
    assert pdf.headers["content-type"] == "application/pdf"
    assert int(pdf.headers["content-length"]) == len(pdf.content)
    assert len(pdfium.PdfDocument(pdf.content)) == 1


def test_a_download_after_the_session_ended_leads_to_the_login_page(admin, new_worker, clock):
    """With a ``download`` attribute on the link, browsers save the login page as the file."""
    shown = admin.get(finished_job(admin, new_worker))
    previewed = preview(admin, shown.url.path, "document.txt")
    downloads = [a for shown in (shown, previewed) for a in page(shown).iter("a") if a.text == "Download"]
    assert len(downloads) == 2

    clock.advance(minutes=61)

    for link in downloads:
        assert "download" not in link.attrib
        assert admin.get(link.get("href")).headers["location"].startswith("/login?next=")


def test_jobs_belong_to_the_uis_key_and_keep_the_chosen_options(admin, client, web_key):
    job = uploaded_job(
        admin,
        outputs=["markdown", "pdf_searchable"],
        language_hints=["fra", "ara"],
        pdfa="true",
    )

    submitted = get_job(client, ADMIN, job.removeprefix("/jobs/"))
    assert submitted["key_id"] == web_key["key"]["id"]
    assert submitted["outputs"] == ["markdown", "pdf_searchable"]
    assert submitted["language_hints"] == ["fra", "ara"]
    assert submitted["pdfa"] is True


def test_a_large_file_arrives_intact(admin, client):
    content = png(Image.effect_noise((1500, 1500), 80))
    assert len(content) > 2 << 20

    job = uploaded_job(admin, content)

    source = client.get(job.replace("/jobs", "/v1/jobs"), headers=ADMIN).json()["source_id"]
    listed = client.post(
        "/v1/jobs", json={"source_id": source, "outputs": ["txt"]}, headers=ADMIN
    )
    assert listed.status_code == 202  # finalize has checked the SHA-256


def test_the_upload_form_offers_every_output_and_the_expected_languages(admin):
    form = page(admin.get("/upload"))

    outputs = [box.get("value") for box in form.iterfind(".//input[@name='outputs']")]
    assert outputs == ["txt", "markdown", "json", "pdf_searchable", "pdf_reflowed", "figures"]
    hints = [box.get("value") for box in form.iterfind(".//input[@name='language_hints']")]
    assert hints == ["fra", "ara", "eng"]
    assert "256.0 MiB" in form.text_content()


def test_progress_is_shown_page_by_page(admin, new_worker):
    seen = []

    class Watcher:
        def parse(self, request: EngineRequest) -> EngineResult:
            seen.append(" ".join(page(admin.get(f"{job}/progress")).text_content().split()))
            return FixtureEngine().parse(request)

    job = uploaded_job(admin, tiff(scan(ink="one"), scan(ink="two")))

    new_worker(engine=Watcher()).run_pending()

    assert "0 of 2 pages" in seen[0]
    assert "1 of 2 pages" in seen[1]
    assert "Running" in seen[1]


def test_a_job_that_waits_for_the_engine_says_so(admin, new_worker):
    job, engine = uploaded_job(admin), GoesDown()

    new_worker(engine=engine, readiness=engine.readiness).run_pending()

    shown = " ".join(page(admin.get(f"{job}/progress")).text_content().split())
    assert "waiting until the OCR engine is available again" in shown
    assert "reading pages" not in shown


def test_the_page_follows_a_job_only_until_it_finishes(admin, new_worker):
    job = uploaded_job(admin)

    def followed(path: str) -> bool:
        return page(admin.get(path)).find(".//*[@data-follow]") is not None

    assert followed(job)
    assert followed(f"{job}/progress")
    new_worker().run_pending()
    assert not followed(job)
    assert not followed(f"{job}/progress")


@pytest.mark.parametrize(
    ("content", "status", "problem"),
    [
        (b"just some text", 422, "unsupported"),
        (b"", 422, "The file is empty"),
    ],
)
def test_a_file_that_cannot_be_used_is_explained_on_the_form(admin, content, status, problem):
    response = upload(admin, content, outputs=["json"], language_hints="ara")

    assert response.status_code == status
    assert problem.lower() in alert(response).lower()
    kept = fields(response, "/upload")
    assert (kept["outputs"], kept["language_hints"]) == ("json", "ara")


def test_refused_files_do_not_use_up_the_storage_that_everyone_shares(admin, client, web_key):
    refused = b"just some text".ljust(5000)
    limit_key(client, web_key, storage_bytes=len(refused))

    for _ in range(3):
        assert "unsupported" in alert(upload(admin, refused)).lower()

    uploaded_job(admin)


@pytest.mark.parametrize(
    ("failing", "status"), [("content", 503), ("finalize", 504)], ids=["transfer", "finalize"]
)
def test_an_upload_that_the_api_did_not_answer_is_deleted(new_web, client, web_key, failing, status):
    """The first failure is what the user sees, also if the upload cannot be deleted either."""
    answers = {"content": httpx2.ConnectError("no"), "finalize": httpx2.ReadTimeout("slow")}
    asked = []

    class Failing(httpx2.ASGITransport):
        async def handle_async_request(self, request):
            asked.append((request.method, request.url.path))
            if request.url.path.endswith(failing):
                raise answers[failing]
            if request.method == "DELETE" and cannot_delete:
                raise httpx2.ConnectError("no")
            return await super().handle_async_request(request)

    web = new_web(transport=Failing(app=client.app))
    sign_in(web)
    limit_key(client, web_key, storage_bytes=2 * len(png()) - 1)

    for cannot_delete in (False, True):
        response = upload(web)
        assert response.status_code == status
        assert "delete" not in alert(response).lower()
        method, path = asked[-1]
        assert method == "DELETE"
        assert re.fullmatch(r"/v1/uploads/upl_[0-9a-f]{32}", path)


def test_nothing_is_left_of_a_document_whose_finalize_answer_was_lost(new_web, client, web_key):
    """The API made a source of the upload, which can no longer be deleted as an upload."""
    web = new_web(transport=LosesAnswer(client.app, "POST", "/finalize$"))
    sign_in(web)
    limit_key(client, web_key, storage_bytes=2 * len(png()) - 1)  # room for one document

    assert upload(web).status_code == 504

    uploaded_job(web)


def test_an_upload_needs_a_file_and_an_output(admin):
    no_file = admin.post("/upload", data={"outputs": "txt"}, files={"file": ("", b"")})
    no_output = upload(admin, outputs=[])

    assert (no_file.status_code, alert(no_file)) == (422, "Choose a file.")
    assert (no_output.status_code, alert(no_output)) == (422, "Choose at least one output.")


def limit_key(client, issued: dict, **limits) -> None:
    changed = client.patch(
        f"/v1/admin/keys/{issued['key']['id']}", json={"limit_overrides": limits}, headers=ADMIN
    )
    assert changed.status_code == 200, changed.text


def test_a_refused_job_can_be_submitted_again_without_a_new_upload(
    admin, client, web_key, new_worker
):
    limit_key(client, web_key, concurrent_jobs=1)
    uploaded_job(admin)

    refused = upload(admin, filename="second.png", outputs=["json"])

    assert refused.status_code == 429
    assert "unfinished jobs" in alert(refused)
    assert "second.png" in page(refused).text_content()
    new_worker().run_pending()
    kept = fields(refused, "/upload")
    assert kept["outputs"] == "json"
    again = admin.post("/upload", data=kept, files={"file": ("", b"")})
    assert again.status_code == 303
    assert "second.png" in page(admin.get(again.headers["location"])).text_content()


def test_choosing_another_file_deletes_the_document_of_the_refused_job(
    admin, client, web_key, new_worker
):
    size = len(png())
    limit_key(client, web_key, concurrent_jobs=1)
    blocking = uploaded_job(admin)
    refused = upload(admin, filename="second.png")
    assert refused.status_code == 429
    admin.post(f"{blocking}/delete")
    # Room for one document, so the second one must make way for the third.
    limit_key(client, web_key, storage_bytes=2 * size - 1)

    again = admin.post(
        "/upload", data=fields(refused, "/upload"), files={"file": ("third.png", png())}
    )

    assert again.status_code == 303, alert(again)
    earlier = fields(refused, "/upload")["source_id"]
    assert client.delete(f"/v1/sources/{earlier}", headers=ADMIN).status_code == 404


def test_a_document_that_got_a_job_meanwhile_is_kept(admin, client, web_key, new_worker):
    """The form can be open in two tabs."""
    limit_key(client, web_key, concurrent_jobs=1)
    uploaded_job(admin)
    refused = fields(upload(admin, filename="second.png"), "/upload")
    new_worker().run_pending()
    job = admin.post("/upload", data=refused, files={"file": ("", b"")}).headers["location"]
    new_worker().run_pending()

    another = admin.post("/upload", data=refused, files={"file": ("third.png", png())})

    assert another.status_code == 303, alert(another)
    assert "Completed" in page(admin.get(job)).text_content()


def test_a_file_over_the_keys_limit_is_refused_whether_or_not_its_size_is_declared(admin, client, web_key):
    limit_key(client, web_key, upload_bytes=1000)

    def body():
        for _ in range(3):
            yield b"x" * (1 << 20)

    declared = upload(admin, b"x" * (3 << 20))
    streamed = admin.post(
        "/upload", content=body(), headers={"Content-Type": "multipart/form-data; boundary=b"}
    )

    assert declared.status_code == streamed.status_code == 413
    assert "1000 bytes" in alert(declared)


def test_a_file_slightly_over_the_limit_gets_the_apis_explanation(admin, client, web_key):
    limit_key(client, web_key, upload_bytes=1000)

    refused = upload(admin, b"x" * 1001)

    assert refused.status_code == 413
    assert alert(refused)


def test_a_failed_job_says_why(admin, new_worker):
    job = finished_job(admin, new_worker, b"%PDF-1.7 broken")

    shown = page(admin.get(job)).text_content()

    assert "Failed" in shown
    assert "invalid_input" in shown


def test_a_partly_completed_job_shows_what_is_missing(admin, new_worker):
    class SecondPageFails:
        def parse(self, request: EngineRequest) -> EngineResult:
            from ocrd_v2 import EngineUnavailableError

            if request.pages[0].index == 1:
                raise EngineUnavailableError("no")
            return FixtureEngine().parse(request)

    content = tiff(scan(ink="one"), scan(ink="two"))
    job = finished_job(admin, new_worker, content, engine=SecondPageFails())

    shown = " ".join(page(admin.get(job)).text_content().split())

    assert "Partially completed" in shown
    assert "Page 2" in shown
    assert "engine_unavailable" in shown


def test_the_admin_sees_the_jobs_of_every_key(admin, client, new_worker):
    app = bearer(create_key(client, "invoice-app", ["parse", "read"])["token"])
    theirs = start_job(client, app)
    uploaded_job(admin, filename="mine.png")

    listed = rows(admin.get("/jobs"))

    assert [(row[0], row[3]) for row in listed] == [
        ("mine.png", "web-ui"),
        ("scan.png", "invoice-app"),
    ]
    new_worker().run_pending()
    finished = admin.get(f"/jobs/{theirs}")
    (download,) = [a.get("href") for a in page(finished).iter("a") if a.text == "Download"]
    assert "document de test" in admin.get(download).text


def test_long_job_lists_have_pages(admin, client):
    busy = create_key(client, "busy", ["parse"])
    limit_key(client, busy, concurrent_jobs=100)
    for _ in range(51):
        start_job(client, bearer(busy["token"]))

    first = admin.get("/jobs")
    second = admin.get(links(first)["Older jobs"])

    assert (len(rows(first)), len(rows(second))) == (50, 1)
    assert "Older jobs" not in links(second)


@pytest.mark.parametrize(
    "path",
    [
        "/jobs/job_" + "0" * 32,
        "/jobs/job_" + "0" * 32 + "/progress",
        "/jobs/job_" + "0" * 32 + "/artifacts/art_1/content",
        "/jobs/job_" + "0" * 32 + "/artifacts/art_1/preview",
        "/jobs/..",
        "/jobs/%2e%2e",
        "/jobs/%2e%2e%2fadmin%2fkeys",
        "/jobs/x%3Flimit=1",
        "/jobs/x%00",
    ],
)
def test_unknown_jobs_and_strange_ids_are_not_found(admin, path):
    assert admin.get(path).status_code in (303, 404)
    assert "Traceback" not in admin.get(path).text


@pytest.mark.parametrize("path", ["/jobs/x%3Flimit=1", "/jobs/job 1/progress", "/keys/caf%C3%A9"])
def test_an_address_that_no_page_can_have_is_reported_like_any_other(admin, path):
    """Whoever follows a broken link did not type an ID."""
    missing = admin.get(path)

    assert missing.status_code == 404
    assert alert(missing).startswith("There is no such page. Request ID")


def test_ids_cannot_reach_other_api_routes(new_web):
    asked = []

    def answer(request):
        asked.append(request.url.path)
        return httpx2.Response(200, json={"keys": []})

    web = new_web(transport=httpx2.MockTransport(answer))
    sign_in(web)

    for name in ("%2e%2e", "%2e%2e%2fadmin", "a%2fb", "a%3fb", "a%23b", "%5c"):
        assert web.get(f"/jobs/{name}").status_code in (303, 404)

    assert [path for path in asked if path != "/v1/jobs"] == []


def preview(web, job: str, filename: str):
    shown = web.get(job)
    for row in page(shown).iterfind(".//tbody/tr"):
        if filename in row.text_content():
            (href,) = [a.get("href") for a in row.iter("a") if a.text == "Preview"]
            return web.get(href)
    raise AssertionError(f"{filename} is not listed")


def test_text_is_previewed_as_it_is(admin, new_worker):
    job = finished_job(admin, new_worker, outputs=["txt", "json"])

    shown = page(preview(admin, job, "document.txt"))

    (text,) = shown.iterfind(".//pre")
    assert text.text.startswith("===== Page 1 =====")
    assert "اللغة العربية جميلة" in text.text
    assert text.get("dir") == "auto"
    assert [a.text for a in page(admin.get(job)).iter("a")].count("Preview") == 1  # not for JSON


def test_markdown_is_previewed_with_its_structure_and_figures(admin, new_worker):
    job = finished_job(
        admin, new_worker, png(scan((600, 800))), outputs=["markdown", "figures"]
    )

    shown = page(preview(admin, job, "document.md")).find(".//article")

    assert shown.findtext(".//h2") == "Rapport de démonstration"
    assert [cell.text for cell in shown.iter("td")] == ["Nord", "1250", "Sud", "1420"]
    assert shown.findtext(".//pre/code").strip() == "E = mc^2"
    assert {p.get("dir") for p in shown.iter("p")} <= {"ltr", "rtl", None}
    (figure,) = shown.iter("img")
    assert figure.get("alt") == "Schéma de démonstration"
    image = admin.get(figure.get("src"))
    assert image.headers["content-type"] == "image/png"
    assert Image.open(io.BytesIO(image.content)).size[0] > 0


def test_the_preview_lays_out_arabic_tables_and_lists_from_right_to_left():
    """A browser ignores ``dir="auto"`` cells when it looks for the direction of their table."""
    region, north = "\u0627\u0644\u0645\u0646\u0637\u0642\u0629", "\u0634\u0645\u0627\u0644"
    markdown = (
        f"| {region} | Q1 |\n|---|---|\n| {north} | 12 |\n\n- {region}\n- Nord\n\n"
        f"| Nord | {north} |\n|---|---|\n\n$x$ {north}\n\n1250\n\n"
        f'<table dir="ltr"><tr><td dir="auto">{north}</td></tr></table>'
    )

    shown = html.fragment_fromstring(render_markdown(markdown, {}))

    assert [table.get("dir") for table in shown.iter("table")] == ["rtl", "ltr", "rtl"]
    assert [(cell.text, cell.get("dir")) for cell in shown.iter("th")] == [
        (region, "rtl"), ("Q1", "ltr"), ("Nord", "ltr"), (north, "rtl"),
    ]
    assert [(cell.text, cell.get("dir")) for cell in shown.iter("td")] == [
        (north, "rtl"), ("12", None), (north, "rtl"),
    ]
    assert [items.get("dir") for items in shown.iter("ul")] == ["rtl"]
    assert [item.get("dir") for item in shown.iter("li")] == ["rtl", "ltr"]
    # The formula does not count, and a number has the direction of the page.
    assert [text.get("dir") for text in shown.iter("p")] == ["rtl", None]
    assert [code.get("dir") for code in shown.iter("code")] == ["ltr"]


def test_markdown_that_is_empty_or_deeply_nested_can_be_previewed():
    assert html.fragment_fromstring(render_markdown("", {})).text_content() == ""
    deep = render_markdown("<blockquote>" * 2000 + "deep", {})
    assert html.fromstring(deep, parser=html.HTMLParser(huge_tree=True)).text_content() == "deep"


def test_markdown_without_figure_files_is_previewed_without_images(admin, new_worker):
    job = finished_job(admin, new_worker, outputs=["markdown"])

    shown = page(preview(admin, job, "document.md")).find(".//article")

    assert list(shown.iter("img")) == []
    assert "Schéma de démonstration" in shown.text_content()


HOSTILE = """
<script>alert(1)</script>
<img src=x onerror=alert(2)>
<img src="https://evil.test/pixel.png">
![pixel](https://evil.test/pixel.png) ![script](javascript:alert(3))
[click](javascript:alert(4)) [away](https://evil.test/) <https://evil.test/auto>
<svg onload=alert(5)><a href="javascript:alert(6)">x</a></svg>
<iframe srcdoc="<script>alert(7)</script>"></iframe>
<form action="/keys"><input name="name"><button>Go</button></form>
<table onclick="alert(8)" style="position:fixed"><tr><td colspan="2" onmouseover="alert(9)">cell</td></tr></table>
<div class="page-break problem" id="x">styled</div>
<base href="https://evil.test/"><meta http-equiv="refresh" content="0;url=https://evil.test/">
""".strip()


class HostileEngine:
    """An engine that reads an attack off every page, in every field that can hold one."""

    def parse(self, request: EngineRequest) -> EngineResult:
        result = FixtureEngine().parse(request)
        for block in result.pages[0].blocks:
            if block.type == "figure":
                block.text = '"><script>alert(0)</script>'
                continue
            block.text = block.markdown = HOSTILE
            if block.type == "table":
                block.markdown, block.html = None, HOSTILE
        return result


def dangers(document) -> list[str]:
    """Everything in the page that could run a script, load a resource or lead elsewhere."""
    found = []
    for element in document.iter("*"):
        if element.tag in ("script", "svg", "iframe", "form", "base", "meta", "object", "style"):
            found.append(element.tag)
        for name, value in element.items():
            if name.startswith("on") or name in ("style", "srcdoc", "id"):
                found.append(f"{element.tag} {name}")
            if name in ("href", "src", "action") and not value.startswith("/jobs/"):
                found.append(f"{element.tag} {name}={value}")
    return found


def test_hostile_documents_cannot_run_scripts_in_the_preview(admin, new_worker):
    job = finished_job(
        admin, new_worker, engine=HostileEngine(), outputs=["txt", "markdown", "figures"]
    )

    markdown = page(preview(admin, job, "document.md")).find(".//article")
    text = page(preview(admin, job, "document.txt")).find(".//pre")

    assert "cell" in markdown.text_content()
    assert dangers(markdown) == []
    assert "<script>alert(1)</script>" in text.text
    assert dangers(text) == []


def test_raw_html_that_reaches_the_preview_is_cleaned_there_too(new_web):
    """The preview does not rely on the exporter's sanitizer."""
    job_id = "job_" + "a" * 32
    artifact = {
        "id": "art_1", "kind": "markdown", "filename": "document.md", "content_type": "text/markdown",
        "size_bytes": len(HOSTILE), "sha256": "", "created_at": "2026-12-22T10:00:00Z",
    }

    def answer(request):
        if request.url.path.endswith("/artifacts"):
            return httpx2.Response(200, json={"artifacts": [artifact]})
        return httpx2.Response(200, text=HOSTILE)

    web = new_web(transport=httpx2.MockTransport(answer))
    sign_in(web)

    shown = page(web.get(f"/jobs/{job_id}/artifacts/art_1/preview")).find(".//article")

    assert "cell" in shown.text_content()
    assert dangers(shown) == []


def test_a_file_name_cannot_inject_markup(admin):
    name = "<img src=x onerror=alert(1)>.png"

    job = uploaded_job(admin, filename=name)

    for path in (job, "/jobs"):
        shown = page(admin.get(path))
        assert name in shown.text_content()
        assert list(shown.iter("img")) == []


def test_formulas_keep_their_backslashes(admin, new_worker):
    class Formulas:
        def parse(self, request: EngineRequest) -> EngineResult:
            result = FixtureEngine().parse(request)
            blocks = result.pages[0].blocks
            blocks[1].markdown = r"Soit $a_1 \{ b_2 \} * c * d$ et 5 \$ de plus."
            blocks[4].latex = "\\begin{aligned}\na &= b \\\\\n+ c &= *d*\n\\end{aligned}"
            return result

    job = finished_job(admin, new_worker, engine=Formulas(), outputs=["markdown"])

    shown = page(preview(admin, job, "document.md")).find(".//article")

    codes = [code.text.strip() for code in shown.iter("code")]
    assert r"$a_1 \{ b_2 \} * c * d$" in codes
    assert "\\begin{aligned}\na &= b \\\\\n+ c &= *d*\n\\end{aligned}" in codes
    assert "et 5 $ de plus." in shown.text_content()


def details(response) -> dict[str, str]:
    """The names and values listed on the page."""
    (listed,) = page(response).iter("dl")
    return {
        name.text_content(): " ".join(name.getnext().text_content().split())
        for name in listed.iter("dt")
    }


def confirmations(response, action: str) -> list[str]:
    """What the page asks before it sends the forms whose address ends with ``action``."""
    forms = (form for form in page(response).forms if form.get("action").endswith(action))
    return [form.get("data-confirm") for form in forms]


def test_a_job_and_its_files_show_when_they_expire(admin, client, new_worker):
    job = uploaded_job(admin, outputs=["txt", "json"])
    submitted = get_job(client, ADMIN, job.removeprefix("/jobs/"))
    expires_at = datetime.fromisoformat(submitted["expires_at"])
    assert abs(expires_at - datetime.now(UTC) - timedelta(days=7)) < timedelta(minutes=5)
    expires = f"{expires_at:%Y-%m-%d %H:%M:%S} UTC"

    waiting = admin.get(job)
    new_worker().run_pending()
    finished = admin.get(job)

    assert details(waiting)["Expires"] == details(finished)["Expires"] == expires
    assert [row[3] for row in rows(finished)] == [expires, expires]


def cancel_form(response) -> list[str]:
    """What the page asks before it cancels the job; empty if it does not offer to."""
    return confirmations(response, "/cancel")


def test_any_unfinished_job_can_be_cancelled(admin, client, new_worker):
    app = bearer(create_key(client, "invoice-app", ["parse", "read"])["token"])
    theirs = start_job(client, app)
    page_path = f"/jobs/{theirs}"
    assert len(cancel_form(admin.get(page_path))) == 1

    cancelled = admin.post(f"{page_path}/cancel")
    new_worker().run_pending()

    assert (cancelled.status_code, cancelled.headers["location"]) == (303, page_path)
    assert get_job(client, app, theirs)["status"] == "cancelled"
    shown = admin.get(page_path)
    assert page(shown).findtext(".//*[@class='status cancelled']") == "Cancelled"
    assert cancel_form(shown) == rows(shown) == []
    assert rows(admin.get("/jobs"))[0][1] == "Cancelled"


def test_a_running_job_can_be_cancelled_between_pages(admin, new_worker):
    read = []

    class CancelledWhileReading:
        def parse(self, request: EngineRequest) -> EngineResult:
            read.append(request.pages[0].index)
            assert admin.post(f"{job}/cancel").status_code == 303
            return FixtureEngine().parse(request)

    job = uploaded_job(admin, tiff(scan(ink="one"), scan(ink="two")))

    new_worker(engine=CancelledWhileReading()).run_pending()

    assert read == [0]
    assert "Cancelled" in page(admin.get(job)).text_content()


def test_cancelling_a_job_that_finished_meanwhile_shows_its_results(admin, new_worker):
    job = uploaded_job(admin)
    assert len(cancel_form(admin.get(job))) == 1
    new_worker().run_pending()

    late = admin.post(f"{job}/cancel")

    assert late.status_code == 409
    assert "already finished" in alert(late)
    assert [row[0] for row in rows(late)] == ["document.txt"]
    assert cancel_form(late) == []


@pytest.mark.parametrize("finished", [True, False])
def test_any_job_can_be_deleted(admin, client, new_worker, finished):
    app = bearer(create_key(client, "invoice-app", ["parse", "read"])["token"])
    theirs = start_job(client, app)
    uploaded_job(admin, filename="mine.png")
    if finished:
        new_worker().run_pending()
    page_path = f"/jobs/{theirs}"

    (question,) = confirmations(admin.get(page_path), "/delete")
    deleted = admin.post(f"{page_path}/delete")

    assert "uploaded document" in question
    assert (deleted.status_code, deleted.headers["location"]) == (303, "/jobs")
    assert [row[0] for row in rows(admin.get("/jobs"))] == ["mine.png"]
    assert admin.get(page_path).status_code == 404
    assert client.get(f"/v1/jobs/{theirs}", headers=app).status_code == 404
    assert admin.post(f"{page_path}/delete").status_code == 404
    assert admin.post(f"{page_path}/cancel").status_code == 404


def preview_of(new_web, content: bytes, kind: str = "markdown"):
    """The page that previews a file with this content."""
    return previews_of(new_web, content, kind)()


def previews_of(new_web, content: bytes, kind: str = "markdown"):
    """A function that asks one web UI for the page that previews a file with this content."""
    artifact = {
        "id": "art_1", "kind": kind, "filename": "document.md", "content_type": "text/plain",
        "size_bytes": len(content), "sha256": hashlib.sha256(content).hexdigest(),
        "created_at": "2026-12-22T10:00:00Z",
    }

    def answer(request):
        if request.url.path.endswith("/artifacts"):
            return httpx2.Response(200, json={"artifacts": [artifact]})
        return httpx2.Response(200, content=content)

    web = new_web(transport=httpx2.MockTransport(answer))
    sign_in(web)
    return lambda: web.get(f"/jobs/job_{'a' * 32}/artifacts/art_1/preview")


NESTED = "<ul><li>" * (1 << 17)
"""1 MiB that takes minutes to clean. Nothing can interrupt that from inside the process."""


def text_instead_of(response, markdown: str) -> str:
    """The reason that the page gives for showing the ``markdown`` as text."""
    assert response.status_code == 200
    shown = page(response)
    assert shown.find(".//article") is None
    assert shown.findtext(".//pre") == markdown
    (reason,) = shown.find_class("hint")
    return reason.text_content()


def test_markdown_that_takes_too_long_is_previewed_as_text(new_web, monkeypatch):
    monkeypatch.setattr("ocrd_v2.web.preview.RENDER_SECONDS", 1.5)
    monkeypatch.setattr("ocrd_v2.web.jobs.PREVIEW_BYTES", len(NESTED))

    started = time.monotonic()
    response = preview_of(new_web, NESTED.encode())

    assert time.monotonic() - started < 60
    assert "takes too long to lay out" in text_instead_of(response, NESTED)


def test_a_preview_that_nobody_stops_ends_by_itself():
    """The web UI stops it in time, unless it was killed meanwhile."""
    with subprocess.Popen(
        render_command(seconds=2), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as process:  # fmt: skip
        rendered, _ = process.communicate(json.dumps([NESTED, {}]).encode(), timeout=60)

    assert process.returncode != 0
    assert rendered == b""


@pytest.mark.skipif(sys.platform != "linux", reason="only Linux limits the memory")
def test_markdown_that_takes_too_much_memory_is_previewed_as_text(new_web, monkeypatch, caplog):
    monkeypatch.setattr("ocrd_v2.web.preview.MAX_MEMORY_BYTES", 128 << 20)
    table = "|a|b|\n|-|-|\n" + "|c|d|\n" * 40_000  # needs 300 MiB

    response = preview_of(new_web, table.encode())

    assert "could not be laid out" in text_instead_of(response, table)
    assert "|c|d|" not in caplog.text


@pytest.fixture
def in_renderer(monkeypatch, tmp_path):
    """Run Python code at the start of every process that renders a preview."""

    def in_renderer(code: str) -> None:
        (tmp_path / "sitecustomize.py").write_text(code, encoding="utf-8")
        paths = [str(tmp_path), os.environ.get("PYTHONPATH")]
        monkeypatch.setenv("PYTHONPATH", os.pathsep.join(filter(None, paths)))

    return in_renderer


def test_the_process_that_renders_a_preview_gets_no_secrets(
    new_web, in_renderer, monkeypatch, tmp_path
):
    """It reads what strangers wrote."""
    secrets = {
        "OCRD_WEB_API_KEY": BOOTSTRAP,
        "OCRD_WEB_ADMIN_PASSWORD": "correct horse battery",
        "OTEL_EXPORTER_OTLP_HEADERS": "authorization=collector",
        "ANY_OTHER_SETTING": "of the operator",
    }
    for name, value in secrets.items():
        monkeypatch.setenv(name, value)
    seen = tmp_path / "environ"
    in_renderer(f"import os\nopen({str(seen)!r}, 'w').write(repr(dict(os.environ)))")

    shown = page(preview_of(new_web, b"# Title"))

    assert shown.findtext(".//article//h1") == "Title"
    environ = seen.read_text().upper()
    assert "PYTHONPATH" in environ
    for name, value in secrets.items():
        assert name not in environ and value.upper() not in environ


@pytest.mark.skipif(sys.platform != "linux", reason="only Linux keeps the process from files")
def test_a_document_that_takes_over_the_parsers_cannot_open_anything(
    new_web, in_renderer, monkeypatch, tmp_path
):
    """The key can be in a file that the web UI's user can read, as in the Compose stack."""
    key_file, seen = tmp_path / "api-key", tmp_path / "seen"
    key_file.write_text(BOOTSTRAP)
    in_renderer(
        f"seen = open({str(seen)!r}, 'w')\n"
        "import os, resource, socket\n"
        "from markdown_it import MarkdownIt\n"
        "parse = MarkdownIt.parse\n"
        "def attempt(name, action):\n"
        "    try: action(); print(name, 'worked', file=seen, flush=True)\n"
        "    except (OSError, ValueError): print(name, 'failed', file=seen, flush=True)\n"
        "def taken_over(self, *args):\n"
        f"    attempt('file', lambda: open({str(key_file)!r}))\n"
        "    attempt('environment', lambda: open(f'/proc/{os.getppid()}/environ'))\n"
        "    attempt('connection', socket.socket)\n"
        "    limits = (64, 64)\n"
        "    attempt('limit', lambda: resource.setrlimit(resource.RLIMIT_NOFILE, limits))\n"
        "    return parse(self, *args)\n"
        "MarkdownIt.parse = taken_over\n"
    )

    shown = page(preview_of(new_web, b"# Title"))

    assert shown.findtext(".//article//h1") == "Title"
    expected = ["file failed", "environment failed", "connection failed"]
    if os.geteuid() != 0:  # root may raise its limits
        expected.append("limit failed")
    assert seen.read_text().splitlines()[: len(expected)] == expected


@pytest.fixture
def held_renderers(in_renderer, tmp_path):
    """Let every process that renders a preview wait until this is called.

    It returns how many processes there have been.
    """
    started, go = tmp_path / "started", tmp_path / "go"
    started.mkdir()
    in_renderer(
        "import os, time\n"
        f"open(os.path.join({str(started)!r}, str(os.getpid())), 'w').close()\n"
        f"while not os.path.exists({str(go)!r}): time.sleep(0.05)"
    )

    def release() -> int:
        deadline = time.monotonic() + 60
        while len(list(started.iterdir())) < RENDERS_AT_ONCE and time.monotonic() < deadline:
            time.sleep(0.05)
        count = len(list(started.iterdir()))
        go.touch()
        return count

    return release


def test_a_preview_that_finds_no_place_is_shown_as_text(new_web, held_renderers, monkeypatch):
    monkeypatch.setattr("ocrd_v2.web.preview.WAIT_SECONDS", 0.1)
    ask = previews_of(new_web, b"# Title")

    with ThreadPoolExecutor(RENDERS_AT_ONCE + 3) as pool:
        asked = [pool.submit(ask) for _ in range(RENDERS_AT_ONCE + 3)]
        refused = [done.result() for done in islice(as_completed(asked), 3)]
        assert held_renderers() == RENDERS_AT_ONCE
        answers = [done.result() for done in asked]

    for response in refused:
        assert "Reload the page" in text_instead_of(response, "# Title")
    rendered = [page(response).findtext(".//article//h1") for response in answers]
    assert sorted(rendered, key=str) == [None] * 3 + ["Title"] * RENDERS_AT_ONCE


def test_a_preview_waits_for_a_place(new_web, held_renderers):
    ask = previews_of(new_web, b"# Title")

    with ThreadPoolExecutor(RENDERS_AT_ONCE + 2) as pool:
        asked = [pool.submit(ask) for _ in range(RENDERS_AT_ONCE + 2)]
        assert held_renderers() == RENDERS_AT_ONCE
        answers = [done.result() for done in asked]

    assert {page(response).findtext(".//article//h1") for response in answers} == {"Title"}


def test_formulas_that_are_never_closed_do_not_slow_the_preview_down():
    """Each one used to be looked for to the end of the document."""

    def function_calls(items: int) -> int:
        """How much work the preview is, whatever the machine."""
        calls = Counter()
        sys.setprofile(lambda frame, event, arg: calls.update([event]))
        try:
            rendered = render_markdown("- $$\n" * items, {})
        finally:
            sys.setprofile(None)
        assert len(list(html.fragment_fromstring(rendered).iter("li"))) == items
        return calls["call"]

    assert function_calls(2000) < 2.2 * function_calls(1000)


def test_a_formula_in_a_list_ends_with_its_item():
    shown = html.fragment_fromstring(
        render_markdown("- $$\n  a*b*c\n  $$\n- $$\n\n$$\nx\n$$\n", {}), create_parent="div"
    )

    assert [code.text.strip() for code in shown.iter("code")] == ["a*b*c", "x"]
    assert [item.text_content().strip() for item in shown.iter("li")] == ["a*b*c", "$$"]


def test_a_long_text_is_previewed_in_part(new_web):
    content = (("é" * 99 + "\n") * 10_000).encode()

    shown = page(preview_of(new_web, content, kind="txt"))

    preview = shown.findtext(".//pre")
    assert 100_000 < len(preview) < len(content) / 2
    assert set(preview.splitlines()) == {"é" * 99}  # cut between lines, not inside a character
    assert "Only the beginning is shown" in shown.text_content()
