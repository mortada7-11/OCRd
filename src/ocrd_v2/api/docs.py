"""The interactive API documentation at ``/docs``, served without help from other hosts."""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.responses import HTMLResponse
from starlette.staticfiles import StaticFiles

DOCS_PATH = "/docs"
_FILES = Path(__file__).parent / "static"
_SWAGGER_UI = f"{DOCS_PATH}/static/swagger-ui-5.36.0"
"""The version is in the path, so browsers do not mix the cached files of two versions."""


def install_docs(app: FastAPI) -> None:
    """Serve Swagger UI from the package. FastAPI's own pages load it from public servers."""

    async def docs(request: Request) -> HTMLResponse:
        root_path = request.scope.get("root_path", "").rstrip("/")
        files = root_path + _SWAGGER_UI
        return get_swagger_ui_html(
            openapi_url=f"{root_path}{app.openapi_url}",
            title=f"{app.title} - Swagger UI",
            swagger_js_url=f"{files}/swagger-ui-bundle.js",
            swagger_css_url=f"{files}/swagger-ui.css",
            swagger_favicon_url=f"{files}/favicon-32x32.png",
            # By default, Swagger UI can have validator.swagger.io check the document.
            swagger_ui_parameters={"validatorUrl": None},
        )

    app.add_route(DOCS_PATH, docs, include_in_schema=False)
    app.mount(f"{DOCS_PATH}/static", StaticFiles(directory=_FILES))
