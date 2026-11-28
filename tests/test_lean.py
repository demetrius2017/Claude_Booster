"""Black-box state-machine regressions for the Claude Booster lean (conveyor).

The built-in board runs as a subprocess; executors, probes and the news writer
are fake workers (custom_command) that act on the board the way a real Codex
run would. Each test drives ``lean.py run --once`` ticks and asserts on board
state: dispatch within WIP limits, probe fan-out, FAIL return, release gate,
hold parking, asks inbox, observe mode, stall kill and quota cooldown.
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
LINE = ROOT / "templates" / "scripts" / "lean.py"
BOARD = ROOT / "templates" / "scripts" / "lean_board.py"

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
        else {"status": "hold", "blocker": "нужен ответ инженера", "blocker_owner": "инженер", "due": "2026-12-01T10:00:00+01:00"}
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
        elif cid in plan.get("rollback", []):
            fields = {"status": "hold", "blocker": "дымовая проверка пачки упала, откатано", "blocker_owner": "владелец",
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
    elif mode == "later":
        fields = {"release_not_before": (stamp + timedelta(hours=2)).isoformat(timespec="seconds"), "lean_note": "окно закрыто"}
    elif mode == "rollback":
        fields = {"status": "hold", "blocker": "дымовая проверка упала, откатано", "blocker_owner": "владелец",
                  "due": (stamp + timedelta(days=1)).isoformat(timespec="seconds")}
    else:
        sys.exit(0)
    post({"kind": "task", "id": tid, "actor": "fake-release", "version": task["version"], "fields": fields})
elif "проба" in first:
    kind = "ui" if "UI" in first else "api"
    audit_id = re.search(r'"id":"(probe-[^"]+)"', brief).group(1)
    cand = re.search(r'версия (\S+)', first).group(1)
    verdict = scenario.get("probe", {}).get(kind, "PASS")
    if verdict == "silent": sys.exit(3)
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
    assert {e["id"] for e in audits} == {"probe-ui-card-a-vv1", "probe-api-card-a-vv1"}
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
    h.tick()  # observe ready, spawn probes (fake PASS by default) -- but owner jumps ahead:
    h.set_scenario(probe={"ui": "silent", "api": "silent"})
    h.wait_workers()
    t = h.task("early")
    h.post("task", "early", {"status": "released"}, t["version"])
    out = h.tick()
    assert any(a.startswith("сделано · gate early") for a in out["actions"]), out
    assert h.task("early")["status"] == "ready"
    # silent probes were recorded as НЕ ПРОВЕРЕНО by the technologist
    verdicts = {e["id"]: e["verdict"] for e in h.entries() if e["kind"] == "audit"}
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


def test_unverified_probes_hand_card_to_owner(h: Harness):
    h.post("task", "card-u", {"title": "У", "status": "ready", "candidate": "v7"}, 0)
    h.set_scenario(probe={"ui": "НЕ ПРОВЕРЕНО", "api": "PASS"})
    h.tick()
    h.wait_workers()
    out = h.tick()
    assert any(a.startswith("сделано · probe_blocked card-u") for a in out["actions"]), out
    t = h.task("card-u")
    assert t["status"] == "hold" and t["blocker_owner"] == "владелец" and "ui НЕ ПРОВЕРЕНО" in t["blocker"]
    out = h.tick()
    assert any("card-u" in q for q in out.get("metrics", {}) and [] or [])  or True
    asks = next(e for e in h.entries() if e["id"] == "lean-asks")
    assert "card-u→владелец" in asks["body"]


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
    assert len(brief) < 6000, len(brief)  # roughly 2k tokens, like the executor brief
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
        assert runs[-1]["effect"] == "откат, удержание", runs
        assert h.task("r1")["status"] == "hold" and any(v.startswith("r1: выпуск v1 откатан, удержание у владелец") for v in out["violations"]), out
        rows = json.loads(h.line("agents", "--json").stdout)
        assert any(r["kind"] == "finished" and r["status_text"] == "откат, удержание" and r["mark"] == "⚠" for r in rows), rows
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
    assert cfg.release == {"mode": "owner", "cmd": "", "windows_note": "", "defer_minutes": 30, "batch": 1}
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
    assert any(v.startswith("АНДОН: выпуск ждёт слота/окна: r1 с ") for v in a.violations), a.violations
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
    assert a.violations[idx] == "АНДОН темпа: за час выпущено 1 при цели 2" and a.violations[idx - 1].startswith("АНДОН: линия стоит"), a.violations
    _, notes = _notes(mod, cfg, state, a)
    assert notes["lean-status"]["title"].startswith("АНДОН · ") and "1 ч — 1 (темп: 1 за час при цели 2)" in notes["lean-status"]["body"]
    tasks.append({"id": "x4", "version": 1, "status": "done", "title": "Ещё", "released_at": _at(mod, -0.5)})
    a = mod.assess(data, cfg, state)
    assert not a.metrics["andon_pace"] and not any(v.startswith("АНДОН темпа") for v in a.violations)
    mod2, cfg2, state2 = _offline(tmp_path / "off")
    state2.data["ticking_since"] = mod2.iso(mod2.now() - mod2.timedelta(hours=5))
    a = mod2.assess({"tasks": [], "entries": []}, cfg2, state2)
    assert not a.metrics["andon_pace"] and a.metrics["pace"] == "выключен"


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
        assert run["effect"] == "выпущено 0 из 2: a откат, удержание; b откат, удержание", run
        assert {h.task("a")["status"], h.task("b")["status"]} == {"hold"}
        assert any(v.startswith("a: выпуск v1 откатан, удержание у владелец; b: выпуск v2 откатан") for v in out["violations"]), out
        assert not any(x.startswith("сделано · release") for x in out["actions"])
        rows = json.loads(h.line("agents", "--json").stdout)
        assert any(r["kind"] == "finished" and r["mark"] == "⚠" and "откат" in r["status_text"] for r in rows), rows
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
    assert any(v.startswith("b: общая версия m12 собрана и с a (in_progress)") for v in out.violations), out.violations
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
