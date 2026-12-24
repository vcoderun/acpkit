from __future__ import annotations as _annotations

import asyncio
from collections.abc import AsyncGenerator, Callable
from threading import Lock
from typing import Generic, Protocol, TypeVar

__all__ = ("LoopClients",)


class _AsyncCloseable(Protocol):
    async def aclose(self) -> None: ...


ClientT = TypeVar("ClientT", bound=_AsyncCloseable)


async def _closed_with_loop(client: _AsyncCloseable) -> AsyncGenerator[None]:
    """Close ``client`` when the loop that advanced this generator shuts its generators down."""
    try:
        yield
    finally:
        await client.aclose()


class LoopClients(Generic[ClientT]):
    """The HTTP clients of one owner: one for each event loop it is used on.

    A connection only works on the loop that opened it, and two loops can run at the same time: an
    application's, and one a library runs in a thread of its own. So loops never share a client.
    Each client is closed during ``shutdown_asyncgens``, before its loop closes; ``asyncio.run``
    and ``asyncio.Runner`` perform that shutdown automatically.
    """

    def __init__(self, first: ClientT, make: Callable[[], ClientT]) -> None:
        self._make = make
        self._latest = first
        self._unused: ClientT | None = first
        self._bound: dict[asyncio.AbstractEventLoop, tuple[ClientT, AsyncGenerator[None]]] = {}
        self._lock = Lock()

    @property
    def current(self) -> ClientT:
        """The running loop's client, or the last one made where no loop with a client runs."""
        try:
            bound = self._bound.get(asyncio.get_running_loop())
        except RuntimeError:
            bound = None
        return self._latest if bound is None else bound[0]

    async def bind(self) -> ClientT:
        """The running loop's client, made on the loop's first request."""
        loop = asyncio.get_running_loop()
        with self._lock:
            if (bound := self._bound.get(loop)) is not None:
                return bound[0]
            for closed in [known for known in self._bound if known.is_closed()]:
                del self._bound[closed]
            client = self._make() if self._unused is None else self._unused
            self._unused = None
            self._latest = client
            cleanup = _closed_with_loop(client)
            self._bound[loop] = (client, cleanup)
        await anext(cleanup)
        return client

    async def close(self) -> None:
        """Close the running loop's client, or the first one when no loop has used it.

        The client of another loop is closed with that loop.
        """
        bound = self._bound.get(asyncio.get_running_loop())
        if bound is not None:
            await bound[1].aclose()
        elif self._unused is not None:
            await self._unused.aclose()
