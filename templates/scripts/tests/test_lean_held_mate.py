#!/usr/bin/env python3
"""lean.py: a ready card on a shared release version whose mate is still on it but held (or FAILed) is rebuilt alone
once, then goes to the owner as a question; the release andon names the mate instead of «попытки выпуска исчерпаны».

Run: python3 -m pytest ~/.claude/scripts/tests/test_lean_held_mate.py -q
"""
from __future__ import annotations

import dataclasses
import importlib.util
import json
import sys
from pathlib import Path

_LEAN = Path(__file__).resolve().parent.parent / "lean.py"


def _mod():
    spec = importlib.util.spec_from_file_location("lean_held_mate", _LEAN)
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
release_wait_minutes = 30
[release]
mode = "executor"
batch = 2
""", encoding="utf-8")
    return MOD.load_config(path), MOD.State(tmp_path / "state")


def _audits(tid, cand, verdict="PASS"):
    return [{"id": f"probe-{k}-{tid}-v{cand}", "kind": "audit", "task_id": tid, "candidate": cand, "verdict": verdict,
             "probe": k} for k in ("ui", "api")]


class _Writes:
    def __init__(self):
        self.writes = []

    def write(self, kind, key, fields, version=None, actor=None):
        self.writes.append((kind, key, fields, version))
        return {"record": {"version": (version or 0) + 1}}


def _pair(state, p_status="hold"):
    state.data["releases"] = {"c:m": {"recombined": 1}, "p:m": {"recombined": 1}}
    c = {"id": "c", "version": 3, "status": "ready", "candidate": "m", "release_candidate": "m", "priority": "P1"}
    p = {"id": "p", "version": 3, "status": p_status, "candidate": "m", "release_candidate": "m", "priority": "P2"}
    return c, p


def _run(tmp_path, p_status="hold", p_audits=None):
    cfg, state = _offline(tmp_path)
    cfg.enforce = True
    c, p = _pair(state, p_status)
    state.data["awaiting_release"] = {"c:m": {"task_id": "c", "candidate": "m", "since": "2026-01-01T00:00:00+00:00"}}
    data = {"tasks": [c, p], "entries": _audits("c", "m") + (p_audits or [])}
    return cfg, state, data


def test_held_mate_on_the_version_rebuilds_the_card_alone_then_asks_the_owner(tmp_path):
    cfg, state, data = _run(tmp_path, "hold", _audits("p", "m"))
    res = MOD.assess(data, cfg, state)
    assert not any(x["type"] == "release" for x in res.actions), res.actions
    rb = [x for x in res.actions if x["type"] == "rebuild_alone"]
    assert [(x["task_id"], x["candidate"], x["mates"], x["reason"]) for x in rb] == [("c", "m", ["p"], "mate_held")]
    andon = next(v for v in res.violations if v.startswith("АНДОН: проверено"))
    assert "сосед по общей версии не подтверждён (p)" in andon and "попытки выпуска исчерпаны" not in andon, andon

    board = _Writes()
    state.data["base"] = {"version": "b7"}
    done = MOD.apply(cfg, state, board, data, dataclasses.replace(res, actions=rb))
    assert any(d.startswith("сделано · rebuild_alone c") for d in done), done
    fields = next(w[2] for w in board.writes if w[1] == "c")
    assert fields["status"] == "open" and "b7" in fields["lean_note"] and "p" in fields["lean_note"], fields

    # Back in ready on m again without a rebuild: never shipped, one question to the owner.
    res = MOD.assess(data, cfg, state)
    assert not any(x["type"] in {"release", "rebuild_alone"} and x["task_id"] == "c" for x in res.actions), res.actions
    q = [x for x in res.actions if x["type"] == "release_exhausted" and x["task_id"] == "c"]
    assert len(q) == 1 and q[0]["key"] == "held-mate-rebuild-ignored:c:m", res.actions
    assert any("пересборка уже была — решает владелец" in v for v in res.violations), res.violations


def test_mate_failed_on_the_version_rebuilds_the_card_alone(tmp_path):
    cfg, state, data = _run(tmp_path, "ready", _audits("p", "m", "FAIL"))
    res = MOD.assess(data, cfg, state)
    rb = [(x["task_id"], x["mates"]) for x in res.actions if x["type"] == "rebuild_alone"]
    assert rb == [("c", ["p"])], res.actions


def test_mate_still_probing_on_the_version_keeps_waiting(tmp_path):
    cfg, state, data = _run(tmp_path, "ready", [])  # p not probed on m yet: wait, no rebuild
    res = MOD.assess(data, cfg, state)
    assert not any(x["type"] in {"rebuild_alone", "release"} and x["task_id"] == "c" for x in res.actions), res.actions
    assert {x["task_id"]: x.get("reprobe") for x in res.awaiting}["c"] == ["p"]
