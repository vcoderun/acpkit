from __future__ import annotations as _annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, TypeAlias

from ._version import __version__
from .approvals import ApprovalBridge, NativeApprovalBridge
from .bridges import CapabilityBridge
from .extensions import AuthenticationProvider, ContextualExtensionRouter, ExtensionRouter
from .hook_projection import HookProjectionMap
from .host import HostAccessPolicy
from .models import AdapterModel
from .projection import DefaultToolClassifier, ProjectionMap, ToolClassifier
from .prompt_capabilities import AdapterPromptCapabilities
from .providers import (
    ApprovalStateProvider,
    ConfigOptionsProvider,
    NativePlanPersistenceProvider,
    PlanProvider,
    PromptModelOverrideProvider,
    SessionModelsProvider,
    SessionModesProvider,
)
from .serialization import DefaultOutputSerializer, OutputSerializer
from .session.store import MemorySessionStore, SessionStore
from .slash import SlashCommandProvider

DEFAULT_AGENT_NAME = "pydantic-acp"
DEFAULT_AGENT_TITLE = "Pydantic ACP"
DEFAULT_AGENT_VERSION = __version__

PlanUpdateMode: TypeAlias = Literal["full", "content", "markdown", "auto"]

__all__ = (
    "DEFAULT_AGENT_NAME",
    "DEFAULT_AGENT_TITLE",
    "DEFAULT_AGENT_VERSION",
    "AdapterConfig",
    "PlanUpdateMode",
)


@dataclass(slots=True, kw_only=True)
class AdapterConfig:
    agent_name: str = DEFAULT_AGENT_NAME
    agent_title: str = DEFAULT_AGENT_TITLE
    agent_version: str = DEFAULT_AGENT_VERSION
    allow_model_selection: bool = False
    allow_system_prompt: bool = False
    approval_bridge: ApprovalBridge | None = field(default_factory=NativeApprovalBridge)
    approval_state_provider: ApprovalStateProvider | None = None
    authentication_provider: AuthenticationProvider | None = None
    capability_bridges: Sequence[CapabilityBridge] = field(default_factory=list)
    config_options_provider: ConfigOptionsProvider | None = None
    contextual_extension_router: ContextualExtensionRouter | None = None
    enable_generic_tool_projection: bool = True
    enable_model_config_option: bool = True
    extension_router: ExtensionRouter | None = None
    host_access_policy: HostAccessPolicy | None = None
    hook_projection_map: HookProjectionMap | None = field(default_factory=HookProjectionMap)
    max_deferred_approval_rounds: int = 128
    models_provider: SessionModelsProvider | None = None
    modes_provider: SessionModesProvider | None = None
    native_plan_additional_instructions: str | None = None
    native_plan_persistence_provider: NativePlanPersistenceProvider | None = None
    plan_id: str = "acpkit.plan"
    plan_markdown_path: str | None = None
    plan_provider: PlanProvider | None = None
    plan_update_mode: PlanUpdateMode = "full"
    prompt_capabilities: AdapterPromptCapabilities = field(
        default_factory=AdapterPromptCapabilities,
    )
    prompt_model_override_provider: PromptModelOverrideProvider | None = None
    replay_history_on_load: bool = True
    slash_command_provider: SlashCommandProvider | None = None
    available_models: list[AdapterModel] = field(default_factory=list)
    session_store: SessionStore = field(default_factory=MemorySessionStore)
    output_serializer: OutputSerializer = field(default_factory=DefaultOutputSerializer)
    projection_maps: Sequence[ProjectionMap] = field(default_factory=tuple)
    tool_classifier: ToolClassifier = field(default_factory=DefaultToolClassifier)

    def __post_init__(self) -> None:
        if self.plan_markdown_path is not None and not Path(self.plan_markdown_path).is_absolute():
            raise ValueError("plan_markdown_path must be an absolute path")
        if (
            not isinstance(self.max_deferred_approval_rounds, int)
            or isinstance(self.max_deferred_approval_rounds, bool)
            or self.max_deferred_approval_rounds < 1
        ):
            raise ValueError("max_deferred_approval_rounds must be a positive integer")
        if self.extension_router is not None and self.contextual_extension_router is not None:
            raise ValueError(
                "pass either `extension_router` or `contextual_extension_router`, not both",
            )
