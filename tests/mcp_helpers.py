"""An agent that uses the MCP server, for the tests; the fixtures are in ``conftest.py``."""

import base64
import re

import httpx2
import pytest
from api_helpers import bearer, png
from mcp import Client, MCPError
from mcp.client.streamable_http import streamable_http_client

ORIGIN = "http://mcp.test"
URL = f"{ORIGIN}/mcp"


class Agent:
    """An MCP client with an API key. Every call opens a connection of its own."""

    def __init__(self, portal, app, token: str, key_id: str | None, mode: str) -> None:
        self.headers = bearer(token)
        self.key_id = key_id
        self._portal = portal
        self._app = app
        self._mode = mode

    def http(self, headers) -> httpx2.AsyncClient:
        transport = httpx2.ASGITransport(app=self._app)
        return httpx2.AsyncClient(transport=transport, headers=headers, base_url=ORIGIN)

    def request(self, method: str, path: str, headers=None, **options) -> httpx2.Response:
        """The answer to a plain HTTP request."""

        async def run():
            async with self.http(self.headers if headers is None else headers) as http:
                return await http.request(method, path, **options)

        return self._portal.call(run)

    def get(self, path: str) -> httpx2.Response:
        return self.request("GET", path, headers={})

    def post(self, headers=None, content: bytes = b"{}") -> httpx2.Response:
        """The answer of the MCP endpoint to a request that is not a tool call."""
        headers = (self.headers if headers is None else headers) | {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }
        return self.request("POST", "/mcp", headers=headers, content=content)

    async def send(self, body) -> httpx2.Response:
        """The answer of the MCP endpoint to a request whose body arrives in parts."""
        headers = self.headers | {"Content-Type": "application/json"}
        async with self.http(headers) as http:
            return await http.post("/mcp", content=body)

    def use(self, action):
        """The result of ``await action(client)`` with a connected MCP client."""

        async def run():
            async with self.http(self.headers) as http:
                connection = streamable_http_client(URL, http_client=http)
                async with Client(connection, mode=self._mode) as client:
                    return await action(client)

        return self._portal.call(run)

    def call(self, tool: str, **arguments) -> str:
        """The text that a successful call returns."""
        result = self._result(tool, arguments)
        assert not result.is_error, result.content
        return self._text(result)

    def refusal(self, tool: str, **arguments) -> str:
        """The text of a call that the server reports as failed."""
        result = self._result(tool, arguments)
        assert result.is_error, result.content
        return self._text(result)

    def rejection(self, tool: str, **arguments) -> str:
        """What the client is told about a call that never reaches the tool."""

        async def action(client):
            with pytest.raises(MCPError) as raised:
                await client.call_tool(tool, arguments)
            return str(raised.value)

        return self.use(action)

    def _result(self, tool, arguments):
        return self.use(lambda client: client.call_tool(tool, arguments))

    @staticmethod
    def _text(result) -> str:
        assert result.structured_content is None  # a client could show it instead of the text
        (block,) = result.content
        return block.text


def b64(content: bytes) -> str:
    return base64.b64encode(content).decode()


def id_in(text: str, prefix: str) -> str:
    """The first ID with this prefix in the text."""
    found = re.search(rf"\b{prefix}_[0-9a-f]{{32}}\b", text)
    assert found, text
    return found[0]


def submitted(agent: Agent, content: bytes | None = None, **options) -> str:
    """Submit a document through MCP and return its job's ID."""
    content = png() if content is None else content
    return id_in(agent.call("submit_document", content_base64=b64(content), **options), "job")


def finished(agent: Agent, new_worker, content=None, engine=None, **options) -> str:
    """Submit a document, run its job and return the job's ID."""
    job_id = submitted(agent, content, **options)
    new_worker(engine=engine).run_pending()
    return job_id
