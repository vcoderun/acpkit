from __future__ import annotations as _annotations

from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

import httpx
import httpx2


@dataclass(kw_only=True)
class RequestAuthState:
    token: str | None = field(default=None, repr=False)


class RequestAuthContext:
    def __init__(self) -> None:
        self._state: ContextVar[RequestAuthState | None] = ContextVar(
            f"codex_request_auth_{id(self)}", default=None
        )

    @contextmanager
    def attempt(self) -> Generator[RequestAuthState]:
        state = RequestAuthState()
        token = self._state.set(state)
        try:
            yield state
        finally:
            state.token = None
            self._state.reset(token)

    def capture(self, request: httpx.Request | httpx2.Request) -> None:
        """Retain the sent token locally; SDK exceptions redact authentication headers."""
        state = self._state.get()
        if state is not None:
            value = request.headers.get("authorization", "")
            state.token = value[7:] if value.startswith("Bearer ") and len(value) > 7 else None
