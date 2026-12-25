# Live demo

`scripts/live-demo.py` runs a short demo in the disposable smoke arena and
grades it from the server, not from the agent's own report.

| Scene | What happens | Passes when |
|---|---|---|
| `setup` | Summons Steve if needed, resets the arena, peaceful | The whole arena, position and inventory read back correctly |
| `build` | An LLM controls Steve through the MCP bridge and builds a 5x5 hut with a doorway and roof | All 55 blocks, the doorway and the empty inside read back correctly |
| `defend` | A zombie attacks while no LLM is involved | The journal shows damage and a successful attack reflex, the zombie is gone, and Steve survived |

## What it does not show

This is the MCPQ backend. Walking is teleport-simulated, placing blocks uses no
items, and attacks are `/damage` commands. It shows LLM control, durable tasks
and an independent reflex. It does not show survival play.

The mob scene has a handicap: Steve gets Resistance II. Without it he died in
all four runs (one bare, three with iron armour). Two limits cause that:

- The reflex answers one observed health drop with one 8-damage hit, about 1.6 s
  later. A 20 HP zombie needs three, and it hits about once a second.
- On the summoned bot, equipped iron armour left the armour attribute at 0, and
  an instant-health effect stayed at duration 1 without healing. A regeneration
  effect did not heal either. The plugin does not tick the fake player as a
  client connection would, which is the likely cause but has not been tested.
  Controller and reflex `heal` use the same effects, so expect no healing there.

## Results so far (2026-12-25)

Two full runs in a row passed all three scenes (build 79 s and 105 s, mob scene
about 11 s). The mob scene passed all six runs started at full health with the
handicap. The LLM was the profile's Haiku fallback, because the primary model's
quota was used up. Earlier failures, all kept as evidence outside the repository:

- The agent had no Minecraft tools, because the Hermes gateway had parked its
  connection while the bridge was down. The script now reloads it first.
- The build paused after 31 of 55 blocks, because renewing the controller session
  refused the action in flight. Fixed in the bridge.

## Run it

Needs the disposable Paper world with MCPQ, `minecraft-ai-bridge-mcp` running for
the same Steve, and the [`steve-player` profile](../../profiles/steve-player/README.md).
Never point it at a shared world: setup clears the arena and kills Steve if hurt.

```sh
python scripts/live-demo.py --output /private/evidence/demo \
  --event-journal /path/to/events.sqlite3
```

Name scenes to run only those, for example `setup defend`. To watch, join with a
26.2 client. Keep an offline-mode server on loopback and use an SSH tunnel:

```sh
ssh -L 25565:127.0.0.1:25565 <host>   # then join localhost
```

Use `/gamemode spectator` from the server console for a free camera; a survival
viewer can block Steve's path or draw the zombie away.
