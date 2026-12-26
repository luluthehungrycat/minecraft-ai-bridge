"""A stand-in for the Mineflayer sidecar: same protocol, no Node or server.

Usage: ``fake_sidecar.py LOG``. Every request is appended to LOG as JSON. The
position's x picks how an operation behaves; see ``operate``.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time

log = open(sys.argv[1], "a")  # noqa: SIM115 - open for the process's life
lock = threading.Lock()
stopped = threading.Event()
running: list[int] = []

INVENTORY = [{"id": "minecraft:oak_planks", "count": 3, "slot": 0, "damage": 0}]


def send(message: dict) -> None:
    with lock:
        print(json.dumps(message), flush=True)


def fail(request: int, code: str) -> None:
    send({"id": request, "error": {"code": code, "message": code.lower()}})


def operate(request: int, method: str, params: dict) -> None:
    x = params.get("x")
    if x == 13:  # the process dies mid-operation
        os._exit(1)
    if x == 14:  # alive, but the operation ignores its deadline and stop
        return
    if x == 15:  # runs until stopped
        stopped.wait(20)
        running.remove(request)
        return fail(request, "INTERRUPTED")
    if x == 16:  # finishes although a stop arrives
        stopped.wait(20)
    if x == 17:
        running.remove(request)
        return fail(request, "NOT_REACHABLE")
    results = {
        "goto": {
            "position": [x, 64, params.get("z")],
            "corrections": 0,
            "beside": None,
            "collected": [],
        },
        "dig": {
            "block": "oak_log",
            "tool": None,
            "drops": [{"item": "oak_log", "position": [3.5, 64.0, 0.25]}],
            "collected": [{"item": "oak_sapling", "count": 1}],
        },
        "place": {"block": params.get("item"), "position": [x or 0, 64, 0]},
        "attack": {"type": (params.get("types") or ["?"])[0], "hit": True},
        "consume": {"health": 20, "food": 20},
        "equip": {"item": params.get("item")},
        "craft": {"item": params.get("item"), "count": params.get("amount"), "table": False},
    }
    running.remove(request)
    send({"id": request, "result": results[method]})


send({"event": "hello", "protocol": 1})
for line in sys.stdin:
    message = json.loads(line)
    request, method, params = message["id"], message["method"], message.get("params", {})
    if method != "ping":
        entry = {"pid": os.getpid(), "at": time.time(), "env": sorted(os.environ), **message}
        log.write(json.dumps(entry) + "\n")
        log.flush()
    if method in ("goto", "dig", "place", "attack", "consume", "equip", "craft"):
        if running:
            fail(request, "BUSY")
            continue
        stopped.clear()
        running.append(request)
        threading.Thread(target=operate, args=(request, method, params), daemon=True).start()
    elif method == "stop":
        matches = params["operation"] in running
        if matches:
            stopped.set()
        send({"id": request, "result": {"stopped": matches}})
    elif method == "observe":
        state = {
            "position": [0.5, 64.0, 0.5],
            "health": 17.5,
            "food": 18,
            "time": 6000,
            "raining": False,
            "thundering": False,
            "dimension": "overworld",
            "game_mode": "survival",
            "players": ["Steve"],
            "held_slot": 0,
            "inventory": INVENTORY,
            "attacker": {"type": "zombie", "uuid": "u", "age_ticks": 10},
        }
        send({"id": request, "result": state})
    elif method == "block_at":
        send({"id": request, "result": {"block": "stone", "biome": "plains"}})
    elif method == "entities":
        found = [{"type": "zombie", "distance": 2.0}, {"type": "cow", "distance": 3.0}]
        found.append(
            {"type": "item", "distance": 4, "item": "oak_log", "count": 2, "position": [4, 64, 0]}
        )
        send({"id": request, "result": {"entities": found}})
    elif method == "find_blocks":
        blocks = [{"type": "oak_log", "position": [3, 64, 0]}]
        known = params["block"] == "log"
        send({"id": request, "result": {"known": known, "blocks": blocks if known else []}})
    elif method == "chat" and params["message"] == "die":
        send({"event": "died", "message": "Steve was slain by Zombie"})
        send({"id": request, "result": {}})
    else:
        send({"id": request, "result": {"username": "Steve", "version": "26.1"}})
