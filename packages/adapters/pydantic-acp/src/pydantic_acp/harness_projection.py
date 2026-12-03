from __future__ import annotations as _annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from acp.schema import ContentToolCallContent, TextContentBlock, ToolCallStatus

from .projection import ToolProjection
from .projection_helpers import truncate_text

__all__ = ("HarnessDelegationProjectionMap",)


@dataclass(frozen=True, slots=True, kw_only=True)
class HarnessDelegationProjectionMap:
    """Render delegation arguments and actual results without synthesizing child sessions."""

    tool_names: frozenset[str] = frozenset({"delegate_task"})

    def project_start(
        self,
        tool_name: str,
        *,
        cwd: Path | None = None,
        raw_input: Any = None,
    ) -> ToolProjection | None:
        del cwd
        if tool_name not in self.tool_names or not isinstance(raw_input, dict):
            return None
        name = raw_input.get("agent_name") or raw_input.get("agent") or "agent"
        task = raw_input.get("task") or raw_input.get("prompt")
        text = truncate_text(task, limit=4000) if isinstance(task, str) else "Delegated task"
        return ToolProjection(
            title=f"Delegate to {name}",
            content=[ContentToolCallContent(content=TextContentBlock(text=text))],
        )

    def project_progress(
        self,
        tool_name: str,
        *,
        cwd: Path | None = None,
        raw_input: Any = None,
        raw_output: Any = None,
        serialized_output: str,
        status: ToolCallStatus,
    ) -> ToolProjection | None:
        del cwd, raw_input, raw_output
        if tool_name not in self.tool_names:
            return None
        return ToolProjection(
            status=status,
            content=[
                ContentToolCallContent(
                    content=TextContentBlock(
                        text=truncate_text(serialized_output, limit=6000),
                    )
                )
            ],
        )
