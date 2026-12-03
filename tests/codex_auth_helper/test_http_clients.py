from __future__ import annotations as _annotations

from pathlib import Path
from types import ModuleType

import httpx
import httpx2
import pytest
from codex_auth_helper import (
    CodexAsyncOpenAI,
    CodexAuthConfig,
    create_codex_async_openai,
    create_codex_openai,
    create_codex_responses_model,
)
from openai.resources.responses import AsyncResponses
from pydantic_ai import Agent
from pydantic_ai.messages import ModelRequest, TextPart, UserPromptPart
from pydantic_ai.models import ModelRequestParameters
from pydantic_ai.models.openai import OpenAIResponsesModelSettings

from .support import write_auth_file
from .test_websocket import _client, _FakeResponses, _model, _text_events


@pytest.mark.parametrize("http_module", [httpx, httpx2], ids=["legacy", "native"])
async def test_async_responses_accept_injected_http_clients(
    tmp_path: Path, http_module: ModuleType
) -> None:
    auth_path = tmp_path / "auth.json"
    write_auth_file(auth_path, account_id="synthetic-account")
    requests: list[httpx.Request | httpx2.Request] = []

    def handle(request: httpx.Request | httpx2.Request) -> httpx.Response | httpx2.Response:
        requests.append(request)
        return http_module.Response(200, json={})

    http_client = http_module.AsyncClient(transport=http_module.MockTransport(handle))
    client = create_codex_async_openai(
        config=CodexAuthConfig(auth_path=auth_path), http_client=http_client
    )
    try:
        await client.with_raw_response.responses.create(
            model="gpt-test", input="hello", store=False
        )
        assert len(requests) == 1
        assert str(requests[0].url) == "https://chatgpt.com/backend-api/codex/responses"
        assert requests[0].headers["ChatGPT-Account-Id"] == "synthetic-account"
        await client.close()
        assert not http_client.is_closed
    finally:
        await http_client.aclose()


@pytest.mark.parametrize("http_module", [httpx, httpx2], ids=["legacy", "native"])
def test_sync_responses_accept_injected_http_clients(
    tmp_path: Path, http_module: ModuleType
) -> None:
    auth_path = tmp_path / "auth.json"
    write_auth_file(auth_path, account_id="synthetic-account")
    requests: list[httpx.Request | httpx2.Request] = []

    def handle(request: httpx.Request | httpx2.Request) -> httpx.Response | httpx2.Response:
        requests.append(request)
        return http_module.Response(200, json={})

    http_client = http_module.Client(transport=http_module.MockTransport(handle))
    client = create_codex_openai(
        config=CodexAuthConfig(auth_path=auth_path), http_client=http_client
    )
    try:
        client.with_raw_response.responses.create(model="gpt-test", input="hello", store=False)
        assert len(requests) == 1
        assert requests[0].headers["ChatGPT-Account-Id"] == "synthetic-account"
        client.close()
        assert not http_client.is_closed
    finally:
        http_client.close()


async def test_native_pydantic_websocket_setting_cannot_bypass_codex_session(
    tmp_path: Path,
) -> None:
    auth_path = tmp_path / "auth.json"
    write_auth_file(auth_path)
    config = CodexAuthConfig(auth_path=auth_path)
    with pytest.raises(ValueError, match="connection='websocket'"):
        create_codex_responses_model(
            "gpt-test",
            config=config,
            instructions="Synthetic test.",
            settings={"openai_transport": "websocket"},
        )

    model = create_codex_responses_model("gpt-test", config=config, instructions="Synthetic test.")
    settings: OpenAIResponsesModelSettings = {"openai_transport": "websocket"}
    try:
        with pytest.raises(ValueError, match="connection='websocket'"):
            async with model.request_stream(
                [ModelRequest(parts=[UserPromptPart("hello")])],
                settings,
                ModelRequestParameters(),
            ):
                pytest.fail("A native WebSocket must not bypass the Codex session owner.")
    finally:
        await model.client.close()


async def test_pydantic_request_retry_settings_preserve_auth_and_turn_state(tmp_path: Path) -> None:
    auth_path = tmp_path / "auth.json"
    write_auth_file(auth_path, account_id="synthetic-account")
    requests: list[httpx2.Request] = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        body = "".join(
            f"data: {event.model_dump_json()}\n\n"
            for event in _text_events(f"resp_{len(requests)}", "complete")
        )
        return httpx2.Response(
            200,
            headers={"content-type": "text/event-stream", "x-codex-turn-state": "synthetic-turn"},
            text=body,
        )

    http_client = httpx2.AsyncClient(transport=httpx2.MockTransport(handle))
    model = create_codex_responses_model(
        "gpt-test",
        config=CodexAuthConfig(auth_path=auth_path),
        instructions="Synthetic test.",
        http_client=http_client,
    )
    assert isinstance(model.client, CodexAsyncOpenAI)
    try:
        async with model.responses_turn():
            for _ in range(2):
                result = await model.request(
                    [ModelRequest(parts=[UserPromptPart("hello")])],
                    {"max_retries": 0},
                    ModelRequestParameters(),
                )
                assert [part.content for part in result.parts if isinstance(part, TextPart)] == [
                    "complete"
                ]
        assert len(requests) == 2
        assert "x-codex-turn-state" not in requests[0].headers
        assert requests[1].headers["x-codex-turn-state"] == "synthetic-turn"
        copied = model.client.with_options(max_retries=0)
        await copied.close()
        assert not model.client.token_manager.http_client.is_closed
        assert not http_client.is_closed
        with pytest.raises(ValueError, match="credentials cannot be replaced"):
            model.client.with_options(api_key="unrelated-credential")
    finally:
        await model.client.close()
        await http_client.aclose()


def test_sync_copy_keeps_original_credentials_and_transport_owned(tmp_path: Path) -> None:
    auth_path = tmp_path / "auth.json"
    write_auth_file(auth_path)
    client = create_codex_openai(config=CodexAuthConfig(auth_path=auth_path))
    try:
        copied = client.with_options(max_retries=0)
        assert copied.max_retries == 0
        assert client.max_retries == 2
        assert copied.token_manager is client.token_manager
        copied.close()
        assert not client.is_closed()
        assert not client.token_manager.http_client.is_closed
    finally:
        client.close()


async def test_pydantic_retry_client_copy_retains_websocket_continuation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resource = _FakeResponses(
        event_batches=[_text_events("resp_first", "first"), _text_events("resp_second", "second")]
    )
    monkeypatch.setattr(
        AsyncResponses, "connect", lambda self, **kwargs: resource.connect(**kwargs)
    )
    client, http_client = _client(resource)
    model = _model(client)
    agent = Agent(model, model_settings={"max_retries": 0})
    try:
        async with model.responses_session():
            first = await agent.run("first")
            second = await agent.run("second", message_history=first.all_messages())
        assert first.output == "first"
        assert second.output == "second"
        assert len(resource.connections) == 1
        assert resource.connections[0].sent[1]["previous_response_id"] == "resp_first"
        assert resource.connections[0].closed
    finally:
        await http_client.aclose()
