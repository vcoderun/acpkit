from __future__ import annotations as _annotations

import asyncio
import json
from collections.abc import Iterable, Sequence
from contextlib import aclosing
from inspect import isawaitable
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

from acp import PROTOCOL_VERSION
from acp.exceptions import RequestError
from acp.interfaces import Agent as AcpAgent
from acp.interfaces import Client as AcpClient
from acp.schema import (
    AcpMcpServer,
    AgentCapabilities,
    AgentMessageChunk,
    AgentPlanContentUpdate,
    AgentPlanRemovedUpdate,
    AgentPlanUpdate,
    AgentThoughtChunk,
    AvailableCommandsUpdate,
    ClientCapabilities,
    CloseSessionResponse,
    ConfigOptionUpdate,
    CurrentModeUpdate,
    DeleteSessionResponse,
    ForkSessionResponse,
    HttpMcpServer,
    Implementation,
    InitializeResponse,
    InitialSessionConfigOption1,
    InitialSessionConfigOption2,
    ListSessionsResponse,
    LoadSessionResponse,
    McpCapabilities,
    McpServerStdio,
    NewSessionResponse,
    PlanEntry,
    PlanUpdateItems,
    PlanUpdateMarkdown,
    PromptCapabilities,
    PromptResponse,
    ResumeSessionResponse,
    SessionAdditionalDirectoriesCapabilities,
    SessionCapabilities,
    SessionCloseCapabilities,
    SessionConfigOptionBoolean,
    SessionConfigOptionSelect,
    SessionConfigSelectOption,
    SessionDeleteCapabilities,
    SessionForkCapabilities,
    SessionInfo,
    SessionInfoUpdate,
    SessionListCapabilities,
    SessionModeState,
    SessionResumeCapabilities,
    SessionSystemPromptCapabilities,
    SessionSystemPromptModeCapabilities,
    SessionSystemPromptOverrideCapabilities,
    SessionUpdateCompactionSummaryChunk,
    SessionUpdateCompactionUpdate,
    SessionUpdateNotice,
    SetSessionConfigOptionResponse,
    SetSessionModeResponse,
    SseMcpServer,
    SystemPrompt,
    TextContentBlock,
    ToolCallContentSession,
    ToolCallProgress,
    ToolCallStart,
    UserMessageChunk,
)
from langchain_core.messages import AIMessageChunk, ToolMessage
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command
from pydantic import BaseModel, ValidationError

from ..approvals import ApprovalBridge, supports_projection_aware_approval_bridge
from ..bridge_manager import BridgeManager
from ..builders import GraphBridgeBuilder
from ..config import AdapterConfig
from ..event_projection import EventProjectionMap, compose_event_projection_maps
from ..graph_source import GraphSource, StaticGraphSource
from ..plan import TaskPlan, _bind_native_plan_context
from ..projection import (
    ProjectionMap,
    ToolClassifier,
    build_tool_progress_update,
    build_tool_start_update,
    compose_projection_maps,
)
from ..providers import ConfigOption, ModelSelectionState, ModeState
from ..session.state import (
    AcpSessionContext,
    JsonValue,
    SessionTranscriptUpdate,
    StoredSessionUpdate,
    utc_now,
)
from ..session.store import SessionStore
from ..slash import SlashCommandRequest, SlashCommandResult
from ..types import AgentPromptBlock
from ._native_plan_runtime import _NativePlanRuntime
from ._optional_methods import _OptionalAgentMethods
from ._prompt_conversion import message_text, prompt_to_langchain_content
from ._protocol_features import _GraphProtocolFeatures
from ._session_lifecycle import _SessionLifecycle, validate_system_prompt
from .slash_commands import (
    MCP_SERVERS_COMMAND_NAME,
    MODEL_COMMAND_NAME,
    TOOLS_COMMAND_NAME,
    build_available_commands,
    extract_session_mcp_servers,
    list_graph_tools,
    parse_slash_command,
    render_mcp_server_listing,
    render_mode_message,
    render_model_message,
    render_tool_listing,
)

__all__ = ("LangChainAcpAgent",)


class LangChainAcpAgent(_OptionalAgentMethods, AcpAgent):
    def __init__(self, graph_source: GraphSource, *, config: AdapterConfig) -> None:
        if config.allow_system_prompt and isinstance(graph_source, StaticGraphSource):
            raise ValueError("allow_system_prompt requires a session-aware graph factory or source")
        self._graph_source = graph_source
        self._config = config
        self._store: SessionStore = config.session_store
        self._approval_bridge: ApprovalBridge | None = config.approval_bridge
        self._native_plan_runtime = _NativePlanRuntime(self)
        self._projection_map: ProjectionMap | None = compose_projection_maps(config.projection_maps)
        self._event_projection_map: EventProjectionMap | None = compose_event_projection_maps(
            config.event_projection_maps,
        )
        self._graph_bridge_builder = GraphBridgeBuilder.from_config(config)
        self._bridge_manager: BridgeManager = self._graph_bridge_builder.build_manager()
        self._tool_classifier: ToolClassifier = self._bridge_manager.tool_classifier
        self._client: AcpClient | None = None
        self._client_capabilities: ClientCapabilities | None = None
        self._cancelled_sessions: set[str] = set()
        self._active_prompt_tasks: dict[str, asyncio.Task[Any]] = {}
        self._prompt_locks: dict[str, tuple[asyncio.AbstractEventLoop, asyncio.Lock]] = {}
        self._closing_sessions: set[str] = set()
        self._session_lifecycle = _SessionLifecycle(self)
        self._protocol_features = _GraphProtocolFeatures(self)
        self._checkpointer = MemorySaver()

    def _prompt_lock(self, session_id: str) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        entry = self._prompt_locks.get(session_id)
        if entry is None or entry[0] is not loop:
            lock = asyncio.Lock()
            self._prompt_locks[session_id] = (loop, lock)
            return lock
        return entry[1]

    async def initialize(
        self,
        protocol_version: int,
        client_capabilities: ClientCapabilities | None = None,
        client_info: Implementation | None = None,
        **kwargs: Any,
    ) -> InitializeResponse:
        del client_info, kwargs, protocol_version
        self._client_capabilities = client_capabilities
        return InitializeResponse(
            protocol_version=PROTOCOL_VERSION,
            agent_info=Implementation(
                name=self._config.agent_name,
                title=self._config.agent_title,
                version=self._config.agent_version,
            ),
            agent_capabilities=AgentCapabilities(
                load_session=True,
                mcp_capabilities=McpCapabilities(http=True, sse=True),
                prompt_capabilities=PromptCapabilities(
                    audio=self._config.prompt_capabilities.audio,
                    embedded_context=self._config.prompt_capabilities.embedded_context,
                    image=self._config.prompt_capabilities.image,
                ),
                session_capabilities=SessionCapabilities(
                    additional_directories=SessionAdditionalDirectoriesCapabilities(),
                    close=SessionCloseCapabilities(),
                    delete=SessionDeleteCapabilities(),
                    fork=SessionForkCapabilities(),
                    list=SessionListCapabilities(),
                    resume=SessionResumeCapabilities(),
                    system_prompt=(
                        SessionSystemPromptCapabilities(
                            mode=SessionSystemPromptModeCapabilities(
                                override=SessionSystemPromptOverrideCapabilities(),
                            ),
                        )
                        if self._config.allow_system_prompt
                        else None
                    ),
                ),
            ),
            auth_methods=[],
        )

    async def new_session(
        self,
        cwd: str,
        additional_directories: list[str] | None = None,
        mcp_servers: Sequence[HttpMcpServer | SseMcpServer | AcpMcpServer | McpServerStdio]
        | None = None,
        system_prompt: SystemPrompt | None = None,
        config_options: list[InitialSessionConfigOption1 | InitialSessionConfigOption2]
        | None = None,
        **kwargs: Any,
    ) -> NewSessionResponse:
        del kwargs
        if config_options:
            raise RequestError.invalid_params({"reason": "initial_config_options_not_supported"})
        validate_system_prompt(system_prompt, allowed=self._config.allow_system_prompt)
        session_id = str(uuid4())
        created_at = utc_now()
        session = self._bind_session_client(
            AcpSessionContext(
                session_id=session_id,
                cwd=Path(cwd),
                created_at=created_at,
                updated_at=created_at,
                additional_directories=self._normalize_additional_directories(
                    additional_directories,
                ),
                session_model_id=self._default_model_id(),
                session_mode_id=self._default_mode_id(),
                system_prompt=system_prompt.model_copy(deep=True)
                if system_prompt is not None
                else None,
                mcp_servers=self._serialize_mcp_servers(mcp_servers),
            ),
        )
        session.session_model_id = await self._initial_model_id(session)
        session.session_mode_id = await self._initial_mode_id(session)
        self._sync_bridge_metadata(session)
        self._store.save(session)
        await self._emit_available_commands(session=session)
        return NewSessionResponse(
            session_id=session_id,
            config_options=await self._config_options(session),
            modes=await self._mode_state(session),
        )

    async def load_session(
        self,
        cwd: str,
        session_id: str,
        mcp_servers: Sequence[HttpMcpServer | SseMcpServer | AcpMcpServer | McpServerStdio]
        | None = None,
        additional_directories: list[str] | None = None,
        system_prompt: SystemPrompt | None = None,
        config_options: list[InitialSessionConfigOption1 | InitialSessionConfigOption2]
        | None = None,
        **kwargs: Any,
    ) -> LoadSessionResponse | None:
        del kwargs
        if config_options:
            raise RequestError.invalid_params({"reason": "initial_config_options_not_supported"})
        validate_system_prompt(system_prompt, allowed=self._config.allow_system_prompt)
        session = self._store.get(session_id)
        if session is None:
            return None
        session = self._bind_session_client(session)
        if self._protocol_features.is_child(session):
            raise RequestError.invalid_params({"reason": "child_session_operation_not_supported"})
        if system_prompt is not None:
            session.system_prompt = system_prompt.model_copy(deep=True)
        session.cwd = Path(cwd)
        session.additional_directories = self._normalize_additional_directories(
            additional_directories,
        )
        self._update_session_mcp_servers(session, mcp_servers)
        self._sync_bridge_metadata(session)
        await self._protocol_features.replay_children(session)
        await self._replay_transcript(session)
        await self._drain_bridge_updates(client=self._client, session=session)
        await self._emit_available_commands(session=session)
        session.updated_at = utc_now()
        self._store.save(session)
        return LoadSessionResponse(
            config_options=await self._config_options(session),
            modes=await self._mode_state(session),
        )

    async def list_sessions(
        self,
        cwd: str | None = None,
        cursor: str | None = None,
        archived: str | None = None,
        **kwargs: Any,
    ) -> ListSessionsResponse:
        del cursor, kwargs
        if archived not in {None, "exclude"}:
            raise RequestError.invalid_params({"reason": "archive_filter_not_supported"})
        sessions = [
            session
            for session in self._store.list_sessions()
            if not self._protocol_features.is_child(session)
        ]
        if cwd is not None:
            sessions = [session for session in sessions if session.cwd == Path(cwd)]
        return ListSessionsResponse(
            sessions=[
                SessionInfo(
                    cwd=str(session.cwd),
                    additional_directories=[
                        str(directory) for directory in session.additional_directories
                    ],
                    session_id=session.session_id,
                    title=session.title,
                    updated_at=session.updated_at.isoformat(),
                )
                for session in sessions
            ],
        )

    async def set_session_mode(
        self,
        session_id: str,
        mode_id: str,
        **kwargs: Any,
    ) -> SetSessionModeResponse | None:
        del kwargs
        session = self._require_session(session_id)
        resolved_mode = await self._set_mode(session, mode_id)
        if resolved_mode is None:
            raise RequestError.invalid_request({"modeId": mode_id})
        self._sync_bridge_metadata(session)
        await self._drain_bridge_updates(client=self._client, session=session)
        session.updated_at = utc_now()
        self._store.save(session)
        return SetSessionModeResponse()

    async def set_config_option(
        self,
        config_id: str,
        session_id: str,
        value: str | bool,
        **kwargs: Any,
    ) -> SetSessionConfigOptionResponse | None:
        del kwargs
        session = self._require_session(session_id)
        if config_id == "model":
            if not isinstance(value, str) or await self._set_model(session, value) is None:
                raise RequestError.invalid_request({"modelId": value})
        elif config_id == "mode":
            if not isinstance(value, str) or await self._set_mode(session, value) is None:
                raise RequestError.invalid_request({"modeId": value})
        elif config_id == "plan_generation_type":
            if (
                not isinstance(value, str)
                or not self._native_plan_runtime.supports_plan_generation_selection()
                or value not in {"structured", "tools"}
            ):
                raise RequestError.invalid_request({"planGenerationType": value})
            session.config_values[config_id] = value
        else:
            session.config_values[config_id] = value
            provider_options = await self._await_maybe(
                self._bridge_manager.set_config_option(session, config_id, value),
            )
            if provider_options is not None:
                self._sync_bridge_metadata(session)
                await self._drain_bridge_updates(client=self._client, session=session)
                session.updated_at = utc_now()
                self._store.save(session)
                return SetSessionConfigOptionResponse(
                    config_options=await self._config_options(session) or [],
                )
        self._sync_bridge_metadata(session)
        await self._drain_bridge_updates(client=self._client, session=session)
        session.updated_at = utc_now()
        self._store.save(session)
        return SetSessionConfigOptionResponse(
            config_options=await self._config_options(session) or [],
        )

    async def set_session_model(
        self,
        model_id: str,
        session_id: str,
    ) -> SetSessionConfigOptionResponse | None:
        """Compatibility helper that maps model selection to ACP config options."""
        return await self.set_config_option("model", session_id, model_id)

    async def prompt(
        self,
        session_id: str,
        prompt: list[AgentPromptBlock],
        **kwargs: Any,
    ) -> PromptResponse:
        async with self._prompt_lock(session_id):
            if session_id in self._closing_sessions:
                raise RequestError.invalid_params({"sessionId": session_id})
            return await self._prompt_locked(session_id, prompt, **kwargs)

    async def _prompt_locked(
        self,
        session_id: str,
        prompt: list[AgentPromptBlock],
        **kwargs: Any,
    ) -> PromptResponse:
        del kwargs
        current_task = cast("asyncio.Task[Any]", asyncio.current_task())
        self._active_prompt_tasks[session_id] = current_task
        try:
            return await self._execute_prompt(
                prompt=prompt,
                session_id=session_id,
                message_id=uuid4().hex,
            )
        except asyncio.CancelledError:
            if session_id not in self._cancelled_sessions:
                raise
            current_task.uncancel()
            self._cancelled_sessions.discard(session_id)
            return PromptResponse(stop_reason="cancelled")
        finally:
            active_task = self._active_prompt_tasks.get(session_id)
            if active_task is current_task:
                self._active_prompt_tasks.pop(session_id, None)

    async def _execute_prompt(
        self,
        *,
        prompt: list[AgentPromptBlock],
        session_id: str,
        message_id: str | None,
    ) -> PromptResponse:
        session = self._require_session(session_id)
        client = self._require_client()
        self._sync_bridge_metadata(session)
        graph = await self._graph_source.get_graph(session)
        graph = self._ensure_checkpointer(graph)
        slash_response = await self._maybe_handle_slash_prompt(
            session=session,
            graph=graph,
            prompt=prompt,
            acknowledged_message_id=message_id,
        )
        if slash_response is not None:
            return slash_response
        await self._drain_bridge_updates(client=client, session=session)
        await self._emit_user_prompt(
            client=client,
            session=session,
            prompt=prompt,
            message_id=message_id,
        )
        active_tool_calls: dict[str, dict[str, Any]] = {}
        tool_call_accumulator: dict[int, dict[str, str | int | None]] = {}
        resume_value: dict[str, Any] | None = None
        config = {"configurable": {"thread_id": session.session_id}}

        with _bind_native_plan_context(self._native_plan_runtime, session):
            while True:
                if session.session_id in self._cancelled_sessions:
                    self._cancelled_sessions.discard(session.session_id)
                    return PromptResponse(stop_reason="cancelled")

                stream_input: Command | dict[str, Any]
                if resume_value is not None:
                    stream_input = Command(resume=resume_value)
                else:
                    stream_input = {
                        "messages": [
                            {
                                "role": "user",
                                "content": prompt_to_langchain_content(prompt),
                            },
                        ],
                    }

                pending_interrupts: list[Any] = []
                async with aclosing(
                    graph.astream(
                        stream_input,
                        config=config,
                        stream_mode=["messages", "updates"],
                        subgraphs=True,
                    )
                ) as stream:
                    async for stream_chunk in stream:
                        expected_len = 3
                        if not isinstance(stream_chunk, tuple) or len(stream_chunk) != expected_len:
                            continue
                        _namespace, stream_mode, data = stream_chunk

                        if session.session_id in self._cancelled_sessions:
                            self._cancelled_sessions.discard(session.session_id)
                            return PromptResponse(stop_reason="cancelled")

                        if stream_mode == "updates":
                            if isinstance(data, dict) and "__interrupt__" in data:
                                interrupts = data["__interrupt__"]
                                if not isinstance(interrupts, tuple | list):
                                    raise RequestError.invalid_request({"interrupts": interrupts})
                                pending_interrupts.extend(interrupts)
                                continue
                            await self._handle_update_payload(
                                client=client,
                                session=session,
                                payload=data,
                            )
                            await self._drain_bridge_updates(client=client, session=session)
                            continue

                        message_chunk, _metadata = data
                        await self._process_message_chunk(
                            client=client,
                            session=session,
                            message_chunk=message_chunk,
                            active_tool_calls=active_tool_calls,
                            tool_call_accumulator=tool_call_accumulator,
                        )
                        await self._drain_bridge_updates(client=client, session=session)

                # Interrupt checkpoints are committed when the graph stream finishes.
                # Resolve approvals only after that commit, before starting a resume stream.
                if pending_interrupts:
                    resume_value = await self._resolve_resume_value(
                        client=client,
                        session=session,
                        interrupts=pending_interrupts,
                    )
                    continue
                await self._drain_bridge_updates(client=client, session=session)
                return PromptResponse(stop_reason="end_turn")

    async def fork_session(
        self,
        session_id: str,
        cwd: str,
        cursor_id: str | None = None,
        additional_directories: list[str] | None = None,
        mcp_servers: Sequence[HttpMcpServer | SseMcpServer | AcpMcpServer | McpServerStdio]
        | None = None,
        system_prompt: SystemPrompt | None = None,
        config_options: list[InitialSessionConfigOption1 | InitialSessionConfigOption2]
        | None = None,
        **kwargs: Any,
    ) -> ForkSessionResponse:
        del kwargs
        if cursor_id is not None or config_options:
            raise RequestError.invalid_params({"reason": "fork_options_not_supported"})
        validate_system_prompt(system_prompt, allowed=self._config.allow_system_prompt)
        original = self._require_session(session_id)
        new_session_id = str(uuid4())
        forked = self._store.fork(session_id, new_session_id=new_session_id, cwd=Path(cwd))
        if forked is None:
            raise RequestError.resource_not_found(f"session:{session_id}")
        forked = self._bind_session_client(forked)
        if system_prompt is not None:
            forked.system_prompt = system_prompt.model_copy(deep=True)
        try:
            await self._session_lifecycle.fork_checkpoint(original, forked)
        except BaseException:
            self._store.delete(new_session_id)
            await self._checkpointer.adelete_thread(new_session_id)
            raise
        forked.additional_directories = self._normalize_additional_directories(
            additional_directories,
        )
        self._update_session_mcp_servers(forked, mcp_servers)
        self._sync_bridge_metadata(forked)
        self._store.save(forked)
        await self._emit_available_commands(session=forked)
        return ForkSessionResponse(
            session_id=new_session_id,
            config_options=await self._config_options(forked),
            modes=await self._mode_state(forked),
        )

    async def resume_session(
        self,
        session_id: str,
        cwd: str,
        additional_directories: list[str] | None = None,
        mcp_servers: Sequence[HttpMcpServer | SseMcpServer | AcpMcpServer | McpServerStdio]
        | None = None,
        system_prompt: SystemPrompt | None = None,
        config_options: list[InitialSessionConfigOption1 | InitialSessionConfigOption2]
        | None = None,
        **kwargs: Any,
    ) -> ResumeSessionResponse:
        del kwargs
        if config_options:
            raise RequestError.invalid_params({"reason": "initial_config_options_not_supported"})
        validate_system_prompt(system_prompt, allowed=self._config.allow_system_prompt)
        session = self._require_session(session_id)
        if system_prompt is not None:
            session.system_prompt = system_prompt.model_copy(deep=True)
        session.cwd = Path(cwd)
        session.additional_directories = self._normalize_additional_directories(
            additional_directories,
        )
        self._update_session_mcp_servers(session, mcp_servers)
        self._sync_bridge_metadata(session)
        await self._protocol_features.replay_children(session)
        await self._replay_transcript(session)
        await self._drain_bridge_updates(client=self._client, session=session)
        await self._emit_available_commands(session=session)
        session.updated_at = utc_now()
        self._store.save(session)
        return ResumeSessionResponse(
            config_options=await self._config_options(session),
            modes=await self._mode_state(session),
        )

    async def close_session(self, session_id: str, **kwargs: Any) -> CloseSessionResponse | None:
        del kwargs
        await self._session_lifecycle.close(session_id)
        return CloseSessionResponse()

    async def delete_session(self, session_id: str, **kwargs: Any) -> DeleteSessionResponse:
        del kwargs
        await self._session_lifecycle.close(session_id, delete_history=True)
        return DeleteSessionResponse()

    async def cancel(self, session_id: str, **kwargs: Any) -> None:
        del kwargs
        session = self._store.get(session_id)
        if session is not None and self._protocol_features.is_child(session):
            raise RequestError.invalid_request({"reason": "subagent_session_is_read_only"})
        self._cancelled_sessions.add(session_id)
        active_task = self._active_prompt_tasks.get(session_id)
        if active_task is not None:
            active_task.cancel()

    async def authenticate(self, method_id: str, **kwargs: Any) -> None:
        del method_id, kwargs

    async def ext_method(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        del params
        raise RequestError.method_not_found(method)

    async def ext_notification(self, method: str, params: dict[str, Any]) -> None:
        del params
        raise RequestError.method_not_found(method)

    def on_connect(self, conn: AcpClient) -> None:
        self._client = conn

    async def _maybe_handle_slash_prompt(
        self,
        *,
        session: AcpSessionContext,
        graph: Any,
        prompt: list[AgentPromptBlock],
        acknowledged_message_id: str | None,
    ) -> PromptResponse | None:
        prompt_text = self._prompt_text(prompt)
        if prompt_text is None:
            return None
        slash_command = parse_slash_command(prompt_text)
        if slash_command is None:
            return None
        builtin_text = await self._handle_builtin_slash_command(
            session=session,
            graph=graph,
            command_name=slash_command.name,
            argument=slash_command.argument,
        )
        if builtin_text is not None:
            await self._emit_agent_text(
                client=self._require_client(),
                session=session,
                text=builtin_text,
                message_id=acknowledged_message_id,
            )
            await self._emit_available_commands(session=session, graph=graph)
            return PromptResponse(
                stop_reason="end_turn",
            )
        slash_provider = self._config.slash_command_provider
        if slash_provider is None:
            return None
        result = await self._await_maybe(
            slash_provider.handle_command(
                SlashCommandRequest(
                    name=slash_command.name,
                    argument=slash_command.argument,
                    raw_prompt=prompt_text,
                    session=session,
                    graph=graph,
                ),
            ),
        )
        if result is None or not result.handled:
            return None
        return await self._emit_custom_slash_command_response(
            session=session,
            graph=graph,
            result=result,
            acknowledged_message_id=acknowledged_message_id,
        )

    def _prompt_text(self, prompt: list[AgentPromptBlock]) -> str | None:
        parts: list[str] = []
        for block in prompt:
            if isinstance(block, TextContentBlock):
                parts.append(block.text)
        if not parts:
            return None
        return "\n".join(parts)

    async def _handle_builtin_slash_command(
        self,
        *,
        session: AcpSessionContext,
        graph: Any,
        command_name: str,
        argument: str | None,
    ) -> str | None:
        mode_state = await self._mode_state(session)
        if mode_state is not None:
            for mode in mode_state.available_modes:
                if mode.id.strip().lower() != command_name:
                    continue
                resolved_mode = await self._set_mode(session, mode.id)
                if resolved_mode is None:
                    return "Mode is unavailable or invalid"
                current_mode_id = resolved_mode.current_mode_id
                if current_mode_id is None:
                    return "Mode is unavailable or invalid"
                await self._emit_update(
                    client=self._require_client(),
                    session=session,
                    update=CurrentModeUpdate(
                        current_mode_id=current_mode_id,
                        session_update="current_mode_update",
                    ),
                )
                await self._emit_config_option_update(session)
                return render_mode_message(current_mode_id)
        if command_name == MODEL_COMMAND_NAME:
            if argument is None:
                return render_model_message(session.session_model_id)
            resolved_model = await self._set_model(session, argument)
            if resolved_model is None:
                return "Model is unavailable or invalid"
            await self._emit_config_option_update(session)
            return render_model_message(resolved_model.current_model_id)
        if command_name == TOOLS_COMMAND_NAME:
            return render_tool_listing(list_graph_tools(graph))
        if command_name == MCP_SERVERS_COMMAND_NAME:
            return render_mcp_server_listing(extract_session_mcp_servers(session))
        return None

    async def _emit_custom_slash_command_response(
        self,
        *,
        session: AcpSessionContext,
        graph: Any,
        result: SlashCommandResult,
        acknowledged_message_id: str | None,
    ) -> PromptResponse:
        client = self._require_client()
        if result.text is not None:
            await self._emit_agent_text(
                client=client,
                session=session,
                text=result.text,
                message_id=acknowledged_message_id,
            )
        for update in result.updates:
            await self._emit_update(client=client, session=session, update=update)
        if result.refresh_session_surface:
            await self._emit_available_commands(session=session, graph=graph)
        return PromptResponse(
            stop_reason=result.stop_reason,
        )

    async def _emit_available_commands(
        self,
        *,
        session: AcpSessionContext,
        graph: Any | None = None,
    ) -> None:
        client = self._client
        if client is None:
            return
        active_graph = graph
        if active_graph is None:
            active_graph = self._ensure_checkpointer(await self._graph_source.get_graph(session))
        available_commands = await self._available_commands(session=session, graph=active_graph)
        await client.session_update(
            session_id=session.session_id,
            update=AvailableCommandsUpdate(
                session_update="available_commands_update",
                available_commands=available_commands,
            ),
        )

    async def _available_commands(
        self,
        *,
        session: AcpSessionContext,
        graph: Any,
    ) -> list[Any]:
        mode_state = await self._mode_state(session)
        config_options = await self._config_options(session)
        custom_commands = None
        if self._config.slash_command_provider is not None:
            custom_commands = await self._await_maybe(
                self._config.slash_command_provider.available_commands(session, graph),
            )
        return build_available_commands(
            mode_state=mode_state,
            model_selection_enabled=any(option.id == "model" for option in config_options or []),
            custom_commands=custom_commands,
        )

    async def _emit_user_prompt(
        self,
        *,
        client: AcpClient,
        session: AcpSessionContext,
        prompt: list[AgentPromptBlock],
        message_id: str | None,
    ) -> None:
        for block in prompt:
            update = UserMessageChunk(
                session_update="user_message_chunk",
                content=block,
                message_id=message_id,
            )
            await self._emit_update(client=client, session=session, update=update)
        if session.title is None:
            title = self._derive_title(prompt)
            if title is not None:
                session.title = title
                await self._emit_update(
                    client=client,
                    session=session,
                    update=SessionInfoUpdate(
                        session_update="session_info_update",
                        title=title,
                        updated_at=utc_now().isoformat(),
                    ),
                )

    async def _process_message_chunk(
        self,
        *,
        client: AcpClient,
        session: AcpSessionContext,
        message_chunk: Any,
        active_tool_calls: dict[str, dict[str, Any]],
        tool_call_accumulator: dict[int, dict[str, str | int | None]],
    ) -> None:
        if isinstance(message_chunk, str):
            if message_chunk:
                await self._emit_agent_text(client=client, session=session, text=message_chunk)
            return

        if isinstance(message_chunk, ToolMessage):
            await self._handle_tool_message(
                client=client,
                session=session,
                message_chunk=message_chunk,
                active_tool_calls=active_tool_calls,
                tool_call_accumulator=tool_call_accumulator,
            )
            return

        if isinstance(message_chunk, AIMessageChunk):
            await self._process_tool_call_chunks(
                client=client,
                session=session,
                message_chunk=message_chunk,
                active_tool_calls=active_tool_calls,
                tool_call_accumulator=tool_call_accumulator,
            )
            for block in message_chunk.content_blocks:
                if block.get("type") == "reasoning":
                    reasoning = block.get("reasoning")
                    if isinstance(reasoning, str) and reasoning:
                        await self._emit_update(
                            client=client,
                            session=session,
                            update=AgentThoughtChunk(content=TextContentBlock(text=reasoning)),
                        )
            text = message_text(message_chunk.content)
            if text:
                await self._emit_agent_text(client=client, session=session, text=text)
            return

        content = getattr(message_chunk, "content", None)
        text = message_text(content)
        if text:
            await self._emit_agent_text(client=client, session=session, text=text)

    async def _process_tool_call_chunks(
        self,
        *,
        client: AcpClient,
        session: AcpSessionContext,
        message_chunk: AIMessageChunk,
        active_tool_calls: dict[str, dict[str, Any]],
        tool_call_accumulator: dict[int, dict[str, str | int | None]],
    ) -> None:
        for fallback_index, chunk in enumerate(message_chunk.tool_call_chunks):
            if not isinstance(chunk, dict):
                continue
            index = chunk.get("index")
            if not isinstance(index, int):
                index = fallback_index
            state = tool_call_accumulator.setdefault(index, {"args": "", "id": None, "name": None})
            tool_call_id = chunk.get("id")
            tool_name = chunk.get("name")
            args_fragment = chunk.get("args")
            if isinstance(tool_call_id, str):
                state["id"] = tool_call_id
            if isinstance(tool_name, str):
                state["name"] = tool_name
            if isinstance(args_fragment, str):
                state["args"] = f"{cast('str', state['args'])}{args_fragment}"
            resolved_id = cast("str | None", state["id"])
            resolved_name = cast("str | None", state["name"])
            if resolved_id is None or resolved_name is None or resolved_id in active_tool_calls:
                continue
            raw_input = self._try_parse_json_object(cast("str", state["args"]))
            if raw_input is None:
                continue
            update = build_tool_start_update(
                tool_call_id=resolved_id,
                tool_name=resolved_name,
                classifier=self._tool_classifier,
                raw_input=raw_input,
                cwd=session.cwd,
                projection_map=self._projection_map,
            )
            active_tool_calls[resolved_id] = {
                "tool_name": resolved_name,
                "raw_input": raw_input,
            }
            tool_call_accumulator.pop(index, None)
            await self._emit_update(client=client, session=session, update=update)

    async def _handle_tool_message(
        self,
        *,
        client: AcpClient,
        session: AcpSessionContext,
        message_chunk: ToolMessage,
        active_tool_calls: dict[str, dict[str, Any]],
        tool_call_accumulator: dict[int, dict[str, str | int | None]] | None = None,
    ) -> None:
        tool_call_id = getattr(message_chunk, "tool_call_id", None)
        if not isinstance(tool_call_id, str):
            return
        active_tool = active_tool_calls.get(tool_call_id)
        if active_tool is None:
            pending_index: int | None = None
            pending_state: dict[str, str | int | None] | None = None
            for index, state in (tool_call_accumulator or {}).items():
                if state["id"] == tool_call_id:
                    pending_index = index
                    pending_state = state
                    break
            pending_name = pending_state["name"] if pending_state is not None else None
            message_name = getattr(message_chunk, "name", None)
            tool_name = (
                pending_name
                if isinstance(pending_name, str) and pending_name
                else (message_name if isinstance(message_name, str) and message_name else "tool")
            )
            pending_args = pending_state["args"] if pending_state is not None else ""
            raw_input = (
                self._try_parse_json_object(pending_args)
                if isinstance(pending_args, str) and pending_args
                else {}
            )
            active_tool = {
                "tool_name": tool_name,
                "raw_input": raw_input,
            }
            active_tool_calls[tool_call_id] = active_tool
            if pending_index is not None and tool_call_accumulator is not None:
                tool_call_accumulator.pop(pending_index, None)
            await self._emit_update(
                client=client,
                session=session,
                update=build_tool_start_update(
                    tool_call_id=tool_call_id,
                    tool_name=tool_name,
                    classifier=self._tool_classifier,
                    raw_input=raw_input,
                    cwd=session.cwd,
                    projection_map=self._projection_map,
                ),
            )
        tool_name_value = active_tool.get("tool_name")
        tool_name = tool_name_value if isinstance(tool_name_value, str) else "tool"
        raw_input = active_tool.get("raw_input")
        raw_output = self._projectable_raw_output(message_chunk.content)
        serialized_output = self._config.output_serializer.serialize(raw_output)
        update = build_tool_progress_update(
            tool_call_id=tool_call_id,
            tool_name=tool_name,
            classifier=self._tool_classifier,
            raw_input=raw_input,
            raw_output=raw_output,
            serialized_output=serialized_output,
            cwd=session.cwd,
            projection_map=self._projection_map,
            status=(
                "completed" if getattr(message_chunk, "status", "success") != "error" else "failed"
            ),
        )
        child_content = await self._protocol_features.project_subagent(
            session,
            message_chunk,
            tool_name=tool_name,
            raw_input=raw_input,
        )
        if child_content is not None:
            update.content = [*(update.content or []), child_content]
        await self._emit_update(client=client, session=session, update=update)
        active_tool_calls.pop(tool_call_id, None)

    async def _handle_update_payload(
        self,
        *,
        client: AcpClient,
        session: AcpSessionContext,
        payload: Any,
    ) -> list[dict[str, Any]] | None:
        if not isinstance(payload, dict):
            return None
        await self._protocol_features.project_compaction(session, payload)
        if "__interrupt__" in payload:
            interrupts = payload.get("__interrupt__")
            if not isinstance(interrupts, tuple | list):
                raise RequestError.invalid_request({"interrupts": interrupts})
            return await self._resolve_interrupts(
                client=client,
                session=session,
                interrupts=list(interrupts),
            )
        structured_plan = self._structured_plan_from_payload(payload)
        if (
            structured_plan is not None
            and self._native_plan_runtime.requires_structured_plan_output(session)
        ):
            await self._native_plan_runtime.persist_native_plan_state(
                session,
                entries=structured_plan.plan_entries,
                plan_markdown=structured_plan.plan_md,
            )
        await self._emit_projected_events(client=client, session=session, payload=payload)
        for update in payload.values():
            plan_entries = self._bridge_manager.extract_plan_entries(cast("JsonValue", update))
            if plan_entries is not None:
                await self._emit_plan_update(client=client, session=session, entries=plan_entries)
        return None

    async def _emit_projected_events(
        self,
        *,
        client: AcpClient,
        session: AcpSessionContext,
        payload: dict[str, Any],
    ) -> None:
        if self._event_projection_map is None:
            return
        candidates: list[JsonValue] = [cast("JsonValue", payload)]
        seen_ids: set[int] = {id(payload)}
        for value in payload.values():
            if isinstance(value, dict) and id(value) not in seen_ids:
                candidates.append(cast("JsonValue", value))
                seen_ids.add(id(value))
        for candidate in candidates:
            projected_updates = self._event_projection_map.project_event_payload(candidate)
            if projected_updates is None:
                continue
            for projected_update in projected_updates:
                await self._emit_update(client=client, session=session, update=projected_update)

    async def _resolve_resume_value(
        self,
        *,
        client: AcpClient,
        session: AcpSessionContext,
        interrupts: list[Any],
    ) -> dict[str, Any]:
        if not all(isinstance(getattr(item, "id", None), str) for item in interrupts):
            return {
                "decisions": await self._resolve_interrupts(
                    client=client,
                    session=session,
                    interrupts=interrupts,
                )
            }
        # Subgraphs propagate the same interrupt to parent streams. Parallel
        # interrupts instead need separate resume values keyed by their actual IDs.
        by_id = {item.id: item for item in interrupts}
        values: dict[str, Any] = {}
        for interrupt_id, item in by_id.items():
            values[interrupt_id] = {
                "decisions": await self._resolve_interrupts(
                    client=client,
                    session=session,
                    interrupts=[item],
                )
            }
        return values

    async def _resolve_interrupts(
        self,
        *,
        client: AcpClient,
        session: AcpSessionContext,
        interrupts: list[Any],
    ) -> list[dict[str, Any]]:
        if self._approval_bridge is None:
            raise RequestError.invalid_request({"reason": "No approval bridge is configured."})
        decisions: list[dict[str, Any]] = []
        for interrupt in interrupts:
            interrupt_value = getattr(interrupt, "value", interrupt)
            if not isinstance(interrupt_value, dict):
                raise RequestError.invalid_request({"interrupt_value": interrupt_value})
            action_requests = interrupt_value.get("action_requests")
            review_configs = interrupt_value.get("review_configs")
            if not isinstance(action_requests, list) or not isinstance(review_configs, list):
                raise RequestError.invalid_request({"interrupt_value": interrupt_value})
            if supports_projection_aware_approval_bridge(self._approval_bridge):
                resolution = await self._approval_bridge.resolve_action_requests(
                    client=client,
                    session=session,
                    action_requests=cast("list[dict[str, Any]]", action_requests),
                    review_configs=cast("list[dict[str, Any]]", review_configs),
                    classifier=self._tool_classifier,
                    projection_map=self._projection_map,
                )
            else:
                resolution = await self._approval_bridge.resolve_action_requests(
                    client=client,
                    session=session,
                    action_requests=cast("list[dict[str, Any]]", action_requests),
                    review_configs=cast("list[dict[str, Any]]", review_configs),
                    classifier=self._tool_classifier,
                )
            if resolution.cancelled:
                raise RequestError.invalid_request({"reason": "Prompt cancelled during approval."})
            decisions.extend(resolution.decisions)
        return decisions

    async def _emit_plan_update(
        self,
        *,
        client: AcpClient | None,
        session: AcpSessionContext,
        entries: list[PlanEntry] | None,
        persist_native: bool = True,
    ) -> None:
        if client is None:
            return
        if persist_native and self._native_plan_runtime.supports_native_plan_state(session):
            if entries is None:
                return
            await self._native_plan_runtime.persist_native_plan_state(
                session,
                entries=entries,
                plan_markdown=session.plan_markdown,
            )
            return
        if entries is not None:
            session.plan_entries = [
                entry.model_dump(mode="json", exclude_none=True) for entry in entries
            ]
        use_content_updates = (
            self._config.plan_update_mode != "full" and session.supports_plan_content_updates()
        )
        if not use_content_updates:
            if entries is None:
                return
            update = AgentPlanUpdate(session_update="plan", entries=entries)
        elif entries is None:
            if session.active_plan_id is None:
                return
            update = AgentPlanRemovedUpdate(
                session_update="plan_removed", plan_id=session.active_plan_id
            )
            session.active_plan_id = None
        else:
            plan_id = self._config.plan_id
            update = AgentPlanContentUpdate(
                session_update="plan_update",
                plan=(
                    PlanUpdateMarkdown(
                        plan_id=plan_id,
                        content=session.plan_markdown,
                        path=self._config.plan_markdown_path,
                    )
                    if self._config.plan_update_mode in {"markdown", "auto"}
                    and session.plan_markdown is not None
                    else PlanUpdateItems(plan_id=plan_id, entries=entries)
                ),
            )
            session.active_plan_id = plan_id
        await self._emit_update(client=client, session=session, update=update)

    async def _emit_agent_text(
        self,
        *,
        client: AcpClient,
        session: AcpSessionContext,
        text: str,
        message_id: str | None = None,
    ) -> None:
        if not text:
            return
        await self._emit_update(
            client=client,
            session=session,
            update=AgentMessageChunk(
                session_update="agent_message_chunk",
                content=TextContentBlock(type="text", text=text),
                message_id=message_id,
            ),
        )

    async def _emit_update(
        self,
        *,
        client: AcpClient,
        session: AcpSessionContext,
        update: Any,
    ) -> None:
        capabilities = session.client_capabilities
        if isinstance(update, SessionUpdateNotice):
            if (
                capabilities is None
                or capabilities.session is None
                or capabilities.session.notices is None
            ):
                return
            await client.session_update(session_id=session.session_id, update=update)
            return
        if isinstance(
            update, SessionUpdateCompactionUpdate | SessionUpdateCompactionSummaryChunk
        ) and (
            capabilities is None
            or capabilities.session is None
            or capabilities.session.compaction is None
        ):
            return
        await client.session_update(session_id=session.session_id, update=update)
        if isinstance(
            update,
            AgentMessageChunk
            | AgentThoughtChunk
            | AgentPlanUpdate
            | SessionInfoUpdate
            | SessionUpdateCompactionUpdate
            | SessionUpdateCompactionSummaryChunk
            | ToolCallProgress
            | ToolCallStart
            | UserMessageChunk,
        ):
            session.transcript.append(StoredSessionUpdate.from_update(update))
        session.updated_at = utc_now()
        self._store.save(session)

    async def _replay_transcript(self, session: AcpSessionContext) -> None:
        if not self._config.replay_history_on_load or self._client is None:
            return
        capabilities = session.client_capabilities
        supports_subagents = capabilities is not None and capabilities.subagents is not None
        for stored_update in session.transcript:
            if stored_update.kind in {"compaction_update", "compaction_summary_chunk"} and (
                capabilities is None
                or capabilities.session is None
                or capabilities.session.compaction is None
            ):
                continue
            update = stored_update.to_update()
            if (
                isinstance(update, ToolCallStart | ToolCallProgress)
                and not supports_subagents
                and update.content is not None
            ):
                update = update.model_copy(
                    update={
                        "content": [
                            content
                            for content in update.content
                            if not isinstance(content, ToolCallContentSession)
                        ]
                    }
                )
            await self._client.session_update(
                session_id=session.session_id,
                update=update,
            )

    def _parse_json_object(self, value: str) -> dict[str, Any]:
        return self._try_parse_json_object(value) or {}

    def _try_parse_json_object(self, value: str) -> dict[str, Any] | None:
        if not value:
            return None
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return None
        return parsed if isinstance(parsed, dict) else None

    def _projectable_raw_output(self, value: Any) -> Any:
        if not isinstance(value, str):
            return value
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return value
        return parsed

    async def _config_options(self, session: AcpSessionContext) -> list[ConfigOption] | None:
        if not session.supports_config_options():
            return None
        options: list[ConfigOption] = []
        mode_state = await self._resolved_mode_selection_state(session)
        if mode_state is not None and mode_state.enable_config_option:
            current_mode_id = mode_state.current_mode_id
            if current_mode_id is not None:
                options.append(
                    SessionConfigOptionSelect(
                        id="mode",
                        name=mode_state.config_option_name,
                        type="select",
                        current_value=current_mode_id,
                        options=[
                            SessionConfigSelectOption(name=mode.name, value=mode.id)
                            for mode in mode_state.modes
                        ],
                    ),
                )
        model_state = await self._resolved_model_selection_state(session)
        if model_state is not None and model_state.enable_config_option:
            current_model_id = model_state.current_model_id
            if current_model_id is not None:
                options.append(
                    SessionConfigOptionSelect(
                        id="model",
                        name=model_state.config_option_name,
                        type="select",
                        current_value=current_model_id,
                        options=[
                            SessionConfigSelectOption(name=model.name, value=model.model_id)
                            for model in model_state.available_models
                        ],
                    ),
                )
        bridge_options = await self._await_maybe(self._bridge_manager.get_config_options(session))
        if bridge_options is not None:
            options.extend(bridge_options)
        options.extend(await self._native_plan_runtime.config_options(session))
        if not session.supports_boolean_config_options():
            options = [
                option for option in options if not isinstance(option, SessionConfigOptionBoolean)
            ]
        return options

    async def _emit_config_option_update(self, session: AcpSessionContext) -> None:
        config_options = await self._config_options(session)
        if config_options is None:
            return
        await self._emit_update(
            client=self._require_client(),
            session=session,
            update=ConfigOptionUpdate(
                session_update="config_option_update",
                config_options=config_options,
            ),
        )

    async def _mode_state(self, session: AcpSessionContext) -> SessionModeState | None:
        mode_state = await self._resolved_mode_selection_state(session)
        if mode_state is None or mode_state.current_mode_id is None:
            return None
        return SessionModeState(
            available_modes=list(mode_state.modes),
            current_mode_id=mode_state.current_mode_id,
        )

    def _default_model_id(self) -> str | None:
        if self._config.default_model_id is not None:
            return self._config.default_model_id
        if self._config.available_models:
            return self._config.available_models[0].model_id
        return None

    def _default_mode_id(self) -> str | None:
        if self._config.default_mode_id is not None:
            return self._config.default_mode_id
        if self._config.available_modes:
            return self._config.available_modes[0].id
        return None

    def _model_exists(self, model_id: str) -> bool:
        return any(model.model_id == model_id for model in self._config.available_models)

    def _mode_exists(self, mode_id: str) -> bool:
        return any(mode.id == mode_id for mode in self._config.available_modes)

    def _require_session(self, session_id: str) -> AcpSessionContext:
        session = self._store.get(session_id)
        if session is None:
            raise RequestError.resource_not_found(f"session:{session_id}")
        if self._protocol_features.is_child(session):
            raise RequestError.invalid_params({"reason": "child_session_operation_not_supported"})
        return self._bind_session_client(session)

    def _bind_session_client(self, session: AcpSessionContext) -> AcpSessionContext:
        session.client = self._client
        session.client_capabilities = self._client_capabilities

        async def emit(update: SessionTranscriptUpdate) -> None:
            await self._emit_update(client=self._require_client(), session=session, update=update)

        session._update_emitter = emit
        return session

    def _require_client(self) -> AcpClient:
        if self._client is None:
            raise RequestError.invalid_request({"reason": "No ACP client is connected."})
        return self._client

    def _serialize_mcp_servers(
        self,
        mcp_servers: Sequence[HttpMcpServer | SseMcpServer | AcpMcpServer | McpServerStdio] | None,
    ) -> list[dict[str, JsonValue]]:
        if mcp_servers is None:
            return []
        return [
            cast(
                "dict[str, JsonValue]",
                server.model_dump(mode="json", by_alias=True, exclude_none=True),
            )
            for server in mcp_servers
        ]

    def _update_session_mcp_servers(
        self,
        session: AcpSessionContext,
        mcp_servers: Sequence[HttpMcpServer | SseMcpServer | AcpMcpServer | McpServerStdio] | None,
    ) -> None:
        if mcp_servers is None:
            return
        session.mcp_servers = self._serialize_mcp_servers(mcp_servers)

    def _normalize_additional_directories(
        self,
        directories: list[str] | None,
    ) -> tuple[Path, ...]:
        normalized: list[Path] = []
        for directory in directories or []:
            path = Path(directory).expanduser()
            if not path.is_absolute():
                raise RequestError.invalid_params({"additionalDirectories": directories})
            normalized.append(path.resolve(strict=False))
        return tuple(normalized)

    def _derive_title(self, prompt: Iterable[AgentPromptBlock]) -> str | None:
        for block in prompt:
            if isinstance(block, TextContentBlock):
                text = block.text.strip()
                if not text:
                    continue
                return text[:80]
        return None

    def _ensure_checkpointer(self, graph: Any) -> Any:
        if getattr(graph, "checkpointer", None) is not None:
            return graph
        builder = getattr(graph, "builder", None)
        if builder is None or not hasattr(builder, "compile"):
            return graph
        return builder.compile(checkpointer=self._checkpointer, name=getattr(graph, "name", None))

    async def _resolved_model_selection_state(
        self,
        session: AcpSessionContext,
    ) -> ModelSelectionState | None:
        return await self._await_maybe(self._bridge_manager.get_model_state(session))

    async def _model_state(self, session: AcpSessionContext) -> ModelSelectionState | None:
        """Compatibility alias for integrations that inspected model selection state directly."""
        return await self._resolved_model_selection_state(session)

    async def _resolved_mode_selection_state(self, session: AcpSessionContext) -> ModeState | None:
        return await self._await_maybe(self._bridge_manager.get_mode_state(session))

    async def _initial_model_id(self, session: AcpSessionContext) -> str | None:
        model_state = await self._resolved_model_selection_state(session)
        if model_state is None:
            return session.session_model_id
        return model_state.current_model_id

    async def _initial_mode_id(self, session: AcpSessionContext) -> str | None:
        mode_state = await self._resolved_mode_selection_state(session)
        if mode_state is None:
            return session.session_mode_id
        return mode_state.current_mode_id

    async def _set_model(
        self,
        session: AcpSessionContext,
        model_id: str,
    ) -> ModelSelectionState | None:
        return await self._await_maybe(self._bridge_manager.set_model(session, model_id))

    async def _set_mode(self, session: AcpSessionContext, mode_id: str) -> ModeState | None:
        return await self._await_maybe(self._bridge_manager.set_mode(session, mode_id))

    async def _await_maybe(self, value: Any) -> Any:
        if isawaitable(value):
            return await value
        return value

    def _structured_plan_from_payload(self, payload: dict[str, Any]) -> TaskPlan | None:
        for value in payload.values():
            task_plan = self._task_plan_from_value(value)
            if task_plan is not None:
                return task_plan
        return None

    def _task_plan_from_value(self, value: Any) -> TaskPlan | None:
        if isinstance(value, TaskPlan):
            return value
        if not isinstance(value, dict):
            return None
        structured_response = value.get("structured_response")
        if isinstance(structured_response, BaseModel):
            candidate: Any = structured_response.model_dump(mode="python")
        else:
            candidate = structured_response
        if candidate is None:
            return None
        try:
            return TaskPlan.model_validate(candidate)
        except ValidationError:
            return None

    def _sync_bridge_metadata(self, session: AcpSessionContext) -> None:
        metadata = dict(session.metadata)
        for metadata_key in self._bridge_manager.metadata_keys:
            metadata.pop(metadata_key, None)
        metadata.update(self._bridge_manager.get_metadata_sections(session))
        session.metadata = metadata

    async def _drain_bridge_updates(
        self,
        *,
        client: AcpClient | None,
        session: AcpSessionContext,
    ) -> None:
        if client is None:
            return
        while True:
            bridge_updates = self._bridge_manager.drain_updates(session)
            if not bridge_updates:
                return
            for update in bridge_updates:
                await self._emit_update(client=client, session=session, update=update)
