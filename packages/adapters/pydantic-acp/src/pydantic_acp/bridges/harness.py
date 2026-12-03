from __future__ import annotations as _annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Generic, TypeVar

from acp.exceptions import RequestError
from acp.schema import (
    AcceptElicitationResponse,
    AgentPlanContentUpdate,
    AgentPlanUpdate,
    ElicitationFormSessionMode,
    ElicitationSchema,
    PlanEntry,
    PlanUpdateItems,
    SessionUpdateSubagentUpdate,
    StateUpdate1,
    StateUpdate3,
    ToolKind,
)
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.messages import AgentStreamEvent
from pydantic_ai.tools import RunContext

from ..agent_types import RuntimeAgent
from ..projection import ProjectionMap
from ..session.state import AcpSessionContext, JsonValue
from .base import CapabilityBridge

if TYPE_CHECKING:
    from pydantic_ai_harness.planning import PlanStore
    from pydantic_ai_harness.sub_agents import SubAgent

__all__ = ("HarnessAskUserBridge", "HarnessPlanningBridge", "HarnessSubAgentsBridge")

AgentDepsT = TypeVar("AgentDepsT")


@dataclass(slots=True, kw_only=True)
class HarnessAskUserBridge(CapabilityBridge, Generic[AgentDepsT]):
    """Answer Harness questions with negotiated ACP form elicitation."""

    timeout: float | None = None
    metadata_key: str | None = "harness_ask_user"

    def build_agent_capabilities(
        self,
        session: AcpSessionContext,
    ) -> tuple[AbstractCapability[Any], ...]:
        from pydantic_ai_harness.ask_user import (
            AskUser,
            AskUserAnswer,
            AskUserRequest,
            AskUserResponse,
        )

        async def answer(request: AskUserRequest) -> AskUserResponse:
            properties: dict[str, JsonValue] = {}
            for question in request.questions:
                options: list[JsonValue] = [option.label for option in question.options]
                if question.multi_select:
                    properties[question.header] = {
                        "type": "array",
                        "title": question.question,
                        "items": {"type": "string", "enum": options},
                    }
                else:
                    properties[question.header] = {
                        "type": "string",
                        "title": question.question,
                        "enum": options,
                    }
                properties[f"{question.header}_custom"] = {
                    "type": "string",
                    "title": f"{question.header}: custom answer",
                }
            response = await session.create_elicitation(
                "Answer the agent's questions.",
                ElicitationFormSessionMode(
                    session_id=session.session_id,
                    requested_schema=ElicitationSchema.model_validate(
                        {"type": "object", "properties": properties},
                    ),
                ),
            )
            if not isinstance(response, AcceptElicitationResponse):
                return AskUserResponse(cancelled=True)
            if response.content is None:
                raise RequestError.invalid_params({"reason": "missing_harness_answers"})
            answers: list[AskUserAnswer] = []
            for question in request.questions:
                selected = response.content.get(question.header)
                values = [selected] if isinstance(selected, str) else selected
                if values is None:
                    values = []
                allowed = {option.label for option in question.options}
                if (
                    not isinstance(values, list)
                    or any(not isinstance(value, str) or value not in allowed for value in values)
                    or (not question.multi_select and len(values) > 1)
                ):
                    raise RequestError.invalid_params({"reason": "invalid_harness_answer"})
                custom = response.content.get(f"{question.header}_custom")
                if custom is not None and not isinstance(custom, str):
                    raise RequestError.invalid_params({"reason": "invalid_harness_custom_answer"})
                answers.append(
                    AskUserAnswer(
                        header=question.header,
                        selected=tuple(value for value in values if isinstance(value, str)),
                        custom_answer=custom,
                    ),
                )
            return AskUserResponse(answers=tuple(answers))

        return (AskUser(answerer=answer, timeout=self.timeout),)

    def get_tool_kind(self, tool_name: str, raw_input: JsonValue | None = None) -> ToolKind | None:
        del raw_input
        return "other" if tool_name == "ask_user_question" else None


@dataclass(slots=True, kw_only=True)
class HarnessPlanningBridge(CapabilityBridge, Generic[AgentDepsT]):
    """Project actual Harness planning events and retain its session-scoped store."""

    guidance: str | None = None
    enable_subtasks: bool = False
    store_factory: Callable[[AcpSessionContext], PlanStore] | None = None
    plan_id: str = "harness.plan"
    metadata_key: str | None = "harness_planning"
    _stores: dict[str, PlanStore] = field(default_factory=dict, init=False, repr=False)
    _restored: set[str] = field(default_factory=set, init=False, repr=False)

    def build_agent_capabilities(
        self,
        session: AcpSessionContext,
    ) -> tuple[AbstractCapability[Any], ...]:
        from pydantic_ai_harness.planning import (
            InMemoryPlanStore,
            PlanCompletedEvent,
            PlanCreatedEvent,
            PlanDeletedEvent,
            PlanItem,
            Planning,
            PlanStatusChangedEvent,
            PlanUpdatedEvent,
        )

        store = self._stores.get(session.session_id)
        if store is None:
            store = self.store_factory(session) if self.store_factory else InMemoryPlanStore()
            self._stores[session.session_id] = store
        bridge = self
        resolved_store = store

        class _SessionPlanning(Planning[Any]):
            async def before_run(self, ctx: RunContext[Any]) -> None:
                await super().before_run(ctx)
                if session.session_id in bridge._restored:
                    return
                saved = session.metadata.get("harness_plan_items")
                if isinstance(saved, list):
                    await resolved_store.set_items(
                        [PlanItem.model_validate(item) for item in saved]
                    )
                bridge._restored.add(session.session_id)

            async def on_event(
                self,
                ctx: RunContext[Any],
                *,
                event: AgentStreamEvent,
            ) -> None:
                await super().on_event(ctx, event=event)
                if not isinstance(
                    event,
                    (
                        PlanCreatedEvent,
                        PlanUpdatedEvent,
                        PlanStatusChangedEvent,
                        PlanCompletedEvent,
                        PlanDeletedEvent,
                    ),
                ):
                    return
                items = await resolved_store.get_items()
                session.metadata["harness_plan_items"] = [
                    item.model_dump(mode="json") for item in items
                ]
                entries = [
                    PlanEntry(
                        content=item.content,
                        priority="medium",
                        status=(
                            "completed"
                            if item.status == "completed"
                            else "in_progress"
                            if item.status == "in_progress"
                            else "pending"
                        ),
                        field_meta={"harness_status": str(item.status), "harness_item_id": item.id},
                    )
                    for item in items
                    if item.status != "cancelled"
                ]
                session.plan_entries = [entry.model_dump(mode="json") for entry in entries]
                if session.client is None:
                    return
                update = (
                    AgentPlanContentUpdate(
                        plan=PlanUpdateItems(plan_id=bridge.plan_id, entries=entries)
                    )
                    if session.supports_plan_content_updates()
                    else AgentPlanUpdate(entries=entries)
                )
                await session.client.session_update(session_id=session.session_id, update=update)

        return (
            _SessionPlanning(
                guidance=self.guidance,
                enable_subtasks=self.enable_subtasks,
                store=store,
            ),
        )

    def close_session(self, session: AcpSessionContext) -> None:
        self._stores.pop(session.session_id, None)
        self._restored.discard(session.session_id)

    def get_tool_kind(self, tool_name: str, raw_input: JsonValue | None = None) -> ToolKind | None:
        del raw_input
        if tool_name == "read_plan":
            return "read"
        return "edit" if tool_name in {"write_plan", "update_plan"} else None


@dataclass(slots=True, kw_only=True)
class HarnessSubAgentsBridge(CapabilityBridge, Generic[AgentDepsT]):
    """Expose real Harness delegation task identities to subagent-capable ACP clients."""

    agents: Sequence[SubAgent[AgentDepsT]] = ()
    tool_name: str = "delegate_task"
    inherit_tools: bool = False
    forward_deferred_calls: bool = True
    max_depth: int = 3
    metadata_key: str | None = "harness_sub_agents"

    def build_agent_capabilities(
        self,
        session: AcpSessionContext,
    ) -> tuple[AbstractCapability[Any], ...]:
        from pydantic_ai_harness.sub_agents import (
            DelegationFinishedEvent,
            DelegationStartedEvent,
            SubAgents,
            TaskCancelledEvent,
            TaskCompletedEvent,
            TaskFailedEvent,
            TaskQuestionAskedEvent,
            TaskStartedEvent,
        )

        class _SessionSubAgents(SubAgents[Any]):
            async def on_event(
                self,
                ctx: RunContext[Any],
                *,
                event: AgentStreamEvent,
            ) -> None:
                await super().on_event(ctx, event=event)
                if isinstance(event, DelegationStartedEvent):
                    child_id = event.task_id or (
                        f"{session.session_id}:delegate:{event.tool_call_id}"
                        if event.tool_call_id
                        else None
                    )
                    if child_id is not None:
                        await session.emit_subagent(
                            SessionUpdateSubagentUpdate(
                                session_id=child_id,
                                title=event.agent_name,
                                description=event.task,
                                state=StateUpdate1(),
                            ),
                        )
                elif isinstance(event, TaskStartedEvent | TaskQuestionAskedEvent):
                    await session.emit_subagent(
                        SessionUpdateSubagentUpdate(
                            session_id=event.task_id,
                            title=event.agent_name,
                            state=StateUpdate3()
                            if isinstance(event, TaskQuestionAskedEvent)
                            else StateUpdate1(),
                        ),
                    )
                elif isinstance(
                    event,
                    (
                        TaskCompletedEvent,
                        TaskCancelledEvent,
                        TaskFailedEvent,
                        DelegationFinishedEvent,
                    ),
                ):
                    child_id = event.task_id or (
                        f"{session.session_id}:delegate:{event.tool_call_id}"
                        if event.tool_call_id
                        else None
                    )
                    if child_id is None:
                        return
                    stop_reason = (
                        "cancelled"
                        if isinstance(event, TaskCancelledEvent)
                        else "error"
                        if isinstance(event, TaskFailedEvent)
                        else "end_turn"
                    )
                    if isinstance(event, DelegationFinishedEvent):
                        stop_reason = (
                            "end_turn"
                            if event.outcome == "ok"
                            else "cancelled"
                            if event.outcome == "cancelled"
                            else "error"
                        )
                    await session.emit_subagent(
                        SessionUpdateSubagentUpdate.model_validate(
                            {
                                "sessionId": child_id,
                                "title": event.agent_name,
                                "state": {"state": "idle", "stopReason": stop_reason},
                            }
                        ),
                    )

        return (
            _SessionSubAgents(
                agents=self.agents,
                tool_name=self.tool_name,
                inherit_tools=self.inherit_tools,
                forward_deferred_calls=self.forward_deferred_calls,
                max_depth=self.max_depth,
            ),
        )

    def get_projection_maps(self) -> tuple[ProjectionMap, ...]:
        from ..harness_projection import HarnessDelegationProjectionMap

        return (HarnessDelegationProjectionMap(tool_names=frozenset({self.tool_name})),)

    def get_tool_kind(self, tool_name: str, raw_input: JsonValue | None = None) -> ToolKind | None:
        del raw_input
        return "other" if tool_name == self.tool_name else None

    def get_session_metadata(
        self,
        session: AcpSessionContext,
        agent: RuntimeAgent,
    ) -> dict[str, JsonValue]:
        del session, agent
        return {"tool_name": self.tool_name, "max_depth": self.max_depth}
