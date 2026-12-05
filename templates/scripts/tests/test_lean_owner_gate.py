#!/usr/bin/env python3
"""lean.py (05.12): the owner's release lock (owner_release_gate / owner_release_ok) is never cleared by lean and keeps
the card out of release until the owner approved this exact candidate.

Run: python3 -m pytest ~/.claude/scripts/tests/test_lean_owner_gate.py -q
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

_LEAN = Path(__file__).resolve().parent.parent / "lean.py"
spec = importlib.util.spec_from_file_location("lean_owner_gate", _LEAN)
MOD = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = MOD
spec.loader.exec_module(MOD)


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
release_wait_minutes = 30
[release]
mode = "executor"
batch = 1
""", encoding="utf-8")
    cfg = MOD.load_config(path)
    cfg.enforce = True
    return cfg, MOD.State(tmp_path / "state")


def _data(**extra):
    card = {"id": "c", "version": 3, "status": "ready", "candidate": "m", "priority": "P0", **extra}
    audits = [{"id": f"probe-{k}-c-vm", "kind": "audit", "task_id": "c", "candidate": "m", "verdict": "PASS", "probe": k}
              for k in ("ui", "api")]
    return {"tasks": [card], "entries": audits}


def _released(tmp_path, **extra):
    cfg, state = _offline(tmp_path)
    res = MOD.assess(_data(**extra), cfg, state)
    return [x["task_id"] for x in res.actions if x["type"] == "release"], res.violations


def test_without_gate_card_ships(tmp_path):
    rel, _ = _released(tmp_path)
    assert rel == ["c"]


def test_gate_without_approval_locks(tmp_path):
    rel, viol = _released(tmp_path, owner_release_gate="нужно «да» владельца на итоговую версию")
    assert rel == [] and any("заперт до «да» владельца" in v for v in viol), viol


def test_approval_of_other_candidate_locks(tmp_path):
    rel, _ = _released(tmp_path, owner_release_gate="да владельца", owner_release_ok="old-candidate")
    assert rel == []


def test_approval_of_this_candidate_ships(tmp_path):
    rel, _ = _released(tmp_path, owner_release_gate="да владельца", owner_release_ok="m")
    assert rel == ["c"]


def test_lean_never_clears_the_gate():
    t = {"owner_release_gate": "да владельца", "owner_release_ok": "m", "release_not_before": "x", "released_at": "y"}
    cleared = MOD.stale_release_fields(t)
    assert "owner_release_gate" not in cleared and "owner_release_ok" not in cleared and "release_not_before" in cleared


def test_owner_gate_is_not_a_release_andon(tmp_path):
    """05.12 (lead): a card locked until the owner's «да» waits for the owner, not for a release slot."""
    from datetime import timedelta

    def andon(**extra):
        cfg, state = _offline(tmp_path / str(len(extra)))
        state.data.setdefault("awaiting_first", {})["c"] = MOD.iso(MOD.now() - timedelta(hours=2))
        res = MOD.assess(_data(**extra), cfg, state)
        return res.metrics["andon_release"], " ".join(res.violations)

    on, _ = andon()
    assert on is True  # control: an unlocked card waiting 2 h lights the andon
    on, viol = andon(owner_release_gate="новая функция — только после «да» владельца")
    assert on is False and "заперт до «да» владельца" in viol and "попытки выпуска исчерпаны" not in viol, viol
