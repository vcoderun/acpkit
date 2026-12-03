from __future__ import annotations as _annotations

import asyncio
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest
from acp import PROTOCOL_VERSION
from acp.exceptions import RequestError
from acp.interfaces import Client as AcpClient
from acp.schema import (
    AgentMessageChunk,
    AgentPlanContentUpdate,
    AgentThoughtChunk,
    ClientCapabilities,
    ClientSessionCapabilities,
    CompactionCapabilities,
    ImageContentBlock,
    NoticeCapabilities,
    PlanCapabilities,
    PlanEntry,
    PlanUpdateMarkdown,
    SessionMode,
    SessionUpdateCompactionSummaryChunk,
    SessionUpdateCompactionUpdate,
    SessionUpdateNotice,
    SessionUpdateSubagentUpdate,
    SubagentCapabilities,
    SystemPrompt,
    TextContentBlock,
    ToolCallContentSession,
    ToolCallProgress,
    ToolCallStart,
)
from deepagents import create_deep_agent
from langchain.agents import create_agent
from langchain_acp import (
    AcpSessionContext,
    AdapterConfig,
    CompiledAgentGraph,
    DeepAgentsProjectionMap,
    FileSessionStore,
    MemorySessionStore,
    StructuredEventProjectionMap,
    TaskPlan,
    create_acp_agent,
)
from langchain_core.callbacks import CallbackManagerForLLMRun
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage, HumanMessage
from langchain_core.outputs import ChatGenerationChunk, ChatResult
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import START, StateGraph
from pydantic import BaseModel

from .support import GenericFakeChatModel, RecordingACPClient


@pytest.mark.parametrize("requested", [0, 1, 2, 65535])
async def test_initialize_selects_the_supported_protocol(requested: int) -> None:
    graph = create_agent(model=GenericFakeChatModel(messages=iter([])), tools=[])
    agent = create_acp_agent(graph=graph)

    response = await agent.initialize(protocol_version=requested)

    assert response.protocol_version == PROTOCOL_VERSION
    assert response.agent_capabilities is not None
    assert response.agent_capabilities.session_capabilities is not None
    assert response.agent_capabilities.session_capabilities.delete is not None


async def test_close_cancels_active_graph_and_releases_source_resources(tmp_path: Path) -> None:
    started = asyncio.Event()
    cleaned = asyncio.Event()

    class WaitingState(BaseModel):
        messages: list[dict[str, object]]

    async def wait_for_cancel(state: WaitingState) -> dict[str, Any]:
        del state
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaned.set()
        return {"messages": [AIMessage(content="unexpected")]}

    builder = StateGraph(WaitingState)
    builder.add_node("wait", wait_for_cancel)
    builder.add_edge(START, "wait")
    graph = builder.compile()

    class Source:
        closed: list[str]

        def __init__(self) -> None:
            self.closed = []

        async def get_graph(self, session: AcpSessionContext) -> CompiledAgentGraph:
            del session
            return graph

        async def close_session(self, session: AcpSessionContext) -> None:
            assert cleaned.is_set()
            self.closed.append(session.session_id)

    source = Source()
    agent = create_acp_agent(graph_source=source)
    client = RecordingACPClient()
    agent.on_connect(cast("AcpClient", client))
    session = await agent.new_session(cwd=str(tmp_path))
    task = asyncio.create_task(
        agent.prompt(session_id=session.session_id, prompt=[TextContentBlock(text="wait")])
    )
    await asyncio.wait_for(started.wait(), timeout=5)

    await asyncio.wait_for(agent.close_session(session.session_id), timeout=5)
    response = await task

    assert response.stop_reason == "cancelled"
    assert cleaned.is_set()
    assert source.closed == [session.session_id]
    assert [item.session_id for item in (await agent.list_sessions()).sessions] == [
        session.session_id
    ]
    assert await agent.load_session(cwd=str(tmp_path), session_id=session.session_id) is not None
    await agent.delete_session(session.session_id)
    assert (await agent.list_sessions()).sessions == []


async def test_delete_session_is_idempotent(tmp_path: Path) -> None:
    graph = create_agent(model=GenericFakeChatModel(messages=iter([])), tools=[])
    agent = create_acp_agent(graph=graph)
    session = await agent.new_session(cwd=str(tmp_path))

    await agent.delete_session(session.session_id)
    await agent.delete_session(session.session_id)
    await agent.delete_session("never-created")

    assert (await agent.list_sessions()).sessions == []


@pytest.mark.parametrize(
    "mode, expected", [("append", "Default\n\nClient"), ("override", "Client")]
)
async def test_factory_system_prompt_reaches_the_model_and_survives_reload(
    tmp_path: Path,
    mode: str,
    expected: str,
) -> None:
    seen: list[list[BaseMessage]] = []

    class CapturingModel(GenericFakeChatModel):
        def _generate(
            self,
            messages: list[BaseMessage],
            stop: list[str] | None = None,
            run_manager: CallbackManagerForLLMRun | None = None,
            **kwargs: Any,
        ) -> ChatResult:
            seen.append(messages)
            return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)

    model = CapturingModel(messages=iter(["first", "second"]))

    def factory(session: AcpSessionContext) -> CompiledAgentGraph:
        return create_agent(
            model=model, tools=[], system_prompt=session.render_system_prompt("Default")
        )

    store = FileSessionStore(tmp_path / "sessions")
    config = AdapterConfig(session_store=store, allow_system_prompt=True)
    agent = create_acp_agent(graph_factory=factory, config=config)
    agent.on_connect(cast("AcpClient", RecordingACPClient()))
    initialized = await agent.initialize(protocol_version=1)
    assert initialized.agent_capabilities is not None
    assert initialized.agent_capabilities.session_capabilities is not None
    assert initialized.agent_capabilities.session_capabilities.system_prompt is not None
    session = await agent.new_session(
        cwd=str(tmp_path),
        system_prompt=SystemPrompt(mode=mode, content=[TextContentBlock(text="Client")]),
    )
    await agent.prompt(session_id=session.session_id, prompt=[TextContentBlock(text="hello")])
    restored = create_acp_agent(graph_factory=factory, config=config)
    restored.on_connect(cast("AcpClient", RecordingACPClient()))
    await restored.load_session(cwd=str(tmp_path), session_id=session.session_id)
    await restored.prompt(session_id=session.session_id, prompt=[TextContentBlock(text="again")])

    assert [messages[0].content for messages in seen] == [expected, expected]


async def test_system_prompt_is_rejected_without_a_factory_contract(tmp_path: Path) -> None:
    graph = create_agent(model=GenericFakeChatModel(messages=iter([])), tools=[])
    with pytest.raises(ValueError, match="session-aware"):
        create_acp_agent(graph=graph, config=AdapterConfig(allow_system_prompt=True))
    store = MemorySessionStore()
    agent = create_acp_agent(graph=graph, config=AdapterConfig(session_store=store))
    with pytest.raises(RequestError):
        await agent.new_session(
            cwd=str(tmp_path),
            system_prompt=SystemPrompt(mode="append", content=[TextContentBlock(text="Client")]),
        )
    assert store.list_sessions() == []


async def test_notices_are_live_and_compaction_is_replayed(tmp_path: Path) -> None:
    sessions: dict[str, AcpSessionContext] = {}

    def factory(session: AcpSessionContext) -> CompiledAgentGraph:
        sessions[session.session_id] = session
        return create_agent(model=GenericFakeChatModel(messages=iter([])), tools=[])

    store = FileSessionStore(tmp_path / "sessions")
    agent = create_acp_agent(graph_factory=factory, config=AdapterConfig(session_store=store))
    client = RecordingACPClient()
    agent.on_connect(cast("AcpClient", client))
    await agent.initialize(
        protocol_version=1,
        client_capabilities=ClientCapabilities(
            session=ClientSessionCapabilities(
                notices=NoticeCapabilities(), compaction=CompactionCapabilities()
            )
        ),
    )
    created = await agent.new_session(cwd=str(tmp_path))
    session = sessions[created.session_id]

    assert await session.emit_notice("Retrying", severity="warning")
    assert await session.emit_compaction(
        "summary-1", "completed", summary=[TextContentBlock(text="Retained context")]
    )
    assert any(isinstance(update, SessionUpdateNotice) for _, update in client.updates)
    client.updates.clear()
    await agent.load_session(cwd=str(tmp_path), session_id=created.session_id)

    assert not any(isinstance(update, SessionUpdateNotice) for _, update in client.updates)
    compacted = [
        update for _, update in client.updates if isinstance(update, SessionUpdateCompactionUpdate)
    ]
    assert len(compacted) == 1
    assert compacted[0].summary == [TextContentBlock(text="Retained context")]

    client.updates.clear()
    await agent.initialize(protocol_version=1, client_capabilities=ClientCapabilities())
    await agent.load_session(cwd=str(tmp_path), session_id=created.session_id)
    assert not any(
        isinstance(update, SessionUpdateCompactionUpdate) for _, update in client.updates
    )


async def test_live_updates_are_not_sent_without_client_capabilities(tmp_path: Path) -> None:
    created = datetime.now(UTC)
    session = AcpSessionContext(
        session_id="unsupported", cwd=tmp_path, created_at=created, updated_at=created
    )
    client = RecordingACPClient()
    session.client = cast("AcpClient", client)
    assert not await session.emit_notice("hidden")
    assert not await session.emit_compaction("hidden", "completed")
    assert client.updates == []


def test_deepagents_current_tool_projections_preserve_names_ranges_and_media(
    tmp_path: Path,
) -> None:
    projection = DeepAgentsProjectionMap()
    deleted = projection.project_start("delete", raw_input={"file_path": "/notes.txt"})
    delegated = projection.project_start(
        "task", raw_input={"description": "Find evidence", "subagent_type": "researcher"}
    )
    read = projection.project_start(
        "read_file", raw_input={"file_path": "/notes.txt", "offset": 25}
    )
    compacted = projection.project_start("compact_conversation")
    media = projection.project_progress(
        "read_file",
        raw_input={"file_path": "/image.png"},
        raw_output=[
            {"type": "text", "text": "Screenshot"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,aGVsbG8="}},
        ],
        serialized_output="",
        status="completed",
        cwd=tmp_path,
    )

    assert deleted is not None and deleted.title == "Delete `/notes.txt`"
    assert delegated is not None and delegated.title == "Delegate to researcher"
    assert read is not None and read.locations is not None and read.locations[0].line == 26
    assert compacted is not None and compacted.title == "Compact conversation"
    assert media is not None and media.content is not None
    assert media.content[1].model_dump(by_alias=True)["content"]["mimeType"] == "image/png"


@pytest.mark.parametrize("with_entries", [False, True])
async def test_markdown_plan_uses_identified_plan_content(
    tmp_path: Path, with_entries: bool
) -> None:
    class PlanState(BaseModel):
        messages: list[dict[str, object]]
        structured_response: TaskPlan | None = None

    def plan(state: PlanState) -> dict[str, TaskPlan]:
        del state
        return {
            "structured_response": TaskPlan(
                plan_md="## Investigate\n- [ ] Inspect",
                plan_entries=[PlanEntry(content="Inspect", priority="high", status="pending")]
                if with_entries
                else [],
            )
        }

    builder = StateGraph(PlanState)
    builder.add_node("plan", plan)
    builder.add_edge(START, "plan")
    agent = create_acp_agent(
        graph=builder.compile(),
        config=AdapterConfig(
            available_modes=[SessionMode(id="plan", name="Plan")],
            default_mode_id="plan",
            plan_mode_id="plan",
            plan_update_mode="markdown",
            plan_markdown_path=str(tmp_path / "PLAN.md"),
        ),
    )
    client = RecordingACPClient()
    agent.on_connect(cast("AcpClient", client))
    await agent.initialize(
        protocol_version=1, client_capabilities=ClientCapabilities(plan=PlanCapabilities())
    )
    session = await agent.new_session(cwd=str(tmp_path))
    await agent.prompt(session_id=session.session_id, prompt=[TextContentBlock(text="plan")])

    update = next(
        update for _, update in client.updates if isinstance(update, AgentPlanContentUpdate)
    )
    assert isinstance(update.plan, PlanUpdateMarkdown)
    assert update.plan.content == "## Investigate\n- [ ] Inspect"
    assert update.plan.path == str(tmp_path / "PLAN.md")


async def test_deepagents_child_session_uses_actual_checkpoint_history(tmp_path: Path) -> None:
    parent_model = GenericFakeChatModel(
        messages=iter(
            [
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "task",
                            "args": {"description": "Find evidence", "subagent_type": "researcher"},
                            "id": "delegate-1",
                            "type": "tool_call",
                        }
                    ],
                ),
                AIMessage(content="Research complete"),
            ]
        )
    )

    def inspect_evidence() -> str:
        """Read the evidence."""
        return "evidence"

    child_model = GenericFakeChatModel(
        messages=iter(
            [
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "inspect_evidence",
                            "args": {},
                            "id": "inspect-1",
                            "type": "tool_call",
                        }
                    ],
                ),
                AIMessage(content="Verified evidence"),
            ]
        )
    )
    graph = create_deep_agent(
        model=parent_model,
        subagents=[
            {
                "name": "researcher",
                "description": "Research evidence",
                "model": child_model,
                "tools": [inspect_evidence],
            }
        ],
        checkpointer=MemorySaver(),
    )
    agent = create_acp_agent(
        graph=graph, config=AdapterConfig(projection_maps=[DeepAgentsProjectionMap()])
    )
    client = RecordingACPClient()
    agent.on_connect(cast("AcpClient", client))
    await agent.initialize(
        protocol_version=1, client_capabilities=ClientCapabilities(subagents=SubagentCapabilities())
    )
    parent = await agent.new_session(cwd=str(tmp_path))

    response = await agent.prompt(
        session_id=parent.session_id, prompt=[TextContentBlock(text="Delegate research")]
    )

    assert response.stop_reason == "end_turn"
    child = next(
        update for _, update in client.updates if isinstance(update, SessionUpdateSubagentUpdate)
    )
    assert child.title == "researcher"
    assert [session.session_id for session in (await agent.list_sessions()).sessions] == [
        parent.session_id
    ]
    progress = next(
        update
        for _, update in client.updates
        if isinstance(update, ToolCallProgress)
        and any(isinstance(content, ToolCallContentSession) for content in update.content or [])
    )
    assert progress.tool_call_id == "delegate-1"
    client.updates.clear()
    with pytest.raises(RequestError):
        await agent.load_session(cwd=str(tmp_path), session_id=child.session_id)
    with pytest.raises(RequestError):
        await agent.resume_session(cwd=str(tmp_path), session_id=child.session_id)
    await agent.load_session(cwd=str(tmp_path), session_id=parent.session_id)
    assert any(
        session_id == parent.session_id
        and isinstance(update, SessionUpdateSubagentUpdate)
        and update.session_id == child.session_id
        for session_id, update in client.updates
    )
    assert any(
        session_id == child.session_id
        and isinstance(update, ToolCallStart)
        and update.name == "inspect_evidence"
        for session_id, update in client.updates
    )
    assert any(
        session_id == child.session_id
        and isinstance(update, ToolCallProgress)
        and update.tool_call_id == "inspect-1"
        and update.status == "completed"
        for session_id, update in client.updates
    )
    assert any(
        isinstance(update, AgentMessageChunk)
        and update.content.text == "Verified evidence"
        and session_id == child.session_id
        for session_id, update in client.updates
    )
    with pytest.raises(RequestError):
        await agent.prompt(session_id=child.session_id, prompt=[TextContentBlock(text="mutate")])
    with pytest.raises(RequestError):
        await agent.close_session(child.session_id)
    with pytest.raises(RequestError):
        await agent.delete_session(child.session_id)
    with pytest.raises(RequestError):
        await agent.cancel(child.session_id)

    client.updates.clear()
    await agent.initialize(protocol_version=1, client_capabilities=ClientCapabilities())
    await agent.load_session(cwd=str(tmp_path), session_id=parent.session_id)
    assert not any(isinstance(update, SessionUpdateSubagentUpdate) for _, update in client.updates)
    assert not any(
        isinstance(content, ToolCallContentSession)
        for _, update in client.updates
        if isinstance(update, ToolCallStart | ToolCallProgress)
        for content in update.content or []
    )
    assert not any(session_id == child.session_id for session_id, _ in client.updates)
    await agent.delete_session(parent.session_id)
    assert (await agent.list_sessions()).sessions == []


async def test_factory_rebuild_and_fork_preserve_actual_model_history(tmp_path: Path) -> None:
    seen: list[list[BaseMessage]] = []

    class CapturingModel(GenericFakeChatModel):
        def _generate(
            self,
            messages: list[BaseMessage],
            stop: list[str] | None = None,
            run_manager: CallbackManagerForLLMRun | None = None,
            **kwargs: Any,
        ) -> ChatResult:
            seen.append(messages)
            return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)

    model = CapturingModel(
        messages=iter(["first reply", "second reply", "fork reply", "loaded reply"])
    )

    def factory(session: AcpSessionContext) -> CompiledAgentGraph:
        del session
        return create_agent(model=model, tools=[])

    agent = create_acp_agent(graph_factory=factory)
    agent.on_connect(cast("AcpClient", RecordingACPClient()))
    created = await agent.new_session(cwd=str(tmp_path))
    await agent.prompt(
        session_id=created.session_id, prompt=[TextContentBlock(text="first request")]
    )
    await agent.prompt(
        session_id=created.session_id, prompt=[TextContentBlock(text="second request")]
    )
    forked = await agent.fork_session(session_id=created.session_id, cwd=str(tmp_path))
    await agent.prompt(session_id=forked.session_id, prompt=[TextContentBlock(text="fork request")])
    await agent.close_session(created.session_id)
    await agent.load_session(cwd=str(tmp_path), session_id=created.session_id)
    await agent.prompt(session_id=created.session_id, prompt=[TextContentBlock(text="after close")])

    assert [message.content for message in seen[1] if isinstance(message, AIMessage)] == [
        "first reply"
    ]
    assert [message.content for message in seen[2] if isinstance(message, AIMessage)] == [
        "first reply",
        "second reply",
    ]
    assert [message.content for message in seen[3] if isinstance(message, AIMessage)] == [
        "first reply",
        "second reply",
    ]


@pytest.mark.parametrize("supported", [False, True])
async def test_native_deepagents_summary_events_are_capability_gated_and_deduplicated(
    tmp_path: Path,
    supported: bool,
) -> None:
    @dataclass
    class SummaryState:
        messages: list[dict[str, object]]
        _summarization_event: dict[str, object] | None = None

    def summarize(state: SummaryState) -> dict[str, object]:
        del state
        return {
            "_summarization_event": {
                "summary_message": HumanMessage(content="Retained facts", id="summary-1"),
                "cutoff_index": 1,
                "file_path": None,
            }
        }

    builder = StateGraph(SummaryState)
    builder.add_node("summary", summarize)
    builder.add_edge(START, "summary")
    agent = create_acp_agent(graph=builder.compile())
    client = RecordingACPClient()
    agent.on_connect(cast("AcpClient", client))
    await agent.initialize(
        protocol_version=1,
        client_capabilities=ClientCapabilities(
            session=ClientSessionCapabilities(
                compaction=CompactionCapabilities() if supported else None
            )
        ),
    )
    session = await agent.new_session(cwd=str(tmp_path))
    for _ in range(2):
        await agent.prompt(
            session_id=session.session_id, prompt=[TextContentBlock(text="continue")]
        )

    updates = [
        update for _, update in client.updates if isinstance(update, SessionUpdateCompactionUpdate)
    ]
    assert len(updates) == (1 if supported else 0)
    if updates:
        assert updates[0].summary == [TextContentBlock(text="Retained facts")]


async def test_standard_reasoning_blocks_are_thought_updates_and_replayed(tmp_path: Path) -> None:
    class ReasoningModel(GenericFakeChatModel):
        def _stream(
            self,
            messages: list[BaseMessage],
            stop: list[str] | None = None,
            run_manager: CallbackManagerForLLMRun | None = None,
            **kwargs: Any,
        ) -> Iterator[ChatGenerationChunk]:
            del messages, stop, run_manager, kwargs
            yield ChatGenerationChunk(
                message=AIMessageChunk(
                    content=[{"type": "reasoning", "reasoning": "Compare the evidence"}]
                )
            )
            yield ChatGenerationChunk(
                message=AIMessageChunk(content=[{"type": "reasoning", "reasoning": ""}])
            )
            yield ChatGenerationChunk(
                message=AIMessageChunk(content="Answer", chunk_position="last")
            )

    graph = create_agent(model=ReasoningModel(messages=iter([])), tools=[])
    agent = create_acp_agent(graph=graph)
    client = RecordingACPClient()
    agent.on_connect(cast("AcpClient", client))
    session = await agent.new_session(cwd=str(tmp_path))
    await agent.prompt(session_id=session.session_id, prompt=[TextContentBlock(text="reason")])
    thoughts = [update for _, update in client.updates if isinstance(update, AgentThoughtChunk)]
    assert [thought.content.text for thought in thoughts] == ["Compare the evidence"]
    client.updates.clear()
    await agent.load_session(cwd=str(tmp_path), session_id=session.session_id)
    assert any(
        isinstance(update, AgentThoughtChunk) and update.content.text == "Compare the evidence"
        for _, update in client.updates
    )


@pytest.mark.parametrize(
    "method_name, arguments",
    [
        ("archive_session", ("id",)),
        ("unarchive_session", ("id",)),
        ("session_status", ("id",)),
        ("session_options", ("/workspace",)),
        ("set_session_title", ("id", "Title")),
        ("auth_status", ()),
        ("list_providers", ()),
        ("set_provider", ("provider", "openai", "https://example.com")),
        ("disable_provider", ("provider",)),
        ("logout", ()),
        ("notify_mcp", ("server", "request", "method")),
    ],
)
async def test_unadvertised_sdk_routes_fail_explicitly(
    method_name: str, arguments: tuple[str, ...]
) -> None:
    agent = create_acp_agent(
        graph=create_agent(model=GenericFakeChatModel(messages=iter([])), tools=[])
    )
    with pytest.raises(RequestError) as error:
        await getattr(agent, method_name)(*arguments)
    assert error.value.code == -32601


@pytest.mark.parametrize("supported", [False, True])
async def test_structured_notice_and_compaction_events_honor_capabilities(
    tmp_path: Path, supported: bool
) -> None:
    @dataclass
    class EventState:
        messages: list[dict[str, object]]
        events: list[dict[str, object]] | None = None

    def emit_events(state: EventState) -> dict[str, object]:
        del state
        return {
            "events": [
                {"sessionUpdate": "notice", "title": "Indexing", "severity": "info"},
                {
                    "sessionUpdate": "compaction_update",
                    "compactionId": "compact-1",
                    "status": "in_progress",
                },
                {
                    "sessionUpdate": "compaction_summary_chunk",
                    "compactionId": "compact-1",
                    "content": {"type": "text", "text": "Retained evidence"},
                },
            ]
        }

    builder = StateGraph(EventState)
    builder.add_node("events", emit_events)
    builder.add_edge(START, "events")
    agent = create_acp_agent(
        graph=builder.compile(),
        config=AdapterConfig(event_projection_maps=[StructuredEventProjectionMap()]),
    )
    client = RecordingACPClient()
    agent.on_connect(cast("AcpClient", client))
    await agent.initialize(
        protocol_version=1,
        client_capabilities=ClientCapabilities(
            session=ClientSessionCapabilities(
                notices=NoticeCapabilities() if supported else None,
                compaction=CompactionCapabilities() if supported else None,
            )
        ),
    )
    session = await agent.new_session(cwd=str(tmp_path))
    await agent.prompt(session_id=session.session_id, prompt=[TextContentBlock(text="run")])
    assert sum(isinstance(update, SessionUpdateNotice) for _, update in client.updates) == int(
        supported
    )
    assert sum(
        isinstance(update, SessionUpdateCompactionSummaryChunk) for _, update in client.updates
    ) == int(supported)
    client.updates.clear()
    await agent.load_session(cwd=str(tmp_path), session_id=session.session_id)
    assert not any(isinstance(update, SessionUpdateNotice) for _, update in client.updates)
    assert sum(
        isinstance(update, SessionUpdateCompactionSummaryChunk) for _, update in client.updates
    ) == int(supported)


@pytest.mark.parametrize(
    "prompt",
    [
        SystemPrompt(mode="unknown", content=[TextContentBlock(text="instructions")]),
        SystemPrompt(mode="append", content=[]),
        SystemPrompt(
            mode="append", content=[ImageContentBlock(data="aGVsbG8=", mime_type="image/png")]
        ),
    ],
)
async def test_invalid_system_prompt_does_not_create_session(
    tmp_path: Path, prompt: SystemPrompt
) -> None:
    store = MemorySessionStore()

    def factory(session: AcpSessionContext) -> CompiledAgentGraph:
        return create_agent(
            model=GenericFakeChatModel(messages=iter([])),
            tools=[],
            system_prompt=session.render_system_prompt("default"),
        )

    agent = create_acp_agent(
        graph_factory=factory, config=AdapterConfig(allow_system_prompt=True, session_store=store)
    )
    with pytest.raises(RequestError):
        await agent.new_session(cwd=str(tmp_path), system_prompt=prompt)
    assert store.list_sessions() == []


async def test_fork_of_interrupted_graph_rejects_and_removes_partial_session(
    tmp_path: Path,
) -> None:
    @dataclass
    class PendingState:
        messages: list[dict[str, object]]

    def work(state: PendingState) -> dict[str, object]:
        del state
        return {"messages": []}

    builder = StateGraph(PendingState)
    builder.add_node("work", work)
    builder.add_edge(START, "work")
    graph = builder.compile(checkpointer=MemorySaver(), interrupt_before=["work"])
    agent = create_acp_agent(graph=graph)
    session = await agent.new_session(cwd=str(tmp_path))
    await graph.ainvoke(
        PendingState(messages=[]), config={"configurable": {"thread_id": session.session_id}}
    )

    with pytest.raises(RequestError):
        await agent.fork_session(session_id=session.session_id, cwd=str(tmp_path))
    assert [item.session_id for item in (await agent.list_sessions()).sessions] == [
        session.session_id
    ]
