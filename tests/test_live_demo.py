"""Offline checks for the live demo's grading: its verdicts must come from evidence."""

from __future__ import annotations

import importlib.util
from datetime import UTC, datetime
from pathlib import Path

import pytest

from minecraft_ai_bridge.runtime.contracts import Event, EventSeverity
from minecraft_ai_bridge.runtime.event_journal import EventJournal

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "live-demo.py"


@pytest.fixture(scope="module")
def demo():
    spec = importlib.util.spec_from_file_location("live_demo", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Blocks:
    def __init__(self, blocks):
        self.blocks = blocks

    async def get_block(self, x, y, z):
        return "minecraft:" + self.blocks.get((x, y, z), "air")


async def test_complete_hut_passes_and_each_defect_is_reported(demo):
    assert await demo.check_hut(Blocks(demo.HUT)) == []
    missing = {k: v for k, v in demo.HUT.items() if k != (-2, 101, 4)}
    assert len(await demo.check_hut(Blocks(missing))) == 1
    assert len(await demo.check_hut(Blocks({**demo.HUT, (0, 101, 4): "stone"}))) == 1


def test_hut_fits_one_task_and_reach(demo):
    assert len(demo.HUT) <= 100
    assert all(
        ((x - 0.5) ** 2 + (y - 101) ** 2 + (z - 6.5) ** 2) ** 0.5 <= 4.5 for x, y, z in demo.HUT
    )


def _event(kind, steve="Steve", **payload):
    return Event(
        event_id=f"evt-{kind}-{steve}",
        type=kind,
        source="test",
        severity=EventSeverity.INFO,
        occurred_at=datetime.now(UTC),
        steve_id=steve,
        payload=payload,
    )


async def test_defence_is_graded_from_real_journal_rows(demo, tmp_path):
    path = tmp_path / "events.sqlite3"
    journal = EventJournal(path)
    try:
        journal.append(_event("steve.respawned"))
        cursor = demo.last_cursor(path)
        journal.append(_event("steve.damaged", amount=3.0))
        journal.append(_event("steve.died", steve="Other"))
        events = demo.journal_events(path, cursor, "Steve")
        assert [e["type"] for e in events] == ["steve.damaged"]
        assert demo.grade_defence(events, False) == ["no successful attack reflex in the journal"]

        journal.append(_event("safety.intervened", action="attack", success=True))
        events = demo.journal_events(path, cursor, "Steve")
        assert demo.grade_defence(events, False) == []
        assert demo.grade_defence(events, True) == ["the zombie is still alive"]
        # A mob that vanishes without a fight is not a defence.
        assert len(demo.grade_defence([], False)) == 2
    finally:
        journal.close()


def test_pickaxe_is_graded_from_the_server_statistics(demo):
    good = dict.fromkeys(demo.STATISTICS, 1) | {
        "mab_mined_oak": 2,
        "mab_got_oak": 2,
        "mab_walked": 900,
        "mab_deaths": 0,
    }
    inventory = '[{id: "minecraft:wooden_pickaxe", count: 1}]'
    assert demo.grade_pickaxe(good, inventory) == []
    # A pickaxe that was handed over leaves no trace in the statistics.
    given = dict.fromkeys(demo.STATISTICS, 0)
    assert len(demo.grade_pickaxe(given, inventory)) == 6
    assert demo.grade_pickaxe(good | {"mab_deaths": 1}, "[]") == [
        "Steve died",
        "no wooden pickaxe in the inventory",
    ]
