"""The in-process door's transport: one ASGI app in this process, answered to a synchronous ``httpx.Client``."""

from __future__ import annotations

import asyncio
import atexit
from collections.abc import AsyncIterator, MutableMapping
from contextlib import ExitStack, asynccontextmanager
from threading import Thread
from typing import Any
from weakref import finalize

import httpx
from anyio.from_thread import start_blocking_portal


class InProcessTransport(httpx.BaseTransport):
    """``httpx.ASGITransport`` for a synchronous client: ``app`` runs on one event loop thread, from its startup here
    to its shutdown at ``close``, or at exit. Dropped without either, it shuts down on a thread of its own, never on
    the one that dropped it."""

    def __init__(self, app: Any) -> None:
        state: dict[str, Any] = {}

        async def served(scope: MutableMapping[str, Any], receive: Any, send: Any) -> None:
            await app({**scope, "state": dict(state)}, receive, send)

        self._app = httpx.ASGITransport(served, raise_app_exceptions=False)
        with ExitStack() as opened:
            self._portal = opened.enter_context(start_blocking_portal())
            opened.enter_context(self._portal.wrap_async_context_manager(_lifespan(app, state)))
            self._opened = opened.pop_all()
        atexit.register(self._opened.close)
        self._dropped = finalize(self, Thread(target=_shut_down, args=(self._opened,), daemon=True).start)
        self._dropped.atexit = False

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        request.read()
        return self._portal.call(self._answer, request)

    async def _answer(self, request: httpx.Request) -> httpx.Response:
        answer = await self._app.handle_async_request(request)
        body = b"".join([part async for part in answer.stream])
        return httpx.Response(answer.status_code, headers=answer.headers, stream=httpx.ByteStream(body))

    def close(self) -> None:
        self._dropped.detach()
        _shut_down(self._opened)


def _shut_down(opened: ExitStack) -> None:
    atexit.unregister(opened.close)
    opened.close()


@asynccontextmanager
async def _lifespan(app: Any, state: dict[str, Any]) -> AsyncIterator[None]:
    """The app's startup before the block and its shutdown after it. An app that ends on the lifespan scope without a
    word has neither, and is served without them, as the ASGI specification asks."""
    inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    said: list[str] = []
    heard = asyncio.Event()

    async def send(message: MutableMapping[str, Any]) -> None:
        said.append(message["type"])
        heard.set()

    async def run() -> None:
        try:
            await app({"type": "lifespan", "asgi": {"version": "3.0"}, "state": state}, inbox.get, send)
        except Exception:
            if said:
                raise
        finally:
            heard.set()

    async def turn(phase: str) -> None:
        heard.clear()
        await inbox.put({"type": f"lifespan.{phase}"})
        await heard.wait()
        failed = said[-1:] == [f"lifespan.{phase}.failed"]
        if failed or running.done():
            await running
        if failed:
            raise RuntimeError(f"the app's {phase} failed")

    running = asyncio.create_task(run())
    await turn("startup")
    try:
        yield
    finally:
        if not running.done():
            await turn("shutdown")
