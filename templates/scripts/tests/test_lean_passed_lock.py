#!/usr/bin/env python3
"""lean.py (owner 05.12): «нельзя карточки которые прошли проверку возвращать — нужно либо отстать либо создать новую».
After every required probe PASSed a card, its criterion does not change (the old one is written back, the new text
becomes a follow-up card, after = sliced_from = the card) and the strategist's release block does not send it back to
work (the version is admitted, the objection becomes a follow-up card). A base rebuild stays mechanical.

Run: python3 -m pytest ~/.claude/scripts/tests/test_lean_passed_lock.py -q
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

_LEAN = Path(__file__).resolve().parent.parent / "lean.py"


def _mod():
    spec = importlib.util.spec_from_file_location("lean_passed_lock", _LEAN)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


MOD = _mod()
OLD = "Номинал берётся из приоритетного источника. На ВРУ гр. 1с проверить подбор."
NEW = "НЕ ПРОВЕРЯТЬ здесь (карточка c-rest): 2P.\n" + OLD + " Ещё проверить 2P."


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


class _Board:
    def __init__(self):
        self.writes = []
        self.made = {}

    def task(self, key):
        return self.made.get(key)

    def read(self):
        return {"tasks": list(self.made.values())}

    def write(self, kind, key, fields, version=None, actor=None):
        self.writes.append((kind, key, dict(fields), version))
        if version == 0:
            self.made[key] = {"id": key, **fields}
        return {"record": {"version": (version or 0) + 1}}


def _card(crit=OLD, status="ready"):
    return {"id": "c", "title": "Номинал АВДТ", "version": 3, "status": status, "candidate": "m", "priority": "P2",
            "criterion": crit}


def _passed(cfg, state, card):
    """The card's record after all probes PASSed it, made by the same code assess() uses."""
    have = {k: {"id": f"probe-{k}-c-vm", "verdict": "PASS", "updated_at": "2026-12-05T00:30:00+01:00"}
            for k in MOD.required_for(cfg, card)}
    MOD.fast_reverify_note_pass(cfg, state, card, "m", have)
    assert MOD.passed_lock(state, "c"), state.data.get("pass_seen")


def test_criterion_change_after_pass_is_written_back_and_spun_off(tmp_path):
    cfg, state = _offline(tmp_path)
    card = _card()
    _passed(cfg, state, card)
    card["criterion"] = NEW  # executor narrowing + an added statement after the PASS
    board = _Board()
    done = MOD.passed_lock_pass(cfg, state, board, {"tasks": [card]})
    back = [w for w in board.writes if w[1] == "c"]
    assert len(back) == 1 and back[0][2]["criterion"] == OLD, board.writes
    assert card["criterion"] == OLD and MOD.strategy_crit(cfg, card) == state.data["pass_seen"]["c"]["crit"]
    fu = [w for w in board.writes if w[1] != "c"]
    assert len(fu) == 1, board.writes
    f = fu[0][2]
    assert f["after"] == "c" and f["sliced_from"] == "c" and f["status"] == "open"
    assert f["criterion"] == MOD.collapse(OLD + " Ещё проверить 2P."), f  # only the added line, not the exclusion
    assert done and "возвращён" in done[0]
    # a second tick changes nothing
    board2 = _Board()
    assert MOD.passed_lock_pass(cfg, state, board2, {"tasks": [card]}) == [] and board2.writes == []


def test_unchanged_criterion_and_unpassed_card_are_left_alone(tmp_path):
    cfg, state = _offline(tmp_path)
    board = _Board()
    card = _card(NEW)  # never passed: its criterion may change freely
    assert MOD.passed_lock_pass(cfg, state, board, {"tasks": [card]}) == [] and board.writes == []
    _passed(cfg, state, card)
    assert MOD.passed_lock_pass(cfg, state, board, {"tasks": [card]}) == [] and board.writes == []


def test_old_record_without_values_is_never_guessed(tmp_path):
    cfg, state = _offline(tmp_path)
    card = _card()
    _passed(cfg, state, card)
    state.data["pass_seen"]["c"].pop("vals")
    card["criterion"] = NEW
    board = _Board()
    assert MOD.passed_lock_pass(cfg, state, board, {"tasks": [card]}) == [] and board.writes == []
    assert any(k.startswith("passed-lock-unrestorable:c:") for k in state.data["returns"])


def _strategist(tmp_path, cfg, state, card, answer):
    run = tmp_path / "run"
    run.mkdir()
    (run / "last.md").write_text(json.dumps(answer, ensure_ascii=False), encoding="utf-8")
    r = {"dir": str(run), "batch": {}, "releases": {"c": {"candidate": "m", "fp": MOD.strategy_release_fp(cfg, card)}}}
    board = _Board()
    MOD.strategist_effect(cfg, state, board, "strategist-x", r, {"tasks": [card]})
    return board


def test_strategist_block_after_pass_admits_and_spins_off(tmp_path):
    cfg, state = _offline(tmp_path)
    card = _card()
    _passed(cfg, state, card)
    board = _strategist(tmp_path, cfg, state, card, {"cards": [], "releases": [
        {"id": "c", "candidate": "m", "verdict": "block", "block_scope": "change", "why": "Нужно ещё проверить 2P."}]})
    w = next(x[2] for x in board.writes if x[1] == "c")
    assert w["strategy_release"] == "ok" and w.get("status") != "open", w
    fu = [x[2] for x in board.writes if x[1] != "c"]
    assert len(fu) == 1 and fu[0]["after"] == "c" and "2P" in fu[0]["criterion"], board.writes


def test_strategist_block_before_pass_still_returns(tmp_path):
    cfg, state = _offline(tmp_path)
    card = _card()  # no all-PASS record: the usual first block goes back to work
    board = _strategist(tmp_path, cfg, state, card, {"cards": [], "releases": [
        {"id": "c", "candidate": "m", "verdict": "block", "block_scope": "change", "why": "Нужно ещё проверить 2P."}]})
    w = next(x[2] for x in board.writes if x[1] == "c")
    assert w["strategy_release"] == "block" and w.get("status") in {"open", "hold"}, w
    assert all(x[1] == "c" for x in board.writes)


def test_strategist_rewrite_after_pass_keeps_criterion(tmp_path):
    cfg, state = _offline(tmp_path)
    card = _card(status="open")
    _passed(cfg, state, card)
    crit = MOD.strategy_crit(cfg, card)
    run = tmp_path / "run"
    run.mkdir()
    (run / "last.md").write_text(json.dumps({"cards": [{"id": "c", "verdict": "rewrite", "criterion": NEW, "why": "шире"}],
                                             "releases": []}, ensure_ascii=False), encoding="utf-8")
    board = _Board()
    MOD.strategist_effect(cfg, state, board, "strategist-y", {"dir": str(run), "batch": {"c": crit}, "releases": {}},
                          {"tasks": [card]})
    w = next(x[2] for x in board.writes if x[1] == "c")
    assert "criterion" not in w and w["strategy_verdict"] == "accept" and w["strategy_crit"] == crit, w
    assert any(x[1] != "c" and x[2]["after"] == "c" for x in board.writes), board.writes


def test_strategist_news_block_after_pass_returns_for_the_news_only(tmp_path):
    cfg, state = _offline(tmp_path)
    card = _card()
    _passed(cfg, state, card)
    board = _strategist(tmp_path, cfg, state, card, {"cards": [], "releases": [
        {"id": "c", "candidate": "m", "verdict": "block", "block_scope": "news", "why": "Новость непонятна сметчику."}]})
    w = next(x[2] for x in board.writes if x[1] == "c")
    assert w["strategy_release"] == "block" and w["status"] == "open" and "новость" in w["next"].lower(), w
    assert "criterion" not in w and all(x[1] == "c" for x in board.writes), board.writes


def test_base_rebuild_after_pass_stays_mechanical(tmp_path, monkeypatch):
    cfg, state = _offline(tmp_path)
    card = _card()
    _passed(cfg, state, card)
    state.data["base"] = {"version": "b7"}
    monkeypatch.setattr(MOD, "strategy_base_drift", lambda *a, **k: True)  # git: the version lacks the production base
    monkeypatch.setattr(MOD, "auto_merge_will_handle", lambda *a, **k: False)
    board = _strategist(tmp_path, cfg, state, card, {"cards": [], "releases": [
        {"id": "c", "candidate": "m", "verdict": "block", "block_scope": "base", "why": "Собрано на старой основе."}]})
    w = next(x[2] for x in board.writes if x[1] == "c")
    assert w["strategy_release"] == "block" and w["status"] == "open" and "criterion" not in w, w
    assert all(x[1] == "c" for x in board.writes), board.writes


def test_reproducible_regression_after_pass_holds_for_owner(tmp_path):
    cfg, state = _offline(tmp_path)
    card = _card()
    _passed(cfg, state, card)
    board = _strategist(tmp_path, cfg, state, card, {"cards": [], "releases": [
        {"id": "c", "candidate": "m", "verdict": "block", "block_scope": "change", "why": "Цена ВРУ 111 выросла.",
         "regression": {"where": "смета ВРУ 111", "metric": "итог 412 000 → 498 000", "cmd": "python3 -m tools.compare 111"}}]})
    w = next(x[2] for x in board.writes if x[1] == "c")
    assert w["status"] == "hold" and w["escalated_to_owner"] == "yes" and w["strategy_release"] == "block", w
    assert "412 000 → 498 000" in w["blocker"] and "tools.compare" in w["lean_note"], w
    assert "criterion" not in w and "candidate" not in w, w
    assert all(x[1] == "c" for x in board.writes), board.writes  # no follow-up, no return


def test_regression_opinion_without_proof_admits_and_spins_off(tmp_path):
    cfg, state = _offline(tmp_path)
    card = _card()
    _passed(cfg, state, card)
    board = _strategist(tmp_path, cfg, state, card, {"cards": [], "releases": [
        {"id": "c", "candidate": "m", "verdict": "block", "block_scope": "change", "why": "Кажется, цена хуже.",
         "regression": {"where": "смета ВРУ 111", "metric": "цена хуже"}}]})  # no «было → стало», no command
    w = next(x[2] for x in board.writes if x[1] == "c")
    assert w["strategy_release"] == "ok" and w.get("status") not in {"open", "hold"}, w
    assert any(x[1] != "c" and x[2]["after"] == "c" for x in board.writes), board.writes


def test_fail_after_pass_lifts_the_lock(tmp_path):
    cfg, state = _offline(tmp_path)
    card = _card()
    _passed(cfg, state, card)
    card["criterion"] = NEW  # narrowed by the executor after a FAIL on a later version: usual rules
    fail = {"id": "probe-api-c-vm2", "kind": "audit", "task_id": "c", "candidate": "m2", "verdict": "FAIL",
            "updated_at": "2099-01-01T00:00:00+00:00"}
    board = _Board()
    assert MOD.passed_lock_pass(cfg, state, board, {"tasks": [card], "entries": [fail]}) == [] and board.writes == []


def test_pure_narrowing_after_pass_is_reverted_without_follow_up(tmp_path):
    cfg, state = _offline(tmp_path)
    card = _card()
    _passed(cfg, state, card)
    card["criterion"] = "НЕ ПРОВЕРЯТЬ здесь (карточка c-rest): 2P.\n" + OLD
    board = _Board()
    MOD.passed_lock_pass(cfg, state, board, {"tasks": [card]})
    assert [w[1] for w in board.writes] == ["c"] and board.writes[0][2]["criterion"] == OLD, board.writes


class _Refusing(_Board):
    def write(self, kind, key, fields, version=None, actor=None):
        if key == "c":
            self.writes.append((kind, key, dict(fields), version))
            raise MOD.LeanError("Production отклонил запись.")
        return super().write(kind, key, fields, version, actor)


def test_refused_write_is_not_retried_every_tick(tmp_path):
    cfg, state = _offline(tmp_path)
    card = _card()
    _passed(cfg, state, card)
    card["criterion"] = NEW
    board = _Refusing()
    MOD.passed_lock_pass(cfg, state, board, {"tasks": [card]})
    MOD.passed_lock_pass(cfg, state, board, {"tasks": [card]})
    assert sum(1 for w in board.writes if w[1] == "c") == 1, board.writes


# 05.12 technologist (lead: f79015 looped on «пересобрать на основе» while production moved every ~10 min): a pure
# base block followed by lean's own clean merge carries the strategist's content verdict to the merged version.
def _merge_setup(monkeypatch, merged=("m2", "")):
    monkeypatch.setattr(MOD, "strategy_base_drift", lambda *a, **k: True)
    monkeypatch.setattr(MOD, "auto_merge_will_handle", lambda *a, **k: True)
    monkeypatch.setattr(MOD, "auto_merge_card",
                        lambda cfg, state, t, cand, base: (({"candidate": merged[0]} if merged[0] else {}), merged[1]))


def test_base_block_with_clean_merge_carries_ok_to_merged_version(tmp_path, monkeypatch):
    cfg, state = _offline(tmp_path)
    card = _card()
    state.data["base"] = {"version": "b7"}
    _merge_setup(monkeypatch)
    board = _strategist(tmp_path, cfg, state, card, {"cards": [], "releases": [
        {"id": "c", "candidate": "m", "verdict": "block", "block_scope": "base",
         "why": "Подбор и новость соответствуют стратегии. Рабочая основа вне истории версии."}]})
    w = next(x[2] for x in board.writes if x[1] == "c")
    assert w["candidate"] == "m2" and w["status"] == "ready", w
    assert w["strategy_release"] == "ok" and w["strategy_release_candidate"] == "m2", w
    merged_card = {**card, **w}
    assert MOD.strategy_release_state(cfg, merged_card, "m2") == "pass"   # the release gate accepts the merged version
    assert MOD.strategy_release_state(cfg, merged_card, "m3") == "need"   # a later version is judged again
    assert all(x[1] == "c" for x in board.writes), board.writes            # no follow-up card spun


def test_content_block_with_drift_is_not_carried(tmp_path, monkeypatch):
    cfg, state = _offline(tmp_path)
    card = _card()
    state.data["base"] = {"version": "b7"}
    _merge_setup(monkeypatch)
    board = _strategist(tmp_path, cfg, state, card, {"cards": [], "releases": [
        {"id": "c", "candidate": "m", "verdict": "block", "block_scope": "change",
         "why": "Версия убирает выпущенную проверку и обещает лишнее в новости."}]})
    w = next(x[2] for x in board.writes if x[1] == "c")
    assert w.get("strategy_release") == "block", w


def test_base_block_without_merge_still_goes_to_rebuild(tmp_path, monkeypatch):
    cfg, state = _offline(tmp_path)
    card = _card()
    state.data["base"] = {"version": "b7"}
    _merge_setup(monkeypatch, merged=("", "конфликт"))
    board = _strategist(tmp_path, cfg, state, card, {"cards": [], "releases": [
        {"id": "c", "candidate": "m", "verdict": "block", "block_scope": "base", "why": "Старая основа."}]})
    w = next(x[2] for x in board.writes if x[1] == "c")
    assert w["strategy_release"] == "block" and w["status"] == "open", w
