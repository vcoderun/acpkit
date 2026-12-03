from __future__ import annotations as _annotations

import asyncio
from collections.abc import AsyncGenerator
from typing import Protocol

__all__ = ("close_on_loop_shutdown", "loop_has_stopped")


class _AsyncCloseable(Protocol):
    async def aclose(self) -> None: ...


async def close_on_loop_shutdown(client: _AsyncCloseable) -> AsyncGenerator[None]:
    """Close an owned client during ``shutdown_asyncgens``, before its loop closes.

    The owner must advance this generator once and retain it for the client's lifetime.
    ``asyncio.run`` and ``asyncio.Runner`` perform the shutdown automatically.
    """
    try:
        yield
    finally:
        await client.aclose()


def loop_has_stopped(
    previous: asyncio.AbstractEventLoop | None, current: asyncio.AbstractEventLoop
) -> bool:
    """Whether an async HTTP client last used on ``previous`` must be replaced on ``current``.

    An HTTP connection pool keeps the connections it opened bound to that loop. Once the loop has
    stopped, for example after ``asyncio.run`` returned, those connections can neither serve nor
    close on another loop. A loop that still runs is left alone: it may be serving the client
    concurrently, as Pydantic AI also assumes for the clients its providers own.
    """
    return previous is not None and previous is not current and not previous.is_running()
