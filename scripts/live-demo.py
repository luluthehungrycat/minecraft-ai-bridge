#!/usr/bin/env python3
"""Run the live demo in the disposable smoke arena and grade it from the server.

Operator-only. Needs a disposable Paper world with MCPQ, a running
minecraft-ai-bridge-mcp for the Steve, and the steve-player Hermes profile.

  setup   summon the Steve if needed, then reset and verify the arena
  build   Steve (an LLM through the MCP bridge) builds a hut
  defend  a zombie attacks while no LLM is involved; the bridge's own safety
          reflex has to deal with it (Steve has no armour or effects)

One more scene runs only when named, against a bridge started with
--backend mineflayer:

  pickaxe  Steve (an LLM) starts empty-handed in a real forest, chops a tree,
           collects the logs and crafts a wooden pickaxe, as a survival player

Verdicts come from block reads and the event journal, not the agent's report.
The first three scenes use the MCPQ backend: movement is teleport-simulated and
placing uses no items. In pickaxe the server's own statistics are the evidence.
Watch with a normal 26.2 client.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import re
import sqlite3
import sys
import time
from pathlib import Path
from types import ModuleType
from typing import Any
from uuid import uuid4

SCENES = ("setup", "build", "defend")
DOOR = {(0, 101, 4), (0, 102, 4)}
WALLS = {
    (x, y, z)
    for x in range(-2, 3)
    for z in range(4, 9)
    for y in (101, 102)
    if x in (-2, 2) or z in (4, 8)
} - DOOR
ROOF = {(x, 103, z) for x in range(-2, 3) for z in range(4, 9)}
HUT = {**dict.fromkeys(WALLS, "cobblestone"), **dict.fromkeys(ROOF, "oak_planks")}
INTERIOR = {(x, y, z) for x in range(-1, 2) for y in (101, 102) for z in range(5, 8)}
TAG = "mab_demo"
GOAL = (
    "Live demo {prefix}; use that prefix for every request ID. Your private arena has a "
    "stone floor at y=100, bedrock walls at x/z +/-12, and you start at (0.5,101,0.5). "
    "Say hello in chat, then build a small hut: a 5x5 footprint covering x=-2..2, z=4..8. "
    "Cobblestone perimeter walls at y=101 and y=102, with a doorway left open at x=0, z=4 "
    "(both heights). A flat oak_planks roof over the whole footprint at y=103. Keep the "
    "inside empty. Move only with walk_to, never move_to, so viewers see you walk. Go to "
    "(0.5,101,6.5) first: every block is in reach from there. Build "
    "with a durable task of place_block steps rather than one call per block, at most 100 "
    "steps per task. Afterwards walk out through the doorway to (0.5,101,1.5) and announce "
    "in chat that the hut is finished. Do not touch the floor, the perimeter or the logs. "
    "Use only Minecraft tools, and close your controller session when done."
)

# Server statistics for the pickaxe scene: objective to criterion.
WOODS = ("oak", "birch")
STATISTICS = {
    **{f"mab_mined_{w}": f"minecraft.mined:minecraft.{w}_log" for w in WOODS},
    **{f"mab_got_{w}": f"minecraft.picked_up:minecraft.{w}_log" for w in WOODS},
    "mab_table": "minecraft.crafted:minecraft.crafting_table",
    "mab_placed": "minecraft.used:minecraft.crafting_table",
    "mab_pick": "minecraft.crafted:minecraft.wooden_pickaxe",
    "mab_walked": "minecraft.custom:minecraft.walk_one_cm",
    "mab_sprinted": "minecraft.custom:minecraft.sprint_one_cm",
    "mab_deaths": "deathCount",
}
PICKAXE_GOAL = (
    "Live demo {prefix}; use that prefix for every request ID. You are a survival player in a "
    "natural forest with empty hands. Say hello in chat, then make yourself a wooden pickaxe "
    "from scratch: find a tree, walk to it, chop at least 3 logs, pick them up, craft what you "
    "need, place your crafting table, craft the pickaxe and hold it. If a tree is awkward, break "
    "the leaves in the way or use another tree; keep going until you hold the pickaxe. "
    "Announce in chat when you "
    "have it. Use only Minecraft tools, and close your controller session when done."
)


def load_sibling(name: str) -> ModuleType:
    """Import a neighbouring script, whose file name is not a module name."""
    spec = importlib.util.spec_from_file_location(
        name.replace("-", "_"), Path(__file__).with_name(f"{name}.py")
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def check_hut(world: Any) -> list[str]:
    """Every mismatch between the world and the requested hut."""
    want = {**HUT, **dict.fromkeys(DOOR | INTERIOR, "air")}
    problems = []
    for (x, y, z), kind in sorted(want.items()):
        got = (await world.get_block(x, y, z)).removeprefix("minecraft:")
        if got != kind:
            problems.append(f"({x},{y},{z}) is {got}, expected {kind}")
    return problems


def journal_events(path: Path, after: int, steve: str) -> list[dict[str, Any]]:
    """This Steve's journaled events after a cursor, opened read-only."""
    with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as db:
        rows = db.execute(
            "SELECT cursor, payload FROM events WHERE cursor > ? ORDER BY cursor", (after,)
        ).fetchall()
    events = [{**json.loads(payload), "cursor": cursor} for cursor, payload in rows]
    return [e for e in events if e.get("steve_id") == steve]


def last_cursor(path: Path) -> int:
    with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as db:
        return int(db.execute("SELECT COALESCE(MAX(cursor), 0) FROM event_ids").fetchone()[0])


def grade_defence(events: list[dict[str, Any]], zombie_alive: bool) -> list[str]:
    """Problems with the mob scene; empty means the reflex handled it."""
    attacks = [
        e
        for e in events
        if e["type"] == "safety.intervened"
        and e["payload"].get("action") == "attack"
        and e["payload"].get("success")
    ]
    problems = []
    if not any(e["type"] == "steve.damaged" for e in events):
        problems.append("no steve.damaged event: the zombie never hit")
    if not attacks:
        problems.append("no successful attack reflex in the journal")
    if any(e["type"] == "steve.died" for e in events):
        problems.append("Steve died")
    if zombie_alive:
        problems.append("the zombie is still alive")
    return problems


async def setup(world: Any, args: argparse.Namespace) -> dict[str, Any]:
    if await world.get_player_pos() is None:
        await world.run_command_blocking(f"botsummon {args.player}")
        for _ in range(10):
            await asyncio.sleep(1)
            if await world.get_player_pos() is not None:
                break
    await world.run_command_blocking(f"effect give {args.player} minecraft:instant_health 1 3")
    await world.run_command_blocking(f"effect give {args.player} minecraft:saturation 1 20")
    # Items dropped by an earlier death would otherwise be picked up again.
    await world.run_command_blocking(
        "execute positioned 0 101 0 run kill @e[type=minecraft:item,distance=..30]"
    )
    report = await load_sibling("reset-smoke-arena").reset(world, args.player, "peaceful")
    return {"problems": report["problems"]}


async def run_agent(args: argparse.Namespace, scene: str, goal: str) -> dict[str, Any]:
    """Give the profile's LLM a goal and wait for it; problems are about the run only."""
    # A Hermes gateway that found the bridge down parks the connection, and the
    # agent then has no Minecraft tools. This reload affects this profile only.
    reload = await asyncio.create_subprocess_exec(
        *(args.profile, "chat", "-Q", "-q", "/reload mcp now"),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        reply = (await asyncio.wait_for(reload.communicate(), 90))[0].decode()
    except TimeoutError:
        reload.kill()
        await reload.wait()
        reply = "timed out"
    if not re.search(r"\b13 tool", reply):
        return {"problems": [f"the profile has no Minecraft tools: {reply[-300:]!r}"]}
    prefix = f"demo-{uuid4().hex[:8]}"
    started = time.monotonic()
    with (
        (args.output / f"{scene}.jsonl").open("wb") as out,
        (args.output / f"{scene}.stderr").open("wb") as err,
    ):
        process = await asyncio.create_subprocess_exec(
            args.profile,
            "chat",
            "--in",
            str(Path.home() / ".hermes/profiles" / args.profile),
            "--format",
            "stream-json",
            "--max-turns",
            "45",
            "-q",
            goal.format(prefix=prefix),
            stdout=out,
            stderr=err,
        )
        try:
            code = await asyncio.wait_for(process.wait(), args.build_timeout)
        except TimeoutError:
            process.kill()
            await process.wait()
            code = 124
    problems = []
    if code == 124:
        problems.append("agent timed out; its session or task may still be running")
    elif code:
        problems.append(f"agent exited with {code}")
    return {"seconds": round(time.monotonic() - started, 1), "problems": problems}


async def build(world: Any, args: argparse.Namespace) -> dict[str, Any]:
    result = await run_agent(args, "build", GOAL)
    return {**result, "problems": result["problems"] + await check_hut(world)}


def grade_pickaxe(statistics: dict[str, int], inventory: str) -> list[str]:
    """Problems with the pickaxe scene, judged from the server's own counters."""
    mined = sum(statistics[f"mab_mined_{wood}"] for wood in WOODS)
    collected = sum(statistics[f"mab_got_{wood}"] for wood in WOODS)
    travelled = statistics["mab_walked"] + statistics["mab_sprinted"]
    checks = {
        f"mined {mined} logs, expected at least 3": mined >= 3,
        f"picked up {collected} logs, expected at least 3": collected >= 3,
        "crafted no crafting table": statistics["mab_table"] >= 1,
        "placed no crafting table": statistics["mab_placed"] >= 1,
        "crafted no wooden pickaxe": statistics["mab_pick"] >= 1,
        f"covered {travelled} cm on foot, expected at least 100": travelled >= 100,
        "Steve died": statistics["mab_deaths"] == 0,
        "no wooden pickaxe in the inventory": '"minecraft:wooden_pickaxe"' in inventory,
    }
    return [problem for problem, passed in checks.items() if not passed]


async def pickaxe(world: Any, args: argparse.Namespace) -> dict[str, Any]:
    name = args.game_player
    run = world.run_command_blocking
    x, z = args.forest
    if "No entity" in await run(f"data get entity {name} Pos"):
        return {"problems": [f"{name} is not online: start the bridge with --backend mineflayer"]}
    await run("difficulty peaceful")
    await run("time set day")
    await run("weather clear")
    await run(f"gamemode survival {name}")
    await run(f"forceload add {x} {z}")
    try:
        await asyncio.sleep(3)
        await run(
            f"execute positioned {x} 0 {z} positioned over motion_blocking_no_leaves "
            f"run tp {name} ~ ~ ~"
        )
    finally:
        await run(f"forceload remove {x} {z}")
    await asyncio.sleep(3)  # the client loads the forest
    await run(f"clear {name}")
    for objective, criterion in STATISTICS.items():
        await run(f"scoreboard objectives remove {objective}")
        await run(f"scoreboard objectives add {objective} {criterion}")
        await run(f"scoreboard players set {name} {objective} 0")
    before = await run(f"data get entity {name} Inventory")
    if not before.rstrip().endswith("[]"):
        return {"problems": [f"Steve does not start empty-handed: {before!r}"]}
    try:
        result = await run_agent(args, "pickaxe", PICKAXE_GOAL)
        inventory = await run(f"data get entity {name} Inventory")
        held = await run(f"data get entity {name} SelectedItem.id")
        statistics = {}
        for objective in STATISTICS:
            reply = await run(f"scoreboard players get {name} {objective}")
            match = re.search(r" has (-?\d+) ", reply)
            statistics[objective] = int(match[1]) if match else 0
    finally:
        for objective in STATISTICS:
            await run(f"scoreboard objectives remove {objective}")
    return {
        **result,
        "statistics": statistics,
        "inventory": inventory,
        "held": held,
        "problems": result["problems"] + grade_pickaxe(statistics, inventory),
    }


async def defend(world: Any, args: argparse.Namespace) -> dict[str, Any]:
    selector = f"@e[type=minecraft:zombie,tag={TAG}]"
    cursor = last_cursor(args.event_journal)
    alive = True
    started = time.monotonic()
    try:
        health = await world.run_command_blocking(f"data get entity {args.player} Health")
        if not health.rstrip().endswith(" 20.0f"):
            return {"problems": [f"Steve is not at full health: {health!r}"]}
        await world.run_command_blocking("difficulty easy")
        # North of Steve is clear of the fixtures and the hut. The helmet keeps it
        # from burning, so only Steve can end the fight.
        await world.run_command_blocking(
            f"execute at {args.player} run summon minecraft:zombie ~ ~ ~-4 "
            f'{{Tags:["{TAG}"],PersistenceRequired:1b,'
            'equipment:{head:{id:"minecraft:leather_helmet",count:1}}}'
        )
        response = await world.run_command_blocking(f"execute if entity {selector}")
        if not re.search(r"Count: \d+|Test passed", response):
            return {"problems": [f"zombie did not spawn: {response!r}"]}
        while alive and time.monotonic() - started < args.defend_timeout:
            await asyncio.sleep(0.5)
            response = await world.run_command_blocking(f"execute if entity {selector}")
            alive = "Test passed" in response
        health_after = await world.run_command_blocking(f"data get entity {args.player} Health")
        health_after = health_after.rsplit(" ", 1)[-1]
        await asyncio.sleep(2)  # let the journal writer catch up
    finally:
        # Peaceful removes every hostile mob, including ours.
        await world.run_command_blocking("difficulty peaceful")
    events = journal_events(args.event_journal, cursor, args.player)
    return {
        "seconds": round(time.monotonic() - started, 1),
        "health_after": health_after,
        "events": [{"type": e["type"], "payload": e["payload"]} for e in events],
        "problems": grade_defence(events, alive),
    }


SCENE_RUNNERS = {"setup": setup, "build": build, "defend": defend, "pickaxe": pickaxe}


async def run(args: argparse.Namespace) -> int:
    from minecraft_ai_bridge.minecraft.mc_api import McpqClient

    args.output.mkdir(parents=True, exist_ok=True, mode=0o700)
    world = McpqClient(host=args.host, port=args.port, player_name=args.player)
    await world.connect(retries=3)
    failed = False
    try:
        for name in args.scenes:
            result = await SCENE_RUNNERS[name](world, args)
            report = {"scene": name, "verdict": "FAIL" if result["problems"] else "PASS", **result}
            (args.output / f"{name}.json").write_text(json.dumps(report, indent=2))
            print(json.dumps(report, indent=2), flush=True)
            if result["problems"]:
                failed = True
                break
    finally:
        await world.disconnect()
    return int(failed)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--event-journal", required=True, type=Path)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=1789)
    parser.add_argument("--player", default="SmokeSteve")
    parser.add_argument("--game-player", default="Steve", help="Mineflayer username (pickaxe)")
    parser.add_argument(
        "--forest",
        type=int,
        nargs=2,
        metavar=("X", "Z"),
        help="where the pickaxe scene starts; pick a spot whose trees are untouched",
    )
    parser.add_argument("--profile", default="steve-player")
    parser.add_argument("--build-timeout", type=float, default=600)
    parser.add_argument("--defend-timeout", type=float, default=45)
    parser.add_argument("scenes", nargs="*", metavar="scene", help=f"default: {' '.join(SCENES)}")
    args = parser.parse_args()
    args.scenes = args.scenes or list(SCENES)
    if "pickaxe" in args.scenes and args.forest is None:
        parser.error("the pickaxe scene needs --forest X Z")
    if unknown := set(args.scenes) - set(SCENE_RUNNERS):
        parser.error(f"unknown scene: {', '.join(sorted(unknown))}")
    sys.exit(asyncio.run(run(args)))


if __name__ == "__main__":
    main()
