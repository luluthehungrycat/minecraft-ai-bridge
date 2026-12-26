"""Action handlers for the Mineflayer backend: what a survival player can do.

Selected by ``handler_table("mineflayer")``. Nothing here teleports, gives
items or runs a command. Observation handlers return the same ``data`` keys as
MCPQ's, so ``Observer`` and the safety reflexes work on both backends.

An action missing from ``HANDLERS`` is unsupported on this backend and refused
before dispatch (``ACTION_NOT_SUPPORTED``).
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, cast

from .actions import (
    _SCAN_ENTITY_TYPES,
    ActionResult,
    ActionType,
    BackendHandler,
    _chat,
    _done,
    _finite_coordinate,
    _get_threat_level,
    _interrupted_result,
    _is_blacklisted,
    _is_food,
    _list_players,
    _safety_interrupted,
    _sanitize_amount,
    _sanitize_resource_id,
    _scan,
    _should_attack,
    _wait,
)

if TYPE_CHECKING:
    from ..runtime.mineflayer_adapter import MineflayerWorldAdapter

__all__ = ["HANDLERS"]

_HEALING_ITEMS = frozenset({"golden_apple", "enchanted_golden_apple"})
_DISCONNECTED = "The game client is not connected"
# Long enough for any block worth breaking by hand; obsidian is not.
_DIG_DEADLINE = 60.0


def _fail(action: ActionType, message: str, **data: Any) -> ActionResult:
    return ActionResult(success=False, action=action, message=message, data=data)


async def _operate(
    mc: MineflayerWorldAdapter,
    action: ActionType,
    method: str,
    params: Mapping[str, Any],
    deadline: float,
) -> tuple[dict[str, Any] | None, ActionResult | None]:
    """Run a sidecar operation; return its reply, or the failed result."""
    from ..runtime.mineflayer_adapter import SidecarError

    try:
        reply = await mc.operate(method, params, deadline=deadline, interrupted=_safety_interrupted)
    except SidecarError as exc:
        if exc.code == "INTERRUPTED":
            result = _interrupted_result(action, 0)
            result.message = result.message.replace("Stopped after 0 steps", "Stopped early")
            del result.data["steps_taken"]
            return None, result
        return None, _fail(action, f"{action.value} failed: {exc}", failure=exc.code)
    except ConnectionError as exc:
        return None, _fail(action, f"{action.value} failed: {exc}", failure="NOT_CONNECTED")
    return reply, None


def _edit_target(params: Mapping[str, Any]) -> dict[str, int]:
    # int() like the reach guard, which measures exactly this block.
    return {axis: int(_finite_coordinate(params.get(axis), axis)) for axis in ("x", "y", "z")}


# ── Physical actions ────────────────────────────────────────────────────


def _picked_up(collected: list[dict[str, Any]]) -> str:
    if not collected:
        return ""
    return ". Picked up " + ", ".join(f"{stack['count']} {stack['item']}" for stack in collected)


async def _walk_to(mc: MineflayerWorldAdapter, params: dict[str, Any]) -> ActionResult:
    """Walk to the block at x, z (and y if given), around obstacles and over steps.

    With y given and a solid block there, walk up to that block instead, to where
    it can be seen and reached.

    Never digs, places or opens anything on the way, and never teleports.
    """
    action = ActionType.WALK_TO
    try:
        x = _finite_coordinate(params.get("x"), "x")
        z = _finite_coordinate(params.get("z"), "z")
        y = None if params.get("y") is None else _finite_coordinate(params["y"], "y")
    except ValueError as exc:
        return _fail(action, str(exc))
    start = await mc.get_player_pos()
    if start is None:
        return _fail(action, _DISCONNECTED, failure="NOT_CONNECTED")
    distance = math.dist((start[0], start[2]), (x, z))
    reply, failed = await _operate(
        mc, action, "goto", {"x": x, "y": y, "z": z}, min(60.0, 10.0 + distance)
    )
    end = tuple(reply["position"]) if reply else await mc.get_player_pos()
    data = {
        "x": x,
        "z": z,
        "distance": distance,
        "remaining": math.dist((end[0], end[2]), (x, z)) if end else None,
        "position": list(end) if end else None,
    }
    if failed is not None:
        # A failed walk usually moved the bot; say where it is now.
        failed.data.update(data)
        return failed
    assert reply is not None
    # Times the server moved the bot back; a clean walk has none.
    data["corrections"] = reply["corrections"]
    data["beside"] = reply["beside"]
    if reply["beside"]:
        stand = ", ".join(f"{value:.1f}" for value in reply["position"])
        message = f"Standing at ({stand}), within reach of the {reply['beside']}"
    else:
        message = f"Walked to ({x:g}, {z:g})"
    data["collected"] = reply["collected"]
    return ActionResult(True, action, message + _picked_up(reply["collected"]), data)


async def _break_block(mc: MineflayerWorldAdapter, params: dict[str, Any]) -> ActionResult:
    """Dig out the block at x, y, z with the best tool carried; it drops as usual."""
    action = ActionType.BREAK_BLOCK
    try:
        target = _edit_target(params)
    except ValueError as exc:
        return _fail(action, f"break_block needs x, y and z: {exc}")
    reply, failed = await _operate(mc, action, "dig", target, _DIG_DEADLINE)
    if failed is not None:
        return failed
    assert reply is not None
    where = f"({target['x']}, {target['y']}, {target['z']})"
    drops = reply["drops"]
    collected = reply["collected"]
    message = f"Broke {reply['block']} at {where}{_picked_up(collected)}"
    if drops:
        lying = "; ".join(
            f"{drop['item']} at ({', '.join(f'{v:.1f}' for v in drop['position'])})"
            for drop in drops
        )
        message += f". Not picked up yet: {lying}. Walk onto a drop to collect it"
    return ActionResult(
        True,
        action,
        message,
        {**target, "block": reply["block"], "drops": drops, "collected": collected},
    )


async def _place_block(mc: MineflayerWorldAdapter, params: dict[str, Any]) -> ActionResult:
    """Place one ``block_type`` from the inventory at x, y, z, against a neighbour.

    Without coordinates it goes on the nearest free spot on the ground.
    """
    action = ActionType.PLACE_BLOCK
    try:
        target: dict[str, Any] = (
            dict.fromkeys("xyz")
            if all(params.get(axis) is None for axis in "xyz")
            else _edit_target(params)
        )
        block_type = _sanitize_resource_id(params.get("block_type", "stone"), "block_type")
    except ValueError as exc:
        return _fail(action, f"place_block needs x, y, z and block_type: {exc}")
    reply, failed = await _operate(mc, action, "place", {**target, "item": block_type}, 15.0)
    if failed is not None:
        return failed
    assert reply is not None
    target = dict(zip("xyz", reply["position"], strict=True))
    where = f"({target['x']}, {target['y']}, {target['z']})"
    return ActionResult(
        True, action, f"Placed {reply['block']} at {where}", {**target, "block": reply["block"]}
    )


async def _attack(mc: MineflayerWorldAdapter, params: dict[str, Any]) -> ActionResult:
    """Hit the nearest hostile mob in reach once with the held item.

    ``entity_type`` narrows the target. ``damage_amount`` is ignored: the game
    decides the damage.
    """
    action = ActionType.ATTACK
    raw = params.get("entity_type") or ""
    wanted = raw.strip().lower().removeprefix("minecraft:") if isinstance(raw, str) else "?"
    allowed = [mob for mob in _SCAN_ENTITY_TYPES if _should_attack(mob)]
    if wanted and wanted not in allowed:
        return _fail(action, "Attack failed: target must be an attackable mob type")
    reply, failed = await _operate(
        mc, action, "attack", {"types": [wanted] if wanted else allowed}, 5.0
    )
    if failed is not None:
        failed.data["target_hit"] = False
        return failed
    assert reply is not None
    return ActionResult(
        success=reply["hit"],
        action=action,
        message=f"{'Hit' if reply['hit'] else 'Swung at but did not hurt'} {reply['type']}",
        data={"target_type": "mob", "target_name": reply["type"], "target_hit": reply["hit"]},
    )


async def _consume(mc: MineflayerWorldAdapter, action: ActionType, item: str) -> ActionResult:
    reply, failed = await _operate(mc, action, "consume", {"item": item}, 5.0)
    if failed is not None:
        return failed
    assert reply is not None
    return ActionResult(
        True,
        action,
        f"Ate {item}",
        {"item": item, "health": reply["health"], "food": reply["food"]},
    )


async def _eat(mc: MineflayerWorldAdapter, params: dict[str, Any]) -> ActionResult:
    item = str(params.get("food_item", "")).strip().lower().removeprefix("minecraft:")
    if not _is_food(item):
        return _fail(ActionType.EAT, f"eat needs a food_item that is food, got {item!r}")
    return await _consume(mc, ActionType.EAT, item)


async def _heal(mc: MineflayerWorldAdapter, params: dict[str, Any]) -> ActionResult:
    """Eat a golden apple. There is no other way to heal at will as a player."""
    item = str(params.get("heal_item", "")).strip().lower().removeprefix("minecraft:")
    if item not in _HEALING_ITEMS:
        return _fail(ActionType.HEAL, "heal needs heal_item golden_apple or enchanted_golden_apple")
    return await _consume(mc, ActionType.HEAL, item)


async def _equip_item(mc: MineflayerWorldAdapter, params: dict[str, Any]) -> ActionResult:
    """Hold ``item_type`` from the inventory. MCPQ's hotbar ``slot`` is not used here."""
    action = ActionType.EQUIP_ITEM
    if params.get("item_type") is None:
        return _fail(action, "equip_item needs item_type on this backend, not a slot")
    try:
        item = _sanitize_resource_id(params["item_type"], "item_type")
    except ValueError as exc:
        return _fail(action, str(exc))
    reply, failed = await _operate(mc, action, "equip", {"item": item}, 5.0)
    if failed is not None:
        return failed
    assert reply is not None
    held = reply["item"]
    return ActionResult(held == item, action, f"Holding {held}", {"item": held})


async def _craft_item(mc: MineflayerWorldAdapter, params: dict[str, Any]) -> ActionResult:
    """Craft at least ``amount`` of ``item_type`` from carried ingredients.

    Recipes larger than 2x2 need a crafting table in reach. What was made before
    a failure stays in the inventory.
    """
    action = ActionType.CRAFT_ITEM
    if params.get("item_type") is None:
        return _fail(action, "craft_item needs item_type")
    try:
        item = _sanitize_resource_id(params["item_type"], "item_type")
        amount = _sanitize_amount(params.get("amount", 1))
    except ValueError as exc:
        return _fail(action, str(exc))
    reply, failed = await _operate(mc, action, "craft", {"item": item, "amount": amount}, 60.0)
    if failed is not None:
        return failed
    assert reply is not None
    return ActionResult(True, action, f"Crafted {reply['count']} {item}", reply)


# ── Observations ────────────────────────────────────────────────────────


async def _check_position(mc: MineflayerWorldAdapter, params: dict[str, Any]) -> ActionResult:
    pos = await mc.get_player_pos()
    if pos is None:
        return _fail(ActionType.CHECK_POSITION, _DISCONNECTED)
    return ActionResult(
        True,
        ActionType.CHECK_POSITION,
        f"Position: ({pos[0]:.1f}, {pos[1]:.1f}, {pos[2]:.1f})",
        {"position_raw": f"[{pos[0]}d, {pos[1]}d, {pos[2]}d]"},
    )


async def _check_health(mc: MineflayerWorldAdapter, params: dict[str, Any]) -> ActionResult:
    state = await mc.snapshot()
    if state is None or state["health"] is None:
        return _fail(ActionType.CHECK_HEALTH, _DISCONNECTED)
    health = state["health"]
    return ActionResult(
        True, ActionType.CHECK_HEALTH, f"Health: {health:g}", {"health_raw": str(health)}
    )


async def _check_hunger(mc: MineflayerWorldAdapter, params: dict[str, Any]) -> ActionResult:
    state = await mc.snapshot()
    if state is None or state["food"] is None:
        return _fail(ActionType.CHECK_HUNGER, _DISCONNECTED)
    food = state["food"]
    return ActionResult(
        True, ActionType.CHECK_HUNGER, f"Hunger: {food}/20", {"hunger_raw": str(food)}
    )


async def _check_inventory(mc: MineflayerWorldAdapter, params: dict[str, Any]) -> ActionResult:
    state = await mc.snapshot()
    if state is None:
        return _fail(ActionType.CHECK_INVENTORY, _DISCONNECTED)
    return ActionResult(
        True,
        ActionType.CHECK_INVENTORY,
        "Retrieved inventory",
        # The observer's inventory parser reads this JSON as well as SNBT.
        {"raw_inventory": json.dumps(state["inventory"])},
    )


async def _check_time(mc: MineflayerWorldAdapter, params: dict[str, Any]) -> ActionResult:
    time = await mc.get_time()
    if not time:
        return _fail(ActionType.CHECK_TIME, _DISCONNECTED)
    return ActionResult(True, ActionType.CHECK_TIME, "Time checked", {"time_raw": time})


async def _check_weather(mc: MineflayerWorldAdapter, params: dict[str, Any]) -> ActionResult:
    state = await mc.snapshot()
    if state is None:
        return _fail(ActionType.CHECK_WEATHER, _DISCONNECTED)
    weather = "thunder" if state["thundering"] else "rain" if state["raining"] else "clear"
    return ActionResult(True, ActionType.CHECK_WEATHER, weather, {"weather_raw": weather})


async def _scan_blocks(mc: MineflayerWorldAdapter, params: dict[str, Any]) -> ActionResult:
    """The usual scan, or with ``block_type`` the nearest blocks of that type.

    A family name works too: ``log`` finds every kind of log.
    """
    action = ActionType.SCAN
    if params.get("block_type") is None:
        return await _scan(cast("Any", mc), params)
    try:
        block = _sanitize_resource_id(params["block_type"], "block_type")
        radius = max(1, min(int(params.get("radius", 32)), 48))
    except (TypeError, ValueError, OverflowError) as exc:
        return _fail(action, str(exc))
    found = await mc.find_blocks(block, radius, 24)
    if found is None:
        return _fail(action, _DISCONNECTED, failure="NOT_CONNECTED")
    if not found["known"]:
        return _fail(action, f"there is no block called {block}", failure="UNKNOWN_BLOCK")
    blocks = found["blocks"]
    return ActionResult(
        True,
        action,
        f"Found {len(blocks)} {block} within {radius} blocks, nearest first",
        {"radius": radius, "block_type": block, "blocks": blocks},
    )


async def _scan_entities(mc: MineflayerWorldAdapter, params: dict[str, Any]) -> ActionResult:
    """List hostile mob types and dropped items within ``radius`` (default and maximum 16)."""
    try:
        radius = max(1, min(int(params.get("radius", 16)), 16))
    except (TypeError, ValueError, OverflowError):
        radius = 16
    entities = await mc.nearby_entities(radius)
    if entities is None:
        return _fail(ActionType.SCAN_ENTITIES, _DISCONNECTED)
    seen = {entity["type"] for entity in entities}
    detected = [mob for mob in _SCAN_ENTITY_TYPES if mob in seen]
    return ActionResult(
        True,
        ActionType.SCAN_ENTITIES,
        f"Hostile mobs within {radius} blocks: {', '.join(detected) or 'none'}",
        {
            "radius": radius,
            "mobs": {mob: mob in seen for mob in _SCAN_ENTITY_TYPES},
            "mobs_nearby": detected,
            # Walk onto a dropped item to pick it up.
            "items": [
                {"item": e["item"], "count": e["count"], "position": e["position"]}
                for e in entities
                if e.get("item")
            ],
            "detailed": [
                {
                    "type": mob,
                    "threat": _get_threat_level(mob),
                    "should_attack": _should_attack(mob),
                }
                for mob in detected
            ],
            "too_dangerous": [
                mob for mob in detected if not _should_attack(mob) and not _is_blacklisted(mob)
            ],
        },
    )


HANDLERS: Mapping[ActionType, BackendHandler] = {
    ActionType.WALK_TO: _walk_to,
    ActionType.BREAK_BLOCK: _break_block,
    ActionType.PLACE_BLOCK: _place_block,
    ActionType.ATTACK: _attack,
    ActionType.EAT: _eat,
    ActionType.HEAL: _heal,
    ActionType.EQUIP_ITEM: _equip_item,
    ActionType.CRAFT_ITEM: _craft_item,
    ActionType.CHECK_POSITION: _check_position,
    ActionType.CHECK_HEALTH: _check_health,
    ActionType.CHECK_HUNGER: _check_hunger,
    ActionType.CHECK_INVENTORY: _check_inventory,
    ActionType.CHECK_TIME: _check_time,
    ActionType.CHECK_WEATHER: _check_weather,
    ActionType.SCAN_ENTITIES: _scan_entities,
    ActionType.SCAN: _scan_blocks,
    # These use only what every WorldAdapter provides.
    ActionType.LIST_PLAYERS: _list_players,
    ActionType.CHAT: _chat,
    ActionType.WAIT: _wait,
    ActionType.DONE: _done,
}
