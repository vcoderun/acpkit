from __future__ import annotations as _annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest
from acp.exceptions import RequestError
from acp.interfaces import Client
from acp.schema import (
    ClientCapabilities,
    ImageContentBlock,
    SubagentCapabilities,
    SystemPrompt,
    TextContentBlock,
)
from langchain.agents import create_agent
from langchain_acp import (
    AcpSessionContext,
    AdapterConfig,
    CompiledAgentGraph,
    DeepAgentsProjectionMap,
    MemorySessionStore,
    create_acp_agent,
)
from langchain_acp.projection import DefaultToolClassifier
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import tool
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import START, StateGraph
from langgraph.types import StateSnapshot

from .support import GenericFakeChatModel, RecordingACPClient


@pytest.mark.parametrize(
    "artifact", [None, {"checkpoint_ns": ""}, {"checkpoint_ns": "task:retained"}]
)
async def test_delegation_requires_real_namespace_and_reuses_child_identity(
    tmp_path: Path, artifact: Any
) -> None:
    @tool(response_format="content_and_artifact")
    def task() -> tuple[str, Any]:
        """Delegate the research task."""
        return "Finished", artifact

    model = GenericFakeChatModel(
        messages=iter(
            [
                AIMessage(content="", tool_calls=[{"name": "task", "args": {}, "id": "first"}]),
                AIMessage(content="First done"),
                AIMessage(content="", tool_calls=[{"name": "task", "args": {}, "id": "second"}]),
                AIMessage(content="Second done"),
            ]
        )
    )
    agent = create_acp_agent(graph=create_agent(model=model, tools=[task]))
    client = RecordingACPClient()
    agent.on_connect(cast("Client", client))
    await agent.initialize(
        1, client_capabilities=ClientCapabilities(subagents=SubagentCapabilities())
    )
    parent = await agent.new_session(str(tmp_path))
    for text in ("First", "Second"):
        assert (
            await agent.prompt(parent.session_id, [TextContentBlock(text=text)])
        ).stop_reason == "end_turn"
    children = [
        update for _, update in client.updates if update.session_update == "subagent_update"
    ]
    if artifact and artifact.get("checkpoint_ns"):
        assert len(children) == 2
        assert children[0].model_dump()["session_id"] == children[1].model_dump()["session_id"]
    else:
        assert children == []


@pytest.mark.parametrize(
    "messages",
    [
        None,
        [
            SystemMessage(content="system"),
            ToolMessage(content="orphan", tool_call_id="missing"),
            AIMessage(content="", tool_calls=[{"name": "read", "args": {}, "id": None}]),
        ],
    ],
)
async def test_parent_replay_tolerates_incomplete_child_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, messages: Any
) -> None:
    graph = create_agent(
        model=GenericFakeChatModel(messages=iter([])), tools=[], checkpointer=MemorySaver()
    )
    store = MemorySessionStore()
    agent = create_acp_agent(graph=graph, config=AdapterConfig(session_store=store))
    client = RecordingACPClient()
    agent.on_connect(cast("Client", client))
    await agent.initialize(
        1, client_capabilities=ClientCapabilities(subagents=SubagentCapabilities())
    )
    parent = await agent.new_session(str(tmp_path))
    now = datetime.now(UTC)
    child = AcpSessionContext(
        session_id="child",
        cwd=tmp_path,
        created_at=now,
        updated_at=now,
        metadata={
            "acpkit.parent_session_id": parent.session_id,
            "acpkit.checkpoint_namespace": "task:child",
        },
    )
    store.save(child)

    async def state(*args: Any, **kwargs: Any) -> StateSnapshot:
        del args, kwargs
        return StateSnapshot(
            values={"messages": messages},
            next=(),
            config={},
            metadata=None,
            created_at=None,
            parent_config=None,
            tasks=(),
            interrupts=(),
        )

    monkeypatch.setattr(graph, "aget_state", state)
    await agent.load_session(str(tmp_path), parent.session_id)
    saved = store.get("child")
    assert saved is not None
    assert saved.transcript == []
    child.metadata["acpkit.checkpoint_namespace"] = None
    store.save(child)
    with pytest.raises(RequestError) as caught:
        await agent.load_session(str(tmp_path), parent.session_id)
    assert caught.value.code == -32002


async def test_queued_prompt_is_rejected_while_session_closes(tmp_path: Path) -> None:
    entered = asyncio.Event()
    release = asyncio.Event()

    @dataclass
    class State:
        messages: list[dict[str, object]]

    async def node(state: State) -> dict[str, Any]:
        del state
        entered.set()
        await release.wait()
        return {}

    builder = StateGraph(State)
    builder.add_node("work", node)
    builder.add_edge(START, "work")
    agent = create_acp_agent(graph=builder.compile())
    agent.on_connect(cast("Client", RecordingACPClient()))
    session = await agent.new_session(str(tmp_path))
    active = asyncio.create_task(agent.prompt(session.session_id, [TextContentBlock(text="first")]))
    await entered.wait()
    queued = asyncio.create_task(
        agent.prompt(session.session_id, [TextContentBlock(text="second")])
    )
    await asyncio.sleep(0)
    closing = asyncio.create_task(agent.close_session(session.session_id))
    with pytest.raises(RequestError):
        await queued
    await closing
    assert (await active).stop_reason == "cancelled"


@pytest.mark.parametrize(
    "summary",
    [
        None,
        "invalid",
        {"summary_message": "text"},
        {"summary_message": HumanMessage(content="")},
    ],
)
async def test_malformed_compaction_events_do_not_emit_updates(
    tmp_path: Path, summary: Any
) -> None:
    from typing import cast

    from .support import RecordingACPClient

    @dataclass
    class State:
        messages: list[dict[str, object]]
        _summarization_event: Any = None

    def node(state: State) -> dict[str, Any]:
        del state
        return {"_summarization_event": summary}

    builder = StateGraph(State)
    builder.add_node("summary", node)
    builder.add_edge(START, "summary")
    agent = create_acp_agent(graph=builder.compile())
    client = RecordingACPClient()
    agent.on_connect(cast("Client", client))
    session = await agent.new_session(cwd=str(tmp_path))
    await agent.prompt(session.session_id, [TextContentBlock(text="summarize")])
    assert not any(update.session_update == "compaction_update" for _, update in client.updates)


async def test_prompt_cannot_close_itself(tmp_path: Path) -> None:
    from typing import cast

    from .support import RecordingACPClient

    closing = False
    graph = create_agent(model=GenericFakeChatModel(messages=iter([])), tools=[])

    async def factory(session: AcpSessionContext) -> CompiledAgentGraph:
        if closing:
            await agent.close_session(session.session_id)
        return graph

    agent = create_acp_agent(graph_factory=factory)
    agent.on_connect(cast("Client", RecordingACPClient()))
    session = await agent.new_session(cwd=str(tmp_path))
    closing = True
    with pytest.raises(RuntimeError, match="own session"):
        await agent.prompt(session.session_id, [TextContentBlock(text="close")])


@pytest.mark.parametrize(
    "method", ["new_session", "load_session", "resume_session", "fork_session"]
)
async def test_initial_options_are_rejected_without_mutating_sessions(
    tmp_path: Path, method: str
) -> None:
    agent = create_acp_agent(
        graph=create_agent(model=GenericFakeChatModel(messages=iter([])), tools=[])
    )
    session = await agent.new_session(cwd=str(tmp_path))
    kwargs: dict[str, Any] = {"cwd": str(tmp_path), "config_options": [object()]}
    if method != "new_session":
        kwargs["session_id"] = session.session_id
    with pytest.raises(RequestError):
        await getattr(agent, method)(**kwargs)
    assert [item.session_id for item in (await agent.list_sessions()).sessions] == [
        session.session_id
    ]


async def test_archive_filters_and_fork_cursor_are_rejected(tmp_path: Path) -> None:
    agent = create_acp_agent(
        graph=create_agent(model=GenericFakeChatModel(messages=iter([])), tools=[])
    )
    session = await agent.new_session(cwd=str(tmp_path))
    with pytest.raises(RequestError):
        await agent.list_sessions(archived="include")
    with pytest.raises(RequestError):
        await agent.fork_session(session.session_id, str(tmp_path), cursor_id="cursor")


@pytest.mark.parametrize("method", ["load_session", "resume_session", "fork_session"])
async def test_attachment_can_replace_system_instructions(tmp_path: Path, method: str) -> None:
    sessions: list[AcpSessionContext] = []

    def factory(session: AcpSessionContext) -> CompiledAgentGraph:
        sessions.append(session)
        return create_agent(model=GenericFakeChatModel(messages=iter([])), tools=[])

    store = MemorySessionStore()
    agent = create_acp_agent(
        graph_factory=factory, config=AdapterConfig(allow_system_prompt=True, session_store=store)
    )
    original = await agent.new_session(cwd=str(tmp_path))
    response = await getattr(agent, method)(
        session_id=original.session_id,
        cwd=str(tmp_path),
        system_prompt=SystemPrompt(mode="override", content=[TextContentBlock(text="replacement")]),
    )
    session_id = response.session_id if method == "fork_session" else original.session_id
    saved = store.get(session_id)
    assert saved is not None
    assert saved.render_system_prompt("default") == "replacement"


@pytest.mark.parametrize(
    "prompt",
    [
        None,
        SystemPrompt(mode="invalid", content=[]),
        SystemPrompt(
            mode="append", content=[ImageContentBlock(data="YQ==", mime_type="image/png")]
        ),
    ],
)
def test_system_prompt_renderer_validates_restored_state(
    tmp_path: Path, prompt: SystemPrompt | None
) -> None:
    session = AcpSessionContext(
        session_id="s",
        cwd=tmp_path,
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
        system_prompt=prompt,
    )
    if prompt is None:
        assert session.render_system_prompt("default") == "default"
        assert session.render_system_prompt() == ""
    else:
        with pytest.raises(RequestError):
            session.render_system_prompt("default")


def test_markdown_plan_path_requires_an_absolute_path() -> None:
    with pytest.raises(ValueError, match="absolute"):
        AdapterConfig(plan_markdown_path="relative.md")


def test_deepagents_tool_fallbacks_and_classification() -> None:
    classifier = DefaultToolClassifier()
    assert classifier.classify("delete") == "delete"
    assert classifier.classify("compact_conversation") == "think"
    projection = DeepAgentsProjectionMap()
    assert projection.project_start("delete", raw_input={}) is None
    task = projection.project_start("task", raw_input={})
    assert task is not None and task.title == "Delegate task" and task.content is None
    read = projection.project_start("read_file", raw_input={"file_path": "/a", "offset": -1})
    assert read is not None


@pytest.mark.parametrize(
    "blocks",
    [
        ["ignored", {"type": "image", "base64": "YQ==", "mime_type": "image/png"}],
        [{"type": "audio", "base64": "YQ==", "mime_type": "audio/wav"}],
        [{"type": "image_url", "image_url": "https://example.com/a.png"}],
        [{"type": "image_url", "image_url": "data:image/png,YQ=="}],
        [{"type": "image_url", "image_url": "data:image/png;base64"}],
        [{"type": "image_url", "image_url": 12}],
        [{"type": "other", "base64": "YQ==", "mime_type": "text/plain"}],
    ],
)
def test_tool_media_projection_handles_audio_and_invalid_media(blocks: list[Any]) -> None:
    projected = DeepAgentsProjectionMap().project_progress(
        "read_file",
        raw_input={"file_path": "/a"},
        raw_output=blocks,
        serialized_output="fallback",
        status="completed",
    )
    assert projected is not None
    if any(isinstance(block, dict) and block.get("type") == "audio" for block in blocks):
        assert (
            projected.content is not None
            and projected.content[0].model_dump()["content"]["type"] == "audio"
        )
