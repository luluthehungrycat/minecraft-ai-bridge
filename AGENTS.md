# AGENTS.md — AI Handoff Notes

> This file is for AI agents working on this project. It captures what's been done, what needs work, design decisions, and conventions.

## Project Overview

**Minecraft AI Bridge** — an LLM-powered agent that plays Minecraft by connecting to a Paper server via the MCPQ plugin (gRPC). No game client needed. The agent receives high-level goals, decomposes them, then runs a think-act-observe loop using an LLM (OpenAI/Anthropic/Ollama/OpenRouter/OpenCode Server) to decide actions.

- **Language**: Python 3.11+
- **Async**: asyncio throughout
- **Config**: pydantic-settings (YAML + env vars)
- **Package**: `minecraft-ai-bridge` (PyPI-style, installable with pip)
- **Server**: Paper 26.2 build 123 + MCPQ plugin v2.2 + custom bot plugin
- **Docker**: itzg/minecraft-server image with plugins mounted

## What's Built (Complete)

### Minecraft Layer (`minecraft_ai_bridge/minecraft/`)
- `mc_api.py` — `McpqClient` async wrapper around MCPQ gRPC (all calls via `asyncio.to_thread`)
- `actions.py` — 37 `ActionType` enum values (36 with handlers, plus the controller-only `stop`) + handlers + `execute_action()` dispatcher, which picks the handler table by `adapter.capabilities.backend` and re-raises `BackendOutcomeUnknownError` so ActionService records an `unknown` outcome that never re-dispatches (including `sprint`, A*-powered `walk_to`, and the internal-only `follow_teleport`, `provision_bot`, `prepare_safe_spawn`, `goto_teleport`, and `come_teleport` actions)
- `mineflayer_actions.py` — handlers for the Mineflayer backend (physical walk, dig, place, attack, eat, craft, equip; block search; observations with MCPQ's data keys). An action not listed there is unsupported on that backend
- `pathfinding.py` — A* pathfinder that scans a walkability grid via MCPQ `getBlock` and returns waypoints
- `observer.py` — `Observer` + `WorldState` dataclass, concurrent observation via `asyncio.gather`
- `rcon.py` — async RCON client (optional, unmaintained — MCPQ is primary)

### LLM Layer (`minecraft_ai_bridge/llm/`)
- `client.py` — `LLMClient` ABC + 5 implementations: OpenAI, Anthropic, Ollama, OpenRouter, OpenCode Server. Factory function `create_llm_client()`. `ACTION_TOOL` schema definition.
- `prompts.py` — `SYSTEM_PROMPT` string, `format_state()`, `format_goal()`
- `models.py` — `LLMResponse`, `Message`, `Role` pydantic models

### Bridge Layer (`minecraft_ai_bridge/bridge/`)
- `orchestrator.py` — `Orchestrator` class with `run()` and `_step()` think-act-observe loop. Auto-spawns the bot entity on connect, teleports to safe location.
- `goal_manager.py` — `GoalNode` tree, LLM-based decomposition, fallback plans for common goals (build, mine, farm, workshop, explore, generic). Mining pattern uses `\bore\b` to avoid matching "Explore" via substring.
- `memory.py` — `AgentMemory` with short-term (rolling deque) and long-term (facts set) memory
- `chat_commands.py` — Incoming chat command parser (`!stop`, `!status`, `!follow`, `!goto`, `!come`, `!goal`) for live agent control; protected commands require an explicit allowlisted MCPQ player identity and online-mode assertion, `!goto`/`!come` teleports route through ActionService as internal actions with strict username validation, and `!follow` targets get the same validation before the follow-mode position read
- `inventory_manager.py` — Structured inventory slot tracking with NBT parsing

### CLI (`minecraft_ai_bridge/main.py`, `__main__.py`)
- `minecraft-ai-bridge [OPTIONS] [GOAL]` CLI with `--verbose`, `--config`, `--version`, `--list-providers`
- `minecraft-ai-bridge-mcp` MCP server for external harnesses (`--transport stdio|http`); see `docs/CLI.md`
- Entry point registered in `pyproject.toml`

### Config (`minecraft_ai_bridge/config.py`)
- `AppConfig` with nested `MinecraftConfig`, `MCPQConfig`, `LLMConfig`, `BridgeConfig`, `AuthzConfig`, `GoalConfig`, `WebhooksConfig`; AuthzConfig optionally gates Orchestrator sessions and accepts its bearer token only from the environment
- `from_yaml()` class method merges YAML + env vars with type coercion

### Runtime (`minecraft_ai_bridge/runtime/`)
- `authz.py` — local SQLite credentials/scopes, global admin identities, Steve ownership/first-claim, exclusive controller sessions and fencing; trusted local bootstrap recovers only when no valid `admin:steves` credential remains, and `steve:observe:shared` requires explicit per-peer admin grants while `events:read` is service level. `steve:world:*` scopes delegate privileged-simulated action groups to controller credentials (`action_policy(require_delegation=True)`). No transport or external endpoint.
- `world_adapter.py` — transport-independent `WorldAdapter` Protocol with what every backend can provide (reads, events, chat, block reads, capabilities), the MCPQ-only `McpqCommandAdapter` extension (`get_block_state`, `run_as_player`, `run_command_blocking`, `teleport_player`, `set_block`) that MCPQ's action handlers are typed against, and the `McpqWorldAdapter` composition wrapper (implementing both) around a connected `McpqClient`; its read-only `capabilities` property advertises a conservative MCPQ profile (teleport-simulated movement, privileged-simulated crafting, world edit; no live version/dimension or hazard-sensor claims) and, in `Capabilities.actions`, every action with an MCPQ handler as `supported`. The orchestrator creates exactly one adapter and passes it to ActionService, Observer, InventoryManager, ChatCommandHandler, and SelfPreservationLayer; the raw client is kept only for connection lifecycle. Phase A slice — capability reporting is not authorization or independent safety, and this is not yet a full backend contract; external MCP access out of scope.
- `mineflayer_adapter.py` — `MineflayerWorldAdapter`: runs `mineflayer-sidecar/` (Node.js, one process per server connection), JSON lines over stdio, reconnect with backoff, unknown outcomes when a process dies or will not stop. Used only by `minecraft-ai-bridge-mcp --backend mineflayer`; experimental. Three upstream bugs are worked around in the sidecar (float hitbox in `index.js`, path node mutation in `pathfinder-fix.js`, one window state ID for all windows in `window-fix.js`, which made table crafts fail about half the time); see the Phase D spike, section 8.
- `action_service.py` — policy hook, optional `dispatch_guard` (last check under the dispatch lock for untrusted requests), bounded audit trace, and process-local request-ID idempotency for strategic actions, trusted startup provisioning, follow-mode teleport, chat-command teleports, and self-preservation mutating reflexes.
- `safety_supervisor.py` — independently scheduled preservation polling from goal decomposition onward with a single pending-intervention slot; the orchestrator cancels stale LLM decisions and strategic WAITs, and ActionService invalidates queued strategic actions when a reflex starts. It emits durable `safety.intervened` events; when a slow journal forces coalescing, one bounded summary retains per-action success/failure counts and preserves CRITICAL severity if any intervention failed. With an event sink it also feeds each observation to `condition_events.py`'s `ConditionEventDetector` (thresholds from `PreservationConfig.condition_event_config()`), journaling `steve.damaged` (≤1 per 2 s, damage accumulated in between) and edge-triggered `steve.health_low`/`steve.hunger_low` (hysteresis 2) through a 64-event queue with one ordered writer (oldest dropped and logged if the journal stalls). Given `world_events` (the WorldAdapter) it also polls MCPQ death events in a separate task that never gates safety ticks (one ordered `steve.died` → `steve.respawned` pair per death, even if the respawn is observed before the message arrives) and adds a `source` (entity type via `get_last_attacker()`, environment, or unknown) to `steve.damaged` before journaling. Unexpected world-change events remain open. This is a built-in runtime prerequisite slice, not backend watchdog safety or Phase C completion.
- `controller_service.py` — transport-independent controller API for one Steve (RFC-0001 Phase B slice): exclusive Authz sessions bound to the presenting token, observer-scoped capabilities/state, and `ActionRequestSchema` → `ActionResultSchema` through the Steve's ActionService with the Authz policy bound per request via a ContextVar. Exposed actions are an explicit allowlist. `stop` never takes the dispatch lock: ActionService routes it to `interrupt()`, which runs the policy hook and audit, then makes every dispatch running at that moment (not safety reflexes) stop at its next multi-step check, returning `INTERRUPTED`/`STOP_REQUESTED`; it has no request-ID idempotency, and the task guard admits it but it does not pause a task (no task step is a multi-step move); an exposed action the backend lists as unsupported, or does not list in `Capabilities.actions`, is refused with `ACTION_NOT_SUPPORTED` before dispatch, and `get_capabilities` lists only exposed actions. A backend-unknown outcome is returned as `INTERRUPTED` with `OUTCOME_UNKNOWN`, also on replay. Privileged MCPQ actions need both the operator's world-admin token and a per-credential delegation scope (`steve:world:move`/`edit`/`items`/`combat`, mapped in `WORLD_DELEGATION_SCOPES`); internal/lifecycle actions are never exposed. `ReachLimits` (#25), enforced as an ActionService dispatch guard under the dispatch lock right before the backend call (replays bypass it; serialized only against dispatches through the same ActionService, not other processes, players, or physics), rejects targeted edits beyond 6 blocks, moves beyond 32 blocks (`walk_to` also capped at its 50-block walking range) or outside y -64..320, with `OUT_OF_REACH`, and refuses unparseable targets with `INVALID_TARGET`; limits must be finite. Cached sessions stay bounded: opening one drops entries with lower fencing generations (a late, already-fenced open never displaces a newer one), expired leases are swept, and sessions Authz confirms invalid are dropped on rejection or failed renewal (#26); a close forgets its session only after Authz releases it (#36). On a cache miss (for example after a restart) it resumes the Steve's current session from Authz (`AuthzService.resume_session`), but only for the credential holding it and only if it still validates. Request-ID idempotency is durable with an `outcome_store`, process-local without one. With an `event_journal`, `get_events`/`ack_events` poll a per-credential durable cursor (`events:read` on a credential bound to this Steve, no session; only this Steve's events are delivered, others are skipped), and session open/release append `controller.changed` events. With a `task_store` (`tasks.py` + `task_runner.py`), `create_task`/`get_task`/`pause_task`/`resume_task`/`cancel_task` run bounded caller-supplied step plans (≤100 single-dispatch steps, WAIT ≤30 s) in a worker through the same gate; checkpoints before/after each step with revision compare-and-set and an OS file lock; cooperative pause/cancel; safety pauses tasks; restart pauses unfinished tasks and an in-flight step becomes `OUTCOME_UNKNOWN` (never resumed or replayed); lifecycle events go through a transactional outbox to the journal.
- `action_outcomes.py` — `SqliteActionOutcomeStore`: durable request-ID outcomes for ActionService. Per-request `reserved` → `dispatching` → terminal state machine with owner compare-and-set, so instances sharing a database dispatch a request ID at most once; writes run off the event loop in tracked tasks (`ActionService.flush()`); a row left `dispatching` reads as `unknown` and never re-dispatches. Full outcomes kept 7 days / 10,000 records, then tombstones until 365 days (the idempotency window). At-most-once dispatch, not exactly-once execution.
- `event_journal.py` — SQLite append-only Event persistence with monotonic cursors, event-ID idempotency, per-consumer at-least-once polling/acknowledgment, and bounded payload retention.
- `webhooks.py` — administrator-configured local webhook delivery over EventJournal, with isolated per-subscription consumers, strict journal-head ordering, ack-cursor reconciliation, durable retries/dead letters, HMAC signatures, bounded size/rate/retries, and HTTPS exact-host allowlisting. The default HTTPX pinned transport connects directly to checked public IPs while preserving TLS SNI and HTTP Host, with environment proxies and redirects disabled; callers may inject a compatible transport. Subscriptions come only from the `webhooks` config section (`config.WebhooksConfig`; `webhook_subscriptions()` reads each secret from the env var named by `secret_env`); there is no subscription-management endpoint. `WebhookService.run()` is the delivery loop, which `minecraft-ai-bridge-mcp` runs for the life of the server (not the built-in agent).
- `transport/mcp_server.py` + `transport/mcp_main.py` — MCP adapter over ControllerService (optional `[mcp]` extra, `mcp>=2.3,<3`). Thirteen tools (including events and the five task tools); each makes one ControllerService call. HTTP calls authenticate with their own `Authorization: Bearer` header (no fallback); stdio uses `MAB_CONTROLLER_TOKEN`. `minecraft-ai-bridge-mcp` serves stdio or Streamable HTTP (stateless, loopback unless `--allow-remote`, which requires `--allowed-host`; Host/Origin always validated explicitly; startup cleanup via `AsyncExitStack`). `--max-edit-distance`/`--max-move-distance` set the reach limits; `--event-journal` (default `bridge.event_journal_path`) the event journal; `--task-store` (default `data/tasks.sqlite3`) the task database. With `webhooks.subscriptions` configured, it runs the webhook sender over the event journal; a missing secret fails startup before connecting. Runs ControllerSafety attack/eat/heal reflexes through the shared action gate; attributed safety events are pollable. Does not summon the bot.
- `contracts.py` — RFC-0001 Phase A contract schemas (Pydantic v2): SteveIdentity, ControllerSession, Capabilities, Task, Event, and the ActionRequestSchema/ActionResultSchema action envelope. Schema definitions only: strict IDs/statuses, timezone-aware timestamps; no authorization, persistence, event journal, task service, or MCP wiring (later phases). The Schema suffix avoids collision with the unchanged runtime ActionRequest/ActionResult dataclasses.

### Infrastructure
- `Dockerfile` — `python:3.13-slim` plus pinned uv; installs the exact dependency versions from `uv.lock` (`uv sync --locked`)
- `uv.lock` — committed lockfile; CI and the Docker image install from it with `--locked`, which fails if it is stale. Run `uv lock` after changing dependencies.
- `docker-compose.yml` — Paper server (pinned itzg Java 25 image with Paper 26.2 build 123) + bridge service. MCPQ on port 1789. Custom bot plugin mount. OPS env var with operator usernames. `MC_BIND_ADDRESS` sets the published-port host address.
- `compose.podman.yml` — rootless Podman override (container-root UID/GID, `:Z` mounts); use with `MC_BIND_ADDRESS=127.0.0.1`
- `scripts/download-plugins.sh` — downloads MCPQ v2.2 jar and builds the bot plugin
- `mcpq-config/config.yml` — MCPQ bound to `0.0.0.0:1789`
- `mcpq-plugins/` — mounted plugin directory
- `.env.example`, `.gitignore`, `config.yaml`

### Documentation
- `README.md` — complete project overview
- `ROADMAP.md` — current priorities, completed milestones, release plan
- `CHANGELOG.md` — release-by-release change log (Added / Changed / Fixed / Removed)
- `docs/ARCHITECTURE.md` — 3-layer architecture deep dive
- `docs/SETUP.md` — installation guide (Docker + local)
- `docs/CLI.md` — CLI reference
- `docs/AGENT.md` — agent internals (loop, actions, goals, memory)
- `docs/EXTENDING.md` — how to extend actions, providers, etc.
- `this file` — AGENTS.md handoff notes

## CHANGELOG.md — maintenance rule

> **For future agents (especially stateless sessions):** every PR
> that changes user-visible behaviour (anything beyond pure refactor,
> lint, or test cleanup) **MUST** add a line to `CHANGELOG.md` under
> the `## [Unreleased]` section. The PR description should reference
> the relevant subsection. This is enforced by the user, not CI.

The format uses `### Added`, `### Changed`, `### Fixed`, `### Removed`
subsections. When a version is tagged (e.g. `v0.5.1`), the
`[Unreleased]` section becomes `[X.Y.Z] - YYYY-MM-DD` and a new
empty `[Unreleased]` section is added above it. See the file for
examples and the conventions block at the top.

## Known Issues & Limitations

### Critical
- **Model compatibility**: Some OpenRouter models (esp. newer ones like `gpt-5-nano`) may not support tool calling. Test with models known to work: `openai/gpt-4o-mini`, `openai/gpt-4o`, `anthropic/claude-sonnet-4`.
- **No entity for MCPQ**: If the custom bot entity isn't spawned on connect, MCPQ player ops fail. The orchestrator has retry logic but it's not 100% reliable.

### Performance
- **Scanner limited to radius 16**: The `scan` action caps at r=16 to avoid MCPQ rate limiting. For scanning large areas, needs chunk-based iteration.
- **Movement system**: Step-by-step WASD-like movement via execute-based commands with collision detection, hazard avoidance, and A* pathfinding. Slow for very long distances (>50 blocks falls back to teleport).
- **Inventory tracking**: Inventory parsed into structured `InventorySlot` objects; observer grabs via `/data get entity @p Inventory` and inventory manager tracks slots.

### Paper / MCPQ
- **Paper pin**: Paper 26.2 build 123 with MCPQ v2.2. Docker pins the Java 25 server image by digest; update the Paper version/build and image digest together.
- **Bot plugin**: Custom `mc-bot-plugin-1.0.0.jar` provides the bot entity. Built in `bot-plugin/` with Gradle + paperweight-userdev (Java 25). Provides `/botsummon <name>` command that creates a ServerPlayer entity MCPQ can detect. It respawns summoned bots one tick after death (the fake connection never requests a respawn), and `/botsummon` creates no duplicate when the player is already online (it respawns a dead bot instead). Each summoned bot is moved to the first safe spot found in square rings around the world spawn, up to 8 blocks out on each axis (`placeNewPlayer` skips the login spawn search and loads no saved player data, which left bots at `(0, 0, 0)`). A repeating task runs each bot's `doTick()` and puts it back where it was, as `ServerGamePacketListenerImpl.tickPlayer` does for real clients; without it effects, armour, hunger and pickup do nothing. Do not tick the fake connection itself: its keep-alive would time the bot out.
- **Damage attribution on Paper 26.x**: the attacker is NBT `last_hurt_by_mob` (UUID int array) plus `ticks_since_last_hurt_by_mob`; the legacy `LastHurtByEntity` no longer exists. `scan_entities` was fixed to find mobs on Paper 26.x by anchoring each selector at the bot (`execute at <bot> if entity ...`, result `Test passed. Count: N`), so the attack reflex can pick a target.
- **Plugin version pinning**: MCPQ jar is downloaded from GitHub releases. The bot plugin and Paperweight dev bundle are pinned; update them deliberately together.
- **Known Paper 26.x issues**:
  - `time query daytime` throws CommandException — use `time query day` instead (fixed in bridge code)
  - `setblock` commands via MCPQ may have array-related issues (mitigated in MCPQ client)
  - `defaultgamemode` command format changed (use `gamemode` instead)

### Mineflayer backend
- The pinned client speaks 26.1; a 26.2 server needs ViaVersion and ViaBackwards (`WITH_VIA=1 scripts/download-plugins.sh`).
- Paper refuses a client that rejoins within 4 seconds, so the first join is retried. In live tests, wait until the client has *seen* an operator's block change (`Steve.sees`) before acting on it.

### Docker
- **Health check timing**: First Paper startup takes 2-5 minutes. The health check has a 240s start period. The bridge retries for 20 attempts with backoff.
- **config.yaml volume mount**: Mounted read-only at `/app/config.yaml`. Changes require `docker compose restart bridge`.

### Code Quality
- **Tests**: 1230 tests collected in total — 1201 deterministic unit tests plus 29 integration tests (12 agent-loop, 2 MCP end-to-end, 1 Phase C gate, 14 Phase D gate). The 66 MCP adapter unit tests and both MCP end-to-end tests need the `mcp` extra (included in `[dev]`) and skip without it. Unit tests use `MockMcpqClient` for deterministic MCPQ simulation. Integration tests use a real MCPQ server + real LLM (OpenRouter `openai/gpt-oss-20b`, or Requesty `runware/gpt-oss-120b` when only `REQUESTY_API_KEY` is set; override with `INTEGRATION_LLM_MODEL`) for end-to-end validation. The stack uses pinned Paper 26.2 build 123. Run with `pytest tests/`.
- **Mypy**: runs in CI on every push and PR (`mypy minecraft_ai_bridge/ --ignore-missing-imports`) and must pass.
- **gRPC stubs are synchronous**: MCPQ generated stubs block; dispatched via `asyncio.to_thread`. Not ideal but works.
- **RCON client is unmaintained**: Since the MCPQ migration, `rcon.py` isn't tested. Consider removing or marking deprecated.

## Design Decisions Made

### Why MCPQ over RCON?
MCPQ gives structured world manipulation (setBlock, getBlock, getPlayerPos) that RCON can't do. RCON only allows running commands and parsing string output.

### Why the custom bot plugin over pyCraft?
pyCraft maxes at Minecraft 1.18.1 (protocol 754) and is unmaintained. The custom bot plugin creates a ServerPlayer server-side only — no network protocol needed.

### Why asyncio?
The bridge is I/O-bound (LLM API calls, MCPQ gRPC, rate-limit delays). asyncio allows concurrent observation queries without thread overhead.

### Why docker-compose?
Simplifies the Paper setup (plugin downloads, config mounting, network). The itzg/minecraft-server image handles Paper installation automatically.

### Why hardcoded fallback plans?
Some LLMs (especially smaller/local ones) can't reliably output structured JSON for goal decomposition. Fallback plans ensure the bridge works without a high-quality LLM.

## Priority Work Items

### P0: None (Testing Complete)
The 0.5.0 release completed the testing milestone:
- **Unit tests** (1201): MockMcpqClient covers all 36 actions, observer parsing, memory, goal fallback plans, config, chat commands, pathfinding, the runtime action gate, the safety supervisor, the event journal, webhook delivery, and the local authorization service; profile-template and smoke-runner tests validate the optional Minecraft-only Hermes configuration and timeout sequencing
- **Integration tests** (12): Full think-act-observe loop with real MCPQ server + real LLM inference (OpenRouter `openai/gpt-oss-20b`). Covers teleport, exploration, disconnect handling, fallback decomposition, failure counting, memory recording, chat command stop, and inventory creation.
- **Goal-verification assertions**: Integration tests verify agent behavior via:
  - `action_taken(orch, *names) → bool` — checks if the agent performed a specific action (parses `MemoryEntry.raw`)
  - `actions_taken(orch) → list[str]` — all action names from short-term memory
  - `position_reached(orch, x, y, z, tolerance) → bool` — checks observations for target coordinates
  - These helpers are essentially free (in-memory dict parsing, no extra I/O)
- **Real LLM tests**: Most integration tests use real OpenRouter inference; the rest use `MockLLMClient` for deterministic edge cases (fallback plans, failure counting). The exact split is tracked in `tests/test_integration.py`.

### P1: Observer Improvements
- Parse inventory NBT into structured slot data (not raw command output)
- Parse health numeric value from `/data get entity @p Health`
- Add biome detection (without the noisy `/locate biome` command — maybe via client seed + chunk coordinates)

### P2: LLM Prompt Optimization
- Trim context window: long-term memory should be summarized, not dumped raw
- Add "last action failed because..." hints to help the LLM recover
- Implement retry with different params when action fails

### P3: Player Movement
- Replace `/tp` with WASD-style movement simulation for survival mode
- Maybe control through MCPQ if the plugin adds it, or use Minecraft's `/execute` with `facing` + `move`

### P4: Infrastructure
- Set up GitHub Actions CI (lint + type check + test) — **partial**: CI runs lint, mypy, and unit tests on every PR; integration tests gated on `OPENROUTER_API_KEY` secret. See `.github/workflows/ci.yml`.
- Re-enable `mypy` in CI — **done** (#2).
- Add `mypy` configuration to `pyproject.toml`
- Consider adding `pre-commit` hooks
- Publish to PyPI as `minecraft-ai-bridge`

## Code Conventions

- **Imports**: standard library → third-party → local. Absolute imports preferred (`from .module import X`).
- **Type hints**: use `from __future__ import annotations` everywhere. Full type annotations required.
- **Logging**: use `logger = logging.getLogger(__name__)` per module. No print statements.
- **Error handling**: catch specific exceptions, not `Exception`/`BaseException`. Log with `logger.exception()` for traceback.
- **Async patterns**: all IO is async. gRPC sync calls via `asyncio.to_thread`. LLM HTTP via `httpx.AsyncClient` or `openai.AsyncOpenAI`.
- **Config**: pydantic models with `SettingsConfigDict(env_prefix=...)`. `field_validator` for fallback env vars.
- **Dataclasses**: use `@dataclass` for simple data containers, `BaseModel` (pydantic) for validated config.

## Review and Delegation Policy

### Risk-based review

Assess risk from changed behavior, exposed interfaces, and affected trust boundaries:

- **Low**: documentation, formatting, or isolated refactors with no behavior change. Check scope and consistency in one pass.
- **Moderate**: ordinary behavior changes or bounded internal logic. Review the diff, relevant callers, and applicable tests in one focused pass.
- **High**: authorization, credentials, externally reachable interfaces, privileged actions, persistence/idempotency, concurrency/cancellation, safety controls, or security/privacy boundaries. Trace relevant attack and failure paths and apply the security and CI gates below.

Risk tiers guide focus, not a quota on review depth. Raise the tier when uncertain; do not omit essential checks or stop with an unresolved high-risk defect to save time.

### Review loops and escalation

One focused review plus at most one targeted automatic re-review after fixes is the ordinary default. Additional required verification or a specific unresolved serious finding can justify further targeted checking within existing authorization. Escalate remaining blockers or any need for new authority; never treat a review budget as grounds to pass an unmet gate or recommend approval with an unresolved high-risk defect.

### Bounded subagent delegation

Delegation is optional: use it when it improves efficiency, quality, or independent verification. The primary project coding agent may autonomously assign well-scoped tasks within existing authorization to up to two concurrently active subagents without per-delegation user approval. This cap limits concurrency only; sequential delegations are allowed as needed. Recursive delegation requires explicit authorization.

Define clear task boundaries and expected deliverables. Parallelize independent workstreams; use isolated worktrees or nonoverlapping file ownership for concurrent writes. The primary agent owns integration and verification.

Match model and effort to complexity and reliability: use economical models for straightforward work and stronger models for architecture, complex coding, or consequential reviews. Honor explicit user choices and existing model-routing rules.

Keep delegated work within existing scope and permissions, preserving isolation, privacy, security, and applicable approval gates. Approval is required for scope or privilege expansion, unusually expensive work beyond the task budget, and actions that already require approval; assigning a bounded subagent within existing authorization does not itself require approval. Honor explicit task-specific prohibitions on delegation, network access, tools, and checkout scope. Role-specific delegation prohibitions, including those for Steve Player, remain in force for those roles and do not impose a blanket approval requirement on the project coding agent.

### Mandatory gates and stop criteria

Required project CI, tests, and security reviews remain mandatory; review efficiency does not waive them. Run applicable focused checks while iterating, then required CI before declaring the change ready. For security-sensitive changes, include relevant security tests or reproductions and verify rejected operations have no prohibited side effect. Report skipped, unavailable, or timed-out checks as unverified; never call them passing. Do not run live or destructive checks without required authorization and a safe environment.

Stop when the scoped work and required verification are complete, findings are fixed or explicitly recorded, and no unresolved high-risk defect remains. If evidence is incomplete, state that limit and the next action needed rather than implying acceptance. Do not expand into unrelated files or review scope without a finding-based reason.

### Handoff

Briefly record consequential delegated work, reviewed scope and risk tier, findings ordered by severity with file/line references or a clean verdict, fixes and targeted re-review, checks run and actual results, checks not run and why, and open blockers or escalation needed. Distinguish static review, independently run checks, and live/host acceptance. Preserve unrelated dirty work. Do not publish, commit, or change shared reviewer configuration unless explicitly requested.

## Key File Map

| File | Purpose |
|------|---------|
| `minecraft_ai_bridge/main.py` | CLI entry point, argument parsing |
| `minecraft_ai_bridge/config.py` | All config models and YAML/env loading |
| `minecraft_ai_bridge/minecraft/mc_api.py` | MCPQ gRPC client wrapper |
| `minecraft_ai_bridge/minecraft/actions.py` | ActionType enum + 36 handlers + dispatcher |
| `minecraft_ai_bridge/minecraft/world_types.py` | Type alias re-exporting `WorldAdapter` (real Protocol under type checking, `object` at runtime) for the dispatcher, observer, action helpers, and pathfinding without a runtime circular import |
| `minecraft_ai_bridge/minecraft/observer.py` | World state observation |
| `minecraft_ai_bridge/minecraft/rcon.py` | RCON client (legacy, unused) |
| `minecraft_ai_bridge/llm/client.py` | LLMClient ABC + 5 providers + ACTION_TOOL |
| `minecraft_ai_bridge/llm/prompts.py` | System prompt, state formatting |
| `minecraft_ai_bridge/llm/models.py` | LLMResponse, Message, Role models |
| `minecraft_ai_bridge/bridge/orchestrator.py` | Main agent loop, Authz session-renewal heartbeat, and safety-only suspension when controller authority is lost |
| `minecraft_ai_bridge/runtime/world_adapter.py` | Transport-independent `WorldAdapter` Protocol, MCPQ-only `McpqCommandAdapter` extension, + `McpqWorldAdapter` composition wrapper and conservative MCPQ capability profile (Phase A slice) |
| `minecraft_ai_bridge/runtime/contracts.py` | RFC-0001 Phase A Pydantic v2 contract schemas (identity, session, capabilities, task, event, action envelope); schemas only, later-phase services intentionally absent |
| `minecraft_ai_bridge/runtime/action_service.py` | Policy hook, bounded audit trace, and process-local request-ID idempotency for strategic agent actions, trusted startup provisioning, the follow-mode teleport, the chat-command teleports (goto_teleport/come_teleport), and the self-preservation layer's mutating reflexes (ATTACK/EAT/HEAL); read-only observations stay direct (Phase A slice) |
| `minecraft_ai_bridge/runtime/safety_supervisor.py` | Independent periodic self-preservation evaluator from goal decomposition onward, with bounded pending intervention and strategic decision/WAIT preemption; ActionService invalidates queued strategic actions at intervention start, but dispatched backend work remains uncertain (safety prerequisite slice) |
| `minecraft_ai_bridge/runtime/controller_service.py` | Transport-independent controller API for one Steve: exclusive sessions, observer reads, and schema-validated actions through the shared gate (RFC-0001 Phase B slice) |
| `minecraft_ai_bridge/transport/mcp_server.py` | MCP tools over ControllerService; per-request bearer token over HTTP, process token over stdio |
| `minecraft_ai_bridge/transport/mcp_main.py` | `minecraft-ai-bridge-mcp` entry point: wiring, loopback-only HTTP by default |
| `minecraft_ai_bridge/runtime/tasks.py` | SQLite durable task store: bounded step plans, revision compare-and-set checkpoints, OS file lock, per-credential admission, retention tombstones, transactional event outbox |
| `minecraft_ai_bridge/runtime/task_runner.py` | Task worker: runs steps through the shared action gate, cooperative pause/cancel, safety pauses, restart recovery (in-flight step becomes `OUTCOME_UNKNOWN`) |
| `minecraft_ai_bridge/runtime/condition_events.py` | Pure `ConditionEventDetector`: `steve.damaged`, `steve.health_low`, `steve.hunger_low`, `steve.respawned` from successive observations, deterministic given timestamps; `death_event()` and `damage_source()` helpers |
| `minecraft_ai_bridge/runtime/action_outcomes.py` | SQLite durable request-ID outcomes for ActionService idempotency across restarts |
| `minecraft_ai_bridge/runtime/event_journal.py` | SQLite durable append-only event journal with monotonic cursors, idempotent event IDs, consumer polling/ack, retention expiry/reset, and bounded payload retention; event-ID fingerprint tombstones persist beyond payload retention |
| `minecraft_ai_bridge/runtime/webhooks.py` | Administrator-configured webhook sender with durable ordered retries/dead letters, restart reconciliation, signatures and endpoint checks; default HTTPX transport pins checked IPs with original TLS/Host identity |
| `minecraft_ai_bridge/runtime/authz.py` | Local SQLite credentials, scopes, global admin identities, Steve and non-resurrecting controller-session lease renewal, exclusive sessions and fencing (RFC-0001 Phase B foundation) |
| `minecraft_ai_bridge/bridge/goal_manager.py` | Goal tree, LLM decomposition, fallback plans |
| `minecraft_ai_bridge/bridge/memory.py` | Short+long term memory |
| `minecraft_ai_bridge/bridge/chat_commands.py` | Incoming chat command parser (!stop, !status, !follow, !goto, !come); goto/come teleports route through ActionService with username validation |
| `minecraft_ai_bridge/bridge/inventory_manager.py` | Structured inventory slot tracking |
| `mineflayer-sidecar/index.js` | Mineflayer game client driven over stdio; `npm test` needs no server |
| `config.yaml` | Default configuration |
| `docker-compose.yml` | Paper server + bridge services |
| `docs/*.md` | Full documentation set |
| `tests/conftest.py` | MockMcpqClient, MockLLMClient, test fixtures |
| `tests/test_*.py` | Unit + integration tests (1230 total: 1201 unit + 29 integration) |
| `profiles/steve-player/` | Secret-free v0.1.0 Minecraft-only Hermes template, SOUL and CLI-based installer |
| `scripts/smoke-hermes-player.py` | Bounded real-profile trial runner; writes evidence outside the repository; refuses mob-sensitive trials unless the world is peaceful |
| `scripts/reset-smoke-arena.py` | Operator-only reset and independent readback of the disposable smoke arena; changes difficulty only with `--difficulty` |
| `scripts/live-demo.py` | Operator-only live demo (hut build, zombie defence) graded from block reads and the event journal; see `docs/testing/live-demo.md` |
| `docs/testing/hermes-steve-player-smoke.md` | Live smoke evidence, failures/fixes and MCPQ-vs-survival limitations |
| `AGENTS.md` | This file |

## Environment Info

- **Python**: 3.11+ required (built on 3.13)
- **OS**: Linux (Docker: python:3.13-slim)
- **Paper**: 26.2 build 123 via pinned itzg Java 25 image
- **MCPQ plugin**: v2.2
- **Custom bot plugin**: v1.0.0, built from `bot-plugin/` with Java 25 and Paperweight
- **Docker compose**: v2 format

## Test Infrastructure

### MockMcpqClient (`tests/conftest.py`)
Full in-memory MCPQ mock simulating a 3D world. Methods:
- `set_position()`, `set_block()`, `set_block_map()` — configure the world
- `set_inventory()`, `set_time()`, `set_players()`, `set_biome()`, `set_player_nbt()` — configure state
- `commands_ran`, `chat_messages_sent`, `last_command()` — assert on actions
- `assert_command_contains(substring)`, `assert_chat_contains(substring)` — convenience assertions

### MockLLMClient (`tests/conftest.py`)
Returns pre-configured action queues. Supports:
- `responses: list[tuple[str, dict]]` — ordered action responses
- `set_decompose_return(subgoals)` — override goal decomposition
- `prompts_received` — introspection of prompts sent

### Goal-Verification Assertions
Helpers in `tests/test_integration.py`:
- `actions_taken(orch) → list[str]` — all actions from short-term memory
- `action_taken(orch, *names) → bool` — whether any given action was taken
- `position_reached(orch, x, y, z, tol) → bool` — whether observations show target coords

### Test Organization
| Directory | Tests | Description |
|-----------|-------|-------------|
| `tests/test_actions.py` | 156 | All 36 action handlers with MockMcpqClient |
| `tests/test_self_preservation.py` | 61 | Self-preservation reflex heuristics and dispatch |
| `tests/test_observer.py` | 44 | NBT parsing, inventory parsing, observation formatting, live hunger envelope |
| `tests/test_memory.py` | 25 | Short/long-term memory, dedup, persistence |
| `tests/test_goal_manager.py` | 47 | Goal decomposition, malformed LLM decompositions, fallback plans patterns |
| `tests/test_chat_commands.py` | 32 | Chat command parsing and dispatch |
| `tests/test_prompts.py` | 17 | Prompt and state formatting |
| `tests/test_inventory_manager.py` | 12 | Inventory manager slot tracking |
| `tests/test_pathfinding.py` | 11 | A* pathfinding, including negative fractional coordinates |
| `tests/test_walk_to_geometry.py` | 25 | Walking arrival, swept body envelope, fractional head height, slab/half-block footing, corner and blocked-partial-walk regressions, route-derived step budget and exhaustion, requested-Y refusal |
| `tests/test_state_aware_walking.py` | 77 | MCPQ state reads, fail-closed collision/support, slab surfaces, A* consistency, unknown geometry, per-step freshness, SDK failures preserving partial progress, exception propagation and conservative door/gate orientation |
| `tests/test_step_local_walk_reads.py` | 10 | Step-local read deduplication at integer/slab heights, bounded movement/A* concurrency, changing geometry, final position reads, cancellation and unknown-outcome cleanup including dispatched threads |
| `tests/test_player_profile.py` | 3 | Secret-free player template, tool inventory and inference routes |
| `tests/test_smoke_hermes_player.py` | 18 | Offline smoke-batch sequencing and abort after unresolved timeout; peaceful preflight for mob-sensitive trials only; arena reset commands and readback verification, strict inventory-count parsing |
| `tests/test_orchestrator.py` | 8 | Orchestrator loop and wiring |
| `tests/test_mc_api.py` | 7 | McpqClient disconnect lifecycle, fresh position reads, failed/malformed position reads return None |
| `tests/test_llm_client.py` | 2 | LLM provider factory wiring |
| `tests/test_main.py` | 2 | CLI exit codes |
| `tests/test_authz_orchestrator.py` | 27 | Optional built-in Orchestrator Authz configuration, session gating, revocation, and cleanup |
| `tests/test_controller_service.py` | 35 | Phase B controller API gate: exclusive sessions, observers, privileged/internal actions, failed walking and replay |
| `tests/test_reach_limits.py` | 37 | Reach limits for external controllers' targeted edits and moves; finite limits; walk_to stays a walk |
| `tests/test_reach_bypass.py` | 15 | No reach bypass via handler coercion: malformed targets refused, edits measured to the truncated block |
| `tests/test_renew_inflight.py` | 14 | Actions in flight across a session renewal are re-checked under the new lease of the same generation; revoked, released, expired and fenced sessions stay refused |
| `tests/test_live_demo.py` | 4 | Live demo grading: hut readback, pickaxe statistics, defence verdicts, journal reading |
| `tests/test_session_resume.py` | 10 | A restarted ControllerService resumes a still-leased session only for its holder; released, fenced and expired sessions are not revived; generation still enforced; request-ID replay within the resumed session; a late resume or renewal never undoes a newer lease |
| `tests/test_session_pruning.py` | 15 | ControllerService drops fenced, expired, and replaced sessions; bounded across open/expire cycles; late open/renew responses never evict a newer session, pruning during a renewal never loses it, and a close that loses to a renewal keeps it (#36) |
| `tests/test_controller_events.py` | 13 | ControllerService event polling: `events:read` bound to the Steve, per-credential cursors, other Steves' events skipped, expiry/reset, `controller.changed` events |
| `tests/test_reach_races.py` | 4 | Reach checked at dispatch under concurrency; replays and request-ID reuse |
| `tests/test_world_delegation.py` | 19 | Per-credential world delegation scopes for ControllerService |
| `tests/test_authz_service.py` | 93 | Local credentials, scopes, ownership, sessions, fencing, peer-grant audit migration |
| `tests/test_event_journal.py` | 8 | Durable event journal |
| `tests/test_action_outcomes.py` | 25 | Durable request-ID outcomes: restarts, retention, cross-instance claims, async persistence, corrupt records |
| `tests/test_runtime_action_gate.py` | 25 | Action gate, policy, and idempotency |
| `tests/test_controller_safety.py` | 6 | MCP safety reflex authority, preemption, attribution and cleanup |
| `tests/test_backend_dispatch.py` | 14 | Phase D refactor: handler table per backend (a failing capability lookup is a failed result; a bare `McpqClient` still dispatches), MCPQ per-action support profile, `BackendOutcomeUnknownError` recorded as unknown (durable, never re-dispatched), `ACTION_NOT_SUPPORTED` before dispatch, capabilities list only controller actions |
| `tests/test_world_adapter_split.py` | 4 | Phase D refactor: the shared `WorldAdapter` has no command methods, `McpqWorldAdapter` implements both protocols, a non-MCPQ backend's observation and actions never reach MCPQ commands |
| `tests/test_stop.py` | 8 | Lock-free controller `stop`: ends a running action without waiting, no-op when idle, never ends a later action or a safety reflex, session and policy checks, rewrites a real multi-step result |
| `tests/test_tasks.py` | 23 | Durable controller tasks: store lock/recovery/idempotency/bounds, per-credential admission, cancellation-safe admission and resume, retention tombstones, schema migration, full-outbox recovery, cancel across restart, shutdown during admission, execution, pause/resume/cancel (incl. queued), safety pause, restart resume, task events |
| `tests/test_runtime_safety.py` | 17 | Independently scheduled preservation |
| `tests/test_safety_events.py` | 16 | Durable safety intervention events |
| `tests/test_damage_death_events.py` | 42 | Paper 26.x attacker NBT parsing, `get_last_attacker`/`get_hurt_by_entity`/`get_death_messages` (bot by name, never `@p`), respawn detection, `steve.died`, damage `source` attribution incl. failures/timeouts, ControllerSafety wiring |
| `tests/test_condition_events.py` | 23 | Condition events: low health/hunger edge triggers and hysteresis, damage cooldown accumulation, missing/non-finite values, supervisor journaling, bounded queue under a stalled journal |
| `tests/test_webhooks.py` | 28 | Webhook delivery, retries, and endpoint checks |
| `tests/test_webhook_wiring.py` | 23 | Webhook config section (secrets only from env), building subscriptions, filtered-event skipping, the `run()` delivery loop |
| `tests/test_mcp_server.py` | 66 | MCP adapter: tools, bearer-token rules, controller guarantees through MCP, event polling, Host/Origin validation, startup/shutdown cleanup, webhook sender lifecycle, parameter discovery and action data/replay |
| `tests/test_mineflayer_adapter.py` | 30 | Mineflayer adapter and handlers against `tests/fake_sidecar.py`: stop, reflex preemption, dead and stalled sidecars, reconnect, no replay, policy and reach |
| `tests/test_mineflayer_integration.py` | 14 | RFC-0001 Phase D gate: a real client against live Paper, checked through MCPQ. Not run in CI |
| `tests/test_integration.py` | 12 | Full agent loop with real MCPQ + real LLM |
| `tests/test_mcp_integration.py` | 2 | `minecraft-ai-bridge-mcp` over stdio and HTTP against live MCPQ |
| `tests/test_phase_c_integration.py` | 1 | RFC-0001 Phase C gate against live MCPQ: attack reflex with no LLM and no client connected, events durable across a server restart, request-ID replays after the restart never mutate twice |
