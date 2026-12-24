# Changelog

ACP Kit uses synchronized versions for `acpkit`, `pydantic-acp`, `langchain-acp`,
`codex-auth-helper`, and `acpremote`.

## [Unreleased]

### Fixed

- `codex-auth-helper` async clients now serve event loops that run at the same time, such as an
  application's loop and one a library runs in its own thread. The HTTP clients the helper owns for
  the Codex API and for token refresh are kept one per loop; previously a request on a second loop
  closed the client that both loops shared, and every later request failed with "Cannot send a
  request, as the client has been closed."

## [2.15.1] - 2026-12-12

### Changed

- Updated the Pydantic AI and Graph compatibility baseline to 2.81.0 and
  synchronized the optional Harness integration on 0.81.0. This resolves the
  conflicting Harness pins in Dependabot PR #92.

## [2.15.0] - 2026-12-12

### Fixed

- Require LangGraph SDK and LangSmith releases that use the maintained `meteorjson`
  fork instead of vulnerable `orjson`, including for independent `langchain-acp` installs.
- LangChain approval interrupts now wait for graph stream exhaustion and checkpoint
  persistence before requesting approval and starting resumed execution. Persistent
  SQLite checkpoints no longer replay stale interrupts on subsequent turns or
  apply a later approval to an earlier rejected tool call. Fixes #94.
- LangChain graph streams close deterministically when a prompt is cancelled or
  a graph, projection, or client callback fails.
- Nested graph interrupt notifications are deduplicated by identity, and parallel
  approvals resume their own interrupt checkpoint instead of sharing flattened decisions.

## [2.14.2] - 2026-12-04

### Fixed

- `codex-auth-helper` accepts `httpx>=0.28.1` again. It uses only httpx's basic client,
  request, response and header types, and its tests pass on httpx 0.28.1. The `>=0.29`
  floor forced httpx 0.29 on applications that pin other httpx-bound libraries (Supabase's
  2.x clients require `httpx<0.29`).

## [2.14.1] - 2026-12-04

### Fixed

- `codex-auth-helper`: HTTP requests in a Responses session now send the session's id as the
  `session_id` header and as `prompt_cache_key`, as the Codex CLI sends its conversation id.
  The Codex backend reuses a cached prompt prefix only across the requests of one session, so
  agent runs over HTTP read almost nothing from the prompt cache before. Values the caller set
  are kept, and requests outside a session are unchanged.

## [2.14.0] - 2026-12-04

### Changed

- Updated the workspace to ACP Python SDK 1.1.0, Pydantic AI and Graph 2.78.0,
  Harness 0.78.0, LangChain 1.5.2, LangGraph 1.2.25, DeepAgents 0.7.44,
  LangChain OpenAI 1.8.5, and OpenAI 3.63.0. The current framework baseline
  replaces the historical Pydantic AI compatibility matrix.
- Replaced removed ACP helper and environment-variable authentication types with
  current generated SDK models and authentication contracts.

### Added

- Capability-gated ACP notices, compaction, client system prompts, Markdown plan
  updates, session deletion, and programmatic tool names. Graph system prompts
  require an application-owned factory that applies the requested instructions.
- Expanded Harness capability configuration and projections, including planning,
  delegated agents, user elicitation, filesystem search, and bounded shell/code mode.
- DeepAgents tool and media projections, native compaction events, and retained
  child history during parent replay through public graph checkpoint APIs.
- Remote forwarding for current SDK session, authentication, provider, and MCP
  routes, preserving non-host capabilities through remote host sanitization.

### Fixed

- Unsupported ACP version negotiation and cancellation before closing active
  LangGraph sessions. Session closure releases active resources while deletion
  removes saved history.
- Codex retry/client-copy behavior, request-local authentication recovery after
  SDK exception redaction, native and legacy HTTP client compatibility, and
  continuation handling under the current Pydantic AI and OpenAI SDKs.
- Owned Codex HTTP and token-refresh clients now release connections before
  their event loop closes, including successive `asyncio.run` calls.

### Security

- Regenerated the complete dependency lock and added explicit patched Brotli and
  brotlicffi constraints. `make check-security` audits the hashed lock export and
  runs in CI and the production validation gate.
- Retained Pydantic AI's FastMCP `<4.2.6` lifecycle constraint; 4.2.5 is the
  current supported exception to otherwise refreshed stable dependencies.

## [1.13.0] - 2026-11-07

### Changed

- `pydantic-acp`, `codex-auth-helper`, and the `acpkit` extras support Pydantic AI through
  2.66.0. The Harness bridge pins `pydantic-ai-harness[code-mode]==0.66.0`.

### Fixed

- `codex-auth-helper` async clients now serve requests on successive event loops, such as
  repeated `asyncio.run` calls or a host that closes its loop between runs. The HTTP clients
  the helper owns for the Codex API and for token refresh are replaced once the loop they last
  ran on has stopped; previously the next request reused a connection bound to that loop and
  failed with `RuntimeError: Event loop is closed`. Closing a client whose loop has stopped no
  longer reports the same error.

## [1.12.0] - 2026-10-30

### Security

- Locked dependencies now resolve patched releases of `authlib` (1.9.1), `brotli`
  (1.2.1), `brotlicffi` (1.2.1.0), `certifi`, `dnspython`, `fastmcp-slim`,
  `filelock`, `mcp` (1.30.0), `opentelemetry-*` (1.45.2), `uv`, and `virtualenv`,
  resolving all open Dependabot advisories.

## [1.11.0] - 2026-10-30

### Added

- `acpremote` accepts a bearer token from a `bearer.<token>` WebSocket
  subprotocol entry so browser clients that cannot set `Authorization` can
  authenticate. The token is never echoed in the handshake response.

### Changed

- `acpremote` WebSocket servers negotiate the `acp.v1` subprotocol when a client
  requests it, which browser clients such as acp-ui require. Clients that omit a
  subprotocol remain supported.

- Pydantic AI compatibility now covers `>=2.9.0,<=2.63.0`; the maintained
  Harness integration targets `pydantic-ai-harness[code-mode]==0.63.0`.
- LangChain baseline is now LangChain 1.4.7, LangGraph 1.2.18, and
  DeepAgents 0.7.32.
- Pydantic AI 2.53 through 2.63 are covered by the CI compatibility matrix.
  `RetryPromptPart` is deprecated upstream; the adapter keeps its legacy
  handling for older releases and reports `ToolReturnPart(outcome='retried')`
  as a failed tool call.

## [1.10.0] - 2026-09-30

### Added

- Adapter `web` extras and deployment documentation for ACP 0.12's official
  Streamable HTTP and WebSocket transports.
- `HarnessLocalWorkspaceBridge` supplies the explicit workspace context required
  by Harness 0.52 filesystem and shell capabilities.

### Changed

- ACP-facing packages now target `agent-client-protocol==0.12.1`, including
  schema v1.19 extensible-union handling and ordered session updates.
- Pydantic AI compatibility now covers `>=2.9.0,<=2.52.0`; the maintained
  Harness integration targets `pydantic-ai-harness[code-mode]==0.52.0`.
- Locked transitive dependencies now require patched `urllib3>=2.8.0` and
  `PyJWT>=2.14.0` releases.
- Harness bridges expose the current filesystem and shell limits, tool selectors,
  `read_only_patterns`, and the renamed image-generation fallback model surface.

### Fixed

- Plan and ACP MCP identifiers use the ACP 0.12 Python names `plan_id` and
  `server_id` while retaining the protocol's `planId` and `serverId` wire keys.
- Unknown ACP 0.12 elicitation actions fail as typed invalid responses instead of
  reaching an exhaustiveness assertion.
- Adapter-owned event projections retain strict input validation despite the ACP
  SDK's new lenient deserialization behavior.

## [1.9.0] - 2026-09-10

### Added

- `AdapterConfig.max_deferred_approval_rounds` makes the safety bound for
  consecutive Pydantic approval/resume cycles configurable, with a validated
  default of 128.

### Changed

- Pydantic AI compatibility declarations, lock data, documentation, local
  checks, and CI now cover `>=2.9.0,<=2.40.0`.
- The maintained Harness integration now targets
  `pydantic-ai-harness[code-mode]==0.29.0` and its Pydantic AI 2.38+ runtime.

### Fixed

- Prompt failures and cancellations emit terminal failed updates for tool calls
  opened by the interrupted prompt without closing calls that predated it.
- Codex transport recovery tests cover transient WebSocket classification,
  input metadata, and streaming connection behavior.
- Pydantic AI 2.40 hook tests follow the current `on_event` registration
  contract.

## [1.8.0] - 2026-09-07

### Added

- Codex Responses WebSocket sessions with explicit connection ownership,
  append-only response continuation, and equivalent Pydantic AI and LangChain
  integration. HTTP remains the default; Responses Lite is an explicit option.
- Content-free physical request metrics, helper identity/routing headers, and
  logical user-turn state propagation across tool round-trips.
- Optional Pydantic ACP agent-source hooks for prompt scope, history ownership,
  and session cleanup.

### Changed

- Pydantic AI compatibility declarations, local checks, and CI now cover
  `>=2.9.0,<=2.36.0`.
- Explicit version bumps can complete an interrupted bump when all version
  files contain either the requested target or one common previous version.

### Fixed

- Non-streaming Codex model responses recover transient WebSocket failures with
  bounded reconnects and opt-in HTTP fallback, preserving completed local tool
  results. Exposed streams, cancellation and provider-hosted tools are not replayed.
- LangChain WebSocket factories select buffered `ainvoke` versus live `astream`
  automatically unless the caller explicitly overrides streaming.
- Published releases can be retried through workflow dispatch using their tag,
  with the same validation, build, smoke tests and trusted publishing checks.
- Codex authentication recovery reloads same-account credentials before a
  bounded refresh, without replaying ambiguous sends or accepted streams.
- Default Pydantic instructions no longer insert synthetic history messages;
  streamed output and the LangChain streaming option are preserved.
- MCP server conversion carries declared HTTP/SSE request options through
  the Pydantic ACP bridge.

## [1.7.0] - 2026-08-18

### Added

- `codex-auth-helper` now exposes real incremental Pydantic AI streaming through
  `CodexResponsesModel.request_stream()` and enables LangChain model streaming by default. The
  LangChain factory accepts `streaming=False` for consumers that explicitly require its
  non-streaming path.
- Harness filesystem, shell, and CodeMode bridges now forward Harness 0.22 capability IDs,
  descriptions, and deferred-loading settings. The filesystem bridge also exposes Harness's
  read-only mode.

### Changed

- All workspace packages are versioned at 1.7.0.
- `pydantic-acp` now supports `pydantic-ai-slim>=2.9.0,<=2.31.1`; runtime, type-check, and CI
  matrices cover each published release in that range.
- The maintained Harness integration now targets `pydantic-ai-harness[code-mode]==0.22.0` through
  its public `FileSystem`, `Shell`, and `CodeMode` capability APIs.

### Fixed

- Codex default instructions are now supplied as current Pydantic AI instruction parts under
  Pydantic AI 2.31, preventing the Responses request from silently omitting required instructions.
- Streaming tests now prove that the first Codex text delta is observable before the terminal
  response event instead of only asserting that `stream=True` was sent.

## [1.6.1] - 2026-08-05

### Added

- `pydantic-acp` now exports `ContextualExtensionRouter` and immutable
  `ExtensionContext`, giving custom methods and notifications access to the
  public connected ACP client, negotiated protocol version, client
  capabilities, and peer implementation metadata without exposing private
  adapter state. Legacy `ExtensionRouter` implementations remain unchanged.
- `acpkit run --addr` and `acpremote mirror` now expose an explicit
  `--unstable-protocol` option for registering ACP 0.11 unstable client routes
  on the receiving upstream mirror connection.

### Changed

- Typed elicitation fallbacks now preserve explicit accepted, declined, and
  cancelled result variants. Accepted values must match an offered choice;
  returning a plain choice value is deprecated and subject to the same
  validation, so neither path can produce an impossible selection.
- Authentication methods are materialized and validated once per
  initialization, filtered by client capability, and snapshotted per
  connection. Authentication rejects unadvertised IDs before invoking the
  provider.

### Fixed

- Concurrent ACP connections now isolate extension context, initialization
  metadata, client capabilities, and advertised authentication methods.
- Remote mirror documentation and integration coverage now identify the
  receiving client connection, rather than the sending agent, as the endpoint
  that must register unstable elicitation routes.

## [1.6.0] - 2026-08-05

### Added

- `pydantic-acp` now exposes typed `ExtensionRouter` and
  `AuthenticationProvider` strategies through `AdapterConfig`, allowing custom
  ACP methods, notifications, and authentication without subclassing the
  adapter. Defaults remain backward compatible, structured `RequestError`
  values pass through unchanged, and ACP 0.11 terminal auth methods are
  advertised only to capable clients.
- `AcpSessionContext.ask_choice()` compiles typed single-choice values to ACP
  form elicitation, returns distinct accepted, declined, and cancelled results,
  validates accepted client responses, and supports an explicit sync or async
  fallback for clients without form elicitation.
- `acpremote.TransportOptions.use_unstable_protocol` forwards the ACP SDK opt-in
  required by ACP 0.11 elicitation routes on object-based client and server
  connections.

### Changed

- `pydantic-acp` now supports `pydantic-ai-slim>=2.9.0,<=2.23.0`; runtime,
  type-check, and CI compatibility matrices include 2.23.0.

## [1.5.2] - 2026-08-01

### Changed

- `pydantic-acp` now supports `pydantic-ai-slim>=2.9.0,<=2.22.0`; runtime and
  type-check compatibility coverage includes every supported minor through
  2.22.0.
- Development and the `pydantic-acp[harness]` extra now use
  `pydantic-ai-harness[code-mode]==0.15.0`.

## [1.5.1] - 2026-07-24

### Added

- `pydantic-acp`'s `AcpProvider` recovers from an `auth_required` (`-32000`)
  rejection of `session/new` by running the ACP `authenticate` flow — using an
  advertised agent-managed method or an explicit `auth_method_id=` — and
  retrying session creation once. Environment-variable and terminal methods
  remain client-owned because they require credential injection or an
  interactive process.
- Public `AcpProvider.ensure_session()` and `AcpProvider.set_session_mode()`
  bootstrap a session and select a session mode without sending a prompt turn,
  so callers no longer reach into the private `_ensure_session`.
- Opt-in `AcpProvider(raise_on_empty_turn=True)` raises
  `UnexpectedModelBehavior` with an ACP-specific diagnostic when a text-output
  turn yields no visible text. The default remains `False`, preserving the
  empty-response contract.

### Fixed

- `pydantic-acp`'s `request_prompt` propagates the ACP agent's real error
  (rate limit, auth rejection, upstream API failure) by unwrapping single-child
  anyio TaskGroup exception wrappers and dropping matching TaskGroup
  `__context__` noise, while preserving unrelated aggregate errors and
  cancellation.

## [1.5.0] - 2026-07-24

### Changed

- `pydantic-acp` now supports `pydantic-ai-slim>=2.9.0,<=2.16.0`. The runtime
  and type-check matrix covers every supported Pydantic AI minor from 2.9.0
  through 2.16.0; pre-2.9.0 matrix entries are no longer exercised.
- Development and CI now use `pydantic-ai-harness[code-mode]==0.10.0`.
- GitHub Actions workflows use `actions/setup-python@v7`.

## [1.4.0] - 2026-07-15

### Changed

- All ACP-facing packages now require `agent-client-protocol==0.11.0` and use
  its public Python SDK contracts.
- `pydantic-acp` and `langchain-acp` expose adapter-owned `AdapterModel`
  values instead of the removed SDK `ModelInfo` surface. Model selection is
  negotiated through the standard selectable `"model"` session config option,
  not the removed wire-level `session/set_model` request.
- Plan emission defaults to complete `AgentPlanUpdate` messages. When
  `AdapterConfig(plan_update_mode="content")` is selected, adapters emit
  content/removal deltas only after the client advertises the ACP `plan`
  capability; otherwise they retain complete-update behavior.
- Session lifecycle now persists ACP 0.11 `additional_directories` and
  `AcpMcpServer` descriptors across new, load, fork, and resume flows.

### Added

- Typed form and URL elicitation forwarding through `AcpSessionContext`, with
  explicit client capability checks and ACP host delegation support for the
  Pydantic provider bridge.
- `AcpMcpServer` descriptors appear in persisted session state and
  `/mcp-servers` inspection output. They remain host-owned descriptors: ACP
  Kit does not claim ACP-MCP transport support without a public SDK router.
- `acpremote` mirrors the ACP 0.11 lifecycle, config-option model selection,
  elicitation callbacks, descriptor types, and protocol-correct client method
  signatures.
- Updated Pydantic and LangChain examples, package READMEs, guides, and agent
  skills covering config-option selection, capability-gated plans, additional
  directories, typed elicitation, and the ACP-MCP ownership boundary.

### Fixed

- Client filesystem, terminal, permission, and prompt delegation now use the
  ACP 0.11 positional contract, preventing session identifiers from being
  interpreted as file paths in direct SDK callers.
- The maintained test harness accepts ACP 0.11 MCP descriptor variants, and
  full repository coverage validates all public migration paths.

## [1.3.0] - 2026-07-15

### Changed

- `pydantic-acp` now supports `pydantic-ai-slim>=2.0.0,<=2.9.1`; the runtime
  and type-check matrix covers every supported Pydantic AI 2.x minor through
  2.9.1.
- Development and CI now use `pydantic-ai-harness[code-mode]==0.7.0`.

### Fixed

- Harness bridge coverage now constructs real `FileSystem`, `Shell`, and
  `CodeMode` capabilities, guarding the public upstream imports and constructor
  contracts used by ACP Kit.

## [1.2.0] - 2026-07-09

### Added

- `pydantic-acp` now exposes `SessionMcpBridge`, allowing ACP
  `session/new.mcpServers` payloads to become real Pydantic AI MCP toolsets
  instead of only appearing in `/mcp-servers` session metadata.
- Pydantic examples and docs now include a session MCP agent showing
  client-provided stdio, streamable HTTP, and SSE MCP server wiring.

### Fixed

- ACP-backed Pydantic model responses now tolerate prompt response and
  `session_update` notification ordering differences, avoiding empty text
  responses from stdio ACP command agents.
- Session MCP serialization now preserves stdio environment variables and
  HTTP/SSE headers for connection setup while documenting secret-safe metadata
  behavior.

## [1.1.1] - 2026-07-09

### Added

- `pydantic-acp` now exposes `create_acp_model(...)`, allowing ACP agents to be
  consumed as Pydantic AI models through the public factory surface.
- `create_acp_model(acp_command=...)` can launch a local stdio ACP command and
  use it as an ACP-backed Pydantic AI model, enabling external ACP agent servers
  to participate in Pydantic AI orchestration.

### Fixed

- ACP-backed model tests now validate command transport and cleanup at the model
  boundary instead of depending on Pydantic AI output retry formatting details.
- Coverage metadata now reflects full line and branch coverage for the ACP
  provider and stdio command bridge paths.

## [1.1.0] - 2026-07-07

### Added

- Pydantic AI v2 ACP client provider bridge (`AcpProvider`, `AcpModel`,
  `AcpHostBridge`) in `pydantic-acp`, enabling ACP agents to be consumed as
  Pydantic AI providers with model profiles, streaming, tool calls, approvals,
  sessions, and projections.
- Public export of the provider bridge surface from `pydantic_acp`.

### Changed

- `pydantic-acp` now requires Pydantic AI v2.
- Dev dependency aligned with Pydantic AI v2.
- `AcpProvider` construction now uses the explicit `acp_agent=` keyword for
  ACP agent instances.
- `provider.model()` now leaves ACP model selection to the wrapped agent's
  session default; pass a concrete model name only when the ACP agent accepts
  that `session/set_model` id.
- Maintained examples now write generated workspaces and local session state
  under `agent_demos/`, with `.gitignore` ignoring that single runtime output
  directory.
- Workspace packages synchronized to `1.1.0`.

### Fixed

- Type-safety and forward-reference handling in the ACP provider bridge.
- Default ACP provider models no longer send `session/set_model("agent")` to
  wrapped ACP agents that reject `"agent"` as an explicit remote model id.
- `AcpProvider.model(history_mode=...)` no longer mutates the provider-wide
  default history mode for other model instances created from the same
  provider.

## [1.0.0] - 2026-07-03

This is the first stable release of the synchronized ACP Kit workspace.

### Added

- Pydantic AI 2.0 through 2.4 compatibility, including agent capabilities,
  harness-backed filesystem, shell, and code-mode bridges, prompt resources,
  approvals, model and mode controls, native plans, hooks, and projections.
- LangChain 1.3, LangGraph 1.2, and DeepAgents 0.6 integration with graph
  factories, session persistence, approvals, native plans, capability bridges,
  structured event projection, and tool projection maps.
- `acpremote` SDK and CLI support for exposing ACP agents or stdio commands over
  WebSocket and mirroring remote ACP endpoints locally.
- `codex-auth-helper` factories for Pydantic AI Responses models and LangChain
  chat models using local Codex authentication.
- Explicit public API inventories through package-level `__all__` declarations.

### Changed

- All workspace packages now report `1.0.0` and use production/stable package
  metadata.
- Root extras require matching v1 adapter, helper, and transport packages.
- Release validation now checks synchronized versions, tag alignment, changelog
  coverage, built artifact metadata, and clean-environment installation.
- Maintained examples and skills now document production boundaries, persistent
  sessions, workspace confinement, authentication, and real-model configuration.

### Fixed

- LangChain cancellation now interrupts blocked graph streams while preserving
  normal external task cancellation.
- LangChain session reload preserves existing MCP servers when the caller omits
  replacement state.
- Streamed LangChain tool calls wait for complete JSON arguments before emitting
  a truthful tool-call start.
- Pydantic session titles are emitted consistently after the first prompt.
- Codex token refresh is serialized across sync and async callers, and Responses
  models always disable server-side storage.
- Remote metadata fetches are bounded and WebSocket, ACP stream, reconnect, and
  failure paths close every owned resource deterministically.
- CLI target import failures retain actionable root-cause details.

[1.3.0]: https://github.com/vcoderun/acpkit/releases/tag/v1.3.0
[1.4.0]: https://github.com/vcoderun/acpkit/releases/tag/v1.4.0
[1.2.0]: https://github.com/vcoderun/acpkit/releases/tag/v1.2.0
[1.1.1]: https://github.com/vcoderun/acpkit/releases/tag/v1.1.1
[1.1.0]: https://github.com/vcoderun/acpkit/releases/tag/v1.1.0
[1.0.0]: https://github.com/vcoderun/acpkit/releases/tag/v1.0.0
