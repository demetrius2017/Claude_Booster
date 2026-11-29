#!/usr/bin/env python3
"""Claude Booster lean dashboard: a read-only andon board for a project's conveyor.

Purpose
-------
Show the lean line as a living factory floor instead of text notes: the andon
strip (one plain sentence, coloured by state), the conveyor with every card as a
token at its station and every live agent docked where it works, the takt
(releases in the last hour vs target, 24 h sparkline), a cumulative flow diagram,
agent swimlanes for the last hours and the people inbox. All semantics come from
``lean.py`` itself (``assess``, ``agent_health``, ``finished_status``), so the
panel says what the technologist would say.

Contract
--------
Input: ``--config <project>/.claude/lean.toml``. Reads the board
(``GET /api/workspace``) and the technologist's state directory
(``state.json``, ``runs/<id>/{stdout.log,last.md}``). Never locks the state,
never writes the state or the board; shared resources (``[[resources]]``) are read by probing their slot locks with a
shared non-blocking flock (no file is created, no resource command runs). The only file it writes is its own history
``<project>/outputs/lean/dash/history.jsonl`` (one sample a minute, bounded by
age and line count, compacted via tmp + os.replace).
Output: HTTP on ``--host`` (default 127.0.0.1) and ``--port`` (default 0 = a free
port; the URL is printed): ``/`` page, ``/api/dash`` JSON snapshot, ``/healthz``.
A board or lean failure becomes ``error`` in the snapshot (the page shows a red
strip "нет связи с доской: <причина>"), never an empty page.

CLI / Examples
--------------
    python3 lean_dash.py --config /path/to/project/.claude/lean.toml
    python3 lean_dash.py --config ... --port 18790 --host 127.0.0.1
    python3 lean_dash.py --config ... --once        # print one /api/dash snapshot and exit

Limitations
-----------
Python 3.11+ stdlib only. ``lean.py`` is imported once at start (restart the
dashboard after upgrading lean). ``assess()`` runs on a fresh in-memory copy of
the state for every snapshot; values that depend on the technologist's own
clock (idle_since, ticking_since) are as fresh as its last save.

ENV / Files
-----------
XDG_STATE_HOME (through lean's Config.state_dir). Page: ``lean_dash.html`` next
to this file. History: ``<project>/outputs/lean/dash/history.jsonl``.
"""
from __future__ import annotations

import sys

if sys.version_info < (3, 11):
    print("lean_dash.py нужен Python 3.11+", file=sys.stderr)
    raise SystemExit(2)

import argparse
import copy
import importlib.util
import json
import os
import re
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
PAGE = HERE / "lean_dash.html"

REFRESH_SECONDS = 5.0
SAMPLE_SECONDS = 60.0
BOARD_TIMEOUT = 8.0
HISTORY_MAX_LINES = 2000          # > 24 h at one sample a minute
HISTORY_MAX_HOURS = 26.0
HISTORY_COMPACT_EVERY = 60
CFD_HOURS = 24
CFD_MAX_POINTS = 288              # 5-minute resolution over 24 h
SWIM_HOURS = 6.0
STATION_TOKENS_MAX = 60           # per station in the JSON; the page stacks and shows "+N"

STATIONS = [
    ("queue", "Очередь"),
    ("work", "Работа"),
    ("check", "Проверка"),
    ("release", "Выпуск"),
    ("site", "На сайте"),
    ("done", "Готово"),   # check / doc / ops cards (and "nothing to ship") finish here, never «на сайте»
]
SIDING = ("people", "У людей")
CFD_BANDS = [
    ("site", "Выпущено за сутки"),
    ("release", "Выпуск"),
    ("check", "Проверка"),
    ("work", "Работа"),
    ("queue", "Очередь"),
    ("people", "У людей"),
]
SWIM_ROLES = [
    ("executor", "Исполнитель"),
    ("probe-ui", "Проба UI"),
    ("probe-api", "Проба API"),
    ("probe-result", "Проверка результата"),
    ("release", "Выпуск"),
    ("news", "Новость"),
    ("planner", "Планировщик"),
    ("decider", "Решения"),
    ("strategist", "Стратег"),
]
ROLE_STATION = {"executor": "work", "probe-ui": "check", "probe-api": "check", "probe-result": "check", "release": "release",
                "news": "site", "planner": "queue", "decider": "people",
                "strategist": "queue", "rnd": "rnd"}  # rnd: the R&D lab's own lane, never a station of the line
ROLE_LABEL = {**dict(SWIM_ROLES), "rnd": "R&D"}
RESOLUTION_LABEL = {"criterion": "нет критерия", "not_verified": "подтвердить", "self-repeat": "повтор удержания",
                    "external": "внешнее", "mixed": "удержание", "systemic": "системное"}
# lean metric names the panel depends on, in one place (older saved ticks may lack some of them).
M_RELEASED_1H, M_RELEASED_24H, M_IDLE, M_ANDON = "released_1h", "released_24h", "idle_minutes", "andon"
M_ANDON_RELEASE, M_ANDON_PACE, M_AWAIT_MIN = "andon_release", "andon_pace", "awaiting_release_minutes"
M_ANDON_GATE, M_GATE_ANDONS = "andon_gate", "gate_andons"


# ───────────────────────────── lean import ───────────────────────────

def load_lean(path: Path | None = None):
    """Import lean.py from the same directory (registered in sys.modules first: dataclasses need it)."""
    path = path or HERE / "lean.py"
    name = "lean_for_dash"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"не найден {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except SystemExit as error:  # lean exits on an old Python
        sys.modules.pop(name, None)
        raise RuntimeError(f"lean.py не загрузился (код {error.code})") from None
    except Exception:
        sys.modules.pop(name, None)
        raise
    return module


def read_state(lean, cfg):
    """A fresh State with the technologist's saved data; never creates the real state directory."""
    directory = cfg.state_dir
    if directory.is_dir():
        state = lean.State(directory)  # mkdir(exist_ok) is a no-op here
    else:
        with tempfile.TemporaryDirectory() as tmp:  # defaults only; the real directory stays absent
            state = lean.State(Path(tmp))
        state.dir = directory
        state.path = directory / "state.json"
        state.events = directory / "events.jsonl"

    def refuse(*_a, **_k):
        raise RuntimeError("панель только читает состояние технолога")
    state.save = state.event = state.lock = refuse  # a later lean change can never make the dashboard write
    return state


# ───────────────────────────── helpers ───────────────────────────────

def _ts(lean, value: Any) -> datetime | None:
    return lean.parse_ts(value) if isinstance(value, str) else None


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat(timespec="seconds") if dt else None


def _minutes(a: datetime | None, b: datetime) -> float | None:
    return None if a is None else round((b - a).total_seconds() / 60, 1)


def release_time(lean, t: dict, now_: datetime) -> datetime | None:
    """A released/done card's release instant: released_at, else updated_at (assess() throughput rule)."""
    raw = str(t.get("released_at") or "").strip()
    at = _ts(lean, raw) if raw else _ts(lean, t.get("updated_at"))
    if at is None or at > now_ + timedelta(hours=1):
        return None
    return at


def criterion_of(lean, cfg, t: dict) -> str:
    for f in cfg.raw.get("board", {}).get("criterion_fields") or ["criterion"]:
        text = lean.collapse(t.get(f))
        if text:
            return lean.clip(text, 400)
    return ""


HEX_RUN = re.compile(r"\b[0-9a-fA-F]{12,}\b")


def short_ids(text: str) -> str:
    """Long commit/image hashes shortened to 8 characters for people (the full value stays in the board)."""
    return HEX_RUN.sub(lambda m: m.group(0)[:8] + "…", str(text or ""))


def candidate_problem(raw: Any) -> tuple[str, str]:
    """Why lean will not probe a ready card (same two rules as lean's ready loop): (full, short) plain Russian
    reasons, ('', '') when the candidate is fine."""
    cand = str(raw or "").strip()
    if not cand:
        return "нет версии кандидата: пробы не начнутся", "нет версии кандидата"
    if re.search(r"\s", cand):
        return ("версия кандидата — текст, а не один коммит или образ: пробы не начнутся",
                "версия — текст, а не коммит")
    return "", ""


def human_cause(text: str) -> str:
    """lean's technologist remark made readable: short hashes, the 'candidate' jargon in Russian."""
    t = short_ids(text)
    m = re.match(r"([^:\s]+): candidate должен быть одним идентификатором[^:]*: (.*)", t)
    if m:
        return f"{m.group(1)}: версия кандидата — текст, а не один коммит или образ ({m.group(2).strip()})"
    t = t.replace("без поля candidate (точная версия)", "без версии кандидата")
    return t


def _counts(stations: dict) -> dict:
    return {k: v["count"] for k, v in stations.items()}


# ───────────────────────────── snapshot ──────────────────────────────

def build_snapshot(lean, cfg, state, data: dict | None, history: list[dict], now_: datetime | None = None,
                   error: str = "", stale_at: str | None = None) -> dict:
    """Pure: board data + state + history -> the /api/dash JSON. ``data`` None means the board could not be read
    (``error`` says why); the snapshot still carries agents, swimlanes and history."""
    now_ = now_ or lean.now()
    board = data if isinstance(data, dict) else {"tasks": [], "entries": []}
    a = lean.assess(copy.deepcopy(board), cfg, state)
    tasks = a.tasks
    by_id = {t["id"]: t for t in tasks}
    health = lean.agent_health(cfg, state, now_, tasks)
    runs = state.data.get("runs") or {}
    required = [k for k in (cfg.probes.get("required") or []) if k in {"ui", "api"}]

    live_rows = [r for r in health if r["kind"] in {"run", "watch"}]
    msg_by_task: dict = {}
    for r in live_rows:
        if r["kind"] == "run" and r.get("task_id"):
            msg_by_task.setdefault(r["task_id"], r)
    running_by_task: dict = {}
    for rid, r in runs.items():
        if isinstance(r, dict) and r.get("status") == "running":
            running_by_task.setdefault(r.get("task_id") or "", []).append(r)

    awaiting_ids = {x["task_id"] for x in a.awaiting}
    cards_of = getattr(lean, "release_cards", None) or (lambda r: {r.get("task_id"): r.get("candidate")})  # a release train
    release_running = {tid for r in runs.values() if isinstance(r, dict)
                       and r.get("role") == "release" and r.get("status") == "running" for tid in cards_of(r)}
    proposed_ids = {p["task_id"] for p in a.proposed}
    strategy_ids = set(a.metrics.get("strategy_wait_ids") or [])  # [strategy]: open cards waiting for the strategist
    strategy_release = {x["task_id"]: x["strategy"] for x in a.awaiting if x.get("strategy")}
    seen = state.data.get("tasks") or {}

    def token(t: dict, station: str, **extra) -> dict:
        rec = seen.get(t["id"], {}) if isinstance(seen.get(t["id"]), dict) else {}
        since = _ts(lean, rec.get("status_since")) or _ts(lean, t.get("updated_at"))
        run = msg_by_task.get(t["id"])
        tok = {"id": t["id"], "title": lean.clip(t.get("title") or t["id"], 160), "station": station,
               "status": t.get("status"), "priority": t.get("priority") or "", "criterion": criterion_of(lean, cfg, t),
               "candidate": lean.clip(short_ids(str(t.get("candidate") or "").strip()), 48), "since": _iso(since),
               "age_minutes": _minutes(since, now_), "updated_at": t.get("updated_at"),
               "message": lean.clip(run["last_message"], 240) if run else lean.clip(lean.collapse(t.get("next") or t.get("lean_note") or ""), 240),
               "message_age": run["age"] if run else ""}
        kind = kind_of(lean, cfg, t)
        if kind in KIND_MARK:  # a small marker on the token: this card is not going to the release
            tok["kind"], tok["kind_label"] = kind, KIND_MARK[kind]
        tok.update(extra)
        return tok

    stations: dict = {k: {"id": k, "label": label, "tokens": [], "count": 0} for k, label in [*STATIONS, SIDING]}
    stations["work"]["limit"] = int(cfg.limits.get("in_progress") or 0)
    stations["check"]["limit"] = int(cfg.limits.get("ready") or 0)
    stations["release"]["limit"] = int(cfg.limits.get("release_slots") or 0)
    stations["check"]["lanes"] = required

    def put(station: str, tok: dict) -> None:
        stations[station]["tokens"].append(tok)

    for t in a.queue:
        put("queue", token(t, "queue", proposed=t["id"] in proposed_ids,
                           **({"strategy": "ждёт сверки со стратегией"} if t["id"] in strategy_ids else {})))
    for t in a.in_progress:
        put("work", token(t, "work"))
    for t in sorted(a.ready, key=lean.prio_key):
        cand = str(t.get("candidate") or "").strip()
        have = a.probes_by_task.get(t["id"], {}).get(cand, {}) if cand else {}
        lanes = {}
        by_result = kind_of(lean, cfg, t) in KIND_MARK
        for k in (["result"] if by_result else required):
            verdict = str(have.get(k, {}).get("verdict") or "").upper()
            live = any(r.get("role") == f"probe-{k}" for r in running_by_task.get(t["id"], []))
            lanes[k] = "run" if live else "pass" if verdict == "PASS" else "fail" if verdict == "FAIL" else "wait"
        if t["id"] in awaiting_ids or t["id"] in release_running:
            put("release", token(t, "release", lanes=lanes, releasing=t["id"] in release_running,
                                 **({"strategy": strategy_release[t["id"]]} if t["id"] in strategy_release else {})))
        else:
            problem, short = candidate_problem(t.get("candidate"))
            put("check", token(t, "check", lanes=lanes, blocked=problem, blocked_short=short))
    site = []
    for t in tasks:
        if is_release(lean, t):
            at = release_time(lean, t, now_)
            if at is not None and now_ - at <= timedelta(hours=24):
                site.append((at, t))
    for at, t in sorted(site, key=lambda x: x[0], reverse=True):
        put("site", token(t, "site", released_at=_iso(at), status=t.get("status"), news=has_news(t)))
    finished = []
    for t in tasks:
        if t.get("status") == "done" and closed_done(lean, cfg, t):
            at = _ts(lean, t.get("updated_at"))
            if at is not None and timedelta(0) <= now_ - at <= timedelta(hours=24):
                finished.append((at, t))
    for at, t in sorted(finished, key=lambda x: x[0], reverse=True):
        put("done", token(t, "done", closed_at=_iso(at), status="done",
                          skip=lean.clip(lean.collapse(t.get("release_skip")), 160) if str(t.get("release_skip") or "").strip() else ""))
    people_ids: list = []
    for t in [*a.holds, *[x for x in tasks if x.get("status") == "not_verified"], *a.deferred]:
        if t["id"] not in people_ids:
            people_ids.append(t["id"])
            put("people", token(t, "people", deferred=lean.is_deferred(t)))
    for s in stations.values():
        s["count"] = len(s["tokens"])
        if s["count"] > STATION_TOKENS_MAX:
            s["tokens"] = s["tokens"][:STATION_TOKENS_MAX]

    # Agents docked at their stations.
    agents = []
    for r in health:
        if r["kind"] not in {"run", "watch", "technologist"}:
            continue
        role = r.get("role") or "?"
        station = "andon" if r["kind"] == "technologist" else "people" if r["kind"] == "watch" else ROLE_STATION.get(role, "work")
        lane = role.split("-", 1)[1] if role.startswith("probe-") else ""
        agents.append({"id": r["id"], "kind": r["kind"], "role": role,
                       "label": r["name"] if r["kind"] != "run" else ROLE_LABEL.get(role, role),
                       "task_id": r.get("task_id") or "", "station": station, "lane": lane, "level": r["level"],
                       "indicator": r.get("indicator", ""), "age": r.get("age", ""), "age_minutes": r.get("age_minutes"),
                       "message": lean.clip(r.get("last_message") or "", 300), "account": r.get("account", ""),
                       "started_at": r.get("started_at"), "waiting_for": r.get("waiting_for", "")})
    tech = next((x for x in agents if x["kind"] == "technologist"), None)

    blocked = [x for x in stations["check"]["tokens"] if x.get("blocked")]
    flow = flow_facts(lean, a, stations, blocked)
    andon = andon_state(lean, cfg, state, a, agents, tech, error, now_, blocked=blocked)
    flow["state"] = {"stop": "stop", "run": "run"}.get(andon["level"], "wait")
    takt = takt_block(lean, cfg, a, tasks, now_)
    cfd = cfd_block(lean, history, tasks, now_)
    swim = swim_block(lean, cfg, state, health, history, now_)
    asks = asks_block(lean, a.groups, now_)
    last_tick = state.data.get("last_tick") if isinstance(state.data.get("last_tick"), dict) else {}
    resources = resources_block(lean, cfg, state, now_)
    base = state.data.get("base") if isinstance(state.data.get("base"), dict) else {}
    pending = [{"task_id": str(x.get("task_id") or ""), "candidate": lean.clip(short_ids(str(x.get("candidate") or "")), 48)}
               for x in (base.get("pending") or []) if isinstance(x, dict) and x.get("candidate")]
    base_view = {"version": lean.clip(short_ids(str(base.get("version") or "")), 48), "line": lean.base_status(base) if base else "",
                 "pending": pending}
    rnd = rnd_block(lean, cfg, state, a, agents)
    snap = {
        "schema": 1, "project": cfg.name, "generated_at": _iso(now_), "board_url": cfg.url,
        "board_ok": data is not None and not error, "error": error, "stale_board_at": stale_at,
        "andon": andon, "flow": flow, "stations": [stations[k] for k, _ in STATIONS], "siding": stations["people"],
        "agents": agents, "takt": takt, "cfd": cfd, "swimlanes": swim, "asks": asks, "resources": resources,
        "base": base_view, "counts": _counts(stations), "rnd": rnd,
        "metrics": {k: a.metrics.get(k) for k in ("queue", "in_progress", "ready", "holds", "asks", "asks_overdue",
                                                  "released_24h", "released_7d", "lead_hours_median", "idle_minutes",
                                                  "closed_by_kind_24h", "closed_no_release_24h", "strategist",
                                                  "strategy_waits_in", "strategy_waits_release", "strategy_rejected_24h",
                                                  "strategy_rewritten_24h", "strategy_blocked_releases_24h", "strategy_reworked_24h")},
        "last_tick": {"at": last_tick.get("at"), "actions": list(last_tick.get("actions") or [])[:8],
                      "violations": list(last_tick.get("violations") or [])[:12]},
        "violations": list(a.violations)[:20],
        "causes": [human_cause(v) for v in a.violations][:20],
        "mode": "действует" if cfg.enforce else "наблюдение",
        "poll_seconds": REFRESH_SECONDS,
    }
    return snap


def rnd_block(lean, cfg, state, a, agents: list) -> dict:
    """The R&D lab ([rnd]) as a lane of its own beside the line: its studies, the running study's agent and the cards
    it proposed. Not a station: never in counts, WIP, the CFD, throughput or pace. {"enabled": False} without it (or on
    a lean without [rnd]); a failure becomes {"enabled": True, "error": ...}."""
    view = getattr(lean, "rnd_view", None)
    if view is None:
        return {"enabled": False}
    try:
        out = view(cfg, state, a.metrics)
    except Exception as error:  # noqa: BLE001 - a display never stops the panel
        return {"enabled": True, "error": f"{type(error).__name__}: {error}", "studies": [], "agents": []}
    if out.get("enabled"):
        out["agents"] = [x for x in agents if x.get("role") == "rnd"]
    return out


def resources_block(lean, cfg, state, now_: datetime) -> list:
    """Shared resources ([[resources]]) as stations with load: places held / capacity, queue, up, idle, last stop.
    Read-only (lean only probes the slot locks with a shared non-blocking flock; no command runs). [] without
    resources or on a lean without them; a failure becomes one row with ``error``."""
    if not getattr(cfg, "resources", None) or not hasattr(lean, "resource_views"):
        return []
    try:
        views = lean.resource_views(cfg, state)
    except Exception as e:  # noqa: BLE001 — the panel shows the failure instead of the station
        return [{"name": "?", "error": f"{type(e).__name__}: {e}"}]
    out = []
    for v in views:
        stop = v.get("last_stop") or {}
        at = _ts(lean, stop.get("at"))
        if v["held"] or v["queue"]:
            level = "busy" if v["held"] >= v["capacity"] or v["queue"] else "run"
        else:
            level = "idle"
        if not v["held"] and not v["queue"] and at is not None and stop.get("rc") != 0:
            level = "stop"
        out.append({"name": v["name"], "capacity": v["capacity"], "held": v["held"], "queue": v["queue"],
                    "up": v["up"], "idle_minutes": v["idle_minutes"], "idle_stop_minutes": v["idle_stop_minutes"],
                    "hint": v["hint"], "level": level, "line": lean.resource_line([v], now_).removeprefix("Ресурсы: "),
                    "holders": [{"role": h.get("role") or "", "task_id": h.get("task_id") or "", "pid": h.get("pid"),
                                 "since": h.get("since"), "command": h.get("command") or ""} for h in v["holders"]],
                    "last_stop": {"at": _iso(at), "ok": stop.get("rc") == 0, "by": stop.get("by") or "",
                                  "error": lean.clip(stop.get("error") or "", 160)} if at else None})
    return out


def _andon_cause(violations: list, prefix: str) -> str:
    for v in violations:
        if v.startswith(prefix):
            return v[len(prefix):].strip()
    return ""


def flow_facts(lean, a, stations: dict, blocked: list) -> dict:
    """Where the line is held, for the drawing: the bottleneck station, why the queue cannot enter, blocked cards."""
    reason = next((v for v in a.violations if v.startswith("Очередь ждёт")), "")
    m_q = re.match(r"Очередь ждёт \((\d+)\): (.*)", reason)
    queue_block = m_q.group(2).strip() if m_q else ""
    queue_n = stations["queue"]["count"]
    full = {k: bool(stations[k].get("limit")) and stations[k]["count"] >= stations[k]["limit"] for k in ("work", "check")}
    bottleneck = None
    if blocked or (queue_n and full["check"]):
        bottleneck = "check"
    elif queue_n and full["work"]:
        bottleneck = "work"
    elif queue_block:
        bottleneck = "queue"
    if not queue_block and queue_n and bottleneck == "check" and full["check"] and not stations["work"]["count"]:
        queue_block = "проверка полна"
    work_note = ""
    if not stations["work"]["count"] and queue_n and queue_block:
        work_note = "свободно: " + re.sub(r"\s*\(\d+/\d+\)", "", queue_block)
    return {"bottleneck": bottleneck, "queue_block": queue_block, "work_note": work_note,
            "full": [k for k, v in full.items() if v], "blocked": [x["id"] for x in blocked]}


def _plural(n: int, one: str, few: str, many: str) -> str:
    a, b = abs(n) % 100, abs(n) % 10
    return many if 10 < a < 20 else few if 1 < b < 5 else one if b == 1 else many


def asks_block(lean, groups: list, now_: datetime) -> list:
    """People inbox for display. ``overdue`` stays lean's escalation meaning; ``late`` is the plain "срок прошёл"
    the panel shows (lean never marks not-yet-verified cards overdue, people still need to see a past date)."""
    out = []
    for g in groups:
        items = []
        for q in g["items"]:
            due_at = q.get("due_at") if isinstance(q.get("due_at"), datetime) else None
            late = due_at is not None and due_at < now_
            items.append({"task_id": q["task_id"], "title": lean.clip(q.get("title") or "", 160),
                          "need": lean.clip(short_ids(q.get("need") or ""), 240), "due": q.get("due") or "",
                          "due_at": _iso(due_at), "overdue": bool(q.get("overdue")), "late": late,
                          "late_minutes": _minutes(due_at, now_) if late else None,
                          "kind": RESOLUTION_LABEL.get(q.get("resolution"), "вопрос")})
        items.sort(key=lambda q: (not q["late"], q["due_at"] or "9999", q["task_id"]))
        earliest = g.get("earliest") if isinstance(g.get("earliest"), datetime) else None
        out.append({"name": g["name"], "person": bool(g.get("person")), "overdue": g.get("overdue", 0),
                    "late": sum(1 for q in items if q["late"]), "count": len(items), "earliest": _iso(earliest),
                    "items": items})
    out.sort(key=lambda g: (-g["late"], g["earliest"] or "9999", g["name"].casefold()))
    return out


def andon_state(lean, cfg, state, a, agents: list, tech: dict | None, error: str, now_: datetime,
                blocked: list | None = None) -> dict:
    """One sentence and a level: stop (red), human (violet), wait (amber), run (green)."""
    blocked = blocked or []
    m = a.metrics
    causes = []
    if error:
        return {"level": "stop", "text": f"Нет связи с доской: {error}", "minutes": None, "causes": [error]}
    tech_minutes = tech.get("age_minutes") if tech else None
    # lean's own tick-gap rule (mark_ticking): a gap longer than max(3 polls, 10 min) breaks the line.
    gap_minutes = max(3 * float(cfg.poll_seconds), 600.0) / 60
    if tech is None or tech["level"] == "nodata":
        causes.append("технолог ещё не запускался")
    elif tech["level"] in {"red", "dead"} or (tech_minutes is not None and tech_minutes > gap_minutes):
        text = f"Линия без технолога: последний такт {lean.fmt_minutes(tech_minutes or 0)} назад, карточки никто не двигает"
        return {"level": "stop", "text": text, "minutes": tech_minutes, "causes": [text]}
    gate = [v for v in (m.get(M_GATE_ANDONS) or []) if isinstance(v, str) and v.startswith("АНДОН: ")]
    if m.get(M_ANDON_GATE) and gate:
        # A gate role (strategist, decider) stopped by its daily cap or paused accounts holds named cards: the same line
        # lean-status shows, first.
        text = gate[0][len("АНДОН: "):]
        return {"level": "stop", "text": text[:1].upper() + text[1:], "minutes": None,
                "causes": [v for v in a.violations if v.startswith("АНДОН")]}
    if m.get(M_ANDON):
        idle = m.get(M_IDLE) or 0
        cause = _andon_cause(a.violations, "АНДОН: линия стоит")
        text = f"Линия стоит {lean.fmt_minutes(idle)}" + (f": {cause.split('—', 1)[-1].strip()}" if cause else "")
        return {"level": "stop", "text": text, "minutes": idle, "causes": [v for v in a.violations if v.startswith("АНДОН")]}
    if m.get(M_ANDON_RELEASE):
        mins = m.get(M_AWAIT_MIN) or 0
        cause = next((v for v in a.violations if v.startswith("АНДОН: выпуск") or v.startswith("АНДОН: проверено")), "")
        text = (cause.replace("АНДОН: ", "", 1) if cause else "Проверенная карточка ждёт выпуска")
        return {"level": "stop", "text": text[:1].upper() + text[1:], "minutes": mins,
                "causes": [v for v in a.violations if v.startswith("АНДОН")]}
    if m.get(M_ANDON_PACE):
        cause = _andon_cause(a.violations, "АНДОН темпа:")
        return {"level": "stop", "text": "Темп ниже цели: " + (cause or f"за час выпущено {m.get(M_RELEASED_1H, 0)}"),
                "minutes": None, "causes": [cause]}
    # The R&D lab runs beside the line: its study never makes the line look like it is moving.
    live = [x for x in agents if x["kind"] == "run" and x["level"] not in {"dead"} and x.get("role") != "rnd"]
    waiting = [x for x in agents if x["kind"] == "watch" and x["level"] == "waiting"]
    queue_n = len(a.queue)
    human_causes = [human_cause(v) for v in a.violations if not v.startswith("АНДОН")][:6]
    if blocked:
        # lean skips these ready cards (no probes start), so the check station is stopped whatever else runs.
        n = len(blocked)
        reasons = sorted({x["blocked"].split(":", 1)[0] for x in blocked})
        cards = f"у {n} {_plural(n, 'карточки', 'карточек', 'карточек')} на проверке"
        executor = next((x for x in live if x["role"] == "executor"), None)
        head = "Проверка стоит" if executor else "Линия стоит"
        text = f"{head}: {cards} {'; '.join(reasons)}, пробы не могут начаться"
        if executor:
            text += f"; исполнитель на {executor['task_id'] or 'задаче'}"
        elif queue_n:
            text += f"; очередь {queue_n} ждёт"
        if waiting:
            text += f"; ждёт вашего ответа: {', '.join(x['label'] for x in waiting[:3])}"
        ages = [x["age_minutes"] for x in blocked if isinstance(x.get("age_minutes"), (int, float))]
        return {"level": "stop", "text": text, "minutes": max(ages) if ages else None,
                "causes": human_causes, "blocked": [x["id"] for x in blocked]}
    executor = next((x for x in live if x["role"] == "executor"), None)
    tail = f", очередь {queue_n}" if queue_n else ", очередь пуста"
    if executor:
        level = "run" if executor["level"] == "green" else "wait"
        quiet = "" if executor["level"] == "green" else f" (тихо {executor['age']})"
        text = f"Линия идёт: исполнитель на {executor['task_id'] or 'задаче'}{quiet}{tail}"
    elif live:
        x = live[0]
        level = "run" if x["level"] == "green" else "wait"
        text = f"Линия идёт: {x['label'].lower()} на {x['task_id'] or 'задаче'}{tail}"
    elif a.awaiting:
        level = "human"
        x = a.awaiting[0]
        text = f"Проверено и ждёт выпуска: {x['task_id']} с {x['since_hm']} ({x['minutes']} мин)"
    else:
        level = "wait"
        idle = m.get(M_IDLE)
        # Line-level reasons only (per-card remarks stay under "Почему").
        reason = next((v for v in a.violations if v.startswith(("Очередь ждёт", "Все аккаунты"))), "")
        m_q = re.match(r"Очередь ждёт \((\d+)\): (.*)", reason)
        if m_q:
            reason = f"очередь {m_q.group(1)}, {m_q.group(2)}"
        if not reason:
            parts = [f"на проверке {len(a.ready)}" if a.ready else "", f"очередь {queue_n}" if queue_n else "очередь пуста"]
            reason = "в работе никого, " + ", ".join(p for p in parts if p)
        text = "Линия ждёт" + (f" {lean.fmt_minutes(idle)}" if idle else "") + f": {reason[:1].lower() + reason[1:]}"
    if waiting and level != "stop":
        names = ", ".join(x["label"] for x in waiting[:3])
        if level == "wait" and not live:
            level = "human"
        text += f"; ждёт вашего ответа: {names}"
    causes += human_causes
    return {"level": level, "text": text, "minutes": m.get(M_IDLE), "causes": causes}



def is_release(lean, t: dict) -> bool:
    """A real release: status released with an explicit, readable released_at. "done" cards (closed meta or
    internal work) and releases without a time are not shown as «на сайте»."""
    return t.get("status") == "released" and _ts(lean, t.get("released_at")) is not None


KIND_MARK = {"check": "проверка", "doc": "документ", "ops": "операция"}


def kind_of(lean, cfg, t: dict) -> str:
    """The card's kind of work as lean reads it ("change" with an older lean that has no kinds)."""
    fn = getattr(lean, "work_kind", None)
    by_result = getattr(lean, "result_kind", None)
    try:
        if by_result and not by_result(cfg, t):
            return "change"  # e.g. a news card (news_for): a change whatever its kind field says
        return fn(cfg, t) if fn else "change"
    except Exception:  # noqa: BLE001 - a display never breaks on an odd card
        return "change"


def closed_done(lean, cfg, t: dict) -> bool:
    """A card closed without a release that the panel shows at «Готово»: a check / doc / ops card done by its verified
    result, or a change closed as "nothing to ship" (release_skip)."""
    by_kind = getattr(lean, "closed_by_kind", None)
    skipped = getattr(lean, "release_skipped", None)
    try:
        return bool((by_kind and by_kind(cfg, t)) or (skipped and skipped(t)))
    except Exception:  # noqa: BLE001
        return False


def has_news(t: dict) -> bool:
    return any(str(t.get(k) or "").strip() for k in ("news_published_at", "news", "news_path", "news_title", "news_url"))

def takt_block(lean, cfg, a, tasks: list, now_: datetime) -> dict:
    target = float(cfg.limits.get("target_releases_per_hour") or 0)
    hours = [0] * 24
    for t in tasks:
        if not is_release(lean, t):
            continue
        at = release_time(lean, t, now_)
        if at is None:
            continue
        ago = (now_ - at).total_seconds() / 3600
        if 0 <= ago < 24:
            hours[23 - int(ago)] += 1
    released_1h = a.metrics.get(M_RELEASED_1H)
    if released_1h is None:  # an older lean: count by the same release times
        released_1h = sum(1 for t in tasks if is_release(lean, t)
                          and (at := release_time(lean, t, now_)) is not None and now_ - at <= timedelta(hours=1))
    return {"released_1h": int(released_1h), "target": target if target > 0 else None,
            "released_24h": sum(hours), "hours": hours,
            "lead_hours_median": a.metrics.get("lead_hours_median"), "pace": a.metrics.get("pace") or ""}


def cfd_block(lean, history: list[dict], tasks: list, now_: datetime) -> dict:
    """Stacked series over the last CFD_HOURS. Live samples carry the WIP bands; the released band is recomputed
    for every point from the board's release times. Before the first sample the series is seeded hourly with the
    released band only (seeded=True): the panel never invents past WIP."""
    start = now_ - timedelta(hours=CFD_HOURS)
    rel_times = sorted(at for t in tasks if is_release(lean, t)
                       and (at := release_time(lean, t, now_)) is not None and at >= start)

    def released_by(at: datetime) -> int:
        return sum(1 for x in rel_times if x <= at)

    samples = []
    for s in history:
        at = _ts(lean, s.get("at"))
        if at is not None and start <= at <= now_ + timedelta(minutes=1) and isinstance(s.get("counts"), dict):
            samples.append((at, s["counts"]))
    samples.sort(key=lambda x: x[0])
    # Downsample to at most CFD_MAX_POINTS by taking the last sample in each bucket.
    if len(samples) > CFD_MAX_POINTS:
        step = (CFD_HOURS * 3600) / CFD_MAX_POINTS
        buckets: dict = {}
        for at, c in samples:
            buckets[int((at - start).total_seconds() // step)] = (at, c)
        samples = [buckets[k] for k in sorted(buckets)]
    points = []
    first = samples[0][0] if samples else now_
    seed_at = start
    while seed_at < first - timedelta(minutes=30):
        points.append({"at": _iso(seed_at), "seeded": True, "values": {"site": released_by(seed_at)}})
        seed_at += timedelta(hours=1)
    for at, c in samples:
        values = {k: int(c.get(k) or 0) for k, _ in CFD_BANDS if k != "site"}
        values["site"] = released_by(at)
        points.append({"at": _iso(at), "seeded": False, "values": values})
    return {"bands": [{"id": k, "label": label} for k, label in CFD_BANDS], "points": points,
            "from": _iso(start), "to": _iso(now_), "live_since": _iso(samples[0][0]) if samples else None}


def swim_block(lean, cfg, state, health: list, history: list[dict], now_: datetime) -> dict:
    start = now_ - timedelta(hours=SWIM_HOURS)
    lanes = {k: {"id": k, "label": label, "bars": []} for k, label in SWIM_ROLES}
    for rid, r in (state.data.get("runs") or {}).items():
        if not isinstance(r, dict):
            continue
        role = str(r.get("role") or "?")
        began = _ts(lean, r.get("started_at"))
        ended = _ts(lean, r.get("ended_at"))
        running = r.get("status") == "running"
        if began is None or (ended or now_) < start:
            continue
        if role not in lanes:
            lanes[role] = {"id": role, "label": ROLE_LABEL.get(role, role), "bars": []}
        if running:
            outcome, words = "run", "работает"
        else:
            mark, words = lean.finished_status(r)
            outcome = {"✓": "ok", "⚠": "warn", "✗": "fail"}.get(mark, "unknown")
        lanes[role]["bars"].append({"id": rid, "task_id": r.get("task_id") or "", "start": _iso(max(began, start)),
                                    "end": _iso(ended) if ended and not running else None, "outcome": outcome,
                                    "words": words, "effect": lean.clip(lean.collapse(r.get("effect") or r.get("why") or ""), 200),
                                    "began": _iso(began)})
    for lane in lanes.values():
        lane["bars"].sort(key=lambda b: b["start"])
    # Watched chat sessions: level segments from the dashboard's own samples + the current row.
    watch = []
    for row in (x for x in health if x["kind"] == "watch"):
        segs, prev = [], None
        for s in history:
            at = _ts(lean, s.get("at"))
            level = (s.get("watch") or {}).get(row["name"]) if isinstance(s.get("watch"), dict) else None
            if at is None or at < start or level is None:
                continue
            if prev and prev["level"] == level:
                prev["end"] = _iso(at)
            else:
                if prev:
                    prev["end"] = _iso(at)
                prev = {"start": _iso(at), "end": _iso(at), "level": level}
                segs.append(prev)
        if prev:
            prev["end"] = _iso(now_)
        watch.append({"name": row["name"], "level": row["level"], "segments": segs,
                      "last_activity": row.get("last_activity"), "message": lean.clip(row.get("last_message") or "", 200)})
    return {"from": _iso(start), "to": _iso(now_), "lanes": list(lanes.values()), "watch": watch}


def sample_of(snapshot: dict) -> dict:
    counts = dict(snapshot.get("counts") or {})
    counts.pop("site", None)
    watch = {x["label"]: x["level"] for x in snapshot.get("agents", []) if x["kind"] == "watch"}
    return {"at": snapshot["generated_at"], "counts": counts, "watch": watch, "andon": snapshot["andon"]["level"]}


# ───────────────────────────── history ───────────────────────────────

class History:
    """Append-only samples in history.jsonl, bounded by HISTORY_MAX_LINES and HISTORY_MAX_HOURS."""

    def __init__(self, path: Path, max_lines: int = HISTORY_MAX_LINES, max_hours: float = HISTORY_MAX_HOURS):
        self.path = path
        self.max_lines = max_lines
        self.max_hours = max_hours
        self.lock = threading.Lock()
        self.items: list[dict] = []
        self.since_compact = 0
        self.items = self._load()

    def _fresh(self, items: list[dict], now_: datetime) -> list[dict]:
        cutoff = now_ - timedelta(hours=self.max_hours)
        out = []
        for s in items:
            try:
                at = datetime.fromisoformat(str(s["at"]))
            except (KeyError, ValueError, TypeError):
                continue
            if at.tzinfo is None:
                at = at.replace(tzinfo=timezone.utc)
            if at >= cutoff:
                out.append(s)
        return out[-self.max_lines:]

    def _load(self) -> list[dict]:
        items = []
        try:
            with self.path.open(encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    try:
                        s = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(s, dict):
                        items.append(s)
        except OSError:
            return []
        return self._fresh(items, datetime.now(timezone.utc))

    def snapshot(self) -> list[dict]:
        with self.lock:
            return list(self.items)

    def append(self, sample: dict, now_: datetime | None = None) -> None:
        now_ = now_ or datetime.now(timezone.utc)
        with self.lock:
            self.items.append(sample)
            self.since_compact += 1
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if self.since_compact >= HISTORY_COMPACT_EVERY or len(self.items) > self.max_lines:
                self.items = self._fresh(self.items, now_)
                self._rewrite()
            else:
                with self.path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(sample, ensure_ascii=False) + "\n")

    def _rewrite(self) -> None:
        tmp = self.path.with_suffix(".jsonl.tmp")
        tmp.write_text("".join(json.dumps(s, ensure_ascii=False) + "\n" for s in self.items), encoding="utf-8")
        os.replace(tmp, self.path)
        self.since_compact = 0


# ───────────────────────────── server ────────────────────────────────

class Dash:
    """Background refresher: reads board + state every REFRESH_SECONDS, samples history every SAMPLE_SECONDS.
    Handlers serve only the cached snapshot, so a hung board never blocks the page."""

    def __init__(self, lean, cfg, history: History, board_timeout: float = BOARD_TIMEOUT):
        self.lean = lean
        self.cfg = cfg
        self.history = history
        self.board = lean.Board(cfg.url, cfg.actor, timeout=board_timeout)
        self.lock = threading.Lock()
        self.snap: dict | None = None
        self.last_data: dict | None = None
        self.last_data_at: str | None = None
        self.last_sample = 0.0
        self.stop = threading.Event()

    def reload_config(self) -> None:
        """Re-read lean.toml when it changed on disk: limits and settings edited while the panel runs are shown at once
        (a broken edit keeps the last good config; lean itself refuses it loudly)."""
        path = Path(self.cfg.path)
        try:
            mtime = path.stat().st_mtime
        except OSError:
            return
        if getattr(self, "cfg_mtime", None) is None:
            self.cfg_mtime = mtime
            return
        if mtime == self.cfg_mtime:
            return
        try:
            self.cfg = self.lean.load_config(path)
            self.board = self.lean.Board(self.cfg.url, self.cfg.actor, timeout=self.board.timeout)
        except Exception as e:  # noqa: BLE001
            print(f"lean_dash: настройки не перечитаны ({e}); показываю прежние", file=sys.stderr, flush=True)
        self.cfg_mtime = mtime

    def refresh(self) -> dict:
        self.reload_config()
        lean = self.lean
        error = ""
        try:
            data = self.board.read()
            if not isinstance(data, dict) or not isinstance(data.get("tasks"), list):
                raise lean.LeanError("ответ доски без списка tasks")
            self.last_data, self.last_data_at = data, lean.iso()
        except Exception as e:  # noqa: BLE001 — every failure becomes the red strip
            error = str(e) or type(e).__name__
        try:
            state = read_state(lean, self.cfg)
            snap = build_snapshot(lean, self.cfg, state, None if error else self.last_data, self.history.snapshot(),
                                  error=error, stale_at=self.last_data_at if error else None)
            if error and self.last_data is not None:  # keep the last known floor visible under the red strip
                kept = build_snapshot(lean, self.cfg, read_state(lean, self.cfg), self.last_data, self.history.snapshot())
                for key in ("stations", "siding", "counts", "takt", "cfd", "asks", "flow"):
                    snap[key] = kept[key]
                snap["flow"] = {**kept["flow"], "state": "stop"}
        except Exception as e:  # noqa: BLE001
            snap = error_snapshot(self.cfg, f"{error + '; ' if error else ''}панель: {type(e).__name__}: {e}")
        with self.lock:
            self.snap = snap
        if not error and snap.get("board_ok") and time.monotonic() - self.last_sample >= SAMPLE_SECONDS:
            try:
                self.history.append(sample_of(snap))
                self.last_sample = time.monotonic()
            except OSError as e:
                snap.setdefault("warnings", []).append(f"история не записана: {e}")
        return snap

    def loop(self) -> None:
        while not self.stop.is_set():
            self.refresh()
            self.stop.wait(REFRESH_SECONDS)

    def current(self) -> dict:
        with self.lock:
            snap = self.snap
        return snap if snap is not None else self.refresh()


def error_snapshot(cfg, error: str) -> dict:
    now_ = datetime.now(timezone.utc).astimezone()
    return {"schema": 1, "project": getattr(cfg, "name", ""), "generated_at": _iso(now_), "board_ok": False,
            "error": error, "andon": {"level": "stop", "text": f"Нет связи с доской: {error}", "minutes": None, "causes": [error]},
            "stations": [{"id": k, "label": label, "tokens": [], "count": 0} for k, label in STATIONS],
            "siding": {"id": SIDING[0], "label": SIDING[1], "tokens": [], "count": 0},
            "agents": [], "takt": {"released_1h": 0, "target": None, "released_24h": 0, "hours": [0] * 24},
            "cfd": {"bands": [{"id": k, "label": label} for k, label in CFD_BANDS], "points": []},
            "flow": {"bottleneck": None, "queue_block": "", "work_note": "", "full": [], "blocked": [], "state": "stop"},
            "swimlanes": {"lanes": [], "watch": []}, "asks": [], "resources": [], "counts": {}, "violations": [], "causes": [],
            "last_tick": {}, "poll_seconds": REFRESH_SECONDS}


def make_handler(dash: Dash | None, page_path: Path = PAGE, fixed: dict | None = None):
    class Handler(BaseHTTPRequestHandler):
        server_version = "lean-dash/1"

        def log_message(self, fmt, *args):  # quiet
            pass

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path in {"/", "/index.html"}:
                try:
                    body = page_path.read_bytes()
                except OSError as e:
                    body = f"<!doctype html><meta charset=utf-8><p>Страница панели не найдена: {e}</p>".encode()
                self._send(200, body, "text/html; charset=utf-8")
            elif path == "/api/dash":
                snap = fixed if fixed is not None else dash.current()
                self._send(200, json.dumps(snap, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")
            elif path == "/healthz":
                snap = fixed if fixed is not None else (dash.snap or {})
                body = json.dumps({"ok": True, "board_ok": bool(snap.get("board_ok")),
                                   "generated_at": snap.get("generated_at")}).encode()
                self._send(200, body, "application/json")
            else:
                self._send(404, b'{"error":"not found"}', "application/json")

    return Handler


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Панель конвейера lean (только чтение)")
    p.add_argument("--config", required=True, help="путь к .claude/lean.toml")
    p.add_argument("--port", type=int, default=0, help="порт; 0 = свободный")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--once", action="store_true", help="напечатать один снимок /api/dash и выйти")
    args = p.parse_args(argv)
    try:
        lean = load_lean()
        cfg = lean.load_config(Path(args.config).expanduser().resolve())
    except Exception as e:  # noqa: BLE001
        print(f"lean_dash: {e}", file=sys.stderr)
        return 2
    history = History(cfg.outputs_dir / "dash" / "history.jsonl")
    dash = Dash(lean, cfg, history)
    if args.once:
        print(json.dumps(dash.refresh(), ensure_ascii=False, indent=1))
        return 0
    handler = make_handler(dash)
    try:  # «Настройка линии» on /setup of the same server, when lean_setup is installed next to the dashboard
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import lean_setup
        handler = lean_setup.register(handler, lean_setup.mount_for_dash(Path(args.config).expanduser().resolve(), lean=lean))
    except Exception as e:  # noqa: BLE001 — the dashboard works without the setup page, and says why
        print(f"lean_dash: страница настройки недоступна: {e}", file=sys.stderr, flush=True)
    server = ThreadingHTTPServer((args.host, args.port), handler)
    server.daemon_threads = True
    host, port = server.server_address[:2]
    threading.Thread(target=dash.loop, name="lean-dash-refresh", daemon=True).start()
    print(f"Панель конвейера «{cfg.name}»: http://{host}:{port}/", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        dash.stop.set()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
