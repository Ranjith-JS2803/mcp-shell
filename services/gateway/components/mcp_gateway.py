"""Everything involved in bridging a tool call to ecommerce-mcp-server:
the persistent MCP session, the in-memory template cache, and the payload
size guard. Grouped in one file since they're all "the MCP-gateway logic"
— one cohesive responsibility, even though it does three things.
"""

import asyncio
import json
import logging
import os
from collections.abc import Awaitable, Callable
from typing import TypeVar

from mcp import ClientSession, MCPError
from mcp.client.streamable_http import streamable_http_client
from mcp.types import INVALID_REQUEST, CallToolResult

logger = logging.getLogger("gateway")

T = TypeVar("T")

MCP_SERVER_URL = os.environ.get("MCP_SERVER_URL", "http://ecommerce-mcp-server:8002/mcp")

MAX_ITEMS = 500
MAX_BYTES = 256 * 1024

RECONNECT_DELAY = 2.0  # seconds between attempts while the server is down
SESSION_WAIT = 10.0  # how long a request waits for a reconnect before failing
PING_TIMEOUT = 3.0  # must stay under the container healthcheck's own timeout


class PayloadTooLarge(Exception):
    def __init__(self, payload_bytes: int) -> None:
        self.payload_bytes = payload_bytes
        super().__init__(f"structuredContent is {payload_bytes} bytes, exceeds {MAX_BYTES}")


def _is_session_lost(e: MCPError) -> bool:
    """True when the server doesn't know our session, i.e. it restarted.
    It rejects the request before running anything, so retrying is safe."""
    return e.code == INVALID_REQUEST and e.message in ("Session not found", "Session terminated")


class MCPGateway:
    """Owns the one persistent MCP session, reused for every request — not
    one session per call — and replaced whenever the server restarts.

    A session has to be closed by the same task that opened it, so a
    background task holds it. Request handlers only borrow it, and report
    it as lost when the server stops recognising it.
    """

    def __init__(self, url: str = MCP_SERVER_URL) -> None:
        self.url = url
        self.session: ClientSession | None = None
        self._ready = asyncio.Event()
        self._lost = asyncio.Event()
        self._holder: asyncio.Task | None = None
        self._last_error: Exception | None = None
        self._template_cache: dict[str, str] = {}
        self.cache_hits = 0
        self.cache_misses = 0

    # -- session lifecycle --------------------------------------------------

    async def connect(self, timeout: float = 30.0) -> None:
        """Waits instead of crashing gateway's startup — depends_on only
        gates container start order, not "the MCP server can actually
        handle a session.initialize() yet"."""
        self._holder = asyncio.create_task(self._hold_session())
        try:
            await asyncio.wait_for(self._ready.wait(), timeout)
        except TimeoutError:
            await self.close()
            raise RuntimeError(f"Could not connect to MCP server at {self.url} in {timeout}s") from self._last_error

    async def close(self) -> None:
        if self._holder is not None:
            self._holder.cancel()
            await asyncio.gather(self._holder, return_exceptions=True)
            self._holder = None

    async def _hold_session(self) -> None:
        while True:
            try:
                async with (
                    streamable_http_client(self.url) as (read, write),
                    ClientSession(read, write) as session,
                ):
                    await session.initialize()
                    self._template_cache.clear()  # a restarted server may ship new templates
                    self._lost.clear()
                    self.session = session
                    self._ready.set()
                    try:
                        await self._lost.wait()
                    finally:
                        self._ready.clear()
                        self.session = None
                logger.warning("MCP session lost, reconnecting")
            except Exception as e:
                self._last_error = e
                logger.warning("MCP connection failed, retrying in %ss: %r", RECONNECT_DELAY, e)
                await asyncio.sleep(RECONNECT_DELAY)

    async def _borrow_session(self) -> ClientSession:
        try:
            await asyncio.wait_for(self._ready.wait(), SESSION_WAIT)
        except TimeoutError:
            pass
        if self.session is None:
            raise ConnectionError("not connected to the MCP server")
        return self.session

    async def _request(self, send: Callable[[ClientSession], Awaitable[T]]) -> T:
        session = await self._borrow_session()
        try:
            return await send(session)
        except MCPError as e:
            if not _is_session_lost(e):
                raise
        # Several requests can fail on the same session at once; only the
        # first one should discard it, not the replacement.
        if self.session is session:
            self._ready.clear()
            self._lost.set()
        return await send(await self._borrow_session())

    async def ping(self) -> bool:
        try:
            await asyncio.wait_for(self.list_tools(), PING_TIMEOUT)
            return True
        except Exception:
            return False

    # -- MCP calls ------------------------------------------------------------

    async def list_tools(self):
        result = await self._request(lambda s: s.list_tools())
        return result.tools

    async def call_tool(self, tool_name: str, arguments: dict) -> CallToolResult:
        return await self._request(lambda s: s.call_tool(tool_name, arguments))

    async def read_resource(self, uri: str) -> str:
        result = await self._request(lambda s: s.read_resource(uri))
        return result.contents[0].text

    # -- template cache ---------------------------------------------------------

    async def get_template(self, uri: str) -> tuple[str, bool]:
        """Returns (html, cache_hit). Warm after the first tools/call that
        references a given template — later calls skip resources/read."""
        if uri in self._template_cache:
            self.cache_hits += 1
            return self._template_cache[uri], True
        self.cache_misses += 1
        html = await self.read_resource(uri)
        self._template_cache[uri] = html
        return html, False

    # -- size guard ---------------------------------------------------------------

    @staticmethod
    def apply_size_guard(structured_content: dict | None) -> tuple[dict | None, dict]:
        """Catches a careless tool response before it reaches the LLM
        context or the snapshot store: arrays capped at MAX_ITEMS, whole
        payload rejected above MAX_BYTES."""
        if structured_content is None:
            return None, {"truncated": False, "payload_bytes": 0}

        truncated = False
        guarded = {}
        for key, value in structured_content.items():
            if isinstance(value, list) and len(value) > MAX_ITEMS:
                guarded[key] = value[:MAX_ITEMS]
                truncated = True
            else:
                guarded[key] = value

        payload_bytes = len(json.dumps(guarded, default=str).encode())
        if payload_bytes > MAX_BYTES:
            raise PayloadTooLarge(payload_bytes)

        return guarded, {"truncated": truncated, "payload_bytes": payload_bytes}
