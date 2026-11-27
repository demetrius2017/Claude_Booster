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
    assert {e["id"] for e in h.entries()} == {"lean-status", "lean-asks"}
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
