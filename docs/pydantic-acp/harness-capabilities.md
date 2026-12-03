## Harness-backed Capabilities

`pydantic-acp` can expose `pydantic-ai-harness` capability tools through ACP without
rewriting your underlying `pydantic_ai.Agent`.

This is the supported path when you want a Pydantic agent to use:

- workspace-scoped filesystem tools
- bounded shell execution
- optional CodeMode execution tools
- native planning and retained plan state
- structured questions through ACP elicitation
- real delegated-agent task lifecycle updates

ACP Kit validates its maintained harness bridge surface against
`pydantic-ai-harness[code-mode]==0.78.0`. The bridges use public capability imports;
capabilities such as Memory and Guardrails remain available to the underlying agent without
being reimplemented as ACP Kit-specific tool bridges.

Harness 0.78.0 requires `pydantic-ai-slim==2.78.0`. It supplies capabilities for an
ordinary Pydantic Agent, not a separate Harness runtime object. Do not install
Harness's `acp` extra with ACP Kit: that extra requires an older ACP SDK, whereas
this adapter targets SDK 1.1.0.

The adapter surface is split in two parts:

- bridges add real upstream tool capability to the Pydantic runtime
- projection maps turn those tool calls into cleaner ACP-visible transcript updates

Public harness seams:

- `HarnessLocalWorkspaceBridge`
- `HarnessFileSystemBridge`
- `HarnessShellBridge`
- `HarnessCodeModeBridge`
- `HarnessPlanningBridge`
- `HarnessAskUserBridge`
- `HarnessSubAgentsBridge`
- `HarnessFileSystemProjectionMap`
- `HarnessShellProjectionMap`
- `HarnessCodeModeProjectionMap`
- `HarnessDelegationProjectionMap`

Source references:

- [Example agent](https://github.com/vcoderun/acpkit/blob/main/examples/pydantic/mock_harness_agent.py)
- [Package README](https://github.com/vcoderun/acpkit/blob/main/packages/adapters/pydantic-acp/README.md)

## Install

Production install with harness support:

```bash
uv add "pydantic-acp[harness]"
```

```bash
pip install "pydantic-acp[harness]"
```

If you also want CodeMode tools:

```bash
uv add "pydantic-ai-harness[code-mode]"
```

```bash
pip install "pydantic-ai-harness[code-mode]"
```

## Minimal Setup

This shape exposes filesystem and shell tools only:

```python
from pathlib import Path

from pydantic_ai import Agent
from pydantic_acp import (
    AdapterConfig,
    HarnessFileSystemBridge,
    HarnessLocalWorkspaceBridge,
    HarnessShellBridge,
    MemorySessionStore,
    run_acp,
)

workspace_root = Path("agent_demos/harness-agent")

agent = Agent(
    "openai:gpt-5",
    name="harness-agent",
    instructions="Use filesystem and shell tools inside the workspace only.",
)

run_acp(
    agent=agent,
    config=AdapterConfig(
        session_store=MemorySessionStore(),
        capability_bridges=[
            HarnessLocalWorkspaceBridge(
                working_dir=workspace_root,
                capability_id="workspace",
                description="Set the working directory used by Harness tools.",
            ),
            HarnessFileSystemBridge(
                root_dir=workspace_root,
                read_only=True,
                capability_id="workspace-files",
                description="Read files in the ACP session workspace.",
                defer_loading=True,
            ),
            HarnessShellBridge(
                capability_id="workspace-shell",
                description="Run bounded workspace commands.",
                defer_loading=True,
            ),
        ],
    ),
)
```

Use `agent_factory=` instead of a single shared `Agent(...)` when the harness workspace,
instructions, or enabled capability set should vary by ACP session.

Workspace ownership is explicit. `HarnessLocalWorkspaceBridge` supplies the
`RunContext.workspace` required by filesystem and shell capabilities. `HarnessFileSystemBridge.root_dir`
is a containment boundary; it does not change the process working directory. The shell
`cwd` option is passed to the current Harness capability.

Capability metadata is available directly on every maintained bridge:

- `capability_id` maps to the Harness capability `id`
- `description` supplies the capability-level model description
- `defer_loading=True` keeps the capability out of the initial tool surface until Harness loads it
- `read_only=True` prevents mutating filesystem tools from being exposed

`HarnessFileSystemBridge.read_only_patterns` maps to Harness's current API. The legacy
`protected_patterns` name remains accepted as an alias, but callers must not set both. The bridge
also exposes `max_read_chars`, `max_image_side`, list/search/find limits, `content_hashes`,
selected `tools`, and `max_retries`. Select `tools=("list_files", "grep")` for the
ripgrep-backed search surface. Legacy tool defaults are preserved.

`HarnessShellBridge` exposes selected `tools`, including the unified `"shell"` tool,
`max_file_bytes`, `max_log_bytes`, and `secret_env`. Secret values are neither represented
nor published as session metadata. `HarnessCodeModeBridge` forwards typed `os_policy`,
`resource_limits`, `max_tool_calls`, `allow_final_output`, `eager`, and `speculate` settings.

These settings affect the upstream Harness capability itself. Projection maps remain responsible
only for rendering its tool activity over ACP.

## CodeMode Should Usually Stay Opt-in

`HarnessCodeModeBridge` adds a much stronger execution surface than plain file and shell tools.
Keep it off by default unless the run explicitly needs it.

The maintained example follows that rule:

- `acp_agent` exposes filesystem and shell only
- `python -m examples.pydantic.mock_harness_agent --codemode` adds `HarnessCodeModeBridge`

That means ACP clients do not see CodeMode unless you intentionally start the example in that mode.

## Projection Behavior

Bridges make the tools callable. Projection maps decide how ACP clients see their activity.

Recommended harness projection stack:

```python
from pydantic_acp import (
    AdapterConfig,
    HarnessCodeModeProjectionMap,
    HarnessFileSystemProjectionMap,
    HarnessShellProjectionMap,
    run_acp,
)

run_acp(
    agent=agent,
    config=AdapterConfig(
        projection_maps=[
            HarnessFileSystemProjectionMap(),
            HarnessShellProjectionMap(),
            HarnessCodeModeProjectionMap(),
        ],
    ),
)
```

Current harness-specific behavior:

- `read_file` and `file_info` render read-specific cards instead of pretending the
  read was a diff
- `write_file` and `edit_file` render write-oriented updates
- `list_directory`, `search_files`, `find_files`, `list_files`, and `grep` render workspace search summaries
- shell tools render command execution status and bounded output previews
- CodeMode tools render execution-oriented cards instead of raw tool payloads
- planning and delegation tools retain their real plan/task identity and state

If you omit the harness projection maps, the tools still work, but ACP transcript rendering is less
intentional.

## A Session-aware Pattern

Use a factory when the workspace root or instructions should be derived from ACP session state:

```python
from pathlib import Path

from pydantic_ai import Agent
from pydantic_acp import AcpSessionContext, AdapterConfig, MemorySessionStore, run_acp


def build_agent(session: AcpSessionContext) -> Agent[None, str]:
    workspace_root = Path(".workspaces") / session.session_id
    return Agent(
        "openai:gpt-5",
        name="workspace-agent",
        instructions=f"Work inside {workspace_root.name} only.",
    )


run_acp(
    agent_factory=build_agent,
    config=AdapterConfig(session_store=MemorySessionStore()),
)
```

Pair that with session-specific harness bridges when the capability surface should follow the same
workspace boundary.

## Planning, Questions, And Delegation

`HarnessPlanningBridge` contributes the real Harness `Planning` capability and maps its
events to ACP plan updates. Its per-session plan store survives prompt-time factory rebuilds;
close saves the plan state and releases the live bridge store. An optional `store_factory`
can supply an application-owned plan backend.

`HarnessAskUserBridge` contributes `AskUser` with an ACP form-backed answer callback. It
supports text, single-select, multi-select, and allowed custom answers, preserving declined
and cancelled outcomes. The connected client must advertise form elicitation. `timeout`
bounds the user interaction when configured.

`HarnessSubAgentsBridge(agents=[...])` accepts public Harness `SubAgent` definitions. It
retains delegated approvals and emits real running, requires-action, and idle child states
when the client advertises `subagents`. Async tasks use their native task IDs; synchronous
delegation uses the framework's tool-call identity scoped to the parent session. It does not
invent cancel capability for a task it cannot cancel. The parent retains child associations
for capability-aware replay; complete child history is not promised.

These bridges participate in the existing factory construction seam:

```python
from pydantic_ai import Agent
from pydantic_acp import (
    AcpSessionContext,
    AdapterConfig,
    AgentBridgeBuilder,
    HarnessAskUserBridge,
    HarnessPlanningBridge,
    create_acp_agent,
)

bridges = [HarnessPlanningBridge(), HarnessAskUserBridge(timeout=120)]


def build_agent(session: AcpSessionContext) -> Agent[None, str]:
    contributions = AgentBridgeBuilder[None](session=session, capability_bridges=bridges).build()
    return Agent(
        "openai:gpt-5",
        deps_type=type(None),
        instructions=session.render_system_prompt("Help with the current workspace."),
        capabilities=contributions.capabilities,
    )


acp_agent = create_acp_agent(
    agent_factory=build_agent,
    config=AdapterConfig(capability_bridges=bridges, allow_system_prompt=True),
)
```

`AgentBridgeBuilder` installs capabilities into the runtime; `AdapterConfig` contributes
their projections, lifecycle callbacks, and ACP-visible metadata. Use the same bridge instances
in both places when the bridge retains per-session state.

## Maintained Example

The maintained runnable example is:

- [mock_harness_agent.py](https://github.com/vcoderun/acpkit/blob/main/examples/pydantic/mock_harness_agent.py)

It demonstrates:

- real `pydantic-ai-harness` bridges instead of mock tools
- default filesystem and shell capability exposure
- opt-in CodeMode via `--codemode`
- provider-backed model override with `ACP_HARNESS_MODEL`
- Codex-backed model construction with `ACP_HARNESS_CODEX_MODEL`

Native ACP target:

```bash
uv run acpkit run examples.pydantic.mock_harness_agent:acp_agent
```

CodeMode run:

```bash
uv run python -m examples.pydantic.mock_harness_agent --codemode
```

## Practical Guardrails

Good defaults for harness-backed agents:

- set a narrow `root_dir` for filesystem access
- add one explicit workspace provider, normally `HarnessLocalWorkspaceBridge`
- deny obviously dangerous shell commands up front
- keep shell output capped
- leave `persist_cwd=False` unless session-local directory drift is required
- make CodeMode opt-in instead of always-on
- use projection maps so ACP clients see readable tool activity rather than raw payloads
