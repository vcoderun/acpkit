from __future__ import annotations as _annotations

from pathlib import Path

import pytest
from acp.exceptions import RequestError
from acp.schema import (
    AgentPlanContentUpdate,
    AgentPlanUpdate,
    AuthMethodAgent,
    ClientCapabilities,
    ClientSessionCapabilities,
    CompactionCapabilities,
    ContentToolCallContent,
    NoticeCapabilities,
    PlanCapabilities,
    PlanEntry,
    SessionUpdateCompactionUpdate,
    SessionUpdateNotice,
    SessionUpdateSubagentUpdate,
    StateUpdate1,
    SubagentCapabilities,
    SystemPrompt,
    TextContentBlock,
    ToolCallContentSession,
    ToolCallProgress,
    ToolCallStart,
)
from pydantic_acp import (
    AcpSessionContext,
    AdapterConfig,
    FileSessionStore,
    MemorySessionStore,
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
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.models.test import TestModel


@pytest.mark.parametrize("version", [0, 1, 2, 99])
async def test_only_supported_protocol_version_is_negotiated(version: int) -> None:
    adapter = create_acp_agent(Agent(TestModel()))
    response = await adapter.initialize(version)
    assert response.protocol_version == 1
    assert response.agent_capabilities is not None
    assert response.agent_capabilities.session_capabilities is not None
    assert response.agent_capabilities.session_capabilities.delete is not None


@pytest.mark.parametrize(
    "mode, expected", [("append", "defaults\n\nclient"), ("override", "client")]
)
async def test_client_system_prompt_reaches_model_and_survives_reload(
    tmp_path: Path,
    mode: str,
    expected: str,
) -> None:
    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        del messages
        return ModelResponse(parts=[TextPart(info.instructions or "")])

    def factory(session: AcpSessionContext) -> Agent[None, str]:
        return Agent(
            FunctionModel(respond),
            deps_type=type(None),
            instructions=session.render_system_prompt("defaults"),
        )

    store = FileSessionStore(tmp_path / "sessions")
    adapter = create_acp_agent(
        agent_factory=factory,
        config=AdapterConfig(session_store=store, allow_system_prompt=True),
    )
    client = RecordingACPClient()
    adapter.on_connect(client)
    initialized = await adapter.initialize(1)
    assert initialized.agent_capabilities is not None
    assert initialized.agent_capabilities.session_capabilities is not None
    assert initialized.agent_capabilities.session_capabilities.system_prompt is not None
    session = await adapter.new_session(
        cwd=str(tmp_path),
        system_prompt=SystemPrompt(
            mode=mode,
            content=[TextContentBlock(text="client")],
        ),
    )
    await adapter.prompt(session.session_id, [TextContentBlock(text="hi")])
    assert any(
        getattr(update.update, "content", None) == TextContentBlock(text=expected)
        for update in client.updates
    )
    await adapter.close_session(session.session_id)
    saved = FileSessionStore(tmp_path / "sessions").get(session.session_id)
    assert saved is not None
    assert saved.render_system_prompt("defaults") == expected
    await adapter.resume_session(session.session_id, str(tmp_path))
    await adapter.delete_session(session.session_id)
    await adapter.delete_session(session.session_id)
    assert store.get(session.session_id) is None


async def test_system_prompt_requires_explicit_factory_contract(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="agent_factory"):
        create_acp_agent(Agent(TestModel()), config=AdapterConfig(allow_system_prompt=True))
    adapter = create_acp_agent(Agent(TestModel()))
    with pytest.raises(RequestError):
        await adapter.new_session(
            str(tmp_path),
            system_prompt=SystemPrompt(mode="append", content=[]),
        )


@pytest.mark.parametrize("enabled", [False, True])
async def test_notices_are_live_and_compaction_and_child_updates_are_persisted(
    tmp_path: Path,
    enabled: bool,
) -> None:
    captured: list[AcpSessionContext] = []

    def factory(session: AcpSessionContext) -> Agent[None, str]:
        captured.append(session)
        return Agent(TestModel(), deps_type=type(None))

    store = MemorySessionStore()
    adapter = create_acp_agent(agent_factory=factory, config=AdapterConfig(session_store=store))
    client = RecordingACPClient()
    adapter.on_connect(client)
    capabilities = (
        ClientCapabilities(
            session=ClientSessionCapabilities(
                notices=NoticeCapabilities(),
                compaction=CompactionCapabilities(),
            ),
            subagents=SubagentCapabilities(),
        )
        if enabled
        else ClientCapabilities()
    )
    await adapter.initialize(1, capabilities)
    response = await adapter.new_session(str(tmp_path))
    session = captured[-1]
    assert await session.emit_notice("Notice", description="Details") is enabled
    assert (
        await session.emit_compaction(
            "compact-1",
            "completed",
            summary=[TextContentBlock(text="retained summary")],
        )
        is enabled
    )
    assert (
        await session.emit_subagent(
            SessionUpdateSubagentUpdate(session_id="actual-child", state=StateUpdate1()),
        )
        is enabled
    )
    saved = store.get(response.session_id)
    assert saved is not None
    replay = [item.to_update() for item in saved.transcript]
    assert not any(isinstance(item, SessionUpdateNotice) for item in replay)
    assert any(isinstance(item, SessionUpdateCompactionUpdate) for item in replay) is enabled
    assert any(isinstance(item, SessionUpdateSubagentUpdate) for item in replay) is enabled


async def test_replay_respects_new_client_capabilities_without_erasing_history(
    tmp_path: Path,
) -> None:
    captured: list[AcpSessionContext] = []

    def factory(session: AcpSessionContext) -> Agent[None, str]:
        captured.append(session)
        return Agent(TestModel(), deps_type=type(None))

    config = AdapterConfig(session_store=FileSessionStore(tmp_path / "sessions"))
    adapter = create_acp_agent(agent_factory=factory, config=config)
    capable = ClientCapabilities(
        subagents=SubagentCapabilities(),
        session=ClientSessionCapabilities(compaction=CompactionCapabilities()),
    )
    adapter.on_connect(RecordingACPClient())
    await adapter.initialize(1, capable)
    created = await adapter.new_session(str(tmp_path))
    session = captured[-1]
    await session.emit_compaction("compact-1", "completed")
    await session.emit_subagent(SessionUpdateSubagentUpdate(session_id="child-1"))
    await session.emit_update(
        ToolCallStart(
            tool_call_id="delegate-1",
            title="Delegate",
            content=[
                ToolCallContentSession(session_id="child-1"),
                ContentToolCallContent(content=TextContentBlock(text="Delegated result")),
            ],
        )
    )

    restored = create_acp_agent(agent_factory=factory, config=config)
    client = RecordingACPClient()
    restored.on_connect(client)
    await restored.initialize(1, ClientCapabilities())
    await restored.load_session(str(tmp_path), created.session_id)
    assert not any(
        isinstance(record.update, SessionUpdateCompactionUpdate | SessionUpdateSubagentUpdate)
        for record in client.updates
    )
    replayed_tool = next(
        record.update for record in client.updates if isinstance(record.update, ToolCallStart)
    )
    assert replayed_tool.content == [
        ContentToolCallContent(content=TextContentBlock(text="Delegated result"))
    ]
    for operation in (restored.close_session, restored.delete_session):
        with pytest.raises(RequestError):
            await operation("child-1")
    with pytest.raises(RequestError):
        await restored.load_session(str(tmp_path), "child-1")

    client.updates.clear()
    await restored.initialize(1, capable)
    await restored.load_session(str(tmp_path), created.session_id)
    assert any(
        isinstance(record.update, SessionUpdateCompactionUpdate) for record in client.updates
    )
    assert any(isinstance(record.update, SessionUpdateSubagentUpdate) for record in client.updates)


async def test_current_tool_validation_retry_is_projected_as_failed(tmp_path: Path) -> None:
    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        del info
        retried = any(
            isinstance(part, ToolReturnPart) and part.outcome == "retried"
            for message in messages
            if isinstance(message, ModelRequest)
            for part in message.parts
        )
        if retried:
            return ModelResponse(parts=[TextPart("Recovered")])
        return ModelResponse(
            parts=[ToolCallPart("read_number", {"value": "invalid"}, tool_call_id="read-1")]
        )

    agent = Agent(FunctionModel(respond), deps_type=type(None))

    @agent.tool_plain
    def read_number(value: int) -> int:
        del value
        raise AssertionError("Invalid tool arguments must be rejected before execution.")

    adapter = create_acp_agent(agent)
    client = RecordingACPClient()
    adapter.on_connect(client)
    created = await adapter.new_session(str(tmp_path))
    response = await adapter.prompt(created.session_id, [TextContentBlock(text="Read the number")])
    assert response.stop_reason == "end_turn"
    updates = [record.update for record in client.updates]
    assert any(
        isinstance(update, ToolCallProgress)
        and update.tool_call_id == "read-1"
        and update.status == "failed"
        for update in updates
    )


@pytest.mark.parametrize("content_capable", [False, True])
async def test_markdown_plans_use_standard_content_and_legacy_fallback(
    tmp_path: Path,
    content_capable: bool,
) -> None:
    class Plans:
        def get_plan(self, session: AcpSessionContext, agent: Agent[None, str]) -> list[PlanEntry]:
            del session, agent
            return [PlanEntry(content="Inspect", status="pending", priority="medium")]

    def factory(session: AcpSessionContext) -> Agent[None, str]:
        session.plan_markdown = "# Plan\n- [ ] Inspect"
        return Agent(TestModel(), deps_type=type(None))

    adapter = create_acp_agent(
        agent_factory=factory,
        config=AdapterConfig(
            plan_provider=Plans(),
            plan_update_mode="markdown",
            plan_markdown_path=str(tmp_path / "PLAN.md"),
        ),
    )
    client = RecordingACPClient()
    adapter.on_connect(client)
    await adapter.initialize(
        1, ClientCapabilities(plan=PlanCapabilities() if content_capable else None)
    )
    await adapter.new_session(str(tmp_path))
    plans = [
        record.update
        for record in client.updates
        if isinstance(record.update, (AgentPlanContentUpdate, AgentPlanUpdate))
    ]
    assert plans
    if content_capable:
        assert isinstance(plans[-1], AgentPlanContentUpdate)
        assert plans[-1].plan.type == "markdown"
        assert plans[-1].plan.content == "# Plan\n- [ ] Inspect"
    else:
        assert isinstance(plans[-1], AgentPlanUpdate)


async def test_logout_is_advertised_only_for_a_provider_that_supports_it() -> None:
    class Authentication:
        logged_out = False

        def get_auth_methods(
            self, client_capabilities: ClientCapabilities | None
        ) -> tuple[AuthMethodAgent]:
            del client_capabilities
            return (AuthMethodAgent(id="login", name="Login"),)

        async def authenticate(self, method_id: str) -> None:
            assert method_id == "login"

        async def logout(self) -> None:
            self.logged_out = True

    provider = Authentication()
    adapter = create_acp_agent(
        Agent(TestModel()), config=AdapterConfig(authentication_provider=provider)
    )
    response = await adapter.initialize(1)
    assert response.agent_capabilities is not None
    assert response.agent_capabilities.auth is not None
    assert response.agent_capabilities.auth.logout is not None
    await adapter.authenticate("login")
    await adapter.logout()
    assert provider.logged_out
    with pytest.raises(RequestError):
        await create_acp_agent(Agent(TestModel())).logout()
