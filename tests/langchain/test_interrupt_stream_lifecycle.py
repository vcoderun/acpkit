from __future__ import annotations as _annotations

import asyncio
from collections.abc import AsyncGenerator
from contextlib import aclosing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any, cast

import pytest
from acp.exceptions import RequestError
from acp.interfaces import Client as AcpClient
from acp.schema import (
    AgentMessageChunk,
    PermissionOption,
    RequestPermissionResponse,
    TextContentBlock,
    ToolCallUpdate,
)
from langchain.agents import create_agent
from langchain.agents.middleware import HumanInTheLoopMiddleware
from langchain_acp import CompiledAgentGraph, create_acp_agent
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from langgraph.checkpoint.memory import MemorySaver
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph import START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.types import interrupt

from .support import GenericFakeChatModel, RecordingACPClient, agent_message_texts


async def test_malformed_interrupt_closes_stream_without_requesting_permission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    graph = create_agent(
        model=GenericFakeChatModel(messages=iter([])), tools=[], checkpointer=MemorySaver()
    )
    closed = asyncio.Event()

    async def stream(*args: Any, **kwargs: Any) -> AsyncGenerator[Any]:
        del args, kwargs
        try:
            yield (), "updates", {"__interrupt__": None}
        finally:
            closed.set()

    monkeypatch.setattr(graph, "astream", stream)
    adapter = create_acp_agent(graph=graph)
    client = RecordingACPClient()
    adapter.on_connect(cast("AcpClient", client))
    session = await adapter.new_session(str(tmp_path))
    with pytest.raises(RequestError) as caught:
        await adapter.prompt(session.session_id, [TextContentBlock(text="Continue")])
    assert caught.value.data == {"interrupts": None}
    assert closed.is_set()
    assert client.permission_requests == []


@dataclass
class _CheckpointState:
    messages: Annotated[list[BaseMessage], add_messages] = field(default_factory=list)
    left_done: bool = False
    right_done: bool = False


@pytest.mark.parametrize("decision", ["allow_once", "reject_once"])
@pytest.mark.parametrize("same_turn", [False, True])
async def test_sqlite_interrupt_finishes_before_approval_resume(
    tmp_path: Path, decision: str, same_turn: bool
) -> None:
    executed: list[str] = []

    def record_value(value: str) -> str:
        """Record an approved value."""
        executed.append(value)
        return f"recorded:{value}"

    model = GenericFakeChatModel(
        messages=iter(
            [
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "record_value",
                            "args": {"value": "first"},
                            "id": "call-first",
                            "type": "tool_call",
                        }
                    ],
                ),
                *([] if same_turn else [AIMessage(content="First turn completed.")]),
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "record_value",
                            "args": {"value": "second"},
                            "id": "call-second",
                            "type": "tool_call",
                        }
                    ],
                ),
                AIMessage(content="Second turn completed."),
            ]
        )
    )
    async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "checkpoints.sqlite")) as saver:
        graph = create_agent(
            model=model,
            tools=[record_value],
            middleware=[HumanInTheLoopMiddleware(interrupt_on={"record_value": True})],
            checkpointer=saver,
        )
        adapter = create_acp_agent(graph=graph)
        client = RecordingACPClient()
        client.queue_permission_selected(decision)
        client.queue_permission_selected("allow_once")
        adapter.on_connect(cast("AcpClient", client))
        session = await adapter.new_session(cwd=str(tmp_path))

        first = await adapter.prompt(session.session_id, [TextContentBlock(text="Record first")])

        assert first.stop_reason == "end_turn"
        if not same_turn:
            assert executed == (["first"] if decision == "allow_once" else [])
            assert agent_message_texts(client) == ["First turn completed."]
        snapshot = await graph.aget_state({"configurable": {"thread_id": session.session_id}})
        assert snapshot.next == ()
        assert any(
            isinstance(message, ToolMessage) and message.tool_call_id == "call-first"
            for message in snapshot.values["messages"]
        )

        if not same_turn:
            second = await adapter.prompt(
                session.session_id, [TextContentBlock(text="Record second")]
            )
            assert second.stop_reason == "end_turn"
        assert executed == (["first", "second"] if decision == "allow_once" else ["second"])
        assert agent_message_texts(client) == (
            ["Second turn completed."]
            if same_turn
            else ["First turn completed.", "Second turn completed."]
        )
        assert len(client.permission_requests) == 2
        snapshot = await graph.aget_state({"configurable": {"thread_id": session.session_id}})
        assert snapshot.next == ()
        assert len(snapshot.values["messages"]) == (6 if same_turn else 8)


def _approval_graph(executed: list[str]) -> CompiledAgentGraph:
    def record_value(value: str) -> str:
        """Record an approved value."""
        executed.append(value)
        return value

    return create_agent(
        model=GenericFakeChatModel(
            messages=iter(
                [
                    AIMessage(
                        content="",
                        tool_calls=[
                            {
                                "name": "record_value",
                                "args": {"value": "pending"},
                                "id": "pending-call",
                                "type": "tool_call",
                            }
                        ],
                    ),
                    AIMessage(content="Completed."),
                ]
            )
        ),
        tools=[record_value],
        middleware=[HumanInTheLoopMiddleware(interrupt_on={"record_value": True})],
        checkpointer=MemorySaver(),
    )


async def test_nested_interrupt_requests_permission_once(tmp_path: Path) -> None:
    executed: list[str] = []
    builder = StateGraph(_CheckpointState)
    builder.add_node("nested", _approval_graph(executed))
    builder.add_edge(START, "nested")
    graph = builder.compile(checkpointer=MemorySaver())
    adapter = create_acp_agent(graph=graph)
    client = RecordingACPClient()
    client.queue_permission_selected("allow_once")
    adapter.on_connect(cast("AcpClient", client))
    session = await adapter.new_session(str(tmp_path))

    response = await adapter.prompt(session.session_id, [TextContentBlock(text="Record")])

    assert response.stop_reason == "end_turn"
    assert len(client.permission_requests) == 1
    assert executed == ["pending"]
    snapshot = await graph.aget_state({"configurable": {"thread_id": session.session_id}})
    assert snapshot.next == ()


async def test_parallel_interrupt_decisions_are_routed_to_their_own_checkpoint(
    tmp_path: Path,
) -> None:
    executed: list[str] = []

    class BranchPermissionClient(RecordingACPClient):
        async def request_permission(
            self,
            session_id: str,
            tool_call: ToolCallUpdate,
            options: list[PermissionOption],
            **kwargs: Any,
        ) -> RequestPermissionResponse:
            assert tool_call.title in {"left", "right"}
            self.queue_permission_selected(
                "allow_once" if tool_call.title == "left" else "reject_once"
            )
            return await super().request_permission(
                session_id=session_id, tool_call=tool_call, options=options, **kwargs
            )

    def gate(name: str) -> dict[str, bool]:
        result = interrupt(
            {
                "action_requests": [{"name": name, "args": {}}],
                "review_configs": [
                    {"action_name": name, "allowed_decisions": ["approve", "reject"]}
                ],
            }
        )
        assert len(result["decisions"]) == 1
        if result["decisions"][0]["type"] == "approve":
            executed.append(name)
        return {f"{name}_done": True}

    def left(state: _CheckpointState) -> dict[str, bool]:
        del state
        return gate("left")

    def right(state: _CheckpointState) -> dict[str, bool]:
        del state
        return gate("right")

    builder = StateGraph(_CheckpointState)
    builder.add_node("left", left)
    builder.add_node("right", right)
    builder.add_edge(START, "left")
    builder.add_edge(START, "right")
    graph = builder.compile(checkpointer=MemorySaver())
    adapter = create_acp_agent(graph=graph)
    client = BranchPermissionClient()
    adapter.on_connect(cast("AcpClient", client))
    session = await adapter.new_session(str(tmp_path))

    response = await adapter.prompt(session.session_id, [TextContentBlock(text="Run both gates")])

    assert response.stop_reason == "end_turn"
    assert len(client.permission_requests) == 2
    assert executed == ["left"]
    snapshot = await graph.aget_state({"configurable": {"thread_id": session.session_id}})
    assert snapshot.values["left_done"] is True
    assert snapshot.values["right_done"] is True
    assert snapshot.next == ()


@pytest.mark.parametrize("fail_tail", [False, True])
async def test_interrupt_tail_cancellation_and_failure_close_stream_before_returning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail_tail: bool
) -> None:
    executed: list[str] = []
    graph = _approval_graph(executed)
    original_stream = graph.astream
    draining = asyncio.Event()
    closed = asyncio.Event()

    async def stream(*args: Any, **kwargs: Any) -> AsyncGenerator[Any]:
        try:
            original = original_stream(*args, **kwargs)
            assert isinstance(original, AsyncGenerator)
            async with aclosing(original) as source:
                async for chunk in source:
                    yield chunk
                    if (
                        isinstance(chunk, tuple)
                        and len(chunk) == 3
                        and chunk[1] == "updates"
                        and isinstance(chunk[2], dict)
                        and "__interrupt__" in chunk[2]
                    ):
                        draining.set()
                        if fail_tail:
                            raise RuntimeError("checkpoint stream failed")
                        await asyncio.Event().wait()
        finally:
            closed.set()

    monkeypatch.setattr(graph, "astream", stream)
    adapter = create_acp_agent(graph=graph)
    client = RecordingACPClient()
    adapter.on_connect(cast("AcpClient", client))
    session = await adapter.new_session(str(tmp_path))

    async with asyncio.timeout(5):
        task = asyncio.create_task(
            adapter.prompt(session.session_id, [TextContentBlock(text="Record a value")])
        )
        if fail_tail:
            with pytest.raises(RuntimeError, match="checkpoint stream failed"):
                await task
        else:
            await draining.wait()
            await adapter.cancel(session.session_id)
            assert (await task).stop_reason == "cancelled"

    assert closed.is_set()
    assert client.permission_requests == []
    assert executed == []


async def test_client_update_failure_closes_graph_stream(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    graph = create_agent(
        model=GenericFakeChatModel(messages=iter([AIMessage(content="Visible response")])),
        tools=[],
        checkpointer=MemorySaver(),
    )
    original_stream = graph.astream
    closed = asyncio.Event()

    async def stream(*args: Any, **kwargs: Any) -> AsyncGenerator[Any]:
        try:
            original = original_stream(*args, **kwargs)
            assert isinstance(original, AsyncGenerator)
            async with aclosing(original) as source:
                async for chunk in source:
                    yield chunk
        finally:
            closed.set()

    class FailingClient(RecordingACPClient):
        async def session_update(self, session_id: str, update: Any, **kwargs: Any) -> None:
            if isinstance(update, AgentMessageChunk):
                raise RuntimeError("client disconnected")
            await super().session_update(session_id=session_id, update=update, **kwargs)

    monkeypatch.setattr(graph, "astream", stream)
    adapter = create_acp_agent(graph=graph)
    adapter.on_connect(cast("AcpClient", FailingClient()))
    session = await adapter.new_session(str(tmp_path))

    with pytest.raises(RuntimeError, match="client disconnected"):
        await adapter.prompt(session.session_id, [TextContentBlock(text="Respond")])

    assert closed.is_set()
