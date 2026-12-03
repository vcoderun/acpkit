from __future__ import annotations as _annotations

import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

import pytest
from acp.exceptions import RequestError
from acp.interfaces import Client
from acp.schema import (
    AcceptElicitationResponse,
    AgentMessageChunk,
    AuthCapabilities,
    ClientCapabilities,
    CreateElicitationResponse,
    ElicitationCapabilities,
    ElicitationFormCapabilities,
    ElicitationMode,
    Implementation,
    PermissionOption,
    RequestPermissionResponse,
    SessionNotification,
    TextContentBlock,
    ToolCallUpdate,
)
from acpremote import (
    CommandOptions,
    TransportOptions,
    connect_remote_agent,
    serve_command,
    serve_stdio_command,
)
from acpremote import command as command_module


@dataclass(slots=True)
class _RecordingClient:
    updates: list[SessionNotification] = field(default_factory=list)
    elicitation_responses: list[CreateElicitationResponse] = field(default_factory=list)
    elicitation_calls: list[tuple[str, ElicitationMode]] = field(default_factory=list)

    async def request_permission(
        self,
        options: list[PermissionOption],
        session_id: str,
        tool_call: ToolCallUpdate,
        **kwargs: Any,
    ) -> RequestPermissionResponse:
        del options, session_id, tool_call, kwargs
        raise AssertionError("permission flow is not used by command relay tests")

    async def session_update(self, session_id: str, update: Any, **kwargs: Any) -> None:
        self.updates.append(
            SessionNotification(session_id=session_id, update=update, field_meta=kwargs or None),
        )

    async def create_elicitation(
        self,
        message: str,
        mode: ElicitationMode,
        **kwargs: Any,
    ) -> CreateElicitationResponse:
        del kwargs
        self.elicitation_calls.append((message, mode))
        if not self.elicitation_responses:
            raise AssertionError("unexpected elicitation request")
        return self.elicitation_responses.pop(0)

    async def ext_method(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        del method, params
        raise AssertionError("extension methods are not used by command relay tests")

    async def ext_notification(self, method: str, params: dict[str, Any]) -> None:
        del method, params

    def on_connect(self, conn: Any) -> None:
        del conn


@pytest.mark.asyncio
async def test_command_server_recording_client_stub_methods() -> None:
    client = _RecordingClient()

    with pytest.raises(AssertionError, match="permission flow"):
        await client.request_permission([], "session-1", cast("Any", object()))
    with pytest.raises(AssertionError, match="extension methods"):
        await client.ext_method("demo.echo", {"value": 1})
    with pytest.raises(AssertionError, match="unexpected elicitation"):
        await client.create_elicitation("Choose", cast("Any", object()))

    await client.ext_notification("demo.note", {"value": 2})
    await client.session_update(
        "session-1",
        AgentMessageChunk(
            session_update="agent_message_chunk", content=TextContentBlock(text="ok")
        ),
        source="test",
    )
    assert client.updates[0].field_meta == {"source": "test"}
    assert client.on_connect(object()) is None


def _write_stdio_acp_script(tmp_path: Path, *, emit_stderr: bool = False) -> Path:
    stderr_line = (
        '    import sys\n    print("stderr ready", file=sys.stderr)\n' if emit_stderr else ""
    )
    script_path = tmp_path / "stdio_acp_server.py"
    script_path.write_text(
        "\n".join(
            (
                "from __future__ import annotations",
                "",
                "import asyncio",
                "import os",
                "from dataclasses import dataclass",
                "from typing import Any",
                "",
                "from acp import run_agent",
                "from acp.schema import TextContentBlock",
                "from acp.interfaces import Client",
                "from acp.schema import AgentMessageChunk, ClientCapabilities, Implementation, InitializeResponse, NewSessionResponse, PromptResponse",
                "",
                "@dataclass(slots=True)",
                "class EchoAgent:",
                "    _conn: Client | None = None",
                "",
                "    def on_connect(self, conn: Client) -> None:",
                "        self._conn = conn",
                "",
                "    async def initialize(",
                "        self,",
                "        protocol_version: int,",
                "        client_capabilities: ClientCapabilities | None = None,",
                "        client_info: Implementation | None = None,",
                "        **kwargs: Any,",
                "    ) -> InitializeResponse:",
                "        del client_capabilities, client_info, kwargs",
                "        return InitializeResponse(protocol_version=protocol_version)",
                "",
                "    async def new_session(",
                "        self,",
                "        cwd: str,",
                "        mcp_servers: list[Any] | None = None,",
                "        **kwargs: Any,",
                "    ) -> NewSessionResponse:",
                "        del cwd, mcp_servers, kwargs",
                "        return NewSessionResponse(session_id=os.environ['ACPREMOTE_SESSION_ID'])",
                "",
                "    async def prompt(",
                "        self,",
                "        prompt: list[Any],",
                "        session_id: str,",
                "        **kwargs: Any,",
                "    ) -> PromptResponse:",
                "        del kwargs",
                "        text = ''.join(block.text for block in prompt if hasattr(block, 'text'))",
                "        payload = f\"{os.environ['ACPREMOTE_PREFIX']}:{os.getcwd()}:{text}\"",
                "        if self._conn is not None:",
                "            await self._conn.session_update(",
                "                session_id=session_id,",
                "                update=AgentMessageChunk(",
                "                    session_update='agent_message_chunk',",
                "                    content=TextContentBlock(text=payload),",
                "                ),",
                "            )",
                "        return PromptResponse(stop_reason='end_turn')",
                "",
                "async def main() -> None:",
                stderr_line.rstrip("\n"),
                "    await run_agent(EchoAgent())",
                "",
                "asyncio.run(main())",
            ),
        ).strip()
        + "\n",
        encoding="utf-8",
    )
    return script_path


def _write_pydantic_extension_script(tmp_path: Path) -> Path:
    script_path = tmp_path / "pydantic_extension_agent.py"
    script_path.write_text(
        "\n".join(
            (
                "from __future__ import annotations",
                "",
                "import asyncio",
                "",
                "from acp import run_agent",
                "from acp.exceptions import RequestError",
                "from acp.schema import AuthenticateResponse, AuthMethodAgent, AvailableCommand, ClientCapabilities, Implementation",
                "from pydantic_ai import Agent",
                "from pydantic_ai.models.test import TestModel",
                "from pydantic_acp import AdapterConfig, ChoiceElicitationAccepted, ElicitationChoice, ExtensionContext, JsonValue, SlashCommandResult, StaticSlashCommand, StaticSlashCommandProvider, create_acp_agent",
                "",
                "class Router:",
                "    def __init__(self) -> None:",
                "        self.notifications: list[str] = []",
                "",
                "    async def handle_method(self, context: ExtensionContext, method: str, params: dict[str, JsonValue]) -> dict[str, JsonValue]:",
                "        if method == 'demo.echo':",
                "            return {'client': context.client_info.name if context.client_info else None, 'echo': params.get('value'), 'elicitation': context.client_capabilities.elicitation is not None if context.client_capabilities else False, 'protocol': context.protocol_version}",
                "        if method == 'demo.state':",
                "            return {'notifications': list(self.notifications)}",
                "        raise RequestError.invalid_params({'method': method})",
                "",
                "    async def handle_notification(self, context: ExtensionContext, method: str, params: dict[str, JsonValue]) -> None:",
                "        del params",
                "        client_name = context.client_info.name if context.client_info else 'unknown'",
                "        self.notifications.append(f'{method}:{client_name}')",
                "",
                "class AuthProvider:",
                "    def get_auth_methods(self, client_capabilities: ClientCapabilities | None) -> tuple[AuthMethodAgent, ...]:",
                "        del client_capabilities",
                "        return (AuthMethodAgent(id='agent-login', name='Agent login'),)",
                "",
                "    def authenticate(self, method_id: str) -> AuthenticateResponse:",
                "        if method_id != 'agent-login':",
                "            raise RequestError.invalid_params({'methodId': method_id})",
                "        return AuthenticateResponse(_meta={'authenticated': True})",
                "",
                "router = Router()",
                "async def choose_target(request):",
                "    result = await request.session.ask_choice(",
                "        'Choose a deployment target',",
                "        [",
                "            ElicitationChoice(value='preview', label='Preview'),",
                "            ElicitationChoice(value='production', label='Production', default=True),",
                "        ],",
                "    )",
                "    if isinstance(result, ChoiceElicitationAccepted):",
                "        return SlashCommandResult(text=f'selected:{result.value}')",
                "    return SlashCommandResult(text=result.status)",
                "",
                "adapter = create_acp_agent(",
                "    agent=Agent(TestModel()),",
                "    config=AdapterConfig(",
                "        authentication_provider=AuthProvider(),",
                "        contextual_extension_router=router,",
                "        slash_command_provider=StaticSlashCommandProvider(",
                "            commands=[",
                "                StaticSlashCommand(",
                "                    command=AvailableCommand(name='choose', description='Choose a target.'),",
                "                    handler=choose_target,",
                "                ),",
                "            ],",
                "        ),",
                "    ),",
                ")",
                "asyncio.run(run_agent(adapter))",
            ),
        )
        + "\n",
        encoding="utf-8",
    )
    return script_path


def test_command_options_reject_empty_command() -> None:
    with pytest.raises(ValueError, match="command must not be empty"):
        CommandOptions(command=())


def test_command_env_overrides_preserve_existing_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setenv("UNCHANGED", "keep")

    merged = command_module._build_process_env({"GOOGLE_API_KEY": "demo"})

    assert merged["PATH"] == "/usr/bin:/bin"
    assert merged["UNCHANGED"] == "keep"
    assert merged["GOOGLE_API_KEY"] == "demo"


@pytest.mark.asyncio
async def test_serve_command_relays_stdio_acp_process(tmp_path: Path) -> None:
    script_path = _write_stdio_acp_script(tmp_path)
    client = _RecordingClient()
    server = await serve_command(
        [sys.executable, str(script_path)],
        mount_path="/command",
        cwd=str(tmp_path),
        env={
            "ACPREMOTE_PREFIX": "relay",
            "ACPREMOTE_SESSION_ID": "command-session",
        },
    )
    assert server.sockets is not None
    port = next(iter(server.sockets)).getsockname()[1]
    remote = await connect_remote_agent(
        cast("Client", client),
        f"ws://127.0.0.1:{port}/command/ws",
    )
    try:
        initialized = await remote.connection.initialize(protocol_version=1)
        assert initialized.protocol_version == 1

        session = await remote.connection.new_session(cwd=str(tmp_path))
        assert session.session_id == "command-session"

        prompt_response = await remote.connection.prompt(
            prompt=[TextContentBlock(text="hello from ws")],
            session_id=session.session_id,
        )
        assert prompt_response.stop_reason == "end_turn"
    finally:
        await remote.close()
        server.close()
        await server.wait_closed()

    assert len(client.updates) == 1
    assert isinstance(client.updates[0].update, AgentMessageChunk)
    assert client.updates[0].update.content.text == f"relay:{tmp_path}:hello from ws"


@pytest.mark.asyncio
async def test_serve_command_forwards_pydantic_extension_and_auth_strategies(
    tmp_path: Path,
) -> None:
    script_path = _write_pydantic_extension_script(tmp_path)
    server = await serve_command(
        [sys.executable, str(script_path)],
        mount_path="/extensions",
        cwd=str(tmp_path),
    )
    assert server.sockets is not None
    port = next(iter(server.sockets)).getsockname()[1]
    client = _RecordingClient(
        elicitation_responses=[
            AcceptElicitationResponse(action="accept", content={"choice": "choice_1"}),
        ],
    )
    remote = await connect_remote_agent(
        cast("Client", client),
        f"ws://127.0.0.1:{port}/extensions/ws",
        options=TransportOptions(use_unstable_protocol=True),
    )
    try:
        initialized = await remote.connection.initialize(
            protocol_version=1,
            client_capabilities=ClientCapabilities(
                auth=AuthCapabilities(terminal=False),
                elicitation=ElicitationCapabilities(form=ElicitationFormCapabilities()),
            ),
            client_info=Implementation(name="remote-test-client", version="1"),
        )
        assert initialized.auth_methods is not None
        assert [method.id for method in initialized.auth_methods] == ["agent-login"]

        auth_response = await remote.connection.authenticate(method_id="agent-login")
        assert auth_response is not None
        assert auth_response.field_meta == {"authenticated": True}

        assert await remote.connection.ext_method(
            method="demo.echo",
            params={"value": "through-stdio-and-ws"},
        ) == {
            "client": "remote-test-client",
            "echo": "through-stdio-and-ws",
            "elicitation": True,
            "protocol": 1,
        }
        await remote.connection.ext_notification(
            method="demo.changed",
            params={"revision": 1},
        )
        assert await remote.connection.ext_method(method="demo.state", params={}) == {
            "notifications": ["demo.changed:remote-test-client"],
        }

        session = await remote.connection.new_session(cwd=str(tmp_path))
        prompt_response = await remote.connection.prompt(
            prompt=[TextContentBlock(text="/choose")],
            session_id=session.session_id,
        )
        assert prompt_response.stop_reason == "end_turn"
        assert len(client.elicitation_calls) == 1
        assert client.elicitation_calls[0][0] == "Choose a deployment target"
        assert any(
            isinstance(notification.update, AgentMessageChunk)
            and notification.update.content.text == "selected:production"
            for notification in client.updates
        )

        with pytest.raises(RequestError) as exc_info:
            await remote.connection.ext_method(method="demo.invalid", params={})
        assert exc_info.value.code == RequestError.invalid_params().code
        assert exc_info.value.data == {"method": "demo.invalid"}
    finally:
        await remote.close()
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_serve_command_metadata_exposes_remote_cwd(tmp_path: Path) -> None:
    script_path = _write_stdio_acp_script(tmp_path)
    client = _RecordingClient()
    server = await serve_command(
        [sys.executable, str(script_path)],
        mount_path="/command",
        cwd=str(tmp_path),
        env={
            "ACPREMOTE_PREFIX": "meta",
            "ACPREMOTE_SESSION_ID": "command-session",
        },
    )
    assert server.sockets is not None
    port = next(iter(server.sockets)).getsockname()[1]
    remote = await connect_remote_agent(
        cast("Client", client),
        f"ws://127.0.0.1:{port}/command/ws",
    )
    try:
        assert remote.metadata is not None
        assert remote.metadata.remote_cwd == str(tmp_path)
    finally:
        await remote.close()
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_serve_stdio_command_supports_discarded_stderr(tmp_path: Path) -> None:
    script_path = _write_stdio_acp_script(tmp_path, emit_stderr=True)
    client = _RecordingClient()
    server = await serve_stdio_command(
        CommandOptions(
            command=(sys.executable, str(script_path)),
            cwd=str(tmp_path),
            env={
                "ACPREMOTE_PREFIX": "discard",
                "ACPREMOTE_SESSION_ID": "discard-session",
            },
            stderr_mode="discard",
        ),
        mount_path="/discard",
    )
    assert server.sockets is not None
    port = next(iter(server.sockets)).getsockname()[1]
    remote = await connect_remote_agent(
        cast("Client", client),
        f"ws://127.0.0.1:{port}/discard/ws",
    )
    try:
        await remote.connection.initialize(protocol_version=1)
        session = await remote.connection.new_session(cwd=str(tmp_path))
        await remote.connection.prompt(
            prompt=[TextContentBlock(text="stderr hidden")],
            session_id=session.session_id,
        )
    finally:
        await remote.close()
        server.close()
        await server.wait_closed()

    assert len(client.updates) == 1
    assert isinstance(client.updates[0].update, AgentMessageChunk)
    assert client.updates[0].update.content.text == f"discard:{tmp_path}:stderr hidden"
