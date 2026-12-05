#!/usr/bin/env python3
"""lean.py (05.12): P0 cards ship first; aging orders the rest (older waiting card before newer, any priority).

Run: python3 -m pytest ~/.claude/scripts/tests/test_lean_release_order.py -q
"""
from __future__ import annotations

import importlib.util
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

_LEAN = Path(__file__).resolve().parent.parent / "lean.py"
spec = importlib.util.spec_from_file_location("lean_release_order", _LEAN)
MOD = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = MOD
spec.loader.exec_module(MOD)

NOW = datetime(2026, 12, 5, 3, 40, tzinfo=timezone.utc)
LIMIT = timedelta(minutes=30)


def _x(tid, prio, minutes_ago):
    return ({"id": tid, "priority": prio}, "cand", None, {"since": (NOW - timedelta(minutes=minutes_ago)).isoformat()})


def _order(*xs):
    return [x[0]["id"] for x in sorted(xs, key=lambda x: MOD.release_sort_key(x, NOW, LIMIT))]


def test_p0_goes_before_older_aged_p2():
    assert _order(_x("p2-old", "P2", 400), _x("p0", "P0", 140), _x("p2-mid", "P2", 200)) == ["p0", "p2-old", "p2-mid"]


def test_aging_still_orders_non_p0_by_wait():
    assert _order(_x("p1-new", "P1", 5), _x("p2-aged", "P2", 90)) == ["p2-aged", "p1-new"]


def test_fresh_cards_by_priority_then_wait():
    assert _order(_x("p2", "P2", 10), _x("p1", "P1", 5)) == ["p1", "p2"]


def test_two_p0_oldest_first():
    assert _order(_x("p0-new", "P0", 5), _x("p0-old", "P0", 60)) == ["p0-old", "p0-new"]
