"""Synchronous wrapper around an MCP client session, for use inside the (synchronous) LangGraph agent.

The MCP SDK is async and its sessions must be opened and closed in the same task, so one background thread
owns an event loop and a long-lived task that keeps the session open and serves requests from a queue.

    with MCPToolbox.stdio() as tb:          # spawns `python -m scagent.server` as a subprocess
        tb.list_tools()                     # -> [{"name", "description", "parameters"}]
        tb.call("run_sql", {"sql": "SELECT 1"})
"""
from __future__ import annotations

import asyncio
import concurrent.futures as cf
import json
import os
import sys
import threading
from typing import Any

from mcp import Client, StdioServerParameters


class MCPToolbox:
    def __init__(self, target: Any, timeout_s: float = 60.0):
        self.target, self.timeout_s = target, timeout_s
        self._loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self._error: BaseException | None = None
        self._queue: asyncio.Queue | None = None
        self._thread = threading.Thread(target=self._loop.run_until_complete, args=(self._serve(),), daemon=True)
        self._thread.start()
        if not self._ready.wait(timeout_s):
            raise TimeoutError("MCP server did not start in time")
        if self._error:
            raise RuntimeError(f"could not connect to MCP server: {self._error}") from self._error
        self.server_name = "supplychain-db"
        self.calls: dict[str, int] = {}

    @classmethod
    def stdio(cls, db_path: str | None = None) -> "MCPToolbox":
        env = dict(os.environ)
        src = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        env["PYTHONPATH"] = src + os.pathsep + env.get("PYTHONPATH", "")
        if db_path:
            env["SCAGENT_DB"] = db_path
        return cls(StdioServerParameters(command=sys.executable, args=["-m", "scagent.server"], env=env))

    @classmethod
    def in_process(cls, server) -> "MCPToolbox":
        return cls(server)

    async def _serve(self) -> None:
        self._queue = asyncio.Queue()
        try:
            async with Client(self.target) as client:
                self._ready.set()
                while True:
                    item = await self._queue.get()
                    if item is None:
                        break
                    fn, fut = item
                    try:
                        fut.set_result(await fn(client))
                    except BaseException as e:  # noqa: BLE001 - forwarded to the caller
                        fut.set_exception(e)
        except BaseException as e:  # noqa: BLE001
            self._error = e
            self._ready.set()

    def _submit(self, fn) -> Any:
        fut: cf.Future = cf.Future()
        asyncio.run_coroutine_threadsafe(self._queue.put((fn, fut)), self._loop)
        return fut.result(self.timeout_s)

    # ------------------------------------------------------------------ public API
    def list_tools(self) -> list[dict]:
        res = self._submit(lambda c: c.list_tools())
        return [{"name": t.name, "description": t.description or "", "parameters": t.input_schema}
                for t in res.tools]

    def call(self, name: str, args: dict) -> Any:
        self.calls[name] = self.calls.get(name, 0) + 1
        res = self._submit(lambda c: c.call_tool(name, args))
        text = "\n".join(getattr(b, "text", "") for b in res.content)
        if res.is_error:
            return {"ok": False, "error": text}
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return text

    def read_resource(self, uri: str) -> str:
        res = self._submit(lambda c: c.read_resource(uri))
        return "\n".join(getattr(c, "text", "") for c in res.contents)

    def close(self) -> None:
        if self._thread.is_alive():
            asyncio.run_coroutine_threadsafe(self._queue.put(None), self._loop)
            self._thread.join(10)

    def __enter__(self) -> "MCPToolbox":
        return self

    def __exit__(self, *exc) -> None:
        self.close()
