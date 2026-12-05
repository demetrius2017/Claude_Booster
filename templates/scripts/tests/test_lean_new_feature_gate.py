#!/usr/bin/env python3
"""lean.py new-feature gate (technologist 05.12, lead: the planner proposed spec-delete-one-saved-frame, a new user-facing
action the owner had not asked for, and it went straight to the strategist and the executor).

Run: python3 -m pytest ~/.claude/scripts/tests/test_lean_new_feature_gate.py -q
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

_LEAN = Path(__file__).resolve().parent.parent / "lean.py"
spec = importlib.util.spec_from_file_location("lean_new_feature", _LEAN)
MOD = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = MOD
spec.loader.exec_module(MOD)


def _cfg(tmp_path):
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
""", encoding="utf-8")
    return MOD.load_config(path)


def test_planner_new_feature_is_held_until_owner_ok(tmp_path):
    cfg = _cfg(tmp_path)
    card = {"id": "x", "proposed_by": cfg.actor + "-planner", "new_feature": "yes"}
    assert MOD.new_feature_held(cfg, card)
    assert not MOD.new_feature_held(cfg, {**card, "new_feature_ok": "да"})


def test_ordinary_and_human_cards_pass(tmp_path):
    cfg = _cfg(tmp_path)
    assert not MOD.new_feature_held(cfg, {"id": "x", "proposed_by": cfg.actor + "-planner", "new_feature": "no"})
    assert not MOD.new_feature_held(cfg, {"id": "x", "proposed_by": cfg.actor + "-planner"})
    assert not MOD.new_feature_held(cfg, {"id": "x", "proposed_by": "владелец", "new_feature": "yes"})


def test_planner_brief_forbids_new_features():
    src = _LEAN.read_text(encoding="utf-8")
    assert "1c. Новая функция для пользователя" in src and '"new_feature":"no"' in src
    assert 'hkey = f"new-feature:{t[\'id\']}"' in src


def test_strategist_yes_wins_over_planner_no_and_card_is_held(tmp_path):
    cfg = _cfg(tmp_path)
    cfg.enforce = True
    state = MOD.State(tmp_path / "state")
    card = {"id": "c", "title": "Удалить рамку", "version": 3, "status": "open", "priority": "P2",
            "criterion": "Сметчик удаляет сохранённую рамку.", "proposed_by": cfg.actor + "-planner", "new_feature": "no"}
    run = tmp_path / "run"
    run.mkdir()
    (run / "last.md").write_text(json.dumps({"cards": [{"id": "c", "verdict": "accept", "why": "шаг видения",
                                                        "new_feature": "yes"}], "releases": []}), encoding="utf-8")
    writes = []

    class Board:
        def write(self, kind, key, fields, version=None, actor=None):
            writes.append(dict(fields))
            return {"record": {"version": (version or 0) + 1}}

    r = {"dir": str(run), "batch": {"c": MOD.strategy_crit(cfg, card)}, "releases": {}}
    MOD.strategist_effect(cfg, state, Board(), "strategist-x", r, {"tasks": [card]})
    assert writes and writes[0]["new_feature"] == "yes" and writes[0]["strategy_new_feature"] == "yes", writes
    assert MOD.new_feature_held(cfg, {**card, **writes[0]})
