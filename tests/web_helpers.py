"""Helpers shared by the web UI tests; the fixtures are in ``conftest.py``."""

from lxml import html

ORIGIN = "https://ui.test"
PASSWORD = "correct horse battery"


def sign_in(web, *, username: str = "admin", password: str = PASSWORD, next: str = "/"):
    return web.post("/login", data={"username": username, "password": password, "next": next})


def page(response) -> html.HtmlElement:
    """The page as a browser would see it."""
    assert response.headers["content-type"] == "text/html; charset=utf-8", response.text
    return html.document_fromstring(response.text)


def links(response) -> dict[str, str]:
    """Where each link of the page leads, by its text."""
    return {" ".join(a.text_content().split()): a.get("href") for a in page(response).iter("a")}


def rows(response) -> list[list[str]]:
    """The cells of the page's table, without its header."""
    return [
        [" ".join(cell.text_content().split()) for cell in row.iter("td")]
        for row in page(response).iterfind(".//tbody/tr")
    ]


def alert(response) -> str:
    """The problem that the page reports, or "" if it reports none."""
    return " ".join(
        " ".join(element.text_content().split())
        for element in page(response).iterfind(".//*[@role='alert']")
    )


def fields(response, action: str) -> dict[str, str | list[str]]:
    """What a browser would submit for the form with this ``action``, as it is on the page."""
    (form,) = (form for form in page(response).forms if form.get("action") == action)
    values: dict[str, str | list[str]] = {}
    for name, value in form.form_values():
        if name in values:
            earlier = values[name]
            values[name] = [*(earlier if isinstance(earlier, list) else [earlier]), value]
        else:
            values[name] = value
    return values
