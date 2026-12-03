from __future__ import annotations as _annotations

from typing import Any, Never

from acp.exceptions import RequestError


class _OptionalAgentMethods:
    """Reject SDK methods whose capabilities the graph adapter does not advertise."""

    async def archive_session(self, session_id: str, **kwargs: Any) -> Never:
        raise RequestError.method_not_found("session/archive")

    async def unarchive_session(self, session_id: str, **kwargs: Any) -> Never:
        raise RequestError.method_not_found("session/unarchive")

    async def session_status(self, session_id: str, **kwargs: Any) -> Never:
        raise RequestError.method_not_found("session/status")

    async def session_options(
        self,
        cwd: str,
        additional_directories: list[str] | None = None,
        session_id: str | None = None,
        **kwargs: Any,
    ) -> Never:
        raise RequestError.method_not_found("session/options")

    async def set_session_title(self, session_id: str, title: str, **kwargs: Any) -> Never:
        raise RequestError.method_not_found("session/set_title")

    async def auth_status(self, **kwargs: Any) -> Never:
        raise RequestError.method_not_found("auth/status")

    async def list_providers(self, **kwargs: Any) -> Never:
        raise RequestError.method_not_found("providers/list")

    async def set_provider(
        self,
        provider_id: str,
        api_type: str,
        base_url: str,
        headers: dict[str, str] | None = None,
        **kwargs: Any,
    ) -> Never:
        raise RequestError.method_not_found("providers/set")

    async def disable_provider(self, provider_id: str, **kwargs: Any) -> Never:
        raise RequestError.method_not_found("providers/disable")

    async def logout(self, **kwargs: Any) -> Never:
        raise RequestError.method_not_found("logout")

    async def notify_mcp(
        self,
        server_id: str,
        request_id: str,
        method: str,
        params: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> Never:
        raise RequestError.method_not_found("mcp/message")
