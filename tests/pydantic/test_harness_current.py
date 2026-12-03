from __future__ import annotations as _annotations

from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

from acp.schema import (
    AcceptElicitationResponse,
    AgentPlanContentUpdate,
    ClientCapabilities,
    ElicitationCapabilities,
    ElicitationFormCapabilities,
    PlanCapabilities,
    SessionUpdateSubagentUpdate,
    SubagentCapabilities,
)
from pydantic_acp import (
    AcpSessionContext,
    AdapterConfig,
    AgentBridgeBuilder,
    HarnessAskUserBridge,
    HarnessPlanningBridge,
    HarnessSubAgentsBridge,
    RecordingACPClient,
    create_acp_agent,
)
from pydantic_ai import Agent
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
)
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, FunctionModel
from pydantic_ai.models.test import TestModel
from pydantic_ai_harness.sub_agents import SubAgent


def _tool_result(messages: list[ModelMessage]) -> ToolReturnPart | None:
    last = messages[-1]
    if isinstance(last, ModelRequest):
        return next((part for part in last.parts if isinstance(part, ToolReturnPart)), None)
    return None


def _model(respond: Callable[[list[ModelMessage], AgentInfo], ModelResponse]) -> FunctionModel:
    async def stream(
        messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[str | dict[int, DeltaToolCall]]:
        response = respond(messages, info)
        for index, part in enumerate(response.parts):
            if isinstance(part, TextPart):
                yield part.content
            elif isinstance(part, ToolCallPart):
                yield {index: DeltaToolCall(name=part.tool_name, json_args=part.args_as_json_str())}

    return FunctionModel(respond, stream_function=stream)


async def test_harness_planning_events_reach_acp_and_survive_close_resume(tmp_path: Path) -> None:
    bridge = HarnessPlanningBridge[None]()

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        del info
        returned = _tool_result(messages)
        if returned is not None:
            return ModelResponse(parts=[TextPart(str(returned.content))])
        return ModelResponse(
            parts=[
                ToolCallPart(
                    "write_plan",
                    {
                        "items": [
                            {
                                "id": "inspect",
                                "content": "Inspect workspace",
                                "status": "in_progress",
                            }
                        ],
                    },
                )
            ]
        )

    def factory(session: AcpSessionContext) -> Agent[None, str]:
        contributions = AgentBridgeBuilder[None](
            session=session, capability_bridges=[bridge]
        ).build()
        return Agent(_model(respond), deps_type=type(None), capabilities=contributions.capabilities)

    adapter = create_acp_agent(
        agent_factory=factory, config=AdapterConfig(capability_bridges=[bridge])
    )
    client = RecordingACPClient()
    adapter.on_connect(client)
    await adapter.initialize(1, ClientCapabilities(plan=PlanCapabilities()))
    session = await adapter.new_session(str(tmp_path))
    await adapter.prompt(session.session_id, [])
    plans = [
        record.update
        for record in client.updates
        if isinstance(record.update, AgentPlanContentUpdate)
    ]
    assert plans and plans[-1].plan.type == "items"
    assert plans[-1].plan.entries[0].content == "Inspect workspace"
    await adapter.close_session(session.session_id)
    assert not bridge._stores
    await adapter.resume_session(session.session_id, str(tmp_path))
    await adapter.prompt(session.session_id, [])
    await adapter.delete_session(session.session_id)


async def test_harness_ask_user_answers_real_tool_calls_with_multiselect(tmp_path: Path) -> None:
    bridge = HarnessAskUserBridge[None]()

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        returned = _tool_result(messages)
        if returned is not None:
            return ModelResponse(parts=[TextPart(str(returned.content))])
        assert "ask_user_question" in {tool.name for tool in info.function_tools}
        return ModelResponse(
            parts=[
                ToolCallPart(
                    "ask_user_question",
                    {
                        "questions": [
                            {
                                "header": "Choice",
                                "question": "Which options?",
                                "multi_select": True,
                                "options": [{"label": "A"}, {"label": "B"}],
                            }
                        ]
                    },
                )
            ]
        )

    class Client(RecordingACPClient):
        async def create_elicitation(
            self, message: str, mode: Any, **kwargs: Any
        ) -> AcceptElicitationResponse:
            del message, kwargs
            assert mode.requested_schema.properties["Choice"].type == "array"
            return AcceptElicitationResponse(action="accept", content={"Choice": ["A", "B"]})

    def factory(session: AcpSessionContext) -> Agent[None, str]:
        contributions = AgentBridgeBuilder[None](
            session=session, capability_bridges=[bridge]
        ).build()
        return Agent(_model(respond), deps_type=type(None), capabilities=contributions.capabilities)

    adapter = create_acp_agent(agent_factory=factory)
    client = Client()
    adapter.on_connect(client)
    await adapter.initialize(
        1,
        ClientCapabilities(elicitation=ElicitationCapabilities(form=ElicitationFormCapabilities())),
    )
    session = await adapter.new_session(str(tmp_path))
    result = await adapter.prompt(session.session_id, [])
    assert result.stop_reason == "end_turn"
    assert any("A" in str(record.update) and "B" in str(record.update) for record in client.updates)


async def test_harness_delegation_uses_real_child_task_lifecycle(tmp_path: Path) -> None:
    child = Agent(TestModel(custom_output_text="child done"), deps_type=type(None))
    bridge = HarnessSubAgentsBridge[None](
        agents=[SubAgent(child, name="worker", description="Inspect files")]
    )

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        del info
        returned = _tool_result(messages)
        if returned is not None:
            return ModelResponse(parts=[TextPart(str(returned.content))])
        return ModelResponse(
            parts=[
                ToolCallPart("delegate_task", {"agent_name": "worker", "task": "Inspect workspace"})
            ]
        )

    def factory(session: AcpSessionContext) -> Agent[None, str]:
        contributions = AgentBridgeBuilder[None](
            session=session, capability_bridges=[bridge]
        ).build()
        return Agent(_model(respond), deps_type=type(None), capabilities=contributions.capabilities)

    adapter = create_acp_agent(
        agent_factory=factory, config=AdapterConfig(capability_bridges=[bridge])
    )
    client = RecordingACPClient()
    adapter.on_connect(client)
    await adapter.initialize(1, ClientCapabilities(subagents=SubagentCapabilities()))
    session = await adapter.new_session(str(tmp_path))
    result = await adapter.prompt(session.session_id, [])
    assert result.stop_reason == "end_turn"
    children = [
        record.update
        for record in client.updates
        if isinstance(record.update, SessionUpdateSubagentUpdate)
    ]
    assert children
    assert children[-1].title == "worker"
    assert children[-1].capabilities is None
