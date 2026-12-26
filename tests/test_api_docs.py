"""The interactive API documentation, which must work without internet access."""

import re

import pytest
from fastapi.testclient import TestClient
from lxml import html

OTHER_HOST = re.compile(r"""(?:\b[a-z][a-z0-9+.-]*:)?//[^\s"'<>]+""", re.IGNORECASE)


def loaded_files(page: str) -> list[str]:
    """The URLs of the scripts, styles and icons that the page loads."""
    document = html.fromstring(page)
    return [*document.xpath("//script/@src"), *document.xpath("//link/@href")]


def test_the_docs_page_refers_to_no_other_host(client):
    page = client.get("/docs")

    assert page.status_code == 200
    assert OTHER_HOST.findall(page.text) == []
    # Unless told otherwise, Swagger UI may send the document's URL to validator.swagger.io.
    assert re.search(r'"validatorUrl": null\b', page.text)


def test_the_api_serves_every_file_of_the_docs_page(client):
    files = {path: client.get(path) for path in loaded_files(client.get("/docs").text)}

    assert {path: file.status_code for path, file in files.items()} == dict.fromkeys(files, 200)
    kinds = sorted(file.headers["content-type"].partition(";")[0] for file in files.values())
    assert kinds == ["image/png", "text/css", "text/javascript"]
    (style,) = (file.text for path, file in files.items() if path.endswith(".css"))
    assert "@import" not in style
    assert set(re.findall(r"""url\(["']?(\w+:)?""", style)) == {"data:"}


def test_the_docs_page_works_behind_a_path_prefix(client):
    page = TestClient(client.app, root_path="/ocr").get("/docs").text

    assert "url: '/ocr/openapi.json'" in page
    assert all(path.startswith("/ocr/docs/") for path in loaded_files(page))


@pytest.mark.parametrize("path", ["/redoc", "/docs/oauth2-redirect"])
def test_fastapis_other_pages_are_not_served(client, path):
    assert client.get(path).status_code == 404
