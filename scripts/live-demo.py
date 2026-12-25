#!/usr/bin/env python3
"""Run the live demo in the disposable smoke arena and grade it from the server.

Operator-only. Needs a disposable Paper world with MCPQ, a running
minecraft-ai-bridge-mcp for the Steve, and the steve-player Hermes profile.

  setup   summon the Steve if needed, then reset and verify the arena
  build   Steve (an LLM through the MCP bridge) builds a hut
  defend  a zombie attacks while no LLM is involved; the bridge's own safety
          reflex has to deal with it (Steve is given Resistance II, see HANDICAP)

Verdicts come from block reads and the event journal, not the agent's report.
Movement is teleport-simulated and placing uses no items, so this shows
control and planning, not survival play. Watch with a normal 26.2 client.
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
# The attack reflex answers with one 8-damage hit per observed health drop, about
# 1.6 s later, while the zombie hits about once a second. A 20 HP zombie takes
# three, and Steve died just before the third in four of four unaided runs. Iron
# armour did not reduce the damage on this bot, so the scene uses this handicap.
HANDICAP = "minecraft:resistance 60 1"  # 40% less damage; reported in the result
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
    # Healing effects never tick on the summoned bot, so a hurt Steve starts over:
    # the bot plugin respawns him at full health.
    health = await world.run_command_blocking(f"data get entity {args.player} Health")
    if not health.rstrip().endswith(" 20.0f"):
        await world.run_command_blocking(f"kill {args.player}")
        await asyncio.sleep(2)
    # Items dropped by an earlier death would otherwise be picked up again.
    await world.run_command_blocking(
        "execute positioned 0 101 0 run kill @e[type=minecraft:item,distance=..30]"
    )
    report = await load_sibling("reset-smoke-arena").reset(world, args.player, "peaceful")
    return {"problems": report["problems"]}


async def build(world: Any, args: argparse.Namespace) -> dict[str, Any]:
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
        (args.output / "build.jsonl").open("wb") as out,
        (args.output / "build.stderr").open("wb") as err,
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
            GOAL.format(prefix=prefix),
            stdout=out,
            stderr=err,
        )
        try:
            code = await asyncio.wait_for(process.wait(), args.build_timeout)
        except TimeoutError:
            process.kill()
            await process.wait()
            code = 124
    problems = await check_hut(world)
    if code == 124:
        problems.append("agent timed out; its session or task may still be running")
    elif code:
        problems.append(f"agent exited with {code}")
    return {"seconds": round(time.monotonic() - started, 1), "problems": problems}


async def defend(world: Any, args: argparse.Namespace) -> dict[str, Any]:
    selector = f"@e[type=minecraft:zombie,tag={TAG}]"
    cursor = last_cursor(args.event_journal)
    alive = True
    started = time.monotonic()
    try:
        health = await world.run_command_blocking(f"data get entity {args.player} Health")
        if not health.rstrip().endswith(" 20.0f"):
            return {"problems": [f"Steve is not at full health: {health!r}"]}
        await world.run_command_blocking(f"effect give {args.player} {HANDICAP}")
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
        await asyncio.sleep(2)  # let the journal writer catch up
    finally:
        # Peaceful removes every hostile mob, including ours.
        await world.run_command_blocking("difficulty peaceful")
        await world.run_command_blocking(f"effect clear {args.player} minecraft:resistance")
    events = journal_events(args.event_journal, cursor, args.player)
    return {
        "seconds": round(time.monotonic() - started, 1),
        "handicap": HANDICAP,
        "events": [{"type": e["type"], "payload": e["payload"]} for e in events],
        "problems": grade_defence(events, alive),
    }


async def run(args: argparse.Namespace) -> int:
    from minecraft_ai_bridge.minecraft.mc_api import McpqClient

    args.output.mkdir(parents=True, exist_ok=True, mode=0o700)
    world = McpqClient(host=args.host, port=args.port, player_name=args.player)
    await world.connect(retries=3)
    failed = False
    try:
        for name in args.scenes:
            result = await {"setup": setup, "build": build, "defend": defend}[name](world, args)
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
    parser.add_argument("--profile", default="steve-player")
    parser.add_argument("--build-timeout", type=float, default=600)
    parser.add_argument("--defend-timeout", type=float, default=45)
    parser.add_argument("scenes", nargs="*", metavar="scene", help=f"default: {' '.join(SCENES)}")
    args = parser.parse_args()
    args.scenes = args.scenes or list(SCENES)
    if unknown := set(args.scenes) - set(SCENES):
        parser.error(f"unknown scene: {', '.join(sorted(unknown))}")
    sys.exit(asyncio.run(run(args)))


if __name__ == "__main__":
    main()
