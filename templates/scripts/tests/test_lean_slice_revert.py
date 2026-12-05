#!/usr/bin/env python3
"""lean.py slice_revert (technologist 05.12, lead: 23 refused writes in a row on intake-counterparty-picker-auth):
a field the card did not have is restored as "" (tags=None was a 422 «Production отклонил запись»), and after a refused
write the revert waits 30 min instead of erroring every tick.

Run: python3 -m pytest ~/.claude/scripts/tests/test_lean_slice_revert.py -q
"""
from __future__ import annotations

import importlib.util
import json
import sys
from datetime import timedelta
from pathlib import Path

_LEAN = Path(__file__).resolve().parent.parent / "lean.py"


def _mod():
    spec = importlib.util.spec_from_file_location("lean_slice_revert", _LEAN)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


MOD = _mod()


def _offline(tmp_path):
    root = tmp_path / "offline"
    (root / ".claude").mkdir(parents=True)
    path = root / ".claude" / "lean.toml"
    path.write_text(f"""
[project]
name = "Офлайн"
root = {json.dumps(str(root))}
[board]
adapter = "external"
url = "http://127.0.0.1:9"
[limits]
ready = 4
release_slots = 1
""", encoding="utf-8")
    cfg = MOD.load_config(path)
    cfg.enforce = True
    return cfg, MOD.State(tmp_path / "state")


def _setup(tmp_path):
    cfg, state = _offline(tmp_path)
    card = {"id": "c", "title": "Доступ", "version": 3, "status": "in_progress", "candidate": "m", "priority": "P1",
            "criterion": "новый, суженный критерий"}
    old = {"id": "c", "criterion": "прежний критерий", "tags": None}
    state.data["dispatched"]["c"] = {"slice": {"crit": MOD.strategy_crit(cfg, old),
                                               "fields": {"criterion": "прежний критерий", "tags": None}}}
    return cfg, state, card


def test_missing_field_is_restored_as_empty_string(tmp_path):
    cfg, state, card = _setup(tmp_path)
    acts = MOD.slice_reverts(cfg, state, {"tasks": [card]}, [card])
    assert len(acts) == 1 and acts[0]["fields"] == {"criterion": "прежний критерий", "tags": ""}, acts


def test_refused_write_waits_thirty_minutes(tmp_path):
    cfg, state, card = _setup(tmp_path)
    state.data["returns"]["slice-revert-write:c"] = MOD.iso()
    assert MOD.slice_reverts(cfg, state, {"tasks": [card]}, [card]) == []
    state.data["returns"]["slice-revert-write:c"] = MOD.iso(MOD.now() - timedelta(minutes=31))
    assert len(MOD.slice_reverts(cfg, state, {"tasks": [card]}, [card])) == 1


def test_remainder_card_still_closes_the_record(tmp_path):
    cfg, state, card = _setup(tmp_path)
    rest = {"id": "c-rest", "status": "open", "sliced_from": "c"}
    assert MOD.slice_reverts(cfg, state, {"tasks": [card, rest]}, [card]) == []
    assert "slice" not in state.data["dispatched"]["c"]
