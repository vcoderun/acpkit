# LangChain ACP Session State And Lifecycle

`langchain-acp` treats session lifecycle as first-class adapter state.

Supported lifecycle operations:

- new session
- load session
- list sessions
- fork session
- resume session
- close session
- delete session

This is not transport bookkeeping. Session state affects graph rebuilds,
projection behavior, plan state, and config surface.

## ACP v1 Session Contract

`langchain-acp` targets ACP Python SDK `1.1.0` and schema v1.35.0. The adapter uses
`session/set_config_option` for model and mode selection; the removed
`session/set_model` RPC is not sent on the wire. Config options are emitted
only when the client advertises `session.configOptions`, and boolean options
also require `session.configOptions.boolean`.

`AdapterConfig(plan_update_mode="full")` remains the default. Set
`plan_update_mode="content"` only when incremental plan reconciliation is
useful: the adapter emits `plan_update` and `plan_removed` when the client
advertises `plan`, otherwise it safely falls back to the full `plan` update. `markdown` sends
the stored Markdown plan; `auto` prefers Markdown when available. An optional absolute
`plan_markdown_path` supplies the backing file path without replacing the inline content.

## SessionStore

Approval interrupts are resolved only after the current graph stream has finished
and its pending checkpoint writes have completed. The adapter then starts the
resume stream; graph sources do not need a drain-on-interrupt wrapper. Graph
streams are explicitly closed on cancellation and projection or client errors.
Application-owned checkpointers must remain open for the entire prompt lifecycle,
including approval and resumed execution.
Nested notifications of the same interrupt request approval once. Parallel
interrupts receive separate resume values keyed by interrupt ID, so an approval
for one branch cannot approve a rejected call in another branch.

The adapter uses a `SessionStore` abstraction:

- `MemorySessionStore`
- `FileSessionStore`

Use `MemorySessionStore` for tests and disposable processes. Use
`FileSessionStore` when ACP sessions must survive process restarts or should be
inspectable on disk.

## What A Session Carries

Stored session state includes:

- `cwd`
- `additional_directories`
- session-local model id
- session-local mode id
- config values
- plan state
- client system prompt

`FileSessionStore` persists those values as local JSON files. File-backed session ids are restricted
to ASCII letters, digits, `_`, and `-`, with a 128-character limit, so a client-supplied session id
cannot escape the configured store root.
- MCP server definitions
- transcript updates
- metadata

That state is represented through `AcpSessionContext` and replayed back into the
runtime when a session is reloaded.

`AcpSessionContext` is the same object the adapter passes to `graph_factory`,
providers, and replay-sensitive runtime seams.

The adapter persists `additional_directories` through new, load, fork, resume,
and list responses so a graph factory can treat declared sibling worktrees as
session input without losing them across reconnects.

## ACP-Transport MCP Descriptors

ACP accepts an `AcpMcpServer` descriptor during session creation. The
adapter preserves it in session state and exposes it through `/mcp-servers`,
but does not create a connection or advertise `McpCapabilities.acp`. The adapter does not
implement the SDK's experimental stateless MCP-over-ACP router.

```python
from acp.schema import AcpMcpServer

delegated_agent = AcpMcpServer(
    server_id="workspace-reviewer",
    name="Workspace reviewer",
    type="acp",
)

response = await acp_agent.new_session(
    cwd="/workspace",
    mcp_servers=[delegated_agent],
)
```

Use the descriptor when a host owns the delegated ACP connection. For
tool-executing MCP integrations, use the HTTP, SSE, or stdio forms supported
by the active graph/tool bridge.

## Typed Elicitation

Graph factories and providers can use the typed session context to request
form or URL input from a capable ACP client:

```python
from acp.schema import (
    ElicitationFormSessionMode,
    ElicitationSchema,
)
from langchain_acp import AcpSessionContext


async def request_confirmation(session: AcpSessionContext) -> None:
    mode = ElicitationFormSessionMode(
        session_id=session.session_id,
        requested_schema=ElicitationSchema(),
    )
    await session.create_elicitation("Confirm deployment", mode)
```

The context checks `ClientCapabilities.elicitation` before forwarding the
request and raises an ACP request error when the client or mode is unavailable.

## Transcript Replay

`replay_history_on_load=True` means the adapter replays stored transcript state
into the next graph run instead of treating previous ACP turns as disposable UI
history.

That matters when:

- a graph factory rebuilds a graph from session state
- a session-local model or mode changes over time
- plan state must persist across restarts

## Graph Ownership And Session Rebuilds

LangChain session lifecycle is tied to graph ownership:

- `graph=...` means one static compiled graph
- `graph_factory=session -> graph` means session-aware rebuild
- `graph_source=...` gives you a custom retrieval seam

If session state should change the upstream graph, use `graph_factory=` or a
custom `GraphSource`.

### Client System Prompts

Enable `AdapterConfig(allow_system_prompt=True)` only with a factory or custom source that
honors the session prompt. Pass `session.render_system_prompt(default_instructions)` to
`create_agent(system_prompt=...)` or `create_deep_agent(system_prompt=...)`. The helper appends
the client's text or replaces the defaults for `override`; unsupported modes and non-text
blocks are rejected before changing session state. The typed prompt persists across reloads.

### Notices And Compaction

`await session.emit_notice("Retrying", severity="warning")` sends a live notification only
when the client advertises `session.notices`. Notices are excluded from transcript replay.
`await session.emit_compaction("compact-1", "completed", summary=[TextContentBlock(text="...")])`
reports actual compaction only when `session.compaction` is advertised and retains the update
for replay. Both methods return whether an update was sent.

DeepAgents summary events are mapped automatically from their real summarization state.
Repeated updates carrying the same summary are deduplicated per session.

### DeepAgents Child Sessions

When a client advertises `subagents`, completed DeepAgents `task` calls with a real checkpoint
namespace announce a child session and attach its session reference to the tool result.
Loading the parent replays the child association and retained actual LangGraph checkpoint
history to a client that supports subagents. Child sessions are excluded from the top-level
session list. Client-initiated child loading, resuming, prompting, closing, and deleting are
rejected; loading and resuming would attach a runtime and are not read-only operations.
A source must retain its graph checkpointer for child history to remain available.

### Closing And Resource Ownership

`session/close` cancels active graph work and waits for its cleanup while retaining session
history for later loading or resuming. A custom source can implement `GraphSessionLifecycle.close_session(session)` to release
resources it owns. The adapter does not close shared application resources implicitly.
`session/delete` additionally removes the selected session, child-session records, and any
adapter-owned checkpoint history. Deletion is idempotent for unknown session IDs; an external
checkpoint backend remains application-owned.

## Example: Durable Session Store

```python
from pathlib import Path

from langchain.agents import create_agent
from langchain_acp import (
    AcpSessionContext,
    AdapterConfig,
    CompiledAgentGraph,
    FileSessionStore,
    run_acp,
)


def graph_from_session(session: AcpSessionContext) -> CompiledAgentGraph:
    model_name = session.session_model_id or "openai:gpt-5-mini"
    return create_agent(model=model_name, tools=[])


config = AdapterConfig(
    session_store=FileSessionStore(root=Path(".acpkit/langchain-sessions")),
    replay_history_on_load=True,
)

run_acp(graph_factory=graph_from_session, config=config)
```

## Fork And Resume Semantics

Forking clones the persisted ACP session state into a new session id and new
`cwd`, and copies the graph's latest completed checkpoint through public LangGraph APIs.
Forking while graph work is pending or interrupted is rejected rather than creating an
unresumable branch. Resuming keeps the original session identity and reloads the persisted state.

Graphs without an application-provided checkpointer share an adapter-owned in-memory
checkpointer keyed by session ID. This retains actual model history across factory rebuilds
and prompt turns. Persisted ACP transcripts do not replace a durable graph checkpointer:
provide one in the graph factory when graph execution state must survive a process restart.

Use:

- fork when the user wants a branch
- resume when the user wants continuity

## Common Failure Modes

- using a static graph when ACP session state is supposed to rebuild runtime
  behavior
- persisting transcript state but disabling replay when later turns still depend
  on previous session-local controls
- storing plan state in the host app but forgetting to reflect it through
  `PlanProvider` or native plan persistence
