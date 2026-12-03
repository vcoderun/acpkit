from __future__ import annotations as _annotations

from pathlib import Path
from typing import Any, cast

import pytest
from acp.exceptions import RequestError
from acp.schema import (
    ClientCapabilities,
    ClientSessionCapabilities,
    CompactionCapabilities,
    ImageContentBlock,
    SessionUpdateCompactionSummaryChunk,
    SystemPrompt,
    TextContentBlock,
)
from pydantic_acp import AcpSessionContext, AdapterConfig, RecordingACPClient, create_acp_agent
from pydantic_acp.client import AcpHostBridge
from pydantic_acp.command_agent import AcpCommandAgent, AcpCommandOptions
from pydantic_acp.projection import build_compaction_updates
from pydantic_ai import Agent, CompactionPart, ModelResponse
from pydantic_ai.models.test import TestModel


@pytest.mark.parametrize(
    "method,args",
    [
        ("archive_session", ("s",)),
        ("unarchive_session", ("s",)),
        ("session_status", ("s",)),
        ("session_options", ("/workspace",)),
        ("set_session_title", ("s", "title")),
        ("auth_status", ()),
        ("list_providers", ()),
        ("set_provider", ("p", "openai", "https://example.test")),
        ("disable_provider", ("p",)),
        ("notify_mcp", ("server", "req", "ping")),
    ],
)
async def test_unadvertised_optional_operations_fail_explicitly(
    method: str, args: tuple[str, ...]
) -> None:
    adapter = create_acp_agent(Agent(TestModel()))
    with pytest.raises(RequestError) as caught:
        await getattr(adapter, method)(*args)
    assert caught.value.code == -32601


@pytest.mark.parametrize(
    "method", ["new_session", "load_session", "resume_session", "fork_session"]
)
async def test_initial_config_options_are_rejected(method: str, tmp_path: Path) -> None:
    adapter = create_acp_agent(Agent(TestModel()))
    kwargs: dict[str, Any] = {
        "cwd": str(tmp_path),
        "config_options": [{"id": "mode", "value": "x"}],
    }
    if method != "new_session":
        kwargs["session_id"] = "missing"
    with pytest.raises(RequestError) as caught:
        await getattr(adapter, method)(**kwargs)
    assert caught.value.code == -32602


async def test_session_filters_closed_sessions_and_cursor_fork(tmp_path: Path) -> None:
    adapter = create_acp_agent(Agent(TestModel()))
    adapter.on_connect(RecordingACPClient())
    created = await adapter.new_session(str(tmp_path))
    assert (await adapter.list_sessions(archived="only")).sessions == []
    with pytest.raises(RequestError):
        await adapter.list_sessions(archived="invalid")
    with pytest.raises(RequestError):
        await adapter.fork_session(created.session_id, str(tmp_path), cursor_id="cursor")
    await adapter.close_session(created.session_id)
    with pytest.raises(RequestError):
        await adapter.prompt(created.session_id, [TextContentBlock(text="hello")])


async def test_system_prompt_rejects_nontext_and_keeps_default(tmp_path: Path) -> None:
    def factory(session: AcpSessionContext) -> Agent[None, str]:
        assert session.render_system_prompt("default") == "default"
        return Agent(TestModel(), deps_type=type(None))

    adapter = create_acp_agent(
        agent_factory=factory, config=AdapterConfig(allow_system_prompt=True)
    )
    adapter.on_connect(RecordingACPClient())
    await adapter.new_session(str(tmp_path))
    with pytest.raises(RequestError):
        await adapter.new_session(
            str(tmp_path),
            system_prompt=SystemPrompt(
                mode="append", content=[ImageContentBlock(data="AA==", mime_type="image/png")]
            ),
        )


def test_markdown_plan_path_requires_absolute_path() -> None:
    with pytest.raises(ValueError, match="absolute"):
        AdapterConfig(plan_markdown_path="relative.md")


@pytest.mark.parametrize("content", ["", "retained context"])
def test_native_compaction_preserves_summary(content: str) -> None:
    updates = build_compaction_updates(
        [ModelResponse(parts=[CompactionPart(content=content)])],
        native=True,
    )
    assert len(updates) == 1
    payload = updates[0].model_dump(by_alias=True)
    assert payload["sessionUpdate"] == "compaction_update"
    assert payload["status"] == "completed"
    assert bool(payload["summary"]) is bool(content)


async def test_host_bridge_forwards_current_callbacks() -> None:
    client = RecordingACPClient()
    bridge = AcpHostBridge(delegate=client)
    await bridge.auth_status_update("authenticated")
    assert client.auth_updates == [("authenticated", None)]
    with pytest.raises(RequestError) as caught:
        await bridge.mcp_message("server", "request", "ping")
    assert caught.value.code == -32601
    await AcpHostBridge().auth_status_update("unauthenticated")
    await AcpHostBridge(delegate=cast("Any", object())).auth_status_update("unauthenticated")


async def test_compaction_summary_chunks_survive_session_reload(tmp_path: Path) -> None:
    sessions: list[AcpSessionContext] = []

    def factory(session: AcpSessionContext) -> Agent[None, str]:
        sessions.append(session)
        return Agent(TestModel(), deps_type=type(None))

    adapter = create_acp_agent(agent_factory=factory)
    client = RecordingACPClient()
    adapter.on_connect(client)
    await adapter.initialize(
        1,
        ClientCapabilities(session=ClientSessionCapabilities(compaction=CompactionCapabilities())),
    )
    created = await adapter.new_session(str(tmp_path))
    chunk = SessionUpdateCompactionSummaryChunk(
        compaction_id="compact", content=TextContentBlock(text="summary")
    )
    await sessions[-1].emit_update(chunk)
    client.updates.clear()
    await adapter.load_session(str(tmp_path), created.session_id)
    assert any(record.update == chunk for record in client.updates)


@pytest.mark.parametrize(
    "method,args",
    [
        ("delete_session", ("s",)),
        ("archive_session", ("s",)),
        ("unarchive_session", ("s",)),
        ("session_status", ("s",)),
        ("session_options", ("/workspace", ["/extra"], "s")),
        ("set_session_title", ("s", "title")),
        ("auth_status", ()),
        ("list_providers", ()),
        ("set_provider", ("p", "openai", "https://example.test", {"x": "y"})),
        ("disable_provider", ("p",)),
        ("logout", ()),
        ("notify_mcp", ("server", "req", "ping", {"x": 1})),
    ],
)
async def test_command_facade_forwards_optional_sdk_operations(
    tmp_path: Path,
    method: str,
    args: tuple[Any, ...],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    class Connection:
        async def forward(self, *values: Any, **kwargs: Any) -> None:
            calls.append((values, kwargs))

    connection = Connection()
    monkeypatch.setattr(Connection, method, Connection.forward, raising=False)
    command = AcpCommandAgent(options=AcpCommandOptions(command=("agent",), cwd=tmp_path))

    async def connect(self: AcpCommandAgent) -> Any:
        return connection

    monkeypatch.setattr(AcpCommandAgent, "_ensure_connection", connect)
    await getattr(command, method)(*args, marker="kept")
    assert calls == [(args, {"marker": "kept"})]
