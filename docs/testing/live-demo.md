# Live demo

`scripts/live-demo.py` runs a short demo in the disposable smoke arena and
grades it from the server, not from the agent's own report.

| Scene | What happens | Passes when |
|---|---|---|
| `setup` | Summons Steve if needed, resets the arena, peaceful | The whole arena, position and inventory read back correctly |
| `build` | An LLM controls Steve through the MCP bridge and builds a 5x5 hut with a doorway and roof | All 55 blocks, the doorway and the empty inside read back correctly |
| `defend` | A zombie attacks while no LLM is involved | The journal shows damage and a successful attack reflex, the zombie is gone, and Steve survived |
| `pickaxe` | Only when named, on the Mineflayer backend: an LLM starts empty-handed in a natural forest and makes a wooden pickaxe | The server's statistics show at least 3 logs mined and picked up, a table crafted and placed, a pickaxe crafted, movement on foot and no death, and the pickaxe is in the inventory |

## The pickaxe scene

This is survival play by a real game client: physical walking, timed chopping,
dropped items, real recipes, no operator commands during the run. The operator
only sets up: peaceful, daytime, an empty inventory and a teleport to the start.

Start the bridge with `--backend mineflayer` and its default edit distance (the
client enforces the game's own reach), then:

```sh
python scripts/live-demo.py --output /private/evidence/pickaxe \
  --event-journal /path/to/events.sqlite3 --forest X Z pickaxe
```

Each run cuts a real tree, so use a new spot each time. A run whose agent stops
without closing its session blocks the next one until the lease ends (5 minutes).

**Results (2026-12-26).** The last batch passed 4 of 5 runs, each at a spot chosen
beforehand, in 81 to 107 s. Before that, 1 of 3 single runs succeeded and two
batches passed 2 of 5 and 3 of 5; the tools changed in between; one more batch was void because the first run left
its session open. Nearly every failure came from tool feedback that hid something a
player would see: drops already collected, a trunk behind leaves, crafting listed
as unsupported. The prompt changed once, to say that leaves can be broken and
another tree used. In the one failure of the last batch the agent was told it
needed cherry planks for sticks, although any planks do, and later could not reach
a dropped log. The message was fixed afterwards and has not been tried with an LLM.

## What the other scenes do not show

They use the MCPQ backend. Walking is teleport-simulated, placing blocks uses no
items, and attacks are `/damage` commands. They show LLM control, durable tasks
and an independent reflex, not survival play.

Steve fights the mob scene without armour or effects and loses about half his
health. The attack reflex answers one observed health drop with one 8-damage hit,
about 1.6 s later, so a 20 HP zombie takes three.

**Armour makes the scene fail.** With a full set of iron armour each hit costs
about 1.1 health, below the reflex's 1.5 trigger (`sudden_health_drop`), so Steve
never hits back.

The bot plugin must include the player tick (rebuild it with
`scripts/download-plugins.sh`). With an older build healing and armour do nothing,
and Steve died in all four unaided fights.

## Results so far (2026-12-25)

Two full runs in a row passed all three scenes (build 79 s and 105 s, mob scene
about 11 s), with Steve on Resistance II. After the bot plugin began ticking him,
the mob scene passed all six runs without it (12-15 s). The LLM was the profile's
Haiku fallback, because the primary model's quota was used up. Earlier failures, all kept as evidence outside the repository:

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
