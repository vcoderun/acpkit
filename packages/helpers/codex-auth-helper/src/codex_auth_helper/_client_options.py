from __future__ import annotations as _annotations

from collections.abc import Awaitable, Callable, Mapping
from typing import TYPE_CHECKING, Any

import httpx2
from openai import DataResidency, NotGiven
from openai.auth import WorkloadIdentity, X509WorkloadIdentity
from typing_extensions import TypedDict

if TYPE_CHECKING:
    from openai._provider import _Provider


class ClientOptions(TypedDict, total=False):
    organization: str | None
    project: str | None
    webhook_secret: str | None
    websocket_base_url: str | httpx2.URL | None
    timeout: float | httpx2.Timeout | None
    max_retries: int
    default_headers: Mapping[str, str] | None
    default_query: Mapping[str, object] | None
    _enforce_credentials: bool


class ClientCopyOptions(TypedDict, total=False):
    admin_api_key: str | None
    workload_identity: WorkloadIdentity | X509WorkloadIdentity | None
    provider: _Provider | None | NotGiven
    organization: str | None
    project: str | None
    webhook_secret: str | None
    websocket_base_url: str | httpx2.URL | None
    base_url: str | httpx2.URL | None | NotGiven
    data_residency: DataResidency | None
    timeout: float | httpx2.Timeout | None | NotGiven
    max_retries: int | NotGiven
    default_headers: Mapping[str, str] | None
    set_default_headers: Mapping[str, str] | None
    default_query: Mapping[str, object] | None
    set_default_query: Mapping[str, object] | None
    _enforce_credentials: bool | None
    _extra_kwargs: Mapping[str, Any]


class AsyncClientCopyOptions(ClientCopyOptions, total=False):
    api_key: str | Callable[[], Awaitable[str]] | None
    http_client: httpx2.AsyncClient | None


class SyncClientCopyOptions(ClientCopyOptions, total=False):
    api_key: str | Callable[[], str] | None
    http_client: httpx2.Client | None
