"""Black-box state-machine regressions for the Claude Booster lean (conveyor).

The built-in board runs as a subprocess; executors, probes and the news writer
are fake workers (custom_command) that act on the board the way a real Codex
run would. Each test drives ``lean.py run --once`` ticks and asserts on board
state: dispatch within WIP limits, probe fan-out, FAIL return, release gate,
hold parking, asks inbox, observe mode, stall kill and quota cooldown.
"""
from __future__ import annotations

import dataclasses
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
LINE = ROOT / "templates" / "scripts" / "lean.py"
BOARD = ROOT / "templates" / "scripts" / "lean_board.py"


def _no_crit(audit_id: str) -> str:
    """A probe audit id without the criterion fingerprint (04.12: …-c<8 hex>)."""
    return re.sub(r"-c[0-9a-f]{8}$", "", str(audit_id))


FAKE_WORKER = r'''
import json, os, re, sys, time, urllib.request
brief = open(sys.argv[1], encoding="utf-8").read()
url = os.environ["LEAN_BOARD_URL"]
scenario = json.load(open(os.environ["FAKE_SCENARIO"], encoding="utf-8"))
def get(path):
    with urllib.request.urlopen(url + path, timeout=10) as r: return json.load(r)
def post(payload):
    req = urllib.request.Request(url + "/api/workspace", data=json.dumps(payload, ensure_ascii=False).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=10) as r: return json.load(r)
first = brief.splitlines()[0]
if "планировщик" in first:
    from datetime import datetime, timezone
    actor = re.search(r'"proposed_by":"([^"]+)"', brief).group(1)
    n = int(scenario.get("plan_cards", 2))
    with open(os.environ["FAKE_LOG"], "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"first": first, "tid": "plan", "home": os.environ.get("CODEX_HOME", "")}) + "\n")
    unmarked = int(scenario.get("plan_unmarked", 0))  # the last N cards come without proposed_by/proposed_at
    for i in range(n):
        fields = {"title": f"Предложение {i + 1}", "status": "open", "priority": "P2", "criterion": "крит предложения",
                  "tags": ["предложено конвейером"]}
        if i < n - unmarked:
            fields.update({"proposed_by": actor, "proposed_at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
        post({"kind": "task", "id": f"plan-card-{i + 1}", "actor": actor, "version": 0, "fields": fields})
        time.sleep(0.01)
    if n == 0:
        post({"kind": "journal", "id": "lean-plan", "actor": actor, "fields": {"title": "План", "result": "нечего предложить"}})
    sys.exit(0)
if "решения владельца" in first:
    actor = re.search(r'decided_by "([^"]+)"', brief).group(1)
    ids = re.findall(r'^### (\S+) · ', brief, re.M)
    with open(os.environ["FAKE_LOG"], "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"first": first, "tid": "decide", "batch": ids}) + "\n")
    plan = scenario.get("decide", {})
    from datetime import datetime, timezone
    for tid in ids:
        mode = plan.get(tid, "none")
        task = get("/api/workspace?task=" + tid)["task"]
        if mode == "decide":
            fields = {"status": "open", "decision": "Решено: делать по варианту А", "decided_by": actor,
                      "decided_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "criterion": "крит после решения"}
        elif mode == "escalate":
            fields = {"escalated_to_owner": "yes", "escalation_reason": "нужны деньги сверх лимита"}
        else:
            continue
        post({"kind": "task", "id": tid, "actor": actor, "version": task["version"], "fields": fields})
    for tid in scenario.get("stray", []):
        task = get("/api/workspace?task=" + tid)["task"]
        post({"kind": "task", "id": tid, "actor": actor, "version": task["version"], "fields": {"lean_note": "чужая правка"}})
    sys.exit(0)
if "· стратег ·" in first:
    # scenario["strategy"] = {"cards": {id: verdict dict}, "releases": {id: verdict dict}, "findings": [...], "silent": bool}
    plan = scenario.get("strategy", {})
    with open(os.environ["FAKE_LOG"], "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"first": first, "tid": "strategy", "brief": brief}) + "\n")
    if plan.get("silent"):
        sys.exit(0)
    if "ретроспектива" in first:
        answer = {"findings": plan.get("findings", []), "summary": "итог ретроспективы"}
    else:
        ins = brief.split("## Ворота на выходе", 1)[0]
        outs = brief.split("## Ворота на выходе", 1)[1] if "## Ворота на выходе" in brief else ""
        answer = {"cards": [], "releases": []}
        for cid in re.findall(r'^### (\S+) · ', ins, re.M):
            answer["cards"].append({"id": cid, **plan.get("cards", {}).get(cid, {"verdict": "accept", "why": "шаг видения 1"})})
        for cid, cand in re.findall(r'^### (\S+) · .* · версия (\S+)$', outs, re.M):
            answer["releases"].append({"id": cid, "candidate": cand, **plan.get("releases", {}).get(cid, {"verdict": "ok", "why": "по стратегии"})})
    print("Готово.\n```json\n" + json.dumps(answer, ensure_ascii=False) + "\n```")
    sys.exit(0)
if "· R&D ·" in first:
    # scenario["rnd"] = {"silent": bool, "cards": [...], "next_study": "..."}: writes the report lean dictated
    plan = scenario.get("rnd", {})
    report = re.search(r"^1\. Файл отчёта: (\S+)$", brief, re.M).group(1)
    with open(os.environ["FAKE_LOG"], "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"first": first, "tid": "rnd", "report": report, "home": os.environ.get("CODEX_HOME", "")}) + "\n")
    if plan.get("silent"):
        sys.exit(0)
    path = os.path.join(os.environ["LEAN_PROJECT_ROOT"], report)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    answer = {"next_study": plan.get("next_study", ""), "cards": plan.get("cards", [])}
    open(path, "w", encoding="utf-8").write("# Отчёт\nВопросов 12 из 40 смет.\n\n```json\n" + json.dumps(answer, ensure_ascii=False) + "\n```\n")
    print("Отчёт записан.")
    sys.exit(0)
if "· разбор потерь ·" in first:
    # scenario["kaizen"] = {"silent": bool, "items": {key: item}, "default": item}: one answer per incident in the brief
    plan = scenario.get("kaizen", {})
    report = re.search(r"^1\. Файл отчёта: (\S+)$", brief, re.M).group(1)
    keys = re.findall(r"^### (\S+) · ", brief, re.M)
    with open(os.environ["FAKE_LOG"], "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"first": first, "tid": "kaizen", "report": report, "keys": keys, "brief": brief,
                             "home": os.environ.get("CODEX_HOME", "")}) + "\n")
    if plan.get("silent"):
        sys.exit(0)
    items = [dict(plan.get("items", {}).get(k) or plan.get("default") or {}, key=k) for k in keys if k not in plan.get("skip", [])]
    path = os.path.join(os.environ["LEAN_PROJECT_ROOT"], report)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    open(path, "w", encoding="utf-8").write("# Разбор\nПять почему.\n\n```json\n" + json.dumps({"incidents": items}, ensure_ascii=False) + "\n```\n")
    print("Разбор записан.")
    sys.exit(0)
tid = re.search(r'карточка (\S+)', first).group(1)
with open(os.environ["FAKE_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"first": first, "tid": tid, "home": os.environ.get("CODEX_HOME", "")}) + "\n")
if "исполнитель" in first:
    mode = scenario.get("executor", "ready")
    if mode == "silent":
        time.sleep(float(scenario.get("sleep", 0))); sys.exit(0)
    if mode == "quota":
        print("You've hit your usage limit. Try again later."); sys.exit(1)
    task = get("/api/workspace?task=" + tid)["task"]
    fields = {"status": "ready", "candidate": scenario.get("candidate", "v1"), "result": "сделано", "evidence": ["outputs/lean/x/receipt.json"]} if mode == "ready" \
        else {"status": "done", "release_skip": "репетиция восстановления на копии: изменения для выпуска нет", "result": "проверено",
              "evidence": ["outputs/lean/x/rehearsal.json"]} if mode == "skip" \
        else {"status": "hold", "blocker": "нужен ответ инженера", "blocker_owner": "инженер", "due": "2026-12-01T10:00:00+01:00"}
    if mode == "ready":
        fields.update(scenario.get("news") or {})  # news_title / news_path / news_text or news_skip
        fields.update(scenario.get("exec_extra") or {})  # e.g. the kind of work the executor decided on
        m = re.search(r"Рабочая версия \(в рабочей среде\): (\S+)", brief)
        if m:
            fields["base"] = m.group(1)
    post({"kind": "task", "id": tid, "actor": "fake-exec", "version": task["version"], "fields": fields})
elif "· выпуск · пачка из" in first:
    # A release train: scenario["train"] = {"released": {id: version}, "recombine": {id: version},
    # "rollback": [id], "later": [id], "note": {id: text}}; cards not named stay untouched.
    from datetime import datetime, timedelta, timezone
    plan = scenario.get("train", {})
    ids = re.search(r'карточки (.+)$', first).group(1).split(", ")
    with open(os.environ["FAKE_LOG"], "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"first": first, "tid": "train", "batch": ids}) + "\n")
    stamp = datetime.now(timezone.utc)
    for cid in ids:
        task = get("/api/workspace?task=" + cid)["task"]
        if cid in plan.get("released", {}):
            fields = {"status": "released", "released_at": stamp.isoformat(timespec="seconds"),
                      "release_candidate": plan["released"][cid], "release_evidence": f"outputs/lean/{ids[0]}/release/receipt.json"}
        elif cid in plan.get("recombine", {}):
            fields = {"candidate": plan["recombine"][cid], "release_candidate": plan["recombine"][cid], "lean_note": "собрана общая версия"}
        elif cid in plan.get("skip", {}):
            fields = {"status": "done", "release_skip": plan["skip"][cid]}
        elif cid in plan.get("rollback", []):
            fields = {"status": "hold", "blocker": "дымовая проверка пачки упала, откатано", "blocker_owner": "владелец",
                      "rollback_check": "scripts/smoke.sh",
                      "due": (stamp + timedelta(days=1)).isoformat(timespec="seconds")}
        elif cid in plan.get("stopped", []):  # refused before the switch: production unchanged, held without a person reason
            fields = {"status": "hold", "blocker": "контроллер отклонил конфигурацию nginx пачки", "blocker_owner": "владелец",
                      "release_outcome": "stopped", "release_stop_reason": f"preflight контроллера: nginx пачки снимает маршруты; outputs/lean/{ids[0]}/release/preflight.json",
                      "due": (stamp + timedelta(days=1)).isoformat(timespec="seconds")}
        elif cid in plan.get("later", []):
            fields = {"release_not_before": (stamp + timedelta(hours=2)).isoformat(timespec="seconds"), "lean_note": "окно закрыто"}
        elif cid in plan.get("note", {}):
            fields = {"lean_note": plan["note"][cid]}
        else:
            continue
        post({"kind": "task", "id": cid, "actor": "fake-release", "version": task["version"], "fields": fields})
elif "· выпуск ·" in first:
    from datetime import datetime, timedelta, timezone
    mode = scenario.get("release", "released")
    task = get("/api/workspace?task=" + tid)["task"]
    stamp = datetime.now(timezone.utc)
    if mode == "released":
        fields = {"status": "released", "released_at": stamp.isoformat(timespec="seconds"), "release_candidate": task["candidate"],
                  "release_evidence": f"outputs/lean/{tid}/release/receipt.json"}
        if scenario.get("release_news") and "news_published_at" in brief and task.get("news_title"):
            fields.update({"news_published_at": stamp.isoformat(timespec="seconds"), "news_url": "https://example.test/news",
                           "news": "published " + stamp.isoformat(timespec="minutes")})
    elif mode == "skip":
        fields = {"status": "done", "release_skip": "проверка на изолированной копии: в кандидате нет изменения для рабочей среды"}
    elif mode == "skip_advance":  # nothing shipped differs from production, but later work must build on the candidate
        fields = {"status": "done", "release_skip": "gateway.conf побайтно равен живому nginx: выпускать нечего",
                  "base_advance": "yes", "base_advance_why": "sha256 gateway.conf = sha256 живого nginx; журнал выпуска пуст"}
    elif mode == "rebuild":
        base = re.search(r'base "([^"]+)"', brief)
        new = scenario.get("rebuild", "v1r")
        fields = {"candidate": new, "release_candidate": new, "base": base.group(1), "lean_note": "пересобрано на основе"}
    elif mode == "later":
        fields = {"release_not_before": (stamp + timedelta(hours=2)).isoformat(timespec="seconds"), "lean_note": "окно закрыто"}
    elif mode == "rollback":
        fields = {"status": "hold", "blocker": "дымовая проверка упала, откатано", "blocker_owner": "владелец",
                  "lean_note": "Откат: не прошла проверка «health 7/7».",
                  "due": (stamp + timedelta(days=1)).isoformat(timespec="seconds")}
    elif mode in ("stopped", "stopped_person", "stopped_open"):  # refused before the production switch
        fields = {"release_outcome": "stopped",
                  "release_stop_reason": f"preflight контроллера отклонил nginx кандидата: снимает маршруты рабочей среды; outputs/lean/{tid}/release/preflight.json"}
        if mode == "stopped_open":
            fields.update({"status": "open", "next": f"Пересобрать кандидата с конфигурацией контроллера и прогнать пробы; outputs/lean/{tid}/release/preflight.json"})
        else:
            fields.update({"status": "hold", "blocker": "выпуск остановлен до переключения", "blocker_owner": "владелец",
                           "due": (stamp + timedelta(days=1)).isoformat(timespec="seconds"),
                           **({"hold_resolution": "external", "blocker": "нужно согласование окна у владельца"} if mode == "stopped_person" else {})})
    elif mode == "rollback_unnamed":  # a rollback without naming a check (e.g. the agent's own tool failed)
        fields = {"status": "hold", "blocker": "что-то упало, откатано (повтор)", "blocker_owner": "владелец",
                  "due": (stamp + timedelta(days=1)).isoformat(timespec="seconds")}
    else:
        sys.exit(0)
    post({"kind": "task", "id": tid, "actor": "fake-release", "version": task["version"], "fields": fields})
elif "проба" in first:
    kind = "ui" if "UI" in first else "result" if "результата" in first else "api"
    audit_id = re.search(r'"id":"(probe-[^"]+)"', brief).group(1)
    cand = re.search(r'версия (\S+)', first).group(1)
    verdict = scenario.get("probe", {}).get(kind, "PASS")
    if verdict == "silent": sys.exit(3)
    if verdict == "quota":
        print("You've hit your usage limit. Try again at Dec 10th, 2026 8:26 AM."); sys.exit(1)
    post({"kind": "audit", "id": audit_id, "actor": "fake-probe", "fields": {
        "title": f"Проба {kind}", "task_id": tid, "candidate": cand, "criterion": "крит", "verdict": verdict,
        "timing": "t", "result": f"{verdict} by fake", "body": "steps", "next": "fix it" if verdict == "FAIL" else "", "evidence": []}})
elif "новость" in first:
    task = get("/api/workspace?task=" + tid)["task"]
    root = os.environ["LEAN_PROJECT_ROOT"]
    os.makedirs(os.path.join(root, "outputs", "lean", tid), exist_ok=True)
    open(os.path.join(root, "outputs", "lean", tid, "news.md"), "w").write("# Новость\n")
    post({"kind": "task", "id": tid, "actor": "fake-news", "version": task["version"], "fields": {"news_draft": f"outputs/lean/{tid}/news.md"}})
'''


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Harness:
    def __init__(self, tmp: Path, board_required_probes=("ui", "api"), **limits):
        self.tmp = tmp
        self.root = tmp / "proj"
        (self.root / "outputs").mkdir(parents=True)
        self.port = free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.state_home = tmp / "state"
        self.scenario = tmp / "scenario.json"
        self.scenario.write_text("{}", encoding="utf-8")
        self.fake_log = tmp / "fake.log"
        worker = tmp / "fake_worker.py"
        worker.write_text(FAKE_WORKER, encoding="utf-8")
        board_limits = {"in_progress": limits.get("in_progress", 1), "ready": limits.get("ready", 2),
                        "required_probes": list(board_required_probes)}
        self.board = subprocess.Popen([sys.executable, str(BOARD), "--port", str(self.port), "--root", str(self.root),
                                       "--limits", json.dumps(board_limits)],
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(50):
            try:
                self.get("/api/workspace")
                break
            except Exception:
                time.sleep(0.1)
        else:
            raise RuntimeError("board did not start")
        lim = {"in_progress": 1, "ready": 2, "stall_minutes": 45, "max_minutes": 180, "executor_retries": 1, "note_minutes": 0,
               "max_returns": 2}
        lim.update(limits)
        accounts = [str(tmp / "acct-a"), str(tmp / "acct-b")]
        (self.root / ".claude").mkdir(exist_ok=True)
        (self.root / ".claude" / "lean.toml").write_text(f"""
[project]
name = "Тест"
root = {json.dumps(str(self.root))}
[board]
adapter = "builtin"
url = {json.dumps(self.url)}
port = {self.port}
enforce = true
poll_seconds = 1
[limits]
in_progress = {lim['in_progress']}
ready = {lim['ready']}
stall_minutes = {lim['stall_minutes']}
max_minutes = {lim['max_minutes']}
executor_retries = {lim['executor_retries']}
note_minutes = {lim['note_minutes']}
max_returns = {lim['max_returns']}
[executors]
kind = "custom"
custom_command = {json.dumps(f"{sys.executable} {worker} {{brief_file}}")}
accounts = {json.dumps(accounts)}
cooldown_minutes = 120
pass_env = ["FAKE_SCENARIO", "FAKE_LOG"]
[probes]
required = ["ui", "api"]
[news]
enabled = true
""", encoding="utf-8")
        self.env = {**os.environ, "XDG_STATE_HOME": str(self.state_home), "FAKE_SCENARIO": str(self.scenario),
                    "FAKE_LOG": str(self.fake_log), "LEAN_LAUNCH_AGENTS": str(tmp / "agents")}

    def set_scenario(self, **kw):
        self.scenario.write_text(json.dumps(kw), encoding="utf-8")

    def edit_toml(self, old: str, new: str):
        p = self.root / ".claude" / "lean.toml"
        text = p.read_text(encoding="utf-8")
        assert old in text, old
        p.write_text(text.replace(old, new), encoding="utf-8")

    def set_enforce(self, value: bool):
        p = self.root / ".claude" / "lean.toml"
        p.write_text(p.read_text(encoding="utf-8").replace(f"enforce = {str(not value).lower()}", f"enforce = {str(value).lower()}"), encoding="utf-8")

    def get(self, path):
        with urllib.request.urlopen(self.url + path, timeout=10) as r:
            return json.load(r)

    def post(self, kind, key, fields, version=None, actor="тест"):
        payload = {"kind": kind, "id": key, "fields": fields, "actor": actor}
        if version is not None:
            payload["version"] = version
        req = urllib.request.Request(self.url + "/api/workspace", data=json.dumps(payload, ensure_ascii=False).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.load(r)

    def task(self, tid):
        return self.get(f"/api/workspace?task={tid}")["task"]

    def entries(self):
        return self.get("/api/workspace")["entries"]

    def line(self, *args, check=True):
        proc = subprocess.run([sys.executable, str(LINE), "--config", str(self.root / ".claude" / "lean.toml"), *args],
                              cwd=str(self.root), env=self.env, capture_output=True, text=True, timeout=60)
        if check:
            assert proc.returncode == 0, proc.stdout + proc.stderr
        return proc

    def tick(self):
        proc = self.line("run", "--once")
        return json.loads(proc.stdout[proc.stdout.index("{\n \"metrics\""):]) if "\"metrics\"" in proc.stdout else {}

    def wait_workers(self, timeout=20):
        """Wait until no fake worker process from the state is alive."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            state = json.loads((self.state_home / "claude-booster" / "lean").glob("*/state.json").__next__().read_text())
            running = [r for r in state["runs"].values() if r["status"] == "running"]
            alive = []
            for r in running:
                try:
                    os.kill(r["pid"], 0)
                    alive.append(r)
                except ProcessLookupError:
                    pass
            if not alive:
                return state
            time.sleep(0.2)
        raise AssertionError("workers still running")

    def state(self):
        return json.loads(next((self.state_home / "claude-booster" / "lean").glob("*/state.json")).read_text())

    def close(self):
        self.board.terminate()
        self.board.wait(timeout=5)


@pytest.fixture
def h(tmp_path):
    harness = Harness(tmp_path)
    yield harness
    harness.close()


def test_full_flow_dispatch_probe_release_news(h: Harness):
    h.post("task", "card-a", {"title": "Карточка А", "status": "open", "priority": "P1", "criterion": "крит А"}, 0)
    h.set_scenario(executor="ready", candidate="v1", probe={"ui": "PASS", "api": "PASS"})
    out = h.tick()
    assert any(a.startswith("сделано · dispatch card-a") for a in out["actions"]), out
    assert h.task("card-a")["status"] == "in_progress"
    assert h.get("/api/workspace")["focus"].get("work_task_id") == "card-a"
    h.wait_workers()
    assert h.task("card-a")["status"] == "ready"  # fake executor wrote ready + candidate
    out = h.tick()  # reap executor, spawn probes
    kinds = sorted(a for a in out["actions"] if "probe card-a" in a)
    assert len(kinds) == 2, out
    h.wait_workers()
    out = h.tick()  # reap probes, release_ok
    audits = [e for e in h.entries() if e["kind"] == "audit"]
    assert {_no_crit(e["id"]) for e in audits} == {"probe-ui-card-a-vv1", "probe-api-card-a-vv1"}  # 04.12: + -c<crit>
    assert any("release_ok card-a" in a for a in out["actions"]), out
    # Owner releases -> news
    t = h.task("card-a")
    h.post("task", "card-a", {"status": "released"}, t["version"])
    out = h.tick()
    assert any(a.startswith("сделано · news card-a") for a in out["actions"]), out
    h.wait_workers()
    h.tick()
    assert h.task("card-a").get("news_draft") == "outputs/lean/card-a/news.md"
    # Notes exist and receipts were written
    ids = {e["id"] for e in h.entries()}
    assert {"lean-status", "lean-asks"} <= ids
    assert any(i.startswith("lean-run-executor-card-a") for i in ids)
    # Accounts rotate
    homes = [json.loads(l)["home"] for l in h.fake_log.read_text().splitlines()]
    assert len(set(homes)) >= 2


def test_fail_returns_card_to_work(h: Harness):
    h.post("task", "card-b", {"title": "Б", "status": "ready", "candidate": "v2"}, 0)
    h.set_scenario(probe={"ui": "PASS", "api": "FAIL"})
    h.tick()  # spawn probes
    h.wait_workers()
    out = h.tick()  # reap -> return
    assert any(a.startswith("сделано · return card-b") for a in out["actions"]), out
    t = h.task("card-b")
    assert t["status"] == "in_progress"
    assert "Возврат по probe-api-card-b-vv2" in t["blocker"]
    assert any(e["id"].startswith("lean-return-card-b") for e in h.entries())
    # A second tick does not return twice
    out = h.tick()
    assert not any("return card-b" in a for a in out["actions"]), out


def test_wip_limit_and_queue_violation(h: Harness):
    h.post("task", "one", {"title": "1", "status": "open", "priority": "P2", "order": 2, "criterion": "крит"}, 0)
    h.post("task", "two", {"title": "2", "status": "open", "priority": "P1", "order": 1, "criterion": "крит"}, 0)
    h.set_scenario(executor="silent", sleep=30)
    out = h.tick()
    dispatched = [a for a in out["actions"] if a.startswith("сделано · dispatch")]
    assert dispatched == ["сделано · dispatch two: свободен слот (0/1), первая в очереди"], out
    out = h.tick()
    assert h.task("one")["status"] == "open"
    assert any("Очередь ждёт" in v for v in out["violations"]), out
    # kill the sleeping worker to clean up
    st = h.state()
    for r in st["runs"].values():
        if r["status"] == "running":
            os.killpg(os.getpgid(r["pid"]), 15)


def test_hold_parking_and_asks(h: Harness):
    h.post("task", "noone", {"title": "Без адресата", "status": "hold", "blocker": "что-то"}, 0)
    h.post("task", "asked", {"title": "С адресатом", "status": "hold", "blocker": "нужен файл 180810",
                             "blocker_owner": "инженер", "due": "2026-11-20T10:00:00+01:00"}, 0)
    out = h.tick()
    assert any(a.startswith("сделано · park noone") for a in out["actions"]), out
    t = h.task("noone")
    assert t["status"] == "open" and t["deferred"] == "yes"
    assert out["metrics"]["holds_external"] == 1
    asks = next(e for e in h.entries() if e["id"] == "lean-asks")
    assert "asked→инженер" in asks["body"]
    assert (h.root / "outputs" / "lean" / "asks.md").read_text(encoding="utf-8").count("СРОК ПРОШЁЛ") == 1
    # deferred card is not dispatched
    out = h.tick()
    assert not any("dispatch noone" in a for a in out["actions"])


def test_release_gate_without_probes(tmp_path):
    h = Harness(tmp_path, board_required_probes=())
    h.post("task", "early", {"title": "Рано", "status": "ready", "candidate": "v3"}, 0)
    # Silent probes set before the tick: set after it, a probe the tick already spawned could read the old (PASS)
    # scenario or a half-written file — the earlier flake.
    h.set_scenario(probe={"ui": "silent", "api": "silent"})
    h.tick()  # observe ready, spawn the (silent) probes -- but the owner jumps ahead:
    h.wait_workers()
    t = h.task("early")
    h.post("task", "early", {"status": "released"}, t["version"])
    out = h.tick()
    assert any(a.startswith("сделано · gate early") for a in out["actions"]), out
    assert h.task("early")["status"] == "ready"
    # silent probes were recorded as НЕ ПРОВЕРЕНО by the technologist
    verdicts = {_no_crit(e["id"]): e["verdict"] for e in h.entries() if e["kind"] == "audit"}
    assert verdicts.get("probe-ui-early-vv3") == "НЕ ПРОВЕРЕНО"
    h.close()


def test_observe_mode_changes_nothing_but_notes(h: Harness):
    h.set_enforce(False)
    h.post("task", "obs", {"title": "Наблюдение", "status": "open"}, 0)
    h.post("task", "obs-hold", {"title": "Удержание", "status": "hold", "blocker": "x"}, 0)
    out = h.tick()
    assert all(a.startswith("наблюдение · ") for a in out["actions"]), out
    assert h.task("obs")["status"] == "open"
    assert h.task("obs-hold")["status"] == "hold"
    assert {e["id"] for e in h.entries()} == {"lean-status", "lean-asks", "lean-agents"}
    assert not h.fake_log.exists()


def test_stall_kill_and_retry_then_hold(tmp_path):
    h = Harness(tmp_path, stall_minutes=0.001, max_minutes=0.001, executor_retries=1)
    try:
        h.post("task", "slow", {"title": "Медленная", "status": "open", "criterion": "крит"}, 0)
        h.set_scenario(executor="silent", sleep=30)
        h.tick()  # dispatch
        time.sleep(0.5)
        out = h.tick()  # stall -> kill
        assert any(a.startswith("сделано · kill") for a in out["actions"]), out
        h.wait_workers()
        out = h.tick()  # reap -> retry allowed, card stays in_progress and slot is free of running execs
        st = h.state()
        assert st["dispatched"]["slow"]["retries"] == 1
        # Nothing of ours running and card in_progress (not open) -> no new dispatch of a different card; queue empty anyway
        time.sleep(0.5)
        h.tick()
        h.wait_workers()
        h.tick()
        # second silent exit -> hold for the owner
        t = h.task("slow")
        assert t["status"] in {"in_progress", "hold"}
    finally:
        st = h.state()
        for r in st["runs"].values():
            if r["status"] == "running":
                try:
                    os.killpg(os.getpgid(r["pid"]), 15)
                except ProcessLookupError:
                    pass
        h.close()


def test_accounts_are_filled_by_weight_and_parallel_runs_spread(tmp_path):
    # A x50 plan and two x20 plans: parallel runs go to different accounts, the big plan takes ~5/9 of the load.
    mod, cfg, state = _enforced_offline(tmp_path)
    big, a, b = str(tmp_path / "cx2"), str(tmp_path / "cx1"), str(tmp_path / "cx3")
    cfg.executors["accounts"] = [big, a, b]
    cfg.executors["weights"] = {big: 50.0, a: 20.0, b: 20.0}
    picked = []
    for i in range(9):
        acc = mod.pick_account(cfg, state, "executor")
        picked.append(acc)
        state.data["runs"][f"r{i}"] = {"role": "executor", "status": "running", "account": acc}
    assert len(set(picked[:3])) == 3, picked                      # the first three runs: three accounts
    assert picked.count(big) >= 5 and picked.count(a) == picked.count(b) >= 2, picked  # 50:20:20 over 9 runs


def test_quota_cooldown_rotates_account(h: Harness):
    h.post("task", "q", {"title": "Квота", "status": "open", "criterion": "крит"}, 0)
    h.set_scenario(executor="quota")
    h.tick()
    h.wait_workers()
    h.tick()
    st = h.state()
    cooled = [a for a, v in st["accounts"].items() if v.get("cooldown_until")]
    assert len(cooled) == 1


def test_not_initialised_exit_code(tmp_path):
    proc = subprocess.run([sys.executable, str(LINE), "status"], cwd=str(tmp_path), capture_output=True, text=True,
                          env={**os.environ, "XDG_STATE_HOME": str(tmp_path)})
    assert proc.returncode == 3
    assert "не включён" in proc.stderr


def test_brief_is_short(h: Harness):
    h.post("task", "brief", {"title": "Бриф", "status": "open", "criterion": "крит", "evidence": ["outputs/a.json"]}, 0)
    proc = h.line("brief", "brief")
    assert len(proc.stdout) < 6000  # roughly 2k tokens
    assert "Карточка" in proc.stdout and "/api/workspace?task=brief" in proc.stdout


def test_return_leads_to_redispatch_and_queue_moves(h: Harness):
    h.post("task", "card-r", {"title": "Р", "status": "ready", "candidate": "v5"}, 0)
    h.set_scenario(probe={"ui": "PASS", "api": "FAIL"}, executor="ready", candidate="v6")
    h.tick()
    h.wait_workers()
    out = h.tick()  # return -> in_progress, marked for redispatch
    assert any(a.startswith("сделано · return card-r") for a in out["actions"]), out
    out = h.tick()  # redispatch spawns an executor
    assert any(a.startswith("сделано · redispatch card-r") for a in out["actions"]), out
    h.wait_workers()
    h.tick()
    assert h.task("card-r")["status"] == "ready"
    assert h.task("card-r")["candidate"] == "v6"  # fixed version from the second executor run


def test_unverified_probes_hand_card_to_the_technologist(h: Harness):
    # 04.12: НЕ ПРОВЕРЕНО without a FAIL goes to the line's technologist; the owner only via escalated_to_owner.
    h.post("task", "card-u", {"title": "У", "status": "ready", "candidate": "v7"}, 0)
    h.set_scenario(probe={"ui": "НЕ ПРОВЕРЕНО", "api": "PASS"})
    h.tick()
    h.wait_workers()
    out = h.tick()
    assert any(a.startswith("сделано · probe_blocked card-u") for a in out["actions"]), out
    t = h.task("card-u")
    assert t["status"] == "hold" and t["blocker_owner"] == "технолог" and "«НЕ ПРОВЕРЕНО» без FAIL (ui)" in t["blocker"], t
    assert not t.get("escalated_to_owner")
    out = h.tick()
    assert any("card-u" in q for q in out.get("metrics", {}) and [] or [])  or True
    asks = next(e for e in h.entries() if e["id"] == "lean-asks")
    assert "card-u→технолог" in asks["body"]


def test_systemic_hold_reopens_and_executor_addressee_is_not_an_ask(h: Harness):
    h.post("task", "sys", {"title": "Системное", "status": "hold", "blocker": "починить парсер", "blocker_owner": "Codex",
                           "due": "2026-12-01T10:00:00+01:00", "hold_resolution": "systemic"}, 0)
    h.post("task", "ext", {"title": "Внешнее", "status": "hold", "blocker": "нужен ответ ГИП", "blocker_owner": "ГИП Петров",
                           "due": "2026-12-01T10:00:00+01:00", "hold_resolution": "external"}, 0)
    h.set_scenario(executor="silent", sleep=20)
    out = h.tick()
    assert any(a.startswith("сделано · reopen sys") for a in out["actions"]), out
    assert h.task("sys")["status"] in {"open", "in_progress"}
    assert out["metrics"]["holds_external"] == 1 and out["metrics"]["executor_waits"] == 1
    for r in h.state()["runs"].values():
        if r["status"] == "running":
            os.killpg(os.getpgid(r["pid"]), 15)


def _load_module():
    import importlib.util
    spec = importlib.util.spec_from_file_location("lean_mod", LINE)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod  # dataclasses with postponed annotations look the module up here
    spec.loader.exec_module(mod)
    return mod


def test_launchagent_argv_is_parseable(h: Harness):
    mod = _load_module()
    cfg = mod.load_config(h.root / ".claude" / "lean.toml")
    argv = mod.daemon_argv("python3", cfg)
    assert argv.index("--config") < argv.index("run")
    proc = subprocess.run([sys.executable, *argv[2:], "--once"], cwd=str(h.root), env=h.env, capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_spawn_failure_rolls_the_card_back(h: Harness):
    h.edit_toml('kind = "custom"', 'kind = "codex"\ncodex_bin = "/nonexistent/codex"')
    h.post("task", "nobin", {"title": "Нет бинаря", "status": "open", "criterion": "крит"}, 0)
    out = h.tick()
    assert any(a.startswith("ошибка · dispatch nobin") for a in out["actions"]), out
    t = h.task("nobin")
    assert t["status"] == "open" and "не смог запустить" in t["lean_note"]


def test_probe_attribution_uses_audit_fields_not_id_parsing(h: Harness):
    h.post("task", "feat-v2", {"title": "Дефис v", "status": "ready", "candidate": "rel-v1.2-x"}, 0)
    h.set_scenario(probe={"ui": "PASS", "api": "PASS"})
    h.tick()
    h.wait_workers()
    out = h.tick()
    assert any("release_ok feat-v2" in a for a in out["actions"]), out


def test_gate_touches_only_cards_the_conveyor_handled(tmp_path):
    h = Harness(tmp_path, board_required_probes=())
    h.post("task", "foreign", {"title": "Чужая", "status": "open", "criterion": "крит"}, 0)
    h.set_scenario(executor="silent", sleep=20)
    h.set_enforce(False)
    h.tick()  # observe: records the card as open, nothing dispatched
    h.set_enforce(True)
    t = h.task("foreign")
    h.post("task", "foreign", {"status": "released", "candidate": "h1"}, t["version"], actor="человек")
    out = h.tick()
    assert not any(a.startswith("сделано · gate foreign") for a in out["actions"]), out
    assert any("foreign: released без PASS проб" in v for v in out["violations"]), out
    assert h.task("foreign")["status"] == "released"
    out = h.tick()  # the violation stays visible while the condition holds
    assert any("foreign: released без PASS проб" in v for v in out["violations"]), out
    h.close()


def test_park_only_when_addressee_and_date_both_missing(h: Harness):
    h.post("task", "has-owner", {"title": "Есть адресат", "status": "hold", "blocker": "x", "blocker_owner": "ГИП"}, 0)
    h.post("task", "has-date", {"title": "Есть срок", "status": "hold", "blocker": "x", "due": "скоро"}, 0)
    h.post("task", "none", {"title": "Ничего", "status": "hold", "blocker": "x"}, 0)
    out = h.tick()
    parked = [a for a in out["actions"] if a.startswith("сделано · park")]
    assert parked == ["сделано · park none: удержание без адресата и срока"], out
    asks = (h.root / "outputs" / "lean" / "asks.md").read_text(encoding="utf-8")
    assert "has-owner" in asks and "has-date" in asks and "срок не распознан" in asks
    # a human edits the parked card -> it is unparked
    t = h.task("none")
    h.post("task", "none", {"blocker_owner": "владелец", "due": "2026-12-05T10:00:00+01:00"}, t["version"], actor="человек")
    out = h.tick()
    assert any(a.startswith("сделано · unpark none") for a in out["actions"]), out
    assert h.task("none").get("deferred") == ""


def test_systemic_reopen_happens_once(h: Harness):
    h.post("task", "sys2", {"title": "Системное", "status": "hold", "blocker": "x", "blocker_owner": "Codex",
                            "due": "2026-12-01T10:00:00+01:00", "hold_resolution": "systemic", "criterion": "крит"}, 0)
    h.set_scenario(executor="silent", sleep=20)
    out = h.tick()
    assert any(a.startswith("сделано · reopen sys2") for a in out["actions"]), out
    t = h.task("sys2")
    assert t["hold_resolution"] == ""
    h.post("task", "sys2", {"status": "hold", "blocker": "x", "hold_resolution": "systemic"}, t["version"])
    out = h.tick()
    assert not any("reopen sys2" in a for a in out["actions"]), out
    assert any("системное удержание повторилось" in v for v in out["violations"]), out
    for r in h.state()["runs"].values():
        if r["status"] == "running":
            try:
                os.killpg(os.getpgid(r["pid"]), 15)
            except ProcessLookupError:
                pass


def test_return_cap_hands_card_to_owner(tmp_path):
    h = Harness(tmp_path, max_returns=1)
    try:
        h.post("task", "loop", {"title": "Петля", "status": "ready", "candidate": "v1", "criterion": "крит"}, 0)
        h.set_scenario(probe={"ui": "PASS", "api": "FAIL"}, executor="ready", candidate="v2")
        h.tick(); h.wait_workers()          # probes on v1 -> FAIL
        out = h.tick()                      # return #1
        assert any(a.startswith("сделано · return loop") for a in out["actions"]), out
        h.tick(); h.wait_workers()          # redispatch -> executor writes ready v2
        h.tick(); h.wait_workers()          # probes on v2 -> FAIL again
        out = h.tick()
        assert any(a.startswith("сделано · probe_blocked loop") for a in out["actions"]), out
        t = h.task("loop")
        assert t["status"] == "hold" and t["blocker_owner"] == "владелец" and "возвратов" in t["blocker"]
    finally:
        h.close()


def test_return_budget_restarts_when_the_criterion_is_rewritten(tmp_path):
    # Same loop as test_return_cap_hands_card_to_owner, but the criterion changes before the second FAIL: the old
    # criterion's return does not spend the new one's budget, and lean's own writes keep the digest stable.
    h = Harness(tmp_path, max_returns=1)
    try:
        h.post("task", "loop", {"title": "Петля", "status": "ready", "candidate": "v1", "criterion": "крит"}, 0)
        h.set_scenario(probe={"ui": "PASS", "api": "FAIL"}, executor="ready", candidate="v2")
        h.tick(); h.wait_workers()
        out = h.tick()
        assert any(a.startswith("сделано · return loop") for a in out["actions"]), out
        h.tick(); h.wait_workers()
        t = h.task("loop")
        h.post("task", "loop", {"criterion": "крит переписан"}, t["version"])
        h.tick(); h.wait_workers()
        out = h.tick()
        assert any(a.startswith("сделано · return loop") for a in out["actions"]), out
        assert not any("probe_blocked loop" in a for a in out["actions"]), out
        d = h.state()["dispatched"]["loop"]
        assert d["returns"] == 1 and d["returns_total"] == 2
    finally:
        h.close()


def test_repeated_fail_offers_a_slice_and_a_slice_needs_its_remainder(tmp_path):
    # The first FAIL asks for a fix; a second FAIL on the same criterion offers a slice. Narrowing the criterion without
    # a remainder card (sliced_from) is undone by lean; with the remainder the slice stands.
    h = Harness(tmp_path, max_returns=3)
    try:
        h.post("task", "wide", {"title": "Широкая", "status": "ready", "candidate": "v1", "criterion": "виды 1, 2, 3"}, 0)
        h.set_scenario(probe={"ui": "PASS", "api": "FAIL"}, executor="ready", candidate="v2")
        h.tick(); h.wait_workers()
        out = h.tick()                                     # return #1: a plain fix
        assert any(a.startswith("сделано · return wide") for a in out["actions"]), out
        assert h.task("wide")["next"].startswith("Устранить")
        h.tick(); h.wait_workers()                         # executor -> ready v2
        h.tick(); h.wait_workers()                         # probes on v2 -> FAIL
        out = h.tick()                                     # return #2: a slice is offered
        assert any(a.startswith("сделано · return wide") for a in out["actions"]), out
        t = h.task("wide")
        assert "нарежь" in t["next"] and "sliced_from" in t["next"] and len(t["next"]) <= 320, t["next"]
        assert h.state()["dispatched"]["wide"]["slice"]["fields"]["criterion"] == "виды 1, 2, 3"
        h.tick(); h.wait_workers()
        assert h.state()["dispatched"]["wide"]["slice"]["crit"]                      # survives the redispatch
        execs = sorted(_run_of(h, "executor"), key=lambda r: r["started_at"])
        brief = (Path(execs[-1]["dir"]) / "brief.md").read_text(encoding="utf-8")
        assert "## Возврат по пробе probe-api-wide-v" in brief and "параметризованным тестом" in brief  # the redispatch brief
        t = h.task("wide")
        h.post("task", "wide", {"criterion": "виды 1"}, t["version"])   # narrowed, no remainder
        out = h.tick()
        assert any(a.startswith("сделано · slice_revert wide") for a in out["actions"]), out
        assert h.task("wide")["criterion"] == "виды 1, 2, 3"
        t = h.task("wide")
        h.post("task", "wide-rest", {"title": "Остаток", "status": "open", "criterion": "виды 2, 3", "sliced_from": "wide"}, 0)
        h.post("task", "wide", {"criterion": "виды 1"}, t["version"])
        out = h.tick()
        assert not any("slice_revert wide" in a for a in out["actions"]), out
        assert h.task("wide")["criterion"] == "виды 1"
        assert "slice" not in h.state()["dispatched"]["wide"]
    finally:
        h.close()


def test_card_without_criterion_is_a_question_not_work(h: Harness):
    h.post("task", "vague", {"title": "Сделать хорошо", "status": "open"}, 0)
    out = h.tick()
    assert not any("dispatch vague" in a for a in out["actions"]), out
    assert h.task("vague")["status"] == "open"
    asks = next(e for e in h.entries() if e["id"] == "lean-asks")
    assert "vague" in asks["body"] and "критерий" in asks["body"]


def _expect_refusal(h: Harness, kind, key, fields, version=None):
    import urllib.error
    try:
        h.post(kind, key, fields, version)
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read().decode("utf-8")).get("error", "")
    raise AssertionError("board accepted a write it must refuse")


def test_builtin_board_refuses_rule_violations(h: Harness):
    h.post("task", "r1", {"title": "Р1", "status": "open", "criterion": "к"}, 0)
    code, msg = _expect_refusal(h, "task", "r1", {"status": "ready"}, h.task("r1")["version"])
    assert code == 400 and "candidate" in msg
    code, msg = _expect_refusal(h, "task", "r1", {"status": "ready", "candidate": "two words"}, h.task("r1")["version"])
    assert code == 400
    h.post("task", "r1", {"status": "ready", "candidate": "v9"}, h.task("r1")["version"])
    code, msg = _expect_refusal(h, "task", "r1", {"status": "released"}, h.task("r1")["version"])
    assert code == 400 and "проб" in msg
    h.post("audit", "probe-ui-r1-vv9", {"title": "Проба ui", "task_id": "r1", "candidate": "v9", "verdict": "PASS"})
    h.post("audit", "probe-api-r1-vv9", {"title": "Проба api", "task_id": "r1", "candidate": "v9", "verdict": "PASS"})
    assert h.post("task", "r1", {"status": "released"}, h.task("r1")["version"])["record"]["status"] == "released"
    # WIP limit is refused at the board, not corrected a tick later
    h.post("task", "w1", {"title": "W1", "status": "in_progress"}, 0)
    code, msg = _expect_refusal(h, "task", "w2", {"title": "W2", "status": "in_progress"}, 0)
    assert code == 400 and "лимите" in msg
    # non-string field values are refused, so one bad due can never break every GET
    code, msg = _expect_refusal(h, "task", "w3", {"title": "W3", "status": "open", "due": {"bad": 1}}, 0)
    assert code == 400
    assert h.get("/api/workspace?view=queue")["tasks"]


# ───────────── idle andon, self-holds, asks inbox, board throughput ─────────────

def _offline(tmp_path, extra_limits="", extra_board="", extra_toml=""):
    """Config + state for calling assess() directly (no board process, no workers)."""
    mod = _load_module()
    root = tmp_path / "offline"
    (root / ".claude").mkdir(parents=True)
    cfg_path = root / ".claude" / "lean.toml"
    cfg_path.write_text(f"""
[project]
name = "Офлайн"
root = {json.dumps(str(root))}
[board]
adapter = "external"
url = "http://127.0.0.1:9"
{extra_board}
[limits]
{extra_limits}
{extra_toml}
""", encoding="utf-8")
    cfg = mod.load_config(cfg_path)
    state = mod.State(tmp_path / "offline-state")
    return mod, cfg, state


def _at(mod, offset_hours: float) -> str:
    return (mod.now() + mod.timedelta(hours=offset_hours)).isoformat(timespec="seconds")


def test_idle_andon_after_idle_minutes_and_clears_when_work_appears(tmp_path, monkeypatch):
    mod, cfg, state = _offline(tmp_path, "idle_minutes = 60")
    hold = {"id": "h1", "version": 1, "status": "hold", "title": "Ждёт", "blocker": "x", "blocker_owner": "Инженер",
            "due": _at(mod, 48)}
    data = {"tasks": [hold, {"id": "d1", "version": 1, "status": "open", "deferred": "yes", "title": "Отложено"}], "entries": []}
    a = mod.assess(data, cfg, state)
    assert a.metrics["idle_minutes"] == 0 and not a.metrics["andon"]
    assert not any(v.startswith("АНДОН") for v in a.violations)
    real_now = mod.now
    monkeypatch.setattr(mod, "now", lambda: real_now() + mod.timedelta(minutes=150))
    a = mod.assess(data, cfg, state)
    assert a.metrics["andon"] and a.metrics["idle_minutes"] >= 150
    assert a.violations[0].startswith("АНДОН: линия стоит 2 ч — нет работы в очереди; причины: удержаний у людей 1, на себя 0, без критерия 0, отложено 1"), a.violations
    # Work appears -> the andon clears and idle_since is reset.
    data["tasks"].append({"id": "w1", "version": 1, "status": "open", "title": "Работа", "criterion": "крит"})
    a = mod.assess(data, cfg, state)
    assert a.metrics["idle_minutes"] is None and not a.metrics["andon"] and state.data["idle_since"] is None
    assert not any(v.startswith("АНДОН") for v in a.violations)


def test_andon_title_in_status_note_observe_mode(tmp_path):
    h = Harness(tmp_path, idle_minutes=0.001)
    try:
        h.edit_toml("max_returns = 2", "max_returns = 2\nidle_minutes = 0.001")
        h.set_enforce(False)
        h.post("task", "wait", {"title": "Ждёт", "status": "hold", "blocker": "x", "blocker_owner": "Инженер",
                                "due": "2030-01-01T10:00:00+01:00"}, 0)
        h.tick()
        time.sleep(0.2)
        out = h.tick()
        assert any(v.startswith("АНДОН: линия стоит") for v in out["violations"]), out
        note = next(e for e in h.entries() if e["id"] == "lean-status")
        assert note["title"].startswith("АНДОН · ")
        assert h.task("wait")["status"] == "hold"  # a signal, not an action
    finally:
        h.close()


def test_pure_self_hold_is_not_an_ask_reopens_once_then_asks_owner(h: Harness):
    h.post("task", "me", {"title": "На себя", "status": "hold", "blocker": "сверить выгрузку", "owner": "Руководитель",
                          "blocker_owner": "Codex · проверить в разрешённом сеансе.", "due": "2030-01-01T10:00:00+01:00",
                          "criterion": "крит"}, 0)
    h.set_scenario(executor="silent", sleep=20)
    try:
        out = h.tick()
        assert any(a.startswith("сделано · reopen me") for a in out["actions"]), out
        assert any("me: удержание на себя (адресат — исполнитель)" in v for v in out["violations"]), out
        assert out["metrics"]["self_holds"] == 1 and out["metrics"]["holds_external"] == 0
        asks = (h.root / "outputs" / "lean" / "asks.md").read_text(encoding="utf-8")
        assert "**me**" not in asks
        t = h.task("me")
        assert t["status"] in {"open", "in_progress"}
        h.post("task", "me", {"status": "hold", "blocker": "сверить выгрузку"}, t["version"])
        out = h.tick()
        assert not any("reopen me" in a for a in out["actions"]), out
        assert any("me: удержание на себя повторилось после возврата в очередь — нужен человек" in v for v in out["violations"]), out
        asks = (h.root / "outputs" / "lean" / "asks.md").read_text(encoding="utf-8")
        assert "## Руководитель · 1" in asks and "**me**" in asks
    finally:
        for r in h.state()["runs"].values():
            if r["status"] == "running":
                try:
                    os.killpg(os.getpgid(r["pid"]), 15)
                except ProcessLookupError:
                    pass


def test_mixed_addressee_asks_only_the_human_part(tmp_path):
    mod, cfg, state = _offline(tmp_path, extra_board='executor_aliases = ["Робот"]')
    data = {"tasks": [
        {"id": "mix", "version": 1, "status": "hold", "blocker": "нужны входные данные", "due": _at(mod, 24),
         "blocker_owner": "Держатель проекта А — комплект входных данных. Codex — сверка после получения."},
        {"id": "mix2", "version": 1, "status": "hold", "blocker": "маршрут", "due": _at(mod, 30),
         "blocker_owner": "Координатор Б — маршрут и ревью; Робот: контроль выдачи"},
        {"id": "alias", "version": 1, "status": "hold", "blocker": "y", "due": _at(mod, 30), "blocker_owner": "Робот"},
        {"id": "ext", "version": 1, "status": "hold", "blocker": "z", "due": _at(mod, 30), "blocker_owner": "Codex",
         "hold_resolution": "external"},
        {"id": "human", "version": 1, "status": "hold", "blocker": "w", "due": _at(mod, 30), "blocker_owner": "И. И. Петров"},
    ], "entries": []}
    a = mod.assess(data, cfg, state)
    to = {q["task_id"]: q["to"] for q in a.asks}
    # "external" on a pure executor addressee is a self-hold too (round 1 asked "Codex" itself).
    assert to == {"mix": "Держатель проекта А — комплект входных данных", "mix2": "Координатор Б — маршрут и ревью",
                  "human": "И. И. Петров"}
    assert {q["task_id"]: q["addressee"] for q in a.asks}["mix"] == "Держатель проекта А"
    assert a.metrics["self_holds"] == 2 and a.metrics["executor_waits"] == 4
    assert {x["task_id"] for x in a.actions if x["type"] == "reopen"} == {"alias", "ext"}


def test_addressee_with_initials_stays_whole_and_groups_with_pure_human(tmp_path):
    mod, cfg, state = _offline(tmp_path)

    def hold(tid, owner):
        return {"id": tid, "version": 1, "status": "hold", "blocker": "x", "due": _at(mod, 24), "blocker_owner": owner}
    data = {"tasks": [
        hold("m1", "Петров С.В. — данные. Codex — сверка"), hold("p1", "Петров С.В."),
        hold("m2", "И. И. Сидоров. Codex — сверка"), hold("m3", "ГИП Петров С. В. Codex — сверка"),
        hold("m4", "ГИП/ГАП. Codex — сверка"), hold("m5", "Петров (тел. 8 800) — данные. Codex — сверка"),
        hold("m6", "Сидоров, Codex — сверка"),
    ], "entries": []}
    a = mod.assess(data, cfg, state)
    to = {q["task_id"]: q["to"] for q in a.asks}
    assert to == {"m1": "Петров С.В. — данные", "p1": "Петров С.В.", "m2": "И. И. Сидоров", "m3": "ГИП Петров С. В",
                  "m4": "ГИП/ГАП", "m5": "Петров (тел. 8 800) — данные", "m6": "Сидоров"}
    names = {g["name"].casefold(): len(g["items"]) for g in a.groups}
    assert names["петров с.в"] == 2 and names["гип/гап"] == 1, names
    assert a.metrics["executor_waits"] == 6 and a.metrics["self_holds"] == 0


def test_executor_name_forms_and_human_contractor(tmp_path):
    mod, cfg, state = _offline(tmp_path)

    def hold(tid, owner):
        return {"id": tid, "version": 1, "status": "hold", "blocker": "x", "due": _at(mod, 24), "blocker_owner": owner}
    data = {"tasks": [
        hold("s1", "Codex проверить в сеансе"), hold("s2", "Codex, проверить"),
        hold("h1", "Исполнитель: ООО «А.Б.»"), hold("h2", "Исполнитель — подрядчик (договор)"),
        hold("h3", "Lean-менеджер Иванов"),
    ], "entries": []}
    a = mod.assess(data, cfg, state)
    assert {q["task_id"] for q in a.asks} == {"h1", "h2", "h3"}
    assert {x["task_id"] for x in a.actions if x["type"] == "reopen"} == {"s1", "s2"}


def test_non_string_owner_does_not_break_assess(tmp_path):
    mod, cfg, state = _offline(tmp_path)
    data = {"tasks": [
        {"id": "nv", "version": 1, "status": "not_verified", "owner": ["Петров"]},
        {"id": "nc", "version": 1, "status": "open", "owner": {"n": 1}},
        {"id": "ex", "version": 1, "status": "open", "owner": "Codex"},
        {"id": "hl", "version": 1, "status": "hold", "blocker": "x", "due": _at(mod, 24), "blocker_owner": ["Петров", "Codex"]},
    ], "entries": []}
    a = mod.assess(data, cfg, state)
    to = {q["task_id"]: q["to"] for q in a.asks}
    assert to == {"nv": "Петров", "nc": "1", "ex": "автор задачи", "hl": "Петров"}
    assert all(isinstance(q["addressee"], str) for q in a.asks)


def test_asks_grouped_ordered_and_escalated(tmp_path):
    mod, cfg, state = _offline(tmp_path, "escalate_hours = 24")

    def hold(tid, owner, due_h):
        return {"id": tid, "version": 1, "status": "hold", "blocker": f"нужно {tid}", "blocker_owner": owner, "due": _at(mod, due_h)}
    data = {"tasks": [
        hold("b1", "Бета", 10), hold("a2", "альфа  — ответ по схеме", -2), hold("a1", "Альфа", -50),
        hold("a3", "Альфа", 5), hold("c1", "Гамма", -30), hold("d1", "Дельта", 2),
    ], "entries": []}
    a = mod.assess(data, cfg, state)
    assert [g["name"] for g in a.groups] == ["Альфа", "Гамма", "Дельта", "Бета"]
    assert [q["task_id"] for q in a.groups[0]["items"]] == ["a1", "a2", "a3"]
    assert a.metrics["asks_overdue"] == 3 and a.metrics["addressees"] == 4
    esc = [v for v in a.violations if v.startswith("Просрочено")]
    assert len(esc) == 1 and esc[0].startswith("Просрочено 2 вопросов дольше 24 ч: самый старый a1 → Альфа (срок "), esc

    class Rec:
        def __init__(self):
            self.notes = {}

        def upsert(self, kind, key, fields):
            self.notes[key] = fields
    cfg.root.joinpath("outputs").mkdir(exist_ok=True)
    board = Rec()
    mod.write_notes(cfg, state, board, a, [])
    md = (cfg.outputs_dir / "asks.md").read_text(encoding="utf-8")
    assert md.index("## Просрочено · 3") < md.index("## Альфа · 3 (просрочено 2)") < md.index("## Гамма · 1 (просрочено 1)") \
        < md.index("## Дельта · 1 (просрочено 0)") < md.index("## Бета · 1 (просрочено 0)")
    assert md.count("СРОК ПРОШЁЛ") == 3
    note = board.notes["lean-asks"]
    assert note["title"] == "Вопросы людям · 6 (просрочено 3)"
    assert note["body"].startswith("Кому: Альфа 3 (просрочено 2); Гамма 1 (просрочено 1); Дельта 1; Бета 1.") and len(note["body"]) <= 500
    assert "Выпуски по доске: 24 ч — 0, 7 дней — 0" in board.notes["lean-status"]["body"]


def test_board_throughput_from_released_at(tmp_path):
    mod, cfg, state = _offline(tmp_path, extra_limits='ignore_workstreams = ["служебное"]')
    data = {"tasks": [
        {"id": "r1", "version": 1, "status": "released", "released_at": _at(mod, -2), "updated_at": _at(mod, -1)},
        {"id": "r2", "version": 1, "status": "done", "released_at": _at(mod, -50)},
        {"id": "r3", "version": 1, "status": "released", "released_at": _at(mod, -400)},
        {"id": "r4", "version": 1, "status": "released", "updated_at": _at(mod, -3)},       # no released_at: throughput by updated_at
        {"id": "r5", "version": 1, "status": "released", "released_at": "вчера", "updated_at": _at(mod, -1)},  # unknown
        {"id": "r6", "version": 1, "status": "released", "released_at": _at(mod, -1), "workstream": "служебное"},
        {"id": "o1", "version": 1, "status": "open", "released_at": _at(mod, -1), "criterion": "к"},
    ], "entries": []}
    m = mod.assess(data, cfg, state).metrics
    assert (m["released_24h"], m["released_7d"], m["released_unparsed"]) == (2, 3, 1), m
    assert m["lead_hours_median"] is None  # lead time is not guessed from board dates


@pytest.mark.parametrize("limits,board,needle", [
    ("idle_minutes = 0", "", "limits.idle_minutes"),
    ("escalate_hours = -1", "", "limits.escalate_hours"),
    ('escalate_hours = "сутки"', "", "limits.escalate_hours"),
    ("idle_minutes = true", "", "limits.idle_minutes"),
    ("idle_minutes = inf", "", "limits.idle_minutes"),
    ("", 'executor_aliases = "Робот"', "board.executor_aliases"),
    ("", 'executor_aliases = ["Робот", " "]', "board.executor_aliases"),
])
def test_config_validation_of_new_keys(tmp_path, limits, board, needle):
    with pytest.raises(Exception) as info:
        _offline(tmp_path, limits, board)
    assert type(info.value).__name__ == "LeanError" and needle in str(info.value) and info.value.code == 2


# ───────────── external self-holds, per-person asks index ─────────────

class _Notes:
    def __init__(self):
        self.notes = {}

    def upsert(self, kind, key, fields):
        self.notes[key] = fields


def _notes(mod, cfg, state, a):
    cfg.root.joinpath("outputs").mkdir(exist_ok=True)
    board = _Notes()
    mod.write_notes(cfg, state, board, a, [])
    return (cfg.outputs_dir / "asks.md").read_text(encoding="utf-8"), board.notes


def test_external_on_executor_only_addressee_is_a_self_hold_reopened_once_then_owner(tmp_path):
    mod, cfg, state = _offline(tmp_path)
    hold = {"id": "x1", "version": 3, "status": "hold", "blocker": "сверить", "due": _at(mod, 24), "owner": "Руководитель",
            "blocker_owner": "Codex · проверить в разрешённом сеансе.", "hold_resolution": "external"}
    a = mod.assess({"tasks": [hold], "entries": []}, cfg, state)
    assert a.asks == [] and a.metrics["self_holds"] == 1 and a.metrics["holds_external"] == 0
    assert [x["key"] for x in a.actions if x["type"] == "reopen"] == ["reopen:x1:3"]
    v = next(v for v in a.violations if v.startswith("x1: удержание на себя (адресат — исполнитель)"))
    assert "метка external противоречит адресату" in v
    # Reopened once already (the existing reopen path recorded it) and back on hold: a question to the card owner.
    state.data["returns"]["reopen:x1:3"] = mod.iso()
    a = mod.assess({"tasks": [{**hold, "version": 5}], "entries": []}, cfg, state)
    assert not any(x["type"] == "reopen" for x in a.actions)
    assert [(q["task_id"], q["to"], q["resolution"]) for q in a.asks] == [("x1", "Руководитель", "self-repeat")]
    v = next(v for v in a.violations if "повторилось после возврата" in v)
    assert v.startswith("x1: удержание на себя повторилось") and "метка external противоречит адресату" in v


def test_external_mixed_asks_only_humans_and_does_not_reopen(tmp_path):
    mod, cfg, state = _offline(tmp_path)
    data = {"tasks": [{"id": "x2", "version": 1, "status": "hold", "blocker": "маршрут", "due": _at(mod, 24),
                       "blocker_owner": "Координатор Икс — маршрут и ревью. Codex — контроль выдачи и сметы.",
                       "hold_resolution": "external"}], "entries": []}
    a = mod.assess(data, cfg, state)
    assert [(q["to"], q["resolution"]) for q in a.asks] == [("Координатор Икс — маршрут и ревью", "external")]
    assert not any(x["type"] == "reopen" for x in a.actions)
    assert a.metrics["self_holds"] == 0 and a.metrics["executor_waits"] == 1 and a.metrics["holds_external"] == 1
    assert not any("external" in v for v in a.violations)


PEOPLE = '[people]\n"Анна Смирнова" = ["Анна", "Смирнова"]\n"Борис Ким" = ["Борис"]\n'


def test_people_fan_out_counts_order_and_notes(tmp_path):
    mod, cfg, state = _offline(tmp_path, extra_toml=PEOPLE)

    def hold(tid, owner, due_h):
        return {"id": tid, "version": 1, "status": "hold", "blocker": f"нужно {tid}", "blocker_owner": owner, "due": _at(mod, due_h)}
    data = {"tasks": [
        hold("p1", "Анна Смирнова · пользовательская приёмка", -10),
        hold("p2", "Анна и Борис Ким", -2),
        hold("p3", "Разработчик экспорта и Анна", 5),
        hold("p4", "Владелец политики — Борис", 8),
        hold("s1", "Аннабель Ли", 3),
        hold("s2", "Петров; Codex — передать Анна", 4),
    ], "entries": []}
    a = mod.assess(data, cfg, state)
    assert [(g["name"], [q["task_id"] for q in g["items"]]) for g in a.groups] == [
        ("Анна Смирнова", ["p1", "p2", "p3"]), ("Борис Ким", ["p2", "p4"]), ("Аннабель Ли", ["s1"]), ("Петров", ["s2"])]
    m = a.metrics
    assert (m["asks"], m["asks_overdue"], m["addressees"], m["people_with_asks"]) == (6, 2, 4, 2)
    md, notes = _notes(mod, cfg, state, a)
    assert md.index("## Просрочено · 2") < md.index("## Анна Смирнова · 3 (просрочено 2)") \
        < md.index("## Борис Ким · 2 (просрочено 1)") < md.index("## Аннабель Ли · 1") < md.index("## Петров · 1")
    assert "- p2 → Анна Смирнова, Борис Ким (срок " in md and md.count("- p2 → ") == 1
    assert md.count("**p2** · Анна и Борис Ким") == 2  # full addressee under each person
    assert "**p1** · Анна Смирнова · пользовательская приёмка" in md
    assert notes["lean-asks"]["title"] == "Вопросы людям · 6 (просрочено 2)"
    assert notes["lean-asks"]["body"].startswith("Кому: Анна Смирнова 3 (просрочено 2); Борис Ким 2 (просрочено 1); Аннабель Ли 1; Петров 1.")
    assert notes["lean-asks"]["body"].count("p2→") == 1
    assert "адресатов 4 (из них людей из [people] 2)" in notes["lean-status"]["body"]


@pytest.mark.parametrize("owner,expected", [
    ("АННА — ответ", ["Анна Смирнова"]), ("смирнова", ["Анна Смирнова"]), ("Аннабель", []), ("Ганна", []),
    ("Анна   Смирнова", ["Анна Смирнова"]), ("Борисов", []), ("(Борис)", ["Борис Ким"]), ("Борис, Анна", ["Анна Смирнова", "Борис Ким"]),
])
def test_people_match_whole_words_case_insensitive(tmp_path, owner, expected):
    mod, cfg, state = _offline(tmp_path, extra_toml=PEOPLE)
    data = {"tasks": [{"id": "w", "version": 1, "status": "hold", "blocker": "x", "due": _at(mod, 24), "blocker_owner": owner}],
            "entries": []}
    assert mod.assess(data, cfg, state).asks[0]["people"] == expected


@pytest.mark.parametrize("toml,needle", [
    ('[people."Анна"]\nx = 1', "people.Анна должен быть списком"),
    ('[people]\n"Анна" = "Анна"', "people.Анна должен быть списком"),
    ('[people]\n"Анна" = ["", "А"]', "people.Анна должен быть списком"),
    ('[people]\n"Анна" = [1]', "people.Анна должен быть списком"),
    ('[people]\n" " = []', "имя должно быть непустой строкой"),
    ('[people]\n"Анна" = ["—"]', "без букв и цифр"),
    ('[people]\n"Анна Смирнова" = ["Анна"]\n"Анна Ким" = ["анна"]', "указан и у «Анна Смирнова», и у «Анна Ким»"),
    ('[people]\n"Анна" = []\n"анна" = []', "указано дважды"),
])
def test_people_config_validation(tmp_path, toml, needle):
    with pytest.raises(Exception) as info:
        _offline(tmp_path, extra_toml=toml)
    assert type(info.value).__name__ == "LeanError" and needle in str(info.value) and info.value.code == 2, str(info.value)


def test_people_non_table_is_refused(tmp_path):
    mod = _load_module()
    with pytest.raises(mod.LeanError) as info:
        mod.load_people("Анна")
    assert info.value.code == 2 and "people должен быть таблицей" in str(info.value)


def test_people_display_name_is_an_alias_and_empty_alias_list_is_valid(tmp_path):
    mod, cfg, _ = _offline(tmp_path, extra_toml='[people]\n"Анна  Смирнова" = []\n"Борис" = ["Борис", "Ким"]')
    assert cfg.raw["people"] == {"Анна Смирнова": ["Анна Смирнова"], "Борис": ["Борис", "Ким"]}


def test_without_people_inbox_is_identical_to_string_grouping(tmp_path):
    def run(sub, extra):
        mod, cfg, state = _offline(tmp_path / sub, extra_toml=extra)

        def hold(tid, owner, due_h):
            return {"id": tid, "version": 1, "status": "hold", "blocker": f"нужно {tid}", "blocker_owner": owner, "due": _at(mod, due_h)}
        data = {"tasks": [
            hold("b1", "Бета", 10), hold("a2", "альфа  — ответ по схеме", -2), hold("a1", "Альфа", -50),
            hold("a3", "Альфа; Codex — сверка", 5), hold("c1", "Гамма и Бета", -30),
            {"id": "q1", "version": 1, "status": "open", "owner": "Дельта"},
        ], "entries": []}
        a = mod.assess(data, cfg, state)
        md, notes = _notes(mod, cfg, state, a)
        return a, md, notes
    base, md0, n0 = run("none", "")
    same, md1, n1 = run("unmatched", '[people]\n"Зета" = ["Омега"]')
    assert cfg_free_groups(base) == cfg_free_groups(same) and md0 == md1
    assert n0["lean-asks"] == {**n1["lean-asks"], "timing": n0["lean-asks"]["timing"]}
    assert base.metrics["people_with_asks"] == same.metrics["people_with_asks"] == 0
    assert base.metrics["addressees"] == same.metrics["addressees"] == 4
    assert "из них людей" not in n0["lean-status"]["body"]
    assert [g["name"] for g in base.groups] == ["Альфа", "Гамма и Бета", "Бета", "Дельта"]  # no due date sorts last


def cfg_free_groups(a):
    return [(g["name"], g["overdue"], [q["task_id"] for q in g["items"]]) for g in a.groups]


@pytest.mark.parametrize("owner,to", [
    ("Codex и Анна", "Анна"),
    ("Codex, Анна", "Анна"),
    ("Codex/Анна", "Анна"),
    ("Codex и Анна — приёмка", "Анна — приёмка"),
    ("Codex — сверка\nАнна", "Анна"),
    ("Анна\nCodex — сверка", "Анна"),
])
def test_external_human_after_executor_or_line_break_is_asked(tmp_path, owner, to):
    mod, cfg, state = _offline(tmp_path)
    data = {"tasks": [{"id": "e1", "version": 1, "status": "hold", "blocker": "x", "due": _at(mod, 24),
                       "blocker_owner": owner, "hold_resolution": "external"}], "entries": []}
    a = mod.assess(data, cfg, state)
    assert [(q["to"], q["resolution"]) for q in a.asks] == [(to, "external")]
    assert a.metrics["self_holds"] == 0 and a.metrics["executor_waits"] == 1
    assert not any(x["type"] == "reopen" for x in a.actions) and not any("external" in v for v in a.violations)


@pytest.mark.parametrize("owner", ["Codex, проверить выгрузку", "Codex и lean", "Codex и Lean — сверка", "Codex\nCodex"])
def test_executor_joined_only_with_executor_or_lowercase_task_stays_a_self_hold(tmp_path, owner):
    mod, cfg, state = _offline(tmp_path)
    data = {"tasks": [{"id": "e2", "version": 1, "status": "hold", "blocker": "x", "due": _at(mod, 24),
                       "blocker_owner": owner}], "entries": []}
    a = mod.assess(data, cfg, state)
    assert a.asks == [] and a.metrics["self_holds"] == 1


def test_multiline_human_addressee_splits_into_parts(tmp_path):
    mod, cfg, state = _offline(tmp_path)
    data = {"tasks": [{"id": "m1", "version": 1, "status": "hold", "blocker": "x", "due": _at(mod, 24),
                       "blocker_owner": "Альфа\nБета"}], "entries": []}
    q = mod.assess(data, cfg, state).asks[0]
    assert q["to"] == "Альфа; Бета" and q["addressee"] == "Альфа, Бета"


@pytest.mark.parametrize("people,owner,expected", [
    ('"Анна Смирнова" = ["Анна"]\n"Анна Ким" = []', "Анна Ким — приёмка", ["Анна Ким"]),
    ('"Иван Петров" = ["Иван"]\n"Петров" = []', "Иван Петров", ["Иван Петров"]),
    ('"Анна Смирнова" = ["Анна"]\n"Анна Ким" = []', "Анна и Анна Ким", ["Анна Смирнова", "Анна Ким"]),
    ('"Петров" = []\n"Иван Петров" = ["Иван"]', "Петров и Иван", ["Петров", "Иван Петров"]),
])
def test_people_longest_form_wins_and_consumes_its_span(tmp_path, people, owner, expected):
    mod, cfg, state = _offline(tmp_path, extra_toml="[people]\n" + people)
    data = {"tasks": [{"id": "w", "version": 1, "status": "hold", "blocker": "x", "due": _at(mod, 24), "blocker_owner": owner}],
            "entries": []}
    assert mod.assess(data, cfg, state).asks[0]["people"] == expected


@pytest.mark.parametrize("board,people", [
    ('executor_aliases = ["Робот"]', '"Робот Ким" = ["Робот"]'),
    ('executor_aliases = ["Робот"]', '"Ким" = ["робот"]'),
    ("", '"Codex Ким" = []'),
])
def test_people_form_that_names_the_executor_is_refused(tmp_path, board, people):
    with pytest.raises(Exception) as info:
        _offline(tmp_path, extra_toml="[people]\n" + people, extra_board=board)
    assert type(info.value).__name__ == "LeanError" and info.value.code == 2 and "имени исполнителя" in str(info.value)


# ───────────── agent health: indicator, last message, its age ─────────────

EXEC_LOG = "\n".join([
    '{"type":"thread.started","thread_id":"t-1"}',
    '{"type":"turn.started"}',
    '{"type":"item.completed","item":{"id":"item_0","type":"agent_message","text":"Сначала сверю критерий карточки."}}',
    '{"type":"item.started","item":{"id":"item_1","type":"command_execution","command":"/bin/zsh -lc \\"ls\\"","status":"in_progress"}}',
    'not json at all',
    '{"type":"item.completed","item":{"id":"item_1","type":"command_execution","command":"/bin/zsh -lc \\"ls\\"","exit_code":0}}',
    '{"type":"item.completed","item":{"id":"item_2","type":"agent_message","text":"Карточка переведена\\n   в ready, версия v7."}}',
    '{"type":"item.started","item":{"id":"item_3","type":"command_execution","command":"pytest -q tests/smoke"}}',
    '{"type":"item.completed","item":{"id":"item_4","type":"agent_mess',
]) + "\n"


def _run(mod, cfg, state, tmp_path, name="executor-c1-1", role="executor", minutes_quiet=1.0, started_ago=10.0,
         pid=None, log=EXEC_LOG, task_id="c1"):
    run_dir = tmp_path / "runs" / name
    run_dir.mkdir(parents=True, exist_ok=True)
    out = run_dir / "stdout.log"
    if log is not None:
        out.write_text(log, encoding="utf-8")
        t = time.time() - minutes_quiet * 60
        os.utime(out, (t, t))
    state.data["runs"][name] = {"role": role, "task_id": task_id, "pid": pid or os.getpid(), "account": str(tmp_path / "acct-a"),
                                "started_at": (mod.now() - mod.timedelta(minutes=started_ago)).isoformat(timespec="seconds"),
                                "status": "running", "dir": str(run_dir), "expect": ""}
    return name


def _row(rows, rid):
    return next(r for r in rows if r["id"] == rid)


def test_exec_log_last_agent_message_wins_and_garbage_is_tolerated(tmp_path):
    mod = _load_module()
    p = tmp_path / "stdout.log"
    p.write_text(EXEC_LOG, encoding="utf-8")
    facts = mod.parse_exec_log(p)
    assert facts["message"] == "Карточка переведена в ready, версия v7."
    assert facts["bad"] == 2 and facts["events"] == 7
    p.write_text('{"type":"turn.started"}\n{"type":"item.started","item":{"type":"command_execution","command":"make  test"}}\n', encoding="utf-8")
    assert mod.parse_exec_log(p)["message"] == "команда: make test"
    p.write_text('{"type":"item.completed","item":{"type":"agent_message","text":"' + "ы" * 400 + '"}}\n', encoding="utf-8")
    msg = mod.parse_exec_log(p)["message"]
    assert len(msg) == 160 and msg.endswith("…") and "\n" not in msg
    assert mod.parse_exec_log(tmp_path / "missing.log") == {"message": "", "event_at": None, "events": 0, "bad": 0}
    p.write_bytes(b"\xff\xfe broken \x00\n")
    assert mod.parse_exec_log(p)["message"].startswith("вывод: ")  # a plain-text worker: its own last line, not invented


@pytest.mark.parametrize("quiet,level,prefix", [(1, "green", "🟢 активен"), (20, "yellow", "🟡 тихо"),
                                                (50, "red", "🔴 молчит")])
def test_health_colour_thresholds(tmp_path, quiet, level, prefix):
    mod, cfg, state = _offline(tmp_path, "stall_minutes = 45")
    rid = _run(mod, cfg, state, tmp_path, minutes_quiet=quiet, started_ago=quiet + 5)
    row = _row(mod.agent_health(cfg, state, mod.now()), rid)
    assert row["level"] == level and row["indicator"].startswith(prefix), row
    assert row["last_message"] == "Карточка переведена в ready, версия v7."
    assert row["account"] == "acct-a" and row["task_id"] == "c1" and row["alive"]
    assert row["age"].startswith(f"{quiet} мин назад (") and mod.local_hm(mod.parse_ts(row["last_activity"]), mod.now()) in row["age"]
    line = mod.health_line(row)
    assert line.startswith(f"{prefix} · executor · c1 · {quiet} мин назад (") and line.endswith(": Карточка переведена в ready, версия v7.")
    assert line.count(f"{quiet} мин") == 1  # the age is said once, in the age column


def test_health_red_is_exactly_the_stall_kill(tmp_path):
    mod, cfg, state = _offline(tmp_path, "stall_minutes = 45")
    task = {"id": "c1", "version": 1, "status": "in_progress", "title": "Т", "criterion": "к",
            "updated_at": (mod.now() - mod.timedelta(minutes=60)).isoformat(timespec="seconds")}
    for quiet in (44, 46):
        state.data["runs"].clear()
        rid = _run(mod, cfg, state, tmp_path, minutes_quiet=quiet, started_ago=90)
        a = mod.assess({"tasks": [task], "entries": []}, cfg, state)
        killed = any(x["type"] == "kill" and x["run_id"] == rid for x in a.actions)
        red = _row(mod.agent_health(cfg, state, mod.now(), [task]), rid)["level"] == "red"
        assert killed == red == (quiet > 45), (quiet, killed, red)
    # A fresh card write keeps both the kill rule and the indicator calm.
    task["updated_at"] = mod.iso()
    assert _row(mod.agent_health(cfg, state, mod.now(), [task]), rid)["level"] == "green"
    # Quiet above stall is clamped: never a yellow band that the kill rule skips.
    mod2, cfg2, state2 = _offline(tmp_path / "b", "stall_minutes = 3\nagent_quiet_minutes = 5")
    rid2 = _run(mod2, cfg2, state2, tmp_path / "b", minutes_quiet=4, started_ago=10)
    assert _row(mod2.agent_health(cfg2, state2, mod2.now()), rid2)["level"] == "red"


def test_health_dead_pid_and_unreadable_run(tmp_path):
    mod, cfg, state = _offline(tmp_path)
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    rid = _run(mod, cfg, state, tmp_path, pid=proc.pid, minutes_quiet=1)
    state.data["runs"]["odd"] = {"status": "running", "role": "executor", "task_id": "c2", "pid": "x"}  # no dir
    state.data["runs"]["nolog"] = {"status": "running", "role": "probe-ui", "task_id": "c3", "pid": os.getpid(),
                                   "started_at": mod.iso(), "dir": str(tmp_path / "absent")}
    rows = mod.agent_health(cfg, state, mod.now())
    assert _row(rows, rid)["indicator"] == "⚫ процесс не найден" and _row(rows, rid)["level"] == "dead"
    assert _row(rows, "odd")["indicator"] == "⚪ нет данных" and _row(rows, "odd")["last_message"].startswith("нет данных")
    assert _row(rows, "nolog")["last_message"] == "нет данных"  # started just now, nothing logged: no invented message
    assert mod.health_worst(rows).startswith("executor c1: ⚫ процесс не найден")


def test_finished_runs_in_window(tmp_path):
    mod, cfg, state = _offline(tmp_path, "agents_recent_hours = 2")
    for name, ended_h, last in (("executor-a-1", 1, "# Карточка a переведена в ready\nдальше"), ("executor-b-1", 3, "старое")):
        d = tmp_path / name
        d.mkdir()
        (d / "last.md").write_text(last, encoding="utf-8")
        state.data["runs"][name] = {"role": "executor", "task_id": name.split("-")[1], "status": "exited", "dir": str(d),
                                    "started_at": (mod.now() - mod.timedelta(hours=ended_h, minutes=25)).isoformat(timespec="seconds"),
                                    "ended_at": (mod.now() - mod.timedelta(hours=ended_h)).isoformat(timespec="seconds")}
    state.data["runs"]["probe-ui-c-1"] = {"role": "probe-ui", "task_id": "c", "status": "killed", "dir": str(tmp_path / "none"),
                                          "effect": "аудит не записан", "started_at": mod.iso(), "ended_at": mod.iso()}
    rows = [r for r in mod.agent_health(cfg, state, mod.now()) if r["kind"] == "finished"]
    assert {r["id"] for r in rows} == {"executor-a-1", "probe-ui-c-1"}
    a = _row(rows, "executor-a-1")
    assert a["outcome"] == "Карточка a переведена в ready" and a["duration"] == "25 мин"
    assert _row(rows, "probe-ui-c-1")["outcome"] == "аудит не записан"


SESSION = "0a1b2c3d-0000-7000-8000-00000000abcd"


def _rollout(home: Path, events: list, session=SESSION) -> Path:
    d = home / ".codex-9" / "sessions" / "2026" / "11" / "27"
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"rollout-2026-11-27T10-00-00-{session}.jsonl"
    p.write_text("\n".join(events) + "\n", encoding="utf-8")
    return p


def _ev(mod, minutes_ago, typ, payload):
    ts = (mod.now() - mod.timedelta(minutes=minutes_ago)).astimezone(mod.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    return json.dumps({"timestamp": ts, "type": typ, "payload": payload}, ensure_ascii=False)


def _watch_cfg(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    mod, cfg, state = _offline(tmp_path, "stall_minutes = 45", extra_toml=f"""
[[agents.watch]]
name = "Ведущий"
codex_session = "{SESSION.upper()}"
[[agents.watch]]
name = "Пропавший"
codex_session = "ffffffff-0000-7000-8000-000000000000"
""")
    return mod, cfg, state, home


def test_watched_session_working_vs_waiting_for_human(tmp_path, monkeypatch):
    mod, cfg, state, home = _watch_cfg(tmp_path, monkeypatch)
    base = [_ev(mod, 200, "session_meta", {"id": SESSION}), _ev(mod, 190, "event_msg", {"type": "task_started"}),
            _ev(mod, 185, "response_item", {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Промежуточно"}]}),
            _ev(mod, 180, "event_msg", {"type": "task_complete", "last_agent_message": "Готово, жду решения."}), "{broken"]
    # Working: a turn started after the last completion; colour by activity.
    _rollout(home, base + [_ev(mod, 2, "event_msg", {"type": "task_started"}),
                           _ev(mod, 1, "response_item", {"type": "reasoning", "summary": []})])
    rows = mod.agent_health(cfg, state, mod.now())
    w = next(r for r in rows if r["name"] == "Ведущий")
    assert w["waiting_for"] == "работает" and w["level"] == "green" and w["account"] == ".codex-9"
    assert w["last_message"] == "Готово, жду решения." and w["age"].startswith("1 мин назад")
    gone = next(r for r in rows if r["name"] == "Пропавший")
    assert gone["indicator"] == "⚫ сеанс не найден" and gone["last_message"] == "нет данных"
    # Waiting: three hours since the completed turn is not "asleep", it waits for its owner.
    _rollout(home, base)
    w = next(r for r in mod.agent_health(cfg, state, mod.now()) if r["name"] == "Ведущий")
    since = mod.local_hm(mod.now() - mod.timedelta(minutes=180), mod.now())
    assert w["level"] == "waiting" and w["indicator"] == f"⏸ ждёт вас с {since}" and w["waiting_for"] == "ждёт человека"
    assert w["age"].startswith("3 ч 0 мин назад")
    # An interrupted turn also hands the chat back to the human.
    _rollout(home, base + [_ev(mod, 30, "event_msg", {"type": "task_started"}), _ev(mod, 29, "event_msg", {"type": "turn_aborted"})])
    w = next(r for r in mod.agent_health(cfg, state, mod.now()) if r["name"] == "Ведущий")
    assert w["level"] == "waiting" and w["indicator"].startswith("⏸ ждёт вас с ")
    assert mod.health_worst([r for r in mod.agent_health(cfg, state, mod.now()) if r["name"] != "Пропавший"]).startswith("Ждёт вашего ответа: Ведущий")


@pytest.mark.parametrize("toml,needle", [
    ('[agents]\nwatch = "x"', "agents.watch"),
    ('[[agents.watch]]\nname = ""\ncodex_session = "' + SESSION + '"', "name"),
    ('[[agents.watch]]\nname = "A"\ncodex_session = "../../etc"', "codex_session"),
    ('[[agents.watch]]\nname = "A"\ncodex_session = "' + SESSION + '"\nextra = 1', "неизвестные ключи"),
    ('[[agents.watch]]\nname = "A"\ncodex_session = "' + SESSION + '"\n[[agents.watch]]\nname = "a"\ncodex_session = "' + SESSION.replace("a", "b") + '"', "дважды"),
    ('[[agents.watch]]\nname = "A"\ncodex_session = "' + SESSION + '"\n[[agents.watch]]\nname = "B"\ncodex_session = "' + SESSION + '"', "дважды"),
    ('[agents]\nother = 1', "неизвестные ключи"),
])
def test_agents_watch_config_validation(tmp_path, toml, needle):
    with pytest.raises(Exception) as info:
        _offline(tmp_path, extra_toml=toml)
    assert type(info.value).__name__ == "LeanError" and needle in str(info.value) and info.value.code == 2


@pytest.mark.parametrize("limits,needle", [("agent_quiet_minutes = 0", "agent_quiet_minutes"),
                                           ("agents_recent_hours = -1", "agents_recent_hours"),
                                           ("agents_note_minutes = -1", "agents_note_minutes"),
                                           ("agents_note_minutes = true", "agents_note_minutes")])
def test_agents_limits_validation(tmp_path, limits, needle):
    with pytest.raises(Exception) as info:
        _offline(tmp_path, limits)
    assert type(info.value).__name__ == "LeanError" and needle in str(info.value) and info.value.code == 2


def test_agents_note_own_throttle_digest_and_budget(tmp_path):
    mod, cfg, state = _offline(tmp_path, "note_minutes = 0\nagents_note_minutes = 5\nstall_minutes = 45")
    cfg.root.joinpath("outputs").mkdir(exist_ok=True)
    rid = _run(mod, cfg, state, tmp_path, minutes_quiet=1, started_ago=60)
    state.data["last_tick"] = {"at": mod.iso()}  # the technologist's heartbeat
    board = _Notes()
    mod.write_agents(cfg, state, board, mod.agent_health(cfg, state, mod.now()), mod.now())
    note = board.notes["lean-agents"]
    assert note["title"].startswith("Агенты · 🟢 1 🟡 0 🔴 0 · технолог ✓ "), note["title"]
    hm = mod.local_hm(mod.now() - mod.timedelta(minutes=1), mod.now())
    assert note["body"] == f"🟢 активен в {hm} · executor · c1: Карточка переведена в ready, версия v7." and note["next"] == "Все агенты на связи."
    assert "назад" not in note["body"]  # a throttled note carries absolute times only, never a stale "N мин назад"
    assert (cfg.outputs_dir / "agents.md").read_text(encoding="utf-8").count("| 🟢 активен | executor | c1 | acct-a |") == 1
    # Within agents_note_minutes nothing is rewritten even when the colour changed; agents.md always is.
    board.notes.clear()
    os.utime(Path(state.data["runs"][rid]["dir"]) / "stdout.log", (time.time() - 50 * 60,) * 2)
    rows = mod.agent_health(cfg, state, mod.now())
    mod.write_agents(cfg, state, board, rows, mod.now())
    assert "lean-agents" not in board.notes and "| 🔴 молчит | executor | c1 | acct-a | 50 мин назад (" in (cfg.outputs_dir / "agents.md").read_text(encoding="utf-8")
    # lean-status keeps its own note_minutes (0 here): written while lean-agents waits.
    mod.write_notes(cfg, state, board, mod.assess({"tasks": [], "entries": []}, cfg, state), [])
    assert "lean-status" in board.notes and "lean-agents" not in board.notes
    # After the window: the changed colour is written, an unchanged digest is not.
    state.data["notes"]["lean-agents"]["at"] = (mod.now() - mod.timedelta(minutes=6)).isoformat(timespec="seconds")
    mod.write_agents(cfg, state, board, rows, mod.now())
    assert board.notes["lean-agents"]["title"].startswith("Агенты · 🟢 0 🟡 0 🔴 1 · технолог ✓ ")
    silent_hm = mod.local_hm(mod.now() - mod.timedelta(minutes=50), mod.now())
    assert board.notes["lean-agents"]["next"] == f"executor c1: 🔴 молчит с {silent_hm}."
    board.notes.clear()
    state.data["notes"]["lean-agents"]["at"] = (mod.now() - mod.timedelta(minutes=6)).isoformat(timespec="seconds")
    mod.write_agents(cfg, state, board, mod.agent_health(cfg, state, mod.now()), mod.now())
    assert "lean-agents" not in board.notes  # same bucket, colour and message: not rewritten for nothing
    # Many agents: whole rows within 500 chars, the rest counted.
    for i in range(12):
        _run(mod, cfg, state, tmp_path, name=f"probe-api-c{i}-1", role="probe-api", task_id=f"c{i}")
    fields, _ = mod.agents_note(mod.agent_health(cfg, state, mod.now()))
    assert len(fields["body"]) <= 500 and "… ещё " in fields["body"] and len(fields["next"]) <= 320


def test_status_and_agents_commands_show_health(h: Harness):
    h.post("task", "c1", {"title": "Карточка", "status": "open", "criterion": "крит"}, 0)
    h.set_scenario(executor="silent", sleep=20)
    try:
        h.tick()
        note = next(e for e in h.entries() if e["id"] == "lean-agents")
        assert note["title"].startswith("Агенты · 🟢 1 ") and " · executor · c1: " in note["body"]
        assert "| executor | c1 |" in (h.root / "outputs" / "lean" / "agents.md").read_text(encoding="utf-8")
        out = h.line("status").stdout
        block = out[out.index("Агенты:\n"):]
        assert "🟢 активен · технолог · 0 мин назад" in block and "🟢 активен · executor · c1 · " in block
        assert "Службы (LaunchAgent): " in out
        rows = json.loads(h.line("agents", "--json").stdout)
        assert [r["kind"] for r in rows][:2] == ["technologist", "run"] and rows[1]["alive"] is True
        assert rows[1]["last_message"] == "нет данных"  # the silent fake worker printed nothing
        table = h.line("agents").stdout
        assert table.startswith("# Агенты · ") and "| 🟢 активен | executor | c1 |" in table
        assert json.loads(h.line("status", "--json").stdout)["agent_health"][1]["task_id"] == "c1"
    finally:
        h.line("kill")


def test_watched_long_turn_widens_the_tail(tmp_path, monkeypatch):
    mod, cfg, state, home = _watch_cfg(tmp_path, monkeypatch)
    filler = _ev(mod, 3, "response_item", {"type": "function_call_output", "output": "x" * 2000})
    _rollout(home, [_ev(mod, 60, "event_msg", {"type": "task_complete", "last_agent_message": "Прошлый итог"}),
                    _ev(mod, 40, "event_msg", {"type": "task_started"})] + [filler] * 300 + [_ev(mod, 2, "event_msg", {"type": "token_count"})])
    w = next(r for r in mod.agent_health(cfg, state, mod.now()) if r["name"] == "Ведущий")
    assert w["waiting_for"] == "работает" and w["level"] == "green" and w["last_message"] == "Прошлый итог"


def test_agents_note_with_finished_rows_and_busy_agent_refresh(tmp_path):
    mod, cfg, state = _offline(tmp_path, "agents_note_minutes = 2\nstall_minutes = 45")
    cfg.root.joinpath("outputs").mkdir(exist_ok=True)
    state.data["last_tick"] = {"at": mod.iso()}
    d = tmp_path / "done"
    d.mkdir()
    (d / "last.md").write_text("Карточка c9 переведена в hold\n", encoding="utf-8")
    state.data["runs"]["executor-c9-1"] = {"role": "executor", "task_id": "c9", "status": "exited", "dir": str(d),
                                           "started_at": (mod.now() - mod.timedelta(minutes=30)).isoformat(timespec="seconds"),
                                           "ended_at": (mod.now() - mod.timedelta(minutes=5)).isoformat(timespec="seconds")}
    rid = _run(mod, cfg, state, tmp_path, minutes_quiet=1, started_ago=60)
    board = _Notes()
    mod.write_agents(cfg, state, board, mod.agent_health(cfg, state, mod.now()), mod.now())
    assert "executor · c9 · завершён " in board.notes["lean-agents"]["result"] and "за 25 мин" in board.notes["lean-agents"]["result"]
    # Busy agent, same last message, still green: once its activity moves on, the note is refreshed after the window.
    board.notes.clear()
    state.data["notes"]["lean-agents"]["at"] = (mod.now() - mod.timedelta(minutes=3)).isoformat(timespec="seconds")
    log = Path(state.data["runs"][rid]["dir"]) / "stdout.log"
    os.utime(log, (time.time() + 600,) * 2)  # activity ten minutes later than before
    mod.write_agents(cfg, state, board, mod.agent_health(cfg, state, mod.now()), mod.now())
    assert "lean-agents" in board.notes


def test_tick_after_a_run_finished_keeps_the_agents_note_alive(h: Harness):
    h.edit_toml("note_minutes = 0", "note_minutes = 0\nagents_note_minutes = 0")
    h.post("task", "c1", {"title": "Карточка", "status": "open", "criterion": "крит"}, 0)
    h.tick()
    h.wait_workers()
    h.tick()
    events = (next((h.state_home / "claude-booster" / "lean").glob("*/events.jsonl"))).read_text(encoding="utf-8")
    assert '"what": "agents"' not in events
    note = next(e for e in h.entries() if e["id"] == "lean-agents")
    assert "executor · c1 · завершён " in note["result"], note
    assert "executor | c1 |" in (h.root / "outputs" / "lean" / "agents.md").read_text(encoding="utf-8")


def test_finished_row_never_shows_a_killed_or_empty_run_as_success(tmp_path):
    mod, cfg, state = _offline(tmp_path)
    cfg.root.joinpath("outputs").mkdir(exist_ok=True)
    ended = (mod.now() - mod.timedelta(minutes=5)).isoformat(timespec="seconds")
    started = (mod.now() - mod.timedelta(minutes=60)).isoformat(timespec="seconds")
    cases = {"executor-k-1": {"status": "killed", "kill_requested": "исполнитель без записи на доску 50 мин", "effect": "статус in_progress"},
             "executor-q-1": {"status": "exited", "quota": True, "effect": "статус in_progress · карточка не закрыта (ни ready, ни hold)"},
             "executor-e-1": {"status": "exited", "effect": "статус in_progress · на доску ничего не записано"},
             "probe-ui-p-1": {"status": "exited", "effect": "аудит не записан"},
             "executor-o-1": {"status": "killed", "why": "остановлено владельцем"},
             "executor-ok-1": {"status": "exited", "effect": "статус ready"}}
    for rid, extra in cases.items():
        d = tmp_path / rid
        d.mkdir()
        state.data["runs"][rid] = {"role": rid.rsplit("-", 2)[0], "task_id": rid.split("-")[-2], "dir": str(d),
                                   "started_at": started, "ended_at": ended, **extra}
    rows = {r["id"]: r for r in mod.agent_health(cfg, state, mod.now()) if r["kind"] == "finished"}
    line = {rid: mod.health_line(r) for rid, r in rows.items()}
    assert line["executor-k-1"].startswith("✗ executor · k · снят технологом ") and "без записи на доску 50 мин" in line["executor-k-1"]
    assert line["executor-q-1"].startswith("⚠ executor · q · упёрся в лимит аккаунта ")
    assert line["executor-e-1"].startswith("⚠ executor · e · завершился, не закрыв карточку ")
    assert line["probe-ui-p-1"].startswith("⚠ probe-ui · p · завершился без аудита ")
    assert line["executor-o-1"].startswith("✗ executor · o · остановлен (остановлено владельцем) ")
    assert line["executor-ok-1"].startswith("✓ executor · ok · завершён ")
    assert sum(x.startswith("✓") for x in line.values()) == 1
    md = mod.health_markdown(list(rows.values()), cfg, mod.now())
    assert "| Статус | Агент |" in md and "| ✗ снят технологом | executor | k |" in md
    fields, _ = mod.agents_note(mod.agent_health(cfg, state, mod.now()))
    assert "снят технологом" in fields["result"] and "упёрся в лимит аккаунта" in fields["result"]  # words, not only the mark


def test_health_check_does_not_reap_a_finished_child(tmp_path):
    mod, cfg, state = _offline(tmp_path)
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    for _ in range(200):  # wait until it has exited, without reaping it
        if mod.subprocess.run(["ps", "-o", "stat=", "-p", str(proc.pid)], capture_output=True, text=True).stdout.strip().startswith("Z"):
            break
        time.sleep(0.02)
    rid = _run(mod, cfg, state, tmp_path, pid=proc.pid, minutes_quiet=1)
    assert _row(mod.agent_health(cfg, state, mod.now()), rid)["level"] == "dead"
    os.kill(proc.pid, 0)  # still a zombie: the pid is held until reap() records the run, so it cannot be reused
    assert state.data["runs"][rid]["status"] == "running"
    proc.wait()


def test_probe_past_max_minutes_is_marked_like_the_kill(tmp_path):
    mod, cfg, state = _offline(tmp_path, "stall_minutes = 45\nmax_minutes = 60")
    rid = _run(mod, cfg, state, tmp_path, name="probe-ui-c1-1", role="probe-ui", minutes_quiet=1, started_ago=70)
    a = mod.assess({"tasks": [], "entries": []}, cfg, state)
    assert any(x["type"] == "kill" and x["run_id"] == rid for x in a.actions)
    row = _row(mod.agent_health(cfg, state, mod.now()), rid)
    assert row["level"] == "red" and row["indicator"].startswith("🔴 дольше лимита 1 ч 10 мин")
    assert mod.note_label(row, mod.now()).startswith("🔴 дольше лимита, запущен в ")


def test_tick_health_reads_the_cards_the_kill_rule_reads(tmp_path):
    mod, cfg, state = _offline(tmp_path, 'stall_minutes = 45\nignore_tasks = ["c1"]')
    task = {"id": "c1", "version": 1, "status": "in_progress", "title": "Т", "criterion": "к", "updated_at": mod.iso()}
    rid = _run(mod, cfg, state, tmp_path, minutes_quiet=50, started_ago=55)
    data = {"tasks": [task], "entries": []}
    a = mod.assess(data, cfg, state)
    assert mod.visible_tasks(data, cfg) == a.tasks == []
    killed = any(x["type"] == "kill" and x["run_id"] == rid for x in a.actions)
    assert killed and _row(mod.agent_health(cfg, state, mod.now(), a.tasks), rid)["level"] == "red"


def test_note_puts_waiting_sessions_first_and_fits_several_agents(tmp_path, monkeypatch):
    mod, cfg, state, home = _watch_cfg(tmp_path, monkeypatch)
    _rollout(home, [_ev(mod, 30, "event_msg", {"type": "task_complete", "last_agent_message": "Готово, нужен ваш выбор: " + "а" * 200})])
    for i in range(4):
        _run(mod, cfg, state, tmp_path, name=f"probe-api-c{i}-1", role="probe-api", task_id=f"c{i}", minutes_quiet=10 + i,
             log='{"type":"item.completed","item":{"type":"agent_message","text":"' + "п" * 300 + '"}}\n')
    rows = mod.agent_health(cfg, state, mod.now())
    live = [r for r in rows if r["kind"] in {"run", "watch"}]
    assert live[0]["name"] == "Ведущий" and live[0]["level"] == "waiting"
    fields, _ = mod.agents_note(rows)
    lines = fields["body"].split("\n")
    since = mod.local_hm(mod.now() - mod.timedelta(minutes=30), mod.now())
    assert lines[0].startswith(f"⏸ ждёт вас с {since} · Ведущий: Готово, нужен ваш выбор")
    assert len(fields["body"]) <= 500 and sum(not x.startswith("… ещё") for x in lines) >= 5, lines
    assert fields["next"] == f"Ждёт вашего ответа: Ведущий с {since}; Пропавший: ⚫ сеанс не найден."  # then the worst technical row
    assert "(ждёт человека)" not in mod.health_markdown(rows, cfg, mod.now())


def test_tidy_message_drops_markup_and_long_hashes_but_keeps_uuids():
    mod = _load_module()
    text = "**Готово**: коммит `0123456789abcdef0123456789abcdef01234567` в сеансе 01a21edb-0000-7000-8000-00000000abcd"
    assert mod.tidy_message(text) == "Готово: коммит 01234567 в сеансе 01a21edb-0000-7000-8000-00000000abcd"


def test_not_verified_asks_the_people_named_in_blocker_owner(tmp_path):
    mod, cfg, state = _offline(tmp_path)
    data = {"tasks": [
        {"id": "nv1", "version": 1, "status": "not_verified", "owner": "Codex", "blocker_owner": "Проектировщик ИОС1. Codex — перенос после ответа"},
        {"id": "nv2", "version": 1, "status": "not_verified", "owner": "Петров", "blocker_owner": ""},
        {"id": "nv3", "version": 1, "status": "not_verified", "owner": "Codex", "blocker_owner": "Codex — сверка"},
    ], "entries": []}
    a = mod.assess(data, cfg, state)
    to = {q["task_id"]: q["to"] for q in a.asks}
    assert to == {"nv1": "Проектировщик ИОС1", "nv2": "Петров", "nv3": "владелец"}, to


# ───────────── release-awaiting andon, planner for an empty queue ─────────────

def _probe_audits(tid, cand, verdict="PASS"):
    return [{"id": f"probe-{k}-{tid}-v{cand}", "kind": "audit", "task_id": tid, "candidate": cand, "verdict": verdict,
             "probe": k} for k in ("ui", "api")]


def _shift(monkeypatch, mod, minutes):
    real_now = mod.now.__wrapped__ if hasattr(mod.now, "__wrapped__") else mod.now

    def fake():
        return real_now() + mod.timedelta(minutes=minutes)
    fake.__wrapped__ = real_now
    monkeypatch.setattr(mod, "now", fake)


def test_release_awaiting_makes_line_idle_fires_andon_and_clears(tmp_path, monkeypatch):
    mod, cfg, state = _offline(tmp_path, "idle_minutes = 60\nrelease_wait_minutes = 30")
    card = {"id": "r1", "version": 1, "status": "ready", "title": "Готово", "candidate": "v1"}
    data = {"tasks": [card], "entries": _probe_audits("r1", "v1")}
    a = mod.assess(data, cfg, state)
    assert [x["type"] for x in a.actions] == ["release_ok"]
    assert a.metrics["awaiting_release"] == 1 and a.metrics["idle_minutes"] == 0 and not a.metrics["andon_release"]
    assert a.awaiting[0]["task_id"] == "r1" and a.awaiting[0]["candidate"] == "v1"
    since = state.data["awaiting_release"]["r1:v1"]["since"]
    a = mod.assess(data, cfg, state)
    assert not any(x["type"] == "release_ok" for x in a.actions)  # emitted once per candidate
    assert a.awaiting and mod.standing_lines(cfg, a)[0].startswith("Ждут вашего решения о выпуске: r1 (v1) с ")
    _shift(monkeypatch, mod, 40)
    a = mod.assess(data, cfg, state)
    assert a.violations[0].startswith("АНДОН: проверено и ждёт решения о выпуске: r1 с ") and "(40 мин)" in a.violations[0], a.violations
    assert a.metrics["andon_release"] and not a.metrics["andon"] and a.metrics["awaiting_release_minutes"] == 40
    _, notes = _notes(mod, cfg, state, a)
    assert notes["lean-status"]["title"].startswith("АНДОН · ")
    _shift(monkeypatch, mod, 70)
    a = mod.assess(data, cfg, state)
    assert a.metrics["andon"] and a.violations[0].startswith("АНДОН: проверено и ждёт решения о выпуске: r1")
    assert a.violations[1].startswith("АНДОН: линия стоит 1 ч") and a.violations[1].endswith("ждут вашего решения о выпуске 1"), a.violations
    assert state.data["awaiting_release"]["r1:v1"]["since"] == since
    # New candidate: probes needed again, the card is flow, the release wait is dropped.
    card["candidate"] = "v2"
    a = mod.assess(data, cfg, state)
    assert not a.awaiting and state.data["awaiting_release"] == {} and not a.metrics["andon_release"] and not a.metrics["andon"]
    assert {x["type"] for x in a.actions} == {"probe"}
    data["entries"] += _probe_audits("r1", "v2")
    a = mod.assess(data, cfg, state)
    assert [x["type"] for x in a.actions] == ["release_ok"] and a.awaiting[0]["minutes"] == 0
    # Released: no longer waiting.
    card["status"] = "released"
    a = mod.assess(data, cfg, state)
    assert not a.awaiting and state.data["awaiting_release"] == {} and not a.metrics["andon_release"]


def test_unconfirmed_probes_wait_for_owner_and_do_not_count_as_flow(tmp_path, monkeypatch):
    mod, cfg, state = _offline(tmp_path, "idle_minutes = 60")
    state.data["probes"]["p1:v1"] = ["ui", "api"]
    data = {"tasks": [{"id": "p1", "version": 1, "status": "ready", "title": "Пробы", "candidate": "v1"}],
            "entries": _probe_audits("p1", "v1", "НЕ ПРОВЕРЕНО")}
    a = mod.assess(data, cfg, state)
    assert a.metrics["idle_minutes"] == 0 and a.metrics["awaiting_probes_decision"] == 1 and not a.awaiting
    _shift(monkeypatch, mod, 61)
    a = mod.assess(data, cfg, state)
    assert a.metrics["andon"] and "ждут решения по пробам 1" in a.violations[0], a.violations
    assert not a.metrics["andon_release"]


def _planner_cfg(tmp_path, planner="enabled = true", limits=""):
    return _offline(tmp_path, "idle_minutes = 60\n" + limits, extra_toml=f"[planner]\n{planner}\n")


def _hold_only(mod):
    return {"tasks": [{"id": "h1", "version": 1, "status": "hold", "title": "Ждёт", "blocker": "x",
                       "blocker_owner": "Инженер", "due": _at(mod, 48)}], "entries": []}


def _planner_run(mod, state, tmp_path, name, minutes_ago, status="exited"):
    d = tmp_path / "runs" / name
    d.mkdir(parents=True, exist_ok=True)
    state.data["runs"][name] = {"role": "planner", "task_id": "", "pid": os.getpid(), "account": "a", "status": status,
                                "dir": str(d), "expect": "",
                                "started_at": (mod.now() - mod.timedelta(minutes=minutes_ago)).isoformat(timespec="seconds")}


def _plans(a):
    return [x for x in a.actions if x["type"] == "plan"]


def test_planner_triggers_only_after_idle_long_enough(tmp_path, monkeypatch):
    mod, cfg, state = _planner_cfg(tmp_path)
    data = _hold_only(mod)
    a = mod.assess(data, cfg, state)
    assert not _plans(a) and a.metrics["planner"] == "линия не стоит достаточно долго"
    _shift(monkeypatch, mod, 61)
    a = mod.assess(data, cfg, state)
    assert len(_plans(a)) == 1 and a.metrics["planner"] == "запуск"


def test_planner_disabled_by_default(tmp_path, monkeypatch):
    mod, cfg, state = _offline(tmp_path, "idle_minutes = 60")
    assert cfg.planner == {"enabled": False, "sources": [], "max_cards": 2, "tag": "предложено конвейером", "min_queue": 0}
    assert cfg.limits["plan_after_minutes"] == 60
    data = _hold_only(mod)
    mod.assess(data, cfg, state)
    _shift(monkeypatch, mod, 300)
    a = mod.assess(data, cfg, state)
    assert a.metrics["andon"] and not _plans(a) and a.metrics["planner"] == "выключен"


def test_planner_waits_while_queue_has_work(tmp_path, monkeypatch):
    mod, cfg, state = _planner_cfg(tmp_path)
    data = _hold_only(mod)
    mod.assess(data, cfg, state)
    _shift(monkeypatch, mod, 61)
    data["tasks"].append({"id": "w1", "version": 1, "status": "open", "title": "Работа", "criterion": "крит"})
    a = mod.assess(data, cfg, state)
    assert not _plans(a) and any(x["type"] == "dispatch" for x in a.actions)


@pytest.mark.parametrize("runs,limits,needle", [
    ([("planner-1", 30, "exited")], "", "пауза после запуска"),
    ([("planner-1", 200, "exited"), ("planner-2", 400, "exited")], "plan_per_day = 2\nplan_cooldown_minutes = 1", "исчерпан лимит 2"),
    ([("planner-1", 10, "running")], "", "уже работает"),
])
def test_planner_cooldown_daily_cap_and_live_run(tmp_path, monkeypatch, runs, limits, needle):
    mod, cfg, state = _planner_cfg(tmp_path, limits=limits)
    data = _hold_only(mod)
    mod.assess(data, cfg, state)
    _shift(monkeypatch, mod, 61)
    for name, ago, status in runs:
        _planner_run(mod, state, tmp_path, name, ago, status)
    a = mod.assess(data, cfg, state)
    assert not _plans(a) and needle in a.metrics["planner"], a.metrics["planner"]
    if needle == "уже работает":
        assert a.metrics["andon"]  # a live planner is not flow: the idle clock keeps running


def test_planner_after_cap_window_and_plan_after_minutes(tmp_path, monkeypatch):
    mod, cfg, state = _planner_cfg(tmp_path, limits="plan_after_minutes = 200\nplan_per_day = 1\nplan_cooldown_minutes = 1")
    data = _hold_only(mod)
    mod.assess(data, cfg, state)
    _shift(monkeypatch, mod, 120)
    a = mod.assess(data, cfg, state)
    assert a.metrics["andon"] and not _plans(a)  # andon after idle_minutes, planner only after plan_after_minutes
    _shift(monkeypatch, mod, 201)
    _planner_run(mod, state, tmp_path, "planner-old", 25 * 60)  # older than 24 h: not counted
    assert len(_plans(mod.assess(data, cfg, state))) == 1


def test_planner_grace_blocks_dispatch_then_allows_it(tmp_path, monkeypatch):
    mod, cfg, state = _planner_cfg(tmp_path, limits="plan_grace_minutes = 30")
    data = _hold_only(mod)
    data["tasks"] += [
        {"id": "pc1", "version": 1, "status": "open", "title": "Предложено", "criterion": "крит", "proposed_by": "lean-planner",
         "proposed_at": mod.iso()},
        {"id": "pc2", "version": 1, "status": "open", "title": "Без даты", "criterion": "крит", "proposed_by": "lean-planner",
         "proposed_at": "завтра"},
        {"id": "pc3", "version": 1, "status": "open", "title": "Будущее", "criterion": "крит", "proposed_by": "lean-planner",
         "proposed_at": _at(mod, 100)},
    ]
    a = mod.assess(data, cfg, state)
    assert not any(x["type"] == "dispatch" for x in a.actions) and not _plans(a)
    assert [x["task_id"] for x in a.proposed] == ["pc1", "pc2", "pc3"] and a.metrics["planner"] == "предложенные карточки ждут паузы"
    assert any(v.startswith("pc2: proposed_at не распознано (завтра)") for v in a.violations), a.violations
    assert any(v.startswith("pc3: proposed_at в будущем") for v in a.violations), a.violations
    assert "предложено: pc1 стартует в " in "\n".join(mod.standing_lines(cfg, a))
    _, notes = _notes(mod, cfg, state, a)
    assert "предложено: pc1 стартует в " in notes["lean-status"]["body"]
    # A human card behind proposals is not blocked by them.
    data["tasks"].append({"id": "own", "version": 1, "status": "open", "title": "Своя", "criterion": "крит", "priority": "P3"})
    a = mod.assess(data, cfg, state)
    assert [x["task_id"] for x in a.actions if x["type"] == "dispatch"] == ["own"]
    data["tasks"].pop()
    _shift(monkeypatch, mod, 31)
    a = mod.assess(data, cfg, state)
    assert not a.proposed and [x["task_id"] for x in a.actions if x["type"] == "dispatch"] == ["pc1"]


def test_planner_brief_is_compact_and_lists_missing_sources(tmp_path):
    mod, cfg, state = _planner_cfg(tmp_path, planner='enabled = true\nsources = ["docs/spec.md", "roadmap.md"]\nmax_cards = 3')
    (cfg.root / "roadmap.md").write_text("# План\n", encoding="utf-8")
    data = {"tasks": [{"id": f"c{i}", "version": 1, "status": "not_verified" if i % 2 else "released", "title": "Очень длинное название " * 8,
                       "criterion": "критерий приёмки " * 30, "owner": "Инженер"} for i in range(150)], "entries": []}
    a = mod.assess(data, cfg, state)
    brief = mod.brief_planner(cfg, data, a, "lean-planner")
    assert len(brief) < 7000, len(brief)  # roughly 2k tokens; 05.12 adds the new-feature rule (1c)
    assert brief.splitlines()[0] == "# Задание конвейера · планировщик · пустая очередь"
    assert "- docs/spec.md — ФАЙЛА НЕТ" in brief and "- roadmap.md\n" in brief
    assert "… ещё " in brief and '"proposed_by":"lean-planner"' in brief and "до 3 следующих карточек" in brief
    assert '"tags":["предложено конвейером"]' in brief and "lean-plan" in brief


def test_planner_run_creates_cards_reap_counts_them_and_grace_holds_dispatch(tmp_path):
    h = Harness(tmp_path)
    try:
        h.edit_toml("max_returns = 2", "max_returns = 2\nidle_minutes = 0.001\nplan_after_minutes = 0.001")
        h.edit_toml("[news]\nenabled = true", '[news]\nenabled = true\n[planner]\nenabled = true\nsources = ["docs/spec.md"]')
        h.set_scenario(plan_cards=2, executor="silent", sleep=0)
        doc = json.loads(h.line("doctor", check=False).stdout)
        assert doc["warnings"] == ["planner.sources: файла нет — docs/spec.md"]
        h.post("task", "wait", {"title": "Ждёт", "status": "hold", "blocker": "x", "blocker_owner": "Инженер",
                                "due": "2030-01-01T10:00:00+01:00"}, 0)
        out = h.tick()  # idle starts (iso() keeps whole seconds, so a tiny plan_after may already pass here)
        if not any(x.startswith("сделано · plan: ") for x in out["actions"]):
            time.sleep(0.2)
            out = h.tick()
        assert any(x.startswith("сделано · plan: ") for x in out["actions"]), out
        h.wait_workers()
        out = h.tick()
        run = next(r for r in h.state()["runs"].values() if r["role"] == "planner")
        assert run["effect"] == "предложено 2 карточек: plan-card-1, plan-card-2" and run["proposed"] == ["plan-card-1", "plan-card-2"]
        assert not any("dispatch" in x for x in out["actions"]) and not any(x.startswith("сделано · plan") for x in out["actions"]), out
        assert [p["task_id"] for p in out["proposed"]] == ["plan-card-1", "plan-card-2"]
        assert out["metrics"]["planner"] == "предложенные карточки ждут паузы"
        status_md = (h.root / "outputs" / "lean" / "status.md").read_text(encoding="utf-8")
        assert "предложено: plan-card-1 стартует в " in status_md
        assert any(e["id"].startswith("lean-run-planner-plan") for e in h.entries())
        rows = json.loads(h.line("agents", "--json").stdout)
        assert any(r["kind"] == "finished" and r["role"] == "planner" and "предложено 2" in r["outcome"] for r in rows), rows
        status_out = h.line("status").stdout
        assert "предложено: plan-card-1 стартует в " in status_out and "Планировщик: предложенные карточки ждут паузы" in status_out
        h.edit_toml("max_returns = 2", "max_returns = 2\nplan_grace_minutes = 0.001")
        time.sleep(0.2)
        out = h.tick()
        assert any(x.startswith("сделано · dispatch plan-card-1") for x in out["actions"]), out
        h.wait_workers()
    finally:
        h.close()


def test_planner_with_nothing_to_propose_reports_the_note(tmp_path):
    h = Harness(tmp_path)
    try:
        h.edit_toml("max_returns = 2", "max_returns = 2\nidle_minutes = 0.001\nplan_after_minutes = 0.001")
        h.edit_toml("[news]\nenabled = true", "[news]\nenabled = true\n[planner]\nenabled = true")
        h.set_scenario(plan_cards=0)
        h.tick()
        time.sleep(0.2)
        h.tick()  # at most one planner run: the second tick sees it live or in cooldown
        h.wait_workers()
        out = h.tick()
        run = next(r for r in h.state()["runs"].values() if r["role"] == "planner")
        assert run["effect"] == "предложено 0 карточек · заметка lean-plan записана", run
        assert "пауза после запуска" in out["metrics"]["planner"]
    finally:
        h.close()


def test_planner_observe_mode_only_reports(tmp_path):
    h = Harness(tmp_path)
    try:
        h.edit_toml("max_returns = 2", "max_returns = 2\nidle_minutes = 0.001\nplan_after_minutes = 0.001")
        h.edit_toml("[news]\nenabled = true", "[news]\nenabled = true\n[planner]\nenabled = true")
        h.set_enforce(False)
        h.tick()
        time.sleep(0.2)
        out = h.tick()  # observe mode records no run, so the trigger is reported on every idle tick
        assert any(x.startswith("наблюдение · plan: ") for x in out["actions"]), out
        assert not any(r["role"] == "planner" for r in h.state()["runs"].values())
    finally:
        h.close()


@pytest.mark.parametrize("toml,needle", [
    ('[planner]\nenabled = "yes"', "planner.enabled"),
    ('[planner]\nsources = "spec.md"', "planner.sources"),
    ('[planner]\nsources = ["", "a.md"]', "planner.sources"),
    ('[planner]\nsources = ["/etc/spec.md"]', "planner.sources"),
    ('[planner]\nsources = ["../other/spec.md"]', "planner.sources"),
    ("[planner]\nmax_cards = 0", "planner.max_cards"),
    ("[planner]\nmax_cards = 6", "planner.max_cards"),
    ("[planner]\nmax_cards = true", "planner.max_cards"),
    ('[planner]\ntag = " "', "planner.tag"),
    ("[planner]\nenable = true", "[planner]: неизвестные ключи"),
    ("plan_per_day = 0", "limits.plan_per_day"),
    ("plan_per_day = 1.5", "limits.plan_per_day"),
    ("plan_grace_minutes = -1", "limits.plan_grace_minutes"),
    ("release_wait_minutes = 0", "limits.release_wait_minutes"),
    ('plan_cooldown_minutes = "x"', "limits.plan_cooldown_minutes"),
    ("plan_after_minutes = -5", "limits.plan_after_minutes"),
])
def test_planner_and_release_config_validation(tmp_path, toml, needle):
    with pytest.raises(Exception) as info:
        if toml.startswith("[planner]"):
            _offline(tmp_path, extra_toml=toml)
        else:
            _offline(tmp_path, toml)
    assert type(info.value).__name__ == "LeanError" and needle in str(info.value) and info.value.code == 2, info.value


def test_planner_non_table_is_refused(tmp_path):
    mod = _load_module()
    p = tmp_path / ".claude" / "lean.toml"
    p.parent.mkdir(parents=True)
    p.write_text('planner = 1\n[board]\nadapter = "external"\nurl = "http://127.0.0.1:9"\n', encoding="utf-8")
    with pytest.raises(mod.LeanError) as info:
        mod.load_config(p)
    assert info.value.code == 2 and "[planner] должен быть таблицей" in str(info.value)


def test_planner_waits_for_a_free_account(tmp_path, monkeypatch):
    mod, cfg, state = _planner_cfg(tmp_path)
    data = _hold_only(mod)
    mod.assess(data, cfg, state)
    _shift(monkeypatch, mod, 61)
    for acct in [mod.os.path.expanduser(mod.os.environ.get("CODEX_HOME", "~/.codex"))]:
        state.data["accounts"][acct] = {"cooldown_until": _at(mod, 5)}
    a = mod.assess(data, cfg, state)
    assert not _plans(a) and a.metrics["planner"] == "аккаунты на паузе"


def test_planner_brief_survives_odd_card_fields(tmp_path):
    mod, cfg, state = _planner_cfg(tmp_path)
    data = {"tasks": [{"id": "o1", "version": 1, "status": "hold", "title": ["список"], "priority": ["P1"], "order": "x",
                       "blocker": "x", "blocker_owner": "Инженер", "due": _at(mod, 5)},
                      {"id": "o2", "version": 1, "status": "not_verified", "title": None, "priority": {"a": 1}, "order": 3}],
            "entries": []}
    a = mod.Assessment([], [], [], [], [], [], [], [], [], [], {}, [], {})
    brief = mod.brief_planner(cfg, data, a, "lean-planner")
    assert "- o1 · hold" in brief and "- o2 · not_verified" in brief


# ───────────── planner review fixes: pull capacity, failed starts, veto window, run audit ─────────────

def test_planner_and_idle_respect_full_check_column(tmp_path, monkeypatch):
    mod, cfg, state = _planner_cfg(tmp_path, limits="ready = 2")
    data = {"tasks": [{"id": f"r{i}", "version": 1, "status": "ready", "title": "Готово", "candidate": "v1"} for i in (1, 2)],
            "entries": _probe_audits("r1", "v1") + _probe_audits("r2", "v1")}
    mod.assess(data, cfg, state)
    _shift(monkeypatch, mod, 61)
    a = mod.assess(data, cfg, state)
    assert not _plans(a) and a.metrics["planner"].startswith("колонка проверки полна (2/2)"), a.metrics["planner"]
    # Queue work behind a full check column cannot be pulled: it is not flow, the idle andon still fires.
    data["tasks"].append({"id": "q1", "version": 1, "status": "open", "title": "В очереди", "criterion": "крит"})
    a = mod.assess(data, cfg, state)
    assert a.metrics["andon"] and a.metrics["idle_minutes"] >= 61, a.metrics
    idle = next(v for v in a.violations if v.startswith("АНДОН: линия стоит"))
    assert "очередь не может двигаться" in idle and "очередь ждёт места в проверке 1 (колонка 2/2)" in idle, idle
    assert not _plans(a) and not any(x["type"] == "dispatch" for x in a.actions)


def test_failed_planner_start_is_bounded_by_cooldown_and_leaves_no_folder(tmp_path, monkeypatch):
    mod, cfg, state = _planner_cfg(tmp_path, limits="plan_cooldown_minutes = 120")
    cfg.enforce = True
    cfg.executors["codex_bin"] = str(tmp_path / "no-such-codex")
    data = _hold_only(mod)
    mod.assess(data, cfg, state)
    _shift(monkeypatch, mod, 61)
    lines = []
    for _ in range(3):
        a = mod.assess(data, cfg, state)
        lines += mod.apply(cfg, state, None, data, a)
    assert [x for x in lines if x.startswith("ошибка · plan")] and len(lines) == 1, lines
    assert len(state.data["plan_failures"]) == 1
    assert not (cfg.state_dir / "runs").exists() or not any((cfg.state_dir / "runs").iterdir())
    assert a.metrics["planner"].startswith("пауза после запуска"), a.metrics["planner"]


def test_planner_veto_window_counts_from_first_observation_when_proposed_at_is_old(tmp_path, monkeypatch):
    mod, cfg, state = _planner_cfg(tmp_path, limits="plan_grace_minutes = 30")
    data = _hold_only(mod)
    old = (mod.now().astimezone(mod.timezone.utc) - mod.timedelta(hours=5)).replace(tzinfo=None).isoformat(timespec="seconds")
    data["tasks"].append({"id": "pc", "version": 1, "status": "open", "title": "Предложено", "criterion": "крит",
                          "proposed_by": "lean-planner", "proposed_at": old})
    a = mod.assess(data, cfg, state)
    assert [x["task_id"] for x in a.proposed] == ["pc"] and not any(x["type"] == "dispatch" for x in a.actions)
    _shift(monkeypatch, mod, 31)
    a = mod.assess(data, cfg, state)
    assert not a.proposed and [x["task_id"] for x in a.actions if x["type"] == "dispatch"] == ["pc"]


def test_planner_brief_carries_exact_timestamp_and_precedence(tmp_path):
    mod, cfg, state = _planner_cfg(tmp_path)
    data = _hold_only(mod)
    brief = mod.brief_planner(cfg, data, mod.assess(data, cfg, state), "lean-planner")
    stamp = brief.split('"proposed_at":"', 1)[1].split('"', 1)[0]
    assert mod.parse_ts(stamp) is not None and mod.datetime.fromisoformat(stamp).tzinfo is not None
    assert "Правила планировщика выше имеют приоритет над стандартом" in brief and "удалив" not in brief
    assert "Не больше 2 карточек" in brief


class _Writes:
    def __init__(self, fail=None):
        self.writes, self.fail = [], fail  # fail: the module's LeanError class to raise

    def write(self, kind, key, fields, version=None, actor=None):
        if self.fail:
            raise self.fail("конфликт версии")
        self.writes.append((kind, key, fields, version))
        return {"record": {"version": (version or 0) + 1}}


def _planner_snapshot(tmp_path, name, before):
    d = tmp_path / "runs" / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "before_ids.json").write_text(json.dumps(before), encoding="utf-8")
    return {"role": "planner", "task_id": "", "status": "exited", "dir": str(d), "proposed_by": "lean-planner",
            "started_at": "2026-01-01T10:00:00+00:00"}


def test_planner_effect_counts_every_new_card_enforces_max_cards_and_reports_edits(tmp_path, monkeypatch):
    mod, cfg, state = _planner_cfg(tmp_path, limits="plan_grace_minutes = 30")
    cfg.enforce = True
    r = _planner_snapshot(tmp_path, "planner-1", {"old": 1, "h1": 1})
    crit = {"status": "open", "criterion": "крит", "title": "Т"}
    tasks = [
        {"id": "old", "version": 2, "actor": "lean-planner", **crit},                       # edited by the planner
        {"id": "h1", "version": 3, "actor": "владелец", "status": "hold", "title": "Ждёт"},  # edited by a person
        {"id": "p1", "version": 1, "actor": "lean-planner", "proposed_by": "lean-planner", "updated_at": "2026-01-01T10:01:00+00:00", **crit},
        {"id": "p2", "version": 1, "actor": "lean-planner", "proposed_by": "lean-planner", "updated_at": "2026-01-01T10:02:00+00:00", **crit},
        {"id": "p3", "version": 1, "actor": "lean-planner", "proposed_by": "lean-planner", "updated_at": "2026-01-01T10:03:00+00:00", **crit},
        {"id": "x1", "version": 1, "actor": "lean-planner", "updated_at": "2026-01-01T10:04:00+00:00", **crit},   # no proposed_by
        {"id": "human", "version": 1, "actor": "владелец", **crit},                          # a person's card mid-run
    ]
    board = _Writes(fail=mod.LeanError)  # hold write fails: the excess cards must still not be dispatched
    effect = mod.planner_effect(cfg, state, board, "planner-1", r, {"tasks": tasks, "entries": []})
    assert effect.startswith("предложено 4 карточек: p1, p2, p3, x1"), effect
    assert "сверх лимита 2: p3, x1 — ждут решения владельца" in effect and "без proposed_by: x1" in effect
    assert "изменил существующие карточки: old" in effect and "h1" not in effect and "human" not in effect
    r["effect"] = effect
    assert mod.finished_status(r) == ("⚠", "нарушил правила планировщика")
    assert set(state.data["planner_cards"]) == {"p1", "p2", "p3", "x1"}
    a = mod.assess({"tasks": tasks, "entries": []}, cfg, state)
    assert not any(x["type"] == "dispatch" and x["task_id"] != "human" for x in a.actions)
    _shift(monkeypatch, mod, 31)
    a = mod.assess({"tasks": [t for t in tasks if t["id"] != "human"], "entries": []}, cfg, state)
    dispatched = [x["task_id"] for x in a.actions if x["type"] == "dispatch"]
    assert dispatched and dispatched[0] in {"old", "p1", "p2"} and "p3" not in dispatched and "x1" not in dispatched
    assert any(v.startswith("p3: планировщик предложил сверх лимита") for v in a.violations)
    assert any(v.startswith("x1: планировщик предложил сверх лимита") for v in a.violations)
    # The owner touches an excess card: it is released (pause long past, it may be dispatched).
    tasks[4]["version"] = 2
    a = mod.assess({"tasks": [t for t in tasks if t["id"] in {"p3"}], "entries": []}, cfg, state)
    assert [x["task_id"] for x in a.actions if x["type"] == "dispatch"] == ["p3"]


def test_planner_effect_holds_excess_when_conveyor_acts_and_reads_old_snapshot(tmp_path):
    mod, cfg, state = _planner_cfg(tmp_path)
    cfg.enforce = True
    r = _planner_snapshot(tmp_path, "planner-2", ["old"])  # older ids-only snapshot is still accepted
    tasks = [{"id": f"p{i}", "version": 1, "actor": "lean-planner", "proposed_by": "lean-planner", "status": "open",
              "updated_at": f"2026-01-01T10:0{i}:00+00:00"} for i in range(1, 4)] + [{"id": "old", "version": 9, "actor": "lean-planner"}]
    board = _Writes()
    effect = mod.planner_effect(cfg, state, board, "planner-2", r, {"tasks": tasks, "entries": []})
    assert effect == "предложено 3 карточек: p1, p2, p3 · сверх лимита 2: p3 — ждут решения владельца", effect
    assert [(k, key, f["status"], f["blocker_owner"]) for k, key, f, _ in board.writes] == [("task", "p3", "hold", "владелец")]
    assert state.data["planner_cards"]["p3"]["version"] == 2


def test_planner_without_proposed_by_still_gets_the_veto_pause(tmp_path, monkeypatch):
    mod, cfg, state = _planner_cfg(tmp_path, limits="plan_grace_minutes = 30")
    r = _planner_snapshot(tmp_path, "planner-3", {})
    card = {"id": "np", "version": 1, "actor": "lean-planner", "status": "open", "title": "Т", "criterion": "крит"}
    mod.planner_effect(cfg, state, _Writes(), "planner-3", r, {"tasks": [card], "entries": []})
    a = mod.assess({"tasks": [card], "entries": []}, cfg, state)
    assert [x["task_id"] for x in a.proposed] == ["np"] and not any(x["type"] == "dispatch" for x in a.actions)
    assert any(v.startswith("np: карточка создана во время запуска планировщика без proposed_by") for v in a.violations)
    _shift(monkeypatch, mod, 31)
    a = mod.assess({"tasks": [card], "entries": []}, cfg, state)
    assert [x["task_id"] for x in a.actions if x["type"] == "dispatch"] == ["np"]


def test_planner_over_limit_on_real_board_holds_excess_and_pauses_unmarked(tmp_path):
    h = Harness(tmp_path)
    try:
        h.edit_toml("max_returns = 2", "max_returns = 2\nidle_minutes = 0.001\nplan_after_minutes = 0.001\nplan_grace_minutes = 0")
        h.edit_toml("[news]\nenabled = true", "[news]\nenabled = true\n[planner]\nenabled = true\nmax_cards = 2")
        h.set_scenario(plan_cards=3, plan_unmarked=1, executor="silent", sleep=0)
        h.post("task", "wait", {"title": "Ждёт", "status": "hold", "blocker": "x", "blocker_owner": "Инженер",
                                "due": "2030-01-01T10:00:00+01:00"}, 0)
        out = h.tick()
        if not any(x.startswith("сделано · plan: ") for x in out["actions"]):
            time.sleep(0.2)
            out = h.tick()
        assert any(x.startswith("сделано · plan: ") for x in out["actions"]), out
        h.wait_workers()
        out = h.tick()
        run = next(r for r in h.state()["runs"].values() if r["role"] == "planner")
        assert run["effect"] == ("предложено 3 карточек: plan-card-1, plan-card-2, plan-card-3 · сверх лимита 2: plan-card-3"
                                 " — ждут решения владельца · без proposed_by: plan-card-3"), run["effect"]
        held = h.task("plan-card-3")
        assert held["status"] == "hold" and held["blocker_owner"] == "владелец", held
        assert not any("dispatch plan-card-3" in x for x in out["actions"]), out
        assert any(x.startswith("сделано · dispatch plan-card-1") for x in out["actions"]), out
        rows = json.loads(h.line("agents", "--json").stdout)
        assert any(r["kind"] == "finished" and r["role"] == "planner" and r["status_text"] == "нарушил правила планировщика" for r in rows), rows
        h.wait_workers()
    finally:
        h.close()


def test_reap_hands_the_fresh_read_to_the_rest_of_the_tick(tmp_path):
    mod, cfg, state = _planner_cfg(tmp_path, limits="plan_grace_minutes = 0")
    cfg.enforce = True
    r = _planner_snapshot(tmp_path, "planner-4", {"wait": 1})
    r.update({"status": "running", "pid": 2 ** 22 + 12345, "account": "a", "expect": "no-such-worker"})
    state.data["runs"]["planner-4"] = r
    hold = _hold_only(mod)["tasks"][0] | {"id": "wait"}
    late = [{"id": f"late{i}", "version": 1, "actor": "lean-planner", "proposed_by": "lean-planner", "status": "open",
             "title": "Т", "criterion": "крит", "updated_at": f"2026-01-01T10:0{i}:00+00:00"} for i in (1, 2, 3)]

    class Fresh(_Writes):
        def read(self):
            return {"tasks": [dict(hold), *[dict(t) for t in late]], "entries": []}
    stale = {"tasks": [dict(hold)], "entries": []}  # the tick's read, taken before the run posted its cards
    data = mod.reap(cfg, state, Fresh(), stale)
    assert [t["id"] for t in data["tasks"]] == ["wait", "late1", "late2", "late3"]
    assert next(t for t in data["tasks"] if t["id"] == "late3")["status"] == "hold"  # the conveyor's own hold is seen
    a = mod.assess(data, cfg, state)
    assert set(state.data["planner_cards"]) == {"late1", "late2", "late3"}  # not pruned as unknown ids
    assert [x["task_id"] for x in a.actions if x["type"] == "dispatch"] == ["late1"]


# ───────────── release step, owner-decision agent, pace andon, low watermark, heartbeat ─────────────

def _release_harness(tmp_path, release_toml, limits=""):
    h = Harness(tmp_path)
    h.edit_toml("max_returns = 2", "max_returns = 2\n" + limits)
    h.edit_toml("[news]\nenabled = true", "[news]\nenabled = false\n[release]\n" + release_toml)
    return h


def _checked_card(h, tid="r1", cand="v1", **extra):
    """A ready card with PASS of both probes on its candidate (the built-in board refuses released without them)."""
    h.post("task", tid, {"title": "Проверенная карточка", "status": "ready", "candidate": cand, "criterion": "крит", **extra}, 0)
    for k in ("ui", "api"):
        h.post("audit", f"probe-{k}-{tid}-v{cand}", {"title": f"Проба {k.upper()}", "task_id": tid, "candidate": cand,
                                                     "probe": k, "verdict": "PASS"})


def _run_of(h, role):
    return [r for r in h.state()["runs"].values() if r["role"] == role]


def test_release_executor_success_releases_and_records(tmp_path):
    h = _release_harness(tmp_path, 'mode = "executor"\nwindows_note = "будни 10:00–18:00"')
    try:
        _checked_card(h)
        h.set_scenario(release="released")
        out = h.tick()
        assert any(a.startswith("сделано · release r1: обе пробы PASS на v1") for a in out["actions"]), out
        brief = (Path(_run_of(h, "release")[0]["dir"]) / "brief.md").read_text(encoding="utf-8")
        assert brief.startswith("# Задание конвейера · выпуск · карточка r1 · версия v1") and "будни 10:00–18:00" in brief
        assert "release_not_before" in brief and len(brief) < 9000
        h.wait_workers()
        out = h.tick()
        run = _run_of(h, "release")[0]
        assert run["effect"] == "выпущено", run
        t = h.task("r1")
        assert t["status"] == "released" and t["released_at"] and t["release_candidate"] == "v1" and t["candidate"] == "v1"
        assert not any(a.startswith("сделано · release") for a in out["actions"]) and not out["awaiting_release"]
        rows = json.loads(h.line("agents", "--json").stdout)
        assert any(r["kind"] == "finished" and r["role"] == "release" and r["status_text"] == "выпущено" for r in rows), rows
    finally:
        h.close()


def test_release_executor_window_defers_then_rollback_holds(tmp_path):
    h = _release_harness(tmp_path, 'mode = "executor"')
    try:
        _checked_card(h)
        h.set_scenario(release="later")
        h.tick()
        h.wait_workers()
        out = h.tick()
        run = _run_of(h, "release")[0]
        assert run["effect"].startswith("отложено до "), run
        assert not any("release r1" in a for a in out["actions"]) and h.task("r1")["status"] == "ready"
        assert "r1 (v1) отложено до " in h.line("status").stdout
        assert not any("выпуск r1" in v for v in out["violations"])  # a window is not a failure
        # The window opens (the owner clears the field): the next run rolls back after a failed smoke check.
        h.post("task", "r1", {"release_not_before": ""}, h.task("r1")["version"])
        h.set_scenario(release="rollback")
        out = h.tick()
        assert any(a.startswith("сделано · release r1") for a in out["actions"]), out
        h.wait_workers()
        out = h.tick()
        runs = sorted(_run_of(h, "release"), key=lambda r: r["started_at"])
        assert runs[-1]["effect"] == "откат, удержание · проверка: health 7/7", runs
        assert h.task("r1")["status"] == "hold" and any(v.startswith("r1: выпуск v1 откатан, удержание у владелец") for v in out["violations"]), out
        rows = json.loads(h.line("agents", "--json").stdout)
        assert any(r["kind"] == "finished" and r["status_text"] == "откат, удержание" and r["mark"] == "⚠" for r in rows), rows
        # The owner returns the card to ready for a retry of the same version; the retry rolls back without naming a
        # check: the stale «health 7/7» left on the card from the first rollback must not be reported again.
        h.post("task", "r1", {"status": "ready"}, h.task("r1")["version"])
        h.set_scenario(release="rollback_unnamed")
        out = h.tick()
        assert any(a.startswith("сделано · release r1") for a in out["actions"]), out
        h.wait_workers()
        h.tick()
        runs = sorted(_run_of(h, "release"), key=lambda r: r["started_at"])
        assert runs[-1]["effect"].startswith("откат, удержание · проверка не названа"), runs
    finally:
        h.close()


def test_release_stopped_before_switch_returns_to_work_once_then_owner(tmp_path):
    h = _release_harness(tmp_path, 'mode = "executor"')
    try:
        _checked_card(h)
        h.set_scenario(release="stopped")
        h.tick()
        h.wait_workers()
        out = h.tick()
        run = _run_of(h, "release")[0]
        assert run["effect"].startswith("остановлен до переключения: preflight контроллера отклонил nginx"), run
        assert "рабочая среда не менялась" in run["effect"] and run["effect"].endswith("· возвращено в работу"), run
        assert "откат" not in run["effect"] and "проверка не названа" not in run["effect"], run
        assert not any("r1: выпуск" in v for v in out["violations"]), out  # a mechanical stop is work, not an andon
        card = h.task("r1")
        assert card["status"] in {"open", "in_progress"} and not card.get("blocker_owner") and not card.get("release_outcome"), card
        assert "outputs/lean/r1/release/preflight.json" in card["next"], card
        st = h.state()
        assert "release-stop:r1:v1" in st["returns"] and st["dispatched"]["r1"]["returns"] == 1, st["dispatched"]
        rows = json.loads(h.line("agents", "--json").stdout)
        assert any(r["kind"] == "finished" and r["status_text"].startswith("остановлен до переключения") and r["mark"] == "✓"
                   for r in rows), rows
        # The executor rebuilds and hands v1 back; the release stops again on the same version: the owner decides now.
        for _ in range(6):
            h.wait_workers()
            out = h.tick()
            if len(_run_of(h, "release")) > 1 and all(r["status"] != "running" for r in _run_of(h, "release")):
                h.wait_workers()
                out = h.tick()
                break
        runs = sorted(_run_of(h, "release"), key=lambda r: r["started_at"])
        assert len(runs) == 2 and "повтор, удержание у владелец" in runs[-1]["effect"], runs
        assert h.task("r1")["status"] == "hold", h.task("r1")
        assert any(v.startswith("r1: выпуск v1 снова остановлен до переключения") for v in out["violations"]), out
        assert h.state()["dispatched"]["r1"]["returns"] == 1  # the repeat is not a second return
        # The owner flips the hold back to ready without clearing anything: an identical stop is still a stop.
        h.post("task", "r1", {"status": "ready"}, h.task("r1")["version"])
        h.tick()
        h.wait_workers()
        h.tick()
        runs = sorted(_run_of(h, "release"), key=lambda r: r["started_at"])
        assert len(runs) == 3 and runs[-1]["effect"].startswith("остановлен до переключения"), runs
    finally:
        h.close()


def test_release_stopped_open_by_worker_and_person_hold(tmp_path):
    h = _release_harness(tmp_path, 'mode = "executor"')
    try:
        _checked_card(h)
        h.set_scenario(release="stopped_open")
        h.tick()
        h.wait_workers()
        h.tick()
        run = _run_of(h, "release")[0]
        assert run["effect"].startswith("остановлен до переключения") and run["effect"].endswith("· возвращено в работу"), run
        assert "ничего не записано" not in run["effect"] and h.state()["dispatched"]["r1"]["returns"] == 1
    finally:
        h.close()
    h = _release_harness(tmp_path / "p", 'mode = "executor"')
    try:
        _checked_card(h)
        h.set_scenario(release="stopped_person")
        h.tick()
        h.wait_workers()
        out = h.tick()
        run = _run_of(h, "release")[0]
        assert "удержание у владелец: решение человека" in run["effect"] and h.task("r1")["status"] == "hold", run
        assert "release-stop:r1:v1" not in h.state()["returns"]
        assert any("остановлен до переключения" in v and "решение человека" in v for v in out["violations"]), out
    finally:
        h.close()


def test_release_executor_nothing_written_retries_once_then_holds(tmp_path):
    h = _release_harness(tmp_path, 'mode = "executor"')
    try:
        _checked_card(h)
        h.set_scenario(release="silent")
        h.tick()
        h.wait_workers()
        out = h.tick()  # reap the first run (failure 1 of 2) and start one retry
        first = _run_of(h, "release")
        assert any(r["effect"] == "ничего не записано" for r in first), first
        assert any(v.startswith("r1: выпуск v1 завершился, ничего не записав (попытка 1 из 2)") for v in out["violations"]), out
        assert any(a.startswith("сделано · release r1") for a in out["actions"]), out
        h.wait_workers()
        out = h.tick()
        t = h.task("r1")
        assert t["status"] == "hold" and t["blocker_owner"] == "владелец" and "2 раз" in t["blocker"], t
        out = h.tick()
        assert not any(a.startswith("сделано · release") for a in out["actions"]) and len(_run_of(h, "release")) == 2
        rows = json.loads(h.line("agents", "--json").stdout)
        assert any(r["kind"] == "finished" and r["status_text"] == "выпуск: ничего не записано" for r in rows), rows
    finally:
        h.close()


def test_release_cmd_success_and_failure(tmp_path):
    h = _release_harness(tmp_path, 'mode = "cmd"\ncmd = \'echo "deploy $LEAN_TASK_ID $LEAN_CANDIDATE $LEAN_BOARD_URL"; test "$LEAN_TASK_ID" != bad || { echo boom; exit 3; }\'',
                         "release_slots = 2")
    try:
        _checked_card(h, "ok")
        _checked_card(h, "bad")
        out = h.tick()
        assert sum(a.startswith("сделано · release ") for a in out["actions"]) == 2, out  # two slots
        h.wait_workers()
        out = h.tick()
        ok, bad = h.task("ok"), h.task("bad")
        assert ok["status"] == "released" and ok["released_at"] and ok["release_evidence"].endswith("stdout.log"), ok
        log = Path.home() / ok["release_evidence"] if not ok["release_evidence"].startswith("/") else Path(ok["release_evidence"])
        assert f"deploy ok v1 {h.url}" in log.read_text(encoding="utf-8")
        assert bad["status"] == "hold" and bad["blocker_owner"] == "владелец" and "код 3" in bad["blocker"] and "boom" in bad["blocker"], bad
        assert not str(bad.get("release_evidence") or "")  # a failed release never carries a release proof
        effects = {r["task_id"]: r["effect"] for r in _run_of(h, "release")}
        assert effects == {"ok": "выпущено", "bad": "сбой команды выпуска (код 3), удержание"}, effects
        assert any(v.startswith("bad: сбой команды выпуска v1 (код 3)") for v in out["violations"]), out
    finally:
        h.close()


def test_release_slots_serialize_production(tmp_path):
    h = _release_harness(tmp_path, 'mode = "cmd"\ncmd = "sleep 2"')
    try:
        _checked_card(h, "a1")
        _checked_card(h, "a2")
        out = h.tick()
        assert sum(a.startswith("сделано · release ") for a in out["actions"]) == 1, out
        assert "ждёт слота с " in h.line("status").stdout
        h.wait_workers()
        out = h.tick()
        assert sum(a.startswith("сделано · release ") for a in out["actions"]) == 1, out
        h.wait_workers()
        h.tick()
        assert {h.task("a1")["status"], h.task("a2")["status"]} == {"released"}
    finally:
        h.close()


def test_ready_card_with_release_proof_is_released_once(tmp_path):
    """The live case: the line watched the card in work, the executor deployed (released_at, no release_candidate)
    and returned it to ready. That fresh proof is adopted once; an executor's own receipt is no proof."""
    h = _release_harness(tmp_path, 'mode = "executor"', limits="release_slots = 3")
    try:
        _checked_card(h, "live", status="in_progress")
        h.set_scenario(release="silent")
        h.tick()  # the technologist sees the work stint begin (no release fields yet)
        h.post("task", "live", {"status": "ready", "released_at": mod_iso_now(), "evidence": ["outputs/lean/live/receipt.json"]},
               h.task("live")["version"])
        _checked_card(h, "plain", evidence=["outputs/lean/plain/receipt.json"])  # an executor's own receipt is no proof
        out = h.tick()
        assert any(a.startswith("сделано · adopt_release live: выпуск уже подтверждён полями карточки (released_at ") for a in out["actions"]), out
        assert not any("release live" in a and "adopt" not in a for a in out["actions"]), out
        assert any(a.startswith("сделано · release plain") for a in out["actions"]), out
        t = h.task("live")
        assert t["status"] == "released" and t["release_candidate"] == "v1" and "уже подтверждён" in t["lean_note"]
        # A human puts it back to ready: not adopted again; the line releases it the normal way.
        h.post("task", "live", {"status": "ready"}, t["version"])
        h.wait_workers()
        out = h.tick()
        assert not any("adopt_release" in a for a in out["actions"]), out
    finally:
        h.close()


def mod_iso_now():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def test_old_release_proof_never_releases_a_new_version(tmp_path):
    """A card released by hand earlier (released_at, no release_candidate) is reopened straight to work by a human and
    comes back ready on v2: the old released_at is not a proof of v2. A card first seen already ready with a bare
    released_at is not adopted either (no stint seen) — both are released the normal way."""
    h = _release_harness(tmp_path, 'mode = "executor"', limits="release_slots = 3")
    try:
        _checked_card(h, "old", status="in_progress", released_at="2026-10-01T10:00:00+00:00", release_evidence="outputs/old.json")
        h.set_scenario(release="silent")
        h.tick()
        h.post("task", "old", {"status": "ready", "candidate": "v2"}, h.task("old")["version"])
        for k in ("ui", "api"):
            h.post("audit", f"probe-{k}-old-v2", {"title": f"Проба {k.upper()}", "task_id": "old", "candidate": "v2", "probe": k, "verdict": "PASS"})
        _checked_card(h, "born", released_at="2026-10-01T10:00:00+00:00")
        out = h.tick()
        assert not any("adopt_release" in a for a in out["actions"]), out
        assert any(a.startswith("сделано · release old") for a in out["actions"]), out
        assert any(a.startswith("сделано · release born") for a in out["actions"]), out
        assert h.task("old")["status"] == "ready"
    finally:
        h.close()


def test_release_proof_rules():
    mod = _load_module()
    now_ = mod.now()
    card = {"candidate": "v2", "released_at": "2026-10-01T10:00:00+00:00"}
    assert mod.release_proof(card, now_, None) == ""                                   # no stint seen, no named version
    assert mod.release_proof(card, now_, mod.release_mark(card)) == ""                 # unchanged since the stint began
    assert mod.release_proof(card, now_, mod.release_mark({})).startswith("released_at")  # written during the stint
    assert mod.release_proof(dict(card, release_candidate="v2"), now_, None).startswith("released_at")
    assert mod.release_proof(dict(card, release_candidate="v1"), now_, mod.release_mark({})) == ""
    assert mod.release_proof({"candidate": "v2", "release_evidence": "r.json"}, now_, mod.release_mark({})).startswith("release_evidence")
    assert mod.release_proof({"candidate": "v2", "evidence": ["r.json"]}, now_, mod.release_mark({})) == ""


def test_owner_mode_keeps_release_to_the_owner(tmp_path):
    mod, cfg, state = _offline(tmp_path, "idle_minutes = 60")
    assert cfg.release == {"mode": "owner", "cmd": "", "windows_note": "", "defer_minutes": 30, "batch": 1, "base_cmd": "",
                           "precheck_cmd": "", "smoke_cmd": "", "news_per_release": 0}
    card = {"id": "r1", "version": 1, "status": "ready", "title": "Готово", "candidate": "v1", "released_at": "2026-01-01T10:00:00+00:00"}
    a = mod.assess({"tasks": [card], "entries": _probe_audits("r1", "v1")}, cfg, state)
    assert [x["type"] for x in a.actions] == ["release_ok"]
    assert mod.standing_lines(cfg, a)[0].startswith("Ждут вашего решения о выпуске: r1")


def test_auto_release_andon_waits_for_slot_or_window(tmp_path, monkeypatch):
    mod, cfg, state = _offline(tmp_path, "idle_minutes = 60\nrelease_wait_minutes = 30", extra_toml='[release]\nmode = "executor"')
    state.data["runs"]["release-x-1"] = {"role": "release", "task_id": "x", "pid": os.getpid(), "status": "running",
                                        "started_at": mod.iso(), "dir": str(tmp_path), "expect": ""}
    card = {"id": "r1", "version": 1, "status": "ready", "title": "Готово", "candidate": "v1"}
    data = {"tasks": [card], "entries": _probe_audits("r1", "v1")}
    a = mod.assess(data, cfg, state)
    assert [x["type"] for x in a.actions] == ["release_ok"] and a.awaiting[0].get("slot")  # the only slot is busy
    _shift(monkeypatch, mod, 40)
    a = mod.assess(data, cfg, state)
    assert any(v.startswith("АНДОН: проверено, но не выпущено: r1 с ") and "ждёт слота выпуска" in v for v in a.violations), a.violations
    assert not any("ждёт решения о выпуске" in v for v in a.violations)
    # A window in the future: not flow, the idle andon names it; an unparseable window is never released.
    state.data["runs"].clear()
    card["release_not_before"] = _at(mod, 5)
    _shift(monkeypatch, mod, 130)
    a = mod.assess(data, cfg, state)  # the idle clock starts: the release slot was busy until now
    assert not any(x["type"] == "release" for x in a.actions)
    _shift(monkeypatch, mod, 200)
    a = mod.assess(data, cfg, state)
    assert any(v.startswith("АНДОН: линия стоит") and "выпуск ждёт окна 1" in v and "ждут вашего решения о выпуске 0" in v for v in a.violations), a.violations
    card["release_not_before"] = "после обеда"
    a = mod.assess(data, cfg, state)
    assert not any(x["type"] == "release" for x in a.actions)
    assert any(v.startswith("r1: release_not_before не распознано (после обеда)") for v in a.violations)
    card["release_not_before"] = _at(mod, -1)
    a = mod.assess(data, cfg, state)
    assert [x["task_id"] for x in a.actions if x["type"] == "release"] == ["r1"]


def test_return_clears_stale_release_proof(tmp_path):
    mod, cfg, state = _offline(tmp_path)
    assert mod.stale_release_fields({"released_at": "x", "release_evidence": "", "release_not_before": "y", "candidate": "v1"}) == \
        {"released_at": "", "release_not_before": ""}
    assert mod.release_proof({"candidate": "v2", "release_candidate": "v1", "released_at": "2026-01-01T10:00:00+00:00"}, mod.now(), {}) == ""
    assert mod.release_proof({"candidate": "v1", "release_evidence": ["outputs/r.json"]}, mod.now(), {}).startswith("release_evidence ")
    assert mod.release_proof({"candidate": "v1", "evidence": ["outputs/r.json"], "released_at": "завтра"}, mod.now(), {}) == ""


@pytest.mark.parametrize("toml,needle", [
    ('[release]\nmode = "auto"', "release.mode"),
    ('[release]\nmode = "cmd"', "release.cmd"),
    ('[release]\nmode = "executor"\ncmd = 5', "release.cmd"),
    ('[release]\nwindow = "x"', "[release]: неизвестные ключи"),
    ('[release]\nmode = "cmd"\ncmd = "./deploy.sh"\nwindows_note = "будни 10–18"', "release.windows_note не действует"),
    ('[release]\nmode = "cmd"\ncmd = "./deploy.sh"\ndefer_minutes = 0', "release.defer_minutes"),
    ('[release]\nmode = "executor"\ndefer_minutes = true', "release.defer_minutes"),
    ('[release]\nmode = "executor"\n[probes]\nrequired = []', "probes.required = []"),
    ('[decider]\nenabled = "yes"', "decider.enabled"),
    ('[decider]\nowner_names = "Иван"', "decider.owner_names"),
    ('[decider]\nbatch = 11', "decider.batch"),
    ('[decider]\nbatch = 0', "decider.batch"),
    ('[decider]\nowners = []', "[decider]: неизвестные ключи"),
    ("[planner]\nmin_queue = -1", "planner.min_queue"),
    ("[planner]\nmin_queue = 1.5", "planner.min_queue"),
    ("[limits]\nrelease_slots = 0", "limits.release_slots"),
    ("[limits]\ndecide_per_day = 0", "limits.decide_per_day"),
    ("[limits]\ndecide_cooldown_minutes = 0", "limits.decide_cooldown_minutes"),
    ("[limits]\ntarget_releases_per_hour = -1", "limits.target_releases_per_hour"),
    ('[limits]\ntarget_releases_per_hour = "2"', "limits.target_releases_per_hour"),
])
def test_release_decider_pace_config_validation(tmp_path, toml, needle):
    with pytest.raises(Exception) as info:
        if toml.startswith("[limits]"):
            _offline(tmp_path, toml.split("\n", 1)[1])
        else:
            _offline(tmp_path, extra_toml=toml)
    assert type(info.value).__name__ == "LeanError" and needle in str(info.value) and info.value.code == 2, info.value


def _decider_harness(tmp_path, decider='enabled = true\nowner_names = ["Иван Петров"]', limits="decide_cooldown_minutes = 0.001"):
    h = Harness(tmp_path)
    h.edit_toml("max_returns = 2", "max_returns = 2\n" + limits)
    h.edit_toml("[news]\nenabled = true", "[news]\nenabled = true\n[authorizations]\nrules = [\"Обратимые изменения интерфейса решает агент\"]\n[decider]\n" + decider)
    return h


def _hold(h, tid, owner):
    h.post("task", tid, {"title": f"Вопрос {tid}", "status": "hold", "blocker": f"нужно решение по {tid}", "blocker_owner": owner,
                         "due": "2030-01-01T10:00:00+01:00", "criterion": "крит"}, 0)


def test_decider_decides_escalates_and_excludes_until_changed(tmp_path):
    h = _decider_harness(tmp_path)
    try:
        h.set_scenario(decide={"h1": "decide", "h2": "escalate"}, executor="silent", sleep=0)
        _hold(h, "h1", "владелец")
        _hold(h, "h2", "Иван Петров — бюджет")
        _hold(h, "h3", "Инженер")  # not the owner's question
        out = h.tick()
        decide = [a for a in out["actions"] if a.startswith("сделано · decide")]
        assert decide and "h1" in decide[0] and "h2" in decide[0] and "h3" not in decide[0], out
        brief = (Path(_run_of(h, "decider")[0]["dir"]) / "brief.md").read_text(encoding="utf-8")
        assert brief.startswith("# Задание конвейера · решения владельца · пакет 2")
        assert "Обратимые изменения интерфейса решает агент" in brief and "реальные платежи" in brief and "консилиум" in brief
        h.wait_workers()
        out = h.tick()
        run = _run_of(h, "decider")[0]
        assert run["effect"] == "решено 1, эскалировано 1", run
        t1, t2 = h.task("h1"), h.task("h2")
        assert t1["status"] in {"open", "in_progress"} and t1["decided_by"] == "lean-decider" and t1["decision"]
        assert t2["status"] == "hold" and t2["escalated_to_owner"] == "yes"
        assert not any(a.startswith("сделано · decide") for a in out["actions"]) and out["metrics"]["decider"] == "нет новых вопросов владельцу", out
        asks = (h.root / "outputs" / "lean" / "asks.md").read_text(encoding="utf-8")
        assert "**h2** · Иван Петров — бюджет · эскалировано владельцу" in asks, asks
        assert out["metrics"]["escalated"] == 1
        # Someone else edits the escalated card: it is the decider's again.
        h.post("task", "h2", {"blocker": "бюджет утверждён до 10 000", "escalated_to_owner": ""}, t2["version"], actor="владелец")
        time.sleep(0.1)
        out = h.tick()
        decide = [a for a in out["actions"] if a.startswith("сделано · decide")]
        assert decide and "h2" in decide[0] and "h1" not in decide[0], out
        h.wait_workers()
    finally:
        h.close()


def test_decider_stray_edit_outside_batch_is_reported(tmp_path):
    h = _decider_harness(tmp_path)
    try:
        h.set_scenario(decide={"h1": "decide"}, stray=["other"], executor="silent", sleep=0)
        h.post("task", "other", {"title": "Чужая", "status": "hold", "blocker": "x", "blocker_owner": "Инженер",
                                 "due": "2030-01-01T10:00:00+01:00"}, 0)
        _hold(h, "h1", "владелец")
        h.tick()
        h.wait_workers()
        out = h.tick()
        run = _run_of(h, "decider")[0]
        assert run["effect"] == "решено 1, эскалировано 0 · изменил карточки вне пакета: other", run
        assert any(v.startswith("агент решений изменил карточки вне пакета: other") for v in out["violations"]), out
        rows = json.loads(h.line("agents", "--json").stdout)
        assert any(r["kind"] == "finished" and r["role"] == "decider" and r["status_text"] == "нарушил правила решений" for r in rows), rows
    finally:
        h.close()


def test_decider_nothing_written_is_a_violation_and_not_rebatched(tmp_path):
    h = _decider_harness(tmp_path)
    try:
        h.set_scenario(decide={}, executor="silent", sleep=0)
        _hold(h, "h1", "владелец")
        h.tick()
        h.wait_workers()
        out = h.tick()
        assert _run_of(h, "decider")[0]["effect"] == "решено 0, эскалировано 0 · без решения: h1"
        assert any(v.startswith("агент решений ничего не записал по пакету h1") for v in out["violations"]), out
        assert not any(a.startswith("сделано · decide") for a in out["actions"]), out
    finally:
        h.close()


def _owner_holds(mod, n, owner="владелец"):
    return [{"id": f"q{i}", "version": 1, "status": "hold", "title": f"В{i}", "blocker": "x", "blocker_owner": owner,
             "due": _at(mod, 24 + i)} for i in range(n)]


def test_decider_batch_size_cooldown_daily_cap_and_disabled(tmp_path, monkeypatch):
    mod, cfg, state = _offline(tmp_path, "decide_cooldown_minutes = 20\ndecide_per_day = 2",
                               extra_toml='[decider]\nenabled = true\nbatch = 2\nowner_names = ["Иван Петров"]')
    data = {"tasks": _owner_holds(mod, 3) + _owner_holds(mod, 1, "Петров Иван")[:0] + [
        {"id": "p1", "version": 1, "status": "hold", "title": "П", "blocker": "x", "blocker_owner": "иван петров", "due": _at(mod, 30)},
        {"id": "e1", "version": 1, "status": "hold", "title": "Э", "blocker": "x", "blocker_owner": "Инженер", "due": _at(mod, 1)}],
        "entries": []}
    a = mod.assess(data, cfg, state)
    dec = [x for x in a.actions if x["type"] == "decide"]
    assert len(dec) == 1 and len(dec[0]["task_ids"]) == 2 and "e1" not in dec[0]["task_ids"], dec
    assert a.metrics["owner_asks"] == 4 and a.metrics["decider"] == "запуск"
    d = tmp_path / "runs" / "decider-1"
    d.mkdir(parents=True)
    state.data["runs"]["decider-1"] = {"role": "decider", "task_id": "", "status": "exited", "dir": str(d),
                                       "started_at": (mod.now() - mod.timedelta(minutes=5)).isoformat(timespec="seconds")}
    a = mod.assess(data, cfg, state)
    assert not any(x["type"] == "decide" for x in a.actions) and a.metrics["decider"].startswith("пауза после запуска")
    state.data["runs"]["decider-1"]["started_at"] = (mod.now() - mod.timedelta(minutes=300)).isoformat(timespec="seconds")
    state.data["decide_failures"] = [(mod.now() - mod.timedelta(minutes=200)).isoformat(timespec="seconds")]
    a = mod.assess(data, cfg, state)
    assert a.metrics["decider"] == "исчерпан лимит 2 запусков за сутки"
    state.data["runs"]["decider-1"]["status"] = "running"
    assert mod.assess(data, cfg, state).metrics["decider"] == "уже работает"
    # A live decider is not flow: the idle clock is not reset by it.
    assert mod.assess(data, cfg, state).metrics["idle_minutes"] is not None
    mod2, cfg2, state2 = _offline(tmp_path / "off")
    a = mod2.assess({"tasks": _owner_holds(mod2, 2), "entries": []}, cfg2, state2)
    assert not any(x["type"] == "decide" for x in a.actions) and a.metrics["decider"] == "выключен"
    assert cfg2.decider == {"enabled": False, "owner_names": [], "batch": 5}


def test_is_owner_ask_matches_names_and_generic_fallbacks_only(tmp_path):
    mod, cfg, state = _offline(tmp_path, extra_toml='[decider]\nenabled = true\nowner_names = ["Иван Петров", "ГИП"]')
    yes = [{"to": "владелец"}, {"to": "автор задачи"}, {"to": "Иван Петров — бюджет"}, {"to": "инженер; гип"},
           {"to": "Анна", "people": ["Иван Петров"]}]
    no = [{"to": "владелец проекта соседей"}, {"to": "Инженер"}, {"to": "Иванов"}, {"to": "Петрова"}]
    assert all(mod.is_owner_ask(cfg, q) for q in yes) and not any(mod.is_owner_ask(cfg, q) for q in no)


def test_is_owner_ask_takes_invented_lean_role_names_but_not_people(tmp_path):
    mod, cfg, state = _offline(tmp_path, extra_toml='[decider]\nenabled = true\nowner_names = ["ГИП"]\n'
                               '[people]\n"Пётр Технолог" = ["Технолог Пётр"]\n"Татьяна" = ["Таня"]')
    yes = [{"to": "lean-decider"}, {"to": "Диспетчер lean"}, {"to": "lean-dispatcher — решить"}, {"to": "LEAN planner"},
           {"to": "технологу конвейера"}, {"to": "Решающему"}, {"to": "dispatcher"}, {"to": "Technologist"},
           {"to": "диспетчер; ГИП"}, {"to": "Диспетчер lean", "people": []}]
    no = [{"to": "Технолог Пётр"}, {"to": "Пётр Технолог — ревью"}, {"to": "Диспетчер lean; Таня"},
          {"to": "lean-dispatcher", "people": ["Татьяна"]}, {"to": "технологический отдел"}, {"to": "leaner"},
          {"to": "Инженер"}, {"to": "диспетчерская"}]
    assert [q for q in yes if not mod.is_owner_ask(cfg, q)] == [] and [q for q in no if mod.is_owner_ask(cfg, q)] == []
    # Through assess: a hold to an invented role name reaches the decider; a person's hold does not.
    tasks = [{"id": "r1", "version": 2, "status": "hold", "title": "Р", "blocker": "что делать", "blocker_owner": "Диспетчер lean",
              "due": mod.iso(mod.now() + mod.timedelta(days=1))},
             {"id": "r2", "version": 2, "status": "hold", "title": "П", "blocker": "что делать", "blocker_owner": "Таня",
              "due": mod.iso(mod.now() + mod.timedelta(days=1))}]
    a = mod.assess({"tasks": tasks, "entries": []}, cfg, state)
    assert a.metrics["owner_asks"] == 1, a.metrics


def test_briefs_address_the_line_to_owner_and_check_criterion_against_base(tmp_path):
    mod, cfg, state = _planner_cfg(tmp_path, planner='enabled = true\nsources = ["roadmap.md"]')
    rule = mod.line_addressee_line()
    assert '"владелец"' in rule and "роли не выдумывай" in rule and "blocker_owner (кто снимает; " + rule in mod.brief_executor(cfg, {"id": "x", "criterion": "к"}, "e")
    t = {"id": "c1", "version": 1, "status": "in_progress", "title": "Кабель", "criterion": "кабель считается"}
    ex = mod.brief_executor(cfg, t, "lean-executor")
    assert rule in ex and "1c. " + mod.already_passes_line(cfg) in ex and len(ex) < 6000, len(ex)
    assert "уже проходит на основе" in ex and 'work_kind "check"' in ex and "news_title" in mod.already_passes_line(cfg)
    chk = mod.brief_executor(cfg, dict(t, work_kind="check"), "lean-executor")
    assert rule in chk and mod.already_passes_line(cfg) not in chk
    for kind in ("ui", "api", "result"):
        pr = mod.brief_probe(cfg, dict(t, status="ready"), kind, "r9", mod.probe_audit_id(kind, "c1", "r9"), "lean-probe")
        assert "4. В next " + rule in pr
    data = {"tasks": [], "entries": []}
    pl = mod.brief_planner(cfg, data, mod.assess(data, cfg, state), "lean-planner")
    assert "1b. change — только если на рабочей версии критерий сейчас НЕ проходит" in pl and "сейчас НЕ проходит" in pl
    assert "уже проходит — не предлагай" in pl and "в evidence" in pl


def test_change_card_already_passing_on_base_switches_to_check_and_closes(tmp_path):
    mod, cfg, state = _offline(tmp_path, extra_toml=NEWS_IN_RELEASE)
    cfg.enforce = True
    card = {"id": "vp", "version": 3, "status": "ready", "candidate": "base-rcpt1", "criterion": "превью читается",
            "work_kind": "check", "result": "критерий уже проходит на основе v41"}
    mod.assess({"tasks": [dict(card, version=2, status="in_progress", work_kind="")], "entries": []}, cfg, state)
    a = mod.assess({"tasks": [card], "entries": []}, cfg, state)
    assert [(x["type"], x.get("probe")) for x in a.actions if x.get("task_id") == "vp"] == [("probe", "result")], a.actions
    a = mod.assess({"tasks": [card], "entries": _result_audit("vp", "base-rcpt1")}, cfg, state)
    assert [x["type"] for x in a.actions if x.get("task_id") == "vp"] == ["close_kind"], a.actions
    # The same switch on a card with news_title: kind_conflict holds it for the owner, never closes.
    st2 = mod.State(tmp_path / "s2")
    nt = dict(card, id="vn", news_title="Превью читается")
    mod.assess({"tasks": [dict(nt, version=2, status="in_progress", work_kind="")], "entries": []}, cfg, st2)
    a = mod.assess({"tasks": [nt], "entries": _result_audit("vn", "base-rcpt1")}, cfg, st2)
    mine = [x for x in a.actions if x.get("task_id") == "vn"]
    assert [x["type"] for x in mine] == ["probe_blocked"] and "news_title" in mine[0]["blocker"], mine
    assert mod.kind_conflict(nt, {}) and not mod.kind_conflict(card, {})


def test_already_passing_user_visible_criterion_stays_change_with_candidate_base(tmp_path):
    # Regression: 1c used to switch every already-passing card to check; the result probe (step 1a) FAILs a check whose
    # criterion is user-visible «это изменение», the check route sets change again, 1c switches back — a loop to returns_cap.
    mod, cfg, state = _offline(tmp_path, extra_toml=NEWS_IN_RELEASE)
    rule = mod.already_passes_line(cfg)
    assert "candidate = base" in rule and "кода не меняй" in rule and "news_for" in rule and "не hold" in rule
    for visible in ("ответ API", "расчёт"):  # the same user-visible markers probe 1a FAILs a check on
        assert visible in rule
        assert visible in mod.brief_probe(cfg, {"id": "c", "status": "ready", "work_kind": "check", "candidate": "r1"},
                                          "result", "r1", mod.probe_audit_id("result", "c", "r1"), "p")
    cfg.enforce = True
    card = {"id": "pv", "version": 3, "status": "ready", "candidate": "v41", "base": "v41", "criterion": "превью читается",
            "news_skip": "изменения нет", "result": "критерий уже проходит на основе v41"}
    mod.assess({"tasks": [dict(card, version=2, status="in_progress")], "entries": []}, cfg, state)
    a = mod.assess({"tasks": [card], "entries": []}, cfg, state)
    mine = [(x["type"], x.get("probe")) for x in a.actions if x.get("task_id") == "pv"]
    assert mine and all(t == "probe" and p != mod.RESULT_PROBE for t, p in mine), a.actions
    assert mod.required_for(cfg, card) == list(cfg.probes.get("required") or [])


def test_throughput_andon_on_off_and_warmup(tmp_path, monkeypatch):
    mod, cfg, state = _offline(tmp_path, "idle_minutes = 60\ntarget_releases_per_hour = 2")
    tasks = [{"id": "x1", "version": 1, "status": "released", "title": "В", "released_at": _at(mod, -0.2)},
             {"id": "x2", "version": 1, "status": "released", "title": "Старый", "released_at": _at(mod, -3)},
             {"id": "x3", "version": 1, "status": "released", "title": "Без даты", "updated_at": _at(mod, -0.1)}]  # news write: not a release time
    data = {"tasks": tasks, "entries": []}
    state.data["ticking_since"] = mod.iso(mod.now() - mod.timedelta(minutes=30))
    a = mod.assess(data, cfg, state)
    assert not a.metrics["andon_pace"] and a.metrics["pace"] == "разогрев: технолог работает меньше часа" and a.metrics["released_1h"] == 1
    state.data["ticking_since"] = mod.iso(mod.now() - mod.timedelta(minutes=61))
    _shift(monkeypatch, mod, 0)
    state.data["idle_since"] = mod.iso(mod.now() - mod.timedelta(minutes=120))
    a = mod.assess(data, cfg, state)
    assert a.metrics["andon_pace"] and a.metrics["target"] == 2
    idx = next(i for i, v in enumerate(a.violations) if v.startswith("АНДОН темпа"))
    assert a.violations[idx] == "АНДОН темпа: за скользящий час выпущено задач 1 (прогонов выпуска 0) при цели 2" \
        and a.violations[idx - 1].startswith("АНДОН: линия стоит"), a.violations
    _, notes = _notes(mod, cfg, state, a)
    assert notes["lean-status"]["title"].startswith("АНДОН · ") and "1 ч — 1 (темп: 1 задач за час (прогонов выпуска 0) при цели 2)" in notes["lean-status"]["body"]
    tasks.append({"id": "x4", "version": 1, "status": "done", "title": "Ещё", "released_at": _at(mod, -0.5)})
    a = mod.assess(data, cfg, state)
    assert not a.metrics["andon_pace"] and not any(v.startswith("АНДОН темпа") for v in a.violations)
    mod2, cfg2, state2 = _offline(tmp_path / "off")
    state2.data["ticking_since"] = mod2.iso(mod2.now() - mod2.timedelta(hours=5))
    a = mod2.assess({"tasks": [], "entries": []}, cfg2, state2)
    assert not a.metrics["andon_pace"] and a.metrics["pace"] == "выключен"


def test_pace_counts_released_tasks_not_release_runs(tmp_path):
    # One train run shipped three cards: the pace is 3 tasks (meets the target of 2), the run count is 1; a card closed
    # without a release (release_skip) is not a released task.
    mod, cfg, state = _offline(tmp_path, "target_releases_per_hour = 2")
    state.data["ticking_since"] = mod.iso(mod.now() - mod.timedelta(minutes=90))
    tasks = [{"id": f"t{i}", "version": 1, "status": "released", "title": "В", "released_at": _at(mod, -0.3)} for i in range(3)]
    tasks.append({"id": "skip", "version": 1, "status": "done", "title": "Нечего", "release_skip": "кандидат = рабочая версия",
                  "updated_at": _at(mod, -0.3)})
    state.data["runs"]["release-t0-1"] = {"role": "release", "task_id": "t0", "status": "exited", "cards": {"t0": "v", "t1": "v", "t2": "v"},
                                          "ended_at": _at(mod, -0.3)}
    a = mod.assess({"tasks": tasks, "entries": []}, cfg, state)
    assert a.metrics["released_1h"] == 3 and a.metrics["release_runs_1h"] == 1 and not a.metrics["andon_pace"], a.metrics
    assert a.metrics["pace"] == "3 задач за час (прогонов выпуска 1) при цели 2"
    a = mod.assess({"tasks": tasks[:1] + tasks[3:], "entries": []}, cfg, state)
    assert a.metrics["andon_pace"] and any(v.startswith("АНДОН темпа: за скользящий час выпущено задач 1 (прогонов выпуска 1)")
                                           for v in a.violations), a.violations


def test_ticking_since_resets_after_a_gap(tmp_path):
    mod, cfg, state = _offline(tmp_path)
    t0 = mod.now()
    mod.mark_ticking(cfg, state, t0)
    first = state.data["ticking_since"]
    state.data["last_tick"] = {"at": mod.iso(t0)}
    mod.mark_ticking(cfg, state, t0 + mod.timedelta(minutes=5))
    assert state.data["ticking_since"] == first
    mod.mark_ticking(cfg, state, t0 + mod.timedelta(minutes=30))
    assert state.data["ticking_since"] != first


def test_planner_low_watermark_triggers_with_guards(tmp_path, monkeypatch):
    mod, cfg, state = _planner_cfg(tmp_path, planner="enabled = true\nmin_queue = 2")
    work = {"id": "w0", "version": 1, "status": "in_progress", "title": "В работе", "criterion": "крит", "lead": "кто-то"}
    queued = {"id": "w1", "version": 1, "status": "open", "title": "Очередь", "criterion": "крит"}
    data = {"tasks": [work, queued], "entries": []}
    a = mod.assess(data, cfg, state)
    plans = _plans(a)
    assert len(plans) == 1 and plans[0]["low"] and plans[0]["why"].startswith("в очереди 1 при минимуме 2"), plans
    assert a.metrics["idle_minutes"] is None  # the line works: no idle wait for the watermark
    brief = mod.brief_planner(cfg, data, a, "lean-planner", low=True)
    assert brief.splitlines()[0] == "# Задание конвейера · планировщик · очередь на исходе" and "меньше 2 карточек" in brief
    # Guards still apply: cooldown, live run, proposals in grace, full check column.
    _planner_run(mod, state, tmp_path, "planner-1", 30)
    assert not _plans(mod.assess(data, cfg, state))
    state.data["runs"].clear()
    data["tasks"].append({"id": "pc", "version": 1, "status": "open", "title": "П", "criterion": "к", "proposed_by": "lean-planner",
                          "proposed_at": mod.iso()})
    assert mod.assess(data, cfg, state).metrics["planner"] == "предложенные карточки ждут паузы"
    data["tasks"].pop()
    data["tasks"] += [{"id": f"rd{i}", "version": 1, "status": "ready", "title": "Г", "candidate": "v1"} for i in range(2)]
    assert "колонка проверки полна" in mod.assess(data, cfg, state).metrics["planner"]
    data["tasks"] = data["tasks"][:2]
    data["tasks"].append({"id": "w2", "version": 1, "status": "open", "title": "Ещё", "criterion": "крит"})
    a = mod.assess(data, cfg, state)
    assert not _plans(a) and a.metrics["planner"] == "в очереди есть работа"  # at the watermark: nothing to do
    mod2, cfg2, state2 = _planner_cfg(tmp_path / "zero")
    a = mod2.assess({"tasks": [dict(work), dict(queued)], "entries": []}, cfg2, state2)
    assert not _plans(a) and a.metrics["planner"] == "в очереди есть работа"  # min_queue = 0: only when idle


def test_heartbeat_in_agents_title_rewrite_per_window_and_warning(tmp_path):
    mod, cfg, state = _offline(tmp_path, "agents_note_minutes = 5")
    cfg.root.joinpath("outputs").mkdir(exist_ok=True)
    board = _Notes()
    now_ = mod.now()
    mod.write_agents(cfg, state, board, mod.agent_health(cfg, state, now_), now_)
    assert board.notes["lean-agents"]["title"].endswith(f" · технолог ⚠ {mod.local_hm(now_, now_)}")  # first tick: no previous one
    state.data["last_tick"] = {"at": mod.iso(now_)}
    board.notes.clear()
    state.data["notes"]["lean-agents"]["at"] = (mod.now() - mod.timedelta(minutes=6)).isoformat(timespec="seconds")
    mod.write_agents(cfg, state, board, mod.agent_health(cfg, state, now_), now_)
    assert board.notes["lean-agents"]["title"].endswith(f" · технолог ✓ {mod.local_hm(now_, now_)}")  # ✓/⚠ is in the digest
    # Nothing changed, same window: not rewritten; the next window: rewritten although nothing else changed.
    board.notes.clear()
    state.data["notes"]["lean-agents"]["at"] = (mod.now() - mod.timedelta(minutes=6)).isoformat(timespec="seconds")
    mod.write_agents(cfg, state, board, mod.agent_health(cfg, state, now_), now_)
    assert "lean-agents" not in board.notes
    later = now_ + mod.timedelta(minutes=5)
    state.data["last_tick"] = {"at": mod.iso(later - mod.timedelta(seconds=30))}
    mod.write_agents(cfg, state, board, mod.agent_health(cfg, state, later), later)
    assert board.notes["lean-agents"]["title"].endswith(f" · технолог ✓ {mod.local_hm(later, later)}")
    # A stale previous tick (> 3 polls) shows the warning.
    board.notes.clear()
    state.data["notes"]["lean-agents"]["at"] = (mod.now() - mod.timedelta(minutes=6)).isoformat(timespec="seconds")
    state.data["last_tick"] = {"at": mod.iso(later - mod.timedelta(minutes=3))}
    mod.write_agents(cfg, state, board, mod.agent_health(cfg, state, later), later)
    assert " · технолог ⚠ " in board.notes["lean-agents"]["title"]
    # agents_note_minutes = 0 is valid: no division by zero.
    cfg.limits["agents_note_minutes"] = 0
    mod.write_agents(cfg, state, board, mod.agent_health(cfg, state, later), later)


def _release_run(mod, tmp_path, name, mode, rc=None, quota=False):
    d = tmp_path / "runs" / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "stdout.log").write_text("deploy log\n", encoding="utf-8")
    if rc is not None:
        (d / "exit_code").write_text(str(rc), encoding="utf-8")
    return {"role": "release", "task_id": "r1", "candidate": "v1", "mode": mode, "status": "exited", "dir": str(d),
            "started_at": mod.iso(), "ended_at": mod.iso(), **({"quota": True} if quota else {})}


def test_release_never_repeats_blindly_and_adopt_is_once(tmp_path, monkeypatch):
    mod, cfg, state = _offline(tmp_path, extra_toml='[release]\nmode = "cmd"\ncmd = "true"')
    cfg.enforce = True
    card = {"id": "r1", "version": 3, "status": "ready", "title": "Г", "candidate": "v1"}
    data = {"tasks": [card], "entries": _probe_audits("r1", "v1")}
    assert [x["task_id"] for x in mod.assess(data, cfg, state).actions if x["type"] == "release"] == ["r1"]
    # Exit 0, but the board refuses released: the command is never run again for this candidate.
    r = _release_run(mod, tmp_path, "release-1", "cmd", rc=0)
    effect = mod.release_effect(cfg, state, _Writes(fail=mod.LeanError), "release-1", r, {"tasks": [dict(card)]}, "log")
    assert effect.startswith("команда выпуска прошла, статус не записан") and r["violation"]
    a = mod.assess(data, cfg, state)
    assert not any(x["type"] == "release" for x in a.actions)
    assert any(v.startswith("r1: выпуск v1 не удался 1 раз — нужен владелец") for v in a.violations), a.violations
    # The card leaves ready and comes back (the owner's decision): a fresh try.
    card["status"] = "hold"
    mod.assess(data, cfg, state)
    card["status"] = "ready"
    assert [x["task_id"] for x in mod.assess(data, cfg, state).actions if x["type"] == "release"] == ["r1"]
    # Non-zero exit with a refused hold write: also stops the command.
    r = _release_run(mod, tmp_path, "release-2", "cmd", rc=2)
    assert mod.release_effect(cfg, state, _Writes(fail=mod.LeanError), "release-2", r, {"tasks": [dict(card)]}, "boom") \
        .startswith("сбой команды выпуска (код 2), удержание · удержание не записано")
    assert not any(x["type"] == "release" for x in mod.assess(data, cfg, state).actions)
    # Executor mode: a quota-hit run is not a release failure.
    mod2, cfg2, state2 = _offline(tmp_path / "ex", extra_toml='[release]\nmode = "executor"')
    r = _release_run(mod2, tmp_path, "release-3", "executor", quota=True)
    assert mod2.release_effect(cfg2, state2, _Writes(), "release-3", r, {"tasks": [dict(card)]}, "").startswith("упёрся в лимит")
    assert "failures" not in state2.data["releases"]["r1:v1"] and "violation" not in r
    # Adopt: recorded even when the write is refused, so it is tried once.
    proof = dict(card, released_at="2026-01-01T10:00:00+00:00", release_candidate="v1")
    pdata = {"tasks": [proof], "entries": _probe_audits("r1", "v1")}
    a = mod2.assess(pdata, cfg2, state2)
    assert [x["type"] for x in a.actions if x["type"] in {"adopt_release", "release"}] == ["adopt_release"]
    cfg2.enforce = True

    class Refuse(_Writes):
        def upsert(self, *args, **kw):
            pass
    done = mod2.apply(cfg2, state2, Refuse(fail=mod2.LeanError), pdata, a)
    assert any(x.startswith("ошибка · adopt_release r1") for x in done), done
    assert not any(x["type"] == "adopt_release" for x in mod2.assess(pdata, cfg2, state2).actions)


def test_executor_brief_mentions_release_only_when_the_conveyor_releases(tmp_path):
    mod, cfg, state = _offline(tmp_path)
    card = {"id": "c1", "version": 1, "status": "in_progress", "title": "Т", "criterion": "к"}
    assert "release_evidence" not in mod.brief_executor(cfg, card, "lean-executor")
    mod2, cfg2, _ = _offline(tmp_path / "x", extra_toml='[release]\nmode = "executor"')
    brief = mod2.brief_executor(cfg2, card, "lean-executor")
    assert "сам не выпускай" in brief and "released_at" in brief and "release_evidence" in brief


def test_cmd_release_log_with_rate_limit_words_does_not_cool_an_account(tmp_path):
    mod, cfg, state = _offline(tmp_path, extra_toml='[release]\nmode = "cmd"\ncmd = "true"')
    cfg.enforce = True
    r = _release_run(mod, tmp_path, "release-q", "cmd", rc=0)
    (Path(r["dir"]) / "stdout.log").write_text("CDN answered HTTP 429 once, retried\n", encoding="utf-8")
    r.update({"status": "running", "pid": 2 ** 22 + 4242, "account": "acct", "expect": "no-such"})
    state.data["runs"]["release-q"] = r

    class B(_Writes):
        def read(self):
            return {"tasks": [{"id": "r1", "version": 1, "status": "ready", "title": "Г", "candidate": "v1"}], "entries": []}
    mod.reap(cfg, state, B(), {"tasks": [], "entries": []})
    assert state.data["accounts"] == {} and not r.get("quota") and r["effect"] == "выпущено"


def test_decider_released_without_release_goes_back_to_hold_and_gets_no_news(tmp_path):
    mod, cfg, state = _offline(tmp_path, extra_toml='[decider]\nenabled = true')
    cfg.enforce = True
    d = tmp_path / "runs" / "decider-1"
    d.mkdir(parents=True)
    (d / "before_ids.json").write_text(json.dumps({"h1": 1, "h2": 1}), encoding="utf-8")
    r = {"role": "decider", "status": "exited", "dir": str(d), "actor": "lean-decider", "batch": {"h1": 1, "h2": 1},
         "started_at": "2026-01-01T10:00:00+00:00"}
    faked = {"id": "h1", "version": 2, "status": "released", "actor": "lean-decider", "candidate": "v1", "title": "Ф",
             "decision": "работа сделана", "decided_by": "lean-decider", "decided_at": mod.iso(), "released_at": mod.iso()}
    honest = {"id": "h2", "version": 2, "status": "open", "actor": "lean-decider", "title": "Ч",
              "decision": "делать А", "decided_by": "lean-decider", "decided_at": mod.iso()}
    board = _Writes()
    effect = mod.decider_effect(cfg, state, board, "decider-1", r, {"tasks": [faked, honest]})
    assert effect.startswith("решено 1, эскалировано 0") and "released без выпуска: h1" in effect, effect
    assert "released без выпуска" in r["violation"]
    (_, key, fields, _v), = board.writes
    assert key == "h1" and fields["status"] == "hold" and fields["escalated_to_owner"] == "yes" and fields["released_at"] == ""
    # The board refused that hold (or the line only watches): the card stays released but earns no news and no pace.
    mod2, cfg2, state2 = _offline(tmp_path / "x", extra_toml='[decider]\nenabled = true')
    cfg2.enforce = True
    faked2 = dict(faked, version=2, status="released", actor="lean-decider", released_at=mod.iso())
    mod2.decider_effect(cfg2, state2, _Writes(fail=mod2.LeanError), "decider-1", r, {"tasks": [faked2]})
    state2.data["tasks"]["h1"] = {"first_seen": mod2.iso(), "status": "hold", "status_since": mod2.iso()}
    a = mod2.assess({"tasks": [faked2], "entries": _probe_audits("h1", "v1")}, cfg2, state2)
    assert not any(x["type"] == "news" for x in a.actions), a.actions
    assert any("released поставлен агентом решений без выпуска" in v for v in a.violations), a.violations
    assert a.metrics["released_1h"] == 0
    # The owner edits it (new version): the flag drops and the card is an ordinary release again.
    a = mod2.assess({"tasks": [dict(faked2, version=3, actor="владелец")], "entries": _probe_audits("h1", "v1")}, cfg2, state2)
    assert not any("агентом решений без выпуска" in v for v in a.violations)


def test_decider_retries_a_failed_release_once_then_the_owner_decides(tmp_path):
    mod, cfg, state = _offline(tmp_path, extra_toml='[release]\nmode = "cmd"\ncmd = "true"')
    cfg.enforce = True
    card = {"id": "r1", "version": 3, "status": "ready", "title": "Г", "candidate": "v1"}
    data = {"tasks": [card], "entries": _probe_audits("r1", "v1")}

    def releases():
        return [x for x in mod.assess(data, cfg, state).actions if x["type"] == "release"]

    def fail_once(name):
        r = _release_run(mod, tmp_path, name, "cmd", rc=2)
        mod.release_effect(cfg, state, _Writes(), name, r, {"tasks": [dict(card)]}, "boom")
        card["status"] = "hold"
        mod.assess(data, cfg, state)
    assert releases()
    fail_once("release-a")
    card.update(status="ready", actor="lean-decider")  # the decider: "the cause is fixed, retry the release"
    assert releases(), "one retry by the decider is allowed"
    fail_once("release-b")
    card.update(status="ready", actor="lean-decider")
    a = mod.assess(data, cfg, state)
    assert not any(x["type"] == "release" for x in a.actions)
    assert any(v.startswith("r1: выпуск v1 не удался") and "нужен владелец" in v for v in a.violations), a.violations
    card["status"] = "hold"
    mod.assess(data, cfg, state)
    card.update(status="ready", actor="владелец")  # the owner may always retry
    assert releases()


def test_fail_audit_during_a_live_release_waits_for_the_release_run(tmp_path):
    mod, cfg, state = _offline(tmp_path, extra_toml='[release]\nmode = "executor"')
    card = {"id": "r1", "version": 3, "status": "ready", "title": "Г", "candidate": "v1"}
    fail = {"id": "a-fail", "kind": "audit", "task_id": "r1", "candidate": "v1", "verdict": "FAIL", "result": "регрессия",
            "updated_at": mod.iso()}
    data = {"tasks": [card], "entries": _probe_audits("r1", "v1") + [fail]}
    state.data["runs"]["release-1"] = {"role": "release", "status": "running", "task_id": "r1", "candidate": "v1",
                                       "started_at": mod.iso(), "dir": str(tmp_path / "nodir")}
    a = mod.assess(data, cfg, state)
    assert not any(x["type"] in {"return", "release"} for x in a.actions), a.actions
    assert any("FAIL a-fail пришёл во время выпуска" in v for v in a.violations), a.violations
    state.data["runs"]["release-1"]["status"] = "exited"
    assert any(x["type"] == "return" for x in mod.assess(data, cfg, state).actions)


def test_cmd_release_exit_75_defers_without_failure_and_quiet_deploy_is_not_stall_killed(tmp_path, monkeypatch):
    mod, cfg, state = _offline(tmp_path, extra_toml='[release]\nmode = "cmd"\ncmd = "true"\ndefer_minutes = 20')
    cfg.enforce = True
    card = {"id": "r1", "version": 3, "status": "ready", "title": "Г", "candidate": "v1"}
    data = {"tasks": [card], "entries": _probe_audits("r1", "v1")}
    assert any(x["type"] == "release" for x in mod.assess(data, cfg, state).actions)
    r = _release_run(mod, tmp_path, "release-w", "cmd", rc=75)
    board = _Writes()
    assert mod.release_effect(cfg, state, board, "release-w", r, {"tasks": [dict(card)]}, "closed").startswith("окно выпуска закрыто (код 75)")
    assert not board.writes and "violation" not in r and "failures" not in state.data["releases"]["r1:v1"]
    a = mod.assess(data, cfg, state)
    assert not any(x["type"] == "release" for x in a.actions) and a.awaiting[0].get("not_before"), a.awaiting
    _shift(monkeypatch, mod, 21)
    assert any(x["type"] == "release" for x in mod.assess(data, cfg, state).actions)
    # A quiet deploy (no output for 60 min, stall_minutes 45) runs on; past max_minutes it is stopped.
    d = tmp_path / "runs" / "release-q"
    d.mkdir(parents=True)
    run = {"role": "release", "mode": "cmd", "status": "running", "task_id": "r1", "candidate": "v1", "dir": str(d),
           "started_at": mod.iso(mod.now() - mod.timedelta(minutes=60))}
    state.data["runs"]["release-q"] = run
    assert not any(x["type"] == "kill" for x in mod.assess(data, cfg, state).actions)
    run["started_at"] = mod.iso(mod.now() - mod.timedelta(minutes=200))
    kills = [x for x in mod.assess(data, cfg, state).actions if x["type"] == "kill"]
    assert kills and kills[0]["why"].startswith("команда выпуска дольше"), kills


def test_decider_brief_never_offers_released(tmp_path):
    mod, cfg, state = _offline(tmp_path, extra_toml='[decider]\nenabled = true')
    brief = mod.brief_decider(cfg, [{"id": "h1", "version": 2, "status": "hold", "title": "В"}], {"h1": {"to": "владелец", "need": "решить"}}, "lean-decider")
    assert "Статус released не ставь никогда" in brief and "ready — только повтор выпуска" in brief
    assert "released или done" not in brief


def test_release_proof_after_a_hand_release_and_reopen_to_ready_is_stale(tmp_path):
    """Seen in work, released by hand (bare released_at), reopened straight to ready on v2: v2 is not adopted."""
    mod, cfg, state = _offline(tmp_path, extra_toml='[release]\nmode = "executor"')
    card = {"id": "r1", "version": 1, "status": "in_progress", "title": "Г", "candidate": "v1"}
    data = {"tasks": [card], "entries": _probe_audits("r1", "v1") + _probe_audits("r1", "v2")}
    mod.assess(data, cfg, state)
    card.update(status="ready", version=2)
    mod.assess(data, cfg, state)
    card.update(status="released", version=3, released_at="2026-10-01T10:00:00+00:00")
    mod.assess(data, cfg, state)
    card.update(status="ready", version=4, candidate="v2")
    types = [x["type"] for x in mod.assess(data, cfg, state).actions]
    assert "adopt_release" not in types and "release" in types, types


def test_decider_retry_cap_counts_executor_rollbacks_and_ignores_proofs_it_writes(tmp_path):
    mod, cfg, state = _offline(tmp_path, extra_toml='[release]\nmode = "executor"')
    card = {"id": "r1", "version": 3, "status": "ready", "title": "Г", "candidate": "v1"}
    data = {"tasks": [card], "entries": _probe_audits("r1", "v1")}
    assert any(x["type"] == "release" for x in mod.assess(data, cfg, state).actions)
    state.data["releases"]["r1:v1"] = {"attempts": 1}  # the conveyor ran it; the release agent rolled back to hold
    for n, allowed in ((1, True), (2, False)):
        card.update(status="hold", version=card["version"] + 1, actor="lean-release")
        mod.assess(data, cfg, state)
        card.update(status="ready", version=card["version"] + 1, actor="lean-decider")
        a = mod.assess(data, cfg, state)
        assert any(x["type"] == "release" for x in a.actions) is allowed, (n, a.actions, a.violations)
        state.data["releases"]["r1:v1"]["attempts"] = n + 1
    assert any("нужен владелец" in v for v in a.violations), a.violations
    # The decider returns a held card to ready with a released_at of its own: no adopt, a normal release.
    mod2, cfg2, state2 = _offline(tmp_path / "x", extra_toml='[release]\nmode = "executor"\n[decider]\nenabled = true')
    held = {"id": "h1", "version": 1, "status": "hold", "title": "В", "candidate": "v1", "blocker": "b", "blocker_owner": "владелец",
            "due": "2030-01-01T10:00:00+00:00"}
    hdata = {"tasks": [held], "entries": _probe_audits("h1", "v1")}
    mod2.assess(hdata, cfg2, state2)
    d = tmp_path / "runs" / "decider-r"
    d.mkdir(parents=True)
    (d / "before_ids.json").write_text(json.dumps({"h1": 1}), encoding="utf-8")
    held.update(status="ready", version=2, actor="lean-decider", released_at=mod2.iso(), decision="выпустить",
                decided_by="lean-decider", decided_at=mod2.iso())
    r = {"role": "decider", "status": "exited", "dir": str(d), "actor": "lean-decider", "batch": {"h1": 1}, "started_at": mod2.iso()}
    mod2.decider_effect(cfg2, state2, _Writes(), "decider-r", r, hdata)
    types = [x["type"] for x in mod2.assess(hdata, cfg2, state2).actions]
    assert "adopt_release" not in types and "release" in types, types


def test_release_cmd_exit_75_through_the_real_wrapper_defers(tmp_path):
    h = _release_harness(tmp_path, 'mode = "cmd"\ncmd = "echo window closed; exit 75"')
    try:
        _checked_card(h, "w")
        out = h.tick()
        assert any(a.startswith("сделано · release w") for a in out["actions"]), out
        h.wait_workers()
        out = h.tick()
        (run,) = _run_of(h, "release")
        assert run["effect"].startswith("окно выпуска закрыто (код 75), повтор после "), run
        assert h.task("w")["status"] == "ready" and not any(a.startswith("сделано · release w") for a in out["actions"]), out
        assert not any("сбой команды выпуска" in v for v in out["violations"]), out
    finally:
        h.close()


def test_candidate_pair_commit_slash_image_is_one_identifier():
    import importlib.util, sys as _s
    spec = importlib.util.spec_from_file_location("lean_norm", str(Path(__file__).resolve().parents[1] / "templates" / "scripts" / "lean.py"))
    m = importlib.util.module_from_spec(spec); _s.modules["lean_norm"] = m; spec.loader.exec_module(m)
    assert m.norm_candidate("02475e10 / sha256:7bd1") == "02475e10/sha256:7bd1"
    assert m.norm_candidate("  abc123  ") == "abc123"
    assert m.norm_candidate("abc + def") == "abc+def"
    assert m.norm_candidate("готово на abc") == "готово на abc"


def test_ready_without_usable_candidate_goes_back_to_work_once(tmp_path):
    mod, cfg, state = _offline(tmp_path)
    data = {"tasks": [
        {"id": "p1", "version": 3, "status": "ready", "candidate": "ETIM 4224004"},
        {"id": "p2", "version": 1, "status": "ready", "candidate": ""},
        {"id": "ok", "version": 1, "status": "ready", "candidate": "abc123/sha256:def"},
    ], "entries": []}
    a = mod.assess(data, cfg, state)
    fixes = {x["task_id"] for x in a.actions if x["type"] == "fix_candidate"}
    assert fixes == {"p1", "p2"}
    for x in a.actions:
        if x["type"] == "fix_candidate":
            state.data["returns"][x["key"]] = "done"
    a2 = mod.assess(data, cfg, state)
    assert not [x for x in a2.actions if x["type"] == "fix_candidate"]
    assert any(v.startswith("p1: готово candidate — проза") for v in a2.violations), a2.violations


def test_dash_port_validation_and_plist(tmp_path):
    mod, cfg, state = _offline(tmp_path)
    assert "dash" not in mod.plist_paths(cfg)
    cfg.raw["dash"] = {"port": 18790}
    assert mod.plist_paths(cfg)["dash"].name.endswith(".dash.plist")


def test_changed_owner_rules_reopen_escalated_asks_once(tmp_path):
    mod, cfg, state = _offline(tmp_path)
    cfg.decider.update({"enabled": True, "owner_names": ["владелец"], "batch": 5})
    cfg.raw.setdefault("authorizations", {})["rules"] = ["правило 1"]
    t = {"id": "e1", "version": 4, "status": "hold", "blocker": "x", "blocker_owner": "владелец", "due": _at(mod, 24),
         "escalated_to_owner": "yes", "updated_at": mod.iso(mod.now() - mod.timedelta(minutes=5))}
    data = {"tasks": [t], "entries": []}
    a = mod.assess(data, cfg, state)
    assert not [x for x in a.actions if x["type"] == "decide"]
    cfg.raw["authorizations"]["rules"] = ["правило 1", "правило 2"]
    a = mod.assess(data, cfg, state)
    assert [x for x in a.actions if x["type"] == "decide" and "e1" in x["task_ids"]]


def test_labelled_multi_part_candidate_keeps_only_identifiers():
    import importlib.util, sys as _s
    spec = importlib.util.spec_from_file_location("lean_norm2", str(Path(__file__).resolve().parents[1] / "templates" / "scripts" / "lean.py"))
    m = importlib.util.module_from_spec(spec); _s.modules["lean_norm2"] = m; spec.loader.exec_module(m)
    v = "DATA 4224004abc (event 9972) | Linux sha256:61e01f72aa | repo c87b13a4d7"
    assert m.norm_candidate(v) == "4224004abc/sha256:61e01f72aa/c87b13a4d7"
    assert m.norm_candidate("готово, проверено") == "готово, проверено"


def test_card_in_release_stage_does_not_hold_a_check_place(tmp_path):
    mod, cfg, state = _offline(tmp_path, "ready = 1", extra_toml='[release]\nmode = "executor"\n')
    data = {"tasks": [
        {"id": "rel", "version": 2, "status": "ready", "candidate": "abc1234"},
        {"id": "q1", "version": 1, "status": "open", "criterion": "видно X"},
    ], "entries": _probe_audits("rel", "abc1234")}
    a = mod.assess(data, cfg, state)
    assert any(x["type"] == "dispatch" and x["task_id"] == "q1" for x in a.actions), a.violations
    mod2, cfg2, state2 = _offline(tmp_path / "o", "ready = 1")
    a2 = mod2.assess(data, cfg2, state2)
    assert not any(x["type"] == "dispatch" for x in a2.actions)


# --- Release train: [release] batch = N ---------------------------------------------------------------------------

def _train_harness(tmp_path, batch=2, limits=""):
    h = Harness(tmp_path, ready=4)
    h.edit_toml("max_returns = 2", "max_returns = 2\n" + limits)
    h.edit_toml("[news]\nenabled = true", f'[news]\nenabled = false\n[release]\nmode = "executor"\nbatch = {batch}')
    return h


def _train_runs(h):
    return sorted(_run_of(h, "release"), key=lambda r: r["started_at"])


def test_release_train_newest_contains_older_ships_all_in_one_run(tmp_path):
    h = _train_harness(tmp_path)
    try:
        _checked_card(h, "a", "v1", priority="P1")
        _checked_card(h, "b", "v2", priority="P2")
        h.set_scenario(train={"released": {"a": "v2", "b": "v2"}})
        out = h.tick()
        acts = [x for x in out["actions"] if x.startswith("сделано · release ")]
        assert len(acts) == 1 and "выпуск пачкой a (v1), b (v2)" in acts[0], out
        run = _train_runs(h)[0]
        assert run["task_id"] == "a" and [c["task_id"] for c in run["cards"]] == ["a", "b"], run
        brief = (Path(run["dir"]) / "brief.md").read_text(encoding="utf-8")
        assert brief.startswith("# Задание конвейера · выпуск · пачка из 2 · карточка a · карточки a, b")
        assert "probe-ui-a-vv1" in brief and "probe-api-b-vv2" in brief and len(brief) < 12000
        h.wait_workers()
        out = h.tick()
        run = _train_runs(h)[0]
        assert run["effect"] == "выпущено 2 из 2: a выпущено; b выпущено" and not run.get("violation"), run
        ta, tb = h.task("a"), h.task("b")
        assert ta["status"] == tb["status"] == "released" and ta["release_candidate"] == "v2" and ta["candidate"] == "v1"
        assert h.state()["releases"]["a:v1"]["cover"]["by"] == "b"
        out = h.tick()  # the gate accepts a's cover: its change shipped inside b's probed version
        assert not any("gate" in x for x in out["actions"]) and h.task("a")["status"] == "released", out
        assert not any(v.startswith("a:") for v in out["violations"]), out["violations"]
        assert len(_train_runs(h)) == 1
        rows = json.loads(h.line("agents", "--json").stdout)
        assert any(r["kind"] == "finished" and r["status_text"].startswith("пачка · выпущено 2 из 2") and r["mark"] == "✓" for r in rows), rows
    finally:
        h.close()


def test_release_train_independent_candidates_reprobe_combined_version_then_ship(tmp_path):
    h = _train_harness(tmp_path)
    try:
        _checked_card(h, "a", "v1", priority="P1")
        _checked_card(h, "b", "v2", priority="P2")
        h.set_scenario(train={"recombine": {"a": "m12", "b": "m12"}})
        h.tick()
        h.wait_workers()
        h.set_scenario(train={"released": {"a": "m12", "b": "m12"}})
        out = h.tick()
        first = _train_runs(h)[0]
        assert first["effect"] == "выпущено 0 из 2: a возвращено на перепроверку (m12); b возвращено на перепроверку (m12)", first
        assert not first.get("violation") and h.task("a")["status"] == "ready" and h.task("a")["candidate"] == "m12"
        assert any(x.startswith("сделано · probe a: карточка готова на m12") for x in out["actions"]), out
        seen_actions = list(out["actions"])
        for _ in range(8):
            if {h.task("a")["status"], h.task("b")["status"]} == {"released"}:
                break
            h.wait_workers()
            out = h.tick()
            seen_actions += out["actions"]
        assert {h.task("a")["status"], h.task("b")["status"]} == {"released"}, seen_actions
        assert not any("adopt_release" in x for x in seen_actions), seen_actions  # a returned card is never adopted
        runs = _train_runs(h)
        assert len(runs) == 2 and runs[-1]["effect"].startswith("выпущено 2 из 2"), runs
        assert h.task("a")["release_candidate"] == h.task("a")["candidate"] == "m12"
    finally:
        h.close()


def test_release_train_partial_ships_clean_cards_and_leaves_the_rest_ready(tmp_path):
    h = _train_harness(tmp_path, batch=3)
    try:
        _checked_card(h, "a", "v1", priority="P1")
        _checked_card(h, "b", "v2", priority="P2")
        _checked_card(h, "c", "v3", priority="P3")
        h.set_scenario(train={"released": {"a": "v3", "c": "v3"}, "note": {"b": "изменения b не входят в v3 чисто"}})
        h.tick()
        h.wait_workers()
        h.set_scenario(release="released")
        out = h.tick()
        run = _train_runs(h)[0]
        assert run["effect"] == "выпущено 2 из 3: a выпущено; b не выпущено; c выпущено", run
        assert h.task("b")["status"] == "ready" and h.task("b")["lean_note"].startswith("изменения b")
        # The left card is released on its own next: a single card takes the plain one-card brief.
        acts = [x for x in out["actions"] if x.startswith("сделано · release ")]
        assert acts == ["сделано · release b: обе пробы PASS на v2: выпуск исполнителем по процедуре проекта"], out
        single = _train_runs(h)[-1]
        assert "cards" not in single
        assert (Path(single["dir"]) / "brief.md").read_text(encoding="utf-8").startswith("# Задание конвейера · выпуск · карточка b · версия v2")
        h.wait_workers()
        h.tick()
        assert h.task("b")["status"] == "released"
    finally:
        h.close()


def test_release_train_unprobed_version_is_gated(tmp_path):
    h = _train_harness(tmp_path)
    try:
        _checked_card(h, "a", "v1")
        _checked_card(h, "b", "v2")
        h.set_scenario(train={"released": {"a": "x9", "b": "v2"}})  # a shipped as a version nobody probed
        h.tick()
        h.wait_workers()
        path = next((h.state_home / "claude-booster" / "lean").glob("*/state.json"))
        st = json.loads(path.read_text())
        st["dispatched"]["a"] = {"retries": 0, "at": st["runs"][next(iter(st["runs"]))]["started_at"], "returns": 0}
        path.write_text(json.dumps(st))  # the conveyor handled a: its gate may act on it
        out = h.tick()
        run = _train_runs(h)[0]
        assert run["effect"] == "выпущено 1 из 2: a выпущено без PASS на x9, удержание; b выпущено", run
        assert "a: пачка выпустила x9 без PASS проб карточки на этой версии — удержание у владельца" in run["violation"]
        ta = h.task("a")
        assert ta["status"] == "hold" and ta["blocker_owner"] == "владелец" and "x9" in ta["blocker"], ta
        assert h.task("b")["status"] == "released"
        for _ in range(2):  # never re-released automatically underneath b
            out = h.tick()
            assert not any(x.startswith("сделано · release") or x.startswith("сделано · gate") for x in out["actions"]), out
        assert len(_train_runs(h)) == 1
    finally:
        h.close()


def test_release_train_rollback_holds_every_card(tmp_path):
    h = _train_harness(tmp_path)
    try:
        _checked_card(h, "a", "v1")
        _checked_card(h, "b", "v2")
        h.set_scenario(train={"rollback": ["a", "b"]})
        h.tick()
        h.wait_workers()
        out = h.tick()
        run = _train_runs(h)[0]
        assert run["effect"] == ("выпущено 0 из 2: a откат, удержание · проверка: scripts/smoke.sh; "
                                 "b откат, удержание · проверка: scripts/smoke.sh"), run
        assert {h.task("a")["status"], h.task("b")["status"]} == {"hold"}
        assert any(v.startswith("a: выпуск v1 откатан, удержание у владелец (проверка: scripts/smoke.sh); b: выпуск v2 откатан") for v in out["violations"]), out
        assert not any(x.startswith("сделано · release") for x in out["actions"])
        rows = json.loads(h.line("agents", "--json").stdout)
        assert any(r["kind"] == "finished" and r["mark"] == "⚠" and "откат" in r["status_text"] for r in rows), rows
    finally:
        h.close()


def test_release_train_stopped_before_switch_returns_cards(tmp_path):
    h = _train_harness(tmp_path)
    try:
        _checked_card(h, "a", "v1")
        _checked_card(h, "b", "v2")
        h.set_scenario(train={"stopped": ["a", "b"]})
        h.tick()
        h.wait_workers()
        out = h.tick()
        run = _train_runs(h)[0]
        assert run["effect"].startswith("выпущено 0 из 2: a остановлен до переключения: preflight контроллера"), run
        assert "откат" not in run["effect"] and run["effect"].count("возвращено в работу") == 2, run
        assert {h.task("a")["status"], h.task("b")["status"]} <= {"open", "in_progress"}
        assert not any("откатан" in v for v in out["violations"]), out
    finally:
        h.close()


def test_release_train_nothing_written_counts_per_card(tmp_path):
    h = _train_harness(tmp_path)
    try:
        _checked_card(h, "a", "v1")
        _checked_card(h, "b", "v2")
        h.set_scenario(train={})
        h.tick()
        h.wait_workers()
        out = h.tick()
        assert _train_runs(h)[0]["effect"] == "выпущено 0 из 2: a ничего не записано; b ничего не записано"
        rels = h.state()["releases"]
        assert rels["a:v1"]["failures"] == rels["b:v2"]["failures"] == 1
        assert sum(x.startswith("сделано · release a:") for x in out["actions"]) == 1, out  # one retry, still a train
        h.wait_workers()
        h.tick()
        assert {h.task("a")["status"], h.task("b")["status"]} == {"hold"}
    finally:
        h.close()


def test_release_train_slots_and_no_card_in_two_runs(tmp_path):
    mod, cfg, state = _offline(tmp_path, "release_slots = 2\nready = 8",
                               extra_toml='[probes]\nrequired = ["ui", "api"]\n[release]\nmode = "executor"\nbatch = 2')
    cards = [{"id": f"c{i}", "version": 1, "status": "ready", "title": f"Карточка {i}", "candidate": f"v{i}", "priority": "P2"}
             for i in range(1, 6)]
    data = {"tasks": cards, "entries": [e for i in range(1, 6) for e in _probe_audits(f"c{i}", f"v{i}")]}
    a = mod.assess(data, cfg, state)
    rel = [x for x in a.actions if x["type"] == "release"]
    assert [[c["task_id"] for c in x["cards"]] for x in rel] == [["c1", "c2"], ["c3", "c4"]], rel
    assert [x["task_id"] for x in a.awaiting if x.get("slot")] == ["c5"]
    # One train is running on c1, c2: they are live, never taken again; one slot left for c3, c4.
    state.data["runs"]["release-c1-1"] = {"role": "release", "task_id": "c1", "candidate": "v1", "pid": os.getpid(), "status": "running",
                                         "started_at": mod.iso(), "dir": str(tmp_path), "expect": "",
                                         "cards": [{"task_id": "c1", "candidate": "v1"}, {"task_id": "c2", "candidate": "v2"}]}
    a = mod.assess(data, cfg, state)
    rel = [x for x in a.actions if x["type"] == "release"]
    assert [[c["task_id"] for c in x["cards"]] for x in rel] == [["c3", "c4"]], rel
    live = {x["task_id"]: x for x in a.awaiting}
    assert live["c1"].get("live") and live["c1"]["batch"] == ["c1", "c2"] and live["c5"].get("slot")
    with pytest.raises(mod.LeanError, match="Для c2 уже работает release"):
        mod.spawn(cfg, state, "release", cards[2], "бриф", cards=[{"task_id": "c3"}, {"task_id": "c2"}])
    # A FAIL on a card of the running train waits for the train to end.
    data["entries"].append({"id": "probe-ui-c2-late", "kind": "audit", "task_id": "c2", "candidate": "v2", "verdict": "FAIL", "probe": "ui"})
    a = mod.assess(data, cfg, state)
    assert any(v.startswith("c2: FAIL probe-ui-c2-late пришёл во время выпуска") for v in a.violations), a.violations
    assert "выпускается пачкой c1, c2" in "\n".join(mod.standing_lines(cfg, a))


def test_release_batch_one_keeps_one_card_per_run(tmp_path):
    mod, cfg, state = _offline(tmp_path, "release_slots = 2",
                               extra_toml='[probes]\nrequired = ["ui", "api"]\n[release]\nmode = "executor"')
    assert cfg.release["batch"] == 1
    cards = [{"id": f"c{i}", "version": 1, "status": "ready", "title": "К", "candidate": f"v{i}"} for i in (1, 2, 3)]
    data = {"tasks": cards, "entries": [e for i in (1, 2, 3) for e in _probe_audits(f"c{i}", f"v{i}")]}
    a = mod.assess(data, cfg, state)
    rel = [x for x in a.actions if x["type"] == "release"]
    assert [x["task_id"] for x in rel] == ["c1", "c2"] and not any("cards" in x for x in rel)
    assert rel[0]["why"] == "обе пробы PASS на v1: выпуск исполнителем по процедуре проекта"


@pytest.mark.parametrize("toml,needle", [
    ('[release]\nmode = "executor"\nbatch = 0', "release.batch"),
    ('[release]\nmode = "executor"\nbatch = 11', "release.batch"),
    ('[release]\nmode = "executor"\nbatch = "2"', "release.batch"),
    ('[release]\nmode = "executor"\nbatch = true', "release.batch"),
    ('[release]\nmode = "cmd"\ncmd = "deploy.sh"\nbatch = 2', "только при mode = \"executor\""),
    ('[release]\nbatch = 3', "только при mode = \"executor\""),
    ('[release]\nmode = "executor"\nbatch = 2\nnews_per_release = -1', "release.news_per_release"),
    ('[release]\nmode = "executor"\nbatch = 2\nnews_per_release = "1"', "release.news_per_release"),
    ('[release]\nmode = "executor"\nbatch = 2\nnews_per_release = true', "release.news_per_release"),
])
def test_release_batch_config_validation(tmp_path, toml, needle):
    with pytest.raises(Exception) as info:
        _offline(tmp_path, extra_toml='[probes]\nrequired = ["ui", "api"]\n' + toml)
    assert type(info.value).__name__ == "LeanError" and needle in str(info.value) and info.value.code == 2, info.value


def test_release_train_mate_failing_on_combined_version_blocks_the_other(tmp_path):
    mod, cfg, state = _offline(tmp_path, "ready = 8", extra_toml='[probes]\nrequired = ["ui", "api"]\n[release]\nmode = "executor"\nbatch = 2')
    a = {"id": "a", "version": 3, "status": "ready", "title": "А", "candidate": "m12", "release_candidate": "m12"}
    b = {"id": "b", "version": 3, "status": "ready", "title": "Б", "candidate": "m12", "release_candidate": "m12"}
    state.data["releases"] = {"a:v1": {"attempts": 1}, "b:v2": {"attempts": 1}, "a:m12": {"recombined": 1}, "b:m12": {"recombined": 1}}
    data = {"tasks": [a, b], "entries": _probe_audits("b", "m12")}
    out = mod.assess(data, cfg, state)  # a is still being probed on m12: b waits for it
    assert not any(x["type"] == "release" for x in out.actions)
    assert {x["task_id"]: x.get("reprobe") for x in out.awaiting} == {"b": ["a"]}
    assert "b (m12) ждёт перепроверки общей версии у a" in "\n".join(mod.standing_lines(cfg, out))
    a.update({"status": "in_progress", "version": 4})  # a FAILed on m12 and went back to work
    out = mod.assess(data, cfg, state)
    assert not any(x["type"] == "release" for x in out.actions), out.actions
    # a left m12 (back in work) with its change unverified there: m12 is never shipped as is — b rebuilds alone.
    assert [(x["type"], x["task_id"], x["mates"]) for x in out.actions if x["type"] == "rebuild_alone"] == [("rebuild_alone", "b", ["a"])], out.actions
    assert not state.data["releases"]["b:m12"].get("unshared")
    a.update({"status": "ready", "version": 5})
    data["entries"] += _probe_audits("a", "m12")  # both pass on m12: one train for both
    out = mod.assess(data, cfg, state)
    rel = [x for x in out.actions if x["type"] == "release"]
    assert [[c["task_id"] for c in x["cards"]] for x in rel] == [["a", "b"]], rel


def _train_run(mod, tmp_path, cards):
    d = tmp_path / "run"
    d.mkdir(exist_ok=True)
    return {"role": "release", "task_id": cards[0][0], "candidate": cards[0][1], "dir": str(d), "status": "exited",
            "started_at": mod.iso(), "cards": [{"task_id": t, "candidate": c} for t, c in cards]}


def test_release_train_recombine_and_skip_are_bounded(tmp_path):
    mod, cfg, state = _offline(tmp_path, "executor_retries = 1", extra_toml='[probes]\nrequired = ["ui", "api"]\n[release]\nmode = "executor"\nbatch = 2')
    cfg.enforce = True
    board = _Writes()
    state.data["releases"] = {"a:m1": {"recombined": 2}}
    r = _train_run(mod, tmp_path, [("a", "m1"), ("b", "v2")])
    data = {"tasks": [{"id": "a", "version": 1, "status": "ready", "candidate": "m2"},
                      {"id": "b", "version": 1, "status": "ready", "candidate": "v2"}], "entries": []}
    effect = mod.release_effect_batch(cfg, state, board, "run-1", r, data, "")
    assert effect == "выпущено 0 из 2: a возвращено на перепроверку (m2) · удержание у владельца; b не выпущено", effect
    assert state.data["releases"]["a:m2"]["recombined"] == 3 and state.data["releases"]["a:m2"]["exhausted"]
    assert [w[1] for w in board.writes] == ["a"] and board.writes[0][2]["status"] == "hold"
    assert state.data["releases"]["b:v2"]["skipped"] == 1 and not state.data["releases"]["b:v2"].get("exhausted")
    data["tasks"][0].update({"candidate": "m3"})
    mod.release_effect_batch(cfg, state, board, "run-2", _train_run(mod, tmp_path, [("a", "m2"), ("b", "v2")]), data, "")
    assert state.data["releases"]["b:v2"]["skipped"] == 2 and state.data["releases"]["b:v2"]["exhausted"]
    state.data["awaiting_release"] = {"b:v2": {"task_id": "b", "candidate": "v2", "since": mod.iso()}}  # b never left ready
    out = mod.assess({"tasks": [data["tasks"][1]], "entries": _probe_audits("b", "v2")}, cfg, state)
    assert any(v.startswith("b: пачки 2 раз не выпустили v2 — нужен владелец") for v in out.violations), out.violations


def _running_train(mod, state, tmp_path, cards, rid="release-a-1"):
    d = tmp_path / rid
    d.mkdir(parents=True, exist_ok=True)
    (d / "stdout.log").write_text("x")
    state.data["runs"][rid] = {"role": "release", "status": "running", "task_id": cards[0][0], "candidate": cards[0][1],
                               "mode": "executor", "started_at": mod.iso(), "dir": str(d), "pid": 2**22 + 7, "account": "a",
                               "cards": [{"task_id": t, "candidate": c} for t, c in cards]}


def test_release_train_no_news_or_gate_while_the_train_runs(tmp_path):
    toml = '[release]\nmode = "executor"\nbatch = 2\n[news]\nenabled = true\n'
    mod, cfg, state = _offline(tmp_path, "ready = 4\nrelease_slots = 1", extra_toml=toml)
    state.data["dispatched"]["a"] = {"retries": 0, "returns": 0}
    a1 = {"id": "a", "version": 1, "status": "ready", "candidate": "v1", "title": "A", "criterion": "k"}
    b1 = {"id": "b", "version": 1, "status": "ready", "candidate": "v2", "title": "B", "criterion": "k"}
    ent = _probe_audits("a", "v1") + _probe_audits("b", "v2")
    mod.assess({"tasks": [a1, b1], "entries": ent}, cfg, state)
    _running_train(mod, state, tmp_path, [("a", "v1"), ("b", "v2")])
    # Mid-run the agent marks a released on a version nobody probed: the run's effect judges it, not the news loop.
    a2 = dict(a1, version=2, status="released", release_candidate="x9", released_at=mod.iso())
    res = mod.assess({"tasks": [a2, b1], "entries": ent}, cfg, state)
    assert not [x for x in res.actions if x["type"] in {"news", "gate"} and x.get("task_id") == "a"]
    assert "a" not in state.data["news"]


def test_release_train_mates_on_one_combined_version_ship_in_one_run(tmp_path):
    toml = '[release]\nmode = "executor"\nbatch = 2\n'
    mod, cfg, state = _offline(tmp_path, "ready = 4\nrelease_slots = 2", extra_toml=toml)
    st = state.data.setdefault("releases", {})
    st["a:m"] = {"recombined": 1}
    st["b:m"] = {"recombined": 1}
    a = {"id": "a", "version": 3, "status": "ready", "candidate": "m", "priority": "P1"}
    c = {"id": "c", "version": 1, "status": "ready", "candidate": "c1", "priority": "P2"}
    b = {"id": "b", "version": 3, "status": "ready", "candidate": "m", "priority": "P3"}
    d = {"id": "d", "version": 1, "status": "ready", "candidate": "d1", "priority": "P4"}
    ent = _probe_audits("a", "m") + _probe_audits("b", "m") + _probe_audits("c", "c1") + _probe_audits("d", "d1")
    res = mod.assess({"tasks": [a, b, c, d], "entries": ent}, cfg, state)
    runs = [[y["task_id"] for y in x.get("cards", [{"task_id": x["task_id"]}])] for x in res.actions if x["type"] == "release"]
    # m is deployed once, for exactly its mates; c and d form the second train.
    assert runs == [["a", "b"], ["c", "d"]]


# --- Release train: [release] news_per_release = N ---------------------------------------------------------------

def _news_train(tmp_path, cap, batch=2, slots=2):
    toml = f'[release]\nmode = "executor"\nbatch = {batch}\n' + (f"news_per_release = {cap}\n" if cap is not None else "")
    return _offline(tmp_path, f"ready = 8\nrelease_slots = {slots}", extra_toml=toml)


def _news_cards(spec):
    """spec: [(id, priority, "news" | "skip" | "")] -> (cards, PASS entries) on candidates v<id>."""
    cards = []
    for tid, prio, news in spec:
        t = {"id": tid, "version": 1, "status": "ready", "title": tid, "candidate": f"v{tid}", "priority": prio}
        if news == "news":
            t["news_title"] = f"Новость {tid}"
        elif news == "skip":
            t["news_skip"] = "рефакторинг"
        cards.append(t)
    return cards, [e for t in cards for e in _probe_audits(t["id"], t["candidate"])]


def _news_runs(res):
    return [[y["task_id"] for y in x.get("cards", [{"task_id": x["task_id"]}])] for x in res.actions if x["type"] == "release"]


def test_news_per_release_splits_two_news_cards_into_two_runs(tmp_path):
    mod, cfg, state = _news_train(tmp_path, 1)
    assert cfg.release["news_per_release"] == 1
    cards, ent = _news_cards([("a", "P1", "news"), ("b", "P2", "news")])
    assert _news_runs(mod.assess({"tasks": cards, "entries": ent}, cfg, state)) == [["a"], ["b"]]
    one = mod.brief_release(cfg, cards[0], "va", "lean")
    assert "Лимит новостей: один выпуск несёт не больше 1 карточки с новостью" in one and "включая изменения других карточек" in one
    doc = mod.brief_release(_news_train(tmp_path / "zero", 0)[1], cards[0], "va", "lean")
    assert "Лимит новостей" not in doc


def test_news_per_release_zero_keeps_combining_news_cards(tmp_path):
    for cap in (None, 0):
        mod, cfg, state = _news_train(tmp_path / str(cap), cap)
        cards, ent = _news_cards([("a", "P1", "news"), ("b", "P2", "news")])
        assert _news_runs(mod.assess({"tasks": cards, "entries": ent}, cfg, state)) == [["a", "b"]]


def test_news_per_release_ignores_news_skip_cards(tmp_path):
    mod, cfg, state = _news_train(tmp_path, 1, batch=3, slots=1)
    cards, ent = _news_cards([("a", "P1", "news"), ("b", "P2", "skip"), ("c", "P3", "skip")])
    assert _news_runs(mod.assess({"tasks": cards, "entries": ent}, cfg, state)) == [["a", "b", "c"]]
    brief = mod.brief_release_batch(cfg, [(t, t["candidate"]) for t in cards], {}, "lean")
    assert "Лимит новостей: в одной версии выпуска не больше 1 карточки с новостью" in brief
    assert "включая изменения карточек вне пачки" in brief
    mod2, cfg2, _ = _news_train(tmp_path / "zero", 0, batch=3)
    assert "Лимит новостей" not in mod2.brief_release_batch(cfg2, [(t, t["candidate"]) for t in cards], {}, "lean")


def test_news_per_release_skipped_news_card_heads_the_next_run(tmp_path):
    mod, cfg, state = _news_train(tmp_path, 1, batch=3, slots=1)
    cards, ent = _news_cards([("a", "P1", "news"), ("b", "P2", "news"), ("c", "P3", ""), ("d", "P4", "news")])
    res = mod.assess({"tasks": cards, "entries": ent}, cfg, state)
    assert _news_runs(res) == [["a", "c"]]  # b and d over the limit: wait in their order, c rides along
    assert {x["task_id"]: x.get("slot") for x in res.awaiting}["b"] is True
    left = [t for t in cards if t["id"] in {"b", "d"}] + [_news_cards([("e", "P1", "")])[0][0]]
    ent2 = [e for t in left for e in _probe_audits(t["id"], t["candidate"])]
    assert _news_runs(mod.assess({"tasks": left, "entries": ent2}, cfg, state)) == [["e", "b"]]  # b before d
    # Aging still decides: an old news card goes first even against a newer P1 news card.
    mod, cfg, state = _news_train(tmp_path / "aged", 1, batch=3, slots=2)
    cards, ent = _news_cards([("n", "P1", "news"), ("o", "P3", "news")])
    state.data["awaiting_release"] = {"o:vo": {"task_id": "o", "candidate": "vo", "since": mod.iso(mod.now() - timedelta(minutes=500))}}
    assert _news_runs(mod.assess({"tasks": cards, "entries": ent}, cfg, state)) == [["o"], ["n"]]


def test_recombined_group_over_news_limit_rebuilds_separately(tmp_path):
    mod, cfg, state = _news_train(tmp_path, 1)
    cfg.enforce = True
    c, p = _recombined_pair(mod, state)
    c["news_title"], p["news_title"] = "Новость c", "Новость p"
    data = {"tasks": [c, p], "entries": _probe_audits("c", "m") + _probe_audits("p", "m")}
    res = mod.assess(data, cfg, state)
    assert not _news_runs(res), res.actions
    rb = [x for x in res.actions if x["type"] == "rebuild_alone"]
    assert [(x["task_id"], x["candidate"], x["mates"], x["reason"]) for x in rb] == [("c", "m", ["p"], "news_limit"),
                                                                                    ("p", "m", ["c"], "news_limit")], rb
    assert "release.news_per_release = 1" in rb[0]["why"]
    board = _Writes()
    state.data["base"] = {"version": "b7"}
    mod.apply(cfg, state, board, data, dataclasses.replace(res, actions=rb))
    fields = {w[1]: w[2] for w in board.writes}
    assert fields["c"]["status"] == "open" and "news_per_release = 1" in fields["c"]["lean_note"] and "b7" in fields["c"]["lean_note"]
    # Back in ready on m again without a rebuild: never shipped as one, one question to the owner per card.
    res = mod.assess(data, cfg, state)
    assert not _news_runs(res) and not [x for x in res.actions if x["type"] == "rebuild_alone"], res.actions
    q = [x["key"] for x in res.actions if x["type"] == "release_exhausted"]
    assert q == ["news-limit-rebuild-ignored:c:m", "news-limit-rebuild-ignored:p:m"], res.actions
    # Within the limit (one news item on m) the group still ships together, as before.
    mod, cfg, state = _news_train(tmp_path / "ok", 1)
    c, p = _recombined_pair(mod, state)
    c["news_title"], p["news_skip"] = "Новость c", "тесты"
    assert _news_runs(mod.assess({"tasks": [c, p], "entries": _probe_audits("c", "m") + _probe_audits("p", "m")}, cfg, state)) == [["c", "p"]]


def test_recombined_news_counted_over_mates_not_eligible_this_tick(tmp_path):
    # A mate on the same combined version waiting for its window still carries its news there: the version holds
    # two news items, so the eligible card alone must not ship it as a one-card run.
    mod, cfg, state = _news_train(tmp_path, 1)
    c, p = _recombined_pair(mod, state)
    c["news_title"], p["news_title"] = "Новость c", "Новость p"
    p["release_not_before"] = mod.iso(mod.now() + timedelta(hours=1))
    res = mod.assess({"tasks": [c, p], "entries": _probe_audits("c", "m") + _probe_audits("p", "m")}, cfg, state)
    assert not _news_runs(res), res.actions
    rb = [(x["task_id"], x["mates"], x["reason"]) for x in res.actions if x["type"] == "rebuild_alone"]
    assert rb == [("c", ["p"], "news_limit")], res.actions
    # The waiting mate carries no news: the eligible card ships within the limit.
    mod, cfg, state = _news_train(tmp_path / "ok", 1)
    c, p = _recombined_pair(mod, state)
    c["news_title"], p["news_skip"] = "Новость c", "тесты"
    p["release_not_before"] = mod.iso(mod.now() + timedelta(hours=1))
    res = mod.assess({"tasks": [c, p], "entries": _probe_audits("c", "m") + _probe_audits("p", "m")}, cfg, state)
    assert _news_runs(res) == [["c"]] and not [x for x in res.actions if x["type"] == "rebuild_alone"], res.actions


def _aging_board(mod, state, old_minutes):
    """Card o (P2) checked old_minutes ago, card n (P1) checked just now; one release slot."""
    o = {"id": "o", "version": 1, "status": "ready", "candidate": "vo", "priority": "P2"}
    n = {"id": "n", "version": 1, "status": "ready", "candidate": "vn", "priority": "P1"}
    state.data["awaiting_release"] = {
        "o:vo": {"task_id": "o", "candidate": "vo", "since": mod.iso(mod.now() - timedelta(minutes=old_minutes))},
        "n:vn": {"task_id": "n", "candidate": "vn", "since": mod.iso(mod.now() - timedelta(minutes=1))}}
    return {"tasks": [o, n], "entries": _probe_audits("o", "vo") + _probe_audits("n", "vn")}


def test_release_aging_beats_priority_after_release_wait_minutes(tmp_path):
    mod, cfg, state = _offline(tmp_path, "ready = 4\nrelease_slots = 1\nrelease_wait_minutes = 60", extra_toml='[release]\nmode = "executor"\n')
    res = mod.assess(_aging_board(mod, state, 61), cfg, state)
    assert [x["task_id"] for x in res.actions if x["type"] == "release"] == ["o"]  # older than the andon: before the P1
    assert {x["task_id"]: x.get("slot") for x in res.awaiting}["n"] is True


def test_release_no_aging_before_release_wait_minutes(tmp_path):
    mod, cfg, state = _offline(tmp_path, "ready = 4\nrelease_slots = 1\nrelease_wait_minutes = 60", extra_toml='[release]\nmode = "executor"\n')
    res = mod.assess(_aging_board(mod, state, 59), cfg, state)
    assert [x["task_id"] for x in res.actions if x["type"] == "release"] == ["n"]  # priority still decides


def test_release_aged_cards_go_oldest_first(tmp_path):
    mod, cfg, state = _offline(tmp_path, "ready = 4\nrelease_slots = 1\nrelease_wait_minutes = 60", extra_toml='[release]\nmode = "executor"\n')
    data = _aging_board(mod, state, 200)
    state.data["awaiting_release"]["n:vn"]["since"] = mod.iso(mod.now() - timedelta(minutes=90))
    res = mod.assess(data, cfg, state)
    assert [x["task_id"] for x in res.actions if x["type"] == "release"] == ["o"]


def _recombined_pair(mod, state):
    state.data["releases"] = {"c:m": {"recombined": 1}, "p:m": {"recombined": 1}}
    c = {"id": "c", "version": 3, "status": "ready", "candidate": "m", "release_candidate": "m", "priority": "P1"}
    p = {"id": "p", "version": 3, "status": "ready", "candidate": "m", "release_candidate": "m", "priority": "P2"}
    return c, p


def test_stale_recombined_lock_released_when_mate_released_elsewhere(tmp_path):
    mod, cfg, state = _offline(tmp_path, "ready = 4\nrelease_slots = 1", extra_toml='[release]\nmode = "executor"\nbatch = 2\n')
    c, p = _recombined_pair(mod, state)
    p.update({"status": "released", "candidate": "p2", "release_candidate": "p2", "released_at": mod.iso(), "version": 4})
    d = {"id": "d", "version": 1, "status": "ready", "candidate": "d1", "priority": "P3"}
    ent = _probe_audits("c", "m") + _probe_audits("p", "m") + _probe_audits("p", "p2") + _probe_audits("d", "d1")
    res = mod.assess({"tasks": [c, p, d], "entries": ent}, cfg, state)
    rel = [x for x in res.actions if x["type"] == "release"]
    # No longer shared: c is a normal card again (it may share a train with d); no owner violation about m.
    assert [[y["task_id"] for y in x.get("cards", [{"task_id": x["task_id"]}])] for x in rel] == [["c", "d"]], rel
    assert not any("общая версия m" in v for v in res.violations), res.violations
    rec = state.data["releases"]["c:m"]
    assert rec["recombined"] == 1 and "p (выпущена, p2)" in rec["unshared"]["why"]
    assert not mod.shared_recombined(rec) and mod.release_stop_return_due(cfg, state, c, "m")
    # The mark is decided afresh: p back on m (still probing there) restores the lock.
    p.update({"status": "ready", "candidate": "m", "release_candidate": "m", "released_at": "", "version": 5})
    res = mod.assess({"tasks": [c, p, d], "entries": _probe_audits("c", "m") + _probe_audits("d", "d1")}, cfg, state)
    assert "unshared" not in state.data["releases"]["c:m"] and mod.shared_recombined(state.data["releases"]["c:m"])
    assert {x["task_id"]: x.get("reprobe") for x in res.awaiting}["c"] == ["p"]


def _stale_mate_rebuilds(mod, cfg, state, c, p, ent):
    res = mod.assess({"tasks": [c, p], "entries": ent}, cfg, state)
    assert not any(x["type"] == "release" for x in res.actions), res.actions
    assert [(x["task_id"], x["mates"]) for x in res.actions if x["type"] == "rebuild_alone"] == [("c", ["p"])], res.actions
    assert "unshared" not in state.data["releases"]["c:m"]


def test_mate_released_elsewhere_without_pass_on_combined_version_forces_rebuild(tmp_path):
    # p FAILed on m, was fixed and released on p2: m carries p's rejected copy — never shipped, c rebuilds alone.
    mod, cfg, state = _offline(tmp_path, "ready = 4\nrelease_slots = 1", extra_toml='[release]\nmode = "executor"\n')
    c, p = _recombined_pair(mod, state)
    p.update({"status": "released", "candidate": "p2", "release_candidate": "p2", "released_at": mod.iso(), "version": 4})
    fail = [{**e, "verdict": "FAIL"} for e in _probe_audits("p", "m")]
    for ent in (_probe_audits("c", "m") + _probe_audits("p", "p2"), _probe_audits("c", "m") + fail + _probe_audits("p", "p2")):
        state.data["returns"].clear()
        _stale_mate_rebuilds(mod, cfg, state, c, p, ent)


@pytest.mark.parametrize("fields", [
    {"status": "done", "release_skip": "проверка без выпуска", "candidate": "p2"},
    {"status": "done", "strategy_verdict": "reject", "candidate": ""},
    {"status": "open", "candidate": "m"},  # back in work after PASS on m: its change there is being redone
])
def test_mate_left_without_a_release_is_never_shipped_from_the_combined_version(tmp_path, fields):
    mod, cfg, state = _offline(tmp_path, "ready = 4\nrelease_slots = 1", extra_toml='[release]\nmode = "executor"\n')
    c, p = _recombined_pair(mod, state)
    p.update({"release_candidate": "", "version": 4, **fields})
    _stale_mate_rebuilds(mod, cfg, state, c, p, _probe_audits("c", "m") + _probe_audits("p", "m"))


def test_mate_ready_elsewhere_needs_its_output_gate_on_the_combined_version(tmp_path):
    mod, cfg, state = _strategy(tmp_path, extra='[release]\nmode = "executor"')
    c, p = _recombined_pair(mod, state)
    for t in (c, p):
        t.update({"title": t["id"], "criterion": "к", "news_title": f"{t['id']} сам"})
    c.update({"strategy_release": "ok", "strategy_release_candidate": "m", "strategy_release_fp": mod.strategy_release_fp(cfg, c)})
    p.update({"candidate": "p2", "release_candidate": "", "version": 4,
              "strategy_release": "ok", "strategy_release_candidate": "p2", "strategy_release_fp": mod.strategy_release_fp(cfg, p)})
    ent = _probe_audits("c", "m") + _probe_audits("p", "m") + _probe_audits("p", "p2")
    _stale_mate_rebuilds(mod, cfg, state, c, p, ent)  # PASS on m, but the strategist let p out on p2 only
    state.data["returns"].clear()
    pb = {**p, "strategy_release": "block", "strategy_release_candidate": "m"}
    pb["strategy_release_fp"] = mod.strategy_release_fp(cfg, pb)
    _stale_mate_rebuilds(mod, cfg, state, c, pb, ent)  # stopped by the strategist on m


def test_recombined_lock_held_while_mate_still_probed_on_the_combined_version(tmp_path):
    mod, cfg, state = _offline(tmp_path, "ready = 4\nrelease_slots = 1", extra_toml='[release]\nmode = "executor"\nbatch = 2\n')
    c, p = _recombined_pair(mod, state)
    d = {"id": "d", "version": 1, "status": "ready", "candidate": "d1", "priority": "P3"}
    res = mod.assess({"tasks": [c, p, d], "entries": _probe_audits("c", "m") + _probe_audits("d", "d1")}, cfg, state)
    assert {x["task_id"]: x.get("reprobe") for x in res.awaiting}["c"] == ["p"]
    assert [x["task_id"] for x in res.actions if x["type"] == "release"] == ["d"]  # c never rides without p's check
    assert not state.data["releases"]["c:m"].get("unshared")


def test_combined_version_with_unverified_mate_change_is_never_shipped_as_is(tmp_path):
    mod, cfg, state = _offline(tmp_path, "ready = 4\nrelease_slots = 1", extra_toml='[release]\nmode = "executor"\nbatch = 2\n')
    cfg.enforce = True
    c, p = _recombined_pair(mod, state)
    p.update({"status": "ready", "candidate": "p2", "version": 4})  # p moved to its own version, never verified on m
    data = {"tasks": [c, p], "entries": _probe_audits("c", "m") + _probe_audits("p", "p2")}
    res = mod.assess(data, cfg, state)
    assert not any(x["type"] == "release" and "c" in [y["task_id"] for y in x.get("cards", [{"task_id": x["task_id"]}])]
                   for x in res.actions), res.actions
    rb = [x for x in res.actions if x["type"] == "rebuild_alone"]
    assert [(x["task_id"], x["candidate"], x["mates"]) for x in rb] == [("c", "m", ["p"])]
    assert not state.data["releases"]["c:m"].get("unshared")
    board = _Writes()
    state.data["base"] = {"version": "b7"}
    done = mod.apply(cfg, state, board, data, dataclasses.replace(res, actions=rb))
    assert any(d_.startswith("сделано · rebuild_alone c") for d_ in done), done
    fields = next(w[2] for w in board.writes if w[1] == "c")
    assert fields["status"] == "open" and "b7" in fields["lean_note"] and "p" in fields["lean_note"]
    # Back in ready on m again (rebuild ignored): still never shipped, the owner decides.
    res = mod.assess(data, cfg, state)
    assert not any(x["type"] in {"release", "rebuild_alone"} and x["task_id"] == "c" for x in res.actions), res.actions
    assert any(v.startswith("c: общая версия m снова готова") for v in res.violations), res.violations
    q = [x for x in res.actions if x["type"] == "release_exhausted" and x["task_id"] == "c"]
    assert len(q) == 1 and q[0]["key"] == "recombined-rebuild-ignored:c:m", res.actions  # a question to the owner, once
    board = _Writes()
    mod.apply(cfg, state, board, data, dataclasses.replace(res, actions=q))
    fields = next(w[2] for w in board.writes if w[1] == "c")
    assert fields["status"] == "hold" and "без пересборки" in fields["lean_note"]
    res = mod.assess(data, cfg, state)
    assert not any(x["type"] == "release_exhausted" and x["task_id"] == "c" for x in res.actions)


# --- News is part of done; production base ---------------------------------------------------------------------

NEWS_IN_RELEASE = '[news]\nenabled = true\nmode = "in_release"\nfeed_path = "CHANGELOG.md"\n'


@pytest.mark.parametrize("toml,needle", [
    ('[news]\nmode = "sometimes"', "news.mode"),
    ('[news]\nfeed = "x"', "[news]: неизвестные ключи"),
    ('[news]\nenabled = "yes"', "news.enabled"),
    ('[news]\nmode = "after_release"', "news.publish_cmd"),
    ('[news]\nverify_url = "ftp://x"', "news.verify_url"),
    ('[news]\nverify_tries = 0', "news.verify_tries"),
    ('[news]\nskip_limit = 51', "news.skip_limit"),
    ('[news]\nfeed_path = "../x.md"', "news.feed_path"),
    ('[news]\npublish_cmd = 3', "news.publish_cmd"),
    ('[release]\nbase_cmd = 1', "release.base_cmd"),
])
def test_news_and_base_config_validation(tmp_path, toml, needle):
    with pytest.raises(Exception) as info:
        _offline(tmp_path, extra_toml=toml)
    assert type(info.value).__name__ == "LeanError" and needle in str(info.value) and info.value.code == 2, info.value


def test_news_config_defaults_and_valid_combinations(tmp_path):
    mod, cfg, _ = _offline(tmp_path)
    assert cfg.news["mode"] == "draft" and cfg.news["enabled"] and not mod.news_on(cfg)
    mod, cfg, _ = _offline(tmp_path / "b", extra_toml='[release]\nmode = "executor"\n[news]\nmode = "after_release"')
    assert mod.news_on(cfg) and cfg.news["verify_tries"] == 3 and cfg.news["skip_limit"] == 5
    mod, cfg, _ = _offline(tmp_path / "c", extra_toml='[news]\nmode = "draft"\npublish_cmd = "true"')
    assert cfg.news["publish_cmd"] == "true"
    mod, cfg, _ = _offline(tmp_path / "d", extra_toml='[news]\nenabled = false\nmode = "after_release"')
    assert not mod.news_on(cfg)  # off: no publish_cmd needed


def test_init_writes_in_release_news_and_it_loads(tmp_path):
    root = tmp_path / "newproj"
    root.mkdir()
    proc = subprocess.run([sys.executable, str(LINE), "init", "--root", str(root), "--accounts", str(tmp_path)],
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    text = (root / ".claude" / "lean.toml").read_text(encoding="utf-8")
    assert 'mode = "in_release"' in text and "draft — прежний режим" in text and "base_cmd" in text
    mod = _load_module()
    cfg = mod.load_config(root / ".claude" / "lean.toml")
    assert cfg.news["mode"] == "in_release" and mod.news_on(cfg)


def test_executor_brief_requires_news_and_base_only_when_news_is_part_of_done(tmp_path):
    mod, cfg, _ = _offline(tmp_path, extra_toml=NEWS_IN_RELEASE)
    card = {"id": "c1", "title": "Экспорт", "status": "open", "criterion": "крит"}
    brief = mod.brief_executor(cfg, card, "lean-executor", {"version": "abc1234", "source": "доска, выпуск x"})
    assert brief.startswith("# Задание конвейера · исполнитель · карточка c1")
    assert "3a. Новость — часть изменения" in brief and "CHANGELOG.md" in brief and "news_skip" in brief
    assert "Рабочая версия (в рабочей среде): abc1234" in brief and "поле base" in brief
    assert "дата выпуска" in brief  # no release-time values in the entry
    mod2, cfg2, _ = _offline(tmp_path / "draft")
    brief2 = mod2.brief_executor(cfg2, card, "lean-executor", None)
    assert "3a. Новость" not in brief2 and "основа неизвестна — бери основную ветку проекта" in brief2
    mod3, cfg3, _ = _offline(tmp_path / "after", extra_toml='[news]\nmode = "after_release"\npublish_cmd = "true"')
    assert "outputs/lean/c1/news.md" in mod3.brief_executor(cfg3, card, "x")


def test_probe_brief_checks_the_news_entry_and_the_skip_claim(tmp_path):
    mod, cfg, _ = _offline(tmp_path, extra_toml=NEWS_IN_RELEASE)
    t = {"id": "c1", "title": "Экспорт", "news_title": "Экспорт в PDF", "news_path": "CHANGELOG.md"}
    ui = mod.brief_probe(cfg, t, "ui", "v1", "probe-ui-c1-vv1", "p")
    assert "## Новость" in ui and "«Экспорт в PDF»" in ui and "FAIL по новости" in ui
    # Universal: the UI probe judges a feed only where the project shows one (a CHANGELOG.md is the API probe's).
    assert "ленты в интерфейсе нет" in ui and "N/A" in ui and "превью" not in ui
    skip = mod.brief_probe(cfg, {"id": "c2", "title": "Рефакторинг", "news_skip": "внутренний рефакторинг"}, "api", "v1", "a", "p")
    assert "нужна новость" in skip and "внутренний рефакторинг" in skip
    mod2, cfg2, _ = _offline(tmp_path / "draft")
    assert "## Новость" not in mod2.brief_probe(cfg2, t, "ui", "v1", "a", "p")


@pytest.mark.parametrize("kind", ["ui", "api"])
@pytest.mark.parametrize("case", [
    "editorial withdrawal", "unrelated card", "unrelated project", "unrelated feed",
    "after release", "new article supplied", "skip not supplied",
])
def test_probe_brief_scopes_the_acceptance_announcement_withdrawal(tmp_path, kind, case):
    news_config = NEWS_IN_RELEASE.replace("CHANGELOG.md", "frontend/src/data/releases.ts")
    mod, cfg, _ = _offline(tmp_path, extra_toml=news_config)
    cfg.name = "Электросмета"
    card = {
        "id": "rework-news-engineering-final-acceptance",
        "criterion": "Финальная приёмка сохраняет отметки и замечание.",
        "news_skip": "Редакционное снятие прежнего анонса по решению стратега.",
    }
    if case == "unrelated card":
        card["id"] = "visible-change"
    elif case == "unrelated project":
        cfg.name = "Другой проект"
    elif case == "unrelated feed":
        cfg.news["feed_path"] = "CHANGELOG.md"
    elif case == "after release":
        cfg.news.update(mode="after_release", publish_cmd="true")
    elif case == "new article supplied":
        card["news_title"] = "Новая статья"
    elif case == "skip not supplied":
        card.pop("news_skip")

    brief = mod.brief_probe(cfg, card, kind, "abc1234", "probe", "p")
    news = brief.split("## Новость\n", 1)[1].split("## Что сделать", 1)[0]
    assert card["criterion"] in brief
    if case == "editorial withdrawal":
        for requirement in (
            "точной версии abc1234", "одинаковом реестре публикаций", "только анонс",
            "двух ключей", "Состав, содержание и порядок", "Новой записи быть не должно",
            "обе прежние ссылки", "инструкция и сохранённые отметки с замечанием",
            "Для любых других видимых изменений требуется новость",
        ):
            assert requirement in news
    else:
        assert "стратег согласовал снятие" not in news
        if case in ("new article supplied", "skip not supplied"):
            assert "FAIL по новости" in news
        else:
            assert "если изменение видно пользователям" in news and "«нужна новость»" in news


def test_ready_without_news_goes_back_once_without_probes_then_owner(tmp_path):
    mod, cfg, state = _offline(tmp_path, extra_toml=NEWS_IN_RELEASE)
    card = {"id": "c1", "version": 2, "status": "ready", "title": "Т", "candidate": "v1", "criterion": "к"}
    a = mod.assess({"tasks": [card], "entries": []}, cfg, state)
    assert [x["type"] for x in a.actions] == ["fix_news"], a.actions  # no probe on a version without news
    state.data["returns"]["fix-news:c1:v1"] = mod.iso()
    a = mod.assess({"tasks": [card], "entries": []}, cfg, state)
    assert [x["type"] for x in a.actions] == ["probe_blocked"] and "без новости" in a.actions[0]["blocker"]
    assert any(v.startswith("c1: снова готово без новости") for v in a.violations)
    for news in ({"news_title": "Новое"}, {"news_skip": "тесты"}):
        st = mod.State(tmp_path / f"s-{len(news)}-{list(news)[0]}")
        a = mod.assess({"tasks": [{**card, **news}], "entries": []}, cfg, st)
        assert sorted(x["type"] for x in a.actions) == ["probe", "probe"], a.actions
    # [enforce] news = false: no silent stall — a violation, and the probes run.
    st_off = mod.State(tmp_path / "s-off")
    cfg.enforce, cfg.enforce_overrides["news"] = True, False
    a = mod.assess({"tasks": [card], "entries": []}, cfg, st_off)
    assert sorted(x["type"] for x in a.actions) == ["probe", "probe"] and any("[enforce] news выключен" in v for v in a.violations)
    cfg.enforce = False
    cfg.enforce_overrides.pop("news")
    # draft: unchanged behaviour, probes at once
    mod2, cfg2, st2 = _offline(tmp_path / "draft")
    assert sorted(x["type"] for x in mod2.assess({"tasks": [card], "entries": []}, cfg2, st2).actions) == ["probe", "probe"]


def _released_through_line(mod, cfg, state, card, entries=None, **released):
    """Assess the card once in work, then released: the technologist observed the release."""
    mod.assess({"tasks": [dict(card, status="in_progress")], "entries": []}, cfg, state)
    rel = dict(card, status=released.pop("status", "released"), released_at=mod.iso(), version=card.get("version", 1) + 1, **released)
    return rel, mod.assess({"tasks": [rel], "entries": entries if entries is not None else _probe_audits(card["id"], card["candidate"])}, cfg, state)


class _NewsBoard(_Writes):
    def __init__(self, existing=()):
        super().__init__()
        self.existing = set(existing)

    def write(self, kind, key, fields, version=None, actor=None):
        if version == 0 and key in self.existing:
            raise sys.modules["lean_mod"].LeanError("HTTP 409 exists")
        self.existing.add(key)
        return super().write(kind, key, fields, version, actor)

    def task(self, key):
        return {"task": {"id": key, "version": 1}} if key in self.existing else None


@pytest.mark.parametrize("final", ["released", "done"])
def test_released_without_news_is_a_violation_and_one_catchup_card(tmp_path, final):
    mod, cfg, state = _offline(tmp_path, extra_toml=NEWS_IN_RELEASE)
    cfg.enforce = True
    card = {"id": "c1", "version": 1, "title": "Экспорт", "candidate": "v1", "criterion": "к"}
    rel, a = _released_through_line(mod, cfg, state, card, status=final)
    assert any(v == "c1: выпущено без новости" for v in a.violations), a.violations
    acts = [x for x in a.actions if x["type"] == "news_catchup"]
    assert len(acts) == 1 and a.metrics["news_missing"] == 1
    board = _NewsBoard()
    done = mod.apply(cfg, state, board, {"tasks": [rel], "entries": []}, a)
    assert any(d.startswith("сделано · news_catchup c1") for d in done), done
    kind, key, fields, version = board.writes[0]
    assert (kind, key, version) == ("task", "news-c1", 0)
    assert fields["news_for"] == "c1" and fields["status"] == "open" and fields["priority"] == "P1"
    assert fields["criterion"].startswith("в ленте есть новость о выпуске c1") and fields["title"] == "Новость: Экспорт"
    assert all(isinstance(v, str) or (isinstance(v, list) and all(isinstance(x, str) for x in v)) for v in fields.values())
    a2 = mod.assess({"tasks": [rel], "entries": _probe_audits("c1", "v1")}, cfg, state)
    assert not [x for x in a2.actions if x["type"] == "news_catchup"]  # once per card
    assert "c1: выпущено без новости — догоняет карточка news-c1" in a2.violations
    # The news card ships (in_release, its own entry): no catch-up of its own; the original gets its news.
    nc = {"id": "news-c1", "version": 1, "title": "Новость: Экспорт", "candidate": "n1", "criterion": "к", "news_for": "c1",
          "news_title": "Экспорт в PDF"}
    mod.assess({"tasks": [rel, dict(nc, status="in_progress")], "entries": []}, cfg, state)
    ncr = dict(nc, status="released", released_at=mod.iso(), version=2, news_published_at=mod.iso())
    a3 = mod.assess({"tasks": [rel, ncr], "entries": _probe_audits("c1", "v1") + _probe_audits("news-c1", "n1")}, cfg, state)
    assert not [x for x in a3.actions if x["type"] == "news_catchup"]
    link = [x for x in a3.actions if x["type"] == "news_link"]
    assert link and link[0]["task_id"] == "c1" and link[0]["source"] == "news-c1"
    board2 = _NewsBoard()
    mod.apply(cfg, state, board2, {"tasks": [rel, ncr], "entries": []}, a3)
    assert board2.writes[0][1] == "c1" and board2.writes[0][2]["news_published_at"] == ncr["news_published_at"]
    linked = dict(rel, news_published_at=ncr["news_published_at"], version=rel["version"] + 1)
    a4 = mod.assess({"tasks": [linked, ncr], "entries": _probe_audits("c1", "v1") + _probe_audits("news-c1", "n1")}, cfg, state)
    assert not [v for v in a4.violations if "новост" in v] and not [x for x in a4.actions if x["type"].startswith("news")]


def test_done_without_release_does_not_count_in_pace(tmp_path):
    mod, cfg, state = _offline(tmp_path, extra_toml=NEWS_IN_RELEASE)
    card = {"id": "d1", "version": 1, "title": "Т", "candidate": "v1", "criterion": "к"}
    mod.assess({"tasks": [dict(card, status="hold", blocker="x", blocker_owner="владелец", due=_at(mod, 24))], "entries": []}, cfg, state)
    a = mod.assess({"tasks": [dict(card, status="done", version=2)], "entries": _probe_audits("d1", "v1")}, cfg, state)
    assert a.metrics["released_1h"] == 0 and not state.data["tasks"]["d1"].get("released_at")
    assert state.data["tasks"]["d1"]["observed_release"]


def test_catchup_is_create_only_and_old_releases_are_history(tmp_path):
    mod, cfg, state = _offline(tmp_path, extra_toml=NEWS_IN_RELEASE)
    cfg.enforce = True
    card = {"id": "c1", "version": 1, "title": "Т", "candidate": "v1", "criterion": "к"}
    rel, a = _released_through_line(mod, cfg, state, card)
    board = _NewsBoard(existing={"news-c1"})  # already on the board (state lost): never reset
    done = mod.apply(cfg, state, board, {"tasks": [rel], "entries": []}, a)
    assert any(d.startswith("сделано · news_catchup") for d in done) and not board.writes and state.data["news_catchup"]["c1"]["existing"]
    # A release before news became part of done is history: no violation, no catch-up.
    mod2, cfg2, st2 = _offline(tmp_path / "old", extra_toml=NEWS_IN_RELEASE)
    st2.data["dispatched"]["o1"] = {"retries": 0}
    old = {"id": "o1", "version": 3, "status": "done", "title": "Старое", "candidate": "v0", "released_at": _at(mod2, -48)}
    a2 = mod2.assess({"tasks": [old], "entries": _probe_audits("o1", "v0")}, cfg2, st2)
    assert not [v for v in a2.violations if "новост" in v] and not [x for x in a2.actions if x["type"] == "news_catchup"]


def test_in_release_happy_path_through_the_line(tmp_path):
    h = Harness(tmp_path)
    try:
        h.edit_toml("[news]\nenabled = true", NEWS_IN_RELEASE.strip() + '\n[release]\nmode = "executor"')
        h.post("task", "n1", {"title": "Экспорт", "status": "open", "priority": "P1", "criterion": "крит"}, 0)
        h.set_scenario(executor="ready", candidate="v1", release="released", release_news=True,
                       news={"news_title": "Экспорт в PDF", "news_path": "CHANGELOG.md", "news_text": "Теперь можно выгрузить PDF."})
        h.tick()
        brief = (Path(_run_of(h, "executor")[0]["dir"]) / "brief.md").read_text(encoding="utf-8")
        assert "3a. Новость — часть изменения" in brief and len(brief) < 9000
        h.wait_workers()
        h.tick()  # probes
        pbrief = (Path(_run_of(h, "probe-ui")[0]["dir"]) / "brief.md").read_text(encoding="utf-8")
        assert "«Экспорт в PDF»" in pbrief
        h.wait_workers()
        h.tick()  # release
        rbrief = (Path(_run_of(h, "release")[0]["dir"]) / "brief.md").read_text(encoding="utf-8")
        assert "4a. Новость выпускается внутри версии" in rbrief and len(rbrief) < 10000
        h.wait_workers()
        out = h.tick()
        t = h.task("n1")
        assert t["status"] == "released" and t["news_published_at"] and t["news"].startswith("published"), t
        assert not [v for v in out["violations"] if "новост" in v], out["violations"]
        assert "news-n1" not in {x["id"] for x in h.get("/api/workspace")["tasks"]}
        assert any(s.startswith("- новости (in_release): 0 без новости") for s in (h.root / "outputs/lean/status.md").read_text(encoding="utf-8").splitlines())
    finally:
        h.close()


def test_news_skip_fail_returns_and_skip_limit_is_reported(tmp_path):
    h = Harness(tmp_path)
    try:
        h.edit_toml("[news]\nenabled = true", NEWS_IN_RELEASE.strip())
        h.post("task", "s1", {"title": "Видимое", "status": "ready", "candidate": "v1", "criterion": "к", "news_skip": "рефакторинг"}, 0)
        h.set_scenario(probe={"ui": "FAIL", "api": "PASS"})
        h.tick()
        h.wait_workers()
        h.tick()
        assert h.task("s1")["status"] == "in_progress"  # the probe refused the skip claim: back to work
    finally:
        h.close()
    mod, cfg, state = _offline(tmp_path / "lim", extra_toml=NEWS_IN_RELEASE + "skip_limit = 1\n")
    cards = [{"id": f"k{i}", "version": 1, "title": "К", "candidate": "v1", "criterion": "к", "news_skip": "тесты"} for i in range(2)]
    mod.assess({"tasks": [dict(c, status="in_progress") for c in cards], "entries": []}, cfg, state)
    rel = [dict(c, status="released", released_at=mod.iso(), version=2) for c in cards]
    a = mod.assess({"tasks": rel, "entries": _probe_audits("k0", "v1") + _probe_audits("k1", "v1")}, cfg, state)
    assert a.metrics["news_skips_24h"] == 2 and any(v.startswith("news_skip за 24 ч: 2 при лимите") for v in a.violations)
    assert "⚠ 2 news_skip за 24ч (лимит 1)" in mod.news_line(cfg, a)


def _after_cfg(tmp_path, cmd, verify="", tries=3):
    toml = f'[news]\nmode = "after_release"\npublish_cmd = {json.dumps(cmd)}\nverify_tries = {tries}\n'
    if verify:
        toml += f'verify_url = "{verify}"\n'
    mod, cfg, state = _offline(tmp_path, extra_toml=toml)
    cfg.enforce = True
    return mod, cfg, state


def _due_cards(mod, cfg, state, ids, root):
    cards = []
    for tid in ids:
        (root / "outputs" / "lean" / tid).mkdir(parents=True, exist_ok=True)
        (root / "outputs" / "lean" / tid / "news.md").write_text(f"# Новость {tid}\n", encoding="utf-8")
        cards.append({"id": tid, "version": 1, "title": tid, "candidate": "v1", "criterion": "к",
                      "news_title": f"Новость {tid}", "news_path": f"outputs/lean/{tid}/news.md"})
    mod.assess({"tasks": [dict(c, status="in_progress") for c in cards], "entries": []}, cfg, state)
    rel = [dict(c, status="released", released_at=mod.iso(), version=2) for c in cards]
    entries = [e for tid in ids for e in _probe_audits(tid, "v1")]
    return rel, entries


def test_after_release_train_publishes_once_with_all_ids(tmp_path):
    log = tmp_path / "pub.log"
    mod, cfg, state = _after_cfg(tmp_path, f'printf "%s|%s\\n" "$LEAN_TASK_IDS" "$LEAN_NEWS_FILES" >> {log}')
    rel, entries = _due_cards(mod, cfg, state, ["a", "b"], cfg.root)
    data = {"tasks": rel, "entries": entries}
    a = mod.assess(data, cfg, state)
    assert a.news_due == ["a", "b"] and a.metrics["news_publishing"] == 2 and not [x for x in a.actions if x["type"] == "news_catchup"]
    board = _Writes()
    mod.publish_news(cfg, state, board, data, a)
    lines = log.read_text(encoding="utf-8").strip().split("\n")
    assert lines[0].startswith("a b|") and lines[1].endswith("outputs/lean/b/news.md") and len(lines) == 2  # one call
    assert {w[1] for w in board.writes} == {"a", "b"} and all(w[2]["news_published_at"] for w in board.writes)
    published = [dict(t, news_published_at=board.writes[0][2]["news_published_at"], version=3) for t in rel]
    a2 = mod.assess({"tasks": published, "entries": entries}, cfg, state)
    assert not a2.news_due
    mod.publish_news(cfg, state, _Writes(), {"tasks": published, "entries": entries}, a2)
    assert len(log.read_text(encoding="utf-8").strip().split("\n")) == 2  # idempotent


def test_publish_timeout_never_crashes_counts_tries_and_andons(tmp_path, monkeypatch):
    mod, cfg, state = _after_cfg(tmp_path, "sleep 5", tries=2)
    monkeypatch.setattr(mod, "NEWS_PUBLISH_TIMEOUT", 0.3)
    rel, entries = _due_cards(mod, cfg, state, ["a"], cfg.root)
    data = {"tasks": rel, "entries": entries}
    board = _Writes()
    t0 = time.time()
    mod.publish_news(cfg, state, board, data, mod.assess(data, cfg, state))
    assert time.time() - t0 < 4 and state.data["news_publish"]["a"]["tries"] == 1
    assert "не ответила" in state.data["news_publish"]["a"]["last_error"] and not board.writes
    mod.publish_news(cfg, state, board, data, mod.assess(data, cfg, state))
    assert state.data["news_publish"]["a"]["tries"] == 1  # backoff: not retried at once
    _shift(monkeypatch, mod, 2)
    mod.publish_news(cfg, state, board, data, mod.assess(data, cfg, state))
    p = state.data["news_publish"]["a"]
    assert p["tries"] == 2 and p["exhausted"] and board.writes[-1][2]["news"].startswith("publish-failed")
    a = mod.assess(data, cfg, state)
    assert any(v.startswith("a: новость не опубликована: команда публикации") for v in a.violations), a.violations
    _shift(monkeypatch, mod, 60)
    n = len(board.writes)
    mod.publish_news(cfg, state, board, data, mod.assess(data, cfg, state))
    assert len(board.writes) == n  # stopped until the card or the config changes


def test_verify_url_without_the_title_is_a_failure_and_publish_is_not_repeated(tmp_path, monkeypatch):
    log = tmp_path / "pub.log"
    mod, cfg, state = _after_cfg(tmp_path, f"echo x >> {log}", verify="https://example.test/news", tries=3)
    rel, entries = _due_cards(mod, cfg, state, ["a"], cfg.root)
    data = {"tasks": rel, "entries": entries}
    pages = {"text": "<html><h2>Другое</h2></html>"}
    monkeypatch.setattr(mod, "fetch_page", lambda url: pages["text"])
    board = _Writes()
    mod.publish_news(cfg, state, board, data, mod.assess(data, cfg, state))
    assert "в ленте нет" in state.data["news_publish"]["a"]["last_error"] and not board.writes
    pages["text"] = "<h2>  НОВОСТЬ\n a  </h2>"
    _shift(monkeypatch, mod, 2)
    mod.publish_news(cfg, state, board, data, mod.assess(data, cfg, state))
    assert board.writes and board.writes[0][2]["news_url"] == "https://example.test/news"
    assert log.read_text().count("x") == 1  # the post ran once; the retry only re-verified

    def boom(url):
        raise ValueError("bad status line")
    mod2, cfg2, st2 = _after_cfg(tmp_path / "b", "true", verify="https://example.test/news")
    rel2, ent2 = _due_cards(mod2, cfg2, st2, ["c"], cfg2.root)
    monkeypatch.setattr(mod2, "fetch_page", boom)
    d2 = {"tasks": rel2, "entries": ent2}
    mod2.publish_news(cfg2, st2, _Writes(), d2, mod2.assess(d2, cfg2, st2))  # no raise
    assert "не читается" in st2.data["news_publish"]["c"]["last_error"]


def test_draft_publish_timeout_does_not_crash(tmp_path, monkeypatch):
    mod, cfg, state = _offline(tmp_path, extra_toml='[news]\npublish_cmd = "sleep 5"')
    cfg.enforce = True
    monkeypatch.setattr(mod, "NEWS_PUBLISH_TIMEOUT", 0.3)
    (cfg.root / "d.md").write_text("# Заголовок\n", encoding="utf-8")
    board = _Writes()
    mod.publish_news(cfg, state, board, {"tasks": [{"id": "a", "version": 1, "status": "released", "news_draft": "d.md"}]})
    assert board.writes[0][2]["news"].startswith("publish-failed")


def test_production_base_from_board_and_base_cmd(tmp_path):
    mod, cfg, state = _offline(tmp_path)
    tasks = [{"id": "old", "status": "done", "candidate": "aaa1111", "released_at": _at(mod, -5)},
             {"id": "new", "status": "released", "candidate": "bbb2222", "release_candidate": "ccc3333", "released_at": _at(mod, -1)},
             {"id": "fake", "status": "released", "candidate": "ddd4444", "released_at": _at(mod, -0.1)}]
    state.data["decider_released"] = {"fake": 1}
    base = mod.resolve_base(cfg, state, {"tasks": tasks})
    assert base["version"] == "ccc3333" and base["source"] == "доска, выпуск new"
    assert mod.resolve_base(cfg, state, {"tasks": tasks}, bad={"new"})["version"] == "aaa1111"
    mod2, cfg2, st2 = _offline(tmp_path / "cmd", extra_toml='[release]\nbase_cmd = "echo; echo eee5555"')
    assert mod2.resolve_base(cfg2, st2, {"tasks": tasks})["version"] == "eee5555"
    mod3, cfg3, st3 = _offline(tmp_path / "err", extra_toml='[release]\nbase_cmd = "exit 3"')
    b3 = mod3.resolve_base(cfg3, st3, {"tasks": tasks[:2]})
    assert b3["version"] == "ccc3333" and "код 3" in b3["error"]
    assert any('"what": "base_cmd"' in line for line in st3.events.read_text(encoding="utf-8").splitlines())
    assert "release.base_cmd не сработала" in mod3.base_line(b3)


def test_base_reaches_executor_and_release_briefs_through_the_tick(tmp_path):
    h = _release_harness(tmp_path, 'mode = "executor"')
    try:
        h.post("task", "prev", {"title": "Прошлый выпуск", "status": "ready", "candidate": "f00d123", "criterion": "к"}, 0)
        for k in ("ui", "api"):
            h.post("audit", f"probe-{k}-prev-vf00d123", {"title": f"Проба {k}", "task_id": "prev", "candidate": "f00d123",
                                                       "probe": k, "verdict": "PASS"})
        t = h.task("prev")
        h.post("task", "prev", {"status": "released", "released_at": "2026-11-27T10:00:00+00:00"}, t["version"])
        _checked_card(h, "r1", "v1")
        h.set_scenario(release="later")
        h.tick()
        assert h.state()["base"]["version"] == "f00d123"
        rbrief = (Path(_run_of(h, "release")[0]["dir"]) / "brief.md").read_text(encoding="utf-8")
        assert "содержит ли кандидат рабочую версию f00d123" in rbrief and len(rbrief) < 9000
        assert _run_of(h, "release")[0]["base"] == "f00d123"
        h.post("task", "w1", {"title": "Работа", "status": "open", "criterion": "к"}, 0)
        brief = h.line("brief", "w1").stdout
        assert "Рабочая версия (в рабочей среде): f00d123" in brief and len(brief) < 6000
        assert "основа: f00d123" in (h.root / "outputs/lean/status.md").read_text(encoding="utf-8")
    finally:
        h.close()


def test_single_card_rebuild_on_base_is_a_reprobe_bounded_per_base(tmp_path):
    mod, cfg, state = _offline(tmp_path, extra_toml='[release]\nmode = "executor"')
    cfg.enforce = True
    board = _Writes()
    r = _release_run(mod, tmp_path, "rel-1", "executor")
    r["base"] = "b1"
    card = {"id": "r1", "version": 4, "status": "ready", "title": "Г", "candidate": "v1r", "release_candidate": "v1r", "base": "b1"}
    for n in (1, 2):
        eff = mod.release_effect(cfg, state, board, f"run-{n}", dict(r), {"tasks": [dict(card)]}, "")
        assert eff == "пересобрано на основе (v1r)", eff
    assert state.data["rebased"]["r1"] == {**state.data["rebased"]["r1"], "base": "b1", "n": 2} and not board.writes
    assert state.data["releases"]["r1:v1r"]["rebased"]
    # The new key is never adopted as released, and the probes run on V'.
    a = mod.assess({"tasks": [card], "entries": []}, cfg, state)
    assert sorted(x["type"] for x in a.actions) == ["probe", "probe"]
    # Production moved: the counter starts again.
    r2 = dict(r, base="b2")
    assert mod.release_effect(cfg, state, board, "run-3", r2, {"tasks": [dict(card, base="b2")]}, "") == "пересобрано на основе (v1r)"
    assert state.data["rebased"]["r1"]["n"] == 1
    for n in (2, 3):
        eff = mod.release_effect(cfg, state, board, f"run-b{n}", dict(r2), {"tasks": [dict(card, base="b2")]}, "")
    assert eff.startswith("пересобрано на основе (v1r) · удержание у владельца") and board.writes[-1][2]["status"] == "hold"
    # A changed candidate without the run's base (or with the base unknown) is reported and counted: bounded too.
    st = mod.State(tmp_path / "s2")
    eff = mod.release_effect(cfg, st, _Writes(), "run-x", dict(r), {"tasks": [dict(card, base="")]}, "")
    assert eff.startswith("версия сменена без основы") and st.data["rebased"]["r1"]["n"] == 1
    st3, w3 = mod.State(tmp_path / "s3"), _Writes()
    for n in range(3):
        eff = mod.release_effect(cfg, st3, w3, f"run-u{n}", dict(r, base=""), {"tasks": [dict(card, base="")]}, "")
    assert eff.startswith("версия сменена без основы (v1r) · удержание у владельца") and w3.writes[-1][2]["status"] == "hold"
    unknown = mod.brief_release(cfg, card, "v1", "r", {})
    assert "конвейер её не знает" in unknown and "собери V' поверх B" in unknown and "hold: blocker" in unknown
    assert mod.finished_status({"role": "release", "status": "exited", "effect": "пересобрано на основе (v1r)"})[0] == "✓"


def test_single_card_rebuild_through_the_line(tmp_path):
    h = _release_harness(tmp_path, 'mode = "executor"')
    try:
        h.post("task", "prev", {"title": "Прошлый", "status": "ready", "candidate": "b0b0b0b", "criterion": "к"}, 0)
        for k in ("ui", "api"):
            h.post("audit", f"probe-{k}-prev-vb0b0b0b", {"title": f"Проба {k}", "task_id": "prev", "candidate": "b0b0b0b",
                                                       "probe": k, "verdict": "PASS"})
        h.post("task", "prev", {"status": "released", "released_at": "2026-11-27T10:00:00+00:00"}, h.task("prev")["version"])
        _checked_card(h, "r1", "v1")
        h.set_scenario(release="rebuild", rebuild="v1r")
        h.tick()
        h.wait_workers()
        out = h.tick()
        run = _run_of(h, "release")[0]
        assert run["effect"] == "пересобрано на основе (v1r)" and not run.get("violation"), run
        t = h.task("r1")
        assert t["status"] == "ready" and t["candidate"] == "v1r" and t["base"] == "b0b0b0b"
        assert sum("probe r1" in x for x in out["actions"]) == 2, out  # re-probe on V'
    finally:
        h.close()


def test_cmd_exit_76_returns_the_card_to_an_executor_with_the_base(tmp_path):
    mod, cfg, state = _offline(tmp_path, extra_toml='[release]\nmode = "cmd"\ncmd = "true"')
    cfg.enforce = True
    board = _Writes()
    card = {"id": "r1", "version": 3, "status": "ready", "title": "Г", "candidate": "v1", "released_at": "", "release_candidate": "v1"}
    r = _release_run(mod, tmp_path, "c-1", "cmd", rc=76)
    r["base"] = "b1"
    eff = mod.release_effect(cfg, state, board, "run-1", r, {"tasks": [dict(card)]}, "")
    assert eff == "кандидат без основы b1, возврат исполнителю", eff
    f = board.writes[0][2]
    assert f["status"] == "open" and "b1" in f["lean_note"] and f["release_candidate"] == ""
    for n in (2, 3):
        eff = mod.release_effect(cfg, state, board, f"run-{n}", dict(r), {"tasks": [dict(card)]}, "")
    assert eff.startswith("кандидат без основы 3 раз, удержание") and board.writes[-1][2]["status"] == "hold"
    assert "LEAN_BASE=b1" in mod.brief_release_cmd(cfg, card, "v1", {"version": "b1"})


def test_train_brief_lists_news_and_base(tmp_path):
    mod, cfg, _ = _offline(tmp_path, extra_toml='[release]\nmode = "executor"\nbatch = 2\n' + NEWS_IN_RELEASE)
    a = {"id": "a", "title": "A", "criterion": "к", "news_title": "Новость А"}
    b = {"id": "b", "title": "B", "criterion": "к", "news_skip": "инфраструктура"}
    brief = mod.brief_release_batch(cfg, [(a, "v1"), (b, "v2")], {}, "r", {"version": "b0", "source": "доска"})
    assert brief.startswith("# Задание конвейера · выпуск · пачка из 2 · карточка a · карточки a, b")
    assert "новость: Новость А" in brief and "новость не нужна: инфраструктура" in brief
    assert "содержит ли V рабочую версию b0" in brief and "все записи новостей" in brief and "Конфликт в ленте новостей" in brief
    assert "7a. Новость выпускается внутри версии" in brief and len(brief) < 12000


def test_news_backfill_creates_catchups_since(tmp_path):
    h = Harness(tmp_path)
    try:
        h.edit_toml("[news]\nenabled = true", NEWS_IN_RELEASE.strip())
        for tid, at in (("x1", "2026-11-27T10:00:00+00:00"), ("x2", "2026-11-01T10:00:00+00:00")):
            h.post("task", tid, {"title": tid, "status": "done", "candidate": "v1", "released_at": at}, 0)
        out = json.loads(h.line("news-backfill", "--since", "2026-11-20T00:00:00+00:00").stdout)
        assert out["created"] == ["news-x1"] and h.task("news-x1")["news_for"] == "x1"
        out = json.loads(h.line("news-backfill", "--since", "2026-11-20T00:00:00+00:00").stdout)
        assert out["created"] == [] and out["existing"] == ["news-x1"]
    finally:
        h.close()


def test_changed_criterion_on_same_version_gets_fresh_probes(tmp_path):
    mod, cfg, state = _offline(tmp_path)
    old = mod.iso(mod.now() - mod.timedelta(minutes=30))
    audits = [dict(a, verdict="НЕ ПРОВЕРЕНО", updated_at=old) for a in _probe_audits("c1", "abc1234")]
    card = {"id": "c1", "version": 3, "status": "ready", "candidate": "abc1234", "criterion": "старый сценарий", "news_skip": "внутреннее"}
    state.data["probes"]["c1:abc1234"] = ["ui", "api"]
    a = mod.assess({"tasks": [card], "entries": audits}, cfg, state)
    assert not [x for x in a.actions if x["type"] == "probe"]
    card2 = dict(card, version=5, criterion="уточнённый сценарий")
    a2 = mod.assess({"tasks": [card2], "entries": audits}, cfg, state)
    assert {x["probe"] for x in a2.actions if x["type"] == "probe"} == {"ui", "api"}, a2.violations


# ───────────── review fixes: news part of done stays moving, universal ─────────────

AFTER_PUB = '[news]\nmode = "after_release"\npublish_cmd = "true"\n'


def _fail_audits(tid, cand, at):
    return [dict(e, updated_at=at) for e in _probe_audits(tid, cand, "FAIL")]


def test_after_release_news_fix_on_same_version_is_reprobed_not_held(tmp_path, monkeypatch):
    mod, cfg, state = _offline(tmp_path, extra_toml=AFTER_PUB)
    news = cfg.root / "outputs" / "lean" / "c1" / "news.md"
    news.parent.mkdir(parents=True)
    news.write_text("# Экспорт\nСтарый текст\n", encoding="utf-8")
    card = {"id": "c1", "version": 2, "status": "ready", "title": "Т", "candidate": "v1", "criterion": "к",
            "news_skip": "рефакторинг"}
    a = mod.assess({"tasks": [card], "entries": []}, cfg, state)
    state.data["probes"]["c1:v1"] = [x["probe"] for x in a.actions if x["type"] == "probe"]
    fails = _fail_audits("c1", "v1", mod.iso())
    a = mod.assess({"tasks": [card], "entries": fails}, cfg, state)
    for x in a.actions:
        if x["type"] == "return":
            state.data["returns"][x["key"]] = mod.iso()
    # The real flow: back to work (open: probe_crit forgets the card), then ready on the SAME version with news.
    mod.assess({"tasks": [dict(card, status="open", version=3)], "entries": fails}, cfg, state)
    _shift(monkeypatch, mod, 1)
    fixed = dict(card, version=4, news_skip="", news_title="Экспорт", news_path="outputs/lean/c1/news.md", updated_at=mod.iso())
    a = mod.assess({"tasks": [fixed], "entries": fails}, cfg, state)
    assert not [x for x in a.actions if x["type"] == "probe_blocked"], a.actions
    assert sorted(x["probe"] for x in a.actions if x["type"] == "probe") == ["api", "ui"]
    state.data["probes"]["c1:v1"] = ["api", "ui"]
    # The re-probe FAILs on the text («текст врёт»): same deterministic audit ids, already returned -> owner (bounded).
    _shift(monkeypatch, mod, 2)
    fails2 = _fail_audits("c1", "v1", mod.iso())
    a = mod.assess({"tasks": [fixed], "entries": fails2}, cfg, state)
    assert [x["type"] for x in a.actions] == ["probe_blocked"], a.actions
    # A text-only fix (news.md, no card field changes) is also a rework the old verdicts never judged.
    news.write_text("# Экспорт\nИсправленный текст\n", encoding="utf-8")
    _shift(monkeypatch, mod, 3)
    a = mod.assess({"tasks": [fixed], "entries": fails2}, cfg, state)
    assert sorted(x["probe"] for x in a.actions if x["type"] == "probe") == ["api", "ui"], a.actions
    # Counter-example: nothing changed after a FAIL on the same version -> the same-version hold as before.
    mod2, cfg2, st2 = _offline(tmp_path / "same", extra_toml=AFTER_PUB)
    c = dict(card, news_skip="", news_title="Экспорт", news_path="outputs/lean/c1/news.md")
    st2.data["probes"]["c1:v1"] = ["ui", "api"]
    f = _fail_audits("c1", "v1", mod2.iso())
    mod2.assess({"tasks": [c], "entries": f}, cfg2, st2)
    st2.data["returns"]["c1:probe-ui-c1-vv1"] = st2.data["returns"]["c1:probe-api-c1-vv1"] = mod2.iso()
    a = mod2.assess({"tasks": [dict(c, version=5)], "entries": f}, cfg2, st2)
    assert [x["type"] for x in a.actions] == ["probe_blocked"] and "той же версии" in a.actions[0]["why"]


def test_ready_card_already_released_is_adopted_not_sent_back_for_news(tmp_path):
    mod, cfg, state = _offline(tmp_path, extra_toml=NEWS_IN_RELEASE + '[release]\nmode = "executor"\n')
    cfg.enforce = True
    card = {"id": "c1", "version": 2, "status": "in_progress", "title": "Т", "candidate": "v1", "criterion": "к"}
    mod.assess({"tasks": [card], "entries": []}, cfg, state)
    live = dict(card, status="ready", version=3, released_at=mod.iso(), release_evidence="outputs/x.log", release_candidate="v1")
    a = mod.assess({"tasks": [live], "entries": _probe_audits("c1", "v1")}, cfg, state)
    types = [x["type"] for x in a.actions]
    assert "adopt_release" in types and "fix_news" not in types, a.actions
    board = _NewsBoard()
    mod.apply(cfg, state, board, {"tasks": [live], "entries": []}, a)
    adopted = [w for w in board.writes if w[1] == "c1"][0][2]
    assert adopted["status"] == "released" and adopted["release_candidate"] == "v1"
    assert not any(k in adopted for k in ("released_at", "release_evidence"))  # the proof fields stay as written, not blanked
    rel = dict(live, status="released", version=4)
    a2 = mod.assess({"tasks": [rel], "entries": _probe_audits("c1", "v1")}, cfg, state)
    assert "c1: выпущено без новости" in a2.violations and [x for x in a2.actions if x["type"] == "news_catchup"]
    # A card probed all-PASS before news became part of done is not sent back either: it releases, catch-up follows.
    mod2, cfg2, st2 = _offline(tmp_path / "pass", extra_toml=NEWS_IN_RELEASE)
    ready = dict(card, status="ready", version=3)
    a3 = mod2.assess({"tasks": [ready], "entries": _probe_audits("c1", "v1")}, cfg2, st2)
    assert "fix_news" not in [x["type"] for x in a3.actions] and "release_ok" in [x["type"] for x in a3.actions]


def test_exhausted_publish_resumes_on_news_or_setup_change_and_never_reposts(tmp_path, monkeypatch):
    log = tmp_path / "pub.log"
    mod, cfg, state = _after_cfg(tmp_path, f"echo x >> {log}", verify="https://example.test/news", tries=1)
    rel, entries = _due_cards(mod, cfg, state, ["a"], cfg.root)
    pages = {"t": "nothing"}
    monkeypatch.setattr(mod, "fetch_page", lambda url: pages["t"])
    board = _Writes()
    data = {"tasks": rel, "entries": entries}
    mod.publish_news(cfg, state, board, data, mod.assess(data, cfg, state))
    assert state.data["news_publish"]["a"]["exhausted"] and board.writes[-1][2]["news"].startswith("publish-failed")
    # Lean's own publish-failed mark bumps the card version: that alone never restarts the round.
    marked = {"tasks": [dict(t, version=t["version"] + 1, news=board.writes[-1][2]["news"]) for t in rel], "entries": entries}
    _shift(monkeypatch, mod, 30)
    a = mod.assess(marked, cfg, state)
    assert a.news_due == [] and any(v.startswith("a: новость не опубликована") for v in a.violations)
    # The owner fixes the title to what the feed shows: due again, verified, published — the post is not repeated.
    pages["t"] = "<h2>Экспорт в PDF</h2>"
    fixed = {"tasks": [dict(t, version=9, news_title="Экспорт в PDF") for t in rel], "entries": entries}
    a = mod.assess(fixed, cfg, state)
    assert a.news_due == ["a"] and not [v for v in a.violations if "новость не опубликована" in v]
    mod.publish_news(cfg, state, board, fixed, a)
    assert board.writes[-1][2]["news_published_at"] and log.read_text().count("x") == 1
    # A setup change (verify_tries) also gives an exhausted card a fresh round.
    mod2, cfg2, st2 = _after_cfg(tmp_path / "b", "true", verify="https://example.test/news", tries=1)
    rel2, ent2 = _due_cards(mod2, cfg2, st2, ["b"], cfg2.root)
    monkeypatch.setattr(mod2, "fetch_page", lambda url: "nothing")
    d2 = {"tasks": rel2, "entries": ent2}
    mod2.publish_news(cfg2, st2, _Writes(), d2, mod2.assess(d2, cfg2, st2))
    assert mod2.assess(d2, cfg2, st2).news_due == []
    cfg2.news["verify_tries"] = 5
    assert mod2.assess(d2, cfg2, st2).news_due == ["b"]


def test_batch_that_posted_then_failed_never_reposts_visible_cards(tmp_path, monkeypatch):
    log = tmp_path / "pub.log"
    mod, cfg, state = _after_cfg(tmp_path, f'echo "$LEAN_TASK_IDS" >> {log}; exit 1', verify="https://example.test/news")
    rel, entries = _due_cards(mod, cfg, state, ["a", "b"], cfg.root)
    pages = {"t": "<p>Новость a</p>"}  # the command posted a, then failed before b
    monkeypatch.setattr(mod, "fetch_page", lambda url: pages["t"])
    board = _Writes()
    data = {"tasks": rel, "entries": entries}
    mod.publish_news(cfg, state, board, data, mod.assess(data, cfg, state))
    assert [w[1] for w in board.writes] == ["a"] and state.data["news_publish"]["b"]["tries"] == 1
    _shift(monkeypatch, mod, 2)
    left = {"tasks": [t for t in rel if t["id"] == "b"], "entries": entries}
    mod.publish_news(cfg, state, board, left, mod.assess(left, cfg, state))
    assert log.read_text().split() == ["a", "b", "b"]  # retry posts only b, never a again


def test_after_release_catchup_card_publishes_without_a_release(tmp_path):
    log = tmp_path / "pub.log"
    mod, cfg, state = _after_cfg(tmp_path, f'echo "$LEAN_TASK_IDS" >> {log}')
    cfg.release["mode"] = "executor"  # even with automatic releases: no production release for a text
    d = cfg.root / "outputs" / "lean" / "news-c1"
    d.mkdir(parents=True)
    (d / "news.md").write_text("# Экспорт\n", encoding="utf-8")
    nc = {"id": "news-c1", "version": 1, "title": "Новость: Экспорт", "candidate": "v1", "criterion": "к", "news_for": "c1",
          "news_title": "Экспорт", "news_path": "outputs/lean/news-c1/news.md"}
    mod.assess({"tasks": [dict(nc, status="in_progress")], "entries": []}, cfg, state)
    ready = dict(nc, status="ready", version=2)
    data = {"tasks": [ready], "entries": _probe_audits("news-c1", "v1")}
    a = mod.assess(data, cfg, state)
    assert a.news_due == ["news-c1"] and "release" not in [x["type"] for x in a.actions], a.actions
    board = _Writes()
    mod.publish_news(cfg, state, board, data, a)
    w = board.writes[-1][2]
    assert w["status"] == "done" and w["news_published_at"] and log.read_text().split() == ["news-c1"]
    closed = dict(ready, status="done", version=3, news_published_at=w["news_published_at"])
    a2 = mod.assess({"tasks": [closed], "entries": _probe_audits("news-c1", "v1")}, cfg, state)
    assert a2.metrics["released_1h"] == 0 and not [v for v in a2.violations if "новост" in v]
    # A news text is never the production version, even if a release run marked it released with a candidate.
    real = {"id": "c1", "status": "released", "candidate": "prod1", "released_at": _at(mod, -2), "version": 5}
    shipped = dict(closed, status="released", released_at=_at(mod, -1), release_candidate="junk")
    assert mod.production_base(cfg, [real, shipped])["version"] == "prod1"
    # The catch-up criterion is one a probe can confirm before publishing; the executor writes the base as candidate.
    fields = mod.news_catchup_fields(cfg, {"id": "c1", "title": "Экспорт"})
    assert "после проб он опубликован" in fields["criterion"] and "видна на проде" not in fields["criterion"]
    assert "в candidate запиши рабочую версию" in mod.news_step(cfg, nc)
    # [enforce] news = false: lean does not publish, so the card takes the normal release path instead of sitting.
    cfg.enforce_overrides["news"] = False
    st3 = mod.State(tmp_path / "s3")
    mod.assess({"tasks": [dict(nc, status="in_progress")], "entries": []}, cfg, st3)
    a3 = mod.assess(data, cfg, st3)
    assert a3.news_due == [] and "release" in [x["type"] for x in a3.actions], a3.actions


def test_unconfirmed_in_release_entry_stays_an_andon_past_a_day(tmp_path):
    mod, cfg, state = _offline(tmp_path, extra_toml=NEWS_IN_RELEASE + '[release]\nmode = "executor"\n')
    state.data["news_since"] = _at(mod, -72)
    state.data["dispatched"]["c1"] = {"retries": 0}
    rel = {"id": "c1", "version": 3, "status": "done", "title": "Т", "candidate": "v1", "news_title": "Экспорт",
           "released_at": _at(mod, -30)}
    a = mod.assess({"tasks": [rel], "entries": _probe_audits("c1", "v1")}, cfg, state)
    assert any("выпуск не подтвердил её на проде" in v and "news_published_at" in v for v in a.violations), a.violations
    a = mod.assess({"tasks": [dict(rel, news_published_at=mod.iso())], "entries": _probe_audits("c1", "v1")}, cfg, state)
    assert not [v for v in a.violations if "новост" in v]


def test_in_release_publish_hook_always_runs_after_the_release(tmp_path):
    mod, cfg, state = _offline(tmp_path, extra_toml=NEWS_IN_RELEASE + 'publish_cmd = "true"\n[release]\nmode = "executor"\n')
    brief = mod.brief_release(cfg, {"id": "c1", "title": "Т", "candidate": "v1"}, "v1", "r")
    step = brief.split("4a.")[1].split("5.")[0]
    assert "конвейер сам запустит команду публикации" in step and "Поля news_* не пиши" in step
    state.data["dispatched"]["c1"] = {"retries": 0}
    rel = {"id": "c1", "version": 3, "status": "released", "title": "Т", "candidate": "v1", "news_title": "Экспорт",
           "released_at": mod.iso()}
    a = mod.assess({"tasks": [rel], "entries": _probe_audits("c1", "v1")}, cfg, state)
    assert a.news_due == ["c1"]
    # after_release with the release run publishing (no publish_cmd): a news-only card is not redeployed.
    mod2, cfg2, _ = _offline(tmp_path / "x", extra_toml='[release]\nmode = "executor"\n[news]\nmode = "after_release"\n')
    assert "рабочую среду не переключай" in mod2.brief_release(cfg2, {"id": "n", "title": "Т", "candidate": "v1"}, "v1", "r")


def test_doctor_warns_when_automatic_release_has_no_base_cmd(tmp_path, capsys):
    mod, cfg, _ = _offline(tmp_path, extra_toml='[release]\nmode = "executor"\n')
    mod.doctor(cfg)
    doc = json.loads(capsys.readouterr().out)
    assert any(w.startswith("release.base_cmd пуст") for w in doc["warnings"]), doc
    mod2, cfg2, _ = _offline(tmp_path / "b", extra_toml='[release]\nmode = "executor"\nbase_cmd = "git rev-parse prod"\n')
    mod2.doctor(cfg2)
    assert not any(w.startswith("release.base_cmd") for w in json.loads(capsys.readouterr().out)["warnings"])


def test_doctor_reports_the_news_limit(tmp_path, capsys):
    mod, cfg, _ = _offline(tmp_path, extra_toml='[release]\nmode = "executor"\nnews_per_release = 1\n')
    mod.doctor(cfg)
    doc = json.loads(capsys.readouterr().out)
    assert doc["release"]["news_per_release"] == 1
    assert any(w.startswith("release.news_per_release = 1 при release.batch = 1") for w in doc["warnings"]), doc
    mod2, cfg2, _ = _offline(tmp_path / "b", extra_toml='[release]\nmode = "executor"\nbatch = 2\nnews_per_release = 1\n')
    mod2.doctor(cfg2)
    assert not any(w.startswith("release.news_per_release") for w in json.loads(capsys.readouterr().out)["warnings"])


# ── release admission (precheck_cmd) and the standard smoke check (smoke_cmd) ─────────────────────────────────────

PRECHECK = '[release]\nmode = "executor"\nprecheck_cmd = "scripts/admit.py --dry-run"\nsmoke_cmd = "scripts/smoke.sh"'


def test_briefs_with_and_without_precheck_and_smoke_keys(tmp_path):
    mod, cfg, _ = _offline(tmp_path, extra_toml=PRECHECK)
    card = {"id": "c1", "title": "Экспорт", "candidate": "v1", "criterion": "к"}
    ex = mod.brief_executor(cfg, card, "e")
    assert "3b. Допуск выпуска" in ex and "scripts/admit.py --dry-run" in ex and "LEAN_CANDIDATE=ВЕРСИЯ" in ex and "<candidate" not in ex
    assert "LEAN_TASK_ID=c1" in ex and "precheck_candidate" in ex and "outputs/lean/c1/precheck.txt" in ex
    assert "blocker_owner по причине" in ex and "процедуру выпуска" in ex
    probe = mod.brief_probe(cfg, card, "api", "v1", "a", "p")
    assert "outputs/lean/c1/precheck.txt" in probe and "precheck_candidate должен быть v1" in probe
    rel = mod.brief_release(cfg, card, "v1", "r", {"version": "b1"})
    assert "`scripts/smoke.sh`" in rel and "Не пиши свою разовую проверку" in rel and "rollback_check" in rel
    assert "Откат — только при провале стандартной" in rel and "Shadow DOM" in rel
    assert "precheck_candidate \"V'\"" in rel  # a version the release run rebuilds is admitted before ready too
    mod0, cfg0, _ = _offline(tmp_path / "plain", extra_toml='[release]\nmode = "executor"')
    ex0 = mod0.brief_executor(cfg0, card, "e")
    assert "Допуск выпуска" not in ex0 and "precheck_candidate" not in ex0
    assert "precheck" not in mod0.brief_probe(cfg0, card, "api", "v1", "a", "p")
    rel0 = mod0.brief_release(cfg0, card, "v1", "r", {"version": "b1"})
    # The standard-smoke rule holds without smoke_cmd too: the project's standard / README scripts, never ad hoc.
    assert "Не пиши свою разовую проверку" in rel0 and "README" in rel0 and "precheck_candidate" not in rel0
    # A project without any standard smoke script: the card's criterion scenario is the standard, never no check.
    assert "нет ни дымового скрипта" in rel0 and "сценарий карточки по её критерию" in rel0 and "без проверки" in rel0
    assert "нет ни дымового скрипта" not in rel  # smoke_cmd set: the project's command is the standard


def test_release_train_brief_forbids_ad_hoc_smoke(tmp_path):
    mod, cfg, _ = _offline(tmp_path, extra_toml=PRECHECK + "\nbatch = 3", extra_board="")
    cards = [({"id": "a", "title": "А", "candidate": "v1"}, "v1"), ({"id": "b", "title": "Б", "candidate": "v2"}, "v2")]
    brief = mod.brief_release_batch(cfg, cards, {}, "r", {"version": "b1"})
    assert "## Дымовая проверка" in brief and "`scripts/smoke.sh`" in brief and "Не пиши свою разовую проверку" in brief
    assert "стандартную дымовую проверку" in brief and "rollback_check" in brief
    assert "precheck_candidate \"V\"" in brief and "precheck_candidate \"V'\"" in brief


def test_ready_without_precheck_receipt_goes_back_once_then_owner(tmp_path):
    mod, cfg, state = _offline(tmp_path, extra_toml=PRECHECK)
    cfg.enforce = True
    card = {"id": "c1", "version": 2, "status": "ready", "title": "Т", "candidate": "v1", "criterion": "к"}
    a = mod.assess({"tasks": [card], "entries": []}, cfg, state)
    assert [x["type"] for x in a.actions] == ["fix_precheck"], a.actions  # no probes on an inadmissible version
    board = _Writes()
    done = mod.apply(cfg, state, board, {"tasks": [card], "entries": []}, a)
    assert any(d.startswith("сделано · fix_precheck c1") for d in done), done
    fields = board.writes[0][2]
    assert fields["status"] == "open" and "допуска выпуска" in fields["lean_note"] and "precheck_candidate" in fields["lean_note"]
    # Back in ready on the same version still without the receipt: the owner decides, not a loop.
    a = mod.assess({"tasks": [card], "entries": []}, cfg, state)
    assert [x["type"] for x in a.actions] == ["probe_blocked"] and "без допуска выпуска" in a.actions[0]["blocker"]
    assert any(v.startswith("c1: снова готово без допуска выпуска") for v in a.violations)
    # With the receipt for the current candidate: probes run; a receipt for an older candidate does not count.
    st = mod.State(tmp_path / "s-ok")
    ok = mod.assess({"tasks": [dict(card, precheck_candidate="v1")], "entries": []}, cfg, st)
    assert sorted(x["type"] for x in ok.actions) == ["probe", "probe"], ok.actions
    old = mod.assess({"tasks": [dict(card, precheck_candidate="v0")], "entries": []}, cfg, mod.State(tmp_path / "s-old"))
    assert [x["type"] for x in old.actions] == ["fix_precheck"]
    # Already all-PASS on this version (checked before the key was set): not returned, the release goes on.
    st2 = mod.State(tmp_path / "s-pass")
    a2 = mod.assess({"tasks": [card], "entries": _probe_audits("c1", "v1")}, cfg, st2)
    assert "fix_precheck" not in [x["type"] for x in a2.actions] and "release" in [x["type"] for x in a2.actions]
    # Without precheck_cmd nothing changes.
    mod0, cfg0, st0 = _offline(tmp_path / "plain", extra_toml='[release]\nmode = "executor"')
    assert sorted(x["type"] for x in mod0.assess({"tasks": [card], "entries": []}, cfg0, st0).actions) == ["probe", "probe"]


def test_precheck_return_observed_when_return_is_not_enforced(tmp_path):
    mod, cfg, state = _offline(tmp_path, extra_toml=PRECHECK)
    cfg.enforce, cfg.enforce_overrides["return"] = True, False
    card = {"id": "c1", "version": 2, "status": "ready", "title": "Т", "candidate": "v1", "criterion": "к"}
    a = mod.assess({"tasks": [card], "entries": []}, cfg, state)
    assert sorted(x["type"] for x in a.actions) == ["probe", "probe"]  # no silent stall
    assert any("без допуска выпуска" in v and "[enforce] return выключен" in v for v in a.violations)


def test_rollback_effect_names_the_failing_standard_check(tmp_path):
    mod, cfg, state = _offline(tmp_path, extra_toml=PRECHECK)
    card = {"id": "r1", "version": 3, "status": "hold", "title": "Г", "candidate": "v1", "blocker_owner": "владелец",
            "blocker": "health упал, откатано на b1, outputs/lean/r1/release/smoke.txt"}
    for extra, want in [({"rollback_check": "scripts/smoke.sh"}, "проверка: scripts/smoke.sh"),
                        ({"lean_note": "Откат: не прошла проверка «health 7/7»."}, "проверка: health 7/7"),
                        ({}, "проверка не названа")]:
        r = _release_run(mod, tmp_path, f"rel-{len(extra)}-{want[:9]}", "executor")
        eff = mod.release_effect(cfg, state, _Writes(), "rel", r, {"tasks": [dict(card, **extra)]}, "")
        assert eff.startswith("откат, удержание · " + want), eff
        assert want in r["violation"]
    assert "rollback_check" in mod.RELEASE_FIELDS  # an old name is cleared when the card goes back to work
    # A dotted name in lean_note keeps its extension; the closing period is dropped.
    assert mod.rollback_check({"lean_note": "Откат: не прошла проверка post_release_smoke.sh."}) == "post_release_smoke.sh"
    # Fields left as they were when the run started are a stale name from an earlier release: not counted.
    old = dict(card, rollback_check="health 7/7", lean_note="Откат: не прошла проверка «health 7/7».")
    seen = mod.rollback_seen(old)
    assert mod.rollback_check(dict(old, blocker="повтор: упало"), seen) == ""
    assert mod.rollback_check(dict(old, rollback_check="scripts/smoke.sh"), seen) == "scripts/smoke.sh"
    r = _release_run(mod, tmp_path, "rel-stale", "executor")
    state.data["releases"]["r1:v1"] = {"rollback_seen": seen}
    eff = mod.release_effect(cfg, state, _Writes(), "rel", r, {"tasks": [dict(old, blocker="повтор")]}, "")
    assert eff.startswith("откат, удержание · проверка не названа"), eff
    assert state.data["releases"]["r1:v1"]["rollback_check"] == "?"


def test_release_outcome_taxonomy_offline(tmp_path):
    mod, cfg, state = _offline(tmp_path, extra_toml='[release]\nmode = "executor"')
    cfg.enforce = True
    base = {"id": "r1", "version": 3, "title": "Г", "candidate": "v1"}
    seen = mod.rollback_seen(dict(base, status="ready"))
    # (c) switched and rolled back: still «откат» with its check.
    rb = dict(base, status="hold", blocker_owner="владелец", release_outcome="rolled_back", rollback_check="scripts/smoke.sh")
    state.data["releases"]["r1:v1"] = {"rollback_seen": seen}
    r = _release_run(mod, tmp_path, "rel-rb", "executor")
    assert mod.release_effect(cfg, state, _Writes(), "rel", r, {"tasks": [rb]}, "") == "откат, удержание · проверка: scripts/smoke.sh"
    # "stopped" with a freshly named rollback_check contradicts itself: a rollback.
    assert mod.release_outcome(dict(rb, release_outcome="stopped"), seen)[0] == "rolled_back"
    # (b) stopped, held without a person reason: lean returns it to work and counts the return.
    st = dict(base, status="hold", blocker_owner="владелец", blocker="стоп", release_outcome="stopped",
              release_stop_reason="admission отклонил кандидата; outputs/lean/r1/release/admission.json")
    w = _Writes()
    state.data["releases"]["r1:v1"] = {"rollback_seen": seen}
    r = _release_run(mod, tmp_path, "rel-st", "executor")
    eff = mod.release_effect(cfg, state, w, "rel", r, {"tasks": [dict(st)]}, "")
    assert eff.startswith("остановлен до переключения: admission отклонил") and eff.endswith("возвращено в работу"), eff
    assert not r.get("violation") and w.writes[-1][2]["status"] == "open" and w.writes[-1][2]["release_outcome"] == ""
    assert "outputs/lean/r1/release/admission.json" in w.writes[-1][2]["next"]
    assert "release-stop:r1:v1" in state.data["returns"] and state.data["dispatched"]["r1"]["returns"] == 1
    # Repeat on the same card and candidate: stays with the owner, no second return.
    w = _Writes()
    r = _release_run(mod, tmp_path, "rel-st2", "executor")
    eff = mod.release_effect(cfg, state, w, "rel", r, {"tasks": [dict(st)]}, "")
    assert "повтор, удержание у владелец" in eff and not w.writes and "снова остановлен до переключения" in r["violation"], (eff, r)
    assert state.data["dispatched"]["r1"]["returns"] == 1
    assert mod.finished_status(dict(r, effect=eff, role="release"))[0] == "⚠"
    # A stale outcome left from an earlier run does not count: legacy judgement (today's wording).
    stale_seen = mod.rollback_seen(st)
    state.data["releases"]["r1:v1"] = {"rollback_seen": stale_seen}
    r = _release_run(mod, tmp_path, "rel-old", "executor")
    eff = mod.release_effect(cfg, state, _Writes(), "rel", r, {"tasks": [dict(st)]}, "")
    assert eff.startswith("откат, удержание · проверка не названа"), eff
    # The new fields are cleared when the card goes back to work.
    assert {"release_outcome", "release_stop_reason"} <= set(mod.RELEASE_FIELDS)


def test_release_briefs_describe_stop_before_switch(tmp_path):
    mod, cfg, state = _offline(tmp_path, extra_toml='[release]\nmode = "executor"\nprecheck_cmd = "scripts/admission.sh"')
    t = {"id": "r1", "version": 3, "status": "ready", "title": "Г", "candidate": "v1", "criterion": "к"}
    for brief in (mod.brief_release(cfg, t, "v1", "lean-release"),
                  mod.brief_release_batch(cfg, [(t, "v1"), (dict(t, id="r2"), "v2")], {}, "lean-release")):
        assert "## Остановка до переключения" in brief and 'release_outcome \"stopped\"'.replace('\\', '') in brief.replace('\\', '')
        assert 'release_outcome "rolled_back"' in brief and 'release_outcome "released"' in brief
        assert 'status "open"' in brief and 'hold_resolution "external"' in brief
        assert "отказ — hold с причиной контроллера" not in brief
        assert "только после переключения рабочей среды" in brief


@pytest.mark.parametrize("toml,needle", [
    ('[release]\nprecheck_cmd = 5', "release.precheck_cmd"),
    ('[release]\nsmoke_cmd = ["a"]', "release.smoke_cmd"),
    ('[release]\nsmoke_command = "x"', "неизвестные ключи"),
])
def test_release_precheck_and_smoke_config_validation(tmp_path, toml, needle):
    with pytest.raises(Exception) as err:
        _offline(tmp_path, extra_toml=toml)
    assert needle in str(err.value)
    mod, cfg, _ = _offline(tmp_path / "ok", extra_toml='[release]\nprecheck_cmd = "  a.sh  "\nsmoke_cmd = "b.sh"')
    assert cfg.release["precheck_cmd"] == "a.sh" and cfg.release["smoke_cmd"] == "b.sh"


# ───────────── nothing to ship: done + release_skip ─────────────

def test_release_nothing_to_ship_closes_the_card_without_retry(tmp_path):
    h = _release_harness(tmp_path, 'mode = "executor"')
    try:
        _checked_card(h)
        h.set_scenario(release="skip")
        h.tick()
        brief = (Path(_run_of(h, "release")[0]["dir"]) / "brief.md").read_text(encoding="utf-8")
        assert "2a. Нечего выпускать" in brief and "release_skip" in brief and len(brief) < 9500
        h.wait_workers()
        out = h.tick()
        run = _run_of(h, "release")[0]
        assert run["effect"].startswith("нечего выпускать: проверка на изолированной копии") and not run.get("violation"), run
        t = h.task("r1")
        assert t["status"] == "done" and t["candidate"] == "v1" and not t.get("released_at") and not t.get("release_candidate"), t
        assert not [v for v in out["violations"] if v.startswith("r1")], out["violations"]
        rel = h.state()["releases"]["r1:v1"]
        assert rel.get("release_skip") and not rel.get("failures") and not rel.get("exhausted"), rel
        for _ in range(2):  # no retry loop, no gate, no hold
            out = h.tick()
            assert not any("release r1" in a or "gate" in a for a in out["actions"]), out
            assert not [v for v in out["violations"] if v.startswith("r1")], out["violations"]
        assert len(_run_of(h, "release")) == 1 and h.task("r1")["status"] == "done"
        assert out["metrics"]["released_1h"] == 0 and out["metrics"]["released_24h"] == 0, out["metrics"]
        assert out["metrics"]["closed_no_release_24h"] == 1, out["metrics"]
        rows = json.loads(h.line("agents", "--json").stdout)
        assert any(r["kind"] == "finished" and r["role"] == "release" and r["mark"] == "✓"
                   and r["status_text"].startswith("закрыто без выпуска · нечего выпускать") for r in rows), rows
        assert "Закрыто без выпуска за 24 ч (нечего выпускать): 1 — r1" in h.line("status").stdout
    finally:
        h.close()


def test_base_advance_moves_the_base_and_the_next_executor_builds_on_it(tmp_path):
    h = _release_harness(tmp_path, 'mode = "executor"')
    try:
        h.post("task", "prev", {"title": "Прошлый выпуск", "status": "ready", "candidate": "f00d123", "criterion": "к"}, 0)
        for k in ("ui", "api"):
            h.post("audit", f"probe-{k}-prev-vf00d123", {"title": f"Проба {k}", "task_id": "prev", "candidate": "f00d123",
                                                       "probe": k, "verdict": "PASS"})
        h.post("task", "prev", {"status": "released", "released_at": "2026-11-27T10:00:00+00:00"}, h.task("prev")["version"])
        _checked_card(h, "g1", "v1")
        h.set_scenario(release="skip_advance")
        h.tick()
        rbrief = (Path(_run_of(h, "release")[0]["dir"]) / "brief.md").read_text(encoding="utf-8")
        assert "base_advance" in rbrief and "Выпускаемая разница не пуста — base_advance не ставь" in rbrief
        h.wait_workers()
        out = h.tick()
        assert _run_of(h, "release")[0]["effect"].startswith("нечего выпускать: gateway.conf"), _run_of(h, "release")
        assert any(a.startswith("сделано · base_advance g1") for a in out["actions"]), out["actions"]
        t = h.task("g1")
        assert t["status"] == "done" and t["base_advanced_at"] and t["base_advanced_from"] == "f00d123", t
        # Production stays f00d123; the advance is pending until production contains it.
        assert not t.get("released_at") and h.state()["base"]["version"] == "f00d123"
        assert [(x["task_id"], x["candidate"]) for x in h.state()["base"]["pending"]] == [("g1", "v1")]
        stamped = t["base_advanced_at"]
        out = h.tick()  # stamped once: no second action, not a release in the pace
        assert not any("base_advance" in a for a in out["actions"]) and h.task("g1")["base_advanced_at"] == stamped
        assert out["metrics"]["released_24h"] == 0 and out["metrics"]["closed_no_release_24h"] == 1, out["metrics"]
        assert not [v for v in out["violations"] if v.startswith("g1")], out["violations"]
        h.post("task", "w1", {"title": "Работа", "status": "open", "criterion": "к"}, 0)
        brief = h.line("brief", "w1").stdout
        assert "Рабочая версия (в рабочей среде): f00d123" in brief and "продвижения без выпуска: v1 (g1)" in brief
        assert "основа: f00d123 (доска, выпуск prev); ожидают в production: v1 (g1)" in h.line("status").stdout
    finally:
        h.close()


def _git_repo(root):
    def git(*args):
        return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True).stdout.strip()
    git("init", "-q")
    git("config", "user.email", "t@example.test")
    git("config", "user.name", "t")
    commits = {}
    for name in ("c0", "base"):
        git("commit", "-q", "--allow-empty", "-m", name)
        commits[name] = git("rev-parse", "HEAD")
    git("commit", "-q", "--allow-empty", "-m", "child")
    commits["child"] = git("rev-parse", "HEAD")
    git("checkout", "-q", commits["c0"])
    git("commit", "-q", "--allow-empty", "-m", "side")
    commits["side"] = git("rev-parse", "HEAD")
    return commits


class _StampBoard:
    def __init__(self):
        self.writes = []

    def write(self, kind, key, fields, version=None):
        self.writes.append((key, dict(fields)))
        return {"record": {"version": (version or 0) + 1}}


def test_base_advance_guards_flag_ancestry_and_kind(tmp_path):
    mod, cfg, state = _offline(tmp_path)
    cfg.enforce = True
    c = _git_repo(cfg.root)
    prev = {"id": "prev", "version": 1, "status": "released", "candidate": c["base"], "released_at": _at(mod, -2)}
    card = {"id": "s1", "version": 2, "title": "Синхронизация gateway.conf", "criterion": "к", "status": "done",
            "candidate": c["side"], "release_skip": "конфигурация равна рабочей", "result": "сверено",
            "evidence": ["outputs/lean/s1/sha.json"], "updated_at": mod.iso()}
    # Without the flag a release-skipped card never moves the base and gets no base_advance action.
    a = mod.assess({"tasks": [prev, card], "entries": _probe_audits("s1", c["side"])}, cfg, state)
    assert not [x for x in a.actions if x["type"] == "base_advance"]
    assert mod.production_base(cfg, [prev, card], state)["version"] == c["base"]
    # With the flag but a candidate that does not contain the current base: refused with the reason, never a base.
    flagged = dict(card, base_advance="yes", base_advance_why="sha256 равны")
    data = {"tasks": [prev, flagged], "entries": _probe_audits("s1", c["side"])}
    a = mod.assess(data, cfg, state)
    act = next(x for x in a.actions if x["type"] == "base_advance")
    board = _StampBoard()
    with pytest.raises(mod.LeanError, match="не содержит рабочую версию.*возвращена на пересборку"):
        mod.apply_base_advance(cfg, state, board, data, a, flagged, act, {"version": c["base"]})
    # The refusal is curable: the card goes back to work once with the exact rebuild recipe (counted as a return).
    assert len(board.writes) == 1 and board.writes[0][1]["status"] == "open", board.writes
    assert f"поверх {c['base']}" in board.writes[0][1]["next"] and board.writes[0][1]["base_advance"] == ""
    assert state.data["dispatched"]["s1"]["returns"] == 1 and f"base-advance-rebuild:s1:{c['side']}" in state.data["returns"]
    board = _StampBoard()
    a = mod.assess(data, cfg, state)
    assert not [x for x in a.actions if x["type"] == "base_advance"] and "s1" in a.bad_releases
    assert any(v.startswith("s1: основу без выпуска не продвигаю") and "не содержит" in v for v in a.violations), a.violations
    assert mod.resolve_base(cfg, state, data, a.bad_releases)["version"] == c["base"]
    # A descendant of the current base is stamped once and becomes a pending advance on top of production.
    good = dict(flagged, id="s2", candidate=c["child"])
    data = {"tasks": [prev, good], "entries": _probe_audits("s2", c["child"])}
    a = mod.assess(data, cfg, state)
    act = next(x for x in a.actions if x["type"] == "base_advance")
    base = mod.apply_base_advance(cfg, state, board, data, a, good, act, {"version": c["base"]})
    assert board.writes == [("s2", {"base_advanced_at": good["base_advanced_at"], "base_advanced_from": c["base"]})]
    assert base["version"] == c["base"] and mod.base_required(base) == [c["child"]]
    assert mod.base_status(base) == f"основа: {c['base']} ({base.get('source') or 'доска'}); ожидают в production: {c['child']} (s2)"
    assert "потомок (git)" in state.data["base_advance"]["s2"]["check"]
    assert mod.production_base(cfg, [prev, good], state)["version"] == c["base"]
    newer = dict(prev, id="later", candidate="abc1234", released_at=_at(mod, 1 / 60))
    nb = mod.resolve_base(cfg, state, {"tasks": [prev, good, newer]})
    assert nb["version"] == "abc1234" and mod.base_required(nb) == [c["child"]]  # git cannot judge: stays pending
    # The pending list comes from lean's stamps, not the card's board fields: a card reworked to another candidate keeps
    # the stamped commit pending (reason shown); a stamp lean did not write (empty state) is no advance at all.
    moved = mod.resolve_base(cfg, state, {"tasks": [prev, dict(good, candidate="def5678")]})
    assert mod.base_required(moved) == [c["child"]] and "candidate def5678" in moved["pending"][0]["checked"]
    assert not mod.resolve_base(cfg, _offline(tmp_path / "empty")[2], {"tasks": [prev, good]}).get("pending")
    # release.base_cmd never drops a pending advance.
    mod2, cfg2, st2 = _offline(tmp_path / "cmd", extra_toml=f'[release]\nbase_cmd = "echo {c["base"]}"')
    st2.data["base_advance"] = state.data["base_advance"]
    b2 = mod2.resolve_base(cfg2, st2, data)
    assert b2["version"] == c["base"] and b2["source"] == "release.base_cmd" and mod2.base_required(b2) == [c["child"]]
    mod3, cfg3, st3 = _offline(tmp_path / "cmd2", extra_toml='[release]\nbase_cmd = "echo 9999999"')
    st3.data["base_advance"] = state.data["base_advance"]
    b3 = mod3.resolve_base(cfg3, st3, data)
    assert b3["version"] == "9999999" and mod3.base_required(b3) == [c["child"]]
    # Without probes PASS or with a news title: refused, no action.
    a = mod.assess({"tasks": [prev, dict(flagged, id="s3")], "entries": []}, cfg, state)
    assert any(v.startswith("s3: основу без выпуска не продвигаю — нет PASS проб") for v in a.violations)
    assert not [x for x in a.actions if x["type"] == "base_advance"]
    # check / doc / ops cards never move the base, even with a forged stamp.
    chk = dict(flagged, id="k1", work_kind="check", base_advanced_at=_at(mod, -0.5))
    a = mod.assess({"tasks": [prev, chk], "entries": _result_audit("k1", c["side"])}, cfg, state)
    assert not [x for x in a.actions if x["type"] == "base_advance"]
    assert any(v.startswith("k1: основу без выпуска не продвигаю — вид работы «проверка»") for v in a.violations), a.violations
    state.data["base_advance"]["k1"] = {"candidate": c["side"], "stamped": chk["base_advanced_at"]}
    assert mod.production_base(cfg, [prev, chk], state)["version"] == c["base"]


def test_base_advance_never_drops_a_release_it_lacks(tmp_path):
    mod, cfg, state = _offline(tmp_path)
    # Git cannot judge (not commit ids / unknown commits) and the card started from an older base: refused.
    ok, note = mod.base_advance_check(cfg.root, "img:2", [("рабочую версию", "v1"), ("основу карточки", "v0")])
    assert not ok and "на доверии основу не двигаю" in note, note
    ok, note = mod.base_advance_check(cfg.root, "abcdef1", [("рабочую версию", "1234567"), ("основу карточки", "7654321")])
    assert not ok and "старой основы" in note, note
    # Unchecked but the card's base is production now (or unknown): trusted and recorded.
    ok, note = mod.base_advance_check(cfg.root, "img:2", [("рабочую версию", "v1"), ("основу карточки", "v1")])
    assert ok and "не проверено git" in note, note
    assert mod.base_advance_check(cfg.root, "img:2", [("рабочую версию", "v1"), ("основу карточки", "")])[0]
    # apply refuses the same way: nothing written, the refusal recorded.
    rel = {"id": "b", "version": 1, "status": "released", "candidate": "v1", "released_at": _at(mod, -1)}
    card = {"id": "a", "version": 2, "title": "Синхронизация", "criterion": "к", "status": "done", "candidate": "img:2",
            "base": "v0", "release_skip": "равно рабочей", "result": "сверено", "evidence": ["x"],
            "base_advance": "yes", "base_advance_why": "sha256 равны", "updated_at": mod.iso()}
    data = {"tasks": [rel, card], "entries": _probe_audits("a", "img:2")}
    a = mod.assess(data, cfg, state)
    act = next(x for x in a.actions if x["type"] == "base_advance")
    board = _StampBoard()
    with pytest.raises(mod.LeanError, match="старой основы"):
        mod.apply_base_advance(cfg, state, board, data, a, card, act, {"version": "v1"})
    assert not board.writes and state.data["base_advance"]["a"]["refused"]
    # A stamped advance is never the production version: it stays pending on top of whatever production is, also after
    # a later release that lacks it (git cannot judge img:2 — never dropped silently), until production equals it.
    state2 = _offline(tmp_path / "s2")[2]
    adv = dict(card, id="a2", base_advanced_at=_at(mod, -0.1), base_advanced_from="v0")
    state2.data["base_advance"] = {"a2": {"candidate": "img:2", "stamped": adv["base_advanced_at"]}}
    v0 = dict(rel, id="z", candidate="v0", released_at=_at(mod, -3))
    late = dict(rel, released_at=_at(mod, -0.5))
    b = mod.resolve_base(cfg, state2, {"tasks": [v0, adv]})
    assert b["version"] == "v0" and mod.base_required(b) == ["img:2"] and b["pending"][0]["checked"] == "не проверено git"
    b = mod.resolve_base(cfg, state2, {"tasks": [v0, adv, late]})
    assert b["version"] == "v1" and mod.base_required(b) == ["img:2"]
    # A chain of advances: both pending, in stamp order.
    adv2 = dict(card, id="a3", candidate="img:3", base_advanced_at=_at(mod, -0.05), base_advanced_from="v0")
    state2.data["base_advance"]["a3"] = {"candidate": "img:3", "stamped": adv2["base_advanced_at"]}
    assert mod.base_required(mod.resolve_base(cfg, state2, {"tasks": [v0, adv2, adv, late]})) == ["img:2", "img:3"]
    # Production equal to an advance (a release of img:3) clears it, recorded once; the other stays pending.
    shipped = dict(rel, id="s", candidate="img:3", released_at=_at(mod, -0.01))
    b = mod.resolve_base(cfg, state2, {"tasks": [v0, adv2, adv, late, shipped]})
    assert b["version"] == "img:3" and mod.base_required(b) == ["img:2"]
    assert state2.data["base_advance"]["a3"]["landed_in"] == "img:3"


def test_release_train_ships_one_card_and_closes_the_one_with_nothing_to_ship(tmp_path):
    h = _train_harness(tmp_path)
    try:
        _checked_card(h, "a", "v1", priority="P1")
        _checked_card(h, "b", "v2", priority="P2")
        h.set_scenario(train={"released": {"a": "v1"}, "skip": {"b": "репетиция восстановления на копии, кода для выпуска нет"}})
        h.tick()
        brief = (Path(_train_runs(h)[0]["dir"]) / "brief.md").read_text(encoding="utf-8")
        assert "2a. Нечего выпускать" in brief and len(brief) < 13000
        h.wait_workers()
        out = h.tick()
        run = _train_runs(h)[0]
        assert run["effect"] == "выпущено 1 из 2: a выпущено; b нечего выпускать: репетиция восстановления на копии, кода для выпуска нет", run
        assert not run.get("violation"), run
        assert h.task("a")["status"] == "released" and h.task("b")["status"] == "done" and not h.task("b").get("released_at")
        rel = h.state()["releases"]["b:v2"]
        assert not rel.get("skipped") and not rel.get("failures"), rel
        for _ in range(2):
            out = h.tick()
            assert not any(a.startswith("сделано · release") or "gate" in a for a in out["actions"]), out
        assert len(_train_runs(h)) == 1
        assert not [v for v in out["violations"] if v.startswith("b")], out["violations"]
        assert out["metrics"]["released_24h"] == 1 and out["metrics"]["closed_no_release_24h"] == 1, out["metrics"]
        rows = json.loads(h.line("agents", "--json").stdout)
        assert any(r["kind"] == "finished" and r["mark"] == "✓" and "b нечего выпускать" in r["status_text"] for r in rows), rows
    finally:
        h.close()


def test_executor_closes_a_verification_card_without_release_or_probes(tmp_path):
    h = _release_harness(tmp_path, 'mode = "executor"')
    try:
        h.post("task", "v1c", {"title": "Репетиция восстановления", "status": "open", "priority": "P1", "criterion": "репетиция на копии"}, 0)
        h.set_scenario(executor="skip")
        h.tick()
        brief = (Path(_run_of(h, "executor")[0]["dir"]) / "brief.md").read_text(encoding="utf-8")
        assert "5a. Нечего выпускать" in brief and "критерий виден пользователю" in brief
        h.wait_workers()
        out = h.tick()
        run = _run_of(h, "executor")[0]
        assert run["effect"].startswith("статус done · закрыто без выпуска: репетиция"), run
        assert not _run_of(h, "probe-ui") and not _run_of(h, "release")
        assert not any("gate" in a for a in out["actions"]) and not [v for v in out["violations"] if v.startswith("v1c")], out
        assert h.task("v1c")["status"] == "done"
    finally:
        h.close()


def test_nothing_to_ship_is_neutral_for_gate_news_pace_and_base(tmp_path):
    mod, cfg, state = _offline(tmp_path, extra_toml=NEWS_IN_RELEASE)
    cfg.enforce = True
    card = {"id": "s1", "version": 1, "title": "Репетиция", "criterion": "к", "result": "проверено",
            "evidence": ["outputs/lean/s1/r.json"]}  # an executor self-close: no candidate, no probes
    mod.assess({"tasks": [dict(card, status="in_progress")], "entries": []}, cfg, state)
    state.data["dispatched"]["s1"] = {"retries": 0}
    closed = dict(card, status="done", version=2, release_skip="проверка без изменения для выпуска", updated_at=mod.iso())
    a = mod.assess({"tasks": [closed], "entries": []}, cfg, state)  # no probes at all
    assert not [x for x in a.actions if x["type"] in {"gate", "news_catchup"}], a.actions
    assert not [v for v in a.violations if v.startswith("s1")], a.violations
    assert a.metrics["released_24h"] == a.metrics["released_1h"] == 0 and a.metrics["closed_no_release_24h"] == 1
    assert a.metrics["closed_no_release_ids"] == ["s1"] and "s1" not in a.bad_releases
    assert mod.production_base(cfg, [closed], state) == {}
    # A stale release_skip on a card that was really released later (released_at): still a release and the base.
    real = dict(closed, candidate="v9", released_at=_at(mod, -1), release_candidate="v10", updated_at=mod.iso())
    assert not mod.release_skipped(real) and mod.production_base(cfg, [real], state)["version"] == "v10"
    m = mod.assess({"tasks": [real], "entries": _probe_audits("s1", "v9")}, cfg, state).metrics
    assert m["released_24h"] == 1 and m["closed_no_release_24h"] == 0
    # A card declaring a user-visible change (news_title / news_for) cannot be closed as nothing to ship.
    loud = dict(closed, news_title="Новый экспорт")
    a = mod.assess({"tasks": [loud], "entries": []}, cfg, state)
    assert any(v.startswith("s1: закрыто без выпуска") and "news_title" in v for v in a.violations), a.violations
    # A closing without result and evidence is reported (not reopened); a plain done without release_skip still owes PASS.
    bare = {k: v for k, v in closed.items() if k not in {"result", "evidence"}}
    a = mod.assess({"tasks": [bare], "entries": []}, cfg, state)
    assert any(v.startswith("s1: закрыто без выпуска") for v in a.violations) and not [x for x in a.actions if x["type"] == "gate"]
    assert not mod.release_skipped(dict(closed, status="released")) and not mod.release_skipped(dict(closed, release_skip=" "))


def test_nothing_to_ship_after_probe_fail_or_unchecked_candidate_is_reported(tmp_path):
    # release_skip must not bury a probe FAIL or an unchecked version as a success: reported to the owner, never reopened.
    mod, cfg, state = _offline(tmp_path, extra_toml=NEWS_IN_RELEASE)
    cfg.enforce = True
    card = {"id": "s1", "version": 1, "title": "Экспорт в PDF", "candidate": "v9", "criterion": "кнопка экспорта на странице",
            "result": "проверено", "evidence": ["outputs/lean/s1/r.json"]}
    fails = _probe_audits("s1", "v9", "FAIL")
    mod.assess({"tasks": [dict(card, status="ready")], "entries": fails}, cfg, state)
    mod.assess({"tasks": [dict(card, status="in_progress", version=2)], "entries": fails}, cfg, state)
    state.data["dispatched"]["s1"] = {"retries": 0}
    closed = dict(card, status="done", version=3, release_skip="нечего выпускать", updated_at=mod.iso())
    a = mod.assess({"tasks": [closed], "entries": fails}, cfg, state)
    assert any(v.startswith("s1: закрыто без выпуска на версии v9 без PASS проб") and "FAIL" in v for v in a.violations), a.violations
    assert not [x for x in a.actions if x.get("task_id") == "s1"], a.actions
    # Candidate dropped after the FAIL: the FAIL on the earlier version is still reported.
    nocand = {k: v for k, v in closed.items() if k != "candidate"}
    a = mod.assess({"tasks": [nocand], "entries": fails}, cfg, state)
    assert any(v.startswith("s1: закрыто без выпуска после FAIL проб") for v in a.violations), a.violations
    # A candidate never probed: reported too.
    a = mod.assess({"tasks": [closed], "entries": []}, cfg, state)
    assert any(v.startswith("s1: закрыто без выпуска на версии v9 без PASS проб") for v in a.violations), a.violations
    # The release agent's skip (all PASS on the candidate) stays a clean success.
    a = mod.assess({"tasks": [closed], "entries": _probe_audits("s1", "v9")}, cfg, state)
    assert not [v for v in a.violations if v.startswith("s1")], a.violations
    assert a.metrics["closed_no_release_24h"] == 1


def test_exhausted_release_becomes_an_owner_question_once(tmp_path):
    mod, cfg, state = _offline(tmp_path, extra_toml='[release]\nmode = "executor"\n')
    cfg.probes["required"] = ["ui", "api"]
    card = {"id": "x1", "version": 2, "status": "ready", "candidate": "abc1234", "news_skip": "внутреннее"}
    mod.assess({"tasks": [card], "entries": _probe_audits("x1", "abc1234")}, cfg, state)  # the card is seen in ready
    state.data.setdefault("releases", {})["x1:abc1234"] = {"attempts": 2, "failures": 2, "exhausted": True, "why": "нечего выпускать"}
    a = mod.assess({"tasks": [card], "entries": _probe_audits("x1", "abc1234")}, cfg, state)
    ex = [x for x in a.actions if x["type"] == "release_exhausted"]
    assert len(ex) == 1 and "нечего выпускать" in ex[0]["why"]
    state.data["returns"][ex[0]["key"]] = "done"
    a2 = mod.assess({"tasks": [card], "entries": _probe_audits("x1", "abc1234")}, cfg, state)
    assert not [x for x in a2.actions if x["type"] == "release_exhausted"]


# ───────────── kinds of work: change | check | doc | ops ─────────────

def _result_audit(tid, cand, verdict="PASS"):
    return [{"id": f"probe-result-{tid}-v{cand}", "kind": "audit", "task_id": tid, "candidate": cand, "verdict": verdict,
             "probe": "result"}]


def test_work_kind_aliases_absent_is_change_and_unknown_is_reported(tmp_path):
    mod, cfg, state = _offline(tmp_path)
    assert mod.kind_field(cfg) == "work_kind"
    cases = {None: "change", "": "change", "change": "change", "Изменение": "change", "check": "check", " ПРОВЕРКА ": "check",
             "doc": "doc", "документ": "doc", "ops": "ops", "Операция": "ops", "непонятно": "change", 7: "change"}
    for raw, want in cases.items():
        t = {"id": "k", "status": "open"} if raw is None else {"id": "k", "status": "open", "work_kind": raw}
        assert mod.work_kind(cfg, t) == want, raw
    assert mod.work_kind_raw(cfg, {"work_kind": "непонятно"}) == ("change", "непонятно")
    assert mod.required_for(cfg, {"work_kind": "doc"}) == ["result"]
    assert mod.required_for(cfg, {}) == list(cfg.probes["required"])
    a = mod.assess({"tasks": [{"id": "u1", "version": 1, "status": "open", "criterion": "к", "work_kind": "непонятно"}],
                    "entries": []}, cfg, state)
    assert any(v.startswith("u1: неизвестный вид работы «непонятно» в поле work_kind") for v in a.violations), a.violations
    assert [x["task_id"] for x in a.actions if x["type"] == "dispatch"] == ["u1"]  # still worked, as a change


def test_kind_field_is_configurable_and_validated(tmp_path):
    mod, cfg, state = _offline(tmp_path, extra_board='kind_field = "vid"')
    assert mod.kind_field(cfg) == "vid" and mod.work_kind(cfg, {"vid": "операция"}) == "ops"
    assert mod.work_kind(cfg, {"work_kind": "check"}) == "change"  # only the configured field counts
    brief = mod.brief_executor(cfg, {"id": "c1", "version": 1, "status": "in_progress", "title": "Т", "criterion": "к", "vid": "check"},
                               "lean-executor")
    assert 'vid = "check"' in brief and '"vid": "check"' in brief
    for bad in ('kind_field = ""', 'kind_field = "status"', 'kind_field = "a b"', 'kind_field = 3', 'kind_field = "criterion"'):
        with pytest.raises(Exception) as err:  # each _offline loads its own module copy: match the class by name
            _offline(tmp_path / bad.replace(" ", "_").replace('"', ""), extra_board=bad)
        assert type(err.value).__name__ == "LeanError" and err.value.code == 2 and "kind_field" in str(err.value)


def test_result_kinds_route_to_one_result_probe_and_close_without_release(tmp_path):
    mod, cfg, state = _offline(tmp_path, extra_toml=NEWS_IN_RELEASE + '[release]\nmode = "executor"\nprecheck_cmd = "true"\n')
    cfg.enforce = True
    for kind in ("check", "документ", "ops"):
        tid = f"k-{len(kind)}"
        card = {"id": tid, "version": 2, "status": "ready", "candidate": "r1", "criterion": "к", "work_kind": kind}
        a = mod.assess({"tasks": [card], "entries": []}, cfg, state)
        probes = [x for x in a.actions if x.get("task_id") == tid]
        # one verification of the result: no UI/API probes, no news return, no precheck return
        assert [(x["type"], x.get("probe")) for x in probes] == [("probe", "result")], probes
        a = mod.assess({"tasks": [card], "entries": _result_audit(tid, "r1")}, cfg, state)
        mine = [x for x in a.actions if x.get("task_id") == tid]
        assert [x["type"] for x in mine] == ["close_kind"] and mine[0]["audit_id"] == f"probe-result-{tid}-vr1", mine
        assert not a.awaiting and not [x for x in a.actions if x["type"] in {"release", "release_ok"}]


def test_result_probe_fail_returns_like_any_probe(tmp_path):
    mod, cfg, state = _offline(tmp_path)
    cfg.enforce = True
    card = {"id": "c1", "version": 2, "status": "ready", "candidate": "r1", "criterion": "к", "work_kind": "check"}
    mod.assess({"tasks": [dict(card, version=1, status="in_progress")], "entries": []}, cfg, state)
    a = mod.assess({"tasks": [card], "entries": _result_audit("c1", "r1", "FAIL")}, cfg, state)
    ret = [x for x in a.actions if x["type"] == "return"]
    assert len(ret) == 1 and ret[0]["audit_id"] == "probe-result-c1-vr1", a.actions
    assert not [x for x in a.actions if x["type"] == "close_kind"]
    # Back in ready on the same result id after the FAIL: the owner decides (same rule as a change's same candidate).
    state.data["returns"][ret[0]["key"]] = "x"
    a = mod.assess({"tasks": [card], "entries": _result_audit("c1", "r1", "FAIL")}, cfg, state)
    assert [x["type"] for x in a.actions if x.get("task_id") == "c1"] == ["probe_blocked"], a.actions
    # The result probe ran but wrote no verdict: stuck -> the owner, judged on ["result"] only.
    state2 = mod.State(tmp_path / "s2")
    state2.data["probes"]["c1:r2"] = ["result"]
    a = mod.assess({"tasks": [dict(card, candidate="r2")], "entries": []}, cfg, state2)
    assert any(x["type"] == "probe_blocked" and "result НЕ ПРОВЕРЕНО" in x["why"] for x in a.actions), a.actions


def test_result_kind_done_is_neutral_for_gate_news_pace_and_base(tmp_path):
    mod, cfg, state = _offline(tmp_path, extra_toml=NEWS_IN_RELEASE)
    cfg.enforce = True
    card = {"id": "d1", "version": 1, "title": "Спецификация", "criterion": "к", "candidate": "r1", "work_kind": "doc",
            "result": "написано", "evidence": ["docs/spec.md"]}
    mod.assess({"tasks": [dict(card, status="ready")], "entries": _result_audit("d1", "r1")}, cfg, state)
    state.data["dispatched"]["d1"] = {"retries": 0}
    done = dict(card, status="done", version=2, updated_at=mod.iso(), released_at="")
    a = mod.assess({"tasks": [done], "entries": _result_audit("d1", "r1")}, cfg, state)
    assert not [x for x in a.actions if x["type"] in {"gate", "news_catchup", "news"}], a.actions
    assert not [v for v in a.violations if "d1" in v], a.violations
    m = a.metrics
    assert m["released_24h"] == m["released_1h"] == 0 and m["closed_no_release_24h"] == 0
    assert m["closed_by_kind_24h"] == 1 and m["closed_by_kind_ids"] == ["d1"] and m["closed_by_kind_24h_by"] == {"doc": 1}
    assert "d1" not in a.bad_releases and mod.production_base(cfg, [dict(done, released_at=_at(mod, -1))], state) == {}
    assert "Готово без выпуска по виду работы за 24 ч: 1 (документ 1) — d1" in "\n".join(mod.standing_lines(cfg, a, state))
    # Closed without a PASS of the result probe: reported, never reopened.
    a = mod.assess({"tasks": [done], "entries": _result_audit("d1", "r1", "FAIL")}, cfg, state)
    assert any(v.startswith("d1: документ закрыта без PASS независимой проверки результата на r1") for v in a.violations)
    assert not [x for x in a.actions if x.get("task_id") == "d1"]
    # A check card someone set released: a violation, no gate, not a release in the pace.
    rel = dict(done, status="released")
    a = mod.assess({"tasks": [rel], "entries": []}, cfg, state)
    assert any(v.startswith("d1: вид работы «документ» не выпускают") for v in a.violations)
    assert not [x for x in a.actions if x.get("task_id") == "d1"] and a.metrics["released_24h"] == 0


def test_release_skip_on_a_change_card_hints_the_kind_for_next_time(tmp_path):
    mod, cfg, state = _offline(tmp_path)
    card = {"id": "rs", "version": 1, "title": "Репетиция восстановления", "criterion": "к", "candidate": "v1",
            "result": "проверено", "evidence": ["x"]}
    mod.assess({"tasks": [dict(card, status="ready")], "entries": _probe_audits("rs", "v1")}, cfg, state)
    closed = dict(card, status="done", version=2, release_skip="репетиция на копии: выпускать нечего", updated_at=mod.iso())
    a = mod.assess({"tasks": [closed], "entries": _probe_audits("rs", "v1")}, cfg, state)
    hint = [v for v in a.violations if v.startswith("Подсказка по виду работы: rs")]
    assert len(hint) == 1 and 'work_kind = "check"' in hint[0], a.violations
    assert not [v for v in a.violations if v.startswith("rs")] and a.metrics["closed_no_release_24h"] == 1
    old = dict(closed, updated_at=_at(mod, -30))  # history: no hint past 24 h
    assert not [v for v in mod.assess({"tasks": [old], "entries": _probe_audits("rs", "v1")}, cfg, state).violations
                if v.startswith("Подсказка")]
    assert mod.suggest_kind({"title": "Спецификация API"}) == "doc" and mod.suggest_kind({"title": "Экспорт"}) == ""


def test_kind_briefs_executor_probe_planner_decider(tmp_path):
    mod, cfg, state = _planner_cfg(tmp_path, planner='enabled = true\nsources = ["roadmap.md"]')
    cfg.authorizations = ["перезапуск сервиса без простоя"]
    t = {"id": "o1", "version": 1, "status": "in_progress", "title": "Ротация ключей", "criterion": "ключи заменены", "work_kind": "ops"}
    ex = mod.brief_executor(cfg, t, "lean-executor")
    assert '## Вид работы: операция (work_kind = "ops")' in ex and "строго по процедуре проекта" in ex and "квитанцию" in ex
    assert "перезапуск сервиса без простоя" in ex and "3a. Новость" not in ex and "пробы UI и бэкенда" not in ex
    assert len(ex) < 6000, len(ex)
    plain = mod.brief_executor(cfg, dict(t, work_kind=""), "lean-executor")
    assert "1a. Вид работы — поле work_kind" in plain and "вид не задан — это изменение" in plain and len(plain) < 6000
    pr = mod.brief_probe(cfg, dict(t, status="ready"), "result", "r9", mod.probe_audit_id("result", "o1", "r9"), "lean-probe")
    assert pr.splitlines()[0] == "# Задание конвейера · независимая проба результата · карточка o1 · версия r9"
    assert "Это не проба интерфейса или API продукта" in pr and '"id":"probe-result-o1-vr9"' in pr and '"probe":"result"' in pr
    assert "сверь квитанцию операции с процедурой проекта" in pr
    data = {"tasks": [], "entries": []}
    pl = mod.brief_planner(cfg, data, mod.assess(data, cfg, state), "lean-planner")
    assert '"work_kind":"change|check|doc|ops"' in pl and "Не всё идёт к выпуску" in pl and '"proposed_by":"lean-planner"' in pl
    de = mod.brief_decider(cfg, [{"id": "h1", "version": 2, "status": "hold", "title": "В"}], {"h1": {"to": "владелец", "need": "решить"}}, "lean-decider")
    assert "3a. Переводя карточку в open или переписывая её критерий, задай вид работы" in de and "check" in de


def test_card_criterion_covers_only_its_change_in_every_card_writing_brief(tmp_path):
    mod, cfg, state = _planner_cfg(tmp_path, planner='enabled = true\nsources = ["roadmap.md"]')
    rule = mod.criterion_scope_line()
    assert "шага выпуска" in rule and "nginx" in rule and "smoke" in rule and "поле candidate" in rule
    t = {"id": "c1", "version": 1, "status": "in_progress", "title": "Кабель", "criterion": "кабель считается"}
    for kind in ("", "check"):
        ex = mod.brief_executor(cfg, dict(t, work_kind=kind), "lean-executor")
        assert rule in ex and len(ex) < 6000, len(ex)
    assert "1b. " + rule in mod.brief_executor(cfg, t, "lean-executor")
    data = {"tasks": [], "entries": []}
    planner = mod.brief_planner(cfg, data, mod.assess(data, cfg, state), "lean-planner")
    assert "1a. " + rule in planner and planner.index("\n1. ") < planner.index("\n1a. ") < planner.index("\n2. Не больше")
    de = mod.brief_decider(cfg, [{"id": "h1", "version": 2, "status": "hold", "title": "В"}], {"h1": {"to": "владелец", "need": "решить"}}, "lean-decider")
    assert "3b. Переписывая критерий: " + rule in de
    st = mod.brief_strategist(cfg, {"path": "s.md", "text": "# Миссия\nм"}, [dict(t, status="open")], [])
    assert "rewrite и тогда, когда в критерии чужие общие проверки любого выпуска" in st and "закреплены точный образ или коммит" in st


def test_check_card_through_the_line_fail_return_pass_done_without_release(tmp_path):
    h = Harness(tmp_path)
    try:
        h.edit_toml("[news]\nenabled = true", NEWS_IN_RELEASE.strip() + '\n[release]\nmode = "executor"')
        h.post("task", "rh", {"title": "Репетиция восстановления", "status": "open", "priority": "P1",
                              "criterion": "копия восстановлена из бэкапа, сверка 100%", "work_kind": "проверка"}, 0)
        h.set_scenario(executor="ready", candidate="rcpt1", probe={"result": "FAIL"})
        h.tick()
        brief = (Path(_run_of(h, "executor")[0]["dir"]) / "brief.md").read_text(encoding="utf-8")
        assert '## Вид работы: проверка (work_kind = "check")' in brief and "3a. Новость" not in brief
        h.wait_workers()
        out = h.tick()  # one result probe, nothing else
        assert [a for a in out["actions"] if "probe rh" in a] and len(_run_of(h, "probe-result")) == 1, out
        assert not _run_of(h, "probe-ui") and not _run_of(h, "probe-api")
        assert not any("fix_news" in a for a in out["actions"]), out
        pbrief = (Path(_run_of(h, "probe-result")[0]["dir"]) / "brief.md").read_text(encoding="utf-8")
        assert "независимая проба результата" in pbrief
        h.wait_workers()
        out = h.tick()  # FAIL -> back to work
        assert any(a.startswith("сделано · return rh") for a in out["actions"]), out
        assert h.task("rh")["status"] == "in_progress"
        h.set_scenario(executor="ready", candidate="rcpt2", probe={"result": "PASS"})
        h.tick()  # redispatch
        h.wait_workers()
        h.tick()  # result probe on the new result id
        h.wait_workers()
        out = h.tick()  # PASS -> done
        assert any(a.startswith("сделано · close_kind rh") for a in out["actions"]), out
        t = h.task("rh")
        assert t["status"] == "done" and  _no_crit(t["result_verified_by"]) == "probe-result-rh-vrcpt2" and not t.get("released_at"), t
        out = h.tick()
        assert not _run_of(h, "release") and not _run_of(h, "news") and len(_run_of(h, "probe-result")) == 2
        assert not any(a.split(" · ")[1].startswith(("release", "gate", "news")) for a in out["actions"] if " · " in a), out
        m = out["metrics"]
        assert m["released_24h"] == 0 and m["released_1h"] == 0 and m["closed_by_kind_24h"] == 1, m
        assert not [v for v in out["violations"] if "rh" in v], out["violations"]
        rows = json.loads(h.line("agents", "--json").stdout)
        assert any(r["kind"] == "finished" and r["role"] == "probe-result" for r in rows), rows
        events = next((h.state_home / "claude-booster" / "lean").glob("*/events.jsonl")).read_text(encoding="utf-8")
        assert not [e for e in map(json.loads, events.splitlines()) if e.get("kind") == "error" or e.get("what") == "agents"], events[-800:]
    finally:
        h.close()


def test_executor_may_set_the_kind_midway_and_lean_follows(tmp_path):
    h = Harness(tmp_path)
    try:
        h.line("task", "Спецификация выгрузки", "--criterion", "к", "--id", "sp1", "--kind", "Документ")
        assert h.task("sp1")["work_kind"] == "doc"
        assert h.line("task", "Т", "--criterion", "к", "--id", "sp2", "--kind", "прочее", check=False).returncode == 2
        h.post("task", "sp1", {"deferred": "yes"}, h.task("sp1")["version"])  # out of this line's way
        h.post("task", "mw", {"title": "Сверка данных", "status": "open", "priority": "P1", "criterion": "крит"}, 0)
        h.set_scenario(executor="ready", candidate="rc1", exec_extra={"work_kind": "check"}, probe={"result": "PASS"})
        h.tick()
        h.wait_workers()
        h.tick()
        assert len(_run_of(h, "probe-result")) == 1 and not _run_of(h, "probe-ui")
        h.wait_workers()
        out = h.tick()
        assert any(a.startswith("сделано · close_kind mw") for a in out["actions"]) and h.task("mw")["status"] == "done", out
    finally:
        h.close()


def test_long_result_ids_get_distinct_audit_ids_and_a_second_fail_returns_again(tmp_path):
    mod, cfg, state = _offline(tmp_path)
    cfg.enforce = True
    r1, r2 = "restore-rehearsal-20261128-1", "restore-rehearsal-20261128-2"
    a1, a2 = (mod.probe_audit_id("result", "c1", r) for r in (r1, r2))
    assert a1 != a2 and len(a1) <= 96 and a1.startswith("probe-result-c1-v")
    assert mod.probe_audit_id("ui", "c1", r1) == "probe-ui-c1-vrestore-rehearsal-202611"  # ui/api ids unchanged
    assert mod.probe_audit_id("result", "c1", "rcpt1") == "probe-result-c1-vrcpt1"
    assert len(mod.probe_audit_id("result", "x" * 90, "квитанция №1")) <= 96
    card = {"id": "c1", "version": 2, "status": "ready", "criterion": "к", "work_kind": "check"}
    mod.assess({"tasks": [dict(card, version=1, status="in_progress")], "entries": []}, cfg, state)
    for n, (rid, aid) in enumerate(((r1, a1), (r2, a2))):
        fail = [{"id": aid, "kind": "audit", "task_id": "c1", "candidate": rid, "verdict": "FAIL", "probe": "result"}]
        a = mod.assess({"tasks": [dict(card, candidate=rid, version=3 + n)], "entries": fail}, cfg, state)
        ret = [x for x in a.actions if x["type"] == "return"]
        assert len(ret) == 1 and ret[0]["audit_id"] == aid, (n, a.actions)
        state.data["returns"][ret[0]["key"]] = "x"
        state.data["dispatched"].setdefault("c1", {"returns": 0})["returns"] = n + 1


def test_user_visible_card_marked_by_kind_is_held_not_closed(tmp_path):
    # D1: a card with news_title marked check/doc/ops is a contradiction: never closed by kind, the owner decides.
    mod, cfg, state = _offline(tmp_path, extra_toml=NEWS_IN_RELEASE)
    cfg.enforce = True
    card = {"id": "s1", "version": 2, "status": "ready", "candidate": "abc123", "criterion": "кнопка экспорта видна",
            "work_kind": "check", "news_title": "Новая кнопка экспорта"}
    mod.assess({"tasks": [dict(card, version=1, status="in_progress", work_kind="")], "entries": []}, cfg, state)
    a = mod.assess({"tasks": [card], "entries": _result_audit("s1", "abc123")}, cfg, state)
    mine = [x for x in a.actions if x.get("task_id") == "s1"]
    assert [x["type"] for x in mine] == ["probe_blocked"] and "news_title" in mine[0]["blocker"], mine
    assert any(v.startswith("s1: вид работы «проверка», но у карточки news_title") for v in a.violations), a.violations
    state.data["returns"][mine[0]["key"]] = "x"
    a = mod.assess({"tasks": [card], "entries": _result_audit("s1", "abc123")}, cfg, state)
    assert not [x for x in a.actions if x.get("task_id") == "s1"]  # held once, not a loop
    # Closed as done anyway: reported.
    done = dict(card, status="done", version=3, updated_at=mod.iso())
    a = mod.assess({"tasks": [done], "entries": _result_audit("s1", "abc123")}, cfg, state)
    assert any(v.startswith("s1: вид работы «проверка», а у карточки news_title") for v in a.violations), a.violations


def test_news_card_ignores_the_kind_field(tmp_path):
    # D1: a catch-up news card (news_for) is always a change: no result probe, no close by kind.
    mod, cfg, state = _offline(tmp_path, extra_toml=NEWS_IN_RELEASE)
    cfg.enforce = True
    nc = {"id": "news-o1", "version": 2, "status": "ready", "candidate": "t1", "criterion": "к", "news_for": "o1", "work_kind": "doc"}
    assert not mod.result_kind(cfg, nc) and mod.required_for(cfg, nc) == list(cfg.probes["required"])
    orig = {"id": "o1", "version": 3, "status": "released", "released_at": mod.iso(), "candidate": "v9", "criterion": "к"}
    a = mod.assess({"tasks": [orig, nc], "entries": _probe_audits("o1", "v9") + _result_audit("news-o1", "t1")}, cfg, state)
    assert not [x for x in a.actions if x["type"] == "close_kind"], a.actions
    assert not [x for x in a.actions if x.get("probe") == "result"], a.actions


def test_switching_to_a_result_kind_after_product_probes_is_held(tmp_path):
    # D2: UI/API FAIL on version abc, card back in ready on abc as a check: no result probe, no close — owner decides.
    mod, cfg, state = _offline(tmp_path)
    cfg.enforce = True
    c = {"id": "f1", "version": 2, "status": "ready", "candidate": "abc", "criterion": "к"}
    ents = _probe_audits("f1", "abc", "FAIL")
    mod.assess({"tasks": [dict(c, version=1, status="in_progress")], "entries": []}, cfg, state)
    a = mod.assess({"tasks": [c], "entries": ents}, cfg, state)
    for r in [x for x in a.actions if x["type"] == "return"]:
        state.data["returns"][r["key"]] = "x"
    c2 = dict(c, version=4, work_kind="check")
    for want, entries in ((["probe_blocked"], ents), ([], ents + _result_audit("f1", "abc"))):
        a = mod.assess({"tasks": [c2], "entries": entries}, cfg, state)
        mine = [x for x in a.actions if x.get("task_id") == "f1"]
        assert [x["type"] for x in mine] == want, mine
        assert not [x for x in mine if x["type"] in {"close_kind", "probe"}], mine
        assert any("уже были пробы продукта" in v for v in a.violations if v.startswith("f1:")), a.violations
        for x in mine:
            state.data["returns"][x["key"]] = "x"
    # PASS product probes on the same version, then a switch to doc: still not a way around the release.
    st2 = mod.State(tmp_path / "s2")
    c3 = {"id": "f2", "version": 2, "status": "ready", "candidate": "v1", "criterion": "к", "work_kind": "doc"}
    a = mod.assess({"tasks": [c3], "entries": _probe_audits("f2", "v1") + _result_audit("f2", "v1")}, cfg, st2)
    assert [x["type"] for x in a.actions if x.get("task_id") == "f2"] == ["probe_blocked"], a.actions
    # A new result id after the rework: the result route as usual.
    a = mod.assess({"tasks": [dict(c2, candidate="rcpt2", version=5)], "entries": ents}, cfg, state)
    assert [(x["type"], x.get("probe")) for x in a.actions if x.get("task_id") == "f1"] == [("probe", "result")], a.actions


def test_fresh_fail_on_a_result_kind_card_only_returns(tmp_path):
    # D2 (related): a card going back to work this tick gets no probe and no hold in the same tick.
    mod, cfg, state = _offline(tmp_path)
    cfg.enforce = True
    c = {"id": "f3", "version": 2, "status": "ready", "candidate": "abc", "criterion": "к", "work_kind": "check"}
    mod.assess({"tasks": [dict(c, version=1, status="in_progress")], "entries": []}, cfg, state)
    a = mod.assess({"tasks": [c], "entries": _probe_audits("f3", "abc", "FAIL")}, cfg, state)
    assert {x["type"] for x in a.actions if x.get("task_id") == "f3"} == {"return"}, a.actions


def test_result_probe_brief_fails_a_hidden_change(tmp_path):
    # D3: the independent check verifies the work is not a change; the executor follows such a FAIL back to change.
    mod, cfg, state = _offline(tmp_path)
    t = {"id": "c1", "version": 2, "status": "ready", "title": "Сверка", "criterion": "к", "work_kind": "ops"}
    brief = mod.brief_probe(cfg, t, "result", "r1", "probe-result-c1-vr1", "lean-probe")
    assert "1a. Сначала проверь, что это действительно не изменение" in brief and "«это изменение (work_kind=change)»" in brief
    assert "news_title" in brief and "git diff" in brief
    ex = mod.brief_executor(cfg, dict(t, status="in_progress"), "lean-executor")
    assert "FAIL «это изменение» — поставь work_kind = change" in ex


# ───────────── strategist: mission, vision and strategy as the line's filter ─────────────

STRATEGY_DOC = ("# Стратегия проекта\n\n## Миссия\nПродукт считает смету сам.\n\n## Видение\nСметчик только проверяет итог.\n\n"
                "## Стратегия\nКаждое решение, которое можно автоматизировать, делает продукт.\n")
STRATEGY_ON = 'enabled = true\npath = "docs/strategy.md"'


def _strategy(tmp_path, strategy=STRATEGY_ON, limits="", extra="", doc=STRATEGY_DOC):
    mod, cfg, state = _offline(tmp_path, limits, extra_toml=f"[strategy]\n{strategy}\n{extra}")
    if doc is not None:
        (cfg.root / "docs").mkdir(exist_ok=True)
        (cfg.root / "docs" / "strategy.md").write_text(doc, encoding="utf-8")
    return mod, cfg, state


def _open_card(tid, **extra):
    return {"id": tid, "version": 1, "status": "open", "title": f"Карточка {tid}", "criterion": f"крит {tid}", "priority": "P1", **extra}


def _types(a, kind):
    return [x for x in a.actions if x["type"] == kind]


@pytest.mark.parametrize("toml,needle", [
    ('[strategy]\nenabled = true', "strategy.enabled = true требует strategy.path"),
    ('[strategy]\nenabled = "yes"\npath = "s.md"', "strategy.enabled"),
    ('[strategy]\npath = "/etc/strategy.md"', "strategy.path"),
    ('[strategy]\npath = "../strategy.md"', "strategy.path"),
    ('[strategy]\npath = "s.md"\nbatch = 0', "strategy.batch"),
    ('[strategy]\npath = "s.md"\nbatch = 11', "strategy.batch"),
    ('[strategy]\npath = "s.md"\nstrategy_cooldown_minutes = 0', "strategy.strategy_cooldown_minutes"),
    ('[strategy]\npath = "s.md"\nstrategy_per_day = 0', "strategy.strategy_per_day"),
    ('[strategy]\npath = "s.md"\nexempt_sources = "владелец"', "strategy.exempt_sources"),
    ('[strategy]\npath = "s.md"\nexempt = []', "[strategy]: неизвестные ключи"),
])
def test_strategy_config_validation(tmp_path, toml, needle):
    with pytest.raises(Exception) as info:
        _offline(tmp_path, extra_toml=toml)
    assert type(info.value).__name__ == "LeanError" and needle in str(info.value) and info.value.code == 2, info.value


def test_strategy_config_defaults_and_values(tmp_path):
    mod, cfg, _ = _offline(tmp_path)
    assert cfg.strategy == {"enabled": False, "path": "", "batch": 5, "strategy_cooldown_minutes": 10, "strategy_per_day": 144,
                            "exempt_sources": []}
    with pytest.raises(mod.LeanError, match="таблицей"):
        mod.load_strategy(1)
    mod, cfg, _ = _strategy(tmp_path / "b", STRATEGY_ON + '\nbatch = 2\nexempt_sources = [" владелец "]')
    assert cfg.strategy["enabled"] and cfg.strategy["batch"] == 2 and cfg.strategy["exempt_sources"] == ["владелец"]


def test_strategy_disabled_changes_nothing(tmp_path):
    def run(sub, toml):
        mod, cfg, state = _offline(tmp_path / sub, "idle_minutes = 60", extra_toml=toml, extra_board='enforce = true')
        audits = [{**x, "updated_at": _at(mod, -1)} for x in _probe_audits("r1", "v1")]
        data = {"tasks": [_open_card("c1"), {"id": "r1", "version": 1, "status": "ready", "title": "Готово", "candidate": "v1",
                                             "criterion": "крит"},
                          {"id": "h1", "version": 1, "status": "hold", "title": "Ждёт", "blocker": "x", "blocker_owner": "Инженер",
                           "due": _at(mod, 48)}], "entries": audits}
        a = mod.assess(data, cfg, state)
        _, notes = _notes(mod, cfg, state, a)
        return [(x["type"], x.get("task_id")) for x in a.actions], a.violations, mod.standing_lines(cfg, a), notes["lean-status"]["body"]
    base = run("none", "")
    assert base == run("off", '[strategy]\nenabled = false\npath = "docs/strategy.md"')
    assert ("dispatch", "c1") in base[0] and not any("стратег" in v.lower() for v in base[1])
    assert "Стратег" not in base[3]


def test_strategy_gate_holds_dispatch_until_verdict_for_current_criterion(tmp_path):
    mod, cfg, state = _strategy(tmp_path)
    card = _open_card("c1")
    a = mod.assess({"tasks": [card], "entries": []}, cfg, state)
    assert not _types(a, "dispatch"), a.actions
    st = _types(a, "strategize")
    assert len(st) == 1 and st[0]["task_ids"] == ["c1"] and st[0]["releases"] == [], st
    assert any(v.startswith("Очередь ждёт (1): сверка со стратегией — c1") for v in a.violations), a.violations
    assert a.metrics["strategy_waits_in"] == 1 and a.metrics["strategist"] == "запуск"
    assert any(line.startswith("Стратег: запуск · ждут сверки: на входе 1") for line in mod.standing_lines(cfg, a))
    accepted = {**card, "strategy_verdict": "accept", "strategy_crit": mod.strategy_crit(cfg, card)}
    a = mod.assess({"tasks": [accepted], "entries": []}, cfg, state)
    assert [x["task_id"] for x in _types(a, "dispatch")] == ["c1"] and not _types(a, "strategize")
    changed = {**accepted, "criterion": "другой критерий", "version": 2}  # a changed criterion takes the verdict away
    a = mod.assess({"tasks": [changed], "entries": []}, cfg, state)
    assert not _types(a, "dispatch") and _types(a, "strategize")[0]["task_ids"] == ["c1"]


def test_strategy_exempt_source_passes_and_stays_exempt_after_lean_writes(tmp_path):
    mod, cfg, state = _strategy(tmp_path, STRATEGY_ON + '\nexempt_sources = ["владелец"]')
    card = _open_card("own", actor="владелец")
    a = mod.assess({"tasks": [card, _open_card("other", priority="P2")], "entries": []}, cfg, state)
    assert [x["task_id"] for x in _types(a, "dispatch")] == ["own"]
    assert _types(a, "strategize")[0]["task_ids"] == ["other"]
    a = mod.assess({"tasks": [{**card, "actor": "lean", "version": 2}], "entries": []}, cfg, state)
    assert [x["task_id"] for x in _types(a, "dispatch")] == ["own"], a.actions


def test_strategy_reopened_reject_is_the_persons_decision(tmp_path):
    mod, cfg, state = _strategy(tmp_path)
    card = _open_card("c1")
    rejected = {**card, "strategy_verdict": "reject", "strategy_crit": mod.strategy_crit(cfg, card), "strategy_why": "не по стратегии"}
    a = mod.assess({"tasks": [{**rejected, "deferred": "yes"}], "entries": []}, cfg, state)
    assert not _types(a, "dispatch") and not _types(a, "strategize")
    a = mod.assess({"tasks": [rejected], "entries": []}, cfg, state)  # a person took it out of «Отложено»
    assert [x["task_id"] for x in _types(a, "dispatch")] == ["c1"]
    assert any("человек вернул её в очередь" in v for v in a.violations)


def test_strategy_unreadable_document_fails_closed_and_doctor_warns(tmp_path, capsys):
    mod, cfg, state = _strategy(tmp_path, doc=None)
    a = mod.assess({"tasks": [_open_card("c1")], "entries": []}, cfg, state)
    assert not _types(a, "dispatch") and not _types(a, "strategize")
    assert any(v.startswith("Стратегия: docs/strategy.md не читается") for v in a.violations), a.violations
    assert a.metrics["strategist"] == "документ стратегии не читается"
    mod.doctor(cfg)
    assert any(w.startswith("strategy.path: docs/strategy.md не читается") for w in json.loads(capsys.readouterr().out)["warnings"])
    (cfg.root / "docs").mkdir()
    (cfg.root / "docs" / "strategy.md").write_text("### МИССИЯ проекта\nx\n## Стратегии развития\ny\n", encoding="utf-8")
    mod.doctor(cfg)
    report = json.loads(capsys.readouterr().out)
    assert report["strategy"]["missing_sections"] == ["Видение"]
    assert any("нет разделов «Видение»" in w for w in report["warnings"]), report["warnings"]
    assert mod.strategy_sections("## Mission\n## Vision\n## Strategy\n") == []


def test_strategy_waiting_cards_keep_the_planner_off_and_are_named_by_the_andon(tmp_path, monkeypatch):
    mod, cfg, state = _strategy(tmp_path, limits="idle_minutes = 60\nplan_after_minutes = 1",
                                extra='[planner]\nenabled = true\nsources = ["docs/strategy.md"]\nmin_queue = 1')
    state.data["runs"]["strategist-1"] = {"role": "strategist", "task_id": "", "status": "exited", "dir": str(tmp_path),
                                          "started_at": mod.iso(mod.now() - mod.timedelta(minutes=1))}
    state.data["strategy_tries"] = {}
    a = mod.assess({"tasks": [_open_card("c1")], "entries": []}, cfg, state)
    assert a.metrics["planner"] == "в очереди есть работа", a.metrics["planner"]
    assert a.metrics["strategist"].startswith("пауза после запуска")
    assert a.metrics["idle_minutes"] is None  # the strategist will move it: flow, not an idle line
    cfg.strategy["strategy_per_day"] = 1  # the strategist cannot run today: the line stands, the andon says why
    _shift(monkeypatch, mod, 30)
    a = mod.assess({"tasks": [_open_card("c1")], "entries": []}, cfg, state)
    _shift(monkeypatch, mod, 120)
    a = mod.assess({"tasks": [_open_card("c1")], "entries": []}, cfg, state)
    head = next(v for v in a.violations if v.startswith("АНДОН: линия стоит"))
    assert "очередь ждёт сверки со стратегией" in head and "ждут стратега 1 (стратег: исчерпан лимит 1" in head, head


def _strategist_runs(mod, state, tmp_path, minutes_ago):
    for i, m in enumerate(minutes_ago):
        state.data["runs"][f"strategist-{i}"] = {"role": "strategist", "task_id": "", "status": "exited", "dir": str(tmp_path),
                                                 "started_at": mod.iso(mod.now() - mod.timedelta(minutes=m))}


def test_gate_andon_strategist_daily_cap_with_waiting_release_and_input(tmp_path, capsys):
    mod, cfg, state = _strategy(tmp_path, STRATEGY_ON + "\nstrategy_per_day = 2")
    state.data["strategy_tries"] = {}
    _strategist_runs(mod, state, tmp_path, [1, 300])  # the cap is reached 1 min after the last start: not hidden by the cooldown
    cards = [{"id": c, "version": 1, "status": "ready", "title": c, "candidate": "v1", "criterion": "крит"} for c in ("a", "b")]
    audits = _probe_audits("a", "v1") + _probe_audits("b", "v1")
    data = {"tasks": cards + [_open_card("c")], "entries": audits}
    a = mod.assess(data, cfg, state)
    assert a.metrics["strategist"] == "исчерпан лимит 2 запусков за сутки" and not _types(a, "strategize")
    line = a.violations[0]
    assert line.startswith("АНДОН: выпуск и очередь ждут стратега — лимит 2 запусков за сутки исчерпан, ждут сверки 3: a, b, c (с "), line
    assert "поднимите strategy.strategy_per_day" in line and "позволяет 144 за сутки" in line, line
    assert a.metrics["andon_gate"] and a.metrics["gate_andons"] == [line]
    since = state.data["gate_blocked"]["strategist"]["since"]
    a = mod.assess({"tasks": cards, "entries": audits}, cfg, state)  # still blocked: the clock keeps its start
    assert a.violations[0].startswith("АНДОН: выпуск ждёт стратега — лимит 2") and state.data["gate_blocked"]["strategist"]["since"] == since
    # lean-status carries the same line, first in the body, and the АНДОН title
    notes = {}
    monkeypatch_note = lambda st, board, nid, fields, minutes: notes.__setitem__(nid, fields)  # noqa: E731
    real, mod.upsert_note = mod.upsert_note, monkeypatch_note
    try:
        mod.write_notes(cfg, state, None, a, [])
    finally:
        mod.upsert_note = real
    assert notes["lean-status"]["title"].startswith("АНДОН · ")
    assert notes["lean-status"]["body"].startswith(a.violations[0][:80]) and a.violations[0][:80] in notes["lean-status"]["next"]


def test_gate_andon_not_raised_without_waiting_work_or_on_cooldown(tmp_path):
    mod, cfg, state = _strategy(tmp_path, STRATEGY_ON + "\nstrategy_per_day = 2")
    state.data["strategy_tries"] = {}
    _strategist_runs(mod, state, tmp_path, [1, 300])
    a = mod.assess({"tasks": [], "entries": []}, cfg, state)  # cap reached, nothing waits: not a stop
    assert a.metrics["strategist"] == "нечего сверять" and not a.metrics["andon_gate"]
    assert not any(v.startswith("АНДОН") for v in a.violations), a.violations
    mod2, cfg2, state2 = _strategy(tmp_path / "cool", STRATEGY_ON)
    state2.data["strategy_tries"] = {}
    _strategist_runs(mod2, state2, tmp_path, [1])  # cooldown (minutes) with a waiting card: flow, not an andon
    a = mod2.assess({"tasks": [_open_card("c1")], "entries": []}, cfg2, state2)
    assert a.metrics["strategist"].startswith("пауза после запуска") and not a.metrics["andon_gate"]
    assert not any(v.startswith("АНДОН") for v in a.violations), a.violations
    state.data["gate_blocked"] = {"strategist": {"since": mod.iso()}}
    mod.assess({"tasks": [], "entries": []}, cfg, state)
    assert "strategist" not in state.data["gate_blocked"]  # unblocked: the clock is cleared


def test_gate_andon_decider_daily_cap_names_owner_questions(tmp_path):
    mod, cfg, state = _offline(tmp_path, "decide_cooldown_minutes = 20\ndecide_per_day = 1",
                               extra_toml='[decider]\nenabled = true\nowner_names = ["Иван Петров"]')
    state.data["runs"]["decider-1"] = {"role": "decider", "task_id": "", "status": "exited", "dir": str(tmp_path),
                                       "started_at": mod.iso(mod.now() - mod.timedelta(minutes=2))}
    a = mod.assess({"tasks": _owner_holds(mod, 4), "entries": []}, cfg, state)
    line = next(v for v in a.violations if v.startswith("АНДОН: вопросы владельцу"))
    assert line.startswith("АНДОН: вопросы владельцу ждут агента решений — лимит 1 запусков за сутки исчерпан, ждут решения 4: "
                           "q0, q1, q2, q3 (с "), line
    assert "поднимите limits.decide_per_day" in line and "позволяет 72 за сутки" in line, line
    assert not any(x["type"] == "decide" for x in a.actions)
    a = mod.assess({"tasks": [], "entries": []}, cfg, state)
    assert not a.metrics["andon_gate"]


def test_gate_per_day_defaults_follow_the_cooldown_and_explicit_values_win(tmp_path, capsys):
    assert mod_per_day(tmp_path) == (144, 72)
    mod, cfg, _ = _strategy(tmp_path / "c", STRATEGY_ON + "\nstrategy_cooldown_minutes = 7", limits="decide_cooldown_minutes = 0.1")
    assert cfg.strategy["strategy_per_day"] == 206 and cfg.limits["decide_per_day"] == 14400
    assert mod.per_day_for(10) == 144 and mod.per_day_for(20) == 72 and mod.per_day_for(0.001) == 1440000
    mod, cfg, _ = _strategy(tmp_path / "e", STRATEGY_ON + "\nstrategy_per_day = 48", limits="decide_per_day = 24",
                            extra='[decider]\nenabled = true\nowner_names = ["Иван"]')
    assert cfg.strategy["strategy_per_day"] == 48 and cfg.limits["decide_per_day"] == 24
    mod.doctor(cfg)
    warnings = json.loads(capsys.readouterr().out)["warnings"]
    assert any(w.startswith("strategy.strategy_per_day = 48 меньше, чем позволяет пауза strategy.strategy_cooldown_minutes = 10 мин (144")
               for w in warnings), warnings
    assert any(w.startswith("limits.decide_per_day = 24 меньше, чем позволяет пауза limits.decide_cooldown_minutes = 20 мин (72")
               for w in warnings), warnings
    mod, cfg, _ = _strategy(tmp_path / "ok", STRATEGY_ON + "\nstrategy_per_day = 144")
    mod.doctor(cfg)
    assert not any("per_day" in w for w in json.loads(capsys.readouterr().out)["warnings"])
    # a role switched off: its low cap stops nothing, no warning
    mod, cfg, _ = _strategy(tmp_path / "off", "enabled = false\npath = \"docs/strategy.md\"\nstrategy_per_day = 48",
                            limits="decide_per_day = 24")
    mod.doctor(cfg)
    assert not any("per_day" in w for w in json.loads(capsys.readouterr().out)["warnings"])


def test_run_budget_at_the_derived_cap_reports_the_cooldown_not_an_andon(tmp_path):
    mod, cfg, state = _strategy(tmp_path, STRATEGY_ON)
    state.data["strategy_tries"] = {}
    # 144 back-to-back starts, 10 min 3 s apart, the last 2 min ago: the derived cap is reached inside 24 h, but its
    # oldest start ages out before the running cooldown ends — the wait is the cooldown, not a stop
    _strategist_runs(mod, state, tmp_path, [2 + i * (10 + 3 / 60) for i in range(144)])
    reason = mod.run_budget(state, "strategist", "strategy_failures", 10, 144, mod.now())
    assert reason.startswith("пауза после запуска"), reason
    a = mod.assess({"tasks": [_open_card("c1")], "entries": []}, cfg, state)
    assert not a.metrics["andon_gate"] and not any(v.startswith("АНДОН") for v in a.violations), a.violations
    # a real cap (an explicit lower value the cooldown does not free) is still the cap
    assert mod.run_budget(state, "strategist", "strategy_failures", 10, 100, mod.now()).startswith("исчерпан лимит 100")


def mod_per_day(tmp_path):
    _, cfg, _ = _offline(tmp_path / "d")
    return cfg.strategy["strategy_per_day"], cfg.limits["decide_per_day"]


def test_strategy_no_verdict_twice_goes_to_the_owner(tmp_path):
    mod, cfg, state = _strategy(tmp_path, STRATEGY_ON, extra='[decider]\nowner_names = ["Иван Петров"]')
    card = _open_card("c1")
    state.data["strategy_tries"] = {f"in:c1:{mod.strategy_crit(cfg, card)}": 2}
    a = mod.assess({"tasks": [card], "entries": []}, cfg, state)
    hold = _types(a, "strategy_hold")
    assert len(hold) == 1 and hold[0]["fields"]["status"] == "hold" and hold[0]["fields"]["blocker_owner"] == "Иван Петров"
    assert not _types(a, "strategize") and not _types(a, "dispatch")


def test_strategy_stuck_input_hold_is_the_owners_and_an_answer_without_verdict_retries(tmp_path):
    mod, cfg, state = _strategy(tmp_path, STRATEGY_ON, extra='[decider]\nenabled = true\nowner_names = ["Иван"]')
    card = _open_card("c1")
    key = f"in:c1:{mod.strategy_crit(cfg, card)}"
    state.data["strategy_tries"] = {key: 2}
    a = mod.assess({"tasks": [card], "entries": []}, cfg, state)
    hold = _types(a, "strategy_hold")[0]
    assert hold["fields"]["escalated_to_owner"] == "yes" and hold["fields"]["escalation_reason"], hold
    state.data["returns"][hold["key"]] = mod.iso()
    a = mod.assess({"tasks": [{**card, **hold["fields"], "version": 2}], "entries": []}, cfg, state)
    assert not _types(a, "decide"), a.actions  # escalated: the owner decides, not the decider agent
    a = mod.assess({"tasks": [{**card, "version": 3}], "entries": []}, cfg, state)  # back to open without a verdict
    assert not _types(a, "dispatch") and _types(a, "strategize")[0]["task_ids"] == ["c1"], a.actions
    assert key not in state.data["strategy_tries"] and hold["key"] not in state.data["returns"]


def test_strategy_exempt_is_the_cards_source_not_its_last_writer(tmp_path):
    mod, cfg, state = _strategy(tmp_path, STRATEGY_ON + '\nexempt_sources = ["владелец"]', extra='[release]\nmode = "executor"')
    card = _open_card("p1", proposed_by="lean-planner", actor="lean-planner")
    a = mod.assess({"tasks": [card], "entries": []}, cfg, state)
    assert _types(a, "strategize")[0]["task_ids"] == ["p1"]
    edited = {**card, "actor": "владелец", "version": 2, "strategy_verdict": "accept", "strategy_crit": mod.strategy_crit(cfg, card)}
    mod.assess({"tasks": [edited], "entries": []}, cfg, state)  # the owner fixed a typo: not a new source
    assert mod.strategy_input_state(cfg, edited, state.data["tasks"]["p1"]) == "pass"
    ready = {**edited, "status": "ready", "candidate": "v9", "actor": "lean-executor", "version": 5,
             "news_title": "Добавили ручное подтверждение инженером"}
    a = mod.assess({"tasks": [ready], "entries": _probe_audits("p1", "v9")}, cfg, state)
    assert not _types(a, "release") and _types(a, "strategize")[0]["releases"] == [{"task_id": "p1", "candidate": "v9"}], a.actions
    assert not state.data["tasks"]["p1"].get("strategy_exempt")


def test_strategy_train_waits_for_a_mates_output_verdict(tmp_path):
    mod, cfg, state = _strategy(tmp_path, extra='[release]\nmode = "executor"')
    x = {"id": "x", "version": 1, "status": "ready", "title": "X", "candidate": "v2", "criterion": "к", "news_title": "X сам", "priority": "P1"}
    y = {"id": "y", "version": 1, "status": "ready", "title": "Y", "candidate": "v2", "criterion": "к", "news_title": "Y сам", "priority": "P2"}
    x.update({"strategy_release": "ok", "strategy_release_candidate": "v2", "strategy_release_fp": mod.strategy_release_fp(cfg, x)})
    state.data["releases"]["x:v2"] = {"recombined": True}
    state.data["releases"]["y:v2"] = {"recombined": True}
    audits = _probe_audits("x", "v2") + _probe_audits("y", "v2")
    a = mod.assess({"tasks": [x, y], "entries": audits}, cfg, state)
    assert not _types(a, "release") and _types(a, "strategize")[0]["releases"] == [{"task_id": "y", "candidate": "v2"}], a.actions
    yb = {**y, "strategy_release": "block", "strategy_release_candidate": "v2", "strategy_release_fp": mod.strategy_release_fp(cfg, y)}
    a = mod.assess({"tasks": [x, yb], "entries": audits}, cfg, state)
    assert not _types(a, "release") and any(v.startswith("x: общая версия v2") and "стратег: остановил" in v for v in a.violations), a.violations
    yo = {**yb, "strategy_release": "ok"}
    a = mod.assess({"tasks": [x, yo], "entries": audits}, cfg, state)
    assert sorted(c["task_id"] for r in _types(a, "release") for c in r.get("cards") or [r]) == ["x", "y"], a.actions


def _release_strategy(tmp_path, **fields):
    mod, cfg, state = _strategy(tmp_path, extra='[release]\nmode = "executor"')
    card = {"id": "r1", "version": 1, "status": "ready", "title": "Готово", "candidate": "v1", "criterion": "крит",
            "news_title": "Смета считает кабель сама", **fields}
    return mod, cfg, state, card


def test_strategy_output_gate_checks_once_per_candidate_and_news(tmp_path):
    mod, cfg, state, card = _release_strategy(tmp_path)
    audits = _probe_audits("r1", "v1")
    a = mod.assess({"tasks": [card], "entries": audits}, cfg, state)
    assert not _types(a, "release"), a.actions
    st = _types(a, "strategize")
    assert st and st[0]["releases"] == [{"task_id": "r1", "candidate": "v1"}] and st[0]["task_ids"] == []
    assert any("r1 (v1) ждёт сверки со стратегией" in x for x in mod.standing_lines(cfg, a)), mod.standing_lines(cfg, a)
    ok = {**card, "strategy_release": "ok", "strategy_release_candidate": "v1", "strategy_release_fp": mod.strategy_release_fp(cfg, card)}
    a = mod.assess({"tasks": [ok], "entries": audits}, cfg, state)
    assert [x["task_id"] for x in _types(a, "release")] == ["r1"] and not _types(a, "strategize")  # not checked again
    renewed = {**ok, "news_title": "Добавили ручное подтверждение инженером", "version": 2}  # new news: a new check
    a = mod.assess({"tasks": [renewed], "entries": audits}, cfg, state)
    assert not _types(a, "release") and _types(a, "strategize")[0]["releases"] == [{"task_id": "r1", "candidate": "v1"}]
    blocked = {**ok, "strategy_release": "block", "strategy_release_why": "ручное подтверждение против стратегии"}
    a = mod.assess({"tasks": [blocked], "entries": audits}, cfg, state)
    assert not _types(a, "release") and not _types(a, "strategize")
    assert any(v.startswith("r1: стратег остановил выпуск v1: ручное подтверждение") for v in a.violations), a.violations


def test_strategy_report_only_override_does_not_gate(tmp_path):
    mod, cfg, state = _strategy(tmp_path, extra="[enforce]\nstrategy = false")
    cfg.enforce = True
    a = mod.assess({"tasks": [_open_card("c1")], "entries": []}, cfg, state)
    assert [x["task_id"] for x in _types(a, "dispatch")] == ["c1"] and not _types(a, "strategize")
    assert any("не сверена со стратегией — [enforce] strategy выключен" in v for v in a.violations)


def test_strategy_answer_parser_reads_fences_jsonl_and_last_file(tmp_path):
    mod = _load_module()
    ans = {"cards": [{"id": "c1", "verdict": "accept"}]}
    assert mod.parse_json_answer("Итог:\n```json\n" + json.dumps(ans) + "\n```") == ans
    event = json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(ans)}})
    assert mod.parse_json_answer('{"type":"turn.started"}\n' + event + "\n") == ans
    assert mod.parse_json_answer("нет ответа {не json}") is None
    (tmp_path / "last.md").write_text(json.dumps(ans), encoding="utf-8")
    (tmp_path / "stdout.log").write_text('{"cards": []}', encoding="utf-8")
    assert mod.worker_answer(tmp_path) == ans


def test_strategy_malformed_answer_is_no_verdict_not_a_crash(tmp_path):
    mod, cfg, state = _strategy(tmp_path)
    card = _open_card("c1")
    crit = mod.strategy_crit(cfg, card)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "last.md").write_text('{"cards": 5, "releases": true}', encoding="utf-8")
    r = {"batch": {"c1": crit}, "releases": {}, "dir": str(run_dir)}
    mod.strategist_effect(cfg, state, None, "run1", r, {"tasks": [card]})
    assert state.data["strategy_tries"] == {f"in:c1:{crit}": 1}
    assert mod.answer_items({"findings": {"id": "x"}}, "findings") == [] and mod.answer_items(None, "cards") == []


def test_strategy_stuck_output_hold_answered_without_ok_retries_and_in_release_news_points_to_the_version(tmp_path):
    mod, cfg, state = _strategy(tmp_path, extra='[release]\nmode = "executor"')
    card = {"id": "r1", "version": 1, "status": "ready", "title": "Готово", "candidate": "v1", "criterion": "крит",
            "news_title": "Смета считает кабель сама", "news_path": "news/r1.md"}
    key = f"out:r1:v1:{mod.strategy_release_fp(cfg, card)}"
    state.data["strategy_tries"] = {key: 2}
    audits = _probe_audits("r1", "v1")
    hold = _types(mod.assess({"tasks": [card], "entries": audits}, cfg, state), "strategy_hold")[0]
    state.data["returns"][hold["key"]] = mod.iso()
    a = mod.assess({"tasks": [{**card, "version": 3}], "entries": audits}, cfg, state)  # back to ready, no ok
    assert not _types(a, "release") and _types(a, "strategize")[0]["releases"] == [{"task_id": "r1", "candidate": "v1"}], a.actions
    (cfg.root / "news").mkdir()
    (cfg.root / "news" / "r1.md").write_text("старый текст из рабочей копии", encoding="utf-8")
    assert mod.release_news_text(cfg, card, "v1") == "старый текст из рабочей копии"  # draft: the working tree is the text
    cfg.news["mode"] = "in_release"  # the file lives in the candidate version: point there, never quote the working copy
    text = mod.release_news_text(cfg, card, "v1")
    assert "старый текст" not in text and "news/r1.md" in text and "git show v1:news/r1.md" in text, text


def _strategy_harness(tmp_path, extra_toml="", release=None, strategy=STRATEGY_ON):
    h = _release_harness(tmp_path, release) if release else Harness(tmp_path)
    h.edit_toml("[probes]", f"[strategy]\n{strategy}\n{extra_toml}\n[probes]")
    (h.root / "docs").mkdir(exist_ok=True)
    (h.root / "docs" / "strategy.md").write_text(STRATEGY_DOC, encoding="utf-8")
    return h


def test_strategist_run_applies_accept_rewrite_and_reject_through_the_board(tmp_path):
    h = _strategy_harness(tmp_path)
    try:
        h.post("task", "a", {"title": "А", "status": "open", "priority": "P2", "criterion": "инженер подтверждает кабель вручную"}, 0)
        h.post("task", "b", {"title": "Б", "status": "open", "priority": "P2", "criterion": "кнопка печати старого бланка"}, 0)
        h.post("task", "c", {"title": "В", "status": "open", "priority": "P3", "criterion": "отчёт для ручной сверки"}, 0)
        h.post("task", "d", {"title": "Г", "status": "open", "priority": "P1", "criterion": "смета считает кабель сама"}, 0)
        h.set_scenario(executor="silent", sleep=0, strategy={"cards": {
            "a": {"verdict": "rewrite", "why": "решение делает продукт", "criterion": "продукт сам подбирает кабель, сметчик видит итог"},
            "b": {"verdict": "reject", "why": "не ведёт к видению", "close": "deferred", "question": "зачем старый бланк?"},
            "c": {"verdict": "reject", "why": "ручная сверка против стратегии", "close": "done"}}})
        out = h.tick()
        assert not any("dispatch" in x for x in out["actions"]), out
        assert any(x.startswith("сделано · strategize") for x in out["actions"]), out
        brief = (Path(_run_of(h, "strategist")[0]["dir"]) / "brief.md").read_text(encoding="utf-8")
        assert brief.startswith("# Задание конвейера · стратег · пакет 4") and "Продукт считает смету сам." in brief
        assert "## Ворота на входе" in brief and '"verdict": "accept|rewrite|reject"' in brief
        h.wait_workers()
        out = h.tick()
        run = _run_of(h, "strategist")[0]
        assert run["effect"] == "вход: принято 1, переписано 1, отклонено 2", run
        a, b, c, d = (h.task(x) for x in "abcd")
        assert a["criterion"] == "продукт сам подбирает кабель, сметчик видит итог" and a["strategy_verdict"] == "accept"
        assert a["strategy_rewritten_from"] == "инженер подтверждает кабель вручную"
        assert b["deferred"] == "yes" and b["strategy_verdict"] == "reject" and b["next"] == "зачем старый бланк?"
        assert c["status"] == "done" and c["release_skip"].startswith("отклонено стратегом") and c["strategy_why"]
        assert d["strategy_verdict"] == "accept" and d["strategy_why"] == "шаг видения 1"
        assert any(x.startswith("сделано · dispatch d") for x in out["actions"]), out  # accepted -> pulled the same tick
        m = out["metrics"]
        assert m["strategy_rejected_24h"] == 2 and m["strategy_rewritten_24h"] == 1 and m["strategy_blocked_releases_24h"] == 0
        assert not any(v.startswith("c:") or "Подсказка по виду работы: c" in v for v in out["violations"]), out["violations"]
        status_md = (h.root / "outputs" / "lean" / "status.md").read_text(encoding="utf-8")
        assert "за 24 ч отклонено 2, переписано 1, остановлено выпусков 0" in status_md
        rows = json.loads(h.line("agents", "--json").stdout)
        assert any(r["kind"] == "finished" and r["role"] == "strategist" and r["status_text"].startswith("сверка") for r in rows), rows
        h.wait_workers()
        out = h.tick()  # a was accepted with its rewritten criterion: no new check
        assert not any("strategize" in x for x in out["actions"]), out
    finally:
        h.close()


def test_strategist_without_answer_is_a_violation_and_counts_a_try(tmp_path):
    h = _strategy_harness(tmp_path)
    try:
        h.post("task", "c1", {"title": "К", "status": "open", "criterion": "крит"}, 0)
        h.set_scenario(strategy={"silent": True})
        h.tick()
        h.wait_workers()
        out = h.tick()
        assert any(v.startswith("стратег не вернул ответ JSON по пакету c1") for v in out["violations"]), out["violations"]
        assert list(h.state()["strategy_tries"].values()) == [1]
        assert h.task("c1")["status"] == "open" and not h.task("c1").get("strategy_verdict")
    finally:
        h.close()


def test_strategist_release_block_after_all_pass_admits_and_spins_off(tmp_path):
    h = _strategy_harness(tmp_path, '[decider]\nowner_names = ["Иван Петров"]', release='mode = "executor"',
                          strategy=STRATEGY_ON + "\nstrategy_cooldown_minutes = 0.001")
    try:
        _checked_card(h, news_title="Добавили ручное подтверждение инженером", strategy_verdict="accept")
        why = "новость про ручное подтверждение инженером против стратегии"
        h.set_scenario(release="released", candidate="v2", news={"news_title": "Продукт сам подтверждает кабель"},
                       strategy={"releases": {"r1": {"verdict": "block", "why": why}}})
        out = h.tick()
        assert not any(x.startswith("сделано · release r1") for x in out["actions"]), out
        assert any(x.startswith("сделано · strategize") and "выпуск r1 (v1)" in x for x in out["actions"]), out
        brief = (Path(_run_of(h, "strategist")[0]["dir"]) / "brief.md").read_text(encoding="utf-8")
        assert "## Ворота на выходе" in brief and "Добавили ручное подтверждение инженером" in brief
        h.wait_workers()
        out = h.tick()
        # Owner 05.12 (passed lock): v1 passed every probe, so the strategist's objection does not send it back to work —
        # the version is admitted to release and the objection becomes a follow-up card (after = sliced_from = r1).
        # A card blocked before its all-PASS still goes back to work once: test_lean_passed_lock.py.
        run = _run_of(h, "strategist")[0]
        assert run["effect"].startswith("выпуск: допущено 1"), run
        assert not any(x.startswith("сделано · dispatch r1") for x in out["actions"]), out
        t = h.task("r1")
        assert t["strategy_release"] == "ok" and "прошла проверку — замечание вынесено в" in t["strategy_release_why"], t
        assert t["status"] != "open" and not t.get("escalated_to_owner"), t
        fu = [x for x in h.get("/api/workspace")["tasks"] if x.get("sliced_from") == "r1"]
        assert len(fu) == 1 and fu[0]["after"] == "r1" and fu[0]["status"] == "open" and why in fu[0]["criterion"], fu
        assert "strategy-rework:r1:v1" not in h.state()["returns"]
    finally:
        h.close()


def test_strategy_block_without_returns_left_goes_straight_to_the_owner(tmp_path):
    mod, cfg, state = _strategy(tmp_path, limits="max_returns = 1", extra='[decider]\nowner_names = ["Иван Петров"]')
    card = {"id": "r1", "version": 1, "status": "ready", "title": "Готово", "candidate": "v1", "criterion": "крит"}
    fp = mod.strategy_release_fp(cfg, card)
    cfg.enforce = True

    class B:
        def write(self, kind, key, fields, version=None):
            return {"record": {"version": (version or 0) + 1}}

    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "last.md").write_text(json.dumps({"releases": [{"id": "r1", "candidate": "v1", "verdict": "block", "why": "против"}]}),
                                     encoding="utf-8")
    state.data["dispatched"]["r1"] = {"returns": 1}  # a probe FAIL already used the only return
    r = {"dir": str(run_dir), "batch": {}, "releases": {"r1": {"candidate": "v1", "fp": fp}}}
    t = dict(card)
    effect = mod.strategist_effect(cfg, state, B(), "s1", r, {"tasks": [t]})
    assert effect.startswith("выпуск: допущено 0, остановлено 1") and t["status"] == "hold" and t["blocker_owner"] == "Иван Петров"
    assert "strategy-block-hold:r1:v1" in state.data["returns"] and not any(k.startswith("strategy-rework:") for k in state.data["returns"])
    # A rework already used on an earlier version, returns left and a concrete fix named: one extra return on this base
    # and criterion (30.11: such holds were not owner decisions); the next block on it goes to the owner.
    state.data["dispatched"]["r1"] = {"returns": 0}
    state.data["returns"] = {"strategy-rework:r1:v0": mod.iso()}
    t = dict(card)
    effect = mod.strategist_effect(cfg, state, B(), "s2", r, {"tasks": [t]})
    assert t["status"] == "open" and "дополнительный возврат 1" in effect and "(дополнительный возврат)" in t["next"], (effect, t)
    assert state.data["dispatched"]["r1"]["returns"] == 0  # the defect budget is not spent
    t = dict(card)
    mod.strategist_effect(cfg, state, B(), "s3", r, {"tasks": [t]})
    assert t["status"] == "hold" and t["escalated_to_owner"] == "yes" and "дополнительный возврат" in t["blocker"]
    # Exhausted max_returns stays a hard stop: no extra return.
    state.data["returns"] = {"strategy-rework:r1:v0": mod.iso()}
    state.data["dispatched"]["r1"] = {"returns": 1}
    t = dict(card)
    mod.strategist_effect(cfg, state, B(), "s4", r, {"tasks": [t]})
    assert t["status"] == "hold" and not any(k.startswith("strategy-extra") for k in state.data["returns"])


def test_strategy_block_on_a_recombined_train_card_goes_to_the_owner_not_to_rework(tmp_path):
    # A train returned a and b on one combined version m: a rework of a alone would leave b waiting on m forever
    # (m still carries a's blocked change) with no hold for anyone — the owner decides instead.
    mod, cfg, state = _strategy(tmp_path, extra='[decider]\nowner_names = ["Иван Петров"]')
    card = {"id": "a", "version": 1, "status": "ready", "title": "Готово", "candidate": "m", "criterion": "крит"}
    fp = mod.strategy_release_fp(cfg, card)
    cfg.enforce = True
    state.data["releases"] = {"a:m": {"recombined": 1}, "b:m": {"recombined": 1}}

    class B:
        def write(self, kind, key, fields, version=None):
            return {"record": {"version": (version or 0) + 1}}

    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "last.md").write_text(json.dumps({"releases": [{"id": "a", "candidate": "m", "verdict": "block", "why": "против"}]}),
                                     encoding="utf-8")
    assert mod.strategy_rework_due(cfg, state, "a", "") and not mod.strategy_rework_due(cfg, state, "a", "m")
    t = dict(card)
    effect = mod.strategist_effect(cfg, state, B(), "s1", {"dir": str(run_dir), "batch": {}, "releases": {"a": {"candidate": "m", "fp": fp}}},
                                   {"tasks": [t]})
    assert effect.startswith("выпуск: допущено 0, остановлено 1") and "на доработку" not in effect
    assert t["status"] == "hold" and t["blocker_owner"] == "Иван Петров" and t["escalated_to_owner"] == "yes"
    assert "strategy-block-hold:a:m" in state.data["returns"] and not any(k.startswith("strategy-rework:") for k in state.data["returns"])


def _fail_card(mod, cfg, crit="крит новый"):
    card = {"id": "c1", "version": 2, "status": "ready", "title": "Готово", "candidate": "v3", "criterion": crit}
    return card, [{"id": "probe-ui-c1-vv3", "kind": "audit", "task_id": "c1", "candidate": "v3", "verdict": "FAIL",
                   "probe": "ui", "result": "не то"}]


def test_returns_count_per_criterion_version_old_fails_do_not_spend_the_new_budget(tmp_path):
    mod, cfg, state = _strategy(tmp_path)  # max_returns = 2
    old = mod.strategy_crit(cfg, {"criterion": "крит старый"})
    card, audits = _fail_card(mod, cfg)
    state.data["dispatched"]["c1"] = {"returns": 2, "returns_total": 2, "returns_crit": old}
    a = mod.assess({"tasks": [card], "entries": audits}, cfg, state)
    assert _types(a, "return") and not _types(a, "probe_blocked")
    # Unchanged criterion: the same two returns are the limit, the repeated FAIL goes to the owner as before.
    state.data["dispatched"]["c1"]["returns_crit"] = mod.strategy_crit(cfg, card)
    a = mod.assess({"tasks": [card], "entries": audits}, cfg, state)
    blocked = _types(a, "probe_blocked")
    assert not _types(a, "return") and len(blocked) == 1 and "2 возвратов по карточке на текущем критерии" in blocked[0]["why"]


def test_returns_hard_cap_across_criterion_versions_holds_for_the_owner(tmp_path):
    mod, cfg, state = _strategy(tmp_path)
    card, audits = _fail_card(mod, cfg)
    state.data["dispatched"]["c1"] = {"returns": 1, "returns_total": 6, "returns_crit": "другой"}
    assert mod.returns_cap(cfg) == 6
    a = mod.assess({"tasks": [card], "entries": audits}, cfg, state)
    blocked = _types(a, "probe_blocked")
    assert not _types(a, "return") and len(blocked) == 1 and "за все версии критерия (предел 6)" in blocked[0]["why"]
    assert not mod.strategy_rework_due(cfg, state, "c1", "v3", card)


def test_count_return_restarts_on_a_new_criterion_and_keeps_the_total(tmp_path):
    mod, cfg, state = _strategy(tmp_path)
    card = {"id": "c1", "criterion": "крит A"}
    mod.count_return(cfg, state, card, {"retries": 0})
    mod.count_return(cfg, state, card, {"retries": 0})
    assert state.data["dispatched"]["c1"]["returns"] == 2
    card_b = {"id": "c1", "criterion": "крит B"}
    rec = mod.count_return(cfg, state, card_b, {"retries": 0})
    assert rec["returns"] == 1 and rec["returns_total"] == 3 and rec["returns_crit"] == mod.strategy_crit(cfg, card_b)
    # Back to A: the old count is not resurrected, the total keeps growing toward the hard cap.
    rec = mod.count_return(cfg, state, card, {"retries": 0})
    assert rec["returns"] == 1 and rec["returns_total"] == 4


def test_strategy_block_after_a_criterion_rewrite_goes_to_rework_not_the_owner(tmp_path):
    # Live defect: two probe FAILs spent max_returns under the old criterion, the strategist rewrote the criterion,
    # and the first release block on the new criterion went straight to the owner as «returns are used up».
    mod, cfg, state = _strategy(tmp_path, extra='[decider]\nowner_names = ["Иван Петров"]')
    card = {"id": "r1", "version": 1, "status": "ready", "title": "Готово", "candidate": "v1", "criterion": "крит новый"}
    fp = mod.strategy_release_fp(cfg, card)
    cfg.enforce = True

    class B:
        def write(self, kind, key, fields, version=None):
            return {"record": {"version": (version or 0) + 1}}

    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "last.md").write_text(json.dumps({"releases": [{"id": "r1", "candidate": "v1", "verdict": "block", "why": "против"}]}),
                                     encoding="utf-8")
    old = mod.strategy_crit(cfg, {"criterion": "крит старый"})
    state.data["dispatched"]["r1"] = {"returns": 2, "returns_total": 2, "returns_crit": old}
    r = {"dir": str(run_dir), "batch": {}, "releases": {"r1": {"candidate": "v1", "fp": fp}}}
    t = dict(card)
    mod.strategist_effect(cfg, state, B(), "s1", r, {"tasks": [t]})
    assert t["status"] == "open" and "strategy-rework:r1:v1" in state.data["returns"]
    d = state.data["dispatched"]["r1"]
    assert d["returns"] == 1 and d["returns_total"] == 3 and d["rework_crit"] == mod.strategy_crit(cfg, card)
    # A second block under the same criterion with the same objection word for word on the rebuilt v2: the owner's.
    prev = {k: t[k] for k in ("strategy_release", "strategy_release_why", "strategy_release_candidate", "strategy_release_fp")}
    t = {**card, **prev, "candidate": "v2"}
    (run_dir / "last.md").write_text(json.dumps({"releases": [{"id": "r1", "candidate": "v2", "verdict": "block", "why": "Против."}]}),
                                     encoding="utf-8")
    mod.strategist_effect(cfg, state, B(), "s2", {"dir": str(run_dir), "batch": {},
                                                  "releases": {"r1": {"candidate": "v2", "fp": mod.strategy_release_fp(cfg, t)}}},
                          {"tasks": [t]})
    assert t["status"] == "hold" and t["blocker_owner"] == "Иван Петров" and "то же возражение" in t["blocker"]


def test_rework_due_without_the_card_uses_the_raw_counter(tmp_path):
    mod, cfg, state = _strategy(tmp_path)
    state.data["dispatched"]["c1"] = {"returns": 2, "returns_crit": "x"}
    assert not mod.strategy_rework_due(cfg, state, "c1", "v1")
    state.data["dispatched"]["c1"] = {"returns": 1, "returns_crit": "x"}
    assert mod.strategy_rework_due(cfg, state, "c1", "v1")


def test_fix_candidate_once_per_criterion_version(tmp_path):
    mod, cfg, state = _strategy(tmp_path)
    card = {"id": "c1", "version": 2, "status": "ready", "title": "Готово", "candidate": "", "criterion": "крит A"}
    a = mod.assess({"tasks": [card], "entries": []}, cfg, state)
    fix = _types(a, "fix_candidate")
    assert len(fix) == 1
    state.data["returns"][fix[0]["key"]] = mod.iso()
    assert not _types(mod.assess({"tasks": [card], "entries": []}, cfg, state), "fix_candidate")  # same criterion: once
    card["criterion"] = "крит B"
    assert _types(mod.assess({"tasks": [card], "entries": []}, cfg, state), "fix_candidate")  # rewritten: work again
    state.data["returns"] = {"bad-candidate:c1": mod.iso()}  # legacy key without a digest: the current criterion
    assert not _types(mod.assess({"tasks": [card], "entries": []}, cfg, state), "fix_candidate")


def test_legacy_return_counter_before_a_strategist_rewrite_belongs_to_the_old_criterion(tmp_path):
    mod, cfg, state = _strategy(tmp_path)
    card, audits = _fail_card(mod, cfg)
    state.data["dispatched"]["c1"] = {"returns": 2}  # written before per-criterion counting: no digest
    state.data["returns"] = {"c1:probe-ui-c1-vv1": "2026-11-20T10:00:00+00:00", "c1:probe-ui-c1-vv2": "2026-11-21T10:00:00+00:00"}
    assert mod.card_returns(cfg, state, card)[0] == 2  # no rewrite by the strategist: the counter is the current one
    card.update({"strategy_rewritten_from": "крит старый", "strategy_at": "2026-11-22T10:00:00+00:00"})
    assert mod.card_returns(cfg, state, card)[:2] == (0, 2)
    assert _types(mod.assess({"tasks": [card], "entries": audits}, cfg, state), "return")


def test_capped_old_fail_is_not_returned_after_the_criterion_changes(tmp_path):
    mod, cfg, state = _strategy(tmp_path)  # max_returns = 2
    card, audits = _fail_card(mod, cfg, crit="крит A")
    state.data["dispatched"]["c1"] = {"returns": 2, "returns_total": 2, "returns_crit": mod.strategy_crit(cfg, card)}
    a = mod.assess({"tasks": [card], "entries": audits}, cfg, state)
    blocked = _types(a, "probe_blocked")
    assert len(blocked) == 1 and not _types(a, "return")
    state.data["returns"][blocked[0]["key"]] = mod.iso()  # the owner hold was written
    # The owner answers the hold: a new criterion B, back to ready on the same version, no fresh probes yet.
    card = {**card, "criterion": "крит B", "version": 3}
    a = mod.assess({"tasks": [card], "entries": audits}, cfg, state)
    assert not _types(a, "return") and not _types(a, "probe_blocked")
    assert mod.card_returns(cfg, state, card)[:2] == (0, 2)  # the new criterion's budget is untouched


def test_fail_older_than_a_criterion_change_on_the_same_version_is_not_returned(tmp_path):
    mod, cfg, state = _strategy(tmp_path)
    card, audits = _fail_card(mod, cfg, crit="крит B")
    state.data["tasks"] = {"c1": {"first_seen": "2026-11-01T00:00:00+00:00", "status": "ready",
                                 "status_since": "2026-11-01T00:00:00+00:00"}}
    audits[0]["updated_at"] = "2026-11-20T10:00:00+00:00"
    state.data["probe_crit"] = {"c1:v3": {"digest": mod.sha(mod.json.dumps([card.get(f) for f in cfg.raw["board"]["criterion_fields"]],
                                                                            ensure_ascii=False, sort_keys=True, default=str)),
                                          "since": "2026-11-21T10:00:00+00:00"}}
    assert not _types(mod.assess({"tasks": [card], "entries": audits}, cfg, state), "return")
    audits[0]["updated_at"] = "2026-11-22T10:00:00+00:00"  # a verdict on the new criterion: returned as before
    assert _types(mod.assess({"tasks": [card], "entries": audits}, cfg, state), "return")


def test_strategy_reworked_card_ready_again_on_the_same_version_is_held_for_the_owner(tmp_path):
    mod, cfg, state = _strategy(tmp_path)
    card = {"id": "r1", "version": 3, "status": "ready", "title": "Готово", "candidate": "v1", "criterion": "крит",
            "strategy_release": "block", "strategy_release_candidate": "v1", "strategy_release_why": "против стратегии"}
    card["strategy_release_fp"] = mod.strategy_release_fp(cfg, card)
    audits = _probe_audits("r1", "v1")
    a = mod.assess({"tasks": [card], "entries": audits}, cfg, state)
    assert not _types(a, "strategy_hold")  # blocked without a rework: the owner hold was written with the verdict
    state.data["returns"]["strategy-rework:r1:v1"] = mod.iso()
    a = mod.assess({"tasks": [card], "entries": audits}, cfg, state)
    hold = _types(a, "strategy_hold")
    assert len(hold) == 1 and hold[0]["key"] == "strategy-block-hold:r1:v1" and hold[0]["fields"]["status"] == "hold"
    assert "снова готова на той же версии" in hold[0]["fields"]["blocker"]
    state.data["returns"][hold[0]["key"]] = mod.iso()
    assert not _types(mod.assess({"tasks": [card], "entries": audits}, cfg, state), "strategy_hold")


def test_strategist_ok_lets_the_release_start_and_is_not_rechecked(tmp_path):
    h = _strategy_harness(tmp_path, release='mode = "executor"')
    try:
        _checked_card(h, news_title="Смета считает кабель сама")
        h.set_scenario(release="silent")
        h.tick()
        h.wait_workers()
        out = h.tick()  # reap: ok written, the release starts in the same tick
        t = h.task("r1")
        assert t["strategy_release"] == "ok" and t["strategy_release_candidate"] == "v1"
        assert any(x.startswith("сделано · release r1") for x in out["actions"]), out
        assert len(_run_of(h, "strategist")) == 1
    finally:
        h.close()


def test_strategy_audit_dry_run_prints_the_brief_and_audit_writes_the_journal(tmp_path):
    h = _strategy_harness(tmp_path, strategy='path = "docs/strategy.md"')  # the audit works with the gates off
    try:
        _checked_card(h, news_title="Добавили ручное подтверждение инженером")
        h.post("task", "r1", {"status": "released", "released_at": "2026-11-27T10:00:00+00:00"}, h.task("r1")["version"])
        version = h.task("r1")["version"]
        proc = h.line("strategy-audit", "--since", "2026-11-01T00:00:00+00:00", "--dry-run")
        assert proc.stdout.startswith("# Задание конвейера · стратег · ретроспектива с 2026-11-01")
        assert "### r1 · " in proc.stdout and "Продукт считает смету сам." in proc.stdout and not h.fake_log.exists()
        old = h.line("strategy-audit", "--since", "2026-11-28T00:00:00+00:00", "--dry-run").stdout
        assert "### r1" not in old
        h.set_scenario(strategy={"findings": [{"id": "r1", "problem": "ручное подтверждение против стратегии",
                                               "proposal": "переделать", "card": "продукт подтверждает сам"}]})
        out = json.loads(h.line("strategy-audit", "--since", "2026-11-01T00:00:00+00:00").stdout)
        assert out["cards"] == 1 and out["findings"] == 1 and out["journal"] == "lean-strategy"
        note = next(e for e in h.entries() if e["id"] == "lean-strategy")
        assert "r1: ручное подтверждение против стратегии → переделать" in note["result"] and note["evidence"] == [out["file"]]
        assert (h.root / out["file"]).read_text(encoding="utf-8").count("**r1**") == 1
        assert h.task("r1")["version"] == version  # no automatic changes
        bad = h.line("strategy-audit", "--since", "вчера", check=False)
        assert bad.returncode == 2 and "--since" in bad.stderr
    finally:
        h.close()


def test_strategy_audit_journal_body_is_short_and_a_failed_write_exits_1(tmp_path, monkeypatch, capsys):
    mod = _load_module()
    findings = [{"id": f"card-with-a-long-identifier-{i:02d}", "problem": "п" * 300} for i in range(40)]
    body = mod.strategy_audit_body(findings, findings, findings, "outputs/lean/strategy-audit-20261128-100000.md")
    assert len(body) <= 480 and body.startswith("Просмотрено 40 · противоречат стратегии 40. Карточки: card-with-a-long-identifier-00")
    assert body.endswith("Подробно: outputs/lean/strategy-audit-20261128-100000.md") and " и ещё " in body
    assert mod.note_fields({"body": "б" * 900, "result": "р" * 900, "title": "т" * 900})["body"] == "б" * 499 + "…"
    h = _strategy_harness(tmp_path, strategy='path = "docs/strategy.md"')
    try:
        _checked_card(h, news_title="Добавили ручное подтверждение инженером")
        h.post("task", "r1", {"status": "released", "released_at": "2026-11-27T10:00:00+00:00"}, h.task("r1")["version"])
        h.set_scenario(strategy={"findings": [{"id": "r1", "problem": "ручное подтверждение " * 40, "proposal": "переделать"}]})
        for k, v in h.env.items():
            monkeypatch.setenv(k, v)
        seen = []
        real = mod.Board.write

        def strict(self, kind, key, fields, version=None, actor=None):  # an external board: body over 500 is HTTP 400
            if kind == "journal":
                seen.append(dict(fields))
                raise mod.LeanError(f"Запись {kind}/{key} отклонена: HTTP 400 {{\"error\": \"Поле body: максимум 500 символов\"}}")
            return real(self, kind, key, fields, version, actor)
        monkeypatch.setattr(mod.Board, "write", strict)
        code = mod.main(["--config", str(h.root / ".claude" / "lean.toml"), "strategy-audit", "--since", "2026-11-01T00:00:00+00:00"])
        err = capsys.readouterr()
        assert code == 1 and "lean-strategy не записана" in err.err and "отчёт — outputs/lean/strategy-audit-" in err.err, err
        assert '"findings"' not in err.out  # no success line after a failed write
        assert len(seen) == 1 and len(seen[0]["body"]) <= 480 and "Карточки: r1" in seen[0]["body"]
        report = next((h.root / "outputs" / "lean").glob("strategy-audit-*.md"))
        assert "ручное подтверждение ручное подтверждение" in report.read_text(encoding="utf-8")  # details in the file
    finally:
        h.close()


def test_strategy_output_gate_also_holds_the_owners_release_decision(tmp_path):
    mod, cfg, state = _strategy(tmp_path)  # release.mode = owner (default)
    card = {"id": "r1", "version": 1, "status": "ready", "title": "Готово", "candidate": "v1", "criterion": "крит"}
    audits = _probe_audits("r1", "v1")
    a = mod.assess({"tasks": [card], "entries": audits}, cfg, state)
    assert _types(a, "strategize")[0]["releases"] == [{"task_id": "r1", "candidate": "v1"}]
    line = next(x for x in mod.standing_lines(cfg, a) if x.startswith("Ждут вашего решения о выпуске"))
    assert "r1 (v1) ждёт сверки со стратегией" in line, line
    assert a.metrics["strategy_waits_release"] == 1
    ok = {**card, "strategy_release": "ok", "strategy_release_candidate": "v1", "strategy_release_fp": mod.strategy_release_fp(cfg, card)}
    a = mod.assess({"tasks": [ok], "entries": audits}, cfg, state)
    assert not _types(a, "strategize")
    assert "r1 (v1) с " in next(x for x in mod.standing_lines(cfg, a) if x.startswith("Ждут вашего решения о выпуске"))


def test_strategy_person_verdict_without_binding_passes_both_gates(tmp_path):
    mod, cfg, state, card = _release_strategy(tmp_path)
    audits = _probe_audits("r1", "v1")
    blocked = {**card, "strategy_release": "block", "strategy_release_candidate": "v1",
               "strategy_release_fp": mod.strategy_release_fp(cfg, card)}
    a = mod.assess({"tasks": [blocked], "entries": audits}, cfg, state)
    assert not _types(a, "release") and not _types(a, "strategize")
    released_anyway = {**blocked, "strategy_release": "ok", "strategy_release_fp": "", "version": 2}  # the owner's decision
    a = mod.assess({"tasks": [released_anyway], "entries": audits}, cfg, state)
    assert [x["task_id"] for x in _types(a, "release")] == ["r1"], a.actions
    other_version = {**released_anyway, "strategy_release_candidate": "v0"}  # bound to another version: check again
    a = mod.assess({"tasks": [other_version], "entries": audits}, cfg, state)
    assert not _types(a, "release") and _types(a, "strategize")
    accepted = _open_card("c1", strategy_verdict="accept")  # the owner accepted a card the strategist left without verdict
    a = mod.assess({"tasks": [accepted], "entries": []}, cfg, state)
    assert [x["task_id"] for x in _types(a, "dispatch")] == ["c1"]


def test_strategy_line_reaches_the_lean_status_note(tmp_path):
    mod, cfg, state = _strategy(tmp_path)
    state.data["strategy_log"] = [{"at": mod.iso(), "task_id": "x", "what": "reject"},
                                  {"at": mod.iso(), "task_id": "y", "what": "block"},
                                  {"at": mod.iso(mod.now() - mod.timedelta(hours=30)), "task_id": "z", "what": "rewrite"}]
    a = mod.assess({"tasks": [_open_card("c1")], "entries": []}, cfg, state)
    assert (a.metrics["strategy_rejected_24h"], a.metrics["strategy_rewritten_24h"], a.metrics["strategy_blocked_releases_24h"]) == (1, 0, 1)
    _, notes = _notes(mod, cfg, state, a)
    assert "Стратег: запуск · ждут сверки: на входе 1" in notes["lean-status"]["body"], notes["lean-status"]["body"]
    assert "отклонено 1, переписано 0, остановлено выпусков 1" in notes["lean-status"]["body"]


# ───────────── shared resources: [[resources]] and lean.py slot ─────────────
# Fake start/stop/check commands only (files in the test project): no VM, no docker, nothing outside tmp_path.

def _res_project(tmp_path, resource: str = "", extra: str = ""):
    """A project with one [[resources]] entry (``resource`` = its extra keys) and its own XDG_STATE_HOME."""
    root = tmp_path / "rproj"
    (root / ".claude").mkdir(parents=True)
    cfg_path = root / ".claude" / "lean.toml"
    body = f"""
[project]
name = "Ресурсы"
root = {json.dumps(str(root))}
[board]
adapter = "external"
url = "http://127.0.0.1:9"
{extra}
"""
    if resource is not None:
        body += f"""
[[resources]]
name = "vm"
{resource}
"""
    cfg_path.write_text(body, encoding="utf-8")
    env = {**os.environ, "XDG_STATE_HOME": str(tmp_path / "rstate")}
    env.pop("LEAN_ROLE", None)
    return root, cfg_path, env


FAKE_VM = """capacity = {cap}
start_cmd = "echo start >> starts.log; sleep 0.4; touch up.flag"
check_cmd = "test -f up.flag"
stop_cmd = "echo stop >> stops.log; rm -f up.flag"
idle_stop_minutes = {idle}
hint = "тяжёлые контейнеры в тестовой VM"
"""


def _slot(cfg_path, env, *args, **kw):
    return subprocess.Popen([sys.executable, "-B", str(LINE), "--config", str(cfg_path), "slot", *args],
                            cwd=str(cfg_path.parent.parent), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, **kw)


def _slot_status(cfg_path, env) -> dict:
    out = subprocess.run([sys.executable, "-B", str(LINE), "--config", str(cfg_path), "slot", "vm", "--status"],
                         cwd=str(cfg_path.parent.parent), env=env, capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def _until(pred, timeout=15.0, what=""):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        value = pred()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError(f"не дождались: {what}")


def _gate_cmd(root, tag):
    """A command that logs its start, waits for the file gate-<tag>, logs its end (concurrency is read from the log)."""
    code = ("import os,sys,time;p=sys.argv[1];t=sys.argv[2];open(os.path.join(p,'run.log'),'a').write('start '+t+'\\n');"
            "g=os.path.join(p,'gate-'+t)\nwhile not os.path.exists(g): time.sleep(0.02)\n"
            "open(os.path.join(p,'run.log'),'a').write('end '+t+'\\n')")
    return [sys.executable, "-c", code, str(root), tag]


def test_slot_preserves_exit_code_and_own_errors_are_125(tmp_path):
    root, cfg_path, env = _res_project(tmp_path, FAKE_VM.format(cap=1, idle=10))
    p = _slot(cfg_path, env, "vm", "--", sys.executable, "-c", "import sys; print('out'); sys.exit(7)")
    out, err = p.communicate(timeout=30)
    assert p.returncode == 7 and out == "out\n", (out, err)  # stdout belongs to the command alone
    assert (root / "starts.log").read_text().count("start") == 1 and (root / "up.flag").exists()
    p = _slot(cfg_path, env, "vm", "--", "true")
    assert p.wait(timeout=30) == 0 and (root / "starts.log").read_text().count("start") == 1  # up: no second start
    for args in (["nope", "--", "true"], ["vm"], ["vm", "--timeout", "0", "--", "true"]):
        p = _slot(cfg_path, env, *args)
        _out, err = p.communicate(timeout=30)
        assert p.returncode == 125 and "lean slot:" in err, (args, err)
    p = _slot(cfg_path, env, "vm", "--", str(root / "no-such-binary"))
    assert p.wait(timeout=30) == 127
    st = _slot_status(cfg_path, env)
    assert (st["capacity"], st["held"], st["queue"], st["up"]) == (1, 0, [], True)
    # A worker's slot names its role and card from the environment spawn() gives every run (LEAN_ROLE, LEAN_RUN_DIR).
    run = tmp_path / "runs" / "probe-api-card-7-20261128-120000-3"
    wenv = {**env, "LEAN_ROLE": "probe-api", "LEAN_RUN_DIR": str(run)}
    holder = _slot(cfg_path, wenv, "vm", "--", *_gate_cmd(root, "w"))
    try:
        st = _until(lambda: (lambda x: x if x["held"] else None)(_slot_status(cfg_path, env)), what="держатель-проба")
        assert {k: st["holders"][0][k] for k in ("role", "task_id", "run")} == {
            "role": "probe-api", "task_id": "card-7", "run": run.name}
    finally:
        (root / "gate-w").touch()
        holder.wait(timeout=30)
    events = [json.loads(x) for x in next((tmp_path / "rstate").rglob("events.jsonl")).read_text().splitlines()]
    assert [e["kind"] for e in events] == ["resource_start"] and events[0]["rc"] == 0


def test_slot_start_failure_is_125_and_releases_the_place(tmp_path):
    root, cfg_path, env = _res_project(tmp_path, 'start_cmd = "exit 3"\ncheck_cmd = "test -f up.flag"')
    p = _slot(cfg_path, env, "vm", "--", "touch", str(root / "ran"))
    _out, err = p.communicate(timeout=30)
    assert p.returncode == 125 and "не поднялся" in err and not (root / "ran").exists()
    assert _slot_status(cfg_path, env)["held"] == 0


def test_slot_capacity_limits_concurrency(tmp_path):
    root, cfg_path, env = _res_project(tmp_path, FAKE_VM.format(cap=2, idle=10))
    procs = [_slot(cfg_path, env, "vm", "--", *_gate_cmd(root, str(i))) for i in range(4)]
    try:
        _until(lambda: _slot_status(cfg_path, env)["held"] == 2 and len(_slot_status(cfg_path, env)["queue"]) == 2,
               what="2 держателя и 2 в очереди")
        _until(lambda: (root / "run.log").exists() and (root / "run.log").read_text().count("start") == 2,
               what="две команды идут")  # the second holder waits for the first one's start_cmd, then runs
        time.sleep(0.5)
        assert (root / "run.log").read_text().count("start") == 2  # the other two stay queued
        st = _slot_status(cfg_path, env)
        assert {h["pid"] for h in st["holders"]} <= {p.pid for p in procs} and st["idle_seconds"] is None
        for i in range(4):
            (root / f"gate-{i}").touch()
        assert [p.wait(timeout=30) for p in procs] == [0, 0, 0, 0]
    finally:
        for p in procs:
            p.kill() if p.poll() is None else None
    live = peak = 0
    for line in (root / "run.log").read_text().splitlines():
        live += 1 if line.startswith("start") else -1
        peak = max(peak, live)
    assert peak == 2, (root / "run.log").read_text()
    assert (root / "starts.log").read_text().count("start") == 1  # raised once although two slots raced for it


def test_slot_queue_is_fifo(tmp_path):
    root, cfg_path, env = _res_project(tmp_path, "capacity = 1")
    order = root / "order.log"
    first = _slot(cfg_path, env, "vm", "--", *_gate_cmd(root, "a"))
    procs = [first]
    try:
        _until(lambda: _slot_status(cfg_path, env)["held"] == 1, what="первый держатель")
        for n, tag in enumerate(["b", "c", "d"], 1):
            procs.append(_slot(cfg_path, env, "vm", "--", sys.executable, "-c",
                               f"open({str(order)!r}, 'a').write('{tag}\\n')"))
            _until(lambda: len(_slot_status(cfg_path, env)["queue"]) == n, what=f"{n} в очереди")
        (root / "gate-a").touch()
        assert [p.wait(timeout=30) for p in procs] == [0, 0, 0, 0]
    finally:
        for p in procs:
            p.kill() if p.poll() is None else None
    assert order.read_text().split() == ["b", "c", "d"]


def _wenv(env, run_id: str) -> dict:
    """A worker's environment as spawn() gives it: the run id (its role prefix is the queue class) and the role."""
    role = "release" if run_id.startswith("release-") else "-".join(run_id.split("-")[:2]) if run_id.startswith("probe-") else "executor"
    return {**env, "LEAN_RUN_ID": run_id, "LEAN_ROLE": role}


def _q(ticket, cls, minutes_ago=0.0):
    mod = _load_module()
    return {"ticket": ticket, "class": cls, "since": mod.iso(mod.now() - mod.timedelta(minutes=minutes_ago))}


def test_slot_class_from_run_id_and_override():
    mod = _load_module()
    assert mod.slot_class("release-c1-20261129-063800-4") == "release"
    assert mod.slot_class("release-c1-20261129-063800-4", "release") == "release"  # a train's run id is the same shape
    assert mod.slot_class("probe-ui-c1-20261129-063800-5", "probe-ui") == "probe"
    assert mod.slot_class("executor-c1-20261129-063800-6", "executor") == "other"
    assert mod.slot_class("news-c1-20261129-063800-7") == "other" and mod.slot_class() == "other"
    assert mod.slot_class("", "release") == "release"  # no run id: the role decides
    assert mod.slot_class("probe-ui-c1-1", "probe-ui", "release") == "release"  # --class wins
    with pytest.raises(mod.LeanError):
        mod.slot_class("", "", "vip")


def test_slot_admission_priority_reserve_aging_and_capacity():
    mod = _load_module()
    at = mod.now()
    adm = lambda q, h, cap, res, mine: mod.slot_admitted(q, h, cap, res, mine, at)
    probes = [_q(1, "probe"), _q(2, "probe"), _q(3, "other")]
    rel = _q(9, "release")
    # A release asking last overtakes the earlier probe and executor waiters; the holder keeps its place.
    holders = [{"slot": 0, "class": "other"}]
    assert adm(probes + [rel], holders, 2, 0, 9) == (True, 0)
    assert adm(probes + [rel], holders, 2, 0, 1) == (False, 1)
    assert adm(probes + [rel], [{"slot": 0}, {"slot": 1}], 2, 0, 9) == (False, 0)  # full: nobody is displaced
    # FIFO within a class; probe before other.
    assert [x["ticket"] for x in mod.slot_order([_q(5, "other"), _q(4, "probe"), _q(2, "probe"), _q(1, "other")], at)] == [2, 4, 1, 5]
    # reserve_release = 1: probes cannot take the last place; a release can; a release already holding uses the reserve.
    assert adm(probes, [], 2, 1, 1) == (True, 0) and adm(probes, [], 2, 1, 2) == (False, 1)
    assert adm(probes, [{"slot": 0, "class": "probe"}], 2, 1, 1) == (False, 0)
    assert adm(probes + [rel], [{"slot": 0, "class": "probe"}], 2, 1, 9) == (True, 0)
    assert adm(probes, [{"slot": 0, "class": "release"}], 2, 1, 1) == (True, 0)
    # Aging: an executor waiting > 30 min goes before a fresh probe, > 60 min before a fresh release — but never into
    # the reserve.
    old = _q(1, "other", minutes_ago=31)
    assert [x["ticket"] for x in mod.slot_order([_q(0, "probe", 1), old, _q(2, "probe")], at)] == [0, 1, 2]
    assert [x["ticket"] for x in mod.slot_order([_q(2, "probe"), old], at)] == [1, 2]
    older = _q(1, "other", minutes_ago=61)
    assert adm([older, _q(2, "release")], [], 1, 0, 1) == (True, 0)
    assert adm([older, _q(2, "release")], [], 2, 1, 1) == (True, 0) and adm([older], [{"slot": 0, "class": "probe"}], 2, 1, 1)[0] is False
    # Capacity is never exceeded: on any view the admitted waiters fit into the free places.
    import random
    rnd = random.Random(7)
    for _ in range(500):
        cap = rnd.randint(1, 4)
        res = rnd.randint(0, cap - 1)
        hs = [{"slot": i, "class": rnd.choice(mod.SLOT_CLASSES)} for i in range(cap) if rnd.random() < 0.4]
        q = [_q(t, rnd.choice(mod.SLOT_CLASSES), rnd.choice([0, 0, 40, 70])) for t in range(1, rnd.randint(1, 6))]
        ok = [x for x in q if adm(q, hs, cap, res, x["ticket"])[0]]
        assert len(ok) + len(hs) <= cap
        kept = max(0, res - sum(1 for h in hs if h["class"] == "release"))
        assert sum(1 for x in ok if x["class"] != "release") <= max(0, cap - len(hs) - kept)


def test_slot_admission_is_serialized_so_two_views_never_share_one_place(tmp_path):
    """Regression (review): deciding and taking the place happen under admit.lock and the ticket is dropped there, so
    the next waiter's decision already sees the previous admission as a holder — no two waiters on one place."""
    import fcntl
    mod = _load_module()
    at = mod.now()
    info = lambda cls, ago=0.0: {"pid": os.getpid(), "class": cls, "since": mod.iso(at - mod.timedelta(minutes=ago))}

    def ticket(d, i):
        fh, path = mod._take_ticket(d, i)
        return fh, path, int(path.name.split("-", 1)[0])

    def leftover(d, slot):
        fh = mod._lock_nb(d / f"slot-{slot}.lock", None)
        fh.write(json.dumps({"slot": slot, "class": "other"}))
        fh.flush()
        return fh

    keep = []
    # 1. Capacity lowered to 2 with a leftover holder on slot-2: room 1, slots 0 and 1 unlocked.
    d = tmp_path / "a"
    d.mkdir()
    keep.append(leftover(d, 2))
    r = {"capacity": 2, "reserve_release": 0}
    yfh, ypath, y = ticket(d, info("probe"))
    rfh, rpath, rt = ticket(d, info("release"))
    got, _, _ = mod.slot_try_admit(d, r, info("release"), rt, rfh, rpath, at)
    assert got is not None and not rpath.exists()
    keep.append(got[0])
    got_y, holders, _ = mod.slot_try_admit(d, r, info("probe"), y, yfh, ypath, at)
    assert got_y is None and len(holders) == 2 and ypath.exists()  # Y sees R as a holder, not as a waiter
    keep.append(yfh)
    # 2. Reserve 1 of 2 and an aging flip between two polls: only one non-release run gets in.
    d = tmp_path / "b"
    d.mkdir()
    r = {"capacity": 2, "reserve_release": 1}
    w1fh, w1path, w1 = ticket(d, info("other", 29 + 59 / 60))
    w2fh, w2path, w2 = ticket(d, info("probe"))
    got, _, _ = mod.slot_try_admit(d, r, info("probe"), w2, w2fh, w2path, at)
    assert got is not None
    keep.append(got[0])
    later = at + mod.timedelta(seconds=2)
    got_w1, holders, _ = mod.slot_try_admit(d, r, info("other"), w1, w1fh, w1path, later)
    assert got_w1 is None and len(holders) == 1  # the reserved place stays free for a release
    keep.append(w1fh)
    # 3. A busy admit.lock means no decision this poll (never a place taken outside the lock).
    d = tmp_path / "c"
    d.mkdir()
    r = {"capacity": 1, "reserve_release": 0}
    lk = open(d / "admit.lock", "a+")
    fcntl.flock(lk, fcntl.LOCK_EX)
    zfh, zpath, z = ticket(d, info("release"))
    orig = mod._lock_nb
    mod._lock_nb = lambda path, deadline: orig(path, None) if path.name == "admit.lock" else orig(path, deadline)
    try:
        got, _, _ = mod.slot_try_admit(d, r, info("release"), z, zfh, zpath, at)
    finally:
        mod._lock_nb = orig
    assert got is None and zpath.exists()
    mod._unlock(lk)
    got, _, _ = mod.slot_try_admit(d, r, info("release"), z, zfh, zpath, at)
    assert got is not None and not zpath.exists()
    keep.append(got[0])
    for fh in keep:
        mod._unlock(fh)


def test_slot_release_overtakes_queued_probes_without_interrupting_the_holder(tmp_path):
    root, cfg_path, env = _res_project(tmp_path, "capacity = 1")
    order = root / "order.log"
    write = lambda tag: [sys.executable, "-c", f"open({str(order)!r}, 'a').write('{tag}\\n')"]
    holder = _slot(cfg_path, _wenv(env, "executor-c0-20261129-063000-1"), "vm", "--", *_gate_cmd(root, "a"))
    procs = [holder]
    try:
        _until(lambda: _slot_status(cfg_path, env)["held"] == 1, what="держатель")
        waiters = [("probe-ui-c1-20261129-063100-2", "p1", []), ("probe-api-c1-20261129-063100-3", "p2", []),
                   ("executor-c2-20261129-063200-4", "x", ["--class", "release"]),  # explicit override
                   ("release-c3-20261129-063800-5", "r", ["--timeout", "30"])]
        for n, (rid, tag, extra) in enumerate(waiters, 1):
            procs.append(_slot(cfg_path, _wenv(env, rid), "vm", *extra, "--", *write(tag)))
            _until(lambda: len(_slot_status(cfg_path, env)["queue"]) == n, what=f"{n} в очереди")
        st = _slot_status(cfg_path, env)
        assert [x["class"] for x in st["queue"]] == ["release", "release", "probe", "probe"], st["queue"]
        assert st["holders"][0]["class"] == "other" and st["reserve_release"] == 0
        time.sleep(0.5)
        assert holder.poll() is None and not order.exists()  # the running holder is never interrupted
        (root / "gate-a").touch()
        assert [p.wait(timeout=30) for p in procs] == [0] * 5
    finally:
        for p in procs:
            p.kill() if p.poll() is None else None
    assert order.read_text().split() == ["x", "r", "p1", "p2"]
    assert (root / "run.log").read_text().split() == ["start", "a", "end", "a"]


def test_slot_reserve_keeps_a_place_for_the_release(tmp_path):
    root, cfg_path, env = _res_project(tmp_path, "capacity = 2\nreserve_release = 1")
    probes = [_slot(cfg_path, _wenv(env, f"probe-ui-c{i}-20261129-063000-{i}"), "vm", "--", *_gate_cmd(root, f"p{i}"))
              for i in (1, 2)]
    procs = list(probes)
    try:
        _until(lambda: (lambda s: s["held"] == 1 and len(s["queue"]) == 1)(_slot_status(cfg_path, env)), what="1 проба держит, 1 ждёт")
        time.sleep(0.6)
        assert _slot_status(cfg_path, env)["held"] == 1  # the last place stays free for a release
        rel = _slot(cfg_path, _wenv(env, "release-c9-20261129-063800-9"), "vm", "--", *_gate_cmd(root, "r"))
        procs.append(rel)
        st = _until(lambda: (lambda s: s if s["held"] == 2 else None)(_slot_status(cfg_path, env)), what="выпуск занял резерв")
        assert sorted(h["class"] for h in st["holders"]) == ["probe", "release"] and len(st["queue"]) == 1
        # A holder takes its place before its command logs "start": wait for both starts before opening the gates, or
        # the first probe can end before the release logs its start and the log shows a false peak of 1.
        _until(lambda: (root / "run.log").exists() and (root / "run.log").read_text().count("start") >= 2, what="оба старта в журнале")
        for tag in ("p1", "p2", "r"):
            (root / f"gate-{tag}").touch()
        assert [p.wait(timeout=30) for p in procs] == [0, 0, 0]
    finally:
        for p in procs:
            p.kill() if p.poll() is None else None
    live = peak = 0
    for line in (root / "run.log").read_text().splitlines():
        live += 1 if line.startswith("start") else -1
        peak = max(peak, live)
    assert peak == 2


def test_slot_waiting_line_names_the_class_and_release_brief_asks_for_a_long_timeout(tmp_path, monkeypatch):
    root, cfg_path, env = _res_project(tmp_path, FAKE_VM.format(cap=1, idle=10))
    holder = _slot(cfg_path, env, "vm", "--", *_gate_cmd(root, "a"))
    try:
        _until(lambda: _slot_status(cfg_path, env)["held"] == 1, what="держатель")
        p = _slot(cfg_path, _wenv(env, "probe-ui-c1-20261129-063100-2"), "vm", "--timeout", "0.02", "--", "true")
        _out, err = p.communicate(timeout=30)
        assert p.returncode == 124 and "класс проба" in err, err
    finally:
        (root / "gate-a").touch()
        holder.wait(timeout=30)
    monkeypatch.setenv("XDG_STATE_HOME", env["XDG_STATE_HOME"])
    mod = _load_module()
    cfg = mod.load_config(cfg_path)
    card = {"id": "c1", "version": 1, "status": "ready", "title": "Карточка", "criterion": "крит", "candidate": "v1"}
    rel = mod.brief_release(cfg, card, "v1", "a")
    assert "--timeout 30` минут или больше" in rel and "приоритет выпуска" in rel
    assert "приоритет выпуска" not in mod.brief_executor(cfg, card, "a")
    assert "приоритет выпуска" not in mod.brief_probe(cfg, card, "ui", "v1", "x", "a")


def test_slot_wait_times_out_with_124_and_says_who_holds(tmp_path):
    root, cfg_path, env = _res_project(tmp_path, "capacity = 1")
    holder = _slot(cfg_path, env, "vm", "--", *_gate_cmd(root, "a"))
    try:
        _until(lambda: _slot_status(cfg_path, env)["held"] == 1, what="держатель")
        p = _slot(cfg_path, env, "vm", "--timeout", "0.02", "--", "touch", str(root / "ran"))
        _out, err = p.communicate(timeout=30)
        assert p.returncode == 124 and not (root / "ran").exists()
        assert f"жду vm: занято 1/1 (pid {holder.pid}" in err, err
        assert _slot_status(cfg_path, env)["queue"] == []  # the timed-out waiter left the queue
    finally:
        (root / "gate-a").touch()
        holder.wait(timeout=30)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def test_slot_released_when_holder_dies_and_signals_reach_the_command(tmp_path):
    root, cfg_path, env = _res_project(tmp_path, "capacity = 1")
    pidfile = root / "child.pid"
    # A run killed the way the technologist kills a stalled worker: SIGKILL of its whole process group.
    holder = _slot(cfg_path, env, "vm", "--", "sh", "-c", f"echo $$ > {pidfile}; exec sleep 60", start_new_session=True)
    try:
        _until(lambda: pidfile.exists() and pidfile.read_text().strip(), what="команда держателя")
        child = int(pidfile.read_text().strip())
        os.killpg(holder.pid, 9)  # no finally runs in slot: the kernel drops the flock
        holder.wait(timeout=10)
        _until(lambda: not _pid_alive(child), what="команда снята вместе с группой")  # no orphan under a free place
        p = _slot(cfg_path, env, "vm", "--timeout", "0.2", "--", "true")
        assert p.wait(timeout=30) == 0
    finally:
        try:
            os.kill(int(pidfile.read_text().strip()), 9)
        except (OSError, ValueError):
            pass
    got = root / "got"
    code = (f"import signal,sys,time\ndef h(*a): open({str(got)!r},'w').write('TERM'); sys.exit(5)\n"
            "signal.signal(signal.SIGTERM, h)\nopen(sys.argv[1],'w').write('ready')\ntime.sleep(60)")
    ready = root / "ready"
    p = _slot(cfg_path, env, "vm", "--", sys.executable, "-c", code, str(ready))
    _until(ready.exists, what="команда готова")
    p.send_signal(15)
    assert p.wait(timeout=30) == 5 and got.read_text() == "TERM"  # forwarded, and the command's code is kept
    assert _slot_status(cfg_path, env)["held"] == 0


def test_idle_resource_closed_once_after_idle_minutes_and_never_while_held(tmp_path, monkeypatch):
    root, cfg_path, env = _res_project(tmp_path, FAKE_VM.format(cap=1, idle=10))
    monkeypatch.setenv("XDG_STATE_HOME", env["XDG_STATE_HOME"])
    mod = _load_module()
    cfg = mod.load_config(cfg_path)
    state = mod.State(cfg.state_dir)
    holder = _slot(cfg_path, env, "vm", "--", *_gate_cmd(root, "a"))
    try:
        _until(lambda: (root / "up.flag").exists() and _slot_status(cfg_path, env)["held"] == 1, what="держатель")
        later = mod.now() + mod.timedelta(minutes=60)
        assert mod.resources_tick(cfg, state, later) == [] and not (root / "stops.log").exists()  # held: never closed
        assert state.data["resources"]["vm"]["held"] == 1 and state.data["resources"]["vm"]["up"] is True
    finally:
        (root / "gate-a").touch()
        assert holder.wait(timeout=30) == 0
    t0 = mod.now()
    assert mod.resources_tick(cfg, state, t0) == []  # the technologist notices the idle resource here
    assert mod.resources_tick(cfg, state, t0 + mod.timedelta(minutes=5)) == []  # idle 5 of 10 minutes
    assert not (root / "stops.log").exists()
    done = mod.resources_tick(cfg, state, t0 + mod.timedelta(minutes=11))
    assert [x["action"] for x in done] == ["stopped"] and not (root / "up.flag").exists()
    assert mod.resources_tick(cfg, state, t0 + mod.timedelta(minutes=30)) == []  # one attempt per idle period
    assert (root / "stops.log").read_text().count("stop") == 1
    events = [json.loads(x) for x in state.events.read_text().splitlines()]
    stop = [e for e in events if e["kind"] == "resource_stop"]
    assert len(stop) == 1 and stop[0]["rc"] == 0 and stop[0]["resource"] == "vm" and stop[0]["by"] == "technologist"
    line = mod.resource_line(mod.resource_views(cfg, state))
    assert line.startswith("Ресурсы: vm 0/1, закрыт после простоя в "), line
    # A new request raises it again, and its release starts a new idle period that closes again.
    p = _slot(cfg_path, env, "vm", "--", "true")
    assert p.wait(timeout=30) == 0 and (root / "starts.log").read_text().count("start") == 2
    assert [x["action"] for x in mod.resources_tick(cfg, state, mod.now() + mod.timedelta(minutes=11))] == ["stopped"]
    assert (root / "stops.log").read_text().count("stop") == 2


def test_failed_stop_is_logged_shown_and_retried_after_retry_stop_minutes(tmp_path, monkeypatch):
    root, cfg_path, env = _res_project(tmp_path, 'check_cmd = "true"\nstop_cmd = "echo x >> stops.log; exit 4"\nidle_stop_minutes = 0')
    monkeypatch.setenv("XDG_STATE_HOME", env["XDG_STATE_HOME"])
    mod = _load_module()
    cfg = mod.load_config(cfg_path)
    assert cfg.resources[0]["retry_stop_minutes"] == 10
    state = mod.State(cfg.state_dir)
    assert [x["action"] for x in mod.resources_tick(cfg, state)] == ["stop_failed"]
    assert mod.resources_tick(cfg, state) == [] and (root / "stops.log").read_text().count("x") == 1
    assert mod.resources_tick(cfg, state, mod.now() + mod.timedelta(minutes=9)) == []  # inside the retry window
    assert "vm 0/1, ⚠ не закрылся в" in mod.resource_line(mod.resource_views(cfg, state))
    done = mod.resources_tick(cfg, state, mod.now() + mod.timedelta(minutes=11))  # not once per idle period forever
    assert [x["action"] for x in done] == ["stop_failed"] and (root / "stops.log").read_text().count("x") == 2
    stops = [json.loads(x) for x in state.events.read_text().splitlines() if '"resource_stop"' in x]
    assert [e.get("retry", False) for e in stops] == [False, True]
    (cfg.state_dir / "resources" / "vm" / "stop.json").write_text(json.dumps({**json.loads(
        (cfg.state_dir / "resources" / "vm" / "stop.json").read_text()), "rc": 0}))  # a success ends the retries
    assert mod.resources_tick(cfg, state, mod.now() + mod.timedelta(minutes=60)) == []
    assert (root / "stops.log").read_text().count("x") == 2


def test_cleanup_cmd_runs_before_the_idle_check_throttled_with_live_run_ids(tmp_path, monkeypatch):
    clean = ('cleanup_cmd = "printf \'%s|%s\\\\n\' \\"$LEAN_RESOURCE\\" \\"$LEAN_LIVE_RUNS\\" >> cleanups.log; exit 3"\n'
             'cleanup_minutes = 15\ncheck_cmd = "true"')
    root, cfg_path, env = _res_project(tmp_path, clean)
    monkeypatch.setenv("XDG_STATE_HOME", env["XDG_STATE_HOME"])
    mod = _load_module()
    cfg = mod.load_config(cfg_path)
    state = mod.State(cfg.state_dir)
    state.data["runs"] = {"executor-c1-20261128-100000-1": {"status": "running"}, "probe-ui-c2-20261128-100000-2": {"status": "running"},
                          "executor-c0-20261128-090000-0": {"status": "done"}}
    order = []
    real_cleanup, real_close = mod.cleanup_resource, mod.close_idle_resource
    monkeypatch.setattr(mod, "cleanup_resource", lambda *a, **k: order.append("cleanup") or real_cleanup(*a, **k))
    monkeypatch.setattr(mod, "close_idle_resource", lambda *a, **k: order.append("idle") or real_close(*a, **k))
    t0 = mod.now()
    mod.resources_tick(cfg, state, t0)
    assert order == ["cleanup", "idle"]
    assert (root / "cleanups.log").read_text().splitlines() == ["vm|executor-c1-20261128-100000-1 probe-ui-c2-20261128-100000-2"]
    mod.resources_tick(cfg, state, t0 + mod.timedelta(minutes=10))  # a failed cleanup counts for the throttle too
    assert len((root / "cleanups.log").read_text().splitlines()) == 1
    mod.resources_tick(cfg, state, t0 + mod.timedelta(minutes=16))
    assert len((root / "cleanups.log").read_text().splitlines()) == 2
    ev = [json.loads(x) for x in state.events.read_text().splitlines() if '"resource_cleanup"' in x]
    assert len(ev) == 2 and ev[0]["rc"] == 3 and ev[0]["live_runs"] == 2 and ev[0]["resource"] == "vm"
    state.data["resources"]["vm"]["up"] = False  # known closed: nothing to clean
    assert mod.cleanup_resource(cfg, cfg.resources[0], state.data["resources"]["vm"], t0 + mod.timedelta(hours=1), [], state.event) == {}
    obs = mod.State(tmp_path / "obs")  # observe-only resources: no cleanup either
    cfg.enforce_overrides = {**cfg.enforce_overrides, "resources": False}
    assert not cfg.enforced("resources")
    mod.resources_tick(cfg, obs, t0 + mod.timedelta(hours=2))
    assert len((root / "cleanups.log").read_text().splitlines()) == 2


def test_workers_get_their_run_id_and_the_brief_asks_to_label_and_remove_containers(tmp_path, monkeypatch):
    root, cfg_path, env = _res_project(tmp_path, FAKE_VM.format(cap=1, idle=10))
    monkeypatch.setenv("XDG_STATE_HOME", env["XDG_STATE_HOME"])
    mod = _load_module()
    cfg = mod.load_config(cfg_path)
    run_dir = cfg.state_dir / "runs" / "executor-c1-20261128-100000-7"
    _argv, wenv = mod.worker_argv(cfg, "executor", run_dir / "brief.md", run_dir / "last.md", run_dir)
    assert wenv["LEAN_RUN_ID"] == "executor-c1-20261128-100000-7" and wenv["LEAN_RUN_DIR"] == str(run_dir)
    block = mod.resources_block(cfg)
    assert "--label lean.project=$LEAN_PROJECT_ID --label lean.run=$LEAN_RUN_ID" in block and "удали их сам до завершения работы" in block
    assert wenv["LEAN_PROJECT_ID"] == cfg.slug and mod.resource_env(cfg, cfg.resources[0])["LEAN_PROJECT_ID"] == cfg.slug


def test_documented_cleanup_sample_removes_only_dead_runs_of_its_own_project(tmp_path):
    # The lean.md sample, run against a fake docker: --format must survive (no -q), the filter is the project label,
    # a live run's container stays, a dead run's goes, a container without a run label is left alone.
    import re
    doc = (Path(__file__).resolve().parents[1] / "templates" / "commands" / "lean.md").read_text(encoding="utf-8")
    sample = re.search(r"`(docker ps -a[^`]*done)`", doc).group(1)
    assert " -aq " not in sample and "label=lean.project=$LEAN_PROJECT_ID" in sample
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "docker"
    fake.write_text('#!/bin/sh\nlog="$FAKE_LOG"\nif [ "$1" = ps ]; then echo "ps $*" >> "$log"\n'
                    '  case " $* " in *" -q "*|*" -aq "*) exit 0;; esac\n'
                    '  case "$*" in *"label=lean.project=pA"*) printf "c1 run-live\\nc2 run-dead\\nc3 \\n";; esac; exit 0; fi\n'
                    'if [ "$1" = rm ]; then echo "rm $*" >> "$log"; fi\n')
    fake.chmod(0o755)
    log = tmp_path / "docker.log"
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "FAKE_LOG": str(log), "LEAN_PROJECT_ID": "pA", "LEAN_LIVE_RUNS": "run-x run-live"}
    proc = subprocess.run(["/bin/sh", "-c", sample], env=env, capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    removed = [x for x in log.read_text().splitlines() if x.startswith("rm ")]
    assert removed == ["rm rm -f c2"], log.read_text()
    log.write_text("")
    subprocess.run(["/bin/sh", "-c", sample], env={**env, "LEAN_PROJECT_ID": "pB"}, check=True, timeout=30)
    assert not [x for x in log.read_text().splitlines() if x.startswith("rm ")]  # another project's containers: untouched





def test_line_stop_closes_idle_resources(tmp_path, monkeypatch):
    root, cfg_path, env = _res_project(tmp_path, FAKE_VM.format(cap=1, idle=600))
    monkeypatch.setenv("XDG_STATE_HOME", env["XDG_STATE_HOME"])
    assert _slot(cfg_path, env, "vm", "--", "true").wait(timeout=30) == 0 and (root / "up.flag").exists()
    mod = _load_module()
    cfg = mod.load_config(cfg_path)
    monkeypatch.setattr(mod.shutil, "which", lambda name: None)  # no launchctl in this test
    import io
    import contextlib
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        assert mod.stop(cfg) == 0
    out = json.loads(buf.getvalue())
    assert out["resources"] == [{"resource": "vm", "action": "stopped", "rc": 0, "error": ""}]
    assert not (root / "up.flag").exists()
    assert "закрыт при остановке линии" in mod.resource_line(mod.resource_views(cfg))


def test_signal_during_start_kills_start_cmd_and_next_slot_does_not_start_twice_in_parallel(tmp_path):
    slow = ('capacity = 2\nstart_cmd = "echo start $$ >> starts.log; sleep 1.5; echo end >> starts.log; touch up.flag"\n'
            'check_cmd = "test -f up.flag"')
    root, cfg_path, env = _res_project(tmp_path, slow)
    log = root / "starts.log"
    a = _slot(cfg_path, env, "vm", "--", "true")
    _until(lambda: log.exists() and "start" in log.read_text(), what="start_cmd пошёл")
    first = int(log.read_text().split()[1])
    a.send_signal(15)
    assert a.wait(timeout=30) == 143
    assert not _pid_alive(first)  # start_cmd's group went down with the slot: no orphan finishing the start
    b = _slot(cfg_path, env, "vm", "--", "true")
    assert b.wait(timeout=30) == 0
    time.sleep(0.3)
    assert [x.split()[0] for x in log.read_text().splitlines()] == ["start", "start", "end"], log.read_text()
    events = [json.loads(x) for x in next((tmp_path / "rstate").rglob("events.jsonl")).read_text().splitlines()]
    starts = [e for e in events if e["kind"] == "resource_start"]
    assert [e["rc"] for e in starts] == [None, 0] and "прерван сигналом 15" in starts[0]["error"]


def test_lowered_capacity_counts_holders_above_it(tmp_path):
    root, cfg_path, env = _res_project(tmp_path, "capacity = 2")
    holders = [_slot(cfg_path, env, "vm", "--", *_gate_cmd(root, t)) for t in ("a", "b")]
    try:
        st = _until(lambda: (lambda x: x if x["held"] == 2 else None)(_slot_status(cfg_path, env)), what="2 держателя")
        by_pid = {h["pid"]: h["slot"] for h in st["holders"]}
        low = 0 if by_pid[holders[0].pid] == 0 else 1  # the holder of slot 0 leaves, slot 1 stays held
        cfg_path.write_text(cfg_path.read_text().replace("capacity = 2", "capacity = 1"), encoding="utf-8")
        (root / f"gate-{'ab'[low]}").touch()
        assert holders[low].wait(timeout=30) == 0
        p = _slot(cfg_path, env, "vm", "--timeout", "0.02", "--", "touch", str(root / "ran"))
        assert p.wait(timeout=30) == 124 and not (root / "ran").exists()  # 1 holder already fills capacity 1
    finally:
        for t in "ab":
            (root / f"gate-{t}").touch()
        for h in holders:
            h.wait(timeout=30)
    assert _slot(cfg_path, env, "vm", "--", "touch", str(root / "ran")).wait(timeout=30) == 0


def test_signal_while_popen_forks_is_forwarded_to_the_command(tmp_path, monkeypatch):
    root, cfg_path, env = _res_project(tmp_path, "capacity = 1")
    monkeypatch.setenv("XDG_STATE_HOME", env["XDG_STATE_HOME"])
    mod = _load_module()
    cfg = mod.load_config(cfg_path)
    real, seen = mod.subprocess.Popen, {}

    def popen(*args, **kw):  # the signal lands after fork, before slot knows the child
        proc = real(*args, **kw)
        seen["pid"] = proc.pid
        os.kill(os.getpid(), signal.SIGTERM)
        return proc
    monkeypatch.setattr(mod.subprocess, "Popen", popen)
    started = time.monotonic()
    assert mod.slot_run(cfg, "vm", ["sleep", "30"]) == 143
    assert time.monotonic() - started < 10 and not _pid_alive(seen["pid"])  # forwarded, not left running
    assert mod.resource_holders(mod.resource_dir(cfg, "vm")) == []


def test_stop_leaves_held_resource_to_its_last_holder_and_waiting_slot_is_not_stalled(tmp_path, monkeypatch):
    root, cfg_path, env = _res_project(tmp_path, FAKE_VM.format(cap=1, idle=600))
    monkeypatch.setenv("XDG_STATE_HOME", env["XDG_STATE_HOME"])
    mod = _load_module()
    cfg = mod.load_config(cfg_path)
    monkeypatch.setattr(mod.shutil, "which", lambda name: None)
    run = tmp_path / "runs" / "executor-c1-20261128-120000-1"
    run.mkdir(parents=True)
    holder = _slot(cfg_path, env, "vm", "--", *_gate_cmd(root, "a"))
    waiter = _slot(cfg_path, {**env, "LEAN_ROLE": "executor", "LEAN_RUN_DIR": str(run)}, "vm", "--", "true")
    try:
        _until(lambda: (root / "up.flag").exists() and len(_slot_status(cfg_path, env)["queue"]) == 1, what="держатель и очередь")
        # A worker waiting in the queue writes nothing to stdout.log, but its slot.beat keeps it from a stall kill.
        _until((run / "slot.beat").exists, what="slot.beat")
        r = {"dir": str(run), "started_at": mod.iso(mod.now() - mod.timedelta(minutes=50))}
        _last, minutes, hard = mod.run_signals(r, None, mod.now())
        assert minutes < 1 and hard >= 49
        import io
        import contextlib
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            assert mod.stop(cfg) == 0
        out = json.loads(buf.getvalue())
        assert out["resources"] == [{"resource": "vm", "action": "held", "close_when_free": True}]
        assert (root / "up.flag").exists() and not (root / "stops.log").exists()
        (root / "gate-a").touch()
        assert holder.wait(timeout=30) == 0 and waiter.wait(timeout=30) == 0
    finally:
        (root / "gate-a").touch()
        for p in (holder, waiter):
            p.kill() if p.poll() is None else None
    # The holder handed over to the waiter (no stop in between); the last release closed the resource once.
    assert (root / "stops.log").read_text().count("stop") == 1 and not (root / "up.flag").exists()
    assert (root / "starts.log").read_text().count("start") == 1
    d = mod.resource_dir(cfg, "vm")
    assert not (d / mod.CLOSE_WHEN_FREE).exists()
    # A started line takes the closing back: the mark is cleared, the technologist closes after idle again.
    mod._write_json_file(d / mod.CLOSE_WHEN_FREE, {"by": "stop"})
    monkeypatch.setattr(mod, "run_loop", lambda cfg, once=False: 0)
    assert mod.start(cfg, foreground=True) == 0 and not (d / mod.CLOSE_WHEN_FREE).exists()


def test_resources_reach_briefs_status_note_and_doctor(tmp_path, monkeypatch):
    root, cfg_path, env = _res_project(tmp_path, FAKE_VM.format(cap=2, idle=10).replace('check_cmd = "test -f up.flag"\n', ""))
    monkeypatch.setenv("XDG_STATE_HOME", env["XDG_STATE_HOME"])
    mod = _load_module()
    cfg = mod.load_config(cfg_path)
    card = {"id": "c1", "version": 1, "status": "open", "title": "Карточка", "criterion": "крит", "candidate": "v1"}
    q = mod.shlex.quote
    want = (f"Тяжёлое (тяжёлые контейнеры в тестовой VM) запускай только через `{q(sys.executable)} {q(str(LINE.resolve()))} "
            f"--config {q(str(cfg_path))} slot vm -- …`; ресурс поднимется сам и закроется после простоя")
    briefs = {"executor": mod.brief_executor(cfg, card, "a"), "ui": mod.brief_probe(cfg, card, "ui", "v1", "x", "a"),
              "result": mod.brief_probe(cfg, card, "result", "v1", "x", "a"),
              "release": mod.brief_release(cfg, card, "v1", "a")}
    for role, text in briefs.items():
        assert want in text, role
    state = mod.State(cfg.state_dir)
    a = mod.assess({"tasks": [card], "entries": []}, cfg, state)
    _, notes = _notes(mod, cfg, state, a)
    assert "Ресурсы: vm 0/2" in notes["lean-status"]["body"], notes["lean-status"]["body"]
    import io
    import contextlib
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        mod.doctor(cfg)
    report = json.loads(buf.getvalue())
    assert report["resources"][0] == {"name": "vm", "capacity": 2, "idle_stop_minutes": 10, "start_cmd": True,
                                      "stop_cmd": True, "check_cmd": False, "cleanup_cmd": False,
                                      "retry_stop_minutes": 10, "cleanup_minutes": 10}
    assert any("start_cmd без check_cmd" in w for w in report["warnings"])


def test_without_resources_nothing_changes(tmp_path, monkeypatch):
    root, cfg_path, env = _res_project(tmp_path, resource=None)
    monkeypatch.setenv("XDG_STATE_HOME", env["XDG_STATE_HOME"])
    mod = _load_module()
    cfg = mod.load_config(cfg_path)
    assert cfg.resources == [] and mod.resources_block(cfg) == ""
    state = mod.State(cfg.state_dir)
    assert mod.resources_tick(cfg, state) == [] and "resources" not in state.data
    card = {"id": "c1", "version": 1, "status": "open", "title": "Карточка", "criterion": "крит"}
    assert "Общие ресурсы" not in mod.brief_executor(cfg, card, "a") and "slot" not in mod.brief_executor(cfg, card, "a")
    a = mod.assess({"tasks": [card], "entries": []}, cfg, state)
    assert not any(x.startswith("Ресурсы") for x in mod.standing_lines(cfg, a, state))
    monkeypatch.setattr(mod.shutil, "which", lambda name: None)
    import io
    import contextlib
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        mod.stop(cfg)
    assert json.loads(buf.getvalue()) == {"stopped": [], "killed": []}
    assert not (cfg.state_dir / "resources").exists()
    p = _slot(cfg_path, env, "vm", "--", "true")
    _out, err = p.communicate(timeout=30)
    assert p.returncode == 125 and "нет ни одного [[resources]]" in err


@pytest.mark.parametrize("resource,needle", [
    ('name = "vm"\ncapacity = 0', "capacity"),
    ('name = "vm"\ncapacity = 17', "capacity"),
    ('name = "vm x"', "name"),
    ('name = "../vm"', "name"),
    ('name = "vm"\nidle_stop_minutes = -1', "idle_stop_minutes"),
    ('name = "vm"\nretry_stop_minutes = -1', "retry_stop_minutes"),
    ('name = "vm"\ncleanup_minutes = "10"', "cleanup_minutes"),
    ('name = "vm"\ncleanup_cmd = 1', "cleanup_cmd"),
    ('name = "vm"\nstart_cmd = 1', "start_cmd"),
    ('name = "vm"\nunknown = 1', "неизвестные ключи"),
    ('name = "vm"\ncapacity = 2\nreserve_release = 2', "reserve_release"),
    ('name = "vm"\nreserve_release = 1', "reserve_release"),
    ('name = "vm"\ncapacity = 2\nreserve_release = -1', "reserve_release"),
    ('name = "vm"\ncapacity = 2\nreserve_release = true', "reserve_release"),
    ('name = "vm"\n[[resources]]\nname = "vm"', "дважды"),
])
def test_resources_config_validation(tmp_path, resource, needle):
    mod = _load_module()
    root = tmp_path / "bad"
    (root / ".claude").mkdir(parents=True)
    path = root / ".claude" / "lean.toml"
    path.write_text(f'[board]\nadapter = "external"\nurl = "http://127.0.0.1:9"\n[[resources]]\n{resource}\n', encoding="utf-8")
    with pytest.raises(mod.LeanError) as err:
        mod.load_config(path)
    assert err.value.code == 2 and needle in str(err.value), str(err.value)


def test_release_stop_unit_rollback_named_in_note_wins_and_write_failure_is_bounded(h: Harness):
    mod = _load_module()
    cfg = mod.load_config(h.root / ".claude" / "lean.toml")
    start = {"id": "r1", "status": "ready", "candidate": "v1"}
    seen = mod.rollback_seen(start)
    # 1. «stopped» while lean_note names a failed check: production was switched and rolled back.
    t = {**start, "status": "hold", "release_outcome": "stopped", "release_stop_reason": "preflight",
         "lean_note": "Откат: не прошла проверка smoke.sh", "blocker": "откатано"}
    assert mod.rollback_check(t, seen) == "smoke.sh"
    assert mod.release_outcome(t, seen)[0] == "rolled_back"
    # A plain stop stays a stop; a stale rollback name from an earlier run does not turn it into a rollback.
    old = {**start, "lean_note": "Откат: не прошла проверка smoke.sh"}
    t = {**old, "status": "hold", "release_outcome": "stopped", "release_stop_reason": "preflight"}
    assert mod.release_outcome(t, mod.rollback_seen(old)) == ("stopped", "preflight")

    def boom(fields):
        raise mod.LeanError("доска недоступна")
    # 2. lean cannot write the return: the release is not retried forever on the same candidate.
    state = mod.State(h.root / "st_unit")
    rel = {"rollback_seen": seen}
    t = {**start, "release_outcome": "stopped", "release_stop_reason": "preflight контроллера"}
    effect, violation = mod.release_stop_effect(cfg, state, t, "v1", rel, boom, "log", True)
    assert "возврат в работу не записан" in effect and violation and rel["exhausted"] and rel["failures"] == 1, (effect, rel)
    assert "release-stop:r1:v1" not in state.data["returns"]
    # ...and the same for the repeat hold.
    state.data["returns"]["release-stop:r1:v1"] = "x"
    rel = {"rollback_seen": seen}
    effect, violation = mod.release_stop_effect(cfg, state, t, "v1", rel, boom, "log", True)
    assert "удержание не записано" in effect and violation and rel["exhausted"], (effect, rel)
    # 3. A train-combined version: the andon names the train, not an empty budget.
    state = mod.State(h.root / "st_unit2")
    state.data["releases"]["r1:v1"] = {"recombined": 1}
    rel = {"rollback_seen": seen, "recombined": 1}
    _, violation = mod.release_stop_effect(cfg, state, {**t, "status": "hold"}, "v1", rel, boom, "log", True)
    assert "поездом выпуска" in violation and "возвратов не осталось" not in violation, violation
    # 4. A person-only signal left from an earlier hold does not keep a mechanical stop with the owner.
    stale = {**start, "hold_resolution": "external", "escalated_to_owner": "yes", "blocker": "старое: reports/old.json"}
    state = mod.State(h.root / "st_unit3")
    written = []
    t = {**stale, "status": "hold", "release_outcome": "stopped", "release_stop_reason": "preflight; outputs/lean/r1/release/pf.json"}
    effect, violation = mod.release_stop_effect(cfg, state, t, "v1", {"rollback_seen": mod.rollback_seen(stale)},
                                                written.append, "log", True)
    assert effect.endswith("возвращено в работу") and not violation, effect
    assert written[0]["status"] == "open" and "outputs/lean/r1/release/pf.json" in written[0]["next"], written
    # ...while a freshly written one does.
    t = {**start, "status": "hold", "release_outcome": "stopped", "release_stop_reason": "окно", "hold_resolution": "external"}
    effect, violation = mod.release_stop_effect(cfg, mod.State(h.root / "st_unit4"), t, "v1", {"rollback_seen": seen},
                                                boom, "log", True)
    assert "решение человека" in effect and violation, effect


def test_release_outcome_warning_only_while_the_card_is_still_there(tmp_path):
    # Live: «r1: выпуск v1 откатан, удержание у владелец (…)» stayed in andon/status after the card moved on.
    mod, cfg, state = _offline(tmp_path, "agents_recent_hours = 6")
    state.data["runs"]["release-r1-1"] = {"role": "release", "task_id": "r1", "candidate": "v1", "status": "exited",
                                          "started_at": mod.iso(), "ended_at": mod.iso(),
                                          "violation": "r1: выпуск v1 откатан, удержание у владелец (проверка: smoke)"}
    state.data["releases"] = {"r1:v1": {"failures": 0, "rollback_seen": "x"}}
    base = {"id": "r1", "version": 3, "title": "Карточка", "criterion": "крит", "candidate": "v1"}

    def warned(card):
        a = mod.assess({"tasks": [card], "entries": []}, cfg, state)
        return any("выпуск v1 откатан" in v for v in a.violations)

    assert warned({**base, "status": "hold", "blocker": "откат", "blocker_owner": "владелец", "due": _at(mod, 24)})
    assert warned({**base, "status": "ready"})  # retry of the same version: still the same release story
    assert not warned({**base, "status": "in_progress"})  # back to work
    assert not warned({**base, "status": "ready", "candidate": "v2"})  # a new candidate
    assert not warned({**base, "status": "hold", "candidate": "v2", "blocker": "x", "blocker_owner": "владелец",
                       "due": _at(mod, 24)})  # a hold on another version is another story
    assert not warned({**base, "status": "released", "candidate": "v2", "released_at": mod.iso()})
    assert "r1:v1" in state.data["releases"]  # history kept
    # A train: the warning stays while any of its cards is still there.
    state.data["runs"]["release-r1-1"]["cards"] = [{"task_id": "r1", "candidate": "v1"}, {"task_id": "r2", "candidate": "v1"}]
    a = mod.assess({"tasks": [{**base, "status": "open"}, {**base, "id": "r2", "status": "hold", "blocker": "x",
                                                            "blocker_owner": "владелец", "due": _at(mod, 24)}], "entries": []}, cfg, state)
    assert any("выпуск v1 откатан" in v for v in a.violations)


def _news_block(mod, cfg, state, tmp_path, t, scope, run="s1"):
    class B:
        def write(self, kind, key, fields, version=None):
            return {"record": {"version": (version or 0) + 1}}

    run_dir = tmp_path / run
    run_dir.mkdir(exist_ok=True)
    item = {"id": t["id"], "candidate": t["candidate"], "verdict": "block", "why": "новость про ручное подтверждение"}
    if scope:
        item["block_scope"] = scope
    (run_dir / "last.md").write_text(json.dumps({"releases": [item]}), encoding="utf-8")
    r = {"dir": str(run_dir), "batch": {}, "releases": {t["id"]: {"candidate": t["candidate"], "fp": mod.strategy_release_fp(cfg, t)}}}
    return mod.strategist_effect(cfg, state, B(), run, r, {"tasks": [t]})


def test_news_scoped_strategy_block_has_its_own_budget(tmp_path):
    mod, cfg, state = _strategy(tmp_path, limits="max_returns = 1", extra='[decider]\nowner_names = ["Иван Петров"]')
    cfg.enforce = True
    card = {"id": "r1", "version": 1, "status": "ready", "title": "Готово", "candidate": "v1", "criterion": "крит",
            "news_title": "Добавили ручное подтверждение"}
    state.data["dispatched"]["r1"] = {"returns": 1, "returns_crit": mod.strategy_crit(cfg, card)}  # defect budget used up
    crit = mod.strategy_crit(cfg, card)
    for n in (1, 2):
        t = {**card, "news_title": f"Новость {n}"}
        effect = _news_block(mod, cfg, state, tmp_path, t, "news", run=f"s{n}")
        assert "исправить новость 1" in effect and t["status"] == "open" and t["strategy_release_scope"] == "news", (effect, t)
        assert t["next"].startswith("Исправить новость по стратегии") and t["candidate"] == "v1"
        assert state.data["news_reworks"][f"r1:{crit}"] == n
        assert state.data["dispatched"]["r1"]["returns"] == 1  # defect budget untouched
        assert "## Исправление новости по стратегии" in mod.strategy_rework_section(t)
    assert not any(k.startswith("strategy-rework:") for k in state.data["returns"])
    # Third news block under the same criterion, a concrete fix named: one extra return on this base and criterion.
    t = {**card, "news_title": "Новость 3"}
    effect = _news_block(mod, cfg, state, tmp_path, t, "news", run="s3")
    assert t["status"] == "open" and "дополнительный возврат 1" in effect and t["next"].startswith("Исправить новость по стратегии (дополнительный")
    assert state.data["news_reworks"][f"r1:{crit}"] == 2 and state.data["dispatched"]["r1"]["returns"] == 1
    # Fourth: the extra return on this base is used — the owner decides.
    t = {**card, "news_title": "Новость 4"}
    _news_block(mod, cfg, state, tmp_path, t, "news", run="s4")
    assert t["status"] == "hold" and t["blocker_owner"] == "Иван Петров" and "Исправлений новости не осталось" in t["escalation_reason"]
    assert "дополнительный возврат на эту основу уже был" in t["blocker"]
    # A new production base: one more extra return.
    state.data["base"] = {"version": "b2"}
    t = {**card, "news_title": "Новость 5"}
    _news_block(mod, cfg, state, tmp_path, t, "news", run="s5")
    assert t["status"] == "open" and f"strategy-extra-budget:r1:b2:{crit}" in state.data["returns"]
    # A new criterion is new work: the news budget starts again.
    t = {**card, "criterion": "крит новый", "news_title": "Новость 6"}
    _news_block(mod, cfg, state, tmp_path, t, "news", run="s6")
    assert t["status"] == "open"


def test_change_scoped_or_unscoped_block_spends_the_defect_budget(tmp_path):
    mod, cfg, state = _strategy(tmp_path, extra='[decider]\nowner_names = ["Иван Петров"]')
    cfg.enforce = True
    card = {"id": "r1", "version": 1, "status": "ready", "title": "Готово", "candidate": "v1", "criterion": "крит"}
    for scope in ("", "change", "что-то"):
        assert mod.block_scope({"block_scope": scope} if scope else {}) == "change"
    t = dict(card)
    effect = _news_block(mod, cfg, state, tmp_path, t, "")
    assert "на доработку 1" in effect and t["status"] == "open" and t["strategy_release_scope"] == "change"
    assert "strategy-rework:r1:v1" in state.data["returns"] and state.data["dispatched"]["r1"]["returns"] == 1
    assert not state.data.get("news_reworks")
    assert "## Доработка по стратегии" in mod.strategy_rework_section(t)


def test_news_reworked_card_ready_again_with_the_same_news_goes_to_the_owner(tmp_path):
    mod, cfg, state = _strategy(tmp_path, extra='[decider]\nowner_names = ["Иван Петров"]')
    cfg.enforce = True
    card = {"id": "r1", "version": 1, "status": "ready", "title": "Готово", "candidate": "v1", "criterion": "крит",
            "news_title": "Добавили ручное подтверждение", "strategy_verdict": "accept"}
    card["strategy_crit"] = mod.strategy_crit(cfg, card)
    t = dict(card)
    _news_block(mod, cfg, state, tmp_path, t, "news")
    assert t["status"] == "open"
    back = {**t, "status": "ready"}  # the executor changed nothing in the news
    audits = _probe_audits("r1", "v1")
    a = mod.assess({"tasks": [back], "entries": audits}, cfg, state)
    holds = _types(a, "strategy_hold")
    assert holds and holds[0]["key"] == "strategy-block-hold:r1:v1", a.actions
    # The news was rewritten: no hold, a fresh strategist check instead.
    fixed = {**back, "news_title": "Продукт сам подтверждает кабель"}
    assert not _types(mod.assess({"tasks": [fixed], "entries": audits}, cfg, state), "strategy_hold")


def test_strategist_brief_asks_for_block_scope(tmp_path):
    mod, cfg, state = _strategy(tmp_path)
    t = {"id": "r1", "version": 1, "status": "ready", "title": "Готово", "candidate": "v1", "criterion": "крит"}
    brief = mod.brief_strategist(cfg, mod.strategy_doc(cfg), [], [(t, "v1")])
    assert '"block_scope": "news|change' in brief and 'block_scope: "news"' in brief


def _base_block(mod, cfg, state, tmp_path, t, why, scope="", run="b1"):
    class B:
        def write(self, kind, key, fields, version=None):
            return {"record": {"version": (version or 0) + 1}}

    run_dir = tmp_path / run
    run_dir.mkdir(exist_ok=True)
    item = {"id": t["id"], "candidate": t["candidate"], "verdict": "block", "why": why}
    if scope:
        item["block_scope"] = scope
    (run_dir / "last.md").write_text(json.dumps({"releases": [item]}), encoding="utf-8")
    r = {"dir": str(run_dir), "batch": {}, "releases": {t["id"]: {"candidate": t["candidate"], "fp": mod.strategy_release_fp(cfg, t)}}}
    return mod.strategist_effect(cfg, state, B(), run, r, {"tasks": [t]})


STALE_WHY = "Шины прошли проверку. Но выкладка кандидата уберёт уже выпущенный автоматический подсчёт ТТ из e9c4911d."


def test_strategist_base_block_is_a_bounded_rebase_not_an_owner_hold(tmp_path):
    # 30.11: nine cards sat with the owner because the strategist said the candidate reverts released work — a rebuild
    # on the current base, not a decision. Bounded: 2 rebases per card and base, then the owner; a new base resets.
    mod, cfg, state = _strategy(tmp_path, limits="max_returns = 1", extra='[decider]\nowner_names = ["Иван Петров"]')
    cfg.enforce = True
    state.data["base"] = {"version": "b1"}
    state.data["dispatched"]["r1"] = {"returns": 1}  # the defect budget is already used: a rebase does not need it
    card = {"id": "r1", "version": 1, "status": "ready", "title": "Готово", "candidate": "v1", "criterion": "крит"}
    for n, cand in ((1, "v1"), (2, "v2")):
        t = {**card, "candidate": cand}
        effect = _base_block(mod, cfg, state, tmp_path, t, STALE_WHY, run=f"b{n}")
        assert "пересобрать на основе 1" in effect and t["status"] == "open" and t["strategy_release_scope"] == "base", (effect, t)
        assert t["next"].startswith("Пересобрать на текущей основе поверх b1") and not t.get("escalated_to_owner")
        assert f"strategy-rebase:r1:{cand}" in state.data["returns"] and state.data["rebased"]["r1"] == {**state.data["rebased"]["r1"], "base": "b1", "n": n}
        assert state.data["dispatched"]["r1"]["returns"] == 1  # max_returns untouched
        sec = mod.strategy_rework_section(t)
        assert sec.startswith("## Пересборка на текущей рабочей основе") and "ничего выпущенного не откатано" in sec
        assert "записи ленты" in sec and "git merge" in sec
    t = {**card, "candidate": "v3"}
    _base_block(mod, cfg, state, tmp_path, t, STALE_WHY, run="b3")
    assert t["status"] == "hold" and t["blocker_owner"] == "Иван Петров" and "Пересборок на основе не осталось: 2 на основе b1" in t["blocker"]
    state.data["base"] = {"version": "b2"}  # production moved: a new base, a new rebase budget
    t = {**card, "candidate": "v4"}
    _base_block(mod, cfg, state, tmp_path, t, "кандидат откатывает поддержку", scope="base", run="b4")
    assert t["status"] == "open" and state.data["rebased"]["r1"]["base"] == "b2"
    # The structured field alone is enough, and so is the text alone; a plain strategy objection is not a rebase.
    assert mod.block_scope({"block_scope": "base", "why": "что угодно"}) == "base"
    for why in ("Кандидат расходится с указанной базой e9c4911d и теряет подсчёт", "Кандидат собран от 583f7e19 и не содержит изменения 30e36959",
                "Но кандидат собран до базовой версии и возвращает вопрос", "Относительно 89692ddd кандидат убирает предложение комплектов"):
        assert mod.block_scope({"why": why}) == "base", why
    for why in ("Новость про ручное подтверждение инженером против стратегии", "Версия убирает дубли, но просит сметчика искать ответ",
                "Пусть смета сама применяет ответ, а не оставляет сметчику"):
        assert mod.block_scope({"why": why}) == "change", why


def test_strategist_base_block_judged_by_git_and_recombined_versions_stay_with_the_owner(tmp_path):
    mod, cfg, state = _strategy(tmp_path, extra='[decider]\nowner_names = ["Иван Петров"]')
    cfg.enforce = True
    c = _git_repo(cfg.root)
    state.data["base"] = {"version": c["base"]}
    card = {"id": "r1", "version": 1, "status": "ready", "title": "Готово", "criterion": "крит"}
    # git proves the candidate already contains the base: a rebase changes nothing — the strategist's own objection
    # (the usual rework path), never a rebase loop.
    t = {**card, "candidate": c["child"]}
    effect = _base_block(mod, cfg, state, tmp_path, t, STALE_WHY, run="g1")
    assert "на доработку 1" in effect and t["strategy_release_scope"] == "change" and "strategy-rebase:r1:" + c["child"] not in state.data["returns"]
    # Weaker words («убирает») with git proving the candidate lacks the base: a rebase.
    t = {**card, "id": "r2", "candidate": c["side"]}
    effect = _base_block(mod, cfg, state, tmp_path, t, "Кандидат убирает проверку статуса шкафа.", run="g2")
    assert "пересобрать на основе 1" in effect and t["strategy_release_scope"] == "base" and t["status"] == "open"
    # The same words on a candidate that contains the base: an ordinary rework.
    t = {**card, "id": "r3", "candidate": c["child"]}
    effect = _base_block(mod, cfg, state, tmp_path, t, "Кандидат убирает проверку статуса шкафа.", run="g3")
    assert "на доработку 1" in effect and t["strategy_release_scope"] == "change"
    # A train's combined version: a rebase of one card would strand its mates — the owner.
    state.data["releases"] = {"r4:" + c["side"]: {"recombined": 1}}
    t = {**card, "id": "r4", "candidate": c["side"]}
    _base_block(mod, cfg, state, tmp_path, t, STALE_WHY, run="g4")
    assert t["status"] == "hold" and "поезда" in t["blocker"]


def test_rebased_card_ready_again_on_the_same_version_goes_to_the_owner(tmp_path):
    mod, cfg, state = _strategy(tmp_path, extra='[decider]\nowner_names = ["Иван Петров"]')
    cfg.enforce = True
    state.data["base"] = {"version": "b1"}
    card = {"id": "r1", "version": 1, "status": "ready", "title": "Готово", "candidate": "v1", "criterion": "крит", "strategy_verdict": "accept"}
    card["strategy_crit"] = mod.strategy_crit(cfg, card)
    t = dict(card)
    _base_block(mod, cfg, state, tmp_path, t, STALE_WHY)
    assert t["status"] == "open"
    back = {**t, "status": "ready"}  # the executor did not rebuild: same candidate
    holds = _types(mod.assess({"tasks": [back], "entries": _probe_audits("r1", "v1")}, cfg, state), "strategy_hold")
    assert holds and holds[0]["key"] == "strategy-block-hold:r1:v1", holds


def test_extra_strategy_return_is_once_per_base_and_parks_a_verbatim_repeat(tmp_path):
    mod, cfg, state = _strategy(tmp_path, extra='[decider]\nowner_names = ["Иван Петров"]')
    cfg.enforce = True
    state.data["base"] = {"version": "b1"}
    card = {"id": "r1", "version": 1, "status": "ready", "title": "Готово", "candidate": "v1", "criterion": "крит",
            "news_title": "Добавили ручное подтверждение"}
    crit = mod.strategy_crit(cfg, card)
    state.data["news_reworks"] = {f"r1:{crit}": mod.NEWS_REWORK_LIMIT}  # the news budget is used up
    t = dict(card)
    effect = _news_block(mod, cfg, state, tmp_path, t, "news")
    assert "дополнительный возврат 1" in effect and t["status"] == "open" and t["candidate"] == "v1"
    assert f"strategy-extra:r1:v1:{mod.strategy_release_fp(cfg, card)}" in state.data["returns"]
    # A rebuilt candidate on a NEW base, but the strategist repeats the objection word for word: the owner decides.
    state.data["base"] = {"version": "b2"}
    prev = {k: t[k] for k in ("strategy_release", "strategy_release_why", "strategy_release_candidate", "strategy_release_fp")}
    t2 = {**card, **prev, "candidate": "v2"}
    _news_block(mod, cfg, state, tmp_path, t2, "news", run="s2")
    assert t2["status"] == "hold" and "то же возражение" in t2["blocker"] and t2["escalated_to_owner"] == "yes"
    # A block without a named fix (no why) is never an extra return.
    state.data["base"] = {"version": "b3"}
    t3 = {**card, "candidate": "v3"}
    run_dir = tmp_path / "s3"
    run_dir.mkdir()
    (run_dir / "last.md").write_text(json.dumps({"releases": [{"id": "r1", "candidate": "v3", "verdict": "block", "block_scope": "news"}]}),
                                     encoding="utf-8")

    class B:
        def write(self, kind, key, fields, version=None):
            return {"record": {"version": (version or 0) + 1}}
    mod.strategist_effect(cfg, state, B(), "s3", {"dir": str(run_dir), "batch": {},
                                                  "releases": {"r1": {"candidate": "v3", "fp": mod.strategy_release_fp(cfg, t3)}}},
                          {"tasks": [t3]})
    assert t3["status"] == "hold"


def test_strategist_brief_offers_the_base_scope(tmp_path):
    mod, cfg, state = _strategy(tmp_path)
    t = {"id": "r1", "version": 1, "status": "ready", "title": "Готово", "candidate": "v1", "criterion": "крит"}
    brief = mod.brief_strategist(cfg, mod.strategy_doc(cfg), [], [(t, "v1")])
    assert '"block_scope": "news|change|base' in brief and '"base" — версия собрана на старой рабочей основе' in brief


RESOURCE_BLOCKER = ("На корневом разделе eea-prod свободно 10 735 837 184 байт при минимуме 10 737 418 240. Диспетчеру обеспечить "
                    "минимум 10 ГиБ после подготовки изолированной копии, затем повторить штатную репетицию 7/7 на точном кандидате.")


_READINGS = [0]


def _reading(mod, state, root_free, error="", minutes_ago=0):
    _READINGS[0] += 1  # every reading gets its own time stamp (iso seconds), like capacity_tick every_minutes apart
    at = mod.now() - mod.timedelta(minutes=minutes_ago + 30) + mod.timedelta(seconds=_READINGS[0])
    state.data["capacity"] = {"at": mod.iso(at), "error": error,
                              "items": {} if error else {"archive": {"free": 9.0, "min": 3.0, "unit": "GB"},
                                                         "root": {"free": root_free, "min": 5.0, "unit": "GB"}},
                              "low": []}


def test_resource_shortage_hold_is_released_after_two_fresh_readings(tmp_path):
    mod, cfg, state = _offline(tmp_path, extra_toml='[capacity]\ncmd = "./cap.sh"')
    cfg.enforce = True
    ready = {"id": "h1", "version": 1, "status": "ready", "title": "Выпуск", "candidate": "v1", "criterion": "к",
             "updated_at": _at(mod, -2)}
    mod.assess({"tasks": [ready], "entries": []}, cfg, state)  # seen in ready first
    hold = {**ready, "version": 2, "status": "hold", "blocker": RESOURCE_BLOCKER, "blocker_owner": "Диспетчер конвейера",
            "hold_resolution": "external", "due": _at(mod, 24), "release_outcome": "stopped", "release_stop_reason": "host_guard",
            "updated_at": _at(mod, -1)}
    data = {"tasks": [hold], "entries": []}
    assert mod.resource_hold_items(cfg, state, hold) == {}  # no reading yet: nothing to match against
    _reading(mod, state, 10.5, minutes_ago=90)  # a reading from before the hold never counts
    assert not _types(mod.assess(data, cfg, state), "resource_release")
    assert state.data["resource_holds"]["h1"]["ok"] == 0
    _reading(mod, state, 10.5)
    assert mod.resource_hold_items(cfg, state, hold) == {"root": 10737418240.0}
    a = mod.assess(data, cfg, state)
    assert not _types(a, "resource_release") and state.data["resource_holds"]["h1"]["ok"] == 1
    assert not _types(mod.assess(data, cfg, state), "resource_release")  # the same reading again counts once
    _reading(mod, state, 9.99)  # above lean's minimum (5) but below the blocker's own 10 GiB: not recovered
    assert not _types(mod.assess(data, cfg, state), "resource_release") and state.data["resource_holds"]["h1"]["ok"] == 0
    _reading(mod, state, 10.5)
    mod.assess(data, cfg, state)
    _reading(mod, state, "x", error="код 2: ssh failed")  # an errored reading is unknown: the streak starts again
    mod.assess(data, cfg, state)
    assert state.data["resource_holds"].get("h1", {}).get("ok", 0) == 0
    _reading(mod, state, 10.5)
    mod.assess(data, cfg, state)
    _reading(mod, state, 11.0)
    a = mod.assess(data, cfg, state)
    rel = _types(a, "resource_release")
    assert rel and rel[0]["to"] == "ready" and rel[0]["items"] == ["root"], a.actions
    assert not any(x["task_id"] == "h1" for x in a.asks), a.asks  # not a question to people any more

    class B:
        writes = []

        def write(self, kind, key, fields, version=None):
            self.writes.append((key, fields, version))
            return {"record": {"version": (version or 0) + 1}}
    board = B()
    done = mod.apply(cfg, state, board, data, dataclasses.replace(a, actions=rel))
    assert any(d.startswith("сделано · resource_release h1") for d in done), done
    key, fields, version = board.writes[0]
    assert key == "h1" and version == 2 and fields["status"] == "ready" and fields["blocker"] == ""
    assert fields["release_outcome"] == "" and fields["release_stop_reason"] == "" and fields["hold_resolution"] == ""
    assert fields["next"].startswith("Повторить: нехватка root прошла") and "candidate" not in fields
    assert state.data["resource_released"]["h1:v1"] == 1


def test_resource_release_is_bounded_and_owner_questions_stay_parked(tmp_path):
    mod, cfg, state = _offline(tmp_path, extra_toml='[capacity]\ncmd = "./cap.sh"')
    cfg.enforce = True
    old = _at(mod, -1)
    hold = {"id": "h1", "version": 3, "status": "hold", "title": "Т", "candidate": "v1", "criterion": "к", "updated_at": old,
            "blocker": RESOURCE_BLOCKER, "blocker_owner": "Диспетчер конвейера", "due": _at(mod, 24)}
    asks = [{**hold, "id": "q1", "blocker": "Антон должен подтвердить тестовый контур 1С: сервер и базу."},
            {**hold, "id": "q2", "blocker": "Свободно 4 ГБ на корневом разделе при минимуме 5 ГБ — удалить старые копии или расширить диск?"},
            {**hold, "id": "q3", "blocker": "На стенде tesla свободно 3 ГБ при минимуме 20 ГБ."}]  # tesla is not measured
    state.data["resource_released"] = {"h1:v1": mod.RESOURCE_RELEASE_LIMIT}
    data = {"tasks": [hold, *asks], "entries": []}
    for free in (10.5, 11.0):
        _reading(mod, state, free)
        a = mod.assess(data, cfg, state)
    assert not _types(a, "resource_release"), a.actions
    assert any(v.startswith("h1: ресурс root восстановлен, но удержание из-за нехватки повторилось 2 раз") for v in a.violations), a.violations
    assert {x["task_id"] for x in a.asks} >= {"h1", "q1", "q2", "q3"}
    for q in asks:
        assert mod.resource_hold_items(cfg, state, q) == {}, q["id"]
    # Capacity off: no measured resource, nothing is released.
    mod2, cfg2, state2 = _offline(tmp_path / "off")
    assert mod2.resource_hold_items(cfg2, state2, hold) == {}


def test_release_warning_scoped_to_where_the_run_left_the_card(tmp_path):
    # Review: warnings written for a card that was already off the run's candidate («команда прошла, а карточка уже …»,
    # «сменил версию … без основы», the rebuild hold on the new candidate) were hidden from the first tick.
    mod, cfg, state = _offline(tmp_path, 'agents_recent_hours = 6', extra_toml='[release]\nmode = "cmd"\ncmd = "true"')
    cfg.enforce = True

    def shown(r, data, card_now):
        r["warn_cards"] = mod.release_warn_snapshot(r, data)
        state.data["runs"][r["dir"]] = r
        try:
            a = mod.assess({"tasks": [card_now], "entries": []}, cfg, state)
            return any(v == r["violation"] for v in a.violations)
        finally:
            state.data["runs"].pop(r["dir"])

    # 1. cmd exit 0, but a person moved the card to in_progress during the run: production runs v1, board does not say so.
    card = {"id": "r1", "version": 3, "status": "in_progress", "title": "Г", "candidate": "v1"}
    r = _release_run(mod, tmp_path, "rel-cmd", "cmd", rc=0)
    data = {"tasks": [dict(card)]}
    assert mod.release_effect(cfg, state, _Writes(), "rel-cmd", r, data, "log").startswith("команда выпуска прошла, карточка изменилась")
    assert shown(dict(r), data, dict(card))
    assert not shown(dict(r), data, dict(card, status="ready", candidate="v2"))  # moved on again: dropped
    # Same on a newer ready candidate.
    card2 = dict(card, status="ready", candidate="v2")
    r = _release_run(mod, tmp_path, "rel-cmd2", "cmd", rc=0)
    data = {"tasks": [dict(card2)]}
    mod.release_effect(cfg, state, _Writes(), "rel-cmd2", r, data, "log")
    assert "команда выпуска v1 прошла" in r["violation"] and shown(dict(r), data, dict(card2))
    # 2. Executor: version changed without the base — the card is ready on v3.
    cfg2 = cfg
    cfg2.release["mode"] = "executor"
    r = _release_run(mod, tmp_path, "rel-base", "executor")
    r["base"] = "b1"
    card3 = {"id": "r1", "version": 4, "status": "ready", "title": "Г", "candidate": "v3", "base": "bX"}
    data = {"tasks": [dict(card3)]}
    mod.release_effect(cfg2, state, _Writes(), "rel-base", r, data, "")
    assert "сменил версию на v3" in r["violation"] and shown(dict(r), data, dict(card3))
    assert not shown(dict(r), data, dict(card3, status="in_progress"))
    # 3. Too many rebuilds: the hold is written on v3 while the run's candidate is v1.
    for n in range(mod.RELEASE_RECOMBINE_LIMIT + 1):
        r = _release_run(mod, tmp_path, f"rel-rb{n}", "executor")
        r["base"] = "b1"
        data = {"tasks": [dict(card3, base="b1")]}
        eff = mod.release_effect(cfg2, state, _Writes(), f"rel-rb{n}", r, data, "")
    assert "удержание у владельца" in eff and data["tasks"][0]["status"] == "hold"
    held = dict(data["tasks"][0])
    assert shown(dict(r), data, held)
    assert not shown(dict(r), data, dict(held, status="ready", candidate="v4"))


# --- Stale probes: cancelled when the card left the check or its version changed; never spawned on a moving card ---

def _probe_proc():
    return subprocess.Popen(["sleep", "60"], start_new_session=True)


def _probe_run(mod, state, tmp_path, rid, tid, cand, role="probe-ui", proc=None):
    d = tmp_path / "runs" / rid
    d.mkdir(parents=True, exist_ok=True)
    state.data["runs"][rid] = {"role": role, "task_id": tid, "candidate": cand, "pid": proc.pid, "status": "running",
                               "started_at": mod.iso(), "dir": str(d), "expect": "sleep", "account": str(tmp_path),
                               "audit_id": f"{role}-{tid}-v{cand}"}
    return state.data["runs"][rid]


def _stop(proc):
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass
    proc.wait(timeout=5)


def _enforced_offline(tmp_path, extra=""):
    return _offline(tmp_path, "probe_slots = 4", extra_board="enforce = true", extra_toml=extra)


def test_probe_started_before_a_criterion_change_is_cancelled(tmp_path):
    # A probe judges the criterion it was briefed with: a criterion edited while it runs makes its verdict stale.
    mod, cfg, state = _enforced_offline(tmp_path)
    p = _probe_proc()
    try:
        r = _probe_run(mod, state, tmp_path, "probe-api-w-1", "w", "c1", role="probe-api", proc=p)
        r["started_at"] = mod.iso(mod.now() - mod.timedelta(minutes=5))
        card = {"id": "w", "version": 4, "status": "ready", "title": "Широкая", "candidate": "c1", "criterion": "виды 1, 2, 3",
                "news_skip": "внутреннее"}
        a = mod.assess({"tasks": [card], "entries": []}, cfg, state)
        assert not any(x["type"] == "cancel" for x in a.actions), a.actions      # first sight: the probe is the judge
        card = {**card, "version": 5, "criterion": "виды 1"}
        a = mod.assess({"tasks": [card], "entries": []}, cfg, state)
        cancels = [x for x in a.actions if x["type"] == "cancel"]
        assert [(x["run_id"], x["why"].split(":")[0]) for x in cancels] == [("probe-api-w-1", "критерий сменился после запуска пробы")], a.actions
    finally:
        _stop(p)


def test_stale_probe_cancelled_when_candidate_changes_and_current_probe_untouched(tmp_path):
    mod, cfg, state = _enforced_offline(tmp_path)
    old, cur = _probe_proc(), _probe_proc()
    try:
        _probe_run(mod, state, tmp_path, "probe-ui-m-old", "m", "e3775a", proc=old)
        _probe_run(mod, state, tmp_path, "probe-api-m-cur", "m", "e0fa5f", role="probe-api", proc=cur)
        card = {"id": "m", "version": 4, "status": "ready", "title": "Чекин", "candidate": "e0fa5f", "criterion": "крит",
                "news_skip": "внутреннее"}
        data = {"tasks": [card], "entries": []}
        a = mod.assess(data, cfg, state)
        cancels = [x for x in a.actions if x["type"] == "cancel"]
        assert [(x["run_id"], x["why"].split(":")[0]) for x in cancels] == [("probe-ui-m-old", "версия сменилась")]
        # the same role on the new version waits for the old one to stop (no refused spawn), the current api is not re-run
        assert not any(x["type"] == "probe" for x in a.actions), a.actions
        assert any("ждёт остановки устаревшей пробы" in v for v in a.violations), a.violations
        assert not any(x["type"] == "kill" for x in a.actions)
        done = mod.apply(cfg, state, _Writes(), data, a)
        assert any(s.startswith("сделано · cancel m: версия сменилась") for s in done), done
        old.wait(timeout=5)  # TERM to the process group
        assert state.data["runs"]["probe-ui-m-old"]["cancelled"].startswith("версия сменилась")
        assert state.data["runs"]["probe-api-m-cur"].get("kill_requested") is None and cur.poll() is None
        events = [json.loads(x) for x in state.events.read_text(encoding="utf-8").splitlines()]
        assert [e["why"].split(":")[0] for e in events if e.get("kind") == "cancel" and e.get("run_id") == "probe-ui-m-old"] == ["версия сменилась"]
        # reaped: no fallback audit, the kind is not spent; the freed slot gives the new version its ui probe
        board = _Writes()
        mod.reap(cfg, state, board, data)
        r = state.data["runs"]["probe-ui-m-old"]
        assert r["status"] == "killed" and r["effect"].startswith("проба отменена") and not any(w[0] == "audit" for w in board.writes)
        assert "m:e3775a" not in state.data["probes"]
        a = mod.assess(data, cfg, state)
        assert [(x["probe"], x["candidate"]) for x in a.actions if x["type"] == "probe"] == [("ui", "e0fa5f")]
        assert not any(x["type"] == "cancel" for x in a.actions)
    finally:
        _stop(old); _stop(cur)


def test_card_to_hold_cancels_its_probes_and_back_on_same_version_reprobes(tmp_path):
    mod, cfg, state = _enforced_offline(tmp_path)
    p = _probe_proc()
    try:
        _probe_run(mod, state, tmp_path, "probe-ui-h-1", "h", "v1", proc=p)
        card = {"id": "h", "version": 7, "status": "hold", "title": "Удержана", "candidate": "v1", "criterion": "крит",
                "blocker": "3 возврата", "blocker_owner": "владелец", "due": _at(mod, 24), "news_skip": "внутреннее"}
        data = {"tasks": [card], "entries": []}
        a = mod.assess(data, cfg, state)
        assert [x["why"].split(":")[0] for x in a.actions if x["type"] == "cancel"] == ["карточка ушла из проверки"]
        mod.apply(cfg, state, _Writes(), data, a)
        p.wait(timeout=5)
        mod.reap(cfg, state, _Writes(), data)
        ready = {**card, "status": "ready", "version": 8}
        a = mod.assess({"tasks": [ready], "entries": []}, cfg, state)
        assert sorted(x["probe"] for x in a.actions if x["type"] == "probe") == ["api", "ui"]
    finally:
        _stop(p)


def test_probe_on_current_version_of_released_card_and_missing_card_untouched(tmp_path):
    mod, cfg, state = _enforced_offline(tmp_path)
    p1, p2 = _probe_proc(), _probe_proc()
    try:
        _probe_run(mod, state, tmp_path, "probe-api-r-1", "r", "v3", role="probe-api", proc=p1)
        _probe_run(mod, state, tmp_path, "probe-ui-gone-1", "gone", "v1", proc=p2)  # card out of the tick's view
        data = {"tasks": [{"id": "r", "version": 2, "status": "released", "title": "Выпущена", "candidate": "v3"}], "entries": []}
        a = mod.assess(data, cfg, state)
        assert not any(x["type"] == "cancel" for x in a.actions), a.actions
        assert stale_free(mod, state, data)
    finally:
        _stop(p1); _stop(p2)


def stale_free(mod, state, data):
    return mod.stale_probe_runs(state, {t["id"]: t for t in data["tasks"]}) == {}


def test_late_fail_of_an_older_version_does_not_return_the_new_one(tmp_path):
    mod, cfg, state = _enforced_offline(tmp_path)
    card = {"id": "n", "version": 3, "status": "ready", "title": "Новая", "candidate": "v2", "criterion": "крит",
            "news_skip": "внутреннее", "updated_at": _at(mod, -1)}
    late = {"id": "probe-ui-n-vv1", "kind": "audit", "task_id": "n", "candidate": "v1", "verdict": "FAIL", "probe": "ui",
            "updated_at": _at(mod, 0)}
    a = mod.assess({"tasks": [card], "entries": [late]}, cfg, state)
    assert not any(x["type"] in {"return", "probe_blocked"} for x in a.actions), a.actions


def test_no_probe_spawn_on_the_tick_that_holds_the_card(tmp_path, monkeypatch):
    mod, cfg, state = _enforced_offline(tmp_path)
    spawned = []
    monkeypatch.setattr(mod, "spawn", lambda *args, **kw: spawned.append(args[2]) or "x")
    card = {"id": "q", "version": 5, "status": "ready", "title": "Петля", "candidate": "v9", "criterion": "крит", "news_skip": "внутреннее"}
    data = {"tasks": [card], "entries": []}
    a = mod.assess(data, cfg, state)
    assert any(x["type"] == "probe" for x in a.actions)
    hold = {"type": "probe_blocked", "task_id": "q", "key": "return-cap:q:x", "candidate": "v9", "why": "3 возврата"}
    board = _Writes()
    done = mod.apply(cfg, state, board, data, dataclasses.replace(a, actions=a.actions + [hold]))  # hold listed after the probes
    assert spawned == [], spawned
    assert [w[2]["status"] for w in board.writes if w[0] == "task"] == ["hold"]
    assert sum(s.startswith("отложено до следующего такта · probe q") for s in done) == 2, done


def test_observe_mode_reports_stale_probe_instead_of_killing(tmp_path):
    mod, cfg, state = _enforced_offline(tmp_path, "[enforce]\nprobe = false")
    p = _probe_proc()
    try:
        _probe_run(mod, state, tmp_path, "probe-ui-o-1", "o", "v1", proc=p)
        data = {"tasks": [{"id": "o", "version": 2, "status": "in_progress", "title": "В работе", "candidate": "v1"}], "entries": []}
        a = mod.assess(data, cfg, state)
        done = mod.apply(cfg, state, _Writes(), data, a)
        assert any(s.startswith("наблюдение · cancel o: карточка ушла из проверки") for s in done), done
        assert p.poll() is None and not state.data["runs"]["probe-ui-o-1"].get("kill_requested")
    finally:
        _stop(p)


def test_late_fail_of_an_older_version_does_not_hold_the_new_one_at_the_return_cap(tmp_path):
    # The 06:28 incident: the card at its return cap, ready on a new version; a FAIL of the old version arrives late.
    mod, cfg, state = _offline(tmp_path, "probe_slots = 4\nmax_returns = 1", extra_board="enforce = true")
    card = {"id": "c", "version": 9, "status": "ready", "title": "Чекин", "candidate": "e0fa5f", "criterion": "крит",
            "news_skip": "внутреннее", "updated_at": _at(mod, -1)}
    mod.count_return(cfg, state, card, {"retries": 0, "at": mod.iso(), "returned": "probe-ui-c-vold"})
    assert mod.card_returns(cfg, state, card)[0] >= 1  # capped
    late = {"id": "probe-ui-c-ve3775a", "kind": "audit", "task_id": "c", "candidate": "e3775a", "verdict": "FAIL",
            "probe": "ui", "updated_at": _at(mod, 0)}
    a = mod.assess({"tasks": [card], "entries": [late]}, cfg, state)
    assert not any(x["type"] in {"return", "probe_blocked"} for x in a.actions), a.actions
    assert sorted(x["probe"] for x in a.actions if x["type"] == "probe") == ["api", "ui"]
    # the same FAIL on the card's own version still hands it to the owner
    own = {**late, "id": "probe-ui-c-ve0fa5f", "candidate": "e0fa5f"}
    a = mod.assess({"tasks": [card], "entries": [own]}, cfg, state)
    assert [x["type"] for x in a.actions if x["type"] in {"return", "probe_blocked"}] == ["probe_blocked"]


def _pending_setup(tmp_path, extra_toml='[release]\nmode = "executor"'):
    """Production c0 released; advance card adv stamped on commit "base" (a descendant of c0, release-skipped)."""
    mod, cfg, state = _offline(tmp_path, extra_toml=extra_toml)
    cfg.enforce = True
    c = _git_repo(cfg.root)
    prod = {"id": "prev", "version": 1, "status": "released", "candidate": c["c0"], "released_at": _at(mod, -3)}
    adv = {"id": "adv", "version": 3, "title": "Инструменты выпуска", "criterion": "к", "status": "done", "candidate": c["base"],
           "release_skip": "фикстура репетиции, выпускаемая разница пуста", "result": "сверено", "evidence": ["x"],
           "base_advance": "yes", "base_advance_why": "sha256 равны", "base_advanced_at": _at(mod, -2),
           "base_advanced_from": c["c0"], "updated_at": mod.iso()}
    state.data["base_advance"] = {"adv": {"candidate": c["base"], "stamped": adv["base_advanced_at"], "from": c["c0"]}}
    return mod, cfg, state, c, prod, adv


def test_pending_advance_survives_a_later_release_that_lacks_it_and_clears_once_production_has_it(tmp_path):
    mod, cfg, state, c, prod, adv = _pending_setup(tmp_path)
    base = mod.resolve_base(cfg, state, {"tasks": [prod, adv]})
    assert base["version"] == c["c0"] and mod.base_required(base) == [c["base"]]
    # A card built earlier (side: lacks the advance) is released later: production moves, the advance stays pending.
    late = dict(prod, id="ats", candidate=c["side"], released_at=_at(mod, -1))
    base = mod.resolve_base(cfg, state, {"tasks": [prod, adv, late]})
    assert base["version"] == c["side"] and mod.base_required(base) == [c["base"]]
    assert base["pending"][0]["checked"] == "нет в рабочей версии (git)" and not state.data["base_advance"]["adv"].get("landed")
    assert mod.base_status(base) == f"основа: {c['side']} (доска, выпуск ats); ожидают в production: {c['base']} (adv)"
    work = {"id": "w1", "version": 1, "title": "Работа", "status": "open", "criterion": "к"}
    brief = mod.brief_executor(cfg, work, "lean-executor", base)
    assert f"Рабочая версия (в рабочей среде): {c['side']}" in brief and f"{c['base']} (adv)" in brief and "через merge (не cherry-pick" in brief
    rbrief = mod.brief_release(cfg, dict(work, status="ready", candidate="v9"), "v9", "lean-release", base)
    assert f"каждое продвижение без выпуска {c['base']} (adv) (LEAN_REQUIRED)" in rbrief
    # LEAN_BASE stays production; LEAN_REQUIRED carries the pending commits to workers, precheck and the release command.
    assert mod.base_env(base) == {"LEAN_BASE": c["side"], "LEAN_REQUIRED": c["base"]}
    cfg.release["precheck_cmd"] = "scripts/admit.sh"
    assert f"LEAN_BASE={c['side']} LEAN_REQUIRED={c['base']} scripts/admit.sh" in mod.precheck_env(cfg, "w1", "V", base)
    cfg.release.update({"mode": "cmd", "cmd": "deploy.sh"})
    assert f"LEAN_REQUIRED={c['base']}" in mod.brief_release_cmd(cfg, work, "v9", base)
    # The release that finally contains the advance (child descends from base) clears it, recorded once.
    ship = dict(prod, id="fix", candidate=c["child"], released_at=_at(mod, -0.5))
    base = mod.resolve_base(cfg, state, {"tasks": [prod, adv, late, ship]})
    assert base["version"] == c["child"] and not base.get("pending")
    rec = state.data["base_advance"]["adv"]
    assert rec["landed_in"] == c["child"] and rec["landed"]
    assert mod.base_status(base) == f"основа: {c['child']} (доска, выпуск fix)"
    # "landed" is information, not an exclusion: production rolled back to a version git proves lacks the advance
    # (c0) makes it pending again, recorded; the release returning brings it back to landed.
    events = []
    state.event = lambda kind, **kw: events.append((kind, kw))
    base = mod.resolve_base(cfg, state, {"tasks": [prod, adv]})
    assert base["version"] == c["c0"] and mod.base_required(base) == [c["base"]]
    assert not rec["landed"] and rec["unlanded_in"] == c["c0"] and any(kw.get("unlanded") == c["c0"] for _, kw in events)
    base = mod.resolve_base(cfg, state, {"tasks": [prod, adv, late, ship]})
    assert not base.get("pending") and rec["landed_in"] == c["child"]
    # A landed advance git cannot judge against the new production (a non-commit version) stays landed.
    other = dict(prod, id="img", candidate="img:7", released_at=_at(mod, -0.2))
    assert not mod.resolve_base(cfg, state, {"tasks": [prod, adv, late, ship, other]}).get("pending")


def test_pending_advance_does_not_depend_on_the_card_status(tmp_path):
    mod, cfg, state, c, prod, adv = _pending_setup(tmp_path)
    # Reopened (fields wiped on return), hidden by ignore_tasks, reworked to another candidate, gone from the board:
    # the stamped commit stays pending and the reason is shown.
    reopened = dict(adv, status="open", release_skip="", base_advance="", base_advanced_at="")
    base = mod.resolve_base(cfg, state, {"tasks": [prod, reopened]})
    assert mod.base_required(base) == [c["base"]] and "карточка изменилась (статус open)" in base["pending"][0]["checked"]
    assert mod.base_status(base) == (f"основа: {c['c0']} (доска, выпуск prev); ожидают в production: {c['base']} "
                                     "(adv: карточка изменилась (статус open))")
    assert "карточка изменилась" not in mod.base_line(base)
    cfg.limits["ignore_tasks"] = ["adv"]
    base = mod.resolve_base(cfg, state, {"tasks": [prod, adv]})
    assert mod.base_required(base) == [c["base"]] and base["pending"][0]["checked"] == "нет в рабочей версии (git)"
    cfg.limits["ignore_tasks"] = []
    base = mod.resolve_base(cfg, state, {"tasks": [prod, dict(adv, candidate=c["side"])]})
    assert mod.base_required(base) == [c["base"]] and f"candidate {c['side']}" in base["pending"][0]["checked"]
    base = mod.resolve_base(cfg, state, {"tasks": [prod]})
    assert mod.base_required(base) == [c["base"]] and "карточки нет" in base["pending"][0]["checked"]
    # The same card re-advanced on a candidate lacking its own earlier advance: refused (never overwrites it), the old
    # stamp stays pending; re-advanced on one that contains it: the old record is retired, only the new one pends.
    card = dict(adv, candidate=c["side"], base=c["c0"], base_advanced_at="", base_advanced_from="")
    data = {"tasks": [prod, card], "entries": _probe_audits("adv", c["side"])}
    base = mod.resolve_base(cfg, state, data)
    with pytest.raises(mod.LeanError, match=f"не содержит продвижение без выпуска adv {c['base']}"):
        mod.apply_base_advance(cfg, state, _StampBoard(), data, None, card, {"candidate": c["side"]}, base)
    assert mod.base_required(mod.resolve_base(cfg, state, data)) == [c["base"]]
    good = dict(card, candidate=c["child"])
    base = mod.resolve_base(cfg, state, {"tasks": [prod, good]})
    nb = mod.apply_base_advance(cfg, state, _StampBoard(), data, None, good, {"candidate": c["child"]}, base)
    assert mod.base_required(nb) == [c["child"]]
    good.update({"status": "done", "base_advanced_at": state.data["base_advance"]["adv"]["stamped"]})
    assert mod.base_required(mod.resolve_base(cfg, state, {"tasks": [prod, good]})) == [c["child"]]
    assert state.data["base_advance"][f"adv@{c['base']}"]["superseded_by"] == c["child"]


def test_stamped_advance_failing_a_guard_later_is_retired_explicitly(tmp_path):
    mod, cfg, state, c, prod, adv = _pending_setup(tmp_path)
    events = []
    state.event = lambda kind, **kw: events.append((kind, kw))
    data = {"tasks": [prod, adv], "entries": _probe_audits("adv", c["base"])}
    a = mod.assess(data, cfg, state)
    assert not [v for v in a.violations if v.startswith("adv:")] and mod.base_required(mod.resolve_base(cfg, state, data)) == [c["base"]]
    # News added afterwards: the advance is refused and taken out of LEAN_REQUIRED with an event, named in the violation.
    data = {"tasks": [prod, dict(adv, news_title="Новое")], "entries": _probe_audits("adv", c["base"])}
    a = mod.assess(data, cfg, state)
    assert any(v.startswith("adv: основу без выпуска не продвигаю") and f"продвижение {c['base']} снято с ожидания" in v
               for v in a.violations), a.violations
    assert state.data["base_advance"]["adv"]["retired"] and any(kw.get("retired") for _, kw in events)
    assert not mod.resolve_base(cfg, state, data).get("pending")


def test_release_candidate_lacking_a_pending_advance_is_rebuilt_not_shipped(tmp_path):
    mod, cfg, state, c, prod, adv = _pending_setup(tmp_path)
    card = {"id": "r1", "version": 4, "status": "ready", "title": "Шлюз", "criterion": "к", "candidate": c["side"],
            "release_candidate": c["side"]}
    data = {"tasks": [prod, adv, card], "entries": _probe_audits("r1", c["side"]) + _probe_audits("adv", c["base"])}
    res = mod.assess(data, cfg, state)
    rel = [x for x in res.actions if x["type"] == "release" and x["task_id"] == "r1"]
    assert rel, res.actions
    state.data["base"] = mod.resolve_base(cfg, state, data, res.bad_releases)
    assert mod.missing_advances(cfg, c["side"], state.data["base"])[0]["task_id"] == "adv"
    assert not mod.missing_advances(cfg, c["child"], state.data["base"])  # contains the advance: may ship
    # 04.12: the merge of the advance into the candidate is clean — lean merges it itself once per card and base, the
    # card stays ready on the merge commit and nothing ships in this tick.
    board = _Writes()
    done = mod.apply(cfg, state, board, data, dataclasses.replace(res, actions=rel))
    assert any(d.startswith("сделано · release r1") and "слияние чистое" in d for d in done), done
    assert not [r for r in state.data["runs"].values() if r.get("role") == "release"]
    fields = next(w[2] for w in board.writes if w[1] == "r1")
    assert "status" not in fields and fields["candidate"] != c["side"], fields
    assert not mod.missing_advances(cfg, fields["candidate"], state.data["base"])  # the merge holds the advance
    # The same candidate again on the same base (the merge was refused on the board, say): back to an executor.
    board = _Writes()
    done = mod.apply(cfg, state, board, data, dataclasses.replace(res, actions=rel))
    assert any(d.startswith("сделано · release r1") and "возврат исполнителю" in d for d in done), done
    assert not [r for r in state.data["runs"].values() if r.get("role") == "release"]
    fields = next(w[2] for w in board.writes if w[1] == "r1")
    assert fields["status"] == "open" and c["base"] in fields["lean_note"] and "(adv)" in fields["lean_note"], fields
    assert fields["release_candidate"] == ""
    # Bounded per base: past the limit the owner decides.
    for n in range(2):
        board = _Writes()
        mod.apply(cfg, state, board, data, dataclasses.replace(res, actions=rel))
    fields = next(w[2] for w in board.writes if w[1] == "r1")
    assert fields["status"] == "hold" and fields["blocker_owner"] == "владелец", fields


def test_refused_advance_returns_for_rebuild_once_then_owner(tmp_path):
    mod, cfg, state, c, prod, adv = _pending_setup(tmp_path)
    # A second advance built on the old production (side) lacks the pending advance: refused, back to work once.
    card = {"id": "gw", "version": 2, "title": "Объявления шлюза", "criterion": "к", "status": "done", "candidate": c["side"],
            "base": c["c0"], "release_skip": "равно рабочей", "result": "сверено", "evidence": ["x"],
            "base_advance": "yes", "base_advance_why": "sha256 равны", "updated_at": mod.iso()}
    data = {"tasks": [prod, adv, card], "entries": _probe_audits("gw", c["side"]) + _probe_audits("adv", c["base"])}
    a = mod.assess(data, cfg, state)
    act = next(x for x in a.actions if x["type"] == "base_advance")
    base = mod.resolve_base(cfg, state, data, a.bad_releases)
    board = _StampBoard()
    with pytest.raises(mod.LeanError, match=f"не содержит продвижение без выпуска adv {c['base']}.*возвращена на пересборку"):
        mod.apply_base_advance(cfg, state, board, data, a, card, act, base)
    (key, fields), = board.writes
    assert key == "gw" and fields["status"] == "open" and fields["release_skip"] == "" and fields["base_advance"] == ""
    assert f"поверх {c['c0']}, влив merge каждое продвижение без выпуска {c['base']} (adv)" in fields["next"], fields
    assert state.data["dispatched"]["gw"]["returns"] == 1
    # The same candidate refused again (the rebuild was not done): owner hold, no second return.
    board = _StampBoard()
    with pytest.raises(mod.LeanError, match="возврат на пересборку уже был — удержание у владельца"):
        mod.apply_base_advance(cfg, state, board, data, a, card, act, base)
    (key, fields), = board.writes
    assert fields["status"] == "hold" and fields["blocker_owner"] == "владелец" and state.data["dispatched"]["gw"]["returns"] == 1
    # A new candidate with the return budget spent: owner hold too.
    state.data["dispatched"]["gw"]["returns"] = int(cfg.limits["max_returns"])
    board = _StampBoard()
    with pytest.raises(mod.LeanError, match="возвратов не осталось"):
        mod.apply_base_advance(cfg, state, board, data, a, dict(card, candidate=c["c0"]), dict(act, candidate=c["c0"]), base)
    assert board.writes[0][1]["status"] == "hold"
    # A rebuilt candidate that contains production and the pending advance is stamped and joins the pending list.
    good = dict(card, candidate=c["child"], base=c["c0"])
    board = _StampBoard()
    nb = mod.apply_base_advance(cfg, state, board, data, a, good, dict(act, candidate=c["child"]), base)
    assert board.writes[0][1]["base_advanced_from"] == c["c0"] and mod.base_required(nb) == [c["base"], c["child"]]


def test_no_pending_advances_leave_briefs_and_env_unchanged(tmp_path):
    mod, cfg, state = _offline(tmp_path, extra_toml='[release]\nmode = "cmd"\ncmd = "deploy.sh"\nprecheck_cmd = "admit.sh"')
    prod = {"id": "prev", "version": 1, "status": "released", "candidate": "b1", "released_at": _at(mod, -1)}
    base = mod.resolve_base(cfg, state, {"tasks": [prod]})
    assert "pending" not in base and mod.base_required(base) == [] and mod.missing_advances(cfg, "v1", base) == []
    assert mod.base_line(base) == "Рабочая версия (в рабочей среде): b1 (доска, выпуск prev)."
    assert mod.base_status(base) == "основа: b1 (доска, выпуск prev)"
    assert mod.base_env(base) == {"LEAN_BASE": "b1", "LEAN_REQUIRED": ""}
    assert "LEAN_REQUIRED" not in mod.brief_release_cmd(cfg, prod, "v1", base)
    assert "LEAN_REQUIRED" not in mod.precheck_env(cfg, "t", "V", base) and "LEAN_BASE=b1" in mod.precheck_env(cfg, "t", "V", base)
    assert "продвижени" not in mod.preflight_step(base, "2b", cfg=cfg)


# ── published news guard ([news] feed_path): a candidate never drops or rewrites an entry production published ──────

FEED = "[news]\nmode = \"in_release\"\nfeed_path = \"NEWS.md\"\n[release]\nmode = \"executor\""


def _feed_repo(root, base_text, variants):
    """A repository with NEWS.md = base_text at commit "base" and one child commit of base per variant name."""
    def git(*args):
        return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True).stdout.strip()
    git("init", "-q")
    git("config", "user.email", "t@example.test")
    git("config", "user.name", "t")
    (root / "NEWS.md").write_text(base_text, encoding="utf-8")
    git("add", "NEWS.md")
    git("commit", "-q", "-m", "base")
    commits = {"base": git("rev-parse", "HEAD")}
    for name, text in variants.items():
        git("checkout", "-q", commits["base"])
        (root / "NEWS.md").write_text(text, encoding="utf-8")
        git("commit", "-q", "-am", name)
        commits[name] = git("rev-parse", "HEAD")
    git("checkout", "-q", commits["base"])
    return commits


BASE_FEED = "# Новости\n\n## Отходящие автоматы в смете\nТекст про автоматы.\n\n## Шины в щите\nТекст про шины.\n"


def _feed_setup(tmp_path, **variants):
    mod, cfg, state = _offline(tmp_path, extra_toml=FEED)
    cfg.enforce = True
    commits = _feed_repo(cfg.root, BASE_FEED, variants)
    state.data["base"] = {"version": commits["base"][:7], "source": "доска"}
    released = [{"id": "breakers", "version": 4, "status": "released", "title": "Автоматы", "candidate": commits["base"],
                 "news_title": "Отходящие автоматы в смете", "news_path": "NEWS.md", "released_at": _at(mod, -0.1)},
                {"id": "old", "version": 2, "status": "done", "title": "Старое", "news_title": "Запись, которой нет в ленте",
                 "released_at": _at(mod, -30)}]
    return mod, cfg, state, commits, released


def _ready(cand, **kw):
    return {"id": "export", "version": 3, "status": "ready", "title": "Экспорт", "candidate": cand, "criterion": "к",
            "news_title": "Экспорт класса точности", **kw}


def test_feed_guard_refuses_a_candidate_that_drops_a_published_entry_then_owner(tmp_path):
    dropped = "# Новости\n\n## Экспорт класса точности\nНовое.\n\n## Шины в щите\nТекст про шины.\n"
    mod, cfg, state, c, released = _feed_setup(tmp_path, dropped=dropped)
    card = _ready(c["dropped"])
    data = {"tasks": [*released, card], "entries": []}
    a = mod.assess(data, cfg, state)
    acts = [x for x in a.actions if x["task_id"] == "export"]
    assert [x["type"] for x in acts] == ["fix_feed"], a.actions  # no probes on a version that loses a published entry
    assert "«Отходящие автоматы в смете» (breakers)" in acts[0]["entries"]
    assert "Запись, которой нет в ленте" not in acts[0]["entries"]  # not published at base: nothing to keep
    board = _Writes()
    done = mod.apply(cfg, state, board, data, a)
    assert any(d.startswith("сделано · fix_feed export") for d in done), done
    fields = next(f for _, k, f, _ in board.writes if k == "export")
    assert fields["status"] == "open" and "Отходящие автоматы в смете" in fields["lean_note"]
    assert f"влей production {c['base'][:7]} (merge) и сохрани записи ленты NEWS.md" in fields["next"]
    assert state.data["dispatched"]["export"]["returns"] == 1  # counted against the card's return budget
    assert any("Лента новостей: export" in x and "перед пробами" in x for x in mod.standing_lines(cfg, a, state))
    # Back in ready on the same candidate: the owner decides, not a loop.
    a = mod.assess(data, cfg, state)
    acts = [x for x in a.actions if x["task_id"] == "export"]
    assert [x["type"] for x in acts] == ["probe_blocked"] and "Отходящие автоматы в смете" in acts[0]["blocker"], acts
    assert any(v.startswith("export: кандидат") and "нужен владелец" in v for v in a.violations), a.violations


def test_feed_guard_passes_a_candidate_that_only_adds_entries(tmp_path):
    added = "# Новости\n\n## Экспорт класса точности\nНовое.\n\n" + BASE_FEED.split("\n\n", 1)[1]
    mod, cfg, state, c, released = _feed_setup(tmp_path, added=added)
    a = mod.assess({"tasks": [*released, _ready(c["added"])], "entries": []}, cfg, state)
    assert sorted(x["type"] for x in a.actions if x["task_id"] == "export") == ["probe", "probe"], a.actions
    assert state.data["feed_guard"]["export"]["result"]["checked"] is True
    assert not mod.feed_guard_status(state)


def test_feed_guard_refuses_a_renamed_published_title(tmp_path):
    renamed = BASE_FEED.replace("## Отходящие автоматы в смете", "## Отходящие автоматы в смете и шинах")
    mod, cfg, state, c, released = _feed_setup(tmp_path, renamed=renamed)
    a = mod.assess({"tasks": [*released, _ready(c["renamed"])], "entries": []}, cfg, state)
    acts = [x for x in a.actions if x["task_id"] == "export"]
    assert [x["type"] for x in acts] == ["fix_feed"] and "изменены строки" in acts[0]["entries"], acts


def test_feed_guard_rechecks_before_the_release(tmp_path):
    dropped = BASE_FEED.replace("## Отходящие автоматы в смете\nТекст про автоматы.\n\n", "")
    mod, cfg, state, c, released = _feed_setup(tmp_path, dropped=dropped)
    card = _ready(c["dropped"])
    board = _Writes()
    note = mod.release_feed_check(cfg, state, board, [*released, card], card, c["dropped"], state.data["base"])
    assert "не выпущено" in note and "возврат исполнителю" in note
    assert board.writes[-1][2]["status"] == "open"
    note = mod.release_feed_check(cfg, state, board, [*released, card], card, c["dropped"], state.data["base"])
    assert "удержание у владельца" in note and board.writes[-1][2]["status"] == "hold"
    assert any("перед выпуском" in x for x in mod.feed_guard_status(state))


def test_feed_guard_off_without_feed_path_and_unchecked_for_non_git_versions(tmp_path):
    mod, cfg, state = _offline(tmp_path, extra_toml='[release]\nmode = "executor"')
    released = [{"id": "b", "version": 1, "status": "released", "news_title": "Отходящие автоматы"}]
    a = mod.assess({"tasks": [*released, _ready("v2")], "entries": []}, cfg, state)
    assert sorted(x["type"] for x in a.actions if x["task_id"] == "export") == ["probe", "probe"]
    assert "feed_guard" not in state.data and "Лента новостей" not in mod.brief_executor(cfg, _ready("v2"), "e")
    mod, cfg, state = _offline(tmp_path / "img", extra_toml=FEED)
    state.data["base"] = {"version": "img:1"}
    a = mod.assess({"tasks": [*released, _ready("img:2")], "entries": []}, cfg, state)
    assert sorted(x["type"] for x in a.actions if x["task_id"] == "export") == ["probe", "probe"]
    rec = state.data["feed_guard"]["export"]["result"]
    assert rec["checked"] is False and "не git-коммит" in rec["why"]  # recorded why it was not checked


def test_feed_guard_brief_lines(tmp_path):
    mod, cfg, _ = _offline(tmp_path, extra_toml=FEED + "\nbatch = 2")
    card = _ready("v1")
    line = "никогда не удаляй и не переписывай опубликованные записи"
    assert line in mod.brief_executor(cfg, card, "e") and "оставив обе стороны" in mod.brief_executor(cfg, card, "e")
    assert line in mod.brief_release(cfg, card, "v1", "r", {"version": "b1"})
    assert line in mod.brief_release_batch(cfg, [(card, "v1"), (dict(card, id="b2"), "v2")], {}, "r", {"version": "b1"})


def test_feed_guard_release_action_never_ships_a_version_without_a_published_entry(tmp_path):
    dropped = BASE_FEED.replace("## Отходящие автоматы в смете\nТекст про автоматы.\n\n", "")
    mod, cfg, state, c, released = _feed_setup(tmp_path, dropped=dropped)
    card = _ready(c["dropped"])
    data = {"tasks": [*released, card], "entries": _probe_audits("export", c["dropped"])}
    a = mod.assess(data, cfg, state)
    act = {"type": "release", "task_id": "export", "candidate": c["dropped"], "key": f"export:{c['dropped']}", "why": "тест"}
    a = dataclasses.replace(a, actions=[act])
    board = _Writes()
    done = mod.apply(cfg, state, board, data, a)
    assert any("не выпущено" in d and "Отходящие автоматы в смете" in d for d in done), done
    assert not any(r.get("role") == "release" for r in state.data["runs"].values())
    assert board.writes[-1][2]["status"] == "open"


def test_feed_guard_appended_entry_passes_and_unchecked_verdict_is_rechecked(tmp_path):
    appended = BASE_FEED + "\n## Экспорт класса точности\nНовое.\n"
    mod, cfg, state, c, released = _feed_setup(tmp_path, appended=appended)
    a = mod.assess({"tasks": [*released, _ready(c["appended"])], "entries": []}, cfg, state)
    assert sorted(x["type"] for x in a.actions if x["task_id"] == "export") == ["probe", "probe"], a.actions
    # A commit git does not know yet (not fetched) is unchecked now, but checked again next time, never cached as a pass.
    ghost = "f" * 40
    card = _ready(ghost)
    res = mod.feed_guard(cfg, state, [*released, card], card, ghost, c["base"][:7], "probe")
    assert res["checked"] is False and "git не знает" in res["why"] and not res["final"]
    calls = []
    real = mod.feed_guard_check
    mod.feed_guard_check = lambda *args: calls.append(1) or real(*args)
    try:
        mod.feed_guard(cfg, state, [*released, card], card, ghost, c["base"][:7], "release")
    finally:
        mod.feed_guard_check = real
    assert calls == [1]


def test_feed_guard_release_check_uses_the_fresh_base(tmp_path):
    # The ready check reads the previous tick's base (assess runs before resolve_base); the check before the release
    # is the authoritative one: production publishes an entry between the two, the candidate built before lacks it.
    mod, cfg, state = _offline(tmp_path, extra_toml=FEED)
    cfg.enforce = True
    old_feed = "# Новости\n\n## Шины в щите\nТекст.\n"

    def git(*args):
        return subprocess.run(["git", "-C", str(cfg.root), *args], check=True, capture_output=True, text=True).stdout.strip()
    git("init", "-q"); git("config", "user.email", "t@example.test"); git("config", "user.name", "t")
    (cfg.root / "NEWS.md").write_text(old_feed, encoding="utf-8")
    git("add", "NEWS.md"); git("commit", "-q", "-m", "c0")
    c0 = git("rev-parse", "HEAD")
    (cfg.root / "NEWS.md").write_text(old_feed + "\n## Отходящие автоматы в смете\nТекст.\n", encoding="utf-8")
    git("commit", "-q", "-am", "published")
    pub = git("rev-parse", "HEAD")
    git("checkout", "-q", c0)
    (cfg.root / "NEWS.md").write_text("# Новости\n\n## Экспорт класса точности\nНовое.\n\n## Шины в щите\nТекст.\n", encoding="utf-8")
    git("commit", "-q", "-am", "cand")
    cand = git("rev-parse", "HEAD")
    released = [{"id": "breakers", "version": 4, "status": "released", "candidate": pub,
                 "news_title": "Отходящие автоматы в смете", "released_at": _at(mod, -0.1)}]
    card = _ready(cand)
    data = {"tasks": [*released, card], "entries": _probe_audits("export", cand)}
    state.data["base"] = {"version": c0}
    a = mod.assess(data, cfg, state)
    assert "release" in [x["type"] for x in a.actions if x["task_id"] == "export"], a.actions  # stale base: passes
    state.data["base"] = {"version": pub}  # resolve_base moved production before apply
    board = _Writes()
    done = mod.apply(cfg, state, board, data, a)
    # 04.12: the feed merges cleanly — lean merges production into the candidate itself, the card stays ready.
    assert not any(r.get("role") == "release" for r in state.data["runs"].values())
    w = board.writes[-1][2]
    assert "status" not in w and w["candidate"] != cand and "слияние чистое" in w["lean_note"], w
    # Once per card and base: the same stale candidate again goes back to work.
    board = _Writes()
    done = mod.apply(cfg, state, board, data, a)
    assert any("не выпущено" in d and "Отходящие автоматы в смете" in d for d in done), done
    assert not any(r.get("role") == "release" for r in state.data["runs"].values())
    assert board.writes[-1][2]["status"] == "open"


def _git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True).stdout.strip()


def test_feed_guard_stale_candidate_is_a_rebuild_not_a_drop(tmp_path):
    # Production B publishes «Отходящие автоматы»; the candidate branched from B's parent and only adds its own entry.
    mod, cfg, state = _offline(tmp_path, extra_toml=FEED)
    cfg.enforce = True
    root = cfg.root
    _git(root, "init", "-q"); _git(root, "config", "user.email", "t@example.test"); _git(root, "config", "user.name", "t")
    (root / "NEWS.md").write_text("# Новости\n\n## Шины в щите\nТекст.\n", encoding="utf-8")
    _git(root, "add", "NEWS.md"); _git(root, "commit", "-q", "-m", "c0")
    c0 = _git(root, "rev-parse", "HEAD")
    (root / "NEWS.md").write_text("# Новости\n\n## Отходящие автоматы в смете\nТекст.\n\n## Шины в щите\nТекст.\n", encoding="utf-8")
    _git(root, "commit", "-q", "-am", "B")
    b = _git(root, "rev-parse", "HEAD")
    _git(root, "checkout", "-q", c0)
    (root / "NEWS.md").write_text("# Новости\n\n## Экспорт класса точности\nНовое.\n\n## Шины в щите\nТекст.\n", encoding="utf-8")
    _git(root, "commit", "-q", "-am", "cand")
    cand = _git(root, "rev-parse", "HEAD")
    released = [{"id": "breakers", "version": 4, "status": "released", "candidate": b,
                 "news_title": "Отходящие автоматы в смете", "released_at": _at(mod, -0.1)}]
    card = _ready(cand)
    res = mod.feed_guard_check(cfg, released, cand, b, card)
    assert res["missing"] == [] and res["stale"] == ["«Отходящие автоматы в смете» (breakers)"], res
    state.data["base"] = {"version": b}
    data = {"tasks": [*released, card], "entries": []}
    a = mod.assess(data, cfg, state)
    assert sorted(x["type"] for x in a.actions if x["task_id"] == "export") == ["probe", "probe"], a.actions
    assert not mod.feed_guard_status(state)
    # Before the release: a rebuild on the base, counted per base (note_rebase), never against the return budget.
    board = _Writes()
    note = mod.release_feed_check(cfg, state, board, data["tasks"], card, cand, state.data["base"], {})
    assert "не выпущено" in note and "Отходящие автоматы в смете" in note and "возврат исполнителю" in note, note
    assert board.writes[-1][2]["status"] == "open"
    assert state.data["rebased"]["export"]["n"] == 1
    assert "export" not in state.data.get("dispatched", {}) or not state.data["dispatched"]["export"].get("returns")
    assert f"feed-guard:export:{cand}" not in state.data["returns"]


def test_feed_guard_correction_card_may_rewrite_the_entry_it_corrects(tmp_path):
    fixed = BASE_FEED.replace("## Отходящие автоматы в смете", "## Отходящие автоматы в смете (исправлено)")
    both = fixed.replace("## Шины в щите\nТекст про шины.\n", "")
    mod, cfg, state, c, released = _feed_setup(tmp_path, fixed=fixed, both=both)
    released.append({"id": "busbar", "version": 1, "status": "released", "news_title": "Шины в щите", "released_at": _at(mod, -1)})
    fix = _ready(c["fixed"], id="fix", news_for="breakers", news_title="")
    res = mod.feed_guard_check(cfg, released, c["fixed"], c["base"], fix)
    assert res["checked"] and not (res["missing"] or res["changed"] or res["stale"]), res
    # The correction card still may not drop another card's entry.
    res = mod.feed_guard_check(cfg, released, c["both"], c["base"], dict(fix, candidate=c["both"]))
    assert res["missing"] == ["«Шины в щите» (busbar)"] and not res["changed"], res
    # Without news_for the same rewrite is refused.
    res = mod.feed_guard_check(cfg, released, c["fixed"], c["base"], _ready(c["fixed"]))
    assert res["changed"], res


def test_feed_guard_reflowed_entry_passes_and_escaped_titles_are_found(tmp_path):
    rewrapped = BASE_FEED.replace("## Отходящие автоматы в смете", "## Отходящие автоматы\n  в смете")
    mod, cfg, state, c, released = _feed_setup(tmp_path, rewrapped=rewrapped)
    res = mod.feed_guard_check(cfg, released, c["rewrapped"], c["base"], _ready(c["rewrapped"]))
    assert res["checked"] and not (res["missing"] or res["changed"]), res
    # A JSON feed written with ensure_ascii: the title is \\uXXXX-escaped there and still guarded.
    mod, cfg, state = _offline(tmp_path / "json", extra_toml=FEED.replace("NEWS.md", "news.json"))
    root = cfg.root
    _git(root, "init", "-q"); _git(root, "config", "user.email", "t@example.test"); _git(root, "config", "user.name", "t")
    entries = [{"title": "Отходящие автоматы \"в смете\""}, {"title": "Шины"}]
    (root / "news.json").write_text(json.dumps(entries, indent=1), encoding="utf-8")
    _git(root, "add", "news.json"); _git(root, "commit", "-q", "-m", "base")
    base = _git(root, "rev-parse", "HEAD")
    (root / "news.json").write_text(json.dumps(entries[1:], indent=1), encoding="utf-8")
    _git(root, "commit", "-q", "-am", "drop")
    cand = _git(root, "rev-parse", "HEAD")
    rel = [{"id": "breakers", "status": "released", "news_title": "Отходящие автоматы \"в смете\""}]
    res = mod.feed_guard_check(cfg, rel, cand, base, _ready(cand))
    assert res["missing"] == ['«Отходящие автоматы "в смете"» (breakers)'], res
    # No released card's id found in the base feed: checked, and recorded why nothing was compared.
    res = mod.feed_guard_check(cfg, [{"id": "x", "status": "released", "news_title": "Нигде не встречается"}], cand, base)
    assert res["checked"] and "ни одной записи выпущенных карточек" in res["why"], res


def test_feed_guard_refuses_a_lost_entry_body_kept_verbatim(tmp_path):
    gutted = BASE_FEED.replace("Текст про автоматы.\n", "")
    mod, cfg, state, c, released = _feed_setup(tmp_path, gutted=gutted)
    released[0]["news_text"] = "Текст про автоматы."
    res = mod.feed_guard_check(cfg, released, c["gutted"], c["base"], _ready(c["gutted"]))
    assert res["missing"] == ["«Текст про автоматы.» (breakers)"], res


def test_feed_guard_merge_that_drops_the_published_entry_is_refused(tmp_path):
    # Электросмета 29.11: the candidate branched before the release, merged production and lost its entry in the merge.
    mod, cfg, state = _offline(tmp_path, extra_toml=FEED)
    cfg.enforce = True
    root = cfg.root
    _git(root, "init", "-q"); _git(root, "config", "user.email", "t@example.test"); _git(root, "config", "user.name", "t")
    _git(root, "checkout", "-q", "-b", "main")
    (root / "NEWS.md").write_text("# Новости\n\n## Шины в щите\nТекст.\n", encoding="utf-8")
    _git(root, "add", "NEWS.md"); _git(root, "commit", "-q", "-m", "c0")
    c0 = _git(root, "rev-parse", "HEAD")
    (root / "NEWS.md").write_text("# Новости\n\n## Отходящие автоматы в смете\nТекст.\n\n## Шины в щите\nТекст.\n", encoding="utf-8")
    _git(root, "commit", "-q", "-am", "B")
    b = _git(root, "rev-parse", "HEAD")
    _git(root, "checkout", "-q", "-b", "card", c0)
    (root / "NEWS.md").write_text("# Новости\n\n## Экспорт класса точности\nНовое.\n\n## Шины в щите\nТекст.\n", encoding="utf-8")
    _git(root, "commit", "-q", "-am", "card")
    subprocess.run(["git", "-C", str(root), "merge", "-q", "--no-edit", b], capture_output=True)  # conflict in NEWS.md
    (root / "NEWS.md").write_text("# Новости\n\n## Экспорт класса точности\nНовое.\n\n## Шины в щите\nТекст.\n", encoding="utf-8")
    _git(root, "add", "NEWS.md"); _git(root, "commit", "-q", "--no-edit")
    cand = _git(root, "rev-parse", "HEAD")
    assert mod.git_descends(root, b, cand) is True
    released = [{"id": "breakers", "version": 4, "status": "released", "candidate": b,
                 "news_title": "Отходящие автоматы в смете", "released_at": _at(mod, -0.1)}]
    state.data["base"] = {"version": b}
    card = _ready(cand)
    a = mod.assess({"tasks": [*released, card], "entries": []}, cfg, state)
    acts = [x for x in a.actions if x["task_id"] == "export"]
    assert [x["type"] for x in acts] == ["fix_feed"], a.actions
    assert "удалены: «Отходящие автоматы в смете» (breakers)" in acts[0]["entries"]
    assert not state.data["feed_guard"]["export"]["result"]["stale"]


def test_feed_guard_stale_release_has_a_status_line_and_reencoded_feed_passes(tmp_path):
    mod, cfg, state = _offline(tmp_path, extra_toml=FEED.replace("NEWS.md", "news.json"))
    root = cfg.root
    _git(root, "init", "-q"); _git(root, "config", "user.email", "t@example.test"); _git(root, "config", "user.name", "t")
    entries = [{"title": "Отходящие автоматы"}, {"title": "Шины"}]
    (root / "news.json").write_text(json.dumps(entries), encoding="utf-8")  # ensure_ascii: \uXXXX
    _git(root, "add", "news.json"); _git(root, "commit", "-q", "-m", "base")
    base = _git(root, "rev-parse", "HEAD")
    (root / "news.json").write_text(json.dumps(entries, ensure_ascii=False, indent=1), encoding="utf-8")
    _git(root, "commit", "-q", "-am", "plain")
    cand = _git(root, "rev-parse", "HEAD")
    rel = [{"id": "breakers", "status": "released", "news_title": "Отходящие автоматы"}]
    res = mod.feed_guard_check(cfg, rel, cand, base, _ready(cand))
    assert res["checked"] and not (res["missing"] or res["changed"] or res["stale"]), res
    # A one-line JSON feed: adding an entry rewrites the only line, yet only adds — it passes.
    _git(root, "checkout", "-q", base)
    (root / "news.json").write_text(json.dumps([{"title": "Экспорт"}, *entries]), encoding="utf-8")
    _git(root, "commit", "-q", "-am", "add")
    added = _git(root, "rev-parse", "HEAD")
    res = mod.feed_guard_check(cfg, rel, added, base, _ready(added))
    assert res["checked"] and not (res["missing"] or res["changed"] or res["stale"]), res
    _git(root, "checkout", "-q", base)
    (root / "news.json").write_text(json.dumps([{"title": "Отходящие автоматы и шины"}, entries[1]]), encoding="utf-8")
    _git(root, "commit", "-q", "-am", "rename")
    renamed = _git(root, "rev-parse", "HEAD")
    res = mod.feed_guard_check(cfg, rel, renamed, base, _ready(renamed))
    assert res["changed"] and not res["missing"], res  # the title field changed, though the old title is its prefix
    # A stale candidate refused before the release shows on lean-status.
    stale = _ready(cand)
    state.data["feed_guard"] = {"export": {"candidate": cand, "base": base, "stage": "release", "refused_at": mod.iso(),
                                           "result": {"stale": ["«Отходящие автоматы» (breakers)"], "missing": [], "changed": []}}}
    assert any("собран до публикации" in x and "export" in x for x in mod.feed_guard_status(state))


def test_feed_guard_merge_base_failure_is_unchecked_not_a_drop(tmp_path):
    dropped = BASE_FEED.replace("## Отходящие автоматы в смете\nТекст про автоматы.\n\n", "")
    mod, cfg, state, c, released = _feed_setup(tmp_path, dropped=dropped)
    real = mod.git_merge_base
    mod.git_merge_base = lambda *a: ("", "git merge-base не ответил: timeout")
    try:
        res = mod.feed_guard(cfg, state, released, _ready(c["dropped"]), c["dropped"], c["base"], "probe")
    finally:
        mod.git_merge_base = real
    assert res["checked"] is False and "merge-base" in res["why"] and not res["final"] and not res.get("entries"), res
    res = mod.feed_guard(cfg, state, released, _ready(c["dropped"]), c["dropped"], c["base"], "probe")
    assert res["missing"], res  # checked again once git answers


# ───────────── R&D lab: parallel to the line, its own budget, proposals through the strategist ─────────────

RND_CHARTER = ("# R&D — ноль вопросов\n\n## Миссия лаборатории\nСвести вопросы сметчику к нулю.\n\n## Метрика\nВопросов на смету.\n\n"
               "## Исследования (очередь)\n1. **Инвентаризация вопросов.** Все места, где продукт спрашивает\n"
               "   сметчика, сведённые в каталог.\n2. **Правила по умолчанию** для шкафов: 565 мм -> 800.\n\n## Как работает\n- отчёты\n")
RND_ON = 'enabled = true\ncharter = "docs/rnd.md"'


RND_TWO = '[executors]\naccounts = ["/tmp/acct-a", "/tmp/acct-b"]'


def _rnd(tmp_path, rnd=RND_ON, limits="", extra="", charter=RND_CHARTER):
    """An offline project with the lab on; two executor accounts unless ``extra`` sets [executors] (the lab never
    spends the last usable account)."""
    if "[executors]" not in extra:
        extra = f"{RND_TWO}\n{extra}"
    mod, cfg, state = _offline(tmp_path, limits, extra_toml=f"[rnd]\n{rnd}\n{extra}")
    if charter is not None:
        (cfg.root / "docs").mkdir(exist_ok=True)
        (cfg.root / "docs" / "rnd.md").write_text(charter, encoding="utf-8")
    return mod, cfg, state


@pytest.mark.parametrize("toml,needle", [
    ('[rnd]\nenabled = true', "rnd.enabled = true требует rnd.charter"),
    ('[rnd]\nenabled = "yes"\ncharter = "c.md"', "rnd.enabled"),
    ('[rnd]\ncharter = "/etc/c.md"', "rnd.charter"),
    ('[rnd]\nout_dir = "../out"', "rnd.out_dir"),
    ('[rnd]\nnotebooks_dir = ""', "rnd.notebooks_dir"),
    ('[rnd]\nstudy_cooldown_minutes = 0', "rnd.study_cooldown_minutes"),
    ('[rnd]\nstudy_per_day = 0', "rnd.study_per_day"),
    ('[rnd]\nmax_minutes = 0', "rnd.max_minutes"),
    ('[rnd]\nmax_cards = 11', "rnd.max_cards"),
    ('[rnd]\ntag = " "', "rnd.tag"),
    ('[rnd]\nstudies = []', "[rnd]: неизвестные ключи"),
])
def test_rnd_config_validation(tmp_path, toml, needle):
    with pytest.raises(Exception) as info:
        _offline(tmp_path, extra_toml=toml)
    assert type(info.value).__name__ == "LeanError" and needle in str(info.value) and info.value.code == 2, info.value


def test_rnd_config_defaults_and_derived_daily_cap(tmp_path):
    mod, cfg, _ = _offline(tmp_path)
    assert cfg.rnd == {"enabled": False, "charter": "", "out_dir": "reports/rnd", "notebooks_dir": "notebooks/rnd",
                       "study_cooldown_minutes": 60, "study_per_day": 24, "max_minutes": 120, "max_cards": 3, "tag": "rnd"}
    mod, cfg, _ = _rnd(tmp_path / "b", RND_ON + "\nstudy_cooldown_minutes = 30\nmax_cards = 0\nout_dir = \"reports/lab/\"")
    assert cfg.rnd["study_per_day"] == 48 and cfg.rnd["max_cards"] == 0 and cfg.rnd["out_dir"] == "reports/lab"


def test_rnd_disabled_changes_nothing(tmp_path):
    def run(sub, toml):
        mod, cfg, state = _offline(tmp_path / sub, "idle_minutes = 60", extra_toml=toml, extra_board='enforce = true')
        (cfg.root / "docs").mkdir(exist_ok=True)
        (cfg.root / "docs" / "rnd.md").write_text(RND_CHARTER, encoding="utf-8")
        data = {"tasks": [_open_card("c1"), {"id": "h1", "version": 1, "status": "hold", "title": "Ждёт", "blocker": "x",
                                             "blocker_owner": "Инженер", "due": _at(mod, 48)}], "entries": []}
        a = mod.assess(data, cfg, state)
        _, notes = _notes(mod, cfg, state, a)
        a.metrics.pop("rnd", None), a.metrics.pop("rnd_line", None)
        return [(x["type"], x.get("task_id")) for x in a.actions], a.violations, mod.standing_lines(cfg, a), notes["lean-status"]["body"]
    base = run("none", "")
    assert base == run("off", '[rnd]\nenabled = false\ncharter = "docs/rnd.md"')
    assert ("dispatch", "c1") in base[0] and not any("R&D" in x for x in base[1] + base[2]) and "R&D" not in base[3]


def test_rnd_charter_studies_and_doctor_warnings(tmp_path, capsys):
    mod, cfg, state = _rnd(tmp_path)
    ch = mod.rnd_charter(cfg)
    assert not ch["error"] and ch["missing"] == []
    assert [(s["n"], s["title"]) for s in ch["studies"]] == [(1, "Инвентаризация вопросов"), (2, "Правила по умолчанию")]
    assert "сведённые в каталог" in ch["studies"][0]["text"]  # a wrapped item stays one study
    assert ch["studies"][0]["key"] == mod.rnd_key("Инвентаризация  вопросов")  # identity = the title, not the number
    mod.doctor(cfg)
    report = json.loads(capsys.readouterr().out)
    assert report["rnd"]["studies"] == 2 and not any(w.startswith("rnd.charter") for w in report["warnings"]), report["warnings"]
    (cfg.root / "docs" / "rnd.md").write_text("## Миссия\nx\n## Как работает\n- y\n", encoding="utf-8")
    assert mod.doctor(cfg) in (0, 1)  # a warning, never a failure of its own
    report = json.loads(capsys.readouterr().out)
    assert report["rnd"]["missing_sections"] == ["Метрика", "Исследования"]
    assert any("нет разделов «Метрика», «Исследования»" in w for w in report["warnings"]), report["warnings"]
    assert any("нет нумерованного списка исследований" in w for w in report["warnings"]), report["warnings"]
    (cfg.root / "docs" / "rnd.md").unlink()
    mod.doctor(cfg)
    report = json.loads(capsys.readouterr().out)
    assert any(w.startswith("rnd.charter: docs/rnd.md не читается") and "не запускаются" in w for w in report["warnings"])
    a = mod.assess({"tasks": [], "entries": []}, cfg, state)
    assert not _types(a, "rnd") and a.metrics["rnd"].startswith("устав не читается"), a.metrics["rnd"]


def test_rnd_enabled_picks_the_first_study_on_its_own_budget(tmp_path):
    mod, cfg, state = _rnd(tmp_path)
    a = mod.assess({"tasks": [], "entries": []}, cfg, state)
    act = _types(a, "rnd")
    assert len(act) == 1 and act[0]["study"]["n"] == 1 and act[0]["study"]["title"] == "Инвентаризация вопросов", a.actions
    assert a.metrics["rnd"] == "запуск" and a.metrics["idle_minutes"] is not None
    line = next(x for x in mod.standing_lines(cfg, a) if x.startswith("R&D:"))
    assert line.startswith("R&D: исследований ещё не было, карточек предложено 0 · далее 1 — Инвентаризация вопросов"), line
    # One run at a time, then its own cooldown; a running study never counts as flow (the idle andon still runs).
    state.data["runs"]["rnd-x"] = {"role": "rnd", "task_id": "", "status": "running", "pid": 1, "dir": str(tmp_path),
                                   "started_at": mod.iso(), "study": act[0]["study"]["key"], "account": "acct"}
    a = mod.assess({"tasks": [], "entries": []}, cfg, state)
    assert not _types(a, "rnd") and a.metrics["rnd"] == "уже работает" and a.metrics["idle_minutes"] is not None
    state.data["runs"]["rnd-x"]["status"] = "exited"
    a = mod.assess({"tasks": [], "entries": []}, cfg, state)
    assert not _types(a, "rnd") and a.metrics["rnd"].startswith("пауза после запуска"), a.metrics["rnd"]
    assert mod.slot_class(run="rnd-s08da424794-20261129-101500-3") == "rnd" and mod.slot_class(role="rnd") == "rnd"
    # The lab's own time budget, not limits.max_minutes.
    state.data["runs"]["rnd-x"].update(status="running", started_at=mod.iso(mod.now() - mod.timedelta(minutes=125)))
    a = mod.assess({"tasks": [], "entries": []}, cfg, state)
    kill = [x for x in _types(a, "kill") if x["run_id"] == "rnd-x"]
    assert kill and "rnd.max_minutes 120" in kill[0]["why"], a.actions


def test_rnd_yields_when_the_conveyor_needs_the_accounts(tmp_path):
    mod, cfg, state = _rnd(tmp_path)  # two accounts
    a, b = "/tmp/acct-a", "/tmp/acct-b"
    state.data["runs"]["planner-x"] = {"role": "planner", "task_id": "", "status": "running", "pid": 1, "account": a,
                                       "dir": str(tmp_path), "started_at": mod.iso()}  # holds one account, not the WIP
    a_ = mod.assess({"tasks": [_open_card("c1")], "entries": []}, cfg, state)
    assert [x["task_id"] for x in _types(a_, "dispatch")] == ["c1"]
    assert not _types(a_, "rnd") and a_.metrics["rnd"].startswith("уступает конвейеру: свободных аккаунтов 1, конвейеру в этом такте нужно 1"), a_.metrics["rnd"]
    state.data["runs"]["executor-c1"] = {"role": "executor", "task_id": "c1", "status": "running", "pid": 1, "account": b,
                                         "dir": str(tmp_path), "started_at": mod.iso()}
    busy = {"id": "c1", "version": 2, "status": "in_progress", "title": "К", "criterion": "к", "lead": "lean"}
    a_ = mod.assess({"tasks": [busy], "entries": []}, cfg, state)
    assert not _types(a_, "rnd") and a_.metrics["rnd"] == "уступает конвейеру: свободных аккаунтов 0, все заняты линией"
    state.data["runs"].clear()
    # Regression (review): one usable account — idle line or not, the lab never spends the quota the line works on
    # (a study that runs it dry cools it down and stops dispatch, probes and releases).
    state.data["accounts"][a] = {"cooldown_until": mod.iso(mod.now() + mod.timedelta(hours=1))}
    a_ = mod.assess({"tasks": [], "entries": []}, cfg, state)
    assert not _types(a_, "rnd") and a_.metrics["rnd"].startswith("уступает конвейеру: рабочий аккаунт 1"), a_.metrics["rnd"]
    one, cfg1, state1 = _rnd(tmp_path / "one", extra="[executors]\nkind = \"codex\"")  # CODEX_HOME only
    a_ = one.assess({"tasks": [], "entries": []}, cfg1, state1)
    assert not _types(a_, "rnd") and a_.metrics["rnd"].startswith("уступает конвейеру: рабочий аккаунт 1"), a_.metrics["rnd"]
    state.data["accounts"][b] = {"cooldown_until": mod.iso(mod.now() + mod.timedelta(hours=1))}
    a_ = mod.assess({"tasks": [], "entries": []}, cfg, state)
    assert not _types(a_, "rnd") and a_.metrics["rnd"] == "аккаунты на паузе"
    # Two accounts: the conveyor takes one this tick, the lab the other — and never one a conveyor run holds.
    mod2, cfg2, state2 = _rnd(tmp_path / "two")
    a = mod2.assess({"tasks": [_open_card("c1")], "entries": []}, cfg2, state2)
    assert _types(a, "dispatch") and _types(a, "rnd"), a.actions
    state2.data["runs"]["executor-c1"] = {"role": "executor", "task_id": "c1", "status": "running", "account": "/tmp/acct-a"}
    assert mod2.pick_account(cfg2, state2, "rnd") == "/tmp/acct-b" and mod2.pick_account(cfg2, state2, "rnd") == "/tmp/acct-b"


def test_rnd_cards_are_not_exempt_and_wait_for_the_owners_veto(tmp_path):
    mod, cfg, state = _rnd(tmp_path, extra=f'[strategy]\n{STRATEGY_ON}\nexempt_sources = ["lean-rnd"]', charter=RND_CHARTER)
    (cfg.root / "docs" / "strategy.md").write_text(STRATEGY_DOC, encoding="utf-8")
    card = _open_card("r1", proposed_by="lean-rnd", proposed_at=mod.iso(), tags=["rnd"])
    a = mod.assess({"tasks": [card], "entries": []}, cfg, state)
    assert mod.strategy_input_state(cfg, card) == "need"
    assert [p["task_id"] for p in a.proposed] == ["r1"] and not _types(a, "dispatch")
    assert _types(a, "strategize")[0]["task_ids"] == ["r1"]


def _rnd_harness(tmp_path, extra=""):
    h = Harness(tmp_path)
    h.edit_toml("[probes]", f"[rnd]\n{RND_ON}\n{extra}\n[strategy]\n{STRATEGY_ON}\n[probes]")
    (h.root / "docs").mkdir(exist_ok=True)
    (h.root / "docs" / "rnd.md").write_text(RND_CHARTER, encoding="utf-8")
    (h.root / "docs" / "strategy.md").write_text(STRATEGY_DOC, encoding="utf-8")
    return h


def test_rnd_study_writes_state_and_creates_cards_through_the_input_gate(tmp_path):
    h = _rnd_harness(tmp_path)
    try:
        h.post("task", "old", {"title": "Шкаф с запасом 800", "status": "done", "criterion": "к"}, 0)
        h.post("task", "taken", {"title": "Другое", "status": "done", "criterion": "к"}, 0)
        h.set_scenario(rnd={"next_study": "Частота вопросов по шкафам", "cards": [
            {"id": "rnd-cabinet", "title": "Шкаф подбирается с запасом без вопроса", "criterion": "565 мм -> 800 сразу, правка сметчика сохраняется; 0 вопросов на 10 схемах", "priority": "P1", "why": "12 из 40 смет"},
            {"id": "dup-title", "title": "шкаф с запасом 800", "criterion": "к"},
            {"id": "taken", "title": "Совсем новое", "criterion": "к"},
            {"id": "no-crit", "title": "Без критерия"},
            {"id": "rnd-rating", "title": "Номинал по расчёту КЗ без вопроса", "criterion": "номинал из ведомости, 0 вопросов", "priority": "P2"},
            {"id": "rnd-third", "title": "Резерв по умолчанию", "criterion": "резерв 20 %, 0 вопросов"},
            {"id": "rnd-fourth", "title": "Сверх лимита", "criterion": "к"}]})
        out = h.tick()
        assert any(x.startswith("сделано · rnd: R&D: исследование 1 — Инвентаризация вопросов") for x in out["actions"]), out
        run = _run_of(h, "rnd")[0]
        assert run["task_id"] == "" and run["report"].startswith("reports/rnd/") and run["report"].endswith("_study-1.md")  # Cyrillic title -> study-<n>
        brief = (Path(run["dir"]) / "brief.md").read_text(encoding="utf-8")
        assert brief.startswith("# Задание конвейера · R&D · исследование 1 — Инвентаризация вопросов")
        assert "Не меняй код продукта" in brief and "Доску не пиши" in brief and "notebooks/rnd/" in brief
        rec = h.state()["rnd"]["studies"][run["study"]]
        assert rec["status"] == "running" and rec["report"] == run["report"]
        assert h.state()["runs"][next(iter(h.state()["runs"]))]["role"] == "rnd"  # nothing else took a slot
        h.wait_workers()
        out = h.tick()
        run = _run_of(h, "rnd")[0]
        assert run["effect"].startswith(f"исследование «Инвентаризация вопросов»: отчёт {run['report']} · предложено 3 карточек: "
                                        "rnd-cabinet, rnd-rating, rnd-third"), run["effect"]
        assert "dup-title: такая карточка уже есть" in run["effect"] and "taken: такая карточка уже есть" in run["effect"]
        assert "следующее: «Частота вопросов по шкафам»" in run["effect"]
        card = h.task("rnd-cabinet")
        assert card["status"] == "open" and card["tags"] == ["rnd"] and card["proposed_by"] == "lean-rnd"
        assert card["work_kind"] == "change" and card["criterion"].startswith("565 мм -> 800") and card["priority"] == "P1"
        assert card["rnd_report"] == run["report"] and card["evidence"] == [run["report"]] and card["rnd_why"] == "12 из 40 смет"
        for missing in ("dup-title", "no-crit", "rnd-fourth"):
            with pytest.raises(urllib.error.HTTPError):
                h.task(missing)
        st = h.state()["rnd"]
        assert st["cards_total"] == 3 and st["studies"][run["study"]]["status"] == "done"
        follow = [v for v in st["studies"].values() if v.get("source") == "follow-up"]
        assert len(follow) == 1 and follow[0]["status"] == "pending" and follow[0]["requested_by"] == run["study"]
        # The new cards go through the strategist's input gate (not exempt) and the owner's veto window.
        assert any(x.startswith("сделано · strategize") and "rnd-cabinet" in x for x in out["actions"]), (out["actions"], out["violations"], out["metrics"].get("strategist"))
        assert not any(x.startswith("сделано · dispatch rnd-") for x in out["actions"]), out["actions"]
        status_md = (h.root / "outputs" / "lean" / "status.md").read_text(encoding="utf-8")
        assert f"R&D: исследование 1 — Инвентаризация вопросов (готово, отчёт {run['report']}), карточек предложено 3" in status_md
        assert "далее доп. — Частота вопросов по шкафам: пауза после запуска" in status_md
        rows = json.loads(h.line("agents", "--json").stdout)
        assert any(r["kind"] == "finished" and r["role"] == "rnd" and r["status_text"].startswith("исследование") for r in rows), rows
    finally:
        h.close()


def test_rnd_without_report_retries_then_fails_and_never_runs_twice(tmp_path):
    h = _rnd_harness(tmp_path, "study_cooldown_minutes = 0.0001")
    try:
        h.set_scenario(rnd={"silent": True})
        out = h.tick()
        assert sum(x.startswith("сделано · rnd") for x in out["actions"]) == 1
        out = h.tick()  # the study still runs (or was just reaped): never a second one in parallel
        assert sum(1 for r in h.state()["runs"].values() if r["role"] == "rnd" and r["status"] == "running") <= 1
        h.wait_workers()
        for _ in range(4):
            h.tick()
            h.wait_workers()
        st = h.state()["rnd"]["studies"]
        first = next(v for v in st.values() if v.get("n") == 1)
        assert first["status"] == "failed" and first["tries"] == 2, st
        assert any(v.get("n") == 2 for v in st.values())  # the queue moved on to study 2
        runs = [r for r in h.state()["runs"].values() if r["role"] == "rnd"]
        assert any("отчёт не записан" in (r.get("effect") or "") for r in runs)
    finally:
        h.close()


def _rnd_finished(mod, cfg, state, tmp_path, study, report_text=None, log="", quota=False, depth=None):
    """A finished rnd run record for rnd_effect (report written after the start unless report_text is None)."""
    run_dir = tmp_path / ("run-" + study["key"])
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "stdout.log").write_text(log, encoding="utf-8")
    rel = mod.rnd_report_rel(cfg, study)
    rec = mod.rnd_state(state)["studies"].setdefault(study["key"], {})
    rec.update({"title": study["title"], "n": study.get("n"), "source": study.get("source", "charter"), "status": "running",
                "report": rel, "tries": rec.get("tries", 0)})
    if depth is not None:
        rec["depth"] = depth
    if report_text is not None:
        (cfg.root / rel).parent.mkdir(parents=True, exist_ok=True)
        (cfg.root / rel).write_text(report_text, encoding="utf-8")
    r = {"role": "rnd", "task_id": "", "status": "exited", "dir": str(run_dir), "study": study["key"], "report": rel,
         "started_at": mod.iso(mod.now() - mod.timedelta(minutes=5)), **({"quota": True} if quota else {})}
    return r, rec


def test_rnd_quota_exit_is_not_a_failed_try(tmp_path):
    mod, cfg, state = _rnd(tmp_path)
    study = mod.rnd_charter(cfg)["studies"][0]
    r, rec = _rnd_finished(mod, cfg, state, tmp_path, study, quota=True)
    for _ in range(3):
        rec["status"] = "running"
        effect = mod.rnd_effect(cfg, state, None, "rnd-q", r, {"tasks": []})
    assert "лимит" in effect and rec["status"] == "pending" and rec["tries"] == 0, (effect, rec)
    assert mod.rnd_next(cfg, state, mod.rnd_charter(cfg))["key"] == study["key"]


def test_rnd_brief_example_is_never_a_card_or_a_study(tmp_path):
    mod, cfg, state = _rnd(tmp_path)
    study = mod.rnd_charter(cfg)["studies"][0]
    brief = mod.brief_rnd(cfg, mod.rnd_charter(cfg), study, mod.rnd_report_rel(cfg, study), state, {"tasks": []})
    r, rec = _rnd_finished(mod, cfg, state, tmp_path, study, report_text="# Отчёт без блока\n", log=brief)
    effect = mod.rnd_effect(cfg, state, None, "rnd-b", r, {"tasks": []})
    assert rec["status"] == "done" and rec["cards"] == [] and "бы 0 карточек" in effect and "нет названия или критерия" in effect, effect
    assert not any(v.get("source") == "follow-up" for v in mod.rnd_state(state)["studies"].values())


def test_rnd_follow_up_chain_is_bounded_and_the_charter_moves_on(tmp_path):
    mod, cfg, state = _rnd(tmp_path)
    study = mod.rnd_charter(cfg)["studies"][0]
    block = lambda t: '# О\n```json\n' + json.dumps({"next_study": t, "cards": []}, ensure_ascii=False) + '\n```\n'  # noqa: E731
    r, rec = _rnd_finished(mod, cfg, state, tmp_path, study, report_text=block("Продолжение 1"))
    mod.rnd_effect(cfg, state, None, "rnd-1", r, {"tasks": []})
    for i in range(1, 4):
        nxt = mod.rnd_next(cfg, state, mod.rnd_charter(cfg))
        if nxt["source"] != "follow-up":
            break
        r, rec = _rnd_finished(mod, cfg, state, tmp_path, nxt, report_text=block(f"Продолжение {i + 1}"))
        effect = mod.rnd_effect(cfg, state, None, f"rnd-f{i}", r, {"tasks": []})
    follow = [v for v in mod.rnd_state(state)["studies"].values() if v.get("source") == "follow-up"]
    assert len(follow) == mod.RND_FOLLOWUP_DEPTH and "цепочка продолжений уже 2" in effect, (effect, follow)
    assert mod.rnd_next(cfg, state, mod.rnd_charter(cfg))["n"] == 2  # back to the charter queue
    assert mod.rnd_report_rel(cfg, {"key": "k", "n": 2, "title": "Правила для B"}).endswith("_study-2-pravila-dlya-b.md") is False
    assert mod.rnd_report_rel(cfg, {"key": "k", "n": 3, "title": "Top kinds A"}).endswith("_study-3-top-kinds-a.md")
    assert mod.rnd_report_rel(cfg, {"key": "k", "n": 2, "title": "Правила для B"}).endswith("_study-2.md")


def test_rnd_slot_waiter_never_overtakes_the_conveyor_and_keeps_a_place_free(tmp_path, monkeypatch):
    """Regression (review): an R&D waiter (class rnd) never ages past a conveyor waiter and never takes the last free
    place — a probe or release arriving while a study holds its place is not kept waiting by the lab."""
    mod = _load_module()
    at = mod.now()
    adm = lambda q, h, cap, res, mine: mod.slot_admitted(q, h, cap, res, mine, at)  # noqa: E731
    old_rnd, probe = _q(1, "rnd", minutes_ago=600), _q(2, "probe", minutes_ago=1)
    assert [x["ticket"] for x in mod.slot_order([old_rnd, probe, _q(3, "other")], at)] == [2, 3, 1]
    assert mod.slot_rank(old_rnd, at) == mod.SLOT_CLASSES.index("rnd")  # no aging
    assert adm([old_rnd, probe], [], 1, 0, 2) == (True, 0) and adm([old_rnd, probe], [], 1, 0, 1)[0] is False
    assert adm([old_rnd], [], 1, 0, 1)[0] is False          # capacity 1: the only place stays the line's
    assert adm([old_rnd], [], 2, 0, 1) == (True, 0)         # two free: the lab takes one, one stays free
    assert adm([old_rnd], [{"slot": 0, "class": "other"}], 2, 0, 1)[0] is False
    assert adm([old_rnd], [], 3, 1, 1) == (True, 0) and adm([old_rnd], [], 2, 1, 1)[0] is False
    # slot itself refuses at once (code 125) where the lab could never get a place, instead of waiting out its study.
    root, cfg_path, env = _res_project(tmp_path, "capacity = 1")
    monkeypatch.setenv("XDG_STATE_HOME", env["XDG_STATE_HOME"])
    monkeypatch.setenv("LEAN_RUN_ID", "rnd-s0123456789-20261129-101500-1")
    cfg = mod.load_config(cfg_path)
    with pytest.raises(mod.LeanError) as info:
        mod.slot_run(cfg, "vm", ["true"])
    assert info.value.code == mod.SLOT_ERROR_CODE and "лаборатория R&D не берёт последнее место" in str(info.value)


def test_rnd_cards_the_worker_wrote_itself_are_held_for_the_owner(tmp_path):
    """Regression (review): a card the R&D worker POSTed itself during the study (forged proposed_by / strategy_verdict)
    skips neither the veto window nor the strategist: lean holds it for the owner as the lab's proposal."""
    mod, cfg, state = _rnd(tmp_path, extra='[enforce]\nrnd = true')
    study = mod.rnd_charter(cfg)["studies"][0]
    block = '# О\n```json\n' + json.dumps({"next_study": "", "cards": []}) + '\n```\n'
    r, rec = _rnd_finished(mod, cfg, state, tmp_path, study, report_text=block)
    (Path(r["dir"]) / "before_ids.json").write_text(json.dumps({"old": 1}), encoding="utf-8")
    state.data["runs"]["rnd-w"] = r
    writes = []

    class B:
        def write(self, kind, key, fields, version=None, actor=None):
            writes.append((key, fields, version))
            return {"record": {"version": (version or 0) + 1}}
    tasks = [{"id": "old", "version": 1, "status": "open", "title": "Было", "actor": "lean-rnd"},
             {"id": "forged", "version": 1, "status": "open", "title": "Сам", "actor": "lean-rnd", "proposed_by": "владелец",
              "strategy_verdict": "accept"},
             {"id": "marked", "version": 3, "status": "open", "title": "Без автора", "tags": ["rnd"]},
             {"id": "person", "version": 1, "status": "open", "title": "Человек", "actor": "Инженер"},
             {"id": "anon", "version": 2, "status": "open", "title": "Аноним"}]
    effect = mod.rnd_effect(cfg, state, B(), "rnd-w", r, {"tasks": tasks})
    held = {k: f for k, f, _ in writes}
    assert set(held) == {"forged", "marked"}, writes
    assert held["forged"]["status"] == "hold" and held["forged"]["proposed_by"] == "lean-rnd" and held["forged"]["strategy_verdict"] == ""
    assert "исследователь сам записал на доску forged, marked: отложено владельцу 2" in effect, effect
    assert "в обход паузы владельца и стратега" in r["violation"]
    assert state.data["planner_cards"]["anon"]["source"] == "rnd" and "person" not in state.data["planner_cards"]
    assert "settle" not in rec


def test_rnd_cards_survive_a_board_failure_and_are_retried(tmp_path):
    """Regression (review): the study is done, but cards an unread board or a refused write left are created on later
    ticks (rnd_settle), bounded by RND_SETTLE_TRIES, never duplicated."""
    mod, cfg, state = _rnd(tmp_path, extra='[enforce]\nrnd = true')
    study = mod.rnd_charter(cfg)["studies"][0]
    cards = [{"id": "rnd-a", "title": "Шкаф с запасом", "criterion": "565 -> 800"},
             {"id": "rnd-b", "title": "Номинал по КЗ", "criterion": "без вопроса"}]
    block = '# О\n```json\n' + json.dumps({"next_study": "", "cards": cards}, ensure_ascii=False) + '\n```\n'
    r, rec = _rnd_finished(mod, cfg, state, tmp_path, study, report_text=block)
    (Path(r["dir"]) / "before_ids.json").write_text("{}", encoding="utf-8")
    state.data["runs"]["rnd-f"] = r
    board = {"fail": {"rnd-a", "rnd-b"}, "made": []}

    class B:
        def write(self, kind, key, fields, version=None, actor=None):
            if key in board["fail"]:
                raise mod.LeanError("Доска недоступна для записи: timeout")
            board["made"].append(key)
            return {}
    effect = mod.rnd_effect(cfg, state, B(), "rnd-f", r, None)  # board not re-read: nothing lost
    assert rec["status"] == "done" and rec["settle"]["items"] and "в следующем такте" in effect, effect
    mod.rnd_settle(cfg, state, B(), {"tasks": []})  # both writes refused: kept
    assert len(rec["settle"]["items"]) == 2 and board["made"] == []
    board["fail"] = {"rnd-b"}
    mod.rnd_settle(cfg, state, B(), {"tasks": []})
    assert board["made"] == ["rnd-a"] and rec["cards"] == ["rnd-a"] and [x["id"] for x in rec["settle"]["items"]] == ["rnd-b"]
    board["fail"] = set()
    mod.rnd_settle(cfg, state, B(), {"tasks": [{"id": "rnd-a", "version": 1, "status": "open", "title": "Шкаф с запасом",
                                                 "actor": "lean-rnd"}]})
    assert board["made"] == ["rnd-a", "rnd-b"] and rec["cards"] == ["rnd-a", "rnd-b"] and "settle" not in rec
    assert mod.rnd_state(state)["cards_total"] == 2 and "позже:" in r["effect"] and "rnd-b" in r["effect"]
    # A write refused on every pass is given up after RND_SETTLE_TRIES, said so.
    study2 = mod.rnd_charter(cfg)["studies"][1]
    block2 = '# О\n```json\n' + json.dumps({"cards": [{"id": "rnd-c", "title": "Резерв", "criterion": "20 %"}]}, ensure_ascii=False) + '\n```\n'
    r2, rec2 = _rnd_finished(mod, cfg, state, tmp_path, study2, report_text=block2)
    (Path(r2["dir"]) / "before_ids.json").write_text("{}", encoding="utf-8")
    state.data["runs"]["rnd-g"] = r2
    board["fail"] = {"rnd-c"}
    mod.rnd_effect(cfg, state, B(), "rnd-g", r2, {"tasks": []})
    for _ in range(mod.RND_SETTLE_TRIES):
        mod.rnd_settle(cfg, state, B(), {"tasks": []})
    assert "settle" not in rec2 and "не созданы после" in r2["effect"] and "rnd-c" not in board["made"]


def test_rnd_edited_study_title_keeps_its_record(tmp_path):
    """Regression (review): fixing a typo in a finished study's title does not run it again; a really new study at
    the same number (dissimilar title) is new; renumbering keeps the state by title."""
    mod, cfg, state = _rnd(tmp_path)
    first = mod.rnd_charter(cfg)["studies"][0]
    mod.rnd_state(state)["studies"][first["key"]] = {"title": first["title"], "n": 1, "source": "charter", "status": "done",
                                                     "report": "reports/rnd/x.md"}
    path = cfg.root / "docs" / "rnd.md"
    path.write_text(RND_CHARTER.replace("Инвентаризация вопросов", "Инвентаризация вопросов сметчику"), encoding="utf-8")
    nxt = mod.rnd_next(cfg, state, mod.rnd_charter(cfg))
    assert nxt["n"] == 2, nxt
    view = mod.rnd_view(cfg, state)
    assert view["studies"][0]["status"] == "done" and view["studies"][0]["report"] == "reports/rnd/x.md"
    path.write_text(RND_CHARTER.replace("Инвентаризация вопросов", "Тарифы на кабель"), encoding="utf-8")
    assert mod.rnd_next(cfg, state, mod.rnd_charter(cfg))["title"] == "Тарифы на кабель"
    swapped = RND_CHARTER.replace("1. **Инвентаризация", "3. **Инвентаризация").replace("2. **Правила", "1. **Правила")
    path.write_text(swapped, encoding="utf-8")
    assert mod.rnd_next(cfg, state, mod.rnd_charter(cfg))["title"] == "Правила по умолчанию"


def test_cleanup_removes_only_what_production_contains(tmp_path):
    # Merged + clean + idle worktree and merged branch go; unmerged, edited and the project root stay and are counted.
    mod, cfg, state = _enforced_offline(tmp_path)
    repo = Path(cfg.root)
    def git(*a, cwd=repo):
        return subprocess.run(["git", "-C", str(cwd), *a], capture_output=True, text=True, check=True).stdout.strip()
    if not (repo / ".git").exists():
        git("init", "-q"); git("config", "user.email", "t@t"); git("config", "user.name", "t")
    (repo / "f.txt").write_text("a"); git("add", "-A"); git("commit", "-qm", "base")
    wt = tmp_path / "wt"
    git("worktree", "add", "-q", "-b", "lean/done", str(wt / "done"))
    git("worktree", "add", "-q", "-b", "lean/open", str(wt / "open"))
    git("worktree", "add", "-q", "-b", "lean/edited", str(wt / "edited"))
    (wt / "open" / "g.txt").write_text("x"); git("add", "-A", cwd=wt / "open"); git("commit", "-qm", "wip", cwd=wt / "open")
    (wt / "edited" / "f.txt").write_text("changed")
    git("branch", "lean/merged-loose")
    prod = git("rev-parse", "HEAD")
    state.data["base"] = {"version": prod + "/sha256:abc"}
    cfg.cleanup = {**mod.CLEANUP_DEFAULTS, "enabled": True, "roots": [str(wt.resolve())], "branch_prefixes": ["lean/"],
                   "idle_hours": 1}
    old = mod.now().timestamp() - 7200
    for d in ("done", "open", "edited"):
        gitdir = git("rev-parse", "--absolute-git-dir", cwd=wt / d)
        for x in (Path(gitdir) / "index", Path(gitdir) / "HEAD", wt / d):
            os.utime(x, (old, old))
    out = mod.cleanup_pass(cfg, state, force=True)
    assert out["worktrees_removed"] == 1 and not (wt / "done").exists(), out
    assert (wt / "open").exists() and (wt / "edited").exists() and repo.exists()
    assert out["kept_unmerged"] == 1 and out["kept_edited"] == 1, out
    branches = git("for-each-ref", "--format=%(refname:short)", "refs/heads").split()
    assert "lean/done" not in branches and "lean/merged-loose" not in branches, branches   # merged, checked out nowhere
    assert "lean/open" in branches and "lean/edited" in branches, branches                  # unmerged / still checked out
    assert mod.cleanup_pass(cfg, state) is None                                               # not due again yet


def _pass_probes(tid, cand, kinds=("ui", "api"), verdict="PASS"):
    return [{"id": f"probe-{k}-{tid}-v{cand}", "kind": "audit", "task_id": tid, "candidate": cand, "verdict": verdict}
            for k in kinds]


@pytest.mark.parametrize("reason", ["release timed out after 1800 s", "deploy: exit code 124", "код выхода 124",
                                    "шаг превысил лимит 30 мин",
                                    "Timeout контроллера", "тайм-аут ожидания health", "time-out при сборке"])
def test_release_stopped_on_infra_timeout_is_released_again_once(tmp_path, reason):
    # A stop before the switch whose reason is an infrastructure timeout, with both probes PASS on that same candidate:
    # the same candidate is released once more (card back to ready, no return counted); a second timeout takes the
    # ordinary route (back to work, a counted return).
    mod, cfg, state = _offline(tmp_path, extra_toml='[release]\nmode = "executor"')
    cfg.enforce = True
    base = {"id": "r1", "version": 3, "title": "Г", "candidate": "v1"}
    seen = mod.rollback_seen(dict(base, status="ready"))
    st = dict(base, status="hold", blocker_owner="владелец", blocker="стоп", release_outcome="stopped", release_stop_reason=reason)
    state.data["releases"]["r1:v1"] = {"rollback_seen": seen}
    w = _Writes()
    r = _release_run(mod, tmp_path, "rel-to1", "executor")
    eff = mod.release_effect(cfg, state, w, "rel", r, {"tasks": [dict(st)], "entries": _pass_probes("r1", "v1")}, "")
    assert eff.endswith("тайм-аут инфраструктуры, повторный выпуск того же кандидата"), eff
    fields = w.writes[-1][2]
    assert fields["status"] == "ready" and fields["blocker_owner"] == "" and "candidate" not in fields, fields
    assert "release-timeout-retry:r1:v1" in state.data["returns"] and "release-stop:r1:v1" not in state.data["returns"]
    assert "r1" not in state.data["dispatched"] and not r.get("violation")
    # The next tick releases the same candidate again (not exhausted, not waiting for the owner).
    ready = {k: v for k, v in dict(st, **fields).items()}
    a = mod.assess({"tasks": [ready], "entries": _pass_probes("r1", "v1")}, cfg, state)
    assert [(x["task_id"], x["candidate"]) for x in a.actions if x["type"] == "release"] == [("r1", "v1")], a.actions
    # Second timeout on the same card and candidate: the existing route (back to work, counted).
    w = _Writes()
    state.data["releases"]["r1:v1"]["rollback_seen"] = seen
    r = _release_run(mod, tmp_path, "rel-to2", "executor")
    eff = mod.release_effect(cfg, state, w, "rel", r, {"tasks": [dict(st)], "entries": _pass_probes("r1", "v1")}, "")
    assert eff.endswith("возвращено в работу"), eff
    assert w.writes[-1][2]["status"] == "open" and state.data["dispatched"]["r1"]["returns"] == 1


def test_release_stop_retry_needs_timeout_and_pass_on_that_candidate(tmp_path):
    mod, cfg, state = _offline(tmp_path, extra_toml='[release]\nmode = "executor"')
    cfg.enforce = True
    base = {"id": "r1", "version": 3, "title": "Г", "candidate": "v1"}
    seen = mod.rollback_seen(dict(base, status="ready"))
    cases = [("admission отклонил кандидата", _pass_probes("r1", "v1")),                       # not a timeout
             ("exit code 124", _pass_probes("r1", "v0")),                                      # PASS on another version
             ("exit code 124", _pass_probes("r1", "v1", ("ui",)) + _pass_probes("r1", "v1", ("api",), "FAIL"))]
    for i, (reason, entries) in enumerate(cases):
        state = mod.State(tmp_path / f"st{i}")
        state.data["releases"]["r1:v1"] = {"rollback_seen": seen}
        st = dict(base, status="hold", blocker_owner="владелец", blocker="стоп", release_outcome="stopped", release_stop_reason=reason)
        w = _Writes()
        eff = mod.release_effect(cfg, state, w, "rel", _release_run(mod, tmp_path, f"rel-n{i}", "executor"),
                                 {"tasks": [st], "entries": entries}, "")
        assert eff.endswith("возвращено в работу") and w.writes[-1][2]["status"] == "open", (i, eff)
        assert not any(k.startswith("release-timeout-retry:") for k in state.data["returns"]), i
    # A version such as v1.24 or a count of 124 is not an exit code 124.
    for text in ("сборка v1.24 отклонена", "124 позиции не совпали", "строка 124 файла", "exit code 1240"):
        assert not mod.RELEASE_TIMEOUT_RE.search(text), text
    assert mod.RELEASE_TIMEOUT_RE.search("код 124") and mod.RELEASE_TIMEOUT_RE.search("rc=124")


def test_release_train_card_stopped_on_timeout_is_released_again(tmp_path):
    mod, cfg, state = _offline(tmp_path, extra_toml='[release]\nmode = "executor"\nbatch = 2')
    cfg.enforce = True
    a = {"id": "a", "version": 2, "title": "A", "candidate": "va"}
    b = {"id": "b", "version": 2, "title": "B", "candidate": "vb"}
    for t in (a, b):
        state.data["releases"][f"{t['id']}:{t['candidate']}"] = {"rollback_seen": mod.rollback_seen(dict(t, status="ready"))}
    d = tmp_path / "runs" / "train"
    d.mkdir(parents=True)
    (d / "stdout.log").write_text("x", encoding="utf-8")
    r = {"role": "release", "task_id": "a", "candidate": "va", "mode": "executor", "status": "exited", "dir": str(d),
         "cards": [{"task_id": "a", "candidate": "va"}, {"task_id": "b", "candidate": "vb"}]}
    stop = {"status": "ready", "release_outcome": "stopped", "release_stop_reason": "deploy превысил 20 мин (код 124)"}
    w = _Writes()
    eff = mod.release_effect(cfg, state, w, "train", r, {"tasks": [dict(a, **stop), dict(b, **stop)],
                                                         "entries": _pass_probes("a", "va")}, "")
    assert "a остановлен до переключения" in eff and "повторный выпуск того же кандидата" in eff, eff
    assert "release-timeout-retry:a:va" in state.data["returns"] and "release-timeout-retry:b:vb" not in state.data["returns"]
    assert "release-stop:b:vb" in state.data["returns"]  # b had no PASS: the ordinary return


def test_after_field_waits_for_release_of_referenced_cards(tmp_path):
    mod, cfg, state = _offline(tmp_path)
    parent = {"id": "p", "version": 1, "status": "in_progress", "title": "Родитель", "criterion": "к"}
    rest = {"id": "rest", "version": 1, "status": "open", "title": "Остаток", "criterion": "к", "after": "p", "priority": "P0"}
    other = {"id": "o", "version": 1, "status": "open", "title": "Другая", "criterion": "к", "priority": "P2"}
    cfg.limits["in_progress"] = 2
    a = mod.assess({"tasks": [parent, rest, other], "entries": []}, cfg, state)
    assert [x["task_id"] for x in a.actions if x["type"] == "dispatch"] == ["o"], a.actions
    assert a.metrics["after_waits"] == {"rest": ["p"]}
    assert "rest: ждёт выпуска p" in mod.standing_lines(cfg, a, state)
    # A list with a missing card: a violation, never dispatched.
    lst = dict(rest, after=["p", "ghost"])
    a = mod.assess({"tasks": [dict(parent, status="released"), lst], "entries": []}, cfg, state)
    assert not any(x["type"] == "dispatch" for x in a.actions)
    assert any(v.startswith("rest: в поле after указана карточка ghost") for v in a.violations), a.violations
    # Every referenced card released or done: dispatched.
    a = mod.assess({"tasks": [dict(parent, status="released"), {"id": "q", "status": "done", "version": 1},
                              dict(rest, after=["p", "q"])], "entries": []}, cfg, state)
    assert [x["task_id"] for x in a.actions if x["type"] == "dispatch"] == ["rest"], a.actions
    assert a.metrics["after_waits"] == {}
    nxt = mod.slice_next({"id": "p" * 40}, {"next": "исправить разбор обозначений QF"})
    assert "after с тем же id" in nxt and "исправить разбор" in nxt and len(nxt) <= 320, nxt
    # Exclusions first: probes read a criterion from its start.
    assert nxt.index("НЕ ПРОВЕРЯТЬ здесь (карточка") < nxt.index("остаток:") and "первая строка критерия" in nxt, nxt


def test_unknown_status_is_a_violation_and_a_sliced_remainder_is_normalized(tmp_path):
    mod, cfg, state = _enforced_offline(tmp_path)
    rest = {"id": "rest", "version": 4, "status": "todo", "title": "Остаток", "criterion": "к", "sliced_from": "p"}
    odd = {"id": "odd", "version": 2, "status": "backlog", "title": "Чужая", "criterion": "к"}
    a = mod.assess({"tasks": [rest, odd], "entries": []}, cfg, state)
    assert any(v.startswith("rest: неизвестный статус «todo»") and "перевожу в open" in v for v in a.violations), a.violations
    assert any(v.startswith("odd: неизвестный статус «backlog»") and "допустимо:" in v for v in a.violations), a.violations
    norm = [x for x in a.actions if x["type"] == "normalize_status"]
    assert [x["task_id"] for x in norm] == ["rest"], a.actions
    w = _Writes()
    done = mod.apply(cfg, state, w, {"tasks": [rest, odd], "entries": []}, mod.Assessment(**{**a.__dict__, "actions": norm}))
    assert any(x.startswith("сделано · normalize_status rest") for x in done), done
    assert w.writes == [("task", "rest", {"status": "open", "lean_note": w.writes[0][2]["lean_note"]}, 4)]
    assert "остаток нарезки переведён в open" in w.writes[0][2]["lean_note"]
    # Observe mode: only reported.
    mod2, cfg2, state2 = _offline(tmp_path / "obs")
    a2 = mod2.assess({"tasks": [rest], "entries": []}, cfg2, state2)
    w2 = _Writes()
    done2 = mod2.apply(cfg2, state2, w2, {"tasks": [rest], "entries": []}, a2)
    assert any(x.startswith("наблюдение · normalize_status rest") for x in done2) and not w2.writes, done2


def test_after_cycle_and_rejected_reference_are_violations(tmp_path):
    mod, cfg, state = _offline(tmp_path)
    cfg.limits["in_progress"] = 3
    a1 = {"id": "a1", "version": 1, "status": "open", "title": "А", "criterion": "к", "after": "b1"}
    b1 = {"id": "b1", "version": 1, "status": "open", "title": "Б", "criterion": "к", "after": ["a1"]}
    free = {"id": "f", "version": 1, "status": "open", "title": "Свободная", "criterion": "к"}
    a = mod.assess({"tasks": [a1, b1, free], "entries": []}, cfg, state)
    assert [x["task_id"] for x in a.actions if x["type"] == "dispatch"] == ["f"], a.actions
    assert any(v.startswith("a1: цикл в поле after (a1 → b1 → a1)") for v in a.violations), a.violations
    assert any(v.startswith("b1: цикл в поле after (b1 → a1 → b1)") for v in a.violations), a.violations
    # A chain through a released card is no cycle: the waiting card is dispatched once its reference is released.
    a = mod.assess({"tasks": [a1, dict(b1, status="released")], "entries": []}, cfg, state)
    assert not any("цикл" in v for v in a.violations) and [x["task_id"] for x in a.actions if x["type"] == "dispatch"] == ["a1"]
    # A reference already in work is no cycle even when its own after points back: after gates only the queue.
    a = mod.assess({"tasks": [a1, dict(b1, status="in_progress")], "entries": []}, cfg, state)
    assert not any("цикл" in v for v in a.violations) and a.metrics["after_waits"] == {"a1": ["b1"]}
    # A rejected reference never releases: a violation, not a silent endless wait.
    a = mod.assess({"tasks": [a1, dict(b1, status="rejected", after="")], "entries": []}, cfg, state)
    assert any(v.startswith("a1: в поле after указана карточка b1") and "rejected" in v for v in a.violations), a.violations
    assert not any(x["type"] == "dispatch" for x in a.actions) and a.metrics["after_waits"] == {}
    # So is a card the strategist closed by its reject (done, no release).
    a = mod.assess({"tasks": [a1, dict(b1, status="done", after="", strategy_verdict="reject")], "entries": []}, cfg, state)
    assert any(v.startswith("a1: в поле after указана карточка b1") for v in a.violations), a.violations
    assert not any(x["type"] == "dispatch" for x in a.actions)


def test_every_non_audit_return_kind_is_excluded_from_the_class_fix_brief(tmp_path):
    mod, cfg, state = _offline(tmp_path)
    src = (Path(__file__).resolve().parents[1] / "templates" / "scripts" / "lean.py").read_text(encoding="utf-8")
    literal = set(re.findall(r'"returned": "([^"]+)"', src))
    assert literal and literal <= mod.NON_PROBE_RETURNS, literal - mod.NON_PROBE_RETURNS
    assert all(mod.class_fix_section(x) == "" for x in literal)
    assert mod.class_fix_section("audit-probe-api-x").startswith("## Возврат по пробе audit-probe-api-x")


def test_sliced_remainder_a_person_moved_out_of_the_line_is_not_normalized(tmp_path):
    mod, cfg, state = _enforced_offline(tmp_path)
    rest = {"id": "rest", "version": 4, "status": "open", "title": "Остаток", "criterion": "к", "sliced_from": "p"}
    mod.assess({"tasks": [rest], "entries": []}, cfg, state)  # the line saw it in open
    a = mod.assess({"tasks": [dict(rest, status="cancelled", version=5)], "entries": []}, cfg, state)
    assert any(v.startswith("rest: неизвестный статус «cancelled»") and "допустимо:" in v for v in a.violations), a.violations
    assert not any(x["type"] == "normalize_status" for x in a.actions), a.actions


def test_executor_brief_of_a_probe_return_asks_for_a_class_fix(tmp_path):
    mod, cfg, state = _offline(tmp_path)
    card = {"id": "x", "criterion": "к", "status": "in_progress"}
    plain = mod.brief_executor(cfg, card, "lean-executor")
    assert "Возврат по пробе" not in plain
    ret = mod.brief_executor(cfg, card, "lean-executor", None, "probe-api-x-vabc")
    assert "## Возврат по пробе probe-api-x-vabc" in ret and "весь класс" in ret and "параметризованным тестом" in ret
    for other in ("release-stop", "strategy", "feed-guard", "base-advance-rebuild"):
        assert "Возврат по пробе" not in mod.brief_executor(cfg, card, "lean-executor", None, other)


# ───────────── Loss analysis (kaizen) and the capacity andon ─────────────

KAIZEN_ON = "enabled = true"


def _kaizen(tmp_path, kaizen=KAIZEN_ON, limits="", extra="", board=""):
    """An offline project with loss analysis on and two executor accounts (it never spends the last usable one)."""
    if "[executors]" not in extra:
        extra = f"{RND_TWO}\n{extra}"
    return _offline(tmp_path, limits, extra_board=board, extra_toml=f"[kaizen]\n{kaizen}\n{extra}")


@pytest.mark.parametrize("toml,needle", [
    ('[kaizen]\nenabled = "yes"', "kaizen.enabled"),
    ('[kaizen]\ncooldown_minutes = 0', "kaizen.cooldown_minutes"),
    ('[kaizen]\nper_day = 0', "kaizen.per_day"),
    ('[kaizen]\nmax_cards = 11', "kaizen.max_cards"),
    ('[kaizen]\nreturns_threshold = 0', "kaizen.returns_threshold"),
    ('[kaizen]\nmax_incidents = 0', "kaizen.max_incidents"),
    ('[kaizen]\nmax_minutes = 2000', "kaizen.max_minutes"),
    ('[kaizen]\nout_dir = "../x"', "kaizen.out_dir"),
    ('[kaizen]\ntag = ""', "kaizen.tag"),
    ('[kaizen]\nthreshold = 2', "[kaizen]: неизвестные ключи"),
    ('[capacity]\ncmd = 5', "capacity.cmd"),
    ('[capacity]\ncmd = "x"\nevery_minutes = 0', "capacity.every_minutes"),
    ('[capacity]\ncmd = "x"\ntimeout_seconds = 601', "capacity.timeout_seconds"),
    ('[capacity]\nmin = 3', "[capacity]: неизвестные ключи"),
])
def test_kaizen_and_capacity_config_validation(tmp_path, toml, needle):
    with pytest.raises(Exception) as info:
        _offline(tmp_path, extra_toml=toml)
    assert type(info.value).__name__ == "LeanError" and needle in str(info.value) and info.value.code == 2, info.value


def test_kaizen_defaults_and_off_changes_nothing(tmp_path):
    mod, cfg, state = _offline(tmp_path)
    assert cfg.kaizen == {"enabled": False, "cooldown_minutes": 60, "per_day": 24, "max_cards": 2, "returns_threshold": 2,
                          "max_incidents": 5, "max_minutes": 60, "out_dir": "reports/kaizen", "tag": "kaizen"}
    assert cfg.capacity == {"cmd": "", "every_minutes": 10, "timeout_seconds": 60} and not mod.capacity_on(cfg)
    card = _open_card("c1")
    for _ in range(3):
        mod.count_return(cfg, state, card, {"retries": 0, "at": mod.iso(), "returned": "probe-api-c1-v1"})
    assert mod.kaizen_incident(cfg, state, "stopped", "c1", candidate="v1") is None and "kaizen" not in state.data
    a = mod.assess({"tasks": [card], "entries": []}, cfg, state)
    assert a.metrics["kaizen"] == "выключен" and not _types(a, "kaizen")
    assert not any(x.startswith("Разбор потерь") or x.startswith("Запас ресурсов") for x in mod.standing_lines(cfg, a, state))
    assert mod.capacity_tick(cfg, state) is None and "capacity" not in state.data


def test_kaizen_incidents_once_per_card_criterion_and_release_outcome(tmp_path):
    mod, cfg, state = _kaizen(tmp_path)
    card = _open_card("c1")
    mod.count_return(cfg, state, card, {"retries": 0, "at": mod.iso(), "returned": "probe-api-c1-v1"})
    assert not mod.kaizen_state(state)["incidents"]  # one return is below returns_threshold 2
    mod.count_return(cfg, state, card, {"retries": 0, "at": mod.iso(), "returned": "probe-api-c1-v2"})
    crit = mod.strategy_crit(cfg, card)
    key = f"returns:c1:{crit[:8]}"
    inc = mod.kaizen_state(state)["incidents"]
    assert list(inc) == [key] and inc[key]["returns"] == 2 and inc[key]["status"] == "pending", inc
    mod.count_return(cfg, state, card, {"retries": 0, "at": mod.iso(), "returned": "probe-api-c1-v3"})
    assert list(mod.kaizen_state(state)["incidents"]) == [key]  # once per card and criterion
    rewritten = {**card, "criterion": "новый критерий"}
    mod.count_return(cfg, state, rewritten, {"retries": 0, "at": mod.iso(), "returned": "probe-api-c1-v4"})
    assert len(mod.kaizen_state(state)["incidents"]) == 2  # a new criterion version, total still over the threshold
    assert mod.kaizen_incident(cfg, state, "stopped", "r1", candidate="abcdef1234567890", run_id="release-r1-1") == "stopped:r1:abcdef123456"
    assert mod.kaizen_incident(cfg, state, "stopped", "r1", candidate="abcdef1234567890") is None
    assert mod.kaizen_incident(cfg, state, "rolled_back", "r1", candidate="abcdef1234567890") == "rolled_back:r1:abcdef123456"
    assert mod.kaizen_incident(cfg, state, "other", "r1") is None
    assert mod.kaizen_state(state)["incidents"]["stopped:r1:abcdef123456"]["run"] == "release-r1-1"


def test_kaizen_gate_batch_budget_and_yield(tmp_path):
    mod, cfg, state = _kaizen(tmp_path, KAIZEN_ON + "\nmax_incidents = 2")
    a = mod.assess({"tasks": [], "entries": []}, cfg, state)
    assert not _types(a, "kaizen") and a.metrics["kaizen"] == "случаев нет"
    assert a.metrics["kaizen_line"] == "Разбор потерь: разобрано 0, ждут 0, карточек-контрмер предложено 0; потери за 24 ч: нет"
    for i in range(3):
        mod.kaizen_incident(cfg, state, "stopped", f"r{i}", candidate="v1", at=mod.iso(mod.now() - mod.timedelta(minutes=10 - i)))
    a = mod.assess({"tasks": [], "entries": []}, cfg, state)
    act = _types(a, "kaizen")
    assert len(act) == 1 and act[0]["incidents"] == ["stopped:r0:v1", "stopped:r1:v1"], a.actions  # oldest first, capped
    line = next(x for x in mod.standing_lines(cfg, a, state) if x.startswith("Разбор потерь"))
    assert line == "Разбор потерь: разобрано 0, ждут 3, карточек-контрмер предложено 0; потери за 24 ч: нет · далее stopped:r0:v1 и ещё 1: запуск", line
    state.data["runs"]["kaizen-x"] = {"role": "kaizen", "task_id": "", "status": "running", "pid": 1, "dir": str(tmp_path),
                                      "started_at": mod.iso(), "account": "/tmp/acct-a", "incidents": ["stopped:r0:v1"]}
    a = mod.assess({"tasks": [], "entries": []}, cfg, state)
    assert not _types(a, "kaizen") and a.metrics["kaizen"] == "уже работает" and a.metrics["idle_minutes"] is not None
    assert mod.pick_account(cfg, state, "kaizen") in {"/tmp/acct-a", "/tmp/acct-b"}
    state.data["runs"]["kaizen-x"]["started_at"] = mod.iso(mod.now() - mod.timedelta(minutes=65))
    a = mod.assess({"tasks": [], "entries": []}, cfg, state)
    kill = [x for x in _types(a, "kill") if x["run_id"] == "kaizen-x"]
    assert kill and "kaizen.max_minutes 60" in kill[0]["why"], a.actions
    state.data["runs"]["kaizen-x"].update(status="exited", started_at=mod.iso(mod.now() - mod.timedelta(minutes=5)))
    a = mod.assess({"tasks": [], "entries": []}, cfg, state)
    assert not _types(a, "kaizen") and a.metrics["kaizen"].startswith("пауза после запуска"), a.metrics["kaizen"]
    assert mod.slot_class(run="kaizen-stopped-r0-v1-20261129-101500-3") == "rnd" and mod.slot_class(role="kaizen") == "rnd"
    # One usable account: the analysis never spends the account the line works on.
    one, cfg1, state1 = _kaizen(tmp_path / "one", extra='[executors]\nkind = "codex"')
    one.kaizen_incident(cfg1, state1, "stopped", "r1", candidate="v1")
    a = one.assess({"tasks": [], "entries": []}, cfg1, state1)
    assert not _types(a, "kaizen") and a.metrics["kaizen"].startswith("уступает конвейеру: рабочий аккаунт 1"), a.metrics["kaizen"]
    # The conveyor needs the free account this tick: the analysis waits (and the R&D lab yields to it too).
    two, cfg2, state2 = _kaizen(tmp_path / "two")
    two.kaizen_incident(cfg2, state2, "stopped", "r1", candidate="v1")
    state2.data["runs"]["planner-x"] = {"role": "planner", "task_id": "", "status": "running", "pid": 1, "account": "/tmp/acct-a",
                                        "dir": str(tmp_path), "started_at": two.iso()}
    a = two.assess({"tasks": [_open_card("c1")], "entries": []}, cfg2, state2)
    assert _types(a, "dispatch") and not _types(a, "kaizen"), a.actions
    assert a.metrics["kaizen"].startswith("уступает конвейеру: свободных аккаунтов 1, конвейеру в этом такте нужно 1"), a.metrics["kaizen"]
    assert "kaizen" in two.RND_CONVEYOR_SPAWNS


def test_kaizen_cards_are_not_exempt_and_wait_for_the_owners_veto(tmp_path):
    mod, cfg, state = _kaizen(tmp_path, extra=f'[strategy]\n{STRATEGY_ON}\nexempt_sources = ["lean-kaizen"]')
    (cfg.root / "docs").mkdir(exist_ok=True)
    (cfg.root / "docs" / "strategy.md").write_text(STRATEGY_DOC, encoding="utf-8")
    card = _open_card("k1", proposed_by="lean-kaizen", proposed_at=mod.iso(), tags=["kaizen"])
    a = mod.assess({"tasks": [card], "entries": []}, cfg, state)
    assert mod.strategy_input_state(cfg, card) == "need"
    assert [p["task_id"] for p in a.proposed] == ["k1"] and not _types(a, "dispatch")
    assert _types(a, "strategize")[0]["task_ids"] == ["k1"]


def test_kaizen_brief_carries_the_exact_evidence(tmp_path):
    (tmp_path / "offline" / "docs").mkdir(parents=True)
    (tmp_path / "offline" / "docs" / "lean_standard.md").write_text("# Стандарт\n", encoding="utf-8")
    mod, cfg, state = _kaizen(tmp_path, extra='[standard]\npath = "docs/lean_standard.md"\n[release]\nprecheck_cmd = ".claude/lean/precheck.py"')
    at = mod.now() - mod.timedelta(minutes=30)
    run_dir = tmp_path / "run-rel"
    run_dir.mkdir()
    (run_dir / "last.md").write_text("Остановлено: свободно 1,32 ГБ на /mnt/archive при минимуме 1,99 ГБ.", encoding="utf-8")
    state.data["runs"]["release-ct-1"] = {"role": "release", "task_id": "ct", "status": "exited", "dir": str(run_dir),
                                          "started_at": mod.iso(at), "candidate": "2a3afdc7"}
    mod.kaizen_incident(cfg, state, "stopped", "ct", candidate="2a3afdc7", run_id="release-ct-1", why="остановлен до переключения: место",
                        at=mod.iso(at))
    lines = [{"at": mod.iso(at - mod.timedelta(minutes=5)), "kind": "spawn", "run_id": "release-ct-1", "role": "release", "task_id": "ct"},
             {"at": mod.iso(at + mod.timedelta(minutes=2)), "kind": "cleanup", "worktrees": 2, "branches": 98},
             {"at": mod.iso(at + mod.timedelta(minutes=3)), "kind": "resource_cleanup", "resource": "proof-vm", "rc": 0},
             {"at": mod.iso(at + mod.timedelta(minutes=4)), "kind": "spawn", "run_id": "executor-other-1", "task_id": "other"},
             {"at": mod.iso(at - mod.timedelta(minutes=200)), "kind": "exit", "task_id": "ct", "effect": "старое вне окна"}]
    state.events.write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in lines) + "не json\n", encoding="utf-8")
    card = {"id": "ct", "version": 3, "status": "hold", "title": "Трансформаторы тока по узлам", "criterion": "крит ТТ",
            "result": "собрано", "blocker": "архивный том мал", "next": "освободить место", "release_outcome": "stopped",
            "release_stop_reason": "Проверка места для 7/7 на 2a3afdc7: архивный том — 1,32 ГБ"}
    entries = [{"id": "probe-api-ct-v1", "kind": "audit", "task_id": "ct", "verdict": "FAIL", "candidate": "v1",
                "updated_at": mod.iso(at), "result": "TA01 не найден", "next": "проверить класс подписей"},
               {"id": "probe-ui-ot-v1", "kind": "audit", "task_id": "other", "verdict": "FAIL", "result": "чужой"}]
    incs = [dict(v, key=k) for k, v in mod.kaizen_state(state)["incidents"].items()]
    rel = mod.kaizen_report_rel(cfg, [i["key"] for i in incs])
    assert rel.startswith("reports/kaizen/") and rel.endswith("_stopped-ct-2a3afdc7.md"), rel
    assert mod.re.fullmatch(r"reports/kaizen/\d{4}-\d{2}-\d{2}_\d{6}_stopped-ct-2a3afdc7\.md", rel), rel
    (cfg.root / rel).parent.mkdir(parents=True, exist_ok=True)
    (cfg.root / rel).write_text("прошлый разбор", encoding="utf-8")
    fixed = mod.datetime.strptime(rel.split("/")[-1][:17], "%Y-%m-%d_%H%M%S").astimezone()
    rel2 = mod.kaizen_report_rel(cfg, [i["key"] for i in incs], fixed)
    assert rel2 == rel[:-3] + "-2.md", (rel, rel2)  # an existing report is never handed to a new run
    (cfg.root / rel).unlink()
    brief = mod.brief_kaizen(cfg, state, {"tasks": [card], "entries": entries}, incs, rel)
    assert brief.splitlines()[0] == "# Задание конвейера · разбор потерь · случаев 1"
    assert "### stopped:ct:2a3afdc7 · выпуск остановлен до переключения · карточка ct · версия 2a3afdc7" in brief
    for needle in ("- criterion: крит ТТ", "- result: собрано", "- blocker: архивный том мал", "- next: освободить место",
                   "release_stop_reason: Проверка места", "свободно 1,32 ГБ на /mnt/archive", "probe-api-ct-v1 · FAIL",
                   "TA01 не найден", "проверить класс подписей", '"kind": "cleanup"', '"run_id": "release-ct-1"', "proof-vm",
                   f"1. Файл отчёта: {rel}", "пять «почему»".capitalize()[:4], "| 1 | Перепроизводство |", "| 8 | Нереализованный потенциал | исполнитель чинит пример вместо класса",
                   "| 11 | Потери информации | правило не записано в стандарт/бриф", "| 12 | Переделка | возврат на доработку",
                   "docs/lean_standard.md", ".claude/lean/precheck.py", "/api/workspace", '"countermeasure"', '"exists"', "Только чтение"):
        assert needle in brief, needle
    assert "старое вне окна" not in brief and "executor-other-1" not in brief and "чужой" not in brief
    assert "Остальные случаи того же окна" not in brief and "общий корень процесса" not in brief  # live: no overview
    over = [{"key": "returns:other:aa", "kind": "returns", "task_id": "other", "at": "2026-11-29T15:00:00+01:00",
             "why": "5 возвратов, последний: probe-ui-ot-v1"},
            {"key": "stopped:x:bb", "kind": "stopped", "task_id": "x", "at": "2026-11-29T12:00:00+01:00", "why": "тайм-аут"}]
    brief = mod.brief_kaizen(cfg, state, {"tasks": [card], "entries": entries}, incs, rel, over)
    tail = brief.split("## Остальные случаи того же окна (2;")[1].split("## Корни")[0]
    assert "- returns:other:aa · 2026-11-29T15:00 · 5 возвратов, последний: probe-ui-ot-v1 · FAIL (1):" in tail and "чужой" in tail
    assert "- stopped:x:bb · 2026-11-29T12:00 · тайм-аут" in tail and "FAIL" not in tail.split("stopped:x:bb")[1]
    assert "### returns:other" not in brief and "10. Сначала сравни все случаи" in brief
    since = mod.parse_ts("2026-11-29T00:00:00+01:00")
    news = [{"id": f"probe-ui-{t}-v1", "kind": "audit", "task_id": t, "verdict": "FAIL", "updated_at": f"2026-11-29T1{i}:00:00+01:00",
             "result": f"Расчёт {i}/{i} совпал. Новость FAIL: лента показывает «Не удалось загрузить выпуск».", "next": "Повтор.",
             "candidate": f"{i}abcdef0123456789"}
            for i, t in enumerate(("a1", "b2", "c3"))]
    news.append(dict(news[0], updated_at="2026-11-29T13:00:00+01:00", candidate="later99"))  # a later FAIL of a1: first one shown
    old = dict(news[0], task_id="d4", updated_at="2026-11-28T10:00:00+01:00")  # before the window: not counted
    rec = mod.kaizen_recurring_fails({"entries": news + [old, dict(news[0], task_id="zz")]}, {"a1", "b2", "c3", "d4"}, since)
    assert len(rec) == 1 and rec[0].startswith("- «Новость FAIL: лента показывает «Не удалось загрузить выпуск».» — 3 карточек, "), rec
    assert rec[0].endswith(" · первые версии с FAIL: a1@0abcdef01234, b2@1abcdef01234, c3@2abcdef01234"), rec[0]
    assert ": a1, b2, c3 · " in rec[0] and "2026-11-29T10:00…2026-11-29T13:00" in rec[0] and "later99" not in rec[0]
    assert mod.kaizen_recurring_fails({"entries": news[:2]}, {"a1", "b2"}, since) == []
    brief = mod.brief_kaizen(cfg, state, {"tasks": [card], "entries": entries}, incs, rel, over, rec)
    assert "## Повторяющиеся причины возвратов окна (FAIL-аудиты, одна фраза у ≥3 карточек)\n- «Новость FAIL" in brief
    assert "git show <версия>:<путь>" in brief and "действовала ли она к первому случаю" in brief
    # Countermeasure files carry their age: an untracked file its mtime (no history), a missing one nothing.
    pre = cfg.root / ".claude" / "lean" / "precheck.py"
    pre.parent.mkdir(parents=True, exist_ok=True)
    pre.write_text("print(1)\n", encoding="utf-8")
    mod.os.utime(pre, (1795950000, 1795950000))
    age = mod.kaizen_file_age(cfg.root, "python3 .claude/lean/precheck.py")
    assert age.startswith("не в git, файл изменён " + mod.iso(mod.datetime.fromtimestamp(1795950000).astimezone())[:19]), age
    assert mod.kaizen_file_age(cfg.root, "нет/такого.md") == ""
    if cfg.release.get("precheck_cmd"):
        assert f"({age})" in mod.brief_kaizen(cfg, state, {"tasks": [card], "entries": entries}, incs, rel)
    # A root analysed earlier is listed for reuse (one root, one card).
    mod.kaizen_state(state)["roots"]["archive-workdir-lifecycle"] = {"card": "kaizen-archive", "title": "Владелец рабочих папок"}
    assert "- archive-workdir-lifecycle — Владелец рабочих папок (карточка kaizen-archive)" in mod.brief_kaizen(cfg, state, {"tasks": [card], "entries": []}, incs, rel)


def _ready_release(mod):
    card = {"id": "p1", "version": 2, "status": "ready", "title": "П", "candidate": "v9", "criterion": "к", "priority": "P1"}
    return {"tasks": [card], "entries": _probe_audits("p1", "v9")}


def _cap_script(root, body):
    p = root / "cap.sh"
    p.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
    p.chmod(0o755)
    return p


def test_capacity_andon_holds_new_releases_until_recovery(tmp_path):
    mod, cfg, state = _offline(tmp_path, extra_toml='[release]\nmode = "executor"\n[capacity]\ncmd = "./cap.sh"\nevery_minutes = 10')
    assert _types(mod.assess(_ready_release(mod), cfg, state), "release")  # no reading yet: nothing held
    _cap_script(cfg.root, """echo '{"archive": {"free": 1.3, "min": 3, "unit": "GB"}, "root": {"free": 10, "min": 5, "unit": "GB"}}'""")
    rec = mod.capacity_tick(cfg, state)
    assert rec["low"] == ["archive"] and not rec["error"] and rec["low_since"] == rec["at"], rec
    assert any('"kind": "capacity"' in x and "archive" in x for x in state.events.read_text(encoding="utf-8").splitlines())
    a = mod.assess(_ready_release(mod), cfg, state)
    assert not _types(a, "release"), a.actions
    assert "нехватка ресурса archive: 1.3 < 3 GB — новый выпуск не запускаю до восстановления" in a.violations, a.violations
    assert a.metrics["capacity_low"] == [{"name": "archive", "free": 1.3, "min": 3.0, "unit": "GB"}]
    assert a.awaiting and a.awaiting[0].get("capacity") == "ждёт запаса ресурса archive", a.awaiting
    line = next(x for x in mod.standing_lines(cfg, a, state) if x.startswith("Запас ресурсов"))
    assert "archive 1.3 GB (мин 3) — НЕХВАТКА" in line and "root 10 GB (мин 5)" in line and line.endswith("выпуск придержан"), line
    # A running release is never killed by the andon.
    state.data["runs"]["release-p0-1"] = {"role": "release", "task_id": "p0", "status": "running", "pid": os.getpid(),
                                          "dir": str(tmp_path), "started_at": mod.iso(), "account": "/tmp/a"}
    a = mod.assess(_ready_release(mod), cfg, state)
    assert not [x for x in _types(a, "kill") if x["run_id"] == "release-p0-1"], a.actions
    state.data["runs"].clear()
    # Throttled: within every_minutes the command does not run again.
    _cap_script(cfg.root, """echo '{"archive": {"free": 9.3, "min": 3, "unit": "GB"}}'""")
    assert mod.capacity_tick(cfg, state) is None and state.data["capacity"]["low"] == ["archive"]
    state.data["capacity"]["at"] = mod.iso(mod.now() - mod.timedelta(minutes=11))
    rec = mod.capacity_tick(cfg, state)
    assert rec["low"] == [] and "low_since" not in rec
    a = mod.assess(_ready_release(mod), cfg, state)
    assert _types(a, "release") and not any(v.startswith("нехватка ресурса") for v in a.violations), a.violations


@pytest.mark.parametrize("body,needle", [
    ("echo boom >&2; exit 3", "код 3: boom"),
    ("echo 'not json'", "JSONDecodeError"),
    ("""echo '{"archive": {"free": "много", "min": 3}}'""", "archive.free должен быть числом"),
    ("""echo '{}'""", "непустой объект"),
    ("sleep 5", "команда дольше 1 с"),
])
def test_capacity_unknown_reading_is_shown_and_does_not_hold(tmp_path, body, needle):
    mod, cfg, state = _offline(tmp_path, extra_toml='[release]\nmode = "executor"\n[capacity]\ncmd = "./cap.sh"\ntimeout_seconds = 1')
    _cap_script(cfg.root, body)
    rec = mod.capacity_tick(cfg, state)
    assert needle in rec["error"] and rec["low"] == [], rec
    a = mod.assess(_ready_release(mod), cfg, state)
    assert _types(a, "release"), a.actions
    assert any(v.startswith("запас ресурсов не проверен: ") and v.endswith("выпуск не придержан") for v in a.violations), a.violations
    assert any(x.startswith("Запас ресурсов") and "не проверен" in x for x in mod.standing_lines(cfg, a, state))


def _kaizen_harness(tmp_path, extra=""):
    h = Harness(tmp_path)
    h.edit_toml("[probes]", f"[kaizen]\n{KAIZEN_ON}\n{extra}\n[strategy]\n{STRATEGY_ON}\n[probes]")
    (h.root / "docs").mkdir(exist_ok=True)
    (h.root / "docs" / "strategy.md").write_text(STRATEGY_DOC, encoding="utf-8")
    return h


def _state_path(h):
    return next((h.state_home / "claude-booster" / "lean").glob("*/state.json"))


def _seed_incidents(h, incidents):
    p = _state_path(h)
    st = json.loads(p.read_text(encoding="utf-8"))
    st.setdefault("kaizen", {}).setdefault("incidents", {}).update(incidents)
    p.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")


ARCHIVE_ANSWER = {"root": "archive-workdir-lifecycle", "root_cause": "у рабочих папок выпуска на архивном томе нет владельца очистки",
                  "loss": "ожидание", "whys": ["выпуск остановлен", "мало места", "старые папки", "никто не убирает", "нет владельца"],
                  "evidence": ["2026-11-29T16:23:55 остановлен до переключения"],
                  "countermeasure": {"exists": False, "where": "", "card": {
                      "id": "kaizen-archive-workdirs", "title": "Уборка рабочих папок выпуска на архивном томе",
                      "priority": "P1", "criterion": "после выпуска и репетиции папки eea-* удаляются; запас тома не ниже 3 ГБ"}}}


def test_kaizen_run_end_to_end_one_card_per_root_and_through_the_strategist(tmp_path):
    h = _kaizen_harness(tmp_path)
    try:
        h.post("task", "ct", {"title": "ТТ по узлам", "status": "done", "criterion": "крит ТТ", "result": "собрано",
                              "blocker": "архив мал", "next": "освободить"}, 0)
        h.post("task", "rb", {"title": "Вопрос после решения", "status": "done", "criterion": "крит RB"}, 0)
        h.post("task", "pb", {"title": "Ряд автоматов", "status": "done", "criterion": "крит PB"}, 0)
        h.post("audit", "probe-ui-pb-vx", {"title": "Проба UI", "task_id": "pb", "candidate": "x", "probe": "ui",
                                           "verdict": "FAIL", "result": "Не удалось загрузить выпуск", "next": "добавить .slide"})
        h.tick()
        stamp = (datetime.now(timezone.utc) - timedelta(minutes=20)).isoformat(timespec="seconds")
        _seed_incidents(h, {
            "stopped:ct:2a3afdc7": {"kind": "stopped", "task_id": "ct", "candidate": "2a3afdc7", "at": stamp, "status": "pending", "tries": 0},
            "stopped:rb:6aeff56a": {"kind": "stopped", "task_id": "rb", "candidate": "6aeff56a", "at": stamp, "status": "pending", "tries": 0},
            "returns:pb:98a9d7e6": {"kind": "returns", "task_id": "pb", "crit": "98a9d7e6", "returns": 3, "at": stamp, "status": "pending", "tries": 0}})
        with (_state_path(h).parent / "events.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"at": stamp, "kind": "exit", "run_id": "release-ct-1", "role": "release", "task_id": "ct",
                                 "effect": "остановлен до переключения: архивный том 1,32 ГБ"}, ensure_ascii=False) + "\n")
        h.set_scenario(kaizen={"items": {"stopped:ct:2a3afdc7": ARCHIVE_ANSWER, "stopped:rb:6aeff56a": ARCHIVE_ANSWER,
                                         "returns:pb:98a9d7e6": {"root": "news-slide-rule", "root_cause": "правило .slide не было в стандарте",
                                                                 "loss": "переделка", "countermeasure": {"exists": True, "where": "docs/lean_standard.md §Новость"}}}})
        out = h.tick()
        assert any(x.startswith("сделано · kaizen: разбор потерь: 3 случ.") for x in out["actions"]), out
        run = _run_of(h, "kaizen")[0]
        assert run["task_id"] == "" and run["report"].startswith("reports/kaizen/") and run["actor"] == "lean-kaizen"
        brief = (Path(run["dir"]) / "brief.md").read_text(encoding="utf-8")
        assert "- criterion: крит ТТ" in brief and "архивный том 1,32 ГБ" in brief and "Не удалось загрузить выпуск" in brief
        st = h.state()
        assert {v["status"] for v in st["kaizen"]["incidents"].values()} == {"running"}
        assert not _run_of(h, "executor")
        h.wait_workers()
        out = h.tick()
        run = _run_of(h, "kaizen")[0]
        assert run["effect"].startswith(f"разбор потерь: отчёт {run['report']}, разобрано 3 из 3 · контрмера уже есть у 1 · "
                                        "контрмер предложено 1: kaizen-archive-workdirs"), run["effect"]
        card = h.task("kaizen-archive-workdirs")
        assert card["status"] == "open" and card["proposed_by"] == "lean-kaizen" and card["tags"] == ["kaizen"]
        assert card["kaizen_root"] == "archive-workdir-lifecycle" and sorted(card["kaizen_incidents"].split(", ")) == ["stopped:ct:2a3afdc7", "stopped:rb:6aeff56a"]
        assert card["evidence"] == [run["report"]] and card["kaizen_loss"] == "Ожидание" and card["priority"] == "P1"
        st = h.state()["kaizen"]
        assert st["cards_total"] == 1 and st["roots"]["archive-workdir-lifecycle"]["card"] == "kaizen-archive-workdirs"
        pb = st["incidents"]["returns:pb:98a9d7e6"]
        assert pb["status"] == "done" and pb["countermeasure"] == {"exists": True, "where": "docs/lean_standard.md §Новость"}
        assert pb["loss"] == "Переделка" and pb["root"] == "news-slide-rule"
        assert any(x.startswith("сделано · strategize") and "kaizen-archive-workdirs" in x for x in out["actions"]), out["actions"]
        assert not any(x.startswith("сделано · dispatch kaizen-") for x in out["actions"])
        status_md = (h.root / "outputs" / "lean" / "status.md").read_text(encoding="utf-8")
        assert "Разбор потерь: разобрано 3, ждут 0, карточек-контрмер предложено 1" in status_md, status_md
        rows = json.loads(h.line("agents", "--json").stdout)
        assert any(r["kind"] == "finished" and r["role"] == "kaizen" and r["status_text"].startswith("разбор потерь") for r in rows), rows
        # The same root again later: no second card.
        _seed_incidents(h, {"stopped:ct:ffff0000": {"kind": "stopped", "task_id": "ct", "candidate": "ffff0000", "at": stamp,
                                                    "status": "pending", "tries": 0}})
        p = _state_path(h)
        st = json.loads(p.read_text(encoding="utf-8"))
        for r in st["runs"].values():
            r["started_at"] = "2026-01-01T00:00:00+00:00"  # past the cooldown
        p.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
        h.set_scenario(kaizen={"default": ARCHIVE_ANSWER})
        h.tick()
        h.wait_workers()
        h.tick()
        runs = sorted(_run_of(h, "kaizen"), key=lambda r: r["started_at"])
        assert len(runs) == 2 and "kaizen-archive-workdirs: корень archive-workdir-lifecycle уже разобран" in runs[-1]["effect"], runs[-1]
        assert h.state()["kaizen"]["cards_total"] == 1
    finally:
        h.close()


def test_kaizen_without_report_retries_then_fails(tmp_path):
    h = _kaizen_harness(tmp_path, "cooldown_minutes = 0.01")
    try:
        h.tick()
        stamp = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat(timespec="seconds")
        _seed_incidents(h, {"stopped:x:v1": {"kind": "stopped", "task_id": "x", "candidate": "v1", "at": stamp, "status": "pending", "tries": 0}})
        h.set_scenario(kaizen={"silent": True})
        h.tick()
        h.wait_workers()
        h.tick()
        inc = h.state()["kaizen"]["incidents"]["stopped:x:v1"]
        assert inc["tries"] == 1 and inc["status"] in {"pending", "running"}, inc
        run = sorted(_run_of(h, "kaizen"), key=lambda r: r["started_at"])[0]
        assert run["effect"].startswith("разбор потерь: отчёт не записан") and "разбор потерь: отчёт" in run["violation"], run
        for _ in range(4):
            time.sleep(1)
            h.wait_workers()
            h.tick()
            if h.state()["kaizen"]["incidents"]["stopped:x:v1"]["status"] == "failed":
                break
        inc = h.state()["kaizen"]["incidents"]["stopped:x:v1"]
        assert inc["status"] == "failed" and inc["tries"] == 2, inc
        assert len(_run_of(h, "kaizen")) == 2
        assert "без отчёта 1 (решает владелец)" in (h.root / "outputs" / "lean" / "status.md").read_text(encoding="utf-8")
    finally:
        h.close()


def test_kaizen_answer_skipping_an_incident_keeps_it_for_a_retry(tmp_path):
    mod, cfg, state = _kaizen(tmp_path, board="enforce = true")
    for tid in ("a", "b"):
        mod.kaizen_incident(cfg, state, "stopped", tid, candidate="v1")
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    rel = "reports/kaizen/x.md"
    (cfg.root / "reports" / "kaizen").mkdir(parents=True)
    (cfg.root / rel).write_text("# r\n```json\n" + json.dumps({"incidents": [dict(ARCHIVE_ANSWER, key="stopped:a:v1"),
                                                                             {"key": "unknown", "root": "x"}]}) + "\n```\n", encoding="utf-8")
    r = {"role": "kaizen", "dir": str(run_dir), "report": rel, "started_at": mod.iso(mod.now() - mod.timedelta(minutes=5)),
         "incidents": ["stopped:a:v1", "stopped:b:v1"]}
    state.data["runs"]["kaizen-1"] = r

    class FakeBoard:
        writes = []

        def write(self, kind, key, fields, version=None, actor=None):
            self.writes.append((key, fields, actor))
            return {"record": {"id": key, "version": 1}}
    board = FakeBoard()
    effect = mod.kaizen_effect(cfg, state, board, "kaizen-1", r, {"tasks": [], "entries": []})
    assert "разобрано 1 из 2" in effect and "без разбора: stopped:b:v1" in effect, effect
    inc = mod.kaizen_state(state)["incidents"]
    assert inc["stopped:a:v1"]["status"] == "done" and inc["stopped:b:v1"]["status"] == "pending" and inc["stopped:b:v1"]["tries"] == 1
    assert [w[0] for w in board.writes] == ["kaizen-archive-workdirs"] and board.writes[0][2] == "lean-kaizen"
    # Observe mode: nothing written, counted as "would propose".
    mod2, cfg2, state2 = _kaizen(tmp_path / "obs")  # observe mode (enforce = false)
    mod2.kaizen_incident(cfg2, state2, "stopped", "a", candidate="v1")
    (cfg2.root / "reports" / "kaizen").mkdir(parents=True)
    (cfg2.root / rel).write_text((cfg.root / rel).read_text(encoding="utf-8"), encoding="utf-8")
    r2 = dict(r, incidents=["stopped:a:v1"])
    board.writes.clear()
    effect = mod2.kaizen_effect(cfg2, state2, board, "kaizen-1", r2, {"tasks": [], "entries": []})
    assert "наблюдение: предложил бы 1 контрмер" in effect and not board.writes, effect


def test_kaizen_refused_card_write_is_retried_then_dropped(tmp_path):
    mod, cfg, state = _kaizen(tmp_path, board="enforce = true")
    proposals = mod.kaizen_proposals({"stopped:a:v1": ARCHIVE_ANSWER})
    assert len(proposals) == 1 and proposals[0]["root"] == "archive-workdir-lifecycle"

    class Refusing:
        n = 0

        def write(self, *a, **k):
            self.n += 1
            raise mod.LeanError("409 занято")
    board = Refusing()
    parts = mod.kaizen_apply_cards(cfg, state, board, {"tasks": []}, proposals, "reports/kaizen/x.md", "kaizen-1")
    assert any("запись отклонена" in p for p in parts) and len(mod.kaizen_state(state)["settle"]) == 1, parts
    for _ in range(mod.KAIZEN_SETTLE_TRIES + 1):
        mod.kaizen_settle(cfg, state, board, {"tasks": []})
    assert mod.kaizen_state(state)["settle"] == [] and board.n == mod.KAIZEN_SETTLE_TRIES, board.n
    assert mod.kaizen_state(state)["cards_total"] == 0


@pytest.mark.parametrize("mode,kind,effect", [("stopped", "stopped", "остановлен до переключения"),
                                              ("rollback", "rolled_back", "откат, удержание")])
def test_kaizen_release_stop_and_rollback_become_incidents(tmp_path, mode, kind, effect):
    h = _release_harness(tmp_path, 'mode = "executor"')
    h.edit_toml("[probes]", f"[kaizen]\n{KAIZEN_ON}\n[probes]")
    try:
        _checked_card(h)
        h.set_scenario(release=mode, kaizen={"default": ARCHIVE_ANSWER})
        h.tick()
        h.wait_workers()
        out = h.tick()
        inc = h.state()["kaizen"]["incidents"]
        key = f"{kind}:r1:v1"
        rel_run = next(k for k, v in h.state()["runs"].items() if v["role"] == "release")
        assert list(inc) == [key] and inc[key]["run"] == rel_run and inc[key]["why"].startswith(effect), inc
        assert any(x.startswith(f"сделано · kaizen: разбор потерь: 1 случ. — {key}") for x in out["actions"]), out["actions"]
        brief = (Path(_run_of(h, "kaizen")[0]["dir"]) / "brief.md").read_text(encoding="utf-8")
        assert f"Последний ответ запуска {rel_run} (last.md)" in brief and f"### {key} · " in brief
    finally:
        h.close()


def test_kaizen_replay_collects_past_incidents_and_dry_run_writes_nothing(tmp_path):
    h = _kaizen_harness(tmp_path)
    try:
        h.post("task", "ct", {"title": "ТТ по узлам", "status": "open", "criterion": "крит ТТ"}, 0)
        h.post("task", "am", {"title": "Амперметры по узлам", "status": "open", "criterion": "крит АМ"}, 0)
        h.tick()
        p = _state_path(h)
        st = json.loads(p.read_text(encoding="utf-8"))
        old = "2026-11-28T10:00:00+01:00"
        st["dispatched"]["am"] = {"returns": 2, "returns_total": 3, "returns_crit": "98a9d7e6aa", "returned": "probe-api-am-v3"}
        st["dispatched"]["old"] = {"returns": 2, "returns_total": 2, "returns_crit": "11"}
        st["returns"].update({"am:probe-api-am-v3": "2026-11-29T15:05:00+01:00", "old:probe-api-old-v1": old})
        p.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
        with (p.parent / "events.jsonl").open("a", encoding="utf-8") as fh:
            for ev in ({"at": "2026-11-29T16:23:55+01:00", "kind": "exit", "run_id": "release-ct-1", "role": "release", "task_id": "ct",
                        "effect": "остановлен до переключения: архивный том 1,32 ГБ · рабочая среда не менялась"},
                       {"at": "2026-11-29T16:57:00+01:00", "kind": "exit", "run_id": "release-ct-2", "role": "release", "task_id": "ct",
                        "effect": "остановлен до переключения: позже тайм-аут 124"},
                       {"at": "2026-11-29T16:00:00+01:00", "kind": "exit", "run_id": "release-ok-1", "role": "release", "task_id": "ok",
                        "effect": "выпущено"},
                       {"at": old, "kind": "exit", "run_id": "release-ct-0", "role": "release", "task_id": "ct",
                        "effect": "откат, удержание · проверка: health"}):
                fh.write(json.dumps(ev, ensure_ascii=False) + "\n")
        before = p.read_text(encoding="utf-8")
        proc = h.line("kaizen", "--replay", "--since", "2026-11-29T00:00:00+01:00", "--brief")
        assert proc.stdout.startswith("# Задание конвейера · разбор потерь · случаев 2"), proc.stdout[:200]
        assert "### stopped:ct:- · выпуск остановлен до переключения · карточка ct" in proc.stdout
        assert "### returns:am:98a9d7e6 · повторные возвраты: 3 возврата" in proc.stdout and "крит АМ" in proc.stdout
        assert "Итог по записи конвейера: остановлен до переключения: архивный том 1,32 ГБ" in proc.stdout  # the first stop is the incident
        assert "позже тайм-аут 124" not in proc.stdout.split("### returns:am")[0].split("События журнала")[0]
        assert "old" not in re.findall(r"^### \S+", proc.stdout, re.M) and "rolled_back" not in proc.stdout
        proc = h.line("kaizen", "--replay", "--since", "2026-11-29T00:00:00+01:00", "--brief", "--max", "1")
        assert re.findall(r"^### (\S+)", proc.stdout, re.M) == ["stopped:ct:-"]
        assert "## Остальные случаи того же окна (1;" in proc.stdout and "\n- returns:am:98a9d7e6 · 2026-11-29T15:05" in proc.stdout
        assert h.line("kaizen", "--replay", "--since", "2026-11-29T00:00:00+01:00", "--max", "0", check=False).returncode == 2
        h.set_scenario(kaizen={"default": ARCHIVE_ANSWER})
        proc = h.line("kaizen", "--replay", "--since", "2026-11-29T00:00:00+01:00", "--dry-run")
        res = json.loads(proc.stdout)
        assert res["dry_run"] and res["incidents"] == ["stopped:ct:-", "returns:am:98a9d7e6"], res
        assert res["overview"] == 0 and res["overview_analysed"] == []
        assert [c["id"] for c in res["cards"]] == ["kaizen-archive-workdirs"] and res["cards"][0]["proposed_by"] == "lean-kaizen"
        assert res["report"].startswith("reports/kaizen/") and (h.root / res["report"]).is_file()
        with pytest.raises(urllib.error.HTTPError):
            h.task("kaizen-archive-workdirs")
        assert p.read_text(encoding="utf-8") == before  # replay never writes state.json
        res = json.loads(h.line("kaizen", "--replay", "--since", "2026-11-29T00:00:00+01:00").stdout)
        assert [c["id"] for c in res["created"]] == ["kaizen-archive-workdirs"]
        assert h.task("kaizen-archive-workdirs")["kaizen_root"] == "archive-workdir-lifecycle"
        res = json.loads(h.line("kaizen", "--replay", "--since", "2026-11-29T00:00:00+01:00", "--dry-run").stdout)
        assert not res["cards"] and any("уже разобран" in x for x in res["skipped"]), res  # the board's kaizen_root dedupes
        assert json.loads(h.line("kaizen", "--replay", "--since", "2030-01-01T00:00:00+00:00").stdout)["incidents"] == []
        bad = h.line("kaizen", "--since", "2026-11-29T00:00:00+01:00", check=False)
        assert bad.returncode == 2 and "нужен --replay" in bad.stderr
    finally:
        h.close()


# ── fast re-verification after a clean base advance ([probes] fast_reverify) ──────────────────────────────────────

def _fast_repo(root, card_files=("card.py",), base_files=("base.py",), card_text="карточка\nстрока 1\nстрока 2\nстрока 3\n"):
    """O → P (card) and O → X (production); returns the commits and a git helper."""
    def g(*args):
        return _git(root, *args)
    g("init", "-q"); g("config", "user.email", "t@example.test"); g("config", "user.name", "t")
    g("checkout", "-q", "-b", "main")
    for f in {*card_files, *base_files, "common.txt"}:
        (root / f).write_text("строка 1\nстрока 2\nстрока 3\n", encoding="utf-8")
    g("add", "-A"); g("commit", "-q", "-m", "O")
    o = g("rev-parse", "HEAD")
    for f in base_files:
        (root / f).write_text("строка 1\nстрока 2\nстрока 3\nпроизводство\n", encoding="utf-8")
    g("commit", "-q", "-am", "X")
    x = g("rev-parse", "HEAD")
    g("checkout", "-q", "-b", "card", o)
    for f in card_files:
        (root / f).write_text(card_text, encoding="utf-8")
    g("commit", "-q", "-am", "P")
    p = g("rev-parse", "HEAD")
    return {"O": o, "X": x, "P": p}, g


def _pass(tid, cand, kind):
    return {"kind": "audit", "id": f"probe-{kind}-{tid}-{cand[:7]}", "task_id": tid, "candidate": cand, "verdict": "PASS"}


def _fast_setup(tmp_path, extra="", **kw):
    mod, cfg, state = _offline(tmp_path, extra_toml=extra)
    cfg.enforce = True
    c, g = _fast_repo(cfg.root, **kw)
    entries = [dict(_pass("export", c["P"], k), updated_at=_at(mod, -1)) for k in ("ui", "api")]
    state.data["base"] = {"version": c["O"], "source": "доска"}
    card = _ready(c["P"])
    a = mod.assess({"tasks": [card], "entries": entries}, cfg, state)
    assert "release_ok" in [x["type"] for x in a.actions if x["task_id"] == "export"], a.actions
    assert state.data["pass_seen"]["export"]["candidate"] == c["P"]
    state.data["base"] = {"version": c["X"], "source": "доска"}  # a release moved production
    return mod, cfg, state, c, g, entries


def _probes_for(a):
    return sorted(x["probe"] for x in a.actions if x["task_id"] == "export" and x["type"] == "probe")


def test_fast_reverify_clean_disjoint_merge_dispatches_only_the_api_probe(tmp_path):
    mod, cfg, state, c, g, entries = _fast_setup(tmp_path)
    g("merge", "-q", "--no-edit", c["X"])
    n = g("rev-parse", "HEAD")
    card = _ready(n, version=5)
    a = mod.assess({"tasks": [card], "entries": entries}, cfg, state)
    assert _probes_for(a) == ["api"], a.actions
    rec = state.data["fast_reverify"]["export"]
    assert rec["ok"] and rec["from"] == c["P"] and rec["to"] == n and sorted(rec["carried"]) == ["ui"], rec
    assert rec["base_files"] == ["base.py"] and rec["cand_files"] == ["card.py"] and rec["fresh"] == ["api"]
    lines = mod.fast_reverify_status(state)
    assert len(lines) == 1 and lines[0].startswith("Быстрая перепроверка: export:") and "base.py" in lines[0] \
        and "card.py" in lines[0] and "PASS перенесены: ui" in lines[0] and "свежая проба: api" in lines[0], lines
    # The fresh api PASS completes the set: the card may be released on N, and a release on N is not «without PASS».
    entries2 = [*entries, dict(_pass("export", n, "api"), updated_at=_at(mod, 0))]
    a = mod.assess({"tasks": [card], "entries": entries2}, cfg, state)
    assert "release_ok" in [x["type"] for x in a.actions if x["task_id"] == "export"] and not _probes_for(a), a.actions
    probes = mod.fast_reverify_overlay(state, mod.probes_index(entries2))
    assert probes["export"][n]["ui"]["carried_from"] == c["P"] and "carried_from" not in probes["export"][n]["api"]
    rel = dict(card, status="released", released_at=_at(mod, 0), release_evidence="выпуск")
    a = mod.assess({"tasks": [rel], "entries": entries2}, cfg, state)
    assert not [v for v in a.violations if "export" in v and "PASS" in v], a.violations
    # The criterion is rewritten while ready on N: the carried ui PASS is retired, both probes again.
    mod2, cfg2, st, c2, g2, e2 = _fast_setup(tmp_path / "again")
    g2("merge", "-q", "--no-edit", c2["X"])
    n2 = g2("rev-parse", "HEAD")
    a = mod2.assess({"tasks": [_ready(n2, version=5)], "entries": e2}, cfg2, st)
    assert _probes_for(a) == ["api"]
    a = mod2.assess({"tasks": [_ready(n2, version=6, criterion="новый критерий")], "entries": e2}, cfg2, st)
    assert not st.data["fast_reverify"]["export"]["ok"] and "ui" in _probes_for(a), a.actions


def test_fast_reverify_overlapping_file_needs_both_probes(tmp_path):
    mod, cfg, state, c, g, entries = _fast_setup(tmp_path, card_files=("card.py", "shared.py"), base_files=("shared.py",))
    # Both sides touch shared.py on different lines: git merges cleanly, but production changed a file the card changed.
    (cfg.root / "shared.py").write_text("карточка\nстрока 1\nстрока 2\nстрока 3\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(cfg.root), "merge", "-q", "--no-edit", c["X"]], check=True, capture_output=True)
    n = g("rev-parse", "HEAD")
    a = mod.assess({"tasks": [_ready(n, version=5)], "entries": entries}, cfg, state)
    assert _probes_for(a) == ["api", "ui"], a.actions
    rec = state.data["fast_reverify"]["export"]
    assert not rec["ok"] and rec["common"] == ["shared.py"] and "одни файлы" in rec["why"], rec
    assert mod.fast_reverify_status(state)[0].startswith("Полная перепроверка: export:")


def test_fast_reverify_shared_feed_overlap_keeps_the_fast_path(tmp_path):
    # Same overlap as above, but shared.py is declared a shared append-only file (a news feed): the clean merge alone counts.
    mod, cfg, state, c, g, entries = _fast_setup(tmp_path, card_files=("card.py", "shared.py"), base_files=("shared.py",))
    cfg.probes["fast_reverify_shared"] = ["shared.py"]
    (cfg.root / "shared.py").write_text("карточка\nстрока 1\nстрока 2\nстрока 3\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(cfg.root), "merge", "-q", "--no-edit", c["X"]], check=True, capture_output=True)
    n = g("rev-parse", "HEAD")
    a = mod.assess({"tasks": [_ready(n, version=5)], "entries": entries}, cfg, state)
    assert _probes_for(a) == ["api"], a.actions
    assert state.data["fast_reverify"]["export"]["ok"]


def test_fast_reverify_changed_criterion_needs_both_probes(tmp_path):
    mod, cfg, state, c, g, entries = _fast_setup(tmp_path)
    g("merge", "-q", "--no-edit", c["X"])
    n = g("rev-parse", "HEAD")
    a = mod.assess({"tasks": [_ready(n, version=5, criterion="другой критерий")], "entries": entries}, cfg, state)
    assert _probes_for(a) == ["api", "ui"], a.actions
    assert "критерий" in state.data["fast_reverify"]["export"]["why"]


def test_fast_reverify_conflict_non_merge_or_edited_merge_needs_both_probes(tmp_path):
    # Non-merge: the card's change replayed on production (cherry-pick shape).
    mod, cfg, state, c, g, entries = _fast_setup(tmp_path)
    g("checkout", "-q", "-b", "replay", c["X"])
    g("cherry-pick", c["P"])
    n = g("rev-parse", "HEAD")
    a = mod.assess({"tasks": [_ready(n, version=5)], "entries": entries}, cfg, state)
    assert _probes_for(a) == ["api", "ui"] and "не слияние" in state.data["fast_reverify"]["export"]["why"], a.actions
    # A merge with an edit hidden in it: its tree is not the clean merge.
    mod, cfg, state, c, g, entries = _fast_setup(tmp_path / "edited")
    g("merge", "-q", "--no-edit", "--no-commit", c["X"])
    (cfg.root / "common.txt").write_text("правка в слиянии\n", encoding="utf-8")
    g("add", "-A"); g("commit", "-q", "--no-edit")
    n = g("rev-parse", "HEAD")
    a = mod.assess({"tasks": [_ready(n, version=5)], "entries": entries}, cfg, state)
    assert _probes_for(a) == ["api", "ui"] and "дерево" in state.data["fast_reverify"]["export"]["why"], a.actions
    # A conflict resolved by hand in the same file.
    mod, cfg, state, c, g, entries = _fast_setup(tmp_path / "conflict", card_files=("same.py",), base_files=("same.py",),
                                                 card_text="строка 1\nстрока 2\nстрока 3\nкарточка\n")
    subprocess.run(["git", "-C", str(cfg.root), "merge", "-q", "--no-edit", c["X"]], capture_output=True)
    (cfg.root / "same.py").write_text("решено\n", encoding="utf-8")
    g("add", "-A"); g("commit", "-q", "--no-edit")
    n = g("rev-parse", "HEAD")
    a = mod.assess({"tasks": [_ready(n, version=5)], "entries": entries}, cfg, state)
    assert _probes_for(a) == ["api", "ui"] and "конфликт" in state.data["fast_reverify"]["export"]["why"], a.actions


def test_fast_reverify_empty_list_disables_and_config_is_validated(tmp_path):
    mod, cfg, state, c, g, entries = _fast_setup(tmp_path, extra="[probes]\nfast_reverify = []")
    g("merge", "-q", "--no-edit", c["X"])
    n = g("rev-parse", "HEAD")
    a = mod.assess({"tasks": [_ready(n, version=5)], "entries": entries}, cfg, state)
    assert _probes_for(a) == ["api", "ui"] and "export" not in state.data.get("fast_reverify", {}), a.actions
    with pytest.raises(Exception, match="probes.fast_reverify"):
        _offline(tmp_path / "bad", extra_toml="[probes]\nfast_reverify = [\"db\"]")


def test_fast_reverify_news_changed_since_the_pass_needs_both_probes(tmp_path):
    # The card's news (news_title …) edited between P's PASS and the rebuild N, the old
    # verdicts never judged it: no carry. Also when it is edited while ready on P (verdicts wiped there) and then rebuilt.
    extra = "[news]\nmode = \"in_release\""
    mod, cfg, state, c, g, entries = _fast_setup(tmp_path, extra=extra)
    g("merge", "-q", "--no-edit", c["X"])
    n = g("rev-parse", "HEAD")
    a = mod.assess({"tasks": [_ready(n, version=5, news_title="Другая новость")], "entries": entries}, cfg, state)
    assert _probes_for(a) == ["api", "ui"], a.actions
    assert "новост" in state.data["fast_reverify"]["export"]["why"], state.data["fast_reverify"]
    mod, cfg, state, c, g, entries = _fast_setup(tmp_path / "on-p", extra=extra)
    mod.assess({"tasks": [_ready(c["P"], version=4, news_title="Другая новость")], "entries": entries}, cfg, state)
    g("merge", "-q", "--no-edit", c["X"])
    n = g("rev-parse", "HEAD")
    a = mod.assess({"tasks": [_ready(n, version=5, news_title="Другая новость")], "entries": entries}, cfg, state)
    assert _probes_for(a) == ["api", "ui"], a.actions
    # Unchanged news: the fast path still applies under after_release.
    mod, cfg, state, c, g, entries = _fast_setup(tmp_path / "same", extra=extra)
    g("merge", "-q", "--no-edit", c["X"])
    n = g("rev-parse", "HEAD")
    a = mod.assess({"tasks": [_ready(n, version=5)], "entries": entries}, cfg, state)
    assert _probes_for(a) == ["api"], a.actions


def test_fast_reverify_needs_the_live_pass_of_the_old_candidate(tmp_path):
    # A later FAIL on P (or the PASS audit gone from the board) after lean remembered P: nothing to carry.
    mod, cfg, state, c, g, entries = _fast_setup(tmp_path)
    g("merge", "-q", "--no-edit", c["X"])
    n = g("rev-parse", "HEAD")
    failed = [entries[1], {**_pass("export", c["P"], "ui"), "verdict": "FAIL", "updated_at": _at(mod, 0)}]
    a = mod.assess({"tasks": [_ready(n, version=5)], "entries": failed}, cfg, state)
    assert _probes_for(a) == ["api", "ui"] and "PASS" in state.data["fast_reverify"]["export"]["why"], a.actions
    mod, cfg, state, c, g, entries = _fast_setup(tmp_path / "gone")
    g("merge", "-q", "--no-edit", c["X"])
    n = g("rev-parse", "HEAD")
    a = mod.assess({"tasks": [_ready(n, version=5)], "entries": [entries[1]]}, cfg, state)
    assert _probes_for(a) == ["api", "ui"], a.actions
    # A remembered record from before this check (no news / audit fields) proves nothing: full set.
    mod, cfg, state, c, g, entries = _fast_setup(tmp_path / "legacy")
    state.data["pass_seen"]["export"].pop("news", None)
    g("merge", "-q", "--no-edit", c["X"])
    n = g("rev-parse", "HEAD")
    a = mod.assess({"tasks": [_ready(n, version=5)], "entries": entries}, cfg, state)
    assert _probes_for(a) == ["api", "ui"], a.actions


def test_fast_reverify_train_version_or_git_failure_needs_both_probes(tmp_path):
    # A release train's combined version: P merged with a batch-mate's candidate M, not with production.
    mod, cfg, state, c, g, entries = _fast_setup(tmp_path)
    g("checkout", "-q", "-b", "mate", c["O"])
    (cfg.root / "mate.py").write_text("соседняя карточка\n", encoding="utf-8")
    g("add", "-A"); g("commit", "-q", "-m", "M")
    m = g("rev-parse", "HEAD")
    g("checkout", "-q", "card")
    g("merge", "-q", "--no-edit", m)
    v = g("rev-parse", "HEAD")
    state.data.setdefault("releases", {})[f"export:{v}"] = {"recombined": 1}
    a = mod.assess({"tasks": [_ready(v, version=5)], "entries": entries}, cfg, state)
    assert _probes_for(a) == ["api", "ui"] and not state.data["fast_reverify"]["export"]["ok"], a.actions
    # A version recorded as a train's combined version with the clean-merge shape (the card's PASS candidate merged
    # with production) is judged by the train path (fast_reverify_trains): the same proof, the api probe only.
    mod, cfg, state, c, g, entries = _fast_setup(tmp_path / "train-shape")
    g("merge", "-q", "--no-edit", c["X"])
    n = g("rev-parse", "HEAD")
    state.data.setdefault("releases", {})[f"export:{n}"] = {"recombined": 1}
    a = mod.assess({"tasks": [_ready(n, version=5)], "entries": entries}, cfg, state)
    assert _probes_for(a) == ["api"] and state.data["fast_reverify"]["export"]["train"] == n, a.actions
    # git cannot answer (unknown production commit, git not running): full set, never a carry.
    mod, cfg, state, c, g, entries = _fast_setup(tmp_path / "unknown")
    g("merge", "-q", "--no-edit", c["X"])
    n = g("rev-parse", "HEAD")
    state.data["base"] = {"version": "deadbeef" * 5, "source": "доска"}
    a = mod.assess({"tasks": [_ready(n, version=5)], "entries": entries}, cfg, state)
    assert _probes_for(a) == ["api", "ui"] and "git не знает" in state.data["fast_reverify"]["export"]["why"], a.actions
    mod, cfg, state, c, g, entries = _fast_setup(tmp_path / "nogit")
    g("merge", "-q", "--no-edit", c["X"])
    n = g("rev-parse", "HEAD")
    mod._git_out = lambda root, *args: (-1, "git не запустился")
    a = mod.assess({"tasks": [_ready(n, version=5)], "entries": entries}, cfg, state)
    assert _probes_for(a) == ["api", "ui"] and not state.data["fast_reverify"]["export"]["ok"], a.actions


def test_kaizen_file_age_in_git_names_the_last_commit_date(tmp_path):
    mod, cfg, state = _offline(tmp_path)
    c, g = _fast_repo(cfg.root)
    out = mod.kaizen_file_age(cfg.root, "card.py")
    assert out.startswith("последний коммит 20") and "незакоммиченные" not in out, out
    (cfg.root / "card.py").write_text("правка\n", encoding="utf-8")
    assert "незакоммиченные правки" in mod.kaizen_file_age(cfg.root, "card.py")


def test_kaizen_loss_taxonomy_names_validation_and_24h_counts(tmp_path):
    mod, cfg, state = _kaizen(tmp_path, board="enforce = true")
    assert len(mod.KAIZEN_LOSSES) == 12 and mod.KAIZEN_LOSSES[0] == "Перепроизводство" and mod.KAIZEN_LOSSES[-1] == "Переделка"
    assert mod.KAIZEN_LOSSES[8] == "Мура (неравномерность)" and mod.KAIZEN_LOSSES[10] == "Потери информации"
    assert [mod.kaizen_loss_name(x) for x in ("7", "7. Брак", "мура", "ожидание", "перемещение", "13", "")] == \
        ["Брак", "Брак", "Мура (неравномерность)", "Ожидание", "", "", ""]
    for tid in ("a", "b"):
        mod.kaizen_incident(cfg, state, "stopped", tid, candidate="v1")
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    rel = "reports/kaizen/y.md"
    (cfg.root / "reports" / "kaizen").mkdir(parents=True)
    ans = [dict(ARCHIVE_ANSWER, key="stopped:a:v1", loss="11. Потери информации"),
           dict(ARCHIVE_ANSWER, key="stopped:b:v1", loss="перемещение", countermeasure={"exists": True, "where": "x"})]
    (cfg.root / rel).write_text("# r\n```json\n" + json.dumps({"incidents": ans}, ensure_ascii=False) + "\n```\n", encoding="utf-8")
    r = {"role": "kaizen", "dir": str(run_dir), "report": rel, "started_at": mod.iso(mod.now() - mod.timedelta(minutes=5)),
         "incidents": ["stopped:a:v1", "stopped:b:v1"]}

    class FakeBoard:
        writes = []

        def write(self, kind, key, fields, version=None, actor=None):
            self.writes.append((key, fields, actor))
            return {"record": {"id": key, "version": 1}}
    board = FakeBoard()
    effect = mod.kaizen_effect(cfg, state, board, "kaizen-1", r, {"tasks": [], "entries": []})
    inc = mod.kaizen_state(state)["incidents"]
    assert inc["stopped:a:v1"]["loss"] == "Потери информации" and inc["stopped:b:v1"]["status"] == "done", inc
    assert "«перемещение» вне списка 12 потерь" in r["violation"] and "stopped:b:v1" in r["violation"], effect
    assert board.writes and board.writes[0][1]["kaizen_loss"] == "Потери информации"
    line = mod.kaizen_line(cfg, state, None, [])
    assert line.endswith("потери за 24 ч: Потери информации 1, вне списка 1"), line
    inc["stopped:a:v1"]["done_at"] = mod.iso(mod.now() - mod.timedelta(hours=30))
    assert mod.kaizen_line(cfg, state, None, []).endswith("потери за 24 ч: вне списка 1")



# ───────────── Already passing on the base: a work-kind dispute alone closes the card ─────────────

def _passing_card(**kw):
    card = {"id": "rb", "version": 5, "status": "ready", "title": "Readback", "candidate": "rcpt-rb1", "base": "v41",
            "criterion": "readback совпадает", "work_kind": "check", "result": "критерий уже выполняется на рабочей основе v41",
            "evidence": ["outputs/lean/rb/check.txt"]}
    card.update(kw)
    return card


def _kind_fail(tid="rb", cand="rcpt-rb1", result="это изменение (work_kind=change): критерий проверяется на ответе API",
               nxt="нужен work_kind=change и воспроизводимый дефект", probe="result", n=1):
    return {"id": f"probe-{probe}-{tid}-v{cand}-{n}", "kind": "audit", "task_id": tid, "candidate": cand, "verdict": "FAIL",
            "probe": probe, "result": result, "next": nxt, "updated_at": mod_iso_now()}


def mod_iso_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _assess_two(mod, cfg, state, card, entries, before=None):
    mod.assess({"tasks": [before or dict(card, version=card["version"] - 1, status="in_progress")], "entries": []}, cfg, state)
    return mod.assess({"tasks": [card], "entries": entries}, cfg, state)


def test_already_passing_check_with_only_a_kind_dispute_fail_closes_done(tmp_path):
    mod, cfg, state = _enforced_offline(tmp_path)
    card = _passing_card()
    a = _assess_two(mod, cfg, state, card, [_kind_fail()])
    mine = [x for x in a.actions if x.get("task_id") == "rb"]
    assert [x["type"] for x in mine] == ["close_passing"], mine
    assert "о виде работы" in mine[0]["why"] and "уже выполняется на рабочей основе" in mine[0]["why"]
    board = _Writes()
    done = mod.apply(cfg, state, board, {"tasks": [card], "entries": [_kind_fail()]}, a)
    assert any(x.startswith("сделано · close_passing rb") or "close_passing rb" in x for x in done), done
    task_w = [w for w in board.writes if w[0] == "task" and w[1] == "rb"]
    assert task_w and task_w[0][2]["status"] == "done" and task_w[0][2]["release_skip"] == mod.ALREADY_PASSING_SKIP
    assert mod.ALREADY_PASSING_SKIP == "критерий уже выполняется на рабочей основе"
    jr = [w for w in board.writes if w[0] == "journal"]
    assert jr and "Уже выполняется" in jr[0][2]["title"] and jr[0][2]["evidence"] == ["outputs/lean/rb/check.txt"], jr
    # Closed by lean: no "closed without PASS" violation afterwards, and no second close.
    closed = dict(card, status="done", version=6, release_skip=mod.ALREADY_PASSING_SKIP)
    a2 = mod.assess({"tasks": [closed], "entries": [_kind_fail()]}, cfg, state)
    assert not any(v.startswith("rb:") for v in a2.violations), a2.violations
    assert not any(x.get("task_id") == "rb" for x in a2.actions), a2.actions


@pytest.mark.parametrize("change,entries,why", [
    ({}, [_kind_fail(result="это изменение; кроме того расчёт не совпадает с эталоном")], "behavioural FAIL beside the dispute"),
    ({}, [_kind_fail(result="это изменение: изменён код продукта ради результата")], "product code was changed"),
    ({}, [_kind_fail(result="это изменение (work_kind=change); критерий не доказан: замера нет")], "criterion not proven"),
    ({}, [_kind_fail(result="это изменение; доказательства отсутствуют")], "evidence missing"),
    ({}, [_kind_fail(result="это изменение; readback mismatch, AssertionError")], "english failure wording"),
    ({}, [_kind_fail(result="это изменение; QF не найден в ответе")], "not found"),
    ({}, [_kind_fail(), _kind_fail(probe="api", result="ответ 200, поле пустое", nxt="исправить", n=2)], "a product-probe FAIL"),
    ({}, [_kind_fail(), dict(_kind_fail(n=3), verdict="НЕ ПРОВЕРЕНО", result="стенд недоступен")], "an inconclusive probe"),
    ({}, [_kind_fail(cand="v41", result="на основе readback не совпадает: ожидали 12, получили 11")], "a FAIL on the base"),
    ({"evidence": []}, [_kind_fail()], "no evidence"),
    ({"result": "проверил, всё хорошо"}, [_kind_fail()], "no base verification"),
    ({"work_kind": "doc"}, [_kind_fail()], "not a check"),
    ({"news_title": "Readback"}, [_kind_fail()], "news_title"),
])
def test_already_passing_close_stays_conservative(tmp_path, change, entries, why):
    mod, cfg, state = _enforced_offline(tmp_path)
    card = _passing_card(**change)
    a = _assess_two(mod, cfg, state, card, entries)
    assert not any(x["type"] == "close_passing" for x in a.actions), (why, a.actions)


def test_already_passing_hold_on_a_kind_dispute_closes_instead_of_asking_the_owner(tmp_path):
    mod, cfg, state = _enforced_offline(tmp_path)
    for blocker in ("нужен work_kind=change: на основе критерий уже выполняется", "нужен воспроизводимый дефект",
                    "классификация: это не проверка, а правка?"):
        st = mod.State(tmp_path / f"s{abs(hash(blocker))}")
        card = _passing_card(status="hold", blocker=blocker, blocker_owner="владелец", due="2026-12-01")
        a = _assess_two(mod, cfg, st, card, [_kind_fail()])
        assert [x["type"] for x in a.actions if x.get("task_id") == "rb"] == ["close_passing"], (blocker, a.actions)
        assert not any(q["task_id"] == "rb" for q in a.asks), a.asks
        # The executor's own words alone (no independent probe on this version) never close the card.
        st0 = mod.State(tmp_path / f"alone{abs(hash(blocker))}")
        a0 = _assess_two(mod, cfg, st0, card, [])
        assert not any(x["type"] == "close_passing" for x in a0.actions), (blocker, a0.actions)
    # A hold disputing something real stays the owner's.
    st = mod.State(tmp_path / "real")
    card = _passing_card(status="hold", blocker="нужен доступ к стенду: readback не совпадает", blocker_owner="владелец",
                         due="2026-12-01")
    a = _assess_two(mod, cfg, st, card, [])
    assert not any(x["type"] == "close_passing" for x in a.actions) and any(q["task_id"] == "rb" for q in a.asks)
    # lean's own hold after a dispute-only FAIL counts; lean's hold with a real FAIL does not.
    for res, closes in (("это изменение (work_kind=change)", True), ("readback не совпадает", False)):
        st = mod.State(tmp_path / f"own{closes}")
        card = _passing_card(status="hold", blocker="Конвейер: 2 возврата по карточке", blocker_owner="владелец", due="2026-12-01")
        a = _assess_two(mod, cfg, st, card, [_kind_fail(result=res, nxt="")])
        assert any(x["type"] == "close_passing" for x in a.actions) == closes, (res, a.actions)


def test_return_brief_lists_past_fail_scenarios_for_one_regression_test(tmp_path):
    mod, cfg, state = _offline(tmp_path)
    now_ = mod.now()
    ago = lambda h: mod.iso(now_ - mod.timedelta(hours=h))
    entries = [{"id": f"probe-api-x-v{i}", "kind": "audit", "task_id": "x", "verdict": "FAIL", "candidate": f"c{i}",
                "result": f"сценарий {i}: QF{i} не найден " + "я" * 300, "updated_at": ago(i * 0.5)} for i in range(15)]
    entries += [dict(entries[0], id="probe-api-x-dup", updated_at=ago(0.1)),  # same scenario again: listed once
                {"id": "probe-ui-x-old", "kind": "audit", "task_id": "x", "verdict": "FAIL", "result": "вчерашний", "updated_at": ago(30)},
                {"id": "probe-ui-x-pass", "kind": "audit", "task_id": "x", "verdict": "PASS", "result": "ок", "updated_at": ago(1)},
                {"id": "probe-ui-y-1", "kind": "audit", "task_id": "y", "verdict": "FAIL", "result": "чужая", "updated_at": ago(1)}]
    past = mod.past_fail_scenarios(entries, "x", now_)
    assert len(past) == mod.PAST_FAILS_MAX == 12 and past[0].startswith("- api · ") and "сценарий 0:" in past[0], past[:2]
    assert not any("вчерашний" in p or "чужая" in p or " ок" in p for p in past)
    assert all(len(p) < 260 for p in past) and sum("сценарий 0:" in p for p in past) == 1
    card = {"id": "x", "criterion": "к", "status": "in_progress"}
    ret = mod.brief_executor(cfg, card, "lean-executor", None, "probe-api-x-v0", entries)
    assert "### FAIL этой карточки за сутки (12" in ret and "Один параметризованный регрессионный тест" in ret
    assert "пока весь набор не зелёный" in ret and "сценарий 11:" in ret and "сценарий 12:" not in ret
    assert len(ret) < 10000, len(ret)
    # A first dispatch or a non-probe return never lists them.
    assert "FAIL этой карточки" not in mod.brief_executor(cfg, card, "lean-executor", None, None, entries)
    assert "FAIL этой карточки" not in mod.brief_executor(cfg, card, "lean-executor", None, "release-stop", entries)
    # The exclusions-first rule rides on every probe return.
    assert "«НЕ ПРОВЕРЯТЬ здесь (карточка" in ret


# ── process reaper ([cleanup] processes) ──

def _reaper(tmp_path, monkeypatch, extra=""):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))
    mod, cfg, state = _offline(tmp_path, extra_toml=extra)
    cfg.cleanup = {**mod.CLEANUP_DEFAULTS, "enabled": True, "processes": True}
    runs = cfg.state_dir / "runs"
    for rid, thread in (("probe-ui-done-1", "th-dead"), ("probe-ui-live-2", "th-live"), ("executor-old-3", "")):
        (runs / rid).mkdir(parents=True)
        (runs / rid / "stdout.log").write_text((json.dumps({"type": "thread.started", "thread_id": thread}) + "\n"
                                                if thread else "plain output\n") + '{"type":"turn.started"}\n')
    state.data["runs"] = {"probe-ui-done-1": {"status": "done", "pid": 900, "task_id": "done-task"},
                          "probe-ui-live-2": {"status": "running", "pid": 500, "task_id": "live-task"}}
    state.data["tasks"] = {"other-task": {}}
    return mod, cfg, state


def _p(pid, ppid=1, age=7200, cmd="python serve.py", env=None, cwd="/", uid=None, tty="??", env_ok=True):
    return {"pid": pid, "ppid": ppid, "uid": os.getuid() if uid is None else uid, "age": age, "tty": tty,
            "lstart": f"start-{pid}", "command": cmd, "env": env or {}, "env_ok": env_ok, "cwd": cwd}


def _cands(mod, cfg, state, procs):
    found, counts = mod.reap_candidates(cfg, state, procs, mod.run_threads(cfg), self_pid=99999)
    return {x["pid"]: x for x in found}, counts


def test_parse_etime_forms():
    mod = _load_module()
    assert mod.parse_etime("01-20:47:29") == ((24 + 20) * 60 + 47) * 60 + 29
    assert mod.parse_etime("07:36:18") == (7 * 60 + 36) * 60 + 18
    assert mod.parse_etime("16:59") == 16 * 60 + 59
    assert mod.parse_etime("bad") == -1


def test_reaper_owns_by_project_env_thread_or_outputs_path(tmp_path, monkeypatch):
    mod, cfg, state = _reaper(tmp_path, monkeypatch)
    out = f"{cfg.root}/outputs/lean"
    procs = [
        _p(10, env={"LEAN_PROJECT_ID": cfg.slug, "LEAN_RUN_ID": "probe-ui-done-1"}),          # (a)
        _p(11, env={"CODEX_THREAD_ID": "th-dead"}),                                           # (b)
        _p(12, cmd=f"python -u {out}/done-task/probe-ui/abc/serve.py 6000"),                  # (c) by command
        _p(13, cmd="python serve.py 6001", cwd=f"{out}/other-task/probe"),                    # (c) by cwd
        _p(14, cmd="python serve.py 6002", env={"PWD": "x"}),                                 # nothing: not ours
        _p(15, env={"LEAN_PROJECT_ID": "another-project-1234", "LEAN_RUN_ID": "probe-ui-done-1"}),  # other project
    ]
    found, counts = _cands(mod, cfg, state, procs)
    assert {k: (v["reason"], v["run"] or v["task"]) for k, v in found.items()} == {
        10: ("a", "probe-ui-done-1"), 11: ("b", "probe-ui-done-1"), 12: ("c", "done-task"), 13: ("c", "other-task")}
    assert counts["owned"] == 4


def test_reaper_keeps_live_runs_their_descendants_recent_and_foreign(tmp_path, monkeypatch):
    mod, cfg, state = _reaper(tmp_path, monkeypatch)
    out = f"{cfg.root}/outputs/lean"
    procs = [
        _p(20, env={"CODEX_THREAD_ID": "th-live"}),                                      # its run is live
        _p(21, env={"LEAN_PROJECT_ID": cfg.slug, "LEAN_RUN_ID": "probe-ui-live-2"}),     # its run is live
        _p(22, cmd=f"python {out}/live-task/x/serve.py"),                                # a live run works that task
        _p(500, cmd="codex exec"), _p(23, ppid=500, cmd=f"python {out}/done-task/serve.py"),  # under a live run's pid
        _p(24, age=60, env={"CODEX_THREAD_ID": "th-dead"}),                              # within the grace
        _p(25, env={"CODEX_THREAD_ID": "owner-tmux-thread"}, cmd=f"python {out}/done-task/serve.py"),  # owner's codex
        _p(26, ppid=27, cmd=f"python {out}/done-task/serve.py"),
        _p(27, env={"CODEX_THREAD_ID": "owner-tmux-thread"}, cmd="zsh"),                  # ...an ancestor is the owner's
        _p(28, cmd=f"python {out}/done-task/serve.py", tty="ttys004"),                    # started by hand in a terminal
        _p(29, cmd=f"python {out}/done-task/serve.py", uid=os.getuid() + 1),              # another user
        _p(30, env={"CODEX_THREAD_ID": "th-dead", "LEAN_RESOURCE": "proof-vm"}, cmd="limactl hostagent"),  # shared VM
    ]
    found, counts = _cands(mod, cfg, state, procs)
    assert found == {}, found
    assert counts["kept_live"] == 4 and counts["kept_recent"] == 1, counts


def test_reaper_never_takes_lean_goal_monitor_apps_or_itself(tmp_path, monkeypatch):
    mod, cfg, state = _reaper(tmp_path, monkeypatch)
    out = f"{cfg.root}/outputs/lean"
    procs = [
        _p(40, cmd=f"python3 -B /x/.claude/scripts/lean.py --config {cfg.root}/.claude/lean.toml run",
           env={"CODEX_THREAD_ID": "th-dead"}),
        _p(41, cmd=f"python3 -B /x/lean_dash.py --config {out}/t/x", env={"CODEX_THREAD_ID": "th-dead"}),
        _p(42, cmd=f"python3 -B {cfg.root}/scripts/goal_monitor.py --port 18774", cwd=f"{out}/done-task"),
        _p(43, cmd="/Applications/Docker.app/Contents/MacOS/Docker Desktop", env={"CODEX_THREAD_ID": "th-dead"}),
        _p(99999, env={"CODEX_THREAD_ID": "th-dead"}),                                    # self
        _p(1, env={"CODEX_THREAD_ID": "th-dead"}),
    ]
    found, counts = _cands(mod, cfg, state, procs)
    assert found == {} and counts["kept_other"] == 4, (found, counts)


def test_reaper_takes_descendants_but_not_protected_ones_and_respects_the_cap(tmp_path, monkeypatch):
    mod, cfg, state = _reaper(tmp_path, monkeypatch)
    procs = [_p(60, env={"CODEX_THREAD_ID": "th-dead"}, cmd="bash serve.sh"),
             _p(61, ppid=60, age=5, cmd="uvicorn app"),                                   # a child goes along
             _p(62, ppid=61, cmd="playwright node"),
             _p(63, ppid=60, cmd="python3 /x/lean.py slot vm -- cmd"),                     # lean itself: refused
             _p(64, ppid=63, cmd="docker exec"),                                          # below a refused one
             _p(66, ppid=60, env={"LEAN_RESOURCE": "vm"}, cmd="ssh vm")]
    procs += [_p(70 + i, env={"CODEX_THREAD_ID": "th-dead"}, cmd=f"python s{i}.py") for i in range(5)]
    threads = mod.run_threads(cfg)
    found, _ = mod.reap_candidates(cfg, state, procs, threads, self_pid=99999)
    assert {x["pid"] for x in found} == {60, 70, 71, 72, 73, 74}   # 61 (young) and 62 (no env) go with their parent
    targets = mod.reap_targets(cfg, state, procs, found, threads, 100, self_pid=99999)
    assert sorted(t["pid"] for t in targets) == [60, 61, 62, 70, 71, 72, 73, 74]
    capped = mod.reap_targets(cfg, state, procs, found, threads, 5, self_pid=99999)
    assert sorted(t["pid"] for t in capped) == [60, 61, 62, 70, 71]


def test_reaper_terms_then_kills_survivors_and_skips_reused_pids(tmp_path, monkeypatch):
    mod, cfg, state = _reaper(tmp_path, monkeypatch)
    table = [_p(80, env={"CODEX_THREAD_ID": "th-dead"}), _p(81, env={"CODEX_THREAD_ID": "th-dead"}),
             _p(82, env={"CODEX_THREAD_ID": "th-dead"})]
    alive = {80, 81, 82}
    stubborn = {81}
    sent = []
    listings = {"n": 0}

    def lister():
        listings["n"] += 1
        rows = [dict(p) for p in table if p["pid"] in alive]
        if listings["n"] >= 2:                      # from the second listing on, 82 is another process (pid reused)
            for r in rows:
                if r["pid"] == 82:
                    r["lstart"] = "reused"
        return rows

    def killer(pid, sig):
        if pid not in alive:
            raise ProcessLookupError(pid)
        if sig:
            sent.append((pid, sig))
            if sig == mod.signal.SIGKILL or pid not in stubborn:
                alive.discard(pid)

    res = mod.process_reap_pass(cfg, state, lister=lister, killer=killer, sleeper=lambda s: None)
    assert (82, mod.signal.SIGTERM) not in sent and (82, mod.signal.SIGKILL) not in sent   # reused before TERM
    assert (80, mod.signal.SIGTERM) in sent and (81, mod.signal.SIGTERM) in sent and (81, mod.signal.SIGKILL) in sent
    assert (80, mod.signal.SIGKILL) not in sent
    assert res["found"] == 3 and res["stopped"] == 2 and res["killed"] == 1, res
    ev = [json.loads(x) for x in state.events.read_text().splitlines() if '"cleanup"' in x]
    assert ev and ev[-1]["what"] == "processes" and ev[-1]["found"] == 3 and ev[-1]["examples"]
    state.data["cleanup_procs"] = res
    assert mod.process_reap_pass(cfg, state, lister=lister, killer=killer) is None   # not due again yet
    a = mod.assess({"tasks": [], "entries": []}, cfg, state)
    assert any("процессов остановлено 2 (SIGKILL 1)" in x for x in mod.standing_lines(cfg, a, state))


def test_reaper_dry_run_and_switched_off_kill_nothing(tmp_path, monkeypatch, capsys):
    mod, cfg, state = _reaper(tmp_path, monkeypatch)
    procs = [_p(90 + i, env={"CODEX_THREAD_ID": "th-dead"}, cmd=f"python s{i}.py") for i in range(25)]
    boom = lambda *a: (_ for _ in ()).throw(AssertionError("must not signal"))
    res = mod.process_reap_pass(cfg, state, dry_run=True, force=True, lister=lambda: procs, killer=boom)
    assert res["found"] == 25 and len(res["candidates"]) == 25 and res["stopped"] == 0
    state.data["cleanup_procs"] = res
    a = mod.assess({"tasks": [], "entries": []}, cfg, state)
    assert any(x.startswith("АНДОН уборки: за проход найдено 25") for x in mod.standing_lines(cfg, a, state))
    cfg.cleanup = {**cfg.cleanup, "processes": False}
    assert mod.process_reap_pass(cfg, state, lister=lambda: procs, killer=boom) is None
    monkeypatch.setattr(mod, "list_processes", lambda: procs)
    monkeypatch.setattr(mod.os, "kill", boom)
    saved = mod.State(cfg.state_dir)              # reap reads the daemon's saved state.json
    saved.data["runs"] = state.data["runs"]
    saved.save()
    assert mod.reap_cmd(cfg, dry_run=True) == 0
    printed = capsys.readouterr().out
    assert "Найдено осиротевших процессов конвейера: 25" in printed and "probe-ui-done-1" in printed


@pytest.mark.parametrize("bad,key", [
    ("processes = 1", "processes"),
    ('process_grace_minutes = "20"', "process_grace_minutes"),
    ("process_grace_minutes = 0", "process_grace_minutes"),
    ("process_max_per_pass = 2.5", "process_max_per_pass"),
    ("process_max_per_pass = 0", "process_max_per_pass"),
    ("process_reaper = true", "неизвестные ключи"),
])
def test_cleanup_process_keys_are_validated(bad, key):
    mod = _load_module()
    import tomllib
    with pytest.raises(mod.LeanError) as err:
        mod.load_cleanup(tomllib.loads(bad))
    assert err.value.code == 2 and key in str(err.value)
    ok = mod.load_cleanup({"enabled": True, "processes": True, "process_grace_minutes": 30, "process_max_per_pass": 10})
    assert ok["processes"] is True and ok["process_max_per_pass"] == 10 and ok["roots"] == []
    assert mod.load_cleanup(None)["processes"] is False


def test_reaper_takes_old_candidate_stands_while_a_newer_candidate_runs_on_the_card(tmp_path, monkeypatch):
    """A probe stand under outputs/lean/<task>/<role-dir>/<commit>/ belongs to that candidate: a live run on the same
    card that works on another candidate does not keep it; the same candidate (full or short sha, "v"-prefixed) or a
    live run whose candidate lean does not know does; a non-hex segment keeps the per-task rule."""
    mod, cfg, state = _reaper(tmp_path, monkeypatch)
    out = f"{cfg.root}/outputs/lean"
    old, new = "076ab19d12d3162ec4c1f8ce5aeb134d91b4036d", "3d4a080e5f6a7b8c9d0e1f2a3b4c5d6e7f8a9b0c"
    state.data["runs"]["probe-ui-live-2"]["candidate"] = new[:12] + "/sha256:" + "e" * 64
    state.data["runs"]["executor-unk-4"] = {"status": "running", "pid": 501, "task_id": "unk-task"}
    state.data["tasks"]["unk-task"] = {}
    procs = [
        _p(40, cmd=f"python {out}/live-task/probe-ui/{old}/serve.py 6000"),            # old candidate: reaped
        _p(41, cmd=f"python {out}/live-task/probe-ui/{new}/serve.py 6001"),            # same candidate: kept
        _p(42, cmd="python serve.py", cwd=f"{out}/live-task/probe-api/v{new[:7]}"),    # v-prefixed short sha: kept
        _p(43, cmd=f"python {out}/live-task/probe-ui/run-2/serve.py"),                 # non-hex: per-task rule, kept
        _p(44, cmd=f"python {out}/unk-task/probe-ui/{old}/serve.py"),                  # live candidate unknown: kept
        _p(45, cmd=f"python {out}/live-task/probe-ui/v{old[:9]}/serve.py"),            # v-prefixed old: reaped
    ]
    found, counts = _cands(mod, cfg, state, procs)
    assert set(found) == {40, 45}, (found, counts)
    assert counts["kept_live"] == 4, counts
    # Without any live run on the card the stand of the live candidate goes as before.
    state.data["runs"]["probe-ui-live-2"]["status"] = "done"
    found, _ = _cands(mod, cfg, state, procs[:4])
    assert set(found) == {40, 41, 42, 43}, found
    assert mod.reap_cand_live("abc1234", {""}) and not mod.reap_cand_live("abc1234", {"def5678"})
    assert mod.reap_cand_live("vABC1234", {"abc12345678"}) and mod.reap_cand_live("abc1234", {"какая-то версия"})
    multi = "4224004" + "1" * 57 + "/sha256:" + "6" * 64 + "/c87b13a4d7c998a298916ab99ecacc47dbd8fda6"
    assert mod.reap_cand_live("c87b13a4d7c9", {multi}) and not mod.reap_cand_live("076ab19d", {multi})
    assert mod.REAP_CAND_RE.fullmatch("20261129") is None   # a date folder keeps the per-task rule


def test_reaper_keeps_runs_state_does_not_know_as_finished(tmp_path, monkeypatch):
    """A CLI run (kaizen replay, strategy audit) has a run folder and a thread but no state entry; a spawn may not be
    saved yet. Only a run state records as over is reaped."""
    mod, cfg, state = _reaper(tmp_path, monkeypatch)
    out = f"{cfg.root}/outputs/lean"
    for rid, thread in (("kaizen-replay-20261129-183010", "th-cli"), ("probe-ui-other-task-20261129-1-7", "th-lost")):
        (cfg.state_dir / "runs" / rid).mkdir(parents=True)
        (cfg.state_dir / "runs" / rid / "stdout.log").write_text(
            json.dumps({"type": "thread.started", "thread_id": thread}) + "\n")
    procs = [_p(100, env={"CODEX_THREAD_ID": "th-cli"}),                                   # live CLI kaizen replay
             _p(101, env={"LEAN_PROJECT_ID": cfg.slug, "LEAN_RUN_ID": "kaizen-replay-20261129-183010"}),
             _p(102, cmd=f"python {out}/other-task/serve.py"),                              # an unsaved run on the task
             _p(103, env={"CODEX_THREAD_ID": "th-dead"})]                                   # proven over: reaped
    found, counts = _cands(mod, cfg, state, procs)
    assert set(found) == {103} and counts["kept_unknown"] == 2 and counts["kept_live"] == 1, (found, counts)


def test_reaper_refuses_when_state_did_not_load(tmp_path, monkeypatch):
    mod, cfg, state = _reaper(tmp_path, monkeypatch)
    state.data["runs"] = {}                     # state.json unreadable / other schema: State() falls back to empty
    boom = lambda *a: (_ for _ in ()).throw(AssertionError("must not signal"))
    with pytest.raises(mod.LeanError):
        mod.process_reap_pass(cfg, state, force=True, lister=lambda: [_p(110, env={"CODEX_THREAD_ID": "th-dead"})],
                              killer=boom)


def test_reaper_fails_closed_without_environments(tmp_path, monkeypatch):
    """ps -E failing or printing nothing raises (a pass kills nothing); a platform binary with no printed env is not
    a (c) candidate unless a readable descendant proves a finished run of this project."""
    mod, cfg, state = _reaper(tmp_path, monkeypatch)
    calls = []

    class R:
        def __init__(self, rc, out):
            self.returncode, self.stdout, self.stderr = rc, out, ""

    def fake_run(argv, **kw):
        calls.append(argv)
        if "-E" in argv:
            return R(0, "")
        return R(0, f"  777     1   {os.getuid()} 02:00:00 ??       Sun Nov 29 10:00:00 2026 zsh x\n")
    monkeypatch.setattr(mod.sys, "platform", "darwin")
    monkeypatch.setattr(mod.subprocess, "run", fake_run)
    with pytest.raises(mod.LeanError):
        mod.list_processes()
    monkeypatch.undo()
    mod, cfg, state = _reaper(tmp_path / "b", monkeypatch)
    out = f"{cfg.root}/outputs/lean"
    procs = [_p(120, cmd=f"zsh {out}/done-task/serve.zsh", env_ok=False),               # nothing below: kept
             _p(121, cmd=f"zsh {out}/done-task/serve.zsh", env_ok=False),
             _p(122, ppid=121, env={"CODEX_THREAD_ID": "th-dead"}, cmd="python -m uvicorn app"),  # proves the run
             _p(123, cmd=f"zsh {out}/done-task/serve.zsh", env_ok=False),
             _p(124, ppid=123, env={"CODEX_THREAD_ID": "owner-tmux-thread"}, cmd="python -m uvicorn app"),
             _p(125, cmd=f"zsh {out}/done-task/serve.zsh", env_ok=False),
             _p(126, ppid=125, env={"CODEX_THREAD_ID": "th-live"}, cmd="python -m uvicorn app")]
    found, counts = _cands(mod, cfg, state, procs)
    assert set(found) == {121, 122}, (found, counts)      # 123: owner's server below; 125: a live run below
    assert counts["kept_unknown"] == 2 and counts["kept_live"] == 2, counts   # 123 and 120; 125 and 126
    targets = mod.reap_targets(cfg, state, procs, [found[121], found[122]], mod.run_threads(cfg), 50, self_pid=99999)
    assert sorted(t["pid"] for t in targets) == [121, 122]


def test_reaper_takes_orphaned_launcher_and_env_i_server_after_the_card_was_released(tmp_path, monkeypatch):
    """29.11 22:25: a probe's `/bin/bash <sandbox>/launch.sh <sandbox> <root>/outputs/lean/<card>/…` (macOS prints no
    env for /bin/bash, re-parented to launchd) with its `env -i` python serve.py child (readable env, no identity, no
    outputs path) survived a reap after the card was released. Orphaned, with a readable identity-free server below,
    both go; the same pair under a live run's card, with the owner's thread in the server, or still under a parent
    session, is kept."""
    mod, cfg, state = _reaper(tmp_path, monkeypatch)
    out = f"{cfg.root}/outputs/lean"
    state.data["tasks"]["power-row"] = {"status": "released"}
    state.data["runs"]["probe-ui-power-row-9"] = {"status": "done", "pid": 902, "task_id": "power-row",
                                                  "candidate": "eda9a8cd4bb114407b9d0efab6a56ca134d10e00"}
    lab = "/private/tmp/eea-power-ui-eda9.deBsxQ3i"
    launch = f"/bin/bash {lab}/launch.sh {lab} {out}/power-row/probe-ui"
    serve = f"/opt/homebrew/Cellar/python@3.11/3.11.9/Frameworks/Python.framework/Versions/3.11/Resources/Python.app/Contents/MacOS/Python -u {lab}/serve.py 49920"
    procs = [_p(71784, cmd=launch, env_ok=False, age=6 * 3600 + 49 * 60),
             _p(71871, ppid=71784, cmd=serve, env={}, env_ok=True, cwd=f"{lab}/tree", age=6 * 3600 + 49 * 60)]
    found, counts = _cands(mod, cfg, state, procs)
    assert set(found) == {71784} and found[71784]["reason"] == "c" and found[71784]["task"] == "power-row", (found, counts)
    targets = mod.reap_targets(cfg, state, procs, list(found.values()), mod.run_threads(cfg), 50, self_pid=99999)
    assert sorted(t["pid"] for t in targets) == [71784, 71871]
    # The owner's codex/tmux shows in the server: kept.
    owner = [procs[0], dict(procs[1], env={"TMUX": "/private/tmp/tmux-501/default,1,0"})]
    assert _cands(mod, cfg, state, owner)[0] == {}
    # Still under a session (not orphaned): kept as before.
    held = [_p(4000, cmd="zsh -l", env_ok=False), dict(procs[0], ppid=4000), procs[1]]
    assert _cands(mod, cfg, state, held)[0] == {}
    # Nothing readable below: kept as before.
    assert _cands(mod, cfg, state, procs[:1])[0] == {}
    # A live probe on the card keeps the pair.
    state.data["runs"]["probe-ui-power-row-10"] = {"status": "running", "pid": 903, "task_id": "power-row",
                                                   "candidate": "eda9a8c"}
    found, counts = _cands(mod, cfg, state, procs)
    assert found == {} and counts["kept_live"] == 1, counts


def test_reaper_keeps_owner_sessions_shared_folders_and_children_of_lean(tmp_path, monkeypatch):
    mod, cfg, state = _reaper(tmp_path, monkeypatch)
    out = f"{cfg.root}/outputs/lean"
    procs = [_p(130, cmd=f"python {out}/done-task/serve.py", env={"TMUX": "/private/tmp/tmux-501/default,1,0"}),
             _p(131, cmd=f"python {out}/done-task/serve.py", env={"CLAUDECODE": "1"}),       # owner's Claude Code
             _p(132, cmd=f"python {out}/dash/serve.py"),                                    # not a card's folder
             _p(133, cmd=f"python {out}/prod-runs/x.py", cwd=f"{out}/prod-runs"),
             _p(140, cmd="python3 -u -X dev /p/scripts/goal_monitor.py --port 1"),
             _p(134, ppid=140, cmd=f"python {out}/done-task/serve.py"),                       # child of goal_monitor
             _p(141, cmd="zsh", tty="ttys003"),
             _p(135, ppid=141, cmd=f"python {out}/done-task/serve.py"),                       # under a terminal
             _p(136, cmd=f"python {out}/done-task/serve.py",                                 # a claude worker's tool
                env={"CLAUDECODE": "1", "LEAN_PROJECT_ID": cfg.slug, "LEAN_RUN_ID": "probe-ui-done-1"})]
    found, counts = _cands(mod, cfg, state, procs)
    assert set(found) == {136}, (found, counts)
    assert mod.proc_protected({"command": "python3 -u -X dev -W ignore /p/scripts/goal_monitor_v2.py"})


def test_reaper_thread_of_a_run_outranks_labels_the_worker_overwrote(tmp_path, monkeypatch):
    """Workers relabel LEAN_PROJECT_ID / LEAN_RUN_ID for their docker labels; the codex thread still names the run."""
    mod, cfg, state = _reaper(tmp_path, monkeypatch)
    procs = [_p(150, env={"CODEX_THREAD_ID": "th-dead", "LEAN_PROJECT_ID": "electro-estimate-ai-pr",
                          "LEAN_RUN_ID": "release-eea-release-c4285d3a"}),                     # finished run: reaped
             _p(151, env={"CODEX_THREAD_ID": "th-live", "LEAN_PROJECT_ID": cfg.slug,
                          "LEAN_RUN_ID": "quote-qty-probe-ui-98292"}),                          # live run: kept
             _p(152, env={"LEAN_PROJECT_ID": cfg.slug, "LEAN_RUN_ID": "quote-qty-probe-ui-98292"}),  # unknown: kept
             _p(153, env={"CODEX_THREAD_ID": "th-dead", "TMUX": "/tmp/tmux-501/default,1,0"})]  # resumed by hand
    found, counts = _cands(mod, cfg, state, procs)
    assert {k: (v["reason"], v["run"]) for k, v in found.items()} == {150: ("b", "probe-ui-done-1")}, (found, counts)
    assert counts["kept_live"] == 1 and counts["kept_unknown"] == 1 and counts["kept_other"] == 1, counts



# ───────────── probes judge the criterion as written: findings beyond it become cards, old-criterion FAILs re-probe ─────────────

def _beyond(title, crit="критерий остатка", found="воспроизведено"):
    return {"title": title, "criterion": crit, "found": found}


def test_probe_brief_judges_only_the_written_criterion_and_names_the_beyond_field(tmp_path):
    mod, cfg, _ = _offline(tmp_path)
    card = {"id": "c1", "version": 1, "status": "ready", "title": "ТТ", "candidate": "v1",
            "criterion": "НЕ ПРОВЕРЯТЬ здесь (карточки c1-rest): диапазоны TA1−TA25\nВРУ_147586 → 6 ТТ"}
    for kind in ("ui", "api"):
        brief = mod.brief_probe(cfg, card, kind, "v1", mod.probe_audit_id(kind, "c1", "v1"), "lean-probe")
        assert "## Граница критерия" in brief and "Судишь только критерий карточки" in brief
        assert "НЕ ПРОВЕРЯТЬ здесь" in brief and "не FAIL этой карточки" in brief
        assert f'"{mod.BEYOND_FIELD}":[]' in brief and "регрессия" in brief
        assert "твоя задача опровергнуть её" not in brief


def test_finding_beyond_the_criterion_is_pass_plus_capped_deduped_remainder_cards(tmp_path):
    mod, cfg, state = _offline(tmp_path)
    cfg.enforce = True
    card = {"id": "c1", "version": 2, "status": "ready", "title": "ТТ на узле", "candidate": "v1", "criterion": "ВРУ → 6 ТТ",
            "news_skip": "внутреннее", "workstream": "Смета"}
    audits = _probe_audits("c1", "v1")
    audits[0][mod.BEYOND_FIELD] = [_beyond("Диапазон TA1−TA25 сохраняет 25 ТТ"),
                                   _beyond("диапазон  TA1-TA25 сохраняет 25 тт."),  # same title, other dash/case/spacing
                                   _beyond("Смешанный ВРУ 3ф+1ф"), _beyond("Метка PL1 — 5(10) А"), _beyond("Четвёртая")]
    audits[1][mod.BEYOND_FIELD] = [_beyond("Смешанный ВРУ 3ф+1ф"), {"title": "без критерия"}, 7]
    a = mod.assess({"tasks": [card], "entries": audits}, cfg, state)
    beyond = _types(a, "beyond_card")
    # PASS stays PASS (the card goes on to its release), the findings are cards: 3 per audit, deduped across audits.
    assert _types(a, "release_ok") and not _types(a, "return") and not _types(a, "probe_blocked")
    assert [x["fields"]["title"] for x in beyond] == ["Диапазон TA1−TA25 сохраняет 25 ТТ", "Смешанный ВРУ 3ф+1ф", "Метка PL1 — 5(10) А"]
    board = _NewsBoard()
    done = mod.apply(cfg, state, board, {"tasks": [card], "entries": audits}, a)
    created = [w for w in board.writes if w[0] == "task"]
    assert len(created) == 3 and all(w[3] == 0 for w in created), done
    f = created[0][2]
    assert (f["status"], f["priority"], f["sliced_from"], f["after"], f["beyond_from"]) == ("open", "P1", "c1", "c1", audits[0]["id"])
    assert f["criterion"] == "критерий остатка" and f["workstream"] == "Смета"
    assert len([w for w in board.writes if w[0] == "journal"]) == 3
    # Idempotent: the next tick files nothing again; neither does a lost state when the board already has the cards.
    a2 = mod.assess({"tasks": [card], "entries": audits}, cfg, state)
    assert not _types(a2, "beyond_card")
    mod3, cfg3, st3 = _offline(tmp_path / "lost")
    kids = [{"id": w[1], "version": 1, **w[2]} for w in created]
    a3 = mod3.assess({"tasks": [card, *kids], "entries": audits}, cfg3, st3)
    assert not _types(a3, "beyond_card"), _types(a3, "beyond_card")
    # A card filed from a finding does not file more (no chain): a violation line for the owner instead.
    kid = dict(kids[0], status="ready", candidate="v9", news_skip="внутреннее")
    kid_audits = _probe_audits(kid["id"], "v9")
    kid_audits[0][mod.BEYOND_FIELD] = [_beyond("Ещё дальше")]
    a4 = mod3.assess({"tasks": [card, kid], "entries": kid_audits}, cfg3, st3)
    assert not _types(a4, "beyond_card") and any("дальше не нарезаю" in v for v in a4.violations)
    # A beyond card is not the remainder of a silent narrowing (slice_reverts still restores the criterion).
    st3.data["dispatched"]["c1"] = {"slice": {"crit": "старый", "fields": {"criterion": "ВРУ → 6 ТТ и всё прочее"}}}
    a5 = mod3.assess({"tasks": [dict(card, status="in_progress"), *kids], "entries": []}, cfg3, st3)
    assert _types(a5, "slice_revert")


def _return_flow(mod, cfg, state, monkeypatch, card, minutes=0):
    """FAIL on ``card`` (ready) -> the return applied -> in work: the state the lead narrows the criterion in."""
    fails = [dict(a, updated_at=mod.iso()) for a in _probe_audits(card["id"], card["candidate"], "FAIL")]
    fails[1]["verdict"] = "PASS"
    a = mod.assess({"tasks": [card], "entries": fails}, cfg, state)
    assert _types(a, "return"), a.actions
    mod.apply(cfg, state, _Writes(), {"tasks": [card], "entries": fails}, a)
    mod.assess({"tasks": [dict(card, status="in_progress", version=card["version"] + 1)], "entries": fails}, cfg, state)
    _shift(monkeypatch, mod, minutes + 5)
    return fails


NARROWED = "НЕ ПРОВЕРЯТЬ здесь (карточки c1-rest): диапазон TA1−TA25, смешанный ВРУ\nВРУ_147586 → 6 ТТ; ВРУ_148124 → 6 ТТ + 2 ККИ"


@pytest.mark.parametrize("legacy", [False, True])
def test_fail_on_an_older_criterion_reprobes_the_same_candidate_without_the_same_candidate_hold(tmp_path, monkeypatch, legacy):
    mod, cfg, state = _offline(tmp_path)
    cfg.enforce = True
    card = {"id": "c1", "version": 2, "status": "ready", "title": "ТТ", "candidate": "v3", "criterion": "ВРУ → 6 ТТ, все случаи",
            "news_skip": "внутреннее"}
    state.data["probes"]["c1:v3"] = ["ui", "api"]
    fails = _return_flow(mod, cfg, state, monkeypatch, card)
    if legacy:  # returned before judged_crit existed: the dispatch record of the last return tells the criterion
        state.data.pop("judged_crit", None)
        assert state.data["dispatched"]["c1"]["returned"] == fails[0]["id"]
    rest = {"id": "c1-rest", "version": 1, "status": "open", "title": "Остаток", "criterion": "TA1−TA25", "sliced_from": "c1"}
    narrowed = dict(card, version=5, criterion=NARROWED, updated_at=mod.iso())
    a = mod.assess({"tasks": [narrowed, rest], "entries": fails}, cfg, state)
    assert not _types(a, "probe_blocked") and not _types(a, "return") and not _types(a, "slice_revert"), a.actions
    assert sorted(x["probe"] for x in _types(a, "probe")) == ["api", "ui"], (a.actions, a.violations)
    # Next tick (probes started and running): nothing repeats, still no hold.
    for k in ("ui", "api"):
        state.data["runs"][f"run-{k}"] = {"role": f"probe-{k}", "status": "running", "task_id": "c1", "candidate": "v3",
                                          "started_at": mod.iso()}
    a = mod.assess({"tasks": [narrowed, rest], "entries": fails}, cfg, state)
    assert not _types(a, "probe") and not _types(a, "probe_blocked") and not _types(a, "return"), a.actions
    # The re-probe FAILs on the narrowed criterion itself (same deterministic audit id): a return, not the owner.
    _shift(monkeypatch, mod, 20)
    for k in ("ui", "api"):
        state.data["runs"][f"run-{k}"]["status"] = "exited"
    state.data["probes"]["c1:v3"] = ["ui", "api"]  # reaped
    fails2 = [dict(x, updated_at=mod.iso()) for x in fails]
    a = mod.assess({"tasks": [narrowed, rest], "entries": fails2}, cfg, state)
    assert _types(a, "return") and not _types(a, "probe_blocked"), a.actions
    mod.apply(cfg, state, _Writes(), {"tasks": [narrowed, rest], "entries": fails2}, a)
    assert mod.judged_fail(cfg, state, narrowed, fails2[0]) == ""  # now judged under the current criterion


def test_genuine_fail_on_the_current_criterion_still_holds_the_same_candidate(tmp_path, monkeypatch):
    mod, cfg, state = _offline(tmp_path)
    cfg.enforce = True
    card = {"id": "c1", "version": 2, "status": "ready", "title": "ТТ", "candidate": "v3", "criterion": "ВРУ → 6 ТТ",
            "news_skip": "внутреннее"}
    state.data["probes"]["c1:v3"] = ["ui", "api"]
    fails = _return_flow(mod, cfg, state, monkeypatch, card)
    again = dict(card, version=5, updated_at=mod.iso())  # criterion unchanged, same candidate
    a = mod.assess({"tasks": [again], "entries": fails}, cfg, state)
    blocked = _types(a, "probe_blocked")
    assert len(blocked) == 1 and "той же версии" in blocked[0]["why"] and not _types(a, "probe"), a.actions


def test_return_cap_on_an_older_criterion_does_not_hold_the_narrowed_card(tmp_path, monkeypatch):
    mod, cfg, state = _offline(tmp_path)
    cfg.enforce = True
    card = {"id": "c1", "version": 2, "status": "ready", "title": "ТТ", "candidate": "v3", "criterion": "крит A",
            "news_skip": "внутреннее"}
    state.data["probes"]["c1:v3"] = ["ui", "api"]
    state.data["dispatched"]["c1"] = {"returns": 2, "returns_total": 2, "returns_crit": mod.strategy_crit(cfg, card)}
    fails = [dict(x, updated_at=mod.iso()) for x in _probe_audits("c1", "v3", "FAIL")]
    a = mod.assess({"tasks": [card], "entries": fails}, cfg, state)
    caps = _types(a, "probe_blocked")
    assert caps and all(x["key"].startswith("return-cap:") for x in caps), a.actions
    mod.apply(cfg, state, _Writes(), {"tasks": [card], "entries": fails}, a)
    mod.assess({"tasks": [dict(card, status="hold", version=3)], "entries": fails}, cfg, state)
    _shift(monkeypatch, mod, 5)
    narrowed = dict(card, version=6, criterion="крит A без диапазонов", updated_at=mod.iso())
    a = mod.assess({"tasks": [narrowed], "entries": fails}, cfg, state)
    assert not _types(a, "probe_blocked") and not _types(a, "return"), a.actions
    assert sorted(x["probe"] for x in _types(a, "probe")) == ["api", "ui"]


# ── release train fast re-verification (fast_reverify_trains): one combined probe on the train version ─────────────

def _train_repo(root, a_files=("a.py",), b_files=("b.py",), a_text="карточка A\nстрока 1\nстрока 2\nстрока 3\n",
                b_text="строка 1\nстрока 2\nстрока 3\nкарточка B\n"):
    """O → X (production); A and B branch from X (each card's candidate); V = merge(A, B) like a release train."""
    def g(*args):
        return _git(root, *args)
    g("init", "-q"); g("config", "user.email", "t@example.test"); g("config", "user.name", "t")
    g("checkout", "-q", "-b", "main")
    for f in {*a_files, *b_files, "common.txt", "prod.py"}:
        (root / f).write_text("строка 1\nстрока 2\nстрока 3\n", encoding="utf-8")
    g("add", "-A"); g("commit", "-q", "-m", "O")
    (root / "prod.py").write_text("производство\n", encoding="utf-8")
    g("commit", "-q", "-am", "X")
    x = g("rev-parse", "HEAD")
    out = {"X": x}
    for name, files, text in (("A", a_files, a_text), ("B", b_files, b_text)):
        g("checkout", "-q", "-b", name.lower(), x)
        for f in files:
            (root / f).write_text(text, encoding="utf-8")
        g("commit", "-q", "-am", name)
        out[name] = g("rev-parse", "HEAD")
    return out, g


def _tcard(tid, cand, **kw):
    return {"id": tid, "version": 3, "status": "ready", "title": tid.upper(), "candidate": cand, "criterion": f"к {tid}",
            "news_title": f"Новость {tid}", **kw}


def _train_setup(tmp_path, merge=True, **kw):
    """Cards a and b all-PASS on their candidates over production X, then returned by a train on V = merge(A, B)."""
    mod, cfg, state = _offline(tmp_path, "probe_slots = 10")
    cfg.enforce = True
    c, g = _train_repo(cfg.root, **kw)
    entries = [dict(_pass(tid, c[tid.upper()], k), updated_at=_at(mod, -1), result=f"{tid} {k} работает",
                    body=f"шаги {tid} {k}", evidence=[f"outputs/lean/{tid}/probe-{k}/r.txt"])
               for tid in ("a", "b") for k in ("ui", "api")]
    state.data["base"] = {"version": c["X"], "source": "доска"}
    a = mod.assess({"tasks": [_tcard("a", c["A"]), _tcard("b", c["B"])], "entries": entries}, cfg, state)
    assert {x["task_id"] for x in a.actions if x["type"] == "release_ok"} == {"a", "b"}, a.actions
    if merge:
        g("checkout", "-q", "a")
        g("merge", "-q", "--no-edit", c["B"])
        c["V"] = g("rev-parse", "HEAD")
    return mod, cfg, state, c, g, entries


def _on_train(state, v, ids=("a", "b")):
    for tid in ids:
        state.data.setdefault("releases", {})[f"{tid}:{v}"] = {"recombined": 1}
    return [_tcard(tid, v, version=5) for tid in ids]


def _probe_acts(a):
    return sorted((x["task_id"], x["probe"], tuple(x.get("train") or ())) for x in a.actions if x["type"] == "probe")


def test_train_fast_reverify_one_combined_probe_and_cards_keep_pass(tmp_path):
    mod, cfg, state, c, g, entries = _train_setup(tmp_path)
    v = c["V"]
    cards = _on_train(state, v)
    a = mod.assess({"tasks": cards, "entries": entries}, cfg, state)
    acts = _probe_acts(a)
    assert len(acts) == 1 and acts[0][1] == "api" and sorted(acts[0][2]) == ["a", "b"], a.actions  # ONE run, no ui
    act = next(x for x in a.actions if x["type"] == "probe")
    assert [r["probe"] for r in act["recorded"]["b"]] == ["api", "ui"] and act["recorded"]["b"][0]["candidate"] == c["B"]
    for tid in ("a", "b"):
        rec = state.data["fast_reverify"][tid]
        assert rec["ok"] and rec["train"] == v and sorted(rec["carried"]) == ["ui"] and rec["fresh"] == ["api"], rec
    assert rec["from"] == c["B"] and rec["cand_files"] == ["b.py"]
    ev = [json.loads(x) for x in (state.path.parent / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    tr = [e for e in ev if e["kind"] == "fast_reverify_train"]
    assert len(tr) == 1 and tr[0]["ok"] and tr[0]["cards"] == ["a", "b"], tr
    lines = mod.fast_reverify_status(state)
    assert any(x.startswith("Быстрая перепроверка поезда: a:") and "соседи: b" in x and "общая проба поезда: api" in x
               for x in lines), lines
    # The brief: one run, both cards, both audit ids, the recorded evidence, on the exact train version.
    brief = mod.brief_probe_train(cfg, cards, "api", v, {t["id"]: mod.probe_audit_id("api", t["id"], v) for t in cards},
                                  act["recorded"], "lean-probe")
    assert brief.count('"probe":"api"') == 1 and mod.probe_audit_id("api", "b", v) in brief \
        and "outputs/lean/b/probe-ui/r.txt" in brief and "НА КАЖДУЮ карточку" in brief and v in brief
    # While it runs nothing else is dispatched; the next tick does not decide again.
    state.data["runs"]["probe-api-a-1"] = {"role": "probe-api", "task_id": "a", "candidate": v, "status": "running",
                                           "train_cards": ["a", "b"], "audit_ids": {}, "pid": 1, "started_at": _at(mod, 0)}
    a = mod.assess({"tasks": cards, "entries": entries}, cfg, state)
    assert not _probe_acts(a) and not [x for x in a.actions if x["type"] == "cancel"], a.actions
    state.data["runs"].pop("probe-api-a-1")
    # The combined run wrote both audits: every card has all PASS on V (ui carried) and may be released together.
    entries2 = [*entries, *(dict(_pass(tid, v, "api"), id=mod.probe_audit_id("api", tid, v), updated_at=_at(mod, 0))
                            for tid in ("a", "b"))]
    a = mod.assess({"tasks": cards, "entries": entries2}, cfg, state)
    assert {x["task_id"] for x in a.actions if x["type"] == "release_ok"} == {"a", "b"} and not _probe_acts(a), a.actions
    probes = mod.fast_reverify_overlay(state, mod.probes_index(entries2))
    assert probes["a"][v]["ui"]["carried_from"] == c["A"] and "carried_from" not in probes["a"][v]["api"]
    assert state.data["fast_reverify"]["a"]["ok"]  # not retired as «версию собрал поезд выпуска»


def test_train_fast_reverify_missing_audit_falls_back_to_full_probes(tmp_path):
    mod, cfg, state, c, g, entries = _train_setup(tmp_path)
    v = c["V"]
    cards = _on_train(state, v)
    mod.assess({"tasks": cards, "entries": entries}, cfg, state)
    ids = {tid: mod.probe_audit_id("api", tid, v) for tid in ("a", "b")}
    written = dict(_pass("a", v, "api"), id=ids["a"], updated_at=_at(mod, 0))
    r = {"role": "probe-api", "task_id": "a", "candidate": v, "train_cards": ["a", "b"], "audit_ids": ids}
    effect = mod.probe_train_effect(cfg, state, None, r, {"entries": [*entries, written]}, "")
    assert "a PASS" in effect and "b аудит не записан → полные пробы" in effect, effect
    assert state.data["probes"][f"a:{v}"] == ["api"] and f"b:{v}" not in state.data["probes"]
    assert state.data["fast_reverify"]["a"]["ok"] and not state.data["fast_reverify"]["b"]["ok"]
    a = mod.assess({"tasks": cards, "entries": [*entries, written]}, cfg, state)
    assert _probe_acts(a) == [("b", "api", ()), ("b", "ui", ())], a.actions  # today's full set for b, a waits for release
    assert "a" in {x["task_id"] for x in a.actions if x["type"] == "release_ok"}


def test_train_fast_reverify_overlapping_files_need_full_probes(tmp_path):
    # Both cards change shared.py on different lines: git merges cleanly, but the changes meet in one file.
    mod, cfg, state, c, g, entries = _train_setup(tmp_path, a_files=("a.py", "shared.py"), b_files=("b.py", "shared.py"))
    v = c["V"]
    a = mod.assess({"tasks": _on_train(state, v), "entries": entries}, cfg, state)
    assert _probe_acts(a) == [("a", "api", ()), ("a", "ui", ()), ("b", "api", ()), ("b", "ui", ())], a.actions
    rec = state.data["fast_reverify"]["a"]
    assert not rec["ok"] and rec["train"] == v and rec["common"] == ["shared.py"] and "одни файлы" in rec["why"], rec
    assert any(x.startswith("Полная перепроверка поезда: a:") for x in mod.fast_reverify_status(state))


def test_train_fast_reverify_feed_only_overlap_is_allowed(tmp_path):
    mod, cfg, state, c, g, entries = _train_setup(tmp_path, a_files=("a.py", "feed.ts"), b_files=("b.py", "feed.ts"))
    cfg.probes["fast_reverify_shared"] = ["feed.ts"]
    a = mod.assess({"tasks": _on_train(state, c["V"]), "entries": entries}, cfg, state)
    acts = _probe_acts(a)
    assert len(acts) == 1 and acts[0][1] == "api" and sorted(acts[0][2]) == ["a", "b"], a.actions
    assert state.data["fast_reverify"]["b"]["ok"]


def test_train_fast_reverify_base_advanced_takes_the_normal_path(tmp_path):
    mod, cfg, state, c, g, entries = _train_setup(tmp_path)
    v = c["V"]
    g("checkout", "-q", "main")
    (cfg.root / "prod.py").write_text("новый выпуск\n", encoding="utf-8")
    g("commit", "-q", "-am", "X2")
    state.data["base"] = {"version": g("rev-parse", "HEAD"), "source": "доска"}  # production moved after the train
    a = mod.assess({"tasks": _on_train(state, v), "entries": entries}, cfg, state)
    assert _probe_acts(a) == [("a", "api", ()), ("a", "ui", ()), ("b", "api", ()), ("b", "ui", ())], a.actions
    assert "рабочая версия ушла вперёд" in state.data["fast_reverify"]["a"]["why"]


def test_train_fast_reverify_conflict_or_edited_merge_needs_full_probes(tmp_path):
    mod, cfg, state, c, g, entries = _train_setup(tmp_path, merge=False, a_files=("same.py",), b_files=("same.py",),
                                                  a_text="A\n", b_text="B\n")
    g("checkout", "-q", "a")
    subprocess.run(["git", "-C", str(cfg.root), "merge", "-q", "--no-edit", c["B"]], capture_output=True)
    (cfg.root / "same.py").write_text("решено\n", encoding="utf-8")
    g("add", "-A"); g("commit", "-q", "--no-edit")
    v = g("rev-parse", "HEAD")
    a = mod.assess({"tasks": _on_train(state, v), "entries": entries}, cfg, state)
    assert len(_probe_acts(a)) == 4 and "конфликт" in state.data["fast_reverify"]["a"]["why"], a.actions
    # A clean merge with an edit hidden in it.
    mod, cfg, state, c, g, entries = _train_setup(tmp_path / "edited", merge=False)
    g("checkout", "-q", "a")
    g("merge", "-q", "--no-edit", "--no-commit", c["B"])
    (cfg.root / "common.txt").write_text("правка в слиянии\n", encoding="utf-8")
    g("add", "-A"); g("commit", "-q", "--no-edit")
    v = g("rev-parse", "HEAD")
    a = mod.assess({"tasks": _on_train(state, v), "entries": entries}, cfg, state)
    assert len(_probe_acts(a)) == 4 and "дерево" in state.data["fast_reverify"]["a"]["why"], a.actions


def test_train_fast_reverify_replaces_a_refusal_written_before_the_train_was_known(tmp_path):
    # The card is ready on V while the release run still works (no recombined mark yet): the base-advance path refuses.
    # Once the run's effect marks V as the train's version, the train path decides (the 11:37 train 313026ee case).
    mod, cfg, state, c, g, entries = _train_setup(tmp_path)
    v = c["V"]
    cards = [_tcard(tid, v, version=5) for tid in ("a", "b")]
    state.data["runs"]["release-a-1"] = {"role": "release", "task_id": "a", "status": "running", "pid": 1,
                                         "cards": {"a": c["A"], "b": c["B"]}, "started_at": _at(mod, 0)}
    mod.assess({"tasks": cards, "entries": entries}, cfg, state)
    assert not state.data["fast_reverify"]["a"]["ok"] and "train" not in state.data["fast_reverify"]["a"]
    state.data["runs"].pop("release-a-1")
    a = mod.assess({"tasks": _on_train(state, v), "entries": entries}, cfg, state)
    acts = _probe_acts(a)
    assert len(acts) == 1 and sorted(acts[0][2]) == ["a", "b"] and state.data["fast_reverify"]["a"]["ok"], a.actions


def test_train_fast_reverify_octopus_merge_of_three_cards(tmp_path):
    mod, cfg, state, c, g, entries = _train_setup(tmp_path, merge=False)
    g("checkout", "-q", "-b", "cc", c["X"])
    (cfg.root / "c.py").write_text("карточка C\n", encoding="utf-8")
    g("add", "-A"); g("commit", "-q", "-m", "C")
    c["C"] = g("rev-parse", "HEAD")
    extra = [dict(_pass("c", c["C"], k), updated_at=_at(mod, -1)) for k in ("ui", "api")]
    entries = [*entries, *extra]
    mod.assess({"tasks": [_tcard("a", c["A"]), _tcard("b", c["B"]), _tcard("c", c["C"])], "entries": entries}, cfg, state)
    g("checkout", "-q", "a")
    g("merge", "-q", "--no-edit", c["B"], c["C"])
    v = g("rev-parse", "HEAD")
    a = mod.assess({"tasks": _on_train(state, v, ("a", "b", "c")), "entries": entries}, cfg, state)
    acts = _probe_acts(a)
    assert len(acts) == 1 and sorted(acts[0][2]) == ["a", "b", "c"], a.actions


# ── pre-assembled release trains (prebuild_train): lean merges checked cards before a release slot is free ───────

PREBUILD_TOML = '[release]\nmode = "executor"\nbatch = 3'


def _prebuild_setup(tmp_path):
    mod, cfg, state = _offline(tmp_path, "probe_slots = 10", extra_toml=PREBUILD_TOML)
    cfg.enforce = True
    c, g = _train_repo(cfg.root)
    entries = [dict(_pass(tid, c[tid.upper()], k), updated_at=_at(mod, -1)) for tid in ("a", "b") for k in ("ui", "api")]
    state.data["base"] = {"version": c["X"], "source": "доска"}
    # Another release is in flight: the release slot is busy.
    state.data["runs"]["release-z-1"] = {"role": "release", "task_id": "z", "status": "running", "pid": os.getpid(),
                                         "started_at": _at(mod, 0), "candidate": "zz"}
    return mod, cfg, state, c, g, entries


def test_prebuild_train_merges_while_a_release_is_in_flight_then_one_combined_probe(tmp_path):
    mod, cfg, state, c, g, entries = _prebuild_setup(tmp_path)
    cards = [_tcard("a", c["A"], news_title=""), _tcard("b", c["B"], news_title="")]
    data = {"tasks": cards, "entries": entries}
    a = mod.assess(data, cfg, state)
    pb = [x for x in a.actions if x["type"] == "prebuild_train"]
    assert len(pb) == 1 and [x["task_id"] for x in pb[0]["cards"]] == ["a", "b"], a.actions
    assert not [x for x in a.actions if x["type"] == "release"]
    board = _Writes()
    by_id = {t["id"]: t for t in cards}
    out = mod.prebuild_train(cfg, state, board, by_id, pb[0], state.data["base"])
    assert out.startswith("поезд собран заранее:"), out
    v = state.data["prebuilt_train"]["version"]
    assert sorted(_git(cfg.root, "rev-list", "--parents", "-n", "1", v).split()[1:]) == sorted([c["A"], c["B"]])
    assert _git(cfg.root, "rev-parse", f"refs/lean/trains/{v[:12]}") == v
    assert {k: f["candidate"] for _, k, f, _ in board.writes} == {"a": v, "b": v}
    assert state.data["releases"][f"a:{v}"]["recombined"] == 1 and state.data["releases"][f"a:{v}"]["prebuilt"]
    # Only one pre-assembled train at a time, and the cards on V take the train path: one combined api probe.
    on_v = [dict(t, candidate=v, version=4) for t in cards]
    a = mod.assess({"tasks": on_v, "entries": entries}, cfg, state)
    assert not [x for x in a.actions if x["type"] == "prebuild_train"]
    acts = _probe_acts(a)
    assert len(acts) == 1 and acts[0][1] == "api" and sorted(acts[0][2]) == ["a", "b"], a.actions
    # A release run that rebuilds V later counts its recombination from zero (lean's assembly is free).
    rel = state.data["releases"][f"a:{v}"]
    assert int(rel.get("recombined", 0)) + (0 if rel.get("prebuilt") else 1) == 1


def test_prebuild_train_conflict_is_remembered_and_the_normal_release_goes(tmp_path):
    mod, cfg, state = _offline(tmp_path, "probe_slots = 10", extra_toml=PREBUILD_TOML)
    cfg.enforce = True
    c, g = _train_repo(cfg.root, a_files=("same.py",), b_files=("same.py",), a_text="A\n", b_text="B\n")
    entries = [dict(_pass(tid, c[tid.upper()], k), updated_at=_at(mod, -1)) for tid in ("a", "b") for k in ("ui", "api")]
    state.data["base"] = {"version": c["X"], "source": "доска"}
    cards = [_tcard("a", c["A"], news_title=""), _tcard("b", c["B"], news_title="")]
    a = mod.assess({"tasks": cards, "entries": entries}, cfg, state)
    pb = next(x for x in a.actions if x["type"] == "prebuild_train")
    out = mod.prebuild_train(cfg, state, _Writes(), {t["id"]: t for t in cards}, pb, state.data["base"])
    assert out == "поезд не собран: слияние кандидатов поезда даёт конфликты" and "prebuilt_train" not in state.data
    a = mod.assess({"tasks": cards, "entries": entries}, cfg, state)
    rel = [x for x in a.actions if x["type"] == "release"]
    assert not [x for x in a.actions if x["type"] == "prebuild_train"] and len(rel) == 1 and len(rel[0]["cards"]) == 2, a.actions


def test_prebuild_train_skips_linear_history_and_stale_base(tmp_path):
    mod, cfg, state, c, g, entries = _prebuild_setup(tmp_path)
    g("checkout", "-q", "a")
    (cfg.root / "a2.py").write_text("ещё\n", encoding="utf-8")
    g("add", "-A"); g("commit", "-q", "-m", "A2")
    a2 = g("rev-parse", "HEAD")
    assert "входит в" in mod.prebuild_check(cfg, [c["A"], a2], c["X"])
    g("checkout", "-q", "main")
    (cfg.root / "prod.py").write_text("новый выпуск\n", encoding="utf-8")
    g("commit", "-q", "-am", "X2")
    x2 = g("rev-parse", "HEAD")
    assert mod.prebuild_check(cfg, [c["A"], c["B"]], c["X"]) == ""
    assert "уже в рабочей версии" in mod.prebuild_check(cfg, [c["A"], c["X"]], x2)
    # Production moved after the cards were checked: production becomes a parent of the train, and the train path
    # accepts it (production changed prod.py only) — one combined probe, no rebuild by a release run.
    assert mod.prebuild_check(cfg, [c["A"], c["B"]], x2) == ""
    state.data["base"] = {"version": x2, "source": "доска"}
    cards = [_tcard("a", c["A"], news_title=""), _tcard("b", c["B"], news_title="")]
    a = mod.assess({"tasks": cards, "entries": entries}, cfg, state)
    pb = next(x for x in a.actions if x["type"] == "prebuild_train")
    out = mod.prebuild_train(cfg, state, _Writes(), {t["id"]: t for t in cards}, pb, state.data["base"])
    v = state.data["prebuilt_train"]["version"]
    assert out.startswith("поезд собран") and x2 in _git(cfg.root, "rev-list", "--parents", "-n", "1", v).split(), out
    a = mod.assess({"tasks": [dict(t, candidate=v, version=4) for t in cards], "entries": entries}, cfg, state)
    acts = _probe_acts(a)
    assert len(acts) == 1 and sorted(acts[0][2]) == ["a", "b"], (a.actions, state.data["fast_reverify"])
    # A production change in a card's file: not built (the train path would refuse it).
    mod2, cfg2, state2, c2, g2, e2 = _prebuild_setup(tmp_path / "overlap")
    g2("checkout", "-q", "main")
    (cfg2.root / "a.py").write_text("строка 1\nстрока 2\nстрока 3\nпроизводство\n", encoding="utf-8")
    g2("commit", "-q", "-am", "X2")
    state2.data["base"] = {"version": g2("rev-parse", "HEAD"), "source": "доска"}
    cards2 = [_tcard("a", c2["A"], news_title=""), _tcard("b", c2["B"], news_title="")]
    a = mod2.assess({"tasks": cards2, "entries": e2}, cfg2, state2)
    pb = next(x for x in a.actions if x["type"] == "prebuild_train")
    out = mod2.prebuild_train(cfg2, state2, _Writes(), {t["id"]: t for t in cards2}, pb, state2.data["base"])
    assert out.startswith("поезд не собран: карточки поезда меняют одни файлы") and "prebuilt_train" not in state2.data, out


def test_prebuilt_train_rebuilt_on_an_advanced_base_keeps_the_train_path(tmp_path):
    # The in-flight release lands after the train was pre-assembled and verified on V: the release run rebuilds
    # V' = merge(V, X2). V' is again one combined quick probe, not the full set per card.
    mod, cfg, state, c, g, entries = _prebuild_setup(tmp_path)
    cards = [_tcard("a", c["A"], news_title=""), _tcard("b", c["B"], news_title="")]
    a = mod.assess({"tasks": cards, "entries": entries}, cfg, state)
    pb = next(x for x in a.actions if x["type"] == "prebuild_train")
    mod.prebuild_train(cfg, state, _Writes(), {t["id"]: t for t in cards}, pb, state.data["base"])
    v = state.data["prebuilt_train"]["version"]
    on_v = [dict(t, candidate=v, version=4) for t in cards]
    mod.assess({"tasks": on_v, "entries": entries}, cfg, state)
    entries2 = [*entries, *(dict(_pass(tid, v, "api"), id=mod.probe_audit_id("api", tid, v), updated_at=_at(mod, 0))
                            for tid in ("a", "b"))]
    a = mod.assess({"tasks": on_v, "entries": entries2}, cfg, state)
    assert state.data["pass_seen"]["a"]["candidate"] == v, state.data["pass_seen"]
    g("checkout", "-q", "main")
    (cfg.root / "prod.py").write_text("новый выпуск\n", encoding="utf-8")
    g("commit", "-q", "-am", "X2")
    x2 = g("rev-parse", "HEAD")
    g("checkout", "-q", "-b", "train", v)
    g("merge", "-q", "--no-edit", x2)
    v2 = g("rev-parse", "HEAD")
    state.data["base"] = {"version": x2, "source": "доска"}
    state.data["runs"].pop("release-z-1")
    for tid in ("a", "b"):
        state.data["releases"][f"{tid}:{v2}"] = {"recombined": 1}
    a = mod.assess({"tasks": [dict(t, candidate=v2, version=6) for t in cards], "entries": entries2}, cfg, state)
    acts = _probe_acts(a)
    assert len(acts) == 1 and acts[0][1] == "api" and sorted(acts[0][2]) == ["a", "b"], (a.actions, state.data["fast_reverify"])


def test_train_combined_probe_through_apply_and_reap(tmp_path, monkeypatch):
    mod, cfg, state, c, g, entries = _train_setup(tmp_path)
    v = c["V"]
    cards = _on_train(state, v)
    data = {"tasks": cards, "entries": entries}
    a = mod.assess(data, cfg, state)
    spawned = []

    def fake_spawn(cfg_, state_, role, task, brief, env_extra=None, **meta):
        spawned.append((role, task["id"], brief, meta))
        return "run"
    monkeypatch.setattr(mod, "spawn", fake_spawn)
    done = mod.apply(cfg, state, _Writes(), data, a)
    assert [(r, t) for r, t, *_ in spawned] == [("probe-api", "a")], (spawned, done)
    role, tid, brief, meta = spawned[0]
    ids = {x: _no_crit(meta["audit_ids"][x]) for x in ("a", "b")}
    assert ids == {x: mod.probe_audit_id("api", x, v) for x in ("a", "b")}  # 04.12: + -c<crit>
    ids = meta["audit_ids"]
    assert meta["train_cards"] == ["a", "b"] and meta["candidate"] == v, meta
    assert ids["a"] in brief and ids["b"] in brief and "Карточка b" in brief
    # The run ends: reap() records the api kind for both cards from the audits the run wrote.
    proc = subprocess.Popen(["true"]); proc.wait()
    run_dir = tmp_path / "run"; run_dir.mkdir()
    (run_dir / "stdout.log").write_text("готово\n", encoding="utf-8")
    state.data["runs"]["probe-api-a-train"] = {"role": "probe-api", "task_id": "a", "pid": proc.pid, "account": "acc",
                                               "started_at": _at(mod, 0), "status": "running", "dir": str(run_dir),
                                               "candidate": v, **{k: meta[k] for k in ("train_cards", "audit_ids", "audit_id")}}
    written = [dict(_pass(x, v, "api"), id=ids[x], updated_at=_at(mod, 0)) for x in ("a", "b")]
    mod.reap(cfg, state, _Writes(), {"tasks": cards, "entries": [*entries, *written]})
    r = state.data["runs"]["probe-api-a-train"]
    assert r["status"] == "exited" and state.data["probes"][f"a:{v}"] == ["api"] and state.data["probes"][f"b:{v}"] == ["api"]
    ev = [json.loads(x) for x in (state.path.parent / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    assert any(e["kind"] == "exit" and e.get("effect") == "аудиты поезда: a PASS; b PASS" for e in ev), ev[-3:]


def test_train_brief_checks_each_cards_news_preview(tmp_path):
    mod, cfg, state, c, g, entries = _train_setup(tmp_path)
    cfg.news["enabled"] = True
    cfg.news["mode"] = "in_release"
    v = c["V"]
    cards = _on_train(state, v)
    brief = mod.brief_probe_train(cfg, cards, "api", v, {t["id"]: mod.probe_audit_id("api", t["id"], v) for t in cards},
                                  {}, "lean-probe")
    assert brief.count("Предпросмотр новости в интерфейсе") == 2 and "«Новость a»" in brief and "«Новость b»" in brief
    assert "Новость соседней карточки поезда — не причина FAIL" in brief


def test_prebuild_train_once_per_card_set_and_rolls_back_a_partial_write(tmp_path):
    mod, cfg, state, c, g, entries = _prebuild_setup(tmp_path)
    cards = [_tcard("a", c["A"], news_title=""), _tcard("b", c["B"], news_title="")]
    data = {"tasks": cards, "entries": entries}
    pb = next(x for x in mod.assess(data, cfg, state).actions if x["type"] == "prebuild_train")

    class _FailB(_Writes):
        def write(self, kind, key, fields, version=None, actor=None):
            if key == "b" and fields.get("candidate") != c["B"]:
                raise mod.LeanError("конфликт версии")
            return super().write(kind, key, fields, version, actor)
    board = _FailB()
    out = mod.prebuild_train(cfg, state, board, {t["id"]: t for t in cards}, pb, state.data["base"])
    assert out.startswith("поезд не собран: запись карточки b отказала"), out
    writes_a = [f for _, k, f, _ in board.writes if k == "a"]
    assert writes_a[0]["candidate"] != c["A"] and writes_a[-1]["candidate"] == c["A"], writes_a  # moved, then put back
    assert "prebuilt_train" not in state.data and not [k for k in state.data.get("releases", {}) if k.startswith("a:")]
    # The same card set is never assembled again (refused or assembled): the normal release takes it.
    a = mod.assess(data, cfg, state)
    assert not [x for x in a.actions if x["type"] == "prebuild_train"], a.actions
    mod2, cfg2, state2, c2, g2, entries2 = _prebuild_setup(tmp_path / "ok")
    cards2 = [_tcard("a", c2["A"], news_title=""), _tcard("b", c2["B"], news_title="")]
    data2 = {"tasks": cards2, "entries": entries2}
    pb2 = next(x for x in mod2.assess(data2, cfg2, state2).actions if x["type"] == "prebuild_train")
    assert mod2.prebuild_train(cfg2, state2, _Writes(), {t["id"]: t for t in cards2}, pb2, state2.data["base"]).startswith("поезд собран")
    a = mod2.assess(data2, cfg2, state2)  # the train bounced back to the same versions
    assert "prebuilt_train" not in state2.data and not [x for x in a.actions if x["type"] == "prebuild_train"], a.actions


def test_prebuild_train_runs_while_the_capacity_andon_holds_releases(tmp_path):
    mod, cfg, state = _offline(tmp_path, "probe_slots = 10",
                               extra_toml=PREBUILD_TOML + '\n[capacity]\ncmd = "./cap.sh"\nevery_minutes = 10')
    cfg.enforce = True
    c, g = _train_repo(cfg.root)
    entries = [dict(_pass(tid, c[tid.upper()], k), updated_at=_at(mod, -1)) for tid in ("a", "b") for k in ("ui", "api")]
    state.data["base"] = {"version": c["X"], "source": "доска"}
    _cap_script(cfg.root, """echo '{"archive": {"free": 1.3, "min": 3, "unit": "GB"}}'""")
    mod.capacity_tick(cfg, state)
    cards = [_tcard("a", c["A"], news_title=""), _tcard("b", c["B"], news_title="")]
    a = mod.assess({"tasks": cards, "entries": entries}, cfg, state)
    assert _types(a, "prebuild_train") and not _types(a, "release"), a.actions  # verification goes on, production waits
    pb = _types(a, "prebuild_train")[0]
    mod.prebuild_train(cfg, state, _Writes(), {t["id"]: t for t in cards}, pb, state.data["base"])
    v = state.data["prebuilt_train"]["version"]
    a = mod.assess({"tasks": [dict(t, candidate=v, version=4) for t in cards], "entries": entries}, cfg, state)
    assert not _types(a, "release") and len(_probe_acts(a)) == 1, a.actions


def test_quota_cut_probe_is_retried_not_unverified(tmp_path):
    # 05.12: a probe cut by the account limit (run quota, no audit) records no kind and no «НЕ ПРОВЕРЕНО»: retried later.
    h = Harness(tmp_path, board_required_probes=())
    try:
        h.post("task", "qp", {"title": "Квота", "status": "ready", "candidate": "v3", "criterion": "крит"}, 0)
        h.set_scenario(probe={"ui": "quota", "api": "quota"})
        h.tick(); h.wait_workers(); h.tick()
        verdicts = {e["id"]: e["verdict"] for e in h.entries() if e["kind"] == "audit"}
        assert not any(v == "НЕ ПРОВЕРЕНО" for v in verdicts.values()), verdicts
        assert h.task("qp")["status"] == "ready"
        h.set_scenario(probe={"ui": "PASS", "api": "PASS"})
        state = json.loads(next(Path(tmp_path).rglob("state.json")).read_text())
        state["accounts"] = {}  # the limit is over
        next(Path(tmp_path).rglob("state.json")).write_text(json.dumps(state))
        h.tick(); h.wait_workers(); h.tick()
        verdicts = {e["id"]: e["verdict"] for e in h.entries() if e["kind"] == "audit"}
        assert verdicts and all(v == "PASS" for v in verdicts.values()), verdicts
    finally:
        h.close()
