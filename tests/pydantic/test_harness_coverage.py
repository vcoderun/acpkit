from __future__ import annotations as _annotations

from pathlib import Path
from typing import Any, cast

import pytest
from acp.exceptions import RequestError
from acp.schema import (
    AcceptElicitationResponse,
    CancelElicitationResponse,
    ClientCapabilities,
    ElicitationCapabilities,
    ElicitationFormCapabilities,
    SubagentCapabilities,
)
from pydantic import TypeAdapter
from pydantic_acp import (
    AcpSessionContext,
    HarnessAskUserBridge,
    HarnessPlanningBridge,
    HarnessSubAgentsBridge,
    RecordingACPClient,
)
from pydantic_acp.harness_projection import HarnessDelegationProjectionMap
from pydantic_acp.session.state import SessionTranscriptUpdate, utc_now
from pydantic_ai import RunContext, RunUsage
from pydantic_ai.models.test import TestModel
from pydantic_ai_harness.ask_user import AskUserRequest
from pydantic_ai_harness.planning import InMemoryPlanStore, PlanCreatedEvent, PlanItem
from pydantic_ai_harness.sub_agents import (
    DelegationFinishedEvent,
    DelegationStartedEvent,
    TaskCancelledEvent,
    TaskCompletedEvent,
    TaskFailedEvent,
    TaskQuestionAskedEvent,
    TaskStartedEvent,
)


def _session(tmp_path: Path) -> AcpSessionContext:
    return AcpSessionContext(
        session_id="parent", cwd=tmp_path, created_at=utc_now(), updated_at=utc_now()
    )


@pytest.mark.parametrize(
    "content,error",
    [
        ({"Choice": "A"}, None),
        ({"Choice_custom": "custom"}, None),
        ({"Choice": ["A", "B"]}, "invalid_harness_answer"),
        ({"Choice": 42}, "invalid_harness_answer"),
        ({"Choice": ["unknown"]}, "invalid_harness_answer"),
        ({"Choice_custom": 42}, "invalid_harness_custom_answer"),
        (None, "missing_harness_answers"),
    ],
)
async def test_harness_single_choice_validates_host_answers(
    tmp_path: Path, content: dict[str, Any] | None, error: str | None
) -> None:
    class Client(RecordingACPClient):
        async def create_elicitation(
            self, message: str, mode: Any, **kwargs: Any
        ) -> AcceptElicitationResponse:
            assert mode.requested_schema.properties["Choice"].type == "string"
            return AcceptElicitationResponse(action="accept", content=content)

    session = _session(tmp_path)
    session.client = Client()
    session.client_capabilities = ClientCapabilities(
        elicitation=ElicitationCapabilities(form=ElicitationFormCapabilities())
    )
    capability = HarnessAskUserBridge().build_agent_capabilities(session)[0]
    request = TypeAdapter(AskUserRequest).validate_python(
        {
            "questions": [
                {
                    "header": "Choice",
                    "question": "Choose",
                    "options": [{"label": "A"}, {"label": "B"}],
                }
            ]
        }
    )
    if error:
        with pytest.raises(RequestError) as exc:
            await cast(Any, capability).answerer(request)
        assert exc.value.data == {"reason": error}
    else:
        result = await cast(Any, capability).answerer(request)
        assert not result.cancelled
        assert result.answers[0].selected == (("A",) if content and "Choice" in content else ())
        assert result.answers[0].custom_answer == (content or {}).get("Choice_custom")


async def test_harness_cancelled_elicitation(tmp_path: Path) -> None:
    class Client(RecordingACPClient):
        async def create_elicitation(
            self, message: str, mode: Any, **kwargs: Any
        ) -> CancelElicitationResponse:
            return CancelElicitationResponse(action="cancel")

    session = _session(tmp_path)
    assert HarnessAskUserBridge().close_session(session) is None
    session.client = Client()
    session.client_capabilities = ClientCapabilities(
        elicitation=ElicitationCapabilities(form=ElicitationFormCapabilities())
    )
    capability = HarnessAskUserBridge().build_agent_capabilities(session)[0]
    request = TypeAdapter(AskUserRequest).validate_python(
        {
            "questions": [
                {
                    "header": "Choice",
                    "question": "Choose",
                    "options": [{"label": "A"}, {"label": "B"}],
                }
            ]
        }
    )
    assert (await cast(Any, capability).answerer(request)).cancelled


async def test_planning_reuses_store_and_preserves_state_without_client(tmp_path: Path) -> None:
    session = _session(tmp_path)
    store = InMemoryPlanStore()
    bridge = HarnessPlanningBridge(store_factory=lambda _: store)
    capability = bridge.build_agent_capabilities(session)[0]
    ctx = RunContext(deps=None, model=TestModel(), usage=RunUsage())
    await capability.before_run(ctx)
    await capability.before_run(ctx)
    item = PlanItem(id="task", content="Inspect", status="completed")
    await store.set_items([item])
    await capability.on_event(ctx, event=PlanCreatedEvent(item=item))
    assert session.plan_entries[0]["status"] == "completed"
    session.client = RecordingACPClient()
    await bridge.build_agent_capabilities(session)[0].on_event(
        ctx, event=PlanCreatedEvent(item=item)
    )
    assert session.client.updates[-1].update.session_update == "plan_update"
    assert bridge.get_tool_kind("read_plan") == "read"
    assert bridge.get_tool_kind("write_plan") == "edit"
    assert bridge.get_tool_kind("unknown") is None
    assert HarnessAskUserBridge().get_tool_kind("ask_user_question") == "other"
    assert HarnessAskUserBridge().get_tool_kind("unknown") is None


async def test_native_delegation_events_preserve_task_states(tmp_path: Path) -> None:
    session = _session(tmp_path)
    client = RecordingACPClient()
    session.client = client

    async def emit(bound: AcpSessionContext, update: SessionTranscriptUpdate) -> None:
        await client.session_update(session_id=bound.session_id, update=update)

    session._update_emitter = emit
    session.client_capabilities = ClientCapabilities(subagents=SubagentCapabilities())
    capability = HarnessSubAgentsBridge().build_agent_capabilities(session)[0]
    ctx = RunContext(deps=None, model=TestModel(), usage=RunUsage())
    events = [
        DelegationStartedEvent(
            agent_name="worker", task="inspect", truncated=False, model=None, inherits_tools=False
        ),
        DelegationStartedEvent(
            agent_name="worker",
            task="inspect",
            truncated=False,
            model=None,
            inherits_tools=False,
            task_id="native",
        ),
        TaskStartedEvent(task_id="native", agent_name="worker"),
        TaskQuestionAskedEvent(
            task_id="native", agent_name="worker", question_id="q", question="Continue?"
        ),
        TaskCompletedEvent(task_id="native", agent_name="worker", output="done"),
        TaskCancelledEvent(task_id="native", agent_name="worker", forced=True),
        TaskFailedEvent(task_id="native", agent_name="worker", error="failed"),
        DelegationFinishedEvent(
            agent_name="worker",
            outcome="ok",
            output="done",
            truncated=False,
            usage=None,
            duration_ms=1,
        ),
    ]
    for event in events:
        await capability.on_event(ctx, event=event)
    assert len(client.updates) == 6
    for outcome in ("ok", "cancelled", "error"):
        event = DelegationFinishedEvent(
            agent_name="worker",
            outcome=cast(Any, outcome),
            output="",
            truncated=False,
            usage=None,
            duration_ms=1,
            task_id="native",
        )
        await capability.on_event(ctx, event=event)
    assert all(record.session_id == "parent" for record in client.updates)


def test_delegation_projection_ignores_other_tools_and_handles_empty_task() -> None:
    projection = HarnessDelegationProjectionMap()
    assert projection.project_start("other", raw_input={}) is None
    assert projection.project_start("delegate_task", raw_input=None) is None
    start = projection.project_start("delegate_task", raw_input={})
    assert start is not None and start.title == "Delegate to agent"
    assert projection.project_progress("other", serialized_output="", status="completed") is None
