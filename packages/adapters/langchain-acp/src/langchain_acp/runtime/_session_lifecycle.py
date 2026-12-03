from __future__ import annotations as _annotations

import asyncio
from contextlib import suppress
from typing import TYPE_CHECKING

from acp.exceptions import RequestError
from acp.schema import SystemPrompt, TextContentBlock

from ..graph_source import GraphSessionLifecycle
from ..session.state import AcpSessionContext

if TYPE_CHECKING:
    from .adapter import LangChainAcpAgent


def validate_system_prompt(prompt: SystemPrompt | None, *, allowed: bool) -> None:
    if prompt is None:
        return
    if not allowed:
        raise RequestError.invalid_params({"reason": "system_prompt_not_supported"})
    if prompt.mode not in {"append", "override"}:
        raise RequestError.invalid_params({"reason": "unsupported_system_prompt_mode"})
    if not prompt.content or any(
        not isinstance(block, TextContentBlock) for block in prompt.content
    ):
        raise RequestError.invalid_params({"reason": "unsupported_system_prompt_content"})


class _SessionLifecycle:
    def __init__(self, owner: LangChainAcpAgent) -> None:
        self._owner = owner

    async def fork_checkpoint(self, original: AcpSessionContext, forked: AcpSessionContext) -> None:
        owner = self._owner
        original_graph = owner._ensure_checkpointer(await owner._graph_source.get_graph(original))
        snapshot = await original_graph.aget_state(
            {"configurable": {"thread_id": original.session_id}},
        )
        if snapshot.next:
            raise RequestError.invalid_request({"reason": "cannot_fork_pending_graph_work"})
        if not snapshot.values:
            return
        forked_graph = owner._ensure_checkpointer(await owner._graph_source.get_graph(forked))
        await forked_graph.aupdate_state(
            {"configurable": {"thread_id": forked.session_id}},
            snapshot.values,
        )

    async def close(self, session_id: str, *, delete_history: bool = False) -> None:
        owner = self._owner
        session = owner._store.get(session_id)
        if session is not None and owner._protocol_features.is_child(session):
            raise RequestError.invalid_params({"reason": "child_session_operation_not_supported"})
        lock = owner._prompt_lock(session_id)
        owner._closing_sessions.add(session_id)
        try:
            active = owner._active_prompt_tasks.get(session_id)
            if active is asyncio.current_task():
                raise RuntimeError("An active ACP prompt cannot close its own session.")
            if active is not None:
                await owner.cancel(session_id)
                with suppress(asyncio.CancelledError):
                    await active
            async with lock:
                session = owner._store.get(session_id)
                if session is not None and isinstance(owner._graph_source, GraphSessionLifecycle):
                    await owner._graph_source.close_session(owner._bind_session_client(session))
                if delete_history:
                    await owner._checkpointer.adelete_thread(session_id)
                    owner._store.delete(session_id)
                    for child in owner._store.list_sessions():
                        if child.metadata.get("acpkit.parent_session_id") == session_id:
                            owner._store.delete(child.session_id)
        finally:
            owner._closing_sessions.discard(session_id)
            owner._cancelled_sessions.discard(session_id)
            entry = owner._prompt_locks.get(session_id)
            if entry is not None and entry[1] is lock and not lock.locked():
                owner._prompt_locks.pop(session_id, None)
