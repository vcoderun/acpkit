from __future__ import annotations as _annotations

import hashlib
from typing import TYPE_CHECKING, Any
from uuid import NAMESPACE_URL, uuid5

from acp.exceptions import RequestError
from acp.schema import (
    AgentMessageChunk,
    SessionUpdateSubagentUpdate,
    TextContentBlock,
    ToolCallContentSession,
    UserMessageChunk,
)
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage

from ..projection import build_tool_progress_update, build_tool_start_update
from ..session.state import AcpSessionContext, StoredSessionUpdate, utc_now
from ._prompt_conversion import message_text

if TYPE_CHECKING:
    from .adapter import LangChainAcpAgent


class _GraphProtocolFeatures:
    def __init__(self, owner: LangChainAcpAgent) -> None:
        self._owner = owner

    async def project_compaction(self, session: AcpSessionContext, payload: dict[str, Any]) -> None:
        for update in payload.values():
            if not isinstance(update, dict):
                continue
            event = update.get("_summarization_event")
            if not isinstance(event, dict):
                continue
            summary_message = event.get("summary_message")
            if not isinstance(summary_message, BaseMessage):
                continue
            text = message_text(summary_message.content)
            if not text:
                continue
            fingerprint = f"{event.get('cutoff_index')}:{summary_message.id}:{text}"
            compaction_id = hashlib.sha256(fingerprint.encode()).hexdigest()
            recorded = session.metadata.get("acpkit.compactions")
            recorded_ids = list(recorded) if isinstance(recorded, list) else []
            if compaction_id in recorded_ids:
                continue
            if await session.emit_compaction(
                compaction_id,
                "completed",
                summary=[TextContentBlock(text=text)],
            ):
                session.metadata["acpkit.compactions"] = [*recorded_ids, compaction_id]
                self._owner._store.save(session)

    async def project_subagent(
        self,
        session: AcpSessionContext,
        message: ToolMessage,
        *,
        tool_name: str,
        raw_input: Any,
    ) -> ToolCallContentSession | None:
        capabilities = session.client_capabilities
        if tool_name != "task" or capabilities is None or capabilities.subagents is None:
            return None
        artifact = message.artifact
        namespace = artifact.get("checkpoint_ns") if isinstance(artifact, dict) else None
        if not isinstance(namespace, str) or not namespace:
            return None
        child_id = str(uuid5(NAMESPACE_URL, f"acpkit:{session.session_id}:{namespace}"))
        created = utc_now()
        child = self._owner._store.get(child_id)
        if child is None:
            title = raw_input.get("subagent_type") if isinstance(raw_input, dict) else None
            child = AcpSessionContext(
                session_id=child_id,
                cwd=session.cwd,
                created_at=created,
                updated_at=created,
                title=title if isinstance(title, str) else "Subagent",
                additional_directories=session.additional_directories,
                metadata={
                    "acpkit.parent_session_id": session.session_id,
                    "acpkit.checkpoint_namespace": namespace,
                },
            )
            self._owner._store.save(child)
        await self._owner._require_client().session_update(
            session_id=session.session_id,
            update=SessionUpdateSubagentUpdate(
                session_id=child_id,
                title=child.title,
                cwd=str(child.cwd),
            ),
        )
        return ToolCallContentSession(session_id=child_id)

    async def replay_children(self, session: AcpSessionContext) -> None:
        capabilities = session.client_capabilities
        if (
            not self._owner._config.replay_history_on_load
            or capabilities is None
            or capabilities.subagents is None
        ):
            return
        for child in self._owner._store.list_sessions():
            if child.metadata.get("acpkit.parent_session_id") != session.session_id:
                continue
            self._owner._bind_session_client(child)
            await self._owner._require_client().session_update(
                session_id=session.session_id,
                update=SessionUpdateSubagentUpdate(
                    session_id=child.session_id, title=child.title, cwd=str(child.cwd)
                ),
            )
            await self._replay_child(child)

    async def _replay_child(self, child: AcpSessionContext) -> None:
        parent_id = child.metadata.get("acpkit.parent_session_id")
        namespace = child.metadata.get("acpkit.checkpoint_namespace")
        if not isinstance(parent_id, str) or not isinstance(namespace, str):
            raise RequestError.resource_not_found(f"session:{child.session_id}")
        parent = self._owner._require_session(parent_id)
        graph = self._owner._ensure_checkpointer(await self._owner._graph_source.get_graph(parent))
        snapshot = await graph.aget_state(
            {"configurable": {"thread_id": parent_id, "checkpoint_ns": namespace}},
        )
        messages = snapshot.values.get("messages") if isinstance(snapshot.values, dict) else None
        if isinstance(messages, list):
            child.transcript = []
            tool_calls: dict[str, tuple[str, dict[str, Any]]] = {}
            for message in messages:
                if isinstance(message, ToolMessage):
                    call = tool_calls.pop(message.tool_call_id, None)
                    if call is not None:
                        tool_name, raw_input = call
                        raw_output = self._owner._projectable_raw_output(message.content)
                        child.transcript.append(
                            StoredSessionUpdate.from_update(
                                build_tool_progress_update(
                                    tool_call_id=message.tool_call_id,
                                    tool_name=tool_name,
                                    classifier=self._owner._tool_classifier,
                                    raw_input=raw_input,
                                    raw_output=raw_output,
                                    serialized_output=self._owner._config.output_serializer.serialize(
                                        raw_output
                                    ),
                                    cwd=child.cwd,
                                    projection_map=self._owner._projection_map,
                                    status="failed" if message.status == "error" else "completed",
                                ),
                            )
                        )
                    continue
                if not isinstance(message, AIMessage | HumanMessage):
                    continue
                if isinstance(message, AIMessage):
                    for tool_call in message.tool_calls:
                        call_id = tool_call.get("id")
                        if not isinstance(call_id, str):
                            continue
                        tool_name = tool_call["name"]
                        raw_input = tool_call["args"]
                        tool_calls[call_id] = (tool_name, raw_input)
                        child.transcript.append(
                            StoredSessionUpdate.from_update(
                                build_tool_start_update(
                                    tool_call_id=call_id,
                                    tool_name=tool_name,
                                    classifier=self._owner._tool_classifier,
                                    raw_input=raw_input,
                                    cwd=child.cwd,
                                    projection_map=self._owner._projection_map,
                                ),
                            )
                        )
                text = message_text(message.content)
                if not text:
                    continue
                content = TextContentBlock(text=text)
                update = (
                    AgentMessageChunk(content=content, message_id=message.id)
                    if isinstance(message, AIMessage)
                    else UserMessageChunk(content=content, message_id=message.id)
                )
                child.transcript.append(StoredSessionUpdate.from_update(update))
            self._owner._store.save(child)
        await self._owner._replay_transcript(child)

    @staticmethod
    def is_child(session: AcpSessionContext) -> bool:
        return isinstance(session.metadata.get("acpkit.parent_session_id"), str)
