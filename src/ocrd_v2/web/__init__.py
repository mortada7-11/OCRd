"""The web UI service: a browser front end that is a client of the HTTP API."""

from .app import WebSettings, create_app

__all__ = ["WebSettings", "create_app"]
