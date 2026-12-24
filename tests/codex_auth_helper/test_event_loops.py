from __future__ import annotations as _annotations

import asyncio
import gc
import json
from collections.abc import Awaitable, Coroutine, Iterator
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from typing import Any, Self, TypeVar

import httpx2
import pytest
from codex_auth_helper import CodexAuthConfig, create_codex_async_openai

from .support import write_auth_file

T = TypeVar("T")


class _KeepAliveHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    paths: list[str] = []

    def _reply(self, payload: dict[str, object]) -> None:
        self.paths.append(self.path)
        body = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        self._reply({"object": "list", "data": []})

    def do_POST(self) -> None:
        self.rfile.read(int(self.headers.get("Content-Length", "0")))
        self._reply({"access_token": "refreshed", "id_token": None, "refresh_token": "next"})

    def log_message(self, format: str, *args: object) -> None:
        del format, args


@pytest.fixture
def server_url() -> Iterator[str]:
    _KeepAliveHandler.paths = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _KeepAliveHandler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


def _run(awaitable: Awaitable[object], errors: list[dict[str, Any]]) -> None:
    """Run on a new loop, as ``asyncio.run`` does, collecting errors the loop only reports."""

    async def main() -> None:
        asyncio.get_running_loop().set_exception_handler(lambda _, context: errors.append(context))
        await awaitable
        gc.collect()
        await asyncio.sleep(0)

    asyncio.run(main())


class _LoopThread:
    """An event loop that runs in a thread of its own until the test leaves the block."""

    def __enter__(self) -> Self:
        self.loop = asyncio.new_event_loop()
        self.thread = Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        return self

    def run(self, awaitable: Coroutine[Any, Any, T]) -> T:
        return asyncio.run_coroutine_threadsafe(awaitable, self.loop).result(10)

    def __exit__(self, *_: object) -> None:
        self.run(self.loop.shutdown_asyncgens())
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(10)
        self.loop.close()


def _config(tmp_path: Path, url: str, *, refresh_every_call: bool = False) -> CodexAuthConfig:
    auth_path = tmp_path / "auth.json"
    write_auth_file(auth_path)
    return CodexAuthConfig(
        auth_path=auth_path,
        api_base_url=f"{url}/codex",
        issuer=url,
        # A margin longer than the token's lifetime makes every token request refresh.
        refresh_margin=timedelta(hours=2) if refresh_every_call else timedelta(seconds=30),
    )


@pytest.mark.parametrize("use_copy", [False, True])
def test_async_client_serves_runs_on_successive_event_loops(
    tmp_path: Path, server_url: str, use_copy: bool
) -> None:
    client = create_codex_async_openai(config=_config(tmp_path, server_url))

    errors: list[dict[str, Any]] = []

    for _ in range(2):
        request_client = client.with_options(max_retries=0) if use_copy else client
        _run(request_client.models.list(), errors)
        assert client.is_closed()
    _run(client.close(), errors)

    assert _KeepAliveHandler.paths == ["/codex/models", "/codex/models"]
    assert errors == []


def test_token_refresh_runs_on_successive_event_loops(tmp_path: Path, server_url: str) -> None:
    client = create_codex_async_openai(
        config=_config(tmp_path, server_url, refresh_every_call=True)
    )

    errors: list[dict[str, Any]] = []

    _run(client.token_manager.get_access_token(), errors)
    assert client.token_manager.http_client.is_closed
    _run(client.token_manager.get_access_token(), errors)
    assert client.token_manager.http_client.is_closed
    _run(client.close(), errors)

    assert _KeepAliveHandler.paths == ["/oauth/token", "/oauth/token"]
    assert errors == []


@pytest.mark.parametrize("use_copy", [False, True])
def test_async_client_serves_event_loops_that_run_at_the_same_time(
    tmp_path: Path, server_url: str, use_copy: bool
) -> None:
    client = create_codex_async_openai(config=_config(tmp_path, server_url))

    async def ask() -> httpx2.AsyncClient:
        used = client.with_options(max_retries=0) if use_copy else client
        await used.models.list()
        gc.collect()
        await asyncio.sleep(0)
        assert not used.is_closed()
        return used._client

    with _LoopThread() as first:
        with _LoopThread() as second:
            clients = [loop.run(ask()) for loop in (first, second, first, second)]
        # The second loop has stopped: the first keeps its client, and a new loop gets its own.
        clients.append(first.run(ask()))
        clients.append(asyncio.run(ask()))
        first.run(client.close())

    assert clients[0] is clients[2] is clients[4]
    assert clients[1] is clients[3]
    assert len({id(known) for known in clients}) == 3
    assert all(known.is_closed for known in clients)
    assert len(_KeepAliveHandler.paths) == 6


def test_event_loops_send_requests_of_one_client_in_parallel(
    tmp_path: Path, server_url: str
) -> None:
    client = create_codex_async_openai(config=_config(tmp_path, server_url))
    once = client.with_options(max_retries=0)

    async def ask_often() -> None:
        for _ in range(5):
            await asyncio.gather(*(once.models.list() for _ in range(4)))

    with _LoopThread() as first, _LoopThread() as second:
        running = [asyncio.run_coroutine_threadsafe(ask_often(), at.loop) for at in (first, second)]
        for requests in running:
            requests.result(10)

    assert len(_KeepAliveHandler.paths) == 40


def test_token_refresh_runs_on_event_loops_at_the_same_time(
    tmp_path: Path, server_url: str
) -> None:
    client = create_codex_async_openai(
        config=_config(tmp_path, server_url, refresh_every_call=True)
    )

    with _LoopThread() as first, _LoopThread() as second:
        for loop in (first, second, first, second):
            assert loop.run(client.token_manager.get_access_token()) == "refreshed"
        # Closing on one loop leaves the other loop's client alone.
        first.run(client.close())
        assert second.run(client.token_manager.get_access_token()) == "refreshed"

    assert _KeepAliveHandler.paths == ["/oauth/token"] * 5
