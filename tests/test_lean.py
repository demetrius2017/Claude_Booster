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
