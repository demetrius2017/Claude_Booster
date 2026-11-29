"""Focused tests for the read-only lean dashboard (templates/scripts/lean_dash.py).

Covers: the /api/dash snapshot on a fixture board + state (stations, probe lanes, siding, takt, flow seeding,
swimlanes, asks, andon), strict read-only behaviour towards the technologist's state, history bounding, and the
red "нет связи с доской" strip when the board is unreachable (also through the HTTP server).
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import socket
import sys
import threading
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DASH_PATH = ROOT / "templates" / "scripts" / "lean_dash.py"


@pytest.fixture(scope="module")
def dash():
    spec = importlib.util.spec_from_file_location("lean_dash_under_test", DASH_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def lean(dash):
    return dash.load_lean()


def iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture()
def project(tmp_path, monkeypatch, lean):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))
    root = tmp_path / "proj"
    (root / ".claude").mkdir(parents=True)
    port = free_port()  # nothing listens here
    (root / ".claude" / "lean.toml").write_text(
        f'[project]\nname = "Проба"\nroot = "{root}"\n[board]\nadapter = "builtin"\nport = {port}\nenforce = true\n'
        '[limits]\nin_progress = 1\nready = 2\n[probes]\nrequired = ["ui", "api"]\n', encoding="utf-8")
    cfg = lean.load_config(root / ".claude" / "lean.toml")
    return cfg


def fixture_board(now_: datetime) -> dict:
    ago = lambda m: iso(now_ - timedelta(minutes=m))  # noqa: E731
    tasks = [
        {"id": "q1", "title": "Очередная карточка", "status": "open", "priority": "P1", "criterion": "видно X",
         "version": 1, "updated_at": ago(50)},
        {"id": "w1", "title": "Карточка в работе", "status": "in_progress", "priority": "P1", "criterion": "видно Y",
         "version": 2, "updated_at": ago(3)},
        {"id": "r1", "title": "Готова к проверке", "status": "ready", "priority": "P2", "criterion": "видно Z",
         "candidate": "abc123", "version": 3, "updated_at": ago(20)},
        {"id": "s1", "title": "Выпущена недавно", "status": "released", "criterion": "есть",
         "candidate": "def456", "released_at": ago(30), "updated_at": ago(25), "version": 4},
        {"id": "s2", "title": "Выпущена давно", "status": "released", "criterion": "есть",
         "released_at": iso(now_ - timedelta(hours=30)), "version": 1},
        {"id": "h1", "title": "Ждёт ответа", "status": "hold", "criterion": "есть", "blocker": "нужен ответ по щиту",
         "blocker_owner": "Проектировщик", "due": iso(now_ - timedelta(hours=2)), "version": 1},
        {"id": "n1", "title": "Подтвердить", "status": "not_verified", "criterion": "есть", "owner": "Сметчик",
         "next": "подтвердить на схеме", "version": 1},
    ]
    entries = [{"id": "probe-ui-r1-vabc123", "kind": "audit", "task_id": "r1", "candidate": "abc123", "verdict": "PASS"}]
    return {"tasks": tasks, "entries": entries, "revision": "r"}


def fixture_state(lean, cfg, now_: datetime):
    state = lean.State(cfg.state_dir)
    run_dir = cfg.state_dir / "runs" / "executor-q0"
    run_dir.mkdir(parents=True)
    (run_dir / "last.md").write_text("Сделано: карточка закрыта\n", encoding="utf-8")
    live_dir = cfg.state_dir / "runs" / "executor-w1"
    live_dir.mkdir(parents=True)
    (live_dir / "stdout.log").write_text("", encoding="utf-8")
    state.data["runs"] = {
        "executor-q0": {"role": "executor", "task_id": "q0", "status": "exited", "dir": str(run_dir), "pid": 1,
                        "started_at": iso(now_ - timedelta(hours=2)), "ended_at": iso(now_ - timedelta(hours=1, minutes=30)),
                        "effect": "карточка закрыта"},
        "executor-w1": {"role": "executor", "task_id": "w1", "status": "running", "dir": str(live_dir),
                        "pid": os.getpid(), "expect": "", "started_at": iso(now_ - timedelta(minutes=10))},
        "ancient": {"role": "news", "task_id": "s2", "status": "exited", "dir": str(run_dir), "pid": 1,
                    "started_at": iso(now_ - timedelta(hours=30)), "ended_at": iso(now_ - timedelta(hours=29))},
    }
    state.data["last_tick"] = {"at": iso(now_ - timedelta(seconds=20)), "actions": ["сделано · dispatch w1"], "violations": []}
    state.save()
    return lean.State(cfg.state_dir)  # fresh, as the dashboard reads it


def test_snapshot_from_fixture(dash, lean, project):
    now_ = lean.now()
    state = fixture_state(lean, project, now_)
    history = [{"at": iso(now_ - timedelta(minutes=5)), "counts": {"queue": 2, "work": 1, "check": 0, "release": 0, "people": 2}}]
    snap = dash.build_snapshot(lean, project, state, fixture_board(now_), history, now_)
    json.dumps(snap, ensure_ascii=False)  # serialisable

    st = {s["id"]: s for s in snap["stations"]}
    assert [t["id"] for t in st["queue"]["tokens"]] == ["q1"]
    assert [t["id"] for t in st["work"]["tokens"]] == ["w1"]
    assert st["work"]["limit"] == 1 and st["check"]["limit"] == 2
    check = st["check"]["tokens"][0]
    assert check["id"] == "r1" and check["lanes"] == {"ui": "pass", "api": "wait"} and check["candidate"] == "abc123"
    assert [t["id"] for t in st["site"]["tokens"]] == ["s1"]  # s2 is older than 24 h
    assert {t["id"] for t in snap["siding"]["tokens"]} == {"h1", "n1"}
    assert snap["counts"] == {"queue": 1, "work": 1, "check": 1, "release": 0, "site": 1, "done": 0, "people": 2}

    # Agents: the live executor docks at "Работа"; the technologist is the andon's own row.
    exe = next(a for a in snap["agents"] if a["role"] == "executor")
    assert exe["station"] == "work" and exe["task_id"] == "w1" and exe["level"] == "green"
    assert any(a["kind"] == "technologist" for a in snap["agents"])
    assert snap["andon"]["level"] == "run"
    assert snap["andon"]["text"].startswith("Линия идёт: исполнитель на w1")

    # Takt: one release in the last hour, in the newest hourly bin.
    assert snap["takt"]["released_1h"] == 1 and snap["takt"]["hours"][23] == 1 and sum(snap["takt"]["hours"]) == 1
    assert snap["takt"]["target"] is None

    # Flow: seeded hourly points carry only the released band; the live sample carries all bands.
    pts = snap["cfd"]["points"]
    seeded = [p for p in pts if p["seeded"]]
    live = [p for p in pts if not p["seeded"]]
    assert seeded and all(set(p["values"]) == {"site"} for p in seeded)
    assert len(live) == 1 and live[0]["values"]["work"] == 1 and live[0]["values"]["site"] == 1

    # Swimlanes: finished run coloured by lean's finished_status, live run "run", the 30 h old run dropped.
    lanes = {l["id"]: l for l in snap["swimlanes"]["lanes"]}
    outcomes = sorted(b["outcome"] for b in lanes["executor"]["bars"])
    assert outcomes == ["ok", "run"]
    assert lanes["news"]["bars"] == []

    # People: asks grouped by addressee; the hold past its due date is overdue.
    groups = {g["name"]: g for g in snap["asks"]}
    assert groups["Проектировщик"]["overdue"] == 1 and groups["Проектировщик"]["items"][0]["task_id"] == "h1"
    assert groups["Сметчик"]["items"][0]["kind"] == "подтвердить"


def test_snapshot_is_read_only(dash, lean, project):
    now_ = lean.now()
    fixture_state(lean, project, now_)
    sd = project.state_dir
    before = {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in sd.iterdir() if p.is_file()}
    state = dash.read_state(lean, project)
    dash.build_snapshot(lean, project, state, fixture_board(now_), [], now_)
    after = {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in sd.iterdir() if p.is_file()}
    assert after == before  # no state.json save, no lock, no events
    assert "lock" not in after and "events.jsonl" not in after


def test_read_state_never_creates_missing_dir(dash, lean, project):
    assert not project.state_dir.exists()
    state = dash.read_state(lean, project)
    assert not project.state_dir.exists()
    assert state.data["runs"] == {}
    snap = dash.build_snapshot(lean, project, state, {"tasks": [], "entries": []}, [], lean.now())
    assert snap["andon"]["level"] == "wait" and "очередь пуста" in snap["andon"]["text"]


def test_history_bounded_by_lines_and_age(dash, tmp_path):
    path = tmp_path / "dash" / "history.jsonl"
    hist = dash.History(path, max_lines=10, max_hours=2)
    now_ = datetime.now(timezone.utc)
    hist.append({"at": iso(now_ - timedelta(hours=5)), "counts": {}}, now_)  # too old: dropped at compaction
    for i in range(25):
        hist.append({"at": iso(now_ - timedelta(minutes=25 - i)), "counts": {"queue": i}}, now_)
    items = hist.snapshot()
    assert len(items) <= 10 and items[-1]["counts"]["queue"] == 24
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) <= 11
    assert all(json.loads(x)["at"] >= iso(now_ - timedelta(hours=2)) for x in lines)
    # Corrupt and old lines are skipped on load.
    with path.open("a", encoding="utf-8") as fh:
        fh.write("{not json\n")
        fh.write(json.dumps({"at": iso(now_ - timedelta(hours=9))}) + "\n")
    again = dash.History(path, max_lines=10, max_hours=2)
    assert len(again.snapshot()) <= 10 and all("counts" in s for s in again.snapshot())
    assert not list(path.parent.glob("*.tmp"))


def test_board_down_shows_red_strip_over_http(dash, lean, project, tmp_path):
    history = dash.History(tmp_path / "h.jsonl")
    d = dash.Dash(lean, project, history, board_timeout=1.0)
    snap = d.refresh()
    assert snap["board_ok"] is False and snap["error"]
    assert snap["andon"]["level"] == "stop" and snap["andon"]["text"].startswith("Нет связи с доской: ")
    assert not (tmp_path / "h.jsonl").exists()  # no sample from a failed read

    server = ThreadingHTTPServer(("127.0.0.1", 0), dash.make_handler(d))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        body = json.loads(urllib.request.urlopen(base + "/api/dash", timeout=5).read())
        assert body["andon"]["level"] == "stop" and "Нет связи с доской" in body["andon"]["text"]
        health = json.loads(urllib.request.urlopen(base + "/healthz", timeout=5).read())
        assert health == {"ok": True, "board_ok": False, "generated_at": body["generated_at"]}
        page = urllib.request.urlopen(base + "/", timeout=5).read().decode("utf-8")
        assert "<svg id=\"line\"" in page and "/api/dash" in page
    finally:
        server.shutdown()
        server.server_close()


def test_board_down_keeps_last_floor(dash, lean, project, tmp_path):
    now_ = lean.now()
    d = dash.Dash(lean, project, dash.History(tmp_path / "h.jsonl"), board_timeout=1.0)
    d.last_data, d.last_data_at = fixture_board(now_), iso(now_)
    snap = d.refresh()
    assert snap["andon"]["level"] == "stop" and snap["stale_board_at"] == iso(now_)
    assert snap["counts"]["work"] == 1  # the last known floor stays under the red strip


def test_page_is_self_contained():
    page = (ROOT / "templates" / "scripts" / "lean_dash.html").read_text(encoding="utf-8")
    hosts = set(re.findall(r"https?://([^/\"'\s)]+)", page))
    assert hosts <= {"fonts.googleapis.com", "fonts.gstatic.com", "www.w3.org"}, hosts
    assert "<script src" not in page
    assert ".innerHTML" not in page  # board text is agent-written: only textContent
    assert "prefers-reduced-motion" in page


def test_without_probes_ready_stays_at_check(dash, lean, project):
    project.probes["required"] = []
    now_ = lean.now()
    snap = dash.build_snapshot(lean, project, dash.read_state(lean, project), fixture_board(now_), [], now_)
    st = {s["id"]: s for s in snap["stations"]}
    assert st["check"]["lanes"] == [] and [t["id"] for t in st["check"]["tokens"]] == ["r1"]
    assert st["check"]["tokens"][0]["lanes"] == {}


def test_stale_technologist_stops_the_line(dash, lean, project):
    now_ = lean.now()
    fixture_state(lean, project, now_)
    data = json.loads((project.state_dir / "state.json").read_text(encoding="utf-8"))
    data["last_tick"]["at"] = iso(now_ - timedelta(minutes=15))  # > max(3 polls, 10 min), < stall_minutes
    (project.state_dir / "state.json").write_text(json.dumps(data), encoding="utf-8")
    snap = dash.build_snapshot(lean, project, dash.read_state(lean, project), fixture_board(now_), [], now_)
    assert snap["andon"]["level"] == "stop" and snap["andon"]["text"].startswith("Линия без технолога")
    assert snap["andon"]["minutes"] >= 15


def test_read_state_refuses_writes(dash, lean, project):
    state = dash.read_state(lean, project)
    for call in (state.save, state.lock, lambda: state.event("x")):
        with pytest.raises(RuntimeError):
            call()
    assert not project.state_dir.exists()


def test_prose_candidate_blocks_check_and_stops_line(dash, lean, project):
    now_ = lean.now()
    board = fixture_board(now_)
    board["tasks"] = [t for t in board["tasks"] if t["id"] != "w1"]  # nothing live: the whole line is held
    r1 = next(t for t in board["tasks"] if t["id"] == "r1")
    r1["candidate"] = "02475e10956fa3e184c46d2ba1be109082301236 / sha256 of the image"
    snap = dash.build_snapshot(lean, project, dash.read_state(lean, project), board, [], now_)
    tok = next(s for s in snap["stations"] if s["id"] == "check")["tokens"][0]
    assert tok["blocked"] and tok["blocked_short"] == "версия — текст, а не коммит"
    assert tok["candidate"].startswith("02475e10…")  # long hashes shortened for people
    assert snap["andon"]["level"] == "stop" and snap["andon"]["text"].startswith("Линия стоит: у 1 карточки на проверке версия кандидата")
    assert snap["andon"]["blocked"] == ["r1"] and snap["flow"]["bottleneck"] == "check" and snap["flow"]["state"] == "stop"
    assert all("candidate должен" not in c for c in snap["andon"]["causes"])


def test_good_candidate_is_not_blocked(dash, lean, project):
    now_ = lean.now()
    snap = dash.build_snapshot(lean, project, dash.read_state(lean, project), fixture_board(now_), [], now_)
    tok = next(s for s in snap["stations"] if s["id"] == "check")["tokens"][0]
    assert tok["blocked"] == "" and snap["flow"]["blocked"] == []


def test_past_due_not_verified_is_late_but_not_overdue(dash, lean, project):
    now_ = lean.now()
    board = fixture_board(now_)
    n1 = next(t for t in board["tasks"] if t["id"] == "n1")
    n1["due"] = iso(now_ - timedelta(hours=23))
    snap = dash.build_snapshot(lean, project, dash.read_state(lean, project), board, [], now_)
    g = next(g for g in snap["asks"] if g["name"] == "Сметчик")
    q = g["items"][0]
    assert q["overdue"] is False  # lean's escalation meaning is untouched
    assert q["late"] is True and 23 * 60 - 2 <= q["late_minutes"] <= 23 * 60 + 2 and g["late"] == 1
    assert snap["asks"][0]["late"] >= 1  # late groups sort first


def test_takt_without_target(dash, lean, project):
    now_ = lean.now()
    snap = dash.build_snapshot(lean, project, dash.read_state(lean, project), fixture_board(now_), [], now_)
    assert snap["takt"]["target"] is None and len(snap["takt"]["hours"]) == 24
    project.limits["target_releases_per_hour"] = 2
    snap = dash.build_snapshot(lean, project, dash.read_state(lean, project), fixture_board(now_), [], now_)
    assert snap["takt"]["target"] == 2.0


def test_closed_without_release_is_not_on_site(dash, lean, project):
    """done + release_skip (nothing to ship) is never a release token «на сайте» or a takt count."""
    now_ = lean.now()
    board = fixture_board(now_)
    base = dash.build_snapshot(lean, project, dash.read_state(lean, project), board, [], now_)
    board["tasks"].append({"id": "skip1", "version": 1, "title": "Репетиция", "status": "done", "candidate": "v9",
                           "release_skip": "проверка на копии, выпускать нечего", "updated_at": iso(now_)})
    snap = dash.build_snapshot(lean, project, dash.read_state(lean, project), board, [], now_)
    site = next(s for s in snap["stations"] if s["id"] == "site")["tokens"]
    assert "skip1" not in {t.get("id") for t in site}
    assert snap["takt"]["released_24h"] == base["takt"]["released_24h"]


def test_result_kinds_finish_at_done_station_with_a_kind_marker(dash, lean, project):
    """check / doc / ops cards carry a kind marker, are checked on the single result lane and finish at «Готово»,
    never «на сайте» or the takt."""
    now_ = lean.now()
    board = fixture_board(now_)
    base = dash.build_snapshot(lean, project, dash.read_state(lean, project), board, [], now_)
    board["tasks"] += [
        {"id": "c1", "version": 1, "title": "Репетиция восстановления", "status": "ready", "candidate": "rcpt1",
         "criterion": "копия восстановлена", "work_kind": "проверка", "updated_at": iso(now_)},
        {"id": "d1", "version": 2, "title": "Спецификация", "status": "done", "candidate": "r2", "work_kind": "doc",
         "result": "написано", "updated_at": iso(now_ - timedelta(minutes=5))},
        {"id": "o1", "version": 2, "title": "Старая операция", "status": "done", "work_kind": "ops",
         "updated_at": iso(now_ - timedelta(hours=30))},
    ]
    board["entries"].append({"id": "probe-result-c1-vrcpt1", "kind": "audit", "task_id": "c1", "candidate": "rcpt1",
                             "verdict": "PASS", "probe": "result"})
    snap = dash.build_snapshot(lean, project, dash.read_state(lean, project), board, [], now_)
    st = {s["id"]: s for s in snap["stations"]}
    assert [s["id"] for s in snap["stations"]] == ["queue", "work", "check", "release", "site", "done"]
    assert st["done"]["label"] == "Готово"
    check = next(t for t in st["check"]["tokens"] if t["id"] == "c1")
    assert check["kind"] == "check" and check["kind_label"] == "проверка" and check["lanes"] == {"result": "pass"}
    assert "kind" not in next(t for t in st["check"]["tokens"] if t["id"] == "r1")  # a change has no marker
    done = st["done"]["tokens"]
    assert [t["id"] for t in done] == ["d1"] and done[0]["kind_label"] == "документ"  # o1 is older than 24 h
    assert "d1" not in {t["id"] for t in st["site"]["tokens"]} and snap["counts"]["done"] == 1
    assert snap["takt"]["released_24h"] == base["takt"]["released_24h"]
    assert snap["metrics"]["closed_by_kind_24h"] == 1
    # A change closed as "nothing to ship" also finishes at «Готово», with its reason.
    board["tasks"].append({"id": "skip1", "version": 1, "title": "Нечего выпускать", "status": "done", "candidate": "v9",
                           "release_skip": "проверка на копии", "updated_at": iso(now_)})
    snap = dash.build_snapshot(lean, project, dash.read_state(lean, project), board, [], now_)
    done = next(s for s in snap["stations"] if s["id"] == "done")["tokens"]
    assert {t["id"] for t in done} == {"d1", "skip1"} and next(t for t in done if t["id"] == "skip1")["skip"] == "проверка на копии"
    page = (Path(dash.__file__).parent / "lean_dash.html").read_text(encoding="utf-8")
    assert 'done: "готово"' in page and "KIND_SHORT" in page and "done: 1100" in page


def test_strategist_waits_are_marked_on_queue_tokens_and_the_role_has_a_label(dash, lean, project):
    (project.root / "docs").mkdir()
    (project.root / "docs" / "s.md").write_text("## Миссия\nа\n## Видение\nб\n## Стратегия\nв\n", encoding="utf-8")
    project.strategy.update({"enabled": True, "path": "docs/s.md"})
    now_ = lean.now()
    snap = dash.build_snapshot(lean, project, dash.read_state(lean, project), fixture_board(now_), [], now_)
    queue = next(s for s in snap["stations"] if s["id"] == "queue")
    q1 = next(t for t in queue["tokens"] if t["id"] == "q1")
    assert q1["strategy"] == "ждёт сверки со стратегией"
    assert snap["metrics"]["strategy_waits_in"] == 1 and snap["metrics"]["strategy_rejected_24h"] == 0
    assert dash.ROLE_LABEL["strategist"] == "Стратег" and dash.ROLE_STATION["strategist"] == "queue"
    project.strategy["enabled"] = False
    snap = dash.build_snapshot(lean, project, dash.read_state(lean, project), fixture_board(now_), [], now_)
    assert "strategy" not in next(t for s in snap["stations"] if s["id"] == "queue" for t in s["tokens"] if t["id"] == "q1")


def test_shared_resources_are_a_station_with_load_and_read_only(dash, lean, project, tmp_path):
    now_ = lean.now()
    snap = dash.build_snapshot(lean, project, dash.read_state(lean, project), fixture_board(now_), [], now_)
    assert snap["resources"] == []  # no [[resources]]: nothing new on the panel
    project.resources = lean.load_resources([{"name": "vm", "capacity": 2, "check_cmd": "exit 1", "stop_cmd": "exit 1",
                                              "hint": "тяжёлые контейнеры"}])
    d = lean.resource_dir(project, "vm")
    d.mkdir(parents=True)
    import fcntl
    held = open(d / "slot-0.lock", "w")  # a live holder = an exclusive flock (what lean.py slot takes)
    fcntl.flock(held, fcntl.LOCK_EX)
    held.write(json.dumps({"pid": os.getpid(), "role": "probe-api", "task_id": "r1", "since": iso(now_), "command": "docker run x"}))
    held.flush()
    try:
        before = sorted(p.name for p in d.rglob("*"))
        snap = dash.build_snapshot(lean, project, dash.read_state(lean, project), fixture_board(now_), [], now_)
        assert sorted(p.name for p in d.rglob("*")) == before  # probes only: no file created, no command run
    finally:
        held.close()
    (r,) = snap["resources"]
    assert (r["name"], r["held"], r["capacity"], r["queue"], r["level"]) == ("vm", 1, 2, 0, "run")
    assert r["holders"][0]["role"] == "probe-api" and r["holders"][0]["task_id"] == "r1"
    assert r["line"] == "vm 1/2" and r["hint"] == "тяжёлые контейнеры"
    assert not any(s["id"] == "vm" for s in snap["stations"]) and "vm" not in snap["counts"]  # CFD/history untouched
    snap = dash.build_snapshot(lean, project, dash.read_state(lean, project), fixture_board(now_), [], now_)
    assert snap["resources"][0]["held"] == 0 and snap["resources"][0]["level"] == "idle"
    page = (ROOT / "templates" / "scripts" / "lean_dash.html").read_text(encoding="utf-8")
    assert "Общие ресурсы" in page and "renderResources" in page


def test_pending_base_advance_is_shown_next_to_the_base(dash, lean, project, tmp_path):
    """«основа: X; ожидают в production: Y (card)» while an advance waits in production; nothing extra without one."""
    now_ = lean.now()
    state = lean.State(tmp_path / "st")
    snap = dash.build_snapshot(lean, project, state, fixture_board(now_), [], now_)
    assert snap["base"] == {"version": "", "line": "", "pending": []}
    state.data["base"] = {"version": "583f7e19", "source": "release.base_cmd",
                          "pending": [{"task_id": "fixture-sha", "candidate": "bc572dbe", "at": iso(now_)}]}
    snap = dash.build_snapshot(lean, project, state, fixture_board(now_), [], now_)
    assert snap["base"]["line"] == "основа: 583f7e19 (release.base_cmd); ожидают в production: bc572dbe (fixture-sha)"
    assert snap["base"]["pending"] == [{"task_id": "fixture-sha", "candidate": "bc572dbe"}]
    page = (Path(dash.__file__).parent / "lean_dash.html").read_text(encoding="utf-8")
    assert 'id="andon-base"' in page and "base.pending" in page


def test_gate_andon_stops_the_dashboard_with_the_lean_line(dash, lean, project):
    from types import SimpleNamespace
    line = "АНДОН: выпуск ждёт стратега — лимит 48 запусков за сутки исчерпан, ждут сверки 3: a, b, c (с 07:02)"
    a = SimpleNamespace(metrics={"andon_gate": True, "gate_andons": [line], "andon_release": True},
                        violations=[line, "АНДОН: проверено, но не выпущено: a с 07:00 (60 мин, ждёт сверки со стратегией)"],
                        queue=[], ready=[], awaiting=[])
    out = dash.andon_state(lean, project, None, a, [], {"level": "green", "age_minutes": 1}, "", lean.now())
    assert out["level"] == "stop" and out["text"] == "В" + line[len("АНДОН: в"):], out
    a.metrics = {"andon_gate": False, "gate_andons": []}
    a.violations = []
    assert dash.andon_state(lean, project, None, a, [], {"level": "green", "age_minutes": 1}, "", lean.now())["level"] != "stop"


def test_rnd_lab_is_a_lane_of_its_own_not_counted_in_the_flow(dash, lean, project):
    now_ = lean.now()
    board = fixture_board(now_)
    plain = dash.build_snapshot(lean, project, fixture_state(lean, project, now_), board, [], now_)
    assert plain["rnd"] == {"enabled": False}
    # The same line with the lab on and a study running.
    (project.root / "docs").mkdir(exist_ok=True)
    (project.root / "docs" / "rnd.md").write_text("## Миссия\nноль вопросов\n## Метрика\nвопросов на смету\n## Исследования\n"
                                                 "1. **Инвентаризация вопросов.** каталог\n2. **Шкафы с запасом.** 565 -> 800\n",
                                                 encoding="utf-8")
    project.rnd = lean.load_rnd({"enabled": True, "charter": "docs/rnd.md"})
    state = lean.State(project.state_dir)
    key = lean.rnd_key("Инвентаризация вопросов")
    run_dir = project.state_dir / "runs" / "rnd-x"
    run_dir.mkdir(parents=True)
    (run_dir / "stdout.log").write_text("", encoding="utf-8")
    state.data["runs"]["rnd-x"] = {"role": "rnd", "task_id": "", "status": "running", "dir": str(run_dir), "pid": os.getpid(),
                                   "expect": "", "started_at": iso(now_ - timedelta(minutes=5)), "study": key,
                                   "study_title": "Инвентаризация вопросов", "account": "acct"}
    state.data["rnd"] = {"studies": {key: {"title": "Инвентаризация вопросов", "n": 1, "status": "running",
                                           "run": "rnd-x", "report": "reports/rnd/2026-11-29_study-1.md"}}, "cards_total": 2}
    snap = dash.build_snapshot(lean, project, state, board, [], now_)
    json.dumps(snap, ensure_ascii=False)
    r = snap["rnd"]
    assert r["enabled"] and r["cards_total"] == 2 and [s["status"] for s in r["studies"]] == ["running", "pending"]
    assert r["line"].startswith("R&D: исследование 1 — Инвентаризация вопросов (идёт), карточек предложено 2"), r["line"]
    assert [a["role"] for a in r["agents"]] == ["rnd"] and r["agents"][0]["station"] == "rnd" and r["agents"][0]["label"] == "R&D"
    # Not a station, not WIP: stations, counts and flow metrics are those of the line without the lab.
    assert [s["id"] for s in snap["stations"]] == [s["id"] for s in plain["stations"]]
    assert snap["counts"] == plain["counts"] and snap["metrics"]["in_progress"] == plain["metrics"]["in_progress"]
    assert "rnd" not in dash.sample_of(snap)["counts"]
    lane = next(x for x in snap["swimlanes"]["lanes"] if x["id"] == "rnd")
    assert lane["label"] == "R&D" and lane["bars"][0]["outcome"] == "run"
    page = (Path(dash.__file__).parent / "lean_dash.html").read_text(encoding="utf-8")
    assert 'id="rnd-panel"' in page and "renderRnd()" in page


def test_a_lone_rnd_study_does_not_make_an_idle_line_look_moving(dash, lean, project):
    now_ = lean.now()
    project.rnd = lean.load_rnd({"enabled": True, "charter": "docs/rnd.md"})
    idle = {"tasks": [], "entries": []}
    state = lean.State(project.state_dir)
    state.data["last_tick"] = {"at": iso(now_ - timedelta(seconds=20)), "actions": [], "violations": []}
    before = dash.build_snapshot(lean, project, state, idle, [], now_)
    run_dir = project.state_dir / "runs" / "rnd-y"
    run_dir.mkdir(parents=True)
    (run_dir / "stdout.log").write_text("", encoding="utf-8")
    state.data["runs"]["rnd-y"] = {"role": "rnd", "task_id": "", "status": "running", "dir": str(run_dir), "pid": os.getpid(),
                                   "expect": "", "started_at": iso(now_ - timedelta(minutes=2)), "study": "s1", "account": "a"}
    after = dash.build_snapshot(lean, project, state, idle, [], now_)
    assert after["andon"]["level"] == before["andon"]["level"] and after["andon"]["text"] == before["andon"]["text"]
    assert after["flow"]["state"] == before["flow"]["state"] and "R&D" not in after["andon"]["text"]
