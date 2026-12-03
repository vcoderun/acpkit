from __future__ import annotations as _annotations

from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Executor
from dataclasses import dataclass, field
from inspect import signature
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Generic, Literal, TypeVar, cast
from urllib.parse import urlparse

import pydantic_ai.capabilities as pydantic_capabilities
from acp.schema import TextContentBlock, ToolCallStart, ToolKind
from pydantic_ai import ModelRequestContext
from pydantic_ai.capabilities import (
    MCP,
    AbstractCapability,
    CompactionRequest,
    CompactionResult,
    ImageGeneration,
    IncludeToolReturnSchemas,
    PrefixTools,
    SetToolMetadata,
    Toolset,
    WebFetch,
    WebSearch,
)
from pydantic_ai.messages import CompactionPart, ModelMessage, ModelResponse
from pydantic_ai.native_tools import ImageAspectRatio, WebSearchUserLocation
from pydantic_ai.tools import RunContext, ToolSelector
from pydantic_ai.toolsets import AgentToolset

from ..agent_types import RuntimeAgent
from ..projection import (
    HarnessCodeModeProjectionMap,
    HarnessFileSystemProjectionMap,
    HarnessShellProjectionMap,
    ProjectionMap,
)
from ..session.state import AcpSessionContext, JsonValue
from .base import BufferedCapabilityBridge, CapabilityBridge

if TYPE_CHECKING:
    from pydantic_ai.models import KnownModelName, Model
    from pydantic_ai.native_tools import ImageGenerationTool, MCPServerTool
    from pydantic_ai_harness.code_mode import (
        CodeModeMount,
        CodeModeOS,
        CodeModeOSPolicy,
        CodeModeResourceLimits,
    )

AgentDepsT = TypeVar("AgentDepsT")

__all__ = (
    "AnthropicCompactionBridge",
    "HarnessCodeModeBridge",
    "HarnessFileSystemBridge",
    "HarnessLocalWorkspaceBridge",
    "HarnessShellBridge",
    "ImageGenerationBridge",
    "IncludeToolReturnSchemasBridge",
    "McpCapabilityBridge",
    "OpenAICompactionBridge",
    "PrefixToolsBridge",
    "SetToolMetadataBridge",
    "ThreadExecutorBridge",
    "ToolsetBridge",
    "WebFetchBridge",
    "WebSearchBridge",
)

_DEFAULT_WEB_SEARCH_TOOL_NAMES: Final[frozenset[str]] = frozenset(
    {
        "duckduckgo_search",
        "exa_search",
        "tavily_search",
        "web_search",
    },
)
_DEFAULT_WEB_FETCH_TOOL_NAMES: Final[frozenset[str]] = frozenset({"web_fetch"})
_DEFAULT_IMAGE_GENERATION_TOOL_NAMES: Final[frozenset[str]] = frozenset(
    {"generate_image", "image_generation"},
)
_DEFAULT_MCP_TOOL_NAME_PREFIXES: Final[frozenset[str]] = frozenset({"mcp_server:"})
_DEFAULT_HARNESS_FILESYSTEM_TOOL_NAMES: Final[frozenset[str]] = frozenset(
    {
        "create_directory",
        "edit_file",
        "file_info",
        "find_files",
        "list_directory",
        "read_file",
        "search_files",
        "write_file",
    },
)
_DEFAULT_HARNESS_SHELL_TOOL_NAMES: Final[frozenset[str]] = frozenset(
    {"check_command", "run_command", "start_command", "stop_command"},
)
_DEFAULT_HARNESS_CODE_MODE_TOOL_NAMES: Final[frozenset[str]] = frozenset({"run_code"})


def _missing_harness_dependency(extra: str | None = None) -> ImportError:
    suffix = f"[{extra}]" if extra else ""
    return ImportError(
        "pydantic-ai-harness is required for this bridge. "
        f"Install `pydantic-ai-harness{suffix}` alongside `pydantic-acp`.",
    )


def _json_string_list(
    values: frozenset[str] | list[str] | None,
) -> list[JsonValue] | None:
    if values is None:
        return None
    result: list[JsonValue] = []
    result.extend(sorted(values))
    return result


def _json_user_location(
    location: WebSearchUserLocation | None,
) -> dict[str, JsonValue] | None:
    if location is None:
        return None
    metadata: dict[str, JsonValue] = {}
    for key, value in location.items():
        if value is None or isinstance(value, bool | int | float | str):
            metadata[str(key)] = value
    return metadata or None


def _json_bool(value: bool) -> JsonValue:
    return value


def _json_string(value: str | None) -> JsonValue | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _json_int(value: int | None) -> JsonValue | None:
    return value


def _resolve_mcp_server_id(url: str, explicit_id: str | None) -> str:
    if explicit_id:
        return explicit_id
    parsed = urlparse(url)
    path = parsed.path.rstrip("/")
    slug = path.split("/")[-1] if path else ""
    host = parsed.hostname or ""
    if slug:
        return f"{host}-{slug}" if host else slug
    return host or url


@dataclass(slots=True, kw_only=True)
class ThreadExecutorBridge(CapabilityBridge):
    executor: Executor
    metadata_key: str | None = "thread_executor"

    def build_capability(self, session: AcpSessionContext) -> AbstractCapability[Any]:
        del session
        capability = getattr(pydantic_capabilities, "UseThreadExecutor", None)
        if capability is None:
            capability = pydantic_capabilities.ThreadExecutor
        capability_factory = cast(Callable[[Executor], AbstractCapability[Any]], capability)
        return capability_factory(self.executor)

    def build_agent_capabilities(
        self,
        session: AcpSessionContext,
    ) -> tuple[AbstractCapability[Any], ...]:
        return (self.build_capability(session),)

    def get_session_metadata(
        self,
        session: AcpSessionContext,
        agent: RuntimeAgent,
    ) -> dict[str, JsonValue]:
        del session, agent
        return {"executor_type": type(self.executor).__name__}


@dataclass(slots=True)
class SetToolMetadataBridge(CapabilityBridge, Generic[AgentDepsT]):
    tools: ToolSelector[AgentDepsT] = "all"
    metadata_key: str | None = None
    metadata: dict[str, JsonValue] | None = None

    def __init__(
        self,
        *,
        tools: ToolSelector[AgentDepsT] = "all",
        metadata_key: str | None = None,
        **metadata: JsonValue,
    ) -> None:
        self.tools = tools
        self.metadata_key = metadata_key
        self.metadata = dict(metadata)

    def build_capability(
        self,
        session: AcpSessionContext,
    ) -> SetToolMetadata[AgentDepsT]:
        del session
        metadata = self.metadata or {}
        return SetToolMetadata(
            tools=self.tools,
            **metadata,
        )

    def build_agent_capabilities(
        self,
        session: AcpSessionContext,
    ) -> tuple[AbstractCapability[Any], ...]:
        return (self.build_capability(session),)


@dataclass(slots=True)
class IncludeToolReturnSchemasBridge(CapabilityBridge, Generic[AgentDepsT]):
    tools: ToolSelector[AgentDepsT] = "all"
    metadata_key: str | None = None

    def build_capability(
        self,
        session: AcpSessionContext,
    ) -> IncludeToolReturnSchemas[AgentDepsT]:
        del session
        return IncludeToolReturnSchemas(tools=self.tools)

    def build_agent_capabilities(
        self,
        session: AcpSessionContext,
    ) -> tuple[AbstractCapability[Any], ...]:
        return (self.build_capability(session),)


@dataclass(slots=True, kw_only=True)
class HarnessFileSystemBridge(CapabilityBridge, Generic[AgentDepsT]):
    root_dir: str | Path = "."
    cwd: str | Path | None = None
    allowed_patterns: Sequence[str] = ()
    denied_patterns: Sequence[str] = ()
    read_only_patterns: Sequence[str] | None = None
    protected_patterns: Sequence[str] | None = None
    max_read_lines: int = 2000
    max_read_chars: int | None = 50_000
    max_image_side: int | None = None
    max_list_results: int = 1000
    max_search_results: int = 200
    max_find_results: int = 200
    read_only: bool = False
    content_hashes: bool = True
    tools: Sequence[str] | None = None
    capability_id: str | None = None
    description: str | None = None
    defer_loading: bool = False
    max_retries: int | None = None
    tool_names: frozenset[str] = _DEFAULT_HARNESS_FILESYSTEM_TOOL_NAMES
    metadata_key: str | None = "harness_filesystem"

    def build_capability(self, session: AcpSessionContext) -> AbstractCapability[AgentDepsT]:
        del session
        try:
            from pydantic_ai_harness.file_system import FileSystem
        except ImportError as exc:
            raise _missing_harness_dependency() from exc
        kwargs: dict[str, Any] = {
            "root_dir": self.root_dir,
            "allowed_patterns": list(self.allowed_patterns),
            "denied_patterns": list(self.denied_patterns),
            "max_read_lines": self.max_read_lines,
            "max_read_chars": self.max_read_chars,
            "max_list_results": self.max_list_results,
            "max_search_results": self.max_search_results,
            "max_find_results": self.max_find_results,
            "read_only": self.read_only,
            "content_hashes": self.content_hashes,
            "tools": sorted(self._effective_tool_names()),
            "id": self.capability_id,
            "description": self.description,
            "defer_loading": self.defer_loading,
            "max_retries": self.max_retries,
        }
        read_only_patterns = self._resolved_read_only_patterns()
        if self.cwd is not None:
            kwargs["cwd"] = self.cwd
        if self.max_image_side is not None:
            kwargs["max_image_side"] = self.max_image_side
        if read_only_patterns is not None:
            kwargs["read_only_patterns"] = list(read_only_patterns)
        return cast("AbstractCapability[AgentDepsT]", FileSystem(**kwargs))

    def _resolved_read_only_patterns(self) -> Sequence[str] | None:
        if self.read_only_patterns is not None and self.protected_patterns is not None:
            raise ValueError(
                "Set only one of `read_only_patterns` or the legacy `protected_patterns` alias.",
            )
        if self.read_only_patterns is not None:
            return self.read_only_patterns
        return self.protected_patterns

    def _effective_tool_names(self) -> frozenset[str]:
        if self.tools is None:
            return self.tool_names
        return frozenset(self.tools)

    def build_agent_capabilities(
        self,
        session: AcpSessionContext,
    ) -> tuple[AbstractCapability[Any], ...]:
        return (self.build_capability(session),)

    def get_projection_maps(self) -> tuple[ProjectionMap, ...]:
        return (HarnessFileSystemProjectionMap(),)

    def get_session_metadata(
        self,
        session: AcpSessionContext,
        agent: RuntimeAgent,
    ) -> dict[str, JsonValue]:
        del session, agent
        read_only_patterns = self._resolved_read_only_patterns()
        return {
            "allowed_patterns": _json_string_list(list(self.allowed_patterns)),
            "denied_patterns": _json_string_list(list(self.denied_patterns)),
            "capability_id": self.capability_id,
            "defer_loading": self.defer_loading,
            "description": self.description,
            "max_find_results": self.max_find_results,
            "max_list_results": self.max_list_results,
            "max_read_chars": self.max_read_chars,
            "max_read_lines": self.max_read_lines,
            "max_search_results": self.max_search_results,
            "max_retries": self.max_retries,
            "protected_patterns": (
                _json_string_list(list(self.protected_patterns))
                if self.protected_patterns is not None
                else None
            ),
            "read_only_patterns": (
                _json_string_list(list(read_only_patterns))
                if read_only_patterns is not None
                else None
            ),
            "read_only": self.read_only,
            "root_dir": str(self.root_dir),
            "content_hashes": self.content_hashes,
            "tool_names": _json_string_list(self._effective_tool_names()),
        }

    def get_tool_kind(self, tool_name: str, raw_input: JsonValue | None = None) -> ToolKind | None:
        del raw_input
        if tool_name not in self._effective_tool_names():
            return None
        if tool_name in {"read_file", "file_info"}:
            return "read"
        if tool_name in {"write_file", "create_directory"}:
            return "edit"
        if tool_name == "edit_file":
            return "edit"
        if tool_name in {"list_directory", "search_files", "find_files", "list_files", "grep"}:
            return "search"
        return None


@dataclass(slots=True, kw_only=True)
class HarnessLocalWorkspaceBridge(CapabilityBridge, Generic[AgentDepsT]):
    working_dir: str | Path | None = None
    read_only: bool = False
    env: Mapping[str, str] | None = None
    capability_id: str | None = "local_workspace"
    description: str | None = None
    defer_loading: bool = False
    metadata_key: str | None = "harness_local_workspace"

    def build_capability(self, session: AcpSessionContext) -> AbstractCapability[AgentDepsT]:
        capability = getattr(pydantic_capabilities, "LocalWorkspace", None)
        if capability is None:
            raise ImportError(
                "HarnessLocalWorkspaceBridge requires a Pydantic AI version with LocalWorkspace.",
            )
        working_dir = self.working_dir if self.working_dir is not None else session.cwd
        return cast(
            "AbstractCapability[AgentDepsT]",
            capability(
                working_dir,
                id=self.capability_id,
                description=self.description,
                defer_loading=self.defer_loading,
                read_only=self.read_only,
                env=dict(self.env) if self.env is not None else None,
            ),
        )

    def build_agent_capabilities(
        self,
        session: AcpSessionContext,
    ) -> tuple[AbstractCapability[Any], ...]:
        return (self.build_capability(session),)

    def get_session_metadata(
        self,
        session: AcpSessionContext,
        agent: RuntimeAgent,
    ) -> dict[str, JsonValue]:
        del agent
        working_dir = self.working_dir if self.working_dir is not None else session.cwd
        return {
            "capability_id": self.capability_id,
            "defer_loading": self.defer_loading,
            "description": self.description,
            "env_keys": _json_string_list(sorted((self.env or {}).keys())),
            "read_only": self.read_only,
            "working_dir": str(working_dir),
        }


@dataclass(slots=True, kw_only=True)
class HarnessShellBridge(CapabilityBridge, Generic[AgentDepsT]):
    cwd: str | Path | None = None
    allowed_commands: Sequence[str] = ()
    denied_commands: Sequence[str] | None = None
    denied_operators: Sequence[str] = ()
    default_timeout: float = 30.0
    max_output_chars: int = 50_000
    persist_cwd: bool = False
    allow_interactive: bool = False
    env: Mapping[str, str] | None = None
    secret_env: Mapping[str, str] | None = field(default=None, repr=False)
    denied_env_patterns: Sequence[str] = ()
    tools: Sequence[str] | None = None
    capability_id: str | None = None
    description: str | None = None
    defer_loading: bool = False
    max_file_bytes: int | None = None
    max_log_bytes: int | None = 100_000_000
    tool_names: frozenset[str] = _DEFAULT_HARNESS_SHELL_TOOL_NAMES
    metadata_key: str | None = "harness_shell"

    def build_capability(self, session: AcpSessionContext) -> AbstractCapability[AgentDepsT]:
        del session
        try:
            from pydantic_ai_harness.shell import Shell
        except ImportError as exc:
            raise _missing_harness_dependency() from exc
        kwargs: dict[str, Any] = {
            "allowed_commands": list(self.allowed_commands),
            "denied_operators": list(self.denied_operators),
            "default_timeout": self.default_timeout,
            "max_output_chars": self.max_output_chars,
            "persist_cwd": self.persist_cwd,
            "allow_interactive": self.allow_interactive,
            "env": dict(self.env) if self.env is not None else None,
            "denied_env_patterns": list(self.denied_env_patterns),
            "tools": sorted(self._effective_tool_names()),
            "id": self.capability_id,
            "description": self.description,
            "defer_loading": self.defer_loading,
            "max_file_bytes": self.max_file_bytes,
        }
        if self.denied_commands is not None:
            kwargs["denied_commands"] = list(self.denied_commands)
        if self.cwd is not None:
            kwargs["cwd"] = self.cwd
        if self.secret_env is not None:
            kwargs["secret_env"] = dict(self.secret_env)
        if self.max_log_bytes != 100_000_000:
            kwargs["max_log_bytes"] = self.max_log_bytes
        return cast("AbstractCapability[AgentDepsT]", Shell(**kwargs))

    def _effective_tool_names(self) -> frozenset[str]:
        if self.tools is None:
            return self.tool_names
        return frozenset(self.tools)

    def build_agent_capabilities(
        self,
        session: AcpSessionContext,
    ) -> tuple[AbstractCapability[Any], ...]:
        return (self.build_capability(session),)

    def get_projection_maps(self) -> tuple[ProjectionMap, ...]:
        return (HarnessShellProjectionMap(),)

    def get_session_metadata(
        self,
        session: AcpSessionContext,
        agent: RuntimeAgent,
    ) -> dict[str, JsonValue]:
        del session, agent
        return {
            "allow_interactive": self.allow_interactive,
            "allowed_commands": _json_string_list(list(self.allowed_commands)),
            "capability_id": self.capability_id,
            "cwd": str(self.cwd) if self.cwd is not None else None,
            "defer_loading": self.defer_loading,
            "default_timeout": self.default_timeout,
            "description": self.description,
            "denied_commands": (
                _json_string_list(list(self.denied_commands))
                if self.denied_commands is not None
                else None
            ),
            "denied_env_patterns": _json_string_list(list(self.denied_env_patterns)),
            "denied_operators": _json_string_list(list(self.denied_operators)),
            "env_keys": _json_string_list(sorted((self.env or {}).keys())),
            "max_output_chars": self.max_output_chars,
            "max_file_bytes": self.max_file_bytes,
            "persist_cwd": self.persist_cwd,
            "tool_names": _json_string_list(self._effective_tool_names()),
        }

    def get_tool_kind(self, tool_name: str, raw_input: JsonValue | None = None) -> ToolKind | None:
        del raw_input
        return "execute" if tool_name in self._effective_tool_names() else None


@dataclass(slots=True, kw_only=True)
class HarnessCodeModeBridge(CapabilityBridge, Generic[AgentDepsT]):
    tools: ToolSelector[AgentDepsT] = "all"
    max_retries: int = 3
    os_access: CodeModeOS | None = None
    mount: CodeModeMount | None = None
    os_policy: CodeModeOSPolicy | None = None
    resource_limits: CodeModeResourceLimits | Literal["unlimited"] | None = None
    max_tool_calls: int = 100
    allow_final_output: bool = False
    eager: bool = False
    speculate: Sequence[str] | Literal["declared"] | None = None
    dynamic_catalog: bool = False
    capability_id: str | None = None
    description: str | None = None
    defer_loading: bool = False
    tool_names: frozenset[str] = _DEFAULT_HARNESS_CODE_MODE_TOOL_NAMES
    metadata_key: str | None = "harness_code_mode"

    def build_capability(self, session: AcpSessionContext) -> AbstractCapability[AgentDepsT]:
        del session
        try:
            from pydantic_ai_harness.code_mode import CodeMode
        except ImportError as exc:
            raise _missing_harness_dependency("code-mode") from exc
        return cast(
            "AbstractCapability[AgentDepsT]",
            CodeMode(
                tools=cast("Any", self.tools),
                max_retries=self.max_retries,
                os_access=self.os_access,
                mount=self.mount,
                os_policy=self.os_policy,
                resource_limits=self.resource_limits,
                max_tool_calls=self.max_tool_calls,
                allow_final_output=self.allow_final_output,
                eager=self.eager,
                speculate=self.speculate,
                dynamic_catalog=self.dynamic_catalog,
                id=self.capability_id,
                description=self.description,
                defer_loading=self.defer_loading,
            ),
        )

    def build_agent_capabilities(
        self,
        session: AcpSessionContext,
    ) -> tuple[AbstractCapability[Any], ...]:
        return (self.build_capability(session),)

    def get_projection_maps(self) -> tuple[ProjectionMap, ...]:
        return (HarnessCodeModeProjectionMap(),)

    def get_session_metadata(
        self,
        session: AcpSessionContext,
        agent: RuntimeAgent,
    ) -> dict[str, JsonValue]:
        del session, agent
        return {
            "capability_id": self.capability_id,
            "defer_loading": self.defer_loading,
            "description": self.description,
            "dynamic_catalog": self.dynamic_catalog,
            "has_mount": self.mount is not None,
            "has_os_access": self.os_access is not None,
            "max_retries": self.max_retries,
            "tool_names": _json_string_list(self.tool_names),
        }

    def get_tool_kind(self, tool_name: str, raw_input: JsonValue | None = None) -> ToolKind | None:
        del raw_input
        return "execute" if tool_name in self.tool_names else None


@dataclass(slots=True, kw_only=True)
class ImageGenerationBridge(CapabilityBridge, Generic[AgentDepsT]):
    builtin: bool | ImageGenerationTool | Any = True
    local: Any = None
    fallback_model: Model | KnownModelName | str | Callable[..., Any] | None = None
    fallback_subagent_model: Model | KnownModelName | str | Callable[..., Any] | None = None
    background: Literal["transparent", "opaque", "auto"] | None = None
    input_fidelity: Literal["high", "low"] | None = None
    moderation: Literal["auto", "low"] | None = None
    output_compression: int | None = None
    output_format: Literal["png", "webp", "jpeg"] | None = None
    quality: Literal["low", "medium", "high", "auto"] | None = None
    size: Literal["auto", "1024x1024", "1024x1536", "1536x1024", "512", "1K", "2K", "4K"] | None = (
        None
    )
    aspect_ratio: ImageAspectRatio | None = None
    tool_names: frozenset[str] = _DEFAULT_IMAGE_GENERATION_TOOL_NAMES
    metadata_key: str | None = "image_generation"

    def build_capability(
        self,
        session: AcpSessionContext,
    ) -> ImageGeneration[AgentDepsT]:
        del session
        fallback_model = self._resolved_fallback_model()
        kwargs: dict[str, Any] = {
            "native": self.builtin,
            "local": self.local,
            "background": self.background,
            "input_fidelity": self.input_fidelity,
            "moderation": self.moderation,
            "output_compression": self.output_compression,
            "output_format": self.output_format,
            "quality": self.quality,
            "size": self.size,
            "aspect_ratio": self.aspect_ratio,
        }
        fallback_parameter = (
            "fallback_subagent_model"
            if "fallback_subagent_model" in signature(ImageGeneration).parameters
            else "fallback_model"
        )
        kwargs[fallback_parameter] = fallback_model
        return ImageGeneration(**kwargs)

    def _resolved_fallback_model(
        self,
    ) -> Model | KnownModelName | str | Callable[..., Any] | None:
        if self.fallback_model is not None and self.fallback_subagent_model is not None:
            raise ValueError(
                "Set only one of `fallback_subagent_model` or the legacy `fallback_model` alias.",
            )
        if self.fallback_subagent_model is not None:
            return self.fallback_subagent_model
        return self.fallback_model

    def build_agent_capabilities(
        self,
        session: AcpSessionContext,
    ) -> tuple[AbstractCapability[Any], ...]:
        return (self.build_capability(session),)

    def get_session_metadata(
        self,
        session: AcpSessionContext,
        agent: RuntimeAgent,
    ) -> dict[str, JsonValue]:
        del session, agent
        fallback_model = self._resolved_fallback_model()
        return {
            "aspect_ratio": _json_string(self.aspect_ratio),
            "background": _json_string(self.background),
            "fallback_model": _json_string(
                fallback_model if isinstance(fallback_model, str) else None,
            ),
            "input_fidelity": _json_string(self.input_fidelity),
            "moderation": _json_string(self.moderation),
            "output_compression": _json_int(self.output_compression),
            "output_format": _json_string(self.output_format),
            "quality": _json_string(self.quality),
            "size": _json_string(self.size),
            "tool_names": _json_string_list(self.tool_names),
        }

    def get_tool_kind(
        self,
        tool_name: str,
        raw_input: JsonValue | None = None,
    ) -> Literal["execute"] | None:
        del raw_input
        return "execute" if tool_name in self.tool_names else None


@dataclass(slots=True, kw_only=True)
class McpCapabilityBridge(CapabilityBridge, Generic[AgentDepsT]):
    url: str
    builtin: bool | MCPServerTool | Any = True
    local: Any = None
    id: str | None = None
    authorization_token: str | None = None
    headers: dict[str, str] | None = None
    allowed_tools: list[str] | None = None
    description: str | None = None
    tool_name_prefixes: frozenset[str] = _DEFAULT_MCP_TOOL_NAME_PREFIXES
    metadata_key: str | None = "mcp_capability"

    def build_capability(
        self,
        session: AcpSessionContext,
    ) -> MCP[AgentDepsT]:
        del session
        return MCP(
            self.url,
            native=self.builtin,
            local=self.local,
            id=self.id,
            authorization_token=self.authorization_token,
            headers=self.headers,
            allowed_tools=self.allowed_tools,
            description=self.description,
        )

    def build_agent_capabilities(
        self,
        session: AcpSessionContext,
    ) -> tuple[AbstractCapability[Any], ...]:
        return (self.build_capability(session),)

    def get_session_metadata(
        self,
        session: AcpSessionContext,
        agent: RuntimeAgent,
    ) -> dict[str, JsonValue]:
        del session, agent
        return {
            "allowed_tools": _json_string_list(self.allowed_tools),
            "description": _json_string(self.description),
            "has_authorization_token": _json_bool(self.authorization_token is not None),
            "headers": _json_string_list(sorted((self.headers or {}).keys())),
            "server_id": _resolve_mcp_server_id(self.url, self.id),
            "tool_name_prefixes": _json_string_list(self.tool_name_prefixes),
            "url": self.url,
        }

    def get_tool_kind(
        self,
        tool_name: str,
        raw_input: JsonValue | None = None,
    ) -> Literal["execute"] | None:
        del raw_input
        return (
            "execute"
            if any(tool_name.startswith(prefix) for prefix in self.tool_name_prefixes)
            else None
        )


@dataclass(slots=True, kw_only=True)
class ToolsetBridge(CapabilityBridge, Generic[AgentDepsT]):
    toolset: AgentToolset[AgentDepsT]
    metadata_key: str | None = "toolset"

    def build_capability(
        self,
        session: AcpSessionContext,
    ) -> Toolset[AgentDepsT]:
        del session
        return Toolset(toolset=self.toolset)

    def build_agent_capabilities(
        self,
        session: AcpSessionContext,
    ) -> tuple[AbstractCapability[Any], ...]:
        return (self.build_capability(session),)

    def get_session_metadata(
        self,
        session: AcpSessionContext,
        agent: RuntimeAgent,
    ) -> dict[str, JsonValue]:
        del session, agent
        toolset_id = getattr(self.toolset, "id", None)
        return {
            "toolset_id": _json_string(toolset_id if isinstance(toolset_id, str) else None),
            "toolset_type": type(self.toolset).__name__,
        }


@dataclass(slots=True, kw_only=True)
class PrefixToolsBridge(CapabilityBridge, Generic[AgentDepsT]):
    wrapped: AbstractCapability[AgentDepsT]
    prefix: str
    metadata_key: str | None = "prefix_tools"

    def build_capability(
        self,
        session: AcpSessionContext,
    ) -> PrefixTools[AgentDepsT]:
        del session
        return PrefixTools(wrapped=self.wrapped, prefix=self.prefix)

    def build_agent_capabilities(
        self,
        session: AcpSessionContext,
    ) -> tuple[AbstractCapability[Any], ...]:
        return (self.build_capability(session),)

    def get_session_metadata(
        self,
        session: AcpSessionContext,
        agent: RuntimeAgent,
    ) -> dict[str, JsonValue]:
        del session, agent
        return {
            "prefix": self.prefix,
            "wrapped_capability": type(self.wrapped).__name__,
        }

    def get_tool_kind(
        self,
        tool_name: str,
        raw_input: JsonValue | None = None,
    ) -> Literal["execute"] | None:
        del raw_input
        return "execute" if tool_name.startswith(f"{self.prefix}_") else None


@dataclass(slots=True, kw_only=True)
class OpenAICompactionBridge(BufferedCapabilityBridge, Generic[AgentDepsT]):
    stateless: bool | None = None
    token_threshold: int | None = None
    message_count_threshold: int | None = None
    trigger: Callable[[list[ModelMessage]], bool] | None = None
    instructions: str | None = None
    metadata_key: str | None = "openai_compaction"

    def build_capability(
        self,
        session: AcpSessionContext,
    ) -> AbstractCapability[Any]:
        from pydantic_ai.models.openai import OpenAICompaction

        bridge = self

        class _BridgeOpenAICompaction(OpenAICompaction[Any]):
            def __init__(self) -> None:
                OpenAICompaction.__init__(
                    self,
                    stateless=bridge.stateless,
                    token_threshold=bridge.token_threshold,
                    message_count_threshold=bridge.message_count_threshold,
                    trigger=bridge.trigger,
                )

            async def compact_history(
                self,
                ctx: RunContext[Any],
                request: CompactionRequest,
            ) -> CompactionResult | None:
                if not self.stateless:
                    return None
                event_id = bridge._next_event_id(session)
                native = session.supports_compaction_updates()
                if native:
                    await session.emit_compaction(event_id, "in_progress")
                else:
                    bridge._append_updates(
                        session,
                        [
                            ToolCallStart(
                                tool_call_id=event_id,
                                title="Context Compaction",
                                kind="execute",
                                status="in_progress",
                                raw_input={
                                    "provider": "openai",
                                    "instructions": _json_string(bridge.instructions),
                                    "message_count": len(request.messages),
                                },
                            )
                        ],
                    )
                try:
                    result = await OpenAICompaction.compact_history(self, ctx, request)
                except Exception as error:
                    if native:
                        await session.emit_compaction(event_id, "failed", error=str(error))
                    else:
                        bridge._record_progress_event(
                            session,
                            event_id=event_id,
                            title="Context Compaction",
                            status="failed",
                            raw_output=f"Provider: openai\nStatus: failed\nError: {error}",
                        )
                    raise
                if native:
                    await session.emit_compaction(
                        event_id,
                        "completed" if result is not None else "cancelled",
                        summary=[TextContentBlock(text=result.part.content)]
                        if result is not None and result.part.content
                        else None,
                    )
                else:
                    bridge._record_progress_event(
                        session,
                        event_id=event_id,
                        title="Context Compaction",
                        status="completed",
                        raw_output=_format_openai_compaction_output(
                            ModelRequestContext(
                                model=request.conversation_request.model,
                                messages=result.messages
                                if result is not None
                                else request.messages,
                                model_settings=request.conversation_request.settings,
                                model_request_parameters=request.conversation_request.parameters,
                            ),
                        ),
                    )
                return result

            @classmethod
            def get_serialization_name(cls) -> str | None:
                return "OpenAICompaction"

        return _BridgeOpenAICompaction()

    def build_agent_capabilities(
        self,
        session: AcpSessionContext,
    ) -> tuple[AbstractCapability[Any], ...]:
        return (self.build_capability(session),)

    def get_session_metadata(
        self,
        session: AcpSessionContext,
        agent: RuntimeAgent,
    ) -> dict[str, JsonValue]:
        del session, agent
        return {
            "has_trigger": _json_bool(self.trigger is not None),
            "instructions": _json_string(self.instructions),
            "message_count_threshold": _json_int(self.message_count_threshold),
        }


@dataclass(slots=True, kw_only=True)
class AnthropicCompactionBridge(CapabilityBridge, Generic[AgentDepsT]):
    token_threshold: int = 150_000
    instructions: str | None = None
    pause_after_compaction: bool = False
    metadata_key: str | None = "anthropic_compaction"

    def build_capability(
        self,
        session: AcpSessionContext,
    ) -> AbstractCapability[Any]:
        del session
        from pydantic_ai.models.anthropic import AnthropicCompaction

        return AnthropicCompaction(
            token_threshold=self.token_threshold,
            instructions=self.instructions,
            pause_after_compaction=self.pause_after_compaction,
        )

    def build_agent_capabilities(
        self,
        session: AcpSessionContext,
    ) -> tuple[AbstractCapability[Any], ...]:
        return (self.build_capability(session),)

    def get_session_metadata(
        self,
        session: AcpSessionContext,
        agent: RuntimeAgent,
    ) -> dict[str, JsonValue]:
        del session, agent
        return {
            "instructions": _json_string(self.instructions),
            "pause_after_compaction": _json_bool(self.pause_after_compaction),
            "token_threshold": self.token_threshold,
        }


def _should_openai_compact(
    messages: list[ModelMessage],
    *,
    trigger: Callable[[list[ModelMessage]], bool] | None,
    message_count_threshold: int | None,
) -> bool:
    if trigger is not None:
        return trigger(messages)
    if message_count_threshold is not None:
        return len(messages) > message_count_threshold
    return False


def _format_openai_compaction_output(request_context: ModelRequestContext) -> str:
    parts: list[str] = [
        "Provider: openai",
        "Status: history compacted",
        "Compaction payload stored for round-trip.",
    ]
    compacted_part = _extract_compaction_part(request_context.messages)
    if compacted_part is not None and compacted_part.id:
        parts.append(f"Compaction id: {compacted_part.id}")
    return "\n".join(parts)


def _extract_compaction_part(messages: list[ModelMessage]) -> CompactionPart | None:
    for message in messages:
        if not isinstance(message, ModelResponse):
            continue
        for part in message.parts:
            if isinstance(part, CompactionPart):
                return part
    return None


@dataclass(slots=True, kw_only=True)
class WebSearchBridge(CapabilityBridge, Generic[AgentDepsT]):
    builtin: bool | Any = True
    local: Any = None
    search_context_size: Literal["low", "medium", "high"] | None = None
    user_location: WebSearchUserLocation | None = None
    blocked_domains: list[str] | None = None
    allowed_domains: list[str] | None = None
    max_uses: int | None = None
    tool_names: frozenset[str] = _DEFAULT_WEB_SEARCH_TOOL_NAMES
    metadata_key: str | None = "web_search"

    def build_capability(
        self,
        session: AcpSessionContext,
    ) -> WebSearch[AgentDepsT]:
        del session
        return WebSearch(
            native=self.builtin,
            local=self.local,
            search_context_size=self.search_context_size,
            user_location=self.user_location,
            blocked_domains=self.blocked_domains,
            allowed_domains=self.allowed_domains,
            max_uses=self.max_uses,
        )

    def build_agent_capabilities(
        self,
        session: AcpSessionContext,
    ) -> tuple[AbstractCapability[Any], ...]:
        return (self.build_capability(session),)

    def get_session_metadata(
        self,
        session: AcpSessionContext,
        agent: RuntimeAgent,
    ) -> dict[str, JsonValue]:
        del session, agent
        return {
            "allowed_domains": _json_string_list(self.allowed_domains),
            "blocked_domains": _json_string_list(self.blocked_domains),
            "max_uses": self.max_uses,
            "search_context_size": self.search_context_size,
            "tool_names": _json_string_list(self.tool_names),
            "user_location": _json_user_location(self.user_location),
        }

    def get_tool_kind(
        self,
        tool_name: str,
        raw_input: JsonValue | None = None,
    ) -> Literal["search"] | None:
        del raw_input
        return "search" if tool_name in self.tool_names else None


@dataclass(slots=True, kw_only=True)
class WebFetchBridge(CapabilityBridge, Generic[AgentDepsT]):
    builtin: bool | Any = True
    local: Any = None
    allowed_domains: list[str] | None = None
    blocked_domains: list[str] | None = None
    max_uses: int | None = None
    enable_citations: bool | None = None
    max_content_tokens: int | None = None
    tool_names: frozenset[str] = _DEFAULT_WEB_FETCH_TOOL_NAMES
    metadata_key: str | None = "web_fetch"

    def build_capability(
        self,
        session: AcpSessionContext,
    ) -> WebFetch[AgentDepsT]:
        del session
        return WebFetch(
            native=self.builtin,
            local=self.local,
            allowed_domains=self.allowed_domains,
            blocked_domains=self.blocked_domains,
            max_uses=self.max_uses,
            enable_citations=self.enable_citations,
            max_content_tokens=self.max_content_tokens,
        )

    def build_agent_capabilities(
        self,
        session: AcpSessionContext,
    ) -> tuple[AbstractCapability[Any], ...]:
        return (self.build_capability(session),)

    def get_session_metadata(
        self,
        session: AcpSessionContext,
        agent: RuntimeAgent,
    ) -> dict[str, JsonValue]:
        del session, agent
        return {
            "allowed_domains": _json_string_list(self.allowed_domains),
            "blocked_domains": _json_string_list(self.blocked_domains),
            "enable_citations": self.enable_citations,
            "max_content_tokens": self.max_content_tokens,
            "max_uses": self.max_uses,
            "tool_names": _json_string_list(self.tool_names),
        }

    def get_tool_kind(
        self,
        tool_name: str,
        raw_input: JsonValue | None = None,
    ) -> Literal["fetch"] | None:
        del raw_input
        return "fetch" if tool_name in self.tool_names else None
