from __future__ import annotations as _annotations

from dataclasses import dataclass, field
from typing import Any, cast

from acp.interfaces import Agent, Client
from acp.schema import (
    AcpMcpServer,
    AgentAuthCapabilities,
    AgentCapabilities,
    AllowedOutcome,
    AuthAccount,
    ClientCapabilities,
    ClientSessionCapabilities,
    CompactionCapabilities,
    DeleteSessionResponse,
    FileSystemCapabilities,
    Implementation,
    InitializeResponse,
    LogoutCapabilities,
    LogoutResponse,
    McpCapabilities,
    McpResultResponse,
    MessageMcpResponse,
    NewSessionResponse,
    NoticeCapabilities,
    PermissionOption,
    PlanCapabilities,
    PromptResponse,
    RequestPermissionResponse,
    SessionCapabilities,
    SessionDeleteCapabilities,
    SessionUpdateNotice,
    SubagentCapabilities,
    TextContentBlock,
    ToolCallProgress,
    ToolCallStart,
    ToolCallUpdate,
)
from acpremote import RemoteProxyAgent, TransportOptions, serve_acp


@dataclass(kw_only=True)
class _Client:
    updates: list[SessionUpdateNotice | ToolCallStart | ToolCallProgress] = field(
        default_factory=list
    )
    auth_states: list[str] = field(default_factory=list)
    mcp_requests: list[tuple[str, str, str, str | None]] = field(default_factory=list)
    permissions: list[tuple[str, str, list[str]]] = field(default_factory=list)

    async def session_update(
        self,
        session_id: str,
        update: SessionUpdateNotice | ToolCallStart | ToolCallProgress,
        **kwargs: Any,
    ) -> None:
        del session_id, kwargs
        self.updates.append(update)

    async def request_permission(
        self,
        options: list[PermissionOption],
        session_id: str,
        tool_call: ToolCallUpdate,
        **kwargs: Any,
    ) -> RequestPermissionResponse:
        del kwargs
        self.permissions.append(
            (session_id, tool_call.tool_call_id, [item.option_id for item in options])
        )
        return RequestPermissionResponse(outcome=AllowedOutcome(option_id="allow"))

    async def auth_status_update(
        self, state: str, accounts: list[AuthAccount] | None = None, **kwargs: Any
    ) -> None:
        del accounts, kwargs
        self.auth_states.append(state)

    async def mcp_message(
        self,
        server_id: str,
        request_id: str,
        method: str,
        params: dict[str, Any] | None = None,
        session_id: str | None = None,
        tool_call_id: str | None = None,
        **kwargs: Any,
    ) -> MessageMcpResponse:
        del params, tool_call_id, kwargs
        self.mcp_requests.append((server_id, request_id, method, session_id))
        return McpResultResponse(result={"tools": []})


@dataclass(kw_only=True)
class _Agent:
    capabilities: ClientCapabilities | None = None
    deleted: list[str] = field(default_factory=list)
    logout_count: int = 0
    client: Client | None = None

    def on_connect(self, conn: Client) -> None:
        self.client = conn

    async def initialize(
        self,
        protocol_version: int,
        client_capabilities: ClientCapabilities | None = None,
        client_info: Implementation | None = None,
        **kwargs: Any,
    ) -> InitializeResponse:
        del client_info, kwargs
        self.capabilities = client_capabilities
        return InitializeResponse(
            protocol_version=protocol_version,
            agent_capabilities=AgentCapabilities(
                auth=AgentAuthCapabilities(logout=LogoutCapabilities()),
                mcp_capabilities=McpCapabilities(acp=True),
                session_capabilities=SessionCapabilities(delete=SessionDeleteCapabilities()),
            ),
        )

    async def new_session(
        self, cwd: str, mcp_servers: list[AcpMcpServer] | None = None, **kwargs: Any
    ) -> NewSessionResponse:
        del cwd, kwargs
        assert mcp_servers is not None and mcp_servers[0].server_id == "workspace"
        return NewSessionResponse(session_id="session-1")

    async def prompt(
        self, session_id: str, prompt: list[TextContentBlock], **kwargs: Any
    ) -> PromptResponse:
        del prompt, kwargs
        assert self.client is not None
        await self.client.session_update(
            session_id=session_id,
            update=ToolCallStart(tool_call_id="tools-1", title="List tools", name="list_tools"),
        )
        permission = await self.client.request_permission(
            session_id=session_id,
            tool_call=ToolCallUpdate(tool_call_id="tools-1", title="List tools"),
            options=[PermissionOption(option_id="allow", name="Allow once", kind="allow_once")],
        )
        assert isinstance(permission.outcome, AllowedOutcome)
        assert permission.outcome.option_id == "allow"
        result = await self.client.mcp_message(
            server_id="workspace",
            request_id="request-1",
            method="tools/list",
            session_id=session_id,
            tool_call_id="tools-1",
        )
        assert isinstance(result, McpResultResponse)
        assert result.result == {"tools": []}
        await self.client.session_update(
            session_id=session_id,
            update=ToolCallProgress(tool_call_id="tools-1", status="completed"),
        )
        await self.client.auth_status_update(state="authenticated")
        await self.client.session_update(
            session_id=session_id,
            update=SessionUpdateNotice(severity="info", title="Connected"),
        )
        return PromptResponse(stop_reason="end_turn")

    async def delete_session(self, session_id: str, **kwargs: Any) -> DeleteSessionResponse:
        del kwargs
        self.deleted.append(session_id)
        return DeleteSessionResponse()

    async def logout(self, **kwargs: Any) -> LogoutResponse:
        del kwargs
        self.logout_count += 1
        return LogoutResponse()


async def test_remote_proxy_preserves_current_capabilities_and_bidirectional_sdk_routes() -> None:
    target = _Agent()
    server = await serve_acp(cast("Agent", target))
    assert server.sockets is not None
    port = server.sockets[0].getsockname()[1]
    proxy = RemoteProxyAgent(
        url=f"ws://127.0.0.1:{port}/acp/ws",
        options=TransportOptions(use_unstable_protocol=True, emit_latency_meta=True),
    )
    client = _Client()
    proxy.on_connect(cast("Client", client))
    capabilities = ClientCapabilities(
        fs=FileSystemCapabilities(read_text_file=True, write_text_file=True),
        terminal=True,
        plan=PlanCapabilities(),
        subagents=SubagentCapabilities(),
        session=ClientSessionCapabilities(
            compaction=CompactionCapabilities(), notices=NoticeCapabilities()
        ),
    )
    try:
        await proxy.initialize(protocol_version=1, client_capabilities=capabilities)
        session = await proxy.new_session(
            cwd="/tmp", mcp_servers=[AcpMcpServer(name="Workspace", server_id="workspace")]
        )
        response = await proxy.prompt(
            session_id=session.session_id, prompt=[TextContentBlock(text="List workspace tools")]
        )
        assert response.stop_reason == "end_turn"
        assert isinstance(await proxy.delete_session(session.session_id), DeleteSessionResponse)
        assert isinstance(await proxy.logout(), LogoutResponse)
    finally:
        await proxy.close()
        server.close()
        await server.wait_closed()

    assert target.capabilities is not None
    assert target.capabilities.fs is not None
    assert target.capabilities.fs.read_text_file is False
    assert target.capabilities.terminal is False
    assert target.capabilities.plan == capabilities.plan
    assert target.capabilities.subagents == capabilities.subagents
    assert target.capabilities.session == capabilities.session
    assert capabilities.fs is not None and capabilities.fs.read_text_file is True
    assert target.deleted == ["session-1"]
    assert target.logout_count == 1
    assert client.auth_states == ["authenticated"]
    assert client.mcp_requests == [("workspace", "request-1", "tools/list", "session-1")]
    assert client.permissions == [("session-1", "tools-1", ["allow"])]
    assert len(client.updates) == 3
    assert isinstance(client.updates[-1], SessionUpdateNotice)
    assert client.updates[-1].title == "Connected"
