"""Minimal MCP client for the Streamable HTTP transport (FastMCP servers).

Only what the bot needs: open a session, call one tool, close the session.
Written on top of httpx (already a dependency) instead of pulling in the full
``mcp`` SDK and its server-side dependency tree for three JSON-RPC requests.

Protocol, per request:
  1. POST ``initialize``            -> server may return an ``Mcp-Session-Id``
  2. POST ``notifications/initialized``
  3. POST ``tools/call``
  4. DELETE the session (best effort)

A POST may be answered either with ``application/json`` or with a
``text/event-stream`` holding one or more SSE events; both are handled.

Configuration comes only from the environment, never from code:
  TG_MCP_URL    full endpoint URL (e.g. https://host/mcp)   — required
  TG_MCP_TOKEN  optional bearer token sent as ``Authorization``

The URL may carry a secret, so it is never logged.
"""

import json
import logging
import os
from typing import Any, Optional

import httpx

_log = logging.getLogger(__name__)

PROTOCOL_VERSION = "2025-06-18"
_TIMEOUT = httpx.Timeout(30.0, connect=10.0)


class McpError(Exception):
    """Transport failure, JSON-RPC error, or a tool result with isError=true."""


def mcp_url() -> str:
    return (os.getenv("TG_MCP_URL") or "").strip()


def is_configured() -> bool:
    return bool(mcp_url())


def _parse_sse(body: str) -> list[dict]:
    """Extract the JSON payloads of every SSE ``data:`` event in `body`."""
    messages: list[dict] = []
    data_lines: list[str] = []

    def flush() -> None:
        if data_lines:
            raw = "\n".join(data_lines)
            data_lines.clear()
            try:
                messages.append(json.loads(raw))
            except json.JSONDecodeError:
                _log.warning("MCP: skipping non-JSON SSE event")

    for line in body.splitlines():
        if not line.strip():
            flush()
        elif line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
        # `event:`, `id:`, `retry:` and comments are irrelevant here.
    flush()
    return messages


def _pick_response(payloads: list[Any], request_id: int) -> dict:
    """Find the JSON-RPC response for `request_id` among the received messages
    (servers may interleave log/progress notifications before it)."""
    for item in payloads:
        batch = item if isinstance(item, list) else [item]
        for msg in batch:
            if isinstance(msg, dict) and msg.get("id") == request_id and (
                "result" in msg or "error" in msg
            ):
                return msg
    raise McpError(f"no JSON-RPC response for request id {request_id}")


class _Session:
    def __init__(self, client: httpx.AsyncClient, url: str, token: str) -> None:
        self._client = client
        self._url = url
        self._token = token
        self._session_id: Optional[str] = None
        self._protocol: Optional[str] = None
        self._next_id = 1

    def _headers(self) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        if self._protocol:
            headers["MCP-Protocol-Version"] = self._protocol
        return headers

    async def _post(self, payload: dict) -> httpx.Response:
        try:
            resp = await self._client.post(self._url, json=payload, headers=self._headers())
        except httpx.HTTPError as exc:
            raise McpError(f"transport error: {type(exc).__name__}") from exc
        if resp.status_code >= 400:
            raise McpError(f"HTTP {resp.status_code} for {payload.get('method')}")
        return resp

    async def request(self, method: str, params: dict) -> dict:
        request_id = self._next_id
        self._next_id += 1
        resp = await self._post(
            {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
        )
        sid = resp.headers.get("mcp-session-id")
        if sid:
            self._session_id = sid

        content_type = resp.headers.get("content-type", "").lower()
        if "text/event-stream" in content_type:
            payloads: list[Any] = _parse_sse(resp.text)
        else:
            try:
                payloads = [resp.json()]
            except ValueError as exc:
                raise McpError(f"invalid JSON response for {method}") from exc

        msg = _pick_response(payloads, request_id)
        if "error" in msg:
            err = msg["error"] or {}
            raise McpError(f"{method} failed: {err.get('message', err)}")
        return msg.get("result") or {}

    async def notify(self, method: str, params: Optional[dict] = None) -> None:
        payload: dict = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        await self._post(payload)

    async def initialize(self) -> None:
        result = await self.request(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "notion-saved-message-bot", "version": "1.0"},
            },
        )
        self._protocol = result.get("protocolVersion") or PROTOCOL_VERSION
        await self.notify("notifications/initialized")

    async def close(self) -> None:
        if not self._session_id:
            return
        try:
            await self._client.delete(self._url, headers=self._headers())
        except httpx.HTTPError:
            pass  # the server expires idle sessions anyway


def tool_result_text(result: dict) -> str:
    """Concatenate the text blocks of a tools/call result."""
    parts = [
        block.get("text", "")
        for block in result.get("content") or []
        if isinstance(block, dict) and block.get("type") == "text"
    ]
    return "\n".join(p for p in parts if p).strip()


def tool_result_data(result: dict) -> Any:
    """Structured payload of a tools/call result: ``structuredContent`` when the
    server sent it, else the text content parsed as JSON, else the raw text."""
    structured = result.get("structuredContent")
    if structured is not None:
        # FastMCP wraps non-object return values as {"result": ...}.
        if isinstance(structured, dict) and set(structured) == {"result"}:
            return structured["result"]
        return structured
    text = tool_result_text(result)
    try:
        return json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return text


async def call_tool(name: str, arguments: Optional[dict] = None) -> dict:
    """Open a session, call tool `name`, close the session, return the raw result.

    Raises McpError on any failure, including a result flagged ``isError``.
    """
    url = mcp_url()
    if not url:
        raise McpError("TG_MCP_URL is not set")
    token = (os.getenv("TG_MCP_TOKEN") or "").strip()

    async with httpx.AsyncClient(timeout=_TIMEOUT, follow_redirects=True) as client:
        session = _Session(client, url, token)
        try:
            await session.initialize()
            result = await session.request(
                "tools/call", {"name": name, "arguments": arguments or {}}
            )
        finally:
            await session.close()

    if result.get("isError"):
        raise McpError(f"tool {name} returned an error: {tool_result_text(result)[:300]}")
    return result
