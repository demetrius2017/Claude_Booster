#!/usr/bin/env python3
"""lean.py, six fixes approved by the owner 04.12 (Book.Actor technologist's night 03–04.12):

1. a repeat dispatch that does not start returns the card to open (lean_note with the reason), not in_progress;
2. a FAIL whose text asks the owner goes to the line role (technologist) as a hold, not to an executor;
3. rework_returns is written with every return (FAIL, strategist rework, exit 76), in step with returns_total;
4. exit 76 of the release command with a clean merge: lean merges the base itself, the card stays ready;
5. probes that ended «НЕ ПРОВЕРЕНО» without a FAIL: a hold for the technologist, not the owner;
6. the probe audit id carries the criterion fingerprint; the newest audit per kind judges the card.

Run: python3 -m pytest ~/.claude/scripts/tests/test_lean_sixfixes.py -q
"""
from __future__ import annotations

import dataclasses
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

_LEAN = Path(__file__).resolve().parent.parent / "lean.py"


def _mod():
    spec = importlib.util.spec_from_file_location("lean_sixfixes", _LEAN)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


MOD = _mod()


def _cfg(tmp_path, root=None, release='mode = "executor"'):
    root = root or (tmp_path / "offline")
    (root / ".claude").mkdir(parents=True, exist_ok=True)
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
[release]
{release}
[decider]
owner_names = ["Дмитрий"]
""", encoding="utf-8")
    cfg = MOD.load_config(path)
    cfg.enforce = True
    state = MOD.State(tmp_path / "state")
    state.data["tasks"]["c"] = {"first_seen": "2026-12-01T00:00:00+01:00", "status": "ready",  # on the line before the audits
                                "status_since": "2026-12-01T00:00:00+01:00"}
    return cfg, state


class _Board:
    def __init__(self, fail=False):
        self.writes, self.fail = [], fail

    def write(self, kind, key, fields, version=None, actor=None):
        if self.fail and kind == "task":
            raise MOD.LeanError("версия карточки изменилась")
        self.writes.append((kind, key, fields, version))
        return {"record": {"version": (version or 0) + 1}}

    def task_writes(self, tid):
        return [w[2] for w in self.writes if w[0] == "task" and w[1] == tid]


def _empty(cfg, state):
    return MOD.assess({"tasks": [], "entries": []}, cfg, state)


def _apply(cfg, state, board, data, actions):
    return MOD.apply(cfg, state, board, data, dataclasses.replace(_empty(cfg, state), actions=actions))


AT = "2026-12-04T01:00:00+01:00"


def _audit(tid, cand, kind, verdict, **extra):
    return {"id": f"probe-{kind}-{tid}-v{cand}", "kind": "audit", "task_id": tid, "candidate": cand, "probe": kind,
            "verdict": verdict, "updated_at": AT, **extra}


# ── 1. failed repeat dispatch ──

def test_failed_redispatch_returns_the_card_to_open(tmp_path, monkeypatch):
    cfg, state = _cfg(tmp_path)
    card = {"id": "c", "version": 4, "status": "in_progress", "lead": cfg.actor, "title": "Карта"}
    state.data["dispatched"]["c"] = {"retries": 1, "needs_retry": True, "at": AT}

    def no_space(*a, **k):
        raise MOD.LeanError("Не удалось запустить исполнителя: [Errno 28] No space left on device")
    monkeypatch.setattr(MOD, "spawn", no_space)
    board = _Board()
    done = _apply(cfg, state, board, {"tasks": [card], "entries": []},
                  [{"type": "redispatch", "task_id": "c", "why": "повторная выдача"}])
    assert any(d.startswith("ошибка · redispatch c") for d in done), done
    (fields,) = board.task_writes("c")
    assert fields["status"] == "open" and "Errno 28" in fields["lean_note"] and "следующем такте" in fields["lean_note"], fields
    assert state.data["dispatched"]["c"]["needs_retry"] is False  # no live executor is waited for


def test_failed_redispatch_with_board_refusal_keeps_the_retry(tmp_path, monkeypatch):
    cfg, state = _cfg(tmp_path)
    card = {"id": "c", "version": 4, "status": "in_progress", "lead": cfg.actor}
    state.data["dispatched"]["c"] = {"retries": 1, "needs_retry": True, "at": AT}
    monkeypatch.setattr(MOD, "spawn", lambda *a, **k: (_ for _ in ()).throw(MOD.LeanError("нет места")))
    _apply(cfg, state, _Board(fail=True), {"tasks": [card], "entries": []},
           [{"type": "redispatch", "task_id": "c", "why": "повторная выдача"}])
    assert state.data["dispatched"]["c"]["needs_retry"] is True


# ── 2 + 3. FAIL with a question to the owner; the return scale on every return ──

def _fail_data(next_text):
    card = {"id": "c", "version": 3, "status": "ready", "candidate": "m", "title": "Карта голосов", "lead": "x",
            "updated_at": "2026-12-04T00:00:00+01:00"}
    entries = [_audit("c", "m", "ui", "PASS"),
               _audit("c", "m", "api", "FAIL", result="Максимум уходит в Актёры после PUT того же актёра.", next=next_text)]
    return card, {"tasks": [card], "entries": entries}


@pytest.mark.parametrize("text", ["Владелец, можно ли оставить Максимум в Актёрах?",
                                  "Подтвердите у Дмитрий: держать прежний порядок"])
def test_owner_question_detected(tmp_path, text):
    cfg, _ = _cfg(tmp_path)
    assert MOD.owner_question(cfg, {"next": text})


@pytest.mark.parametrize("text", ["Вернуть актёра в Максимум после PUT.", "Владелец книги видит пустой список.",
                                  "Почему список пуст? Исправить выбор."])
def test_ordinary_fail_is_no_owner_question(tmp_path, text):
    cfg, _ = _cfg(tmp_path)
    assert MOD.owner_question(cfg, {"next": text}) == ""


def test_fail_asking_the_owner_goes_to_the_technologist(tmp_path):
    cfg, state = _cfg(tmp_path)
    card, data = _fail_data("Владелец, можно ли оставить Максимум в Актёрах?")
    res = MOD.assess(data, cfg, state)
    ret = [x for x in res.actions if x["type"] == "return" and x["task_id"] == "c"]
    assert len(ret) == 1 and "Владелец, можно ли" in ret[0]["to_line"], res.actions
    board = _Board()
    _apply(cfg, state, board, data, ret)
    (fields,) = board.task_writes("c")
    assert fields["status"] == "hold" and fields["blocker_owner"] == MOD.LINE_ROLE, fields
    assert fields["blocker"].startswith("Конвейер:") and "Владелец, можно ли" in fields["blocker"]
    assert "escalated_to_owner" not in fields  # the owner only when the technologist escalates
    assert fields["rework_returns"] == "1", fields
    assert state.data["dispatched"]["c"]["returns_total"] == 1
    assert not state.data["dispatched"]["c"].get("needs_retry")  # nobody to redispatch: the card is on hold
    assert any(w[0] == "journal" and w[2]["title"].startswith("Возврат ·") for w in board.writes)
    # not the owner's card: the owner queue skips it, the questions router counts it as the line's
    held = {**card, **fields}
    assert MOD.owner_waiting(cfg, {"tasks": [held]}, MOD.now()) == []
    assert MOD.is_owner_ask(cfg, {"to": fields["blocker_owner"], "people": []})
    # the same FAIL is not returned again on the next tick
    res2 = MOD.assess({"tasks": [held], "entries": data["entries"]}, cfg, state)
    assert not [x for x in res2.actions if x["type"] == "return" and x["task_id"] == "c"], res2.actions


def test_ordinary_fail_return_writes_the_scale_with_the_return(tmp_path):
    cfg, state = _cfg(tmp_path)
    _, data = _fail_data("Вернуть актёра в Максимум после PUT.")
    res = MOD.assess(data, cfg, state)
    ret = [x for x in res.actions if x["type"] == "return" and x["task_id"] == "c"]
    assert len(ret) == 1 and "to_line" not in ret[0], res.actions
    board = _Board()
    _apply(cfg, state, board, data, ret)
    (fields,) = board.task_writes("c")
    assert fields["status"] == "in_progress" and fields["rework_returns"] == "1", fields
    assert fields["rework_limit"] == str(MOD.returns_cap(cfg) + 1)
    assert state.data["dispatched"]["c"]["returns_total"] == 1
    # a second return on the same card: 2 on the card, 2 in state
    t2 = {"id": "c", "version": 9, "status": "ready", "candidate": "m2", "title": "Карта голосов"}
    assert MOD.return_mark_next(cfg, state, t2)["rework_returns"] == "2"


def test_strategist_rework_and_base_rebuild_count_on_the_scale(tmp_path):
    cfg, state = _cfg(tmp_path)
    t = {"id": "c", "version": 2, "status": "ready", "candidate": "m"}
    MOD.count_return(cfg, state, t, {"retries": 0, "returned": "strategy"})  # a strategist rework
    MOD.count_return(cfg, state, t, {"retries": 0, "returned": "release-base"}, budget=False)  # exit 76
    d = state.data["dispatched"]["c"]
    assert d["returns_total"] == 2 and d["returns"] == 1, d  # a mechanical rebuild spends no defect budget
    assert MOD.return_scale(cfg, state, t)[0] == 2


# ── 4. exit 76 with a clean merge ──

def _git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True).stdout.strip()


def _repo(tmp_path, conflict=False):
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "t@t")
    _git(root, "config", "user.name", "t")
    (root / "a.txt").write_text("a\n")
    (root / "shared.txt").write_text("one\n")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "o")
    _git(root, "checkout", "-qb", "card")
    (root / "card.txt").write_text("card\n")
    if conflict:
        (root / "shared.txt").write_text("card side\n")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "card")
    cand = _git(root, "rev-parse", "HEAD")
    _git(root, "checkout", "-q", "main")
    (root / "base.txt").write_text("base\n")
    if conflict:
        (root / "shared.txt").write_text("base side\n")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "base")
    return root, cand, _git(root, "rev-parse", "HEAD")


def _release76(tmp_path, conflict):
    root, cand, base = _repo(tmp_path, conflict)
    cfg, state = _cfg(tmp_path, root, 'mode = "cmd"\ncmd = "true"')
    run = tmp_path / "run"
    run.mkdir()
    (run / "exit_code").write_text(str(MOD.RELEASE_BASE_CODE))
    (run / "stdout.log").write_text("candidate lacks base\n")
    card = {"id": "c", "version": 5, "status": "ready", "candidate": cand, "title": "Карта"}
    r = {"task_id": "c", "candidate": cand, "dir": str(run), "mode": "cmd", "base": base, "pending": [], "role": "release"}
    board = _Board()
    eff = MOD.release_effect(cfg, state, board, "rel-1", r, {"tasks": [card], "entries": []}, "")
    return root, cand, base, state, board, eff


def test_exit_76_with_a_clean_merge_is_merged_by_lean(tmp_path):
    root, cand, base, state, board, eff = _release76(tmp_path, conflict=False)
    assert "слияние чистое" in eff, eff
    (fields,) = board.task_writes("c")
    assert "status" not in fields, fields  # stays ready
    m = fields["candidate"]
    assert m not in (cand, base) and sorted(_git(root, "rev-list", "--parents", "-n", "1", m).split()[1:]) == sorted([cand, base])
    assert fields["base"] == base and "слияние чистое" in fields["lean_note"]
    assert m not in state.data.get("auto_merge_built", {})  # an ordinary rebuild, not a carry-every-PASS auto merge
    assert _git(root, "rev-parse", f"refs/lean/base76/{m[:12]}") == m and state.data["release_base_merge"]["c"]["to"] == m
    # the fast re-verification accepts this shape: the PASS of the old candidate may carry over
    assert MOD.fast_reverify_check(root, cand, m, base)["ok"]
    assert "c" not in state.data["dispatched"]  # not a return to work


def test_exit_76_with_a_conflict_goes_to_an_executor_and_counts(tmp_path):
    _, _, _, state, board, eff = _release76(tmp_path, conflict=True)
    assert "возврат исполнителю" in eff, eff
    (fields,) = board.task_writes("c")
    assert fields["status"] == "open" and fields["rework_returns"] == "1", fields
    d = state.data["dispatched"]["c"]
    assert d["returns_total"] == 1 and not d.get("returns"), d
    assert state.data["release_base_merge"]["c"].get("refused")


# ── 5. НЕ ПРОВЕРЕНО → technologist ──

def test_unverified_probes_hold_for_the_technologist(tmp_path):
    cfg, state = _cfg(tmp_path)
    card = {"id": "c", "version": 3, "status": "ready", "candidate": "m", "title": "Отправка", "news_skip": "нет"}
    entries = [_audit("c", "m", "ui", "НЕ ПРОВЕРЕНО"), _audit("c", "m", "api", "PASS")]
    state.data["probes"]["c:m"] = ["ui", "api"]
    data = {"tasks": [card], "entries": entries}
    res = MOD.assess(data, cfg, state)
    blocked = [x for x in res.actions if x["type"] == "probe_blocked" and x["task_id"] == "c"]
    assert len(blocked) == 1 and blocked[0].get("to_line"), res.actions
    board = _Board()
    _apply(cfg, state, board, data, blocked)
    (fields,) = board.task_writes("c")
    assert fields["status"] == "hold" and fields["blocker_owner"] == MOD.LINE_ROLE, fields
    assert "НЕ ПРОВЕРЕНО" in fields["blocker"] and fields["blocker"].startswith("Конвейер:")
    assert MOD.owner_waiting(cfg, {"tasks": [{**card, **fields}]}, MOD.now()) == []
    # escalated by the technologist: then it is the owner's
    esc = {**card, **fields, "escalated_to_owner": "yes"}
    assert [t["id"] for t in MOD.owner_waiting(cfg, {"tasks": [esc]}, MOD.now())] == ["c"]


def test_other_probe_blocks_still_go_to_the_owner(tmp_path):
    cfg, state = _cfg(tmp_path)
    card = {"id": "c", "version": 3, "status": "ready", "candidate": "m"}
    board = _Board()
    _apply(cfg, state, board, {"tasks": [card], "entries": []},
           [{"type": "probe_blocked", "task_id": "c", "key": "k", "candidate": "m", "why": "лимит возвратов"}])
    assert board.task_writes("c")[0]["blocker_owner"] == "владелец"


# ── 6. criterion fingerprint in the audit id ──

def test_audit_id_carries_the_criterion_and_keeps_the_old_form():
    old = MOD.probe_audit_id("api", "p-events-send", "e189e183")
    assert old == "probe-api-p-events-send-ve189e183"  # historic form unchanged
    a = MOD.probe_audit_id("api", "p-events-send", "e189e183", "0123456789abcdef")
    b = MOD.probe_audit_id("api", "p-events-send", "e189e183", "fedcba9876543210")
    assert a == "probe-api-p-events-send-ve189e183-c01234567" and a != b
    long_id = MOD.probe_audit_id("ui", "x" * 120, "e189e183" * 5, "0123456789abcdef")
    assert len(long_id) <= 96 and long_id.endswith("-c01234567") and long_id.startswith("probe-ui-")
    r = MOD.probe_audit_id(MOD.RESULT_PROBE, "doc", "квитанция " * 5, "0123456789abcdef")
    assert len(r) <= 96 and r.endswith("-c01234567")


def test_newest_audit_of_a_kind_judges_the_card():
    old = {**_audit("c", "m", "api", "FAIL"), "updated_at": "2026-12-04T02:00:00+01:00"}
    new = {**_audit("c", "m", "api", "PASS"), "id": "probe-api-c-vm-c01234567", "updated_at": "2026-12-04T02:33:00+01:00"}
    for entries in ([old, new], [new, old]):
        assert MOD.probes_index(entries)["c"]["m"]["api"]["verdict"] == "PASS"


def test_refined_criterion_on_the_same_candidate_gets_a_new_audit_id(tmp_path):
    cfg, state = _cfg(tmp_path)
    t = {"id": "c", "candidate": "m", "criterion": "Отправка по почте работает"}
    before = MOD.probe_audit_id("api", "c", "m", MOD.strategy_crit(cfg, t))
    after = MOD.probe_audit_id("api", "c", "m", MOD.strategy_crit(cfg, {**t, "criterion": "Отмена: подставленный AbortError"}))
    assert before != after and before.startswith("probe-api-c-vm-c") and after.startswith("probe-api-c-vm-c")


def test_no_release_on_the_merge_until_a_fresh_api_pass(tmp_path):
    # 04.12 13:08 (pm-2026w49-listener-feedback): PASS on the old candidate, exit 76, lean merged the base — and the
    # release started on the merge in the same tick (every PASS carried); the board refused released without PASS.
    root, cand, base = _repo(tmp_path, conflict=False)
    cfg, state = _cfg(tmp_path, root, 'mode = "cmd"\ncmd = "true"')
    state.data["base"] = {"version": cand}
    card = {"id": "c", "version": 5, "status": "ready", "candidate": cand, "title": "Карта", "news_skip": "нет",
            "updated_at": "2026-12-03T00:00:00+01:00"}
    passes = [_audit("c", cand, "ui", "PASS"), _audit("c", cand, "api", "PASS")]
    MOD.assess({"tasks": [card], "entries": passes}, cfg, state)  # the line saw the all-PASS candidate
    run = tmp_path / "run"
    run.mkdir()
    (run / "exit_code").write_text(str(MOD.RELEASE_BASE_CODE))
    (run / "stdout.log").write_text("candidate lacks base\n")
    r = {"task_id": "c", "candidate": cand, "dir": str(run), "mode": "cmd", "base": base, "pending": [], "role": "release"}
    board = _Board()
    assert "слияние чистое" in MOD.release_effect(cfg, state, board, "rel-1", r, {"tasks": [card], "entries": passes}, "")
    m = board.task_writes("c")[0]["candidate"]
    assert m not in state.data.get("auto_merge_built", {})  # not an auto merge: no carry of every PASS
    state.data["base"] = {"version": base}
    merged = {**card, "candidate": m, "version": 6, "updated_at": "2026-12-04T13:07:58+01:00"}
    res = MOD.assess({"tasks": [merged], "entries": passes}, cfg, state)
    assert not any(x["type"] == "release" for x in res.actions), res.actions
    fr = state.data["fast_reverify"]["c"]
    assert fr["ok"] and fr["fresh"] == ["api"] and sorted(fr["carried"]) == ["ui"], fr
    assert [x["probe"] for x in res.actions if x["type"] == "probe" and x["task_id"] == "c"] == ["api"], res.actions
    # the fresh API PASS on the merge: now the release may start
    fresh = {**_audit("c", m, "api", "PASS"), "id": MOD.probe_audit_id("api", "c", m, MOD.strategy_crit(cfg, merged)),
             "updated_at": "2026-12-04T13:15:00+01:00"}
    state.data["probes"][f"c:{m}"] = ["api"]
    res = MOD.assess({"tasks": [merged], "entries": passes + [fresh]}, cfg, state)
    assert any(x["type"] == "release" and x["task_id"] == "c" for x in res.actions), (res.actions, res.violations)


def _board_store(tmp_path):
    spec = importlib.util.spec_from_file_location("lean_board_sixfixes", _LEAN.parent / "lean_board.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod.Store(tmp_path / "board.sqlite", {"required_probes": ["ui", "api"]})


class _StoreBoard:
    """The built-in board's own store (its released gate included) behind lean's Board.write."""
    def __init__(self, store):
        self.store = store

    def write(self, kind, key, fields, version=None, actor=None):
        payload = {"kind": kind, "id": key, "fields": fields, "actor": actor or "lean"}
        try:
            rec, _ = self.store.write(payload)
        except ValueError as error:
            raise MOD.LeanError(f"Запись {kind}/{key} отклонена: {error}")
        return {"record": rec}

    def data(self):
        snap = self.store.read()
        return {"tasks": [x for x in snap.get("tasks", [])], "entries": snap.get("entries", [])}


def test_carried_pass_is_written_on_the_board_before_the_release(tmp_path, monkeypatch):
    # 04.12 14:17 (classics-quality): merge → only the API probe fresh → the UI PASS carried in lean's state only; the
    # board refused released on the merge. Now: the release waits for the API PASS, then lean writes the carried UI PASS
    # onto the board and the board's own gate accepts released.
    root, cand, base = _repo(tmp_path, conflict=False)
    cfg, state = _cfg(tmp_path, root, 'mode = "cmd"\ncmd = "true"')
    store = _board_store(tmp_path)
    board = _StoreBoard(store)
    board.write("task", "c", {"title": "Карта", "status": "ready", "candidate": cand, "news_skip": "нет"})
    for k in ("ui", "api"):
        board.write("audit", f"probe-{k}-c-v{cand}", {"title": f"Проба {k.upper()} · Карта", "task_id": "c", "probe": k,
                                                     "candidate": cand, "verdict": "PASS"})
    state.data["base"] = {"version": cand}
    state.data["tasks"]["c"] = {"first_seen": "2026-12-01T00:00:00+01:00", "status": "ready",
                                "status_since": "2026-12-01T00:00:00+01:00"}
    MOD.assess(board.data(), cfg, state)  # the line saw the all-PASS candidate
    run = tmp_path / "run"
    run.mkdir()
    (run / "exit_code").write_text(str(MOD.RELEASE_BASE_CODE))
    (run / "stdout.log").write_text("candidate lacks base\n")
    r = {"task_id": "c", "candidate": cand, "dir": str(run), "mode": "cmd", "base": base, "pending": [], "role": "release"}
    assert "слияние чистое" in MOD.release_effect(cfg, state, board, "rel-1", r, board.data(), "")
    m = next(t for t in board.data()["tasks"] if t["id"] == "c")["candidate"]
    state.data["base"] = {"version": base}
    spawned = []
    monkeypatch.setattr(MOD, "spawn", lambda *a, **k: spawned.append(k.get("candidate")) or "run")

    res = MOD.assess(board.data(), cfg, state)  # only the API probe on the merge; no release yet
    assert [x["probe"] for x in res.actions if x["type"] == "probe"] == ["api"], res.actions
    assert not any(x["type"] == "release" for x in res.actions), res.actions
    with pytest.raises(ValueError, match="Выпуск без PASS"):  # the board's gate as it stands
        store.write({"kind": "task", "id": "c", "fields": {"status": "released"}, "actor": "lean"})

    board.write("audit", MOD.probe_audit_id("api", "c", m, "x1"), {"title": "Проба API · Карта", "task_id": "c",
                                                                  "probe": "api", "candidate": m, "verdict": "PASS"})
    state.data["probes"][f"c:{m}"] = ["api"]
    data = board.data()
    res = MOD.assess(data, cfg, state)
    rel = [x for x in res.actions if x["type"] == "release" and x["task_id"] == "c"]
    assert rel, (res.actions, res.violations)
    done = MOD.apply(cfg, state, board, data, dataclasses.replace(res, actions=rel))
    assert spawned == [m], done
    carried = [e for e in board.data()["entries"] if e["id"] == MOD.carried_audit_id("ui", "c", m)]
    assert len(carried) == 1 and carried[0]["verdict"] == "PASS" and carried[0]["carried_from"] == f"probe-ui-c-v{cand}"
    store.write({"kind": "task", "id": "c", "fields": {"status": "released", "release_candidate": m}, "actor": "lean"})
    assert next(t for t in board.data()["tasks"] if t["id"] == "c")["status"] == "released"


def test_refused_carried_audit_write_stops_the_release(tmp_path, monkeypatch):
    cfg, state = _cfg(tmp_path)
    card = {"id": "c", "version": 3, "status": "ready", "candidate": "n", "title": "Карта"}
    state.data["fast_reverify"] = {"c": {"ok": True, "from": "p", "to": "n", "carried": {"ui": {"id": "probe-ui-c-vp",
                                                                                            "verdict": "PASS"}}}}
    spawned = []
    monkeypatch.setattr(MOD, "spawn", lambda *a, **k: spawned.append(1))
    monkeypatch.setattr(MOD, "missing_advances", lambda *a, **k: [])
    acts = dataclasses.replace(_empty(cfg, state), actions=[{"type": "release", "task_id": "c", "candidate": "n",
                                                             "key": "c:n", "why": "PASS"}])
    state.data["fast_reverify"] = {"c": {"ok": True, "from": "p", "to": "n", "carried": {"ui": {"id": "probe-ui-c-vp",
                                                                                            "verdict": "PASS"}}}}
    done = MOD.apply(cfg, state, _FailAudit(), {"tasks": [card], "entries": []}, acts)
    assert not spawned and any(d.startswith("ошибка · release c") for d in done), done


class _FailAudit(_Board):
    def write(self, kind, key, fields, version=None, actor=None):
        if kind == "audit":
            raise MOD.LeanError("доска недоступна")
        return super().write(kind, key, fields, version, actor)
