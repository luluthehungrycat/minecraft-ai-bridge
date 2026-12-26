"""RFC-0001 Phase D gate, live: a Mineflayer Steve driven through ControllerService.

A real game client joins a Paper server and observes, walks, digs, places and
stops through the same authorization, reach and idempotency gate as MCPQ. MCPQ
is used only by the test itself, as the operator: it builds a small arena in the
sky, hands out items, and reads the results back independently of the client.

Needs MCPQ, the game port (``MC_GAME_PORT``), an installed sidecar
(``npm ci --prefix mineflayer-sidecar``) and, on a server newer than the client,
ViaVersion and ViaBackwards. Skips otherwise. Never run it on a shared world.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import signal
import socket
import sys
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from minecraft_ai_bridge.bridge.controller_safety import ControllerSafety
from minecraft_ai_bridge.minecraft.actions import ActionType
from minecraft_ai_bridge.minecraft.mc_api import McpqClient
from minecraft_ai_bridge.runtime import (
    ActionStatus,
    AuthzService,
    ControllerService,
    EventJournal,
    SqliteActionOutcomeStore,
)
from minecraft_ai_bridge.runtime.mineflayer_adapter import (
    MineflayerWorldAdapter,
    default_sidecar_command,
)
from tests.test_controller_service import _request

MC_HOST = os.environ.get("MC_API_HOST", "localhost")
MC_PORT = int(os.environ.get("MC_API_PORT", "1789"))
GAME_PORT = int(os.environ.get("MC_GAME_PORT", "25565"))
SIDECAR = Path(__file__).resolve().parents[1] / "mineflayer-sidecar"
NAME = "MabGate"
WORLD_SCOPES = {f"steve:world:{group}" for group in ("move", "edit", "items", "combat")}

# Arena: a stone floor in the sky. Block (x, y, z) below is relative to this.
OX, OY, OZ = 40, 200, 40
SIZE_X, SIZE_Z = 20, 12


def _reachable(port: int) -> bool:
    try:
        with socket.create_connection((MC_HOST, port), timeout=2):
            return True
    except OSError:
        return False


pytestmark = pytest.mark.skipif(
    not (
        (SIDECAR / "node_modules" / "mineflayer").is_dir()
        and _reachable(MC_PORT)
        and _reachable(GAME_PORT)
    ),
    reason="needs MCPQ, a game port and an installed Mineflayer sidecar",
)


class Operator:
    """The test's own view of, and changes to, the server."""

    def __init__(self, mc: McpqClient) -> None:
        self.mc = mc

    async def run(self, command: str) -> str:
        return (await self.mc.run_command_blocking(command)).strip()

    async def fill(self, a: tuple, b: tuple, block: str) -> None:
        (x1, y1, z1), (x2, y2, z2) = _at(*a), _at(*b)
        await self.run(f"fill {x1} {y1} {z1} {x2} {y2} {z2} {block}")

    async def is_block(self, position: tuple, block: str) -> bool:
        x, y, z = _at(*position)
        return (await self.run(f"execute if block {x} {y} {z} {block}")).startswith("Test passed")

    async def wait_block(self, position: tuple, block: str) -> None:
        async with asyncio.timeout(5):
            while not await self.is_block(position, block):
                await asyncio.sleep(0.1)

    async def position(self) -> tuple[float, ...]:
        """Steve's position in arena coordinates, as the server has it."""
        found = re.findall(r"(-?[\d.]+)d", await self.run(f"data get entity {NAME} Pos"))
        x, y, z = (float(value) for value in found)
        return x - OX, y - OY, z - OZ

    async def put(self, x: float, z: float) -> None:
        """Teleport Steve to a floor position and wait until the client is there too."""
        await self.run(f"tp {NAME} {OX + x} {OY + 1} {OZ + z}")
        await asyncio.sleep(1)

    async def clear(self) -> None:
        """Empty the arena down to its floor."""
        await self.fill((0, 1, 0), (SIZE_X, 6, SIZE_Z), "air")
        await self.fill((0, 0, 0), (SIZE_X, 0, SIZE_Z), "stone")
        await self.run(f"clear {NAME}")


def _at(x: float, y: float, z: float) -> tuple:
    return OX + x, OY + y, OZ + z


class Steve:
    """One Mineflayer Steve behind a ControllerService, with a controller session."""

    def __init__(self, world, service, token, session) -> None:
        self.world: MineflayerWorldAdapter = world
        self.service: ControllerService = service
        self.token = token
        self.session = session
        self._count = 0

    async def act(self, action: ActionType, request_id: str | None = None, **params):
        for axis, origin in (("x", OX), ("y", OY), ("z", OZ)):
            if axis in params:
                params[axis] += origin
        self._count += 1
        request = _request(self.session, action, params, request_id or f"r{self._count}")
        result = await self.service.submit_action(self.token, request)
        print(action.value, result.status.value, result.reason_code, result.message)
        return result

    async def sees(self, position: tuple, block: str) -> None:
        """Wait until a change the operator made has reached the client."""
        async with asyncio.timeout(5):
            while await self.world.get_block(*_at(*position)) != block:
                await asyncio.sleep(0.05)

    @property
    def pid(self) -> int:
        session = self.world._session
        assert session is not None
        return session._process.pid

    async def reconnected(self) -> None:
        async with asyncio.timeout(40):
            while not self.world.connected or await self.world.get_player_pos() is None:
                await asyncio.sleep(0.2)


@pytest.fixture
async def operator() -> AsyncIterator[Operator]:
    mc = McpqClient(host=MC_HOST, port=MC_PORT, player_name=NAME)
    await mc.connect(retries=3)
    op = Operator(mc)
    x, _, z = _at(0, 0, 0)
    area = f"{x} {z} {x + SIZE_X} {z + SIZE_Z}"
    await op.run(f"forceload add {area}")
    # A fill does nothing while the chunks are still loading.
    async with asyncio.timeout(20):
        while not await op.is_block((1, 0, 6), "stone"):
            await op.clear()
            await asyncio.sleep(0.2)
    await op.clear()
    try:
        yield op
    finally:
        await op.fill((0, 0, 0), (SIZE_X, 6, SIZE_Z), "air")
        await op.run(f"forceload remove {area}")
        await mc.disconnect()


@pytest.fixture
async def steve(operator, tmp_path) -> AsyncIterator[Steve]:
    world = MineflayerWorldAdapter(
        default_sidecar_command(SIDECAR),
        host=MC_HOST,
        port=GAME_PORT,
        username=NAME,
        version=os.environ.get("MINEFLAYER_VERSION", "26.1"),
    )
    auth = AuthzService(tmp_path / "authz.sqlite3")
    auth.register_steve("AIBot", ownership_mode="persistent", owner_id="owner")
    admin = auth.create_admin_credential("root")
    token = auth.create_credential(
        "AIBot", "owner", {"steve:control", *WORLD_SCOPES}, admin_token=admin.token
    ).token
    store = SqliteActionOutcomeStore(tmp_path / "outcomes.sqlite3")
    safety = object()
    service = ControllerService(
        world,
        auth,
        "AIBot",
        world_admin_token=auth.grant_admin_credential(admin.token, "op", {"admin:world"}).token,
        outcome_store=store,
        safety_authority=safety,
    )
    try:
        await world.connect()
        await operator.run(f"gamemode survival {NAME}")
        await operator.put(1.5, 6.5)
        await operator.run(f"clear {NAME}")
        steve = Steve(world, service, token, await service.open_session(token))
        steve.safety = safety  # type: ignore[attr-defined]
        yield steve
    finally:
        await service.aclose()
        await world.disconnect()
        store.close()
        auth.close()


# Each is a 1x3x5 wall (or other obstacle) across the straight line.
OBSTACLES = {
    "stone": [((8, 1, 4), (8, 3, 8), "stone")],
    "fence": [((8, 1, 4), (8, 1, 8), "oak_fence")],
    "pane": [((8, 1, 4), (8, 3, 8), "glass_pane")],
    "stairs": [((8, 1, 0), (8, 1, 12), "oak_stairs[facing=east]")],
    "slabs": [((8, 1, 0), (9, 1, 12), "smooth_stone_slab[type=bottom]")],
    "step": [((8, 1, 0), (9, 1, 12), "stone")],
    "door": [
        ((8, 1, 4), (8, 3, 8), "stone"),
        ((8, 1, 6), (8, 1, 6), "oak_door[half=lower,facing=east]"),
        ((8, 2, 6), (8, 2, 6), "oak_door[half=upper,facing=east]"),
    ],
    "water": [((7, 0, 0), (9, 0, 12), "water")],
}


async def test_walks_past_every_kind_of_obstacle(steve, operator):
    """Arrives where the server says it is, without the server moving it back."""
    report = {}
    for name, parts in OBSTACLES.items():
        await operator.clear()
        if name == "water":  # a floor under it, so it stays a one-deep trench
            await operator.fill((7, -1, 0), (9, -1, 12), "stone")
        for a, b, block in parts:
            await operator.fill(a, b, block)
        await operator.put(1.5, 6.5)
        result = await steve.act(ActionType.WALK_TO, x=14.5, z=6.5)
        x, y, z = await operator.position()
        client = result.data.get("position") or [math.nan] * 3
        drift = math.dist((x + OX, y + OY, z + OZ), client)
        report[name] = (
            result.status.value,
            result.data.get("corrections"),
            (round(x, 2), round(y, 2), round(z, 2)),
            round(drift, 3),
            result.message,
        )
    await operator.fill((7, -1, 0), (9, -1, 12), "air")
    print(json.dumps(report, indent=1))
    for name, (status, corrections, (x, y, z), drift, _message) in report.items():
        assert status == "succeeded", (name, report)
        assert corrections == 0, (name, report)
        assert (math.floor(x), math.floor(y), math.floor(z)) == (14, 1, 6), (name, report)
        assert drift < 0.1, (name, report)


async def test_a_walk_changes_nothing_and_cannot_break_in(steve, operator):
    await operator.fill((10, 1, 4), (14, 3, 8), "dirt")
    await operator.fill((11, 1, 5), (13, 2, 7), "air")
    await steve.sees((10, 1, 4), "dirt")
    result = await steve.act(ActionType.WALK_TO, x=12, y=1, z=6)
    assert result.status is ActionStatus.FAILED, result
    assert result.data["failure"] == "NOT_REACHABLE", result
    # A solid target means walking up to it.
    beside = await steve.act(ActionType.WALK_TO, x=10, y=3, z=6)
    assert beside.data["beside"] == "dirt", beside
    assert math.dist((await operator.position())[::2], (10.5, 6.5)) <= 2.6
    x, y, z = _at(10, 1, 4)
    count = await operator.run(f"fill {x} {y} {z} {x + 4} {y + 2} {z + 4} stone replace dirt")
    assert "57" in count, count  # 5*3*5 minus the 3*2*3 room


async def test_digs_collects_and_places_with_real_items(steve, operator):
    await operator.fill((3, 1, 6), (3, 1, 6), "oak_log")
    await steve.sees((3, 1, 6), "oak_log")

    empty = await steve.act(ActionType.PLACE_BLOCK, x=1, y=1, z=8, block_type="oak_log")
    assert empty.data["failure"] == "NO_ITEM", empty

    dug = await steve.act(ActionType.BREAK_BLOCK, "dig-1", x=3, y=1, z=6)
    assert dug.status is ActionStatus.SUCCEEDED, dug
    await operator.wait_block((3, 1, 6), "air")

    # The log dropped; walking over it picks it up, as for any player.
    await steve.act(ActionType.WALK_TO, x=3.5, z=6.5)
    async with asyncio.timeout(5):
        while "oak_log" not in await operator.run(f"data get entity {NAME} Inventory"):
            await asyncio.sleep(0.2)

    placed = await steve.act(ActionType.PLACE_BLOCK, x=5, y=1, z=6, block_type="oak_log")
    assert placed.status is ActionStatus.SUCCEEDED, placed
    await operator.wait_block((5, 1, 6), "oak_log")
    assert "oak_log" not in await operator.run(f"data get entity {NAME} Inventory")

    # Replaying the first request does not dig a block put back since.
    await operator.fill((3, 1, 6), (3, 1, 6), "air")
    await operator.put(1.5, 6.5)
    await operator.fill((3, 1, 6), (3, 1, 6), "oak_log")
    replay = await steve.act(ActionType.BREAK_BLOCK, "dig-1", x=3, y=1, z=6)
    assert replay.action_id == dug.action_id
    await asyncio.sleep(4)
    assert await operator.is_block((3, 1, 6), "oak_log")


async def test_collects_a_drop_it_cannot_stand_on(steve, operator):
    await operator.fill((6, 1, 6), (6, 3, 6), "oak_log")
    await steve.sees((6, 3, 6), "oak_log")
    # Under the rest of the trunk: a gap one block high.
    await operator.fill((6, 1, 6), (6, 1, 6), "air")
    x, y, z = _at(6.5, 1, 6.5)
    await operator.put(1.5, 6.5)
    await operator.run(f'summon item {x} {y} {z} {{Item:{{id:"oak_log",count:1}}}}')
    await asyncio.sleep(1)
    walk = await steve.act(ActionType.WALK_TO, x=6.5, y=1, z=6.5)
    assert walk.status is ActionStatus.SUCCEEDED, walk
    assert walk.data["collected"] == [{"item": "oak_log", "count": 1}], walk
    assert "oak_log" in await operator.run(f"data get entity {NAME} Inventory")


async def test_reaches_a_trunk_wrapped_in_leaves(steve, operator):
    await operator.fill((7, 1, 5), (9, 3, 7), "oak_leaves[persistent=true]")
    await operator.fill((8, 1, 6), (8, 3, 6), "oak_log")
    await steve.sees((8, 3, 6), "oak_log")
    walk = await steve.act(ActionType.WALK_TO, x=8, y=2, z=6)
    assert walk.data["beside"] == "oak_log", walk
    for _ in range(4):
        dug = await steve.act(ActionType.BREAK_BLOCK, x=8, y=2, z=6)
        if dug.status is ActionStatus.SUCCEEDED:
            break
        assert dug.data["failure"] == "NOT_VISIBLE", dug
        leaf = [int(v) for v in re.findall(r"-?\d+", dug.message.split("oak_leaves at")[1])[:3]]
        await steve.act(ActionType.BREAK_BLOCK, x=leaf[0] - OX, y=leaf[1] - OY, z=leaf[2] - OZ)
    await operator.wait_block((8, 2, 6), "air")


async def test_logs_become_a_pickaxe_that_mines_stone(steve, operator):
    """Real recipes with real ingredients: the server's inventory and statistics agree."""
    objectives = {
        "mab_table": "minecraft.crafted:minecraft.crafting_table",
        "mab_pick": "minecraft.crafted:minecraft.wooden_pickaxe",
    }
    for name, criterion in objectives.items():
        await operator.run(f"scoreboard objectives remove {name}")
        await operator.run(f"scoreboard objectives add {name} {criterion}")
    try:
        await operator.run(f"give {NAME} oak_log 3")
        async with asyncio.timeout(5):
            while not (await steve.world.snapshot())["inventory"]:
                await asyncio.sleep(0.05)

        async def craft(item, amount=1):
            return await steve.act(ActionType.CRAFT_ITEM, item_type=item, amount=amount)

        nothing = await craft("wooden_pickaxe")
        assert nothing.data["failure"] == "NO_INGREDIENTS"
        assert "still need 3 planks (any one kind) and 2 stick" in nothing.message
        assert (await craft("bedrock")).data["failure"] == "NO_RECIPE"
        assert (await craft("oak_planks", 12)).data["count"] == 12
        assert (await craft("stick", 4)).data["count"] == 4
        assert (await craft("wooden_pickaxe")).data["failure"] == "NEEDS_TABLE"
        assert (await craft("crafting_table")).status is ActionStatus.SUCCEEDED
        inside = await steve.act(ActionType.PLACE_BLOCK, x=1, y=1, z=6, block_type="crafting_table")
        assert inside.data["failure"] == "OCCUPIED", inside
        placed = await steve.act(ActionType.PLACE_BLOCK, block_type="crafting_table")
        assert placed.status is ActionStatus.SUCCEEDED, placed
        pickaxe = await craft("wooden_pickaxe")
        assert pickaxe.status is ActionStatus.SUCCEEDED and pickaxe.data["table"], pickaxe

        inventory = await operator.run(f"data get entity {NAME} Inventory")
        counts = {
            item: int(count)
            for item, count in re.findall(r'id: "minecraft:(\w+)", count: (\d+)', inventory)
        }
        assert counts == {"oak_planks": 3, "stick": 2, "wooden_pickaxe": 1}, inventory
        for name in objectives:
            assert " has 1 " in await operator.run(f"scoreboard players get {NAME} {name}")

        held = await steve.act(ActionType.EQUIP_ITEM, item_type="wooden_pickaxe")
        assert held.status is ActionStatus.SUCCEEDED, held
        await operator.fill((1, 1, 8), (1, 1, 8), "stone")
        await steve.sees((1, 1, 8), "stone")
        assert (await steve.act(ActionType.BREAK_BLOCK, x=1, y=1, z=8)).data["block"] == "stone"
        found = await steve.act(ActionType.SCAN_ENTITIES)
        assert "cobblestone" in [i["item"] for i in found.data["items"]] or (
            "cobblestone" in await operator.run(f"data get entity {NAME} Inventory")
        ), found
    finally:
        for name in objectives:
            await operator.run(f"scoreboard objectives remove {name}")


async def test_edits_obey_reach_visibility_and_the_server(steve, operator):
    await operator.fill((4, 1, 6), (4, 2, 6), "stone")
    await operator.fill((5, 1, 6), (5, 1, 6), "dirt")
    await operator.fill((12, 1, 6), (12, 1, 6), "dirt")
    await steve.sees((12, 1, 6), "dirt")

    far = await steve.act(ActionType.BREAK_BLOCK, x=12, y=1, z=6)
    hidden = await steve.act(ActionType.BREAK_BLOCK, x=5, y=1, z=6)
    nothing = await steve.act(ActionType.BREAK_BLOCK, x=2, y=1, z=8)
    teleport = await steve.act(ActionType.TELEPORT, x=5, y=1, z=9)

    assert far.reason_code == "OUT_OF_REACH", far
    assert hidden.data["failure"] == "NOT_VISIBLE", hidden
    assert nothing.data["failure"] == "NO_BLOCK", nothing
    assert teleport.reason_code == "ACTION_NOT_SUPPORTED", teleport
    assert await operator.is_block((12, 1, 6), "dirt")
    assert await operator.is_block((5, 1, 6), "dirt")


async def test_stop_ends_a_walk_and_a_dig(steve, operator):
    walk = asyncio.create_task(steve.act(ActionType.WALK_TO, x=18.5, z=6.5))
    while (await operator.position())[0] < 3:
        await asyncio.sleep(0.05)
    started = asyncio.get_running_loop().time()
    assert (await steve.act(ActionType.STOP)).status is ActionStatus.SUCCEEDED
    result = await walk
    took = asyncio.get_running_loop().time() - started
    assert result.reason_code == "STOP_REQUESTED", result
    assert took < 1.5, took
    await asyncio.sleep(0.5)
    before = await operator.position()
    await asyncio.sleep(1.5)
    assert math.dist(before, await operator.position()) < 0.01
    assert before[0] < 17

    await operator.put(1.5, 6.5)
    await operator.fill((3, 1, 6), (3, 1, 6), "stone")
    await steve.sees((3, 1, 6), "stone")
    dig = asyncio.create_task(steve.act(ActionType.BREAK_BLOCK, x=3, y=1, z=6))
    await asyncio.sleep(1.5)  # stone by hand takes 7.5 s
    await steve.act(ActionType.STOP)
    assert (await dig).reason_code == "STOP_REQUESTED"
    await asyncio.sleep(7)
    assert await operator.is_block((3, 1, 6), "stone")


@pytest.mark.parametrize("fault", [signal.SIGKILL, signal.SIGSTOP], ids=["killed", "frozen"])
async def test_a_lost_client_leaves_an_unknown_outcome(steve, operator, fault):
    walk = asyncio.create_task(steve.act(ActionType.WALK_TO, "walk-1", x=18.5, z=6.5))
    while (await operator.position())[0] < 3:
        await asyncio.sleep(0.05)
    os.kill(steve.pid, fault)
    result = await asyncio.wait_for(walk, 10)
    assert result.status is ActionStatus.INTERRUPTED, result
    assert result.reason_code == "OUTCOME_UNKNOWN", result

    refused = await steve.act(ActionType.WALK_TO, x=1.5, z=6.5)
    assert refused.reason_code == "OUT_OF_REACH", refused  # position unknown
    await steve.reconnected()

    replay = await steve.act(ActionType.WALK_TO, "walk-1", x=18.5, z=6.5)
    assert replay.reason_code == "OUTCOME_UNKNOWN", replay
    await operator.put(1.5, 6.5)
    again = await steve.act(ActionType.WALK_TO, x=6.5, z=6.5)
    assert again.status is ActionStatus.SUCCEEDED, again


async def test_the_reflex_fights_back_and_damage_is_attributed(steve, operator, tmp_path):
    difficulty = (await operator.run("difficulty")).rsplit(" ", 1)[-1].lower()
    journal = EventJournal(str(tmp_path / "events.sqlite3"))
    safety = ControllerSafety(steve.service, steve.safety, event_sink=journal.append)
    await operator.run("difficulty easy")
    x, y, z = _at(3.5, 1, 6.5)
    try:
        await asyncio.sleep(3)  # spawn protection
        await operator.run(
            f'summon zombie {x} {y} {z} {{NoAI:1b,PersistenceRequired:1b,Tags:["mab_gate"],'
            "equipment:{head:{id:stone_button,count:1}}}"
        )
        safety.start()
        await asyncio.sleep(1)
        hit = await operator.run(
            f"damage {NAME} 4 minecraft:mob_attack by @e[tag=mab_gate,limit=1]"
        )
        assert hit.startswith("Applied"), hit
        async with asyncio.timeout(10):
            while "20.0f" in await operator.run("data get entity @e[tag=mab_gate,limit=1] Health"):
                await asyncio.sleep(0.2)
        await asyncio.sleep(2)
    finally:
        await safety.aclose()
        await operator.run("kill @e[tag=mab_gate]")
        await operator.run(f"difficulty {difficulty}")
    events = [record.event for record in journal.get_events("test", limit=100)]
    journal.close()
    reflex = next(e for e in events if e.type == "safety.intervened")
    damaged = next(e for e in events if e.type == "steve.damaged")
    assert reflex.payload["action"] == "attack" and reflex.payload["success"], reflex
    assert damaged.payload["source"] == {"kind": "entity", "entity_type": "minecraft:zombie"}


async def test_chat_cannot_run_commands(steve, operator):
    said = await steve.act(ActionType.CHAT, message="hello from the gate")
    assert said.status is ActionStatus.SUCCEEDED, said
    for message in ("/kill", " /kill", "hi\n/kill"):
        refused = await steve.act(ActionType.CHAT, message=message)
        assert refused.status is ActionStatus.FAILED, refused
    assert (await steve.world.get_player_info())["health"] == 20


async def test_the_mcp_server_serves_a_mineflayer_steve(operator, tmp_path):
    pytest.importorskip("mcp")
    from mcp import Client, StdioServerParameters

    auth = AuthzService(tmp_path / "authz.sqlite3")
    auth.register_steve("AIBot", ownership_mode="persistent", owner_id="owner")
    admin = auth.create_admin_credential("root")
    token = auth.create_credential(
        "AIBot", "owner", {"steve:control", "steve:observe:self"}, admin_token=admin.token
    ).token
    auth.close()
    config = tmp_path / "config.yaml"
    config.write_text(
        f"mineflayer:\n  host: {MC_HOST}\n  port: {GAME_PORT}\n  username: {NAME}\n"
        f"  sidecar_dir: {SIDECAR}\n"
        f"authz:\n  database_path: {tmp_path / 'authz.sqlite3'}\n  steve_id: AIBot\n"
    )
    args = ["-m", "minecraft_ai_bridge.transport.mcp_main", "--backend", "mineflayer"]
    args += ["--config", str(config)]
    for option in ("outcome-store", "event-journal", "task-store"):
        args += [f"--{option}", str(tmp_path / f"{option}.sqlite3")]
    parameters = StdioServerParameters(
        command=sys.executable, args=args, env={**os.environ, "MAB_CONTROLLER_TOKEN": token}
    )
    async with Client(parameters) as client:
        reply = await client.call_tool("minecraft_get_capabilities", {})
        assert reply.structured_content["backend"] == "mineflayer", reply
        state = await client.call_tool("minecraft_get_state", {})
        assert state.structured_content["position"], state
        assert state.structured_content["health"] == 20


async def test_eats_dies_and_carries_on(steve, operator):
    full = await steve.act(ActionType.EAT, food_item="bread")
    assert full.data["failure"] == "NO_ITEM", full
    await operator.run(f"give {NAME} bread 2")
    difficulty = (await operator.run("difficulty")).rsplit(" ", 1)[-1].lower()
    await operator.run("difficulty easy")  # hunger does not drain on peaceful
    try:
        await operator.run(f"effect give {NAME} hunger 10 255 true")
        async with asyncio.timeout(20):
            while (await steve.world.get_player_info())["food"] > 12:
                await asyncio.sleep(0.2)
        await operator.run(f"effect clear {NAME}")
        eaten = await steve.act(ActionType.EAT, food_item="bread")
        assert eaten.status is ActionStatus.SUCCEEDED, eaten
        assert "count: 1" in await operator.run(f"data get entity {NAME} Inventory")

        await operator.run(f"kill {NAME}")
        async with asyncio.timeout(10):
            while not (deaths := await steve.world.get_death_messages()):
                await asyncio.sleep(0.1)
        assert NAME in deaths[0], deaths
        async with asyncio.timeout(10):
            while (await steve.world.get_player_info())["health"] != 20:
                await asyncio.sleep(0.1)
        await operator.put(1.5, 6.5)
        walk = await steve.act(ActionType.WALK_TO, x=6.5, z=6.5)
        assert walk.status is ActionStatus.SUCCEEDED, walk
    finally:
        await operator.run(f"difficulty {difficulty}")
