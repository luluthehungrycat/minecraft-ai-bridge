"""Mineflayer backend against a fake sidecar: faults, stop, and the shared action gate."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

from minecraft_ai_bridge.config import AppConfig
from minecraft_ai_bridge.minecraft.actions import ActionType, handler_table
from minecraft_ai_bridge.minecraft.observer import Observer
from minecraft_ai_bridge.runtime import ActionStatus, AuthzService, ControllerService
from minecraft_ai_bridge.runtime.action_outcomes import SqliteActionOutcomeStore
from minecraft_ai_bridge.runtime.action_service import (
    WORLD_DELEGATION_SCOPES,
    ActionService,
    classify_action,
)
from minecraft_ai_bridge.runtime.contracts import CraftingMode, MovementMode, SupportLevel
from minecraft_ai_bridge.runtime.mineflayer_adapter import (
    MineflayerWorldAdapter,
    default_sidecar_command,
)
from minecraft_ai_bridge.runtime.world_adapter import McpqCommandAdapter, WorldAdapter
from tests.test_controller_service import _request

FAKE = Path(__file__).with_name("fake_sidecar.py")


class Sidecar:
    """The adapter under test and what its fake sidecar received."""

    def __init__(self, tmp_path: Path) -> None:
        self.log = tmp_path / "sidecar.jsonl"
        self.log.touch()
        self.world = MineflayerWorldAdapter(
            [sys.executable, str(FAKE), str(self.log)],
            host="localhost",
            port=25565,
            username="Steve",
            version="26.1",
            deadline_margin=0.2,
            stop_grace=0.3,
        )

    def received(self, *methods: str) -> list[dict]:
        entries = [json.loads(line) for line in self.log.read_text().splitlines()]
        return [entry for entry in entries if entry["method"] in methods]

    async def until_received(self, method: str) -> None:
        async with asyncio.timeout(5):
            while not self.received(method):
                await asyncio.sleep(0.01)

    async def until_connected(self, connected: bool) -> None:
        async with asyncio.timeout(10):
            while self.world.connected is not connected:
                await asyncio.sleep(0.01)


@pytest.fixture
async def sidecar(tmp_path):
    side = Sidecar(tmp_path)
    await side.world.connect()
    yield side
    await side.world.disconnect()


# ── Profile and reads ───────────────────────────────────────────────


async def test_profile_is_physical_and_offers_no_command_path(tmp_path):
    world = Sidecar(tmp_path).world
    profile = world.capabilities

    assert isinstance(world, WorldAdapter)
    assert not isinstance(world, McpqCommandAdapter)
    assert profile.movement is MovementMode.PHYSICAL
    assert profile.crafting is CraftingMode.VANILLA
    assert not profile.world_edit
    assert set(profile.actions) == {*handler_table("mineflayer"), ActionType.STOP}
    assert profile.actions[ActionType.BREAK_BLOCK] is SupportLevel.PHYSICAL
    for absent in (ActionType.TELEPORT, ActionType.MOVE_TO, ActionType.DROP_ITEM):
        assert absent not in profile.actions


async def test_observer_reads_the_client_state(sidecar):
    state = await Observer(sidecar.world).observe()

    assert state.position == (0.5, 64.0, 0.5)
    assert (state.health, state.hunger, state.time_raw) == (17.5, 18, "6000")
    assert [(i.item_id, i.count, i.slot) for i in state.inventory] == [
        ("minecraft:oak_planks", 3, 0)
    ]
    assert state.players == ["Steve"]
    assert state.biome == "plains"


async def test_attacker_deaths_and_entities(sidecar):
    attacker = await sidecar.world.get_last_attacker()
    assert attacker is not None and attacker.entity_type == "minecraft:zombie"
    assert await sidecar.world.get_last_attacker(max_age_ticks=5) is None

    await sidecar.world.post_to_chat("die")
    assert await sidecar.world.get_death_messages() == ["Steve was slain by Zombie"]
    assert await sidecar.world.get_death_messages() == []

    scan = await ActionService(sidecar.world).execute(ActionType.SCAN_ENTITIES)
    assert scan.data["mobs_nearby"] == ["zombie"]


async def test_the_sidecar_never_sees_the_bridges_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTHZ_WORLD_ADMIN_TOKEN", "secret")
    side = Sidecar(tmp_path)
    await side.world.connect()
    await side.world.disconnect()
    assert "AUTHZ_WORLD_ADMIN_TOKEN" not in side.received("connect")[0]["env"]


# ── Operations through ActionService ────────────────────────────────


async def test_walk_dig_place_attack_and_eat(sidecar):
    service = ActionService(sidecar.world)

    walk = await service.execute(ActionType.WALK_TO, {"x": 5, "z": 1})
    dig = await service.execute(ActionType.BREAK_BLOCK, {"x": 1.9, "y": 64, "z": -1.9})
    place = await service.execute(
        ActionType.PLACE_BLOCK, {"x": 1, "y": 64, "z": 1, "block_type": "minecraft:oak_planks"}
    )
    hit = await service.execute(ActionType.ATTACK, {"entity_type": "zombie"})
    eat = await service.execute(ActionType.EAT, {"food_item": "bread"})
    heal = await service.execute(ActionType.HEAL, {"heal_item": "golden_apple"})

    assert all(r.success for r in (walk, dig, place, hit, eat, heal))
    assert walk.data["corrections"] == 0
    # The block the reach guard measures: int(), not floor.
    dug = sidecar.received("dig")[0]["params"]
    assert (dug["x"], dug["y"], dug["z"]) == (1, 64, -1)
    assert sidecar.received("place")[0]["params"]["item"] == "oak_planks"
    assert hit.data["target_hit"] is True


@pytest.mark.parametrize(
    ("action", "params"),
    [
        (ActionType.WALK_TO, {"x": 1}),
        (ActionType.WALK_TO, {"x": float("nan"), "z": 1}),
        (ActionType.BREAK_BLOCK, {}),
        (ActionType.PLACE_BLOCK, {"x": 1, "y": 1, "z": 1, "block_type": "stone[a=b]"}),
        (ActionType.ATTACK, {"entity_type": "villager"}),
        (ActionType.EAT, {"food_item": "stone"}),
        (ActionType.HEAL, {}),
    ],
)
async def test_bad_parameters_never_reach_the_client(sidecar, action, params):
    result = await ActionService(sidecar.world).execute(action, params)
    assert not result.success
    assert not sidecar.received("goto", "dig", "place", "attack", "consume")


async def test_a_refusal_by_the_game_is_a_plain_failure(sidecar):
    result = await ActionService(sidecar.world).execute(ActionType.WALK_TO, {"x": 17, "z": 0})
    assert not result.success
    assert result.data["failure"] == "NOT_REACHABLE"
    assert result.data["position"] == [0.5, 64.0, 0.5]


# ── Stop ────────────────────────────────────────────────────────────


async def test_stop_ends_a_running_walk_without_waiting_for_it(sidecar):
    service = ActionService(sidecar.world)
    walk = asyncio.create_task(service.execute(ActionType.WALK_TO, {"x": 15, "z": 0}))
    await sidecar.until_received("goto")

    stop = await service.execute(ActionType.STOP)
    result = await asyncio.wait_for(walk, 2)

    assert stop.data["running"] == 1
    assert result.data["interrupted"] is True
    assert result.data["interrupt_reason"] == "stop"
    # It named that walk, and the next action runs normally.
    assert sidecar.received("stop")[0]["params"]["operation"] == (sidecar.received("goto")[0]["id"])
    assert (await service.execute(ActionType.WALK_TO, {"x": 5, "z": 0})).success
    assert len(sidecar.received("stop")) == 1


async def test_a_stop_that_comes_too_late_reports_the_finished_action(sidecar):
    service = ActionService(sidecar.world)
    dig = asyncio.create_task(service.execute(ActionType.BREAK_BLOCK, {"x": 16, "y": 1, "z": 1}))
    await sidecar.until_received("dig")
    await service.execute(ActionType.STOP)
    assert (await asyncio.wait_for(dig, 2)).success


async def test_a_waiting_reflex_ends_a_running_walk(sidecar):
    authority = object()
    service = ActionService(sidecar.world, safety_authority=authority)
    service.enable_safety_preemption()
    walk = asyncio.create_task(
        service.execute(ActionType.WALK_TO, {"x": 15, "z": 0}, preemptible=True)
    )
    await sidecar.until_received("goto")

    hit = await service.execute(
        ActionType.ATTACK,
        {"entity_type": "zombie", "damage_amount": 8},
        safety_authority=authority,
        preemptive=True,
    )

    assert hit.success
    result = await walk
    assert result.data["interrupted"] is True
    assert "interrupt_reason" not in result.data


async def test_cancelling_the_caller_stops_the_client(sidecar):
    service = ActionService(sidecar.world)
    walk = asyncio.create_task(service.execute(ActionType.WALK_TO, {"x": 15, "z": 0}))
    await sidecar.until_received("goto")
    walk.cancel()
    with pytest.raises(asyncio.CancelledError):
        await walk
    await sidecar.until_received("stop")


# ── Faults ──────────────────────────────────────────────────────────


async def _run_twice(sidecar, tmp_path, params):
    """Run a dig that ends without an answer, then replay its request ID."""
    store = SqliteActionOutcomeStore(tmp_path / "outcomes.sqlite3")
    service = ActionService(sidecar.world, outcome_store=store)
    try:
        first = await service.execute(ActionType.BREAK_BLOCK, params, request_id="r1")
        refused = await service.execute(ActionType.BREAK_BLOCK, {**params, "x": 1})
        assert not refused.success and refused.data["failure"] == "NOT_CONNECTED"
        await sidecar.until_connected(True)
        replay = await service.execute(ActionType.BREAK_BLOCK, params, request_id="r1")
        after = await service.execute(ActionType.BREAK_BLOCK, {**params, "x": 1})
    finally:
        await service.flush()
        store.close()
    assert first.data["reason_code"] == replay.data["reason_code"] == "OUTCOME_UNKNOWN"
    # Reconnected as a new process, and only the new request was dispatched.
    assert after.success
    digs = sidecar.received("dig")
    assert [entry["params"]["x"] for entry in digs] == [params["x"], 1]
    assert digs[0]["pid"] != digs[1]["pid"]


async def test_a_dead_sidecar_leaves_an_unknown_outcome_and_reconnects(sidecar, tmp_path):
    await _run_twice(sidecar, tmp_path, {"x": 13, "y": 64, "z": 0})


async def test_a_stalled_operation_is_stopped_then_killed(sidecar, tmp_path, monkeypatch):
    from minecraft_ai_bridge.minecraft import mineflayer_actions

    monkeypatch.setattr(mineflayer_actions, "_DIG_DEADLINE", 0.2)
    await _run_twice(sidecar, tmp_path, {"x": 14, "y": 64, "z": 0})
    assert len(sidecar.received("stop")) == 1


async def test_disconnected_reads_return_nothing(tmp_path):
    world = Sidecar(tmp_path).world
    assert not world.connected
    assert await world.get_player_pos() is None
    assert await world.get_player_info() == {"online": False}
    assert await world.get_block(0, 0, 0) == "unknown"
    state = await Observer(world).observe()
    assert state.position is None and state.health is None and state.hunger is None
    await world.disconnect()


async def test_a_failed_first_join_is_retried(tmp_path):
    # Dies on the first start, as when the server throttles a quick rejoin.
    marker = tmp_path / "second"
    script = (
        "import os, runpy, sys\n"
        f"if not os.path.exists({str(marker)!r}):\n"
        f"    open({str(marker)!r}, 'w').close()\n"
        "    sys.exit(1)\n"
        f"sys.argv = ['x', {str(tmp_path / 'log')!r}]\n"
        f"runpy.run_path({str(FAKE)!r})\n"
    )
    world = MineflayerWorldAdapter(
        [sys.executable, "-c", script], host="h", port=1, username="Steve", version="26.1"
    )
    await world.connect(retries=2)
    assert world.connected
    await world.disconnect()


async def test_connect_reports_a_sidecar_that_does_not_start(tmp_path):
    world = MineflayerWorldAdapter(
        [sys.executable, "-c", "raise SystemExit(3)"],
        host="localhost",
        port=1,
        username="Steve",
        version="26.1",
    )
    with pytest.raises(ConnectionError):
        await world.connect(retries=1)
    assert not world.connected


# ── Same authorization as MCPQ ──────────────────────────────────────


async def test_controller_policy_and_reach_apply_unchanged(sidecar, tmp_path):
    auth = AuthzService(tmp_path / "authz.sqlite3")
    auth.register_steve("Steve", ownership_mode="persistent", owner_id="owner")
    admin = auth.create_admin_credential("root")
    token = auth.create_credential(
        "Steve", "owner", {"steve:control", "steve:world:move"}, admin_token=admin.token
    ).token
    world_admin = auth.grant_admin_credential(admin.token, "op", {"admin:world"}).token
    try:
        service = ControllerService(sidecar.world, auth, "Steve", world_admin_token=world_admin)
        session = await service.open_session(token)

        async def submit(action, params, request_id):
            return await service.submit_action(token, _request(session, action, params, request_id))

        walk = await submit(ActionType.WALK_TO, {"x": 5, "z": 0}, "a")
        far = await submit(ActionType.WALK_TO, {"x": 500, "z": 0}, "b")
        dig = await submit(ActionType.BREAK_BLOCK, {"x": 1, "y": 64, "z": 0}, "c")
        teleport = await submit(ActionType.TELEPORT, {"x": 1, "y": 64, "z": 0}, "d")

        assert walk.status is ActionStatus.SUCCEEDED
        assert far.reason_code == "OUT_OF_REACH"
        assert dig.reason_code == "POLICY_REJECTED"  # no steve:world:edit
        assert teleport.reason_code == "ACTION_NOT_SUPPORTED"
        assert len(sidecar.received("goto")) == 1
        assert not sidecar.received("dig")
    finally:
        auth.close()


def test_every_physical_action_needs_world_delegation(tmp_path):
    actions = Sidecar(tmp_path).world.capabilities.actions
    for action, level in actions.items():
        if level is SupportLevel.PHYSICAL:
            assert action in WORLD_DELEGATION_SCOPES, classify_action(action)


# ── Configuration ───────────────────────────────────────────────────


def test_config_section_and_environment(tmp_path, monkeypatch):
    path = tmp_path / "config.yaml"
    path.write_text("mineflayer:\n  username: Digger\n  port: 25570\n")
    monkeypatch.setenv("MINEFLAYER_HOST", "mc.local")
    game = AppConfig.from_yaml(path).mineflayer
    assert (game.host, game.port, game.username, game.version) == (
        "mc.local",
        25570,
        "Digger",
        "26.1",
    )


def test_a_missing_sidecar_is_a_clear_error(tmp_path):
    with pytest.raises(ValueError, match="no Mineflayer sidecar"):
        default_sidecar_command(tmp_path)
    (tmp_path / "index.js").touch()
    with pytest.raises(ValueError, match="npm ci"):
        default_sidecar_command(tmp_path)


def test_usernames_are_validated():
    with pytest.raises(ValueError, match="username"):
        MineflayerWorldAdapter(["x"], host="h", port=1, username="a b", version="26.1")


# ── Survival loop: find, equip, craft ───────────────────────────────


async def test_scan_finds_blocks_by_family_and_dropped_items(sidecar):
    service = ActionService(sidecar.world)
    found = await service.execute(ActionType.SCAN, {"block_type": "minecraft:log", "radius": 999})
    assert found.data["blocks"] == [{"type": "oak_log", "position": [3, 64, 0]}]
    assert sidecar.received("find_blocks")[-1]["params"]["radius"] == 48

    unknown = await service.execute(ActionType.SCAN, {"block_type": "unobtainium"})
    assert unknown.data["failure"] == "UNKNOWN_BLOCK"
    assert "nearby" in (await service.execute(ActionType.SCAN, {})).data

    drops = (await service.execute(ActionType.SCAN_ENTITIES, {})).data["items"]
    assert drops == [{"item": "oak_log", "count": 2, "position": [4, 64, 0]}]


async def test_breaking_a_block_says_what_is_left_to_pick_up(sidecar):
    broken = await ActionService(sidecar.world).execute(
        ActionType.BREAK_BLOCK, {"x": 3, "y": 64, "z": 0}
    )
    assert broken.data["drops"] == [{"item": "oak_log", "position": [3.5, 64.0, 0.25]}]
    assert "Picked up 1 oak_sapling" in broken.message
    assert "Not picked up yet: oak_log at (3.5, 64.0, 0.2)" in broken.message


async def test_craft_and_equip_validate_before_reaching_the_game(sidecar):
    service = ActionService(sidecar.world)
    for action, params in (
        (ActionType.CRAFT_ITEM, {}),
        (ActionType.CRAFT_ITEM, {"item_type": "stick", "amount": 0}),
        (ActionType.CRAFT_ITEM, {"item_type": "stick 64"}),
        (ActionType.EQUIP_ITEM, {"slot": 0}),
    ):
        assert not (await service.execute(action, params)).success, params
    assert not sidecar.received("craft", "equip")

    crafted = await service.execute(ActionType.CRAFT_ITEM, {"item_type": "stick", "amount": 4})
    assert crafted.success and (crafted.data["item"], crafted.data["count"]) == ("stick", 4)
    held = await service.execute(ActionType.EQUIP_ITEM, {"item_type": "minecraft:oak_planks"})
    assert held.success and held.data["item"] == "oak_planks"
