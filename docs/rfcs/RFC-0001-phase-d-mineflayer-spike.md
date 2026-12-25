# RFC-0001 Phase D — Mineflayer backend design spike

- **Status:** First backend slice implemented (2026-12-25); see [section 8](#8-implementation-2026-12-25). The sections before it are the design and its evidence.
- **Parent:** [RFC-0001](RFC-0001-harness-agnostic-agent-runtime.md), Phase D.
- **Gate (from the RFC):** simple observe/move/dig/place/stop tasks pass through the **same** Python `ActionService`; policies remain enforced during network or sidecar faults.
- **2026-11-15 update:** the native flat-ground control probe in [section 1.3](#13-isolated-native-control-probe-2026-11-15) passed, but it is not the Phase D gate and does not resolve the earlier correction failures. The historical observations below remain intact.
- **2026-11-23 update:** the wall-contact corrections have a confirmed cause and a one-line client workaround; see [section 1.5](#15-root-cause-float-player-width-2026-11-23). The Phase D gate itself (sidecar, stop, faults, policy) is still open.

## Summary

1. **Mineflayer cannot connect to Paper 26.2 natively today.** The newest supported version is 26.1. 26.2 support has been open upstream since July 2026 and is unreleased; 26.3 work has already started. A live check of a 26.1 bot through **ViaBackwards** ([section 1.1](#11-live-compatibility-check-2026-11-10)) found:
   - spawn, observe, dig, place, attack and stop work;
   - movement is **unreliable**: at some spots the server keeps pulling the walking bot back, for new and returning players alike (see [section 1.2](#12-follow-up-the-snap-back-2026-11-11)). **Cause found (2026-11-23):** prismarine-physics uses a player half-width of exactly 0.3, while the server uses the float `0.6f`, so a bot flush against a block face is 1.2e-8 inside it in the server's view and Paper rejects the move as `CLIPPED_INTO_BLOCK`. Setting the client half-width to `Math.fround(0.6) / 2` removed every correction in the tested fixture, native and translated ([section 1.5](#15-root-cause-float-player-width-2026-11-23)).
2. **Our `WorldAdapter` seam is shaped around server commands**, not a player's actions. Action handlers build commands (`setblock`, `tp`, `execute as … run …`) and send them through `run_as_player`/`run_command_blocking`/`set_block`/`teleport_player`. A Mineflayer bot is an ordinary, non-operator player and must stay one (RFC-0001: no OP commands on controller keys). So Phase D needs **backend-specific action handlers** behind the same `ActionService`, not just a second `WorldAdapter` implementation.
3. **Sidecar protocol:** a Node.js child process speaking newline-delimited JSON-RPC 2.0 over stdio. No network port; its lifetime is tied to the Python process. Policy, authorization, idempotency and the event journal all stay in Python.

## 1. Version and ecosystem findings

Checked 2026-11-10 against the npm registry and the PrismarineJS repositories.

| Item | Finding |
|------|---------|
| mineflayer | 4.39.0 (2026-09-06). `testedVersions` ends at **26.1**. |
| minecraft-protocol | 1.68.0 (2026-08-27). `defaultVersion` is `26.1`. |
| minecraft-data | 3.119.0 (2026-10-29). 26.2 data PRs are still open. |
| 26.2 tracking | [mineflayer#3952](https://github.com/PrismarineJS/mineflayer/issues/3952); PRs mineflayer#3926/#4192/#3958, node-minecraft-protocol#1496/#1550, minecraft-data#1219/#1344. One report has a patched bot working on 26.2 (the key fix is the new `fluidCount` u16 in 26.x chunk sections). |
| ViaVersion / ViaBackwards | 5.12.2 (2026-10-27). Its release notes include 26.2 → 26.1 translation fixes. Tested live, see [section 1.1](#11-live-compatibility-check-2026-11-10). |
| Node.js | mineflayer 4.39 requires Node ≥ 22. The VPS has Node 22.23. |
| mineflayer-pathfinder | npm 2.4.5 (2023), with repository commits through 2026-10. It works with mineflayer, but behaviour on 26.x is unverified. |
| mineflayer-pvp | Effectively unmaintained (npm 2022). Not used; attacks use the built-in `bot.attack`. |
| Combat and digging on 26.x | Open PRs change the attack/`use_entity` packet shape and the digging action IDs, so they are not final upstream. |

Options for the version gap:

| Option | Cost | Risk |
|--------|------|------|
| **A. ViaVersion + ViaBackwards on the server, bot speaks 26.1** (recommended to try first) | Two server plugins | A translation layer; chunk, entity and inventory quirks are possible |
| B. Run a separate Paper 26.1 test server for the Mineflayer track | A second server, and a world that diverges from MCPQ's | MCPQ and the bot plugin are built against 26.2. Tested in section 1.2: movement corrections happen there too, so it is not a movement workaround |
| C. Carry the unmerged upstream 26.2 patches | Maintaining a fork | Breaks on every upstream change |
| D. Wait for upstream 26.2 support | None | Unbounded delay; upstream already lags by one version |

Recommendation: design so that switching to native 26.2 later only changes the sidecar's `version` setting.
- **A** is usable for development once the movement snap-back below is understood or worked around.
- **B** was tested (section 1.2) and also shows the snap-back, so it is not a demonstrated movement workaround.

### 1.1 Live compatibility check (2026-11-10)

Setup:
- ViaVersion and ViaBackwards 5.12.2 were added temporarily to the Paper 26.2 build 123 test server and removed afterwards. ViaVersion detected "server version 26.2 (776)".
- Client: mineflayer 4.39.0 and mineflayer-pathfinder 2.4.5 on Node 22.23, offline auth, `version: '26.1'`.
- Five bounded server windows, each a separate login.

| Step | Result |
|------|--------|
| Login, spawn | Works. Survival mode; ViaVersion detected the server as 26.2. |
| Observe | Works: position, health, food, time, players, inventory, `blockAt`. |
| Dig | Works: `grass_block -> air` (by hand), and the server agreed. |
| Place | Works: dirt placed on a reference block 2 away. One attempt directly beside the bot's own hitbox was refused by the server. |
| Attack | Works: one punch took a NoAI zombie (at night) from 20.0 to 19.06 health. |
| Stop | Works: `pathfinder.setGoal(null)` + `clearControlStates()` gave a drift of 0.00 over 1.5 s. `pathfinder.stop()` alone keeps moving until a safe node. |
| **Movement** | **Unreliable**: the first session's pathfinder `goto` reached its goal and a never-seen username walked 31 blocks, but in other sessions the bot was snapped back (41 `forcedMove` packets in about 8 s; `goto` timed out 4 of 4 times). The server logged no "moved wrongly" or "moved too quickly". |

### 1.2 Follow-up: the snap-back (2026-11-11)

Four more bounded windows narrowed the movement failure down. The initial saved-player-data hypothesis did not explain the follow-up results:

| Test | Result |
|------|--------|
| Same returning player, three logins (the second with `tick_end`, see below) | 0.00, 0.00 and 6.18 blocks net, with 40, 48 and 34 forced moves |
| Returning player vs a new one in the same window | The returning player walked with **0** resets; the new one got **24**, all putting it back at the same spot |
| Sending `tick_end` after every physics tick | No change (48 forced moves). mineflayer 4.39.0 never sends it; master does since [mineflayer#4137](https://github.com/PrismarineJS/mineflayer/pull/4137) (2026-10-03). It is what 26.3 servers kick for ([ViaBackwards#1362](https://github.com/ViaVersion/ViaBackwards/issues/1362), [mineflayer#4189](https://github.com/PrismarineJS/mineflayer/issues/4189)), but not this. |
| Bot's view vs the server's (MCPQ `getBlock`), 100 blocks around each reset spot | Block names match exactly. Block states such as stair or slab orientation were not compared. |
| mineflayer master ([5a252e6](https://github.com/PrismarineJS/mineflayer/commit/5a252e6d258882b042e60e21c37d552cdf3b3380), sends `tick_end`), same three players and spots | Still reset: 21, 37 and 24 forced moves |
| Native Paper 26.1.2 build 74 server, no ViaVersion/ViaBackwards (throwaway container), three new players, mineflayer 4.39.0 | **Also reset**, less often: 11, 6 and 6 forced moves for the same walk |

So the snap-back **reproduces on a native 26.1 server**: ViaBackwards is not needed to cause it, though it does not isolate the faulty component. A mismatch between Mineflayer's client-side physics (prismarine-physics) and the 26.x server is suspected, not established, while full block states are still uncompared. In these probes the native runs showed fewer corrections; the runs were not matched closely enough to put a number on the difference. A walking client should normally get no forced moves at all. Neither Mineflayer master nor `tick_end` fixes it. **Remaining checks:**
- find or file the upstream prismarine-physics/mineflayer issue for 26.x movement corrections, with this reproduction;
- compare full block states, not just names, at a reset spot;
- check whether pathfinder's `goto` still reaches its goal despite resets (it recomputes when stuck) or whether the backend needs its own retry and progress check.

Until movement is reliable, the Mineflayer gate test cannot rely on `walk_to`; option B (a native 26.1 server) does not help either.

### 1.3 Isolated native control probe (2026-11-15)

**Outcome: partial backend evidence, not a gate pass.** Two logins to one newly created, disposable Paper **26.1.2 build 74** world, with **no plugins or translation**, showed six straight control-state walks with zero `forcedMove` events. The second login used the same saved player and world. This is a useful flat-ground control, not proof the earlier snap-back was fixed: the spots, geometry and workloads differ, and neither the historical reset spot nor pathfinder was exercised. No translated 26.2 run was performed in this refresh.

Version refresh at 2026-11-15 10:35 UTC: npm registry reports mineflayer **4.39.0** (Node >=22), minecraft-protocol **1.68.0**, minecraft-data **3.119.0**, prismarine-physics **1.11.1**, prismarine-chunk **1.41.0**, and mineflayer-pathfinder **2.4.5**. The installed dependency tree for this probe resolved those same versions. `git ls-remote` reports mineflayer master `5a252e6d258882b042e60e21c37d552cdf3b3380`, physics master `1667e81126f6bc372510b8a60d429948c7cdfe4e`, and minecraft-data master `9b995542ab4a17837dee785439954e43d031b33e`. ViaVersion and ViaBackwards latest releases are both **5.12.2**. The [26.2 Mineflayer integration PR](https://github.com/PrismarineJS/mineflayer/pull/3926) and [chunk mapping PR](https://github.com/PrismarineJS/prismarine-chunk/pull/333) remain open; [physics#138](https://github.com/PrismarineJS/prismarine-physics/pull/138) is merged but is not in npm 1.11.1. [Mineflayer#4192](https://github.com/PrismarineJS/mineflayer/pull/4192) reports upstream branch-based native 26.2 tests, including Paper/RCON verification; those are upstream author reports, not this project's reproduction or a released support claim.

**Fixture and procedure.** Paper server jar SHA-256 `1d70b1dab9cf4a6de615209a536f3a45a2186240253c428213ce2188ab95e5f7`; Node **22.23.2**, npm **10.9.8**; Java **Temurin 25.0.4+7** in the existing image `17e24b4f9023`, run in a new rootless Podman container, limited to 2 CPUs/3 GiB. Paper API says this 26.1.2 version is unsupported. Offline survival, peaceful, `level-type=minecraft:flat`, fresh world, spawn protection 0, view/simulation distance 3, no plugins, one offline test username. Paper logged `No key layers in MapLike[{}]` during world creation; this probe only establishes results for the actual generated flat grass surface, not a controlled full geometry fixture. The isolated container's game port was published only to a dynamically assigned loopback port; no RCON or shared server was used. Paper's console `data get entity GateProbe Pos` independently read position after each client observation; `execute if block ... minecraft:grass_block[snowy=false]` independently tested the one sampled block's complete property set. The test client was non-op; console commands were read-only.

Each walk held forward for 2.5 s, cleared control states, waited 1 s, then read back. On the first login Z progressed `5.5 → 16.289200390019456 → 27.078400780038912 → 38.083460285768915`; on the returning login `40.88587483382743 → 51.459216108136346 → 62.46427561386634 → 73.46933511959631`. X stayed 9.5, Y -60; all six endpoint values matched independent console reads, with **0 forced moves per walk**. Second login: three further 0.7 s forward runs were interrupted via `clearControlStates`; after 0.8 s settling, successive console/client reads 1.5 s apart agreed at Z `76.70346688883399`, `79.72173989914775`, and `82.52415444720629`, respectively, with no observed drift. This is *not* a measurement of immediate braking distance or `ActionService.stop`; it excludes the initial settling interval and does not interrupt a pathfinder task.

At `(9,-61,82)`, Mineflayer reported `grass_block`, `{snowy:false}`, state ID 9; the server console returned `Test passed` for `grass_block[snowy=false]`. This compares the single observed block's full property set, not a surrounding volume, translated state IDs, stairs, slabs, or historical correction locations. No dig, place, pathfinder `goto`, transport, fault injection, or policy test was performed in this run. The disposable server stopped, its container was removed, and its world and installed dependencies were deleted. The temporary probe scripts and logs are retained only under the scratch directory `mab-physical-bGFA3N` (subject to scratch pruning); no shared service was touched.

**Narrow implementation and acceptance plan:**
1. Before treating movement as reliable, reproduce the historical obstacle/reset scenario on a fresh isolated native 26.1.2 fixture and separately on Paper 26.2 plus pinned ViaVersion/ViaBackwards; repeat fresh/returning logins and pathfinder `goto`. Preserve server/client coordinates, `forcedMove` counts, timings, server build/plugin hashes and full `name[properties]` for the local collision volume. Use a private ephemeral loopback port and destroy only test-owned resources. Never conflate translated with native results.
2. Implement only the minimal sidecar and backend-specific observe, bounded `walk_to`, dig, place and interrupt handlers behind the existing ActionService. Pin the complete Node dependency tree; use an explicit supported-version allowlist, no auto-upgrade, no OP, no pathfinder digging/placing. Fail closed for unsupported or unverified capabilities. Keep existing conservative authorization and reach checks.
3. Test fake-sidecar races first: operation-ID/epoch-targeted stop, timeout fencing, crash/unknown outcome and replay, dispatch guards and policy denial, and no movement-induced edits. Then run the complete section 7 live gate with independent server readbacks, including a stop during a stalled pathfinder action, before reporting any gate pass. If native 26.2 remains unreleased, translated support must be explicitly labeled and separately accepted; an upstream branch report does not substitute for this gate.

**Decision gate (2026-11-15):** Continue investigation with the pinned released stack on isolated disposable fixtures; do not enable it as a supported survival backend yet. The flat-ground control is insufficient to select a production version or dismiss the historical movement failures. Run the reproduction and translated/native comparisons in step 1 before deciding whether a development build is worth evaluating. Waiting for upstream can occur in parallel, but does not replace the reproduction. Any development build must be separately pinned and identified as experimental; no unmerged upstream patch is adopted by this decision. A verified physical backend remains a prerequisite for measured survival studies, with no privileged MCPQ fallback.

### 1.4 Pathfinder wall reproduction (2026-11-15)

**Outcome: repeatable corrections and failed outbound pathfinding on both tested stacks; physical-backend gate remains open.** A test-owned 17×11 stone platform at y=100 with a five-block-wide, three-block-high stone wall at x=4 was built on two isolated servers. Paper 26.1.2 build 74 ran natively; Paper 26.2 build 123 used ViaVersion and ViaBackwards 5.12.2 with a 26.1 client. Both used released Mineflayer 4.39.0 and mineflayer-pathfinder 2.4.5. The console verified stone support and wall before the trials. Each trial teleported a non-op offline bot to (0.5,101,0.5), then requested a path to (8,101,0) with digging and scaffolding disabled, before a return path to the starting area. For the verified second attempt, both usernames had already joined their respective disposable worlds during an invalid first attempt; these are not fresh-identity trials.

| Stack | Three outbound forcedMove counts | Outbound results | Return results |
|---|---|---|---|
| Native 26.1.2 | 391, 424, 405 | Three 25 s deadlines near the wall | Three arrivals, zero forcedMove events |
| Translated 26.2 | 391, 417, 401 | Three 25 s deadlines near the wall | Three arrivals, zero forcedMove events |

After stopping pathfinder and settling for one second, each endpoint was read independently with the server console; client/server positions agreed in the recorded samples. The client and console agreed on four sampled stone cells per login, not the entire collision volume. The repeated outbound endpoints were near (3.7,101,-1.7); the measurements show an obstacle-associated failure in both configurations, not a proven root cause or a reproduction of the historical world's exact geometry. Timeout cancellation used `setGoal(null)` and `clearControlStates()`, not ActionService stop; no dig/place or sidecar test was performed.

The initial attempt was **invalid**: chunks were not loaded when the fixture commands ran, so the requested wall and platform did not exist and the bot fell. Those results are excluded. The second attempt force-loaded chunks, checked fixture command responses and server-side blocks, and checked the client's initial height. The world and accounts persisted between attempts in each disposable server. Test-owned containers were stopped and removed. The evidence is direct-client experimentation, not a controller-gate pass. A full collision-volume state comparison, controlled genuinely fresh/returning identities and stop/fault tests remain outstanding; neither translation nor a particular physics component has been isolated as the cause.

### 1.5 Root cause: float player width (2026-11-23)

**Outcome: cause confirmed on both tested stacks; workaround validated in the wall fixture; Phase D gate still open.** The section 1.4 fixture (stone floor at y=100, now 29×25; wall x=4, y=101..103, z=-2..2) was rebuilt in fresh disposable worlds: Paper 26.1.2 build 74 natively, and Paper 26.2 build 123 with ViaVersion/ViaBackwards 5.12.2. Client: released Mineflayer 4.39.0, pathfinder 2.4.5, prismarine-physics 1.11.1, the same lockfile as section 1.4. Each run does one pathfinder `goto` around the wall, then five control-state trials: straight into the face, two slides along it, a 45° push at the corner, and a free pass beside the corner.

What narrowed it down:

1. **Corrections happen only on contact with a block face.** Every trial that touched the face was corrected, the flat-face push included; the free pass, which never touches it, had none. The client always stopped flush (x = 3.7, box edge at 4.0); the server always put it back to its last accepted position just short of that (for example 3.698294). The returning path had no corrections because it moves away from the wall.
2. **Not a block-state mismatch.** All 572 cells of x −2..10, y 100..103, z −5..5 matched between the client and the server console, by full `name[properties]`, in every run.
3. **Not the `hasHorizontalCollision` flag.** Mineflayer always sends it as false. Filling it from `isCollidedHorizontally` changed the counts but the bot still stalled at every face.
4. **The server rejects the move as `CLIPPED_INTO_BLOCK`.** Paper logged no "moved wrongly" warning (that path logs by default). A throwaway logging plugin on `PlayerFailMoveEvent` recorded 230 failures, all `CLIPPED_INTO_BLOCK`, with server width **0.600000024** and box edge **4.000000012** at the client's claimed x = 3.7.

**Cause.** Minecraft stores entity dimensions as floats: `0.6f` widened to double is 0.6000000238. prismarine-physics hard-codes `playerHalfWidth: 0.3`. Its collision stops the box exactly on the face, which in the server's geometry is 1.2e-8 inside the block. A vanilla client uses the float width and stops just short. Movement away from blocks is unaffected, which fits the earlier "works on flat ground, fails at some spots" pattern. That earlier pattern is consistent with this cause but was not re-measured at the historical spots.

**Workaround and A/B.** After spawn, set `bot.physics.playerHalfWidth = Math.fround(0.6) / 2` (and `playerHeight = Math.fround(1.8)` for parity). Same fixture, same probe, fresh world per run:

| Stack | Variant | Server `PlayerFailMoveEvent`s | Pathfinder around the wall | Contact trials (4) |
|---|---|---|---|---|
| Native 26.1.2 | baseline | 221, all `CLIPPED_INTO_BLOCK` | 15 s deadline, 160 corrections | stuck at the face, 8–20 corrections each |
| Native 26.1.2 | float hitbox | **0** | **arrived**, 0 corrections | slide freely, 0 corrections |
| 26.2 + Via 5.12.2 | baseline | 234, all `CLIPPED_INTO_BLOCK` | 15 s deadline, 192 corrections | stuck at the face, 6–14 corrections each |
| 26.2 + Via 5.12.2 | float hitbox | **0** | **arrived**, 0 corrections | slide freely, 0 corrections |

With the workaround, the server's position readback at the face is 3.699999988, the vanilla-consistent flush position, and client and server endpoints agreed after every trial.

**Upstream.** prismarine-physics master (`1667e81`) still uses 0.3. The open, unmerged [prismarine-physics#159](https://github.com/PrismarineJS/prismarine-physics/pull/159) makes this exact change (`Math.fround(0.6 / 2)`) for the same diagnosis. [mineflayer-pathfinder#364](https://github.com/PrismarineJS/mineflayer-pathfinder/pull/364) widens the box to 0.30001 instead, and [prismarine-physics#135](https://github.com/PrismarineJS/prismarine-physics/pull/135) adds a contact epsilon instead. This spike validated only the float-width variant.

**Limits.** These were direct-client trials on one stone fixture with full-block collision only. Stairs, slabs, fences, doors, water, step-up and ceilings were not tested. Width and height were changed together, though only the width matters for wall contact. One username per fresh world, one run per cell. Not tested: `ActionService.stop`, the sidecar, dig/place, faults or policy. Evidence (scripts, plugin source, lockfile, redacted logs; no worlds) is retained under `~/.local/share/minecraft-ai-bridge/evidence/mineflayer-corner-20261123/`. All test containers were removed.

**Decision gate (2026-11-23).** Movement no longer blocks the sidecar work. The sidecar should apply the float-width setting at spawn and report it; remove it once a released prismarine-physics carries the fix. The section 7 gate should assert zero `CLIPPED_INTO_BLOCK` failures for wall-adjacent walks, and fixtures with non-full collision shapes (stairs, slabs, fences, doors) are still needed before claiming movement parity. No privileged MCPQ fallback in measured survival runs; Mineflayer is still not a supported survival backend until the section 7 gate passes.

## 2. Architecture

```
ControllerService ─▶ ActionService (policy, reach guard, idempotency, audit)  ← unchanged
                         │
                         ▼
               execute_action(adapter, action, params)
                 ├─ MCPQ handlers  ──▶ McpqWorldAdapter ──▶ MCPQ gRPC (server commands)
                 └─ Mineflayer handlers ─▶ MineflayerWorldAdapter ─▶ stdio JSON-RPC ─▶ Node sidecar ─▶ Minecraft protocol
```

- `execute_action` chooses the handler table by `adapter.capabilities.backend`. MCPQ handlers stay as they are. Mineflayer handlers call adapter methods that express what a player does, not commands.
- The shared `WorldAdapter` Protocol is narrowed to what both backends can honestly provide (position, health/food, inventory, block reads, time, players, chat, death/respawn events). Command methods (`run_as_player`, `run_command_blocking`, `set_block`, `teleport_player`) move to an MCPQ-only protocol. Code that needs them (observer NBT parsing, safety reflexes, chat commands) gets a per-backend path or reports the capability as missing.
- `Capabilities` already has `backend=mineflayer`, `movement=physical`, `crafting=vanilla`. The Mineflayer adapter reports `world_edit=False`, `max_interaction_distance≈4.5` (survival reach), and `supported_versions` taken from the connected session.
- Reach limits and authorization are unchanged and still enforced in Python before dispatch. Mineflayer adds the game's own limits on top (survival reach, needing the item in inventory, line of sight).
- **Authorization stays conservative at first.** `classify_action` depends only on the `ActionType`. Physical Mineflayer moves, digs and places therefore keep their current class and still need the service's `admin:world` token plus the matching `steve:world:*` delegation scope. Relaxing that for physical actions (for example, a survival-only scope that does not need `admin:world`) is a separate, later decision that would make the classification backend-aware.
- **Capabilities needs a schema extension.** Today it has no per-action field. Add `actions: dict[ActionType, SupportLevel]` (`supported` | `physical` | `unsupported`), which ControllerService checks before dispatch.

## 3. Capability parity matrix (controller-exposed actions)

| Action | MCPQ today | Mineflayer plan | Parity notes |
|--------|-----------|-----------------|--------------|
| check_position / health / hunger / inventory | NBT via commands | `bot.entity.position`, `bot.health`, `bot.food`, `bot.inventory` | Same shape, different source |
| check_time / weather / list_players | Commands | `bot.time`, `bot.isRaining`, `bot.players` | Equivalent |
| scan / scan_entities | Block reads and selector tests | `bot.blockAt` in loaded chunks; `bot.entities` | Mineflayer only sees loaded, visible chunks |
| chat | `post_to_chat` | `bot.chat` | Equivalent |
| wait / done | Local | Local | Equivalent |
| **walk_to** | A* plus stepwise teleports | `mineflayer-pathfinder` `goto`, with `Movements.canDig = false`, `allow1by1towers = false` and no scaffolding blocks | **Physical**: can fail, fall or take damage; longer. Pathfinder digs and builds by default, which would turn a movement grant into world edits; movement must never edit. |
| move_to / teleport | `/tp` (privileged) | **Unsupported**, or mapped to `walk_to` within reach limits | Teleporting needs OP; do not grant it |
| move_forward/back, turn, jump, sprint | Small teleports | Control states for a bounded time; `bot.look` | Physical |
| **break_block** | `setblock air` (instant, any block) | `bot.dig(block)` | Takes time, needs a suitable tool, drops items, needs reach |
| **place_block** | `setblock` (any block, no item needed) | `equip` + `bot.placeBlock(reference, face)` | Needs the item in inventory and an adjacent reference block |
| equip_item / equip_best_weapon / drop_item | Inventory commands | `bot.equip`, `bot.toss` | Equivalent |
| craft_item | Privileged-simulated | `bot.craft` with a recipe (crafting table nearby for 3×3) | Vanilla rules |
| eat / heal | Effects and commands (heal is privileged) | `bot.consume`; heal **unsupported** | No cheat healing |
| attack | `damage` command | `bot.attack(entity)` | 26.x attack packet is still changing upstream |
| interact | `execute … run interact` | `bot.activateBlock` / `activateEntity` | Equivalent intent |
| **stop** (gate) | No dedicated action; tasks cancel between steps | `pathfinder.setGoal(null)` (not `stop()`, which runs on to a safe node), `clearControlStates()`, `stopDigging()` | Needed for both backends: add a `stop` action to the controller API |

Every action gets an explicit status per backend (supported, physical, unsupported) through the new `Capabilities.actions` field. An unsupported action is rejected with `ACTION_NOT_SUPPORTED` before dispatch, never silently mapped to a privileged path.

## 4. Sidecar protocol

- **Transport:** the Python adapter spawns `node sidecar/index.js`, and the two exchange newline-delimited JSON-RPC 2.0 messages over stdin/stdout, with stderr used for logs. There is no port to secure, the OS process boundary does the authentication, and closing stdin ends the bot.
- **Requests** (Python → sidecar): `connect{host, port, username, auth, version}`, `observe{}`, `block_at{x,y,z}`, `goto{x,y,z,range,timeout_ms}`, `dig{x,y,z,timeout_ms}`, `place{x,y,z,item,timeout_ms}`, `equip`, `consume`, `attack{entity_id}`, `chat{message}`, `stop{}`. Each request carries an `id` and a deadline. The sidecar answers with a result `{ok, data}` or a typed error (`TIMEOUT`, `NOT_REACHABLE`, `NO_ITEM`, `INTERRUPTED`, `NOT_CONNECTED`).
- **Notifications** (sidecar → Python): `spawn`, `health{health, food}`, `hurt{attacker_type?}`, `death{message}`, `respawn`, `chat`, `kicked{reason}`, `end{reason}`, plus a `heartbeat` every second. These feed the existing condition detector and event journal (`steve.damaged` with a real attacker, `steve.died`, `steve.respawned`), replacing MCPQ's NBT polling with push events.
- **One mutation at a time:** Python's ActionService already serializes dispatches. The sidecar also rejects a second mutating request while one is running.
- **Stop does not wait for the dispatch lock, but still goes through ActionService.** `ActionService.execute` holds `_dispatch_lock` for the whole handler, so a `stop` dispatched as an ordinary action would wait for the `goto` it is meant to end. Instead:
  - ActionService gets a second entry point, `interrupt(request)`, that never takes the dispatch lock. It runs the same steps as `execute` except dispatch serialization: the identity scope and policy hook (a `stop` action class that a session holder may always use), the audit trace, and the journal. It then calls `adapter.interrupt(op_id)` for the operation that is currently dispatched. If nothing is dispatched, it records a no-op.
  - ControllerService's `stop` validates the session, generation and credential like any action, then delegates to `ActionService.interrupt`. It never calls the adapter directly.
  - The adapter sends `stop{op_id}` to the sidecar. The in-flight handler then returns `INTERRUPTED`, which releases the lock.
  - **Operation targeting:** the adapter publishes the active `(epoch, op_id)` before sending an operation and clears it on completion only if it still matches. `interrupt` targets that pair. The sidecar treats a `stop` whose `op_id` is not running as a no-op, so a stop that races with A finishing can never stop B. ActionService's existing `_inflight` and `_dispatch_started` can't serve this purpose: the first includes queued requests and the second tracks only explicit request IDs.
  - `stop` is not a mutation and has no request-ID idempotency; a repeated stop is harmless.
  - The gate tests stop against a deliberately stalled `goto`.
- **Versioning:** the first message is `hello{protocol: 1, mineflayer, minecraft_version}`, and Python refuses a mismatched protocol version.

## 5. Faults and safety

- **Policies cannot be bypassed by faults:** authorization, reach limits, idempotency and audit all run in Python before a request is sent. A sidecar that crashes, hangs or behaves badly can only fail requests; it cannot widen what is allowed.
- **Outcomes when the sidecar or network fails:** a mutating request that times out, or whose sidecar dies, finishes as `OUTCOME_UNKNOWN` and is never retried automatically. Today's dispatcher cannot express that: `execute_action` turns handler exceptions into failed results, and ActionService records unsuccessful results as `failed`. So:
  - the Mineflayer adapter raises a dedicated `BackendOutcomeUnknownError`;
  - `execute_action` re-raises it instead of converting it;
  - ActionService records the existing `unknown` outcome status (as it already does for a dispatch cancelled midway) in memory and in the durable outcome store, so a replay returns `unknown` and never re-dispatches;
  - ControllerService returns `INTERRUPTED` with reason code `OUTCOME_UNKNOWN`;
  - the task runner checkpoints the step as `OUTCOME_UNKNOWN`, as it does for an in-flight step after a restart.
- **Deadlines fence the outstanding work.** A sidecar can stay alive and answer pings while one operation runs past its deadline, so neither watchdog below would catch it. Therefore:
  - every mutating request carries an `op_id` and `deadline_ms`, and the sidecar aborts the operation itself at the deadline;
  - when Python's own deadline (sidecar deadline plus a margin) passes, the adapter records `OUTCOME_UNKNOWN`, sends `stop{op_id}`, and enters a **fenced** state that rejects every new mutation;
  - it leaves the fenced state only when the sidecar acknowledges `stopped{op_id}` with no operation running. Without that acknowledgement within a few seconds, it kills the sidecar process;
  - each sidecar process and connection gets a new `epoch`. Responses and notifications from an older epoch are dropped, so a late result from before a restart or reconnect cannot be mistaken for current state.
- **Watchdogs:**
  - Python marks the adapter disconnected after 3 missed heartbeats and reports degraded capabilities.
  - The sidecar runs `stop` (clearing control states, stopping pathfinding and digging) when stdin closes or no Python request or ping arrives within 5 s. It quits the server if the parent is gone.
- **Reconnects:** after `kicked`/`end`, Python reconnects with backoff. Pending requests resolve as `NOT_CONNECTED` (reads) or `OUTCOME_UNKNOWN` (mutations).
- **Fast paths in the sidecar:** safety logic stays in Python's `SafetySupervisor`. The sidecar reacts to push events within one tick, which is faster than MCPQ polling. A sidecar-local reflex (for example stopping at a lava edge) is a later option, not part of the gate.

## 6. Identity mapping

- `steve_id` stays the stable logical ID. Its backend config names the backend (`mcpq` | `mineflayer`) and, for Mineflayer, `username`, `auth: offline | microsoft`, and `version`.
- **One live backend per Steve.** Migrating between backends is an explicit admin operation, never automatic.
- **Offline-mode collision:** our bot plugin and an offline-mode Mineflayer login both derive the UUID from `OfflinePlayer:<name>`. A Mineflayer bot with the same name as a summoned fake player therefore has the same UUID, and the server refuses or kicks one of them ("already online"). Use a distinct username per backend, or make the adapter refuse to connect while a fake player with that name is online.
- **Microsoft auth** (online-mode servers) needs a device-code login and token cache. That is a credential the operator provides, kept out of controller-visible config, and is out of scope for the gate.
- **Offline mode trusts the username as identity.** That is acceptable for this isolated loopback test server and the gate experiment. It does not enable protected chat commands: those still require an explicitly asserted online-mode server, so they stay disabled with an offline Mineflayer login.

## 7. What the gate test looks like

The test mirrors `tests/test_phase_c_integration.py`: a live server and a Mineflayer-backed Steve. A controller drives observe, walk_to, dig, place and stop through `ControllerService`/`ActionService`, and the test asserts:

- each action is audited and policy-checked;
- an out-of-reach edit is still refused;
- killing the sidecar while `goto` is running leaves an `OUTCOME_UNKNOWN` result, no further mutation, and a refused next request until reconnect;
- a sidecar that stays alive but stalls an operation past its deadline is fenced: the result is `OUTCOME_UNKNOWN`, new mutations are refused until it acknowledges `stopped`, and it is killed if it never does;
- `stop` ends a deliberately stalled `goto` without waiting for it;
- a controller with `steve:world:move` but not `steve:world:edit` cannot cause a block change by walking into an obstacle;
- a replayed request ID does not dig or place twice.

## 8. Implementation (2026-12-25)

`mineflayer-sidecar/`, `runtime/mineflayer_adapter.py` and
`minecraft/mineflayer_actions.py`. The gate in section 7 is
`tests/test_mineflayer_integration.py`; it passed on Paper 26.2 build 123 with
ViaVersion/ViaBackwards 5.12.2 and mineflayer 4.39.1.

**Movement.** The walks past a stone wall, fences, glass panes, stairs, slabs, a
step, a closed door and a water trench all arrived with 0 corrections, and the
server and client agreed on the end position. Not tested: ladders, ceilings,
swimming in depth, moving mobs in the way, unloaded terrain.

**A second upstream bug.** mineflayer-pathfinder 2.4.5 sometimes answered "No path
to the goal!" on open ground. `postProcessPath` shifts the nodes of a partial path
in place while the search still uses them, so a search longer than one 40 ms tick
can no longer recognise its goal. `pathfinder-fix.js` hands out copies.

**Where it differs from the design above:**
- No `adapter.interrupt(op_id)`. The handler polls the existing stop/safety signal
  and stops its own operation by ID, which also gives safety reflexes the same path.
- After an overrun and a stop, a late answer is used if it arrives within 6 s.
  Only without one is the process killed and the outcome unknown.
- A process death is the epoch: replies cannot outlive their process's pipe.
- `heal` eats a golden apple instead of being unsupported.
- No `[mineflayer]` Python extra, since the backend adds no Python dependency.

**Known limits.** The attack reflex hits once per observed health drop with
whatever is held, so an unarmed Steve loses to a real mob.

## Next steps

1. **Done:** the live compatibility check ([section 1.1](#11-live-compatibility-check-2026-11-10)). **Done (2026-11-23):** the cause of the snap-back: float player width, `CLIPPED_INTO_BLOCK` ([section 1.5](#15-root-cause-float-player-width-2026-11-23)), with a validated client workaround on native and translated servers. **Open:** collision-shape fixtures beyond full blocks, and the upstream fix landing in a released prismarine-physics.
2. Refactor first, with no behaviour change. **Done** (#54): select the handler table by backend; add `Capabilities.actions` and return `ACTION_NOT_SUPPORTED` per action; add the `BackendOutcomeUnknownError` path to ActionService. **Done** (#55): the lock-free `stop` controller call. On MCPQ it stops every dispatch running at that moment at its next multi-step check, using a stop generation instead of `(epoch, op_id)`; the sidecar adapter adds `adapter.interrupt(op_id)` with the targeting described in section 4. **Done** (#56): split `WorldAdapter` into the shared protocol and the MCPQ-only `McpqCommandAdapter`. Only MCPQ's action handlers (and the orchestrator's follow mode, which is MCPQ-specific) use commands. Observer, InventoryManager, safety reflexes and chat commands already read through shared methods or through the backend's own `check_*` handlers, so the Mineflayer handler table must provide `check_*` handlers returning the same result data keys (for example `position_raw`), or Observer needs a per-backend reader.
3. **Done** (2026-12-25, section 8): sidecar and `MineflayerWorldAdapter` behind an optional extra (`[mineflayer]`), with unit tests that use a fake sidecar speaking the JSON-RPC protocol.
4. **Done** (2026-12-25, section 8): live gate test as described in section 7.
