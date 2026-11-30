#!/usr/bin/env python3
"""Claude Booster lean: the technologist that runs a project's task-to-release conveyor.

Purpose
-------
Turn a project's board into a lean production line. Rules live in mechanics, not
in prose that agents re-read: the technologist watches the board, keeps work in
progress within limits, hands one card at a time to a fresh short-lived
executor, launches independent UI and backend probes when a card is ready,
returns a card to work when a probe fails, cancels a running probe whose card left
the check or changed its candidate (event ``cancel``), blocks a release without passing
probes, parks holds that name neither a human nor a date, reopens holds the
executor placed on itself (once), collects every question to people in one
inbox grouped by addressee with overdue escalation, raises an andon when the
line stands idle longer than ``limits.idle_minutes`` (and a pace andon below
``limits.target_releases_per_hour``), releases checked cards itself when
``[release] mode`` is executor or cmd (executor: one card per run, or a train of up to ``[release] batch``, at most
``[release] news_per_release`` of them carrying news), asks a one-off owner-decision agent
(``[decider]``) to settle questions addressed to the owner within
``[authorizations]``, refills the queue through a planner (idle, or below
``planner.min_queue``), and makes news part of done (``[news] mode``: ``in_release`` — the news entry ships
inside the released version and the probes check it; ``after_release`` — a news text published after the release
by the release run or ``news.publish_cmd`` with retries and an andon; ``draft`` — the legacy draft file only); with
``[news] feed_path`` (a feed file in git) a candidate that drops or rewrites an entry production published is never
probed or released (feed_guard: back to work once, then the owner). A
card released through the line without news gets a violation and one catch-up card ``news-<id>``. Executors start
from the production version (``[release] base_cmd``, else the newest released card); a release run whose candidate
lacks it rebuilds on top and returns the card for probes (bounded per base) instead of holding. The kind of work is
decided up front (card field ``board.kind_field``, default ``work_kind``): ``change`` (absent = change) takes the route
above; ``check`` / ``doc`` / ``ops`` (Russian aliases проверка / документ / операция) go work → one independent
verification of the result (probe ``result``, audit ``probe-result-<id>-v<result id>``) → done, never released, no
news, not in the pace (metric ``closed_by_kind_24h``); a FAIL returns them like any probe. Each executor
starts with a small brief generated from the card, so no long-lived context
accumulates. With ``[strategy] enabled`` (opt-in) a one-off strategist filters the line by the project's mission,
vision and strategy (``strategy.path``): an open card is dispatched only with ``strategy_verdict`` for its current
criterion (accept / rewrite of the criterion / reject to deferred or done), and a change is released only with
``strategy_release = ok`` for its candidate and news (the first block returns the card to work with the why, a
second one is a hold to the owner); ``strategy-audit`` reviews released
cards into the journal note ``lean-strategy`` without changing them. With ``[[resources]]`` (opt-in) heavy shared
things (a VM, a stand) get places: agents run heavy commands through ``lean.py slot <name> -- cmd`` (wait by
class: release > probe > other, FIFO within a class, aging, optional ``reserve_release``; capacity places, start on demand once), and the technologist closes a resource nobody holds after
``idle_stop_minutes`` (a failed stop is retried after ``retry_stop_minutes``; ``lean.py stop`` closes idle ones at
once); an optional ``cleanup_cmd`` removes what dead runs left behind (``LEAN_LIVE_RUNS``; workers label their
containers ``lean.project=$LEAN_PROJECT_ID`` + ``lean.run=$LEAN_RUN_ID``; a cleanup touches only its own project's).
With ``[rnd] enabled`` (opt-in) an R&D lab runs parallel to the line: one-off ``rnd`` studies from the project's
charter (``rnd.charter``: mission, metric, a numbered queue of studies) on their own budget (one at a time, own
cooldown and daily cap, never an executor/probe/release slot, started last in a tick and only when the accounts the
conveyor needs are not tight); reports go to ``rnd.out_dir``, prototypes to ``rnd.notebooks_dir``, and lean turns the
report's JSON tail into up to ``rnd.max_cards`` proposal cards (proposed_by ``lean-rnd``) that pass the owner's veto
window and the strategist like any card; state ``rnd.studies``.
With ``[kaizen] enabled`` (opt-in) a release that stopped before the switch or rolled back, and a card whose returns
reach ``kaizen.returns_threshold``, become incidents (once per card+candidate+outcome / card+criterion); a one-off
``kaizen`` agent (executor accounts, outside the WIP slots, own budget) gets the exact evidence (card fields, the
release run's last.md, the card's audits, events.jsonl ±90 min), does five whys, and lean creates up to
``kaizen.max_cards`` countermeasure cards (proposed_by ``lean-kaizen``, through the strategist) only where none exists,
one per root (state ``kaizen.roots``). ``lean.py kaizen --replay --since ISO [--dry-run] [--brief]`` analyses past
incidents in the foreground. ``[capacity] cmd`` prints {"name": {"free", "min", "unit"}} every ``every_minutes``;
free < min holds new release runs (state ``capacity``), running ones are never killed.

Contract
--------
Input: ``<project>/.claude/lean.toml`` (written by ``init``) and a board that
serves ``GET /api/workspace`` (full), ``?view=queue``, ``?task=ID`` and accepts
``POST /api/workspace {kind,id,fields,actor,version}`` with 409 on a stale
version. Output: card field writes (status, candidate-related notes, lean_note,
deferred), journal notes ``lean-status`` / ``lean-asks`` / ``lean-agents`` (agent health: activity colour, last
message and its age per running run, watched interactive session and the technologist), probe audits
``probe-ui-<id>-v<cand>`` / ``probe-api-...``, receipts ``lean-run-*`` (enforce
mode only), files under ``<project>/outputs/lean/``. Exit codes: 0 ok,
1 runtime failure, 2 usage/config error, 3 conveyor not initialised here.

Modes: ``board.enforce = false`` is observe mode: the technologist writes only
its own notes and reports what it would do. ``enforce = true`` applies
dispatch, probes, returns, gates, parking and news; ``[enforce]`` overrides
single actions.

CLI
---
    lean.py init   [--board-url URL | --port N] [--enforce] [--accounts ...]  write .claude/lean.toml
    lean.py start  [--foreground]       technologist (and built-in board) as a macOS LaunchAgent
    lean.py stop   [--kill]             stop the LaunchAgent(s); --kill also ends own executors/probes
    lean.py kill   [RUN_ID]             end own runs (identity-checked)
    lean.py status [--json]             board address, slots, runs, violations, asks, agent health
    lean.py agents [--json]             agent health table: indicator, last activity, last message
    lean.py run    [--once]             technologist loop in the foreground (used by the LaunchAgent)
    lean.py task   TITLE --criterion TEXT [--id ID] [--priority P1] [--due ISO] [--kind change|check|doc|ops]
    lean.py brief  TASK_ID [--role executor|ui|api|result|news|release]   print the brief that would be sent
    lean.py doctor                      check board, codex, accounts, config
    lean.py news-backfill --since ISO   catch-up news cards for cards released since ISO without news
    lean.py strategy-audit --since ISO [--dry-run]   strategist over released cards -> journal lean-strategy (no changes)
    lean.py slot NAME [--timeout MIN] [--class release|probe|other] -- CMD...   run CMD in a place of [[resources]]
                                        NAME (queue: release > probe > other, FIFO within a class): exit code = CMD's,
                                        124 = no place within MIN (default 60), 125 = slot's own failure
    lean.py slot NAME --status          JSON: capacity, holders, queue, up, idle seconds, last stop

Limitations
-----------
Python 3.11+ (tomllib). Loopback boards only. LaunchAgent lifecycle is macOS
only; elsewhere use ``run`` in a supervisor of your own. One technologist per
project (file lock). Worker processes are Codex ``exec`` runs (or Claude ``-p``
or a custom command); the technologist judges them only by board effects, exit
codes and output tails, and never kills processes it did not start. Workers
receive a minimal environment (PATH, HOME, LANG, TMPDIR, CODEX_HOME, LEAN_*,
plus ``executors.pass_env``), not the daemon's full environment.

ENV / Files
-----------
Reads: XDG_STATE_HOME (state root, default ~/.local/state), CODEX_HOME (default
account when none configured), LEAN_LAUNCH_AGENTS (LaunchAgents dir override for
tests). Exports to workers: CODEX_HOME (rotated account), LEAN_ACCOUNT,
LEAN_BRIEF, LEAN_LAST, LEAN_RUN_DIR, LEAN_RUN_ID (run id = runs/<id>), LEAN_PROJECT_ID (Config.slug: run ids are
unique per project only), LEAN_BOARD_URL, LEAN_PROJECT_ROOT, LEAN_ROLE;
to the news publisher (one call per tick for every card due): LEAN_TASK_ID (first), LEAN_TASK_IDS
(space-separated), LEAN_NEWS_DRAFT (first file), LEAN_NEWS_FILES (newline-separated), LEAN_CANDIDATE; to
release.base_cmd: LEAN_PROJECT_ROOT, LEAN_BOARD_URL (stdout = production version); release.precheck_cmd and
release.smoke_cmd are run by the executor / release agents (named in their briefs) with LEAN_TASK_ID, LEAN_CANDIDATE,
LEAN_PROJECT_ROOT, LEAN_BASE, LEAN_REQUIRED — lean itself only checks the card field precheck_candidate == candidate; to
the release command (minimal worker environment): LEAN_TASK_ID, LEAN_CANDIDATE, LEAN_BASE, LEAN_REQUIRED,
LEAN_PROJECT_ROOT, LEAN_BOARD_URL; its exit code 0 = released, 75 = window closed (retry after release.defer_minutes),
76 = the candidate lacks the production version or a LEAN_REQUIRED commit (back to an executor, bounded per base),
other = hold to the owner. LEAN_BASE = the production version; LEAN_REQUIRED = space-separated commits of pending base
advances (stamped, not yet contained in production) every new version must contain: a project precheck should require
each of them as an ancestor (git merge-base --is-ancestor) besides LEAN_BASE. Executor and release workers get both in
their environment too.
Files: ``<project>/.claude/lean.toml``; state under
``$XDG_STATE_HOME/claude-booster/lean/<sha256(project)>`` (state.json,
events.jsonl, lock, runs/<id>/{brief.md,stdout.log,last.md}, resources/<name>/{slot-<i>.lock, queue/<n>-<pid>.ticket,
queue.lock, queue.seq, admit.lock, lifecycle.lock, activity, up, stop.json}); slot exports LEAN_RESOURCE, LEAN_RESOURCE_SLOT to
the command and runs start_cmd / check_cmd with its own environment, the technologist runs check_cmd / stop_cmd /
cleanup_cmd with the minimal worker environment plus LEAN_RESOURCE, LEAN_PROJECT_ROOT, LEAN_PROJECT_ID (cleanup_cmd also LEAN_LIVE_RUNS:
space-separated ids of running lean runs);
``<project>/outputs/lean/{status.md,asks.md,agents.md,<task>/...}``; watched sessions are read (tail only) from
``<codex home>/sessions/*/*/*/rollout-*-<uuid>.jsonl``;
``~/Library/LaunchAgents/local.claude-booster.lean.<slug>*.plist``;
``~/Library/Logs/claude-booster/*.log``.
"""
from __future__ import annotations

import sys

if sys.version_info < (3, 11):  # tomllib
    print("lean.py нужен Python 3.11+ (tomllib); найден %s" % sys.version.split()[0], file=sys.stderr)
    raise SystemExit(2)

import argparse
import fcntl
import hashlib
import html
import json
import math
import os
import plistlib
import re
import shlex
import shutil
import signal
import subprocess
import time
import threading
from difflib import SequenceMatcher
import tomllib
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

SCHEMA = 1
CONFIG_REL = Path(".claude/lean.toml")
ACTOR_DEFAULT = "lean"
PRIORITY_RANK = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}
OPEN_STATUSES = {"open", "in_progress", "ready", "hold", "not_verified"}
KNOWN_STATUSES = OPEN_STATUSES | {"released", "done", "rejected"}  # any other status is invisible to the line: a violation line
QUOTA_RE = re.compile(r"usage limit|rate limit|too many requests|insufficient_quota|\bHTTP 429\b|\b429 Too Many\b|exceeded your (usage|quota)", re.I)
# Built-in executor names. A generic word like "исполнитель" is deliberately absent: on boards it usually means a human contractor.
EXECUTOR_NAMES = r"codex|lean(?:-executor)?"
# The executor name as a whole word ("Lean-менеджер" is a person, not the executor).
EXECUTOR_WORD = r"(?:{names})(?!\w|-\w)"


def _executor_patterns(names: str) -> tuple[re.Pattern, re.Pattern]:
    """(segment-is-executor, segment splitter) for the given executor names.

    A segment addresses the executor when it starts with the executor name as a whole word
    ("Codex — сверка", "Codex, проверить", "Codex проверить"). Segments split on ";", newline,
    a period or comma right before an executor name, and a sentence end (". " not after a one-letter
    initial, followed by a capital letter), so initials ("Петров С. В.", "И. И. Петров"),
    abbreviations ("тел. 8 800") and "ГИП/ГАП" stay whole. A joiner right after the executor name followed by a
    capital ("Codex и Татьяна", "Codex, Татьяна", "Codex/Татьяна") is split in split_addressee (EXECUTOR_JOIN_RE).
    """
    word = EXECUTOR_WORD.format(names=names)
    match = re.compile(rf"^\s*{word}", re.I)
    split = re.compile(rf";|\n|[.,]\s*(?=(?i:{word}))|(?<!\b\w)\.\s+(?=[A-ZА-ЯЁ«\"])")
    return match, split


EXECUTOR_ADDRESSEE_RE, SEGMENT_SPLIT_RE = _executor_patterns(EXECUTOR_NAMES)
# After the executor name: a joiner and a capitalised next word start another addressee ("Codex и Татьяна"),
# while "Codex, проверить" stays one executor segment.
EXECUTOR_JOIN_RE = re.compile(r"\s*(?:[,/&+]|\s(?:и|and)\s)\s*(?=[A-ZА-ЯЁ«\"])")
ROLE_TAIL_RE = re.compile(r"\s+[—–·]\s+")
MIN_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "TERM", "SHELL", "USER", "LOGNAME", "SSH_AUTH_SOCK", "XDG_STATE_HOME")
HERE = Path(__file__).resolve().parent

DEFAULT_STANDARD = """# Стандарт конвейера (одна страница)
1. Одна карточка за раз. Открывай только свою карточку, её критерий и доказательства. Не бери другие карточки и не меняй их.
2. Результат формулируется для пользователя: что появится, изменится или перестанет ошибочно попадать в результат, и как это проверить на конкретном примере.
3. Точная версия. Любое «готово» привязано к версии (коммит, образ, сборка), записанной в поле candidate карточки.
4. Доказательства ссылками: файлы под docs/, reports/, outputs/ или URL. Не пересказывай журнал, прикладывай квитанции с кодом выхода.
5. Статусы меняет только факт. ready: есть кандидат и своя проверка на точной версии. released: кандидат активен в рабочей среде, дымовой контроль пройден. done: критерий подтверждён независимой пробой.
6. Нет факта, нужен человек: не придумывай работу. Переведи карточку в hold с полями blocker (чего не хватает), blocker_owner (кто снимает) и due (к какому сроку). Конвейер сам соберёт вопрос людям.
7. Контекст короткий. Этот бриф и карточка - вся передача. Не читай историю журнала целиком; читай только записи своей карточки.
8. Запись на доску: POST /api/workspace с kind, id, fields, actor и текущей version. Перед записью перечитай карточку (?task=ID) и возьми её version.
"""

NEWS_TEMPLATE = """# Шаблон новости выпуска
- Заголовок и первый абзац начинают с подтверждённого результата: что теперь появится, изменится или перестанет ошибочно попадать в результат, либо какой сценарий стал доступен.
- Следом: где это увидеть и что нажать, шаг за шагом.
- Источник задачи: ID карточки и критерий. Версия: candidate.
- Иллюстрация или скриншот на стабильном HTTPS и превью для мессенджеров (Open Graph 1200x630), если проект это поддерживает.
- Без внутренних терминов, хешей и описаний второстепенных свойств. Одна новость на одно выпущенное изменение, без дублей.
"""


# ───────────────────────────── utilities ─────────────────────────────

def now() -> datetime:
    return datetime.now(timezone.utc).astimezone()


def iso(dt: datetime | None = None) -> str:
    return (dt or now()).isoformat(timespec="seconds")


def parse_ts(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def clip(text: Any, limit: int) -> str:
    text = str(text or "")
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def slug(text: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9]+", "-", text).strip("-").lower()
    return s[:40] or "project"


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


class LeanError(RuntimeError):
    def __init__(self, message: str, code: int = 1):
        super().__init__(message)
        self.code = code


# ───────────────────────────── configuration ─────────────────────────

@dataclass
class Config:
    path: Path
    root: Path
    name: str
    adapter: str                 # external | builtin
    url: str
    port: int
    actor: str
    enforce: bool
    enforce_overrides: dict
    poll_seconds: int
    limits: dict
    executors: dict
    probes: dict
    news: dict
    standard_text: str
    authorizations: list
    raw: dict = field(default_factory=dict)
    planner: dict = field(default_factory=dict)
    release: dict = field(default_factory=lambda: dict(RELEASE_DEFAULTS))
    decider: dict = field(default_factory=lambda: dict(DECIDER_DEFAULTS))
    strategy: dict = field(default_factory=lambda: {**STRATEGY_DEFAULTS, "exempt_sources": []})
    resources: list = field(default_factory=list)
    rnd: dict = field(default_factory=lambda: {**RND_DEFAULTS, "study_per_day": per_day_for(RND_DEFAULTS["study_cooldown_minutes"])})
    cleanup: dict = field(default_factory=lambda: dict(CLEANUP_DEFAULTS))
    kaizen: dict = field(default_factory=lambda: {**KAIZEN_DEFAULTS, "per_day": per_day_for(KAIZEN_DEFAULTS["cooldown_minutes"])})
    capacity: dict = field(default_factory=lambda: dict(CAPACITY_DEFAULTS))

    def enforced(self, action: str) -> bool:
        if action in ("notes", "resources"):  # own notes and closing idle shared resources work in observe mode too
            return bool(self.enforce_overrides.get(action, True))
        return bool(self.enforce_overrides.get(action, self.enforce))

    @property
    def state_dir(self) -> Path:
        base = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
        return base / "claude-booster" / "lean" / sha(str(self.root))

    @property
    def outputs_dir(self) -> Path:
        return self.root / "outputs" / "lean"

    @property
    def slug(self) -> str:
        return slug(self.name) + "-" + sha(str(self.root))[:8]


def find_config(start: Path | None = None) -> Path | None:
    cur = (start or Path.cwd()).resolve()
    for folder in (cur, *cur.parents):
        candidate = folder / CONFIG_REL
        if candidate.is_file():
            return candidate
    return None


def load_config(path: Path) -> Config:
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise LeanError(f"Не читается конфигурация {path}: {error}", 2)
    project = raw.get("project", {})
    board = raw.get("board", {})
    root = Path(project.get("root") or path.parent.parent).expanduser().resolve()
    adapter = board.get("adapter", "builtin")
    if adapter == "goal_monitor":
        adapter = "external"  # legacy alias
    if adapter not in {"external", "builtin"}:
        raise LeanError("board.adapter должен быть external (существующая доска проекта) или builtin", 2)
    port = int(board.get("port") or 0)
    url = (board.get("url") or (f"http://127.0.0.1:{port}" if port else "")).rstrip("/")
    if not url:
        raise LeanError("Укажите board.url или board.port", 2)
    url = re.sub(r"^(https?://)(localhost|\[::1\]|::1)(?=[:/]|$)", r"\g<1>127.0.0.1", url)  # loopback boards check Host
    if adapter == "builtin" and not port:
        port = int(url.rsplit(":", 1)[-1])
    limits = {"in_progress": 1, "ready": 2, "hold_days": 7, "stall_minutes": 45, "max_minutes": 180,
              "executor_retries": 1, "max_returns": 2, "probe_slots": 2, "note_minutes": 10, "standard_chars": 4000,
              "idle_minutes": 60, "escalate_hours": 24, "agent_quiet_minutes": 5, "agents_note_minutes": 2,
              "agents_recent_hours": 6, "release_wait_minutes": 60, "plan_cooldown_minutes": 120, "plan_per_day": 4,
              "plan_grace_minutes": 30, "target_releases_per_hour": 0, "release_slots": 1,
              "decide_cooldown_minutes": 20}
    limits.update(raw.get("limits", {}))
    limits.setdefault("plan_after_minutes", limits["idle_minutes"])  # default: plan as soon as the idle andon fires
    for key in ("idle_minutes", "escalate_hours", "agent_quiet_minutes", "agents_recent_hours", "release_wait_minutes",
                "plan_after_minutes", "plan_cooldown_minutes"):
        value = limits[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not value > 0:
            raise LeanError(f"limits.{key} должен быть положительным числом, сейчас {value!r}", 2)
    for key in ("agents_note_minutes", "plan_grace_minutes", "target_releases_per_hour"):
        value = limits[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
            raise LeanError(f"limits.{key} должен быть неотрицательным числом, сейчас {value!r}", 2)
    value = limits["decide_cooldown_minutes"]
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not value > 0:
        raise LeanError(f"limits.decide_cooldown_minutes должен быть положительным числом, сейчас {value!r}", 2)
    limits.setdefault("decide_per_day", per_day_for(value))  # a gate role is never capped below its own cooldown
    for key in ("plan_per_day", "release_slots", "decide_per_day"):
        value = limits[key]
        if type(value) is not int or value < 1:
            raise LeanError(f"limits.{key} должен быть целым числом от 1, сейчас {value!r}", 2)
    aliases = board.get("executor_aliases", [])
    if not isinstance(aliases, list) or not all(isinstance(x, str) and x.strip() for x in aliases):
        raise LeanError(f"board.executor_aliases должен быть списком непустых строк, сейчас {aliases!r}", 2)
    executors = {"kind": "codex", "accounts": [], "model": "", "reasoning_effort": "",
                 "extra_args": ["--dangerously-bypass-approvals-and-sandbox", "--skip-git-repo-check"],
                 "custom_command": "", "cooldown_minutes": 120, "pass_env": [], "weights": {}}
    executors.update(raw.get("executors", {}))
    weights = executors.get("weights")
    if not isinstance(weights, dict) or not all(isinstance(k, str) and k.strip() and type(v) in (int, float) and v > 0
                                                for k, v in weights.items()):
        raise LeanError(f"executors.weights должен быть таблицей «аккаунт = положительный вес», сейчас {weights!r}", 2)
    executors["weights"] = {os.path.expanduser(k): float(v) for k, v in weights.items()}
    probes = {"ui": "", "api": "", "accounts": [], "kind": "", "custom_command": "", "required": ["ui", "api"],
              "extra_args": None, "model": "", "reasoning_effort": "", "fast_reverify": list(FAST_REVERIFY_DEFAULT),
              "fast_reverify_shared": []}
    probes.update(raw.get("probes", {}))
    fast = probes.get("fast_reverify")
    if not isinstance(fast, list) or not all(isinstance(x, str) and x in PROBE_KINDS for x in fast):
        raise LeanError(f"probes.fast_reverify должен быть списком проб из {', '.join(PROBE_KINDS)} (пустой — без быстрой "
                        f"перепроверки), сейчас {fast!r}", 2)
    probes["fast_reverify"] = [x for i, x in enumerate(fast) if x not in fast[:i]]
    shared = probes.get("fast_reverify_shared")
    if not isinstance(shared, list) or not all(isinstance(x, str) and x.strip() and not x.startswith("/") for x in shared):
        raise LeanError(f"probes.fast_reverify_shared должен быть списком путей от корня проекта (файлы, где карточки и рабочая "
                        f"версия дописывают независимые записи, например лента новостей), сейчас {shared!r}", 2)
    if probes.get("extra_args") is None:
        probes["extra_args"] = list(executors.get("extra_args") or [])
    release = load_release(raw.get("release"))
    news = load_news(raw.get("news"), release)
    standard = raw.get("standard", {})
    standard_text = DEFAULT_STANDARD
    if standard.get("path"):
        sp = (root / standard["path"]).resolve()
        try:
            standard_text = sp.read_text(encoding="utf-8")
        except OSError as error:
            raise LeanError(f"standard.path не читается: {error}", 2)
    if standard.get("text"):
        standard_text = standard["text"]
    cfg_raw = dict(raw)
    cfg_raw.setdefault("board", {}).setdefault("set_focus", adapter == "builtin")
    fields = cfg_raw["board"].get("criterion_fields", ["criterion"])
    cfg_raw["board"]["criterion_fields"] = list(fields) if isinstance(fields, list) else [str(fields)]
    cfg_raw["board"]["executor_aliases"] = [x.strip() for x in aliases]
    kind_name = board.get("kind_field", KIND_FIELD_DEFAULT)
    if not isinstance(kind_name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", kind_name.strip()):
        raise LeanError(f"board.kind_field должен быть именем поля карточки (латиница, цифры, _), сейчас {kind_name!r}", 2)
    kind_name = kind_name.strip()
    if kind_name in KIND_FIELD_RESERVED or kind_name in cfg_raw["board"]["criterion_fields"]:
        raise LeanError(f"board.kind_field = «{kind_name}» совпадает со служебным полем карточки; выберите другое имя "
                        f"(по умолчанию {KIND_FIELD_DEFAULT})", 2)
    cfg_raw["board"]["kind_field"] = kind_name
    cfg_raw["people"] = load_people(raw.get("people"))
    dash = raw.get("dash") or {}
    if not isinstance(dash, dict) or set(dash) - {"port"}:
        raise LeanError("[dash]: допустим только ключ port", 2)
    dash_port = dash.get("port", 0)
    if isinstance(dash_port, bool) or not isinstance(dash_port, int) or not (dash_port == 0 or 1024 <= dash_port <= 65535):
        raise LeanError(f"dash.port должен быть 0 (без панели) или 1024–65535, сейчас {dash_port!r}", 2)
    cfg_raw["dash"] = {"port": dash_port}
    cfg_raw["agents"] = load_agents(raw.get("agents"))
    exec_match = executor_patterns_for(cfg_raw["board"]["executor_aliases"])[0]
    for name, forms in cfg_raw["people"].items():
        for form in forms:
            if exec_match.match(form):
                raise LeanError(f"people.{name}: «{form}» начинается с имени исполнителя — такой адресат считался бы "
                                "исполнителем; уберите имя из board.executor_aliases или из [people]", 2)
    cfg = Config(
        path=path, root=root, name=project.get("name") or root.name, adapter=adapter, url=url, port=port,
        actor=board.get("actor") or ACTOR_DEFAULT, enforce=bool(board.get("enforce", False)),
        enforce_overrides=raw.get("enforce", {}), poll_seconds=int(board.get("poll_seconds", 30)),
        limits=limits, executors=executors, probes=probes, news=news, standard_text=standard_text,
        authorizations=list(raw.get("authorizations", {}).get("rules", [])), raw=cfg_raw,
        planner=load_planner(raw.get("planner")), release=release,
        decider=load_decider(raw.get("decider")), strategy=load_strategy(raw.get("strategy")),
        resources=load_resources(raw.get("resources")),
        rnd=load_rnd(raw.get("rnd")),
        cleanup=load_cleanup(raw.get("cleanup")),
        kaizen=load_kaizen(raw.get("kaizen")),
        capacity=load_capacity(raw.get("capacity")),
    )
    if cfg.release["mode"] != "owner" and not list(cfg.probes.get("required") or []):
        raise LeanError(f"release.mode = \"{cfg.release['mode']}\" при probes.required = []: выпуск стартует только после PASS всех "
                        "обязательных проб, без проб конвейер никогда не выпустит; задайте probes.required или mode = \"owner\"", 2)
    return cfg


PLANNER_DEFAULTS = {"enabled": False, "sources": [], "max_cards": 2, "tag": "предложено конвейером", "min_queue": 0}


def load_planner(value: Any) -> dict:
    """[planner]: {enabled, sources, max_cards, tag, min_queue}. Refuses (code 2) a non-table, unknown keys, a non-bool
    enabled, sources that are not project-relative strings (absolute or escaping the root via ".."), max_cards outside
    1..5, an empty tag and min_queue that is not an integer 0..20 (0 = plan only when the line stands idle). A missing source file is not an error here: doctor warns, the brief lists it as missing."""
    if value is None:
        return dict(PLANNER_DEFAULTS)
    if not isinstance(value, dict):
        raise LeanError(f"[planner] должен быть таблицей, сейчас {value!r}", 2)
    unknown = set(value) - set(PLANNER_DEFAULTS)
    if unknown:
        raise LeanError(f"[planner]: неизвестные ключи {sorted(unknown)} (допустимы {', '.join(PLANNER_DEFAULTS)})", 2)
    out = {**PLANNER_DEFAULTS, **value}
    if not isinstance(out["enabled"], bool):
        raise LeanError(f"planner.enabled должен быть true или false, сейчас {out['enabled']!r}", 2)
    sources = out["sources"]
    if not isinstance(sources, list) or not all(isinstance(x, str) and x.strip() for x in sources):
        raise LeanError(f"planner.sources должен быть списком непустых строк (пути от корня проекта), сейчас {sources!r}", 2)
    for src in sources:
        rel = Path(src.strip())
        if rel.is_absolute() or ".." in rel.parts:
            raise LeanError(f"planner.sources: «{src}» должен быть путём внутри проекта (относительным, без ..)", 2)
    out["sources"] = [x.strip() for x in sources]
    if type(out["max_cards"]) is not int or not 1 <= out["max_cards"] <= 5:
        raise LeanError(f"planner.max_cards должен быть целым числом от 1 до 5, сейчас {out['max_cards']!r}", 2)
    if not isinstance(out["tag"], str) or not out["tag"].strip():
        raise LeanError(f"planner.tag должен быть непустой строкой, сейчас {out['tag']!r}", 2)
    out["tag"] = out["tag"].strip()
    if type(out["min_queue"]) is not int or not 0 <= out["min_queue"] <= 20:
        raise LeanError(f"planner.min_queue должен быть целым числом от 0 до 20, сейчас {out['min_queue']!r}", 2)
    return out


RELEASE_DEFAULTS = {"mode": "owner", "cmd": "", "windows_note": "", "defer_minutes": 30, "batch": 1, "base_cmd": "",
                    "precheck_cmd": "", "smoke_cmd": "", "news_per_release": 0}
RELEASE_MODES = ("owner", "executor", "cmd")
RELEASE_DEFER_CODE = 75   # release.cmd exit code "not now" (EX_TEMPFAIL): the window is closed, retry after defer_minutes
DECIDER_RELEASE_RETRIES = 1  # returns to ready by the owner-decision agent after failed releases of one candidate
RELEASE_RECOMBINE_LIMIT = 2  # returns of one card for a re-probe of a combined release version before the owner decides
#                              (also bounds rebuilds of one card on top of one production base: state["rebased"])
RELEASE_BASE_CODE = 76    # release.cmd exit code "the candidate lacks the production version": back to an executor
BASE_CMD_TIMEOUT = 20     # seconds for release.base_cmd (prints the production version), once per tick


def load_release(value: Any) -> dict:
    """[release]: {mode, cmd, windows_note, defer_minutes, batch, base_cmd, precheck_cmd, smoke_cmd, news_per_release}.
    news_per_release (int >= 0, default 0 = no limit): at most that many cards carrying a news item (carries_news) in one
    release version — a project whose release accepts only so many news items per switch. base_cmd (optional,
    any mode) prints the production version; it overrides the base derived from the board (resolve_base). precheck_cmd
    (optional, any mode): the project's release admission check for a candidate (LEAN_TASK_ID, LEAN_CANDIDATE,
    LEAN_PROJECT_ROOT; exit 0 = admissible) — the executor runs it before ready and writes precheck_candidate, and lean
    returns a ready card without it (precheck_gate). smoke_cmd (optional): the project's standard post-release smoke
    check named in the release briefs (the release run never improvises its own). mode owner (default: the owner releases, the conveyor
    only reports), executor (a one-off release run per checked card, or per train of up to ``batch`` cards) or cmd (the
    project's release command). Refuses (code 2) a non-table, unknown keys, an unknown mode, non-string values, mode cmd
    without a command, windows_note in mode cmd (a command cannot read prose: it keeps the windows itself and exits 75
    when closed), defer_minutes outside 1..1440, batch outside 1..10, batch > 1 in mode cmd (the command receives
    one LEAN_TASK_ID and one LEAN_CANDIDATE) and news_per_release that is not an integer >= 0."""
    if value is None:
        return dict(RELEASE_DEFAULTS)
    if not isinstance(value, dict):
        raise LeanError(f"[release] должен быть таблицей, сейчас {value!r}", 2)
    unknown = set(value) - set(RELEASE_DEFAULTS)
    if unknown:
        raise LeanError(f"[release]: неизвестные ключи {sorted(unknown)} (допустимы {', '.join(RELEASE_DEFAULTS)})", 2)
    out = {**RELEASE_DEFAULTS, **value}
    if out["mode"] not in RELEASE_MODES:
        raise LeanError(f"release.mode должен быть одним из {', '.join(RELEASE_MODES)}, сейчас {out['mode']!r}", 2)
    for key in ("cmd", "windows_note", "base_cmd", "precheck_cmd", "smoke_cmd"):
        if not isinstance(out[key], str):
            raise LeanError(f"release.{key} должен быть строкой, сейчас {out[key]!r}", 2)
        out[key] = out[key].strip()
    if len(out["windows_note"]) > 600:
        raise LeanError("release.windows_note: не длиннее 600 символов (подробности — в стандарте проекта)", 2)
    if out["mode"] == "cmd" and not out["cmd"]:
        raise LeanError("release.mode = \"cmd\" требует непустой release.cmd (команда выпуска проекта)", 2)
    if out["mode"] == "cmd" and out["windows_note"]:
        raise LeanError("release.windows_note не действует при mode = \"cmd\": окна соблюдает сама команда выпуска — вне окна она "
                        f"завершается с кодом {RELEASE_DEFER_CODE}, конвейер повторит через release.defer_minutes; уберите windows_note", 2)
    if type(out["defer_minutes"]) is not int or not 1 <= out["defer_minutes"] <= 1440:
        raise LeanError(f"release.defer_minutes должен быть целым числом от 1 до 1440, сейчас {out['defer_minutes']!r}", 2)
    if type(out["batch"]) is not int or not 1 <= out["batch"] <= 10:
        raise LeanError(f"release.batch должен быть целым числом от 1 до 10, сейчас {out['batch']!r}", 2)
    if out["batch"] > 1 and out["mode"] != "executor":
        raise LeanError(f"release.batch = {out['batch']} действует только при mode = \"executor\": команда выпуска получает одну "
                        "карточку (LEAN_TASK_ID, LEAN_CANDIDATE), а владелец выпускает сам; уберите batch или смените mode", 2)
    if type(out["news_per_release"]) is not int or out["news_per_release"] < 0:
        raise LeanError("release.news_per_release должен быть целым числом от 0 (0 — без ограничения), сейчас "
                        f"{out['news_per_release']!r}", 2)
    return out


NEWS_MODES = ("draft", "in_release", "after_release")
NEWS_DEFAULTS = {"enabled": True, "mode": "draft", "feed_path": "", "template": "", "publish_cmd": "", "verify_url": "",
                 "verify_tries": 3, "skip_limit": 5}
NEWS_PUBLISH_TIMEOUT = 120        # seconds for one news.publish_cmd call (the tick waits for it)
NEWS_VERIFY_TIMEOUT = 20          # seconds to fetch news.verify_url
NEWS_BACKOFF_MINUTES = (1, 5, 15)  # pause before the 2nd, 3rd, later publish/verify attempt
NEWS_TITLE_CHARS, NEWS_TEXT_CHARS, NEWS_SKIP_CHARS = 120, 600, 200
RELEASE_SKIP_CHARS = 200  # release_skip: why a closed card has nothing to ship
RELEASE_STOP_CHARS = 300  # release_stop_reason: what refused before the production switch
# release_outcome (written by the release run): released | stopped (refused BEFORE the production switch: preflight,
# prepare, admission — production unchanged) | rolled_back (switched, the standard check failed, rolled back: rollback_check
# names it). Absent (legacy runs) = judged by status and rollback_check as before.
RELEASE_OUTCOME_ALIASES = {"released": "released", "stopped": "stopped", "stopped_before_switch": "stopped",
                           "rolled_back": "rolled_back", "rollback": "rolled_back"}
RELEASE_OUTCOME_FIELDS = ("release_outcome", "release_stop_reason")


def load_news(value: Any, release: dict | None = None) -> dict:
    """[news]: {enabled, mode, feed_path, template, publish_cmd, verify_url, verify_tries, skip_limit}.

    mode: draft (default, legacy: a draft file after release — does not ship news with the release), in_release (the
    executor adds the entry to the project's feed inside the candidate; probes check it; the release carries it) or
    after_release (the executor writes the text; after the release it is published by the release run in
    release.mode = executor, or by publish_cmd). Refuses (code 2) a non-table, unknown keys, a non-bool enabled, an
    unknown mode, non-string text keys, a feed_path that is absolute or escapes the root, a verify_url that is not
    http(s), verify_tries outside 1..10, skip_limit outside 0..50, and after_release without publish_cmd unless the
    release run publishes (release.mode = executor)."""
    if value is None:
        return dict(NEWS_DEFAULTS)
    if not isinstance(value, dict):
        raise LeanError(f"[news] должен быть таблицей, сейчас {value!r}", 2)
    unknown = set(value) - set(NEWS_DEFAULTS)
    if unknown:
        raise LeanError(f"[news]: неизвестные ключи {sorted(unknown)} (допустимы {', '.join(NEWS_DEFAULTS)})", 2)
    out = {**NEWS_DEFAULTS, **value}
    if not isinstance(out["enabled"], bool):
        raise LeanError(f"news.enabled должен быть true или false, сейчас {out['enabled']!r}", 2)
    if out["mode"] not in NEWS_MODES:
        raise LeanError(f"news.mode должен быть одним из {', '.join(NEWS_MODES)}, сейчас {out['mode']!r}", 2)
    for key in ("feed_path", "template", "publish_cmd", "verify_url"):
        if not isinstance(out[key], str):
            raise LeanError(f"news.{key} должен быть строкой, сейчас {out[key]!r}", 2)
        out[key] = out[key].strip() if key != "template" else out[key]
    if out["feed_path"]:
        rel = Path(out["feed_path"])
        if rel.is_absolute() or ".." in rel.parts:
            raise LeanError(f"news.feed_path: «{out['feed_path']}» должен быть путём внутри проекта (относительным, без ..)", 2)
    if out["verify_url"] and not re.match(r"https?://\S+$", out["verify_url"]):
        raise LeanError(f"news.verify_url должен начинаться с http:// или https://, сейчас {out['verify_url']!r}", 2)
    if type(out["verify_tries"]) is not int or not 1 <= out["verify_tries"] <= 10:
        raise LeanError(f"news.verify_tries должен быть целым числом от 1 до 10, сейчас {out['verify_tries']!r}", 2)
    if type(out["skip_limit"]) is not int or not 0 <= out["skip_limit"] <= 50:
        raise LeanError(f"news.skip_limit должен быть целым числом от 0 до 50, сейчас {out['skip_limit']!r}", 2)
    release_mode = (release or {}).get("mode", "owner")
    if out["enabled"] and out["mode"] == "after_release" and not out["publish_cmd"] and release_mode != "executor":
        raise LeanError("news.mode = \"after_release\" требует news.publish_cmd (команда публикации проекта): выпуск "
                        f"(release.mode = \"{release_mode}\") новость не публикует; задайте publish_cmd, release.mode = "
                        "\"executor\" или news.mode = \"in_release\"", 2)
    return out


DECIDER_DEFAULTS = {"enabled": False, "owner_names": [], "batch": 5}
# Generic addressees the conveyor itself writes, plus the decider's own role names: workers address questions to
# "lean-decider" / "решающий" by role, and such a hold must reach the decider, not sit unanswered.
DECIDER_FALLBACKS = ("владелец", "автор задачи", "lean-decider", "decider", "решающий")
# Workers also invent names for lean's own roles ("Диспетчер lean", "lean-dispatcher", "технологу"): an addressee part
# that starts with "lean-"/"lean " or holds one of these role words (whole word, any form) is the line itself — the
# decider answers it. A [people] person is never a role, whatever their alias says.
LEAN_ROLE_RE = re.compile(
    r"^lean[\s-]|(?<!\w)(?:dispatchers?|deciders?|technologists?|диспетчер(?:а|у|ом|е|ы|ов|ам|ами|ах)?"
    r"|технолог(?:а|у|ом|е|и|ов|ам|ами|ах)?|решающ(?:ий|его|ему|им|ем|ая|ей|ую|ие|их|ими))(?!\w)", re.I)


def load_decider(value: Any) -> dict:
    """[decider]: {enabled, owner_names, batch}. Refuses (code 2) a non-table, unknown keys, a non-bool enabled,
    owner_names that is not a list of non-empty strings, batch outside 1..10."""
    if value is None:
        return {**DECIDER_DEFAULTS, "owner_names": []}
    if not isinstance(value, dict):
        raise LeanError(f"[decider] должен быть таблицей, сейчас {value!r}", 2)
    unknown = set(value) - set(DECIDER_DEFAULTS)
    if unknown:
        raise LeanError(f"[decider]: неизвестные ключи {sorted(unknown)} (допустимы {', '.join(DECIDER_DEFAULTS)})", 2)
    out = {**DECIDER_DEFAULTS, **value}
    if not isinstance(out["enabled"], bool):
        raise LeanError(f"decider.enabled должен быть true или false, сейчас {out['enabled']!r}", 2)
    names = out["owner_names"]
    if not isinstance(names, list) or not all(isinstance(x, str) and re.search(r"\w", x) for x in names):
        raise LeanError(f"decider.owner_names должен быть списком непустых строк (имена владельца), сейчас {names!r}", 2)
    out["owner_names"] = [collapse(x) for x in names]
    if type(out["batch"]) is not int or not 1 <= out["batch"] <= 10:
        raise LeanError(f"decider.batch должен быть целым числом от 1 до 10, сейчас {out['batch']!r}", 2)
    return out


STRATEGY_DEFAULTS = {"enabled": False, "path": "", "batch": 5, "strategy_cooldown_minutes": 10, "strategy_per_day": None,
                     "exempt_sources": []}  # strategy_per_day None = per_day_for(strategy_cooldown_minutes)
STRATEGY_DOC_CHARS = 6000      # characters of the strategy document in a strategist brief
STRATEGY_CARD_CHARS = 900      # characters of one card block in a strategist brief
STRATEGY_TRIES = 2             # strategist runs without a verdict on one card version before the owner decides
STRATEGY_AUDIT_CARDS = 30      # released cards listed in one strategy-audit brief (the rest are counted)


def per_day_for(cooldown_minutes: float) -> int:
    """Default daily cap of a gate role (strategist, decider): as many starts as its cooldown allows in 24 h, so the
    cap never stops the line on its own — ceil(24*60 / cooldown) (144 at 10 min, 72 at 20 min). Float noise of a
    fractional cooldown is rounded away before the ceiling (24*60/0.1 is 14400, not 14401)."""
    if isinstance(cooldown_minutes, bool) or not isinstance(cooldown_minutes, (int, float)) or not cooldown_minutes > 0:
        raise LeanError(f"пауза роли должна быть положительным числом, сейчас {cooldown_minutes!r}", 2)
    out = max(1, math.ceil(round(24 * 60 / float(cooldown_minutes), 6)))
    assert out * float(cooldown_minutes) >= 24 * 60 - 1e-6, (out, cooldown_minutes)
    return out


def load_strategy(value: Any) -> dict:
    """[strategy]: {enabled, path, batch, strategy_cooldown_minutes, strategy_per_day, exempt_sources}. The strategist
    filters the line by the project's mission, vision and strategy (the document at ``path``, relative to the project
    root): on the way in (an open card is not dispatched without strategy_verdict for its current criterion) and on the
    way out (a change is not released without strategy_release = ok for its candidate and news). Refuses (code 2) a
    non-table, unknown keys, a non-bool enabled, a path that is not a string, absolute or escaping the root, enabled
    without a path, batch outside 1..10, a cooldown that is not a positive number, strategy_per_day that is not an
    integer from 1 and exempt_sources that is not a list of non-empty strings. A missing file or section is not an
    error here: doctor warns, and the running line stops the filter with a violation (fail closed)."""
    if value is None:
        return {**STRATEGY_DEFAULTS, "exempt_sources": [],
                "strategy_per_day": per_day_for(STRATEGY_DEFAULTS["strategy_cooldown_minutes"])}
    if not isinstance(value, dict):
        raise LeanError(f"[strategy] должен быть таблицей, сейчас {value!r}", 2)
    unknown = set(value) - set(STRATEGY_DEFAULTS)
    if unknown:
        raise LeanError(f"[strategy]: неизвестные ключи {sorted(unknown)} (допустимы {', '.join(STRATEGY_DEFAULTS)})", 2)
    out = {**STRATEGY_DEFAULTS, **value}
    if not isinstance(out["enabled"], bool):
        raise LeanError(f"strategy.enabled должен быть true или false, сейчас {out['enabled']!r}", 2)
    if not isinstance(out["path"], str):
        raise LeanError(f"strategy.path должен быть строкой (путь от корня проекта), сейчас {out['path']!r}", 2)
    out["path"] = out["path"].strip()
    if out["path"]:
        rel = Path(out["path"])
        if rel.is_absolute() or ".." in rel.parts:
            raise LeanError(f"strategy.path: «{out['path']}» должен быть путём внутри проекта (относительным, без ..)", 2)
    if out["enabled"] and not out["path"]:
        raise LeanError("strategy.enabled = true требует strategy.path — документ проекта с разделами «Миссия», «Видение», "
                        "«Стратегия»", 2)
    if type(out["batch"]) is not int or not 1 <= out["batch"] <= 10:
        raise LeanError(f"strategy.batch должен быть целым числом от 1 до 10, сейчас {out['batch']!r}", 2)
    cool = out["strategy_cooldown_minutes"]
    if isinstance(cool, bool) or not isinstance(cool, (int, float)) or not math.isfinite(cool) or not cool > 0:
        raise LeanError(f"strategy.strategy_cooldown_minutes должен быть положительным числом, сейчас {cool!r}", 2)
    if out["strategy_per_day"] is None and "strategy_per_day" not in value:
        out["strategy_per_day"] = per_day_for(cool)  # a gate role is never capped below its own cooldown
    if type(out["strategy_per_day"]) is not int or out["strategy_per_day"] < 1:
        raise LeanError(f"strategy.strategy_per_day должен быть целым числом от 1, сейчас {out['strategy_per_day']!r}", 2)
    names = out["exempt_sources"]
    if not isinstance(names, list) or not all(isinstance(x, str) and x.strip() for x in names):
        raise LeanError(f"strategy.exempt_sources должен быть списком непустых строк (proposed_by или actor), сейчас {names!r}", 2)
    out["exempt_sources"] = [x.strip() for x in names]
    return out


RND_DEFAULTS = {"enabled": False, "charter": "", "out_dir": "reports/rnd", "notebooks_dir": "notebooks/rnd",
                "study_cooldown_minutes": 60, "study_per_day": None, "max_minutes": 120, "max_cards": 3, "tag": "rnd"}
RND_TRIES = 2                 # runs of one study without a report before it is marked failed (the owner restarts it)
RND_FOLLOWUPS_MAX = 20        # follow-up studies kept in the queue (older requests beyond it are not added)
RND_FOLLOWUP_DEPTH = 2        # follow-ups of follow-ups: a chain longer than this is refused (the charter queue moves on)
RND_CHARTER_CHARS = 6000      # characters of the charter in an R&D brief
RND_STUDY_CHARS = 1500        # characters of one study's text in an R&D brief
RND_CARDS_LIMIT = 10          # upper bound of rnd.max_cards
RND_SETTLE_TRIES = 5          # ticks lean retries a finished study's cards (board unread, a refused write) before it gives up
RND_RENAME_RATIO = 0.6        # a charter study whose title was edited (same number, similar title) keeps its record
# Workers whose role yields to the conveyor's accounts: everything the line itself runs (not the R&D lab).
RND_CONVEYOR_SPAWNS = ("dispatch", "redispatch", "probe", "release", "plan", "decide", "strategize", "news", "kaizen")


CLEANUP_DEFAULTS = {"enabled": False, "roots": [], "branch_prefixes": [], "idle_hours": 2.0, "every_minutes": 30,
                    "max_per_pass": 40, "processes": False, "process_grace_minutes": 20, "process_max_per_pass": 50}
CLEANUP_GIT_TIMEOUT = 60  # seconds per git call of the cleanup pass


def load_cleanup(value: Any) -> dict:
    """[cleanup]: {enabled, roots, branch_prefixes, idle_hours, every_minutes, max_per_pass, processes,
    process_grace_minutes, process_max_per_pass}. After releases lean removes git worktrees under `roots` and local
    branches named with `branch_prefixes` whose work production already contains (an ancestor of the production
    version), with no tracked changes and idle for idle_hours. Anything unmerged or edited is only counted in the
    status. processes = true (default false) also stops what finished runs of this project left running, older than
    process_grace_minutes, at most process_max_per_pass per pass (process_reap_pass). Refuses (code 2) unknown keys or
    wrong types."""
    if value is None:
        return dict(CLEANUP_DEFAULTS)
    if not isinstance(value, dict):
        raise LeanError(f"[cleanup] должен быть таблицей, сейчас {value!r}", 2)
    extra = set(value) - set(CLEANUP_DEFAULTS)
    if extra:
        raise LeanError(f"[cleanup]: неизвестные ключи {sorted(extra)}", 2)
    out = {**CLEANUP_DEFAULTS, **value}
    for key in ("enabled", "processes"):
        if type(out[key]) is not bool:
            raise LeanError(f"cleanup.{key} должен быть true/false, сейчас {out[key]!r}", 2)
    for key in ("roots", "branch_prefixes"):
        if not isinstance(out[key], list) or not all(isinstance(x, str) and x.strip() for x in out[key]):
            raise LeanError(f"cleanup.{key} должен быть списком непустых строк, сейчас {out[key]!r}", 2)
    for key in ("idle_hours", "every_minutes", "max_per_pass", "process_grace_minutes"):
        if type(out[key]) not in (int, float) or not math.isfinite(out[key]) or out[key] <= 0:
            raise LeanError(f"cleanup.{key} должен быть положительным числом, сейчас {out[key]!r}", 2)
    if type(out["process_max_per_pass"]) is not int or out["process_max_per_pass"] < 1:
        raise LeanError(f"cleanup.process_max_per_pass должен быть целым числом от 1, сейчас {out['process_max_per_pass']!r}", 2)
    if out["enabled"] and not out["roots"] and not out["branch_prefixes"] and not out["processes"]:
        raise LeanError("cleanup.enabled = true без roots, branch_prefixes и processes: убирать нечего, укажите хотя бы одно", 2)
    out["roots"] = [str(Path(os.path.expanduser(x)).resolve()) for x in out["roots"]]
    return out


def load_rnd(value: Any) -> dict:
    """[rnd]: {enabled, charter, out_dir, notebooks_dir, study_cooldown_minutes, study_per_day, max_minutes, max_cards,
    tag}. The R&D lab runs parallel to the line on its own budget: it studies what the line already built against the
    project's charter (``charter``, relative to the project root) and proposes cards. Refuses (code 2) a non-table,
    unknown keys, a non-bool enabled, paths that are not project-relative strings (absolute or escaping the root),
    enabled without a charter, empty out_dir / notebooks_dir, a cooldown or max_minutes that is not a positive number
    (max_minutes up to 1440), study_per_day that is not an integer from 1, max_cards outside 0..10 and an empty tag. A
    missing charter file or section is not an error here: doctor warns and the lab stops ("устав не читается")."""
    if value is None:
        return {**RND_DEFAULTS, "study_per_day": per_day_for(RND_DEFAULTS["study_cooldown_minutes"])}
    if not isinstance(value, dict):
        raise LeanError(f"[rnd] должен быть таблицей, сейчас {value!r}", 2)
    unknown = set(value) - set(RND_DEFAULTS)
    if unknown:
        raise LeanError(f"[rnd]: неизвестные ключи {sorted(unknown)} (допустимы {', '.join(RND_DEFAULTS)})", 2)
    out = {**RND_DEFAULTS, **value}
    if not isinstance(out["enabled"], bool):
        raise LeanError(f"rnd.enabled должен быть true или false, сейчас {out['enabled']!r}", 2)
    for key in ("charter", "out_dir", "notebooks_dir"):
        if not isinstance(out[key], str):
            raise LeanError(f"rnd.{key} должен быть строкой (путь от корня проекта), сейчас {out[key]!r}", 2)
        out[key] = out[key].strip().rstrip("/")
        rel = Path(out[key])
        if out[key] and (rel.is_absolute() or ".." in rel.parts):
            raise LeanError(f"rnd.{key}: «{out[key]}» должен быть путём внутри проекта (относительным, без ..)", 2)
    for key in ("out_dir", "notebooks_dir"):
        if not out[key] or out[key] == ".":
            raise LeanError(f"rnd.{key} должен быть папкой внутри проекта (например {RND_DEFAULTS[key]}), сейчас {out[key]!r}", 2)
    if out["enabled"] and not out["charter"]:
        raise LeanError("rnd.enabled = true требует rnd.charter — устав лаборатории с разделами «Миссия», «Метрика», "
                        "«Исследования»", 2)
    cool = out["study_cooldown_minutes"]
    if isinstance(cool, bool) or not isinstance(cool, (int, float)) or not math.isfinite(cool) or not cool > 0:
        raise LeanError(f"rnd.study_cooldown_minutes должен быть положительным числом, сейчас {cool!r}", 2)
    if out["study_per_day"] is None and "study_per_day" not in value:
        out["study_per_day"] = per_day_for(cool)  # like a gate role: the cap is never below what the cooldown allows
    if type(out["study_per_day"]) is not int or out["study_per_day"] < 1:
        raise LeanError(f"rnd.study_per_day должен быть целым числом от 1, сейчас {out['study_per_day']!r}", 2)
    mm = out["max_minutes"]
    if isinstance(mm, bool) or not isinstance(mm, (int, float)) or not math.isfinite(mm) or not 0 < mm <= 1440:
        raise LeanError(f"rnd.max_minutes должен быть числом от 0 до 1440 (минут на исследование), сейчас {mm!r}", 2)
    if type(out["max_cards"]) is not int or not 0 <= out["max_cards"] <= RND_CARDS_LIMIT:
        raise LeanError(f"rnd.max_cards должен быть целым числом от 0 до {RND_CARDS_LIMIT}, сейчас {out['max_cards']!r}", 2)
    if not isinstance(out["tag"], str) or not out["tag"].strip():
        raise LeanError(f"rnd.tag должен быть непустой строкой, сейчас {out['tag']!r}", 2)
    out["tag"] = out["tag"].strip()
    return out


KAIZEN_DEFAULTS = {"enabled": False, "cooldown_minutes": 60, "per_day": None, "max_cards": 2, "returns_threshold": 2,
                   "max_incidents": 5, "max_minutes": 60, "out_dir": "reports/kaizen", "tag": "kaizen"}
KAIZEN_CARDS_LIMIT = 10       # upper bound of kaizen.max_cards
KAIZEN_INCIDENTS_LIMIT = 20   # upper bound of kaizen.max_incidents (incidents analysed by one run)
KAIZEN_TRIES = 2              # runs of one incident without a report before it is marked failed
KAIZEN_WINDOW_MINUTES = 90    # event window around an incident (± minutes) quoted in the brief
KAIZEN_EVENTS_PER_INCIDENT = 30  # events.jsonl lines quoted per incident (task events first)
KAIZEN_BLOCK_CHARS = 8000     # characters of one incident's evidence block in a brief
KAIZEN_LAST_CHARS = 2500      # characters of a release run's last.md quoted per incident
KAIZEN_REPLAY_MAX = 8         # incidents one replay run analyses (newest releases and longest return series, interleaved)
KAIZEN_OVERVIEW_MAX = 60      # incidents beyond --max listed one line each in a replay brief
KAIZEN_OVERVIEW_LINE = 900    # characters of one overview line
KAIZEN_OVERVIEW_FAILS = 8     # FAIL audits of a return series quoted in the overview (oldest dropped first)
KAIZEN_RECURRING_MIN = 3      # cards a FAIL phrase must recur on to be listed as a shared return reason (replay)
KAIZEN_RECURRING_MAX = 8      # shared return reasons listed in a replay brief
KAIZEN_SETTLE_TRIES = 5      # ticks lean retries a refused countermeasure card write
# The owner-approved loss taxonomy of the conveyor (order and names fixed): name, what it means on this line.
KAIZEN_LOSS_TABLE = (
    ("Перепроизводство", "сделано больше или раньше, чем нужно следующему шагу: карточки, версии и отчёты без спроса"),
    ("Ожидание", "карточка или исполнитель стоит: ждёт слота, пробы, выпуска, ответа человека"),
    ("Транспортировка", "лишние передачи работы между агентами, ветками, машинами: перекладывание версий и артефактов"),
    ("Лишняя обработка", "проверок, проб и отчётов больше, чем требует критерий; повторная проверка неизменного"),
    ("Запасы", "копится незавершённое: очередь ready/open, невыпущенные версии, неубранные копии"),
    ("Лишние движения", "исполнитель ищет файлы, данные, доступы, перечитывает одно и то же"),
    ("Брак", "дефект ушёл дальше: FAIL пробы, остановка или откат выпуска"),
    ("Нереализованный потенциал", "исполнитель чинит пример вместо класса, мощности простаивают"),
    ("Мура (неравномерность)", "рывки потока: пачка выпусков, затем простой; неровная загрузка слотов"),
    ("Мури (перегрузка)", "перегрузка людей, аккаунтов, машин: лимиты, тайм-ауты, нехватка ресурса"),
    ("Потери информации", "правило не записано в стандарт/бриф, исполнитель или проба его не знает"),
    ("Переделка", "возврат на доработку, повторный круг проб"),
)
KAIZEN_LOSSES = tuple(name for name, _ in KAIZEN_LOSS_TABLE)
KAIZEN_LOSS_STATUS_HOURS = 24
CAPACITY_DEFAULTS = {"cmd": "", "every_minutes": 10, "timeout_seconds": 60}


def load_kaizen(value: Any) -> dict:
    """[kaizen]: {enabled, cooldown_minutes, per_day, max_cards, returns_threshold, max_incidents, max_minutes, out_dir,
    tag}. Loss analysis (opt-in): a stopped / rolled-back release or a card whose returns reach returns_threshold becomes
    an incident; a one-off agent finds its root cause and lean proposes up to max_cards countermeasure cards. Refuses
    (code 2) a non-table, unknown keys, a non-bool enabled, a non-positive cooldown, per_day / returns_threshold not an
    integer from 1, max_cards outside 0..10, max_incidents outside 1..20, max_minutes outside (0, 1440], an out_dir that
    is not a folder inside the project and an empty tag."""
    if value is None:
        return {**KAIZEN_DEFAULTS, "per_day": per_day_for(KAIZEN_DEFAULTS["cooldown_minutes"])}
    if not isinstance(value, dict):
        raise LeanError(f"[kaizen] должен быть таблицей, сейчас {value!r}", 2)
    unknown = set(value) - set(KAIZEN_DEFAULTS)
    if unknown:
        raise LeanError(f"[kaizen]: неизвестные ключи {sorted(unknown)} (допустимы {', '.join(KAIZEN_DEFAULTS)})", 2)
    out = {**KAIZEN_DEFAULTS, **value}
    if not isinstance(out["enabled"], bool):
        raise LeanError(f"kaizen.enabled должен быть true или false, сейчас {out['enabled']!r}", 2)
    cool = out["cooldown_minutes"]
    if isinstance(cool, bool) or not isinstance(cool, (int, float)) or not math.isfinite(cool) or not cool > 0:
        raise LeanError(f"kaizen.cooldown_minutes должен быть положительным числом, сейчас {cool!r}", 2)
    if out["per_day"] is None and "per_day" not in value:
        out["per_day"] = per_day_for(cool)
    if type(out["per_day"]) is not int or out["per_day"] < 1:
        raise LeanError(f"kaizen.per_day должен быть целым числом от 1, сейчас {out['per_day']!r}", 2)
    if type(out["max_cards"]) is not int or not 0 <= out["max_cards"] <= KAIZEN_CARDS_LIMIT:
        raise LeanError(f"kaizen.max_cards должен быть целым числом от 0 до {KAIZEN_CARDS_LIMIT}, сейчас {out['max_cards']!r}", 2)
    if type(out["returns_threshold"]) is not int or out["returns_threshold"] < 1:
        raise LeanError(f"kaizen.returns_threshold должен быть целым числом от 1, сейчас {out['returns_threshold']!r}", 2)
    if type(out["max_incidents"]) is not int or not 1 <= out["max_incidents"] <= KAIZEN_INCIDENTS_LIMIT:
        raise LeanError(f"kaizen.max_incidents должен быть целым числом от 1 до {KAIZEN_INCIDENTS_LIMIT}, сейчас {out['max_incidents']!r}", 2)
    mm = out["max_minutes"]
    if isinstance(mm, bool) or not isinstance(mm, (int, float)) or not math.isfinite(mm) or not 0 < mm <= 1440:
        raise LeanError(f"kaizen.max_minutes должен быть числом от 0 до 1440 (минут на разбор), сейчас {mm!r}", 2)
    if not isinstance(out["out_dir"], str):
        raise LeanError(f"kaizen.out_dir должен быть строкой (папка от корня проекта), сейчас {out['out_dir']!r}", 2)
    out["out_dir"] = out["out_dir"].strip().rstrip("/")
    rel = Path(out["out_dir"])
    if not out["out_dir"] or out["out_dir"] == "." or rel.is_absolute() or ".." in rel.parts:
        raise LeanError(f"kaizen.out_dir должен быть папкой внутри проекта (например {KAIZEN_DEFAULTS['out_dir']}), сейчас {out['out_dir']!r}", 2)
    if not isinstance(out["tag"], str) or not out["tag"].strip():
        raise LeanError(f"kaizen.tag должен быть непустой строкой, сейчас {out['tag']!r}", 2)
    out["tag"] = out["tag"].strip()
    return out


def load_capacity(value: Any) -> dict:
    """[capacity]: {cmd, every_minutes, timeout_seconds}. ``cmd`` (shell, run in the project root) prints JSON
    {"<name>": {"free": number, "min": number, "unit": "GB"}}; any free < min holds new release runs until it recovers.
    Empty cmd = off. Refuses (code 2) a non-table, unknown keys, a non-string cmd and a non-positive every_minutes or
    timeout_seconds (timeout up to 600)."""
    if value is None:
        return dict(CAPACITY_DEFAULTS)
    if not isinstance(value, dict):
        raise LeanError(f"[capacity] должен быть таблицей, сейчас {value!r}", 2)
    unknown = set(value) - set(CAPACITY_DEFAULTS)
    if unknown:
        raise LeanError(f"[capacity]: неизвестные ключи {sorted(unknown)} (допустимы {', '.join(CAPACITY_DEFAULTS)})", 2)
    out = {**CAPACITY_DEFAULTS, **value}
    if not isinstance(out["cmd"], str):
        raise LeanError(f"capacity.cmd должен быть строкой (команда проекта), сейчас {out['cmd']!r}", 2)
    out["cmd"] = out["cmd"].strip()
    for key, top in (("every_minutes", 1440), ("timeout_seconds", 600)):
        v = out[key]
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or not 0 < v <= top:
            raise LeanError(f"capacity.{key} должен быть числом от 0 до {top}, сейчас {v!r}", 2)
    return out


def load_people(value: Any) -> dict:
    """[people]: display name -> aliases. Returns {name: [name, *aliases]} (whitespace collapsed, duplicates dropped).

    Refuses (code 2) a non-table, an empty name, a value that is not a list of non-empty strings, a form without a
    letter or digit, and one alias claimed by two people (an ask would land with the wrong person).
    """
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise LeanError(f"people должен быть таблицей «имя = [псевдонимы]», сейчас {value!r}", 2)
    people: dict = {}
    owner_of: dict = {}
    for name, aliases in value.items():
        display = collapse(name) if isinstance(name, str) else ""
        if not display:
            raise LeanError(f"people: имя должно быть непустой строкой, сейчас {name!r}", 2)
        if not isinstance(aliases, list) or not all(isinstance(x, str) and x.strip() for x in aliases):
            raise LeanError(f"people.{display} должен быть списком непустых строк, сейчас {aliases!r}", 2)
        if display.casefold() in {p.casefold() for p in people}:
            raise LeanError(f"people: имя «{display}» указано дважды", 2)
        forms: list = []
        for alias in (display, *aliases):
            alias = collapse(alias)
            if not re.search(r"\w", alias):
                raise LeanError(f"people.{display}: псевдоним «{alias}» без букв и цифр", 2)
            key = alias.casefold()
            if owner_of.get(key, display) != display:
                raise LeanError(f"people: псевдоним «{alias}» указан и у «{owner_of[key]}», и у «{display}»", 2)
            if key not in owner_of:
                owner_of[key] = display
                forms.append(alias)
        people[display] = forms
    return people


SESSION_ID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)


def load_agents(value: Any) -> dict:
    """[agents]: optional ``[[agents.watch]]`` entries {name, codex_session} of interactive Codex sessions to watch.

    Returns {"watch": [{"name", "codex_session"}]}. Refuses (code 2) a non-table, a watch that is not a list of tables,
    unknown keys, an empty name, a session id that is not a UUID (it goes into a file glob) and duplicates.
    """
    if value is None:
        return {"watch": []}
    if not isinstance(value, dict):
        raise LeanError(f"[agents] должен быть таблицей, сейчас {value!r}", 2)
    unknown = set(value) - {"watch"}
    if unknown:
        raise LeanError(f"[agents]: неизвестные ключи {sorted(unknown)}", 2)
    watch = value.get("watch", [])
    if not isinstance(watch, list):
        raise LeanError(f"agents.watch должен быть списком [[agents.watch]], сейчас {watch!r}", 2)
    out, names, sessions = [], set(), set()
    for i, entry in enumerate(watch, 1):
        if not isinstance(entry, dict):
            raise LeanError(f"agents.watch #{i} должен быть таблицей, сейчас {entry!r}", 2)
        extra = set(entry) - {"name", "codex_session"}
        if extra:
            raise LeanError(f"agents.watch #{i}: неизвестные ключи {sorted(extra)} (допустимы name, codex_session)", 2)
        name, session = entry.get("name"), entry.get("codex_session")
        if not isinstance(name, str) or not name.strip():
            raise LeanError(f"agents.watch #{i}: name должен быть непустой строкой, сейчас {name!r}", 2)
        if not isinstance(session, str) or not SESSION_ID_RE.fullmatch(session.strip()):
            raise LeanError(f"agents.watch #{i} ({name}): codex_session должен быть UUID сеанса Codex, сейчас {session!r}", 2)
        name, session = collapse(name), session.strip().lower()
        if name.casefold() in names:
            raise LeanError(f"agents.watch: имя «{name}» указано дважды", 2)
        if session in sessions:
            raise LeanError(f"agents.watch: сеанс {session} указан дважды", 2)
        names.add(name.casefold())
        sessions.add(session)
        out.append({"name": name, "codex_session": session})
    return {"watch": out}


def people_patterns(cfg: Config) -> list[tuple[int, str, re.Pattern]]:
    """(config index, display name, whole-word matcher of one form), longest form first; empty without [people]."""
    out = []
    for index, (name, forms) in enumerate((cfg.raw.get("people") or {}).items()):
        for form in forms:
            body = r"\s+".join(map(re.escape, form.split()))
            out.append((len(form), index, name, re.compile(rf"(?<!\w){body}(?!\w)", re.I)))
    return [x[1:] for x in sorted(out, key=lambda x: -x[0])]


def people_in(text: str, pats: list[tuple[int, str, re.Pattern]]) -> list[str]:
    """People named in text, in config order. The longest form wins and consumes its span, so "Анна" of one person
    does not also match inside "Анна Ким" of another."""
    taken: list = []
    found: dict = {}
    for index, name, pat in pats:
        for m in pat.finditer(text or ""):
            if any(m.start() < end and start < m.end() for start, end in taken):
                continue
            taken.append(m.span())
            found[name] = index
    return sorted(found, key=found.get)


def require_config(path_arg: str | None) -> Config:
    path = Path(path_arg).expanduser().resolve() if path_arg else find_config()
    if path is None or not path.is_file():
        raise LeanError("Конвейер здесь не включён. Запустите: lean.py init (из корня проекта).", 3)
    return load_config(path)


# ───────────────────────────── board client ──────────────────────────

CANDIDATE_JOIN_RE = re.compile(r"\s*([/+])\s*")


VERSION_ID_RE = re.compile(r"(?<![0-9A-Za-z:])(?:sha256:)?[0-9a-f]{7,64}(?![0-9A-Za-z])")


def norm_candidate(value: str) -> str:
    """One version identifier.

    "commit / image" becomes "commit/image". A labelled multi-part version ("data 4224… | image sha256:61e0… | repo
    c87b…") becomes its identifiers joined by "/": hex ids of 7–64 chars, optionally "sha256:"-prefixed. Text with no
    such identifier stays as it is, so prose is still refused."""
    v = CANDIDATE_JOIN_RE.sub(r"\1", value.strip())
    if not re.search(r"\s", v):
        return v
    ids = VERSION_ID_RE.findall(v.lower())
    return "/".join(dict.fromkeys(ids)) if ids else v


# Text limits of lean's own journal notes: the strictest board in use (an external board refuses body > 500 with
# HTTP 400 «Поле body: максимум 500 символов»); the built-in board allows more. Details belong in evidence files.
NOTE_LIMITS = {"body": 500, "result": 600, "next": 320, "timing": 160}


def note_fields(fields: dict) -> dict:
    """A copy of journal note fields with the text fields clipped to NOTE_LIMITS (other fields as they are)."""
    out = dict(fields)
    for key, limit in NOTE_LIMITS.items():
        if isinstance(out.get(key), str):
            out[key] = clip(out[key], limit)
    return out


class Board:
    def __init__(self, url: str, actor: str, timeout: float = 20.0):
        self.url = url
        self.actor = actor
        self.timeout = timeout

    def _get(self, path: str) -> Any:
        req = Request(self.url + path, headers={"Accept": "application/json"})
        try:
            with urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except HTTPError as error:
            raise LeanError(f"Доска {self.url}{path}: HTTP {error.code}")
        except (URLError, OSError, json.JSONDecodeError) as error:
            raise LeanError(f"Доска недоступна {self.url}{path}: {error}")

    def read(self) -> dict:
        data = self._get("/api/workspace")
        for record in list(data.get("tasks") or []) + list(data.get("entries") or []):
            if isinstance(record, dict) and isinstance(record.get("candidate"), str):
                record["candidate"] = norm_candidate(record["candidate"])
        return data

    def task(self, task_id: str) -> dict | None:
        try:
            return self._get(f"/api/workspace?task={quote(task_id, safe='')}")
        except LeanError as error:
            if "HTTP 404" in str(error):
                return None
            raise

    def write(self, kind: str, key: str, fields: dict, version: int | None = None, actor: str | None = None) -> dict:
        if kind == "journal":
            fields = note_fields(fields)
        payload = {"kind": kind, "id": key, "fields": fields, "actor": actor or self.actor}
        if version is not None:
            payload["version"] = version
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        host = self.url.split("//", 1)[-1]
        req = Request(self.url + "/api/workspace", data=body, method="POST",
                      headers={"Content-Type": "application/json", "Host": host})
        try:
            with urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except HTTPError as error:
            detail = error.read().decode("utf-8", "replace")[:300]
            raise LeanError(f"Запись {kind}/{key} отклонена: HTTP {error.code} {detail}")
        except (URLError, OSError) as error:
            raise LeanError(f"Доска недоступна для записи: {error}")

    def upsert(self, kind: str, key: str, fields: dict) -> dict:
        """Write with the current version (read-then-write); create when absent."""
        version = None
        if kind == "task":
            current = self.task(key)
            if current:
                version = current["task"]["version"]
        else:
            data = self.read()
            pool = data.get("entries", []) if kind in {"journal", "audit"} else \
                list(data.get("documents", {}).values()) if kind == "document" else [data.get("focus") or {}]
            current = next((r for r in pool if r.get("id") == key), None)
            if current:
                version = current.get("version")
        return self.write(kind, key, fields, version)


# ───────────────────────────── state ─────────────────────────────────

class State:
    def __init__(self, directory: Path):
        self.dir = directory
        self.dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = self.dir / "state.json"
        self.events = self.dir / "events.jsonl"
        self.data = {"schema": SCHEMA, "tasks": {}, "runs": {}, "accounts": {}, "notes": {},
                     "probes": {}, "news": {}, "returns": {}, "dispatched": {}, "parked": {}, "seq": 0,
                     "idle_since": None, "awaiting_release": {}, "releases": {}, "decider_seen": {},
                     "news_publish": {}, "news_catchup": {}, "base": {}, "rebased": {}}
        if self.path.is_file():
            try:
                loaded = json.loads(self.path.read_text(encoding="utf-8"))
                if loaded.get("schema") == SCHEMA:
                    self.data.update(loaded)
            except (OSError, json.JSONDecodeError):
                pass
        self._lock_fh = None

    def lock(self) -> None:
        self._lock_fh = open(self.dir / "lock", "w")
        try:
            fcntl.flock(self._lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise LeanError("Технолог этого проекта уже запущен (lock занят).")

    def save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, self.path)

    def event(self, kind: str, **payload) -> None:
        line = {"at": iso(), "kind": kind, **payload}
        with self.events.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(line, ensure_ascii=False) + "\n")
        print(json.dumps(line, ensure_ascii=False), flush=True)


# ───────────────────────────── assessment ────────────────────────────

def prio_key(t: dict) -> tuple:
    return (PRIORITY_RANK.get(t.get("priority"), 9), t.get("order", 999), t.get("due") or "9999", t.get("id", ""))


def is_deferred(t: dict) -> bool:
    return str(t.get("deferred", "")).lower() in {"yes", "true", "1"}


def hold_missing(t: dict) -> list[str]:
    """Fields a hold must name; parking happens only when the addressee AND the date are both absent."""
    missing = []
    if not str(t.get("blocker_owner") or t.get("owner") or "").strip():
        missing.append("адресат")
    if not str(t.get("due") or "").strip():
        missing.append("срок")
    return missing


def accounts_available(cfg: Config, state: State) -> bool:
    accounts = [os.path.expanduser(a) for a in (cfg.executors.get("accounts") or [])] or [os.path.expanduser(os.environ.get("CODEX_HOME", "~/.codex"))]
    cool = state.data["accounts"]
    return any(parse_ts(cool.get(a, {}).get("cooldown_until")) is None or parse_ts(cool[a]["cooldown_until"]) < now() for a in accounts)


def executor_re(cfg: Config) -> tuple[re.Pattern, re.Pattern]:
    return executor_patterns_for(cfg.raw.get("board", {}).get("executor_aliases") or [])


def executor_patterns_for(aliases: list) -> tuple[re.Pattern, re.Pattern]:
    if not aliases:
        return EXECUTOR_ADDRESSEE_RE, SEGMENT_SPLIT_RE
    return _executor_patterns(EXECUTOR_NAMES + "".join("|" + re.escape(a) for a in aliases))


def collapse(text: Any) -> str:
    if isinstance(text, (list, tuple)):
        text = "; ".join(collapse(x) for x in text if collapse(x))
    elif isinstance(text, dict):
        text = "; ".join(collapse(v) for v in text.values() if collapse(v))
    return re.sub(r"\s+", " ", str(text or "")).strip()


def split_addressee(text: str, pats: tuple[re.Pattern, re.Pattern]) -> tuple[list[str], list[str]]:
    """Split an addressee into (human segments, executor segments)."""
    match, split = pats
    humans, executors = [], []
    pending = list(split.split(text or ""))
    while pending:
        seg = collapse(pending.pop(0)).strip(".,; ").lstrip("—–·- ")
        if not seg:
            continue
        m = match.match(seg)
        if not m:
            humans.append(seg)
            continue
        join = EXECUTOR_JOIN_RE.match(seg, m.end())
        if join:  # "Codex и Татьяна": the executor name alone, the rest is classified again
            executors.append(seg[:m.end()].strip())
            pending.insert(0, seg[join.end():])
        else:
            executors.append(seg)
    return humans, executors


def addressee_text(value: Any) -> str:
    """An addressee as one line; a line break separates addressees, so it becomes "; " (collapse would merge them)."""
    if isinstance(value, str):
        value = re.sub(r"\s*\n\s*", "; ", value.strip())
    elif isinstance(value, (list, tuple)):
        value = [addressee_text(x) for x in value]
    return collapse(value)


def human_addressee(owner: Any, pats: tuple[re.Pattern, re.Pattern], fallback: str) -> str:
    """A card owner as a question recipient: the fallback role when it is empty or names the executor."""
    owner = collapse(owner)
    return owner if owner and not pats[0].match(owner) else fallback


def addressee_name(to: Any) -> str:
    """Grouping form of an addressee: each part without its role tail ("Координатор — ревью" -> "Координатор")."""
    to = collapse(to) or "?"
    heads = []
    for part in re.split(r";\s*", to):
        head = ROLE_TAIL_RE.split(part, 1)[0].strip(".,; ") or part.strip()
        if head and head.casefold() not in {h.casefold() for h in heads}:
            heads.append(head)
    return ", ".join(heads) or to


def run_signals(r: dict, task: dict | None, now_: datetime) -> tuple[datetime, float, float]:
    """(last activity, minutes since it, minutes since start) of a run: the newest of start, the card's
    ``updated_at``, the stdout.log mtime and slot.beat (a ``lean.py slot`` waiting for or holding a shared resource
    touches it each minute: waiting in the resource queue is not a stall; max_minutes still bounds the run). One
    source for the stall-kill rule and the health indicator."""
    started = parse_ts(r.get("started_at")) or now_
    signals = [started]
    if task and parse_ts(task.get("updated_at")):
        signals.append(parse_ts(task["updated_at"]))
    for fname in ("stdout.log", "slot.beat"):
        try:
            signals.append(datetime.fromtimestamp((Path(r["dir"]) / fname).stat().st_mtime, timezone.utc))
        except (OSError, KeyError, ValueError, TypeError):
            pass
    last = max(signals)
    return last, (now_ - last).total_seconds() / 60, (now_ - started).total_seconds() / 60


@dataclass
class Assessment:
    tasks: list
    in_progress: list
    ready: list
    holds: list
    holds_unparked: list       # holds lacking owner/date (to park)
    deferred: list
    queue: list
    asks: list                 # questions to people
    violations: list
    actions: list              # dicts: {type, task_id, why, ...}
    probes_by_task: dict
    fails: list                # FAIL audits touching ready/released cards
    metrics: dict
    groups: list = field(default_factory=list)  # asks grouped by addressee, most overdue first
    awaiting: list = field(default_factory=list)  # ready cards with all probes PASS waiting for the owner's release
    proposed: list = field(default_factory=list)  # planner cards inside their grace window (not dispatchable yet)
    bad_releases: set = field(default_factory=set)  # released/done cards without PASS probes (never a production base)
    news_due: list = field(default_factory=list)    # released card ids whose news lean publishes/verifies (publish_news)


def after_ids(t: dict) -> list:
    """Card ids named in the card's dependency field ``after`` (a string — one id, or several split by commas, semicolons
    or spaces — or a list), in order, without duplicates or the card itself."""
    raw = t.get("after")
    items = raw if isinstance(raw, list) else re.split(r"[,;\s]+", str(raw or ""))
    out: list = []
    for x in items:
        x = str(x or "").strip()
        if x and x != t.get("id") and x not in out:
            out.append(x)
    return out


def after_blockers(t: dict, board_by_id: dict, seen: dict, now_: datetime) -> tuple:
    """(waits, missing) for a card's ``after`` field: ids of referenced cards not yet released (status released / done,
    or a release proof of their current candidate) and ids that can never release — no board card carries them, or the
    card is rejected (status rejected, or done by the strategist's reject: a wait on it would never end). Either non-empty = the card is not dispatched (and is not counted
    as queue for the planner); ``missing`` is a violation."""
    waits, missing = [], []
    for dep in after_ids(t):
        d = board_by_id.get(dep)
        if not isinstance(d, dict) or d.get("status") == "rejected" or strategy_rejected(d):
            missing.append(dep)
        elif d.get("status") not in {"released", "done"} \
                and not release_proof(d, now_, (seen.get(dep) or {}).get("release_mark") if isinstance(seen, dict) else None):
            waits.append(dep)
    return waits, missing


def after_cycle(t: dict, board_by_id: dict) -> list:
    """Ids of an ``after`` chain leading back to the card itself through queued (status open) cards — ``after`` gates
    only the queue, so each waits for the next and none ever starts — ending with the card's own id; [] = no cycle."""
    start, visited = t.get("id"), set()

    def walk(cur: dict, path: list) -> list:
        for dep in after_ids(cur):
            d = board_by_id.get(dep)
            if not isinstance(d, dict) or d.get("status") != "open":
                continue
            if dep == start:
                return path + [dep]
            if dep in visited:
                continue
            visited.add(dep)
            found = walk(d, path + [dep])
            if found:
                return found
        return []
    return walk(t, [])


def after_wait_text(deps: list) -> str:
    """Status / note wording of a card waiting for its ``after`` cards."""
    return "ждёт выпуска " + ", ".join(deps)


def visible_tasks(data: dict, cfg: Config) -> list:
    """Board cards the technologist manages: open/released statuses minus limits.ignore_tasks/ignore_workstreams.
    The one filter for assess() and the agent health board, so the stall-kill rule and the indicator read the same cards."""
    ignore_ids = set(cfg.limits.get("ignore_tasks") or [])
    ignore_streams = set(cfg.limits.get("ignore_workstreams") or [])
    return [t for t in data.get("tasks", []) if (t.get("status") in OPEN_STATUSES or t.get("status") in {"released", "done"})
            and t.get("id") not in ignore_ids and (t.get("workstream") or "") not in ignore_streams]


def probes_index(entries: list) -> dict:
    """{task_id: {candidate: {kind: audit}}} of probe audits, attributed by the audit's own fields (the id only names
    the kind). Shared by assess() and the release train's effect, which judges a fresh board read."""
    out: dict = {}
    for a in entries:
        if not isinstance(a, dict) or a.get("kind", "audit") != "audit":
            continue
        aid = str(a.get("id") or "")
        if not aid.startswith("probe-"):
            continue
        kind = aid.split("-", 2)[1]
        tid = a.get("task_id") or ""
        cand = str(a.get("candidate") or "").strip()
        if kind in PROBE_KINDS and tid:
            out.setdefault(tid, {}).setdefault(cand, {})[kind] = a
    return out


def release_cards(r: dict) -> dict:
    """{task_id: candidate} of a run: the release train's card list when recorded (run["cards"]), else the run's own
    card. Every rule that asks "is a release working on this card" reads it, so a train never shares a card."""
    out = {}
    for c in r.get("cards") if isinstance(r.get("cards"), list) else []:
        if isinstance(c, dict) and str(c.get("task_id") or "").strip():
            out[str(c["task_id"])] = str(c.get("candidate") or "")
    return out or {str(r.get("task_id") or ""): str(r.get("candidate") or "")}


def release_warn_snapshot(r: dict, data: dict) -> dict:
    """{task_id: {status, candidate}} of a release run's cards on the board as the run's effect left them (after the
    conveyor's own writes: a hold, a return). release_warning_current() keeps the run's warning while a card stays there."""
    tasks = {t.get("id"): t for t in data.get("tasks", []) if isinstance(t, dict)}
    out = {}
    for tid in release_cards(r):
        t = tasks.get(tid)
        if isinstance(t, dict):
            out[tid] = {"status": str(t.get("status") or ""), "candidate": norm_candidate(str(t.get("candidate") or ""))}
    return out


def release_warning_current(r: dict, by_id: dict) -> bool:
    """Is a finished release run's warning (rolled back, stopped before the switch, failed command…) still true? Only
    while one of its cards is still where the run left it. With the snapshot written when the warning was
    (run["warn_cards"]): the card keeps that status and candidate — so "command passed but the card moved", "version
    changed without the base" and a hold on a rebuilt candidate stay visible until the card moves again. Older runs
    without the snapshot: in hold on the run's candidate (or with none named), or still ready with that candidate.
    A card that moved on — back to work, a new candidate, released or done — no longer carries the old outcome; the
    record stays in state for history and metrics. A card the line cannot see keeps the warning (it may be the warning
    itself: the card vanished)."""
    snap = r.get("warn_cards")
    if isinstance(snap, dict):
        for tid in release_cards(r):
            t, was = by_id.get(tid), snap.get(tid)
            if not isinstance(t, dict) or not isinstance(was, dict):
                return True
            if (str(t.get("status") or "") == was.get("status")
                    and norm_candidate(str(t.get("candidate") or "")) == was.get("candidate")):
                return True
        return False
    for tid, cand in release_cards(r).items():
        t = by_id.get(tid)
        if not isinstance(t, dict):
            return True
        status = t.get("status")
        cur = norm_candidate(str(t.get("candidate") or ""))
        same = not cand or cur == norm_candidate(cand)
        if status == "hold" and (same or not cur):
            return True
        if status == "ready" and same:
            return True
    return False


def release_cover(t: dict, probes: dict, required: list, rel: dict | None) -> str:
    """The version a released card is covered by, or "" when it is not. Covered: all required probes PASS on the
    card's release_candidate (released_candidate; candidate when neither is named), or — a release train shipped the
    newest candidate that contains this card's change — the card passed on its own candidate and the conveyor recorded
    (state releases[card:candidate]["cover"]) that its train deployed a batch-mate's candidate with all probes PASS."""
    cand = str(t.get("candidate") or "").strip()
    rc = str(t.get("release_candidate") or t.get("released_candidate") or "").strip() or cand
    mine = probes.get(t.get("id"), {})

    def passed(tid_probes: dict, version: str) -> bool:
        have = tid_probes.get(version, {}) if version else {}
        return bool(version) and all(have.get(k, {}).get("verdict") == "PASS" for k in required)
    if passed(mine, rc):
        return rc
    rel = rel if isinstance(rel, dict) else {}
    cover = rel.get("cover") if isinstance(rel.get("cover"), dict) else {}
    if cover and cover.get("version") == rc and passed(mine, cand) and passed(probes.get(cover.get("by"), {}), rc):
        return rc
    return ""


RELEASE_PROOF_FIELDS = ("release_evidence", "release_receipt")
RELEASE_MARK_FIELDS = ("released_at",) + RELEASE_PROOF_FIELDS


def release_mark(t: dict) -> dict:
    """The card's release proof fields as the technologist saw them when its current work stint began (it entered
    open / in_progress / hold / not_verified): a proof is fresh only if it differs from this mark."""
    out = {}
    for key in RELEASE_MARK_FIELDS:
        value = t.get(key)
        if isinstance(value, list):
            value = "; ".join(str(x) for x in value if str(x).strip())
        out[key] = collapse(value) if str(value or "").strip() else ""
    return out


def release_proof(t: dict, now_: datetime, mark: dict | None) -> str:
    """Card fields that prove a release of its current candidate: released_at (a real past time) or a release receipt
    (release_evidence / release_receipt). Valid only when release_candidate (released_candidate) names the current
    candidate, or, without a named version, when the field was written during the current work stint (differs from
    ``mark``, the fields seen when the stint began). No mark (the technologist never saw the card in work) and no named
    version = no proof: an old release must not mark a new version released; the card is then released the normal way.
    The executor's own check receipts (evidence) are never a release proof. "" = no proof."""
    cand = str(t.get("candidate") or "").strip()
    named = str(t.get("release_candidate") or t.get("released_candidate") or "").strip()
    if named and named != cand:
        return ""
    current = release_mark(t)
    if not named and not isinstance(mark, dict):
        return ""

    def fresh(key: str) -> bool:
        return bool(current[key]) and (named == cand or current[key] != str(mark.get(key) or ""))
    at = parse_ts(current["released_at"]) if current["released_at"] else None
    if at is not None and at <= now_ + timedelta(minutes=5) and fresh("released_at"):
        return f"released_at {local_hm(at, now_)}"
    for key in RELEASE_PROOF_FIELDS:
        if fresh(key):
            return f"{key} {clip(current[key], 60)}"
    return ""


# ───────────────────────────── news and production base ─────────────

def news_on(cfg: Config) -> bool:
    """News is part of done (mode in_release / after_release); draft keeps the legacy draft-after-release step."""
    return bool(cfg.news.get("enabled")) and cfg.news.get("mode") in {"in_release", "after_release"}


def news_card_id(task_id: str) -> str:
    return f"news-{task_id}"[:96]


def carries_news(cfg: Config, t: dict) -> bool:
    """The card ships a news item for users with its release: it names its entry (news_title) or is the news of another
    release (news_for). A card with only news_skip (not user-visible) carries none. Counted by release.news_per_release
    when the release train builds one version — whatever [news] says (a feed kept inside the version still carries the
    entry), so the limit fails safe."""
    return any(str(t.get(k) or "").strip() for k in ("news_title", "news_for"))


def news_declared(t: dict) -> str:
    """"title" (the card names its news entry), "skip" (the change is not user-visible) or ""."""
    if str(t.get("news_title") or "").strip():
        return "title"
    if str(t.get("news_skip") or "").strip():
        return "skip"
    return ""


def news_done(cfg: Config, t: dict) -> bool:
    """A released card has its news: published (news_published_at), declared not user-visible (news_skip), or — in
    in_release — it names its entry (news_title): the probes confirmed the entry inside the released version."""
    if str(t.get("news_published_at") or "").strip() or str(t.get("news_skip") or "").strip():
        return True
    return cfg.news.get("mode") == "in_release" and bool(str(t.get("news_title") or "").strip())


def news_verifier(cfg: Config) -> bool:
    """Someone can confirm a news entry is live after the release: lean (publish_cmd / verify_url) or the release run
    (release.mode = executor). Without one, an in_release entry inside the released version is the confirmation."""
    return bool(cfg.news.get("publish_cmd") or cfg.news.get("verify_url")) or cfg.release["mode"] == "executor"


NEWS_FILE_HASH_LIMIT = 1024 * 1024  # bytes of an after_release news text hashed into the news fingerprint


def news_fp(cfg: Config, t: dict) -> str:
    """Fingerprint of what the news checks judge on card ``t``: its news fields and version, plus — in after_release,
    where the text lives outside the version (news_path, e.g. outputs/lean/<id>/news.md) — the text file itself. A
    changed fingerprint means the probes' or the publish attempts' old verdicts no longer judge this news. Never raises."""
    parts = [str(t.get(k) or "") for k in ("news_title", "news_path", "news_text", "news_skip", "candidate")]
    path = str(t.get("news_path") or "").strip()
    if cfg.news.get("mode") == "after_release" and path:
        try:
            f = (cfg.root / path).resolve()
            if f.is_relative_to(cfg.root.resolve()) and f.is_file() and f.stat().st_size <= NEWS_FILE_HASH_LIMIT:
                parts.append(sha(f.read_text(encoding="utf-8", errors="replace")))
        except (OSError, ValueError):
            parts.append("unreadable")
    return sha(json.dumps(parts, ensure_ascii=False))


def news_publish_digest(cfg: Config) -> str:
    """Digest of the publish setup: a change of command, feed page or tries gives exhausted cards a fresh round."""
    return sha(json.dumps([str(cfg.news.get("publish_cmd") or ""), str(cfg.news.get("verify_url") or ""), cfg.news.get("verify_tries")]))


def news_exhausted(cfg: Config, p: dict, t: dict) -> bool:
    """The card's publish attempts are used up for its current news and the current publish setup (state
    news_publish[id]). A changed news (news_fp) or setup (news_publish_digest) makes it due again; lean's own
    "publish-failed" mark does not touch the fingerprinted fields, so it never resets the round by itself."""
    return bool(p.get("exhausted")) and p.get("fp") == news_fp(cfg, t) and p.get("cfg") == news_publish_digest(cfg)


def precheck_missing(cfg: Config, t: dict, cand: str) -> bool:
    """release.precheck_cmd is set and the card's precheck_candidate (written by whoever ran the project's release
    admission check and got exit 0) is not exactly its candidate."""
    if not str(cfg.release.get("precheck_cmd") or "").strip():
        return False
    return norm_candidate(str(t.get("precheck_candidate") or "")) != norm_candidate(cand)


def news_only_card(cfg: Config, t: dict) -> bool:
    """A catch-up news card (news_for) in after_release whose text lean publishes (publish_cmd): there is no code to
    ship, so after both probes PASS it goes straight to publishing (no production release, no release slot)."""
    return news_text_card(cfg, t) and bool(cfg.news.get("publish_cmd")) and cfg.enforced("news")


def news_text_card(cfg: Config, t: dict) -> bool:
    """A catch-up news card (news_for) in after_release: its change is a text outside the version, never code — it
    is not a production version (production_base) and not a release in the pace, however it gets published."""
    return bool(str(t.get("news_for") or "").strip()) and news_on(cfg) and cfg.news.get("mode") == "after_release"


def release_skipped(t: dict) -> bool:
    """A card closed without a release: status "done" with release_skip (why there is nothing to ship — a verification,
    a rehearsal, a document, a data check, or a change outside what the release ships). Not a release anywhere: no
    probe gate, no news, no pace, no «на сайте»; release runs count it as a success. A production version only when
    lean stamped it as a base advance (base_advanced()). A card
    carrying a release proof (released_at, release_evidence, release_receipt) was really released: a stale release_skip
    from an earlier stint (reopened by a person, reworked, released, accepted) never hides that release."""
    return isinstance(t, dict) and t.get("status") == "done" and bool(str(t.get("release_skip") or "").strip()) \
        and not any(str(t.get(k) or "").strip() for k in ("released_at", *RELEASE_PROOF_FIELDS))


# ───────────────────────────── base advance ──────────────────────────
# A card closed "nothing to ship" may still carry work later executors must build on (release tooling, a config the
# release worker proved byte-equal to production, a refactor with no shipped diff). Its release worker sets
# base_advance = "yes" + base_advance_why; lean checks it (probes PASS on the candidate, not a news/result card, the
# candidate descends from production, every pending advance and the card's own base) and stamps base_advanced_at +
# base_advanced_from once. The advance is then pending (pending_advances()) until production contains its candidate:
# briefs say «build on production X and include Y», LEAN_REQUIRED carries it, a release candidate git proves lacks it
# is rebuilt, never shipped; a release that lacks it never drops it. A refusal a rebuild cures returns the card to work
# once per candidate (owner on repeat). Not a release: no pace, no news, no «на сайте».
BASE_ADVANCE_FIELDS = ("base_advance", "base_advance_why", "base_advanced_at", "base_advanced_from")
BASE_ADVANCE_WHY_CHARS = 200
GIT_ANCESTRY_TIMEOUT = 10
COMMIT_RE = re.compile(r"[0-9a-f]{7,40}")


def base_advance_wanted(t: dict) -> bool:
    return isinstance(t, dict) and str(t.get("base_advance") or "").strip().lower() in {"yes", "true", "1", "да"}


def base_advance_refusal(cfg: Config, t: dict, required: list, have: dict) -> str:
    """Why a release-skipped card asking for base_advance cannot move the base ("" = it may, pending ancestry).
    ``have`` = probe verdicts on the card's candidate."""
    if result_kind(cfg, t):
        return f"вид работы «{WORK_KIND_LABEL.get(work_kind(cfg, t), work_kind(cfg, t))}» не меняет рабочую версию"
    if news_text_card(cfg, t) or any(str(t.get(k) or "").strip() for k in ("news_title", "news_for")):
        return "изменение для пользователей (news_title / news_for) основу без выпуска не двигает — его выпускают"
    if strategy_rejected(t):
        return "отклонено стратегом"
    cand = norm_candidate(str(t.get("candidate") or ""))
    if not cand or re.search(r"\s", cand):
        return "нет candidate — точной версии, которая станет основой"
    unproven = [k for k in required if (have.get(k) or {}).get("verdict") != "PASS"]
    if unproven:
        return f"нет PASS проб на {cand} ({', '.join(unproven)})"
    if not str(t.get("base_advance_why") or "").strip():
        return "нет base_advance_why — почему выпущенное равно рабочей среде"
    return ""


def git_descends(root: Path, ancestor: str, cand: str) -> bool | None:
    """True / False: the commit part of ``cand`` contains / lacks the commit part of ``ancestor`` (git merge-base
    --is-ancestor in ``root``). None: not checkable (not commit ids, no repository, unknown commit, git failed)."""
    a = norm_candidate(ancestor).split("/")[0].lower()
    c = norm_candidate(cand).split("/")[0].lower()
    if not (COMMIT_RE.fullmatch(a) and COMMIT_RE.fullmatch(c)):
        return None
    if a == c or c.startswith(a) or a.startswith(c):
        return True
    try:
        proc = subprocess.run(["git", "-C", str(root), "merge-base", "--is-ancestor", a, c], capture_output=True,
                              text=True, timeout=GIT_ANCESTRY_TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        return None
    return True if proc.returncode == 0 else False if proc.returncode == 1 else None


def base_advance_check(root: Path, cand: str, bases: list, pending: list | tuple = ()) -> tuple[bool, str]:
    """(may stamp, record): the candidate must descend from every known base (current production, the card's own) and
    from every pending base advance (``pending`` = [(label, commit)]: an earlier advance production does not contain
    yet). A base git cannot judge is trusted and recorded as unchecked — unless the card's own base is neither
    production nor a pending advance (the card started from an older base). A refusal naming «не содержит» or
    «старой основы» is curable by a rebuild (base_advance_rebuildable)."""
    notes, known, unchecked = [], [], False
    for label, b in [*bases, *pending]:
        b = norm_candidate(str(b or ""))
        if not b:
            continue
        verdict = git_descends(root, b, cand)
        if verdict is False:
            return False, f"{cand} не содержит {label} {b} (git merge-base --is-ancestor)"
        unchecked = unchecked or verdict is None
        known.append((label, b))
        notes.append(f"{label} {b}: " + ("потомок (git)" if verdict else "не проверено git"))
    first = [(l, norm_candidate(str(b or ""))) for l, b in bases if norm_candidate(str(b or ""))]
    allowed = {same_version_key(b) for b in [first[0][1]] + [c for _, c in pending] if b} if len(first) > 1 else set()
    odd = [(l, b) for l, b in first[1:] if same_version_key(b) not in allowed]
    if unchecked and odd:
        # Git cannot judge and the card started from another base than production (and its pending advances): trusting
        # it could drop a change already released after the card's base.
        (l1, b1), (l2, b2) = first[0], odd[0]
        return False, (f"{l2} {b2} не совпадает с {l1} {b1}, а git родство {cand} не проверил — "
                       "карточка начата со старой основы, на доверии основу не двигаю")
    return True, "; ".join(notes) or "основа неизвестна — не проверено"


def base_advance_rebuildable(note: str) -> bool:
    """A base_advance_check refusal a rebuild on production plus the pending advances cures (not an owner question)."""
    return "не содержит" in note or "старой основы" in note


def same_version_key(v: str) -> str:
    """Comparable form of a version: the commit part lowercased and cut to 7 signs when it is a commit id."""
    v = norm_candidate(str(v or ""))
    c = v.split("/")[0].lower()
    return c[:7] + v[len(c):] if COMMIT_RE.fullmatch(c) else v


def base_advanced(t: dict, state: "State | None" = None) -> bool:
    """A release-skipped card lean stamped as the new base (base_advanced_at), on the candidate it stamped."""
    if not (release_skipped(t) and base_advance_wanted(t) and str(t.get("base_advanced_at") or "").strip()):
        return False
    if state is None:
        return True
    rec = (state.data.get("base_advance") or {}).get(str(t.get("id")))
    return isinstance(rec, dict) and rec.get("stamped") and rec.get("candidate") == str(t.get("candidate") or "").strip()


# ───────────────────────────── published news guard ──────────────────
# [news] feed_path (a text feed file in the repository): an entry production already published must survive every
# candidate. A candidate built before the previous release can drop it in a merge (Электросмета 29.11: a card added
# its own entry and deleted the one production had published minutes earlier). Published = the news ids (news_title,
# news_id, news_slug, the anchor of news_path) of released cards present in <base>:<feed_path>, plus every line of
# that base feed containing one of them. A ready card (before probes) and a release (before the switch) whose
# <candidate>:<feed_path> lacks such an id or such a line is refused: back to work once per card and candidate with
# the exact entries (counted as a return), owner hold on repeat. A candidate that only adds entries always passes.
# Only an entry the candidate's history had (in merge-base(base, candidate)) can be dropped: one production published
# after the candidate branched is a stale base, rebuilt on the base before the release (per-base budget). A reflowed
# line is the same entry; a card may rewrite its own entries and those of the card it corrects (news_for).
FEED_ID_FIELDS = ("news_title", "news_id", "news_slug")
FEED_ID_MIN_CHARS = 4
FEED_GUARD_TIMEOUT = 10
FEED_GUARD_SHOW = 3      # entries named in a lean_note / blocker
FEED_GUARD_STATUS_HOURS = 24
FEED_FIELD_DELIMS = "\"'`<>[]{}|,;"  # where an entry's field ends inside a feed line (JSON, HTML, tables)
FEED_GUARD_FINAL = ("не задан", "папка", "не git-коммит", "неизвестна")  # unchecked reasons git cannot change


def feed_ids(t: dict) -> list:
    """The news ids a released card recorded: news_title / news_id / news_slug, the #anchor of news_path and its
    news_text (an entry body kept verbatim in the feed is checked too; a body the feed words otherwise is skipped)."""
    out = [collapse(t.get(k)) for k in FEED_ID_FIELDS]
    anchor = str(t.get("news_path") or "").partition("#")[2].strip()
    out.append(anchor)
    out.append(collapse(t.get("news_text")))
    return [x for i, x in enumerate(out) if len(x) >= FEED_ID_MIN_CHARS and x not in out[:i]]


def published_feed_ids(tasks: list) -> list:
    """(card id, news id) of every released card (released / done with a release, not «нечего выпускать»)."""
    return [(str(t.get("id")), i) for t in tasks if isinstance(t, dict) and t.get("status") in {"released", "done"}
            and not release_skipped(t) for i in feed_ids(t)]


def feed_owned_ids(t: dict | None) -> set:
    """Released cards whose feed entries card ``t`` may rewrite: its own and the one it corrects (news_for)."""
    if not isinstance(t, dict):
        return set()
    return {x for x in (str(t.get("id") or "").strip(), str(t.get("news_for") or "").strip()) if x}


def feed_id_forms(ident: str) -> list:
    """The forms a news id takes in a text feed: as written, JSON-escaped (quotes, \\uXXXX of ensure_ascii), HTML-escaped."""
    forms = [ident, json.dumps(ident, ensure_ascii=False)[1:-1], json.dumps(ident)[1:-1], html.escape(ident, quote=True),
             html.escape(ident, quote=False)]
    return [x for i, x in enumerate(forms) if x not in forms[:i]]


def git_show_text(root: Path, version: str, path: str) -> tuple[str | None, str]:
    """(text, "") of <commit>:<path> in ``root``; (None, "") when the path is absent at that commit; (None, why) when
    git cannot answer (not a commit id, no repository, unknown commit)."""
    c = norm_candidate(version).split("/")[0].lower()
    if not COMMIT_RE.fullmatch(c):
        return None, f"версия {clip(version, 40)} — не git-коммит"
    try:
        known = subprocess.run(["git", "-C", str(root), "cat-file", "-e", f"{c}^{{commit}}"], capture_output=True,
                               text=True, timeout=FEED_GUARD_TIMEOUT)
        if known.returncode != 0:
            return None, f"git не знает коммит {c}"
        proc = subprocess.run(["git", "-C", str(root), "show", f"{c}:{path}"], capture_output=True, timeout=FEED_GUARD_TIMEOUT)
    except (OSError, subprocess.SubprocessError) as error:
        return None, f"git не ответил: {clip(error, 60)}"
    if proc.returncode != 0:
        return None, ""
    return proc.stdout.decode("utf-8", errors="replace"), ""


def git_merge_base(root: Path, a: str, b: str) -> tuple[str, str]:
    """(merge base, "") of commits ``a`` and ``b`` in ``root``; ("", "") when they share no history; ("", why) when
    git cannot answer."""
    a, b = (norm_candidate(x).split("/")[0].lower() for x in (a, b))
    if not (COMMIT_RE.fullmatch(a) and COMMIT_RE.fullmatch(b)):
        return "", "не git-коммит"
    try:
        proc = subprocess.run(["git", "-C", str(root), "merge-base", a, b], capture_output=True, text=True,
                              timeout=FEED_GUARD_TIMEOUT)
    except (OSError, subprocess.SubprocessError) as error:
        return "", f"git merge-base не ответил: {clip(error, 60)}"
    out = proc.stdout.strip()
    if proc.returncode == 0 and COMMIT_RE.fullmatch(out.lower()):
        return out, ""
    return ("", "") if proc.returncode == 1 else ("", f"git merge-base: код {proc.returncode}")


def _feed_line(line: str) -> str:
    return collapse(line.strip().rstrip(",").strip())


def feed_line_kept(line: str, lines: list, line_set: set) -> bool:
    """The feed line (normalized) is in ``lines`` as is, or reflowed over consecutive non-blank lines (a formatter
    rewrapping the entry keeps it; a changed word does not)."""
    n = _feed_line(line)
    if not n or n in line_set:
        return True
    for i, x in enumerate(lines):
        if not x or not n.startswith(x):
            continue
        acc, j = x, i
        while len(acc) < len(n) and j + 1 < len(lines) and lines[j + 1]:
            j += 1
            acc = f"{acc} {lines[j]}"
        if acc == n:
            return True
    return False


def feed_field(line: str, form: str) -> str:
    """The field of ``line`` holding ``form``: from the nearest FEED_FIELD_DELIMS sign (or the line edge) before it to
    the nearest one after it, trimmed («## Заголовок», the "title" value of a JSON line, a table cell)."""
    i = line.find(form)
    lo = max(line.rfind(d, 0, i) for d in FEED_FIELD_DELIMS) + 1
    ends = [j for j in (line.find(d, i + len(form)) for d in FEED_FIELD_DELIMS) if j >= 0]
    return line[lo:min(ends) if ends else len(line)].strip()


def feed_field_kept(line: str, form: str, new_lines: list) -> bool:
    """The field holding ``form`` survives as a whole field in some candidate line (a line that holds several entries
    — a one-line JSON feed — changes when an entry is added, the field does not; a renamed title changes the field)."""
    field = feed_field(line, form)
    if not field:
        return False
    d = re.escape(FEED_FIELD_DELIMS)
    rx = re.compile(rf"(?:^|[{d}])\s*{re.escape(field)}\s*(?:$|[{d}])")
    return any(rx.search(x.strip()) for x in new_lines)


def feed_guard_check(cfg: Config, tasks: list, cand: str, base: str, t: dict | None = None) -> dict:
    """{"checked", "why", "missing", "changed", "stale"} for one candidate against the production base (see the section
    comment). Not checked (recorded why): no feed_path, a feed folder, no base, a version that is not a git commit, a
    commit git does not know. Nothing published at base (no feed file there, no released card's id in it) passes.
    An entry is dropped («missing» / «changed») only when it was already in the candidate's history (in
    merge-base(base, candidate)); one production published after the candidate branched is «stale»: a rebuild on the
    base cures it, never a rework return. Entries of card ``t`` itself and of the card it corrects (news_for) may change."""
    feed = str(cfg.news.get("feed_path") or "").strip()
    out = {"checked": False, "why": "", "missing": [], "changed": [], "stale": []}
    if not feed:
        out["why"] = "news.feed_path не задан"
        return out
    if (cfg.root / feed).is_dir() or feed.endswith("/"):
        out["why"] = f"news.feed_path {feed} — папка, сверяю только файл ленты"
        return out
    if not str(base or "").strip():
        out["why"] = "рабочая версия неизвестна"
        return out
    if same_version_key(base) == same_version_key(cand):
        out.update(checked=True, why="кандидат равен рабочей версии")
        return out
    old, why = git_show_text(cfg.root, base, feed)
    if why:
        out["why"] = f"рабочая версия: {why}"
        return out
    new, why = git_show_text(cfg.root, cand, feed)
    if why:
        out["why"] = f"кандидат: {why}"
        return out
    if old is None:
        out.update(checked=True, why=f"в рабочей версии нет {feed}")
        return out
    # History the candidate shares with production: what was not there yet, the candidate never had to keep.
    mb, why = git_merge_base(cfg.root, base, cand)
    if why:
        out["why"] = f"общая основа: {why}"  # not final: checked again next time
        return out
    if mb and same_version_key(mb) != same_version_key(base):
        shared, why = git_show_text(cfg.root, mb, feed)
        if why:
            out["why"] = f"общая основа {mb[:7]}: {why}"
            return out
    else:
        shared = old if mb else ""  # no shared history at all: nothing the candidate had to keep
    out["checked"] = True
    shared = shared or ""
    new = new or ""
    new_lines = [_feed_line(x) for x in new.splitlines()]
    sh_lines = [_feed_line(x) for x in shared.splitlines()]
    new_set, sh_set = set(new_lines), set(sh_lines)
    old_flat, new_flat, sh_flat = collapse(old), collapse(new), collapse(shared)
    owned = feed_owned_ids(t)
    ids = [(tid, i) for tid, i in published_feed_ids(tasks) if tid not in owned]
    found = 0
    for tid, ident in ids:
        forms = feed_id_forms(ident)
        form = next((f for f in forms if f in old_flat), "")
        if not form:
            continue  # not published in production's feed (yet), or worded otherwise there: nothing to keep
        found += 1
        if not any(f in new_flat for f in forms):  # a re-encoded feed (\\uXXXX ↔ plain) keeps the entry
            (out["missing"] if any(f in sh_flat for f in forms) else out["stale"]).append(f"«{clip(ident, 80)}» ({tid})")
            continue
        if form not in new_flat:
            continue  # the feed was re-encoded (\\uXXXX ↔ plain): the entry is there, its lines are not comparable
        for line in old.splitlines():
            if form in line and not feed_line_kept(line, new_lines, new_set) \
                    and not feed_field_kept(line, form, new.splitlines()):
                key = "changed" if feed_line_kept(line, sh_lines, sh_set) else "stale"
                out[key].append(f"«{clip(_feed_line(line), 80)}» ({tid})")
    for k in ("missing", "changed", "stale"):
        out[k] = list(dict.fromkeys(out[k]))
    if ids and not found:
        out["why"] = (f"ни одной записи выпущенных карточек ({len(ids)} id) нет в {feed} рабочей версии — "
                      "сверять нечего, проверь news_title / news_id карточек")
    elif out["stale"] and not (out["missing"] or out["changed"]):
        out["why"] = f"кандидат собран до публикации записей ({mb[:7] or '?'} — общая основа), нужна пересборка на {base}"
    return out


def feed_guard_entries(res: dict) -> str:
    """«удалены: …; изменены: …» of a refused check, at most FEED_GUARD_SHOW entries each."""
    parts = []
    for label, key in (("удалены", "missing"), ("изменены строки", "changed")):
        xs = res.get(key) or []
        if xs:
            parts.append(f"{label}: " + ", ".join(xs[:FEED_GUARD_SHOW]) + (f" и ещё {len(xs) - FEED_GUARD_SHOW}" if len(xs) > FEED_GUARD_SHOW else ""))
    return "; ".join(parts)


def feed_guard(cfg: Config, state: State, tasks: list, t: dict, cand: str, base: str, stage: str) -> dict:
    """feed_guard_check() for card ``t`` remembered in state["feed_guard"][<id>] (no git re-run while the candidate,
    the base and the published ids stay the same); a refusal adds "entries" and is logged once."""
    if not str(cfg.news.get("feed_path") or "").strip():
        return {"checked": False, "why": "news.feed_path не задан", "missing": [], "changed": []}
    store = state.data.setdefault("feed_guard", {})
    fp = sha(json.dumps([cfg.news.get("feed_path"), published_feed_ids(tasks), sorted(feed_owned_ids(t))], ensure_ascii=False))
    rec = store.get(t["id"]) if isinstance(store.get(t["id"]), dict) else {}
    old = rec.get("result") if isinstance(rec.get("result"), dict) else None
    same = rec.get("candidate") == cand and rec.get("base") == base and rec.get("fp") == fp
    if same and old is not None and (old.get("checked") or old.get("final")):
        res = old
    else:
        # An unchecked verdict git might still give (the commit not fetched yet, a git timeout) is never reused: the
        # release-time check must not inherit a skip from the ready-time one.
        res = feed_guard_check(cfg, tasks, cand, base, t)
        res["final"] = not res["checked"] and any(m in res["why"] for m in FEED_GUARD_FINAL)
        if res["missing"] or res["changed"]:
            res["entries"] = feed_guard_entries(res)
            state.event("feed_guard", task_id=t["id"], candidate=cand, base=base, stage=stage, refused=res["entries"])
        elif res["stale"]:
            state.event("feed_guard", task_id=t["id"], candidate=cand, base=base, stage=stage, stale=res["stale"])
        elif not res["checked"] and not (same and old is not None and old.get("why") == res["why"]):
            state.event("feed_guard", task_id=t["id"], candidate=cand, base=base, stage=stage, unchecked=res["why"])
        rec = {"candidate": cand, "base": base, "fp": fp, "result": res, "at": iso()}
        store[t["id"]] = rec
    if res.get("missing") or res.get("changed") or (res.get("stale") and stage == "release"):
        rec.setdefault("refused_at", iso())
        rec["stage"] = stage
    return res


def feed_guard_recipe(cfg: Config, base: str, res: dict) -> str:
    """The exact rework of a refused candidate."""
    return (f"влей production {base} (merge) и сохрани записи ленты {cfg.news.get('feed_path')}: {res.get('entries') or feed_guard_entries(res)}; "
            "опубликованные записи не удаляй и не переписывай, конфликт в ленте решай, оставив обе стороны")


def feed_guard_return_due(cfg: Config, state: State, t: dict, cand: str) -> bool:
    """Back to work once per card and candidate (state["returns"] feed-guard:<id>:<cand>), within the card's return
    budget (limits.max_returns per criterion version, returns_cap in total); otherwise the owner decides."""
    if f"feed-guard:{t['id']}:{cand}" in state.data["returns"]:
        return False
    n, total, _ = card_returns(cfg, state, t)
    return n < int(cfg.limits["max_returns"]) and total < returns_cap(cfg)


def feed_guard_line(cfg: Config) -> str:
    """Brief line (executor, release) when [news] feed_path is set."""
    feed = str(cfg.news.get("feed_path") or "").strip()
    if not feed:
        return ""
    return (f"\n\nЛента новостей {feed}: никогда не удаляй и не переписывай опубликованные записи; конфликт слияния в ленте "
            "решай, оставив обе стороны. Конвейер сверяет ленту кандидата с рабочей версией и не пропускает версию без них.")


def feed_guard_status(state: State | None) -> list:
    """lean-status lines of candidates refused for dropping or rewriting published feed entries (last 24 h)."""
    if state is None or not isinstance(state.data.get("feed_guard"), dict):
        return []
    cutoff = now() - timedelta(hours=FEED_GUARD_STATUS_HOURS)
    out = []
    for tid, rec in state.data["feed_guard"].items():
        res = rec.get("result") if isinstance(rec, dict) else None
        at = parse_ts(str((rec or {}).get("refused_at") or ""))
        if isinstance(res, dict) and not res.get("entries") and res.get("stale") and rec.get("stage") == "release" \
                and at and at > cutoff:
            out.append(f"⚠ Лента новостей: {tid} ({rec.get('candidate')}) не выпущен — собран до публикации записей рабочей "
                       f"версии {rec.get('base')}: {clip(', '.join(res['stale']), 200)}; пересборка на основе")
        elif isinstance(res, dict) and res.get("entries") and at and at > cutoff:
            where = "перед выпуском" if rec.get("stage") == "release" else "перед пробами"
            out.append(f"⚠ Лента новостей: {tid} ({rec.get('candidate')}) не пропущен {where} — теряет опубликованные записи "
                       f"рабочей версии {rec.get('base')}: {clip(res['entries'], 200)}")
    return out


# ───────────────────────────── fast re-verification after a clean base advance ─────────────────────────────
# A release moves production; every ready card built before it is rebuilt on the new base and used to get every
# required probe again (30-40 min each), so one release reset the whole ready queue. When lean itself proves with git
# in cfg.root that the rebuilt candidate N is only the old all-PASS candidate P merged with production X — (a) N has
# exactly the parents P and X, and N's tree equals the conflict-free `git merge-tree --write-tree P X` (no conflict and
# no edit hidden in the merge), (b) the files production changed since merge-base(P, X) and the files the card changed
# since it are disjoint, (c) the card's criterion is the one its PASS verdicts judged — the PASS of P carry over to N
# except probes.fast_reverify (default ["api"]; [] disables), which run fresh. Also required: the card's news is the one
# those PASS judged, each carried PASS is still the newest audit of its kind on the board, and neither version is a
# release train's combined version. Anything else (git cannot tell, another shape, overlap, changed criterion or news,
# production moved again before the fresh PASS) is the full set. The decision and
# both file lists are recorded in state["fast_reverify"][<id>] and shown in lean-status; a carried verdict counts as
# PASS wherever lean judges PASS (fast_reverify_overlay), a real audit on N always wins.
FAST_REVERIFY_DEFAULT = ("api",)
FAST_REVERIFY_TIMEOUT = 20
FAST_REVERIFY_STATUS_HOURS = 24
FAST_REVERIFY_FILES_KEPT = 200   # file names kept per side in state (the counts are exact)
FAST_REVERIFY_SHOW = 4           # file names shown per side in a status line


def _git_out(root: Path, *args: str) -> tuple[int, str]:
    """(exit code, stdout stripped) of a git command in ``root``; (-1, why) when git did not run."""
    try:
        proc = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, timeout=FAST_REVERIFY_TIMEOUT)
    except (OSError, subprocess.SubprocessError) as error:
        return -1, clip(error, 80)
    return proc.returncode, (proc.stdout if proc.returncode in (0, 1) else (proc.stderr or proc.stdout)).strip()


def fast_reverify_check(root: Path, old: str, new: str, base: str, shared: tuple = ()) -> dict:
    """{"ok", "why", "old_base", "base_files", "cand_files", "common"}: may the PASS of ``old`` carry over to ``new``,
    a rebuild of it on production ``base``? Conditions (a) and (b) of the section comment, computed with git in
    ``root``; every git failure or unknown commit is a refusal (the full probe set), never a pass."""
    out = {"ok": False, "why": "", "old_base": "", "base_files": [], "cand_files": [], "common": [],
           "base_count": 0, "cand_count": 0}
    full = []
    for label, v in (("прежний кандидат", old), ("новый кандидат", new), ("рабочая версия", base)):
        c = norm_candidate(str(v or "")).split("/")[0].lower()
        if not COMMIT_RE.fullmatch(c):
            out["why"] = f"{label} {clip(v, 40) or '(нет)'} — не git-коммит"
            return out
        code, sha_ = _git_out(root, "rev-parse", "--verify", "--quiet", f"{c}^{{commit}}")
        if code != 0 or not re.fullmatch(r"[0-9a-f]{40,64}", sha_):
            out["why"] = f"git не знает {label} {c}"
            return out
        full.append(sha_)
    p, n, x = full
    if len({p, n, x}) < 3:
        out["why"] = "новый кандидат совпадает с прежним или с рабочей версией"
        return out
    code, line = _git_out(root, "rev-list", "--parents", "-n", "1", n)
    parents = line.split()[1:] if code == 0 else []
    if sorted(parents) != sorted([p, x]):
        out["why"] = ("новый кандидат — не слияние прежнего кандидата с рабочей версией (родители: "
                      + (", ".join(q[:7] for q in parents) or "?") + ")")
        return out
    code, merged = _git_out(root, "merge-tree", "--write-tree", "--no-messages", p, x)
    if code == 1:
        out["why"] = "слияние прежнего кандидата с рабочей версией даёт конфликты"
        return out
    if code != 0 or not merged:
        out["why"] = f"git merge-tree не ответил: {clip(merged, 80)}"
        return out
    code, tree = _git_out(root, "rev-parse", f"{n}^{{tree}}")
    if code != 0 or merged.splitlines()[0].strip() != tree:
        out["why"] = "дерево нового кандидата отличается от чистого слияния (в слиянии есть правки или решённые конфликты)"
        return out
    code, mb = _git_out(root, "merge-base", "--all", p, x)
    bases = mb.split() if code == 0 else []
    if len(bases) != 1:
        out["why"] = f"у прежнего кандидата и рабочей версии не одна общая основа ({len(bases)})"
        return out
    o = bases[0]
    lists = []
    for tip in (x, p):
        code, names = _git_out(root, "diff", "--name-only", "--no-renames", o, tip)
        if code != 0:
            out["why"] = f"git diff не ответил: {clip(names, 80)}"
            return out
        lists.append(sorted({f for f in names.splitlines() if f.strip()}))
    base_files, cand_files = lists
    # probes.fast_reverify_shared: files both sides only append independent entries to (a news feed); the merge was
    # proven clean above, so an overlap there alone does not force the full probe set.
    common = sorted((set(base_files) & set(cand_files)) - set(shared))
    out.update(old_base=o, base_files=base_files[:FAST_REVERIFY_FILES_KEPT], cand_files=cand_files[:FAST_REVERIFY_FILES_KEPT],
               base_count=len(base_files), cand_count=len(cand_files), common=common[:FAST_REVERIFY_FILES_KEPT])
    if common:
        out["why"] = f"рабочая версия и карточка меняют одни файлы ({len(common)}): {clip(', '.join(common[:FAST_REVERIFY_SHOW]), 160)}"
        return out
    out.update(ok=True, why="чистое слияние с рабочей версией, файлы не пересекаются")
    return out


# ── release train fast re-verification ([probes] fast_reverify, a train's combined version) ──
# A release train merges the candidates of its cards into one version V and returns them to ready on V. V judged card
# by card would get every required probe again (ui + api per card, 30-40 min each) and a train would save nothing.
# The train path (fast_reverify_trains) instead lets the PASS of each card's own candidate stand on V when lean proves
# with git: (a) every parent of V is the last all-PASS candidate of a card returned on V (criterion, news and the PASS
# audits unchanged, the per-card conditions of the base-advance path), or production itself; (b) every such candidate
# already contains the production base, or production is a parent of V; (c) V's tree is the conflict-free merge of its
# parents (no edit and no resolved conflict hidden in it); (d) the files the different parents changed are disjoint
# except probes.fast_reverify_shared (the news feed), and none of them overlaps what production changed since a parent
# that lacks it. Then ONE combined probe-api run on V re-runs each card's recorded key scenarios and evidence commands
# plus its news preview, and writes the api audit of every card on V (TRAIN_FRESH); the other required kinds carry.
# Anything else is today's full probe set per card, the reason in events (fast_reverify_train) and in lean-status.
TRAIN_FRESH = "api"


def _git_commit(root: Path, label: str, v: str) -> tuple[str, str]:
    """(full sha, "") of a version's commit part in ``root``, or ("", why) when it is no git commit git knows."""
    c = norm_candidate(str(v or "")).split("/")[0].lower()
    if not COMMIT_RE.fullmatch(c):
        return "", f"{label} {clip(v, 40) or '(нет)'} — не git-коммит"
    code, sha_ = _git_out(root, "rev-parse", "--verify", "--quiet", f"{c}^{{commit}}")
    if code != 0 or not re.fullmatch(r"[0-9a-f]{40,64}", sha_):
        return "", f"git не знает {label} {c}"
    return sha_, ""


def _git_clean_merge_tree(root: Path, parents: list) -> tuple[str, str]:
    """(tree, "") of the conflict-free merge of ``parents`` (two or more commits, folded left to right through
    throw-away merge commits for an octopus), or ("", why) on a conflict or a git failure."""
    acc = parents[0]
    tree = ""
    for i, p in enumerate(parents[1:], start=1):
        code, merged = _git_out(root, "merge-tree", "--write-tree", "--no-messages", acc, p)
        if code == 1:
            return "", "слияние кандидатов поезда даёт конфликты"
        if code != 0 or not merged:
            return "", f"git merge-tree не ответил: {clip(merged, 80)}"
        tree = merged.splitlines()[0].strip()
        if i < len(parents) - 1:
            code, acc = _git_out(root, "-c", "user.name=lean", "-c", "user.email=lean@localhost", "commit-tree", tree,
                                 "-p", acc, "-p", p, "-m", "lean: проверка слияния поезда")
            if code != 0 or not re.fullmatch(r"[0-9a-f]{40,64}", acc):
                return "", f"git commit-tree не ответил: {clip(acc, 80)}"
    return tree, ""


def fast_reverify_train_check(root: Path, olds: list, new: str, base: str, shared: tuple = ()) -> dict:
    """{"ok", "why", "files": {old sha: [files]}, "counts", "common", "base_in_parents"}: may the PASS of the train
    cards' own candidates ``olds`` stand on the train version ``new`` over production ``base``? Conditions (a)-(d) of
    the section comment on the git side (that every parent is one of ``olds`` or production; the card side is the
    caller's). Every git failure or unknown commit is a refusal (the full probe set), never a pass."""
    out = {"ok": False, "why": "", "files": {}, "counts": {}, "common": [], "base_in_parents": False}
    n, why = _git_commit(root, "версия поезда", new)
    x, why_x = _git_commit(root, "рабочая версия", base) if not why else ("", "")
    why = why or why_x
    olds_sha: list = []
    for v in olds:
        if why:
            break
        s_, why = _git_commit(root, "кандидат карточки", v)
        olds_sha.append(s_)
    if why:
        out["why"] = why
        return out
    olds_set = set(olds_sha)
    if n in olds_set or n == x:
        out["why"] = "версия поезда совпадает с кандидатом карточки или с рабочей версией"
        return out
    code, line = _git_out(root, "rev-list", "--parents", "-n", "1", n)
    parents = line.split()[1:] if code == 0 else []
    card_parents = [q for q in parents if q != x]
    out["base_in_parents"] = x in parents
    if len(parents) < 2 or len(set(parents)) != len(parents) or set(card_parents) != olds_set:
        out["why"] = ("версия поезда — не слияние PASS-кандидатов своих карточек (родители: "
                      + (", ".join(q[:7] for q in parents) or "?") + "; кандидаты: "
                      + ", ".join(q[:7] for q in sorted(olds_set)) + ")")
        return out
    lacking = []
    for q in card_parents:
        code, _ = _git_out(root, "merge-base", "--is-ancestor", x, q)
        if code not in (0, 1):
            out["why"] = "git merge-base --is-ancestor не ответил"
            return out
        if code == 1:
            lacking.append(q)
    if lacking and not out["base_in_parents"]:
        out["why"] = ("рабочая версия ушла вперёд: кандидаты " + ", ".join(q[:7] for q in lacking)
                      + f" не содержат рабочую версию {x[:7]}, и поезд её не вливает")
        return out
    tree, why = _git_clean_merge_tree(root, parents)
    if why:
        out["why"] = why
        return out
    code, own = _git_out(root, "rev-parse", f"{n}^{{tree}}")
    if code != 0 or own != tree:
        out["why"] = "дерево версии поезда отличается от чистого слияния (в слиянии есть правки или решённые конфликты)"
        return out
    files: dict = {}
    base_files: dict = {}
    for q in card_parents:
        if q in lacking:
            code, mb = _git_out(root, "merge-base", "--all", q, x)
            bases = mb.split() if code == 0 else []
            if len(bases) != 1:
                out["why"] = f"у кандидата {q[:7]} и рабочей версии не одна общая основа ({len(bases)})"
                return out
            o = bases[0]
        else:
            o = x
        for tip, slot in ((q, files), (x, base_files)) if q in lacking else ((q, files),):
            code, names = _git_out(root, "diff", "--name-only", "--no-renames", o, tip)
            if code != 0:
                out["why"] = f"git diff не ответил: {clip(names, 80)}"
                return out
            slot[q] = sorted({f for f in names.splitlines() if f.strip()})
    skip = set(shared)
    common: set = set()
    qs = sorted(files)
    for i, a in enumerate(qs):
        for b in qs[i + 1:]:
            common |= (set(files[a]) & set(files[b])) - skip
        if a in base_files:
            common |= (set(files[a]) & set(base_files[a])) - skip
    out.update(files={q: files[q][:FAST_REVERIFY_FILES_KEPT] for q in qs}, counts={q: len(files[q]) for q in qs},
               common=sorted(common)[:FAST_REVERIFY_FILES_KEPT])
    if common:
        out["why"] = f"карточки поезда меняют одни файлы ({len(common)}): {clip(', '.join(sorted(common)[:FAST_REVERIFY_SHOW]), 160)}"
        return out
    out.update(ok=True, why="чистое слияние PASS-кандидатов поезда" + (" и рабочей версии" if out["base_in_parents"] else
                                                                       " на рабочей версии") + ", файлы карточек не пересекаются")
    return out


PREBUILD_PRECHECK_TIMEOUT = 300


def prebuild_check(cfg: Config, cands: list, base: str) -> str:
    """"" when lean may pre-assemble a train from the card versions ``cands`` over production ``base``: each is a git
    commit other than production, at least two distinct, none contains another (a linear history ships its newest
    version as is). A version that lacks production is fine: production then becomes a parent of the train (a release
    moved it after the cards were checked). Otherwise why not."""
    x, why = _git_commit(cfg.root, "рабочая версия", base)
    if why:
        return why
    shas = []
    for c in cands:
        s_, why = _git_commit(cfg.root, "кандидат карточки", c)
        if why:
            return why
        if s_ == x or _git_out(cfg.root, "merge-base", "--is-ancestor", s_, x)[0] == 0:
            return f"кандидат {s_[:7]} уже в рабочей версии"
        shas.append(s_)
    uniq = list(dict.fromkeys(shas))
    if len(uniq) < 2:
        return "меньше двух разных версий"
    for a in uniq:
        for b in uniq:
            if a != b and _git_out(cfg.root, "merge-base", "--is-ancestor", a, b)[0] == 0:
                return f"версия {a[:7]} входит в {b[:7]}: поезд выпускает новейшую как есть"
    return ""


def prebuild_train(cfg: Config, state: State, board: Any, by_id: dict, act: dict, base: dict | None) -> str:
    """The prebuild_train action: merge the cards' versions into one commit V with git plumbing (merge-tree +
    commit-tree, no worktree; ref refs/lean/trains/<V> keeps it), run the project's admission check on V per card
    (release.precheck_cmd), then write candidate V (and precheck_candidate V) to every card and mark V as the cards'
    train version (releases[<id>:V] recombined, prebuilt: not counted against RELEASE_RECOMBINE_LIMIT). Any refusal
    leaves the cards untouched and is remembered for the card set (prebuild_refused)."""
    cards = [(by_id[c["task_id"]], c["candidate"]) for c in act.get("cards") or [] if c.get("task_id") in by_id]
    ids = [t["id"] for t, _ in cards]

    def refuse(why: str) -> str:
        state.data.setdefault("prebuild_refused", {})[act["key"]] = why
        state.event("prebuild_train", cards=ids, ok=False, why=why)
        return f"поезд не собран: {why}"
    if len(cards) < 2 or any(t.get("status") != "ready" or str(t.get("candidate") or "").strip() != c for t, c in cards):
        return "поезд не собран: карточки ушли с проверенных версий"
    shas = []
    for _, c in cards:
        s_, why = _git_commit(cfg.root, "кандидат карточки", c)
        if why:
            return refuse(why)
        shas.append(s_)
    shas = list(dict.fromkeys(shas))
    base_v = str((base or {}).get("version") or "")
    x, why = _git_commit(cfg.root, "рабочая версия", base_v)
    if why:
        return refuse(why)
    parents = shas + ([x] if any(_git_out(cfg.root, "merge-base", "--is-ancestor", x, s_)[0] != 0 for s_ in shas) else [])
    tree, why = _git_clean_merge_tree(cfg.root, parents)
    if why:
        return refuse(why)
    code, v = _git_out(cfg.root, "commit-tree", tree, *[a for s_ in parents for a in ("-p", s_)],
                       "-m", clip(f"Поезд выпуска: {', '.join(ids)} (собран конвейером"
                                  + (f", с рабочей версией {x[:12]})" if x in parents else ")"), 200))
    if code != 0 or not re.fullmatch(r"[0-9a-f]{40,64}", v):
        return refuse(f"git commit-tree не ответил: {clip(v, 80)}")
    # Built only when the train path will accept it (files disjoint between cards and against production).
    chk = fast_reverify_train_check(cfg.root, [c for _, c in cards], v, base_v, tuple(cfg.probes.get("fast_reverify_shared") or ()))
    if not chk["ok"]:
        return refuse(chk["why"])
    _git_out(cfg.root, "update-ref", f"refs/lean/trains/{v[:12]}", v)
    pre_cmd = str(cfg.release.get("precheck_cmd") or "").strip()
    if pre_cmd:
        env = {**os.environ, "LEAN_BOARD_URL": cfg.url}
        for t, _ in cards:
            try:
                proc = subprocess.run(precheck_env(cfg, t["id"], v, base), shell=True, cwd=str(cfg.root), env=env,
                                      capture_output=True, text=True, timeout=PREBUILD_PRECHECK_TIMEOUT)
            except (OSError, subprocess.SubprocessError) as error:
                return refuse(f"проверка допуска на {v[:7]} не запустилась ({t['id']}): {clip(error, 120)}")
            if proc.returncode != 0:
                return refuse(f"проверка допуска на {v[:7]} отказала ({t['id']}, код {proc.returncode}): "
                              f"{clip((proc.stdout or proc.stderr or '').strip()[-200:], 200)}")
    releases = state.data.setdefault("releases", {})
    moved: list = []  # (card, old candidate, version after the write)
    for t, c in cards:
        fields = {"candidate": v, "lean_note": clip(f"Конвейер собрал поезд выпуска заранее: {v[:12]} — чистое слияние "
                                                    f"{', '.join(f'{i} ({cc[:7]})' for i, cc in ((x['id'], y) for x, y in cards))}; "
                                                    "общая быстрая проба, затем выпуск одним прогоном.", 320)}
        if pre_cmd:
            fields["precheck_candidate"] = v
        try:
            rec = board.write("task", t["id"], fields, t.get("version"))
        except LeanError as error:
            # A card left on its own version while a mate moved to V would let the mate ship V — carrying this card's
            # unprobed change. Every moved card goes back to its own version, and the set is refused.
            state.event("error", what="prebuild-train-write", task_id=t["id"], error=str(error))
            back_failed = []
            for mt, mc, mv in moved:
                try:
                    board.write("task", mt["id"], {"candidate": mc, "precheck_candidate": str(mt.get("precheck_candidate") or ""),
                                                   "lean_note": clip(f"Конвейер: поезд {v[:12]} не собран (запись {t['id']} отказала) — "
                                                                     f"карточка возвращена на свою версию {mc[:12]}.", 320)}, mv)
                except LeanError as error2:
                    back_failed.append(mt["id"])
                    state.event("error", what="prebuild-train-revert", task_id=mt["id"], error=str(error2))
                releases.pop(f"{mt['id']}:{v}", None)
            return refuse(f"запись карточки {t['id']} отказала ({clip(error, 80)})"
                          + (f"; не вернулись на свою версию: {', '.join(back_failed)}" if back_failed else ""))
        ver = (rec.get("record") or {}).get("version") if isinstance(rec, dict) else None
        moved.append((t, c, ver if ver is not None else (t.get("version") or 0) + 1))
        releases[f"{t['id']}:{v}"] = {"recombined": 1, "prebuilt": iso(), "from": c}
    state.data["prebuilt_train"] = {"version": v, "cards": ids, "at": iso(), "base": str((base or {}).get("version") or ""),
                                    "from": {t["id"]: c for t, c in cards}}
    # Assembled once per card set: a train that bounces back to the same versions goes the normal way next time.
    state.data.setdefault("prebuild_refused", {})[act["key"]] = f"поезд из этих версий уже собирался заранее ({v[:12]})"
    state.event("prebuild_train", candidate=v, cards=ids, ok=True, base=str((base or {}).get("version") or ""))
    return f"поезд собран заранее: {v[:12]} для {', '.join(ids)}"


def fast_reverify_fresh(cfg: Config, t: dict) -> list:
    """The probes a clean base advance still runs fresh: required ∩ probes.fast_reverify ([] = no fast path)."""
    if result_kind(cfg, t):
        return []
    fast = list(cfg.probes.get("fast_reverify") or [])
    return [k for k in required_for(cfg, t) if k in fast]


def _audit_brief(a: dict) -> dict:
    return {k: a.get(k) for k in ("id", "verdict", "candidate", "task_id", "updated_at", "title") if a.get(k) is not None}


def fast_reverify_retire(state: State, tid: str, cand: str, why: str) -> None:
    """Lean wiped the verdicts of ``tid:cand`` (criterion or news changed): the carried ones go too."""
    rec = (state.data.get("fast_reverify") or {}).get(tid)
    if isinstance(rec, dict) and rec.get("ok") and rec.get("to") == cand:
        rec.update(ok=False, why=why, retired_at=iso())
        state.event("fast_reverify", task_id=tid, candidate=cand, retired=why)


def fast_reverify_news(cfg: Config, t: dict) -> str:
    """The card's news as the probes judge it, without the candidate (news_fp of the card on no version): equal on P and
    on its rebuild N only when the news fields (and an after_release text file) did not change. "" when news is off."""
    return news_fp(cfg, {**t, "candidate": ""}) if news_on(cfg) else ""


def _train_version(state: State, tid: str, cand: str) -> bool:
    rel = (state.data.get("releases") or {}).get(f"{tid}:{cand}") if isinstance(state.data.get("releases"), dict) else None
    return isinstance(rel, dict) and bool(rel.get("recombined"))


def _live_pass(index: dict, brief: dict, kind: str) -> bool:
    """The remembered PASS ``brief`` is still the newest audit of ``kind`` on its own candidate on the board (not
    replaced by a FAIL, not gone): ``index`` = probes_index of the card, real audits only."""
    live = index.get(str(brief.get("candidate") or "").strip(), {}).get(kind)
    return isinstance(live, dict) and live.get("verdict") == "PASS" and brief.get("verdict") == "PASS" \
        and str(live.get("id") or "") == str(brief.get("id") or "") and live.get("updated_at") == brief.get("updated_at")


def _carry_refusal(cfg: Config, t: dict, seen: dict, index: dict, kinds: list) -> str:
    """Why the remembered all-PASS candidate ``seen`` (pass_seen) of card ``t`` cannot lend its PASS of ``kinds``
    to a new version ("" = it can): the criterion or the news changed since, or a PASS is no longer the newest audit
    of its kind on its own candidate (``index`` = every real verdict of the card by candidate)."""
    audits = seen.get("audits") if isinstance(seen.get("audits"), dict) else {}
    lost = [k for k in kinds if not _live_pass(index, audits.get(k) or {}, k)]
    if seen.get("crit") != strategy_crit(cfg, t):
        return "критерий изменился после PASS прежнего кандидата"
    if seen.get("news") is None or seen.get("news") != fast_reverify_news(cfg, t):
        return "новость изменилась после PASS прежнего кандидата (или не записана)"
    if lost:
        return "на прежнем кандидате нет действующего PASS " + ", ".join(lost)
    return ""


def fast_reverify_trains(cfg: Config, state: State, ready: list, base: str, index_all: dict) -> None:
    """assess() part before fast_reverify_refresh: decide once per train version V (ready cards a release train
    returned on V, releases[<id>:V]["recombined"]) whether the train path applies; writes state["fast_reverify"][<id>]
    for every card of the train (ok with the carried kinds, or the refusal) and the event fast_reverify_train. A card
    record already decided for V by the train path is kept; a refusal the base-advance path wrote before the release
    run's effect marked V as a train version is replaced (the train was not known yet)."""
    releases = state.data.get("releases") if isinstance(state.data.get("releases"), dict) else {}
    groups: dict = {}
    for t in ready:
        cand = str(t.get("candidate") or "").strip()
        rel = releases.get(f"{t['id']}:{cand}") if cand else None
        if isinstance(rel, dict) and rel.get("recombined"):
            groups.setdefault(cand, []).append(t)
    if not groups or TRAIN_FRESH not in (cfg.probes.get("fast_reverify") or []):
        return
    store = state.data.setdefault("fast_reverify", {})
    seen_all = state.data.get("pass_seen") if isinstance(state.data.get("pass_seen"), dict) else {}
    shared = tuple(cfg.probes.get("fast_reverify_shared") or ())
    for v, cards in groups.items():
        if any(isinstance(store.get(t["id"]), dict) and store[t["id"]].get("to") == v and store[t["id"]].get("train")
               for t in cards):
            continue  # decided for this version (a card joining later gets the base-advance refusal)
        if any(result_kind(cfg, t) or TRAIN_FRESH not in required_for(cfg, t) for t in cards):
            continue
        reqs = {t["id"]: required_for(cfg, t) for t in cards}
        have_v = {t["id"]: index_all.get(t["id"], {}).get(v, {}) for t in cards}
        if all(all(have_v[t["id"]].get(k, {}).get("verdict") == "PASS" for k in reqs[t["id"]]) for t in cards):
            continue  # already fully probed on V: nothing to carry
        why, olds = "", {}
        for t in cards:
            seen = seen_all.get(t["id"])
            if not isinstance(seen, dict) or not seen.get("candidate"):
                why = f"{t['id']}: нет кандидата со всеми PASS до поезда"
                break
            if same_version_key(seen["candidate"]) == same_version_key(v):
                why = f"{t['id']}: последний кандидат со всеми PASS — сама версия поезда"
                break
            refused = _carry_refusal(cfg, t, seen, index_all.get(t["id"], {}), reqs[t["id"]])
            if refused:
                why = f"{t['id']}: {refused}"
                break
            olds[t["id"]] = str(seen["candidate"])
        res: dict = {}
        if not why and not base:
            why = "рабочая версия неизвестна"
        if not why:
            res = fast_reverify_train_check(cfg.root, list(olds.values()), v, base, shared)
            why = res["why"]
        ok = bool(res.get("ok"))
        mates, at = sorted(t["id"] for t in cards), iso()
        for t in cards:
            seen = seen_all.get(t["id"]) if isinstance(seen_all.get(t["id"]), dict) else {}
            rec = {"from": str(seen.get("candidate") or ""), "to": v, "base": base, "crit": strategy_crit(cfg, t), "at": at,
                   "fresh": [TRAIN_FRESH], "carried": {}, "ok": ok, "why": why, "train": v, "mates": mates,
                   "common": list(res.get("common") or [])}
            if ok:
                old_sha = _git_commit(cfg.root, "", olds[t["id"]])[0]
                rec["cand_files"] = list((res.get("files") or {}).get(old_sha) or [])
                rec["cand_count"] = int((res.get("counts") or {}).get(old_sha) or 0)
                rec["carried"] = {k: dict(seen["audits"][k]) for k in reqs[t["id"]] if k != TRAIN_FRESH}
            store[t["id"]] = rec
        state.event("fast_reverify_train", candidate=v, cards=mates, base=base, ok=ok, why=why,
                    fresh=[TRAIN_FRESH] if ok else [], common=list(res.get("common") or [])[:FAST_REVERIFY_SHOW],
                    files={k[:7]: n for k, n in (res.get("counts") or {}).items()})


def fast_reverify_refresh(cfg: Config, state: State, t: dict, cand: str, base: str, have: dict,
                          index: dict | None = None) -> None:
    """assess() part for a ready card on candidate ``cand``: decide once per (last all-PASS candidate, new candidate)
    whether the clean base advance fast path applies (state["fast_reverify"][<id>]); retire a carry whose criterion
    changed or whose version a release train recombined. ``have`` = the real verdicts on ``cand``; ``index`` = every
    real verdict of the card by candidate (the remembered PASS must still stand there)."""
    tid = t["id"]
    store = state.data.setdefault("fast_reverify", {})
    rec = store.get(tid) if isinstance(store.get(tid), dict) else None
    crit = strategy_crit(cfg, t)
    if rec is not None and rec.get("to") == cand:
        if rec.get("ok") and rec.get("crit") != crit:
            fast_reverify_retire(state, tid, cand, "критерий изменился после переноса PASS")
        elif rec.get("ok") and _train_version(state, tid, cand) and not rec.get("train"):
            fast_reverify_retire(state, tid, cand, "версию собрал поезд выпуска")
        return
    seen = (state.data.get("pass_seen") or {}).get(tid)
    fresh = fast_reverify_fresh(cfg, t)
    if not fresh or not isinstance(seen, dict) or not seen.get("candidate") \
            or same_version_key(seen["candidate"]) == same_version_key(cand):
        return
    req = required_for(cfg, t)
    if all(have.get(k, {}).get("verdict") == "PASS" for k in req):
        return  # already fully probed on the new candidate: nothing to carry
    old = str(seen["candidate"])
    carry = [k for k in req if k not in fresh]
    audits = seen.get("audits") if isinstance(seen.get("audits"), dict) else {}
    new = {"from": old, "to": cand, "base": base, "crit": crit, "at": iso(), "fresh": fresh,
           "carried": {}, "ok": False}
    refused = _carry_refusal(cfg, t, seen, index or {}, carry)
    if refused:
        new["why"] = refused
    elif _train_version(state, tid, cand) or _train_version(state, tid, old):
        new["why"] = "версию собрал поезд выпуска (общая версия нескольких карточек)"
    elif not base:
        new["why"] = "рабочая версия неизвестна"
    else:
        res = fast_reverify_check(cfg.root, old, cand, base, tuple(cfg.probes.get("fast_reverify_shared") or ()))
        new.update({k: res[k] for k in ("why", "old_base", "base_files", "cand_files", "common", "base_count", "cand_count")})
        if res["ok"]:
            new.update(ok=True, carried={k: dict(audits[k]) for k in carry})
    store[tid] = new
    state.event("fast_reverify", task_id=tid, candidate=cand, from_candidate=old, base=base, ok=new["ok"], why=new["why"],
                fresh=fresh, carried=sorted(new["carried"]), base_files=new.get("base_count", 0),
                cand_files=new.get("cand_count", 0), common=new.get("common", [])[:FAST_REVERIFY_SHOW])


def fast_reverify_overlay(state: State | None, probes: dict) -> dict:
    """``probes`` (probes_index) with the carried PASS of every accepted fast path added under its new candidate; a real
    audit of the same kind on that candidate wins. Returns ``probes``."""
    store = (state.data.get("fast_reverify") if state is not None else None) or {}
    for tid, rec in store.items():
        if not (isinstance(rec, dict) and rec.get("ok") and rec.get("to") and isinstance(rec.get("carried"), dict)):
            continue
        slot = probes.setdefault(tid, {}).setdefault(rec["to"], {})
        for k, a in rec["carried"].items():
            if isinstance(a, dict) and a.get("verdict") == "PASS":
                slot.setdefault(k, {**a, "carried_from": rec.get("from")})
    return probes


def fast_reverify_note_pass(cfg: Config, state: State, t: dict, cand: str, have: dict) -> None:
    """Remember the card's last candidate with every required probe PASS (real or carried) and the criterion they
    judged: the source of a later fast path."""
    req = required_for(cfg, t)
    if result_kind(cfg, t) or not req or not all(have.get(k, {}).get("verdict") == "PASS" for k in req):
        return
    store = state.data.setdefault("pass_seen", {})
    crit, news = strategy_crit(cfg, t), fast_reverify_news(cfg, t)
    cur = store.get(t["id"]) if isinstance(store.get(t["id"]), dict) else {}
    if cur.get("candidate") == cand and cur.get("crit") == crit and cur.get("news") == news:
        return
    store[t["id"]] = {"candidate": cand, "crit": crit, "news": news, "at": iso(),
                      "audits": {k: _audit_brief(have[k]) for k in req}}


def fast_reverify_status(state: State | None) -> list:
    """lean-status lines of fast-path decisions of the last 24 h: why the fast path applied (both file lists) or not."""
    if state is None or not isinstance(state.data.get("fast_reverify"), dict):
        return []
    cutoff = now() - timedelta(hours=FAST_REVERIFY_STATUS_HOURS)
    out = []

    def files(names: list, count: int) -> str:
        shown = ", ".join(names[:FAST_REVERIFY_SHOW]) or "—"
        return f"({count}) {shown}" + (" …" if count > FAST_REVERIFY_SHOW else "")
    for tid, rec in sorted(state.data["fast_reverify"].items()):
        at = parse_ts(str((rec or {}).get("at") or "")) if isinstance(rec, dict) else None
        if not at or at < cutoff:
            continue
        head = f"{tid}: {same_version_key(rec.get('to') or '')} ← {same_version_key(rec.get('from') or '')}"
        if rec.get("train"):
            mates = ", ".join(m for m in rec.get("mates") or [] if m != tid) or "—"
            if rec.get("ok"):
                out.append(f"Быстрая перепроверка поезда: {head} (соседи: {mates}) — {rec.get('why')}; файлы карточки "
                           f"{files(rec.get('cand_files') or [], int(rec.get('cand_count') or 0))}; PASS перенесены: "
                           f"{', '.join(sorted(rec.get('carried') or {})) or '—'}; общая проба поезда: {', '.join(rec.get('fresh') or [])}")
            else:
                out.append(f"Полная перепроверка поезда: {head} (соседи: {mates}) — {clip(rec.get('why') or '?', 200)}"
                           + (" (перенос снят)" if rec.get("retired_at") else ""))
            continue
        if rec.get("ok"):
            out.append(f"Быстрая перепроверка: {head} — {rec.get('why')} {same_version_key(rec.get('base') or '')}; "
                       f"файлы рабочей версии {files(rec.get('base_files') or [], int(rec.get('base_count') or 0))}; "
                       f"файлы карточки {files(rec.get('cand_files') or [], int(rec.get('cand_count') or 0))}; "
                       f"PASS перенесены: {', '.join(sorted(rec.get('carried') or {})) or '—'}; свежая проба: {', '.join(rec.get('fresh') or [])}")
        else:
            out.append(f"Полная перепроверка: {head} — {clip(rec.get('why') or '?', 200)}"
                       + (" (перенос снят)" if rec.get("retired_at") else ""))
    return out


# ───────────────────────────── strategy filter ───────────────────────
# [strategy] (opt-in): the strategist checks work against the project's mission, vision and strategy twice — an open
# card is not dispatched until it carries strategy_verdict for its current criterion (strategy_crit = digest of the
# criterion fields; a changed criterion is checked again), and a change is not released until it carries
# strategy_release = ok for its candidate and news (strategy_release_candidate, strategy_release_fp). lean writes both
# verdicts from the strategist's JSON answer; the strategist itself never writes the board.
STRATEGY_STEMS = {"Миссия": ("мисси", "mission"), "Видение": ("видени", "vision"), "Стратегия": ("стратеги", "strateg")}


def strategy_on(cfg: Config) -> bool:
    return bool((cfg.strategy or {}).get("enabled"))


def strategy_sections(text: str) -> list[str]:
    """Sections of the strategy document that are missing: a Markdown heading naming Миссия / Видение / Стратегия
    (any case, any form of the word, the English names too)."""
    missing = []
    for name, stems in STRATEGY_STEMS.items():
        pat = re.compile(r"^[ \t]{0,3}#{1,6}[ \t]+[^\n]*?(?<!\w)(?:" + "|".join(stems) + r")", re.I | re.M)
        if not pat.search(text or ""):
            missing.append(name)
    return missing


def strategy_doc(cfg: Config) -> dict:
    """{"path", "text", "missing": [sections], "error"} of the strategy document. Never raises."""
    rel = str((cfg.strategy or {}).get("path") or "")
    out = {"path": rel, "text": "", "missing": [], "error": ""}
    if not rel:
        out["error"] = "strategy.path не задан"
        return out
    try:
        f = (cfg.root / rel).resolve()
        if not f.is_relative_to(cfg.root.resolve()):
            raise OSError("путь вне проекта")
        out["text"] = f.read_text(encoding="utf-8", errors="replace")
    except OSError as error:
        out["error"] = f"{rel} не читается: {type(error).__name__}: {clip(error, 120)}"
        return out
    if not out["text"].strip():
        out["error"] = f"{rel} пуст"
    out["missing"] = strategy_sections(out["text"])
    return out


def strategy_crit(cfg: Config, t: dict) -> str:
    """Digest of the card's criterion fields (the same projection the probes judge): strategy_crit of a verdict."""
    fields = cfg.raw["board"]["criterion_fields"]
    return sha(json.dumps([t.get(f) for f in fields], ensure_ascii=False, sort_keys=True, default=str))[:16]


def strategy_release_fp(cfg: Config, t: dict) -> str:
    """What the release verdict judged: the candidate and the news (news_fp covers both)."""
    return news_fp(cfg, t)[:16]


def strategy_owner(cfg: Config) -> str:
    names = list((cfg.decider or {}).get("owner_names") or [])
    return names[0] if names else "владелец"


def strategy_exempt(cfg: Config, t: dict, rec: dict | None = None) -> bool:
    """A card from an exempt source (strategy.exempt_sources) is not filtered. The source is the card's proposed_by,
    else the actor the line first saw on it (rec["strategy_source"], kept from the first observation): a later edit
    by an exempt person (a typo, an answer to a hold) or lean's own writes change the record actor, never the card's
    source — so they neither grant nor take away the exemption."""
    names = {x.casefold() for x in (cfg.strategy or {}).get("exempt_sources") or []}
    first = ""
    if isinstance(rec, dict):
        rec.pop("strategy_exempt", None)  # an older sticky flag from the last writer: not the card's source
        rec.setdefault("strategy_source", str(t.get("actor") or "").strip())
        first = str(rec.get("strategy_source") or "")
    source = str(t.get("proposed_by") or "").strip() or first
    if source.casefold() in {rnd_actor(cfg).casefold(), kaizen_actor(cfg).casefold()}:
        return False  # R&D and loss-analysis proposals always go through the strategist, whatever exempt_sources lists
    return bool(names) and source.casefold() in names


def strategy_input_state(cfg: Config, t: dict, rec: dict | None = None) -> str:
    """Input gate of one open card: "exempt", "pass" (accepted for the current criterion), "reopened" (rejected for
    this criterion, then a person took it out of «Отложено»: their decision) or "need" (no verdict for this criterion)."""
    if strategy_exempt(cfg, t, rec):
        return "exempt"
    verdict = str(t.get("strategy_verdict") or "").strip().lower()
    if verdict == "accept" and not str(t.get("strategy_crit") or "").strip():
        return "pass"  # accepted by a person (lean always writes a verdict with its strategy_crit)
    if str(t.get("strategy_crit") or "") != strategy_crit(cfg, t):
        return "need"
    if verdict == "accept":
        return "pass"
    if verdict == "reject":
        return "reopened"
    return "need"


def strategy_release_state(cfg: Config, t: dict, cand: str, rec: dict | None = None) -> str:
    """Output gate of one checked change: "exempt", "pass" (ok for this candidate and news), "block" (stopped for this
    candidate and news: the owner decides) or "need"."""
    if strategy_exempt(cfg, t, rec):
        return "exempt"
    bound = norm_candidate(str(t.get("strategy_release_candidate") or "")) == norm_candidate(cand)
    fp = str(t.get("strategy_release_fp") or "").strip()
    same = bound and fp == strategy_release_fp(cfg, t)
    verdict = str(t.get("strategy_release") or "").strip().lower()
    if verdict == "ok" and bound and (same or not fp):
        return "pass"  # ok without lean's fingerprint: a person let this version out (lean always writes the fingerprint)
    if same and verdict == "block":
        return "block"
    return "need"


def strategy_rejected(t: dict) -> bool:
    """Closed by the strategist's reject (done + strategy_verdict reject, no release proof): not a release anywhere."""
    return isinstance(t, dict) and t.get("status") == "done" and str(t.get("strategy_verdict") or "").strip().lower() == "reject" \
        and not any(str(t.get(k) or "").strip() for k in ("released_at", *RELEASE_PROOF_FIELDS))


RETURNS_HARD_CAP_FACTOR = 3  # returns of one card across all its criterion versions: RETURNS_HARD_CAP_FACTOR × max_returns
RETURN_LEDGER = ("returns", "returns_total", "returns_crit", "rework_crit", "slice")  # kept when a dispatch rewrites the record


def returns_cap(cfg: Config) -> int:
    """Hard cap on a card's returns across criterion versions: a person flipping the criterion back and forth never
    buys an endless loop of fresh budgets."""
    return RETURNS_HARD_CAP_FACTOR * max(1, int(cfg.limits["max_returns"]))


def return_ledger(state: State, tid: str) -> dict:
    """The return counters of a card's dispatch record (carried over when a dispatch rewrites the record)."""
    d = state.data["dispatched"].get(tid)
    return {k: d[k] for k in RETURN_LEDGER if isinstance(d, dict) and k in d}


def _legacy_crit(cfg: Config, state: State, t: dict, prefixes: tuple) -> str:
    """Criterion a counter without its digest (written before counting per criterion) belongs to: the current one,
    unless lean's strategist rewrote the criterion (strategy_rewritten_from, strategy_at) after every recorded return
    of this card — then the counter belongs to the old criterion ("legacy")."""
    cur = strategy_crit(cfg, t)
    at = parse_ts(t.get("strategy_at")) if str(t.get("strategy_rewritten_from") or "").strip() else None
    if at is None:
        return cur
    stamps = [parse_ts(v) for k, v in state.data["returns"].items() if str(k).startswith(prefixes)]
    return "legacy" if stamps and all(x is not None and x < at for x in stamps) else cur


def card_returns(cfg: Config, state: State, t: dict) -> tuple:
    """(returns under the card's current criterion, returns across all its criterion versions, current digest).
    The budget limits.max_returns (probe FAILs, strategist rework) counts per criterion version (strategy_crit): a
    rewritten criterion is new work and starts from zero; the total is bounded by returns_cap."""
    tid = t["id"]
    d = state.data["dispatched"].get(tid)
    cur = strategy_crit(cfg, t)
    if not isinstance(d, dict):
        return 0, 0, cur
    n = int(d.get("returns", 0) or 0)
    total = max(n, int(d.get("returns_total", n) or 0))
    crit = d.get("returns_crit") or (_legacy_crit(cfg, state, t, (f"{tid}:", f"strategy-rework:{tid}:")) if n else cur)
    return (n if crit == cur else 0), total, cur


def judged_rec(state: State, tid: str, aid: str) -> dict | None:
    """{crit, at[, reprobed]} of FAIL audit ``aid`` that a return (or the return cap) of card ``tid`` already handled:
    the criterion digest it judged and the audit's time (state judged_crit); for a return recorded before judged_crit,
    the dispatch record of the card's last return (returned = aid, returns_crit, at). None = not handled."""
    rec = (state.data.get("judged_crit") or {}).get(f"{tid}:{aid}")
    if isinstance(rec, dict) and str(rec.get("crit") or "").strip():
        return rec
    d = state.data["dispatched"].get(tid)
    if isinstance(d, dict) and aid and str(d.get("returned") or "") == aid and str(d.get("returns_crit") or "").strip():
        return {"crit": str(d["returns_crit"]), "at": d.get("at")}
    return None


def judged_fail(cfg: Config, state: State, t: dict, a: dict) -> str:
    """How a FAIL audit ``a`` already handled by a return / return cap of card ``t`` relates to the card's CURRENT
    criterion: "" = nothing recorded, or the criterion is the one it judged (the ordinary rules apply: same-candidate
    hold, return cap); "stale" = this very verdict judged an older criterion version (the lead narrowed or rewrote it
    after the FAIL): it judges nothing now — no same-candidate hold, no return, no cap; the candidate is re-probed;
    "fresh" = the probe rewrote the same (deterministic) audit id after that return, under the newer criterion: a new
    verdict, judged like a first FAIL."""
    rec = judged_rec(state, t["id"], str(a.get("id") or ""))
    if rec is None or str(rec["crit"]) == strategy_crit(cfg, t):
        return ""
    at, judged_at = parse_ts(a.get("updated_at")), parse_ts(rec.get("at"))
    return "fresh" if at and judged_at and at > judged_at else "stale"


def judged_record(cfg: Config, state: State, t: dict, aid: str, audit_at: Any) -> None:
    """Remember the criterion a handled FAIL ``aid`` judged (the card's criterion at the return or the cap)."""
    if not aid:
        return
    store = state.data.get("judged_crit") if isinstance(state.data.get("judged_crit"), dict) else {}
    state.data["judged_crit"] = store
    store[f"{t['id']}:{aid}"] = {"crit": strategy_crit(cfg, t), "at": str(audit_at or "") or iso()}


BEYOND_FIELD = "beyond_criterion"  # probe audit field: findings outside the card's criterion, proposed as new cards
BEYOND_PER_AUDIT = 3                # cards lean files from one audit at most
BEYOND_PER_CARD = 6                 # ... and from all audits of one card (each round brings a new audit id)


def beyond_norm(title: Any) -> str:
    """Dedupe key of a proposed card title: case, ё, dashes and minus signs, punctuation and spacing do not count."""
    s = collapse(title).casefold().replace("ё", "е")
    s = re.sub(r"[‐-―−\-]+", "-", s)
    return re.sub(r"[^\w\-]+", " ", s).strip()


def beyond_props(a: dict) -> list:
    """[{title, criterion, found}] of a probe audit's beyond_criterion field (a list of dicts, or of strings
    "title — criterion"), cleaned and clipped; malformed items are dropped, never guessed."""
    raw = a.get(BEYOND_FIELD)
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = [x for x in raw.splitlines() if x.strip()]
    out = []
    for x in raw if isinstance(raw, list) else []:
        if isinstance(x, str):
            parts = re.split(r"\s+[—–-]\s+|:\s+", x.strip(), maxsplit=1)
            x = {"title": parts[0], "criterion": parts[1] if len(parts) > 1 else ""}
        if not isinstance(x, dict):
            continue
        title, crit = clip(collapse(x.get("title")), 140), clip(collapse(x.get("criterion")), 320)
        if not title or not crit or not beyond_norm(title):
            continue
        out.append({"title": title, "criterion": crit, "found": clip(collapse(x.get("found") or x.get("result")), 300)})
    return out


def beyond_card_id(tid: str, norm: str) -> str:
    return f"{tid[:96 - 13]}-beyond-{sha(norm)[:6]}"


def beyond_card_fields(cfg: Config, t: dict, aid: str, p: dict) -> dict:
    """Fields of the open P1 card lean files for a finding a probe of card ``t`` recorded outside its criterion: a
    remainder of ``t`` (sliced_from, after = t: it waits for t's release), marked beyond_from = the audit."""
    fields = {"title": p["title"], "status": "open", "priority": "P1", "criterion": p["criterion"],
              "sliced_from": str(t["id"]), "after": str(t["id"]), "beyond_from": aid, "tags": ["вне критерия"],
              "proposed_by": cfg.actor + "-probe", "proposed_at": iso(),
              "lean_note": clip(f"Конвейер: проба {aid} нашла это вне критерия карточки {t['id']}"
                                + (f": {p['found']}" if p.get("found") else "") + f". Карточка {t['id']} за это не возвращалась.", 320)}
    for name in cfg.raw.get("board", {}).get("criterion_fields") or []:
        if isinstance(name, str) and name and name not in fields:
            fields[name] = p["criterion"]
    if str(t.get("workstream") or "").strip():
        fields["workstream"] = str(t["workstream"])
    return fields


def beyond_actions(cfg: Config, state: State, data: dict, audits: list, by_id: dict, seen: dict) -> tuple:
    """(actions, violations): one beyond_card action per finding a probe recorded outside its card's criterion
    (beyond_criterion) that no card covers yet — deduped per card by normalized title (state beyond, and the board's
    cards sliced_from the card), at most BEYOND_PER_AUDIT per audit and BEYOND_PER_CARD per card. A card lean filed
    from such a finding (beyond_from) never files more: its own findings are a violation line for the owner."""
    store = state.data.get("beyond") if isinstance(state.data.get("beyond"), dict) else {}
    state.data["beyond"] = store
    for gone in [k for k in store if k not in by_id]:
        store.pop(gone, None)
    children: dict = {}
    from_audit: dict = {}  # audit id -> cards already filed from it (board), for the per-audit cap after a lost state
    for e in data.get("tasks", []):
        if isinstance(e, dict) and str(e.get("sliced_from") or "").strip():
            children.setdefault(str(e["sliced_from"]).strip(), set()).add(beyond_norm(e.get("title")))
            if str(e.get("beyond_from") or "").strip():
                from_audit.setdefault(str(e["beyond_from"]).strip(), set()).add(beyond_norm(e.get("title")))
    actions, violations, planned = [], [], {}
    for a in audits:
        aid = str(a.get("id") or "")
        t = by_id.get(a.get("task_id") or "")
        if not t or not aid.startswith("probe-"):
            continue
        props = beyond_props(a)
        if not props:
            continue
        first_seen, audit_at = parse_ts((seen.get(t["id"]) or {}).get("first_seen")), parse_ts(a.get("updated_at"))
        if first_seen and audit_at and audit_at < first_seen:
            continue  # pre-conveyor audit: history
        if str(t.get("beyond_from") or "").strip():
            violations.append(f"{t['id']}: проба {aid} записала находки вне критерия на карточке-остатке — дальше не нарезаю: "
                              + clip("; ".join(p["title"] for p in props), 200))
            continue
        mine = store.setdefault(t["id"], {})
        have = set(mine) | children.get(t["id"], set()) | planned.setdefault(t["id"], set())
        made = len({n for n, r in mine.items() if isinstance(r, dict) and r.get("audit") == aid} | from_audit.get(aid, set()))
        for p in props:
            n = beyond_norm(p["title"])
            if n in have:
                continue
            if made >= BEYOND_PER_AUDIT:
                violations.append(f"{t['id']}: проба {aid} записала больше {BEYOND_PER_AUDIT} находок вне критерия — "
                                  f"не заведено: {clip(p['title'], 80)}")
                continue
            if len(mine) + len(planned[t["id"]]) >= BEYOND_PER_CARD:
                violations.append(f"{t['id']}: находка вне критерия «{clip(p['title'], 80)}» не заведена — предел "
                                  f"{BEYOND_PER_CARD} карточек на карточку")
                continue
            have.add(n)
            planned[t["id"]].add(n)
            made += 1
            actions.append({"type": "beyond_card", "task_id": t["id"], "audit_id": aid, "card": beyond_card_id(t["id"], n),
                            "norm": n, "fields": beyond_card_fields(cfg, t, aid, p),
                            "why": f"проба {aid} нашла вне критерия: «{clip(p['title'], 80)}» — новая карточка P1 после {t['id']}"})
    return actions, violations


def count_return(cfg: Config, state: State, t: dict, rec: dict) -> dict:
    """Store the card's new dispatch record `rec` with one more return under its current criterion."""
    n, total, cur = card_returns(cfg, state, t)
    rec = {**return_ledger(state, t["id"]), **rec, "returns": n + 1, "returns_total": total + 1, "returns_crit": cur}
    state.data["dispatched"][t["id"]] = rec
    if kaizen_on(cfg) and total + 1 >= int(cfg.kaizen["returns_threshold"]):
        kaizen_incident(cfg, state, "returns", t["id"], crit=cur, returns=total + 1, why=str(rec.get("returned") or ""))
    return rec


SLICE_AFTER_RETURNS = 1  # a FAIL on a criterion version that already had this many returns offers the executor a slice


def slice_next(t: dict, audit: dict) -> str:
    """`next` of a repeated return under the same criterion (fits the board's 320-character field): slice the card
    instead of retrying the whole criterion."""
    # Exclusions first: probes read a criterion from its start, so what this card no longer checks leads it.
    head = ("Повторный FAIL. Часть доказана — нарежь: первая строка критерия «НЕ ПРОВЕРЯТЬ здесь (карточка <id остатка>): …» "
            "(пробы читают с начала); остаток: open, sliced_from = этот id, если проверка после выпуска — after с тем же id; без остатка "
            "критерий вернётся. Иначе: ")
    return clip(head + str(audit.get("next") or "см. аудит"), 320)


def slice_reverts(cfg: Config, state: State, data: dict, tasks: list) -> list:
    """Cards offered a slice (dispatched[id]["slice"] = {crit, fields}) whose criterion changed while no board card
    carries sliced_from = id: the narrowing dropped work silently — restore the criterion (action slice_revert). A
    remainder card closes the record (the slice stands); a card that left work drops it."""
    out = []
    # any status: a done rest counts; a card lean filed from a probe's finding outside the criterion (beyond_from) is
    # not a remainder of the narrowing
    rest_of = {str(e.get("sliced_from") or "").strip() for e in data.get("tasks", []) if not str(e.get("beyond_from") or "").strip()}
    for t in tasks:
        d = state.data["dispatched"].get(t["id"])
        rec = d.get("slice") if isinstance(d, dict) else None
        if not isinstance(rec, dict):
            continue
        if t["id"] in rest_of or t.get("status") not in {"in_progress", "ready"}:
            d.pop("slice", None)
            continue
        if strategy_crit(cfg, t) == rec.get("crit"):
            continue
        out.append({"type": "slice_revert", "task_id": t["id"], "fields": dict(rec.get("fields") or {}),
                    "why": "критерий сужен без карточки-остатка (sliced_from): возвращаю прежний"})
    return out


def shared_recombined(rel: Any) -> bool:
    """A release record of a card a release train returned on a combined version (rel["recombined"]) that is still shared
    with its mates. Once every mate has left that version (released or ready elsewhere, back in work) and none of their
    changes on it is unverified and outside production, assess() marks it rel["unshared"] ({at, why}): the card is a
    normal single card again. The recombined count stays (it bounds RELEASE_RECOMBINE_LIMIT and blocks adopt_release)."""
    return isinstance(rel, dict) and bool(rel.get("recombined")) and not rel.get("unshared")


def strategy_rework_due(cfg: Config, state: State, tid: str, cand: str = "", t: dict | None = None) -> bool:
    """A strategist block returns the card to work instead of the owner once per card and criterion version: no
    earlier rework under this criterion (state["returns"] strategy-rework:<id>:<candidate>, dispatched rework_crit)
    and returns left under this criterion (limits.max_returns, shared with probe FAILs) and across all criteria
    (returns_cap). Never for a card a release train returned on a combined version (releases[<id>:<cand>]["recombined"]):
    that version carries its mates' changes too, a rework would leave them waiting on a version nobody can ship — the
    owner decides (shared_recombined: a version no mate shares any more is a normal card's)."""
    rel = (state.data.get("releases") or {}).get(f"{tid}:{cand}") if cand else None
    if shared_recombined(rel):
        return False
    d = state.data["dispatched"].get(tid) if isinstance(state.data["dispatched"].get(tid), dict) else {}
    reworked = any(str(k).startswith(f"strategy-rework:{tid}:") for k in state.data["returns"])
    if not isinstance(t, dict):  # no card at hand: the raw counters, any earlier rework counts
        n = int(d.get("returns", 0) or 0)
        total = max(n, int(d.get("returns_total", n) or 0))
        return not reworked and n < int(cfg.limits["max_returns"]) and total < returns_cap(cfg)
    n, total, cur = card_returns(cfg, state, t)
    if reworked and (d.get("rework_crit") or _legacy_crit(cfg, state, t, (f"strategy-rework:{tid}:",))) == cur:
        return False
    return n < int(cfg.limits["max_returns"]) and total < returns_cap(cfg)


NEWS_REWORK_LIMIT = 2  # news-only strategist blocks returned to work per card and criterion version (not limits.max_returns)


# A strategist block whose why says the candidate was built on an older production base: it reverts or drops what is
# already released, differs from the current base, or was assembled before a release. Mechanical, not a strategy
# question: a rebuild on the current base (block_scope "base", or this text when the field is absent or another scope).
STRATEGY_BASE_RE = re.compile(
    r"(?:откат\w*|убира\w*|убер\w*|удаля\w*|удал[ёе]н\w*|теря\w*|потер\w*|выбрасыва\w*|затира\w*|стира\w*)"
    r"[^.;]{0,80}?(?:уже\s+)?выпущ\w*"
    r"|откатыва\w*|откатит\w*"
    r"|расход\w*\s+с\s+(?:рабоч\w+\s+|текущ\w+\s+|указанн\w+\s+|продакшн\w*\s+|последн\w+\s+)?(?:баз\w*|основ\w*|продакшн\w*|рабоч\w+\s+верси\w*)"
    r"|собран\w*\s+(?:до\s+(?:выпуск|публикац|релиз|текущ|последн|базов|рабоч)|(?:от|из|поверх)\s+[0-9a-f]{7,40}\b"
    r"|на\s+(?:старой|прежней|устаревшей|предыдущей)\s+(?:баз|основ|верси))"
    r"|(?:старой|устаревшей|отстающей)\s+(?:баз|основ)\w*"
    r"|не\s+содержит\s+(?:изменени\w+\s+|коммит\w*\s+)?(?:рабоч\w*|выпущ\w*|текущ\w*|[0-9a-f]{7,40}\b)"
    r"|относительно\s+(?:указанн\w+\s+|рабоч\w+\s+|текущ\w+\s+)?(?:баз\w*\s+|основ\w*\s+|верси\w*\s+)?(?:[0-9a-f]{7,40}\s+)?"
    r"[^.;]{0,40}?(?:убира|убер|теря|потер|откат|удаля|возвраща)"
    r"|(?:при\s+замене\s+основы|переход\w*\s+с)\s+[0-9a-f]{7,40}\b"
    r"|(?:перенес|пересобер|собер|перестро)\w*\s+[^.;]{0,60}?(?:на|поверх|от)\s+(?:актуальн|текущ|рабоч|последн|свеж)\w*\s+"
    r"(?:рабоч\w+\s+)?(?:основ|баз|верси)"
    r"|(?:перенес|пересобер)\w*\s+[^.;]{0,60}?(?:на|поверх)\s+[0-9a-f]{7,40}\b"
    r"|(?:убира|убер|теря|потер|удаля|откат)\w*[^.;]{0,80}?\bиз\s+[0-9a-f]{7,40}\b"
    r"|\brevert\w*\b|\b(?:older|stale|outdated)\s+base\b|\bbehind\s+(?:production|the\s+base)\b",
    re.IGNORECASE)
# Weaker words (the candidate removes or loses something): a base drift only when git proves the candidate lacks the base.
STRATEGY_BASE_WEAK_RE = re.compile(r"убира\w*|убер[её]т\w*|удаля\w*|теря\w*|потеря\w*|\bdrops?\b|\bremoves?\b", re.IGNORECASE)
STRATEGY_REBASE_LIMIT = RELEASE_RECOMBINE_LIMIT  # rebase returns per card and base (note_rebase), then the owner


def block_scope(v: Any) -> str:
    """Scope of a strategist release block: "base" (the candidate is built on an older production base — reverts or
    drops released work: block_scope "base" or its why matches STRATEGY_BASE_RE), "news" (the change is approved, only
    the news text is off) or "change" (default: the result itself goes against the strategy, or the scope is missing or
    unknown)."""
    raw = str((v or {}).get("block_scope") or "").strip().lower() if isinstance(v, dict) else ""
    if raw == "base" or (isinstance(v, dict) and STRATEGY_BASE_RE.search(collapse(v.get("why")))):
        return "base"
    return "news" if raw == "news" else "change"


def strategy_base_drift(cfg: Config, v: Any, cand: str, base: dict | None) -> bool:
    """A block the line rebuilds on the current base instead of asking the owner: a "base" block (block_scope) unless
    git proves the candidate already contains the production version and every pending advance (then a rebase changes
    nothing and the objection is the strategist's own: the change or news path); or a why with only weaker removal
    words (STRATEGY_BASE_WEAK_RE) when git proves the candidate lacks the production version."""
    bver = str((base or {}).get("version") or "").strip()
    has = git_descends(cfg.root, bver, cand) if bver else None
    if block_scope(v) == "base":
        return not (has is True and not missing_advances(cfg, cand, base))
    return has is False and isinstance(v, dict) and bool(STRATEGY_BASE_WEAK_RE.search(collapse(v.get("why"))))


def strategy_objection(why: Any) -> str:
    """A strategist's why normalised for the "same objection again" check (case, spaces, end punctuation)."""
    return collapse(why).strip().rstrip(".!;: ").lower()


def news_reworks_used(state: State, tid: str, crit: str) -> int:
    """News-only reworks of the card under criterion digest ``crit`` (state["news_reworks"][<id>:<crit>])."""
    nr = state.data.get("news_reworks") if isinstance(state.data.get("news_reworks"), dict) else {}
    try:
        return max(0, int(nr.get(f"{tid}:{crit}", 0) or 0))
    except (TypeError, ValueError):
        return 0


def news_rework_due(state: State, tid: str, crit: str) -> bool:
    """A news-scoped block returns the card to fix its news while fewer than NEWS_REWORK_LIMIT such returns were made
    under this criterion; it never spends the defect budget (limits.max_returns). Exhausted — the owner decides."""
    return news_reworks_used(state, tid, crit) < NEWS_REWORK_LIMIT


def strategy_rework_section(t: dict) -> str:
    """Executor brief section of a card the strategist sent back: its why is the rework instruction ("" otherwise)."""
    if str(t.get("strategy_release") or "").strip().lower() != "block":
        return ""
    cand = str(t.get("strategy_release_candidate") or "").strip()
    why = clip(collapse(t.get("strategy_release_why")) or "противоречит стратегии", 320)
    if str(t.get("strategy_release_scope") or "").strip().lower() == "base":
        return (f"## Пересборка на текущей рабочей основе\nСтратег остановил выпуск {cand or 'прошлой версии'}: {why}\n"
                "Причина механическая: версия собрана на старой основе и откатывает или теряет уже выпущенное. Это и есть "
                "задание, не вопрос владельцу:\n"
                "1. Влей текущую рабочую основу (строка «рабочая версия» выше и next карточки) одним git merge в прежнюю "
                "версию, без cherry-pick и без переписывания чужих изменений.\n"
                "2. Сохрани всё выпущенное: поведение других карточек и записи ленты новостей остаются как в основе; конфликт "
                "решай в пользу основы плюс изменение этой карточки.\n"
                "3. Проверь, что ничего выпущенного не откатано: git diff <основа>..<новая версия> содержит только изменение "
                "этой карточки (ни удалённых записей ленты, ни возвращённого старого кода); вывод сохрани в evidence.\n"
                "4. Собери новую версию (новый candidate) и верни карточку в ready — пробы и стратег проверят её заново.\n\n")
    if str(t.get("strategy_release_scope") or "").strip().lower() == "news":
        return (f"## Исправление новости по стратегии\nСтратег допустил само изменение версии {cand or 'прошлой версии'}, "
                f"но остановил выпуск из-за новости: {why}\n"
                "Это и есть задание: перепиши заголовок и текст новости так, чтобы они соответствовали миссии, видению и "
                "стратегии проекта и были понятны пользователю. Итог и код не меняй без нужды: если версия та же — тот же "
                "candidate; верни карточку в ready. Повторная остановка с той же новостью уйдёт владельцу.\n\n")
    return (f"## Доработка по стратегии\nСтратег остановил выпуск {cand or 'прошлой версии'}: {why}\n"
            "Это и есть задание доработки: исправь итог и (или) новость так, чтобы они соответствовали миссии, видению и "
            "стратегии проекта, собери новую версию (новый candidate) и верни карточку в ready. Повторная остановка стратегом "
            "уйдёт владельцу.\n\n")


def strategy_counts(state: State, now_: datetime) -> dict:
    """{reject, rewrite, block, rework} in the last 24 h from state["strategy_log"]."""
    log = state.data.get("strategy_log") if isinstance(state.data.get("strategy_log"), list) else []
    out = {"reject": 0, "rewrite": 0, "block": 0, "rework": 0}
    for e in log:
        at = parse_ts(e.get("at")) if isinstance(e, dict) else None
        if at is not None and now_ - at <= timedelta(hours=24) and e.get("what") in out:
            out[e["what"]] += 1
    return out


# ───────────────────────────── kinds of work ─────────────────────────
# A card's kind decides its route up front. change (the default when the field is absent): work → probes → release →
# news. check (verification, rehearsal, measurement), doc (document, research, spec), ops (an operation on
# infrastructure or data done by the project's procedure): work → one independent verification of the result
# (probe "result") → done with result + evidence; never released, no news, not a release in the pace.
KIND_FIELD_DEFAULT = "work_kind"
KIND_FIELD_RESERVED = {"id", "title", "status", "priority", "version", "candidate", "result", "evidence", "next", "blocker",
                       "blocker_owner", "owner", "due", "lead", "actor", "updated_at", "release_skip", "kind"}
WORK_KINDS = ("change", "check", "doc", "ops")
WORK_KIND_ALIASES = {"change": "change", "изменение": "change", "check": "check", "проверка": "check",
                     "doc": "doc", "документ": "doc", "ops": "ops", "операция": "ops"}
WORK_KIND_LABEL = {"change": "изменение", "check": "проверка", "doc": "документ", "ops": "операция"}
RESULT_PROBE = "result"
PROBE_KINDS = ("ui", "api", RESULT_PROBE)


def kind_field(cfg: Config) -> str:
    return str((cfg.raw.get("board") or {}).get("kind_field") or KIND_FIELD_DEFAULT)


def work_kind_raw(cfg: Config, t: dict) -> tuple[str, str]:
    """(normalised kind, unknown raw value). Absent / empty = "change"; an unknown value is "change" too (no guessing),
    returned as the second item so the line can report it. Never raises."""
    value = t.get(kind_field(cfg)) if isinstance(t, dict) else None
    text = collapse(value).strip().casefold() if value not in (None, "", []) else ""
    if not text:
        return "change", ""
    kind = WORK_KIND_ALIASES.get(text)
    return (kind, "") if kind else ("change", clip(collapse(value), 40))


def work_kind(cfg: Config, t: dict) -> str:
    return work_kind_raw(cfg, t)[0]


def result_kind(cfg: Config, t: dict) -> bool:
    """A check / doc / ops card: closed by one independent verification of its result, never released. A news card
    (news_for) always delivers news to users, so it is a change whatever its kind field says."""
    return isinstance(t, dict) and work_kind(cfg, t) != "change" and not str(t.get("news_for") or "").strip()


def kind_conflict(t: dict, have: dict) -> str:
    """Why a check / doc / ops card on this result id cannot be closed by its kind ("" = no conflict): it declares a
    user-visible change (news_title), or the UI/API product probes already ran on this same version (it went the
    change route: switching the kind after them would bypass their FAIL or the release)."""
    reasons = []
    if str(t.get("news_title") or "").strip():
        reasons.append("у карточки news_title — это изменение для пользователей")
    product = sorted(k for k in (have or {}) if k != RESULT_PROBE)
    if product:
        verdicts = ", ".join(f"{k} {str((have[k] or {}).get('verdict') or '?')}" for k in product)
        reasons.append(f"на этой версии уже были пробы продукта ({verdicts})")
    return "; ".join(reasons)


# Already passing on the base (executor step 1c): the card's own words that the criterion holds on production with no
# change. Only the executor's result / lean_note count — the phrase step 1c mandates, or its close variants.
ALREADY_PASSES_RE = re.compile(r"уже\s+(?:проходит|выполняется|выполнен\w*|соблюда\w*)\b.{0,60}?основ"
                               r"|already\s+pass\w*.{0,40}?\bbase\b", re.IGNORECASE | re.DOTALL)
# An objection about the work kind only: the result probe's step 1a («это изменение (work_kind=change)») or an executor
# hold asking for the change route / a reproducible defect / a classification decision.
KIND_DISPUTE_RE = re.compile(r"это\s+изменение|\b\w*kind\w*\s*[=:]\s*[\"«]?\s*change|вид\w*\s+работы|классификац\w*"
                             r"|воспроизводим\w*\s+(?:дефект|ошибк\w*|сбо\w*)", re.IGNORECASE)
# Anything that says the behaviour on the base is wrong, or that product code was changed for the result: a real FAIL.
BEHAVIOUR_FAIL_RE = re.compile(
    r"\bне\s+(?:проходит|выполня\w*|выполнен\w*|работает|совпада\w*|отобража\w*|сохраня\w*|открыва\w*|считает\w*|"
    r"находит\w*|показыва\w*|возвраща\w*|соответствует\s+критери\w*|доказан\w*|подтвержд\w*|найден\w*|обнаружен\w*|"
    r"проверен\w*|получен\w*|загружа\w*|загружен\w*|сход\w*|прош\w*)"
    r"|нет\s+(?:доказательств|подтвержден|замер|данных|файл)|отсутству\w*|пуст\w*|не\s+хватает"
    r"|mismatch|\berror\b|\w+error\b|\bwrong\b|incorrect|\bfailed\b|\bfailure\b|does\s*n[o']t|\bnot\s+(?:pass|match|found|"
    r"work|hold|met)|missing|expected.{0,40}?\bgot\b"
    r"|расхожд\w*|ошибк\w*(?!\s+(?:классификац|вида))|неверн\w*|неправильн\w*|сломан\w*|регресс\w*|ожида\w*.{0,40}?получ\w*"
    r"|exit\s*(?:code\s*)?[=:]?\s*[1-9]|\bhttp\s*[45]\d\d\b|\b5\d\d\b|traceback|exception"
    r"|измен[её]н\w*\s+(?:код|файл)|правк\w*\s+кода|git\s+diff\s+\S*\s*(?:не\s+пуст|показ)", re.IGNORECASE)
ALREADY_PASSING_SKIP = "критерий уже выполняется на рабочей основе"


def kind_dispute_only(text: Any) -> bool:
    """The objection is about the work kind and nothing else: a dispute marker and no behavioural / code-change one."""
    s = collapse(text)
    return bool(KIND_DISPUTE_RE.search(s)) and not BEHAVIOUR_FAIL_RE.search(s)


def already_passing_close(cfg: Config, t: dict, audits: list, have: dict, hold_text: str = "") -> str:
    """Why a check card that proved its criterion already holds on the base may close done without the owner ("" = it
    may not). Every condition is explicit: kind check (no news_title / news_for, no product probes on its version), the
    base verification in result or lean_note, evidence, and every objection a work-kind dispute — each FAIL audit on its
    candidate or base (ui/api FAILs are behavioural by definition) and, for a hold, the executor's blocker. At least one
    independent result-probe FAIL on that version must exist (a hold alone never closes); an inconclusive probe (НЕ ПРОВЕРЕНО) on that version keeps the card where it is."""
    if not isinstance(t, dict) or work_kind(cfg, t) != "check" or not result_kind(cfg, t) or kind_conflict(t, have):
        return ""
    if not any(ALREADY_PASSES_RE.search(collapse(t.get(k))) for k in ("result", "lean_note")):
        return ""
    evid = t.get("evidence")
    if not (any(str(x).strip() for x in evid) if isinstance(evid, list) else bool(str(evid or "").strip())):
        return ""
    versions = {str(t.get(k) or "").strip() for k in ("candidate", "base")} - {""}
    if not versions:
        return ""
    objections = []
    for a in audits:
        if not isinstance(a, dict) or a.get("task_id") != t["id"] or str(a.get("candidate") or "").strip() not in versions:
            continue
        verdict = str(a.get("verdict") or "").strip().upper()
        if verdict == "PASS":
            continue
        aid = str(a.get("id") or "")
        probe = str(a.get("probe") or (aid.split("-", 2)[1] if aid.startswith("probe-") else "")).strip()
        if verdict != "FAIL" or probe != RESULT_PROBE \
                or not kind_dispute_only(" ".join(collapse(a.get(k)) for k in ("result", "next"))):
            return ""
        objections.append(aid or "аудит")
    if not objections:
        return ""  # an independent probe must have looked at this version: the executor's own words never close a card
    if hold_text:
        if not kind_dispute_only(hold_text) and not (collapse(hold_text).startswith("Конвейер:") and objections):
            return ""  # the executor's own hold disputes something else; lean's own hold counts only with the FAIL
        objections.append("hold исполнителя" if not collapse(hold_text).startswith("Конвейер:") else "hold конвейера")
    return "критерий уже выполняется на рабочей основе (вид работы check, доказательства есть); единственное возражение — " \
           f"о виде работы ({', '.join(objections[:3])})"


def required_for(cfg: Config, t: dict) -> list:
    """Probes that confirm a card: ["result"] for check/doc/ops, probes.required for a change."""
    return [RESULT_PROBE] if result_kind(cfg, t) else list(cfg.probes.get("required") or [])


def closed_by_kind(cfg: Config, t: dict) -> bool:
    """A check/doc/ops card closed as done (its result verified): not a release anywhere. A card carrying a release
    proof was really released and stays a release."""
    return isinstance(t, dict) and t.get("status") == "done" and result_kind(cfg, t) \
        and not any(str(t.get(k) or "").strip() for k in ("released_at", *RELEASE_PROOF_FIELDS))


KIND_HINT_WORDS = (("check", r"репетиц|проверк|замер|измер|сверк|verify|rehears|measure"),
                   ("doc", r"документ|исследован|спецификац|отч[её]т|описан|research|spec\b|\bdoc"),
                   ("ops", r"восстановл|резервн|бэкап|backup|restore|операци|переключ|ротаци|миграци\w* данн"))


def suggest_kind(t: dict) -> str:
    """A hint only (never routing): the kind a card closed as "nothing to ship" most likely had, from its words."""
    text = " ".join(collapse(t.get(k)) for k in ("release_skip", "title", "criterion", "result")).casefold()
    for kind, pattern in KIND_HINT_WORDS:
        if re.search(pattern, text):
            return kind
    return ""


def news_catchup_fields(cfg: Config, t: dict) -> dict:
    """Fields of the catch-up card for released card ``t`` (news_catchup): an ordinary open P1 card the line works,
    probes and releases; news_for links it to ``t`` (no catch-up of its own, its news is copied back)."""
    title = clip(collapse(t.get("title")) or t["id"], 140)
    if cfg.news.get("mode") == "after_release":  # published after the probes: they judge the text, not the channel
        criterion = clip(f"готов точный текст новости о выпуске {t['id']} ({title}) в news_path; после проб он опубликован "
                         "в канале проекта", 320)
    else:
        criterion = clip(f"в ленте есть новость о выпуске {t['id']} ({title}), видна на проде", 320)
    fields = {"title": clip(f"Новость: {title}", 160), "status": "open", "priority": "P1", "criterion": criterion,
              "news_for": str(t["id"]), "tags": ["новость"], "proposed_by": cfg.actor + "-news", "proposed_at": iso()}
    for name in cfg.raw.get("board", {}).get("criterion_fields") or []:
        if isinstance(name, str) and name and name not in fields:
            fields[name] = criterion  # the board's own criterion field, so dispatch sees a criterion
    if str(t.get("workstream") or "").strip():
        fields["workstream"] = str(t["workstream"])
    return fields


def run_shell(cmd: str, cwd: Path, env: dict, timeout: float) -> tuple[int | None, str, str]:
    """(exit code, stdout, error) of one shell command in its own process group; never raises on its own. On a timeout
    the whole group is killed (a grandchild holding the pipe cannot hang the tick); code None = timed out or did not
    start. When the wait is interrupted (a signal handler raising, e.g. lean.py slot's SlotInterrupted) the group is
    killed too before the exception goes on: no orphaned start_cmd keeps running after its caller released the
    lifecycle lock."""
    try:
        proc = subprocess.Popen(["/bin/sh", "-c", cmd], cwd=str(cwd), env=env, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, start_new_session=True)
    except OSError as error:
        return None, "", f"не запустилась: {error}"
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        try:
            proc.communicate(timeout=5)
        except (subprocess.TimeoutExpired, OSError, ValueError):
            pass
        return None, "", f"не ответила за {timeout:g} с"
    except BaseException:
        _kill_shell_group(proc)
        raise
    return proc.returncode, stdout or "", ("" if proc.returncode == 0 else
                                           f"код {proc.returncode}: {clip(collapse((stderr or '')[-300:] or (stdout or '')[-300:]), 160) or 'без вывода'}")


def _kill_shell_group(proc: subprocess.Popen) -> None:
    """TERM, then (after up to 5 s) KILL of a run_shell group whose caller was interrupted; the forwarded signals are
    held meanwhile so a second signal cannot cut the cleanup short (they are delivered right after)."""
    held = {signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT}
    old = signal.pthread_sigmask(signal.SIG_BLOCK, held)
    try:
        for sig, wait in ((signal.SIGTERM, 5), (signal.SIGKILL, 5)):
            try:
                os.killpg(proc.pid, sig)
            except OSError:
                break
            try:
                proc.communicate(timeout=wait)
                break
            except (subprocess.TimeoutExpired, OSError, ValueError):
                continue
        try:
            os.killpg(proc.pid, signal.SIGKILL)  # a grandchild that outlived its shell
        except OSError:
            pass
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, old)


# ───────────────────────────── shared resources ([[resources]]) ─────
# A resource is something heavy several agents share (a VM, a GPU, a test stand). ``lean.py slot <name> -- cmd``
# takes one of ``capacity`` places (an fcntl.flock on resources/<name>/slot-<i>.lock in the state directory: a dead
# holder frees its place by itself), waits its turn (one flocked ticket per waiter in queue/; release > probe > other, FIFO within a class), raises
# the resource once under resources/<name>/lifecycle.lock (check_cmd -> start_cmd) and runs the command. The
# technologist closes a resource nobody holds after idle_stop_minutes (stop_cmd, once per idle period, under the same
# lifecycle lock). Observers (status, dashboard) only probe the locks with a shared non-blocking flock and never
# create files. Absent [[resources]] = none of this runs.

RESOURCE_NAME_RE = re.compile(r"[A-Za-z0-9_-]{1,40}")
RESOURCE_KEYS = ("name", "capacity", "start_cmd", "stop_cmd", "check_cmd", "idle_stop_minutes", "hint", "cleanup_cmd",
                 "cleanup_minutes", "retry_stop_minutes", "reserve_release")
RESOURCE_DEFAULTS = {"capacity": 1, "start_cmd": "", "stop_cmd": "", "check_cmd": "", "idle_stop_minutes": 10, "hint": "",
                     "cleanup_cmd": "", "cleanup_minutes": 10, "retry_stop_minutes": 10, "reserve_release": 0}
RESOURCE_HINT_CHARS = 200
RESOURCE_CAPACITY_MAX = 16
SLOT_TIMEOUT_MINUTES = 60          # default --timeout of the wait for a place
SLOT_TIMEOUT_CODE = 124            # the wait (or the start lock) timed out
SLOT_ERROR_CODE = 125              # lean.py slot's own failure: config, unknown resource, start failed
SLOT_POLL_SECONDS = 0.2
SLOT_NOTE_SECONDS = 60             # "жду <name>: …" at most once a minute
SLOT_BEAT_SECONDS = 60            # a waiting or holding slot touches <run dir>/slot.beat: the run is not stalled
SLOT_KILL_AFTER = 3                # the third forwarded signal becomes SIGKILL of the command's process group
RESOURCE_CHECK_TIMEOUT = 30        # seconds for check_cmd
RESOURCE_START_TIMEOUT = 900       # seconds for start_cmd
RESOURCE_STOP_TIMEOUT = 300        # seconds for stop_cmd
RESOURCE_CLEANUP_TIMEOUT = 120     # seconds for cleanup_cmd (it runs inside the technologist's tick)
# Queue priority of a slot waiter by the run's role class: release (incl. trains) > probe-* > executor and the rest;
# FIFO by ticket within a class. A place that frees goes to the best waiter; a running holder is never interrupted.
# The R&D lab ("rnd-…" runs) waits below everything and never ages: it takes a place only when no conveyor waiter is
# ahead, and never the last free one (see slot_admitted) — a study never delays a release, probe or executor.
SLOT_CLASSES = ("release", "probe", "other", "rnd")          # rank 0 = highest
SLOT_CLASS_LABEL = {"release": "выпуск", "probe": "проба", "other": "прочее", "rnd": "лаборатория"}
SLOT_AGING_MINUTES = 30            # starvation guard: each 30 min of waiting lifts a waiter one class (ordering only)
SLOT_RELEASE_TIMEOUT_MINUTES = 30  # the brief tells a release run to wait at least this long for a place


def load_resources(value: Any) -> list:
    """[[resources]]: [{name, capacity, start_cmd, stop_cmd, check_cmd, idle_stop_minutes, hint, cleanup_cmd,
    cleanup_minutes, retry_stop_minutes, reserve_release}] with defaults.

    Refuses (code 2) a non-list, an entry that is not a table, unknown keys, a name outside [A-Za-z0-9_-]{1,40} (it
    is a directory name), a duplicate name, capacity outside 1..16, commands and hint that are not strings, a hint
    longer than 200 characters and idle_stop_minutes / cleanup_minutes / retry_stop_minutes that are not finite numbers
    >= 0, and reserve_release (places kept for release runs) that is not an integer in 0..capacity-1. Absent = [] (no
    resources)."""
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(x, dict) for x in value):
        raise LeanError(f"resources должен быть списком таблиц [[resources]], сейчас {value!r}", 2)
    out, names = [], set()
    for i, entry in enumerate(value, 1):
        extra = set(entry) - set(RESOURCE_KEYS)
        if extra:
            raise LeanError(f"resources #{i}: неизвестные ключи {sorted(extra)} (допустимы {', '.join(RESOURCE_KEYS)})", 2)
        name = entry.get("name")
        if not isinstance(name, str) or not RESOURCE_NAME_RE.fullmatch(name):
            raise LeanError(f"resources #{i}: name — латиница, цифры, - и _ (до 40 знаков), сейчас {name!r}", 2)
        if name in names:
            raise LeanError(f"resources: ресурс «{name}» описан дважды", 2)
        names.add(name)
        r = {**RESOURCE_DEFAULTS, **entry}
        cap = r["capacity"]
        if type(cap) is not int or not 1 <= cap <= RESOURCE_CAPACITY_MAX:
            raise LeanError(f"resources.{name}.capacity должен быть целым числом от 1 до {RESOURCE_CAPACITY_MAX}, сейчас {cap!r}", 2)
        for key in ("start_cmd", "stop_cmd", "check_cmd", "cleanup_cmd", "hint"):
            if not isinstance(r[key], str):
                raise LeanError(f"resources.{name}.{key} должен быть строкой, сейчас {r[key]!r}", 2)
            r[key] = r[key].strip()
        if len(r["hint"]) > RESOURCE_HINT_CHARS or "\n" in r["hint"]:
            raise LeanError(f"resources.{name}.hint: одна строка до {RESOURCE_HINT_CHARS} знаков", 2)
        for key in ("idle_stop_minutes", "cleanup_minutes", "retry_stop_minutes"):
            x = r[key]
            if isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x) or x < 0:
                raise LeanError(f"resources.{name}.{key} должен быть числом от 0, сейчас {x!r}", 2)
        res = r["reserve_release"]
        if type(res) is not int or not 0 <= res < cap:
            raise LeanError(f"resources.{name}.reserve_release должен быть целым числом от 0 до capacity−1 ({cap - 1}): "
                            f"хотя бы одно место остаётся не выпускам, сейчас {res!r}", 2)
        out.append(r)
    return out


def resource_by_name(cfg: Config, name: str) -> dict:
    for r in cfg.resources:
        if r["name"] == name:
            return r
    known = ", ".join(r["name"] for r in cfg.resources) or "нет ни одного [[resources]]"
    raise LeanError(f"ресурс «{name}» не описан в {cfg.path} (есть: {known})", SLOT_ERROR_CODE)


def resource_dir(cfg: Config, name: str) -> Path:
    return cfg.state_dir / "resources" / name


def _read_json_fd(fd: int) -> dict:
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        raw = os.read(fd, 8192)
        value = json.loads(raw.decode("utf-8", "replace")) if raw.strip() else {}
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _probe_lock(path: Path) -> tuple[bool, dict]:
    """(held, what the holder wrote) of one lock file, without creating it or blocking anyone for long: held = some
    process has an exclusive flock on it. A shared non-blocking probe never reports another observer as a holder."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return False, {}
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError:
            return True, _read_json_fd(fd)
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False, {}
    finally:
        os.close(fd)


def resource_holders(d: Path) -> list[dict]:
    """Live holders of a resource (every held slot-<i>.lock, also above a reduced capacity), by slot number."""
    out = []
    try:
        names = sorted(os.listdir(d))
    except OSError:
        return []
    for fname in names:
        m = re.fullmatch(r"slot-(\d+)\.lock", fname)
        if not m:
            continue
        held, info = _probe_lock(d / fname)
        if held:
            out.append({"slot": int(m.group(1)), **{k: info[k] for k in ("pid", "role", "task_id", "run", "since", "command",
                                                                         "class") if k in info}})
    return sorted(out, key=lambda x: x["slot"])


def resource_queue(d: Path, reap: bool = False) -> list[dict]:
    """Live waiters in FIFO order (ticket number). A ticket nobody holds belongs to a dead waiter: with ``reap`` it is
    removed, so one killed agent can never block the queue."""
    q = d / "queue"
    out = []
    try:
        names = os.listdir(q)
    except OSError:
        return []
    for fname in names:
        m = re.fullmatch(r"(\d{12})-(\d+)\.ticket", fname)
        if not m:
            continue
        held, info = _probe_lock(q / fname)
        if not held:
            if reap:
                try:
                    (q / fname).unlink()
                except OSError:
                    pass
            continue
        out.append({"ticket": int(m.group(1)), "pid": int(m.group(2)),
                    **{k: info[k] for k in ("role", "task_id", "run", "since", "class") if k in info}})
    return sorted(out, key=lambda x: x["ticket"])


def slot_class(run: str = "", role: str = "", override: str = "") -> str:
    """Queue class of a slot waiter: ``override`` (--class) when given, else the role prefix of the run id
    (``release-<card>-…`` incl. trains, ``probe-<kind>-…``), else LEAN_ROLE; anything unknown is "other"."""
    if override:
        if override not in SLOT_CLASSES:
            raise LeanError(f"--class: {' | '.join(SLOT_CLASSES)}, сейчас {override!r}", SLOT_ERROR_CODE)
        return override
    for name in (run, role):
        name = str(name or "")
        if name == "release" or name.startswith("release-"):
            return "release"
        if name.startswith("probe-"):
            return "probe"
        if name in {"rnd", "kaizen"} or name.startswith(("rnd-", "kaizen-")):
            return "rnd"  # loss analysis queues with the lab: below every conveyor class
        if name:
            return "other"
    return "other"


def _waiter_class(x: dict) -> str:
    return x.get("class") if x.get("class") in SLOT_CLASSES else "other"


def slot_rank(x: dict, at: datetime) -> int:
    """Effective rank of a waiter (0 = release): its class lifted one step per SLOT_AGING_MINUTES of waiting."""
    base = SLOT_CLASSES.index(_waiter_class(x))
    if _waiter_class(x) == "rnd":
        return base  # the lab never ages past the conveyor: its wait is never the line's delay
    since = parse_ts(x.get("since"))
    waited = max(0.0, (at - since).total_seconds() / 60) if since else 0.0
    return max(0, base - int(waited // SLOT_AGING_MINUTES))


def slot_order(queue: list[dict], at: datetime) -> list[dict]:
    """Waiters in admission order: effective rank, then ticket (FIFO within a class)."""
    return sorted(queue, key=lambda x: (slot_rank(x, at), x["ticket"]))


def slot_admitted(queue: list[dict], holders: list[dict], capacity: int, reserve: int, mine: int, at: datetime) -> tuple[bool, int]:
    """(admitted, waiters ahead) for ticket ``mine``: the free places (never above capacity, holders above a lowered
    capacity count) go to waiters in slot_order; a waiter that is not a release run (by its own class — aging reorders
    but never opens the reserve) cannot take the last ``reserve`` places minus those release runs already hold; an R&D
    waiter (last in the order, it never ages) also leaves one more place free, so a conveyor run arriving while a study
    holds its place is not kept waiting by the lab. Running holders are never displaced. Pure: the same view gives every waiter the same answer."""
    held = {h.get("slot") for h in holders}
    room = min(len([i for i in range(capacity) if i not in held]), max(0, capacity - len(holders)))
    kept = max(0, reserve - sum(1 for h in holders if _waiter_class(h) == "release"))
    ahead = 0
    for x in slot_order(queue, at):
        release = _waiter_class(x) == "release"
        fits = room > 0 if release else room > kept + (1 if _waiter_class(x) == "rnd" else 0)
        if x["ticket"] == mine:
            return fits, ahead
        ahead += 1
        if fits:
            room -= 1
            if release:
                kept = max(0, kept - 1)
    return False, ahead


def resource_activity(d: Path) -> datetime | None:
    """Last acquire or release of a place (mtime of resources/<name>/activity, touched by every slot)."""
    try:
        return datetime.fromtimestamp((d / "activity").stat().st_mtime, timezone.utc).astimezone()
    except OSError:
        return None


def _touch_activity(d: Path) -> None:
    try:
        (d / "activity").touch()
    except OSError:
        pass


def _read_json_file(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _write_json_file(path: Path, value: dict) -> None:
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def append_event(cfg: Config, kind: str, **payload) -> None:
    """One line in events.jsonl from a process that is not the technologist (slot, stop): never prints to stdout,
    which belongs to the wrapped command."""
    try:
        cfg.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        with (cfg.state_dir / "events.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"at": iso(), "kind": kind, **payload}, ensure_ascii=False) + "\n")
    except OSError:
        pass


def resource_env(cfg: Config, r: dict, base: dict | None = None) -> dict:
    env = dict(base) if base is not None else {k: v for k, v in os.environ.items()
                                               if k in MIN_ENV or k in set(cfg.executors.get("pass_env") or [])}
    env.update({"LEAN_RESOURCE": r["name"], "LEAN_PROJECT_ROOT": str(cfg.root), "LEAN_PROJECT_ID": cfg.slug})
    return env


def resource_up(cfg: Config, r: dict, d: Path, env: dict | None = None) -> bool | None:
    """True / False by check_cmd (exit 0 = up; a timeout counts as not up); without check_cmd the marker the last
    start/stop wrote (resources/<name>/up: "1" / "0"), None when nothing is known."""
    if r["check_cmd"]:
        rc, _out, _err = run_shell(r["check_cmd"], cfg.root, env or resource_env(cfg, r), RESOURCE_CHECK_TIMEOUT)
        return rc == 0
    try:
        mark = (d / "up").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return {"1": True, "0": False}.get(mark)


def _mark_up(d: Path, up: bool) -> None:
    try:
        (d / "up").write_text("1" if up else "0", encoding="utf-8")
    except OSError:
        pass


def _lock_nb(path: Path, deadline: float | None):
    """An open file with an exclusive flock, polling until ``deadline`` (monotonic; None = one try); None if busy."""
    fh = open(path, "a+")
    while True:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fh
        except OSError:
            if deadline is None or time.monotonic() >= deadline:
                fh.close()
                return None
            time.sleep(SLOT_POLL_SECONDS)


def _unlock(fh) -> None:
    if fh is None:
        return
    try:
        fcntl.flock(fh, fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        fh.close()
    except OSError:
        pass


def _terminal_group() -> bool:
    """True when slot runs in the terminal's foreground process group (terminal signals reach the whole group)."""
    try:
        return os.isatty(0) and os.tcgetpgrp(0) == os.getpgrp()
    except OSError:
        return False


def run_task_id(run: str, role: str) -> str:
    """The card of a run id ``<role>-<card>-<YYYYmmdd>-<HHMMSS>-<seq>`` (spawn's format; "" when it is not one)."""
    m = re.fullmatch(rf"{re.escape(role)}-(.+)-\d{{8}}-\d{{6}}-\d+", run) if role and run else None
    return m.group(1) if m else ""


class SlotInterrupted(Exception):
    def __init__(self, signum: int):
        super().__init__(signum)
        self.signum = signum


def _holders_text(holders: list[dict]) -> str:
    return "; ".join(" ".join(str(x) for x in (f"pid {h.get('pid', '?')}", h.get("role"), h.get("task_id")) if x)
                     for h in holders) or "—"


def _take_ticket(d: Path, info: dict) -> tuple[Any, Path]:
    """A flocked ticket file in queue/ numbered under queue.lock; it becomes visible only once locked (rename)."""
    q = d / "queue"
    q.mkdir(parents=True, exist_ok=True, mode=0o700)
    lk = _lock_nb(d / "queue.lock", time.monotonic() + 30)
    if lk is None:
        raise LeanError(f"очередь ресурса не отвечает (занят {d / 'queue.lock'} дольше 30 с)", SLOT_ERROR_CODE)
    try:
        resource_queue(d, reap=True)
        seq_path = d / "queue.seq"
        try:
            seq = int(seq_path.read_text(encoding="utf-8").strip() or 0) + 1
        except (OSError, ValueError):
            seq = 1
        seq_path.write_text(str(seq), encoding="utf-8")
        tmp = q / f".new-{os.getpid()}"
        fh = open(tmp, "w+")
        fcntl.flock(fh, fcntl.LOCK_EX)
        fh.write(json.dumps(info, ensure_ascii=False))
        fh.flush()
        path = q / f"{seq:012d}-{os.getpid()}.ticket"
        os.replace(tmp, path)
        return fh, path
    finally:
        _unlock(lk)


def _drop_ticket(fh, path: Path | None) -> None:
    if path is not None:
        try:
            path.unlink()
        except OSError:
            pass
    _unlock(fh)


def slot_try_admit(d: Path, r: dict, info: dict, mine: int, ticket_fh, ticket: Path | None,
                   at: datetime | None = None) -> tuple[tuple[Any, int] | None, list[dict], int]:
    """One admission attempt for ticket ``mine``: ((slot file, slot no) or None, holders, waiters ahead).
    Deciding (holders + queue -> slot_admitted), taking the slot lock with its JSON and dropping the ticket all
    happen under resources/<name>/admit.lock, so every waiter decides on a view that already shows the previous
    admission as a holder and no longer as a waiter. Without it two waiters could each see "I am first" on different
    views (priority or aging reorders the queue between polls) and both take a place: capacity exceeded after it was
    lowered, or the reserve_release place taken by a non-release run. A busy admit.lock = no decision this poll."""
    lk = _lock_nb(d / "admit.lock", time.monotonic() + 5)
    if lk is None:
        return None, resource_holders(d), 0
    try:
        holders = resource_holders(d)
        held = {h["slot"] for h in holders}
        # Holders above a capacity lowered meanwhile still count: never more than capacity places in use.
        admitted, ahead = slot_admitted(resource_queue(d, reap=True), holders, r["capacity"],
                                        r["reserve_release"], mine, at or now())
        if not admitted:
            return None, holders, ahead
        for i in range(r["capacity"]):
            if i in held:
                continue
            fh = _lock_nb(d / f"slot-{i}.lock", None)
            if fh is not None:
                fh.seek(0)
                fh.truncate()
                fh.write(json.dumps({**info, "slot": i}, ensure_ascii=False))
                fh.flush()
                _drop_ticket(ticket_fh, ticket)
                return (fh, i), holders, ahead
        return None, holders, ahead
    finally:
        _unlock(lk)


def slot_status(cfg: Config, name: str) -> dict:
    """``lean.py slot <name> --status``: capacity, reserve_release, holders, queue in admission order (class and the
    effective class after aging), up (check_cmd runs), idle seconds, last stop."""
    r = resource_by_name(cfg, name)
    d = resource_dir(cfg, name)
    holders, queue = resource_holders(d), resource_queue(d)
    at = now()
    queue = [{**x, "class": _waiter_class(x), "effective_class": SLOT_CLASSES[slot_rank(x, at)]} for x in slot_order(queue, at)]
    holders = [{**h, "class": _waiter_class(h)} for h in holders]
    act = resource_activity(d)
    idle = None if holders or queue else (round((now() - act).total_seconds()) if act else None)
    return {"name": name, "capacity": r["capacity"], "reserve_release": r["reserve_release"], "held": len(holders),
            "holders": holders, "queue": queue,
            "up": resource_up(cfg, r, d, resource_env(cfg, r, os.environ)), "idle_seconds": idle,
            "idle_stop_minutes": r["idle_stop_minutes"], "hint": r["hint"],
            "last_stop": _read_json_file(d / "stop.json") or None}


def _ensure_up(cfg: Config, r: dict, d: Path, env: dict, deadline: float) -> tuple[int, str]:
    """(0, "") when the resource is up (started here if needed, once: under the lifecycle lock a racing slot sees
    check_cmd = 0 and does not start it again); (124, why) when the lock did not come in time; (125, why) on failure."""
    if not r["start_cmd"] and not r["check_cmd"]:
        return 0, ""
    lk = _lock_nb(d / "lifecycle.lock", deadline)
    if lk is None:
        return SLOT_TIMEOUT_CODE, f"ресурс {r['name']} занят запуском или остановкой дольше тайм-аута"
    try:
        up = resource_up(cfg, r, d, env)
        if up is True:
            return 0, ""
        if not r["start_cmd"]:
            print(f"lean slot: {r['name']} не поднят (check_cmd ≠ 0), start_cmd не задан — запускаю команду как есть",
                  file=sys.stderr, flush=True)
            return 0, ""
        print(f"lean slot: поднимаю {r['name']}: {r['start_cmd']}", file=sys.stderr, flush=True)
        try:
            rc, _out, err = run_shell(r["start_cmd"], cfg.root, env, RESOURCE_START_TIMEOUT)
        except SlotInterrupted as stop:  # run_shell already killed start_cmd's group: the lock frees with no orphan
            append_event(cfg, "resource_start", resource=r["name"], rc=None, error=f"прерван сигналом {stop.signum}",
                         pid=os.getpid(), role=os.environ.get("LEAN_ROLE", ""), task_id=os.environ.get("LEAN_TASK_ID", ""))
            raise
        if rc == 0 and r["check_cmd"] and resource_up(cfg, r, d, env) is not True:
            rc, err = 1, "start_cmd завершился, но check_cmd ≠ 0"
        append_event(cfg, "resource_start", resource=r["name"], rc=rc, error=err, pid=os.getpid(),
                     role=os.environ.get("LEAN_ROLE", ""), task_id=os.environ.get("LEAN_TASK_ID", ""))
        if rc != 0:
            return SLOT_ERROR_CODE, f"ресурс {r['name']} не поднялся: {err or f'код {rc}'}"
        _mark_up(d, True)
        return 0, ""
    finally:
        _unlock(lk)


def slot_run(cfg: Config, name: str, command: list[str], timeout_minutes: float | None = None, klass: str = "") -> int:
    """``lean.py slot <name> -- cmd…``: wait for a place (priority by class — release > probe > other, FIFO within a
    class, aging after SLOT_AGING_MINUTES, reserve_release places kept for releases; see slot_admitted), raise the resource if needed, run ``cmd`` and return
    its exit code (128+N when a signal ended it; 126/127 when it could not start). 124 = the wait timed out, 125 =
    slot's own failure (reason on stderr). The place is released on any exit. The command stays in slot's process
    group, so a group kill (the technologist's kill_run, Ctrl-C at a terminal) reaches both; TERM and HUP sent to slot
    alone are forwarded to the command, INT and QUIT too unless the terminal already delivered them to the group; the
    third signal becomes SIGKILL of the command."""
    r = resource_by_name(cfg, name)
    if not command:
        raise LeanError("нет команды: lean.py slot <имя> -- <команда …>", SLOT_ERROR_CODE)
    minutes = SLOT_TIMEOUT_MINUTES if timeout_minutes is None else timeout_minutes
    if isinstance(minutes, bool) or not isinstance(minutes, (int, float)) or not math.isfinite(minutes) or minutes <= 0:
        raise LeanError(f"--timeout должен быть положительным числом минут, сейчас {minutes!r}", SLOT_ERROR_CODE)
    d = resource_dir(cfg, name)
    try:
        d.mkdir(parents=True, exist_ok=True, mode=0o700)
    except OSError as error:
        raise LeanError(f"каталог ресурса не создаётся: {error}", SLOT_ERROR_CODE)
    deadline = time.monotonic() + minutes * 60
    role = os.environ.get("LEAN_ROLE", "")
    run = os.environ.get("LEAN_RUN_ID", "") or os.path.basename(os.environ.get("LEAN_RUN_DIR", ""))
    cls = slot_class(run, role, klass)
    label = SLOT_CLASS_LABEL[cls]
    if cls == "rnd" and r["capacity"] - r["reserve_release"] < 2:
        raise LeanError(f"{name}: мест {r['capacity']} (резерв выпуска {r['reserve_release']}) — лаборатория R&D не берёт "
                        "последнее место конвейера; возьми подвыборку без этого ресурса", SLOT_ERROR_CODE)
    info = {"pid": os.getpid(), "role": role, "task_id": os.environ.get("LEAN_TASK_ID", "") or run_task_id(run, role),
            "run": run, "since": iso(), "class": cls,
            "command": clip(shlex.join(command), 200)}
    child: dict = {"proc": None, "signals": 0, "spawning": False, "pending": []}

    def forward(signum):
        child["signals"] += 1
        if child["signals"] < SLOT_KILL_AFTER and signum in (signal.SIGINT, signal.SIGQUIT) and _terminal_group():
            return  # the terminal sent it to the whole foreground group: the command has it already
        try:
            os.kill(child["proc"].pid, signal.SIGKILL if child["signals"] >= SLOT_KILL_AFTER else signum)
        except OSError:
            pass

    def on_signal(signum, _frame):
        if child["proc"] is not None:
            forward(signum)
        elif child["spawning"]:
            child["pending"].append(signum)  # forked but not yet known: forwarded as soon as Popen returns
        else:
            raise SlotInterrupted(signum)

    beat_path = Path(os.environ["LEAN_RUN_DIR"]) / "slot.beat" if os.environ.get("LEAN_RUN_DIR") else None
    beat_at = [0.0]

    def beat(force: bool = False):
        if beat_path is None or (not force and time.monotonic() - beat_at[0] < SLOT_BEAT_SECONDS):
            return
        beat_at[0] = time.monotonic()
        try:
            if beat_path.parent.is_dir():
                beat_path.touch()
        except OSError:
            pass
    forwarded = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT)
    previous = {s: signal.signal(s, on_signal) for s in forwarded}
    ticket_fh = ticket = slot_fh = None
    try:
        try:
            ticket_fh, ticket = _take_ticket(d, info)
            mine = int(ticket.name.split("-", 1)[0])
            noted = 0.0
            while True:
                beat()
                got, holders, ahead = slot_try_admit(d, r, info, mine, ticket_fh, ticket)
                if got is not None:
                    slot_fh, slot_no = got
                    ticket_fh = ticket = None  # dropped by slot_try_admit under admit.lock
                    break
                if time.monotonic() >= deadline:
                    print(f"lean slot: {name} — не дождался места за {fmt_minutes(minutes)} (занято {len(holders)}/"
                          f"{r['capacity']}: {_holders_text(holders)}; класс {label}); код {SLOT_TIMEOUT_CODE}",
                          file=sys.stderr, flush=True)
                    return SLOT_TIMEOUT_CODE
                if time.monotonic() - noted >= SLOT_NOTE_SECONDS:
                    noted = time.monotonic()
                    print(f"жду {name}: занято {len(holders)}/{r['capacity']} ({_holders_text(holders)})"
                          + (f", впереди в очереди {ahead}" if ahead else "") + f", класс {label}"
                          + (f" (резерв выпуска {r['reserve_release']})" if r["reserve_release"] and cls != "release" else ""),
                          file=sys.stderr, flush=True)
                time.sleep(SLOT_POLL_SECONDS)
            _touch_activity(d)
            env = resource_env(cfg, r, os.environ)
            env["LEAN_RESOURCE_SLOT"] = str(slot_no)
            code, why = _ensure_up(cfg, r, d, env, max(deadline, time.monotonic() + 60))
            if code:
                print(f"lean slot: {why}; код {code}", file=sys.stderr, flush=True)
                return code
        except SlotInterrupted as stop:
            return 128 + stop.signum
        child["spawning"] = True  # a signal from here until proc is known is queued, not raised inside Popen
        try:
            child["proc"] = subprocess.Popen(command, env=env)  # same process group: a group kill takes both
        except FileNotFoundError:
            print(f"lean slot: команда не найдена: {command[0]}", file=sys.stderr, flush=True)
            return 127
        except OSError as error:
            print(f"lean slot: команда не запускается: {error}", file=sys.stderr, flush=True)
            return 126
        finally:
            child["spawning"] = False
        for signum in child["pending"]:
            forward(signum)
        child["pending"].clear()
        beating = threading.Event()

        def beat_loop():
            while not beating.wait(SLOT_BEAT_SECONDS):
                beat(force=True)
        beater = threading.Thread(target=beat_loop, daemon=True)
        beater.start()
        try:
            rc = child["proc"].wait()  # PEP 475: wait() resumes after each forwarded signal
        finally:
            beating.set()
        return 128 - rc if rc < 0 else rc
    finally:
        _drop_ticket(ticket_fh, ticket)
        if slot_fh is not None:
            _unlock(slot_fh)
            _touch_activity(d)
            _close_if_line_stopped(cfg, r, d)
        for s, h in previous.items():
            signal.signal(s, h)


CLOSE_WHEN_FREE = "close_when_free"  # resources/<name>/close_when_free: lean.py stop found it held; the last release closes it


def _close_if_line_stopped(cfg: Config, r: dict, d: Path) -> None:
    """After a release: when ``lean.py stop`` left this resource up because it was held (no technologist will close it
    later), the last holder closes it now (stop_cmd under the lifecycle lock, re-checked: a newer holder or waiter
    keeps it up and closes it on its own release). ``lean.py start`` clears the mark."""
    mark = d / CLOSE_WHEN_FREE
    if not mark.exists():
        return
    try:
        close_idle_resource(cfg, r, {}, now(), force=True, by="stop")
    except Exception as error:  # noqa: BLE001 - the command's exit code must survive
        append_event(cfg, "error", what="resource", resource=r["name"], error=f"{type(error).__name__}: {error}")
        return
    if not resource_holders(d) and not resource_queue(d):
        try:
            mark.unlink()
        except OSError:
            pass


def close_idle_resource(cfg: Config, r: dict, rec: dict, now_: datetime, force: bool = False, by: str = "technologist",
                        log=None) -> dict:
    """Close one resource when nobody holds or waits for it: after ``idle_stop_minutes`` of idle (technologist), or
    at once (``force``: lean.py stop). One successful stop per idle period (stop.json "for" = the period start; a new
    acquire or release starts a new period), a failed one retried after ``retry_stop_minutes``; never while a place is held (re-checked under the lifecycle lock, which a
    starting slot also takes). ``rec`` is the caller's memory of this resource (state.json for the technologist): it
    gets idle_seen, up, held, queue. Returns {"action": "" | "stopped" | "stop_failed", ...}."""
    name = r["name"]
    d = resource_dir(cfg, name)
    holders, queue = resource_holders(d), resource_queue(d, reap=d.is_dir())
    rec.update({"held": len(holders), "queue": len(queue), "capacity": r["capacity"]})
    out = {"resource": name, "action": ""}
    if holders or queue:
        rec.pop("idle_seen", None)
        if r["check_cmd"]:
            rec["up"] = resource_up(cfg, r, d)
        return out
    if not parse_ts(rec.get("idle_seen")):
        rec["idle_seen"] = iso(now_)
    act = resource_activity(d)
    start = max(x for x in (act, parse_ts(rec["idle_seen"])) if x is not None)
    # Microseconds: a whole acquire/release within the same second as the last period start is a new period
    # (second precision made it look already tried, and the resource stayed up).
    period = start.isoformat(timespec="microseconds")
    stop = _read_json_file(d / "stop.json")
    if stop.get("for") == period and not force:
        # This idle period already had its attempt. A successful one is final until new activity; a failed one
        # (non-zero or a timeout) is retried every retry_stop_minutes, never left up for good.
        last = parse_ts(stop.get("at"))
        if stop.get("rc") == 0 or (last is not None and (now_ - last).total_seconds() < float(r["retry_stop_minutes"]) * 60):
            return out
    up = resource_up(cfg, r, d)
    rec["up"] = up
    due = force or (now_ - start).total_seconds() >= float(r["idle_stop_minutes"]) * 60
    if not due or not r["stop_cmd"] or up is False:
        return out
    try:
        d.mkdir(parents=True, exist_ok=True, mode=0o700)
        lk = _lock_nb(d / "lifecycle.lock", None)
    except OSError:
        lk = None
    if lk is None:
        return out  # a slot is starting it right now
    try:
        if resource_holders(d) or resource_queue(d):
            return out
        rc, _o, err = run_shell(r["stop_cmd"], cfg.root, resource_env(cfg, r), RESOURCE_STOP_TIMEOUT)
        idle_min = round((now_ - start).total_seconds() / 60, 1)
        _write_json_file(d / "stop.json", {"for": period, "at": iso(), "rc": rc, "error": err, "by": by,
                                           "idle_minutes": idle_min})
        if rc == 0:
            _mark_up(d, False)
            rec["up"] = False
        payload = {"resource": name, "rc": rc, "error": err, "idle_minutes": idle_min, "by": by,
                   **({"retry": True} if stop.get("for") == period else {})}
        (log or (lambda kind, **p: append_event(cfg, kind, **p)))("resource_stop", **payload)
        out.update(action="stopped" if rc == 0 else "stop_failed", rc=rc, error=err)
        return out
    finally:
        _unlock(lk)


def live_run_ids(state: State) -> list[str]:
    """Ids of lean runs alive now (state["runs"] with status running): LEAN_RUN_ID values a cleanup must keep."""
    return sorted(k for k, r in state.data["runs"].items() if isinstance(r, dict) and r.get("status") == "running")


def cleanup_resource(cfg: Config, r: dict, rec: dict, now_: datetime, live: list[str], log) -> dict:
    """The resource's cleanup_cmd (removes what dead runs left behind, e.g. containers labelled
    lean.project=$LEAN_PROJECT_ID whose lean.run is not in LEAN_LIVE_RUNS: run ids are unique per project only), at most once per cleanup_minutes (rec["cleanup_at"], failures included), not while the
    resource is known to be closed. Env: the minimal worker environment, LEAN_RESOURCE, LEAN_PROJECT_ROOT, LEAN_PROJECT_ID,
    LEAN_LIVE_RUNS (space-separated running run ids). Event resource_cleanup. {} when it did not run."""
    if not r["cleanup_cmd"] or rec.get("up") is False:
        return {}
    last = parse_ts(rec.get("cleanup_at"))
    if last is not None and (now_ - last).total_seconds() < float(r["cleanup_minutes"]) * 60:
        return {}
    rec["cleanup_at"] = iso(now_)
    env = resource_env(cfg, r)
    env["LEAN_LIVE_RUNS"] = " ".join(live)
    rc, _o, err = run_shell(r["cleanup_cmd"], cfg.root, env, RESOURCE_CLEANUP_TIMEOUT)
    rec["cleanup_rc"] = rc
    payload = {"resource": r["name"], "rc": rc, "error": err, "live_runs": len(live)}
    log("resource_cleanup", **payload)
    return payload


def resources_tick(cfg: Config, state: State, now_: datetime | None = None) -> list[dict]:
    """Technologist step: close idle resources (``[enforce] resources = false`` turns it off; on by default in both
    modes — closing an idle VM is what the owner asked for and changes no card). No [[resources]] = no-op."""
    if not cfg.resources:
        return []
    now_ = now_ or now()
    book = state.data.setdefault("resources", {})
    for name in [k for k in book if k not in {r["name"] for r in cfg.resources}]:
        book.pop(name, None)
    done = []
    for r in cfg.resources:
        rec = book.setdefault(r["name"], {})
        try:
            if cfg.enforced("resources"):
                try:  # first the leftovers of dead runs, then the idle check (a cleaned resource may be idle now)
                    cleanup_resource(cfg, r, rec, now_, live_run_ids(state), state.event)
                except Exception as error:  # noqa: BLE001 - a broken cleanup must not keep the resource up
                    state.event("error", what="resource-cleanup", resource=r["name"], error=f"{type(error).__name__}: {error}")
                res = close_idle_resource(cfg, r, rec, now_, log=state.event)
            else:
                d = resource_dir(cfg, r["name"])
                rec.update({"held": len(resource_holders(d)), "queue": len(resource_queue(d)), "capacity": r["capacity"]})
                res = {"action": ""}
        except Exception as error:  # noqa: BLE001 - one odd resource must not stop the line
            state.event("error", what="resource", resource=r["name"], error=f"{type(error).__name__}: {error}")
            continue
        if res.get("action"):
            done.append(res)
    return done


def close_resources_now(cfg: Config) -> list[dict]:
    """``lean.py stop``: close every resource nobody holds or waits for (stop_cmd at once, results in events.jsonl);
    a held one gets the close_when_free mark, so its last holder closes it on release (no technologist is left)."""
    out = []
    for r in cfg.resources:
        try:
            res = close_idle_resource(cfg, r, {}, now(), force=True, by="stop")
        except Exception as error:  # noqa: BLE001
            res = {"resource": r["name"], "action": "stop_failed", "error": f"{type(error).__name__}: {error}"}
        if not res.get("action"):
            d = resource_dir(cfg, r["name"])
            busy = bool(resource_holders(d) or resource_queue(d))
            res["action"] = "held" if busy else "idle"
            if busy:  # nobody will close it after the line stopped: its last holder does, on release
                try:
                    _write_json_file(d / CLOSE_WHEN_FREE, {"at": iso(), "by": "stop"})
                    res["close_when_free"] = True
                except OSError as error:
                    res["error"] = f"метка закрытия не записалась: {error}"
        out.append(res)
    return out


def resource_views(cfg: Config, state: State | None = None) -> list[dict]:
    """Read-only view of every resource for lean-status, status and the dashboard: live holders and queue (lock
    probes only, no files created, no commands run), up as last known (technologist's check or the marker), the
    last stop. [] without [[resources]]."""
    out = []
    book = (state.data.get("resources") if state is not None and isinstance(state.data.get("resources"), dict) else {}) or {}
    now_ = now()
    for r in cfg.resources:
        d = resource_dir(cfg, r["name"])
        holders, queue = resource_holders(d), resource_queue(d)
        rec = book.get(r["name"]) if isinstance(book.get(r["name"]), dict) else {}
        up = rec.get("up")
        if up is None and not r["check_cmd"]:
            try:
                up = {"1": True, "0": False}.get((d / "up").read_text(encoding="utf-8").strip())
            except OSError:
                up = None
        act = resource_activity(d)
        idle = None if holders or queue else (round((now_ - act).total_seconds() / 60, 1) if act else None)
        out.append({"name": r["name"], "capacity": r["capacity"], "held": len(holders), "holders": holders,
                    "queue": len(queue), "waiting": queue, "up": up, "idle_minutes": idle,
                    "idle_stop_minutes": r["idle_stop_minutes"], "hint": r["hint"],
                    "last_stop": _read_json_file(d / "stop.json") or None})
    return out


def resource_line(views: list[dict], now_: datetime | None = None) -> str:
    """«Ресурсы: proof-vm 1/2, очередь 1, поднят; build 0/1, закрыт после простоя в 22:40» ("" without resources)."""
    if not views:
        return ""
    now_ = now_ or now()
    parts = []
    for v in views:
        bits = [f"{v['name']} {v['held']}/{v['capacity']}"]
        if v["queue"]:
            bits.append(f"очередь {v['queue']}")
        stop = v.get("last_stop") or {}
        at = parse_ts(stop.get("at"))
        if not v["held"] and not v["queue"] and at is not None and stop.get("rc") != 0:
            bits.append(f"⚠ не закрылся в {local_hm(at, now_)}: {clip(stop.get('error') or 'ошибка', 60)}")
        elif v["up"] is True:
            bits.append("поднят")
        elif not v["held"] and at is not None and stop.get("rc") == 0:
            bits.append(("закрыт при остановке линии" if stop.get("by") == "stop" else "закрыт после простоя")
                        + f" в {local_hm(at, now_)}")
        elif v["up"] is False:
            bits.append("закрыт")
        parts.append(", ".join(bits))
    return "Ресурсы: " + "; ".join(parts)


def slot_command(cfg: Config, name: str) -> str:
    """The exact slot command line a brief names: this installed script with this project's config."""
    return (f"{shlex.quote(sys.executable)} {shlex.quote(str(Path(__file__).resolve()))} --config {shlex.quote(str(cfg.path))} "
            f"slot {name} --")  # the interpreter running lean (3.11+): an old python3 would exit 2, not 125


def resources_block(cfg: Config, role: str = "") -> str:
    """Brief section for executor, probe and release runs: heavy work goes through a slot ("" without resources). A
    release brief also names its queue priority and a generous --timeout (a single-digit wait lost a whole cycle)."""
    if not cfg.resources:
        return ""
    lines = []
    for r in cfg.resources:
        what = r["hint"] or f"всё, что нагружает {r['name']}"
        lines.append(f"- Тяжёлое ({what}) запускай только через `{slot_command(cfg, r['name'])} …`; ресурс поднимется "
                     f"сам и закроется после простоя. Мест {r['capacity']}: при занятых команда ждёт очереди.")
    return ("## Общие ресурсы\n" + "\n".join(lines) + f"\nКод выхода — код твоей команды; {SLOT_TIMEOUT_CODE} — не "
            f"дождался места (--timeout МИН, по умолчанию {SLOT_TIMEOUT_MINUTES}), {SLOT_ERROR_CODE} — ошибка слота "
            "(причина в stderr). Ресурс напрямую, мимо слота, не запускай и не останавливай. Контейнеры, которые "
            "запускаешь, помечай `--label lean.project=$LEAN_PROJECT_ID --label lean.run=$LEAN_RUN_ID` и удали их сам до завершения работы (оставленные "
            "умершим запуском уберёт очистка ресурса).\n"
            + (f"Выпуск идёт в очереди мест первым (приоритет выпуска выше проб и исполнителей; занятые места не "
               f"отбираются, ждёшь освобождения ближайшего). Поэтому давай слоту щедрый тайм-аут: `--timeout "
               f"{SLOT_RELEASE_TIMEOUT_MINUTES}` минут или больше, никогда не однозначное число минут — иначе выпуск "
               f"остановится до переключения из-за чужой пробы.\n" if role == "release" else ""))


def base_advance_assess(cfg: Config, state: State, t: dict, required: list, have: dict, cand: str, fake: dict,
                        bad: set, actions: list, violations: list) -> None:
    """assess() part for a release-skipped card with base_advance = yes: a refused card is never a base (``bad``) and
    is reported; a qualifying unstamped one gets one base_advance action (apply checks git ancestry and stamps)."""
    tid = t["id"]
    recs = state.data.setdefault("base_advance", {})
    rec = recs.get(tid) if isinstance(recs.get(tid), dict) else {}
    why = base_advance_refusal(cfg, t, required, have) or ("закрыто агентом решений" if tid in fake else "")
    if not why and rec.get("refused") and rec.get("candidate") == cand:
        why = rec["refused"]
    stamped = str(t.get("base_advanced_at") or "").strip()
    if why:
        bad.add(tid)
        gone = ""
        if rec.get("stamped") and not rec.get("retired") and same_version_key(rec.get("candidate") or "") == same_version_key(cand):
            # The stamped advance itself now fails a guard (a later FAIL, strategist rejection, news, decider): it is
            # retired explicitly with an event — the violation below names it — instead of staying in LEAN_REQUIRED.
            rec.update({"retired": iso(), "retired_why": why})
            recs[tid] = rec
            state.event("base_advance", task_id=tid, candidate=cand, retired=why)
            gone = f"; продвижение {cand} снято с ожидания (LEAN_REQUIRED)"
        violations.append(f"{tid}: основу без выпуска не продвигаю — {why}{gone}; рабочая версия прежняя, нужен владелец")
        return
    if stamped:
        if not (rec.get("stamped") and rec.get("candidate") == cand):
            bad.add(tid)
            violations.append(f"{tid}: base_advanced_at записан не конвейером (или для другой версии) — основой не считаю")
        return
    actions.append({"type": "base_advance", "task_id": tid, "candidate": cand,
                    "why": f"закрыто без выпуска, выпущенное равно рабочей среде: {clip(t.get('base_advance_why'), 120)}"})


def production_base(cfg: Config, tasks: list, state: State | None = None, bad: set | None = None) -> dict:
    """The production version as the board shows it: the version of the newest released card (by a real, not future
    released_at) among ``tasks``; version = release_candidate, else released_candidate, else candidate. Skipped:
    cards the owner-decision agent marked released without a release (state["decider_released"]), cards in ``bad``
    (released without PASS: assess()), cards without a version, cards closed without a release. A base advance is never
    the production version: it is a pending advance (pending_advances()) until production contains it. {} when none
    qualifies."""
    now_ = now()
    fake = state.data.get("decider_released") if state is not None and isinstance(state.data.get("decider_released"), dict) else {}
    best: tuple | None = None
    for t in tasks:
        if not isinstance(t, dict) or t.get("status") not in {"released", "done"} or t.get("id") in fake or t.get("id") in (bad or set()) \
                or news_text_card(cfg, t) or result_kind(cfg, t) or release_skipped(t):
            continue
        at = parse_ts(str(t.get("released_at") or "").strip())
        if at is None or at > now_ + timedelta(minutes=5):
            continue
        version = next((norm_candidate(str(t.get(k) or "")) for k in ("release_candidate", "released_candidate", "candidate")
                        if str(t.get(k) or "").strip()), "")
        if not version or re.search(r"\s", version):
            continue
        if best is None or at > best[0]:
            best = (at, version, str(t.get("id")))
    if best is None:
        return {}
    return {"version": best[1], "source": f"доска, выпуск {best[2]}", "task_id": best[2], "at": iso(best[0])}


def advance_in(root: Path, cand: str, prod: str) -> bool | None:
    """True / False: production version ``prod`` contains / lacks the advance candidate ``cand``; None: not checkable."""
    if not prod:
        return None
    if same_version_key(cand) == same_version_key(prod):
        return True
    return git_descends(root, cand, prod)


def pending_advances(cfg: Config, state: State, tasks: list, prod: str, bad: set | None = None) -> list:
    """Base advances later work must still include, built from lean's own stamps (state["base_advance"] records with
    "stamped", not "retired"), never from the card's current board status: a card reopened, held, hidden by
    limits.ignore_tasks or reworked to another candidate keeps its stamped commit pending, with the reason shown in
    "checked". Pending while production ``prod`` does not contain the candidate (git in cfg.root; not checkable = still
    pending — a non-git version stays pending until production equals it). "landed" / "landed_in" record when
    production first contained it; they are information, not an exclusion: every production change is re-checked, and a
    production git proves lacks a landed advance (rollback, base_cmd fallback, a bad newest release) makes it pending
    again (event, "unlanded"). A landed advance git cannot judge against the new production stays landed. Verdicts are
    cached per (candidate, production): git runs only when one of them changes. ``bad`` is accepted for the callers'
    signature; a stamped advance was proven when stamped. Sorted by stamp time:
    [{"task_id", "candidate", "at", "checked"}]."""
    recs = state.data.setdefault("base_advance", {})
    cards = {str(t.get("id")): t for t in tasks if isinstance(t, dict)}
    out = []
    for key, rec in list(recs.items()):
        if not isinstance(rec, dict) or not rec.get("stamped") or rec.get("retired"):
            continue
        tid = str(rec.get("task_id") or key)
        cand = norm_candidate(str(rec.get("candidate") or ""))
        if not cand or re.search(r"\s", cand):
            continue
        seen = rec.get("seen") if isinstance(rec.get("seen"), dict) else {}
        if seen.get("candidate") == cand and seen.get("production") == prod:
            verdict = seen.get("verdict")
        else:
            verdict = advance_in(cfg.root, cand, prod)
            rec["seen"] = {"candidate": cand, "production": prod, "verdict": verdict, "at": iso()}
        if verdict is True:
            if not rec.get("landed"):
                rec.update({"landed": iso(), "landed_in": prod})
                state.event("base_advance", task_id=tid, candidate=cand, landed_in=prod)
            continue
        if rec.get("landed"):
            if verdict is None:
                continue
            state.event("base_advance", task_id=tid, candidate=cand, unlanded=prod, was_landed_in=rec.get("landed_in"))
            rec.update({"landed": "", "unlanded": iso(), "unlanded_in": prod})
        checked = "нет в рабочей версии (git)" if verdict is False else "не проверено git"
        t = cards.get(tid)
        if t is None:
            checked += "; карточки нет среди видимых на доске"
        elif not base_advanced(t, state) or norm_candidate(str(t.get("candidate") or "")) != cand:
            now_cand = norm_candidate(str(t.get("candidate") or ""))
            checked += f"; карточка изменилась (статус {t.get('status') or '—'}" + (
                f", candidate {now_cand}" if now_cand and now_cand != cand else "") + ")"
        out.append({"task_id": tid, "candidate": cand, "at": str(rec.get("stamped") or ""), "checked": checked})
    return sorted(out, key=lambda x: x["at"])


def resolve_base(cfg: Config, state: State, data: dict, bad: set | None = None, run_cmd: bool = True) -> dict:
    """Production version for this tick's briefs: release.base_cmd when set and it answers (first non-empty stdout line,
    through norm_candidate, within BASE_CMD_TIMEOUT), else production_base(). A base_cmd failure is logged as an event,
    kept in "error" and the board's base is used. Plus "pending": the base advances production does not contain yet
    (pending_advances()) — later work builds on "version" and includes each of them. Never raises. Stored in
    state["base"] by tick()."""
    tasks = visible_tasks(data, cfg)
    base = production_base(cfg, tasks, state, bad)
    cmd = str(cfg.release.get("base_cmd") or "").strip()
    if cmd and run_cmd:
        env = {**os.environ, "LEAN_PROJECT_ROOT": str(cfg.root), "LEAN_BOARD_URL": cfg.url}
        rc, out, error = run_shell(cmd, cfg.root, env, BASE_CMD_TIMEOUT)
        line = next((x.strip() for x in out.splitlines() if x.strip()), "") if rc == 0 else ""
        version = norm_candidate(line) if line else ""
        if version and not re.search(r"\s", version):
            base = {"version": clip(version, 120), "source": "release.base_cmd"}
        else:
            error = error or ("код 0, но вывод пуст" if not line else f"вывод не похож на версию: {clip(line, 60)}")
            state.event("error", what="base_cmd", error=error)
            base = {**base, "error": error}
    base = {**base, "at": iso()}
    pending = pending_advances(cfg, state, [t for t in data.get("tasks", []) if isinstance(t, dict)], str(base.get("version") or ""), bad)
    if pending:
        base["pending"] = pending
    return base


def base_required(base: dict | None) -> list:
    """Commits of the pending base advances (LEAN_REQUIRED): every new version must contain each of them."""
    return [p["candidate"] for p in ((base or {}).get("pending") or []) if isinstance(p, dict) and p.get("candidate")]


def pending_text(base: dict | None) -> str:
    """«Y (карточка), …» of the pending base advances, "" when none."""
    return ", ".join(f"{p['candidate']} ({p['task_id']})" for p in ((base or {}).get("pending") or [])
                     if isinstance(p, dict) and p.get("candidate"))


def pending_status_text(base: dict | None) -> str:
    """pending_text() for the status line and the dashboard: a pending advance whose card changed carries the reason
    («Y (карточка: карточка изменилась …)»)."""
    out = []
    for p in ((base or {}).get("pending") or []):
        if isinstance(p, dict) and p.get("candidate"):
            why = str(p.get("checked") or "").partition("; ")[2]
            out.append(f"{p['candidate']} ({p['task_id']}" + (f": {why}" if why else "") + ")")
    return ", ".join(out)


def rebuild_recipe(base: dict | None) -> str:
    """The exact rebuild instruction: on the production version, with every pending advance included."""
    v = str((base or {}).get("version") or "") or "рабочей версии (найди её по процедуре проекта)"
    extra = pending_text(base)
    return f"поверх {v}" + (f", влив merge каждое продвижение без выпуска {extra} (не cherry-pick: конвейер проверяет, что коммит — предок)"
                            if extra else " (одним git merge в прежний кандидат, без правок в слиянии — перепроверка быстрее)")


def base_line(base: dict | None) -> str:
    """The production-version line of an executor or release brief (with the pending base advances, if any)."""
    base = base or {}
    err = f"(release.base_cmd не сработала: {clip(base['error'], 80)}; основа по доске.) " if base.get("error") else ""
    extra = pending_text(base)
    need = (f" Ожидают в рабочей среде продвижения без выпуска: {extra}. Собирай поверх рабочей версии и включи каждый из этих "
            "коммитов через merge (не cherry-pick и не squash: конвейер и проверка допуска требуют каждый коммит предком); версия без них не выпускается и основой не станет." if extra else "")
    if not base.get("version"):
        return err + "Рабочая версия: основа неизвестна — бери основную ветку проекта по стандарту." + need
    return err + f"Рабочая версия (в рабочей среде): {base['version']} ({base.get('source') or 'доска'})." + need


def news_gate(cfg: Config, state: State, t: dict, by_id: dict, rec: dict, ours: bool, since: datetime | None,
              now_: datetime, actions: list, violations: list, counts: dict, due: list) -> None:
    """News part of done for one released/done card whose probes passed (news.mode in_release / after_release).

    Only cards released through the line (observed transition, sticky, or handled by the conveyor). Outcomes:
    news_skip counted for the 24 h limit; a news card (news_for) that shipped copies its news into the original card
    (news_link) and never gets a catch-up of its own; an entry lean publishes or verifies (publish_cmd / verify_url)
    goes to ``due`` until news_published_at, an exhausted publish is a violation; in_release with news_title whose
    release run should have confirmed it live and did not is a violation; no news at all is a violation plus one
    catch-up card (news_catchup, once per card, only for releases after news became part of done)."""
    tid = t["id"]
    if not (ours or rec.get("observed_release")):
        return
    rel_at = parse_ts(str(t.get("released_at") or "").strip()) or parse_ts(rec.get("released_at")) or parse_ts(rec.get("observed_release_at"))
    recent = rel_at is not None and now_ - rel_at <= timedelta(hours=24)
    if str(t.get("news_skip") or "").strip():
        counts["skips"] += recent
        return
    published = bool(str(t.get("news_published_at") or "").strip())
    title = bool(str(t.get("news_title") or "").strip())
    lean_checks = bool(cfg.news.get("publish_cmd") or cfg.news.get("verify_url"))
    origin = str(t.get("news_for") or "").strip()
    if origin:
        o = by_id.get(origin)
        if o is not None and news_done(cfg, t) and not str(o.get("news_published_at") or "").strip() \
                and not (state.data["news_catchup"].get(origin) or {}).get("linked"):
            actions.append({"type": "news_link", "task_id": origin, "source": tid,
                            "why": f"новость о {origin} выпущена карточкой {tid}"})
    if since is None or rel_at is None or rel_at < since - timedelta(minutes=5):
        return  # released before news became part of done: history (lean news-backfill catches it up on request)
    pub = state.data["news_publish"].get(tid) if isinstance(state.data["news_publish"].get(tid), dict) else {}
    if not published and title and lean_checks:
        counts["publishing"] += 1
        if news_exhausted(cfg, pub, t):
            violations.append(f"{tid}: новость не опубликована: {clip(pub.get('last_error') or '?', 120)}")
        else:
            due.append(tid)
        return
    if news_done(cfg, t):
        if not published and cfg.release["mode"] == "executor" and title and not origin:
            # Until someone confirms it: no expiry (an unconfirmed entry must not pass silently after a day).
            violations.append(f"{tid}: новость в выпущенной версии, но выпуск не подтвердил её на проде — проверьте ленту и "
                              "запишите news_published_at (или задайте news.verify_url, конвейер проверит сам)")
        return
    if title:  # after_release: the release run had to publish the text and did not
        counts["missing"] += 1
        violations.append(f"{tid}: выпущено, новость не опубликована выпуском — опубликуйте {clip(t.get('news_path') or 'текст новости', 80)}")
        return
    if origin:
        return  # a news card never gets a news card (no recursion)
    counts["missing"] += 1
    cu = state.data["news_catchup"].get(tid)
    violations.append(f"{tid}: выпущено без новости" + (f" — догоняет карточка {cu.get('card')}" if isinstance(cu, dict) and cu.get("card") else ""))
    if cu is None:
        actions.append({"type": "news_catchup", "task_id": tid, "key": f"news-catchup:{tid}",
                        "why": f"выпущено без новости: карточка {news_card_id(tid)}"})


PROBE_JUDGING = {"ready", "released", "done"}  # statuses in which a probe on the card's own candidate still judges it


def stale_probe_runs(state: State, by_id: dict) -> dict:
    """{run_id: reason} of running probes that judge nothing any more: the card left the check (open, in_progress,
    hold...) or its candidate is no longer the run's. A card missing from the tick's read is never judged stale (it may
    be out of view), and a probe on the card's current candidate while the card is ready/released/done is its only
    judge — never cancelled, unless the criterion changed after it started (probe_crit since): it judges the old one. Only probe roles; a stale read shows the old status and version, so it errs on keeping."""
    out: dict = {}
    for rid, r in state.data["runs"].items():
        if not isinstance(r, dict) or r.get("status") != "running" or not str(r.get("role", "")).startswith("probe-"):
            continue
        if r.get("train_cards"):
            # A train's combined probe judges every card on the train version: stale only when it judges none of them.
            cand = str(r.get("candidate") or "").strip()
            live = [m for m in r["train_cards"] if m not in by_id
                    or (str(by_id[m].get("candidate") or "").strip() == cand and by_id[m].get("status") in PROBE_JUDGING)]
            if not live:
                out[rid] = "все карточки поезда ушли с версии"
            continue
        t = by_id.get(r.get("task_id") or "")
        if not t:
            continue
        cand = str(r.get("candidate") or "").strip()
        since = parse_ts(((state.data.get("probe_crit") or {}).get(f"{t['id']}:{cand}") or {}).get("since"))
        started = parse_ts(r.get("started_at"))
        if str(t.get("candidate") or "").strip() != cand:
            out[rid] = "версия сменилась"
        elif t.get("status") not in PROBE_JUDGING:
            out[rid] = "карточка ушла из проверки"
        elif since and started and started < since:
            out[rid] = "критерий сменился после запуска пробы"  # its verdict would judge the old criterion
    return out


def assess(data: dict, cfg: Config, state: State) -> Assessment:
    tasks = visible_tasks(data, cfg)
    entries = data.get("entries", [])
    audits = [e for e in entries if e.get("kind") == "audit"]
    by_id = {t["id"]: t for t in tasks}
    now_ = now()
    # Strategy filter ([strategy] enabled): gates on the way in (open -> work) and out (checked change -> release).
    # [enforce] strategy = false while the line dispatches makes it a report only (like [enforce] news).
    strat_on = strategy_on(cfg)
    strat_gate = strat_on and not (cfg.enforced("dispatch") and not cfg.enforced("strategy"))
    strat_doc = strategy_doc(cfg) if strat_on else {}
    strat_broken = strat_doc.get("error", "") if strat_on else ""
    strat_need_in: list = []    # open cards the strategist checks (in priority order)
    strat_need_out: list = []   # (card, candidate) checked changes the strategist checks before their release
    strat_wait: list = []       # open cards that would be dispatchable but wait for the strategist
    strat_out: dict = {}        # id -> (candidate, output-gate state) of ready cards: a train ships no mate past the gate
    strat_tries = state.data.get("strategy_tries") if isinstance(state.data.get("strategy_tries"), dict) else {}
    state.data["strategy_tries"] = strat_tries
    for k in [k for k in strat_tries if (str(k).split(":") + [""])[1] not in by_id]:
        strat_tries.pop(k, None)

    # Track status timestamps for lead time.
    seen = state.data["tasks"]
    for t in tasks:
        rec = seen.setdefault(t["id"], {"first_seen": iso(now_), "status": None, "status_since": iso(now_)})
        if rec.get("status") != t.get("status"):
            rec["prev_status"] = rec.get("status")
            rec["status"] = t.get("status")
            rec["status_since"] = t.get("updated_at") or iso(now_)
            if t.get("status") == "released" and not rec.get("released_at"):
                rec["released_at"] = t.get("updated_at") or iso(now_)
            if t.get("status") in {"released", "done"} and rec.get("prev_status") in OPEN_STATUSES:
                rec["observed_release"] = True  # sticky: released -> done must not lose "released through the line"
                rec.setdefault("observed_release_at", t.get("released_at") or t.get("updated_at") or iso(now_))  # news scope only
            if t.get("status") == "in_progress" and not rec.get("started_at"):
                rec["started_at"] = t.get("updated_at") or iso(now_)
            if t.get("status") not in {"ready", "released", "done"}:
                rec["release_mark"] = release_mark(t)  # a work stint begins: later release proofs must differ from this
        if t.get("status") in {"released", "done"}:
            rec["release_mark"] = release_mark(t)  # a closed card's release fields are history for its next stint
        rec["title"] = t.get("title", "")

    in_progress = [t for t in tasks if t["status"] == "in_progress"]
    ready = [t for t in tasks if t["status"] == "ready"]
    holds = [t for t in tasks if t["status"] == "hold"]
    deferred = [t for t in tasks if is_deferred(t) and t["status"] in {"open", "hold"}]
    holds = [t for t in holds if not is_deferred(t)]
    queue = sorted((t for t in tasks if t["status"] == "open" and not is_deferred(t)), key=prio_key)
    not_verified = [t for t in tasks if t["status"] == "not_verified"]
    holds_unparked = [t for t in holds if len(hold_missing(t)) == 2]
    # A human touched a parked card after parking -> it is theirs again.
    for tid, parked_version in list(state.data["parked"].items()):
        t = by_id.get(tid)
        if t is None:
            state.data["parked"].pop(tid, None)
        elif t.get("version") != parked_version and is_deferred(t):
            actions_unpark = True

    probes_by_task = probes_index(audits)
    # A card returned to work and back to ready on the SAME version, but with a changed acceptance criterion, needs
    # fresh probes: verdicts written before the criterion changed no longer judge this card.
    probe_crit = state.data.get("probe_crit") if isinstance(state.data.get("probe_crit"), dict) else {}
    state.data["probe_crit"] = probe_crit
    crit_fields = cfg.raw["board"]["criterion_fields"]
    live_keys = set()
    # News judged by the probes, per task:candidate (kept while the card is away from ready, unlike probe_crit): a news
    # fix on the SAME version (after_release: the text lives outside the version; or news_skip -> news_title) is a
    # rework the old verdicts never judged, so it gets fresh probes instead of a same-version hold.
    probe_news = state.data.get("probe_news") if isinstance(state.data.get("probe_news"), dict) else {}
    state.data["probe_news"] = probe_news
    for ck in [k for k in probe_news if str(k).split(":", 1)[0] not in by_id]:
        probe_news.pop(ck, None)
    if isinstance(state.data.get("judged_crit"), dict):
        for ck in [k for k in state.data["judged_crit"] if str(k).split(":", 1)[0] not in by_id]:
            state.data["judged_crit"].pop(ck, None)
    for t in ready:
        cand_t = str(t.get("candidate") or "").strip()
        if not cand_t:
            continue
        ck = f"{t['id']}:{cand_t}"
        live_keys.add(ck)
        digest = sha(json.dumps([t.get(f) for f in crit_fields], ensure_ascii=False, sort_keys=True, default=str))
        # A FAIL a return already handled, judged under an older criterion version (the card went back to work, the
        # criterion was narrowed or rewritten, the card is ready again on the SAME candidate — or it sits ready/held so):
        # its verdict judges nothing now. Fresh probes under the new criterion, once per candidate and criterion
        # version; no same-candidate hold and no return cap on the old verdict (judged_fail).
        stale_f = [a for a in probes_by_task.get(t["id"], {}).get(cand_t, {}).values()
                   if a.get("verdict") == "FAIL" and judged_fail(cfg, state, t, a) == "stale"]
        mark = f"{cand_t}:{strategy_crit(cfg, t)}"
        if stale_f and any((judged_rec(state, t["id"], str(a["id"])) or {}).get("reprobed") != mark for a in stale_f):
            jc = state.data.get("judged_crit") if isinstance(state.data.get("judged_crit"), dict) else {}
            state.data["judged_crit"] = jc
            for a in stale_f:
                jc[f"{t['id']}:{a['id']}"] = {**(judged_rec(state, t["id"], str(a["id"])) or {}), "reprobed": mark}
            probe_crit[ck] = {"digest": digest, "since": iso(now_)}
            fast_reverify_retire(state, t["id"], cand_t, "FAIL судил прежнюю версию критерия")
            state.data["probes"].pop(ck, None)
            for k in (f"probe-blocked:{ck}", f"same-candidate:{t['id']}:{cand_t}"):
                state.data["returns"].pop(k, None)
            state.event("criterion_reprobe", task_id=t["id"], candidate=cand_t, audits=[str(a["id"]) for a in stale_f])
        if news_on(cfg):
            fp = news_fp(cfg, t)
            old_fp, probe_news[ck] = probe_news.get(ck), fp
            if old_fp and old_fp != fp:
                probe_crit[ck] = {"digest": digest, "since": iso(now_)}
                fast_reverify_retire(state, t["id"], cand_t, "новость изменилась после переноса PASS")
                state.data["probes"].pop(ck, None)
                state.data["returns"].pop(f"probe-blocked:{ck}", None)
                probes_by_task.setdefault(t["id"], {})[cand_t] = {}
                continue
        rec_c = probe_crit.get(ck)
        if not isinstance(rec_c, dict):
            # First sight: if the card was edited after the newest verdict on this version and its probes are stuck
            # (all ran, none confirmed it), the edit is a rework the old verdicts never judged.
            verdicts = probes_by_task.get(t["id"], {}).get(cand_t, {})
            newest = max((parse_ts(a.get("updated_at")) for a in verdicts.values() if parse_ts(a.get("updated_at"))), default=None)
            edited = parse_ts(t.get("updated_at"))
            stuck = f"probe-blocked:{ck}" in state.data["returns"]
            probe_crit[ck] = {"digest": digest, "since": iso(now_) if (stuck and newest and edited and edited > newest) else None}
            if probe_crit[ck]["since"]:
                fast_reverify_retire(state, t["id"], cand_t, "карточка изменена после последнего вердикта")
                state.data["probes"].pop(ck, None)
                state.data["returns"].pop(f"probe-blocked:{ck}", None)
                probes_by_task[t["id"]][cand_t] = {}
            continue
        if rec_c.get("digest") != digest:
            probe_crit[ck] = rec_c = {"digest": digest, "since": iso(now_)}
            fast_reverify_retire(state, t["id"], cand_t, "критерий изменился после переноса PASS")
            state.data["probes"].pop(ck, None)
            state.data["returns"].pop(f"probe-blocked:{ck}", None)
        since = parse_ts(rec_c.get("since"))
        if since and ck.split(":", 1)[1] in probes_by_task.get(t["id"], {}):
            have_c = probes_by_task[t["id"]][cand_t]
            probes_by_task[t["id"]][cand_t] = {k: a for k, a in have_c.items() if (parse_ts(a.get("updated_at")) or since) >= since}
    for ck in [k for k in probe_crit if k not in live_keys]:
        probe_crit.pop(ck, None)
    # Fast re-verification after a clean base advance (fast_reverify_check): decided on the first sight of a new ready
    # candidate, carried PASS counted wherever PASS is judged, the last all-PASS candidate remembered for the next one.
    for name in ("fast_reverify", "pass_seen"):
        if isinstance(state.data.get(name), dict):
            for gone in [k for k in state.data[name] if k not in by_id]:
                state.data[name].pop(gone, None)
    base_fr = str((state.data.get("base") or {}).get("version") or "") if isinstance(state.data.get("base"), dict) else ""
    fast_reverify_trains(cfg, state, ready, base_fr, probes_by_task)
    for t in ready:
        cand_t = str(t.get("candidate") or "").strip()
        if cand_t and not re.search(r"\s", cand_t):
            fast_reverify_refresh(cfg, state, t, cand_t, base_fr, probes_by_task.get(t["id"], {}).get(cand_t, {}),
                                  probes_by_task.get(t["id"], {}))
    fast_reverify_overlay(state, probes_by_task)
    for t in ready:
        cand_t = str(t.get("candidate") or "").strip()
        if cand_t:
            fast_reverify_note_pass(cfg, state, t, cand_t, probes_by_task.get(t["id"], {}).get(cand_t, {}))

    violations, actions, asks, executor_waits = [], [], [], []
    lim_ip, lim_ready = int(cfg.limits["in_progress"]), int(cfg.limits["ready"])
    for tid, parked_version in list(state.data["parked"].items()):
        t = by_id.get(tid)
        if t and t.get("version") != parked_version and is_deferred(t):
            actions.append({"type": "unpark", "task_id": tid, "why": "карточку отредактировал человек после парковки"})
    accounts_ok = accounts_available(cfg, state)
    if not accounts_ok:
        violations.append("Все аккаунты исполнителей на паузе (лимит); выдача и пробы приостановлены")
    if len(in_progress) > lim_ip:
        violations.append(f"В работе {len(in_progress)} карточек при лимите {lim_ip}: " + ", ".join(t["id"] for t in in_progress))
    if len(ready) > lim_ready:
        violations.append(f"Ждут проверки {len(ready)} карточек при лимите {lim_ready}: " + ", ".join(t["id"] for t in ready))
    for t in tasks:
        unknown_kind = work_kind_raw(cfg, t)[1] if t.get("status") in OPEN_STATUSES else ""
        if unknown_kind:
            violations.append(f"{t['id']}: неизвестный вид работы «{unknown_kind}» в поле {kind_field(cfg)} — веду как изменение; "
                              "допустимо: change, check, doc, ops (изменение, проверка, документ, операция)")

    # Unknown statuses: such a card is invisible to the line. A sliced remainder (sliced_from) is new work the slicing
    # executor filed under a status of its own: lean normalizes it to open; any other card is the owner's to fix.
    ignore_ids, ignore_streams = set(cfg.limits.get("ignore_tasks") or []), set(cfg.limits.get("ignore_workstreams") or [])
    for t in data.get("tasks", []):
        if not isinstance(t, dict) or not t.get("id") or t.get("status") in KNOWN_STATUSES \
                or t["id"] in ignore_ids or (t.get("workstream") or "") in ignore_streams:
            continue
        # Only a remainder the line never saw in a known status is normalized: one a person moved out of the line
        # (seen in open/ready/... before) keeps the person's status and is a violation line only.
        parent = str(t.get("sliced_from") or "").strip() if t["id"] not in seen else ""
        violations.append(f"{t['id']}: неизвестный статус «{clip(t.get('status') or 'пусто', 40)}» — карточка вне конвейера; "
                          + ("остаток нарезки, перевожу в open" if parent else
                             "допустимо: " + ", ".join(sorted(KNOWN_STATUSES))))
        if parent:
            actions.append({"type": "normalize_status", "task_id": t["id"],
                            "why": f"остаток нарезки {parent} в неизвестном статусе «{clip(t.get('status') or 'пусто', 40)}»: перевожу в open"})

    # Holds of a check card whose criterion already holds on the base and whose only objection is the work kind (the
    # executor asks for change / a reproducible defect, or lean held it after such a FAIL): closed, not asked.
    passing_closed: set = set()
    for t in holds:
        if t["id"] in state.data["parked"]:
            continue
        cand_ap = str(t.get("candidate") or "").strip()
        why_ap = already_passing_close(cfg, t, audits, probes_by_task.get(t["id"], {}).get(cand_ap, {}),
                                       hold_text=collapse(t.get("blocker")) or "-")
        ap_key = f"already-passing:{t['id']}:{cand_ap}"
        if why_ap and ap_key not in state.data["returns"]:
            passing_closed.add(t["id"])
            actions.append({"type": "close_passing", "task_id": t["id"], "candidate": cand_ap, "key": ap_key,
                            "audit_id": "", "why": why_ap})
    holds = [t for t in holds if t["id"] not in passing_closed]
    holds_unparked = [t for t in holds_unparked if t["id"] not in passing_closed]
    # Holds for a resource shortage lean measures itself ([capacity]): released once the named resource is above the
    # blocker's minimum on RESOURCE_RECOVER_READINGS fresh readings in a row (a reading counts once, however many ticks
    # see it; an errored reading resets the streak), back to the status before the hold (ready with its candidate, else
    # open with a retry in next). RESOURCE_RELEASE_LIMIT per card and candidate, then the owner keeps it.
    res_holds = state.data.get("resource_holds") if isinstance(state.data.get("resource_holds"), dict) else {}
    state.data["resource_holds"] = res_holds
    res_released = state.data.get("resource_released") if isinstance(state.data.get("resource_released"), dict) else {}
    state.data["resource_released"] = res_released
    cap_rec = state.data.get("capacity") if isinstance(state.data.get("capacity"), dict) else {}
    resource_freed: set = set()
    for t in holds:
        items_r = {} if t["id"] in state.data["parked"] else resource_hold_items(cfg, state, t)
        if not items_r:
            res_holds.pop(t["id"], None)
            continue
        cand_r = str(t.get("candidate") or "").strip()
        rh = res_holds.get(t["id"]) if isinstance(res_holds.get(t["id"]), dict) else {}
        if rh.get("version") != t.get("version"):
            rh = {"version": t.get("version"), "ok": 0, "at": ""}
        since_r = parse_ts(seen.get(t["id"], {}).get("status_since"))
        at_r = parse_ts(cap_rec.get("at"))
        if at_r is not None and cap_rec.get("at") != rh.get("at") and (since_r is None or at_r > since_r):
            rh["at"] = cap_rec["at"]
            rh["ok"] = int(rh.get("ok", 0)) + 1 if resource_recovered(state, items_r) else 0
        res_holds[t["id"]] = rh
        if int(rh.get("ok", 0)) < RESOURCE_RECOVER_READINGS:
            continue
        used_r = int(res_released.get(f"{t['id']}:{cand_r}", 0) or 0)
        names_r = ", ".join(sorted(items_r))
        if used_r >= RESOURCE_RELEASE_LIMIT:
            violations.append(f"{t['id']}: ресурс {names_r} восстановлен, но удержание из-за нехватки повторилось {used_r} раз "
                              "на этой версии — решает владелец (замер конвейера не совпадает с проверкой проекта?)")
            continue
        prev_r = str(seen.get(t["id"], {}).get("prev_status") or "")
        to_r = "ready" if prev_r == "ready" and cand_r else "open"
        resource_freed.add(t["id"])
        actions.append({"type": "resource_release", "task_id": t["id"], "candidate": cand_r, "to": to_r, "items": sorted(items_r),
                        "why": f"нехватка ресурса {names_r} прошла: выше минимума {RESOURCE_RECOVER_READINGS} замера подряд, "
                               f"возвращаю в {to_r}"})
    for tid_r in [k for k in res_holds if k not in {t["id"] for t in holds}]:
        res_holds.pop(tid_r, None)
    for rk in [k for k in res_released if str(k).split(":", 1)[0] not in by_id]:
        res_released.pop(rk, None)
    holds = [t for t in holds if t["id"] not in resource_freed]
    holds_unparked = [t for t in holds_unparked if t["id"] not in resource_freed]
    # Holds: park those naming neither a human nor a date; collect asks for the rest.
    for t in holds_unparked:
        if t["id"] in state.data["parked"]:
            continue
        actions.append({"type": "park", "task_id": t["id"], "why": "удержание без адресата и срока"})
    hold_days = float(cfg.limits["hold_days"])
    exec_pat = executor_re(cfg)
    self_holds, self_repeats, hold_asks = [], [], 0
    for t in holds:
        if t in holds_unparked:
            continue
        due = parse_ts(t.get("due"))
        overdue = due is not None and due < now_
        addressee = addressee_text(t.get("blocker_owner") or t.get("owner")) or "?"
        resolution = t.get("hold_resolution") or "mixed"
        humans, executor_parts = split_addressee(addressee, exec_pat)
        to = addressee
        # "external" never lets the executor address a question to itself: executor segments are stripped for
        # every resolution; "external" only means "do not reopen" when a human part remains.
        if resolution == "systemic" or not humans:
            # A hold on the executor itself is unfinished work, not a question to people.
            executor_waits.append(t["id"])
            if not any(k.startswith(f"reopen:{t['id']}:") for k in state.data["returns"]):
                self_holds.append(t)
                continue
            # Reopened once already and back on hold: the card owner decides.
            to = human_addressee(t.get("owner"), exec_pat, "владелец")
            resolution = "self-repeat"
            self_repeats.append(t)
        elif executor_parts:
            executor_waits.append(t["id"])  # the executor part is the follow-up after the answer
            to = "; ".join(humans)
        hold_asks += 1
        asks.append({
            "task_id": t["id"], "title": t.get("title", ""), "to": to,
            "need": clip(t.get("blocker", ""), 240), "due": (t.get("due") or "")[:16], "overdue": overdue,
            "due_at": due, "resolution": resolution, "due_unparsed": bool(str(t.get("due") or "").strip()) and due is None,
        })
        since = parse_ts(seen.get(t["id"], {}).get("status_since")) or now_
        if (now_ - since) > timedelta(days=hold_days) and overdue:
            violations.append(f"{t['id']}: удержание дольше {int(hold_days)} дней и срок {t.get('due','')[:10]} прошёл")
    for t in not_verified:
        # The people who must confirm are named like a hold's addressee (blocker_owner); the card owner is the fallback.
        nv_humans, _ = split_addressee(addressee_text(t.get("blocker_owner")), exec_pat) if t.get("blocker_owner") else ([], [])
        nv_to = "; ".join(nv_humans) if nv_humans else human_addressee(t.get("owner"), exec_pat, "владелец")
        asks.append({"task_id": t["id"], "title": t.get("title", ""), "to": nv_to,
                     "need": clip(t.get("next") or t.get("blocker") or "подтвердить критерий", 240),
                     "due": (t.get("due") or "")[:16], "overdue": False, "resolution": "not_verified",
                     "due_at": parse_ts(t.get("due")),
                     "due_unparsed": bool(str(t.get("due") or "").strip()) and parse_ts(t.get("due")) is None})

    actions.extend(slice_reverts(cfg, state, data, tasks))  # a slice without its remainder card does not count
    # Findings a probe recorded outside its card's criterion: new open P1 cards after the card, not a FAIL of it.
    beyond_acts, beyond_viol = beyond_actions(cfg, state, data, audits, by_id, seen)
    actions.extend(beyond_acts)
    violations.extend(beyond_viol)
    # FAIL audits on ready/released cards -> return to work.
    fails = []
    owner_wait: dict = {}  # ready card id -> "release" (all probes PASS) | "probes" (ran, not confirmed): waits for the owner
    running_release = [r for r in state.data["runs"].values() if isinstance(r, dict) and r.get("role") == "release" and r.get("status") == "running"]
    releasing = {tid for r in running_release for tid in release_cards(r)}
    for a in audits:
        if a.get("verdict") != "FAIL":
            continue
        t = by_id.get(a.get("task_id") or "")
        if not t or t["status"] not in {"ready", "released"}:
            continue
        key = f"{t['id']}:{a['id']}"
        jf = judged_fail(cfg, state, t, a)
        if jf == "stale":
            continue  # handled under an older criterion version: it judges nothing now (no return, no cap)
        if key in state.data["returns"] and jf != "fresh":
            continue
        if t["id"] in releasing:
            # A release run is switching production on this card: returning it now would put an executor on a card the
            # release agent may still write. The FAIL is judged after the release run ends (the key is not recorded).
            violations.append(f"{t['id']}: FAIL {a['id']} пришёл во время выпуска — возврат в работу после завершения выпуска")
            continue
        first_seen = parse_ts(seen.get(t["id"], {}).get("first_seen"))
        audit_at = parse_ts(a.get("updated_at"))
        if first_seen and audit_at and audit_at < first_seen:
            continue  # pre-conveyor audit: history, not a new signal
        crit_since = parse_ts((probe_crit.get(f"{t['id']}:{str(t.get('candidate') or '').strip()}") or {}).get("since")) \
            if t["status"] == "ready" else None
        if crit_since and audit_at and audit_at < crit_since:
            continue  # the criterion changed on this version after the verdict: it judged the old criterion
        if t["status"] == "ready" and str(t.get("candidate") or "").strip() and str(a.get("candidate") or "").strip() \
                and str(t["candidate"]).strip() != str(a["candidate"]).strip():
            continue  # a late verdict of a probe on an older version (e.g. a cancelled one) never judges the new version
            # (nor holds it at the return cap)
        if t["id"] in passing_closed:
            continue
        if t["status"] == "ready":
            cand_ap = str(t.get("candidate") or "").strip()
            why_ap = already_passing_close(cfg, t, audits, probes_by_task.get(t["id"], {}).get(cand_ap, {}))
            ap_key = f"already-passing:{t['id']}:{cand_ap}"
            if why_ap and ap_key not in state.data["returns"]:
                # The executor proved the criterion already holds on production and the probe disputes only the kind:
                # nothing to change and nothing to ship — closed, not returned and not handed to the owner.
                passing_closed.add(t["id"])
                actions.append({"type": "close_passing", "task_id": t["id"], "candidate": cand_ap, "key": ap_key,
                                "audit_id": a["id"], "why": why_ap})
                continue
        returns_so_far, returns_total, crit_now = card_returns(cfg, state, t)  # per criterion version, capped in total
        cap_key = f"return-cap:{t['id']}:{a['id']}"
        capped = returns_so_far >= int(cfg.limits["max_returns"]) or returns_total >= returns_cap(cfg)
        if not capped and cap_key in state.data["returns"] and jf != "fresh":
            # This FAIL already went to the owner past the budget: a later criterion version (fresh budget) does not
            # turn the old verdict into a return — only new probes on the new criterion can.
            continue
        if capped:
            if t["status"] == "ready":
                owner_wait[t["id"]] = "probes"  # repeated FAIL past max_returns: the owner decides, not the line
            if cap_key not in state.data["returns"] or jf == "fresh":
                why_cap = (f"{returns_so_far} возвратов по карточке на текущем критерии ({crit_now[:8]}), FAIL {a['id']} повторился"
                           if returns_so_far >= int(cfg.limits["max_returns"]) else
                           f"{returns_total} возвратов по карточке за все версии критерия (предел {returns_cap(cfg)}), "
                           f"FAIL {a['id']} повторился")
                actions.append({"type": "probe_blocked", "task_id": t["id"], "key": cap_key, "candidate": t.get("candidate", ""),
                                "why": why_cap, "audit_id": a["id"], "audit_at": a.get("updated_at") or ""})
            continue
        if parse_ts(a.get("updated_at")) and parse_ts(t.get("updated_at")) and parse_ts(a["updated_at"]) < parse_ts(t["updated_at"]) \
                and t.get("candidate") and a.get("candidate") and t["candidate"] != a["candidate"]:
            continue  # old FAIL on an older candidate
        fails.append((t, a))
        actions.append({"type": "return", "task_id": t["id"], "audit_id": a["id"], "key": key,
                        "why": f"FAIL {a['id']}: {clip(a.get('result') or a.get('body'), 160)}"})

    # Ready cards: need a single-token candidate; dispatch probes once per candidate within probe_slots; gate release.
    required = list(cfg.probes.get("required") or [])
    running_probes = [r for r in state.data["runs"].values() if str(r.get("role", "")).startswith("probe") and r.get("status") == "running"]
    probe_budget = max(0, int(cfg.limits["probe_slots"]) - len(running_probes))
    stale_probes = stale_probe_runs(state, by_id)
    for rid, why in stale_probes.items():
        r = state.data["runs"][rid]
        actions.append({"type": "cancel", "run_id": rid, "task_id": r.get("task_id"), "candidate": r.get("candidate", ""),
                        "why": f"{why}: проба {r.get('role')} на {r.get('candidate') or '?'} остановлена"})
    old_awaiting = state.data.get("awaiting_release") if isinstance(state.data.get("awaiting_release"), dict) else {}
    awaiting_now: dict = {}
    # Release step: owner (report only) | executor | cmd. Production releases are serialized by limits.release_slots.
    release_mode = cfg.release["mode"]
    auto_release = release_mode != "owner"
    decider_actor = cfg.actor + "-decider"
    if not isinstance(state.data.get("releases"), dict):
        state.data["releases"] = {}
    releases = state.data["releases"]
    for gone in [k for k in releases if not any(str(k).startswith(f"{tid}:") for tid in by_id)]:
        releases.pop(gone, None)  # the card left the board (or the line's view): its release record goes too
    release_budget = max(0, int(cfg.limits["release_slots"]) - len(running_release))
    # Capacity andon ([capacity]): a resource below its minimum holds new release runs (running ones are never killed).
    cap_low = capacity_low(cfg, state)
    cap_hold = ("ждёт запаса ресурса " + ", ".join(x["name"] for x in cap_low)) if cap_low else ""
    for x in cap_low:
        violations.append(f"нехватка ресурса {x['name']}: {x['free']:g} < {x['min']:g}" + (f" {x['unit']}" if x.get("unit") else "")
                          + " — новый выпуск не запускаю до восстановления")
    cap_err = capacity_error(cfg, state)
    if cap_err:
        violations.append(f"запас ресурсов не проверен: {cap_err} — выпуск не придержан")
    eligible: list = []  # (card, candidate, key, awaiting record): checked cards a free release slot may take
    news_due: list = []  # cards whose news lean publishes or verifies this tick (publish_news)
    news_counts = {"missing": 0, "publishing": 0, "skips": 0}
    feed_on = bool(str(cfg.news.get("feed_path") or "").strip())  # published news guard (feed_guard)
    prod_version = str((state.data.get("base") or {}).get("version") or "") if isinstance(state.data.get("base"), dict) else ""
    if isinstance(state.data.get("feed_guard"), dict):
        for gone in [k for k in state.data["feed_guard"] if k not in by_id]:
            state.data["feed_guard"].pop(gone, None)
    train_probed: set = set()  # train versions whose combined quick probe is dispatched this tick

    def train_probe_due(mid: str, v: str) -> bool:
        """Mate ``mid`` of the train on ``v`` still needs the combined probe there: ready on v under an accepted train
        record, no real verdict of that kind on v, not attempted, no probe of that kind running for it on v."""
        o = by_id.get(mid)
        rec_m = (state.data.get("fast_reverify") or {}).get(mid)
        if not o or o.get("status") != "ready" or str(o.get("candidate") or "").strip() != v:
            return False
        if not (isinstance(rec_m, dict) and rec_m.get("ok") and rec_m.get("train") == v and rec_m.get("to") == v):
            return False
        if TRAIN_FRESH in probes_by_task.get(mid, {}).get(v, {}) or TRAIN_FRESH in state.data["probes"].get(f"{mid}:{v}", []):
            return False
        return not any(r.get("role") == f"probe-{TRAIN_FRESH}" and r.get("candidate") == v
                       and (r.get("task_id") == mid or mid in (r.get("train_cards") or [])) for r in running_probes)

    def train_recorded(mid: str) -> list:
        """The PASS audits of the mate's own candidate the train carries from: what the combined probe re-runs."""
        rec_m = (state.data.get("fast_reverify") or {}).get(mid) or {}
        old = str(rec_m.get("from") or "")
        out = []
        for k, a in sorted(probes_by_task.get(mid, {}).get(old, {}).items()):
            if isinstance(a, dict) and a.get("verdict") == "PASS":
                out.append({"probe": k, "id": str(a.get("id") or ""), "candidate": old,
                            "result": clip(a.get("result") or "", 400), "body": clip(a.get("body") or "", 900),
                            "evidence": [str(e) for e in (a.get("evidence") or [])][:8] if isinstance(a.get("evidence"), list) else []})
        return out
    for t in sorted(ready, key=prio_key):
        if t["id"] in passing_closed:
            continue  # closed this tick: criterion already holds on the base (close_passing)
        cand = str(t.get("candidate") or "").strip()
        by_result = result_kind(cfg, t)  # check / doc / ops: one verification of the result, then done; never released
        req = required_for(cfg, t)
        bad_cand = "" if cand and not re.search(r"\s", cand) else (
            "без поля candidate (точная версия)" if not cand else f"candidate — проза, а не идентификатор: {cand[:40]}")
        if bad_cand:
            # A ready card without a usable version cannot be probed and blocks the check column: back to work once
            # per card version (the executor fixes the field), then it is a violation for a human.
            # once per card and criterion version (the legacy key without a digest counts as the current criterion),
            # at most returns_cap per card: a second unusable version is a question, not a loop
            key = f"bad-candidate:{t['id']}:{strategy_crit(cfg, t)}"
            tries_bc = sum(1 for k in state.data["returns"] if str(k) == f"bad-candidate:{t['id']}" or str(k).startswith(f"bad-candidate:{t['id']}:"))
            legacy_bc = f"bad-candidate:{t['id']}" in state.data["returns"] \
                and _legacy_crit(cfg, state, t, (f"bad-candidate:{t['id']}",)) == strategy_crit(cfg, t)
            if key not in state.data["returns"] and not legacy_bc and tries_bc < returns_cap(cfg):
                actions.append({"type": "fix_candidate", "task_id": t["id"], "key": key,
                                "why": f"готово {bad_cand} — возврат исполнителю: записать версию одним идентификатором (коммит, образ или «коммит/образ»)"})
            else:
                violations.append(f"{t['id']}: готово {bad_cand}")
            continue
        have = probes_by_task.get(t["id"], {}).get(cand, {})
        if by_result:
            if t["id"] in {x["id"] for x, _ in fails}:
                continue  # going back to work this tick: no result probe and no close on a card being returned
            conflict = kind_conflict(t, have)
            if conflict:
                # The kind says "no release", the card says otherwise: never closed by kind, the owner decides.
                owner_wait[t["id"]] = "probes"
                key = f"kind-conflict:{t['id']}:{cand}"
                label = WORK_KIND_LABEL[work_kind(cfg, t)]
                violations.append(f"{t['id']}: вид работы «{label}», но {conflict} — по виду не закрываю, нужен владелец")
                if key not in state.data["returns"]:
                    actions.append({"type": "probe_blocked", "task_id": t["id"], "key": key, "candidate": cand,
                                    "why": f"вид работы «{label}» противоречит карточке: {conflict}",
                                    "blocker": clip(f"Конвейер: карточка на {cand} помечена {kind_field(cfg)} = \"{work_kind(cfg, t)}\" "
                                                    f"(не выпускается), но {conflict}. Решить: это изменение — поставить {kind_field(cfg)} = change "
                                                    "и вести через пробы и выпуск; или подтвердить вид, убрать news_title и дать новый "
                                                    "идентификатор результата.", 500)})
                continue
        # No news gate for a card already in production (an executor deployed it: adopt_release keeps the release
        # proof, and the released-without-news gate raises the catch-up) or already all-PASS on this version (probed
        # before news became part of done: no probe cycle left to save; the catch-up covers the news).
        news_bypass = bool(release_proof(t, now_, seen.get(t["id"], {}).get("release_mark"))) \
            or bool(required and all(have.get(k, {}).get("verdict") == "PASS" for k in required))
        if not news_on(cfg) or by_result or news_declared(t) or t["id"] in releasing or news_bypass:
            pass
        elif cfg.enforced("probe") and not cfg.enforced("news"):  # observe mode stays a report of fix_news
            violations.append(f"{t['id']}: готово без новости (нет news_title и news_skip) — [enforce] news выключен, пробы идут")
        else:
            # News is part of done: no probe cycle on a version without its news entry (or a reason it needs none).
            key = f"fix-news:{t['id']}:{cand}"
            tries = sum(1 for k in state.data["returns"] if k.startswith(f"fix-news:{t['id']}:"))
            if key not in state.data["returns"] and tries < 2:
                actions.append({"type": "fix_news", "task_id": t["id"], "key": key, "candidate": cand,
                                "why": "готово без новости: нет ни news_title, ни news_skip — возврат исполнителю"})
            else:
                owner_wait[t["id"]] = "probes"
                bkey = f"news-blocked:{t['id']}:{cand}"
                violations.append(f"{t['id']}: снова готово без новости и без news_skip — нужен владелец")
                if bkey not in state.data["returns"]:
                    actions.append({"type": "probe_blocked", "task_id": t["id"], "key": bkey, "candidate": cand,
                                    "why": "карточка повторно готова без новости",
                                    "blocker": "Конвейер: карточка повторно готова без новости (нет news_title и news_skip). "
                                               "Решить: какая новость нужна этому изменению или почему она не нужна."})
            continue
        if precheck_missing(cfg, t, cand) and not (by_result or news_bypass or t["id"] in releasing or news_text_card(cfg, t)):
            if cfg.enforced("probe") and not cfg.enforced("return"):  # observe the return: a report, the probes run
                violations.append(f"{t['id']}: готово без допуска выпуска на {cand} (precheck_candidate) — [enforce] return выключен, пробы идут")
            else:
                # Release admission is checked before the probes, not discovered at the release: back to the executor
                # (twice per card at most), then the owner decides.
                key = f"fix-precheck:{t['id']}:{cand}"
                tries = sum(1 for k in state.data["returns"] if k.startswith(f"fix-precheck:{t['id']}:"))
                if key not in state.data["returns"] and tries < 2:
                    actions.append({"type": "fix_precheck", "task_id": t["id"], "key": key, "candidate": cand,
                                    "why": f"готово без допуска выпуска на {cand}: precheck_candidate не равен candidate — возврат исполнителю"})
                else:
                    owner_wait[t["id"]] = "probes"
                    bkey = f"precheck-blocked:{t['id']}:{cand}"
                    violations.append(f"{t['id']}: снова готово без допуска выпуска на {cand} — нужен владелец")
                    if bkey not in state.data["returns"]:
                        actions.append({"type": "probe_blocked", "task_id": t["id"], "key": bkey, "candidate": cand,
                                        "why": "карточка повторно готова без допуска выпуска",
                                        "blocker": clip(f"Конвейер: карточка повторно готова на {cand} без допуска выпуска "
                                                        f"(проверка допуска проекта: {cfg.release['precheck_cmd']}; поле precheck_candidate "
                                                        "не равно candidate). Решить: что мешает допуску и меняется ли процедура выпуска.", 500)})
                continue
        if feed_on and not (by_result or t["id"] in releasing or news_text_card(cfg, t)):
            fg = feed_guard(cfg, state, tasks, t, cand, prod_version, "probe")
            if fg.get("entries"):
                head_fg = f"{t['id']}: кандидат {cand} теряет опубликованные записи ленты {cfg.news['feed_path']} ({fg['entries']})"
                if cfg.enforced("probe") and not cfg.enforced("return"):
                    violations.append(f"{head_fg} — [enforce] return выключен, пробы идут")
                else:
                    # A published entry is never dropped: no probes and no release on this version.
                    key = f"feed-guard:{t['id']}:{cand}"
                    if feed_guard_return_due(cfg, state, t, cand):
                        actions.append({"type": "fix_feed", "task_id": t["id"], "key": key, "candidate": cand,
                                        "base": prod_version, "entries": fg["entries"],
                                        "why": f"{head_fg} — возврат исполнителю"})
                    else:
                        owner_wait[t["id"]] = "probes"
                        bkey = f"feed-guard-blocked:{t['id']}:{cand}"
                        why = "возврат уже был" if key in state.data["returns"] else "возвратов не осталось"
                        violations.append(f"{head_fg}; {why} — нужен владелец")
                        if bkey not in state.data["returns"]:
                            actions.append({"type": "probe_blocked", "task_id": t["id"], "key": bkey, "candidate": cand,
                                            "why": "кандидат снова теряет опубликованные записи ленты",
                                            "blocker": clip(f"Конвейер: кандидат {cand} теряет опубликованные записи ленты "
                                                            f"{cfg.news['feed_path']} ({fg['entries']}); {why}. Решить: "
                                                            f"{feed_guard_recipe(cfg, prod_version, fg)} — или снять карточку.", 500)})
                    continue
        pending = [k for k in req if k not in have]
        running = [r for r in running_probes if (r.get("task_id") == t["id"] or t["id"] in (r.get("train_cards") or []))
                   and r.get("candidate") == cand]
        attempted = state.data["probes"].get(f"{t['id']}:{cand}", [])
        fr_t = (state.data.get("fast_reverify") or {}).get(t["id"])
        train_v = cand if isinstance(fr_t, dict) and fr_t.get("ok") and fr_t.get("train") == cand and fr_t.get("to") == cand else ""
        # A FAIL already returned on this very candidate under the CURRENT criterion: ready again without a new version
        # is the owner's call. One judged under an older criterion (judged_fail "stale") was re-probed above; a probe's
        # new verdict under the new criterion ("fresh") is returned like a first FAIL.
        if any(have.get(k, {}).get("verdict") == "FAIL" and f"{t['id']}:{have[k].get('id')}" in state.data["returns"]
               and not judged_fail(cfg, state, t, have[k]) for k in req):
            key = f"same-candidate:{t['id']}:{cand}"
            owner_wait[t["id"]] = "probes"
            if key not in state.data["returns"]:
                actions.append({"type": "probe_blocked", "task_id": t["id"], "key": key, "candidate": cand,
                                "why": f"карточка снова готова на той же версии {cand} после FAIL"})
            continue
        for k in pending:
            if any(r["role"] == f"probe-{k}" for r in running) or k in attempted:
                continue
            if any(r.get("task_id") == t["id"] and r.get("role") == f"probe-{k}" for r in running_probes):
                # the same probe still runs on an older version (cancelled above): the slot frees when it is reaped
                violations.append(f"{t['id']}: проба {k} на {cand} ждёт остановки устаревшей пробы")
                continue
            if train_v and k == TRAIN_FRESH and train_v in train_probed:
                continue  # this tick's combined run of the train covers the card
            if probe_budget <= 0 or not accounts_ok:
                violations.append(f"{t['id']}: проба {k} ждёт свободного слота проб")
                continue
            probe_budget -= 1
            if train_v and k == TRAIN_FRESH:
                # One combined quick verification of the train version instead of every required probe per card
                # (fast_reverify_trains): the mates that still need it, each with its recorded PASS evidence.
                train_probed.add(train_v)
                cards_tr = [m for m in fr_t.get("mates") or [] if train_probe_due(m, train_v)]
                if t["id"] not in cards_tr:
                    cards_tr.insert(0, t["id"])
                actions.append({"type": "probe", "task_id": t["id"], "candidate": cand, "probe": k, "train": cards_tr,
                                "recorded": {m: train_recorded(m) for m in cards_tr},
                                "why": f"поезд выпуска {cand}: одна общая быстрая проба {k} для {', '.join(cards_tr)} "
                                       "(PASS остальных проб перенесены с кандидатов карточек)"})
                continue
            actions.append({"type": "probe", "task_id": t["id"], "candidate": cand, "probe": k,
                            "why": (f"{WORK_KIND_LABEL[work_kind(cfg, t)]}: результат {cand} готов, независимая проверка результата не проводилась"
                                    if by_result else f"карточка готова на {cand}, проба {k} не проводилась")})
        if by_result:
            # check / doc / ops: the verified result closes the card (done + result + evidence); no release, no news,
            # no release slot, not «на сайте». A FAIL returns it to work above, like any probe FAIL.
            if all(have.get(k, {}).get("verdict") == "PASS" for k in req):
                audit = have[RESULT_PROBE]
                actions.append({"type": "close_kind", "task_id": t["id"], "candidate": cand, "kind": work_kind(cfg, t),
                                "audit_id": str(audit.get("id") or ""),
                                "why": f"{WORK_KIND_LABEL[work_kind(cfg, t)]}: независимая проверка результата {cand} PASS — "
                                       "закрываю как готово, выпуск не нужен"})
            continue
        if required and all(have.get(k, {}).get("verdict") == "PASS" for k in required):
            # Released-awaiting: remembered per task:candidate; release_ok is an action only when first observed.
            key = f"{t['id']}:{cand}"
            prev = old_awaiting.get(key) if isinstance(old_awaiting.get(key), dict) else None
            since = parse_ts((prev or {}).get("since")) or now_
            awaiting_now[key] = rec = {"task_id": t["id"], "candidate": cand, "since": iso(since)}
            if prev is None:
                actions.append({"type": "release_ok", "task_id": t["id"], "candidate": cand,
                                "why": "обе пробы PASS: " + ("после сверки со стратегией карточку можно выпускать" if strat_on
                                                             else "карточку можно выпускать")})
                old = releases.get(key)
                if isinstance(old, dict):  # back in ready (e.g. after the owner's hold): a fresh try
                    old.pop("deferred_until", None)
                    # A return to ready by the decider after a release the conveyor ran (failed, rolled back or
                    # unknown) is bounded per candidate; past it the owner decides (exhausted). The owner is unbounded.
                    by_decider = bool(old.get("attempts") or old.get("failures") or old.get("exhausted")) \
                        and str(t.get("actor") or "") == decider_actor
                    if by_decider:
                        old["decider_retries"] = int(old.get("decider_retries", 0)) + 1
                    if by_decider and old["decider_retries"] > DECIDER_RELEASE_RETRIES:
                        old["failures"] = max(int(old.get("failures", 0)), int(old.get("attempts", 0)), 1)
                        old["exhausted"] = True
                    else:
                        old.pop("failures", None)
                        old.pop("exhausted", None)
            if news_only_card(cfg, t) and str(t.get("news_title") or "").strip():
                # A catch-up news card in after_release: nothing to deploy — lean publishes it (publish_news) and closes
                # it as done; no release run, no release slot, no production version of its own.
                rec["news_only"] = True
                news_counts["publishing"] += 1
                pub = state.data["news_publish"].get(t["id"]) if isinstance(state.data["news_publish"].get(t["id"]), dict) else {}
                if news_exhausted(cfg, pub, t):
                    owner_wait[t["id"]] = "release"
                    violations.append(f"{t['id']}: новость не опубликована: {clip(pub.get('last_error') or '?', 120)}")
                else:
                    news_due.append(t["id"])
                continue
            # Output gate ([strategy]): a checked change is let into the release — by the owner or by the line — only
            # with strategy_release = ok for this candidate and news. A card a release run works on, or already in
            # production by its release proof, is past the gate.
            sr = "pass"
            if strat_on and not any(t["id"] in release_cards(r_) for r_ in running_release) \
                    and not release_proof(t, now_, seen.get(t["id"], {}).get("release_mark")):
                sr = strategy_release_state(cfg, t, cand, seen.get(t["id"]))
                if sr == "need" and strat_broken:
                    sr = "broken"
                if sr in {"need", "broken"} and not strat_gate:
                    violations.append(f"{t['id']}: выпуск {cand} не сверен со стратегией — [enforce] strategy выключен, выпуск идёт")
                    sr = "pass"
            strat_out[t["id"]] = (cand, sr)
            if sr == "block":
                owner_wait[t["id"]] = "release"
                rec["strategy"] = "остановлен стратегом, решает владелец"
                violations.append(f"{t['id']}: стратег остановил выпуск {cand}: {clip(t.get('strategy_release_why') or '?', 160)} — "
                                  "решает владелец (выпустить всё же: strategy_release = ok и пустой strategy_release_fp; "
                                  "иначе исправить итог или новость)")
                hkey = f"strategy-block-hold:{t['id']}:{cand}"
                fp_b = strategy_release_fp(cfg, t)
                news_back = any(k in state.data["returns"] for k in (f"strategy-news-rework:{t['id']}:{cand}:{fp_b}",
                                                                     f"strategy-extra:{t['id']}:{cand}:{fp_b}"))
                back = any(k in state.data["returns"] for k in (f"strategy-rework:{t['id']}:{cand}", f"strategy-rebase:{t['id']}:{cand}",
                                                                f"strategy-extra:{t['id']}:{cand}"))
                if (back or news_back) and hkey not in state.data["returns"]:
                    # Sent back for rework and ready again on the same version and news: the strategist's block stands
                    # and the line has no second rework — the owner decides (a hold, not a silent wait in the column).
                    why_b = clip(t.get("strategy_release_why") or "противоречит стратегии", 240)
                    actions.append({"type": "strategy_hold", "task_id": t["id"], "key": hkey, "candidate": cand,
                                    "why": f"после доработки по стратегии снова готово на той же версии {cand}",
                                    "fields": {"status": "hold", "blocker_owner": strategy_owner(cfg), "hold_resolution": "mixed",
                                               "due": iso(now_ + timedelta(days=1)), "escalated_to_owner": "yes",
                                               "escalation_reason": clip("Стратег остановил выпуск: " + why_b, 320),
                                               "blocker": clip(f"Конвейер: стратег остановил выпуск {cand}: {why_b}. Карточку вернули на "
                                                               "доработку, но она снова готова на той же версии и новости. Решить: исправить "
                                                               "итог или новость и вернуть в работу (open), выпустить всё же (strategy_release "
                                                               "= ok, пустой strategy_release_fp, статус ready) или снять карточку.", 500)}})
                continue
            if sr == "broken":
                rec["strategy"] = "документ стратегии не читается"
                violations.append(f"{t['id']}: выпуск {cand} не запускаю — сверка со стратегией невозможна: {strat_broken}")
                continue
            if sr == "need":
                rec["strategy"] = "ждёт сверки со стратегией"
                key_o = f"out:{t['id']}:{cand}:{strategy_release_fp(cfg, t)}"
                if int(strat_tries.get(key_o, 0)) >= STRATEGY_TRIES and f"strategy-stuck:{key_o}" in state.data["returns"]:
                    # The owner's hold was answered back to ready without strategy_release = ok: a fresh round for
                    # the strategist (the release never starts without a verdict), the owner again if it has none.
                    strat_tries.pop(key_o, None)
                    state.data["returns"].pop(f"strategy-stuck:{key_o}", None)
                    strat_need_out.append((t, cand))
                elif int(strat_tries.get(key_o, 0)) >= STRATEGY_TRIES:
                    owner_wait[t["id"]] = "release"
                    hkey = f"strategy-stuck:{key_o}"
                    violations.append(f"{t['id']}: стратег {STRATEGY_TRIES} раза не вынес вердикт по выпуску {cand} — нужен владелец")
                    if hkey not in state.data["returns"]:
                        actions.append({"type": "strategy_hold", "task_id": t["id"], "key": hkey, "candidate": cand,
                                        "why": f"стратег не вынес вердикт по выпуску {cand}",
                                        "fields": {"status": "hold", "blocker_owner": strategy_owner(cfg), "hold_resolution": "mixed",
                                                   "due": iso(now_ + timedelta(days=1)), "escalated_to_owner": "yes",
                                                   "escalation_reason": "Стратег не вынес вердикт по выпуску.",
                                                   "blocker": clip(f"Конвейер: стратег {STRATEGY_TRIES} раза не вынес вердикт, соответствует ли "
                                                                   f"выпуск {cand} миссии, видению и стратегии проекта. Решить: выпустить "
                                                                   f"(strategy_release = ok, strategy_release_candidate = {cand}, статус ready) "
                                                                   "или вернуть в работу.", 500)}})
                else:
                    strat_need_out.append((t, cand))
                continue
            if not auto_release:
                owner_wait[t["id"]] = "release"
                continue
            rel = releases.get(key) if isinstance(releases.get(key), dict) else {}
            nb_raw = str(t.get("release_not_before") or "").strip()
            nb = parse_ts(nb_raw) if nb_raw else None
            proof = release_proof(t, now_, seen.get(t["id"], {}).get("release_mark"))
            live = next((r for r in running_release if t["id"] in release_cards(r)), None)
            if live is not None:
                rec["live"] = True  # a release run works on it: flow
                if len(release_cards(live)) > 1:
                    rec["batch"] = list(release_cards(live))
            elif proof and not rel.get("adopted") and not rel.get("attempts") and not rel.get("recombined") and not rel.get("rebased"):
                # Only a release the conveyor did not run itself (e.g. an executor deployed and returned the card to
                # ready): after a conveyor attempt, the release run's own record decides.
                actions.append({"type": "adopt_release", "task_id": t["id"], "candidate": cand, "key": key, "proof": proof,
                                "why": f"выпуск уже подтверждён полями карточки ({proof}): перевожу в released"})
            elif nb_raw and nb is None:
                owner_wait[t["id"]] = "window"
                violations.append(f"{t['id']}: release_not_before не распознано ({clip(nb_raw, 40)}) — выпуск не запускаю, "
                                  "нужна дата ISO 8601 с зоной")
            elif nb is not None and nb > now_:
                owner_wait[t["id"]] = "window"
                rec["not_before"] = iso(nb)
            elif (parse_ts(rel.get("deferred_until")) or now_) > now_:
                owner_wait[t["id"]] = "window"  # the release command answered "window closed" (exit 75)
                rec["not_before"] = rel["deferred_until"]
            elif rel.get("exhausted"):
                owner_wait[t["id"]] = "release"
                why_ex = (str(rel["why"]) if rel.get("why") else f"выпуск {cand} не удался {rel.get('failures', 0)} раз")
                violations.append(f"{t['id']}: {why_ex} — нужен владелец")
                # A card left in ready is invisible to the owner-decision agent: make it a question once per version.
                ex_key = f"release-exhausted:{key}"
                if ex_key not in state.data["returns"]:
                    actions.append({"type": "release_exhausted", "task_id": t["id"], "key": ex_key, "candidate": cand,
                                    "why": f"попытки выпуска исчерпаны: {clip(why_ex, 200)}"})
            elif cap_hold:
                rec["capacity"] = cap_hold  # held by the capacity andon until the resource recovers
                if accounts_ok and release_mode == "executor" and int(cfg.release.get("batch") or 1) > 1:
                    eligible.append((t, cand, key, rec))  # chunked below only to pre-assemble a train (prebuild_train)
            elif release_budget <= 0 or (release_mode == "executor" and not accounts_ok):
                rec["slot"] = True  # waits for a free release slot (or an account): the andon below tells
                if release_budget <= 0 and accounts_ok and release_mode == "executor" and int(cfg.release.get("batch") or 1) > 1:
                    eligible.append((t, cand, key, rec))  # chunked below only to pre-assemble a train (prebuild_train)
            else:
                eligible.append((t, cand, key, rec))
    # A card a train returned on a combined version waits while another card returned on the same version is still
    # being probed there (not all PASS, no FAIL): the train ships them together, never the version half-checked.
    # Mates are the other cards a train returned on the same version (releases[mate:version]["recombined"]), wherever
    # they are now: released there or ready with all PASS there — fine; still being probed there — wait; anything else
    # (FAIL, hold, probes ran without PASS, or another mate left the version while one is still on it) — the version is
    # not checked for every change it carries: no automatic release, the owner decides.
    # A stale lock: when EVERY mate has left the version (released or ready on another candidate, back in work), the
    # version is no longer shared. If each mate's change on it is verified there — all PASS on the version, and the mate
    # is really released elsewhere (not closed by release_skip or a strategist reject) or is ready/hold elsewhere with its
    # output gate passed for this version — the card is marked unshared and goes on as a normal single card: its release
    # run's preflight (cmd: exit 76) rebuilds it on the production base when the version lacks it. Otherwise (a mate's
    # change there FAILed, was never checked there, was stopped by the strategist, or is being reworked) the version is
    # never shipped as is: the card goes back to work to rebuild only its own change on the base, once per version; a
    # card back on the same version after that is a question to the owner. The mark is decided afresh every tick: a mate
    # back on the version restores the lock.
    def train_mate_list(t: dict, cand: str) -> list:
        """(mate id, mate card, where): "on" — still on the version (ready or hold on it, or released there),
        "prod" — left it and released elsewhere (its change is in production), "off" — left it otherwise."""
        own = releases.get(f"{t['id']}:{cand}")
        if not (isinstance(own, dict) and own.get("recombined")):
            return []
        out = []
        for k, v in releases.items():
            mid = str(k)[: -len(cand) - 1] if str(k).endswith(f":{cand}") else ""
            if not mid or mid == t["id"] or not isinstance(v, dict) or not v.get("recombined"):
                continue
            o = by_id.get(mid)
            if o is None:
                continue  # left the board (or the line's view): nothing ships on its behalf
            ocand = str(o.get("candidate") or "").strip()
            if o.get("status") in {"released", "done"} and not (release_skipped(o) or strategy_rejected(o)):
                where = "on" if (str(o.get("release_candidate") or "").strip() or ocand) == cand else "prod"
            else:
                where = "on" if o.get("status") in {"ready", "hold"} and ocand == cand else "off"
            out.append((mid, o, where))
        return out

    def passed_on(mid: str, cand: str) -> bool:
        have = probes_by_task.get(mid, {}).get(cand, {})
        return bool(required) and all(have.get(x, {}).get("verdict") == "PASS" for x in required)

    def left_verified(mid: str, o: dict, where: str, cand: str) -> bool:
        """A mate that left the version: is its change carried by the version verified there? All PASS on the version,
        and either released elsewhere ("prod") or ready/hold elsewhere with its output gate passed for this version.
        A mate in work, closed without a release or rejected: its change on the version is not to be shipped."""
        if not passed_on(mid, cand):
            return False
        if where == "prod":
            return True
        if o.get("status") not in {"ready", "hold"}:
            return False
        if not strat_gate:
            return True
        return strategy_release_state(cfg, o, cand, seen.get(mid)) in {"pass", "exempt"}

    def train_mates(t: dict, cand: str) -> tuple[list, list]:
        waiting, blocked = [], []
        for mid, o, where in train_mate_list(t, cand):
            ocand = str(o.get("candidate") or "").strip()
            have = probes_by_task.get(mid, {}).get(cand, {})
            all_pass = bool(required) and all(have.get(x, {}).get("verdict") == "PASS" for x in required)
            if where == "on" and o.get("status") in {"released", "done"}:
                continue  # released on the version itself (a release_skip or strategist reject is "off": blocked below)
            if o.get("status") == "ready" and ocand == cand:
                msr = strat_out.get(mid, (cand, "pass"))[1]
                if all_pass and msr in {"pass", "exempt"}:
                    continue
                if all_pass and msr == "need":
                    waiting.append(f"{mid} (сверка со стратегией)")  # the strategist has not judged this mate's change yet: the version waits for it
                    continue
                if all_pass:
                    blocked.append(f"{mid} (стратег: {'остановил' if msr == 'block' else 'документ не читается'})")
                    continue
                ran = set(state.data["probes"].get(f"{mid}:{cand}", [])) >= set(required)
                if not ran and not any(have.get(x, {}).get("verdict") == "FAIL" for x in required):
                    waiting.append(mid)
                    continue
            blocked.append(f"{mid} ({o.get('status')}{', ' + ocand if ocand != cand else ''})")
        return waiting, blocked
    kept = []
    for x in eligible:
        mates = train_mate_list(x[0], x[1])
        rel_x = releases.get(x[2]) if isinstance(releases.get(x[2]), dict) else {}
        if mates and all(w != "on" for *_, w in mates):
            raw = [mid for mid, o, w in mates if not left_verified(mid, o, w, x[1])]
            moved = ", ".join(f"{mid} ({'выпущена' if w == 'prod' else o.get('status')}"
                              f"{', ' + str(o.get('candidate') or '').strip() if str(o.get('candidate') or '').strip() != x[1] else ''})"
                              for mid, o, w in mates)
            if raw:
                # The version carries a mate's change that is not verified on it: never shipped as is.
                rel_x.pop("unshared", None)
                owner_wait[x[0]["id"]] = "release"
                rkey = f"recombined-rebuild:{x[0]['id']}:{x[1]}"
                if rkey in state.data["returns"]:
                    why_rb = (f"общая версия {x[1]} снова готова и несёт непроверенные изменения {', '.join(raw)} — "
                              "пересборка уже была")
                    violations.append(f"{x[0]['id']}: {why_rb}, нужен владелец")
                    qkey = f"recombined-rebuild-ignored:{x[0]['id']}:{x[1]}"
                    if qkey not in state.data["returns"]:  # a card left in ready is invisible to the owner-decision agent
                        actions.append({"type": "release_exhausted", "task_id": x[0]["id"], "key": qkey, "candidate": x[1],
                                        "why": why_rb, "note": "Конвейер: общая версия снова готова без пересборки — вопрос владельцу."})
                else:
                    actions.append({"type": "rebuild_alone", "task_id": x[0]["id"], "candidate": x[1], "key": rkey, "mates": raw,
                                    "why": f"соседи ушли с общей версии {x[1]} ({moved}), в ней непроверенные изменения "
                                           f"{', '.join(raw)}: возврат на пересборку только своего изменения поверх рабочей версии"})
                continue
            why = f"все соседи ушли с общей версии {x[1]}: {moved} — версия больше не общая, карточка выпускается как обычная"
            prev = rel_x.get("unshared") if isinstance(rel_x.get("unshared"), dict) else {}
            rel_x["unshared"] = {"at": prev.get("at") or iso(now_), "why": clip(why, 240)}
            x[3]["unshared"] = why
            kept.append(x)
            continue
        rel_x.pop("unshared", None)  # a mate is back on the version (or none left the board view): the lock holds again
        waiting, blocked = train_mates(x[0], x[1])
        if blocked:
            owner_wait[x[0]["id"]] = "release"
            violations.append(f"{x[0]['id']}: общая версия {x[1]} собрана и с {', '.join(blocked)}, а там она не подтверждена пробами — "
                              "выпуск не запускаю, нужен владелец")
        elif waiting:
            x[3]["reprobe"] = waiting
        else:
            kept.append(x)
    # Release order with aging: a card waiting for release (awaiting_release since) longer than
    # limits.release_wait_minutes (the release andon) goes before newer cards regardless of priority, oldest first;
    # the others go by priority, then by how long they wait. Without aging newly checked cards of equal or higher
    # priority would take the one free slot every tick and starve an older card.
    wait_limit = timedelta(minutes=float(cfg.limits["release_wait_minutes"]))

    def release_order(x: tuple) -> tuple:
        since = parse_ts(x[3].get("since")) or now_
        if now_ - since > wait_limit:
            return (0, since, x[0]["id"])
        return (1, PRIORITY_RANK.get(x[0].get("priority"), 9), since, prio_key(x[0]))
    for x in kept:
        if now_ - (parse_ts(x[3].get("since")) or now_) > wait_limit:
            x[3]["aged"] = True
    eligible = sorted(kept, key=release_order)
    # One release run per free slot, for up to release.batch eligible cards in release order (a release train);
    # batch = 1 is one card per run. Cards past the free slots wait for a slot. Cards a train returned on one combined
    # version (recombined there) form their own run, all together and nothing else: that version is checked for exactly
    # them, so it is deployed once, and adding another card would force yet another combined version.
    # release.news_per_release = N > 0: a run takes at most N cards that carry news (carries_news); a further news card
    # stays in pending in its release order and heads a later run (this tick when a slot is free, else the next one).
    # A recombined group over N is one version with too many news items: never shipped as is — each card rebuilds
    # only its own change (rebuild_alone, reason news_limit); back on the same version after that — the owner decides.
    size = int(cfg.release.get("batch") or 1)
    news_cap = int(cfg.release.get("news_per_release") or 0)

    def recombined_on(x: tuple) -> bool:
        return shared_recombined(releases.get(x[2]))
    chunks, pending = [], list(eligible)
    while pending:
        head = pending.pop(0)
        if recombined_on(head):
            group = [head] + [x for x in pending if x[1] == head[1] and recombined_on(x)]
            pending = [x for x in pending if x not in group]
            in_group = {x[0]["id"] for x in group}
            # News is counted over every unreleased change the version carries, not only the cards eligible this tick:
            # a mate still on the version but waiting for its window (release_not_before, deferred_until) or exhausted
            # ships on the same version later, so its news is on it too.
            off_tick = [mid for mid, o, w in train_mate_list(head[0], head[1])
                        if w == "on" and mid not in in_group and o.get("status") not in {"released", "done"}]
            with_news = ([x[0]["id"] for x in group if carries_news(cfg, x[0])]
                         + [mid for mid in off_tick if carries_news(cfg, by_id[mid])])
            if news_cap and len(with_news) > news_cap:
                why_nl = (f"общая версия {head[1]} несёт {len(with_news)} новостей ({', '.join(with_news)}), а "
                          f"release.news_per_release = {news_cap}: одним выпуском её не выпускаю")
                for x in group:
                    owner_wait[x[0]["id"]] = "release"
                    nkey = f"news-limit-rebuild:{x[0]['id']}:{x[1]}"
                    if nkey in state.data["returns"]:
                        violations.append(f"{x[0]['id']}: {why_nl}, а пересборка уже была — нужен владелец")
                        qkey = f"news-limit-rebuild-ignored:{x[0]['id']}:{x[1]}"
                        if qkey not in state.data["returns"]:
                            actions.append({"type": "release_exhausted", "task_id": x[0]["id"], "key": qkey, "candidate": x[1],
                                            "why": f"{why_nl}; пересборка уже была",
                                            "note": "Конвейер: общая версия снова готова с новостями сверх лимита — вопрос владельцу."})
                    else:
                        actions.append({"type": "rebuild_alone", "task_id": x[0]["id"], "candidate": x[1], "key": nkey,
                                        "mates": [y[0]["id"] for y in group if y is not x] + off_tick, "reason": "news_limit",
                                        "why": f"{why_nl} — возврат на пересборку только своего изменения поверх рабочей версии"})
                continue
            chunks.append(group)
            continue
        group = [head]
        news_n = int(carries_news(cfg, head[0]))
        for x in list(pending):
            if len(group) >= size:
                break
            if recombined_on(x):
                continue
            if news_cap and carries_news(cfg, x[0]):
                if news_n >= news_cap:
                    continue  # over the news limit of this run: it waits in order and heads a later run
                news_n += 1
            group.append(x)
            pending.remove(x)
        chunks.append(group)
    # Pre-assembled train (prebuild_train): a chunk of two or more checked cards on independent versions that each
    # contain production would make the release run only merge them and return them for probes (a whole release run
    # spent on a merge). lean merges them itself (git plumbing, no worktree) — at once, also while another release is in
    # flight — so the train's one combined quick probe runs before a release slot is free. One pre-assembled train at
    # a time; a refusal (conflict, admission check) is remembered per card set and the chunk goes the normal way.
    pre = state.data.get("prebuilt_train") if isinstance(state.data.get("prebuilt_train"), dict) else None
    if pre and not any(isinstance(by_id.get(m), dict) and by_id[m].get("status") == "ready"
                       and str(by_id[m].get("candidate") or "").strip() == pre.get("version") for m in pre.get("cards") or []):
        state.data.pop("prebuilt_train", None)
        pre = None
    pb_refused = state.data.get("prebuild_refused") if isinstance(state.data.get("prebuild_refused"), dict) else {}
    for k in [k for k in pb_refused if not all(str(p).split("=", 1)[0] in by_id for p in str(k).split("|"))]:
        pb_refused.pop(k, None)
    state.data["prebuild_refused"] = pb_refused
    prebuild_free = release_mode == "executor" and size > 1 and pre is None and bool(prod_version) and auto_release
    for chunk in chunks:
        if prebuild_free and len(chunk) > 1 and not any(recombined_on(x) for x in chunk):
            pb_key = "|".join(sorted(f"{x[0]['id']}={x[1]}" for x in chunk))
            why_pb = pb_refused.get(pb_key) or prebuild_check(cfg, [x[1] for x in chunk], prod_version)
            if not why_pb:
                prebuild_free = False
                for *_, rec in chunk:
                    rec["prebuild"] = True
                actions.append({"type": "prebuild_train", "task_id": chunk[0][0]["id"], "key": pb_key,
                                "cards": [{"task_id": x[0]["id"], "candidate": x[1]} for x in chunk],
                                "why": f"пробы PASS у {len(chunk)} карточек на независимых версиях поверх рабочей: собираю поезд "
                                       "заранее (слияние без выпуска), общая быстрая проба — до свободного слота выпуска"})
                continue
            if pb_key not in pb_refused:
                pb_refused[pb_key] = why_pb
                state.event("prebuild_train", cards=[x[0]["id"] for x in chunk], ok=False, why=why_pb)
        if cap_hold:
            continue  # the capacity andon holds every new release run; the chunk was only a pre-assembly candidate
        if release_budget <= 0:
            for *_, rec in chunk:
                rec["slot"] = True
            continue
        release_budget -= 1
        t, cand, key, _ = chunk[0]
        how = "исполнителем по процедуре проекта" if release_mode == "executor" else "командой проекта"
        if len(chunk) == 1:
            actions.append({"type": "release", "task_id": t["id"], "candidate": cand, "key": key,
                            "why": f"обе пробы PASS на {cand}: выпуск {how}"})
            continue
        actions.append({"type": "release", "task_id": t["id"], "candidate": cand, "key": key,
                        "cards": [{"task_id": x[0]["id"], "candidate": x[1], "key": x[2]} for x in chunk],
                        "why": f"пробы PASS у {len(chunk)} карточек: выпуск пачкой "
                               + ", ".join(f"{x[0]['id']} ({x[1]})" for x in chunk) + f" {how}"})
    state.data["awaiting_release"] = awaiting_now  # a card that left ready or changed candidate is dropped here
    # Released by the owner-decision agent without a release (decider_effect): no news, no pace, until someone edits it.
    fake_released = state.data.get("decider_released") if isinstance(state.data.get("decider_released"), dict) else {}
    for tid in [k for k, v in fake_released.items() if k not in by_id or by_id[k].get("version") != v]:
        fake_released.pop(tid, None)
    state.data["decider_released"] = fake_released

    # Released without passing probes -> gate our own cards; only report the others.
    bad_releases: set = set()
    news_since = None
    if news_on(cfg):
        # News became part of done at this moment: only releases after it owe a catch-up (no flood of old releases).
        news_since = parse_ts(state.data.get("news_since"))
        if news_since is None:
            state.data["news_since"] = iso(now_)
            news_since = now_
    else:
        state.data.pop("news_since", None)
    for t in tasks:
        if t["status"] not in {"released", "done"}:
            continue
        if t["id"] in releasing:
            # A release run is still working on this card: its effect judges what was deployed (a train card on its
            # release_candidate, possibly into hold) — gate and news wait until the run ends.
            continue
        if t["status"] == "released" and t["id"] in fake_released:
            violations.append(f"{t['id']}: released поставлен агентом решений без выпуска — новость и темп не считаю, нужен владелец")
            continue
        if strategy_rejected(t):
            continue  # closed by the strategist's reject: nothing was made, nothing to gate or announce
        if result_kind(cfg, t) and not any(str(t.get(k) or "").strip() for k in ("released_at", *RELEASE_PROOF_FIELDS)):
            # check / doc / ops: never a release — no release gate, no news. Closed without a PASS of the independent
            # verification of its result (on its result id) is reported, never reopened.
            label = WORK_KIND_LABEL[work_kind(cfg, t)]
            closed_here = seen.get(t["id"], {}).get("prev_status") in OPEN_STATUSES or t["id"] in state.data["dispatched"]
            if base_advance_wanted(t):
                violations.append(f"{t['id']}: основу без выпуска не продвигаю — вид работы «{label}» не меняет рабочую версию "
                                  "(base_advance только для изменения, закрытого «нечего выпускать»)")
            cand_s = str(t.get("candidate") or "").strip()
            verdict = str(probes_by_task.get(t["id"], {}).get(cand_s, {}).get(RESULT_PROBE, {}).get("verdict") or "") if cand_s else ""
            if str(t.get("news_title") or "").strip():
                violations.append(f"{t['id']}: вид работы «{label}», а у карточки news_title — изменение для пользователей "
                                  f"так не закрывают: выпустить ({kind_field(cfg)} = change) или hold, нужен владелец")
            if t["status"] == "released":
                violations.append(f"{t['id']}: вид работы «{label}» не выпускают, а карточка в released — закройте её как done "
                                  f"(или смените {kind_field(cfg)} на change, если изменение действительно выпущено)")
            elif closed_here and verdict != "PASS" and f"already-passing:{t['id']}:{cand_s}" not in state.data["returns"]:
                violations.append(f"{t['id']}: {label} закрыта без PASS независимой проверки результата"
                                  + (f" на {cand_s}" if cand_s else " (нет candidate — идентификатора результата)")
                                  + " — итог не считаю проверенным, статус не меняю, нужен владелец")
            continue
        if release_skipped(t):
            # Closed without a release (nothing to ship): production did not change, so no probe gate and no news.
            # A closing with no receipt at all (no PASS probes, no result, no evidence) is not checkable: reported, never
            # reopened by the line.
            evid = t.get("evidence")
            has_evidence = any(str(x).strip() for x in evid) if isinstance(evid, list) else bool(str(evid or "").strip())
            closed_here = seen.get(t["id"], {}).get("prev_status") in OPEN_STATUSES or t["id"] in state.data["dispatched"]
            have = probes_by_task.get(t["id"], {}).get(str(t.get("candidate") or "").strip(), {})
            probed = bool(required) and all(have.get(k, {}).get("verdict") == "PASS" for k in required)  # closed by a release run
            visible = [k for k in ("news_title", "news_for") if str(t.get(k) or "").strip()]
            cand_s = str(t.get("candidate") or "").strip()
            failed = sorted({k for v in probes_by_task.get(t["id"], {}).values() for k, a in v.items()
                             if k in required and str(a.get("verdict") or "").upper() == "FAIL"}) if not cand_s else []
            unproven = [k for k in required if have.get(k, {}).get("verdict") != "PASS"] if cand_s else []
            if cand_s and unproven:
                # A card with a version in the line closes without a release only after its probes passed on it (the
                # release agent's skip); otherwise a FAIL or an unchecked version would be buried as a success.
                failed_now = [k for k in unproven if have.get(k, {}).get("verdict") == "FAIL"]
                violations.append(f"{t['id']}: закрыто без выпуска на версии {cand_s} без PASS проб ({', '.join(unproven)})"
                                  + (f", FAIL: {', '.join(failed_now)}" if failed_now else "")
                                  + " — проверку не считаю успехом, статус не меняю, нужен владелец")
            elif failed:
                violations.append(f"{t['id']}: закрыто без выпуска после FAIL проб ({', '.join(failed)}) — "
                                  "проверку не считаю успехом, статус не меняю, нужен владелец")
            if visible:  # the card itself declares a user-visible change (or is a news text): it must ship, not close
                violations.append(f"{t['id']}: закрыто без выпуска («{clip(t.get('release_skip'), 80)}»), а у карточки {', '.join(visible)} — "
                                  "изменение для пользователей так не закрывают: выпустить или hold, нужен владелец")
            elif closed_here and not probed and not has_evidence and not str(t.get("result") or "").strip():
                violations.append(f"{t['id']}: закрыто без выпуска («{clip(t.get('release_skip'), 80)}»), но без result и evidence — "
                                  "проверьте, что выпускать действительно нечего")
            if base_advance_wanted(t):
                base_advance_assess(cfg, state, t, required, have, cand_s, fake_released, bad_releases, actions, violations)
            closed_at = parse_ts(t.get("updated_at"))
            if closed_here and closed_at is not None and now_ - closed_at <= timedelta(hours=24) and not base_advance_wanted(t):
                # A base advance is a change the next releases build on, so the kind was right. Otherwise:
                # the kind of work was not decided up front: the card went the change route (probes, release slot) only
                # to find nothing to ship. A hint for the next card like it, never a re-route of this one.
                hint = suggest_kind(t)
                violations.append(f"Подсказка по виду работы: {t['id']} шла как изменение и закрыта «нечего выпускать» — "
                                  + (f"похоже на {kind_field(cfg)} = \"{hint}\" ({WORK_KIND_LABEL[hint]})" if hint
                                     else f"для такой работы ставьте {kind_field(cfg)} = check, doc или ops")
                                  + " при постановке: тогда одна проверка результата и готово, без проб продукта и выпуска")
            continue
        cand = str(t.get("candidate") or "").strip()
        # A card a release train shipped is judged on the version it shipped (release_candidate): PASS of every required
        # probe there, or the conveyor's recorded train cover (release_cover). Any other card keeps the one-card rule:
        # PASS on its candidate.
        train_rel = releases.get(f"{t['id']}:{cand}") if isinstance(releases.get(f"{t['id']}:{cand}"), dict) else {}
        rc = (str(t.get("release_candidate") or t.get("released_candidate") or "").strip() or cand) if train_rel.get("train") else cand
        have = probes_by_task.get(t["id"], {}).get(rc, {}) if rc else {}
        missing = [k for k in required if have.get(k, {}).get("verdict") != "PASS"]
        if missing and rc and train_rel.get("train") and release_cover(t, probes_by_task, required, train_rel):
            missing = []
        observed_release = seen.get(t["id"], {}).get("prev_status") in {"open", "in_progress", "ready", "hold", "not_verified"}
        ours = t["id"] in state.data["dispatched"] or any(k.startswith(f"{t['id']}:") for k in state.data["probes"])
        if required and missing and (observed_release or ours):
            bad_releases.add(t["id"])
        if required and missing and observed_release:
            key = f"gate:{t['id']}:{rc or 'none'}"
            if key in state.data["returns"]:
                pass
            elif ours and t["status"] == "released":
                actions.append({"type": "gate", "task_id": t["id"], "key": key, "candidate": cand,
                                "why": "выпущено без PASS проб: " + ", ".join(missing) + (" и без candidate" if not cand else "")
                                       + (f" на выпущенной версии {rc}" if rc != cand else "")})
            else:
                violations.append(f"{t['id']}: {t['status']} без PASS проб ({', '.join(missing)}) — карточка вне конвейера, статус не меняю")
        # News after release.
        if cfg.news.get("mode") == "draft":
            if t["status"] == "released" and cfg.news.get("enabled", True) and not t.get("news") and t["id"] not in state.data["news"] \
                    and observed_release:
                if not required or not missing:
                    actions.append({"type": "news", "task_id": t["id"], "candidate": cand, "why": "выпуск без новости"})
        elif news_on(cfg) and (not required or not missing):
            news_gate(cfg, state, t, by_id, seen.get(t["id"], {}), observed_release or ours, news_since, now_,
                      actions, violations, news_counts, news_due)

    if news_on(cfg) and news_counts["skips"] > int(cfg.news["skip_limit"]):
        violations.append(f"news_skip за 24 ч: {news_counts['skips']} при лимите news.skip_limit {cfg.news['skip_limit']} — "
                          "проверьте, что изменения действительно не видны пользователям")
    # Redispatch within the WIP slot: our in_progress cards with no live executor (bounded by executor_retries).
    running_exec = [r for r in state.data["runs"].values() if r.get("role") == "executor" and r.get("status") == "running"]
    exec_budget = max(0, lim_ip - len(running_exec))
    for t in in_progress:
        tid = t["id"]
        d = state.data["dispatched"].get(tid)
        ours = d is not None or t.get("lead") == cfg.actor
        if not ours or any(r.get("task_id") == tid for r in running_exec):
            continue
        if d is None:
            d = state.data["dispatched"][tid] = {"retries": 0, "at": iso(), "needs_retry": True, "returns": 0}
        if not d.get("needs_retry"):
            continue
        if int(d.get("retries", 0)) > int(cfg.limits["executor_retries"]):
            continue  # reap() already handed the card to the owner
        if exec_budget <= 0 or not accounts_ok:
            violations.append(f"{tid}: ждёт повторной выдачи, слот исполнителя занят")
            continue
        exec_budget -= 1
        actions.append({"type": "redispatch", "task_id": tid, "why": f"повторная выдача исполнителю (попытка {d.get('retries', 0) + 1})"})
    # Ready cards whose probes all ran but did not all pass and none failed -> stuck; hand to the owner.
    for t in ready:
        cand = str(t.get("candidate") or "").strip()
        if not cand:
            continue
        have = probes_by_task.get(t["id"], {}).get(cand, {})
        attempted = set(state.data["probes"].get(f"{t['id']}:{cand}", []))
        req = required_for(cfg, t)
        if req and attempted >= set(req) and not all(have.get(k, {}).get("verdict") == "PASS" for k in req) \
                and not any(have.get(k, {}).get("verdict") == "FAIL" for k in req):
            unverified = [k for k in req if have.get(k, {}).get("verdict") != "PASS"]
            key = f"probe-blocked:{t['id']}:{cand}"
            owner_wait[t["id"]] = "probes"
            if key not in state.data["returns"]:
                actions.append({"type": "probe_blocked", "task_id": t["id"], "key": key, "candidate": cand,
                                "why": "пробы не подтвердили карточку: " + ", ".join(f"{k} НЕ ПРОВЕРЕНО" for k in unverified)})
    # Holds whose remaining part is executor work (systemic, or addressed to the executor) go back to the queue once;
    # a second time is a question to the card owner (asked above).
    external_note = " · метка external противоречит адресату: в нём нет человека, только исполнитель"
    for t in self_repeats:
        systemic = t.get("hold_resolution") == "systemic"
        violations.append(f"{t['id']}: {'системное удержание' if systemic else 'удержание на себя'} повторилось после возврата в очередь — нужен человек"
                          + (external_note if t.get("hold_resolution") == "external" else ""))
    for t in self_holds:
        systemic = t.get("hold_resolution") == "systemic"
        violations.append(f"{t['id']}: удержание на себя (адресат — исполнитель): это незавершённая работа, а не вопрос людям"
                          + (external_note if t.get("hold_resolution") == "external" else ""))
        actions.append({"type": "reopen", "task_id": t["id"], "key": f"reopen:{t['id']}:{t.get('version')}",
                        "why": "удержание системное: остаток — работа исполнителя" if systemic else "удержание на себя: остаток — работа исполнителя"})
    # Finished release/decider runs that broke a rule or achieved nothing stay visible for agents_recent_hours
    # (a release failure only until the card is released after all).
    recent_cut = now_ - timedelta(hours=float(cfg.limits["agents_recent_hours"]))
    for r in state.data["runs"].values():
        if not isinstance(r, dict) or not r.get("violation"):
            continue
        ended = parse_ts(r.get("ended_at"))
        if ended is None or ended < recent_cut:
            continue
        if r.get("role") == "release" and not release_warning_current(r, by_id):
            continue
        violations.append(str(r["violation"]))
    # Definition of ready: a card without an acceptance criterion is a question to its author, not work.
    # A planner card (proposed_by "*-planner", or created during a planner run per reap()) waits
    # limits.plan_grace_minutes after the later of proposed_at and first observation: the owner's veto window cannot be
    # skipped by a stale, zone-less or invented proposed_at. Cards over planner.max_cards wait for the owner.
    dispatchable, proposed = [], []
    grace = timedelta(minutes=float(cfg.limits["plan_grace_minutes"]))
    planner_cards = state.data.get("planner_cards") if isinstance(state.data.get("planner_cards"), dict) else {}
    for tid in [k for k in planner_cards if k not in by_id]:
        planner_cards.pop(tid, None)  # the card left the board
    state.data["planner_cards"] = planner_cards
    criterion_fields = cfg.raw["board"]["criterion_fields"]
    board_by_id = {x["id"]: x for x in data.get("tasks", []) if isinstance(x, dict) and x.get("id")}
    after_waits: dict = {}  # queue card id -> ids it waits for (field after): not dispatched, not counted as queue
    for t in queue:
        waits, missing = after_blockers(t, board_by_id, seen, now_)
        if missing:
            violations.append(f"{t['id']}: в поле after указана карточка {', '.join(missing)}, которой нет на доске или она снята "
                              "(rejected) — не выдаю, исправьте after")
            continue
        cycle = after_cycle(t, board_by_id) if waits else []
        if cycle:
            violations.append(f"{t['id']}: цикл в поле after ({' → '.join([t['id'], *cycle])}) — ни одна карточка цикла не "
                              "стартует, исправьте after")
        if waits:
            after_waits[t["id"]] = waits
            continue
        if not any(str(t.get(f) or "").strip() if not isinstance(t.get(f), list) else t.get(f) for f in criterion_fields):
            asks.append({"task_id": t["id"], "title": t.get("title", ""), "to": human_addressee(t.get("owner"), exec_pat, "автор задачи"),
                         "need": "сформулируйте критерий приёмки: что изменится для пользователя и как это проверить (поля: " + ", ".join(criterion_fields) + ")",
                         "due": (t.get("due") or "")[:16], "overdue": False, "resolution": "criterion",
                         "due_at": parse_ts(t.get("due")),
                         "due_unparsed": bool(str(t.get("due") or "").strip()) and parse_ts(t.get("due")) is None})
            continue
        pc = planner_cards.get(t["id"]) if isinstance(planner_cards.get(t["id"]), dict) else None
        if pc is not None and pc.get("excess") and t.get("version") == pc.get("version"):
            violations.append(f"{t['id']}: планировщик предложил сверх лимита planner.max_cards ({cfg.planner.get('max_cards')}) — "
                              "не выдаю, пока владелец не решит (отредактируйте карточку или снимите её с open)")
            continue
        strat_waits = False
        if strat_on:
            si = strategy_input_state(cfg, t, seen.get(t["id"]))
            if si == "reopened":
                violations.append(f"{t['id']}: стратег отклонил карточку ({clip(t.get('strategy_why') or '?', 100)}), человек вернул её "
                                  "в очередь — выдаю по его решению")
            elif si == "need" and not strat_gate:
                violations.append(f"{t['id']}: не сверена со стратегией — [enforce] strategy выключен, выдача идёт")
            elif si == "need":
                strat_waits = True
                key_i = f"in:{t['id']}:{strategy_crit(cfg, t)}"
                if strat_broken:
                    pass  # fail closed: the violation below names the document
                elif int(strat_tries.get(key_i, 0)) >= STRATEGY_TRIES and f"strategy-stuck:{key_i}" in state.data["returns"]:
                    # The owner's hold was answered back to open without a verdict (and without a new criterion): the
                    # gate stays closed — a fresh round for the strategist, and the owner again if it still has none.
                    strat_tries.pop(key_i, None)
                    state.data["returns"].pop(f"strategy-stuck:{key_i}", None)
                    strat_need_in.append(t)
                elif int(strat_tries.get(key_i, 0)) >= STRATEGY_TRIES:
                    hkey = f"strategy-stuck:{key_i}"
                    violations.append(f"{t['id']}: стратег {STRATEGY_TRIES} раза не вынес вердикт по карточке — нужен владелец")
                    if hkey not in state.data["returns"]:
                        actions.append({"type": "strategy_hold", "task_id": t["id"], "key": hkey,
                                        "why": "стратег не вынес вердикт по карточке",
                                        "fields": {"status": "hold", "blocker_owner": strategy_owner(cfg), "hold_resolution": "mixed",
                                                   "due": iso(now_ + timedelta(days=1)), "escalated_to_owner": "yes",
                                                   "escalation_reason": "Стратег не вынес вердикт по карточке.",
                                                   "blocker": clip(f"Конвейер: стратег {STRATEGY_TRIES} раза не вынес вердикт, ведёт ли карточка "
                                                                   "к миссии, видению и стратегии проекта. Решить: принять (strategy_verdict = "
                                                                   "accept, статус open), переписать критерий или снять карточку.", 500)}})
                    continue
                else:
                    strat_need_in.append(t)
        if str(t.get("proposed_by") or "").endswith("-planner") or str(t.get("proposed_by") or "") in {rnd_actor(cfg), kaizen_actor(cfg)} \
                or pc is not None:  # planner, R&D and loss-analysis proposals: the owner's veto window first
            if pc is not None and not str(t.get("proposed_by") or "").endswith("-planner"):
                violations.append(f"{t['id']}: карточка создана во время запуска "
                                  + ("исследования R&D" if pc.get("source") == "rnd" else "планировщика")
                                  + " без proposed_by — держу паузу как для предложения")
            first = parse_ts(seen.get(t["id"], {}).get("first_seen")) or now_
            at = parse_ts(t.get("proposed_at"))
            if at is None or at > now_ + timedelta(minutes=5):
                violations.append(f"{t['id']}: proposed_at {'в будущем' if at else 'не распознано'} "
                                  f"({clip(t.get('proposed_at') or 'пусто', 40)}); пауза отсчитана от первого наблюдения {local_hm(first, now_)}")
                at = first
            at = max(at, first)  # a past proposed_at never shortens the window below what the owner could see
            if now_ < at + grace:
                proposed.append({"task_id": t["id"], "title": t.get("title", ""), "starts_at": iso(at + grace),
                                 "starts": local_hm(at + grace, now_)})
                continue
        if strat_waits:
            strat_wait.append(t)  # would be pulled now, but the strategist has not checked it yet
            continue
        dispatchable.append(t)
    if strat_broken and (strat_wait or strat_need_out):
        violations.append(f"Стратегия: {strat_broken} — сверка невозможна, новые карточки не выдаю и выпуск не запускаю "
                          "(исправьте strategy.path или выключите [strategy])")
    # Dispatch: free slot -> first queue card, pull not push (no dispatch while the check column is full).
    # With an automatic release a card whose probes all passed has left the check stage (it waits for or is in the
    # release slot, which has its own limit and andon): it does not hold a check place.
    in_release = {v["task_id"] for v in awaiting_now.values()} if auto_release else set()
    checking = [t for t in ready if t["id"] not in in_release]
    free = min(lim_ip - len(in_progress), exec_budget)
    if free > 0 and dispatchable and len(checking) >= lim_ready:
        violations.append(f"Очередь ждёт ({len(dispatchable)}): колонка проверки полна ({len(checking)}/{lim_ready})")
    elif free > 0 and dispatchable and accounts_ok:
        t = dispatchable[0]
        actions.append({"type": "dispatch", "task_id": t["id"], "why": f"свободен слот ({len(in_progress)}/{lim_ip}), первая в очереди"})
    elif free <= 0 and dispatchable:
        violations.append(f"Очередь ждёт ({len(dispatchable)}): слот занят {', '.join(x['id'] for x in in_progress) or 'исполнителем'}")
    elif free > 0 and strat_wait and not dispatchable:
        violations.append(f"Очередь ждёт ({len(strat_wait)}): сверка со стратегией — " + ", ".join(x["id"] for x in strat_wait[:5]))
    # Stalled executors.
    for rid, r in state.data["runs"].items():
        if r.get("status") != "running" or (rid in stale_probes and cfg.enforced("probe")):
            continue  # a stale probe is cancelled above: a second kill action would escalate to KILL in the same tick
        _last, minutes, hard = run_signals(r, by_id.get(r.get("task_id") or ""), now_)
        cmd_release = r.get("role") == "release" and r.get("mode") == "cmd"
        if cmd_release and hard > float(cfg.limits["max_minutes"]):
            # A deploy may be quiet for long (build, migration): never stall-killed mid-switch, only past max_minutes.
            actions.append({"type": "kill", "run_id": rid, "task_id": r.get("task_id"),
                            "why": f"команда выпуска дольше {int(hard)} мин (limits.max_minutes)"})
        elif cmd_release:
            pass
        elif r.get("role") == "rnd":
            # The R&D lab has its own time budget (rnd.max_minutes), never the line's max_minutes.
            if hard > float(cfg.rnd["max_minutes"]):
                actions.append({"type": "kill", "run_id": rid, "task_id": r.get("task_id"),
                                "why": f"исследование R&D дольше {int(hard)} мин (rnd.max_minutes {float(cfg.rnd['max_minutes']):g})"})
            elif minutes > float(cfg.limits["stall_minutes"]):
                actions.append({"type": "kill", "run_id": rid, "task_id": r.get("task_id"),
                                "why": f"исследование R&D без вывода {int(minutes)} мин (всего {int(hard)} мин)"})
        elif r.get("role") == "kaizen":
            # Loss analysis has its own time budget (kaizen.max_minutes).
            if hard > float(cfg.kaizen["max_minutes"]):
                actions.append({"type": "kill", "run_id": rid, "task_id": r.get("task_id"),
                                "why": f"разбор потерь дольше {int(hard)} мин (kaizen.max_minutes {float(cfg.kaizen['max_minutes']):g})"})
            elif minutes > float(cfg.limits["stall_minutes"]):
                actions.append({"type": "kill", "run_id": rid, "task_id": r.get("task_id"),
                                "why": f"разбор потерь без вывода {int(minutes)} мин (всего {int(hard)} мин)"})
        elif r.get("role") in {"executor", "planner", "release", "decider", "strategist"} and (minutes > float(cfg.limits["stall_minutes"]) or hard > float(cfg.limits["max_minutes"])):
            who = {"executor": "исполнитель без записи на доску", "planner": "планировщик без вывода",
                   "release": "выпуск без вывода и записи", "decider": "агент решений без вывода",
                   "strategist": "стратег без вывода"}[r["role"]]
            actions.append({"type": "kill", "run_id": rid, "task_id": r.get("task_id"),
                            "why": f"{who} {int(minutes)} мин (всего {int(hard)} мин)"})
        elif r.get("role") != "executor" and hard > float(cfg.limits["max_minutes"]):
            actions.append({"type": "kill", "run_id": rid, "task_id": r.get("task_id"), "why": f"проба дольше {int(hard)} мин"})

    # Asks inbox: one group per human addressee; the most overdue addressee first.
    def due_key(d):
        return (d is None, d or now_)
    # With [people], an ask naming configured people goes to each of them (counted once in totals); the rest keep
    # string grouping. People sections come first.
    pats = people_patterns(cfg)
    person_groups: dict = {}
    groups: dict = {}
    for q in asks:
        q["addressee"] = addressee_name(q["to"])
        q["people"] = people_in(q["to"], pats)
        for name in q["people"]:
            person_groups.setdefault(name, {"name": name, "items": [], "person": True})["items"].append(q)
        if not q["people"]:
            g = groups.setdefault(q["addressee"].casefold(), {"name": q["addressee"], "items": [], "person": False})
            g["items"].append(q)
    for g in (*person_groups.values(), *groups.values()):
        g["items"].sort(key=lambda q: (not q["overdue"], due_key(q.get("due_at")), q["task_id"]))
        if not g["person"]:
            g["name"] = g["items"][0]["addressee"]  # display form of the most urgent item
        g["overdue"] = sum(1 for q in g["items"] if q["overdue"])
        g["earliest"] = min((q["due_at"] for q in g["items"] if q.get("due_at")), default=None)

    def group_key(g):
        return (-g["overdue"], due_key(g["earliest"]), g["name"].casefold())
    ask_groups = sorted(person_groups.values(), key=group_key) + sorted(groups.values(), key=group_key)
    assert sum(len(g["items"]) for g in groups.values()) == sum(1 for q in asks if not q["people"]), "asks inbox lost an ask"
    overdue_asks = [q for q in asks if q["overdue"]]
    escalate_h = float(cfg.limits["escalate_hours"])
    escalated = sorted((q for q in overdue_asks if (now_ - q["due_at"]) > timedelta(hours=escalate_h)), key=lambda q: q["due_at"])
    escalation = None
    if escalated:
        q = escalated[0]
        escalation = (f"Просрочено {len(escalated)} вопросов дольше {escalate_h:g} ч: самый старый {q['task_id']} → {q['addressee']}"
                      f" (срок {q['due']})")

    # Board throughput: released/done cards by their released_at. A card that only carries updated_at counts by it
    # (for throughput only, never for lead time); a present but unparseable date is unknown and reported.
    # The hourly pace (throughput andon) counts only a real release time: the card's released_at, else the moment the
    # technologist saw the card become released (an observed transition) — never updated_at, which a later news write moves.
    released_24h = released_7d = released_unparsed = released_1h = 0
    closed_no_release: list = []
    closed_by_kind_ids: list = []
    closed_by_kind_by: dict = {}
    for t in tasks:
        if t["status"] not in {"released", "done"} or (t["status"] == "released" and t["id"] in fake_released):
            continue
        raw_at = str(t.get("released_at") or "").strip()
        if strategy_rejected(t):
            continue  # rejected by the strategist: not a release, not a closing by kind
        if news_text_card(cfg, t) or (not raw_at and str(t.get("news_for") or "").strip()):
            continue  # a catch-up news text (no code shipped): not a release in throughput or pace
        if result_kind(cfg, t) and not any(str(t.get(k) or "").strip() for k in ("released_at", *RELEASE_PROOF_FIELDS)):
            # check / doc / ops: done by its verified result, never a release in throughput, pace or «на сайте»
            closed_at = parse_ts(t.get("updated_at"))
            if t["status"] == "done" and closed_at is not None and now_ - closed_at <= timedelta(hours=24):
                closed_by_kind_ids.append(t["id"])
                kind_n = work_kind(cfg, t)
                closed_by_kind_by[kind_n] = closed_by_kind_by.get(kind_n, 0) + 1
            continue
        if release_skipped(t):  # closed without a release: shown apart, never a release in throughput or pace
            closed_at = parse_ts(t.get("updated_at"))
            if closed_at is not None and now_ - closed_at <= timedelta(hours=24):
                closed_no_release.append(t["id"])
            continue
        at = parse_ts(raw_at) if raw_at else parse_ts(t.get("updated_at"))
        if at is None or at > now_ + timedelta(hours=1):
            released_unparsed += 1
            continue
        released_24h += (now_ - at) <= timedelta(hours=24)
        released_7d += (now_ - at) <= timedelta(days=7)
        rec = seen.get(t["id"], {})
        pace_at = at if raw_at else parse_ts(rec.get("released_at")) if rec.get("prev_status") in OPEN_STATUSES else None
        released_1h += pace_at is not None and (now_ - pace_at) <= timedelta(hours=1)
    target = float(cfg.limits["target_releases_per_hour"])
    ticking_since = parse_ts(state.data.get("ticking_since"))
    pace_on = target > 0 and ticking_since is not None and now_ - ticking_since >= timedelta(minutes=60)
    andon_pace = pace_on and released_1h < target
    # The pace counts released TASKS (a train of three is three), the release runs that shipped them are shown apart.
    release_runs_1h = sum(1 for r in (state.data.get("runs") or {}).values()
                          if isinstance(r, dict) and r.get("role") == "release" and r.get("status") != "running"
                          and parse_ts(r.get("ended_at")) is not None and now_ - parse_ts(r.get("ended_at")) <= timedelta(hours=1))

    # Owner-decision agent: asks addressed to the owner (decider.owner_names or the generic fallbacks), minus those
    # already handed to it at their current version (escalated or left alone) until someone else edits the card.
    decide_ids, owner_asks, escalated_n = [], 0, 0
    decider_seen = state.data.get("decider_seen") if isinstance(state.data.get("decider_seen"), dict) else {}
    for tid in [k for k in decider_seen if k not in by_id]:
        decider_seen.pop(tid, None)
    state.data["decider_seen"] = decider_seen
    # The owner changed the standing rules: every ask already handed over (escalated or left alone) is looked at once
    # more under the new rules — changing the rules is how the owner says "decide these yourselves".
    rules_digest = sha(json.dumps(list((cfg.raw.get("authorizations") or {}).get("rules") or []), ensure_ascii=False))
    if state.data.get("decider_rules") not in (None, rules_digest):
        decider_seen.clear()
        state.data["decider_rules_changed_at"] = iso(now_)
    state.data["decider_rules"] = rules_digest
    rules_changed_at = parse_ts(state.data.get("decider_rules_changed_at"))
    listed: set = set()
    for g in ask_groups:
        for q in g["items"]:
            t = by_id.get(q["task_id"])
            if id(q) in listed or t is None or not is_owner_ask(cfg, q):
                continue
            listed.add(id(q))
            owner_asks += 1
            q["escalated"] = str(t.get("escalated_to_owner") or "").strip().lower() in {"yes", "true", "1", "да"}
            escalated_n += q["escalated"]
            if not cfg.decider["enabled"]:
                continue
            seen_version = decider_seen.get(t["id"], "absent")
            if seen_version != "absent" and (seen_version == t.get("version") or str(t.get("actor") or "") == decider_actor):
                decider_seen[t["id"]] = t.get("version")  # its own later write is not "someone else changed it"
                continue
            escalated_at = parse_ts(t.get("updated_at"))
            if seen_version == "absent" and q["escalated"] and not (rules_changed_at and escalated_at and escalated_at < rules_changed_at):
                decider_seen[t["id"]] = t.get("version")  # escalated before this state knew it: stays with the owner
                continue
            decider_seen.pop(t["id"], None)
            if t["id"] not in decide_ids:
                decide_ids.append(t["id"])
    decider_why = decider_gate(cfg, state, now_, decide_ids, accounts_ok)
    if decider_why is None:
        batch = decide_ids[: int(cfg.decider["batch"])]
        actions.append({"type": "decide", "task_ids": batch,
                        "why": f"вопросов владельцу без решения {len(decide_ids)}: пакет {', '.join(batch)}"})

    # Strategist: one run checks a batch — releases first (closest to production), then open cards in priority order.
    strategist_why = strategist_gate(cfg, state, now_, len(strat_need_in) + len(strat_need_out), accounts_ok, strat_broken) \
        if strat_on else "выключен"
    if strat_on and strategist_why is None:
        size = int(cfg.strategy["batch"])
        outs = strat_need_out[:size]
        ins = strat_need_in[: size - len(outs)]
        actions.append({"type": "strategize", "task_ids": [t["id"] for t in ins],
                        "releases": [{"task_id": t["id"], "candidate": c} for t, c in outs],
                        "why": "сверка со стратегией: " + ", ".join(
                            [f"выпуск {t['id']} ({c})" for t, c in outs] + [f"вход {t['id']}" for t in ins])})
    strat_moving = strat_on and not strat_broken and (strategist_why is None or strategist_why == "уже работает"
                                                       or str(strategist_why).startswith("пауза"))
    # Gate andon: a gate role stopped by its daily cap or by paused accounts while work waits on it stops that work
    # silently (no idle andon while other cards move): name the role, the cause, what waits and since when.
    strat_waiting = list(dict.fromkeys([t["id"] for t, _ in strat_need_out] + [t["id"] for t in strat_need_in]))
    gate_andons = [x for x in (
        gate_andon(state, now_, "strategist",
                   ("выпуск и очередь ждут" if strat_need_out and strat_need_in else "выпуск ждёт" if strat_need_out
                    else "очередь ждёт") + " стратега",
                   strategist_why if strat_on else None, strat_waiting, "ждут сверки",
                   "strategy.strategy_per_day", cfg.strategy["strategy_cooldown_minutes"], "strategy.strategy_cooldown_minutes"),
        gate_andon(state, now_, "decider", "вопросы владельцу ждут агента решений",
                   decider_why if cfg.decider.get("enabled") else None, decide_ids, "ждут решения",
                   "limits.decide_per_day", cfg.limits["decide_cooldown_minutes"], "limits.decide_cooldown_minutes"),
    ) if x]

    # Andon: nothing flows (no card in work, no ready card the line still works on, nothing dispatchable, no live run)
    # for longer than idle_minutes. Ready cards waiting only for the owner, planner proposals in their grace window and
    # a live planner run are not flow: the idle clock keeps running (the planner's own guards keep it to one run).
    running_any = any(r.get("status") == "running" and r.get("role") not in {"planner", "decider", "rnd", "kaizen"} for r in state.data["runs"].values())
    flowing_ready = [t for t in ready if t["id"] not in owner_wait]
    # Queue work counts as flow only while it can be pulled: behind a full check column it stands like everything else.
    ready_full = len(checking) >= lim_ready
    pullable = (dispatchable + (strat_wait if strat_moving else [])) if not ready_full else []
    idle_minutes = None
    if in_progress or flowing_ready or pullable or running_any:
        state.data["idle_since"] = None
    else:
        since = parse_ts(state.data.get("idle_since"))
        if since is None:
            state.data["idle_since"] = iso(now_)
            since = now_
        idle_minutes = max(0, int((now_ - since).total_seconds() // 60))
    criterion_asks = sum(1 for q in asks if q["resolution"] == "criterion")
    idle_for = (now_ - parse_ts(state.data["idle_since"])) if idle_minutes is not None else None
    andon = idle_for is not None and idle_for > timedelta(minutes=float(cfg.limits["idle_minutes"]))
    release_waits = sum(1 for v in owner_wait.values() if v == "release")
    window_waits = sum(1 for v in owner_wait.values() if v == "window")
    probe_waits = sum(1 for v in owner_wait.values() if v == "probes")
    awaiting = []
    for rec in awaiting_now.values():
        since = parse_ts(rec["since"]) or now_
        awaiting.append({**rec, "minutes": max(0, int((now_ - since).total_seconds() // 60)), "since_hm": local_hm(since, now_)})
    awaiting.sort(key=lambda x: (-x["minutes"], x["task_id"]))
    release_wait = float(cfg.limits["release_wait_minutes"])
    overdue_release = [x for x in awaiting if now_ - parse_ts(x["since"]) > timedelta(minutes=release_wait) and not x.get("live")]
    andon_release = bool(overdue_release)
    head = list(gate_andons)  # the most specific stop first: which gate role holds which cards
    if andon_release:
        why_wait = {"release": "попытки выпуска исчерпаны, решает владелец", "window": "ждёт окна выпуска"}
        head.append(("АНДОН: проверено, но не выпущено: " if auto_release else "АНДОН: проверено и ждёт решения о выпуске: ")
                    + "; ".join(f"{x['task_id']} с {x['since_hm']} ({x['minutes']} мин"
                                + (f", {x.get('capacity') or x.get('strategy') or why_wait.get(owner_wait.get(x['task_id']), 'ждёт слота выпуска')})" if auto_release else ")")
                                for x in overdue_release))
    if andon:
        head.append(f"АНДОН: линия стоит {str(idle_minutes // 60) + ' ч' if idle_minutes >= 60 else 'менее часа'} — {'очередь не может двигаться' if dispatchable else 'очередь ждёт сверки со стратегией' if strat_wait else 'нет работы в очереди'}; причины: удержаний у людей {hold_asks}, "
                    f"на себя {len(self_holds)}, без критерия {criterion_asks}, отложено {len(deferred)}, ждут вашего решения о выпуске {release_waits}"
                    + (f", выпуск ждёт окна {window_waits}" if window_waits else "")
                    + (f", ждут решения по пробам {probe_waits}" if probe_waits else "")
                    + (f", предложено и ждёт паузы {len(proposed)}" if proposed else "")
                    + (f", ждут стратега {len(strat_wait)} (стратег: {strategist_why or 'запуск'})" if strat_wait else "")
                    + (f", очередь ждёт места в проверке {len(dispatchable)} (колонка {len(checking)}/{lim_ready})" if dispatchable else ""))
    if andon_pace:
        head.append(f"АНДОН темпа: за скользящий час выпущено задач {released_1h} (прогонов выпуска {release_runs_1h}) при цели {target:g}")
    # Planner: an empty line asks a one-off planner to propose next cards from the project's sources.
    min_queue = int(cfg.planner.get("min_queue") or 0)
    low_queue = min_queue > 0 and len(dispatchable) + len(strat_wait) < min_queue
    planner_why = planner_gate(cfg, state, now_, idle_for, dispatchable + strat_wait, proposed, accounts_ok,
                               f"{len(checking)}/{lim_ready}" if ready_full else "", low=low_queue)
    if planner_why is None:
        if low_queue and idle_for is None:
            why = f"в очереди {len(dispatchable)} при минимуме {min_queue}"
        elif low_queue and dispatchable:
            why = f"линия стоит {fmt_minutes(idle_for.total_seconds() / 60)}, в очереди {len(dispatchable)} при минимуме {min_queue}"
        else:
            why = f"линия стоит {fmt_minutes(idle_for.total_seconds() / 60)}, очередь пуста"
        actions.append({"type": "plan", "low": low_queue and bool(dispatchable or idle_for is None), "queue": len(dispatchable),
                        "why": f"{why}: планировщик предложит до {cfg.planner['max_cards']} карточек"})
    if escalation:
        head.append(escalation)
    violations[:0] = head  # the line-level signals stay visible ahead of per-card violations
    # R&D lab: last, after every conveyor action of this tick — it only takes what the conveyor leaves (accounts),
    # never an executor, probe or release slot.
    # Loss analysis (kaizen): before the lab, after the line — it takes only what the conveyor leaves (accounts).
    kaizen_batch = kaizen_pending(cfg, state) if kaizen_on(cfg) else []
    kaizen_why = kaizen_gate(cfg, state, now_, kaizen_batch, accounts_ok, actions)
    if kaizen_why is None and kaizen_batch:
        actions.append({"type": "kaizen", "incidents": [k for k, _ in kaizen_batch],
                        "why": f"разбор потерь: {len(kaizen_batch)} случ. — " + ", ".join(clip(k, 60) for k, _ in kaizen_batch[:3])})
    rnd_charter_now = rnd_charter(cfg) if rnd_on(cfg) else None
    rnd_study = rnd_next(cfg, state, rnd_charter_now) if rnd_charter_now is not None and not rnd_charter_now["error"] else None
    rnd_why = rnd_gate(cfg, state, now_, rnd_charter_now, rnd_study, accounts_ok, actions)
    if rnd_why is None and rnd_study is not None:
        actions.append({"type": "rnd", "study": rnd_study,
                        "why": f"R&D: исследование {rnd_label(rnd_study)} — {clip(rnd_study['title'], 80)}"})

    # Metrics.
    released = [(k, v) for k, v in seen.items() if v.get("released_at") and v.get("started_at")]
    lead = []
    for _, v in released:
        a, b = parse_ts(v["started_at"]), parse_ts(v["released_at"])
        if a and b and b > a:
            lead.append((b - a).total_seconds() / 3600)
    metrics = {
        "in_progress": len(in_progress), "ready": len(ready), "holds": len(holds), "holds_external": hold_asks,
        "self_holds": len(self_holds), "asks": len(asks), "asks_overdue": len(overdue_asks),
        "addressees": len(ask_groups), "people_with_asks": len(person_groups), "idle_minutes": idle_minutes, "andon": andon,
        "released_24h": released_24h, "released_7d": released_7d, "released_unparsed": released_unparsed,
        "deferred": len(deferred), "queue": len(queue), "released_seen": len(released),
        "lead_hours_median": round(sorted(lead)[len(lead) // 2], 1) if lead else None,
        "returns": len(state.data["returns"]), "executor_waits": len(executor_waits),
        "awaiting_release": len(awaiting), "awaiting_release_minutes": max((x["minutes"] for x in awaiting), default=None),
        "andon_release": andon_release, "awaiting_probes_decision": probe_waits, "proposed": len(proposed),
        "andon_gate": bool(gate_andons), "gate_andons": gate_andons,
        "planner": planner_why or "запуск",
        "rnd": (rnd_why or "запуск") if rnd_on(cfg) else "выключен",
        "rnd_line": rnd_line(cfg, state, rnd_why, rnd_study) if rnd_on(cfg) else "",
        "kaizen": (kaizen_why or "запуск") if kaizen_on(cfg) else "выключен",
        "kaizen_line": kaizen_line(cfg, state, kaizen_why, kaizen_batch) if kaizen_on(cfg) else "",
        "capacity_low": capacity_low(cfg, state),
        "released_1h": released_1h, "release_runs_1h": release_runs_1h, "target": target, "andon_pace": andon_pace,
        "closed_no_release_24h": len(closed_no_release), "closed_no_release_ids": closed_no_release[:10],
        "closed_by_kind_24h": len(closed_by_kind_ids), "closed_by_kind_ids": closed_by_kind_ids[:10],
        "closed_by_kind_24h_by": closed_by_kind_by,
        "owner_asks": owner_asks, "escalated": escalated_n, "decider": decider_why or "запуск",
        "release_mode": release_mode,
        "news_mode": cfg.news.get("mode") if cfg.news.get("enabled") else "выключены",
        "news_missing": news_counts["missing"], "news_publishing": news_counts["publishing"], "news_skips_24h": news_counts["skips"],
        "pace": ("выключен" if target <= 0 else "разогрев: технолог работает меньше часа" if not pace_on
                 else f"{released_1h} задач за час (прогонов выпуска {release_runs_1h}) при цели {target:g}"),
    }
    sc = strategy_counts(state, now_)
    metrics["after_waits"] = after_waits
    metrics.update({"strategist": strategist_why or "запуск", "strategy_waits_in": len(strat_wait),
                    "strategy_wait_ids": [t["id"] for t in strat_wait][:20],
                    "strategy_waits_release": sum(1 for x in awaiting_now.values() if x.get("strategy") == "ждёт сверки со стратегией"),
                    "strategy_rejected_24h": sc["reject"], "strategy_rewritten_24h": sc["rewrite"],
                    "strategy_blocked_releases_24h": sc["block"], "strategy_reworked_24h": sc["rework"]})
    return Assessment(tasks, in_progress, ready, holds, holds_unparked, deferred, queue, asks, violations, actions,
                      probes_by_task, fails, metrics, ask_groups, awaiting, proposed, bad_releases, news_due)


def planner_gate(cfg: Config, state: State, now_: datetime, idle_for: timedelta | None, dispatchable: list,
                 proposed: list, accounts_ok: bool, ready_full: str = "", low: bool = False) -> str | None:
    """None when a planner run may start now; otherwise why not (shown in metrics["planner"]). One run at a time,
    not before limits.plan_after_minutes of idle, limits.plan_cooldown_minutes after the last run, at most
    limits.plan_per_day runs in 24 h; never while the queue has dispatchable work or proposals in their grace window,
    nor while the check column is full (ready_full = "n/limit"): new cards could not be pulled. A failed start
    (state.data["plan_failures"]) counts like a run for the cooldown and the daily cap. ``low`` (planner.min_queue > 0
    and the dispatchable queue below it) replaces the "queue has work" and idle-time guards; every other guard stays."""
    if not cfg.planner.get("enabled"):
        return "выключен"
    runs = [r for r in state.data["runs"].values() if isinstance(r, dict) and r.get("role") == "planner"]
    if any(r.get("status") == "running" for r in runs):
        return "уже работает"
    if ready_full:
        return f"колонка проверки полна ({ready_full}): новые карточки некуда тянуть"
    if dispatchable and not low:
        return "в очереди есть работа"
    if proposed:
        return "предложенные карточки ждут паузы"
    if not low and (idle_for is None or idle_for < timedelta(minutes=float(cfg.limits["plan_after_minutes"]))):
        return "линия не стоит достаточно долго"
    budget = run_budget(state, "planner", "plan_failures", cfg.limits["plan_cooldown_minutes"], cfg.limits["plan_per_day"], now_)
    if budget:
        return budget
    if not accounts_ok:
        return "аккаунты на паузе"
    return None


def is_owner_ask(cfg: Config, q: dict) -> bool:
    """An ask is the owner's when its addressee or its [people] names one of decider.owner_names (whole word, any
    case), the addressee is exactly a generic fallback the conveyor writes ("владелец", "автор задачи"), or an
    addressee part names one of lean's own roles (LEAN_ROLE_RE: "lean-dispatcher", "Диспетчер lean", "технологу") —
    unless the ask names a [people] person who is not an owner: then it is that person's question."""
    to = collapse(q.get("to"))
    heads = [x.strip() for x in addressee_name(to).split(",") if x.strip()]
    named = q["people"] if "people" in q else people_in(to, people_patterns(cfg))
    parts = {h.casefold() for h in heads} | {collapse(p).casefold() for p in named or []}
    if parts & set(DECIDER_FALLBACKS):
        return True
    owners = [n for n in cfg.decider.get("owner_names") or [] if str(n).strip()]
    for name in owners:
        body = r"\s+".join(map(re.escape, name.split()))
        if name.casefold() in parts or re.search(rf"(?<!\w){body}(?!\w)", to, re.I):
            return True
    if any(collapse(p).casefold() not in {o.casefold() for o in owners} for p in named or []):
        return False  # a named non-owner person: their question, not the line's
    pats = people_patterns(cfg)
    return any(LEAN_ROLE_RE.search(h) and not people_in(h, pats) for h in heads)


def gate_andon(state: State, now_: datetime, role: str, subject: str, why: str | None, waiting: list, waits_label: str,
               per_day_key: str, cooldown: float, cooldown_key: str) -> str:
    """The andon line of a gate role (strategist, decider) that cannot start while ``waiting`` (card ids) waits on it:
    only for its daily cap (BUDGET_LIMIT_PREFIX) or paused accounts — a cooldown, a running run, a disabled role or
    nothing waiting is not a stop. Remembers since when the role is blocked (state["gate_blocked"][role]), cleared
    the first tick it is not; '' = no andon."""
    blocked = state.data.get("gate_blocked")
    if not isinstance(blocked, dict):
        blocked = state.data["gate_blocked"] = {}
    why = str(why or "")
    limit = why.startswith(BUDGET_LIMIT_PREFIX)
    if not waiting or not (limit or why == ACCOUNTS_PAUSED):
        blocked.pop(role, None)
        return ""
    rec = blocked.get(role) if isinstance(blocked.get(role), dict) else None
    since = parse_ts((rec or {}).get("since"))
    if since is None or since > now_:
        since = now_
        blocked[role] = {"since": iso(now_)}
    blocked[role]["reason"] = why
    shown = ", ".join(map(str, waiting[:10])) + (f" и ещё {len(waiting) - 10}" if len(waiting) > 10 else "")
    if limit:
        n = why[len(BUDGET_LIMIT_PREFIX):].split()[0] if why[len(BUDGET_LIMIT_PREFIX):].split() else "?"
        cause = f"лимит {n} запусков за сутки исчерпан"
        hint = (f"; поднимите {per_day_key} в lean.toml (пауза {cooldown_key} = {float(cooldown):g} мин позволяет "
                f"{per_day_for(cooldown)} за сутки)")
    else:
        cause, hint = "все аккаунты на паузе", ""
    line = f"АНДОН: {subject} — {cause}, {waits_label} {len(waiting)}: {shown} (с {local_hm(since, now_)}){hint}"
    assert line.startswith("АНДОН: ") and str(len(waiting)) in line, line
    return line


def decider_gate(cfg: Config, state: State, now_: datetime, decide_ids: list, accounts_ok: bool) -> str | None:
    """None when an owner-decision run may start now; otherwise why not (metrics["decider"]): one run at a time,
    something to decide, limits.decide_cooldown_minutes after the last start, limits.decide_per_day in 24 h."""
    if not cfg.decider.get("enabled"):
        return "выключен"
    if any(r.get("role") == "decider" and r.get("status") == "running" for r in state.data["runs"].values() if isinstance(r, dict)):
        return "уже работает"
    if not decide_ids:
        return "нет новых вопросов владельцу"
    budget = run_budget(state, "decider", "decide_failures", cfg.limits["decide_cooldown_minutes"], cfg.limits["decide_per_day"], now_)
    if budget:
        return budget
    if not accounts_ok:
        return "аккаунты на паузе"
    return None


def strategist_gate(cfg: Config, state: State, now_: datetime, need: int, accounts_ok: bool, broken: str = "") -> str | None:
    """None when a strategist run may start now; otherwise why not (metrics["strategist"]): one run at a time, a
    readable strategy document, something to check, strategy.strategy_cooldown_minutes after the last start,
    strategy.strategy_per_day in 24 h (failed starts count: state["strategy_failures"])."""
    if not strategy_on(cfg):
        return "выключен"
    if any(r.get("role") == "strategist" and r.get("status") == "running" for r in state.data["runs"].values() if isinstance(r, dict)):
        return "уже работает"
    if broken:
        return "документ стратегии не читается"
    if not need:
        return "нечего сверять"
    budget = run_budget(state, "strategist", "strategy_failures", cfg.strategy["strategy_cooldown_minutes"],
                        cfg.strategy["strategy_per_day"], now_)
    if budget:
        return budget
    if not accounts_ok:
        return "аккаунты на паузе"
    return None


# ───────────────────────────── briefs ────────────────────────────────

def card_block(t: dict, kind_name: str = KIND_FIELD_DEFAULT) -> str:
    keep = ("id", "title", "status", "priority", "workstream", "criterion", kind_name, "tags", "owner", "due", "candidate",
            "result", "blocker", "blocker_owner", "hold_resolution", "hold_verdict", "next", "evidence", "version",
            "base", "precheck_candidate", "news_title", "news_path", "news_text", "news_skip", "news_for")
    slim = {}
    for k in keep:
        v = t.get(k)
        if v in ("", None, []):
            continue
        if k == "evidence":
            v = list(v)[-8:]
        elif isinstance(v, str):
            v = clip(v, 600)
        slim[k] = v
    return json.dumps(slim, ensure_ascii=False, indent=1)


def api_block(cfg: Config, task_id: str, actor: str) -> str:
    u = cfg.url
    return f"""## Доска
Карточка: GET {u}/api/workspace?task={task_id}  (поле task.version нужно для записи)
Запись:   POST {u}/api/workspace  с JSON {{"kind":"task","id":"{task_id}","actor":"{actor}","version":<текущая>,"fields":{{...}}}}
Пример:   curl -s -H 'Content-Type: application/json' -d '{{"kind":"task","id":"{task_id}","actor":"{actor}","version":N,"fields":{{"status":"ready","candidate":"<версия>","result":"<до 600 знаков>","evidence":["outputs/.../receipt.json"]}}}}' {u}/api/workspace
Записи журнала: kind "journal", id "{task_id}-<ммддЧЧММ>", fields title, task_id, timing, result, next, evidence. Одна запись на окно работы.
Лимиты текста: result 600, blocker 500, next 320, timing 160 символов. Детали в файлы доказательств."""


def authorizations_block(cfg: Config) -> str:
    if not cfg.authorizations:
        return ""
    return "## Постоянные решения владельца\n" + "\n".join(f"- {a}" for a in cfg.authorizations) + "\n"


def release_line(cfg: Config) -> str:
    """Executor brief line when the conveyor releases (release.mode executor/cmd): do not release, but record a
    release the project procedure forced, so the conveyor can adopt it instead of waiting."""
    if cfg.release["mode"] == "owner":
        return ""
    return ("6. Выпуск в рабочую среду делает конвейер отдельным запуском после проб: сам не выпускай. Если процедура проекта "
            "всё же заставила выкатить версию, запиши в карточку released_at (ISO с зоной), release_candidate и release_evidence "
            "(путь квитанции выпуска).\n")


def base_env(base: dict | None) -> dict:
    """LEAN_BASE (production version) and LEAN_REQUIRED (space-separated pending base advance commits every new version
    must contain) for workers, the release command and the project's admission check."""
    return {"LEAN_BASE": str((base or {}).get("version") or ""), "LEAN_REQUIRED": " ".join(base_required(base))}


def precheck_env(cfg: Config, task_id: str, candidate: str, base: dict | None = None) -> str:
    """The exact command line of the project's release admission check (release.precheck_cmd) for one candidate."""
    env = base_env(base)
    extra = "".join(f"{k}={shlex.quote(v)} " for k, v in env.items() if v)
    return (f"LEAN_TASK_ID={shlex.quote(task_id)} LEAN_CANDIDATE={candidate} LEAN_PROJECT_ROOT={shlex.quote(str(cfg.root))} "
            f"{extra}{cfg.release['precheck_cmd']}")


def precheck_step(cfg: Config, t: dict, base: dict | None = None) -> str:
    """Executor step 3b (release.precheck_cmd set): the release admission check runs on the candidate before ready."""
    if not str(cfg.release.get("precheck_cmd") or "").strip():
        return ""
    tid = t["id"]
    return (f"3b. Допуск выпуска: перед ready запусти проверку допуска выпуска проекта на своей версии:\n"
            f"```\n{precheck_env(cfg, tid, 'ВЕРСИЯ', base)}\n```\n"
            f"   Вместо ВЕРСИЯ подставь свою версию (значение поля candidate). Вывод и код выхода сохрани в outputs/lean/{tid}/precheck.txt и добавь путь в evidence. Код 0 — запиши в карточку "
            "precheck_candidate, равный candidate. Отказ — измени работу так, чтобы версия стала допустимой, и прогони снова; если "
            "без человека допуск невозможен — hold: blocker (причина отказа контроллера), blocker_owner по причине (\"владелец\", "
            "если менять нужно саму процедуру выпуска), due. Без precheck_candidate на текущей версии конвейер вернёт карточку.\n")


def news_step(cfg: Config, t: dict) -> str:
    """Executor step 3a (news.mode in_release / after_release): the news is part of the change, or a reason it is not."""
    if not news_on(cfg):
        return ""
    tid = t["id"]
    feed = cfg.news.get("feed_path") or "ленту новостей проекта (где она — по стандарту и README)"
    template = clip(cfg.news.get("template") or NEWS_TEMPLATE, 900)
    forcard = (f" Эта карточка — новость о выпуске {t['news_for']}: запись в ленте и есть её изменение, news_skip здесь недопустим."
               if t.get("news_for") else "")
    if t.get("news_for") and cfg.news["mode"] == "after_release":
        forcard = (f" Эта карточка — только текст новости о выпуске {t['news_for']}: код не меняй, news_skip недопустим; в "
                   "candidate запиши рабочую версию (основу выше) одним идентификатором.")
    if cfg.news["mode"] == "in_release":
        how = (f"добавь запись новости в ленту {feed} в той же версии (candidate), по шаблону ниже и стандарту проекта. "
               f"Запиши в карточку news_title (заголовок записи, до {NEWS_TITLE_CHARS} знаков), news_path (файл ленты с записью) и "
               f"news_text (текст, до {NEWS_TEXT_CHARS} знаков).")
    else:
        how = (f"напиши текст новости в outputs/lean/{tid}/news.md по шаблону ниже и стандарту проекта; запиши в карточку "
               f"news_title (до {NEWS_TITLE_CHARS} знаков), news_path \"outputs/lean/{tid}/news.md\" и news_text (до {NEWS_TEXT_CHARS} знаков). "
               "Опубликует её выпуск.")
    return f"""3a. Новость — часть изменения: {how} В записи нет значений момента выпуска (дата выпуска, номер версии, время публикации): если лента требует дату, ставь дату изменения. Если изменение не видно пользователям (рефакторинг, инфраструктура, тесты), вместо новости запиши news_skip с причиной (до {NEWS_SKIP_CHARS} знаков); пробы проверят это утверждение. Выдуманная новость — брак.{forcard}
{template}
"""


KIND_WORK_STEP = {
    "check": "Проведи проверку, репетицию или замер на артефакте из критерия (копия, стенд, выгрузка), не меняя продукт. "
             "Сохрани квитанцию: команда, вывод, код выхода, итог против критерия.",
    "doc": "Напиши документ, исследование или спецификацию в репозитории проекта (или outputs/lean/{id}/) по стандарту "
           "проекта; каждое утверждение — со ссылкой на источник (файл, строка, квитанция). Закоммить документ.",
    "ops": "Выполни операцию строго по процедуре проекта (runbook, README, AGENTS.md): только её шаги, только в пределах "
           "постоянных решений владельца. Запиши квитанцию в outputs/lean/{id}/receipt.*: процедура, команды, вывод, код "
           "выхода, что изменилось, как откатить. Нет процедуры или шаг вне разрешений — hold владельцу, не импровизируй.",
}


def kind_route_line(cfg: Config) -> str:
    """One line every card-writing brief shares: the kinds of work and their routes."""
    f = kind_field(cfg)
    return (f"Вид работы — поле {f}: change (изменение, по умолчанию) — работа, пробы UI/API, выпуск, новость; check "
            "(проверка, репетиция, замер), doc (документ, исследование, спецификация), ops (операция над инфраструктурой "
            "или данными по процедуре проекта) — работа и одна независимая проверка результата, затем готово; без выпуска и "
            "новости.")


def line_addressee_line() -> str:
    """One rule every worker brief shares: a question for the line itself goes to "владелец" (the decider answers)."""
    return "вопрос к линии — \"владелец\", роли не выдумывай"


def already_passes_line(cfg: Config) -> str:
    """Executor rule (change route): a criterion that already passes on the base is not a hold. A criterion invisible to
    users becomes a check; a user-visible one (the result probe's step 1a would FAIL a check «это изменение») or a card
    with news_title / news_for / product probes stays a change with candidate = base, so the UI/API probes confirm it."""
    return (f"Критерий уже проходит на основе — не hold, кода не меняй, result «уже проходит на основе». Не виден пользователю, "
            f"без news_title, news_for и проб UI/API — {kind_field(cfg)} \"check\" (1a); виден (ответ API, расчёт) — ready, "
            "candidate = base, news_skip «изменения нет».")


def criterion_scope_line() -> str:
    """One rule every card-writing brief shares: a card's criterion covers only this card's change."""
    return ("Критерий — только об изменении этой карточки: общие для любого выпуска проверки (лента новостей и объявления, "
            "маршруты шлюза и nginx, вход, стандартный smoke) — дело шага выпуска; точный образ или коммит в критерии не "
            "закрепляй — версия живёт в поле candidate (закреплённая устаревает с каждым соседним выпуском).")


def executor_steps(cfg: Config, t: dict, base: dict | None = None) -> str:
    """The executor's "Что сделать" for the card's kind: the change route (code → probes → release) or the result
    route of check / doc / ops (result → one verification → done)."""
    tid, f = t["id"], kind_field(cfg)
    kind = work_kind(cfg, t)
    if kind != "change":
        label = WORK_KIND_LABEL[kind]
        return f"""## Вид работы: {label} ({f} = "{kind}")
Маршрут: результат → одна независимая проверка результата → готово. Выпуска, проб UI/API и новости нет; конвейер закроет карточку сам после PASS проверки.

## Что сделать
1. Прочитай критерий карточки и её доказательства (только их). Сформулируй в одном абзаце, какой результат нужен и как его проверить на конкретном артефакте. {criterion_scope_line()}
2. {KIND_WORK_STEP[kind].format(id=tid)} Квитанции — в outputs/lean/{tid}/.
3. candidate — один идентификатор результата без пробелов: коммит документа, id квитанции или sha256 файла квитанции. После каждой переделки — новый.
4. Запиши на доску: status "ready", candidate, {f} "{kind}", result (итог против критерия), evidence (пути квитанций), next (что сверить проверяющему). Продукт не меняй: если для критерия нужно изменение, которое надо выпустить, — это карточка {f} = change; опиши её в next. Проверка результата вернула FAIL «это изменение» — поставь {f} = change и веди карточку по маршруту изменения: пробы, выпуск, новость.
5. Не хватает факта или решения человека — hold: blocker, blocker_owner ({line_addressee_line()}), due. Не выдавай догадку за факт.
"""
    return f"""## Что сделать
1. Прочитай критерий карточки и её доказательства (только их). Сформулируй в одном абзаце, что изменится для пользователя и как это проверить на конкретном примере.
1a. {kind_route_line(cfg)} У карточки {"вид не задан — это изменение" if not str(t.get(f) or "").strip() else "вид change"}. Если работа оказалась проверкой, документом или операцией без изменения для выпуска — запиши {f} (check, doc или ops) и иди по его маршруту: ready с candidate = id квитанции или коммит документа, result и evidence; конвейер запустит одну проверку результата вместо проб и выпуска.
1b. {criterion_scope_line()} Критерий требует общей проверки или точной версии — проверь только своё изменение, остаток для шага выпуска отметь в next.
1c. {already_passes_line(cfg)}
2. Сделай изменение в коде/данных проекта по правилам репозитория (AGENTS.md проекта). Собери точную версию: коммит, образ или сборку. Это поле candidate.
3. Проверь сам затронутый сценарий на точной версии и сохрани квитанцию с кодом выхода в outputs/lean/{tid}/.
{news_step(cfg, t)}{precheck_step(cfg, t, base)}4. Запиши на доску: status "ready", candidate, base,{" precheck_candidate," if cfg.release.get("precheck_cmd") else ""} result (что сделано и как проверено), evidence (пути квитанций), next (что проверить пробам). Независимые пробы UI и бэкенда запустит конвейер, не ты.
5. Если части работы не хватает факта или решения человека — сначала выпусти то, что можно сделать и проверить без него (ready с candidate), а недостающее опиши в next и blocker как следующий шаг. hold только если без человека нельзя сделать ничего полезного: blocker (чего не хватает), blocker_owner (кто снимает; {line_addressee_line()}), due (срок). Не выдумывай обходную работу и факты.
5a. Нечего выпускать: правильный путь — {f} (шаг 1a). Прежний путь допустим: status "done", release_skip (до {RELEASE_SKIP_CHARS} знаков: почему выпускать нечего), result, evidence (квитанции с кодом выхода) — но без независимой проверки. Если критерий виден пользователю (страница, ответ API, расчёт, отчёт для клиента) или изменение должно дойти до пользователей (у карточки есть news_title или news_for) — только ready: пробы, затем выпуск.
{release_line(cfg)}"""


# dispatched[id]["returned"] values of returns that are not a FAIL audit (no concrete example to generalize). Any other
# value is an audit id: a new kind of return must be added here, or its brief gets the class-fix paragraph.
NON_PROBE_RETURNS = {"release-stop", "strategy", "base-advance-rebuild", "feed-guard"}


PAST_FAILS_MAX = 12  # distinct FAIL scenarios of the card listed in a return brief (most recent first)
PAST_FAIL_CHARS = 200  # first characters of each FAIL's result
PAST_FAILS_HOURS = 24  # "today": FAILs of the last day, under any criterion version


def past_fail_scenarios(entries: list, task_id: str, now_: datetime | None = None) -> list[str]:
    """Distinct FAIL scenarios of card ``task_id`` in the last PAST_FAILS_HOURS, under any criterion version: one line
    "probe · time · first PAST_FAIL_CHARS of the result" each (collapsed: audit text never forges brief headings), at
    most PAST_FAILS_MAX, most recent first. Distinct = same probe and same text start."""
    now_ = now_ or now()
    since = now_ - timedelta(hours=PAST_FAILS_HOURS)
    rows = []
    for a in entries or []:
        if not isinstance(a, dict) or a.get("kind", "audit") != "audit" or a.get("task_id") != task_id \
                or str(a.get("verdict") or "").strip().upper() != "FAIL":
            continue
        at = parse_ts(a.get("updated_at")) or parse_ts(a.get("timing"))
        if at is not None and at < since:
            continue
        aid = str(a.get("id") or "")
        probe = str(a.get("probe") or (aid.split("-", 2)[1] if aid.startswith("probe-") else "") or "проба").strip()
        text = clip(collapse(a.get("result") or a.get("body") or a.get("next")) or "без текста", PAST_FAIL_CHARS)
        rows.append((at or now_, probe, text))
    out, seen_keys = [], set()
    for at, probe, text in sorted(rows, key=lambda r: r[0], reverse=True):
        key = (probe.casefold(), text.casefold())
        if key in seen_keys:
            continue
        seen_keys.add(key)
        out.append(f"- {clip(probe, 16)} · {iso(at)[:16]} · {text}")
        if len(out) >= PAST_FAILS_MAX:
            break
    return out


def class_fix_section(returned: Any, past: list | None = None) -> str:
    """The executor brief's paragraph for a card a probe FAIL returned (dispatched[id]["returned"] = the audit id): fix the
    class the probe's example belongs to, not the one cited case; with ``past`` (past_fail_scenarios) every earlier FAIL
    scenario of the card joins one parametrized regression test. Empty for a first dispatch or another kind of return."""
    r = str(returned or "").strip()
    if not r or r in NON_PROBE_RETURNS:
        return ""
    text = (f"## Возврат по пробе {r}\nПроба привела конкретный пример. Исправь весь класс таких вариантов (запись, формат, "
            "путь, регистр, разделители — всё, чем пример может отличаться в реальных данных), а не только приведённый случай, и "
            "закрепи это параметризованным тестом на несколько вариантов класса, включая пример пробы и контрпример с прежним "
            "верным поведением. Сужаешь критерий (нарезка) — первая строка критерия «НЕ ПРОВЕРЯТЬ здесь (карточка <id "
            "остатка>): …»: пробы читают критерий с начала.\n")
    if past:
        text += (f"\n### FAIL этой карточки за сутки ({len(past)}, любые версии критерия)\n" + "\n".join(past) +
                 "\nОдин параметризованный регрессионный тест покрывает все эти сценарии и новый. Карточка не готова, пока "
                 "весь набор не зелёный.\n")
    return text + "\n"


def brief_executor(cfg: Config, t: dict, actor: str, base: dict | None = None, returned: Any = None,
                   entries: list | None = None) -> str:
    """Executor brief; ``returned`` = dispatched[id]["returned"] of a card back from a return (class_fix_section);
    ``entries`` = the board's entries, the card's past FAIL audits listed for one regression test."""
    return f"""# Задание конвейера · исполнитель · карточка {t['id']}
Проект {cfg.name}, корень {cfg.root}. Ты одноразовый исполнитель одной карточки. Когда карточка переведена в ready или hold, работа закончена: завершись.

## Карточка
{card_block(t, kind_field(cfg))}

## Основа
{base_line(base)} Начинай от неё: ветка, сборка или образ поверх рабочей версии. Начал от другой точки — запиши причину в lean_note. Версию, от которой начал, запиши в поле base карточки.{feed_guard_line(cfg)}

{strategy_rework_section(t)}{class_fix_section(returned, past_fail_scenarios(entries or [], t["id"]))}## Время
Лимит запуска {cfg.limits['max_minutes']} мин. Если {cfg.limits['stall_minutes']} мин нет ни записи на доску, ни вывода, запуск снимается. Записывай промежуточный итог в поле timing карточки при долгих шагах.

{executor_steps(cfg, t, base)}
{resources_block(cfg)}{authorizations_block(cfg)}
{api_block(cfg, t['id'], actor)}

## Стандарт
{cfg.standard_text}
"""


def probe_audit_id(kind: str, task_id: str, candidate: str) -> str:
    clean = re.sub(r"[^0-9a-zA-Z._-]", "", candidate)
    suffix = clean[:24] or "x"
    if kind == RESULT_PROBE and (clean != candidate or len(clean) > 24):
        # result ids are free-form (receipt names): two long or non-latin ids must never share one audit id, or a second
        # FAIL would look already returned. ui/api ids keep their historic form.
        tail = "-" + sha(candidate)[:8]
        return f"probe-{kind}-{task_id[:96 - 13 - 2 - 16 - len(tail)]}-v{clean[:16]}{tail}"
    return f"probe-{kind}-{task_id}-v{suffix}"[:96]


def probe_news_section(cfg: Config, t: dict, kind: str, candidate: str) -> str:
    """The probe's "Новость" section (news.mode in_release / after_release): the news is checked like the change."""
    if not news_on(cfg):
        return ""
    if str(t.get("news_skip") or "").strip() and not str(t.get("news_title") or "").strip():
        # The strategist approved withdrawing only this announcement without a replacement.
        if (cfg.name == "Электросмета" and cfg.news["mode"] == "in_release"
                and cfg.news.get("feed_path") == "frontend/src/data/releases.ts"
                and t.get("id") == "rework-news-engineering-final-acceptance"):
            return (f"\n## Новость\nДля этой карточки стратег согласовал снятие одного анонса без новой новости. "
                    f"На точной версии {candidate} сравни ленту с рабочей основой карточки при одинаковом реестре публикаций. "
                    "Должен исчезнуть только анонс «Результат приёмки можно записать в „Отладке“» при любом из его "
                    "двух ключей в реестре. Состав, содержание и порядок остальных записей должны совпасть. "
                    "Новой записи быть не должно, обе прежние ссылки должны открывать ту же статью, "
                    "а инструкция и сохранённые отметки с замечанием — повторно открываться в «Отладке». "
                    "Нарушение этих условий — FAIL. Для любых других видимых изменений требуется новость "
                    "(FAIL «нужна новость», если её нет). Само отсутствие новой записи для снятия этого анонса "
                    "не является причиной FAIL.\n")
        return (f"\n## Новость\nИсполнитель заявил, что новость не нужна (news_skip: «{clip(t['news_skip'], NEWS_SKIP_CHARS)}»). "
                "Проверь утверждение: если изменение видно пользователям (экран, данные, поведение, API для клиентов), "
                "вердикт FAIL с текстом «нужна новость» в result.\n")
    title = clip(t.get("news_title") or "", NEWS_TITLE_CHARS)
    where = t.get("news_path") or cfg.news.get("feed_path") or "лента проекта"
    if cfg.news["mode"] == "in_release":
        what = {"ui": ("если проект показывает ленту в интерфейсе (лента новостей, страница «что нового», changelog на "
                       "сайте) — запись видна там и выглядит, как требует стандарт проекта; если интерфейса ленты нет "
                       "(CHANGELOG.md, файл в репозитории) — эту часть отметь в result как «новость: N/A, ленты в "
                       "интерфейсе нет» и вердикт по новости не ставь, запись проверяет проба API"),
                "api": "файл ленты или её точка входа (API, RSS, собранный файл) на этой версии содержит запись"}[kind]
        return (f"\n## Новость\nНа версии {candidate} запись «{title}» есть в {where}: {what}. Запись соответствует "
                "изменению, без ложных утверждений и без значений момента выпуска. Записи нет или она сломана там, где ты "
                "её проверяешь, — вердикт FAIL по новости.\n")
    return (f"\n## Новость\nПрочитай текст новости {where} («{title}»): он соответствует изменению и не содержит ложных "
            "утверждений. Нет текста или он врёт — вердикт FAIL по новости.\n")


RESULT_CHECK_HOW = {
    "check": "повтори проверку, репетицию или замер сам по квитанции (или независимо воспроизведи ключевой шаг) и сверь итог "
             "с критерием: те же входы дают тот же итог, код выхода и цифры совпадают с result",
    "doc": "прочитай документ на этой версии и сверь: он отвечает на критерий, а не на соседний вопрос; выбери не меньше двух "
           "утверждений и проверь их по указанным источникам; выдуманный факт или ссылка в никуда — FAIL",
    "ops": "сверь квитанцию операции с процедурой проекта (те же шаги, нет шагов вне разрешений владельца) и проверь "
           "наблюдаемый эффект операции на системе или данных; есть ли путь отката",
}


def brief_probe_result(cfg: Config, t: dict, candidate: str, audit_id: str, actor: str) -> str:
    """The one independent verification of a check / doc / ops card: the result and its evidence against the criterion
    on the stated artefact — not a UI/API product probe."""
    kind = work_kind(cfg, t)
    label = WORK_KIND_LABEL[kind]
    return f"""# Задание конвейера · независимая проба результата · карточка {t['id']} · версия {candidate}
Проект {cfg.name}, корень {cfg.root}. Ты независимый проверяющий. Вид работы карточки — {label} ({kind_field(cfg)} = "{kind}"): её не выпускают, результат закрывает карточку. Исполнитель заявил результат {candidate}; твоя задача опровергнуть его. Это не проба интерфейса или API продукта: проверяй результат и доказательства против критерия на указанном артефакте. Не чини, не переделывай и не меняй карточку.

## Карточка
{card_block(t, kind_field(cfg))}

## Что сделать
1. Найди результат {candidate} (квитанция, коммит документа, файл из evidence). Нет его или идентификатор не тот — вердикт "НЕ ПРОВЕРЕНО" с точным условием.
1a. Сначала проверь, что это действительно не изменение. Вердикт FAIL с текстом «это изменение ({kind_field(cfg)}=change)» в result и next, если: ради результата изменён код продукта или файлы, которые выкатывает выпуск (документы, квитанции и outputs/ не в счёт; операция над инфраструктурой или данными по процедуре проекта — тоже нет); или критерий проверяется на том, что видит пользователь продукта (экран, ответ API, расчёт, отчёт клиенту); или у карточки есть news_title. Сверь по git diff между base карточки (или последним выпуском) и тем, что описано в result и evidence.
2. Как проверить: {RESULT_CHECK_HOW.get(kind, RESULT_CHECK_HOW['check'])}. Квитанцию своей проверки (вывод, код выхода) сохрани в outputs/lean/{t['id']}/probe-result/.
3. Запиши ровно одну запись аудита: POST {cfg.url}/api/workspace с JSON
   {{"kind":"audit","id":"{audit_id}","actor":"{actor}","fields":{{"title":"Проверка результата · {clip(t.get('title',''),60)}","task_id":"{t['id']}","probe":"{RESULT_PROBE}","candidate":"{candidate}","criterion":"<критерий, до 320>","verdict":"PASS|FAIL|НЕ ПРОВЕРЕНО","timing":"<когда, до 160>","result":"<факт, до 600>","body":"<что сверено, до 1200>","next":"<что исправить, до 320>","evidence":["outputs/lean/{t['id']}/probe-result/..."]}}}}
   FAIL только с конкретным расхождением: что заявлено, что найдено. PASS только с квитанцией своей проверки.
4. В next {line_addressee_line()}.
{resources_block(cfg)}"""


def brief_probe(cfg: Config, t: dict, kind: str, candidate: str, audit_id: str, actor: str) -> str:
    if kind == RESULT_PROBE:
        return brief_probe_result(cfg, t, candidate, audit_id, actor)
    command = cfg.probes.get(kind) or ""
    what = {"ui": "пользовательский интерфейс: открой реальный экран на точной версии и пройди сценарий критерия как пользователь, с сохранением и повторным открытием, где применимо",
            "api": "бэкенд: вызови реальные точки входа, проверь данные, коды ответов и побочные эффекты на точной версии"}[kind]
    cmd = f"\nОбязательная команда пробы (запусти и приложи вывод и код выхода):\n```\n{command}\n```\n" if command else ""
    if cfg.release.get("precheck_cmd"):
        cmd += (f"\nДопуск выпуска: исполнитель прогнал проверку допуска проекта ({cfg.release['precheck_cmd']}); квитанция — "
                f"outputs/lean/{t['id']}/precheck.txt (в evidence). Можешь прочитать её; precheck_candidate должен быть {candidate}.\n")
    return f"""# Задание конвейера · независимая проба {kind.upper()} · карточка {t['id']} · версия {candidate}
Проект {cfg.name}, корень {cfg.root}. Ты независимый аудитор. Исполнитель заявил, что критерий карточки выполнен; твоя задача — проверить именно этот критерий и опровергнуть заявление, если он не выполнен. Проверяй {what}. Не чини код и не меняй карточку.
{cmd}
## Карточка
{card_block(t, kind_field(cfg))}
{probe_news_section(cfg, t, kind, candidate)}
{probe_scope_section()}
## Что сделать
1. Убедись, что проверяешь именно версию {candidate}. Если версия не та или недоступна, вердикт "НЕ ПРОВЕРЕНО" с точным условием.
2. Пройди сценарии критерия, контрпримеры, которые он называет, и проверь, что прежнее корректное поведение не сломано. Сохрани квитанцию (вывод, код выхода, скриншот) в outputs/lean/{t['id']}/probe-{kind}/.
3. Запиши ровно одну запись аудита: POST {cfg.url}/api/workspace с JSON
   {{"kind":"audit","id":"{audit_id}","actor":"{actor}","fields":{{"title":"Проба {kind.upper()} · {clip(t.get('title',''),60)}","task_id":"{t['id']}","probe":"{kind}","candidate":"{candidate}","criterion":"<критерий, до 320>","verdict":"PASS|FAIL|НЕ ПРОВЕРЕНО","timing":"<когда, до 160>","result":"<факт, до 600>","body":"<шаги и ожидание, до 1200>","next":"<что исправить или подтвердить, до 320>","evidence":["outputs/lean/{t['id']}/probe-{kind}/..."],"{BEYOND_FIELD}":[]}}}}
   FAIL только с воспроизведением по критерию: шаги, ожидание, факт. PASS только с квитанцией на точной версии.
4. В next {line_addressee_line()}.
{resources_block(cfg)}"""


def train_news_section(cfg: Config, t: dict, candidate: str) -> str:
    """The combined train probe's news preview of one card: the API and the UI news checks of the probe briefs (the
    UI part — where the feed, the article, its public announcement and illustration open — is not carried: a train
    version changes what the gateway serves; 30.11 313026ee: the announcement answered 302 instead of 200 on V)."""
    if not news_on(cfg):
        return ""
    api, ui = probe_news_section(cfg, t, "api", candidate), probe_news_section(cfg, t, "ui", candidate)
    if api == ui:
        return api
    return (api + ui.replace("\n## Новость\n", "Предпросмотр новости в интерфейсе: ", 1)
            + "Новость соседней карточки поезда — не причина FAIL этой карточки; сверяй новость с изменением этой карточки.\n")


def brief_probe_train(cfg: Config, cards: list, kind: str, candidate: str, audit_ids: dict, recorded: dict,
                      actor: str) -> str:
    """Brief of the one combined quick verification of a release train version (fast_reverify_trains): every card's
    PASS on its own candidate carries except ``kind``; the probe re-runs each card's recorded key scenarios and evidence
    commands on the train version plus the card's news check, and writes the ``kind`` audit of EVERY card on it."""
    command = cfg.probes.get(kind) or ""
    cmd = f"\nОбязательная команда пробы (запусти один раз на версии поезда и приложи вывод и код выхода):\n```\n{command}\n```\n" if command else ""
    parts = []
    for t in cards:
        rec = recorded.get(t["id"]) or []
        lines = []
        for a in rec:
            ev = "; ".join(a.get("evidence") or []) or "—"
            lines.append(f"- PASS {str(a.get('probe') or '').upper()} {a.get('id')} на {a.get('candidate')}: {a.get('result') or '—'}\n"
                         f"  Шаги: {a.get('body') or '—'}\n  Квитанции: {ev}")
        parts.append(f"### Карточка {t['id']}\n{card_block(t, kind_field(cfg))}\n"
                     f"Записанные PASS на кандидате карточки (их ключевые сценарии и команды повтори на {candidate}):\n"
                     + ("\n".join(lines) or "- (записи не найдены — пройди сценарий критерия сам)") + "\n"
                     + train_news_section(cfg, t, candidate)
                     + f"\nЗапись аудита этой карточки: id \"{audit_ids[t['id']]}\", task_id \"{t['id']}\".\n")
    ids = ", ".join(t["id"] for t in cards)
    return f"""# Задание конвейера · общая быстрая проба {kind.upper()} поезда выпуска · версия {candidate} · карточки {ids}
Проект {cfg.name}, корень {cfg.root}. Ты независимый аудитор. Версия {candidate} — чистое слияние кандидатов карточек поезда (конвейер проверил git: без конфликтов и правок в слиянии, файлы карточек не пересекаются). Каждая карточка уже прошла все пробы на своём кандидате; полные пробы по каждой карточке не повторяются. Твоя задача — одной проверкой подтвердить, что на версии поезда каждое изменение по-прежнему работает и не сломало соседнее, или опровергнуть это. Не чини код и не меняй карточки.
{cmd}
## Карточки поезда
{chr(10).join(parts)}
{probe_scope_section()}
## Что сделать
1. Убедись, что проверяешь именно версию {candidate}. Если версия не та или недоступна, вердикт "НЕ ПРОВЕРЕНО" с точным условием для каждой карточки.
2. Для каждой карточки повтори на {candidate} ключевые сценарии и команды из её записанных PASS (вызовы API, проверки данных, команды из квитанций; экран — если сценарий без него не проверить) и проверку новости. Квитанции сохрани в outputs/lean/<ID карточки>/probe-{kind}-train/.
3. Запиши по одной записи аудита НА КАЖДУЮ карточку поезда: POST {cfg.url}/api/workspace с JSON
   {{"kind":"audit","id":"<id записи карточки>","actor":"{actor}","fields":{{"title":"Проба {kind.upper()} поезда · <название карточки, до 60>","task_id":"<ID карточки>","probe":"{kind}","candidate":"{candidate}","train":"{ids}","criterion":"<критерий, до 320>","verdict":"PASS|FAIL|НЕ ПРОВЕРЕНО","timing":"<когда, до 160>","result":"<факт, до 600>","body":"<шаги и ожидание, до 1200>","next":"<что исправить или подтвердить, до 320>","evidence":["outputs/lean/<ID карточки>/probe-{kind}-train/..."],"{BEYOND_FIELD}":[]}}}}
   Вердикт ставь каждой карточке отдельно, по её критерию на этой версии. FAIL только с воспроизведением: шаги, ожидание, факт. PASS только с квитанцией на точной версии.
4. В next {line_addressee_line()}.
{resources_block(cfg)}"""


def probe_scope_section() -> str:
    """The ui/api probe brief's scope rule: the verdict judges the card's criterion as written; a scenario the probe
    invents beyond it is a finding for a new card (beyond_criterion), never a FAIL of this card."""
    return (f"## Граница критерия\nСудишь только критерий карточки в том виде, как он записан. Если первая строка критерия — "
            "«НЕ ПРОВЕРЯТЬ здесь (карточки …): …», перечисленное в ней вне этой карточки: не проверяй и не учитывай. "
            "FAIL — только если не выполнен сам критерий, не проходит контрпример, который критерий называет, или сломано "
            "прежнее корректное поведение (регрессия). Сценарий, который ты придумал сверх критерия (другая подпись или "
            "метка, иной формат диапазона, смешанный состав, соседний случай), и он не проходит, — не FAIL этой карточки: "
            "вердикт ставь по критерию (PASS, если критерий выполнен), а находку запиши в поле "
            f"{BEYOND_FIELD} записи аудита: [{{\"title\":\"<название новой карточки, до 140>\",\"criterion\":\"<одна строка "
            "проверяемого критерия, до 320>\",\"found\":\"<что воспроизведено, до 300>\"}], не больше "
            f"{BEYOND_PER_AUDIT}. Конвейер сам заведёт по ним карточки P1 после этой. Находок нет — пустой список.\n")


def brief_news(cfg: Config, t: dict, actor: str) -> str:
    template = cfg.news.get("template") or NEWS_TEMPLATE
    draft = cfg.outputs_dir / t["id"] / "news.md"
    return f"""# Задание конвейера · новость выпуска · карточка {t['id']}
Проект {cfg.name}, корень {cfg.root}. Карточка выпущена на версии {t.get('candidate','')}. Напиши новость «что нового» по шаблону проекта и сохрани черновик в {draft}.

## Карточка
{card_block(t)}

{template}

## Завершение
Запиши на доску поле карточки news_draft с путём к черновику: POST {cfg.url}/api/workspace {{"kind":"task","id":"{t['id']}","actor":"{actor}","version":<текущая>,"fields":{{"news_draft":"{draft.relative_to(cfg.root) if draft.is_relative_to(cfg.root) else draft}"}}}}
{"Публикацию выполнит конвейер командой проекта." if cfg.news.get("publish_cmd") else "Публикацию делает владелец или команда проекта; ты только готовишь черновик и проверяешь, что нет дубля в ленте."}
"""


ESCALATE_ONLY = ("деньги сверх лимитов постоянных решений", "необратимые изменения данных клиентов или цен",
                 "юридические обязательства", "реальные платежи")


def board_rules(cfg: Config) -> str:
    u = cfg.url
    return (f"Карточка: GET {u}/api/workspace?task=<ID> (поле task.version нужно для записи). "
            f"Запись: POST {u}/api/workspace с JSON {{\"kind\":\"task\",\"id\":\"<ID>\",\"actor\":\"<actor>\",\"version\":<текущая>,\"fields\":{{...}}}}. "
            "Поля — строки (evidence и tags — списки строк). Лимиты: result и decision 600, blocker 500, next и escalation_reason 320 символов.")


def smoke_section(cfg: Config) -> str:
    """Release brief section (every release brief): the project's standard smoke and health checks only; a rollback
    only on their failure, naming the exact check (release_effect reads it)."""
    cmd = str(cfg.release.get("smoke_cmd") or "").strip()
    std = (f"команда проекта `{cmd}` (окружение LEAN_TASK_ID, LEAN_CANDIDATE — выпущенная версия, LEAN_PROJECT_ROOT; код 0 — прошла) "
           "и проверки здоровья из процедуры выпуска" if cmd else
           "дымовой скрипт и проверки здоровья из процедуры выпуска проекта (стандарт, README, скрипты выпуска)")
    return ("## Дымовая проверка\n"
            f"Только стандартная проверка проекта после выпуска: {std}. Не пиши свою разовую проверку и не подменяй стандартную "
            "поиском текста на странице, своими скриптами или ручным осмотром: разовая проверка ошибается (например, не видит "
            "Shadow DOM) и откатывает здоровую версию. Сбой твоего инструмента — не провал версии. Откат — только при провале "
            "стандартной дымовой проверки или проверки здоровья: тогда запиши в rollback_check точное имя проваленной проверки "
            "(команда или шаг стандарта), в lean_note «Откат: не прошла проверка <имя>», путь квитанции — в blocker. "
            "rollback_check и lean_note пиши заново в этом запуске: имя из прошлого выпуска не считается. Откат и rollback_check — "
            "только после переключения рабочей среды; отказ до переключения — не откат (раздел «Остановка до переключения»).\n"
            + ("" if cmd else
               "Если в процедуре проекта нет ни дымового скрипта, ни проверки здоровья, стандартом считается сценарий карточки по "
               "её критерию тем же способом, каким его проверяли пробы (их квитанции — в outputs/lean/<ID>/): пройди его шаги на "
               "рабочей среде, квитанции — в release/, при провале в rollback_check — имя проваленного шага критерия. Выпуск без "
               "проверки после переключения запрещён.\n"))


def stop_section(tid: str) -> str:
    """Release brief section (every release brief): a refusal BEFORE the production switch is a stop, not a rollback;
    a mechanical fix goes back to work (status open + recipe), a person-only decision is a hold (release_stop_effect
    reads release_outcome, release_stop_reason, hold_resolution)."""
    return ("## Остановка до переключения\n"
            "Если до переключения рабочей среды отказал шаг подготовки или допуска (проверка допуска или preflight контроллера, "
            "сборка, подготовка конфигурации, проверка основы), рабочую среду не трогай: это остановка, а не откат. Запиши "
            f"release_outcome \"stopped\" и release_stop_reason (до {RELEASE_STOP_CHARS} знаков: какой шаг отказал, на какой версии, "
            f"что предложил контроллер, путь квитанции в outputs/lean/{tid}/release/). rollback_check и «Откат: …» не пиши: отката "
            "не было. Исправление механическое на стороне конвейера (пересобрать кандидата на текущей основе, взять "
            "конфигурацию, которую предложил контроллер, заново прогнать пробы) — верни карточку в работу: status \"open\", "
            "next (точный рецепт и путь квитанции), lean_note «Остановлен до переключения: <причина>»; hold владельцу не ставь. "
            "Нужно решение человека (окно, согласование из разрешений проекта, внешний факт) — hold: blocker (что решить), "
            "blocker_owner, due (ISO, через сутки), hold_resolution \"external\".\n")


def release_precheck_note(cfg: Config, version: str) -> str:
    """Release brief sentence for a version the release run builds (V'/V) when release.precheck_cmd is set."""
    cmd = str(cfg.release.get("precheck_cmd") or "").strip()
    if not cmd:
        return ""
    return (f" Перед ready прогони на {version} проверку допуска выпуска проекта ({cmd}; LEAN_TASK_ID, LEAN_CANDIDATE={version}, "
            f"LEAN_PROJECT_ROOT, LEAN_BASE и LEAN_REQUIRED из своего окружения): код 0 — запиши и precheck_candidate \"{version}\"; отказ — не выкатывай: раздел «Остановка до "
            "переключения» с причиной контроллера.")


def preflight_step(base: dict | None, n: str, train: bool = False, cfg: Config | None = None) -> str:
    """Release brief step: does the version to ship contain the production version (never erase a released change)."""
    v = (base or {}).get("version")
    what = "V" if train else "кандидат"
    cards = "каждой выпускаемой карточке" if train else "карточке"
    extra = pending_text(base)
    also = f" и каждое продвижение без выпуска {extra} (LEAN_REQUIRED)" if extra else ""
    lead = (f"{n}. Основа: содержит ли {what} рабочую версию {v}{also}?" if v else
            f"{n}. Основа: конвейер её не знает — найди версию в рабочей среде по процедуре проекта (обозначим B); содержит ли {what} B{also}?")
    v = v or "B"
    onto = v + (f", влив merge {extra} (не cherry-pick: нужен предок)" if extra else "")
    return (f"{lead} Проверь по стандарту проекта (предок коммита, слой образа, "
            "состав сборки). Да — дальше. Нет, и пересборка поверх основы чистая (только механические конфликты, включая "
            f"ленту новостей: сохрани записи всех карточек по приоритету) — собери V' поверх {onto} и запиши {cards}: "
            f"candidate \"V'\", release_candidate \"V'\", base \"{v}\", lean_note (из чего собрана), статус ready; "
            "не выкатывай и завершись — конвейер прогонит пробы на V'." + (release_precheck_note(cfg, "V'") if cfg else "") + " Нет, и конфликт в коде продукта требует человека — "
            "hold: blocker (файлы и конфликтующее изменение), blocker_owner \"владелец\", due (ISO, через сутки), "
            "release_outcome \"stopped\", release_stop_reason, hold_resolution \"external\".\n")


def release_news_step(cfg: Config, n: str) -> str:
    """Release brief step after a passed smoke check: the release carries the news (news.mode in_release / after_release)."""
    if not news_on(cfg):
        return ""
    done = ("news_published_at (ISO сейчас, с зоной), news_url (адрес записи), news \"published <ISO>\"")
    if cfg.news.get("publish_cmd"):
        # Lean owns news_published_at whenever it has a publish command: the hook always runs after the release.
        if cfg.news["mode"] == "in_release":
            return (f"{n}. Новость выпускается внутри версии; после выпуска конвейер сам запустит команду публикации "
                    "проекта и проверит ленту. Поля news_* не пиши; не видишь запись в рабочей среде — причина в lean_note.\n")
        return f"{n}. Новости (news_path) опубликует конвейер командой проекта после выпуска: сам не публикуй, поля news_* не пиши.\n"
    only = ("Карточка с news_for — только новость (догоняющая): рабочую среду не переключай и не пересобирай, только "
            "опубликуй текст и отметь выпуск, как ниже. ")
    if cfg.news["mode"] == "in_release":
        return (f"{n}. Новость выпускается внутри версии: у каждой выпущенной карточки с news_title проверь, что запись видна "
                f"в рабочей среде (лента, страница), и запиши {done}. Не видна — запиши причину в lean_note; поля news_* не пиши.\n")
    return (f"{n}. {only}Опубликуй новость каждой выпущенной карточки с news_title (текст — news_path) по процедуре публикации "
            f"проекта (стандарт), проверь, что она видна, и запиши {done}. Не вышло — причина в lean_note, поля news_* не пиши.\n")


def release_skip_step(n: str, train: bool = False) -> str:
    """Release brief step: a card whose candidate carries no change for the shipped artefact is closed, not deployed."""
    who = "Карточке пачки" if train else "Карточке"
    rest = (" Остальные карточки пачки выпускай как обычно; если выпускать нечего ни одной — рабочую среду не трогай и завершись."
            if train else " Рабочую среду не переключай, дымовую проверку не запускай, завершись.")
    return (f"{n}. Нечего выпускать: если в candidate нет изменения выпускаемого артефакта относительно рабочей версии (работа — "
            "проверка, репетиция на копии, документ, проверка данных, или изменение вне того, что выпускает процедура проекта), "
            f"не выкатывай её. {who} запиши status \"done\" и release_skip (до {RELEASE_SKIP_CHARS} знаков: почему выпускать "
            "нечего, чем это видно — например, журнал от рабочей версии до candidate пуст по выпускаемым путям); candidate, result и "
            "evidence не трогай; released_at, release_candidate и release_evidence не пиши. Изменение, которое должно дойти до "
            "пользователей (у карточки news_title или news_for — тоже), так не закрывай: его выпускают или удерживают (hold) с причиной. "
            "Основа без выпуска: если candidate — потомок рабочей версии, выпускаемое из него равно рабочей среде, но в нём есть работа, "
            "которую должны включать следующие исполнители (инструменты выпуска, конфигурация, сверенная побайтно с рабочей средой, "
            "рефакторинг без выпускаемой разницы), добавь base_advance \"yes\" и base_advance_why (до "
            f"{BASE_ADVANCE_WHY_CHARS} знаков: чем доказано равенство). Выпускаемая разница не пуста — base_advance не ставь. "
            "base_advanced_at пишет конвейер." + rest + "\n")


def brief_release(cfg: Config, t: dict, candidate: str, actor: str, base: dict | None = None) -> str:
    """Brief for a one-off release run (release.mode = "executor"): window first, then switch, smoke, rollback."""
    tid = t["id"]
    window = cfg.release.get("windows_note") or "В конфигурации окна не заданы: окна и запреты ищи в стандарте и постоянных решениях проекта."
    cap = int(cfg.release.get("news_per_release") or 0)
    news_limit = (f"\n\nЛимит новостей: один выпуск несёт не больше {cap} карточ{'ки' if cap == 1 else 'ек'} с новостью "
                  "(release.news_per_release — ограничение процедуры выпуска проекта). Посчитай записи новостей в журнале от "
                  f"рабочей версии до {candidate}, включая изменения других карточек: их больше {cap} — не выкатывай, это "
                  "остановка до переключения (раздел «Остановка до переключения»), причина — лимит новостей."
                  if cap else "")
    return f"""# Задание конвейера · выпуск · карточка {tid} · версия {candidate}
Проект {cfg.name}, корень {cfg.root}. Обе независимые пробы прошли на версии {candidate}. Ты одноразовый выпускающий: выпусти ровно эту версию по процедуре выпуска проекта и завершись. Другие карточки не трогай, код не меняй.

## Карточка
{card_block(t)}

## Основа
{base_line(base)}{news_limit}{feed_guard_line(cfg)}

## Окно выпуска
{window}

## Что сделать
1. Найди процедуру выпуска проекта (стандарт, AGENTS.md, README, скрипты выпуска) и постоянные решения ниже.
2. Сначала окно: если выпуск сейчас не разрешён, запиши в карточку release_not_before (ISO 8601 с зоной, ближайшее разрешённое время) и lean_note с причиной, статус не меняй и завершись.
{release_skip_step("2a")}{preflight_step(base, "2b", cfg=cfg)}2c. Шаг подготовки или допуска отказал до переключения — раздел «Остановка до переключения»; рабочую среду не трогай и завершись.
3. Иначе подготовь откат (как вернуть текущую рабочую версию), переключи рабочую среду на {candidate} по процедуре выпуска проекта и выполни стандартную дымовую проверку (раздел «Дымовая проверка»). Квитанции с кодом выхода — в outputs/lean/{tid}/release/.
4. Стандартная дымовая проверка прошла: status "released", release_outcome "released", released_at (ISO сейчас, с зоной), release_candidate "{candidate}", release_evidence (путь квитанции). Поле candidate не меняй.
{release_news_step(cfg, "4a")}5. Стандартная проверка после переключения не прошла: откати на прежнюю версию, убедись, что откат работает, и переведи карточку в hold: release_outcome "rolled_back", blocker (какая проверка не прошла, что откатано, путь квитанции), rollback_check (точное имя проверки), lean_note «Откат: не прошла проверка <имя>», blocker_owner "владелец", due (ISO, через сутки). Поля released_at и release_evidence не пиши: они означают успешный выпуск.
6. Выпуск требует того, что решает только владелец ({"; ".join(ESCALATE_ONLY)}) — не выпускай: hold с blocker_owner "владелец", blocker с причиной, release_outcome "stopped", release_stop_reason, hold_resolution "external".

{stop_section(tid)}
{smoke_section(cfg)}
{resources_block(cfg, "release")}{authorizations_block(cfg)}
## Доска
{board_rules(cfg)} actor: "{actor}".

## Стандарт
{clip(cfg.standard_text, int(cfg.limits.get('standard_chars') or 4000))}
"""


def brief_release_batch(cfg: Config, cards: list, probes: dict, actor: str, base: dict | None = None) -> str:
    """Brief for a release train (release.batch > 1, mode executor): one release version for up to N checked cards.
    ``cards`` = [(card, candidate)] in priority order; ``probes`` = Assessment.probes_by_task (the PASS audit ids are
    listed per card). The run ships only a version every shipped card has PASS probes for; a new combined version is
    written to the cards as candidate and returned to the conveyor for probes."""
    if len(cards) < 2:
        raise LeanError("пачка выпуска — от двух карточек; одна карточка выпускается обычным брифом")
    first = cards[0][0]["id"]
    required = list(cfg.probes.get("required") or [])
    window = cfg.release.get("windows_note") or "В конфигурации окна не заданы: окна и запреты ищи в стандарте и постоянных решениях проекта."
    rows = []
    for t, cand in cards:
        have = probes.get(t["id"], {}).get(cand, {})
        ids = ", ".join(str(have[k].get("id") or k) for k in required if k in have) or "—"
        news = (f"\nновость: {clip(t['news_title'], NEWS_TITLE_CHARS)}" if str(t.get("news_title") or "").strip() else
                f"\nновость не нужна: {clip(t['news_skip'], 120)}" if str(t.get("news_skip") or "").strip() else "")
        rows.append(f"### {t['id']} · {clip(t.get('title', ''), 120)}\ncandidate: {cand} · пробы PASS: {ids}\n"
                    f"критерий: {clip(t.get('criterion') or t.get('next') or t.get('title'), 320)}" + (news if news_on(cfg) else ""))
    ids = ", ".join(t["id"] for t, _ in cards)
    cap = int(cfg.release.get("news_per_release") or 0)
    news_limit = (f"\n\nЛимит новостей: в одной версии выпуска не больше {cap} карточ{'ки' if cap == 1 else 'ек'} с новостью "
                  "(release.news_per_release — ограничение процедуры выпуска проекта). Конвейер собрал пачку в пределах лимита; "
                  "не объединяй в V больше и не добавляй карточки вне пачки: остальные новости уйдут следующим выпуском. "
                  "Считай записи новостей в журнале от рабочей версии до V, включая изменения карточек вне пачки: их больше "
                  f"{cap} — V как есть не выпускай; выпусти только карточки, чьи изменения и новости входят в лимит (шаг 3б), "
                  "или остановись до переключения (раздел «Остановка до переключения»)."
                  if cap else "")
    return f"""# Задание конвейера · выпуск · пачка из {len(cards)} · карточка {first} · карточки {ids}
Проект {cfg.name}, корень {cfg.root}. У каждой карточки ниже все обязательные пробы ({", ".join(required)}) прошли на её версии candidate. Ты одноразовый выпускающий пачки: выпусти одну версию, в которой ровно изменения этих карточек, по процедуре выпуска проекта и завершись. Карточки вне пачки не трогай, код не меняй (сборка версии выпуска из готовых изменений — только если её требует стандарт).

## Карточки пачки (по приоритету)
{chr(10).join(rows)}{news_limit}

## Основа
{base_line(base)}{" Версия V обязана содержать все записи новостей выпускаемых карточек." if news_on(cfg) and cfg.news["mode"] == "in_release" else ""}{feed_guard_line(cfg)}

## Окно выпуска
{window}

## Что сделать
1. Найди процедуру выпуска проекта (стандарт, AGENTS.md, README, скрипты выпуска) и постоянные решения ниже.
2. Сначала окно: если выпуск сейчас не разрешён, запиши в каждую карточку пачки release_not_before (ISO 8601 с зоной, ближайшее разрешённое время) и lean_note с причиной, статусы не меняй и завершись.
{release_skip_step("2a", train=True)}3. Выбери версию выпуска V и карточки, которые она выпускает:
   а) версии — коммиты одной истории, и самая новая содержит остальные (они её предки): посмотри журнал между версией в рабочей среде (последний выпуск) и самой новой. Там только изменения карточек пачки — V = самая новая, выпускаются все;
   б) в этом журнале есть изменения карточек вне пачки без PASS проб или изменения без карточки: выпусти только карточки, чьи изменения входят чисто (V — самая новая из их версий без постороннего), или одну карточку на её версии; остальным — короткий lean_note с причиной, статус и поля не трогай;
   в) версии независимы (разные ветки, образы, артефакты): собери V по стандарту проекта (слияние или сборка) из версий выпускаемых карточек. Конфликт в ленте новостей — механический: сохрани записи всех карточек по приоритету; hold только при конфликте в коде продукта.
{preflight_step(base, "3a", train=True, cfg=cfg)}4. Выпускать можно только версию, на которой у каждой выпускаемой карточки есть PASS проб: V равна её candidate или (случай а) V — candidate другой карточки пачки с PASS, и изменение этой карточки в V входит.
5. V не совпадает ни с одной candidate пачки — это новая версия, её никто не проверял: не выкатывай. Каждой карточке, которую выпустишь в V: candidate "V", release_candidate "V", lean_note (из каких версий собрана V), статус ready. released_at, release_evidence и release_receipt не пиши.{release_precheck_note(cfg, "V")} Конвейер проверит V пробами и снова отдаст пачку на выпуск. Завершись.
5a. Шаг подготовки или допуска отказал до переключения — раздел «Остановка до переключения» для каждой карточки пачки; рабочую среду не трогай и завершись.
6. Иначе подготовь откат (как вернуть текущую рабочую версию), переключи рабочую среду на V по процедуре выпуска проекта и выполни стандартную дымовую проверку (раздел «Дымовая проверка»). Квитанции с кодом выхода — в outputs/lean/{first}/release/.
7. Стандартная дымовая проверка прошла: каждой выпущенной карточке status "released", release_outcome "released", released_at (ISO сейчас, с зоной), release_candidate "V", release_evidence (путь квитанции). Поле candidate не меняй. Невыпущенные карточки остаются ready.
{release_news_step(cfg, "7a")}8. Стандартная проверка после переключения не прошла: откати на прежнюю версию, убедись, что откат работает, и переведи выпускавшиеся карточки в hold: release_outcome "rolled_back", blocker (какая проверка не прошла, что откатано, путь квитанции), rollback_check (точное имя проверки), lean_note «Откат: не прошла проверка <имя>», blocker_owner "владелец", due (ISO, через сутки). Поля released_at и release_evidence не пиши: они означают успешный выпуск.
9. Выпуск требует того, что решает только владелец ({"; ".join(ESCALATE_ONLY)}) — не выпускай: hold с blocker_owner "владелец", blocker с причиной, release_outcome "stopped", release_stop_reason, hold_resolution "external".

{stop_section(first)}
{smoke_section(cfg)}
{resources_block(cfg, "release")}{authorizations_block(cfg)}
## Доска
{board_rules(cfg)} actor: "{actor}".

## Стандарт
{clip(cfg.standard_text, int(cfg.limits.get('standard_chars') or 4000))}
"""


def brief_release_cmd(cfg: Config, t: dict, candidate: str, base: dict | None = None) -> str:
    """Record of a release by the project's command (release.mode = "cmd"): the command reads LEAN_* variables."""
    base_version = (base or {}).get("version") or ""
    req = " ".join(base_required(base))
    return f"""# Задание конвейера · выпуск командой · карточка {t['id']} · версия {candidate}
Команда выпуска проекта: {cfg.release['cmd']}
Окружение: LEAN_TASK_ID={t['id']} LEAN_CANDIDATE={candidate} LEAN_BASE={base_version}{f" LEAN_REQUIRED={shlex.quote(req)}" if req else ""} LEAN_PROJECT_ROOT={cfg.root} LEAN_BOARD_URL={cfg.url}
Код 0 — конвейер переведёт карточку в released; {RELEASE_DEFER_CODE} — окно закрыто, повтор позже; {RELEASE_BASE_CODE} — кандидат не содержит основу (LEAN_BASE{" или коммит из LEAN_REQUIRED" if req else ""}): карточка вернётся исполнителю; иначе — hold владельцу с хвостом журнала.
"""


DECIDE_CARD_CHARS = 900


def brief_decider(cfg: Config, cards: list, asks_by_id: dict, actor: str) -> str:
    """Brief for a one-off owner-decision run: the batch of asks addressed to the owner, the standing rules and the
    escalation list. Decide within the rules or escalate; never touch cards outside the batch."""
    items = []
    for t in cards:
        q = asks_by_id.get(t["id"]) or {}
        items.append(f"### {t['id']} · {clip(collapse(t.get('title')), 100)} · version {t.get('version')}\n"
                     f"Вопрос ({q.get('to') or 'владелец'}, срок {q.get('due') or '—'}): {q.get('need') or '—'}\n"
                     f"{clip(card_block(t, kind_field(cfg)), DECIDE_CARD_CHARS)}")
    rules = authorizations_block(cfg) or "## Постоянные решения владельца\n- не заданы: решай только очевидно обратимое и проверяемое, остальное эскалируй\n"
    return f"""# Задание конвейера · решения владельца · пакет {len(cards)}
Проект {cfg.name}, корень {cfg.root}. Владелец поручил тебе вопросы, адресованные ему: реши их в пределах его постоянных решений или эскалируй. Работай только с карточками пакета ниже, другие карточки не меняй. Код и рабочую среду не меняй.

## Пакет
{chr(10).join(items)}

## Как решать
1. Обратимое и проверяемое в пределах постоянных решений — решай сам.
2. Спорное или дорогое при ошибке — консилиум, если среда его даёт (например, /consilium или 2-3 независимых мнения разных моделей); решение по большинству, с доводами.
3. Решение пиши в карточку: decision (до 600: что решено и почему), decided_by "{actor}", decided_at (ISO сейчас, с зоной), и переведи карточку в статус, который следует из решения: open — работа исполнителю (обнови criterion/next, blocker опиши как снятый); ready — только повтор выпуска той же версии после сбоя выпуска, когда причина сбоя устранена (не больше одного раза на версию, иначе эскалируй); done — задача больше не нужна и выпускать нечего. Статус released не ставь никогда и поля выпуска (released_at, release_evidence, release_receipt, release_candidate) не пиши: выпуск делает только шаг выпуска конвейера, released без выпуска — ложь на доске. Вопрос о критерии — заполни criterion.
3a. Переводя карточку в open или переписывая её критерий, задай вид работы. {kind_route_line(cfg)} Проверку, документ или операцию не отправляй на выпуск: для них ready и done без выпуска — штатный путь.
3b. Переписывая критерий: {criterion_scope_line()}
4. Эскалация владельцу — только: {"; ".join(ESCALATE_ONLY)}; или не уверен, а консилиума нет. Запиши escalated_to_owner "yes" и escalation_reason (до 320), статус не меняй.
5. Каждая карточка пакета получает либо решение, либо эскалацию. Не придумывай фактов: нет данных — эскалируй.

{rules}
## Доска
{board_rules(cfg)} actor: "{actor}".
"""


def strategy_doc_block(cfg: Config, doc: dict) -> str:
    text = clip(doc.get("text") or "", STRATEGY_DOC_CHARS)
    more = "" if len(doc.get("text") or "") <= STRATEGY_DOC_CHARS else f"\n… документ длиннее: полный текст — {cfg.root / doc.get('path', '')}"
    miss = f"\nВ документе нет разделов: {', '.join(doc['missing'])} — суди по тому, что есть, и скажи об этом в why." if doc.get("missing") else ""
    return f"## Миссия, видение, стратегия проекта ({doc.get('path')})\n{text}{more}{miss}\n"


def release_news_text(cfg: Config, t: dict, cand: str = "") -> str:
    """The news text a release will carry: news_text, else the after_release text file (news_path) when readable.
    In in_release the file lives in the candidate version, not in the working tree: the brief points there instead of
    quoting a working-tree copy that may be old or absent."""
    text = collapse(t.get("news_text"))
    path = str(t.get("news_path") or "").strip()
    if not text and path and cfg.news.get("mode") == "in_release":
        return clip(f"текст новости — файл {path} в версии {cand or 'кандидата'}: прочитай его там "
                    f"(например, git show {cand or '<версия>'}:{path}, если это коммит)", NEWS_TEXT_CHARS)
    if not text and path:
        try:
            f = (cfg.root / path).resolve()
            if f.is_relative_to(cfg.root.resolve()) and f.is_file():
                text = collapse(f.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError):
            pass
    return clip(text, NEWS_TEXT_CHARS)


def brief_strategist(cfg: Config, doc: dict, cards: list, releases: list, base: dict | None = None) -> str:
    """Brief for a one-off strategist run: the strategy document, open cards to admit (accept / rewrite / reject) and
    checked changes to let into the release (ok / block). The strategist answers with one JSON object; lean writes the
    verdicts to the board itself (the strategist never writes the board, code or production)."""
    kind_name = kind_field(cfg)
    crit_field = cfg.raw["board"]["criterion_fields"][0]
    ins = [f"### {t['id']} · {clip(collapse(t.get('title')), 100)}\n{clip(card_block(t, kind_name), STRATEGY_CARD_CHARS)}" for t in cards]
    outs = []
    base_v = str((base or {}).get("version") or "")
    for t, cand in releases:
        news = release_news_text(cfg, t, cand)
        outs.append(f"### {t['id']} · {clip(collapse(t.get('title')), 100)} · версия {cand}\n"
                    f"Новость: «{clip(collapse(t.get('news_title')), NEWS_TITLE_CHARS) or 'нет заголовка'}»"
                    + (f" — {news}" if news else "") + (f" (news_skip: {clip(collapse(t.get('news_skip')), 120)})" if str(t.get("news_skip") or "").strip() else "")
                    + "\nИзменения версии посмотри сам, только чтением"
                    + (f" (например, git log/diff {base_v}..{cand}, если это коммиты)" if base_v else " (например, git show / git log по версии, если это коммит)")
                    + f"\n{clip(card_block(t, kind_name), STRATEGY_CARD_CHARS)}")
    sections = []
    if ins:
        sections.append("## Ворота на входе: карточки до работы\n" + "\n\n".join(ins))
    if outs:
        sections.append("## Ворота на выходе: проверенные изменения до выпуска\n" + "\n\n".join(outs))
    return f"""# Задание конвейера · стратег · пакет {len(cards) + len(releases)}
Проект {cfg.name}, корень {cfg.root}. Ты одноразовый стратег проекта: сверяешь работу с миссией, видением и стратегией ниже и завершаешься. Доску, код и рабочую среду не меняй: вердикты на доску запишет конвейер по твоему ответу.

{strategy_doc_block(cfg, doc)}
{chr(10).join(sections)}

## Как судить
1. Вход. accept — карточка ведёт к шагу видения (назови его в why). rewrite — цель верная, но критерий ведёт не туда по документу (например, оставляет решение человеку там, где по стратегии его должен делать продукт): дай новый criterion до 320 знаков — что изменится для пользователя и как это проверить; карточка будет принята с ним. rewrite и тогда, когда в критерии чужие общие проверки любого выпуска (лента новостей и объявления, маршруты шлюза и nginx, вход в систему, стандартный smoke) или закреплены точный образ или коммит: убери их из критерия — общие проверки делает шаг выпуска, версия живёт в поле candidate. reject — работа противоречит миссии или стратегии или не ведёт ни к одному шагу видения: close "deferred" (отложить, может пригодиться) или "done" (не нужна); если автору нужно что-то уточнить — question до 240.
2. Выход. ok — итог (result, изменения версии) соответствует миссии, видению и стратегии, а новость понятна пользователю: что изменилось для него — по меркам документа (например, «продукт делает сам»), без внутренних терминов и без чуши. block — итог или новость идут против стратегии (например, новость «добавили ручное подтверждение инженером», когда стратегия — чтобы продукт решал сам), или новость непонятна; в why — что именно не так и что исправить. block_scope: "news" — само изменение соответствует стратегии, исправить нужно только заголовок или текст новости; "change" — против стратегии сам итог или изменение версии (так же, если сомневаешься); "base" — версия собрана на старой рабочей основе: в разнице с основой видно удаление или откат уже выпущенного (чужих изменений, записей ленты), а не решение этой карточки — это пересборка на текущей основе, конвейер вернёт её исполнителю сам. Прежде чем писать "откатывает выпущенное", проверь, предок ли основа версии (git merge-base --is-ancestor <основа> <версия>).
3. Не придумывай фактов: нет данных — reject на входе с вопросом или block на выходе с причиной. Каждая карточка пакета получает вердикт.

## Ответ
Последним сообщением — ровно один JSON-объект без текста вокруг (если можешь писать файлы, тот же JSON запиши в файл из переменной окружения LEAN_LAST):
{{"cards": [{{"id": "<id>", "verdict": "accept|rewrite|reject", "why": "<до 320>", "criterion": "<только для rewrite>", "close": "deferred|done", "question": "<необязательно>"}}],
 "releases": [{{"id": "<id>", "candidate": "<версия>", "verdict": "ok|block", "why": "<до 320>", "block_scope": "news|change|base (только для block)"}}]}}
Поле {crit_field} карточки — её критерий приёмки.
"""


def brief_strategy_audit(cfg: Config, doc: dict, cards: list, omitted: int, since: datetime) -> str:
    """Brief for a one-off retrospective: released cards since ``since`` against the strategy; findings only."""
    kind_name = kind_field(cfg)
    items = [f"### {t['id']} · {clip(collapse(t.get('title')), 100)} · выпуск {str(t.get('released_at') or t.get('updated_at') or '')[:16]}\n"
             f"Новость: «{clip(collapse(t.get('news_title')), NEWS_TITLE_CHARS) or 'нет'}»\n{clip(card_block(t, kind_name), STRATEGY_CARD_CHARS)}"
             for t in cards]
    rest = f"\n… ещё {omitted} выпущенных карточек не вошли (сузьте --since)" if omitted else ""
    return f"""# Задание конвейера · стратег · ретроспектива с {iso(since)[:16]}
Проект {cfg.name}, корень {cfg.root}. Ты одноразовый стратег проекта: пройди по выпущенным карточкам и найди те, что противоречат миссии, видению или стратегии. Ничего не меняй: ни доску, ни код, ни рабочую среду — конвейер запишет твой список в журнал lean-strategy, решения примет владелец.

{strategy_doc_block(cfg, doc)}
## Выпущенные карточки ({len(cards)})
{chr(10).join(items) or "- нет"}{rest}

## Ответ
Последним сообщением — ровно один JSON-объект без текста вокруг (если можешь писать файлы, тот же JSON запиши в файл из переменной окружения LEAN_LAST):
{{"findings": [{{"id": "<id>", "problem": "<что противоречит стратегии, до 320>", "proposal": "удалить|переделать", "card": "<предложенная карточка: что сделать, до 320>"}}], "summary": "<до 300: общий вывод>"}}
Карточки, которые стратегии не противоречат, в findings не включай.
"""


def parse_json_answer(text: str, keys: tuple = ("cards", "releases", "findings")) -> dict | None:
    """The last JSON object in a worker's answer that carries one of ``keys``: the whole text, a ```json fence, or any
    object embedded in prose or in a JSONL event log. None when there is none. Never raises."""
    text = str(text or "")
    try:
        whole = json.loads(text.strip())
        if isinstance(whole, dict) and any(k in whole for k in keys):
            return whole
    except ValueError:
        pass
    dec = json.JSONDecoder()
    found, pos = None, 0

    def strings(value: Any, depth: int = 0):
        if isinstance(value, str):
            yield value
        elif depth < 4 and isinstance(value, dict):
            for v in value.values():
                yield from strings(v, depth + 1)
        elif depth < 4 and isinstance(value, list):
            for v in value:
                yield from strings(v, depth + 1)
    while True:
        pos = text.find("{", pos)
        if pos < 0:
            break
        try:
            obj, end = dec.raw_decode(text, pos)
        except ValueError:
            pos += 1
            continue
        pos = end
        if not isinstance(obj, dict):
            continue
        if any(k in obj for k in keys):
            found = obj
            continue
        for inner in strings(obj):  # a JSONL event carries the answer as a string (codex --json, claude stream)
            if any(f'"{k}"' in inner for k in keys):
                got = parse_json_answer(inner, keys)
                if got is not None:
                    found = got
    return found


def answer_items(answer: Any, key: str) -> list:
    """The objects with an id under ``key`` of a worker's JSON answer; anything else there (a number, a string, a
    dict instead of a list) counts as no items — a malformed answer is "no verdict", never a crash. Never raises."""
    items = answer.get(key) if isinstance(answer, dict) else None
    return [x for x in items if isinstance(x, dict) and x.get("id")] if isinstance(items, list) else []


def worker_answer(run_dir: Path, keys: tuple = ("cards", "releases", "findings")) -> dict | None:
    """A one-off worker's JSON answer: last.md (codex -o / LEAN_LAST) first, else the tail of stdout.log."""
    for name, limit in (("last.md", 512 * 1024), ("stdout.log", LOG_TAIL_BYTES)):
        try:
            path = run_dir / name
            size = path.stat().st_size
            with path.open("rb") as fh:
                fh.seek(max(0, size - limit))
                text = fh.read().decode("utf-8", "replace")
        except OSError:
            continue
        got = parse_json_answer(text, keys)
        if got is not None:
            return got
    return None


PLAN_CARDS_LIMIT = 40          # existing cards listed in the planner brief (the rest are counted)
PLAN_CARDS_CHARS = 1800      # room for the rules: the brief stays under ~6000 characters


def brief_planner(cfg: Config, data: dict, a: Assessment, actor: str, low: bool = False) -> str:
    """Brief for a one-off planner: read the sources, propose up to planner.max_cards open cards. ``low``: the line
    still works and the queue fell below planner.min_queue (replenish before it empties)."""
    pl = cfg.planner
    sources = []
    for src in pl.get("sources") or []:
        sources.append(f"- {src}" if (cfg.root / src).is_file() else f"- {src} — ФАЙЛА НЕТ: не придумывай его содержание, упомяни в заметке lean-plan")
    tasks = [t for t in data.get("tasks", []) if isinstance(t, dict) and t.get("id")]
    def safe_key(t: dict) -> tuple:  # board fields of any type must not break the brief (prio_key compares raw values)
        return (PRIORITY_RANK.get(str(t.get("priority")), 9), str(t.get("order", "")), str(t.get("id")))
    live = sorted((t for t in tasks if t.get("status") in OPEN_STATUSES), key=safe_key)
    done = sorted((t for t in tasks if t.get("status") in {"released", "done"}), key=lambda t: str(t.get("updated_at") or ""), reverse=True)
    lines, used, shown = [], 0, 0
    criterion_fields = cfg.raw["board"]["criterion_fields"]
    for t in [*live, *done[:15]]:
        crit = next((collapse(t.get(f)) for f in criterion_fields if collapse(t.get(f))), "")
        line = f"- {t['id']} · {t.get('status')} · {clip(collapse(t.get('title')), 80)}" + (f" — {clip(crit, 100)}" if crit else "")
        if shown >= PLAN_CARDS_LIMIT or used + len(line) > PLAN_CARDS_CHARS:
            break
        lines.append(line)
        used += len(line) + 1
        shown += 1
    rest = len(live) + len(done[:15]) - shown
    if rest > 0:
        lines.append(f"… ещё {rest} (полный список: GET {cfg.url}/api/workspace)")
    asks = "; ".join(f"{g['name']} {len(g['items'])}" for g in a.groups[:8]) or "нет"
    tag = pl.get("tag") or PLANNER_DEFAULTS["tag"]
    stamp = iso()  # exact time with its offset: the planner copies it, it does not guess a zone
    head = ("очередь на исходе", f"В очереди меньше {pl.get('min_queue')} карточек, линия ещё работает: пополни очередь, пока она не опустела.") \
        if low else ("пустая очередь", "Очередь пуста и линия стоит.")
    return f"""# Задание конвейера · планировщик · {head[0]}
Проект {cfg.name}, корень {cfg.root}. {head[1]} Ты одноразовый планировщик: предложи до {pl.get('max_cards', 2)} следующих карточек, которые двигают продукт по источникам ниже, и завершись. Код не меняй.

## Источники (прочитай их)
{chr(10).join(sources) or "- не заданы: опирайся на README проекта"}

## Карточки на доске (не дублируй их смысл)
{chr(10).join(lines) or "- нет"}

## Вопросы людям сейчас
Всего {len(a.asks)}: {asks}

## Правила
1. Каждая карточка — POST {cfg.url}/api/workspace с JSON {{"kind":"task","id":"<новый латинский id>","actor":"{actor}","version":0,"fields":{{"title":"<ясное название>","status":"open","priority":"P1|P2|P3","workstream":"<если очевидно>","criterion":"<до 320: что изменится для пользователя и как проверить>","{kind_field(cfg)}":"change|check|doc|ops","tags":["{tag}"],"proposed_by":"{actor}","proposed_at":"{stamp}"}}}}. proposed_at — ровно эта строка; version 0 — только создание; занятый id возьми другой.
1a. {criterion_scope_line()}
2. Не больше {pl.get('max_cards', 2)} карточек: лишние конвейер не выдаст и отдаст владельцу. Не дублируй смысл существующих карточек и не меняй другие карточки.
1b. change — только если на рабочей версии критерий сейчас НЕ проходит (доказательство — в evidence); уже проходит — не предлагай (или check, если ценен замер).
2a. Не всё идёт к выпуску: задай {kind_field(cfg)} каждой карточке — change (изменение к выпуску), check (проверка, репетиция, замер), doc (документ, исследование), ops (операция по процедуре проекта); check/doc/ops закрывает одна проверка результата, без выпуска.
3. Предлагай шаги, которые исполнитель доводит до результата сам (изменение — до выпуска), примерно за 45 минут, без внешних данных, ответов людей, денег владельца и реальных заявок. Большую или зависимую от людей работу режь: возьми часть, которую можно выпустить сейчас и которая видна пользователю; остаток не предлагай. Работа, которой нужны люди или деньги, — вопрос в заметке lean-plan, не карточка.
4. Нечего предлагать — запиши заметку журнала: POST {{"kind":"journal","id":"lean-plan","actor":"{actor}","fields":{{"title":"Планировщик · {stamp[:16]}","timing":"{stamp[:16]}","result":"<почему нечего предложить, до 600>","next":"<вопрос владельцу, до 320>"}}}} (без version).
5. Карточка уйдёт исполнителю не раньше чем через {cfg.limits['plan_grace_minutes']:g} мин после proposed_at; владелец отменяет её полем deferred = "yes" (уходит в «Отложено» и не выдаётся).

{authorizations_block(cfg)}
## Стандарт
Правила планировщика выше имеют приоритет над стандартом: ты не берёшь карточку в работу, а только создаёшь новые.
{clip(cfg.standard_text, int(cfg.limits.get('standard_chars') or 4000))}
"""


# ───────────────────────────── workers ───────────────────────────────

def pick_account(cfg: Config, state: State, role: str) -> str:
    accounts = list(cfg.probes.get("accounts") or []) if role.startswith("probe") else []
    accounts = accounts or list(cfg.executors.get("accounts") or [])
    accounts = [os.path.expanduser(a) for a in accounts] or [os.path.expanduser(os.environ.get("CODEX_HOME", "~/.codex"))]
    cool = state.data["accounts"]
    usable = [a for a in accounts if parse_ts(cool.get(a, {}).get("cooldown_until")) is None
              or parse_ts(cool[a]["cooldown_until"]) < now()]
    pool = usable or accounts
    if role in {"rnd", "kaizen"}:  # the lab and loss analysis take an account no conveyor run is using, when there is one
        busy = {str(r.get("account") or "") for r in state.data["runs"].values() if isinstance(r, dict)
                and r.get("status") == "running" and r.get("role") != role}
        pool = [a for a in pool if a not in busy] or pool
    # An idle account first (parallel runs land on different accounts), then the least loaded per unit of capacity
    # (executors.weights, e.g. a x50 plan = 50, a x20 = 20; unlisted = 1): a bigger plan takes proportionally more.
    # Ties go round-robin.
    weights = cfg.executors.get("weights") or {}
    load = {a: 0 for a in pool}
    for r in state.data["runs"].values():
        if isinstance(r, dict) and r.get("status") == "running" and r.get("account") in load:
            load[r["account"]] += 1
    idx = state.data.setdefault("rr", {}).get("all", 0)
    state.data["rr"]["all"] = idx + 1
    order = pool[idx % len(pool):] + pool[:idx % len(pool)]
    return min(order, key=lambda a: (load[a] > 0, (load[a] + 1) / float(weights.get(a, 1.0))))  # idle accounts first


def worker_argv(cfg: Config, role: str, brief_path: Path, last_path: Path, run_dir: Path) -> tuple[list[str], dict]:
    kind = (cfg.probes.get("kind") if role.startswith("probe") else "") or cfg.executors.get("kind", "codex")
    allowed = set(MIN_ENV) | set(cfg.executors.get("pass_env") or [])
    env = {k: v for k, v in os.environ.items() if k in allowed or k.startswith("LEAN_")}
    env.update({"LEAN_BRIEF": str(brief_path), "LEAN_LAST": str(last_path), "LEAN_RUN_DIR": str(run_dir),
                "LEAN_BOARD_URL": cfg.url, "LEAN_PROJECT_ROOT": str(cfg.root), "LEAN_ROLE": role,
                "LEAN_RUN_ID": run_dir.name,  # = the state["runs"] key: labels of what the run starts (lean.run=<id>)
                "LEAN_PROJECT_ID": cfg.slug})  # run ids are unique only per project: lean.project=<id> scopes a cleanup
    if role == "release" and cfg.release["mode"] == "cmd":
        # The project's release command, run by a shell that records its exit code: reap() has no wait status.
        # The brief path at the end of the line is the identity alive() checks against pid reuse.
        wrapper = ('/bin/sh -c "$LEAN_RELEASE_CMD"; rc=$?; printf %s "$rc" > "$LEAN_RUN_DIR/exit_code"; exit "$rc" # '
                   + shlex.quote(str(brief_path)))
        env["LEAN_RELEASE_CMD"] = cfg.release["cmd"]
        return ["/bin/sh", "-c", wrapper], env
    if kind == "custom":
        template = (cfg.probes.get("custom_command") if role.startswith("probe") else "") or cfg.executors.get("custom_command") or ""
        if not template:
            raise LeanError("executors.custom_command не задан", 2)
        cmd = template.replace("{brief_file}", str(brief_path)).replace("{last_file}", str(last_path))
        return ["/bin/sh", "-c", cmd], env
    if kind == "claude":
        argv = ["claude", "-p", "--output-format", "text", "--dangerously-skip-permissions"]
        if cfg.executors.get("model"):
            argv += ["--model", cfg.executors["model"]]
        return argv, env
    argv = [cfg.executors.get("codex_bin") or "codex", "exec", "--cd", str(cfg.root), "-o", str(last_path), "--json"]
    argv += list((cfg.probes if role.startswith("probe") else cfg.executors).get("extra_args") or [])
    source = cfg.probes if role.startswith("probe") and (cfg.probes.get("model") or cfg.probes.get("reasoning_effort")) else cfg.executors
    if source.get("model"):
        argv += ["-m", source["model"]]
    if source.get("reasoning_effort"):
        argv += ["-c", f'model_reasoning_effort="{source["reasoning_effort"]}"']
    argv.append("-")
    return argv, env


def spawn(cfg: Config, state: State, role: str, task: dict, brief: str, env_extra: dict | None = None, **meta) -> str:
    mine = set(release_cards({"task_id": task["id"], "cards": meta.get("cards")}))
    for r in state.data["runs"].values():
        if r.get("status") == "running" and r.get("role") == role and mine & set(release_cards(r)):
            raise LeanError(f"Для {', '.join(sorted(mine & set(release_cards(r))))} уже работает {role}")
    state.data["seq"] = int(state.data.get("seq", 0)) + 1
    run_id = f"{role}-{task['id']}-{now().strftime('%Y%m%d-%H%M%S')}-{state.data['seq']}"
    run_dir = cfg.state_dir / "runs" / run_id
    brief_path, last_path, out_path = run_dir / "brief.md", run_dir / "last.md", run_dir / "stdout.log"
    try:  # a start that fails leaves no run folder behind: only real runs have one
        run_dir.mkdir(parents=True, exist_ok=True)
        brief_path.write_text(brief, encoding="utf-8")
        account = pick_account(cfg, state, role)
        argv, env = worker_argv(cfg, role, brief_path, last_path, run_dir)
        env["LEAN_ACCOUNT"] = account
        env.update(env_extra or {})
        if argv[0] != "claude":
            env["CODEX_HOME"] = account
        with out_path.open("ab") as out, brief_path.open("rb") as stdin:
            # umask 022 for every worker: files a worker creates (release kits, overlays, rehearsal scripts) must be
            # readable by the service users that run them (a launchd/agent default of 077 broke 7/7 twice on 29.11).
            proc = subprocess.Popen(argv, stdin=stdin, stdout=out, stderr=subprocess.STDOUT,
                                    cwd=str(cfg.root), env=env, start_new_session=True, umask=0o022)
    except (OSError, LeanError) as error:
        shutil.rmtree(run_dir, ignore_errors=True)
        if isinstance(error, LeanError):
            raise
        raise LeanError(f"Не удалось запустить исполнителя: {error}")
    expect = os.path.basename(argv[0]) if argv[0] != "/bin/sh" else str(brief_path)
    state.data["runs"][run_id] = {"role": role, "task_id": task["id"], "pid": proc.pid, "account": account,
                                  "started_at": iso(), "status": "running", "argv": argv[:3], "dir": str(run_dir),
                                  "expect": expect, **meta}
    state.event("spawn", run_id=run_id, role=role, task_id=task["id"], pid=proc.pid, account=os.path.basename(account),
                brief_chars=len(brief))
    return run_id


def alive(pid: int, expect: str = "") -> bool:
    """True while the process exists and (when known) still runs the command we started."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        done, _ = os.waitpid(pid, os.WNOHANG)  # reap our own finished child
        if done != 0:
            return False
    except ChildProcessError:
        pass
    if expect:
        try:
            cmd = subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True, timeout=5).stdout
        except (OSError, subprocess.SubprocessError):
            return True
        if cmd and expect not in cmd:
            return False  # pid reused by an unrelated process after a restart
    return True


def kill_run(state: State, run_id: str, why: str, event: str = "kill") -> None:
    """End one own run: process group TERM, then KILL on the next call. ``event`` = "cancel" marks a stale probe (its
    reap writes no fallback audit and does not count the kind as attempted on that version)."""
    r = state.data["runs"].get(run_id)
    if not r or r.get("status") != "running":
        return
    if not alive(int(r["pid"]), r.get("expect", "")):
        return  # gone already; reap() finalises it
    if r.get("kill_requested"):
        try:
            os.killpg(os.getpgid(r["pid"]), signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass
        return
    try:
        os.killpg(os.getpgid(r["pid"]), signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        pass
    r["kill_requested"] = why
    if event == "cancel":
        r["cancelled"] = why
        state.event("cancel", run_id=run_id, role=r.get("role"), task_id=r.get("task_id"), candidate=r.get("candidate", ""), why=why)
    else:
        state.event("kill", run_id=run_id, why=why)


def codex_usage(path: Path) -> dict:
    """Sum token usage from codex exec --json output (turn.completed events)."""
    total = {"input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0, "turns": 0}
    try:
        with path.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if '"turn.completed"' not in line:
                    continue
                try:
                    usage = json.loads(line).get("usage") or {}
                except json.JSONDecodeError:
                    continue
                total["turns"] += 1
                for key in ("input_tokens", "cached_input_tokens", "output_tokens"):
                    total[key] += int(usage.get(key) or 0)
    except OSError:
        pass
    return total


def tail(path: Path, chars: int = 1500) -> str:
    try:
        data = path.read_bytes()
    except OSError:
        return ""
    return data[-chars:].decode("utf-8", "replace")


# ───────────────────────────── agent health ──────────────────────────

LOG_TAIL_BYTES = 256 * 1024
MESSAGE_CHARS = 160
NO_DATA = "нет данных"
# Urgency order: a session waiting for its owner first (only a human can unblock it), then technical trouble.
LEVEL_ORDER = {"waiting": 0, "dead": 1, "red": 2, "yellow": 3, "nodata": 4, "green": 5}
HEX_RUN_RE = re.compile(r"(?<![0-9A-Za-z-])([0-9a-f]{8})[0-9a-f]{4,}(?![0-9A-Za-z-])")


def tail_lines(path: Path, limit: int = LOG_TAIL_BYTES) -> list[str]:
    """The last lines of a file within ``limit`` bytes; a line cut by the window start is dropped. Missing -> []."""
    try:
        with path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            start = max(0, size - limit)
            fh.seek(start)
            data = fh.read()
    except OSError:
        return []
    lines = data.decode("utf-8", "replace").splitlines()
    if start > 0 and lines:
        lines = lines[1:]
    return lines


def one_line(text: Any, limit: int = MESSAGE_CHARS) -> str:
    return clip(collapse(text), limit)


def tidy_message(text: Any, limit: int = MESSAGE_CHARS) -> str:
    """An agent's prose for display: markdown ** and backticks dropped, long hex ids (commit hashes) cut to 8 chars,
    so the clip keeps words. UUIDs and hyphenated ids are left whole; commands are not tidied."""
    text = collapse(text).replace("**", "").replace("`", "")
    return one_line(HEX_RUN_RE.sub(r"\1", text), limit)


def parse_exec_log(path: Path) -> dict:
    """Last activity facts from a worker stdout.log (``codex exec --json`` event lines).

    Returns {"message", "event_at", "events", "bad"}: message is the text of the last completed agent_message,
    else "команда: <last command_execution>", else the last plain-text line when the log has no JSON events at
    all (claude/custom workers), else "". Unreadable, partial or non-JSON lines are counted, never raised.
    """
    agent_msg = command = plain = ""
    event_at = None
    events = bad = 0
    for line in tail_lines(path):
        line = line.strip()
        if not line:
            continue
        try:
            e = json.loads(line)
        except json.JSONDecodeError:
            bad += 1
            plain = line
            continue
        if not isinstance(e, dict):
            bad += 1
            continue
        events += 1
        ts = parse_ts(e.get("timestamp"))
        if ts and (event_at is None or ts > event_at):
            event_at = ts
        item = e.get("item")
        if not isinstance(item, dict):
            continue
        if e.get("type") == "item.completed" and item.get("type") == "agent_message" and collapse(item.get("text")):
            agent_msg = item["text"]
        elif e.get("type") in {"item.started", "item.completed"} and item.get("type") == "command_execution" \
                and collapse(item.get("command")):
            command = item["command"]
    if agent_msg:
        message = tidy_message(agent_msg)
    elif command:
        message = one_line("команда: " + collapse(command))
    elif plain and not events:
        message = one_line("вывод: " + plain)
    else:
        message = ""
    return {"message": message, "event_at": event_at, "events": events, "bad": bad}


def _message_text(payload: dict) -> str:
    parts = payload.get("content")
    if isinstance(parts, list):
        return collapse([c.get("text", "") for c in parts if isinstance(c, dict)])
    return collapse(parts)


def parse_rollout(path: Path) -> dict:
    """Facts from an interactive Codex rollout (lines {timestamp, type, payload}), read from the file tail.

    Returns {"last_at", "message", "state", "since"}: last_at is the timestamp of the last parsed line (file mtime
    when none parses); message is the newest assistant message (response_item message role=assistant, the older
    event_msg agent_message, or task_complete.last_agent_message); state is "waiting" when the last lifecycle event
    is task_complete or turn_aborted, "working" when task_started came later, "" when no lifecycle event is in the
    tail; since is the time of that lifecycle event.
    """
    window = LOG_TAIL_BYTES
    while True:  # a long turn pushes its task_started far back: widen the tail until a lifecycle event shows
        facts = _parse_rollout_lines(tail_lines(path, window))
        try:
            whole = window >= path.stat().st_size
        except OSError:
            whole = True
        if facts["state"] or whole or window >= ROLLOUT_MAX_BYTES:
            break
        window *= 4
    if facts["last_at"] is None:
        try:
            facts["last_at"] = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
        except OSError:
            pass
    facts["since"] = facts["since"] or facts["last_at"]
    return facts


ROLLOUT_MAX_BYTES = 16 * 1024 * 1024
ROLLOUT_MARKERS = ('"assistant"', '"agent_message"', '"task_started"', '"task_complete"', '"turn_aborted"')


def _parse_rollout_lines(lines: list[str]) -> dict:
    last_at = life_at = None
    message, state = "", ""
    for i, line in enumerate(lines):
        is_last = i >= len(lines) - 3
        if not is_last and not any(m in line for m in ROLLOUT_MARKERS):
            continue  # only the tail lines carry the activity time; others matter only when they are lifecycle/message
        try:
            e = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(e, dict):
            continue
        ts = parse_ts(e.get("timestamp"))
        if ts:
            last_at = ts if last_at is None or ts > last_at else last_at
        p = e.get("payload")
        if not isinstance(p, dict):
            continue
        kind = p.get("type")
        text = ""
        if e.get("type") == "response_item" and kind == "message" and p.get("role") == "assistant":
            text = _message_text(p)
        elif e.get("type") == "event_msg" and kind == "agent_message":
            text = collapse(p.get("message"))
        elif e.get("type") == "event_msg" and kind == "task_complete":
            text = collapse(p.get("last_agent_message"))
        if text:
            message = text
        if e.get("type") == "event_msg" and kind in {"task_started", "task_complete", "turn_aborted"}:
            state = "working" if kind == "task_started" else "waiting"
            life_at = ts or life_at
    return {"last_at": last_at, "message": tidy_message(message), "state": state, "since": life_at}


def codex_homes(cfg: Config) -> list[Path]:
    """Where interactive rollouts may live: configured executor/probe accounts, then every ~/.codex* folder."""
    seen, out = set(), []
    for a in [*(cfg.executors.get("accounts") or []), *(cfg.probes.get("accounts") or [])]:
        out.append(Path(os.path.expanduser(str(a))))
    try:
        out += sorted(p for p in Path.home().glob(".codex*") if p.is_dir())
    except OSError:
        pass
    result = []
    for p in out:
        key = str(p)
        if key not in seen:
            seen.add(key)
            result.append(p)
    return result


def find_rollout(cfg: Config, session: str) -> Path | None:
    """The newest rollout-*-<session>.jsonl under any Codex home (session id validated as a UUID at load)."""
    best, best_m = None, -1.0
    for home in codex_homes(cfg):
        try:
            for f in (home / "sessions").glob(f"*/*/*/rollout-*-{session}.jsonl"):
                m = f.stat().st_mtime
                if m > best_m:
                    best, best_m = f, m
        except OSError:
            continue
    return best


def local_hm(dt: datetime | None, now_: datetime) -> str:
    """HH:MM in the system's local time for that instant (DST-correct); with the date when it is not today."""
    if dt is None:
        return "—"
    loc = dt.astimezone()
    return loc.strftime("%H:%M") if loc.date() == now_.astimezone().date() else loc.strftime("%d.%m %H:%M")


def fmt_minutes(minutes: float) -> str:
    m = max(0, int(minutes))
    return f"{m} мин" if m < 60 else f"{m // 60} ч {m % 60} мин"


def fmt_age(dt: datetime | None, now_: datetime) -> str:
    """"N мин назад (HH:MM)" / "N ч M мин назад (HH:MM)"; "нет данных" without a time."""
    if dt is None:
        return NO_DATA
    minutes = (now_ - dt).total_seconds() / 60
    return f"{fmt_minutes(minutes)} назад ({local_hm(dt, now_)})"


def health_level(minutes: float | None, cfg: Config) -> tuple[str, str]:
    """(level, indicator) by silence: green up to agent_quiet_minutes (never above stall_minutes), yellow up to
    stall_minutes, red beyond — the same strict > stall_minutes the executor stall-kill uses. The indicator holds no
    durations: the age column says how long ago, so a line never repeats it."""
    if minutes is None:
        return "nodata", "⚪ " + NO_DATA
    stall = float(cfg.limits["stall_minutes"])
    quiet = min(float(cfg.limits["agent_quiet_minutes"]), stall)
    if minutes <= quiet:
        return "green", "🟢 активен"
    if minutes <= stall:
        return "yellow", "🟡 тихо"
    return "red", "🔴 молчит"


def pid_present(pid: int, expect: str = "") -> bool:
    """Like alive() but never reaps: a finished child stays a zombie (and keeps its pid) until reap() records the
    run, so a display check can not free a pid that a later stall-kill might hit after reuse. Zombie -> False."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        out = subprocess.run(["ps", "-o", "stat=,command=", "-p", str(pid)], capture_output=True, text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return True  # cannot tell: the process exists
    if not out:
        return False
    stat, _, cmd = out.partition(" ")
    if stat.startswith("Z"):
        return False
    return not (expect and cmd and expect not in cmd)


def _bucket(minutes: float | None) -> int:
    """Coarse age bucket for note digests: changes at 5, 15, 30, 60 min, then hourly."""
    if minutes is None:
        return -1
    for i, edge in enumerate((5, 15, 30, 60)):
        if minutes < edge:
            return i
    return 4 + int(minutes // 60)


def _run_row(cfg: Config, run_id: str, r: dict, task: dict | None, now_: datetime) -> dict:
    run_dir = Path(r["dir"])
    log = parse_exec_log(run_dir / "stdout.log")
    last, minutes, hard = run_signals(r, task, now_)
    if log["event_at"] and log["event_at"] > last:
        last = log["event_at"]
        minutes = (now_ - last).total_seconds() / 60
    try:
        pid_ok = pid_present(int(r["pid"]), r.get("expect", ""))
    except (KeyError, TypeError, ValueError):
        pid_ok = False
    level, indicator = health_level(minutes, cfg)
    over = False
    if not pid_ok:
        level, indicator = "dead", "⚫ снят технологом" if r.get("kill_requested") else "⚫ процесс не найден"
    elif hard > float(cfg.rnd["max_minutes"] if r.get("role") == "rnd" else cfg.kaizen["max_minutes"] if r.get("role") == "kaizen"
                      else cfg.limits["max_minutes"]):  # assess() removes it
        level, indicator, over = "red", f"🔴 дольше лимита {fmt_minutes(hard)}", True
    if r.get("kill_requested") and pid_ok:
        indicator += " · снимается"
    return {"kind": "run", "id": run_id, "name": r.get("role", "?"), "role": r.get("role", "?"),
            "task_id": r.get("task_id") or "", "account": os.path.basename(str(r.get("account") or "")) or "—",
            **({"study": clip(r.get("study_title") or r.get("study") or "", 60)} if r.get("role") == "rnd" else {}),
            "started_at": r.get("started_at"), "last_activity": iso(last), "age_minutes": round(minutes, 1),
            "age": fmt_age(last, now_), "level": level, "indicator": indicator, "pid": r.get("pid"), "alive": pid_ok,
            "over_limit": over, "last_message": log["message"] or NO_DATA, "bucket": _bucket(minutes)}


def finished_status(r: dict) -> tuple[str, str]:
    """(mark, words) for a finished run, from what reap()/kill recorded — never a ✓ for a killed or empty run."""
    effect = str(r.get("effect") or "")
    if r.get("status") == "killed":
        return "✗", "снят технологом" if r.get("kill_requested") else f"остановлен ({r.get('why') or 'вручную'})"
    if r.get("quota"):
        return "⚠", "упёрся в лимит аккаунта"
    if r.get("role") == "release" and len(release_cards(r)) > 1 and r.get("status") == "exited":
        return ("⚠" if r.get("violation") else "✓"), "пачка · " + clip(effect, 160)
    if r.get("role") == "release":
        if effect.startswith("нечего выпускать"):
            return "✓", "закрыто без выпуска · " + clip(effect, 140)
        if effect.startswith("выпущено на другой"):
            return "⚠", "выпущено не на той версии"
        if effect.startswith("пересобрано"):
            return ("⚠" if r.get("violation") else "✓"), "пересобрано на основе, на пробы"
        if effect.startswith("кандидат без основы") or effect.startswith("версия сменена"):
            return ("⚠" if r.get("violation") else "✓"), clip(effect, 120)
        if effect.startswith("выпущено"):
            return "✓", "выпущено"
        if effect.startswith("отложено"):
            return "✓", "отложено по окну"
        if effect.startswith(RELEASE_STOP_LABEL):  # refused before the switch: production unchanged, never «откат»
            return ("⚠" if r.get("violation") else "✓"), clip(effect, 160)
        if effect.startswith("откат") or effect.startswith("сбой"):
            return "⚠", "откат, удержание" if effect.startswith("откат") else "сбой команды выпуска"
        if r.get("status") == "exited":
            return "⚠", "выпуск: ничего не записано" if "ничего не записано" in effect else "выпуск без результата"
    if r.get("role") == "decider" and r.get("status") == "exited":
        if "вне пакета" in effect:
            return "⚠", "нарушил правила решений"
        if effect.startswith("решено 0, эскалировано 0"):
            return "⚠", "ничего не записано"
        return "✓", "завершён"
    if r.get("role") == "strategist" and r.get("status") == "exited":
        if "ответа JSON нет" in effect:
            return "⚠", "стратег не вернул вердикт"
        if "без вердикта" in effect or "запись не прошла" in effect:
            return "⚠", "сверка неполная · " + clip(effect, 120)
        return "✓", "сверка · " + clip(effect, 140)
    if r.get("role") == "kaizen" and r.get("status") == "exited":
        if "отчёт не записан" in effect:
            return "⚠", "разбор потерь без отчёта"
        return "✓", "разбор потерь · " + clip(effect, 140)
    if r.get("role") == "rnd" and r.get("status") == "exited":
        if "отчёт не записан" in effect:
            return "⚠", "исследование без отчёта"
        return "✓", "исследование · " + clip(effect, 140)
    if r.get("role") == "planner" and "ничего не записано" in effect:
        return "⚠", "завершился без карточек и заметки"
    if r.get("role") == "planner" and any(x in effect for x in ("сверх лимита", "без proposed_by", "без автора", "изменил существующие", "предложено ?")):
        return "⚠", "нарушил правила планировщика"
    if "не закрыта" in effect or "ничего не записано" in effect:
        return "⚠", "завершился, не закрыв карточку"
    if "аудит не записан" in effect:
        return "⚠", "завершился без аудита"
    if r.get("status") != "exited":
        return "⚪", f"статус {r.get('status') or NO_DATA}"
    return "✓", "завершён"


def _finished_row(run_id: str, r: dict, now_: datetime) -> dict:
    ended, started = parse_ts(r.get("ended_at")), parse_ts(r.get("started_at"))
    outcome = ""
    try:
        for line in (Path(r["dir"]) / "last.md").read_text(encoding="utf-8", errors="replace").splitlines():
            if line.strip():
                outcome = line.strip().lstrip("#").strip()
                break
    except (OSError, KeyError, TypeError):
        pass
    mark, words = finished_status(r)
    reason = r.get("kill_requested") if r.get("status") == "killed" else ""
    outcome = tidy_message("; ".join(x for x in (reason, outcome or r.get("verdict") or r.get("effect") or r.get("why")) if x) or NO_DATA)
    duration = (ended - started).total_seconds() / 60 if ended and started else None
    return {"kind": "finished", "id": run_id, "name": r.get("role", "?"), "role": r.get("role", "?"),
            "task_id": r.get("task_id") or "", "account": os.path.basename(str(r.get("account") or "")) or "—",
            "status": r.get("status"), "mark": mark, "status_text": words, "finished_at": r.get("ended_at"),
            "finished": local_hm(ended, now_), "duration_minutes": round(duration, 1) if duration is not None else None,
            "duration": fmt_minutes(duration) if duration is not None else NO_DATA, "outcome": outcome}


def _watch_row(cfg: Config, w: dict, now_: datetime) -> dict:
    row = {"kind": "watch", "id": w["codex_session"], "name": w["name"], "role": "сеанс", "task_id": "",
           "account": "—", "last_activity": None, "age_minutes": None, "age": NO_DATA, "level": "dead",
           "indicator": "⚫ сеанс не найден", "last_message": NO_DATA, "waiting_for": NO_DATA, "bucket": -1}
    path = find_rollout(cfg, w["codex_session"])
    if not path:
        return row
    row["account"] = path.parents[4].name  # <home>/sessions/YYYY/MM/DD/rollout-*.jsonl
    facts = parse_rollout(path)
    last = facts["last_at"]
    minutes = (now_ - last).total_seconds() / 60 if last else None
    level, indicator = health_level(minutes, cfg)
    if facts["state"] == "waiting":
        level, indicator, waiting = "waiting", f"⏸ ждёт вас с {local_hm(facts['since'], now_)}", "ждёт человека"
        row["since"] = iso(facts["since"]) if facts["since"] else None
    elif facts["state"] == "working":
        waiting = "работает"
    else:
        waiting = NO_DATA
    row.update({"last_activity": iso(last) if last else None, "age_minutes": round(minutes, 1) if minutes is not None else None,
                "age": fmt_age(last, now_), "level": level, "indicator": indicator,
                "last_message": facts["message"] or NO_DATA, "waiting_for": waiting, "bucket": _bucket(minutes)})
    return row


def _technologist_row(cfg: Config, state: State, now_: datetime, heartbeat: datetime | None) -> dict:
    last = heartbeat or parse_ts((state.data.get("last_tick") or {}).get("at"))
    minutes = (now_ - last).total_seconds() / 60 if last else None
    level, indicator = health_level(None if minutes is None else max(0.0, minutes - float(cfg.poll_seconds) / 60), cfg)
    return {"kind": "technologist", "id": "technologist", "name": "технолог", "role": "технолог", "task_id": "",
            "account": "—", "last_activity": iso(last) if last else None,
            "age_minutes": round(minutes, 1) if minutes is not None else None, "age": fmt_age(last, now_),
            "level": level, "indicator": indicator, "bucket": _bucket(minutes),
            "last_message": "последний такт" if last else "тактов ещё не было (технолог не запускался)"}


def _error_row(kind: str, key: str, r: Any, error: Exception) -> dict:
    return {"kind": kind, "id": key, "name": (r.get("role") if isinstance(r, dict) else None) or "?", "role": "?",
            "task_id": (r.get("task_id") if isinstance(r, dict) else None) or "", "account": "—", "last_activity": None,
            "age_minutes": None, "age": NO_DATA, "level": "nodata", "indicator": "⚪ " + NO_DATA,
            "last_message": one_line(f"{NO_DATA}: {type(error).__name__}"), "bucket": -1, "outcome": NO_DATA,
            "finished": "—", "duration": NO_DATA, "mark": "⚪", "status_text": NO_DATA}


def agent_health(cfg: Config, state: State, now_: datetime | None = None, tasks: list | None = None,
                 heartbeat: datetime | None = None) -> list[dict]:
    """One row per agent: the technologist, running runs, watched interactive sessions, runs finished within
    limits.agents_recent_hours. ``tasks`` (board cards) lets run activity include card writes, as the stall-kill
    rule does; ``heartbeat`` is the technologist's current tick. Odd records become visible "нет данных" rows."""
    now_ = now_ or now()
    by_id = {t.get("id"): t for t in tasks or [] if isinstance(t, dict)}
    rows = [_technologist_row(cfg, state, now_, heartbeat)]
    recent = now_ - timedelta(hours=float(cfg.limits["agents_recent_hours"]))
    live, finished = [], []
    for run_id, r in (state.data.get("runs") or {}).items():
        try:
            if r.get("status") == "running":
                live.append(_run_row(cfg, run_id, r, by_id.get(r.get("task_id")), now_))
            else:
                ended = parse_ts(r.get("ended_at"))
                if ended and ended >= recent:
                    finished.append(_finished_row(run_id, r, now_))
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
            (live if isinstance(r, dict) and r.get("status") == "running" else finished).append(_error_row("run", run_id, r, error))
    watched = []
    for w in (cfg.raw.get("agents") or {}).get("watch", []):
        try:
            watched.append(_watch_row(cfg, w, now_))
        except (OSError, ValueError, KeyError, TypeError) as error:
            watched.append({**_error_row("watch", w["codex_session"], {}, error), "name": w["name"], "waiting_for": NO_DATA})
    live += watched  # runs and sessions in one urgency order: a session waiting for its owner is never last
    live.sort(key=lambda x: (LEVEL_ORDER.get(x["level"], 9), -(x.get("age_minutes") or 0), x.get("role", ""), x.get("task_id", "")))
    finished.sort(key=lambda x: x.get("finished_at") or "", reverse=True)
    return rows + live + finished


def health_line(row: dict) -> str:
    """One display line: "🟢 активен · executor · task · 3 мин назад (14:31): сообщение"."""
    if row["kind"] == "finished":
        head = f"{row.get('mark', '✓')} {row['role']} · {row['task_id'] or '—'} · {row.get('status_text', 'завершён')} {row['finished']} за {row['duration']}"
        return f"{head}: {row['outcome']}"
    who = row["name"] if row["kind"] != "run" else row["role"]
    parts = [row["indicator"], who] + ([row["task_id"]] if row.get("task_id") else []) + [row["age"]]
    line = " · ".join(parts)
    if row["kind"] == "watch" and row.get("waiting_for") not in (None, NO_DATA) and row["level"] != "waiting":
        line += f" · {row['waiting_for']}"
    return f"{line}: {row['last_message']}"


def _who(row: dict) -> str:
    return row["name"] if row["kind"] != "run" else f"{row['role']} {row['task_id']}".strip()


def note_label(row: dict, now_: datetime) -> str:
    """The indicator with absolute times only ("🔴 молчит с 13:50"): a throttled journal note never shows a
    relative age that goes stale between rewrites. Live "N мин назад" stays in agents.md, status and agents."""
    hm = local_hm(parse_ts(row.get("last_activity")), now_)
    level, ind = row["level"], row["indicator"]
    tail = " · снимается" if ind.endswith(" · снимается") else ""
    if level == "waiting":
        return ind
    if row.get("over_limit"):
        return f"🔴 дольше лимита, запущен в {local_hm(parse_ts(row.get('started_at')), now_)}{tail}"
    if level in {"yellow", "red"}:
        return f"{ind.removesuffix(tail)} с {hm}{tail}"
    if level == "nodata" or hm == "—":
        return ind
    return f"{ind.removesuffix(tail)}, активность {hm}{tail}" if level == "dead" else f"{ind.removesuffix(tail)} в {hm}{tail}"


def health_counts(rows: list[dict]) -> dict:
    counts = {k: 0 for k in LEVEL_ORDER}
    for r in rows:
        if r["kind"] in {"run", "watch"}:
            counts[r["level"]] = counts.get(r["level"], 0) + 1
    return counts


def health_worst(rows: list[dict], now_: datetime | None = None) -> str:
    """Who needs the owner, then the most urgent technical problem; absolute times only (a note field)."""
    now_ = now_ or now()
    waiting = [r for r in rows if r["kind"] == "watch" and r["level"] == "waiting"]
    tech = [r for r in rows if r["kind"] in {"run", "watch", "technologist"} and r["level"] in {"dead", "red", "yellow", "nodata"}]
    parts = []
    if waiting:
        names = [f"{r['name']} с {local_hm(parse_ts(r.get('since') or r.get('last_activity')), now_)}" for r in waiting[:4]]
        parts.append("Ждёт вашего ответа: " + ", ".join(names) + (f" и ещё {len(waiting) - 4}" if len(waiting) > 4 else ""))
    if tech:
        worst = min(tech, key=lambda r: (LEVEL_ORDER[r["level"]], -(r.get("age_minutes") or 0)))
        parts.append(f"{_who(worst)}: {note_label(worst, now_)}")
    return "; ".join(parts) + "." if parts else "Все агенты на связи."


def health_markdown(rows: list[dict], cfg: Config, now_: datetime) -> str:
    def cell(x: Any) -> str:
        return str(x if x not in (None, "") else "—").replace("|", "\\|")
    quiet = fmt_minutes(min(float(cfg.limits["agent_quiet_minutes"]), float(cfg.limits["stall_minutes"])))
    out = [f"# Агенты · {local_hm(now_, now_)}\n",
           f"Пороги: 🟢 активен — тишина до {quiet}; 🟡 тихо — до {fmt_minutes(float(cfg.limits['stall_minutes']))}; "
           f"🔴 молчит — дольше (исполнителя технолог снимает, пробы и сеансы только отмечаются); "
           f"🔴 дольше лимита — запуск дольше {fmt_minutes(float(cfg.limits['max_minutes']))}, снимается любой; "
           "· снимается — остановка уже идёт; ⏸ ждёт вашего ответа; ⚫ процесс или сеанс не найден; ⚪ нет данных.\n",
           "| Индикатор | Агент | Задача | Аккаунт | Последняя активность | Последнее сообщение |", "|---|---|---|---|---|---|"]
    for r in rows:
        if r["kind"] == "finished":
            continue
        who = r["role"] if r["kind"] == "run" else r["name"]
        extra = r["kind"] == "watch" and r.get("waiting_for") not in (None, NO_DATA) and r["level"] != "waiting"
        msg = r["last_message"] + (f" ({r['waiting_for']})" if extra else "")
        out.append("| " + " | ".join(cell(x) for x in (r["indicator"], who, r.get("task_id"), r["account"], r["age"], msg)) + " |")
    done = [r for r in rows if r["kind"] == "finished"]
    out += [f"\n## Завершены за {cfg.limits['agents_recent_hours']} ч · {len(done)}\n"]
    if done:
        out += ["| Статус | Агент | Задача | Завершён | Длительность | Итог |", "|---|---|---|---|---|---|"]
        out += ["| " + " | ".join(cell(x) for x in (f"{r.get('mark', '✓')} {r.get('status_text', 'завершён')}", r["role"], r["task_id"],
                                                     r["finished"], r["duration"], r["outcome"])) + " |" for r in done]
    else:
        out.append("- нет")
    return "\n".join(out) + "\n"


def agents_note(rows: list[dict], now_: datetime | None = None, beat: tuple | None = None) -> tuple[dict, str]:
    """Journal note lean-agents (fields) and its digest. Lines carry absolute times only, so a throttled note is
    never stale; the message clip shrinks with the number of agents so as many whole lines as possible fit in 500.
    ``beat`` = (tick time, previous tick on time, bucket minutes): the title shows "технолог ✓ HH:MM" (⚠ after a
    gap) and the digest carries the tick time bucketed to the note window, so a live technologist rewrites the note
    at least once per window even when nothing else changed."""
    now_ = now_ or now()
    c = health_counts(rows)
    title = f"Агенты · 🟢 {c['green']} 🟡 {c['yellow']} 🔴 {c['red']}" + (f" ⏸ {c['waiting']}" if c["waiting"] else "") \
        + (f" ⚫ {c['dead']}" if c["dead"] else "") + (f" ⚪ {c['nodata']}" if c["nodata"] else "")
    beat_key = None
    if beat is not None:
        at, on_time, window = beat
        title += f" · технолог {'✓' if on_time else '⚠'} {local_hm(at, now_)}"
        step = max(float(window), 1.0) * 60  # agents_note_minutes = 0 is valid: bucket by the minute
        beat_key = [int(at.timestamp() // step), bool(on_time)]
    live = [r for r in rows if r["kind"] in {"run", "watch"}]  # already in urgency order, waiting first
    heads = [" · ".join([note_label(r, now_), ("R&D" if r.get("role") == "rnd" else "разбор потерь" if r.get("role") == "kaizen" else r["role"]) if r["kind"] == "run" else r["name"]]
                        + ([r["task_id"]] if r.get("task_id") else [f"исследование {r['study']}"] if r.get("study") else []))
             for r in live]

    def build(limit: int) -> list[str]:
        lines, used = [], 0
        for i, head in enumerate(heads):  # whole lines; the overflow is counted, never cut mid-line
            line = f"{head}: {clip(live[i]['last_message'], limit)}"
            reserve = len(f"\n… ещё {len(heads) - i - 1}") if i < len(heads) - 1 else 0
            if used + len(line) + reserve > 500:
                return lines + [f"… ещё {len(heads) - i}"]
            lines.append(line)
            used += len(line) + 1
        return lines
    body_lines = []
    for limit in (MESSAGE_CHARS, 110, 80, 60, 40):
        body_lines = build(limit)
        if not body_lines or not body_lines[-1].startswith("… ещё "):
            break
    body = clip("\n".join(body_lines) or "Живых запусков и наблюдаемых сеансов нет.", 500)
    done = [r for r in rows if r["kind"] == "finished"]
    result = clip("; ".join(clip(health_line(r)[2:], 150) for r in done[:5]) or "Завершённых запусков за окно нет.", 600)
    fields = {"title": title, "timing": iso()[:16], "body": body, "result": result, "next": clip(health_worst(rows, now_), 320),
              "evidence": ["outputs/lean/agents.md"]}

    def activity_step(r: dict) -> Any:  # live rows: last activity to 5 min, so a busy agent's note does not go stale
        at = parse_ts(r.get("last_activity")) if r["kind"] in {"run", "watch"} else None
        return int(at.timestamp() // 300) if at else None
    digest = sha(json.dumps([[r["kind"], r["id"], r.get("level"), r.get("indicator"), activity_step(r), r.get("last_message"),
                              r.get("waiting_for"), r.get("since"), r.get("outcome"), r.get("status_text")]
                             for r in rows if r["kind"] != "technologist"] + [beat_key], ensure_ascii=False))
    return fields, digest


def write_agents(cfg: Config, state: State, board: Any, rows: list[dict], now_: datetime) -> None:
    """outputs/lean/agents.md every tick; the lean-agents note throttled by limits.agents_note_minutes."""
    cfg.outputs_dir.mkdir(parents=True, exist_ok=True)
    (cfg.outputs_dir / "agents.md").write_text(health_markdown(rows, cfg, now_), encoding="utf-8")
    if not cfg.enforced("notes"):
        return
    # At write time state["last_tick"] is still the previous tick: a gap longer than 3 polls (or no previous tick:
    # a fresh start after downtime) shows "технолог ⚠" until the next on-time write.
    prev = parse_ts((state.data.get("last_tick") or {}).get("at"))
    on_time = prev is not None and (now_ - prev).total_seconds() <= 3 * float(cfg.poll_seconds)
    window = float(cfg.limits["agents_note_minutes"])
    fields, digest = agents_note(rows, now_, (now_, on_time, window))
    upsert_note(state, board, "lean-agents", fields, window, digest)


def upsert_note(state: State, board: Any, nid: str, fields: dict, minutes: float, digest: str | None = None) -> bool:
    """Write a journal note at most once per ``minutes``; an unchanged digest only every 6 hours. True if written."""
    if digest is None:
        digest = sha(json.dumps({k: v for k, v in fields.items() if k != "timing"}, ensure_ascii=False, sort_keys=True))
    prev = state.data["notes"].get(nid, {})
    last = parse_ts(prev.get("at"))
    if last and (now() - last) < timedelta(minutes=minutes):
        return False  # at most one write per note per throttle window, changed or not
    if prev.get("digest") == digest and last and (now() - last) < timedelta(hours=6):
        return False  # unchanged: refresh the timestamp only every 6 hours
    try:
        board.upsert("journal", nid, fields)
        state.data["notes"][nid] = {"digest": digest, "at": iso()}
        return True
    except LeanError as error:
        state.event("error", what=f"note-{nid}", error=str(error))
        return False


def reap(cfg: Config, state: State, board: Board, data: dict) -> dict:
    """Record finished runs, verify their board effect, cool down exhausted accounts. Returns the board data the rest
    of the tick works on: a fresh read when a planner run was reaped (it holds the cards the run posted at its end and
    the conveyor's own holds on them), otherwise the tick's read."""
    current = data
    if kaizen_on(cfg) and isinstance(data, dict) and isinstance(data.get("tasks"), list):
        try:  # countermeasure cards a refused write left pending
            kaizen_settle(cfg, state, board, data)
        except Exception as error:  # noqa: BLE001 - loss analysis bookkeeping never stops the line's reap
            state.event("error", what="kaizen-settle", error=f"{type(error).__name__}: {error}")
    if rnd_on(cfg) and isinstance(data, dict) and isinstance(data.get("tasks"), list):
        try:  # cards of a finished study that an unread board or a refused write left pending
            rnd_settle(cfg, state, board, data)
        except Exception as error:  # noqa: BLE001 - the lab's bookkeeping never stops the line's reap
            state.event("error", what="rnd-settle", error=f"{type(error).__name__}: {error}")
    for run_id, r in list(state.data["runs"].items()):
        if r.get("status") != "running" or alive(int(r["pid"]), r.get("expect", "")):
            continue
        run_dir = Path(r["dir"])
        out = tail(run_dir / "stdout.log", 4000)
        r["usage"] = codex_usage(run_dir / "stdout.log")
        r["status"] = "killed" if r.get("kill_requested") else "exited"
        r["ended_at"] = iso()
        if QUOTA_RE.search(out) and not (r.get("role") == "release" and r.get("mode") == "cmd"):  # a deploy log is not an account
            until = now() + timedelta(minutes=int(cfg.executors.get("cooldown_minutes", 120)))
            state.data["accounts"][r["account"]] = {"cooldown_until": iso(until), "why": "лимит аккаунта"}
            r["quota"] = True
        tid = r.get("task_id")
        task = next((t for t in data.get("tasks", []) if t["id"] == tid), None)
        effect = ""
        if r["role"] == "executor":
            effect = f"статус {task.get('status')}" if task else "карточка не найдена"
            if task and release_skipped(task):
                effect += f" · закрыто без выпуска: {clip(task.get('release_skip'), 120)}"
            if task and task.get("status") == "in_progress":
                silent = r.get("version_at") is not None and task.get("version") == r.get("version_at")
                effect += " · на доску ничего не записано" if silent else " · карточка не закрыта (ни ready, ни hold)"
                d = state.data["dispatched"].setdefault(tid, {"retries": 0, "at": iso(), "returns": 0})
                retries = int(d.get("retries", 0))
                if r.get("quota"):
                    d["needs_retry"] = True  # the account ran dry, not the executor
                    r["retry"] = True
                elif retries < int(cfg.limits["executor_retries"]) and cfg.enforced("dispatch"):
                    d.update({"retries": retries + 1, "at": iso(), "needs_retry": True})
                    r["retry"] = True
                elif cfg.enforced("dispatch"):
                    d["needs_retry"] = False
                    d["retries"] = retries + 1
                    try:
                        board.write("task", tid, {"status": "hold", "blocker": clip(f"Конвейер: исполнитель {retries + 1} раз завершился, не закрыв карточку. Хвост вывода: {out[-300:]}", 500),
                                                  "blocker_owner": "владелец", "next": "Решить: уточнить критерий или снять карточку.",
                                                  "due": iso(now() + timedelta(days=1))}, task["version"])
                    except LeanError as error:
                        state.event("error", what="hold-after-retries", error=str(error))
        elif r["role"].startswith("probe") and r.get("cancelled"):
            # A stale probe the line stopped: no fallback audit, and the kind is not spent on that version (a card back
            # in the check on the same version gets a fresh probe).
            effect = f"проба отменена: {r['cancelled']}"
        elif r["role"].startswith("probe") and isinstance(r.get("audit_ids"), dict) and r.get("train_cards"):
            effect = probe_train_effect(cfg, state, board, r, data, out)
        elif r["role"].startswith("probe"):
            kind = r["role"].split("-", 1)[1]
            audit_id = r.get("audit_id", "")
            exists = any(e.get("id") == audit_id for e in data.get("entries", []))
            effect = "аудит записан" if exists else "аудит не записан"
            key = f"{tid}:{r.get('candidate','')}"
            state.data["probes"].setdefault(key, []).append(kind)
            if not exists and cfg.enforced("probe") and task:
                try:
                    board.write("audit", audit_id, version=0, fields={
                        "title": f"{'Проверка результата' if kind == RESULT_PROBE else 'Проба ' + kind.upper()} · {clip(task.get('title',''),60)}", "task_id": tid, "probe": kind,
                        "candidate": r.get("candidate", ""), "verdict": "НЕ ПРОВЕРЕНО",
                        "criterion": clip(task.get("criterion") or task.get("next") or task.get("title"), 320),
                        "timing": f"{r['started_at'][:16]} – {r['ended_at'][:16]}",
                        "result": clip(f"Проба завершилась без записи аудита. Код/хвост: {out[-250:]}", 600),
                        "next": "Повторить пробу вручную или уточнить команду пробы в lean.toml.",
                        "evidence": [str(Path(r["dir"]).relative_to(Path.home())) if Path(r["dir"]).is_relative_to(Path.home()) else r["dir"]],
                    })  # create-only: never overwrite a verdict the probe managed to write
                except LeanError as error:
                    state.event("error", what="probe-fallback", error=str(error))
        elif r["role"] == "news":
            effect = "черновик: " + (task.get("news_draft", "нет") if task else "?")
        elif r["role"] == "planner":
            try:  # the tick read the board before this run ended: cards posted at the very end are only in a fresh read
                fresh, stale = board.read(), ""
                if not isinstance(fresh, dict) or not isinstance(fresh.get("tasks"), list):
                    raise LeanError(f"ответ доски без списка tasks ({type(fresh).__name__})")
            except LeanError as error:
                fresh, stale = current, f" · доска не перечитана ({clip(error, 80)}), счёт по чтению такта"
            effect = planner_effect(cfg, state, board, run_id, r, fresh) + stale
            current = fresh
        elif r["role"] == "rnd":
            try:  # the duplicate guard judges against the board as it is now, and the tick sees the new cards
                fresh = board.read()
                if not isinstance(fresh, dict) or not isinstance(fresh.get("tasks"), list):
                    raise LeanError(f"ответ доски без списка tasks ({type(fresh).__name__})")
                current = fresh
            except LeanError as error:
                fresh = None
                state.event("error", what="rnd-read", error=str(error))
            effect = rnd_effect(cfg, state, board, run_id, r, fresh)
            if fresh is not None and r.get("proposed"):
                try:  # the cards lean just created: this tick's assess sees them (strategist gate, veto window)
                    again = board.read()
                    if isinstance(again, dict) and isinstance(again.get("tasks"), list):
                        current = again
                except LeanError as error:
                    state.event("error", what="rnd-reread", error=str(error))
        elif r["role"] == "kaizen":
            try:  # the duplicate guard judges countermeasure cards against the board as it is now
                fresh = board.read()
                if not isinstance(fresh, dict) or not isinstance(fresh.get("tasks"), list):
                    raise LeanError(f"ответ доски без списка tasks ({type(fresh).__name__})")
                current = fresh
            except LeanError as error:
                fresh = None
                state.event("error", what="kaizen-read", error=str(error))
            effect = kaizen_effect(cfg, state, board, run_id, r, fresh)
            if fresh is not None and r.get("proposed"):
                try:  # the cards lean just created: this tick's assess sees them (strategist gate, veto window)
                    again = board.read()
                    if isinstance(again, dict) and isinstance(again.get("tasks"), list):
                        current = again
                except LeanError as error:
                    state.event("error", what="kaizen-reread", error=str(error))
        elif r["role"] in {"release", "decider", "strategist"}:
            try:  # the run wrote at its very end: judge it by a fresh read, and hand that read to the rest of the tick
                fresh = board.read()
                if not isinstance(fresh, dict) or not isinstance(fresh.get("tasks"), list):
                    raise LeanError(f"ответ доски без списка tasks ({type(fresh).__name__})")
                current = fresh
            except LeanError as error:
                fresh = None
                effect = f"ничего не записано? доска не перечитана ({clip(error, 80)})"
                r["violation"] = f"{r['role']}: итог запуска {run_id} не проверен — доска не перечитана"
                if r["role"] == "release":  # unknown outcome of a production release: never repeat it blindly
                    train = len(release_cards(r)) > 1
                    for ctid, ccand in release_cards(r).items():
                        rel = state.data.setdefault("releases", {}).setdefault(f"{ctid}:{ccand}", {})
                        rel.update({"failures": int(rel.get("failures", 0)) + 1, "exhausted": True})
                        if train:  # whatever the train deployed, the gate judges each card on its release_candidate
                            rel["train"] = run_id
            if fresh is not None:
                effect = (release_effect(cfg, state, board, run_id, r, fresh, out) if r["role"] == "release"
                          else strategist_effect(cfg, state, board, run_id, r, fresh) if r["role"] == "strategist"
                          else decider_effect(cfg, state, board, run_id, r, fresh))
                if r["role"] == "release" and r.get("violation"):
                    r["warn_cards"] = release_warn_snapshot(r, fresh)
        r["effect"] = effect
        state.event("exit", run_id=run_id, role=r["role"], task_id=tid, effect=effect, quota=bool(r.get("quota")),
                    tail=clip(out.replace("\n", " ")[-200:], 200))
        # Short receipt on the board (only when the conveyor acts; in observe mode receipts stay in state).
        if cfg.enforced("receipts") if "receipts" in cfg.enforce_overrides else cfg.enforce:
            try:
                board.write("journal", f"lean-run-{run_id}"[:96], {
                    "title": f"Конвейер · {r['role']} · {clip(task.get('title','') if task else (tid or ('решения владельца' if r['role'] == 'decider' else 'сверка со стратегией' if r['role'] == 'strategist' else ('R&D · ' + str(r.get('study_title') or r.get('study') or '')) if r['role'] == 'rnd' else 'разбор потерь' if r['role'] == 'kaizen' else 'пустая очередь')), 50)}",
                    "task_id": tid, "timing": f"{r['started_at'][11:16]}–{r['ended_at'][11:16]}",
                    "result": clip(f"Запуск {r['role']} завершён. Эффект: {effect}. Аккаунт {os.path.basename(r['account'])}."
                                   + (f" Токены: вход {r['usage']['input_tokens']}, выход {r['usage']['output_tokens']}, ходов {r['usage']['turns']}." if r.get("usage", {}).get("turns") else ""), 600),
                    "next": clip("Повтор запланирован." if r.get("retry") else "", 320),
                })
            except LeanError as error:
                state.event("error", what="receipt", error=str(error))
    return current


def rebase_key(version: str, required: Any = None) -> str:
    """The base a rebuild counter belongs to: the production version plus the pending advances it must include (a new
    advance is a new base: it never burns the old base's rebuild budget)."""
    req = [str(x) for x in (required or []) if str(x or "").strip()]
    return str(version or "") + ("+" + "+".join(req) if req else "")


def missing_advances(cfg: Config, cand: str, base: dict | None) -> list:
    """Pending base advances (base["pending"]) git proves the candidate lacks; a verdict git cannot give is trusted
    (the release preflight checks it by the project's standard)."""
    return [p for p in ((base or {}).get("pending") or []) if isinstance(p, dict) and p.get("candidate")
            and same_version_key(p["candidate"]) != same_version_key(cand) and git_descends(cfg.root, p["candidate"], cand) is False]


def rebase_count(state: State, tid: str, base: str) -> int:
    """Rebuilds (or base returns) of card ``tid`` already counted on base ``base`` by note_rebase (0 on another base)."""
    cur = (state.data.get("rebased") or {}).get(tid) if isinstance(state.data.get("rebased"), dict) else None
    try:
        return int(cur.get("n", 0) or 0) if isinstance(cur, dict) and cur.get("base") == base else 0
    except (TypeError, ValueError):
        return 0


def note_rebase(state: State, tid: str, base: str) -> int:
    """Count one rebuild (or base return) of card ``tid`` on production version ``base``; the counter resets when the
    base moves (a busy line moves production on every release). Returns the count on this base."""
    rb = state.data.setdefault("rebased", {})
    cur = rb.get(tid) if isinstance(rb.get(tid), dict) else {}
    if cur.get("base") != base:
        cur = {"base": base, "n": 0}
    cur["n"] = int(cur.get("n", 0)) + 1
    cur["at"] = iso()
    rb[tid] = cur
    return cur["n"]


ROLLBACK_CHECK_RE = re.compile(r"не прошла проверка\s*[«\"]?([^»\"\n;]{1,160}?)\s*(?:[»\";\n]|\.(?:\s|$)|$)", re.IGNORECASE)
ROLLBACK_SOURCES = ("rollback_check", "lean_note", "blocker")
PERSON_HOLD_FIELDS = ("hold_resolution", "escalated_to_owner")  # judged only when the run wrote them


def rollback_seen(t: dict) -> dict:
    """Snapshot of the card's rollback-name and outcome fields when a release run starts: release_effect counts only a
    changed one."""
    return {k: str(t.get(k) or "").strip() for k in (*ROLLBACK_SOURCES, *RELEASE_OUTCOME_FIELDS, *PERSON_HOLD_FIELDS, "next")}


def _fresh(t: dict, seen: Any, k: str) -> str:
    """The card's field k if the release run wrote it (differs from the snapshot at its start, or no snapshot of k)."""
    v = str(t.get(k) or "").strip()
    return "" if isinstance(seen, dict) and k in seen and v == str(seen.get(k) or "").strip() else v


def probe_train_effect(cfg: Config, state: State, board: Any, r: dict, data: dict, out: str) -> str:
    """Reap of a train's combined quick probe (fast_reverify_trains): per card, the kind counts as attempted on the
    train version; a PASS or FAIL audit stands as any probe verdict (FAIL returns the card as usual). No audit, or any
    other verdict (НЕ ПРОВЕРЕНО), ends that card's train path: its carried PASS go and the kind is not spent, so the
    next tick runs today's full probe set for it. Returns "аудиты поезда: <per card>"."""
    kind = r["role"].split("-", 1)[1]
    cand = str(r.get("candidate") or "")
    entries = {str(e.get("id") or ""): e for e in data.get("entries", []) if isinstance(e, dict)}
    parts = []
    for mid in r.get("train_cards") or []:
        aid = str((r.get("audit_ids") or {}).get(mid) or "")
        a = entries.get(aid)
        verdict = str((a or {}).get("verdict") or "")
        since = parse_ts(((state.data.get("probe_crit") or {}).get(f"{mid}:{cand}") or {}).get("since"))
        started = parse_ts(r.get("started_at"))
        if since and started and started < since:
            parts.append(f"{mid} критерий сменился после запуска — пробы заново")  # not attempted: fresh probes
            continue
        if a is not None and verdict in {"PASS", "FAIL"} and a.get("task_id") == mid:
            state.data["probes"].setdefault(f"{mid}:{cand}", []).append(kind)
            parts.append(f"{mid} {verdict}")
            continue
        fast_reverify_retire(state, mid, cand, "общая проба поезда " + ("не записала аудит" if a is None else f"дала {verdict or '?'}")
                             + " — полные пробы")
        parts.append(f"{mid} {'аудит не записан' if a is None else verdict or '?'} → полные пробы")
    state.event("fast_reverify_train", candidate=cand, cards=list(r.get("train_cards") or []), probe=kind, outcome=parts)
    return "аудиты поезда: " + "; ".join(parts)


def release_outcome(t: dict, seen: Any = None) -> tuple:
    """(kind, reason) the release run wrote: kind released | stopped | rolled_back, or "" (field absent, unknown, or left
    from an earlier run: outcome and reason both unchanged since the run started). A "stopped" with a freshly named
    rollback (rollback_check, or «не прошла проверка <имя>» in lean_note / blocker: rollback_check()) contradicts itself
    (a rollback needs a switch): judged as rolled_back."""
    if isinstance(seen, dict) and all(k in seen for k in RELEASE_OUTCOME_FIELDS) \
            and not any(_fresh(t, seen, k) for k in RELEASE_OUTCOME_FIELDS):
        return "", ""
    kind = RELEASE_OUTCOME_ALIASES.get(str(t.get("release_outcome") or "").strip().lower(), "")
    if kind == "stopped" and rollback_check(t, seen):
        kind = "rolled_back"
    return kind, clip(collapse(t.get("release_stop_reason")), RELEASE_STOP_CHARS)


def rollback_check(t: dict, seen: Any = None) -> str:
    """The exact standard check a release run named for its rollback: the card's rollback_check, else «не прошла
    проверка <имя>» in lean_note / blocker. Empty = not named (a tooling failure cannot be told from a real one).
    seen (rollback_seen at the run's start): a field left as it was before the run is a stale name from an earlier
    release and does not count."""
    seen = seen if isinstance(seen, dict) else {}
    fresh = {k: str(t.get(k) or "").strip() for k in ROLLBACK_SOURCES}
    fresh = {k: ("" if k in seen and v == str(seen.get(k) or "").strip() else v) for k, v in fresh.items()}
    named = fresh["rollback_check"]
    if named:
        return clip(named, 160)
    for k in ("lean_note", "blocker"):
        m = ROLLBACK_CHECK_RE.search(fresh[k])
        if m and m.group(1).strip(" <>"):
            return clip(m.group(1).strip(), 160)
    return ""


def rollback_effect(t: dict, seen: Any = None) -> str:
    """Run effect of a rollback hold: the failing check, so the owner/decider tells a real failure from a tooling one."""
    name = rollback_check(t, seen)
    return "откат, удержание · " + (f"проверка: {name}" if name else "проверка не названа (возможен сбой инструмента, а не версии)")


RELEASE_STOP_LABEL = "остановлен до переключения"
# A stop whose reason names an infrastructure timeout (exit code 124, «превысил», timeout, тайм-аут): the version is not
# at fault, so the same candidate is released once more (release_timeout_retry_due) before the card goes back to work.
RELEASE_TIMEOUT_RE = re.compile(r"(?:код|code|exit|rc|status)\D{0,16}(?<![\d.])124(?![\d.])|превысил|tim(?:e|ed)[ -]?out|тайм-?аут", re.I)
RECEIPT_RE = re.compile(r"(?:outputs|release|reports|logs)/[^\s,;«»\"')]+")


def release_stop_return_due(cfg: Config, state: State, t: dict, cand: str) -> bool:
    """A stop before the switch goes back to work once per card and candidate (state["returns"] release-stop:<id>:<cand>),
    within the card's return budget (limits.max_returns per criterion version, returns_cap in total). Never for a version a
    release train combined (its mates' changes ride on it: the owner decides)."""
    rel = (state.data.get("releases") or {}).get(f"{t['id']}:{cand}")
    if f"release-stop:{t['id']}:{cand}" in state.data["returns"] or shared_recombined(rel):
        return False
    n, total, _ = card_returns(cfg, state, t)
    return n < int(cfg.limits["max_returns"]) and total < returns_cap(cfg)


def release_timeout_retry_due(state: State, t: dict, cand: str, rel: dict, reason: str, probes_ok: bool) -> bool:
    """A stop before the switch on an infrastructure timeout (RELEASE_TIMEOUT_RE in the reason) while every required probe
    PASSed this same candidate: re-release the candidate once per card and candidate (state["returns"]
    release-timeout-retry:<id>:<cand>). The card must still carry the candidate; never for a version a release train
    combined (the owner decides, as for any stop there)."""
    return (probes_ok and bool(RELEASE_TIMEOUT_RE.search(reason or ""))
            and str(t.get("candidate") or "").strip() == cand and not shared_recombined(rel)
            and f"release-timeout-retry:{t['id']}:{cand}" not in state.data["returns"])


def release_stop_effect(cfg: Config, state: State, t: dict, cand: str, rel: dict, write: Any, log_ref: str, act: bool,
                        probes_ok: bool = False) -> tuple:
    """Judge a release run that stopped BEFORE the production switch (release_outcome "stopped"; production unchanged):
    never a rollback. Returns (effect, violation or ""). Routing: a hold with a person-only reason (hold_resolution
    "external" or escalated_to_owner) stays with its addressee; otherwise the card goes back to work once per card and
    candidate, counted as a return (release_stop_return_due) — the run's own return (status open) or lean's (a hold
    without a person-only reason: status open, the recipe in next); a repeat past that holds for the owner.
    Before that, an infrastructure timeout on a candidate whose probes all PASSed (probes_ok) is released again once
    (release_timeout_retry_due): the card goes (or stays) ready on the same candidate; a second timeout takes the path above.
    write(fields) writes the card and keeps the fresh read in step (raises LeanError)."""
    tid, status = t["id"], t.get("status")
    seen = rel.get("rollback_seen")
    _, reason = release_outcome(t, seen)
    reason = reason or clip(collapse(_fresh(t, seen, "blocker") or _fresh(t, seen, "lean_note")), RELEASE_STOP_CHARS) or "причина не названа"
    rel["stopped"] = {"at": iso(), "reason": clip(reason, 160)}
    head = f"{RELEASE_STOP_LABEL}: {clip(reason, 160)} · рабочая среда не менялась"
    who = addressee_text(t.get("blocker_owner")) or "владельца"
    if status == "hold" and (_fresh(t, seen, "hold_resolution") == "external"
                             or _fresh(t, seen, "escalated_to_owner").lower() in {"yes", "true", "1", "да"}):
        return (f"{head} · удержание у {who}: решение человека",
                f"{tid}: выпуск {cand} {RELEASE_STOP_LABEL} ({clip(reason, 120)}), удержание у {who}: решение человека")
    m = RECEIPT_RE.search(" ".join(_fresh(t, seen, k) for k in ("release_stop_reason", "next", "blocker", "lean_note")))
    receipt = m.group(0).rstrip(".") if m else log_ref
    if release_timeout_retry_due(state, t, cand, rel, reason, probes_ok):
        if not act:
            return f"{head} · тайм-аут инфраструктуры · наблюдение: повтор выпуска не записан", ""
        fields = {**({"status": "ready"} if status != "ready" else {}),
                  **{k: "" for k in ("blocker", "blocker_owner", "due", "hold_resolution") if str(t.get(k) or "").strip()},
                  "lean_note": clip(f"Конвейер: выпуск {cand} {RELEASE_STOP_LABEL} по тайм-ауту инфраструктуры ({clip(reason, 120)}); "
                                    f"пробы PASS на этой версии — повторяю выпуск того же кандидата один раз. Квитанция: {receipt}.", 320)}
        try:
            write(fields)
        except LeanError as error:  # the ordinary stop routing below settles the card
            state.event("error", what="release-timeout-retry", task_id=tid, error=str(error))
        else:
            state.data["returns"][f"release-timeout-retry:{tid}:{cand}"] = iso()
            rel["timeout_retry"] = iso()
            return f"{head} · тайм-аут инфраструктуры, повторный выпуск того же кандидата", ""
    key = f"release-stop:{tid}:{cand}"
    if not release_stop_return_due(cfg, state, t, cand):
        if key in state.data["returns"]:
            why = f"{tid}: выпуск {cand} снова {RELEASE_STOP_LABEL} ({clip(reason, 120)}) — возврат в работу уже был, удержание у владельца"
        elif shared_recombined(rel):
            why = (f"{tid}: выпуск {cand} {RELEASE_STOP_LABEL} ({clip(reason, 120)}) — версия собрана поездом выпуска вместе с "
                   "другими карточками, удержание у владельца")
        else:
            why = f"{tid}: выпуск {cand} {RELEASE_STOP_LABEL} ({clip(reason, 120)}) — возвратов не осталось, удержание у владельца"
        if status == "hold":
            return f"{head} · повтор, удержание у {who}", why
        if not act:
            return f"{head} · повтор · наблюдение: удержание не записано", why
        try:
            write({"status": "hold", "blocker_owner": "владелец", "due": iso(now() + timedelta(days=1)), "hold_resolution": "mixed",
                   "blocker": clip(f"Конвейер: выпуск {cand} повторно {RELEASE_STOP_LABEL} (рабочая среда не менялась): {reason}. "
                                   f"Квитанция: {receipt}.", 500),
                   "next": clip(f"Решить: почему механическое исправление не помогло ({receipt}); вернуть в работу или выпустить иначе.", 320)})
        except LeanError as error:  # never re-run a stop that lean could not settle: the owner settles the board
            state.event("error", what="release-stop-hold", task_id=tid, error=str(error))
            rel.update({"failures": int(rel.get("failures", 0)) + 1, "exhausted": True,
                        "why": f"выпуск {cand} {RELEASE_STOP_LABEL}, удержание не записано"})
            return f"{head} · повтор, удержание не записано ({clip(error, 80)})", why
        return f"{head} · повтор, удержание у владельца", why
    if status not in {"open", "in_progress"}:  # a hold without a person-only reason (or a stop left in ready)
        if not act:
            return f"{head} · наблюдение: возврат в работу не записан", ""
        recipe = _fresh(t, seen, "next") or ("Устранить механически на стороне конвейера: пересобрать кандидата на текущей основе, "
                                             "взять конфигурацию, предложенную контроллером, или заново прогнать пробы")
        fields = {"status": "open", **stale_release_fields(t),
                  **{k: "" for k in ("blocker_owner", "due", "hold_resolution") if str(t.get(k) or "").strip()},
                  "blocker": clip(f"Выпуск {cand} {RELEASE_STOP_LABEL} (рабочая среда не менялась): {reason}", 500),
                  "next": clip(f"{recipe}. Квитанция: {receipt}. Затем ready на новом candidate.", 320),
                  "lean_note": clip(f"Конвейер: выпуск {cand} {RELEASE_STOP_LABEL}, это не откат — карточка возвращена в работу "
                                    "(механическое исправление, не вопрос владельцу).", 320)}
        try:
            write(fields)
        except LeanError as error:  # the card may stay ready on this candidate: never loop the release on it
            state.event("error", what="release-stop-return", task_id=tid, error=str(error))
            rel.update({"failures": int(rel.get("failures", 0)) + 1, "exhausted": True,
                        "why": f"выпуск {cand} {RELEASE_STOP_LABEL}, возврат в работу не записан"})
            return (f"{head} · возврат в работу не записан ({clip(error, 80)})",
                    f"{tid}: выпуск {cand} {RELEASE_STOP_LABEL} ({clip(reason, 120)}), возврат в работу не записан — удержание у владельца")
    count_return(cfg, state, t, {"retries": 0, "at": iso(), "returned": "release-stop"})
    state.data["returns"][key] = iso()  # after the count, like a FAIL return
    return f"{head} · возвращено в работу", ""


def base_rebuild_return(cfg: Config, state: State, t: dict, cand: str, base: dict, rel: dict, put: Any, hold: Any,
                        act: bool, cause: str, r: dict | None = None) -> str:
    """The candidate lacks the production version or a pending base advance (exit 76 of the release command, or lean's
    own git check before a release): back to an executor (status open, the rebuild recipe in lean_note), bounded per card
    and base (note_rebase on rebase_key: RELEASE_RECOMBINE_LIMIT), past that a hold for the owner. ``put`` writes the
    card, ``hold(blocker, what)`` holds it; ``r`` (a run) gets the violation."""
    tid = t["id"]
    bver = str(base.get("version") or "")
    lacks = f"рабочую версию {bver or '(неизвестна)'}" + (f" или продвижения без выпуска {pending_text(base)}" if pending_text(base) else "")
    n = note_rebase(state, tid, rebase_key(bver, base_required(base)))
    if n > RELEASE_RECOMBINE_LIMIT:
        rel.update({"failures": int(rel.get("failures", 0)) + 1, "exhausted": True})
        if r is not None:
            r["violation"] = f"{tid}: кандидат {cand} {n} раз без основы {bver or '?'} — удержание у владельца"
        return f"кандидат без основы {n} раз, удержание" + hold(
            f"Конвейер: {cause} {n} раз: кандидат {cand} не содержит {lacks}; пересборка не сходится.", "release-base-hold")
    if not act:
        return f"кандидат без основы ({cause}) · наблюдение: возврат не записан"
    try:
        put({"status": "open", **stale_release_fields(t), "lean_note": clip(
            f"Конвейер: {cause} — кандидат {cand} не содержит {lacks}. Пересобери изменение {rebuild_recipe(base)} и верни "
            "карточку в ready.", 320)})
        return f"кандидат без основы {bver or '?'}" + (f" (нет {', '.join(p['candidate'] for p in base.get('pending') or [])})"
                                                      if base.get("pending") else "") + ", возврат исполнителю"
    except LeanError as error:
        state.event("error", what="release-base-return", task_id=tid, error=str(error))
        return f"кандидат без основы, возврат не записан ({clip(error, 80)})"


def release_effect(cfg: Config, state: State, board: Any, run_id: str, r: dict, data: dict, out: str) -> str:
    """Judge a finished release run by the fresh board. Executor mode: "выпущено" / "отложено до HH:MM" /
    "откат, удержание" / "нечего выпускать: <reason>" (done + release_skip: a success without a release, no retry) /
    "ничего не записано" (the last two are failures: r["violation"]; repeated nothing-written
    past limits.executor_retries puts the card on hold to the owner). Cmd mode: exit code 0 -> the conveyor writes
    released, released_at, release_evidence (the run log); otherwise hold to the owner with the log tail."""
    if len(release_cards(r)) > 1:
        return release_effect_batch(cfg, state, board, run_id, r, data, out)
    tid, cand = r.get("task_id") or "", str(r.get("candidate") or "")
    key = f"{tid}:{cand}"
    if not isinstance(state.data.get("releases"), dict):
        state.data["releases"] = {}
    rel = state.data["releases"].setdefault(key, {})
    t = next((x for x in data.get("tasks", []) if isinstance(x, dict) and x.get("id") == tid), None)
    if t is None:
        r["violation"] = f"{tid}: выпуск {cand} — карточка исчезла с доски"
        return "карточка не найдена"
    log = Path(r["dir"]) / "stdout.log"
    log_ref = str(log.relative_to(Path.home())) if log.is_relative_to(Path.home()) else str(log)
    act = cfg.enforced("release")
    due = iso(now() + timedelta(days=1))

    def put(fields: dict) -> None:  # write and keep the fresh read in step: the rest of this tick works on it
        rec = board.write("task", tid, fields, t.get("version"))
        t.update(fields)
        t["version"] = (rec.get("record") or {}).get("version", (t.get("version") or 0) + 1) if isinstance(rec, dict) else t.get("version")

    def hold(blocker: str, what: str) -> str:
        if not act:
            return " · наблюдение: удержание не записано"
        try:
            put({"status": "hold", "blocker": clip(blocker, 500), "blocker_owner": "владелец", "due": due, "hold_resolution": "mixed",
                 "next": clip(f"Проверить журнал выпуска {log_ref}; решить: повторить выпуск (вернуть в ready) или вернуть в работу.", 320)})
            return ""
        except LeanError as error:
            state.event("error", what=what, task_id=tid, error=str(error))
            return f" · удержание не записано ({clip(error, 80)})"
    if r.get("mode") == "cmd":
        try:
            rc: int | None = int((Path(r["dir"]) / "exit_code").read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            rc = None  # killed, or the shell died before it could record the code
        if rc == 0 and t.get("status") == "ready" and str(t.get("candidate") or "").strip() == cand:
            if not act:
                return "команда выпуска прошла · наблюдение: статус не записан"
            try:
                put({"status": "released", "released_at": iso(), "release_candidate": cand,
                     "release_evidence": log_ref, "lean_note": "Конвейер: выпущено командой проекта, код 0."})
                return "выпущено"
            except LeanError as error:
                # The command ran: never run it again for this candidate; the owner settles the board.
                rel.update({"failures": int(rel.get("failures", 0)) + 1, "exhausted": True})
                r["violation"] = f"{tid}: команда выпуска {cand} прошла, но статус released не записан: {clip(error, 120)}"
                return f"команда выпуска прошла, статус не записан ({clip(error, 80)})"
        if rc == RELEASE_BASE_CODE and t.get("status") == "ready" and str(t.get("candidate") or "").strip() == cand:
            # The candidate lacks production (or a pending advance): a command cannot rebuild, so an executor rebuilds
            # on the base (bounded).
            run_base = {"version": str(r.get("base") or ""), "pending": list(r.get("pending") or [])}
            return base_rebuild_return(cfg, state, t, cand, run_base, rel, put, hold, act,
                                       f"команда выпуска ответила кодом {RELEASE_BASE_CODE}", r)
        if rc == RELEASE_DEFER_CODE:  # "window closed": no failure, no hold; retried after release.defer_minutes
            until = now() + timedelta(minutes=int(cfg.release["defer_minutes"]))
            rel["deferred_until"] = iso(until)
            return f"окно выпуска закрыто (код {RELEASE_DEFER_CODE}), повтор после {local_hm(until, now())}"
        # Every other cmd outcome stops the command for this candidate until the card leaves ready and comes back.
        rel.update({"failures": int(rel.get("failures", 0)) + 1, "exhausted": True})
        if rc == 0:
            r["violation"] = f"{tid}: команда выпуска {cand} прошла, а карточка уже {t.get('status')} на {t.get('candidate')} — статус не менял"
            return f"команда выпуска прошла, карточка изменилась ({t.get('status')})"
        code = "неизвестен (запуск снят или оборвался)" if rc is None else str(rc)
        r["violation"] = f"{tid}: сбой команды выпуска {cand} (код {code}) — удержание у владельца"
        return f"сбой команды выпуска (код {code}), удержание" + hold(
            f"Конвейер: команда выпуска {cand} завершилась, код {code}. Хвост журнала: {out[-300:]}", "release-cmd-hold")
    status, now_ = t.get("status"), now()
    nb = parse_ts(str(t.get("release_not_before") or "").strip())
    if release_skipped(t):
        # Nothing to ship (a verification, a document, a change outside the shipped artefact): a success without a
        # release — production untouched, no retry, no hold; the card is closed.
        rel["release_skip"] = iso()
        return f"нечего выпускать: {clip(t.get('release_skip'), RELEASE_SKIP_CHARS)}"
    if status in {"released", "done"}:
        if str(t.get("candidate") or "").strip() != cand:
            r["violation"] = f"{tid}: выпуск запускался на {cand}, а выпущено {t.get('candidate')}"
            return f"выпущено на другой версии {t.get('candidate')}"
        rel["released"] = iso()
        if str(t.get("released_at") or "").strip() or not act:
            return "выпущено"
        try:  # throughput counts released_at: a release without it would be invisible to the pace andon
            put({"released_at": iso()})
            return "выпущено · released_at проставлен конвейером"
        except LeanError as error:
            state.event("error", what="release-at", task_id=tid, error=str(error))
            return "выпущено · released_at не записан"
    if status == "ready" and nb is not None and nb > now_:
        return f"отложено до {local_hm(nb, now_)}"
    if r.get("quota") and status == "ready":
        return "упёрся в лимит аккаунта, повтор с другим аккаунтом"  # the account ran dry, not the release
    if release_outcome(t, rel.get("rollback_seen"))[0] == "stopped" and (status != "ready" or str(t.get("candidate") or "").strip() == cand):
        need = list(cfg.probes.get("required") or [])
        have = fast_reverify_overlay(state, probes_index(data.get("entries", []) or [])).get(tid, {}).get(cand, {})
        effect, violation = release_stop_effect(cfg, state, t, cand, rel, put, log_ref, act,
                                                probes_ok=bool(need) and all(have.get(k, {}).get("verdict") == "PASS" for k in need))
        if violation:
            r["violation"] = violation
        kaizen_incident(cfg, state, "stopped", tid, candidate=cand, run_id=run_id, why=effect)
        return effect
    if status == "hold":
        effect = rollback_effect(t, rel.get("rollback_seen"))
        rel["rollback_check"] = rollback_check(t, rel.get("rollback_seen")) or "?"
        kaizen_incident(cfg, state, "rolled_back", tid, candidate=cand, run_id=run_id, why=effect)
        r["violation"] = (f"{tid}: выпуск {cand} откатан, удержание у {addressee_text(t.get('blocker_owner')) or 'владельца'}"
                          f" ({effect.split(' · ', 1)[1]})")
        return effect
    cur = str(t.get("candidate") or "").strip()
    if status == "ready" and cur and cur != cand:
        # Release preflight: the candidate lacked production, the run rebuilt it on the base: re-probe, not a failure.
        run_base, card_base = norm_candidate(str(r.get("base") or "")), norm_candidate(str(t.get("base") or ""))
        state.data["releases"].setdefault(f"{tid}:{cur}", {})["rebased"] = iso()  # never adopted as released
        # Every return on a new version counts per card and base (unknown or mismatched base included): bounded.
        n = note_rebase(state, tid, rebase_key(run_base or card_base, [p.get("candidate") for p in r.get("pending") or []
                                                                       if isinstance(p, dict)]))
        if run_base and card_base == run_base:
            effect = f"пересобрано на основе ({cur})"
        else:
            r["violation"] = (f"{tid}: выпуск {cand} сменил версию на {cur}, а base карточки «{card_base or '—'}» не равна основе "
                              f"выпуска «{run_base or '—'}» — пробы на новой версии")
            effect = f"версия сменена без основы ({cur})"
        if n > RELEASE_RECOMBINE_LIMIT:
            state.data["releases"][f"{tid}:{cur}"].update({"exhausted": True, "failures": n,
                                                          "why": f"{n} раз пересобрано на основе {run_base or '?'}"})
            r["violation"] = f"{tid}: {n} раз пересобрано на основе {run_base or '?'} — удержание у владельца"
            effect += " · удержание у владельца" + hold(
                f"Конвейер: выпуск {n} раз пересобирал карточку на рабочей версии {run_base or '(неизвестна)'} (последняя {cur}) вместо выпуска.",
                "release-rebase-hold")
        return effect
    rel["failures"] = int(rel.get("failures", 0)) + 1
    retries = int(cfg.limits["executor_retries"])
    r["violation"] = f"{tid}: выпуск {cand} завершился, ничего не записав (попытка {rel['failures']} из {retries + 1})"
    effect = "ничего не записано" + (f" (статус {status})" if status != "ready" else "")
    if rel["failures"] > retries:
        rel["exhausted"] = True
        if status == "ready":
            effect += " · удержание у владельца" + hold(
                f"Конвейер: выпуск {cand} {rel['failures']} раз завершился без результата на доске. Хвост вывода: {out[-250:]}",
                "release-exhausted-hold")
    return effect


def release_effect_batch(cfg: Config, state: State, board: Any, run_id: str, r: dict, data: dict, out: str) -> str:
    """Judge a finished release train (run["cards"]) card by card on the fresh board: "выпущено" (released on a version
    the card has PASS probes for, or its train's batch-mate candidate that passed: recorded as the card's cover), "возвращено
    на перепроверку (V)" (ready on a new combined candidate: not a failure, bounded by RELEASE_RECOMBINE_LIMIT), "отложено
    до HH:MM", "откат, удержание", "не выпущено" (the run shipped or returned others and left this one: bounded by
    limits.executor_retries), "нечего выпускать: <reason>" (done + release_skip: closed without a release, a success),
    "ничего не записано" (the whole run wrote nothing: counted per card as for one card).
    A card released on a version without its PASS is a violation (the gate in assess() returns it). Returns
    "выпущено K из N: <per card>"; per-card violations are joined into r["violation"]."""
    cards = release_cards(r)
    required = list(cfg.probes.get("required") or [])
    probes = fast_reverify_overlay(state, probes_index(data.get("entries", []) or []))
    tasks = {t["id"]: t for t in data.get("tasks", []) if isinstance(t, dict) and t.get("id")}
    if not isinstance(state.data.get("releases"), dict):
        state.data["releases"] = {}
    releases = state.data["releases"]
    act = cfg.enforced("release")
    now_ = now()
    log = Path(r["dir"]) / "stdout.log"
    log_ref = str(log.relative_to(Path.home())) if log.is_relative_to(Path.home()) else str(log)
    retries = int(cfg.limits["executor_retries"])

    def passed(tid: str, version: str) -> bool:
        have = probes.get(tid, {}).get(version, {}) if version else {}
        return bool(version) and bool(required) and all(have.get(k, {}).get("verdict") == "PASS" for k in required)

    def put(t: dict, fields: dict) -> None:
        rec = board.write("task", t["id"], fields, t.get("version"))
        t.update(fields)
        t["version"] = (rec.get("record") or {}).get("version", (t.get("version") or 0) + 1) if isinstance(rec, dict) else t.get("version")
    outcomes, violations, pending, shipped = {}, [], [], 0
    for tid, cand in cards.items():
        rel = releases.setdefault(f"{tid}:{cand}", {})
        t = tasks.get(tid)
        if t is None:
            outcomes[tid] = "карточка не найдена"
            violations.append(f"{tid}: выпуск пачки {cand} — карточка исчезла с доски")
            continue
        status, cur = t.get("status"), str(t.get("candidate") or "").strip()
        nb = parse_ts(str(t.get("release_not_before") or "").strip())
        if release_skipped(t):  # nothing to ship for this card: closed, a success without a release (not counted as shipped)
            rel["release_skip"] = iso()
            outcomes[tid] = f"нечего выпускать: {clip(t.get('release_skip'), 120)}"
            continue
        if status in {"released", "done"}:
            rc = str(t.get("release_candidate") or t.get("released_candidate") or "").strip() or cur
            mate = None
            if not passed(tid, rc) and cur == cand and passed(tid, cand):
                mate = next((m for m, mc in cards.items() if m != tid and mc == rc and passed(m, rc)), None)
            rel["train"] = run_id  # the gate judges this card on its release_candidate
            if not passed(tid, rc) and mate is None:
                # Production may now run a version nobody probed for this card: the owner settles it (never re-released
                # automatically — the hold takes the card out of ready).
                outcomes[tid] = f"выпущено без PASS на {rc or '—'}, удержание"
                violations.append(f"{tid}: пачка выпустила {rc or 'версию без имени'} без PASS проб карточки на этой версии — удержание у владельца")
                rel.update({"exhausted": True, "failures": int(rel.get("failures", 0)) + 1})
                if act:
                    try:
                        put(t, {"status": "hold", "blocker_owner": "владелец", "due": iso(now() + timedelta(days=1)), "hold_resolution": "mixed",
                                "blocker": clip(f"Конвейер: поезд выпуска {run_id} перевёл карточку в released на версии {rc or '—'}, "
                                                f"а пробы карточки PASS только на {cand}. Рабочая среда может быть на непроверенной версии.", 500),
                                "next": clip(f"Проверить журнал выпуска {log_ref}: откатить или прогнать пробы на {rc or 'выпущенной версии'}.", 320)})
                    except LeanError as error:
                        state.event("error", what="release-uncovered-hold", task_id=tid, error=str(error))
                continue
            if mate is not None:
                rel["cover"] = {"version": rc, "by": mate, "run": run_id}  # the gate reads it: a newer batch-mate version
            rel["released"] = iso()
            shipped += 1
            outcomes[tid] = "выпущено"
            if not str(t.get("released_at") or "").strip() and act:
                try:  # throughput counts released_at
                    put(t, {"released_at": iso()})
                except LeanError as error:
                    state.event("error", what="release-at", task_id=tid, error=str(error))
            continue
        if status == "ready" and cur and cur != cand:
            # A new combined version: the probes check it on the card's new candidate, then a train ships it.
            new = releases.setdefault(f"{tid}:{cur}", {})
            new["recombined"] = int(rel.get("recombined", 0)) + (0 if rel.get("prebuilt") else 1)  # lean's own assembly is free
            outcomes[tid] = f"возвращено на перепроверку ({cur})"
            if new["recombined"] > RELEASE_RECOMBINE_LIMIT:
                new.update({"exhausted": True, "failures": new["recombined"],
                            "why": f"пачки {new['recombined']} раз собирали новую версию выпуска (последняя {cur})"})
                violations.append(f"{tid}: пачки {new['recombined']} раз собирали новую версию выпуска — удержание у владельца")
                outcomes[tid] += " · удержание у владельца"
                if act:
                    try:
                        put(t, {"status": "hold", "blocker_owner": "владелец", "due": iso(now() + timedelta(days=1)), "hold_resolution": "mixed",
                                "blocker": clip(f"Конвейер: поезд выпуска {new['recombined']} раз собирал новую общую версию для карточки "
                                                f"(последняя {cur}) вместо выпуска проверенной.", 500),
                                "next": "Решить: выпустить карточку отдельно (вернуть в ready) или разделить изменения."})
                    except LeanError as error:
                        state.event("error", what="release-recombine-hold", task_id=tid, error=str(error))
            continue
        if status == "ready" and nb is not None and nb > now_:
            outcomes[tid] = f"отложено до {local_hm(nb, now_)}"
            continue
        if r.get("quota") and status == "ready":
            outcomes[tid] = "лимит аккаунта, повтор"
            continue
        if release_outcome(t, rel.get("rollback_seen"))[0] == "stopped" and (cur == cand or status != "ready"):
            outcomes[tid], violation = release_stop_effect(cfg, state, t, cand, rel, lambda fields, t=t: put(t, fields), log_ref, act,
                                                           probes_ok=passed(tid, cand))
            if violation:
                violations.append(violation)
            kaizen_incident(cfg, state, "stopped", tid, candidate=cand, run_id=run_id, why=outcomes[tid])
            continue
        if status == "hold":
            outcomes[tid] = rollback_effect(t, rel.get("rollback_seen"))
            rel["rollback_check"] = rollback_check(t, rel.get("rollback_seen")) or "?"
            kaizen_incident(cfg, state, "rolled_back", tid, candidate=cand, run_id=run_id, why=outcomes[tid])
            violations.append(f"{tid}: выпуск {cand} откатан, удержание у {addressee_text(t.get('blocker_owner')) or 'владельца'}"
                              f" ({outcomes[tid].split(' · ', 1)[1]})")
            continue
        pending.append((tid, cand, t, rel))
    acted = any(not w.startswith("лимит") for w in outcomes.values())
    for tid, cand, t, rel in pending:
        status = t.get("status")
        if acted and status == "ready":  # the run chose not to ship this card: stays ready, a later train may take it
            rel["skipped"] = int(rel.get("skipped", 0)) + 1
            outcomes[tid] = "не выпущено"
            if rel["skipped"] > retries:
                rel.update({"exhausted": True, "failures": rel["skipped"],
                            "why": f"пачки {rel['skipped']} раз не выпустили {cand}" + (f" ({clip(t.get('lean_note'), 120)})" if t.get("lean_note") else "")})
            continue
        rel["failures"] = int(rel.get("failures", 0)) + 1
        violations.append(f"{tid}: выпуск {cand} завершился, ничего не записав (попытка {rel['failures']} из {retries + 1})")
        outcomes[tid] = "ничего не записано" + (f" (статус {status})" if status != "ready" else "")
        if rel["failures"] > retries:
            rel["exhausted"] = True
            if status == "ready" and act:
                try:
                    put(t, {"status": "hold", "blocker_owner": "владелец", "due": iso(now() + timedelta(days=1)), "hold_resolution": "mixed",
                            "blocker": clip(f"Конвейер: выпуск пачкой {cand} {rel['failures']} раз завершился без результата на доске. "
                                            f"Хвост вывода: {out[-250:]}", 500),
                            "next": clip(f"Проверить журнал выпуска {log_ref}; решить: повторить выпуск (вернуть в ready) или вернуть в работу.", 320)})
                    outcomes[tid] += " · удержание у владельца"
                except LeanError as error:
                    state.event("error", what="release-exhausted-hold", task_id=tid, error=str(error))
    if violations:
        r["violation"] = clip("; ".join(violations), 600)
    return f"выпущено {shipped} из {len(cards)}: " + "; ".join(f"{tid} {outcomes.get(tid, '?')}" for tid in cards)


def decider_effect(cfg: Config, state: State, board: Any, run_id: str, r: dict, data: dict) -> str:
    """"решено N, эскалировано M" for the batch, by version diff against the batch and the spawn-time snapshot.
    Batch cards are remembered at their current version (state["decider_seen"]), so an escalated or untouched ask is
    not batched again until someone else edits it. Cards outside the batch that the decider edited or created are a
    violation (r["violation"]), as are runs that wrote nothing. A quota-hit run is not remembered (retry later)."""
    actor = str(r.get("actor") or cfg.actor + "-decider")
    batch = r.get("batch") if isinstance(r.get("batch"), dict) else {}
    try:
        raw = json.loads((Path(r["dir"]) / "before_ids.json").read_text(encoding="utf-8"))
        before = {str(k): v for k, v in raw.items()} if isinstance(raw, dict) else None
    except (OSError, KeyError, TypeError, ValueError):
        before = None
    tasks = {str(t["id"]): t for t in data.get("tasks", []) if isinstance(t, dict) and t.get("id")}
    if not isinstance(state.data.get("decider_seen"), dict):
        state.data["decider_seen"] = {}
    seen = state.data["decider_seen"]
    decided, escalated, untouched, unmarked, gone = [], [], [], [], []
    started = parse_ts(r.get("started_at"))
    for tid, v0 in batch.items():
        t = tasks.get(tid)
        if t is None:
            gone.append(tid)
            continue
        if not r.get("quota"):
            seen[tid] = t.get("version")
        decided_at = parse_ts(str(t.get("decided_at") or ""))
        fresh_decision = str(t.get("decision") or "").strip() and str(t.get("decided_by") or "") == actor \
            and decided_at is not None and started is not None and decided_at >= started - timedelta(minutes=1)
        if t.get("version") == v0:
            untouched.append(tid)
        elif fresh_decision:  # decided in this run, even if an older escalation flag is still on the card
            decided.append(tid)
        elif str(t.get("escalated_to_owner") or "").strip().lower() in {"yes", "true", "1", "да"}:
            escalated.append(tid)
        elif str(t.get("decision") or "").strip():
            decided.append(tid)
            if str(t.get("decided_by") or "") != actor:
                unmarked.append(tid)
        else:
            untouched.append(tid)
    # The decider never releases: a batch card it left released (or a release proof it wrote) is put back on hold to
    # the owner; until the owner touches it, assess() gives it no news and no pace count (state["decider_released"]).
    if not isinstance(state.data.get("decider_released"), dict):
        state.data["decider_released"] = {}
    faked = [tid for tid in batch if tid in tasks and tasks[tid].get("version") != batch[tid] and tasks[tid].get("status") == "released"
             and str(tasks[tid].get("actor") or actor) == actor]
    # A release proof the decider wrote (e.g. ready + released_at) is never fresh: the marks of the batch cards it
    # changed are reset to their current fields, so the release step deploys the version the normal way.
    for tid, v0 in batch.items():
        if tid in tasks and tasks[tid].get("version") != v0:
            rec = (state.data.get("tasks") or {}).get(tid)
            if isinstance(rec, dict):
                rec["release_mark"] = release_mark(tasks[tid])
    reverted = []
    for tid in faked:
        t = tasks[tid]
        state.data["decider_released"][tid] = t.get("version")
        if tid in decided:
            decided.remove(tid)
        if not cfg.enforced("decide"):
            continue
        try:
            fields = {**stale_release_fields(t), "status": "hold", "blocker_owner": "владелец", "escalated_to_owner": "yes",
                      "hold_resolution": "mixed", "due": iso(now() + timedelta(days=1)),
                      "escalation_reason": "Агент решений поставил released без выпуска; выпуск делает только шаг выпуска конвейера.",
                      "blocker": clip(f"Конвейер: агент решений перевёл карточку в released без выпуска (решение: {collapse(t.get('decision'))}). "
                                      "Статус возвращён в hold: верните в ready для выпуска, в open для работы или снимите.", 500)}
            rec = board.write("task", tid, fields, t.get("version"))
            version = (rec.get("record") or {}).get("version") if isinstance(rec, dict) else None
            t.update(fields)
            t["version"] = version if version is not None else (t.get("version") or 0) + 1
            t["actor"] = cfg.actor
            state.data["decider_released"][tid] = t["version"]
            seen[tid] = t["version"]  # escalated by the conveyor: stays with the owner, not batched again
            reverted.append(tid)
        except LeanError as error:
            state.event("error", what="decider-released-hold", task_id=tid, error=str(error))
    stray = []
    if before is not None:
        stray = sorted(tid for tid, t in tasks.items() if tid not in batch and str(t.get("actor") or "") == actor
                       and (tid not in before or (before[tid] is not None and t.get("version") != before[tid])))
    r.update({"decided": decided, "escalated": escalated, "stray": stray})
    parts = [f"решено {len(decided)}, эскалировано {len(escalated)}"]
    if untouched:
        parts.append("без решения: " + ", ".join(untouched[:5]))
    if unmarked:
        parts.append("без decided_by: " + ", ".join(unmarked[:5]))
    if gone:
        parts.append("исчезли: " + ", ".join(gone[:5]))
    if before is None:
        parts.append("снимок доски до запуска не читается: правки вне пакета не проверены")
    if faked:
        parts.append("поставил released без выпуска: " + ", ".join(faked[:5])
                     + (f" — в hold владельцу: {', '.join(reverted[:5])}" if reverted else " — статус не исправлен, новость и темп не считаю"))
    if stray or faked:
        bad = (["изменил карточки вне пакета: " + ", ".join(stray[:5])] if stray else []) \
            + (["поставил released без выпуска: " + ", ".join(faked[:5])] if faked else [])
        if stray:
            parts.append("изменил карточки вне пакета: " + ", ".join(stray[:5]))
        r["violation"] = f"агент решений {'; '.join(bad)} (запуск {run_id})"
    elif not decided and not escalated and not r.get("quota"):
        r["violation"] = f"агент решений ничего не записал по пакету {', '.join(list(batch)[:5])} — вопросы остаются у владельца"
    return " · ".join(parts)


def strategy_log(state: State, tid: str, what: str, why: str = "") -> None:
    """One verdict in state["strategy_log"] (the 24 h metrics); entries older than 7 days are dropped."""
    log = state.data.get("strategy_log") if isinstance(state.data.get("strategy_log"), list) else []
    cut = now() - timedelta(days=7)
    log = [e for e in log if isinstance(e, dict) and (parse_ts(e.get("at")) or cut) > cut][-500:]
    log.append({"at": iso(), "task_id": tid, "what": what, "why": clip(why, 200)})
    state.data["strategy_log"] = log


def strategist_effect(cfg: Config, state: State, board: Any, run_id: str, r: dict, data: dict) -> str:
    """Apply a strategist run's JSON answer to the board through lean's own writes, each at the card's current version.
    Input (r["batch"] = {id: strategy_crit at spawn}): accept / rewrite (new criterion, then accepted) / reject
    (deferred = yes, or done + release_skip). Output (r["releases"] = {id: {candidate, fp}}): ok / block. A block on a
    candidate built on an older production base (block_scope "base" / STRATEGY_BASE_RE, git cannot prove it contains
    the base) is a rebuild on the current base (status open, the rebase brief), STRATEGY_REBASE_LIMIT per card and base,
    never the owner's before that. The first block on a card goes back to work (status open, the why in next and in the
    executor brief; strategy_rework_due); past the news / rework budget a block with a why gets one more return per
    base and criterion version (strategy-extra-budget), unless the same objection repeats on a rebuilt candidate; then,
    or with the returns exhausted (limits.max_returns, returns_cap), a hold to the owner, escalated. A card whose criterion, status, candidate or news changed since the spawn is skipped (checked
    again later); a card without a verdict counts one try (state["strategy_tries"]); a quota-hit run counts none."""
    batch = r.get("batch") if isinstance(r.get("batch"), dict) else {}
    rels = r.get("releases") if isinstance(r.get("releases"), dict) else {}
    answer = worker_answer(Path(r["dir"]), ("cards", "releases")) if r.get("dir") else None
    tasks = {str(t["id"]): t for t in data.get("tasks", []) if isinstance(t, dict) and t.get("id")}
    tries = state.data.setdefault("strategy_tries", {}) if isinstance(state.data.get("strategy_tries"), dict) else {}
    state.data["strategy_tries"] = tries
    by_card = {str(x.get("id")): x for x in answer_items(answer, "cards")}
    by_rel = {str(x.get("id")): x for x in answer_items(answer, "releases")}
    enforce = cfg.enforced("strategy")
    crit_field = cfg.raw["board"]["criterion_fields"][0]
    done = {"accept": [], "rewrite": [], "reject": [], "ok": [], "block": [], "rework": [], "news": [], "rebase": [], "extra": []}
    missing, changed, failed = [], [], []

    def write(t: dict, fields: dict) -> bool:
        if not enforce:
            return False
        try:
            rec = board.write("task", t["id"], fields, t.get("version"))
        except LeanError as error:
            state.event("error", what="strategy-write", task_id=t["id"], error=str(error))
            failed.append(t["id"])
            return False
        version = (rec.get("record") or {}).get("version") if isinstance(rec, dict) else None
        t.update(fields)
        t["version"] = version if version is not None else (t.get("version") or 0) + 1
        t["actor"] = cfg.actor
        return True

    def no_verdict(key: str, tid: str) -> None:
        missing.append(tid)
        if not r.get("quota"):
            tries[key] = int(tries.get(key, 0)) + 1

    for tid, crit in batch.items():
        t = tasks.get(tid)
        if t is None or t.get("status") != "open" or is_deferred(t) or strategy_crit(cfg, t) != crit:
            changed.append(tid)
            continue
        v = by_card.get(tid) or {}
        verdict = str(v.get("verdict") or "").strip().lower()
        why = clip(collapse(v.get("why")), 320)
        stamp = iso()
        key = f"in:{tid}:{crit}"
        if verdict == "accept":
            fields = {"strategy_verdict": "accept", "strategy_crit": crit, "strategy_why": why or "соответствует стратегии",
                      "strategy_at": stamp}
        elif verdict == "rewrite" and collapse(v.get("criterion")):
            new_crit = clip(collapse(v.get("criterion")), 600)
            fields = {crit_field: new_crit, "strategy_verdict": "accept", "strategy_crit": strategy_crit(cfg, {**t, crit_field: new_crit}),
                      "strategy_why": why or "критерий переписан под стратегию", "strategy_at": stamp,
                      "strategy_rewritten_from": clip(collapse(t.get(crit_field)), 320)}
        elif verdict == "reject":
            question = clip(collapse(v.get("question")), 240)
            note = clip("Стратег отклонил: " + (why or "работа не ведёт к миссии, видению и стратегии проекта")
                        + (f" Вопрос автору: {question}" if question else ""), 320)
            fields = {"strategy_verdict": "reject", "strategy_crit": crit, "strategy_why": why or "противоречит стратегии",
                      "strategy_at": stamp, "lean_note": note}
            if str(v.get("close") or "").strip().lower() == "done":
                fields.update({"status": "done", "result": clip(note, 600),
                               "release_skip": clip("отклонено стратегом: " + (why or "противоречит стратегии"), RELEASE_SKIP_CHARS)})
            else:
                fields["deferred"] = "yes"
            if question:
                fields["next"] = clip(question, 320)
        else:
            no_verdict(key, tid)
            continue
        if write(t, fields):
            tries.pop(key, None)
            what = "rewrite" if verdict == "rewrite" else verdict
            done[what].append(tid)
            strategy_log(state, tid, what, why)
    owner = strategy_owner(cfg)
    for tid, spec in rels.items():
        spec = spec if isinstance(spec, dict) else {}
        cand, fp = str(spec.get("candidate") or ""), str(spec.get("fp") or "")
        t = tasks.get(tid)
        if t is None or t.get("status") != "ready" or norm_candidate(str(t.get("candidate") or "")) != norm_candidate(cand) \
                or strategy_release_fp(cfg, t) != fp:
            changed.append(tid)
            continue
        v = by_rel.get(tid) or {}
        verdict = str(v.get("verdict") or "").strip().lower()
        why = clip(collapse(v.get("why")), 320)
        key = f"out:{tid}:{cand}:{fp}"
        if verdict not in {"ok", "block"}:
            no_verdict(key, tid)
            continue
        fields = {"strategy_release": verdict, "strategy_release_why": why or ("соответствует стратегии" if verdict == "ok" else "противоречит стратегии"),
                  "strategy_release_candidate": cand, "strategy_release_fp": fp, "strategy_release_at": iso()}
        scope = block_scope(v) if verdict == "block" else ""
        base = state.data.get("base") if isinstance(state.data.get("base"), dict) else {}
        rkey = rebase_key(str(base.get("version") or ""), base_required(base))
        recombined = shared_recombined((state.data.get("releases") or {}).get(f"{tid}:{cand}"))
        rebase = rebase_used = 0
        if verdict == "block" and strategy_base_drift(cfg, v, cand, base):
            scope = "base"
            rebase_used = rebase_count(state, tid, rkey)
            rebase = not recombined and rebase_used < STRATEGY_REBASE_LIMIT
        elif scope == "base":  # git proves the candidate contains the base: the objection is the strategist's own
            scope = "news" if str(v.get("block_scope") or "").strip().lower() == "news" else "change"
        if scope or str(t.get("strategy_release_scope") or "").strip():
            fields["strategy_release_scope"] = scope  # only on a board that already carries it, or with a block
        news_crit = strategy_crit(cfg, t)
        news_rework = scope == "news" and news_rework_due(state, tid, news_crit)
        rework = verdict == "block" and not news_rework and scope not in {"news", "base"} and strategy_rework_due(cfg, state, tid, cand, t)
        # Past the news / rework budget a concrete fix (a why) gets one more return per base and criterion version —
        # unless the strategist repeats the same objection word for word on a rebuilt candidate (then it is the owner's).
        extra_key = f"strategy-extra-budget:{tid}:{rkey}:{news_crit}"
        n_r0, total_r0, _ = card_returns(cfg, state, t)
        repeat = (str(t.get("strategy_release") or "").strip().lower() == "block" and bool(strategy_objection(why))
                  and strategy_objection(t.get("strategy_release_why")) == strategy_objection(why)
                  and (norm_candidate(str(t.get("strategy_release_candidate") or "")) != norm_candidate(cand)
                       or str(t.get("strategy_release_fp") or "") != fp))
        extra = (verdict == "block" and scope in {"news", "change"} and not news_rework and not rework and bool(why)
                 and not recombined and not repeat and extra_key not in state.data["returns"]
                 and (scope == "news" or (n_r0 < int(cfg.limits["max_returns"]) and total_r0 < returns_cap(cfg))))
        if rebase:
            # Built on an older production base: a rebuild on the current one, not a question to the owner; bounded
            # per card and base (note_rebase, shared with the release-time rebuilds), the defect budget is not spent.
            fields.update({"status": "open", "next": clip(f"Пересобрать на текущей основе {rebuild_recipe(base)}; сохранить "
                                                         "выпущенное поведение и записи ленты; проверить, что ничего выпущенного "
                                                         "не откатано: " + fields["strategy_release_why"], 320),
                           "lean_note": clip(f"Конвейер: стратег остановил выпуск {cand}: версия собрана на старой основе — "
                                             "карточка возвращена на пересборку (механическое исправление, не вопрос "
                                             "владельцу): " + fields["strategy_release_why"], 320),
                           **stale_release_fields(t)})
        elif extra:
            fields.update({"status": "open", "next": clip(("Исправить новость по стратегии" if scope == "news" else
                                                           "Доработать по стратегии") + " (дополнительный возврат): "
                                                          + fields["strategy_release_why"], 320),
                           "lean_note": clip(f"Конвейер: стратег остановил выпуск {cand} — бюджет возвратов исчерпан, но "
                                             "исправление названо: один дополнительный возврат на эту основу и версию "
                                             "критерия. " + fields["strategy_release_why"], 320),
                           **stale_release_fields(t)})
        elif news_rework:
            # The change itself is approved, only the news text is off: the card goes back for the news, the version
            # stays, and the defect budget (limits.max_returns) is not spent — a small budget of its own per criterion.
            fields.update({"status": "open", "next": clip("Исправить новость по стратегии: " + fields["strategy_release_why"], 320),
                           "lean_note": clip(f"Конвейер: стратег остановил выпуск {cand} из-за новости — карточка возвращена "
                                             "исправить новость: " + fields["strategy_release_why"], 320),
                           **stale_release_fields(t)})
        elif rework:
            # The first block on a card is work, not a question: the strategist already said what to fix. Back to the
            # queue (status open, like fix_candidate), the why as the rework instruction; once per card.
            fields.update({"status": "open", "next": clip("Доработать по стратегии: " + fields["strategy_release_why"], 320),
                           "lean_note": clip(f"Конвейер: стратег остановил выпуск {cand} — карточка возвращена на доработку: "
                                             + fields["strategy_release_why"], 320),
                           **stale_release_fields(t)})
        elif verdict == "block":
            n_r, total_r, _ = card_returns(cfg, state, t)
            why_left = (f" Пересборок на основе не осталось: {rebase_used} на основе {rkey or '?'} (предел {STRATEGY_REBASE_LIMIT})."
                        if scope == "base" and not recombined else
                        " Версия общая для поезда выпуска: пересборку одной карточки не делаю." if scope == "base" else
                        " Стратег повторил то же возражение на пересобранной версии." if repeat else
                        f" Исправлений новости не осталось: {news_reworks_used(state, tid, news_crit)} на текущем критерии "
                        f"(предел {NEWS_REWORK_LIMIT})" + (", дополнительный возврат на эту основу уже был." if extra_key in state.data["returns"]
                                                     else ".") if scope == "news" else
                        f" Возвратов на доработку не осталось: {total_r} за все версии критерия (предел {returns_cap(cfg)})."
                        if total_r >= returns_cap(cfg) else
                        f" Возвратов на доработку не осталось: {n_r} на текущем критерии (limits.max_returns {cfg.limits['max_returns']})."
                        if n_r >= int(cfg.limits["max_returns"]) else
                        " Доработка и дополнительный возврат на эту основу и версию критерия уже были."
                        if extra_key in state.data["returns"] else "")
            fields.update({"status": "hold", "blocker_owner": owner, "hold_resolution": "mixed", "escalated_to_owner": "yes",
                           "due": iso(now() + timedelta(days=1)),
                           "escalation_reason": clip("Стратег остановил выпуск: " + fields["strategy_release_why"] + why_left, 320),
                           "blocker": clip(f"Конвейер: стратег остановил выпуск {cand}: {fields['strategy_release_why']}.{why_left} Решить: исправить "
                                           "итог или новость и вернуть в работу (open), выпустить всё же (strategy_release = ok, пустой "
                                           "strategy_release_fp, статус ready) или снять карточку.", 500)})
        if write(t, fields):
            tries.pop(key, None)
            if rebase:
                note_rebase(state, tid, rkey)
                state.data["returns"][f"strategy-rebase:{tid}:{cand}"] = iso()
                done["rebase"].append(tid)
                strategy_log(state, tid, "rebase", why)
                continue
            if extra:
                state.data["returns"][extra_key] = iso()
                state.data["returns"][f"strategy-extra:{tid}:{cand}" + (f":{fp}" if scope == "news" else "")] = iso()
                done["extra"].append(tid)
                strategy_log(state, tid, "extra", why)
                continue
            if news_rework:
                if not isinstance(state.data.get("news_reworks"), dict):
                    state.data["news_reworks"] = {}
                state.data["news_reworks"][f"{tid}:{news_crit}"] = news_reworks_used(state, tid, news_crit) + 1
                state.data["returns"][f"strategy-news-rework:{tid}:{cand}:{fp}"] = iso()
                done["news"].append(tid)
                strategy_log(state, tid, "news-rework", why)
                continue
            if rework:
                count_return(cfg, state, t, {"retries": 0, "at": iso(), "returned": "strategy",
                                             "rework_crit": strategy_crit(cfg, t)})
                state.data["returns"][f"strategy-rework:{tid}:{cand}"] = iso()
                done["rework"].append(tid)
                strategy_log(state, tid, "rework", why)
                continue
            done[verdict].append(tid)
            if verdict == "block":
                state.data["returns"][f"strategy-block-hold:{tid}:{cand}"] = iso()  # the owner already has this one
                strategy_log(state, tid, "block", why)
    r.update({k: v for k, v in done.items()})
    parts = []
    if batch:
        parts.append(f"вход: принято {len(done['accept'])}, переписано {len(done['rewrite'])}, отклонено {len(done['reject'])}")
    if rels:
        parts.append(f"выпуск: допущено {len(done['ok'])}, остановлено {len(done['block'])}"
                     + (f", на доработку {len(done['rework'])}" if done["rework"] else "")
                     + (f", исправить новость {len(done['news'])}" if done["news"] else "")
                     + (f", пересобрать на основе {len(done['rebase'])}" if done["rebase"] else "")
                     + (f", дополнительный возврат {len(done['extra'])}" if done["extra"] else ""))
    if answer is None:
        parts.append("ответа JSON нет")
    if missing:
        parts.append("без вердикта: " + ", ".join(missing[:5]))
    if changed:
        parts.append("изменились до вердикта, сверю снова: " + ", ".join(changed[:5]))
    if failed:
        parts.append("запись не прошла: " + ", ".join(failed[:5]))
    if not enforce:
        parts.append("наблюдение: вердикты не записаны")
    if answer is None and not r.get("quota"):
        r["violation"] = f"стратег не вернул ответ JSON по пакету {', '.join(list(batch)[:3] + list(rels)[:3])} (запуск {run_id}) — карточки ждут следующей сверки"
    return " · ".join(parts) or "пустой пакет"


def planner_effect(cfg: Config, state: State, board: Any, run_id: str, r: dict, data: dict) -> str:
    """"предложено N карточек: ids" for the cards created during the run (absent from the {id: version} snapshot taken
    at spawn), whether or not they carry proposed_by; a card another writer created (record actor differs) is not
    counted. Each counted card goes to state["planner_cards"], so assess() holds the veto pause for it. Cards beyond
    planner.max_cards are marked excess (not dispatched until the owner touches them; put on hold when the conveyor
    acts). Existing cards the planner itself changed are reported."""
    try:
        raw = json.loads((Path(r["dir"]) / "before_ids.json").read_text(encoding="utf-8"))
    except (OSError, KeyError, TypeError, ValueError) as error:
        return f"предложено ? карточек: снимок доски до запуска не читается ({type(error).__name__})"
    if isinstance(raw, dict):
        before = {str(k): v for k, v in raw.items()}
    elif isinstance(raw, list):
        before = {str(k): None for k in raw}  # older snapshot: ids only, no versions to compare
    else:
        return f"предложено ? карточек: снимок доски до запуска не того вида ({type(raw).__name__})"
    actor = str(r.get("proposed_by") or "")
    tasks = [t for t in data.get("tasks", []) if isinstance(t, dict) and t.get("id")]
    def by_planner(t: dict) -> bool:
        return str(t.get("proposed_by") or "") == actor or str(t.get("actor") or "") == actor
    fresh_cards = sorted((t for t in tasks if str(t["id"]) not in before), key=lambda t: (str(t.get("updated_at") or ""), str(t["id"])))
    ours = [t for t in fresh_cards if by_planner(t)]
    # A board without a record actor cannot tell a person's card from the planner's: such a card gets the veto pause
    # and a flag, but is never counted against max_cards or put on hold. A card another writer created is not touched.
    unknown = [t for t in fresh_cards if not by_planner(t) and not str(t.get("actor") or "").strip()]
    new = ours + unknown
    limit = int(cfg.planner.get("max_cards") or PLANNER_DEFAULTS["max_cards"])
    excess = ours[limit:]
    unmarked = sorted(str(t["id"]) for t in ours if str(t.get("proposed_by") or "") != actor)
    changed = sorted(str(t["id"]) for t in tasks if str(t["id"]) in before and before[str(t["id"])] is not None
                     and t.get("version") != before[str(t["id"])] and str(t.get("actor") or "") == actor)
    excess_ids = {str(t["id"]) for t in excess}
    if not isinstance(state.data.get("planner_cards"), dict):
        state.data["planner_cards"] = {}
    cards = state.data["planner_cards"]
    for t in new:
        cards[str(t["id"])] = {"run": run_id, "version": t.get("version"), "excess": str(t["id"]) in excess_ids}
    if excess and cfg.enforced("plan"):
        for t in excess:
            try:
                rec = board.write("task", t["id"], {
                    "status": "hold", "hold_resolution": "mixed", "blocker_owner": "владелец", "due": iso(now() + timedelta(days=1)),
                    "blocker": clip(f"Конвейер: планировщик предложил {len(new)} карточек при лимите {limit}; эта сверх лимита. "
                                    "Верните в open, если она нужна, или снимите.", 500)}, t.get("version"))
                version = (rec.get("record") or {}).get("version", cards[str(t["id"])]["version"])
                cards[str(t["id"])]["version"] = version
                t.update({"status": "hold", "blocker_owner": "владелец", "version": version})  # this tick sees the hold
            except LeanError as error:  # the card stays marked excess at its version: assess() still does not dispatch it
                state.event("error", what="planner-excess-hold", task_id=t["id"], error=str(error))
    r["proposed"] = sorted(str(t["id"]) for t in new)
    parts = []
    if ours:
        parts.append(f"предложено {len(ours)} карточек: " + ", ".join(sorted(str(t["id"]) for t in ours)[:5]))
    elif unknown:
        parts.append("предложено 0 карточек")
    else:
        started = parse_ts(r.get("started_at"))
        note = next((e for e in data.get("entries", []) if e.get("id") == "lean-plan"), None)
        fresh = note is not None and (started is None or (parse_ts(note.get("updated_at")) or started) >= started)
        parts.append("предложено 0 карточек · " + ("заметка lean-plan записана" if fresh else "ничего не записано"))
    if excess:
        parts.append(f"сверх лимита {limit}: " + ", ".join(sorted(str(t["id"]) for t in excess)[:5]) + " — ждут решения владельца")
    if unmarked:
        parts.append("без proposed_by: " + ", ".join(unmarked[:5]))
    if unknown:
        parts.append("новые карточки без автора: " + ", ".join(sorted(str(t["id"]) for t in unknown)[:5]) + " (пауза применена)")
    if changed:
        parts.append("изменил существующие карточки: " + ", ".join(changed[:5]))
    return " · ".join(parts)


# ───────────────────────────── R&D lab ───────────────────────────────
# A lab parallel to the line ([rnd], opt-in): one-off studies of what the line already built, against the project's
# charter (mission, metric, a queue of studies). It never takes an executor, probe or release slot, yields the
# accounts to the conveyor, writes only reports (rnd.out_dir) and prototypes (rnd.notebooks_dir); lean turns the
# study's JSON tail into proposal cards that go through the strategist and the owner's veto window like any card.

RND_STEMS = {"Миссия": ("мисси", "mission"), "Метрика": ("метрик", "metric"), "Исследования": ("исследовани", "stud")}
RND_ITEM_RE = re.compile(r"^[ \t]{0,3}(\d{1,3})[.)][ \t]+(\S.*)$")
RND_HEADING_RE = re.compile(r"^[ \t]{0,3}(#{1,6})[ \t]+(.*)$")


def rnd_on(cfg: Config) -> bool:
    return bool((getattr(cfg, "rnd", None) or {}).get("enabled"))


def rnd_actor(cfg: Config) -> str:
    return cfg.actor + "-rnd"


def rnd_sections(text: str) -> list[str]:
    """Charter sections that are missing: a Markdown heading naming Миссия / Метрика / Исследования (any case, any form
    of the word, the English names too)."""
    missing = []
    for name, stems in RND_STEMS.items():
        pat = re.compile(r"^[ \t]{0,3}#{1,6}[ \t]+[^\n]*?(?<!\w)(?:" + "|".join(stems) + r")", re.I | re.M)
        if not pat.search(text or ""):
            missing.append(name)
    return missing


def rnd_key(title: str) -> str:
    """Stable identity of a study: a digest of its title (renumbering the charter keeps the state)."""
    return "s" + sha(collapse(title).casefold())[:10]


def rnd_parse_studies(text: str) -> list[dict]:
    """The numbered list under the studies heading: [{"key", "n", "title", "text"}] in charter order. A wrapped item
    (indented continuation lines) is one study; the title is the item's bold lead (``**Title.**``) or its first
    sentence. Never raises."""
    lines = str(text or "").splitlines()
    stems = RND_STEMS["Исследования"]
    start, level = None, 0
    for i, line in enumerate(lines):
        m = RND_HEADING_RE.match(line)
        if m and re.search(r"(?<!\w)(?:" + "|".join(stems) + r")", m.group(2), re.I):
            start, level = i + 1, len(m.group(1))
            break
    if start is None:
        return []
    items: list = []
    for line in lines[start:]:
        m = RND_HEADING_RE.match(line)
        if m and len(m.group(1)) <= level:
            break
        item = RND_ITEM_RE.match(line)
        if item:
            items.append({"n": int(item.group(1)), "lines": [item.group(2).strip()]})
        elif items and line.strip() and (line[:1] in " \t" or not RND_HEADING_RE.match(line)):
            items[-1]["lines"].append(line.strip())
        elif items and not line.strip():
            items[-1]["lines"].append("")
    out, seen = [], set()
    for it in items:
        body = collapse(" ".join(x for x in it["lines"] if x))
        bold = re.match(r"\*\*(.+?)\*\*", body)
        title = bold.group(1) if bold else re.split(r"(?<=[.!?])\s", body, maxsplit=1)[0]
        title = clip(title.strip().rstrip(".:;—- ").strip(), 120)
        if not title:
            continue
        key = rnd_key(title)
        if key in seen:
            continue
        seen.add(key)
        out.append({"key": key, "n": it["n"], "title": title, "text": clip(body, RND_STUDY_CHARS), "source": "charter"})
    return out


def rnd_charter(cfg: Config) -> dict:
    """{"path", "text", "missing", "studies", "error"} of the lab's charter. Never raises."""
    rel = str((cfg.rnd or {}).get("charter") or "")
    out = {"path": rel, "text": "", "missing": [], "studies": [], "error": ""}
    if not rel:
        out["error"] = "rnd.charter не задан"
        return out
    try:
        f = (cfg.root / rel).resolve()
        if not f.is_relative_to(cfg.root.resolve()):
            raise OSError("путь вне проекта")
        out["text"] = f.read_text(encoding="utf-8", errors="replace")
    except OSError as error:
        out["error"] = f"{rel} не читается: {type(error).__name__}: {clip(error, 120)}"
        return out
    if not out["text"].strip():
        out["error"] = f"{rel} пуст"
        return out
    out["missing"] = rnd_sections(out["text"])
    out["studies"] = rnd_parse_studies(out["text"])
    return out


def rnd_state(state: State) -> dict:
    """state["rnd"] = {"studies": {key: record}, "cards_total": int}; a record: title, source (charter | follow-up),
    n, text, status (pending | running | done | failed), tries, report, run, started_at, done_at, cards, requested_by."""
    rs = state.data.get("rnd")
    if not isinstance(rs, dict):
        rs = state.data["rnd"] = {}
    if not isinstance(rs.get("studies"), dict):
        rs["studies"] = {}
    if type(rs.get("cards_total")) is not int:
        rs["cards_total"] = 0
    return rs


def rnd_status(state: State, rec: dict) -> str:
    """A study record's status as the line sees it: "running" only while its run still runs (a record left "running"
    by a run the state no longer holds is "pending" again, never a study that blocks the queue forever)."""
    st = str(rec.get("status") or "pending")
    if st == "running":
        run = state.data["runs"].get(str(rec.get("run") or ""))
        if not (isinstance(run, dict) and run.get("status") == "running"):
            return "pending"
    return st


def rnd_record(recs: dict, st: dict, studies: list[dict]) -> dict:
    """The state record of charter study ``st``: by its key (the title digest), else — the title was edited (a typo) —
    the one charter record with the same number whose own title left the charter and reads similar
    (RND_RENAME_RATIO), so a finished study is not run again. {} = a new study."""
    rec = recs.get(st["key"])
    if isinstance(rec, dict):
        return rec
    present = {x["key"] for x in studies}
    near = [v for k, v in recs.items() if isinstance(v, dict) and k not in present and v.get("source", "charter") == "charter"
            and st.get("n") is not None and v.get("n") == st.get("n")
            and SequenceMatcher(None, collapse(v.get("title")).casefold(), collapse(st["title"]).casefold()).ratio() >= RND_RENAME_RATIO]
    return near[0] if len(near) == 1 else {}


def rnd_next(cfg: Config, state: State, charter: dict | None) -> dict | None:
    """The study the lab takes next: a pending follow-up a previous study asked for (oldest first), else the first
    charter study that is neither done nor failed. None = the queue is empty. Pure (state is not changed)."""
    rs = state.data.get("rnd") if isinstance(state.data.get("rnd"), dict) else {}
    recs = rs.get("studies") if isinstance(rs.get("studies"), dict) else {}
    follow = [dict(v, key=k) for k, v in recs.items() if isinstance(v, dict) and v.get("source") == "follow-up"
              and rnd_status(state, v) == "pending"]
    if follow:
        follow.sort(key=lambda x: (str(x.get("requested_at") or ""), x["key"]))
        x = follow[0]
        return {"key": x["key"], "n": None, "title": str(x.get("title") or x["key"]), "text": str(x.get("text") or ""),
                "source": "follow-up", "requested_by": str(x.get("requested_by") or "")}
    studies = (charter or {}).get("studies") or []
    for st in studies:
        rec = rnd_record(recs, st, studies)
        if rnd_status(state, rec) not in {"done", "failed", "running"}:
            return dict(st)
    return None


def rnd_label(study: dict | None) -> str:
    if not study:
        return "—"
    return str(study["n"]) if study.get("n") else "доп."


def rnd_accounts(cfg: Config, state: State) -> tuple[list[str], set]:
    """(usable executor accounts, accounts held by running conveyor runs) — what the lab may take."""
    accounts = [os.path.expanduser(a) for a in (cfg.executors.get("accounts") or [])] or \
        [os.path.expanduser(os.environ.get("CODEX_HOME", "~/.codex"))]
    cool = state.data.get("accounts") or {}
    usable = [a for a in accounts if parse_ts((cool.get(a) or {}).get("cooldown_until")) is None
              or parse_ts(cool[a]["cooldown_until"]) < now()]
    busy = {str(r.get("account") or "") for r in state.data["runs"].values() if isinstance(r, dict)
            and r.get("status") == "running" and r.get("role") != "rnd"}
    return usable, busy


def rnd_gate(cfg: Config, state: State, now_: datetime, charter: dict | None, study: dict | None, accounts_ok: bool,
             actions: list) -> str | None:
    """None when an R&D study may start now; otherwise why not (metrics["rnd"]). One run at a time, a readable
    charter, a study in the queue, rnd.study_cooldown_minutes after the last start, rnd.study_per_day in 24 h (failed
    starts count: state["rnd_failures"]). The lab yields to the conveyor: no start while every account is paused, nor
    while the accounts left free by running conveyor runs do not exceed the conveyor's own starts of this tick
    (``actions``) — a study never takes the account an executor, probe or release needs now — nor while only one
    account is usable: a study that runs its account dry cools it down (reap), and the line must keep one to work on."""
    if not rnd_on(cfg):
        return "выключен"
    if any(r.get("role") == "rnd" and r.get("status") == "running" for r in state.data["runs"].values() if isinstance(r, dict)):
        return "уже работает"
    if charter is None or charter.get("error"):
        return "устав не читается" + (f": {charter['error']}" if charter and charter.get("error") else "")
    if study is None:
        return "очередь исследований пуста"
    budget = run_budget(state, "rnd", "rnd_failures", cfg.rnd["study_cooldown_minutes"], cfg.rnd["study_per_day"], now_)
    if budget:
        return budget
    if not accounts_ok:
        return ACCOUNTS_PAUSED
    usable, busy = rnd_accounts(cfg, state)
    if len(usable) < 2:
        return (f"уступает конвейеру: рабочий аккаунт {len(usable)} — лаборатория не тратит лимит последнего "
                "(нужно два и больше: executors.accounts)")
    need = sum(1 for x in actions if x.get("type") in RND_CONVEYOR_SPAWNS
               and not (x.get("type") == "release" and cfg.release.get("mode") == "cmd"))
    free = [a for a in usable if a not in busy]
    if len(free) <= need:
        return (f"уступает конвейеру: свободных аккаунтов {len(free)}"
                + (f", конвейеру в этом такте нужно {need}" if need else ", все заняты линией"))
    return None


def rnd_line(cfg: Config, state: State, why: str | None, nxt: dict | None) -> str:
    """«R&D: исследование N — <тема> (идёт | готово, отчёт …), карточек предложено K» plus what comes next."""
    rs = state.data.get("rnd") if isinstance(state.data.get("rnd"), dict) else {}
    recs = rs.get("studies") if isinstance(rs.get("studies"), dict) else {}
    total = int(rs.get("cards_total") or 0) if type(rs.get("cards_total")) is int else 0
    running = [dict(v, key=k) for k, v in recs.items() if isinstance(v, dict) and rnd_status(state, v) == "running"]
    done = sorted((dict(v, key=k) for k, v in recs.items() if isinstance(v, dict) and v.get("status") in {"done", "failed"}),
                  key=lambda x: str(x.get("done_at") or ""))
    cur = running[0] if running else (done[-1] if done else None)
    if cur is not None:
        label = rnd_label({"n": cur.get("n")})
        if cur.get("status") == "running":
            state_words = "идёт"
        elif cur.get("status") == "failed":
            state_words = f"не удалось: отчёта нет после {int(cur.get('tries') or 0)} попыток"
        else:
            state_words = f"готово, отчёт {cur.get('report') or '—'}"
        line = f"R&D: исследование {label} — {clip(cur.get('title') or cur['key'], 80)} ({state_words}), карточек предложено {total}"
    else:
        line = f"R&D: исследований ещё не было, карточек предложено {total}"
    if not running:
        if nxt is not None:
            line += f" · далее {rnd_label(nxt)} — {clip(nxt['title'], 60)}: {why or 'запуск'}"
        elif why:
            line += f" · {why}"
    return line


def rnd_report_rel(cfg: Config, study: dict, now_: datetime | None = None) -> str:
    """The exact report path lean dictates: <out_dir>/<date>_<slug>.md (a title without Latin letters -> study-<n>)."""
    s = slug(study.get("title") or "")
    base = f"study-{study['n']}" if study.get("n") else f"study-{study['key']}"
    s = base if s == "project" or len(s) < 4 else f"{base}-{s}"
    return f"{cfg.rnd['out_dir']}/{(now_ or now()).astimezone().strftime('%Y-%m-%d')}_{s}.md"


def brief_rnd(cfg: Config, charter: dict, study: dict, report_rel: str, state: State, data: dict) -> str:
    """Brief of one R&D study: the charter, the study, what earlier studies found, the board's cards (no duplicates),
    and hard limits: reports and prototypes only, no production code, migrations, deploy or board writes."""
    rnd = cfg.rnd
    rs = rnd_state(state)
    earlier = [f"- {rnd_label({'n': v.get('n')})} {clip(v.get('title'), 80)} — отчёт {v.get('report') or '—'}"
               for v in sorted((v for v in rs["studies"].values() if isinstance(v, dict) and v.get("status") == "done"),
                               key=lambda v: str(v.get("done_at") or ""))][-10:]
    tasks = [t for t in data.get("tasks", []) if isinstance(t, dict) and t.get("id")]
    cards, used = [], 0
    for t in sorted(tasks, key=lambda t: str(t.get("updated_at") or ""), reverse=True):
        line = f"- {t['id']} · {t.get('status')} · {clip(collapse(t.get('title')), 80)}"
        if used + len(line) > 1500:
            cards.append(f"- … ещё {len(tasks) - len(cards)} (GET {cfg.url}/api/workspace)")
            break
        cards.append(line)
        used += len(line) + 1
    limit = int(rnd["max_cards"])
    req = f" (продолжение исследования {study.get('requested_by')})" if study.get("requested_by") else ""
    slots = resources_block(cfg, "rnd")
    return f"""# Задание конвейера · R&D · исследование {rnd_label(study)} — {clip(study['title'], 100)}
Проект {cfg.name}, корень {cfg.root}. Ты одноразовый исследователь лаборатории R&D, работающей параллельно конвейеру{req}. Ты не выпускаешь код: исследуешь, измеряешь и доказываешь на реальных данных проекта, а реализацию предлагаешь конвейеру карточками.

## Исследование
{study.get('text') or study['title']}

## Устав лаборатории ({charter['path']})
{clip(charter['text'], RND_CHARTER_CHARS)}

## Уже сделано лабораторией
{chr(10).join(earlier) or "- ничего"}

## Карточки на доске (не предлагай то же самое)
{chr(10).join(cards) or "- нет"}

## Правила
1. Файл отчёта: {report_rel}
   Markdown: вопрос, метод, данные (числитель/знаменатель, что свежий расчёт, что повтор сохранённого), выводы, что изменит решение. Создай папку, если её нет.
2. Прототипы, скрипты, ноутбуки — только в {rnd['notebooks_dir']}/. Не меняй код продукта, тесты продукта, миграции, конфигурацию выпуска и деплоя; не коммить и не пушь; ничего не выпускай.
3. Доску не пиши: карточки создаст конвейер из твоего ответа (правило 5). Вопросы людям не задавай — неизвестное опиши в отчёте как неопределённость и какой факт её снимет.
4. Время — не больше {float(rnd['max_minutes']):g} мин. Не успеваешь — сократи охват, запиши честный частичный отчёт и попроси продолжение в next_study.
5. Последним в отчёте (и последним сообщением) — блок ```json {{"next_study": "<тема продолжения или пусто>", "cards": [{{"id": "<латинский id>", "title": "<правило одной строкой>", "criterion": "<до 320: что изменится для пользователя и как проверить на реальных схемах>", "priority": "P1|P2|P3", "why": "<до 300: доказательство из отчёта>"}}]}}```. Не больше {limit} карточек: одна карточка — одно доказанное правило, вид работы — изменение (change). Не доказано — "cards": [].
6. Тяжёлые прогоны (полный корпус, модели, сборки) — только через общие ресурсы ниже, если они есть; твой класс очереди — «лаборатория»: ниже выпуска, проб и исполнителей, место даётся, только когда их никто не ждёт и одно место остаётся свободным для конвейера (ресурс с одним местом лаборатории недоступен — код {SLOT_ERROR_CODE}). Не дождался или отказ — бери подвыборку, полный прогон не запускай.

{slots}{authorizations_block(cfg)}"""


def rnd_placeholder(text: str) -> bool:
    """A value copied from the brief's example block ("<правило одной строкой>"): never a card or a study."""
    return str(text or "").strip().startswith("<")


def rnd_answer(cfg: Config, report: Path, run_dir: Path) -> dict | None:
    """The study's JSON block: the report's tail first, then the worker's last answer / output. Never raises."""
    keys = ("next_study", "cards")
    try:
        size = report.stat().st_size
        with report.open("rb") as fh:
            fh.seek(max(0, size - 256 * 1024))
            got = parse_json_answer(fh.read().decode("utf-8", "replace"), keys)
        if got is not None:
            return got
    except OSError:
        pass
    return worker_answer(run_dir, keys)


def rnd_effect(cfg: Config, state: State, board: Any, run_id: str, r: dict, data: dict | None) -> str:
    """A finished study: done when its report file exists and is not empty (written after the start), else one more
    try (RND_TRIES, then failed). From the JSON block lean creates up to rnd.max_cards open cards (kind change, tag
    rnd.tag, proposed_by lean-rnd, criterion, link to the report) unless a card with the same id or title exists, and
    queues the follow-up study. ``data`` None = the board was not re-read: no cards this time (said in the effect)."""
    rs = rnd_state(state)
    key = str(r.get("study") or "")
    rec = rs["studies"].setdefault(key, {"title": key, "source": "charter"})
    rel = str(r.get("report") or rec.get("report") or "")
    path = (cfg.root / rel) if rel else None
    started = parse_ts(r.get("started_at"))
    try:
        st = path.stat() if path else None
        ok = bool(st and st.st_size > 0 and (started is None
                                             or datetime.fromtimestamp(st.st_mtime, timezone.utc) >= started - timedelta(minutes=1)))
    except OSError:
        ok = False
    title = clip(rec.get("title") or key, 80)
    if not ok and r.get("quota"):
        rec["status"] = "pending"  # the account ran dry, not the study: no try is counted, it runs again later
        return f"исследование «{title}»: аккаунт упёрся в лимит, отчёта нет — повтор без счёта попытки"
    if not ok:
        rec["tries"] = int(rec.get("tries") or 0) + 1
        rec["status"] = "failed" if rec["tries"] >= RND_TRIES else "pending"
        r["violation"] = (f"R&D: исследование «{title}» завершилось без отчёта {rel or '?'}"
                          + (f" {rec['tries']} раза — остановлено, решает владелец" if rec["status"] == "failed" else ""))
        return f"исследование «{title}»: отчёт не записан ({rel or '?'}), попытка {rec['tries']} из {RND_TRIES}"
    rec.update({"status": "done", "done_at": iso(), "report": rel, "run": run_id})
    answer = rnd_answer(cfg, path, Path(r["dir"])) or {}
    parts = [f"исследование «{title}»: отчёт {rel}"]
    # Follow-up study requested by this one (deduplicated by title against everything the lab knows).
    nxt = answer.get("next_study")
    if isinstance(nxt, dict):
        nxt_title, nxt_text = collapse(nxt.get("title")), collapse(nxt.get("why") or nxt.get("text"))
    else:
        nxt_title, nxt_text = collapse(nxt if isinstance(nxt, str) else ""), ""
    if rnd_placeholder(nxt_title):
        nxt_title = ""  # the brief's own example ("<тема продолжения …>"), not an answer
    depth = int(rec.get("depth") or 0) + 1
    if nxt_title and depth > RND_FOLLOWUP_DEPTH:
        parts.append(f"продолжение «{clip(nxt_title, 60)}» не добавлено: цепочка продолжений уже {depth - 1} "
                     f"(предел {RND_FOLLOWUP_DEPTH}), дальше — очередь устава")
        nxt_title = ""
    if nxt_title:
        fkey = rnd_key(nxt_title)
        known = set(rs["studies"]) | {s["key"] for s in rnd_charter(cfg).get("studies") or []}
        pending = sum(1 for v in rs["studies"].values() if isinstance(v, dict) and v.get("source") == "follow-up"
                      and v.get("status") == "pending")
        if fkey in known:
            parts.append(f"продолжение «{clip(nxt_title, 60)}» уже в очереди или сделано")
        elif pending >= RND_FOLLOWUPS_MAX:
            parts.append(f"продолжение не добавлено: в очереди уже {pending}")
        else:
            rs["studies"][fkey] = {"title": clip(nxt_title, 120), "text": clip(nxt_text or nxt_title, RND_STUDY_CHARS),
                                   "source": "follow-up", "status": "pending", "tries": 0, "requested_by": key,
                                   "requested_at": iso(), "depth": depth}
            parts.append(f"следующее: «{clip(nxt_title, 60)}»")
    items = answer.get("cards") if isinstance(answer.get("cards"), list) else []
    rec["cards"] = []
    # Cards and the check of what the worker wrote on the board itself are settled against a fresh board read; one
    # that is not there (board unread, a refused write) is retried on the next ticks (rnd_settle), never lost.
    rec["settle"] = {"run": run_id, "dir": str(r.get("dir") or ""), "items": [x for x in items if isinstance(x, dict)][:50],
                     "foreign": True, "tries": 0}
    if data is None:
        parts.insert(1, "доска не перечитана: карточки и проверка доски — в следующем такте")
        return " · ".join(parts)
    parts[1:1] = rnd_settle_one(cfg, state, board, key, rec, data)
    return " · ".join(parts)


def rnd_foreign(cfg: Config, state: State, board: Any, key: str, rec: dict, s: dict, tasks: list[dict]) -> list[str]:
    """Cards the R&D worker wrote on the board itself (the brief forbids it): absent from the {id: version} snapshot
    taken at spawn, not created by lean for this study, written by the lab's actor (record actor or proposed_by) or by
    no named actor. Such a card skipped the veto window, the strategist (a forged strategy_verdict = accept), max_cards
    and the duplicate guard: lean puts it on hold for the owner as a proposal of the lab (proposed_by lean-rnd, the
    verdict emptied), so returning it to open goes through both gates. A card by another named writer is not touched."""
    try:
        raw = json.loads((Path(s["dir"]) / "before_ids.json").read_text(encoding="utf-8"))
        before = {str(k) for k in (raw if isinstance(raw, (dict, list)) else [])}
        if not isinstance(raw, (dict, list)):
            raise ValueError(type(raw).__name__)
    except (OSError, KeyError, TypeError, ValueError) as error:
        return [f"проверка доски пропущена: снимок до запуска не читается ({type(error).__name__})"]
    actor = rnd_actor(cfg)
    ours = set(rec.get("cards") or [])
    fresh = [t for t in tasks if str(t["id"]) not in before and str(t["id"]) not in ours and str(t.get("status") or "") != "hold"]
    def by_lab(t: dict) -> bool:  # the lab's actor, or no named actor but the lab's own marks on the card
        who = str(t.get("actor") or "").strip()
        tags = t.get("tags") if isinstance(t.get("tags"), list) else []
        return who == actor or not who and (str(t.get("proposed_by") or "").strip() == actor or cfg.rnd["tag"] in tags
                                             or bool(str(t.get("rnd_study") or "").strip()))
    foreign = [t for t in fresh if by_lab(t)]
    # A card without a named writer and without the lab's marks may be a person's: the owner's veto pause, as for a
    # card created during a planner run, never a hold.
    if not isinstance(state.data.get("planner_cards"), dict):
        state.data["planner_cards"] = {}
    for t in fresh:
        if not by_lab(t) and not str(t.get("actor") or "").strip():
            state.data["planner_cards"].setdefault(str(t["id"]), {"run": str(s.get("run") or ""), "version": t.get("version"),
                                                                  "excess": False, "source": "rnd"})
    if not foreign:
        return []
    ids = sorted(str(t["id"]) for t in foreign)
    run = state.data["runs"].get(str(s.get("run") or ""))
    if isinstance(run, dict):
        run["violation"] = (f"R&D: исследователь сам записал на доску {len(ids)} карточк(и) в обход паузы владельца и стратега: "
                            f"{', '.join(ids[:5])} — отложены владельцу")
    if not cfg.enforced("rnd"):
        return [f"наблюдение: исследователь сам записал на доску {', '.join(ids[:5])}"]
    held = []
    for t in foreign:
        fields = {"status": "hold", "hold_resolution": "mixed", "blocker_owner": "владелец", "due": iso(now() + timedelta(days=1)),
                  "proposed_by": actor, "proposed_at": iso(), "rnd_study": key,
                  "blocker": clip("Конвейер: исследователь R&D записал эту карточку на доску сам, в обход паузы владельца и "
                                  "сверки со стратегией. Верните в open, если она нужна (пройдёт обе проверки), или снимите.", 500)}
        for f in ("strategy_verdict", "strategy_crit"):
            if str(t.get(f) or "").strip():
                fields[f] = ""
        try:
            board.write("task", t["id"], fields, t.get("version"))
            held.append(str(t["id"]))
        except LeanError as error:
            state.event("error", what="rnd-foreign-hold", task_id=t["id"], error=str(error))
    return [f"исследователь сам записал на доску {', '.join(ids[:5])}: отложено владельцу {len(held)}"
            + ("" if len(held) == len(ids) else f", не отложено {len(ids) - len(held)} (повтор в следующем такте)")]


def rnd_settle_one(cfg: Config, state: State, board: Any, key: str, rec: dict, data: dict) -> list[str]:
    """One settling pass of a finished study (rec["settle"]) against board ``data``: the worker's own board writes
    (rnd_foreign), then up to rnd.max_cards open cards (kind change, tag rnd.tag, proposed_by lean-rnd, criterion,
    link to the report) unless a card with the same id or title exists. A refused write stays for the next pass, up
    to RND_SETTLE_TRIES; then it is dropped and said so. Returns the effect parts."""
    s = rec.get("settle") if isinstance(rec.get("settle"), dict) else None
    if s is None:
        return []
    tasks = [t for t in data.get("tasks", []) if isinstance(t, dict) and t.get("id")]
    out: list[str] = []
    if s.get("foreign"):
        found = rnd_foreign(cfg, state, board, key, rec, s, tasks)
        out += found
        s["foreign"] = bool(found and "повтор в следующем такте" in found[0])
    items = s.get("items") if isinstance(s.get("items"), list) else []
    s["tries"] = int(s.get("tries") or 0) + 1
    if not items and not rec.get("cards"):
        out.insert(0, "карточек не предложено")
    rel = str(rec.get("report") or "")
    ids = {str(t["id"]).casefold() for t in tasks}
    titles = {collapse(t.get("title")).casefold() for t in tasks if collapse(t.get("title"))}
    crit_field = cfg.raw["board"]["criterion_fields"][0]
    limit, actor = int(cfg.rnd["max_cards"]), rnd_actor(cfg)
    have = list(rec.get("cards") or [])
    created, skipped, retry = [], [], []
    for i, x in enumerate(items, 1):
        ctitle, crit = clip(collapse(x.get("title")), 160), clip(collapse(x.get("criterion")), 320)
        cid = str(x.get("id") or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", cid):
            cid = f"rnd-{key}-{i}"
        if not ctitle or not crit or rnd_placeholder(ctitle) or rnd_placeholder(crit):
            skipped.append(f"{cid}: нет названия или критерия")
            continue
        if cid.casefold() in ids or ctitle.casefold() in titles:
            skipped.append(f"{cid}: такая карточка уже есть")
            continue
        if len(have) + len(created) >= limit:
            skipped.append(f"{cid}: сверх rnd.max_cards {limit}")
            continue
        prio = str(x.get("priority") or "").strip().upper()
        fields = {"title": ctitle, "status": "open", "priority": prio if prio in {"P1", "P2", "P3"} else "P2",
                  crit_field: crit, kind_field(cfg): "change", "tags": [cfg.rnd["tag"]], "proposed_by": actor,
                  "proposed_at": iso(), "rnd_study": key, "rnd_report": rel, "evidence": [rel]}
        why = clip(collapse(x.get("why")), 300)
        if why:
            fields["rnd_why"] = why
        if not cfg.enforced("rnd"):
            created.append(cid)  # observe mode: counted as "would propose", nothing written
            ids.add(cid.casefold())
            titles.add(ctitle.casefold())
            continue
        try:
            board.write("task", cid, fields, 0, actor=actor)  # create-only: an id taken meanwhile is refused, not overwritten
        except LeanError as error:
            skipped.append(f"{cid}: запись отклонена ({clip(error, 80)})")
            retry.append(x if str(x.get("id") or "").strip() == cid else {**x, "id": cid})
            continue
        created.append(cid)
        ids.add(cid.casefold())
        titles.add(ctitle.casefold())
    rec["cards"] = have + created
    if cfg.enforced("rnd"):
        rs = rnd_state(state)
        rs["cards_total"] = int(rs.get("cards_total") or 0) + len(created)
        run = state.data["runs"].get(str(s.get("run") or ""))
        if isinstance(run, dict):
            run["proposed"] = list(rec["cards"])
        if items:
            out.insert(0, f"предложено {len(created)} карточек" + (": " + ", ".join(created[:5]) if created else ""))
    elif items:
        out.insert(0, f"наблюдение: предложил бы {len(created)} карточек" + (": " + ", ".join(created[:5]) if created else ""))
    if skipped:
        out.append("пропущено: " + "; ".join(skipped[:4]))
    if retry and s["tries"] < RND_SETTLE_TRIES:
        s["items"] = retry
        out.append(f"повтор записи {len(retry)} в следующем такте (попытка {s['tries']} из {RND_SETTLE_TRIES})")
    elif retry:
        s["items"] = []
        out.append(f"не созданы после {RND_SETTLE_TRIES} попыток: {', '.join(str(x.get('id')) for x in retry[:5])}")
    else:
        s["items"] = []
    if not s["items"] and (not s.get("foreign") or s["tries"] >= RND_SETTLE_TRIES):
        rec.pop("settle", None)
    return out


def rnd_settle(cfg: Config, state: State, board: Any, data: dict) -> None:
    """Start of reap(): finish the studies whose cards or board check are still pending (rnd_effect found the board
    unread or a write refused) against this tick's read. The result goes to the study run's effect."""
    rs = state.data.get("rnd") if isinstance(state.data.get("rnd"), dict) else {}
    recs = rs.get("studies") if isinstance(rs.get("studies"), dict) else {}
    for key, rec in list(recs.items()):
        if not isinstance(rec, dict) or not isinstance(rec.get("settle"), dict):
            continue
        run = state.data["runs"].get(str(rec["settle"].get("run") or ""))
        if isinstance(run, dict) and run.get("status") == "running":
            continue
        parts = rnd_settle_one(cfg, state, board, key, rec, data)
        if parts:
            text = " · ".join(parts)
            if isinstance(run, dict):
                run["effect"] = clip(f"{run.get('effect') or ''} · позже: {text}".strip(" ·"), 1200)
            state.event("rnd", study=key, effect=text)


def rnd_view(cfg: Config, state: State, metrics: dict | None = None) -> dict:
    """The lab for the dashboard: its own lane, outside the line (not in WIP, throughput or pace). Never raises."""
    if not rnd_on(cfg):
        return {"enabled": False}
    rs = state.data.get("rnd") if isinstance(state.data.get("rnd"), dict) else {}
    recs = rs.get("studies") if isinstance(rs.get("studies"), dict) else {}
    try:
        charter = rnd_charter(cfg)
    except Exception as error:  # noqa: BLE001 - a display never stops the panel
        charter = {"error": f"{type(error).__name__}: {error}", "studies": []}
    studies = []
    for st in charter.get("studies") or []:
        rec = rnd_record(recs, st, charter.get("studies") or [])
        studies.append({"key": st["key"], "n": st["n"], "title": st["title"], "status": rnd_status(state, rec),
                        "report": rec.get("report") or "", "cards": list(rec.get("cards") or []), "source": "charter"})
    for k, rec in recs.items():
        if isinstance(rec, dict) and rec.get("source") == "follow-up":
            studies.append({"key": k, "n": None, "title": str(rec.get("title") or k), "status": rnd_status(state, rec),
                            "report": rec.get("report") or "", "cards": list(rec.get("cards") or []), "source": "follow-up"})
    m = metrics or {}
    return {"enabled": True, "charter": charter.get("path") or cfg.rnd.get("charter"), "error": charter.get("error") or "",
            "missing": charter.get("missing") or [], "gate": m.get("rnd") or "", "line": m.get("rnd_line") or "",
            "cards_total": int(rs.get("cards_total") or 0) if type(rs.get("cards_total")) is int else 0,
            "studies": studies}


# ───────────────────────────── loss analysis (kaizen) ─────────────────────────────
# Opt-in ([kaizen]). An incident is a release that stopped before the switch or rolled back (once per card, candidate
# and outcome), or a card whose returns reached kaizen.returns_threshold (once per card and criterion version). A one-off
# agent ("kaizen", on the executor accounts, outside the WIP slots) gets the exact evidence lean holds, does five whys
# down to a root a process or code change removes, and ends its report with a JSON block; lean proposes countermeasure
# cards (proposed_by lean-kaizen, never exempt from the strategist) only where no countermeasure exists yet, one per root.

def kaizen_on(cfg: Config) -> bool:
    return bool((getattr(cfg, "kaizen", None) or {}).get("enabled"))


def kaizen_actor(cfg: Config) -> str:
    return cfg.actor + "-kaizen"


def kaizen_state(state: State) -> dict:
    """state["kaizen"] = {"incidents": {key: record}, "roots": {root: {card, title, at, incidents}}, "cards_total": int,
    "settle": [pending card writes]}; a record: kind (stopped | rolled_back | returns), task_id, candidate, crit, run,
    at, why, status (pending | running | done | failed), tries, analysis_run, report, root, root_cause, loss,
    countermeasure; ``run`` is the release run the incident came from (its last.md is evidence), never the analysis."""
    ks = state.data.get("kaizen")
    if not isinstance(ks, dict):
        ks = state.data["kaizen"] = {}
    for key, empty in (("incidents", {}), ("roots", {})):
        if not isinstance(ks.get(key), dict):
            ks[key] = dict(empty)
    if not isinstance(ks.get("settle"), list):
        ks["settle"] = []
    if type(ks.get("cards_total")) is not int:
        ks["cards_total"] = 0
    return ks


def kaizen_key(kind: str, tid: str, candidate: str = "", crit: str = "") -> str:
    """Identity of an incident: a release outcome per card and candidate, a return series per card and criterion."""
    if kind == "returns":
        return f"returns:{tid}:{str(crit or '')[:8] or '-'}"
    return f"{kind}:{tid}:{str(candidate or '')[:12] or '-'}"


def kaizen_incident(cfg: Config, state: State, kind: str, tid: str, candidate: str = "", run_id: str = "", crit: str = "",
                    returns: int = 0, why: str = "", at: str = "") -> str | None:
    """Record one incident (once per key; an existing record is never reset). Returns the key, None when off or seen."""
    if not kaizen_on(cfg) or kind not in {"stopped", "rolled_back", "returns"} or not str(tid or "").strip():
        return None
    ks = kaizen_state(state)
    key = kaizen_key(kind, tid, candidate, crit)
    if key in ks["incidents"]:
        return None
    ks["incidents"][key] = {"kind": kind, "task_id": tid, "candidate": str(candidate or ""), "crit": str(crit or ""),
                            "run": str(run_id or ""), "at": at or iso(), "why": clip(collapse(why), 400),
                            "returns": int(returns or 0), "status": "pending", "tries": 0}
    state.event("kaizen_incident", key=key, task_id=tid, incident=kind)
    return key


def kaizen_pending(cfg: Config, state: State) -> list:
    """Incidents waiting for analysis, oldest first, at most kaizen.max_incidents: [(key, record)]. A record marked
    running whose run is gone (no running run of that id) counts as pending."""
    ks = state.data.get("kaizen") if isinstance(state.data.get("kaizen"), dict) else {}
    recs = ks.get("incidents") if isinstance(ks.get("incidents"), dict) else {}
    out = []
    for k, v in recs.items():
        if not isinstance(v, dict):
            continue
        st = v.get("status")
        if st == "running":
            run = state.data["runs"].get(str(v.get("analysis_run") or ""))
            if isinstance(run, dict) and run.get("status") == "running":
                continue
            st = "pending" if not isinstance(run, dict) else st
        if st == "pending":
            out.append((k, v))
    out.sort(key=lambda x: str(x[1].get("at") or ""))
    return out[: int(cfg.kaizen["max_incidents"])]


def kaizen_gate(cfg: Config, state: State, now_: datetime, batch: list, accounts_ok: bool, actions: list) -> str | None:
    """None when a loss analysis may start now; otherwise why not (metrics["kaizen"]). One run at a time, incidents
    waiting, kaizen.cooldown_minutes after the last start and kaizen.per_day in 24 h (failed starts count:
    state["kaizen_failures"]). Like the R&D lab it yields to the conveyor: never the last usable account, never an
    account the conveyor needs this tick."""
    if not kaizen_on(cfg):
        return "выключен"
    if any(r.get("role") == "kaizen" and r.get("status") == "running" for r in state.data["runs"].values() if isinstance(r, dict)):
        return "уже работает"
    if not batch:
        return "случаев нет"
    budget = run_budget(state, "kaizen", "kaizen_failures", cfg.kaizen["cooldown_minutes"], cfg.kaizen["per_day"], now_)
    if budget:
        return budget
    if not accounts_ok:
        return ACCOUNTS_PAUSED
    usable, _ = rnd_accounts(cfg, state)
    busy = {str(r.get("account") or "") for r in state.data["runs"].values() if isinstance(r, dict)
            and r.get("status") == "running" and r.get("role") != "kaizen"}
    if len(usable) < 2:
        return (f"уступает конвейеру: рабочий аккаунт {len(usable)} — разбор не тратит лимит последнего "
                "(нужно два и больше: executors.accounts)")
    need = sum(1 for x in actions if x.get("type") in RND_CONVEYOR_SPAWNS
               and not (x.get("type") == "release" and cfg.release.get("mode") == "cmd"))
    free = [a for a in usable if a not in busy]
    if len(free) <= need:
        return (f"уступает конвейеру: свободных аккаунтов {len(free)}"
                + (f", конвейеру в этом такте нужно {need}" if need else ", все заняты линией"))
    return None


def kaizen_loss_name(value: Any) -> str:
    """The taxonomy name (KAIZEN_LOSSES) an answer's loss field means, "" when none: case and spaces do not matter, a
    leading number («7», «7. Брак») and the name without its parenthesis («Мура») are the same class."""
    v = collapse(value).strip(" .,;:«»\"'").casefold()
    if not v:
        return ""
    num = re.fullmatch(r"(\d{1,2})(?:(?:\s*[.):-]\s*|\s+)(.*))?", v)
    if num:
        i = int(num.group(1))
        if not 1 <= i <= len(KAIZEN_LOSSES):
            return ""
        rest = (num.group(2) or "").strip()
        name = KAIZEN_LOSSES[i - 1]
        return name if not rest or kaizen_loss_name(rest) == name else ""
    for name in KAIZEN_LOSSES:
        if v in {name.casefold(), name.split(" (")[0].casefold()}:
            return name
    return ""


def kaizen_loss_table_md() -> str:
    """The 12 losses as a Markdown table (number, name, meaning on the conveyor) for the brief."""
    rows = ["| № | Потеря | Что это на конвейере |", "|---|---|---|"]
    rows += [f"| {i} | {name} | {meaning} |" for i, (name, meaning) in enumerate(KAIZEN_LOSS_TABLE, 1)]
    return "\n".join(rows)


def kaizen_loss_counts(incidents: list, hours: int = KAIZEN_LOSS_STATUS_HOURS) -> str:
    """«Ожидание 2, Брак 1, вне списка 1» of incidents analysed in the last ``hours`` (taxonomy order), «нет» when none."""
    cutoff = now() - timedelta(hours=hours)
    counts: dict = {}
    for v in incidents:
        at = parse_ts(str(v.get("done_at") or "")) if isinstance(v, dict) and v.get("status") == "done" else None
        if at and at >= cutoff:
            name = kaizen_loss_name(v.get("loss")) or "вне списка"
            counts[name] = counts.get(name, 0) + 1
    parts = [f"{n} {counts[n]}" for n in (*KAIZEN_LOSSES, "вне списка") if counts.get(n)]
    return ", ".join(parts) or "нет"


def kaizen_line(cfg: Config, state: State, why: str | None, batch: list) -> str:
    """«Разбор потерь: разобрано N, ждут M, карточек-контрмер предложено K, последний отчёт …» plus what comes next."""
    ks = state.data.get("kaizen") if isinstance(state.data.get("kaizen"), dict) else {}
    recs = ks.get("incidents") if isinstance(ks.get("incidents"), dict) else {}
    vals = [v for v in recs.values() if isinstance(v, dict)]
    done = sorted((v for v in vals if v.get("status") == "done"), key=lambda v: str(v.get("done_at") or ""))
    failed = sum(1 for v in vals if v.get("status") == "failed")
    running = [v for v in vals if v.get("status") == "running"]
    waiting = sum(1 for v in vals if v.get("status") == "pending")
    total = int(ks.get("cards_total") or 0) if type(ks.get("cards_total")) is int else 0
    line = f"Разбор потерь: разобрано {len(done)}, ждут {waiting}"
    if running:
        line += f", идёт {len(running)}"
    if failed:
        line += f", без отчёта {failed} (решает владелец)"
    line += f", карточек-контрмер предложено {total}"
    if done:
        last = done[-1]
        line += f", последний отчёт {last.get('report') or '—'}"
        if last.get("root_cause"):
            line += f" — корень: {clip(last['root_cause'], 100)}"
    line += f"; потери за {KAIZEN_LOSS_STATUS_HOURS} ч: {kaizen_loss_counts(vals)}"
    if not running and batch:
        line += f" · далее {clip(batch[0][0], 60)}" + (f" и ещё {len(batch) - 1}" if len(batch) > 1 else "") + f": {why or 'запуск'}"
    return line


def kaizen_report_rel(cfg: Config, keys: list, now_: datetime | None = None) -> str:
    """The exact report path lean dictates: <out_dir>/<date>_<HHMMSS>_<key>.md (a batch: the first key plus -and-<n>).
    Every run gets its own file: the time stamp and, should that name exist, a -2, -3 … suffix. A reused name let a
    later run (a retry, a replay of the same window) patch the earlier analysis instead of writing a fresh one."""
    s = slug(str(keys[0]) if keys else "batch")
    s = "incident" if s == "project" else s
    if len(keys) > 1:
        s += f"-and-{len(keys) - 1}"
    base = f"{cfg.kaizen['out_dir']}/{(now_ or now()).astimezone().strftime('%Y-%m-%d_%H%M%S')}_{s}"
    rel, n = f"{base}.md", 1
    while (cfg.root / rel).exists():
        n += 1
        rel = f"{base}-{n}.md"
    return rel


KAIZEN_SIDE_EVENTS = ("error", "cleanup", "capacity", "resource_start", "resource_stop", "resource_cleanup")


def kaizen_events(events_path: Path, incidents: list) -> dict:
    """events.jsonl lines in each incident's window (± KAIZEN_WINDOW_MINUTES): the card's own events first, then
    errors / cleanup / capacity / kills, then shared-resource events — at most KAIZEN_EVENTS_PER_INCIDENT per incident.
    The file is read once. Returns {key: [line]}. Never raises."""
    win = timedelta(minutes=KAIZEN_WINDOW_MINUTES)
    spans = {}
    for inc in incidents:
        at = parse_ts(inc.get("at"))
        if at is not None:
            spans[inc["key"]] = (at - win, at + win, str(inc.get("task_id") or ""))
    out: dict = {k: ([], [], []) for k in spans}
    if not spans:
        return {}
    lo = min(a for a, _, _ in spans.values())
    hi = max(b for _, b, _ in spans.values())
    try:
        with events_path.open("r", encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                try:
                    ev = json.loads(raw)
                except ValueError:
                    continue
                at = parse_ts(ev.get("at")) if isinstance(ev, dict) else None
                if at is None or at < lo or at > hi:
                    continue
                kind = str(ev.get("kind") or "")
                line = clip(raw.strip(), 300)
                for key, (a, b, tid) in spans.items():
                    if not a <= at <= b:
                        continue
                    if tid and (str(ev.get("task_id") or "") == tid or tid in str(ev.get("run_id") or "")
                                or tid in str(ev.get("key") or "")):
                        out[key][0].append(line)
                    elif kind in KAIZEN_SIDE_EVENTS[:3]:
                        out[key][1].append(line)
                    elif kind in KAIZEN_SIDE_EVENTS:
                        out[key][2].append(line)
    except OSError:
        return {}
    res = {}
    for key, (own, side, res_ev) in out.items():
        lines = own[-KAIZEN_EVENTS_PER_INCIDENT:]
        room = KAIZEN_EVENTS_PER_INCIDENT - len(lines)
        lines += side[-max(0, room):] if room > 0 else []
        room = KAIZEN_EVENTS_PER_INCIDENT - len(lines)
        lines += res_ev[-max(0, room):] if room > 0 else []
        res[key] = sorted(lines)
    return res


def _read_tail(path: Path, limit: int) -> str:
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            fh.seek(max(0, size - limit * 4))
            return clip(fh.read().decode("utf-8", "replace").strip(), limit)
    except OSError:
        return ""


KAIZEN_CARD_FIELDS = ("title", "status", "criterion", "result", "blocker", "next", "lean_note", "release_outcome",
                      "release_stop_reason", "candidate")


def kaizen_evidence(cfg: Config, state: State, data: dict, inc: dict, events: list) -> str:
    """The evidence block of one incident: the card's fields, the release run's last.md (release_stop_reason /
    outcome), the card's last audits (verdict / result / next), the last executor answers of a return series, and the
    events in the incident window."""
    tid = str(inc.get("task_id") or "")
    t = next((x for x in data.get("tasks", []) if isinstance(x, dict) and x.get("id") == tid), None)
    what = {"stopped": "выпуск остановлен до переключения", "rolled_back": "выпуск откатан",
            "returns": f"повторные возвраты: {inc.get('returns') or '?'} возврата по карточке"}.get(inc.get("kind"), inc.get("kind"))
    parts = [f"### {inc['key']} · {what} · карточка {tid}" + (f" · версия {inc['candidate']}" if inc.get("candidate") else "")
             + f" · {str(inc.get('at') or '')[:16]}"]
    if inc.get("why"):
        parts.append(f"Итог по записи конвейера: {clip(inc['why'], 400)}")
    if t is None:
        parts.append("Карточка на доске не найдена.")
    else:
        parts.append("Поля карточки:")
        for f in KAIZEN_CARD_FIELDS:
            v = collapse(t.get(f))
            if v:
                parts.append(f"- {f}: {clip(v, 450)}")
    runs = state.data.get("runs") if isinstance(state.data.get("runs"), dict) else {}
    run = runs.get(str(inc.get("run") or ""))
    if isinstance(run, dict) and run.get("dir"):
        last = _read_tail(Path(run["dir"]) / "last.md", KAIZEN_LAST_CHARS)
        parts.append(f"Последний ответ запуска {inc['run']} (last.md):\n```\n{last or 'нет файла'}\n```")
    if inc.get("kind") == "returns":
        execs = sorted((r for r in runs.values() if isinstance(r, dict) and r.get("role") == "executor"
                        and r.get("task_id") == tid and r.get("dir")), key=lambda r: str(r.get("started_at") or ""))[-2:]
        for r in execs:
            last = _read_tail(Path(r["dir"]) / "last.md", 1200)
            if last:
                parts.append(f"Ответ исполнителя {str(r.get('started_at') or '')[:16]} (last.md):\n```\n{last}\n```")
    audits = sorted((e for e in data.get("entries", []) if isinstance(e, dict) and e.get("kind", "audit") == "audit"
                     and e.get("task_id") == tid and e.get("verdict")),
                    key=lambda e: str(e.get("updated_at") or e.get("created_at") or ""))[-5:]
    if audits:
        parts.append("Последние аудиты карточки:")
        for e in audits:
            parts.append(f"- {e.get('id')} · {e.get('verdict')} · версия {clip(e.get('candidate'), 16) or '?'} · "
                         f"{str(e.get('updated_at') or '')[:16]}\n  result: {clip(collapse(e.get('result')), 450)}\n"
                         f"  next: {clip(collapse(e.get('next')), 220)}")
    else:
        parts.append("Аудитов карточки нет.")
    head = "\n".join(parts)
    room = max(1000, KAIZEN_BLOCK_CHARS - len(head) - 200)
    shown, used = [], 0
    for line in reversed(events):  # the latest events nearest the incident survive a tight budget
        if used + len(line) + 1 > room:
            break
        shown.insert(0, line)
        used += len(line) + 1
    more = f", показано {len(shown)}" if len(shown) < len(events) else ""
    return clip(head, KAIZEN_BLOCK_CHARS - 1200) + (f"\nСобытия журнала конвейера ±{KAIZEN_WINDOW_MINUTES} мин ({len(events)}{more}):\n```\n"
                                                    + ("\n".join(shown) or "нет") + "\n```")


def kaizen_overview_line(data: dict, inc: dict) -> str:
    """One line of a replay's overview: an incident beyond the detailed ones — its key, time, the line's own record
    and, for a return series, the first words of the card's last FAIL audits (the reasons the probes returned it), so
    a root shared by many cards (the same kind of FAIL) and a series that fails anew on each next example are visible
    without each card's full evidence."""
    line = f"- {inc['key']} · {str(inc.get('at') or '')[:16]} · {clip(collapse(inc.get('why')), 160)}"
    if inc.get("kind") == "returns":
        tid = str(inc.get("task_id") or "")
        fails = sorted((e for e in data.get("entries", []) if isinstance(e, dict) and e.get("kind", "audit") == "audit"
                        and e.get("task_id") == tid and str(e.get("verdict") or "").upper() == "FAIL"),
                       key=lambda e: str(e.get("updated_at") or e.get("created_at") or ""))[-KAIZEN_OVERVIEW_FAILS:]
        if fails:
            line += f" · FAIL ({len(fails)}): " + " | ".join(f"{str(e.get('updated_at') or '')[11:16]} {clip(collapse(e.get('result')), 90)}"
                                             for e in fails)
    return clip(line, KAIZEN_OVERVIEW_LINE)


def kaizen_recurring_fails(data: dict, tids: set, since: datetime) -> list:
    """Return reasons shared by many cards (replay): word triples of FAIL audits (result + next) since ``since`` of
    the window's cards, counted by distinct card; the triples found on ≥ KAIZEN_RECURRING_MIN cards, most cards first,
    one line each with the shortest sentence that carries it, the cards and each card's first FAIL version with it
    (the exact candidate the analyst reads with git show). Numbers and short words are ignored, a sentence already
    shown is not shown again. A cause repeated across cards is then visible at once even when each
    card's own evidence names only its subject. Never raises."""
    word = re.compile(r"[^\W\d_]{3,}", re.U)
    grams: dict = {}
    for e in data.get("entries", []):
        if not (isinstance(e, dict) and e.get("kind", "audit") == "audit" and str(e.get("verdict") or "").upper() == "FAIL"
                and str(e.get("task_id") or "") in tids):
            continue
        at = parse_ts(e.get("updated_at") or e.get("created_at"))
        if at is None or at < since:
            continue
        text = " ".join(collapse(x) for x in (e.get("result"), e.get("next")) if collapse(x))
        for sent in re.split(r"(?<=[.!?])\s+", text):
            ws = [w.casefold() for w in word.findall(sent)]
            for i in range(len(ws) - 2):
                g = grams.setdefault(" ".join(ws[i:i + 3]), [set(), sent, [], {}])
                g[0].add(str(e["task_id"]))
                g[2].append(at)
                cand = collapse(e.get("candidate"))
                if cand and (str(e["task_id"]) not in g[3] or at < g[3][str(e["task_id"])][0]):
                    g[3][str(e["task_id"])] = (at, cand)  # the card's first FAIL version with the phrase
                if len(sent) < len(g[1]):
                    g[1] = sent
    ranked = sorted(((len(c), g, c, sent, ts, vs) for g, (c, sent, ts, vs) in grams.items() if len(c) >= KAIZEN_RECURRING_MIN),
                    key=lambda x: (-x[0], x[1]))
    out, seen = [], set()
    for n, g, cards, sent, ts, vs in ranked:
        if sent in seen:
            continue
        seen.add(sent)
        span = f"{iso(min(ts))[:16]}…{iso(max(ts))[:16]}"
        line = f"- «{clip(sent, 180)}» — {n} карточек, {span}: {clip(', '.join(sorted(cards)), 500)}"
        if vs:
            line += " · первые версии с FAIL: " + clip(", ".join(f"{t}@{vs[t][1][:12]}" for t in sorted(vs)), 700)
        out.append(line)
        if len(out) >= KAIZEN_RECURRING_MAX:
            break
    return out


def kaizen_file_age(root: Path, ref: str) -> str:
    """When a countermeasure file last changed, for the analyst to compare with the incidents' time: the last commit
    of ``ref`` (a path, or the first token of a command that is a file under ``root``) when git tracks it, otherwise
    the file's modification time marked as such (no history: earlier content is unknown). "" when no file is found.
    Never raises."""
    try:
        path = Path(ref).expanduser()
        if not path.is_absolute():
            path = root / ref
        if not path.is_file():
            hit = [w for w in str(ref).split() if (root / w).is_file() or Path(w).expanduser().is_file()]
            if not hit:
                return ""
            path = Path(hit[0]).expanduser() if Path(hit[0]).expanduser().is_absolute() else root / hit[0]
        code, out = _git_out(path.parent, "log", "-1", "--format=%cI", "--", path.name)
        if code == 0 and out:
            dirty = _git_out(path.parent, "status", "--porcelain", "--", path.name)[1]
            return f"последний коммит {out[:19]}" + (", есть незакоммиченные правки" if dirty else "")
        mt = datetime.fromtimestamp(path.stat().st_mtime).astimezone()
        return f"не в git, файл изменён {iso(mt)[:19]} — что в нём было раньше, по истории не узнать"
    except (OSError, ValueError):
        return ""


def brief_kaizen(cfg: Config, state: State, data: dict, incidents: list, report_rel: str, overview: list | None = None,
                 recurring: list | None = None) -> str:
    """Brief of one loss analysis: each incident with its exact evidence, the roots already analysed (their keys are
    reused), where countermeasures live, and hard limits: read only, a report file, a JSON tail. ``overview`` (replay
    only): the window's other incidents, one line each (kaizen_overview_line); the analyst looks for roots shared
    across all of them and may answer an overview incident by its key."""
    events = kaizen_events(state.events, incidents)
    blocks = [kaizen_evidence(cfg, state, data, inc, events.get(inc["key"], [])) for inc in incidents]
    over = [kaizen_overview_line(data, inc) for inc in (overview or [])[:KAIZEN_OVERVIEW_MAX]]
    rec_block = ("" if not recurring else
                 f"\n## Повторяющиеся причины возвратов окна (FAIL-аудиты, одна фраза у ≥{KAIZEN_RECURRING_MIN} карточек)\n"
                 + "\n".join(recurring[:KAIZEN_RECURRING_MAX]) + "\n")
    over_block = ("" if not over else
                  f"\n## Остальные случаи того же окна ({len(over)}; кратко, подробные факты — на доске и в журнале {state.events})\n"
                  + "\n".join(over) + "\n")
    over_rule = ("" if not over else
                 "\n10. Сначала сравни все случаи — подробные, из обзора и повторяющиеся причины: одна и та же причина возврата или остановки у "
                 "нескольких карточек — это общий корень процесса (одно правило, одна проверка, один владелец), а не "
                 "особенность карточки. Серия, где каждая следующая проба находит ту же ошибку на новом примере, — тоже "
                 "корень процесса (чинят пример, а не класс), а не только предметная причина. Такой корень назови, даже "
                 "если подробно разобран один случай; случаи из обзора с этим корнем можно добавить в JSON их ключом. "
                 "Каждую повторяющуюся причину возврата разбери до корня: прочитай саму версию, на которой она впервые "
                 "упала (git show <версия>:<путь> в корне проекта, только чтение), и сравни с версией, где та же проверка "
                 "прошла. Одна фраза у нескольких карточек — уже факт; «по фразе не установить» допустимо, только если "
                 "чтение этих версий не дало ответа, и тогда назови прочитанные версии.")
    ks = state.data.get("kaizen") if isinstance(state.data.get("kaizen"), dict) else {}
    roots = ks.get("roots") if isinstance(ks.get("roots"), dict) else {}
    known = [f"- {k} — {clip(v.get('title'), 100)} (карточка {v.get('card') or '—'})" for k, v in roots.items()
             if isinstance(v, dict)][-20:]
    std = str(((cfg.raw or {}).get("standard") or {}).get("path") or "") if isinstance((cfg.raw or {}).get("standard"), dict) else ""
    pre = str(cfg.release.get("precheck_cmd") or "")
    def aged(label: str, ref: str) -> str:
        age = kaizen_file_age(cfg.root, ref)
        return f"- {label}: {ref}" + (f" ({age})" if age else "")
    where = [aged("стандарт конвейера", str(Path.home() / '.claude' / 'commands' / 'lean.md'))]
    if std:
        where.append(aged("стандарт проекта", std))
    if pre:
        where.append(aged("предпроверка выпуска (release.precheck_cmd)", pre))
    where.append(f"- карточки на доске: GET {cfg.url}/api/workspace (open / in_progress / hold с тем же смыслом — контрмера уже есть)")
    limit = int(cfg.kaizen["max_cards"])
    keys = ", ".join(inc["key"] for inc in incidents)
    return f"""# Задание конвейера · разбор потерь · случаев {len(incidents)}
Проект {cfg.name}, корень {cfg.root}. Ты одноразовый аналитик потерь конвейера (кайдзен). Ничего не чинишь и не выпускаешь: по фактам ниже находишь корневую причину каждого случая и проверяешь, есть ли уже контрмера.

## Случаи ({keys})
{chr(10).join(blocks)}
{over_block}{rec_block}
## Корни, уже разобранные раньше (тот же корень — тот же ключ root, новую карточку не предлагай)
{chr(10).join(known) or "- нет"}

## Где искать существующую контрмеру
{chr(10).join(where)}

## Правила
1. Файл отчёта: {report_rel}
   Markdown: по каждому случаю — что произошло (со ссылками на время событий), пять «почему» до корня, класс потери, доказательства, есть ли контрмера и где. Создай папку, если её нет. Это новый файл этого разбора: пиши анализ заново, не копируй и не правь прошлые отчёты разбора потерь — прежний вывод не доказательство.
2. Пять «почему»: спускайся до корня, который снимает изменение процесса или кода (правило стандарта, проверка в предпроверке, владелец жизненного цикла ресурса, мониторинг), а не «исполнитель ошибся» или «так получилось». Причина, а не симптом: если исполнитель чинил только пример из пробы, корень — почему правило не дошло до класса ошибок.
3. Класс потери (поле loss) — ровно одно название из таблицы, как написано:
{kaizen_loss_table_md()}
4. Доказательства — время событий из журнала выше (ISO), поля карточки, аудиты, пути квитанций; не выдумывай фактов. Неизвестное назови неопределённостью и какой факт её снимет.
5. Проверь, есть ли контрмера уже (стандарт конвейера, стандарт проекта, предпроверка, открытые карточки доски). Есть — exists true и where (файл и раздел или id карточки), карточку не предлагай. Контрмера, которая есть сейчас, не объясняет случай сама по себе: установи, действовала ли она к первому случаю (история git, время изменения файла выше, время создания карточки). Появилась позже или неизвестно — корень в том, что правила или проверки тогда не было или она не дошла до исполнителя и проб, а нынешняя контрмера — его исправление (exists true, where).
6. Только чтение: не меняй код, стандарты, конфигурацию, не пиши на доску, не коммить и не пушь; на внешних машинах — только команды чтения. Карточки-контрмеры создаст конвейер из твоего ответа.
7. Несколько случаев с одним корнем — одинаковый root и одна и та же карточка (одинаковый id). Всего новых карточек — не больше {limit}.
8. Время — не больше {float(cfg.kaizen['max_minutes']):g} мин.
9. Последним в отчёте (и последним сообщением) — блок ```json {{"incidents": [{{"key": "<ключ случая из списка>", "root": "<латинский ключ корня>", "root_cause": "<корень одной фразой>", "loss": "<класс потери>", "whys": ["<почему 1>", "…"], "evidence": ["<время события> <что видно>"], "countermeasure": {{"exists": false, "where": "<где уже есть, если exists>", "card": {{"id": "<латинский id>", "title": "<контрмера одной строкой>", "priority": "P1|P2|P3", "criterion": "<до 320: что изменится и как проверить>"}}}}}}]}}```. По одному элементу на каждый случай из списка.{over_rule}

{authorizations_block(cfg)}"""


def kaizen_answer(report: Path | None, run_dir: Path) -> dict | None:
    """The analysis JSON block: the report's tail first, then the worker's last answer / output. Never raises."""
    keys = ("incidents",)
    if report is not None:
        try:
            size = report.stat().st_size
            with report.open("rb") as fh:
                fh.seek(max(0, size - 256 * 1024))
                got = parse_json_answer(fh.read().decode("utf-8", "replace"), keys)
            if got is not None:
                return got
        except OSError:
            pass
    return worker_answer(run_dir, keys)


def kaizen_root_key(x: dict) -> str:
    """Normalized root key of one answered incident: its root, else the countermeasure card id, else a digest."""
    cm = x.get("countermeasure") if isinstance(x.get("countermeasure"), dict) else {}
    card = cm.get("card") if isinstance(cm.get("card"), dict) else {}
    for cand in (x.get("root"), card.get("id")):
        s = slug(str(cand or ""))
        if s != "project" and len(s) >= 3 and not rnd_placeholder(str(cand or "")):
            return s
    return "root-" + sha(collapse(x.get("root_cause")).casefold())[:10]


def kaizen_items(answer: Any, keys: list) -> dict:
    """{incident key: answered item} for the batch's keys (an item for an unknown key is ignored)."""
    items = answer.get("incidents") if isinstance(answer, dict) else None
    out = {}
    for x in items if isinstance(items, list) else []:
        if isinstance(x, dict) and str(x.get("key") or "") in keys and str(x.get("key")) not in out:
            out[str(x["key"])] = x
    return out


def kaizen_proposals(items: dict) -> list:
    """Countermeasure proposals from answered incidents, one per root: [{root, card, incidents, loss, root_cause}].
    Only where exists is false and the card has an id-able title and a criterion (placeholders are skipped)."""
    by_root: dict = {}
    for key, x in items.items():
        cm = x.get("countermeasure") if isinstance(x.get("countermeasure"), dict) else {}
        if cm.get("exists") is not False:
            continue
        card = cm.get("card") if isinstance(cm.get("card"), dict) else {}
        title, crit = clip(collapse(card.get("title")), 160), clip(collapse(card.get("criterion")), 320)
        if not title or not crit or rnd_placeholder(title) or rnd_placeholder(crit):
            continue
        root = kaizen_root_key(x)
        p = by_root.setdefault(root, {"root": root, "card": dict(card, title=title, criterion=crit), "incidents": [],
                                      "loss": kaizen_loss_name(x.get("loss")) or collapse(x.get("loss")), "root_cause": clip(collapse(x.get("root_cause")), 300)})
        p["incidents"].append(key)
    return list(by_root.values())


def kaizen_cards(cfg: Config, roots: dict, board: Any, tasks: list, proposals: list, report_rel: str, write: bool) -> tuple:
    """Create (write=True) or only list (write=False) countermeasure cards: open, tag kaizen.tag, proposed_by
    lean-kaizen, kaizen_root, kaizen_incidents, kaizen_report, evidence = report — at most kaizen.max_cards, none for a
    root already analysed (``roots`` from state, or a board card with that kaizen_root) and none whose id or title is
    on the board. Returns (created [(id, fields)], skipped [text], retry [proposal])."""
    actor = kaizen_actor(cfg)
    known = {str(k) for k in (roots or {})} | {str(t.get("kaizen_root") or "") for t in tasks if t.get("kaizen_root")}
    ids = {str(t.get("id") or "").casefold() for t in tasks}
    titles = {collapse(t.get("title")).casefold() for t in tasks if collapse(t.get("title"))}
    crit_field = cfg.raw["board"]["criterion_fields"][0]
    limit = int(cfg.kaizen["max_cards"])
    created, skipped, retry = [], [], []
    for p in proposals:
        card = p["card"]
        cid = str(card.get("id") or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", cid):
            cid = f"kaizen-{p['root']}"[:64]
        if p["root"] in known:
            skipped.append(f"{cid}: корень {p['root']} уже разобран")
            continue
        if cid.casefold() in ids or card["title"].casefold() in titles:
            skipped.append(f"{cid}: такая карточка уже есть")
            continue
        if len(created) >= limit:
            skipped.append(f"{cid}: сверх kaizen.max_cards {limit}")
            continue
        prio = str(card.get("priority") or "").strip().upper()
        kind = WORK_KIND_ALIASES.get(str(card.get("kind") or "").strip().casefold(), "change")
        fields = {"title": card["title"], "status": "open", "priority": prio if prio in {"P1", "P2", "P3"} else "P2",
                  crit_field: card["criterion"], kind_field(cfg): kind, "tags": [cfg.kaizen["tag"]], "proposed_by": actor,
                  "proposed_at": iso(), "kaizen_root": p["root"], "kaizen_incidents": clip(", ".join(p["incidents"]), 480),
                  "kaizen_report": report_rel, "evidence": [report_rel]}
        if p.get("root_cause"):
            fields["kaizen_why"] = p["root_cause"]
        if p.get("loss"):
            fields["kaizen_loss"] = kaizen_loss_name(p["loss"]) or clip(f"вне списка: {p['loss']}", 40)
        if write:
            try:
                board.write("task", cid, fields, 0, actor=actor)  # create-only: an id taken meanwhile is refused
            except LeanError as error:
                skipped.append(f"{cid}: запись отклонена ({clip(error, 80)})")
                retry.append({**p, "card": {**card, "id": cid}})
                continue
        created.append((cid, fields))
        known.add(p["root"])
        ids.add(cid.casefold())
        titles.add(card["title"].casefold())
    return created, skipped, retry


def kaizen_apply_cards(cfg: Config, state: State, board: Any, data: dict, proposals: list, report_rel: str, run_id: str) -> list:
    """Live path: kaizen_cards against the board read, roots and counters in state, refused writes kept for
    kaizen_settle (KAIZEN_SETTLE_TRIES). Observe mode writes nothing. Returns the effect parts."""
    ks = kaizen_state(state)
    tasks = [t for t in data.get("tasks", []) if isinstance(t, dict) and t.get("id")]
    act = cfg.enforced("kaizen")
    created, skipped, retry = kaizen_cards(cfg, ks["roots"], board, tasks, proposals, report_rel, act)
    out = []
    if act:
        for cid, f in created:
            keys = [k for p in proposals if p["root"] == f["kaizen_root"] for k in p["incidents"]]
            ks["roots"][f["kaizen_root"]] = {"card": cid, "title": f["title"], "at": iso(), "incidents": keys}
            for k in keys:
                if isinstance(ks["incidents"].get(k), dict):
                    ks["incidents"][k]["card"] = cid
        ks["cards_total"] += len(created)
        run = state.data["runs"].get(run_id)
        if isinstance(run, dict) and created:
            run["proposed"] = list(run.get("proposed") or []) + [c for c, _ in created]
        if proposals or created:
            out.append(f"контрмер предложено {len(created)}" + (": " + ", ".join(c for c, _ in created[:5]) if created else ""))
    elif proposals:
        out.append(f"наблюдение: предложил бы {len(created)} контрмер" + (": " + ", ".join(c for c, _ in created[:5]) if created else ""))
    for p in proposals:  # a root analysed again without a new card still names the card that covers it
        if p["root"] in ks["roots"]:
            for k in p["incidents"]:
                if isinstance(ks["incidents"].get(k), dict):
                    ks["incidents"][k].setdefault("card", ks["roots"][p["root"]].get("card"))
    if skipped:
        out.append("пропущено: " + "; ".join(skipped[:4]))
    for p in retry:
        ks["settle"].append({"proposal": p, "report": report_rel, "run": run_id, "tries": 1})
    if retry:
        out.append(f"повтор записи {len(retry)} в следующем такте")
    return out


def kaizen_settle(cfg: Config, state: State, board: Any, data: dict) -> None:
    """Start of reap(): retry countermeasure cards a refused write (or an unread board) left pending, up to
    KAIZEN_SETTLE_TRIES; the result goes to the analysis run's effect."""
    ks = kaizen_state(state)
    pending, ks["settle"] = list(ks["settle"]), []
    for s in pending:
        if not isinstance(s, dict) or not isinstance(s.get("proposal"), dict):
            continue
        before = len(ks["settle"])
        parts = kaizen_apply_cards(cfg, state, board, data, [s["proposal"]], str(s.get("report") or ""), str(s.get("run") or ""))
        tries = int(s.get("tries") or 1) + 1
        for x in ks["settle"][before:]:
            x["tries"] = tries
        if tries >= KAIZEN_SETTLE_TRIES:  # the first write counted as try 1
            dropped = ks["settle"][before:]
            del ks["settle"][before:]
            if dropped:
                parts.append(f"не создано после {KAIZEN_SETTLE_TRIES} попыток")
        run = state.data["runs"].get(str(s.get("run") or ""))
        if parts and isinstance(run, dict):
            run["effect"] = clip(f"{run.get('effect') or ''} · позже: {' · '.join(parts)}".strip(" ·"), 1200)
        if parts:
            state.event("kaizen", run_id=str(s.get("run") or ""), effect=" · ".join(parts))


def kaizen_effect(cfg: Config, state: State, board: Any, run_id: str, r: dict, data: dict | None) -> str:
    """A finished analysis: done when its report exists and is not empty (written after the start) and answers the
    incident; else one more try (KAIZEN_TRIES, then failed). Answered incidents get root, root cause, loss and the
    countermeasure; lean proposes cards only where none exists, one per root (kaizen_apply_cards). ``data`` None = the
    board was not re-read: the proposals wait for the next tick (kaizen_settle)."""
    ks = kaizen_state(state)
    keys = [k for k in (r.get("incidents") or []) if isinstance(ks["incidents"].get(k), dict)]
    rel = str(r.get("report") or "")
    path = (cfg.root / rel) if rel else None
    started = parse_ts(r.get("started_at"))
    try:
        st = path.stat() if path else None
        ok = bool(st and st.st_size > 0 and (started is None
                                             or datetime.fromtimestamp(st.st_mtime, timezone.utc) >= started - timedelta(minutes=1)))
    except OSError:
        ok = False
    if not ok and r.get("quota"):
        for k in keys:
            ks["incidents"][k]["status"] = "pending"  # the account ran dry, not the analysis: no try is counted
        return f"разбор потерь: аккаунт упёрся в лимит, отчёта нет — повтор без счёта попытки ({len(keys)} случ.)"
    items = kaizen_items(kaizen_answer(path if ok else None, Path(r["dir"])), keys) if ok else {}
    missed = [k for k in keys if k not in items]
    for k in missed:
        rec = ks["incidents"][k]
        rec["tries"] = int(rec.get("tries") or 0) + 1
        rec["status"] = "failed" if rec["tries"] >= KAIZEN_TRIES else "pending"
    if not ok:
        r["violation"] = f"разбор потерь: отчёт {rel or '?'} не записан ({len(keys)} случ.)"
        return f"разбор потерь: отчёт не записан ({rel or '?'}), случаев {len(keys)}, попытка до {KAIZEN_TRIES}"
    parts = [f"разбор потерь: отчёт {rel}, разобрано {len(items)} из {len(keys)}"]
    bad_loss: list = []
    for k, x in items.items():
        cm = x.get("countermeasure") if isinstance(x.get("countermeasure"), dict) else {}
        loss = collapse(x.get("loss"))
        name = kaizen_loss_name(loss)
        ks["incidents"][k].update({"status": "done", "done_at": iso(), "report": rel, "analysis_run": run_id,
                                   "root": kaizen_root_key(x), "root_cause": clip(collapse(x.get("root_cause")), 300),
                                   "loss": name or clip(loss, 40), "loss_known": bool(name),
                                   "countermeasure": {"exists": cm.get("exists") is True, "where": clip(collapse(cm.get("where")), 200)}})
        if not name:
            # The incident stays analysed (root, countermeasure); the class outside the taxonomy is a violation.
            bad_loss.append(f"{clip(k, 50)}: класс потери «{clip(loss, 30) or '(пусто)'}» вне списка 12 потерь")
            parts.append(bad_loss[-1])
    if bad_loss:
        r["violation"] = "разбор потерь: " + "; ".join(bad_loss[:4])
    exist = sum(1 for k in items if ks["incidents"][k]["countermeasure"]["exists"])
    if exist:
        parts.append(f"контрмера уже есть у {exist}")
    if missed:
        parts.append("без разбора: " + ", ".join(clip(k, 50) for k in missed[:4]))
    proposals = kaizen_proposals(items)
    if data is None:
        for p in proposals:
            ks["settle"].append({"proposal": p, "report": rel, "run": run_id, "tries": 0})
        if proposals:
            parts.append("доска не перечитана: карточки — в следующем такте")
        return " · ".join(parts)
    parts += kaizen_apply_cards(cfg, state, board, data, proposals, rel, run_id)
    return " · ".join(parts)


# Capacity andon ([capacity]): a project command reports free space (or any countable resource) against a minimum.

def capacity_on(cfg: Config) -> bool:
    return bool(str((getattr(cfg, "capacity", None) or {}).get("cmd") or "").strip())


def capacity_parse(text: str) -> dict:
    """{"name": {"free": n, "min": n, "unit": str}} from the command's stdout; raises ValueError on anything else."""
    obj = json.loads(text)
    if not isinstance(obj, dict) or not obj:
        raise ValueError("ожидался непустой объект JSON {имя: {free, min, unit}}")
    out = {}
    for name, v in obj.items():
        if not isinstance(v, dict):
            raise ValueError(f"{name}: ожидался объект с free и min")
        vals = {}
        for k in ("free", "min"):
            x = v.get(k)
            if isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x):
                raise ValueError(f"{name}.{k} должен быть числом, сейчас {x!r}")
            vals[k] = float(x)
        out[str(name)] = {**vals, "unit": clip(str(v.get("unit") or ""), 12)}
        aliases = v.get("aliases")
        if isinstance(aliases, list) and aliases:  # optional words a worker's blocker may name the resource by
            out[str(name)]["aliases"] = [clip(str(a), 40) for a in aliases[:8] if str(a or "").strip()]
    return out


def capacity_tick(cfg: Config, state: State) -> dict | None:
    """Every capacity.every_minutes: run capacity.cmd and keep the reading in state["capacity"] = {at, items, low,
    error, low_since}. A failing command (exit ≠ 0, timeout, bad JSON) records an error and no low resource (the hold
    applies only to a measured shortage). A change of the short list is an event. Returns the new record or None."""
    if not capacity_on(cfg):
        state.data.pop("capacity", None)
        return None
    prev = state.data.get("capacity") if isinstance(state.data.get("capacity"), dict) else {}
    last = parse_ts(prev.get("at"))
    if last is not None and now() - last < timedelta(minutes=float(cfg.capacity["every_minutes"])):
        return None
    rec = {"at": iso(), "items": {}, "low": [], "error": ""}
    env = {**os.environ, "LEAN_PROJECT_ROOT": str(cfg.root), "LEAN_BOARD_URL": cfg.url}
    try:
        proc = subprocess.run(["/bin/sh", "-c", cfg.capacity["cmd"]], cwd=str(cfg.root), env=env, capture_output=True,
                              text=True, timeout=float(cfg.capacity["timeout_seconds"]))
        if proc.returncode != 0:
            rec["error"] = f"код {proc.returncode}: {clip(collapse(proc.stderr or proc.stdout), 160) or 'без вывода'}"
        else:
            rec["items"] = capacity_parse(proc.stdout.strip())
    except subprocess.TimeoutExpired:
        rec["error"] = f"команда дольше {float(cfg.capacity['timeout_seconds']):g} с"
    except (OSError, ValueError) as error:
        rec["error"] = clip(f"{type(error).__name__}: {error}", 200)
    rec["low"] = sorted(n for n, v in rec["items"].items() if v["free"] < v["min"])
    if rec["low"]:
        rec["low_since"] = prev.get("low_since") if prev.get("low") else rec["at"]
    if rec["low"] != list(prev.get("low") or []) or bool(rec["error"]) != bool(prev.get("error")):
        state.event("capacity", low=rec["low"], error=rec["error"],
                    items={n: v for n, v in rec["items"].items()})
    state.data["capacity"] = rec
    return rec


def capacity_low(cfg: Config, state: State) -> list:
    """[{name, free, min, unit}] of the resources below their minimum in the last reading ([] when off or unknown)."""
    if not capacity_on(cfg):
        return []
    rec = state.data.get("capacity") if isinstance(state.data.get("capacity"), dict) else {}
    items = rec.get("items") if isinstance(rec.get("items"), dict) else {}
    return [{"name": n, **items[n]} for n in rec.get("low") or [] if isinstance(items.get(n), dict)]


def capacity_error(cfg: Config, state: State) -> str:
    rec = state.data.get("capacity") if capacity_on(cfg) and isinstance(state.data.get("capacity"), dict) else {}
    return str(rec.get("error") or "")


def capacity_line(cfg: Config, state: State) -> str:
    """«Запас ресурсов HH:MM: archive 9,3 GB (мин 3) · …» for lean-status."""
    rec = state.data.get("capacity") if capacity_on(cfg) and isinstance(state.data.get("capacity"), dict) else None
    if not rec:
        return ""
    head = f"Запас ресурсов {str(rec.get('at') or '')[11:16]}: "
    if rec.get("error"):
        return head + f"не проверен ({clip(rec['error'], 120)})"
    items = rec.get("items") if isinstance(rec.get("items"), dict) else {}
    body = ", ".join(f"{n} {v['free']:g}" + (f" {v['unit']}" if v.get("unit") else "") + f" (мин {v['min']:g})"
                     + (" — НЕХВАТКА" if n in (rec.get("low") or []) else "") for n, v in items.items())
    return head + (body or "нет данных") + (" · выпуск придержан" if rec.get("low") else "")


# Holds a worker wrote for a resource shortage lean measures itself ([capacity]): «свободно N байт при минимуме M»,
# «Need 10 GiB free disk», «нехватка места». Released by the line once the named resource is back above the blocker's
# own minimum (and the item's) on RESOURCE_RECOVER_READINGS fresh readings in a row; RESOURCE_RELEASE_LIMIT per card and
# candidate, then the owner. A blocker that asks something (a «?») or names no measured resource stays parked.
RESOURCE_SHORT_RE = re.compile(
    r"свободн\w*|при\s+минимуме|нехватк\w*\s+(?:места|диска|памяти|запаса)|недостаточно\s+(?:места|свободн\w*|памяти)"
    r"|no\s+space\s+left|disk\s+full|ENOSPC|\bneed\s+[\d.,]+\s*[KMGT]i?B\s+free", re.IGNORECASE)
RESOURCE_NEED_RE = re.compile(
    r"(?:при\s+минимуме|минимум\w*|\bneed|не\s+менее)\s+(?P<n>\d[\d\s\u00a0\u202f\u2009,.]*\d|\d)\s*(?P<u>байт\w*|bytes?|[KMGTКМГТ]i?[BБ]|[кмгт]?иб|[кмгт]б)?(?=[\s.,;:)]|$)",
    re.IGNORECASE)
RESOURCE_UNITS = {"": 1, "b": 1, "byte": 1, "bytes": 1, "байт": 1, "байта": 1, "байтов": 1,
                  "kb": 1024, "kib": 1024, "кб": 1024, "киб": 1024, "mb": 1024 ** 2, "mib": 1024 ** 2, "мб": 1024 ** 2,
                  "миб": 1024 ** 2, "gb": 1024 ** 3, "gib": 1024 ** 3, "гб": 1024 ** 3, "гиб": 1024 ** 3,
                  "tb": 1024 ** 4, "tib": 1024 ** 4, "тб": 1024 ** 4, "тиб": 1024 ** 4}
RESOURCE_ALIASES = {"root": ("корнев", "корень", "корня", "rootfs"), "archive": ("архив",), "disk": ("диск",),
                    "memory": ("памят", "ram"), "mem": ("памят", "ram"), "swap": ("своп",)}
RESOURCE_RECOVER_READINGS = 2
RESOURCE_RELEASE_LIMIT = 2


def resource_bytes(number: str, unit: str) -> float | None:
    """«10 735 837 184» + «байт» / «1,32» + «ГБ» -> bytes (binary units: df-style); None when unreadable."""
    raw = re.sub(r"[\s\u00a0\u202f\u2009]", "", str(number or "")).rstrip(".,")
    if raw.count(",") == 1 and "." not in raw:
        raw = raw.replace(",", ".")
    mult = RESOURCE_UNITS.get(str(unit or "").strip().lower().replace("ё", "е"))
    try:
        value = float(raw)
    except ValueError:
        return None
    return value * mult if mult is not None and math.isfinite(value) else None


def resource_hold_items(cfg: Config, state: State, t: dict) -> dict:
    """{item: need in bytes or None} of the measured [capacity] resources a shortage hold names; {} when the hold is not a
    measured shortage (no match, a question in it, capacity off, or no item named)."""
    text = collapse(t.get("blocker"))
    if not capacity_on(cfg) or not text or "?" in text or not RESOURCE_SHORT_RE.search(text):
        return {}
    rec = state.data.get("capacity") if isinstance(state.data.get("capacity"), dict) else {}
    items = rec.get("items") if isinstance(rec.get("items"), dict) else {}
    low = text.lower()
    named = [n for n, v in items.items() if isinstance(v, dict) and any(
        re.search(r"(?<![\w-])" + re.escape(w.lower()), low)
        for w in (n, *RESOURCE_ALIASES.get(n.lower(), ()), *(v.get("aliases") or [])) if w)]
    m = RESOURCE_NEED_RE.search(text)
    need = resource_bytes(m.group("n"), m.group("u") or "") if m else None
    return {n: need for n in named}


def resource_recovered(state: State, items: dict) -> bool:
    """Every named item is at or above its own minimum and the blocker's (in bytes, when its unit converts) in the last
    reading, and that reading has no error."""
    rec = state.data.get("capacity") if isinstance(state.data.get("capacity"), dict) else {}
    have = rec.get("items") if isinstance(rec.get("items"), dict) else {}
    if rec.get("error") or not items:
        return False
    for name, need in items.items():
        v = have.get(name)
        if not isinstance(v, dict) or v.get("free") is None or float(v["free"]) < float(v.get("min") or 0):
            return False
        if need is not None:
            free_b = resource_bytes(str(v["free"]), str(v.get("unit") or "").strip() or "?")
            if free_b is None or free_b < need:
                return False
    return True


def kaizen_replay_incidents(cfg: Config, state: State, since: datetime) -> list:
    """Past incidents since ``since`` from events.jsonl and state (read only): release exits whose effect is a stop
    before the switch or a rollback (per card of a train too), and cards with returns_total ≥ kaizen.returns_threshold
    returned since then. Newest first, keyed like live incidents."""
    found: dict = {}
    runs = state.data.get("runs") if isinstance(state.data.get("runs"), dict) else {}
    try:
        lines = state.events.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        lines = []
    for raw in lines:
        try:
            ev = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(ev, dict) or ev.get("kind") != "exit" or ev.get("role") != "release":
            continue
        at = parse_ts(ev.get("at"))
        if at is None or at < since:
            continue
        effect = str(ev.get("effect") or "")
        run = runs.get(str(ev.get("run_id") or "")) or {}
        cards = release_cards(run) if run else {}
        cards = cards or {str(ev.get("task_id") or ""): str(run.get("candidate") or "")}
        for tid, cand in cards.items():
            if not tid:
                continue
            if len(cards) == 1:
                kind = ("stopped" if effect.startswith(RELEASE_STOP_LABEL) else "rolled_back" if effect.startswith("откат") else "")
            else:
                kind = ("stopped" if f"{tid} {RELEASE_STOP_LABEL}" in effect else "rolled_back" if f"{tid} откат" in effect else "")
            if not kind:
                continue
            key = kaizen_key(kind, tid, cand)
            if key in found:
                continue  # like a live incident: the first stop of a card and candidate is the incident
            found[key] = {"key": key, "kind": kind, "task_id": tid, "candidate": cand, "run": str(ev.get("run_id") or ""),
                          "at": iso(at), "why": clip(collapse(effect), 400), "status": "pending", "tries": 0}
    threshold = int(cfg.kaizen["returns_threshold"])
    returns = state.data.get("returns") if isinstance(state.data.get("returns"), dict) else {}
    for tid, d in (state.data.get("dispatched") or {}).items():
        if not isinstance(d, dict):
            continue
        n = int(d.get("returns", 0) or 0)
        total = max(n, int(d.get("returns_total", n) or 0))
        if total < threshold:
            continue
        stamps = sorted(s for s in (parse_ts(v) for k, v in returns.items()
                                    if str(k).startswith(f"{tid}:") or f":{tid}:" in str(k)) if s is not None)
        recent = [s for s in stamps if s >= since]
        if not recent:
            continue
        # The incident time is when the series crossed the threshold (as live), not its last return: the window
        # then holds the returns that made the series.
        crossing = stamps[threshold - 1] if len(stamps) >= threshold else recent[0]
        at_inc = max(crossing, recent[0]) if crossing < since else crossing
        key = kaizen_key("returns", tid, crit=str(d.get("returns_crit") or ""))
        found[key] = {"key": key, "kind": "returns", "task_id": tid, "candidate": "", "crit": str(d.get("returns_crit") or ""),
                      "run": "", "at": iso(at_inc), "why": f"{total} возвратов, последний: {d.get('returned') or '?'}",
                      "returns": total, "recent": len(recent), "status": "pending", "tries": 0}
    newest = lambda x: -(parse_ts(x["at"]) or since).timestamp()  # noqa: E731
    rel = sorted((x for x in found.values() if x["kind"] != "returns"), key=newest)
    ret = sorted((x for x in found.values() if x["kind"] == "returns"),
                 key=lambda x: (-int(x.get("recent") or 0), newest(x)))  # the longest series since ``since`` first
    out = []
    for i in range(max(len(rel), len(ret))):  # interleaved: a run analyses both kinds of loss
        out += [x for x in (rel[i] if i < len(rel) else None, ret[i] if i < len(ret) else None) if x]
    return out


def kaizen_replay(cfg: Config, since_raw: str, dry_run: bool = False, brief_only: bool = False, limit: int | None = None) -> int:
    """Retrospective loss analysis: past incidents since ``since`` (kaizen_replay_incidents, at most KAIZEN_REPLAY_MAX
    with full evidence, the next KAIZEN_OVERVIEW_MAX one line each) go to one kaizen agent run in the foreground (at
    most kaizen.max_minutes). ``dry_run``: the agent runs, but no
    board write — the countermeasure cards are only printed. ``brief_only``: print the brief, start nothing. Never
    writes state.json (the running technologist owns it); dedupes cards against the board (kaizen_root, id, title)."""
    since = parse_ts(since_raw)
    if since is None:
        raise LeanError(f"--since: нужна дата ISO 8601, сейчас {since_raw!r}", 2)
    limit = KAIZEN_REPLAY_MAX if limit is None else limit
    if type(limit) is not int or not 1 <= limit <= KAIZEN_INCIDENTS_LIMIT:
        raise LeanError(f"--max: целое от 1 до {KAIZEN_INCIDENTS_LIMIT}, сейчас {limit!r}", 2)
    state = State(cfg.state_dir)  # read only: never saved here
    found = kaizen_replay_incidents(cfg, state, since)
    incs = found[:limit]
    if not incs:
        print(json.dumps({"incidents": [], "note": "с этой даты случаев нет"}, ensure_ascii=False, indent=1))
        return 0
    board = Board(cfg.url, cfg.actor)
    data = board.read()
    keys = [x["key"] for x in incs]
    overview = found[limit:limit + KAIZEN_OVERVIEW_MAX]  # the rest of the window, one line each: shared roots stay visible
    rel = kaizen_report_rel(cfg, keys)
    recurring = kaizen_recurring_fails(data, {str(x["task_id"]) for x in found}, since)
    brief = brief_kaizen(cfg, state, data, incs, rel, overview, recurring)
    if brief_only:
        print(brief)
        return 0
    stamp = now().strftime("%Y%m%d-%H%M%S")
    run_dir = cfg.state_dir / "runs" / f"kaizen-replay-{stamp}"
    run_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    brief_path, last_path, out_path = run_dir / "brief.md", run_dir / "last.md", run_dir / "stdout.log"
    brief_path.write_text(brief, encoding="utf-8")
    account = pick_account(cfg, state, "kaizen")
    argv, env = worker_argv(cfg, "kaizen", brief_path, last_path, run_dir)
    env["LEAN_ACCOUNT"] = account
    if argv[0] != "claude":
        env["CODEX_HOME"] = account
    started = now()
    try:
        with out_path.open("ab") as out, brief_path.open("rb") as stdin:
            proc = subprocess.run(argv, stdin=stdin, stdout=out, stderr=subprocess.STDOUT, cwd=str(cfg.root), env=env,
                                  timeout=float(cfg.kaizen["max_minutes"]) * 60)
        code = proc.returncode
    except subprocess.TimeoutExpired:
        code = None
    except OSError as error:
        raise LeanError(f"Не удалось запустить разбор потерь: {error}")
    report = cfg.root / rel
    try:
        ok = report.stat().st_size > 0 and datetime.fromtimestamp(report.stat().st_mtime, timezone.utc) >= started - timedelta(minutes=1)
    except OSError:
        ok = False
    items = kaizen_items(kaizen_answer(report if ok else None, run_dir), keys + [x["key"] for x in overview])
    if not items:
        raise LeanError(f"kaizen --replay: разбор не вернул блок JSON incidents (код {code}); отчёт {rel}, вывод — {out_path}")
    roots = (state.data.get("kaizen") or {}).get("roots") if isinstance(state.data.get("kaizen"), dict) else {}
    tasks = [t for t in data.get("tasks", []) if isinstance(t, dict) and t.get("id")]
    created, skipped, _ = kaizen_cards(cfg, roots if isinstance(roots, dict) else {}, board, tasks, kaizen_proposals(items),
                                       rel, write=not dry_run)
    print(json.dumps({
        "incidents": keys, "not_analysed": [k for k in keys if k not in items], "more": max(0, len(found) - len(incs)),
        "overview": len(overview), "overview_analysed": [k for k in items if k not in keys],
        "report": rel if ok else "", "dry_run": dry_run,
        "analysed": [{"key": k, "root": kaizen_root_key(x), "root_cause": clip(collapse(x.get("root_cause")), 300),
                      "loss": kaizen_loss_name(x.get("loss")) or collapse(x.get("loss")),
                      "loss_known": bool(kaizen_loss_name(x.get("loss"))),
                      "countermeasure_exists": (x.get("countermeasure") or {}).get("exists") is True if isinstance(x.get("countermeasure"), dict) else False,
                      "where": clip(collapse((x.get("countermeasure") or {}).get("where") if isinstance(x.get("countermeasure"), dict) else ""), 200)}
                     for k, x in items.items()],
        ("cards" if dry_run else "created"): [{"id": cid, **f} for cid, f in created], "skipped": skipped,
    }, ensure_ascii=False, indent=1))
    return 0


# ───────────────────────────── actions ───────────────────────────────

STATUS_ACTIONS = {"resource_release", "park", "unpark", "return", "normalize_status", "slice_revert", "gate", "dispatch", "redispatch", "probe_blocked", "reopen", "adopt_release", "fix_candidate", "release_exhausted", "fix_precheck", "fix_feed",
                  "rebuild_alone", "fix_news", "news_catchup", "close_kind", "close_passing", "strategy_hold"}
RELEASE_FIELDS = ("released_at", "release_evidence", "release_receipt", "release_not_before", "release_candidate", "released_candidate",
                  "rollback_check", "release_skip", *RELEASE_OUTCOME_FIELDS, *BASE_ADVANCE_FIELDS)


def clear_release_outcome(state: State, board: Any, t: dict) -> None:
    """Before a release run: empty the outcome fields an earlier run left (release_outcome, release_stop_reason), so the
    run's own outcome is never mistaken for a stale one (an identical repeat of a stop). A refused write keeps the
    fields; the start snapshot (rollback_seen) still tells a stale value from a fresh one."""
    stale = {k: "" for k in RELEASE_OUTCOME_FIELDS if str(t.get(k) or "").strip()}
    if not stale:
        return
    try:
        rec = board.write("task", t["id"], stale, t.get("version"))
    except LeanError as error:
        state.event("error", what="release-outcome-clear", task_id=t["id"], error=str(error))
        return
    t.update(stale)
    t["version"] = (rec.get("record") or {}).get("version", (t.get("version") or 0) + 1) if isinstance(rec, dict) else t.get("version")


def stale_release_fields(t: dict) -> dict:
    """Release proof and window fields of a card going back to work: emptied, so an old proof never releases a new
    version. Only fields the card carries (a foreign board keeps its schema)."""
    return {k: "" for k in RELEASE_FIELDS if str(t.get(k) or "").strip()}


BUDGET_LIMIT_PREFIX = "исчерпан лимит"   # run_budget: the daily cap (an andon for gate roles), not a cooldown
ACCOUNTS_PAUSED = "аккаунты на паузе"     # gate reason: every account is cooling down (an andon for gate roles)


def run_budget(state: State, role: str, failures_key: str, cooldown_minutes: float, per_day: int, now_: datetime) -> str | None:
    """Cooldown and daily cap shared by the one-off planner and decider: starts of ``role`` runs plus failed starts
    (state[failures_key]) within 24 h. None = a run may start."""
    runs = [r for r in state.data["runs"].values() if isinstance(r, dict) and r.get("role") == role]
    failures = state.data.get(failures_key) if isinstance(state.data.get(failures_key), list) else []
    starts = [s for s in [parse_ts(r.get("started_at")) for r in runs] + [parse_ts(f) for f in failures] if s is not None]
    cool_ends = max(starts) + timedelta(minutes=float(cooldown_minutes)) if starts else None
    window = sorted(s for s in starts if now_ - s < timedelta(hours=24))
    # The daily cap first: a cooldown after the last allowed start would hide the cap (and its andon) for minutes —
    # unless the cap frees itself before the running cooldown ends (back-to-back starts at the derived cap): then the
    # cooldown is the only wait, not an andon.
    if len(window) >= int(per_day):
        cap_frees = window[len(window) - int(per_day)] + timedelta(hours=24)
        if cool_ends is None or not (now_ < cool_ends and cap_frees <= cool_ends):
            return f"{BUDGET_LIMIT_PREFIX} {per_day} запусков за сутки"
    if cool_ends is not None and now_ < cool_ends:
        return f"пауза после запуска {local_hm(max(starts), now_)}"
    return None


def note_failed_start(state: State, failures_key: str) -> None:
    cutoff = now() - timedelta(hours=24)
    fails = [f for f in (state.data.get(failures_key) or []) if (parse_ts(f) or cutoff) > cutoff]
    state.data[failures_key] = fails + [iso()]
    state.save()


def base_advance_rebuild_due(cfg: Config, state: State, t: dict, cand: str) -> bool:
    """A refused base advance curable by a rebuild goes back to work once per card and candidate (state["returns"]
    base-advance-rebuild:<id>:<cand>), within the card's return budget (limits.max_returns per criterion version,
    returns_cap in total); a repeat holds for the owner."""
    if f"base-advance-rebuild:{t['id']}:{cand}" in state.data["returns"]:
        return False
    n, total, _ = card_returns(cfg, state, t)
    return n < int(cfg.limits["max_returns"]) and total < returns_cap(cfg)


def apply_base_advance(cfg: Config, state: State, board: Any, data: dict, a: Assessment, t: dict, act: dict,
                       base: dict) -> dict:
    """The base_advance action: the candidate must descend from the current production version, from every pending
    base advance (base["pending"]) and from the card's own base (git in cfg.root; what git cannot judge is trusted and
    recorded). Refused: recorded in state (no git re-run each tick), LeanError for the tick's report; a refusal a
    rebuild cures (the candidate lacks production or a pending advance, base_advance_rebuildable) returns the card to
    work once per card and candidate with the exact rebuild recipe (status open, next; counted as a return), a repeat or
    an exhausted return budget holds it for the owner. Accepted: base_advanced_at + base_advanced_from written once,
    mirrored in state, and the advance joins this tick's pending advances (later dispatches in the same tick include
    it). Returns the base to use."""
    tid, cand = t["id"], act["candidate"]
    recs = state.data.setdefault("base_advance", {})
    base = base or {}
    cur = str(base.get("version") or "")
    pending = [p for p in (base.get("pending") or []) if isinstance(p, dict)
               and not (p.get("task_id") == tid and same_version_key(p.get("candidate") or "") == same_version_key(cand))]
    prior = recs.get(tid) if isinstance(recs.get(tid), dict) and recs[tid].get("stamped") else None
    if prior is not None and same_version_key(prior.get("candidate") or "") != same_version_key(cand):
        # The card's earlier stamped advance is never overwritten silently: kept as its own record (pending until
        # production contains it), retired below only when an accepted candidate contains it.
        recs[f"{tid}@{prior.get('candidate')}"] = {**prior, "task_id": tid}
    ok, note = base_advance_check(cfg.root, cand, [("рабочую версию", cur), ("основу карточки", t.get("base"))],
                                  [(f"продвижение без выпуска {p['task_id']}", p["candidate"]) for p in pending])
    if not ok:
        recs[tid] = {"candidate": cand, "refused": note, "at": iso()}
        state.event("base_advance", task_id=tid, candidate=cand, refused=note)
        tail = ""
        if base_advance_rebuildable(note) and cfg.enforced("return"):
            recipe = rebuild_recipe({**base, "pending": pending})
            key = f"base-advance-rebuild:{tid}:{cand}"
            if base_advance_rebuild_due(cfg, state, t, cand):
                board.write("task", tid, {"status": "open", **stale_release_fields(t), "lean_note": clip(
                    f"Конвейер: основу без выпуска не продвигаю — {note}. Карточка возвращена на пересборку.", 320),
                    "next": clip(f"Пересобери изменение {recipe}; проверь, проведи пробы через ready и при выпуске снова "
                                 "отметь base_advance \"yes\" с base_advance_why.", 320)}, t["version"])
                count_return(cfg, state, t, {"retries": 0, "at": iso(), "returned": "base-advance-rebuild"})
                state.data["returns"][key] = iso()
                recs[tid]["rebuild"] = iso()
                tail = "; карточка возвращена на пересборку " + recipe
            else:
                why = "возврат на пересборку уже был" if key in state.data["returns"] else "возвратов не осталось"
                board.write("task", tid, {"status": "hold", "blocker_owner": "владелец", "due": iso(now() + timedelta(days=1)),
                                          "hold_resolution": "mixed", "blocker": clip(
                                              f"Конвейер: основу без выпуска не продвигаю — {note}; {why}.", 500),
                                          "next": clip(f"Решить: пересобрать {recipe} или закрыть без продвижения основы.", 320)},
                            t["version"])
                recs[tid]["hold"] = iso()
                tail = f"; {why} — удержание у владельца"
        state.save()
        raise LeanError(f"основу не продвигаю: {note}{tail}")
    stamp = iso()
    fields = {"base_advanced_at": stamp, "base_advanced_from": cur}
    board.write("task", tid, fields, t["version"])
    t.update(fields)
    recs[tid] = {"candidate": cand, "stamped": stamp, "from": cur, "check": note}
    state.event("base_advance", task_id=tid, candidate=cand, base_from=cur, check=note)
    # The card's earlier stamps the accepted candidate was just checked to contain (they were in ``pending``) are
    # superseded by it: retired with an event, never dropped silently.
    own = {same_version_key(p["candidate"]) for p in pending if p.get("task_id") == tid}
    for key, old in list(recs.items()):
        if key != tid and isinstance(old, dict) and str(old.get("task_id") or "") == str(tid) and old.get("stamped") \
                and not old.get("retired") and same_version_key(old.get("candidate") or "") in own:
            old.update({"retired": stamp, "superseded_by": cand})
            state.event("base_advance", task_id=tid, candidate=old.get("candidate"), retired="заменено", superseded_by=cand)
    pending = [p for p in pending if not (p.get("task_id") == tid and same_version_key(p["candidate"]) in own)]
    base = {**base, "pending": pending + [{"task_id": tid, "candidate": norm_candidate(cand), "at": stamp,
                                           "checked": "нет в рабочей версии"}]}
    state.data["base"] = base
    state.save()
    return base


def release_base_check(cfg: Config, state: State, board: Any, t: dict, cand: str, rel: dict, base: dict,
                       cause: str = "") -> str:
    """lean's own check before a release: the candidate lacks a pending base advance (git) or (``cause``) feed entries
    production published after it branched — returned for a rebuild on the base like exit 76 (base_rebuild_return),
    never shipped as the new base. Returns the effect text."""
    missing = [] if cause else missing_advances(cfg, cand, base)

    def put(fields: dict) -> None:
        rec = board.write("task", t["id"], fields, t.get("version"))
        t.update(fields)
        t["version"] = (rec.get("record") or {}).get("version", (t.get("version") or 0) + 1) if isinstance(rec, dict) else t.get("version")

    def hold(blocker: str, what: str) -> str:
        try:
            put({"status": "hold", "blocker": clip(blocker, 500), "blocker_owner": "владелец", "due": iso(now() + timedelta(days=1)),
                 "hold_resolution": "mixed", "next": clip(f"Решить: пересобрать {rebuild_recipe(base)} или выпустить иначе.", 320)})
            return ""
        except LeanError as error:
            state.event("error", what=what, task_id=t["id"], error=str(error))
            return f" · удержание не записано ({clip(error, 80)})"
    state.event("release_base_check", task_id=t["id"], candidate=cand, missing=[p["candidate"] for p in missing],
                **({"cause": cause} if cause else {}))
    return base_rebuild_return(cfg, state, t, cand, base, rel, put, hold, True, cause or (
        "проверка конвейера перед выпуском (git): нет " + ", ".join(f"{p['candidate']} ({p['task_id']})" for p in missing)))


def release_feed_check(cfg: Config, state: State, board: Any, tasks: list, t: dict, cand: str, base: dict,
                       rel: dict | None = None) -> str:
    """lean's own check right before a release (news.feed_path set): the candidate's feed must keep every entry the
    production base published (feed_guard). "" = may ship. A dropped or rewritten entry sends the card back to work
    once per card and candidate (the ready check's key, counted as a return), or holds it for the owner; an entry
    published after the candidate branched (stale) is a rebuild on the base (release_base_check, per base budget).
    The effect text is returned."""
    bver = str((base or {}).get("version") or "")
    res = feed_guard(cfg, state, tasks, t, cand, bver, "release")
    if not res.get("entries"):
        if not res.get("stale"):
            return ""
        lost = ", ".join(res["stale"][:FEED_GUARD_SHOW])
        return f"не выпущено: в ленте {cfg.news['feed_path']} кандидата {cand} нет записей, опубликованных после его основы ({lost}); " + \
            release_base_check(cfg, state, board, t, cand, rel if rel is not None else {}, base,
                               f"лента {cfg.news['feed_path']}: кандидат {cand} собран до публикации {lost}")
    key = f"feed-guard:{t['id']}:{cand}"
    lost = f"кандидат {cand} теряет опубликованные записи ленты {cfg.news['feed_path']} ({res['entries']})"
    if feed_guard_return_due(cfg, state, t, cand):
        board.write("task", t["id"], {"status": "open", **stale_release_fields(t), "lean_note": clip(
            f"Конвейер: перед выпуском — {lost}. Не выпускаю.", 320),
            "next": clip(f"Пересобери: {feed_guard_recipe(cfg, bver, res)}; верни карточку в ready.", 320)}, t["version"])
        count_return(cfg, state, t, {"retries": 0, "at": iso(), "returned": "feed-guard"})
        state.data["returns"][key] = iso()
        return f"не выпущено: {lost}; возврат исполнителю"
    why = "возврат уже был" if key in state.data["returns"] else "возвратов не осталось"
    board.write("task", t["id"], {"status": "hold", "blocker_owner": "владелец", "due": iso(now() + timedelta(days=1)),
                                  "hold_resolution": "mixed", "blocker": clip(f"Конвейер: перед выпуском — {lost}; {why}.", 500),
                                  "next": clip(f"Решить: {feed_guard_recipe(cfg, bver, res)} — или снять карточку.", 320)},
                t["version"])
    state.data["returns"][f"feed-guard-blocked:{t['id']}:{cand}"] = iso()
    return f"не выпущено: {lost}; {why} — удержание у владельца"


def apply(cfg: Config, state: State, board: Board, data: dict, a: Assessment) -> list[str]:
    done = []
    base = state.data.get("base") if isinstance(state.data.get("base"), dict) else {}
    by_id = {t["id"]: t for t in data.get("tasks", [])}
    touched: set = set()
    # Probe spawns go last: a card this tick holds, returns or otherwise moves (a status write below) gets no probe —
    # the spawn is judged on the tick's final view, after the tick's own writes.
    ordered = [x for x in a.actions if x["type"] != "probe"] + [x for x in a.actions if x["type"] == "probe"]
    for act in ordered:
        kind, tid = act["type"], act.get("task_id")
        t = by_id.get(tid or "")
        subject = tid or act.get("run_id") or ""
        label = f"{kind} {subject}: {act['why']}" if subject else f"{kind}: {act['why']}"
        if (kind in STATUS_ACTIONS or kind == "probe") and tid in touched:
            done.append("отложено до следующего такта · " + label)  # one status write per card per tick
            continue
        enforce = cfg.enforced({"dispatch": "dispatch", "redispatch": "dispatch", "probe": "probe", "return": "return", "slice_revert": "return", "beyond_card": "return",
                                "gate": "gate", "park": "park", "unpark": "park", "normalize_status": "return", "news": "news", "kill": "dispatch", "cancel": "probe",
                                "release_ok": "notes", "probe_blocked": "probe", "reopen": "park", "resource_release": "park", "fix_candidate": "return", "release_exhausted": "release", "fix_precheck": "return", "fix_feed": "return", "plan": "plan",
                                "release": "release", "adopt_release": "release", "decide": "decide",
                                "fix_news": "news", "news_catchup": "news", "news_link": "news", "close_kind": "close", "close_passing": "close",
                                "strategize": "strategy", "strategy_hold": "strategy", "base_advance": "release",
                                "rebuild_alone": "release", "prebuild_train": "release", "rnd": "rnd", "kaizen": "kaizen"}.get(kind, kind))
        if not enforce:
            done.append("наблюдение · " + label)
            continue
        if kind in STATUS_ACTIONS:
            touched.add(tid)
        try:
            if kind == "kill":
                kill_run(state, act["run_id"], act["why"])
            elif kind == "cancel":
                kill_run(state, act["run_id"], act["why"], event="cancel")
            elif kind == "park" and t:
                fields = {"deferred": "yes", "lean_note": clip("Отложено конвейером: " + act["why"] + ". Укажите blocker_owner и due, чтобы вернуть в удержание.", 320)}
                if cfg.adapter == "builtin":
                    fields["status"] = "open"  # the built-in board shows a separate column; a foreign board keeps its status
                rec = board.write("task", tid, fields, t["version"])
                state.data["parked"][tid] = (rec.get("record") or {}).get("version", t["version"] + 1)
            elif kind == "normalize_status" and t:
                board.write("task", tid, {"status": "open", "lean_note": clip(
                    f"Конвейер: статус «{clip(t.get('status') or 'пусто', 40)}» не из конвейера ({', '.join(sorted(KNOWN_STATUSES))}); "
                    "остаток нарезки переведён в open.", 320)}, t["version"])
            elif kind == "unpark" and t:
                board.write("task", tid, {"deferred": "", "lean_note": ""}, t["version"])
                state.data["parked"].pop(tid, None)
            elif kind == "return" and t:
                audit = next((e for e in data.get("entries", []) if e.get("id") == act["audit_id"]), {})
                sliceable = card_returns(cfg, state, t)[0] >= SLICE_AFTER_RETURNS
                board.write("task", tid, {"status": "in_progress",
                                          "blocker": clip(f"Возврат по {act['audit_id']}: {audit.get('result') or audit.get('body')}", 500),
                                          "next": slice_next(t, audit) if sliceable else
                                                  clip(f"Устранить: {audit.get('next') or 'см. аудит'}", 320),
                                          **stale_release_fields(t)}, t["version"])
                rec_ret = count_return(cfg, state, t, {"retries": 0, "at": iso(), "needs_retry": True, "returned": act["audit_id"]})
                judged_record(cfg, state, t, act["audit_id"], audit.get("updated_at"))  # the criterion this FAIL judged
                if sliceable:
                    rec_ret["slice"] = {"crit": strategy_crit(cfg, t), "at": iso(),
                                        "fields": {f: t.get(f) for f in cfg.raw["board"]["criterion_fields"]}}
                state.data["returns"][act["key"]] = iso()  # after the count: a legacy counter is judged on older stamps
                board.write("journal", f"lean-return-{tid}-{now().strftime('%m%d%H%M')}"[:96], {
                    "title": f"Возврат · {clip(t.get('title',''),60)}", "task_id": tid, "timing": iso()[:16],
                    "result": clip(f"Проба {act['audit_id']} дала FAIL. Карточка возвращена в работу.", 600),
                    "next": clip(audit.get("next") or "", 320), "evidence": list(audit.get("evidence") or [])[:5]})
            elif kind == "slice_revert" and t:
                board.write("task", tid, {**act["fields"], "lean_note": clip("Конвейер: " + act["why"] + ". Нарезка — "
                            "только вместе с карточкой-остатком sliced_from.", 320)}, t["version"])
                d_rec = state.data["dispatched"].get(tid)
                if isinstance(d_rec, dict) and isinstance(d_rec.get("slice"), dict):
                    d_rec["slice"]["reverted_at"] = iso()
                board.write("journal", f"lean-slice-revert-{tid}-{now().strftime('%m%d%H%M')}"[:96], {
                    "title": f"Критерий восстановлен · {clip(t.get('title',''),60)}", "task_id": tid, "timing": iso()[:16],
                    "result": clip(act["why"], 600), "next": "Сузить критерий можно только с карточкой-остатком sliced_from; первая строка "
                            "критерия — «НЕ ПРОВЕРЯТЬ здесь (карточка <id остатка>): …»."})
            elif kind == "gate" and t:
                board.write("task", tid, {"status": "ready", "lean_note": clip("Конвейер: выпуск без PASS проб. " + act["why"] + ". Статус возвращён в ready до прохождения проб.", 320),
                                          **stale_release_fields(t)}, t["version"])
                state.data["returns"][act["key"]] = iso()
            elif kind == "probe" and t and len(act.get("train") or []) > 1:
                by_tid = {x["id"]: x for x in data.get("tasks", []) if isinstance(x, dict) and x.get("id")}
                cards_tr = [by_tid[m] for m in act["train"] if m in by_tid]
                audit_ids = {x["id"]: probe_audit_id(act["probe"], x["id"], act["candidate"]) for x in cards_tr}
                brief = brief_probe_train(cfg, cards_tr, act["probe"], act["candidate"], audit_ids, act.get("recorded") or {},
                                          cfg.actor + "-probe")
                spawn(cfg, state, f"probe-{act['probe']}", t, brief, candidate=act["candidate"], audit_id=audit_ids[tid],
                      train_cards=list(audit_ids), audit_ids=audit_ids)
            elif kind == "probe" and t:
                audit_id = probe_audit_id(act["probe"], tid, act["candidate"])
                brief = brief_probe(cfg, t, act["probe"], act["candidate"], audit_id, cfg.actor + "-probe")
                spawn(cfg, state, f"probe-{act['probe']}", t, brief, candidate=act["candidate"], audit_id=audit_id)
            elif kind == "dispatch" and t:
                fields = {"status": "in_progress", "lean_note": "Конвейер выдал карточку исполнителю.", **stale_release_fields(t)}
                if not str(t.get("lead") or "").strip():
                    fields["lead"] = cfg.actor
                rec = board.write("task", tid, fields, t["version"])
                fresh_task = {**t, **fields, "version": (rec.get("record") or {}).get("version", t["version"] + 1)}
                prev_d = state.data["dispatched"].get(tid) if isinstance(state.data["dispatched"].get(tid), dict) else {}
                try:
                    spawn(cfg, state, "executor", fresh_task, brief_executor(cfg, fresh_task, cfg.actor + "-executor", base,
                                                                             prev_d.get("returned"), data.get("entries")),
                          env_extra=base_env(base), version_at=fresh_task.get("version"))
                except LeanError as error:
                    board.write("task", tid, {"status": "open", "lean_note": clip(f"Конвейер не смог запустить исполнителя: {error}", 320)},
                                fresh_task["version"])
                    raise
                state.data["dispatched"][tid] = {"returns": 0, **return_ledger(state, tid), "retries": 0, "at": iso()}
                state.save()
                if cfg.raw.get("board", {}).get("set_focus"):
                    try:
                        focus = data.get("focus") or {}
                        if focus.get("work_task_id") != tid:
                            board.upsert("focus", "release", {"work_task_id": tid, **({"title": clip(t.get("title", ""), 120)} if not focus.get("title") else {})})
                    except LeanError:
                        pass
            elif kind == "redispatch" and t:
                state.data["dispatched"][tid]["needs_retry"] = False
                spawn(cfg, state, "executor", t, brief_executor(cfg, t, cfg.actor + "-executor", base,
                                                               state.data["dispatched"][tid].get("returned"), data.get("entries")), env_extra=base_env(base),
                      version_at=t.get("version"))
                state.save()
            elif kind == "news" and t:
                spawn(cfg, state, "news", t, brief_news(cfg, t, cfg.actor + "-news"))
                state.data["news"][tid] = iso()
            elif kind == "probe_blocked" and t:
                board.write("task", tid, {"status": "hold", "blocker": clip(act.get("blocker") or ("Конвейер: " + act["why"] + ". Нужно решение: уточнить команду пробы, версию или снять карточку."), 500),
                                          "blocker_owner": "владелец", "due": iso(now() + timedelta(days=1)), "hold_resolution": "mixed"}, t["version"])
                state.data["returns"][act["key"]] = iso()
                if act.get("audit_id"):  # the return cap on a FAIL: remember the criterion it judged
                    judged_record(cfg, state, t, act["audit_id"], act.get("audit_at"))
            elif kind == "beyond_card" and t:
                rec_b = {"card": act["card"], "audit": act["audit_id"], "at": iso()}
                if board.task(act["card"]) is not None:  # create-only: an existing card (already in work) is never reset
                    rec_b["existing"] = True
                else:
                    board.write("task", act["card"], act["fields"], 0)
                store_b = state.data.get("beyond") if isinstance(state.data.get("beyond"), dict) else {}
                state.data["beyond"] = store_b
                store_b.setdefault(tid, {})[act["norm"]] = rec_b
                state.event("beyond_card", task_id=tid, card=act["card"], audit=act["audit_id"], existing=bool(rec_b.get("existing")))
                if not rec_b.get("existing"):
                    board.write("journal", f"lean-beyond-{act['card']}"[:96], {
                        "title": f"Вне критерия · {clip(t.get('title', ''), 60)}", "task_id": tid, "timing": iso()[:16],
                        "result": clip(f"Проба {act['audit_id']} нашла сценарий вне критерия карточки {tid}. Это не FAIL карточки: "
                                       f"заведена карточка {act['card']} (P1, после {tid}) «{act['fields']['title']}».", 600),
                        "next": clip(f"Критерий новой карточки: {act['fields']['criterion']}", 320)})
            elif kind == "release_exhausted" and t:
                board.write("task", tid, {"status": "hold", "blocker_owner": "владелец", "hold_resolution": "mixed",
                                          "due": iso(now() + timedelta(days=1)),
                                          "blocker": clip(f"Конвейер: {act['why']}. Решить: выпустить иначе, закрыть как «нечего выпускать» (done + release_skip) или вернуть в работу.", 500),
                                          "lean_note": act.get("note") or "Конвейер: выпуск не удался по лимиту попыток — вопрос владельцу."}, t["version"])
                state.data["returns"][act["key"]] = iso()
            elif kind == "fix_candidate" and t:
                board.write("task", tid, {"status": "open", "lean_note": "Конвейер: в поле candidate нужен один идентификатор результата (хеш или id квитанции, коммит документа) без подписей. Исправь поле и верни карточку в ready." if result_kind(cfg, t) else "Конвейер: в поле candidate нужна точная версия одним идентификатором (коммит, образ или «коммит/образ»), без подписей. Исправь поле и верни карточку в ready; повторная сборка не нужна, если версия уже есть.",
                                          **stale_release_fields(t)}, t["version"])
                state.data["returns"][act["key"]] = iso()
            elif kind == "fix_precheck" and t:
                board.write("task", tid, {"status": "open", "lean_note": clip(
                    f"Конвейер: нет допуска выпуска на версии {act['candidate']}. Запусти проверку допуска проекта "
                    f"({cfg.release['precheck_cmd']}) на этой версии, приложи квитанцию в evidence и запиши precheck_candidate "
                    "равным candidate; отказ — измени работу или hold с причиной контроллера. Затем верни карточку в ready.", 320),
                    **stale_release_fields(t)}, t["version"])
                state.data["returns"][act["key"]] = iso()
            elif kind == "fix_feed" and t:
                board.write("task", tid, {"status": "open", **stale_release_fields(t), "lean_note": clip(
                    f"Конвейер: кандидат {act['candidate']} теряет опубликованные записи ленты {cfg.news['feed_path']} "
                    f"({act['entries']}). Пробы и выпуск не запускаю.", 320),
                    "next": clip(f"Пересобери: {feed_guard_recipe(cfg, act.get('base') or '', {'entries': act['entries']})}; "
                                 "верни карточку в ready.", 320)}, t["version"])
                count_return(cfg, state, t, {"retries": 0, "at": iso(), "returned": "feed-guard"})
                state.data["returns"][act["key"]] = iso()
            elif kind == "rebuild_alone" and t:
                # A combined version no mate shares any more carries a mate's unverified change: rebuild only this card's
                # change on the production base (bounded per base by note_rebase, like the release preflight), then probes.
                bver = str((base or {}).get("version") or "")
                n = note_rebase(state, tid, rebase_key(bver, base_required(base)))
                mates = ", ".join(act.get("mates") or []) or "соседей"
                cap = int(cfg.release.get("news_per_release") or 0)
                if act.get("reason") == "news_limit" and n <= RELEASE_RECOMBINE_LIMIT:
                    board.write("task", tid, {"status": "open", **stale_release_fields(t), "lean_note": clip(
                        f"Конвейер: общая версия {act['candidate']} несёт больше новостей, чем допускает один выпуск "
                        f"(release.news_per_release = {cap}; с ней {mates}). Пересобери только своё изменение поверх рабочей версии "
                        f"{bver or '(найди её по процедуре проекта)'} и верни карточку в ready с новой candidate.", 320)}, t["version"])
                elif n > RELEASE_RECOMBINE_LIMIT:
                    board.write("task", tid, {"status": "hold", "blocker_owner": "владелец", "hold_resolution": "mixed",
                                              "due": iso(now() + timedelta(days=1)),
                                              "blocker": clip(f"Конвейер: общая версия {act['candidate']} несёт "
                                                              + (f"новостей больше release.news_per_release = {cap} (с ней {mates})"
                                                                 if act.get("reason") == "news_limit" else f"непроверенные изменения {mates}")
                                                              + f", а пересборка поверх рабочей версии {bver or '(неизвестна)'} уже была {n - 1} раз. "
                                                              "Решить: разделить изменения или выпустить иначе.", 500)}, t["version"])
                else:
                    board.write("task", tid, {"status": "open", **stale_release_fields(t), "lean_note": clip(
                        f"Конвейер: общая версия {act['candidate']} больше не общая — соседи ушли с неё, а их изменения {mates} в ней "
                        f"не проверены и не выпущены. Пересобери только своё изменение поверх рабочей версии {bver or '(найди её по процедуре проекта)'} "
                        "и верни карточку в ready с новой candidate.", 320)}, t["version"])
                state.data["returns"][act["key"]] = iso()
            elif kind == "fix_news" and t:
                how = ("запись новости в ленте в той же версии" if cfg.news["mode"] == "in_release" else "текст новости")
                board.write("task", tid, {"status": "open", "lean_note": clip(
                    f"Конвейер: новость — часть готовности. Добавь {how} и поля news_title, news_path, news_text — или news_skip "
                    "с причиной, если изменение не видно пользователям. Затем верни карточку в ready.", 320),
                    **stale_release_fields(t)}, t["version"])
                state.data["returns"][act["key"]] = iso()
            elif kind == "news_catchup" and t:
                nid = news_card_id(tid)
                rec = {"card": nid, "at": iso()}
                if board.task(nid) is not None:  # create-only: an existing news card (already in work) is never reset
                    rec["existing"] = True
                    state.event("news_catchup", task_id=tid, card=nid, existing=True)
                else:
                    board.write("task", nid, news_catchup_fields(cfg, t), 0)
                state.data["news_catchup"][tid] = rec
            elif kind == "news_link" and t:
                src = next((x for x in data.get("tasks", []) if x.get("id") == act["source"]), {})
                at = str(src.get("news_published_at") or src.get("released_at") or "").strip() or iso()
                fields = {"news_published_at": at, "news": clip(f"published {at[:16]} ({act['source']})", 120)}
                if str(src.get("news_url") or "").strip():
                    fields["news_url"] = str(src["news_url"])
                if str(src.get("news_title") or "").strip() and not str(t.get("news_title") or "").strip():
                    fields["news_title"] = clip(src["news_title"], NEWS_TITLE_CHARS)
                board.write("task", tid, fields, t["version"])
                state.data["news_catchup"].setdefault(tid, {"card": act["source"]})["linked"] = iso()
            elif kind == "base_advance" and t:
                touched.add(tid)  # a refusal may return or hold the card: one status write per card per tick
                base = apply_base_advance(cfg, state, board, data, a, t, act, base)
            elif kind == "resource_release" and t:
                names_r = ", ".join(act.get("items") or [])
                fields = {"status": act["to"], "blocker": "", "next": clip(
                    f"Повторить: нехватка {names_r} прошла (замер конвейера выше минимума {RESOURCE_RECOVER_READINGS} раза подряд)"
                    + (f", выпуск {act['candidate']} снова в очереди." if act["to"] == "ready" else "; продолжить работу по критерию."), 320),
                          "lean_note": clip(f"Конвейер: удержание из-за нехватки ресурса {names_r} снято — ресурс восстановлен "
                                            f"по замеру [capacity] {RESOURCE_RECOVER_READINGS} раза подряд; карточка возвращена в "
                                            f"{act['to']} без владельца.", 320)}
                fields.update({k: "" for k in ("hold_resolution", "escalated_to_owner") if str(t.get(k) or "").strip()})
                fields.update({k: "" for k in RELEASE_OUTCOME_FIELDS if str(t.get(k) or "").strip()} if act["to"] == "ready"
                              else stale_release_fields(t))
                board.write("task", tid, fields, t["version"])
                rk = f"{tid}:{act.get('candidate') or ''}"
                rr = state.data.setdefault("resource_released", {})
                rr[rk] = int(rr.get(rk, 0) or 0) + 1
                (state.data.get("resource_holds") or {}).pop(tid, None)
            elif kind == "reopen" and t:
                board.write("task", tid, {"status": "open", "hold_resolution": "", "lean_note": "Конвейер: удержание на исполнителе возвращено в очередь как незавершённая работа.",
                                          **stale_release_fields(t)}, t["version"])
                state.data["returns"][act["key"]] = iso()
            elif kind == "plan":
                actor = cfg.actor + "-planner"
                try:
                    try:
                        brief = brief_planner(cfg, data, a, actor, low=bool(act.get("low")))
                    except Exception as error:  # noqa: BLE001 - an odd card must not abort the tick before the notes
                        raise LeanError(f"бриф планировщика не собран: {type(error).__name__}: {error}")
                    run_id = spawn(cfg, state, "planner", {"id": "plan"}, brief, task_id="", proposed_by=actor)
                except LeanError:
                    note_failed_start(state, "plan_failures")  # counts like a run for the cooldown and the daily cap
                    raise
                # Card versions as the tick read them, before the worker started: reap() finds new and changed cards.
                before = {t["id"]: t.get("version") for t in data.get("tasks", []) if isinstance(t, dict) and t.get("id")}
                try:  # reap() compares against this snapshot; without it the effect says so instead of guessing
                    (Path(state.data["runs"][run_id]["dir"]) / "before_ids.json").write_text(json.dumps(before), encoding="utf-8")
                except OSError as error:
                    state.event("error", what="plan-snapshot", error=str(error))
                state.save()
            elif kind == "release_ok":
                pass
            elif kind == "strategize":
                cards = [by_id[x] for x in act.get("task_ids") or [] if x in by_id]
                rels = [(by_id[c["task_id"]], c["candidate"]) for c in act.get("releases") or [] if c["task_id"] in by_id]
                try:
                    try:
                        brief = brief_strategist(cfg, strategy_doc(cfg), cards, rels, base)
                    except Exception as error:  # noqa: BLE001 - an odd card must not abort the tick before the notes
                        raise LeanError(f"бриф стратега не собран: {type(error).__name__}: {error}")
                    spawn(cfg, state, "strategist", {"id": "strategy"}, brief, task_id="", actor=cfg.actor + "-strategist",
                          batch={x["id"]: strategy_crit(cfg, x) for x in cards},
                          releases={x["id"]: {"candidate": c, "fp": strategy_release_fp(cfg, x)} for x, c in rels})
                except LeanError:
                    note_failed_start(state, "strategy_failures")  # counts like a run for the cooldown and the daily cap
                    raise
                state.save()
            elif kind == "strategy_hold" and t:
                board.write("task", tid, act["fields"], t["version"])
                state.data["returns"][act["key"]] = iso()
            elif kind == "close_kind" and t:
                kind_label = WORK_KIND_LABEL.get(act.get("kind"), "проверка")
                board.write("task", tid, {"status": "done", "result_verified_by": act.get("audit_id") or "",
                                          "result_verified_at": iso(), "lean_note": clip(
                                              f"Конвейер: {kind_label} — независимая проверка результата {act['candidate']} PASS "
                                              f"({act.get('audit_id') or 'аудит'}); карточка закрыта как готово, выпуск и новость "
                                              "не нужны.", 320)}, t["version"])
            elif kind == "close_passing" and t:
                board.write("task", tid, {"status": "done", "release_skip": ALREADY_PASSING_SKIP, "blocker": "", "lean_note": clip(
                    f"Конвейер: {act['why']}. Карточка закрыта как готово без выпуска и без владельца.", 320)}, t["version"])
                state.data["returns"][act["key"]] = iso()
                board.write("journal", f"lean-passing-{tid}-{now().strftime('%m%d%H%M')}"[:96], {
                    "title": f"Уже выполняется · {clip(t.get('title',''),60)}", "task_id": tid, "timing": iso()[:16],
                    "result": clip(f"{ALREADY_PASSING_SKIP}: {act['why']}. Результат исполнителя: {collapse(t.get('result'))}", 600),
                    "next": "Нужна правка, а не проверка — откройте новую карточку change с воспроизводимым дефектом.",
                    "evidence": (list(t.get("evidence")) if isinstance(t.get("evidence"), list) else [str(t.get("evidence"))])[:5]})
            elif kind == "prebuild_train" and t:
                for c in act.get("cards") or []:
                    touched.add(c["task_id"])
                label += " · " + prebuild_train(cfg, state, board, by_id, act, base)
            elif kind == "release" and t and act.get("cards"):
                # A release train: one run for every card of the batch, keyed by the first; each card's record counts.
                cards = [c for c in act["cards"] if c["task_id"] in by_id]
                lacking = [c for c in cards if missing_advances(cfg, c["candidate"], base)]
                if lacking:  # a version without a pending advance never ships: those cards rebuild, the train waits
                    notes = []
                    for c in lacking:
                        touched.add(c["task_id"])
                        notes.append(f"{c['task_id']}: " + release_base_check(cfg, state, board, by_id[c["task_id"]], c["candidate"],
                                                                               state.data["releases"].setdefault(c["key"], {}), base))
                    done.append("сделано · " + label + " → поезд не запущен: " + "; ".join(notes))
                    state.save()
                    continue
                if cfg.news.get("feed_path"):  # a version that drops a published feed entry never ships: the train waits
                    notes = [f"{c['task_id']}: {x}" for c in cards
                             for x in [release_feed_check(cfg, state, board, data.get("tasks", []), by_id[c["task_id"]], c["candidate"], base,
                                                state.data["releases"].setdefault(c["key"], {}))] if x]
                    if notes:
                        touched.update(c["task_id"] for c in cards)
                        done.append("сделано · " + label + " → поезд не запущен: " + "; ".join(notes))
                        state.save()
                        continue
                rels = [state.data["releases"].setdefault(c["key"], {}) for c in cards]
                try:
                    if len(cards) != len(act["cards"]):
                        raise LeanError("карточка пачки исчезла с доски до запуска выпуска")
                    for c in cards:
                        clear_release_outcome(state, board, by_id[c["task_id"]])
                    try:
                        brief = brief_release_batch(cfg, [(by_id[c["task_id"]], c["candidate"]) for c in cards], a.probes_by_task,
                                                    cfg.actor + "-release", base)
                    except Exception as error:  # noqa: BLE001 - an odd card must not abort the tick before the notes
                        raise LeanError(f"бриф выпуска пачки не собран: {type(error).__name__}: {error}")
                    spawn(cfg, state, "release", t, brief, candidate=act["candidate"], mode="executor", version_at=t.get("version"),
                          env_extra=base_env(base), pending=list(base.get("pending") or []),
                          base=str(base.get("version") or ""), cards=[{"task_id": c["task_id"], "candidate": c["candidate"], "version": by_id[c["task_id"]].get("version")}
                                 for c in cards])
                except LeanError:
                    for rel in rels:
                        rel["failures"] = int(rel.get("failures", 0)) + 1
                        rel["exhausted"] = rel["failures"] > int(cfg.limits["executor_retries"])
                    state.save()
                    raise
                for c, rel in zip(cards, rels):
                    rel.update({"attempts": int(rel.get("attempts", 0)) + 1, "last": iso(),
                                "rollback_seen": rollback_seen(by_id[c["task_id"]])})
                state.save()
            elif kind == "release" and t:
                cand = act["candidate"]
                rel = state.data["releases"].setdefault(act["key"], {})
                if missing_advances(cfg, cand, base):  # like a candidate without the base: an executor rebuilds, never shipped
                    touched.add(tid)
                    done.append("сделано · " + label + " → " + release_base_check(cfg, state, board, t, cand, rel, base))
                    state.save()
                    continue
                feed_note = release_feed_check(cfg, state, board, data.get("tasks", []), t, cand, base, rel) if cfg.news.get("feed_path") else ""
                if feed_note:
                    touched.add(tid)
                    done.append("сделано · " + label + " → " + feed_note)
                    state.save()
                    continue
                try:
                    if cfg.release["mode"] == "cmd":
                        spawn(cfg, state, "release", t, brief_release_cmd(cfg, t, cand, base), candidate=cand, mode="cmd",
                              version_at=t.get("version"), base=str(base.get("version") or ""), pending=list(base.get("pending") or []),
                              env_extra={"LEAN_TASK_ID": tid, "LEAN_CANDIDATE": cand, **base_env(base)})
                    else:
                        clear_release_outcome(state, board, t)
                        try:
                            brief = brief_release(cfg, t, cand, cfg.actor + "-release", base)
                        except Exception as error:  # noqa: BLE001 - an odd card must not abort the tick before the notes
                            raise LeanError(f"бриф выпуска не собран: {type(error).__name__}: {error}")
                        spawn(cfg, state, "release", t, brief, candidate=cand, mode="executor", version_at=t.get("version"),
                              base=str(base.get("version") or ""), pending=list(base.get("pending") or []), env_extra=base_env(base))
                except LeanError:
                    rel["failures"] = int(rel.get("failures", 0)) + 1  # bounded: past executor_retries the owner decides
                    rel["exhausted"] = rel["failures"] > int(cfg.limits["executor_retries"])
                    state.save()
                    raise
                rel.update({"attempts": int(rel.get("attempts", 0)) + 1, "last": iso(), "rollback_seen": rollback_seen(t)})
                state.save()
            elif kind == "adopt_release" and t:
                at = parse_ts(str(t.get("released_at") or "").strip())
                fields = {"status": "released", "release_candidate": act["candidate"],
                          "lean_note": clip(f"Конвейер: выпуск {act['candidate']} уже подтверждён полями карточки ({act['proof']}); "
                                            "статус переведён в released" + ("" if at else ", released_at — время перевода"), 320)}
                if at is None:
                    fields["released_at"] = iso()
                state.data["releases"].setdefault(act["key"], {})["adopted"] = iso()  # once, even if the write is refused
                board.write("task", tid, fields, t["version"])
            elif kind == "rnd":
                study = act["study"]
                charter = rnd_charter(cfg)
                rel = rnd_report_rel(cfg, study)
                try:
                    try:
                        brief = brief_rnd(cfg, charter, study, rel, state, data)
                    except Exception as error:  # noqa: BLE001 - an odd charter must not abort the tick before the notes
                        raise LeanError(f"бриф R&D не собран: {type(error).__name__}: {error}")
                    run_id = spawn(cfg, state, "rnd", {"id": study["key"]}, brief, task_id="", study=study["key"],
                                   study_title=clip(study["title"], 80), report=rel, actor=rnd_actor(cfg))
                except LeanError:
                    note_failed_start(state, "rnd_failures")  # counts like a run for the cooldown and the daily cap
                    raise
                before = {t["id"]: t.get("version") for t in data.get("tasks", []) if isinstance(t, dict) and t.get("id")}
                try:  # rnd_foreign() finds the cards the worker wrote itself against this snapshot
                    (Path(state.data["runs"][run_id]["dir"]) / "before_ids.json").write_text(json.dumps(before), encoding="utf-8")
                except OSError as error:
                    state.event("error", what="rnd-snapshot", error=str(error))
                rec = rnd_state(state)["studies"].setdefault(study["key"], {})
                rec.update({"title": study["title"], "n": study.get("n"), "source": study.get("source") or "charter",
                            "text": clip(study.get("text") or "", RND_STUDY_CHARS), "status": "running", "run": run_id,
                            "report": rel, "started_at": iso()})
                rec.setdefault("tries", 0)
                if study.get("requested_by"):
                    rec["requested_by"] = study["requested_by"]
                state.save()
            elif kind == "kaizen":
                ks = kaizen_state(state)
                keys = [k for k in act["incidents"] if isinstance(ks["incidents"].get(k), dict)]
                incs = [dict(ks["incidents"][k], key=k) for k in keys]
                rel = kaizen_report_rel(cfg, keys)
                try:
                    try:
                        brief = brief_kaizen(cfg, state, data, incs, rel)
                    except Exception as error:  # noqa: BLE001 - an odd record must not abort the tick before the notes
                        raise LeanError(f"бриф разбора потерь не собран: {type(error).__name__}: {error}")
                    run_id = spawn(cfg, state, "kaizen", {"id": slug(keys[0]) if keys else "batch"}, brief, task_id="",
                                   incidents=keys, report=rel, actor=kaizen_actor(cfg))
                except LeanError:
                    note_failed_start(state, "kaizen_failures")  # counts like a run for the cooldown and the daily cap
                    raise
                for k in keys:
                    ks["incidents"][k].update({"status": "running", "analysis_run": run_id, "report": rel})
                state.save()
            elif kind == "decide":
                actor = cfg.actor + "-decider"
                cards = [by_id[x] for x in act["task_ids"] if x in by_id]
                try:
                    try:
                        brief = brief_decider(cfg, cards, {q["task_id"]: q for q in a.asks}, actor)
                    except Exception as error:  # noqa: BLE001 - an odd card must not abort the tick before the notes
                        raise LeanError(f"бриф агента решений не собран: {type(error).__name__}: {error}")
                    run_id = spawn(cfg, state, "decider", {"id": "decide"}, brief, task_id="", actor=actor,
                                   batch={t_["id"]: t_.get("version") for t_ in cards})
                except LeanError:
                    note_failed_start(state, "decide_failures")
                    raise
                before = {x["id"]: x.get("version") for x in data.get("tasks", []) if isinstance(x, dict) and x.get("id")}
                try:
                    (Path(state.data["runs"][run_id]["dir"]) / "before_ids.json").write_text(json.dumps(before), encoding="utf-8")
                except OSError as error:
                    state.event("error", what="decide-snapshot", error=str(error))
                state.save()
            done.append("сделано · " + label)
        except LeanError as error:
            state.event("error", what=kind, task_id=tid, error=str(error))
            done.append("ошибка · " + label + " → " + str(error))
    return done


def fetch_page(url: str) -> str:
    """The text of the live feed page (news.verify_url), at most 4 MB. Raises on any failure (callers catch broadly)."""
    req = Request(url, headers={"User-Agent": "claude-booster-lean-news-check", "Accept": "text/html,application/json,*/*"})
    with urlopen(req, timeout=NEWS_VERIFY_TIMEOUT) as resp:
        return resp.read(4 * 1024 * 1024).decode("utf-8", "replace")


def news_norm(text: Any) -> str:
    return re.sub(r"\s+", " ", html.unescape(str(text or ""))).strip().casefold()


def news_visible(title: Any, page: str | None) -> bool:
    """The page shows the news: its title's first 30 characters, case- and whitespace-insensitive (HTML entities decoded)."""
    key = news_norm(title)[:30]
    return bool(key) and page is not None and key in news_norm(page)


def publish_news_draft(cfg: Config, state: State, board: Board, data: dict) -> None:
    """Legacy news.mode = "draft": publish a released card's draft once with news.publish_cmd. Never raises."""
    cmd = cfg.news.get("publish_cmd")
    if not cmd:
        return
    for t in data.get("tasks", []):
        draft = t.get("news_draft")
        if t.get("status") != "released" or not draft or t.get("news"):
            continue
        path = (cfg.root / draft)
        if not path.is_file():
            continue
        env = {**os.environ, "LEAN_TASK_ID": t["id"], "LEAN_TASK_IDS": t["id"], "LEAN_NEWS_DRAFT": str(path),
               "LEAN_NEWS_FILES": str(path), "LEAN_CANDIDATE": str(t.get("candidate", ""))}
        rc, out, error = run_shell(cmd, cfg.root, env, NEWS_PUBLISH_TIMEOUT)
        ok = rc == 0
        verify = cfg.news.get("verify_url")
        if ok and verify:
            try:
                lines = path.read_text(encoding="utf-8").splitlines()
                ok = news_visible(lines[0].lstrip("# ").strip()[:60] if lines else "", fetch_page(verify))
            except Exception:  # noqa: BLE001 - an unreadable feed is a failed check, never a crashed tick
                ok = False
        try:
            board.write("task", t["id"], {"news": ("published " if ok else "publish-failed ") + iso()[:16]}, t["version"])
        except LeanError as err:
            state.event("error", what="news-mark", error=str(err))
        state.event("news", task_id=t["id"], ok=ok, rc=rc, tail=clip(out[-200:] + error, 300))


def publish_news(cfg: Config, state: State, board: Board, data: dict, a: Assessment | None = None) -> None:
    """Lean's own publish step for released cards whose news is due (Assessment.news_due: news_title, no
    news_published_at, news.publish_cmd or news.verify_url set). At most one publish_cmd call per tick for every due
    card together (a release train publishes once: LEAN_TASK_IDS, LEAN_NEWS_FILES), then one fetch of verify_url.
    A card is published when the command exited 0 (once: a later retry only re-verifies, so a post is never repeated)
    and the page shows its title. Failures (timeout, start error, non-zero exit, unreadable feed, title absent) count in
    state["news_publish"][id] = {tries, last_error, at, fp, cfg}; retries back off 1, 5, 15 min; at news.verify_tries the
    card is exhausted (violation in assess, news "publish-failed …") until its news (news_fp) or the publish setup
    (news_publish_digest) changes — then a fresh round re-verifies, and re-posts only what was never sent. With
    verify_url a title already visible wins over a command error (a batch that posted some cards and then failed never
    re-posts them), and a retry checks the page before calling the command again. Without verify_url the command must
    be all-or-nothing or idempotent per LEAN_TASK_IDS. Success writes news_published_at, news_url, news "published …";
    a catch-up news card still in ready (news_only_card) is closed as done. Never raises out of tick."""
    if not cfg.enforced("news") or not cfg.news.get("enabled"):
        return
    if cfg.news.get("mode") == "draft":
        publish_news_draft(cfg, state, board, data)
        return
    if a is None or not a.news_due:
        return
    by_id = {t.get("id"): t for t in data.get("tasks", []) if isinstance(t, dict)}
    pubs = state.data.setdefault("news_publish", {})
    cmd, verify = str(cfg.news.get("publish_cmd") or ""), str(cfg.news.get("verify_url") or "")
    digest = news_publish_digest(cfg)
    now_ = now()
    due = []
    for tid in a.news_due:
        t = by_id.get(tid)
        if t is None:
            continue
        p = pubs.get(tid) if isinstance(pubs.get(tid), dict) else {}
        if p.get("exhausted"):
            if news_exhausted(cfg, p, t):
                continue
            p = {k: p[k] for k in ("sent",) if p.get(k)}  # news or setup changed: fresh round; a sent post stays sent
        tries = int(p.get("tries", 0))
        if tries and not p.get("published"):
            wait = NEWS_BACKOFF_MINUTES[min(tries, len(NEWS_BACKOFF_MINUTES)) - 1]
            last = parse_ts(p.get("at"))
            if last is not None and now_ < last + timedelta(minutes=wait):
                continue
        due.append((t, p))
    if not due:
        return
    page, page_error = None, ""

    def read_feed() -> None:
        nonlocal page, page_error
        page, page_error = None, ""
        try:
            page = fetch_page(verify)
        except Exception as error:  # noqa: BLE001 - http.client errors are not OSError; the tick must go on
            page_error = f"лента {clip(verify, 60)} не читается: {type(error).__name__}: {clip(error, 80)}"

    if verify and cmd and any(int(p.get("tries", 0)) and not p.get("sent") for _, p in due):
        read_feed()  # a retry: what an earlier failed batch did post is visible and is not posted again
        for t, p in due:
            if not p.get("sent") and news_visible(t.get("news_title"), page):
                p["sent"] = iso()
    run = [(t, p) for t, p in due if cmd and not p.get("sent") and not p.get("published")]
    cmd_error = ""
    if run:
        files = [str(cfg.root / str(t["news_path"])) if str(t.get("news_path") or "").strip() else "" for t, _ in run]
        ids = [t["id"] for t, _ in run]
        env = {**os.environ, "LEAN_TASK_ID": ids[0], "LEAN_TASK_IDS": " ".join(ids), "LEAN_NEWS_DRAFT": files[0],
               "LEAN_NEWS_FILES": "\n".join(files), "LEAN_CANDIDATE": str(run[0][0].get("release_candidate") or run[0][0].get("candidate") or "")}
        rc, out, cmd_error = run_shell(cmd, cfg.root, env, NEWS_PUBLISH_TIMEOUT)
        if rc != 0 and not cmd_error:
            cmd_error = f"код {rc}"
        state.event("news", task_ids=ids, rc=rc, error=cmd_error, tail=clip(collapse(out[-300:]), 200))
        if not cmd_error:
            for _, p in run:
                p["sent"] = iso()
    if verify and (run or page is None) and any(not p.get("published") for _, p in due):
        read_feed()
    ran = {t["id"] for t, _ in run}
    for t, p in due:
        tid = t["id"]
        error = ""
        if not p.get("published"):
            if tid in ran and cmd_error and verify and news_visible(t.get("news_title"), page):
                p["sent"] = iso()  # the command failed after posting this card: visible on the feed, never re-posted
            elif tid in ran and cmd_error:
                error = f"команда публикации: {cmd_error}"
            elif cmd and not p.get("sent"):
                error = "команда публикации не запускалась"
            elif verify:
                error = page_error or ("" if news_visible(t.get("news_title"), page) else
                                       f"в ленте нет «{clip(t.get('news_title'), 40)}»")
        if error:
            p.update({"tries": int(p.get("tries", 0)) + 1, "last_error": clip(error, 200), "at": iso(),
                      "fp": news_fp(cfg, t), "cfg": digest})
            pubs[tid] = p
            if p["tries"] >= int(cfg.news["verify_tries"]):
                p["exhausted"] = True
                state.event("news", task_id=tid, ok=False, exhausted=True, error=p["last_error"])
                try:
                    board.write("task", tid, {"news": clip(f"publish-failed {iso()[:16]}: {p['last_error']}", 300)}, t.get("version"))
                except LeanError as err:
                    state.event("error", what="news-mark", task_id=tid, error=str(err))
            continue
        p["published"] = p.get("published") or iso()
        pubs[tid] = p
        fields = {"news_published_at": p["published"], "news": f"published {p['published'][:16]}"}
        if verify:
            fields["news_url"] = verify
        if t.get("status") == "ready" and news_only_card(cfg, t):
            fields["status"] = "done"  # a catch-up news card: publishing it is its whole release
        try:
            board.write("task", tid, fields, t.get("version"))
            pubs[tid] = {"done": p["published"]}
            state.event("news", task_id=tid, ok=True)
        except LeanError as err:
            state.event("error", what="news-published-mark", task_id=tid, error=str(err))  # retried next tick, not re-published


# ───────────────────────────── notes ─────────────────────────────────

def news_line(cfg: Config, a: Assessment) -> str:
    """Status line of news as part of done ("" in draft or when news is off)."""
    if not news_on(cfg):
        return ""
    m = a.metrics
    skips = f"{m.get('news_skips_24h', 0)} news_skip за 24ч"
    if m.get("news_skips_24h", 0) > int(cfg.news["skip_limit"]):
        skips = f"⚠ {skips} (лимит {cfg.news['skip_limit']})"
    return (f"новости ({cfg.news['mode']}): {m.get('news_missing', 0)} без новости, {m.get('news_publishing', 0)} в публикации, {skips}")


def base_status(base: Any) -> str:
    base = base if isinstance(base, dict) else {}
    if not base.get("version"):
        extra = pending_status_text(base)
        return ("основа: неизвестна" + (f" (release.base_cmd: {clip(base['error'], 60)})" if base.get("error") else "")
                + (f"; ожидают в production: {extra}" if extra else ""))
    extra = pending_status_text(base)
    return (f"основа: {base['version']} ({base.get('source') or 'доска'})" + (" · base_cmd не сработала" if base.get("error") else "")
            + (f"; ожидают в production: {extra}" if extra else ""))


def standing_lines(cfg: Config, a: Assessment, state: State | None = None) -> list[str]:
    """Standing facts shown every tick (release_ok itself is an action only once): cards waiting for the owner's
    release decision, planner proposals in their grace window, the planner's state when it is enabled, news as part
    of done, the production base; shared resources first when [[resources]] are configured."""
    out = []
    now_ = now()
    if cfg.resources:
        try:
            line = resource_line(resource_views(cfg, state), now_)
        except Exception as error:  # noqa: BLE001 - a display line never stops the notes
            line = f"Ресурсы: нет данных ({type(error).__name__})"
        if line:
            out.append(line)
    if a.awaiting and cfg.release["mode"] == "owner":
        out.append("Ждут вашего решения о выпуске: " + "; ".join(
            f"{x['task_id']} ({x['candidate']}) " + (x["strategy"] if x.get("strategy") else f"с {x['since_hm']}, {fmt_minutes(x['minutes'])}")
            for x in a.awaiting))
    elif a.awaiting:
        def where(x: dict) -> str:
            if x.get("live"):
                return "выпускается" + (" пачкой " + ", ".join(x["batch"]) if x.get("batch") else "")
            if x.get("not_before"):
                return f"отложено до {local_hm(parse_ts(x['not_before']), now_)}"
            if x.get("reprobe"):
                return "ждёт перепроверки общей версии у " + ", ".join(x["reprobe"])
            if x.get("strategy"):
                return x["strategy"]
            return f"ждёт слота с {x['since_hm']}" if x.get("slot") else f"проверено с {x['since_hm']}"
        out.append(f"Выпуск конвейером ({'исполнитель' if cfg.release['mode'] == 'executor' else 'команда'}): "
                   + "; ".join(f"{x['task_id']} ({x['candidate']}) {where(x)}" for x in a.awaiting))
    if a.metrics.get("closed_by_kind_24h"):
        by = a.metrics.get("closed_by_kind_24h_by") or {}
        out.append(f"Готово без выпуска по виду работы за 24 ч: {a.metrics['closed_by_kind_24h']} ("
                   + ", ".join(f"{WORK_KIND_LABEL.get(k, k)} {n}" for k, n in sorted(by.items())) + ") — "
                   + ", ".join(a.metrics.get("closed_by_kind_ids") or []))
    if a.metrics.get("closed_no_release_24h"):
        out.append(f"Закрыто без выпуска за 24 ч (нечего выпускать): {a.metrics['closed_no_release_24h']} — "
                   + ", ".join(a.metrics.get("closed_no_release_ids") or []))
    if cfg.decider.get("enabled"):
        out.append(f"Решения владельца: {a.metrics.get('decider')} · вопросов владельцу {a.metrics.get('owner_asks', 0)}"
                   + (f", эскалировано {a.metrics.get('escalated')}" if a.metrics.get("escalated") else ""))
    for x in a.proposed:
        out.append(f"предложено: {x['task_id']} стартует в {x['starts']}")
    for tid, deps in (a.metrics.get("after_waits") or {}).items():
        out.append(f"{tid}: {after_wait_text(deps)}")
    if cfg.planner.get("enabled"):
        out.append(f"Планировщик: {a.metrics.get('planner')}")
    if strategy_on(cfg):
        m = a.metrics
        out.append(f"Стратег: {m.get('strategist')} · ждут сверки: на входе {m.get('strategy_waits_in', 0)}, перед выпуском "
                   f"{m.get('strategy_waits_release', 0)} · за 24 ч отклонено {m.get('strategy_rejected_24h', 0)}, переписано "
                   f"{m.get('strategy_rewritten_24h', 0)}, остановлено выпусков {m.get('strategy_blocked_releases_24h', 0)}, "
                   f"на доработку {m.get('strategy_reworked_24h', 0)}")
    if rnd_on(cfg) and a.metrics.get("rnd_line"):
        out.append(a.metrics["rnd_line"])
    if kaizen_on(cfg) and a.metrics.get("kaizen_line"):
        out.append(a.metrics["kaizen_line"])
    if state is not None and capacity_line(cfg, state):
        out.append(capacity_line(cfg, state))
    cl = state.data.get("cleanup") if state is not None and isinstance(state.data.get("cleanup"), dict) else None
    pr = state.data.get("cleanup_procs") if state is not None and isinstance(state.data.get("cleanup_procs"), dict) \
        and cfg.cleanup.get("processes") else None
    if cfg.cleanup.get("enabled") and cl:
        out.append(f"Уборка {str(cl.get('at') or '')[11:16]}: убрано копий {cl.get('worktrees_removed', 0)}, веток "
                   f"{cl.get('branches_removed', 0)} (уже в продакшне {cl.get('production', '?')}); оставлено: не влито "
                   f"{cl.get('kept_unmerged', 0)}, с правками {cl.get('kept_edited', 0)}, недавние {cl.get('kept_recent', 0)}"
                   + (f", ошибок {cl['errors']}" if cl.get("errors") else "")
                   + (f"; {reap_line(pr)}" if pr else ""))
    elif cfg.cleanup.get("enabled") and pr:
        out.append(f"Уборка {str(pr.get('at') or '')[11:16]}: {reap_line(pr)}")
    if cfg.cleanup.get("enabled") and pr and pr.get("found", 0) > PROC_ANDON:
        out.append(f"АНДОН уборки: за проход найдено {pr['found']} осиротевших процессов конвейера (остановлено "
                   f"{pr.get('stopped', 0)}) — исполнители оставляют серверы и пробы после себя; список: lean.py reap --dry-run")
    if news_line(cfg, a):
        out.append(news_line(cfg, a))
    out.extend(feed_guard_status(state))
    out.extend(fast_reverify_status(state))
    if state is not None and isinstance(state.data.get("base"), dict) and state.data["base"]:
        out.append(base_status(state.data["base"]))
    return out


def write_notes(cfg: Config, state: State, board: Board, a: Assessment, done: list[str]) -> None:
    if not cfg.enforced("notes"):
        return
    m = a.metrics
    mode = "режим: исполнение" if cfg.enforce else "режим: наблюдение (без вмешательства)"
    status_lines = [
        f"{mode} · {iso()[:16]}",
        *(m.get("gate_andons") or []),  # a gate role stopped by its cap: first, so the clipped note body keeps it
        f"В работе {m['in_progress']}/{cfg.limits['in_progress']} · проверка {m['ready']}/{cfg.limits['ready']} · очередь {m['queue']} · удержание {m['holds']} (ждут людей {m['holds_external']}, на себя {m['self_holds']}) · отложено {m['deferred']}",
        *standing_lines(cfg, a, state),
        "Выпуски по доске: " + (f"1 ч — {m['released_1h']} (темп: {m['pace']}), " if m.get("target") else "")
        + f"24 ч — {m['released_24h']}, 7 дней — {m['released_7d']}"
        + (f" (дата выпуска не распознана: {m['released_unparsed']})" if m["released_unparsed"] else "")
        + f" · под наблюдением {m['released_seen']} · медиана старт→выпуск {m['lead_hours_median'] if m['lead_hours_median'] is not None else '—'} ч · возвратов {m['returns']}",
        f"Вопросы людям {m['asks']} (просрочено {m['asks_overdue']}) · адресатов {m['addressees']}"
        + (f" (из них людей из [people] {m['people_with_asks']})" if cfg.raw.get("people") else ""),
    ]
    if a.violations:
        status_lines.append("Нарушения: " + " | ".join(a.violations[:4]))
    actions = [d for d in done if not d.startswith("наблюдение · release_ok")]
    cfg.outputs_dir.mkdir(parents=True, exist_ok=True)
    (cfg.outputs_dir / "status.md").write_text(
        "# Конвейер · состояние\n\n" + "\n".join(f"- {s}" for s in status_lines) + "\n\n## Действия этого такта\n"
        + "\n".join(f"- {d}" for d in actions or ["- нет"]) + "\n\n## Нарушения\n" + "\n".join(f"- {v}" for v in a.violations or ["нет"]) + "\n",
        encoding="utf-8")
    asks_md = ["# Вопросы людям\n", f"## Просрочено · {m['asks_overdue']}\n"]
    sections: dict = {}  # id(ask) -> section names; an ask under several people is listed once here, with all of them
    ordered = []
    for g in a.groups:
        for q in g["items"]:
            if id(q) not in sections:
                ordered.append(q)
            sections.setdefault(id(q), []).append(g["name"])
    asks_md += [f"- {q['task_id']} → {', '.join(sections[id(q)])} (срок {q['due']})" for q in ordered if q["overdue"]] or ["- нет"]
    for g in a.groups:
        asks_md.append(f"\n## {g['name']} · {len(g['items'])} (просрочено {g['overdue']})\n")
        for q in g["items"]:
            flag = " · СРОК ПРОШЁЛ" if q["overdue"] else (" · срок не распознан" if q.get("due_unparsed") else "")
            if q.get("escalated"):
                flag += " · эскалировано владельцу"
            part = f" · {q['to']}" if q["to"] != g["name"] else ""
            asks_md.append(f"- **{q['task_id']}**{part}{flag} (до {q['due'] or '—'}): {q['need']}")
    (cfg.outputs_dir / "asks.md").write_text("\n".join(asks_md) + "\n", encoding="utf-8")
    body_status = clip("\n".join(status_lines[1:]), 500)
    result_status = clip("Действия: " + ("; ".join(x.split(" · ", 1)[-1][:90] for x in actions[:5]) if actions else "нет"), 600)
    who = "; ".join(f"{g['name']} {len(g['items'])}" + (f" (просрочено {g['overdue']})" if g["overdue"] else "") for g in a.groups)
    asks_short = "; ".join(f"{q['task_id']}→{q['to']}: {clip(q['need'], 70)}" for q in ordered[:6])
    body_asks = clip(f"Кому: {who or 'никому'}. " + asks_short, 500)
    title = f"Конвейер · {mode.split(': ')[1]}"
    notes = {
        "lean-status": {"title": ("АНДОН · " + title) if m.get("andon") or m.get("andon_release") or m.get("andon_pace") or m.get("andon_gate") else title, "timing": iso()[:16], "body": body_status,
                        "result": result_status, "next": clip(" | ".join(a.violations[:2]) or "Нарушений нет.", 320),
                        "evidence": ["outputs/lean/status.md"]},
        "lean-asks": {"title": f"Вопросы людям · {len(a.asks)} (просрочено {m['asks_overdue']})", "timing": iso()[:16], "body": body_asks,
                      "result": clip("Карточки на удержании ждут ответа. Ответ пишите в карточку: снимите blocker или переведите в open.", 600),
                      "next": clip(next((f"Ближайший срок: {q['task_id']} до {q['due']}" for q in sorted((q for q in a.asks if q.get('due_at')), key=lambda q: q['due_at'])), "Сроков нет."), 320),
                      "evidence": ["outputs/lean/asks.md"]},
    }
    for nid, fields in notes.items():
        upsert_note(state, board, nid, fields, float(cfg.limits["note_minutes"]))


# ───────────────────────────── loop ──────────────────────────────────

def mark_ticking(cfg: Config, state: State, now_: datetime) -> None:
    """state["ticking_since"]: start of the current unbroken run of ticks (the throughput andon's warm-up). A gap
    since the previous tick longer than max(3 polls, 10 min) starts a new run."""
    prev = parse_ts((state.data.get("last_tick") or {}).get("at"))
    gap = max(3 * float(cfg.poll_seconds), 600.0)
    if prev is None or (now_ - prev).total_seconds() > gap or parse_ts(state.data.get("ticking_since")) is None:
        state.data["ticking_since"] = iso(now_)


def _git(cfg: Config, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(cfg.root), *args], capture_output=True, text=True, timeout=CLEANUP_GIT_TIMEOUT)


def cleanup_pass(cfg: Config, state: State, force: bool = False) -> dict | None:
    """Remove what production already contains ([cleanup]): `git worktree prune`; worktrees under cleanup.roots whose HEAD
    is an ancestor of the production version, with no tracked changes, not locked, idle for idle_hours and not the
    project root; then local branches named with branch_prefixes that are such ancestors and checked out nowhere. At
    most max_per_pass removals per pass, a pass every every_minutes (force: now). Unmerged or edited work is never
    touched — only counted (state["cleanup"]). Returns the pass record, None when it is not due or has no production
    version."""
    c = cfg.cleanup
    if not c.get("enabled"):
        return None
    rec = state.data.get("cleanup") if isinstance(state.data.get("cleanup"), dict) else {}
    last = parse_ts(rec.get("at"))
    if not force and last and (now() - last).total_seconds() < float(c["every_minutes"]) * 60:
        return None
    m = re.search(r"\b[0-9a-f]{40}\b", str((state.data.get("base") or {}).get("version") or ""))
    if not m:
        return None
    prod = m.group(0)
    if _git(cfg, "cat-file", "-e", prod + "^{commit}").returncode != 0:
        return None
    _git(cfg, "worktree", "prune")
    root = str(Path(cfg.root).resolve())
    roots = [r.rstrip("/") + "/" for r in c["roots"]]
    budget = int(c["max_per_pass"])
    idle_before = now().timestamp() - float(c["idle_hours"]) * 3600
    out = {"at": iso(), "production": prod[:12], "worktrees_removed": 0, "branches_removed": 0,
           "kept_unmerged": 0, "kept_edited": 0, "kept_recent": 0, "errors": 0, "removed": []}
    blocks = _git(cfg, "worktree", "list", "--porcelain").stdout.strip().split("\n\n")
    checked_out = set()
    for i, blk in enumerate(blocks):
        info = {}
        for line in blk.splitlines():
            k, _, v = line.partition(" ")
            info[k] = v or True
        path, head = str(info.get("worktree") or ""), str(info.get("HEAD") or "")
        branch = str(info.get("branch") or "").removeprefix("refs/heads/")
        keep = True
        if i and path and head and os.path.isdir(path) and str(Path(path).resolve()) != root and "locked" not in info \
                and any((str(Path(path).resolve()) + "/").startswith(r) for r in roots):
            if subprocess.run(["git", "-C", str(cfg.root), "merge-base", "--is-ancestor", head, prod],
                              capture_output=True, timeout=CLEANUP_GIT_TIMEOUT).returncode != 0:
                out["kept_unmerged"] += 1
            else:
                gitdir = subprocess.run(["git", "-C", path, "rev-parse", "--absolute-git-dir"], capture_output=True,
                                        text=True, timeout=CLEANUP_GIT_TIMEOUT).stdout.strip()
                # read before `git status`, which rewrites the index (its stat cache) and would look like fresh work
                touched = max([os.path.getmtime(x) for x in (os.path.join(gitdir, "index"), os.path.join(gitdir, "HEAD"), path)
                               if gitdir and os.path.exists(x)] or [now().timestamp()])
                st = subprocess.run(["git", "-C", path, "status", "--porcelain", "--untracked-files=no"],
                                    capture_output=True, text=True, timeout=CLEANUP_GIT_TIMEOUT)
                if st.returncode != 0 or st.stdout.strip():
                    out["kept_edited"] += 1
                elif touched > idle_before:
                    out["kept_recent"] += 1
                elif budget > 0:
                    rm = _git(cfg, "worktree", "remove", "--force", path)
                    if rm.returncode == 0:
                        keep = False
                        budget -= 1
                        out["worktrees_removed"] += 1
                        out["removed"].append(path)
                    else:
                        out["errors"] += 1
        if keep and branch:
            checked_out.add(branch)
    prefixes = tuple(c["branch_prefixes"])
    if prefixes:
        for b in _git(cfg, "for-each-ref", "--format=%(refname:short)", "refs/heads").stdout.split():
            if budget <= 0:
                break
            if not b.startswith(prefixes) or b in checked_out:
                continue
            if subprocess.run(["git", "-C", str(cfg.root), "merge-base", "--is-ancestor", b, prod],
                              capture_output=True, timeout=CLEANUP_GIT_TIMEOUT).returncode != 0:
                continue
            if _git(cfg, "branch", "-D", b).returncode == 0:
                out["branches_removed"] += 1
                budget -= 1
    out["removed"] = out["removed"][-20:]
    state.data["cleanup"] = out
    if out["worktrees_removed"] or out["branches_removed"] or out["errors"]:
        state.event("cleanup", worktrees=out["worktrees_removed"], branches=out["branches_removed"],
                    kept_unmerged=out["kept_unmerged"], kept_edited=out["kept_edited"], errors=out["errors"])
    return out


# ── process reaper ([cleanup] processes): what finished runs of THIS project left running ──
# TMUX / CLAUDECODE mark the owner's own sessions: conveyor workers get a filtered env (MIN_ENV + LEAN_*), so neither
# reaches a run unless pass_env lists it, and a claude worker's tools also carry LEAN_RUN_ID.
PROC_ENV_KEYS = ("LEAN_PROJECT_ID", "LEAN_RUN_ID", "CODEX_THREAD_ID", "LEAN_RESOURCE", "TMUX", "CLAUDECODE")
PROC_SELF_NAMES = ("lean.py", "lean_dash.py", "lean_board.py")  # the conveyor itself is never a candidate
PROC_SHARED_NAMES = ("limactl", "colima", "ssh-agent", "tmux")  # shared managers a run may start: never candidates
PROC_ANDON = 20               # orphans found in one pass above this raise an andon line in lean-status
PROC_TERM_WAIT = 5.0          # seconds between SIGTERM and SIGKILL of the survivors
PROC_LIST_TIMEOUT = 30        # seconds for one ps / lsof call
_PS_LINE = re.compile(r"^\s*(\d+)\s+(\d+)\s+(\d+)\s+(\S+)\s+(\S+)\s+(\S+\s+\S+\s+\d+\s+[\d:]+\s+\d{4})\s?(.*)$")
_PROC_ENV = re.compile(r"(?:^|\s)(" + "|".join(PROC_ENV_KEYS) + r")=(\S*)")
_PROC_ENV_SEEN = re.compile(r"(?:^|\s)(?:PATH|HOME|USER|TMPDIR|SHELL|LOGNAME)=")  # an environment was printed at all
_THREAD_CACHE: dict[str, tuple[float, str]] = {}


def parse_etime(text: str) -> int:
    """Seconds of a ps etime value "[[dd-]hh:]mm:ss"; -1 when it does not parse (such a process is never old enough)."""
    m = re.fullmatch(r"\s*(?:(\d+)-)?(?:(\d+):)?(\d+):(\d+)\s*", str(text or ""))
    if not m:
        return -1
    d, h, mi, s = (int(x) if x else 0 for x in m.groups())
    return ((d * 24 + h) * 60 + mi) * 60 + s


def list_processes() -> list[dict]:
    """The process table: [{pid, ppid, uid, age (s), tty, lstart, command, env: {PROC_ENV_KEYS present}, cwd}]. The
    plain command line and the environment are read separately (`ps -E` appends the environment to the command, so
    path rules never see PWD=… values); env and cwd only for processes of this uid. Linux reads /proc instead of
    `ps -E` / lsof. Raises LeanError when ps itself fails (a pass then reaps nothing)."""
    uid = os.getuid()
    env_c = {**os.environ, "LC_ALL": "C"}
    try:
        plain = subprocess.run(["ps", "-ax", "-ww", "-o", "pid=,ppid=,uid=,etime=,tty=,lstart=,command="],
                               capture_output=True, text=True, errors="replace", timeout=PROC_LIST_TIMEOUT, env=env_c)
    except (OSError, subprocess.SubprocessError) as error:
        raise LeanError(f"ps не прочитался: {error}")
    if plain.returncode != 0:
        raise LeanError(f"ps не прочитался: код {plain.returncode} {clip(plain.stderr, 200)}")
    procs = []
    for line in plain.stdout.splitlines():
        m = _PS_LINE.match(line)
        if not m:
            continue
        procs.append({"pid": int(m.group(1)), "ppid": int(m.group(2)), "uid": int(m.group(3)),
                      "age": parse_etime(m.group(4)), "tty": m.group(5), "lstart": " ".join(m.group(6).split()),
                      "command": m.group(7).strip(), "env": {}, "env_ok": False, "cwd": ""})
    mine = {p["pid"]: p for p in procs if p["uid"] == uid}
    if sys.platform.startswith("linux") and os.path.isdir("/proc/self"):
        for pid, p in mine.items():
            try:
                raw = Path(f"/proc/{pid}/environ").read_bytes().decode("utf-8", "replace").split("\0")
                p["env"] = {k: v for k, _, v in (x.partition("=") for x in raw) if k in PROC_ENV_KEYS}
                p["env_ok"] = True
                p["cwd"] = os.readlink(f"/proc/{pid}/cwd")
            except OSError:
                pass
        return procs
    try:  # without environments the identity rules (foreign thread / project, LEAN_RESOURCE, TMUX) are blind: fail closed
        res = subprocess.run(["ps", "-ax", "-E", "-ww", "-o", "pid=,command="], capture_output=True, text=True,
                             errors="replace", timeout=PROC_LIST_TIMEOUT, env=env_c)
    except (OSError, subprocess.SubprocessError) as error:
        raise LeanError(f"ps -E не прочитался: {error}")
    if res.returncode != 0 or not res.stdout.strip():
        raise LeanError(f"ps -E не прочитался: код {res.returncode} {clip(res.stderr, 200)}")
    envs = res.stdout
    for line in envs.splitlines():
        m = re.match(r"^\s*(\d+)\s(.*)$", line)
        p = mine.get(int(m.group(1))) if m else None
        full = m.group(2).lstrip() if m else ""
        if p is None or not p["command"] or not full.startswith(p["command"]):
            continue  # no env rather than an env parsed out of a command line
        tail = full[len(p["command"]):]
        p["env"] = dict(_PROC_ENV.findall(tail))
        p["env_ok"] = bool(_PROC_ENV_SEEN.search(tail))  # macOS prints no env for platform binaries (/bin/zsh, sleep)
    try:
        cwds = subprocess.run(["lsof", "-a", "-u", str(uid), "-d", "cwd", "-Fpn"], capture_output=True, text=True,
                              errors="replace", timeout=PROC_LIST_TIMEOUT).stdout
    except (OSError, subprocess.SubprocessError):
        cwds = ""
    cur = None
    for line in cwds.splitlines():
        if line.startswith("p") and line[1:].isdigit():
            cur = mine.get(int(line[1:]))
        elif line.startswith("n") and cur is not None:
            cur["cwd"] = line[1:]
    return procs


def run_threads(cfg: Config) -> dict[str, str]:
    """{codex thread_id: run id} of this project's runs: the first line of runs/<id>/stdout.log
    ({"type":"thread.started","thread_id":…}). Codex executors drop LEAN_* from their tool commands, but every tool
    process keeps CODEX_THREAD_ID, so this maps a process to its run exactly. Cached by file mtime."""
    out: dict[str, str] = {}
    try:
        entries = list(os.scandir(cfg.state_dir / "runs"))
    except OSError:
        return out
    for d in entries:
        path = os.path.join(d.path, "stdout.log")
        try:
            mtime = os.stat(path).st_mtime
        except OSError:
            continue
        hit = _THREAD_CACHE.get(path)
        if hit is None or hit[0] != mtime:
            tid = ""
            try:
                with open(path, "rb") as fh:
                    first = json.loads(fh.readline(4096) or b"{}")
                if isinstance(first, dict) and first.get("type") == "thread.started":
                    tid = str(first.get("thread_id") or "")
            except (OSError, ValueError):
                pass
            hit = _THREAD_CACHE[path] = (mtime, tid)
        if hit[1]:
            out[hit[1]] = d.name
    return out


def proc_foreign(env: dict, slug: str, threads: dict[str, str]) -> bool:
    """An identity that is not this project's conveyor: TMUX (an interactive session: workers never get it, so a run's
    thread resumed by hand in tmux stays too); a CODEX_THREAD_ID that is none of its runs (the owner's codex) — a
    thread of its runs decides on its own, since workers overwrite LEAN_PROJECT_ID / LEAN_RUN_ID for their labels;
    without a thread, another project's LEAN_PROJECT_ID or CLAUDECODE without LEAN_RUN_ID (the owner's Claude Code; a
    claude worker's tools keep LEAN_RUN_ID)."""
    env = env or {}
    if env.get("TMUX"):
        return True
    if env.get("CODEX_THREAD_ID"):
        return env["CODEX_THREAD_ID"] not in threads
    return bool((env.get("LEAN_PROJECT_ID") and env["LEAN_PROJECT_ID"] != slug)
                or (env.get("CLAUDECODE") and not env.get("LEAN_RUN_ID")))


def reap_runs(cfg: Config, state: State) -> dict:
    """What the reaper knows about this project's runs: {live, finished, live_pids, live_tasks, known_tasks, unknown}.
    finished = run ids in state["runs"] with a status other than running (only those are proven over); unknown = run
    folders state does not know (CLI kaizen / strategy-audit runs, a spawn not yet saved). Refuses (LeanError) when
    runs/ has folders but state has no runs: a state.json that did not load must not make every run look finished."""
    runs = state.data.get("runs") if isinstance(state.data.get("runs"), dict) else {}
    try:
        dirs = {d.name for d in os.scandir(cfg.state_dir / "runs") if d.is_dir()}
    except OSError:
        dirs = set()
    if dirs and not runs:
        raise LeanError(f"уборка процессов: в {cfg.state_dir / 'runs'} {len(dirs)} запусков, а state.json без runs — "
                        "состояние не прочитано, процессы не трогаю")
    live = {k for k, r in runs.items() if isinstance(r, dict) and r.get("status") == "running"}
    finished = {k for k, r in runs.items() if isinstance(r, dict) and r.get("status") and r.get("status") != "running"}
    live_pids, live_tasks, known_tasks = set(), set(), set(str(k) for k in (state.data.get("tasks") or {}))
    live_cands: dict[str, set[str]] = {}
    for rid, r in runs.items():
        if not isinstance(r, dict):
            continue
        rc = {k: v for k, v in release_cards(r).items() if k}
        cards = set(rc) | ({str(r["task_id"])} if r.get("task_id") else set())
        known_tasks |= cards
        if rid in live:
            live_tasks |= cards
            for k in cards:  # "" = the run's version is not known (an executor before its candidate): keeps any
                live_cands.setdefault(k, set()).add(norm_candidate(str(rc.get(k) or r.get("candidate") or "")))
            try:
                live_pids.add(int(r.get("pid")))
            except (TypeError, ValueError):
                pass
    return {"live": live, "finished": finished, "live_pids": live_pids, "live_tasks": live_tasks,
            "live_cands": live_cands, "known_tasks": known_tasks, "unknown": dirs - set(runs)}


REAP_CAND_RE = re.compile(r"v?((?=[0-9]*[a-f])[0-9a-f]{7,40})", re.I)  # at least one a–f: a date folder is no id


def reap_cand_live(seg: str, cands: set[str]) -> bool:
    """A rule (c) process under outputs/lean/<task>/<role-dir>/<seg>/ whose <seg> is a commit-like id (7–40 hex with a
    letter, an optional "v"): True while a live run on that task works on that candidate — any "/"-part of its version
    (commit, image sha256:…, data hash, repo commit) with one id a prefix of the other, so a short sha matches the full
    one — or on a version lean does not know ("" or no hex part: kept, conservatively)."""
    m = REAP_CAND_RE.fullmatch(seg or "")
    if not m:
        return bool(cands)
    sid = m.group(1).lower()
    for c in cands:
        parts = [x.strip().lower().removeprefix("sha256:") for x in str(c or "").split("/")]
        parts = [x[1:] if x[:1] == "v" and re.fullmatch(r"[0-9a-f]{7,64}", x[1:]) else x for x in parts]
        ids = [x for x in parts if re.fullmatch(r"[0-9a-f]{7,64}", x)]
        if not ids or any(x.startswith(sid) or sid.startswith(x) for x in ids):
            return True
    return False


def proc_run(env: dict, slug: str, threads: dict[str, str]) -> str:
    """The run id a process proves it belongs to: the run of its CODEX_THREAD_ID (exact: a thread id is unique and
    workers do not touch it), else LEAN_RUN_ID with this project's LEAN_PROJECT_ID and no thread; "" when none."""
    env = env or {}
    if env.get("CODEX_THREAD_ID"):
        return threads.get(env["CODEX_THREAD_ID"], "")
    if env.get("LEAN_PROJECT_ID") == slug and env.get("LEAN_RUN_ID"):
        return str(env["LEAN_RUN_ID"])
    return ""


def reap_candidates(cfg: Config, state: State, procs: list[dict], threads: dict[str, str],
                    self_pid: int | None = None) -> tuple[list[dict], dict]:
    """Processes the conveyor of THIS project started whose run is over: (candidates, counts). Owned when
    (a) env LEAN_PROJECT_ID = cfg.slug with a LEAN_RUN_ID, (b) env CODEX_THREAD_ID = the thread of one of this
    project's runs, or (c) the command line or cwd lies under <root>/outputs/lean/<task>/ where <task> is a task id
    state knows (shared folders such as dash/ or prod-runs/ are never a match).
    Kept: another uid; a foreign identity (proc_foreign: the owner's codex / Claude Code / tmux, another project) on
    it, an ancestor or a descendant — it outranks (c); LEAN_RESOURCE on it or an ancestor (a shared VM or slot
    outlives the run that opened it); a terminal on it or an ancestor (started by hand); lean itself or goal_monitor as
    it or an ancestor; an owning run that is live or that state does not know as finished (for (c): any live or
    unknown run on that task — when the path segment after <task>/<role-dir>/ is a commit-like id, only a live run on
    that candidate or on a version lean does not know; a descendant proving a live or unknown run); a live run's pid as itself or an ancestor;
    age within cleanup.process_grace_minutes; a (c) match whose own environment is unreadable (macOS: /bin/zsh) unless
    a readable descendant proves a finished run of this project or it is an orphaned stand (orphan_stand); pid ≤ 1, this process and its ancestors. A candidate
    under another candidate goes with it (descendants are collected by reap_targets)."""
    c = cfg.cleanup
    uid = os.getuid()
    me = os.getpid() if self_pid is None else self_pid
    by_pid = {p["pid"]: p for p in procs}
    kids: dict[int, list[dict]] = {}
    for p in procs:
        kids.setdefault(p["ppid"], []).append(p)
    rs = reap_runs(cfg, state)
    live, finished, live_pids = rs["live"], rs["finished"], rs["live_pids"]
    markers = sorted({str(cfg.root).rstrip("/") + "/outputs/lean/", str(Path(cfg.root).resolve()) + "/outputs/lean/"})

    def chain(p: dict) -> list[dict]:
        out, seen, cur = [], {p["pid"]}, by_pid.get(p["ppid"])
        while cur is not None and cur["pid"] > 1 and cur["pid"] not in seen and len(out) < 256:
            out.append(cur)
            seen.add(cur["pid"])
            cur = by_pid.get(cur["ppid"])
        return out

    def below(p: dict) -> list[dict]:
        out, seen, stack = [], {p["pid"]}, list(kids.get(p["pid"], []))
        while stack and len(out) < 1024:
            x = stack.pop()
            if x["pid"] in seen:
                continue
            seen.add(x["pid"])
            out.append(x)
            stack.extend(kids.get(x["pid"], []))
        return out

    def tty(p: dict) -> bool:
        return bool(str(p.get("tty") or "?").strip("?-"))

    mine = {me} | {x["pid"] for x in chain(by_pid[me])} if me in by_pid else {me}
    counts = {"owned": 0, "kept_live": 0, "kept_recent": 0, "kept_unknown": 0, "kept_other": 0}
    grace = float(c.get("process_grace_minutes", CLEANUP_DEFAULTS["process_grace_minutes"])) * 60
    found = []
    for p in procs:
        if p["uid"] != uid or p["pid"] <= 1 or p["pid"] in mine:
            continue
        env = p.get("env") or {}
        proj, thread, seg = env.get("LEAN_PROJECT_ID", ""), env.get("CODEX_THREAD_ID", ""), ""
        if thread:
            if thread not in threads:
                continue  # a codex session that is not a run of this project (the owner's own): never ours
            reason, run, task = "b", threads[thread], ""  # exact, even when the worker relabelled LEAN_PROJECT_ID/RUN_ID
        elif proj and proj != cfg.slug:
            continue  # another project's conveyor
        elif proj == cfg.slug and env.get("LEAN_RUN_ID"):
            reason, run, task = "a", env["LEAN_RUN_ID"], ""
        else:
            text = next((s for s in (p.get("command") or "", p.get("cwd") or "") for mk in markers if mk in s), "")
            if not text:
                continue
            mk = next(mk for mk in markers if mk in text)
            parts = re.split(r"[\s\"';|&]", text.split(mk, 1)[1], maxsplit=1)[0].split("/")
            reason, run, task = "c", "", parts[0]
            seg = parts[2] if len(parts) > 2 and REAP_CAND_RE.fullmatch(parts[2]) else ""
            if not task or task not in rs["known_tasks"]:
                continue  # not a card's folder (dash/, prod-runs/, reports): nothing proves a run started it
        counts["owned"] += 1
        anc, desc = chain(p), below(p)
        desc_runs = {proc_run(x.get("env"), cfg.slug, threads) for x in desc} - {""}
        cmd = p.get("command") or ""
        if p["pid"] in live_pids or any(x["pid"] in live_pids for x in anc) or (run and run in live) \
                or (reason == "c" and ((reap_cand_live(seg, rs["live_cands"].get(task, set())) if seg
                                        else task in rs["live_tasks"]) or any(f"-{task}-" in d for d in rs["unknown"]))) \
                or desc_runs & live:
            counts["kept_live"] += 1
            continue
        if p.get("age", -1) < 0 or p["age"] <= grace:
            counts["kept_recent"] += 1
            continue
        if (run and run not in finished) or (desc_runs - finished):
            counts["kept_unknown"] += 1  # a run state does not know as over (a CLI run, an unsaved spawn)
            continue
        if reason == "c" and not p.get("env_ok") and not desc_runs and not orphan_stand(p, anc, desc, cfg.slug, threads):
            counts["kept_unknown"] += 1  # unreadable env and nothing below proves a run of this project
            continue
        if proc_protected(p) or proc_shared_app(p) or tty(p) \
                or any((x.get("env") or {}).get("LEAN_RESOURCE") or tty(x) or proc_protected(x) for x in anc) \
                or (p.get("env") or {}).get("LEAN_RESOURCE") \
                or any(proc_foreign(x.get("env"), cfg.slug, threads) for x in [p, *anc, *desc]):
            counts["kept_other"] += 1
            continue
        found.append({"pid": p["pid"], "ppid": p["ppid"], "age": p["age"], "lstart": p.get("lstart", ""),
                      "reason": reason, "run": run, "task": task, "command": cmd})
    return found, counts


def orphan_stand(p: dict, anc: list[dict], desc: list[dict], slug: str, threads: dict[str, str]) -> bool:
    """A rule (c) launcher whose own environment macOS does not print (/bin/bash launch.sh, zsh serve.zsh) that is a
    stand left by a finished run, not the owner's session: orphaned (re-parented to launchd, no ancestor left — a
    session that started it is gone) and the server it runs is visible below it — at least one descendant with a
    readable environment, none of them carrying a foreign identity (an `env -i` server carries none). The owner's
    codex or tmux shows its CODEX_THREAD_ID / TMUX in such a server, a live run is caught before this rule."""
    readable = [x for x in desc if x.get("env_ok")]
    return p.get("ppid") == 1 and not anc and bool(readable) \
        and not any(proc_foreign(x.get("env"), slug, threads) for x in readable)


def proc_shared_app(p: dict) -> bool:
    """A desktop application or VM manager a run happened to start (Docker Desktop via `open -a`, limactl, colima):
    shared with the owner and other runs, so never reaped as a candidate (an app below a reaped process — playwright's
    Chrome — still goes with it)."""
    cmd = str(p.get("command") or "")
    first = os.path.basename(cmd.split()[0]) if cmd.split() else ""
    apps = ("/Applications/", "/System/Applications/", os.path.expanduser("~/Applications/"))
    return cmd.startswith(apps) or first in PROC_SHARED_NAMES


def proc_protected(p: dict) -> bool:
    """lean itself (lean.py, lean_dash.py, lean_board.py) or a project's scripts/goal_monitor*.py anywhere on the
    command line (interpreter flags such as `python3 -u -X dev` do not hide it)."""
    for tok in str(p.get("command") or "").split():
        base = os.path.basename(tok.strip("\"'"))
        if base in PROC_SELF_NAMES or (base.startswith("goal_monitor") and base.endswith(".py")):
            return True
    return False


def reap_targets(cfg: Config, state: State, procs: list[dict], found: list[dict], threads: dict[str, str], limit: int,
                 self_pid: int | None = None) -> list[dict]:
    """Candidates (top ones: one under another goes with it) with their descendants, at most ``limit`` processes in
    all. A descendant is taken only when it is of this uid, not lean / goal_monitor, not a live run's pid, carries no
    LEAN_RESOURCE, no foreign identity (proc_foreign) and proves no run other than a finished one; nothing below a
    refused one is taken."""
    uid, me = os.getuid(), os.getpid() if self_pid is None else self_pid
    rs = reap_runs(cfg, state)
    live_pids, finished = rs["live_pids"], rs["finished"]
    by_pid = {p["pid"]: p for p in procs}
    kids: dict[int, list[dict]] = {}
    for p in procs:
        kids.setdefault(p["ppid"], []).append(p)
    cand = {x["pid"] for x in found}

    def under_candidate(pid: int) -> bool:
        seen, cur = {pid}, by_pid.get(by_pid[pid]["ppid"]) if pid in by_pid else None
        while cur is not None and cur["pid"] > 1 and cur["pid"] not in seen:
            if cur["pid"] in cand:
                return True
            seen.add(cur["pid"])
            cur = by_pid.get(cur["ppid"])
        return False

    def safe(p: dict) -> bool:
        env = p.get("env") or {}
        run = proc_run(env, cfg.slug, threads)
        return (p["uid"] == uid and p["pid"] > 1 and p["pid"] != me and p["pid"] not in live_pids and not proc_protected(p)
                and not env.get("LEAN_RESOURCE") and not proc_foreign(env, cfg.slug, threads)
                and (not run or run in finished))

    out, taken = [], set()
    for top in found:
        if top["pid"] in taken or under_candidate(top["pid"]):
            continue
        group, stack = [dict(top, descendant=False)], list(kids.get(top["pid"], []))
        while stack:
            p = stack.pop()
            if p["pid"] in taken or not safe(p):
                continue
            group.append({"pid": p["pid"], "ppid": p["ppid"], "age": p.get("age", -1), "lstart": p.get("lstart", ""),
                          "reason": top["reason"], "run": top["run"], "task": top["task"],
                          "command": p.get("command") or "", "descendant": True})
            stack.extend(kids.get(p["pid"], []))
        if len(out) + len(group) > limit:
            if out:
                break
            group = group[:limit]
        out.extend(group)
        taken.update(x["pid"] for x in group)
    return out


def kill_processes(targets: list[dict], lister=None, killer=None, sleeper=None, wait: float = PROC_TERM_WAIT) -> dict:
    """SIGTERM every target still the same process (pid + start time from a fresh listing), wait up to ``wait``
    seconds for them to go, then SIGKILL the survivors that are still the same process. {terminated, killed, gone,
    errors}: terminated = signalled and gone after TERM, killed = needed SIGKILL."""
    lister, killer, sleeper = lister or list_processes, killer or os.kill, sleeper or time.sleep
    out = {"terminated": 0, "killed": 0, "gone": 0, "errors": 0}

    def same(table: list[dict]) -> set[int]:
        now_ = {p["pid"]: p.get("lstart", "") for p in table}
        return {t["pid"] for t in targets if t["pid"] in now_ and now_[t["pid"]] == t.get("lstart", "")}

    current = same(lister())
    out["gone"] = len(targets) - len(current)
    sent = []
    for pid in sorted(current):
        try:
            killer(pid, signal.SIGTERM)
            sent.append(pid)
        except ProcessLookupError:
            out["gone"] += 1
        except OSError:
            out["errors"] += 1
    waited, left = 0.0, set(sent)
    while left and waited < wait:
        sleeper(0.5)
        waited += 0.5
        for pid in list(left):
            try:
                killer(pid, 0)
            except ProcessLookupError:
                left.discard(pid)
            except OSError:
                pass
    out["terminated"] = len(sent) - len(left)
    if left:
        survivors = same(lister()) & left
        out["terminated"] += len(left - survivors)
        for pid in sorted(survivors):
            try:
                killer(pid, signal.SIGKILL)
                out["killed"] += 1
            except ProcessLookupError:
                out["terminated"] += 1
            except OSError:
                out["errors"] += 1
    return out


def process_reap_pass(cfg: Config, state: State, force: bool = False, dry_run: bool = False, lister=None,
                      killer=None, sleeper=None, log=None) -> dict | None:
    """One pass of the process reaper ([cleanup] processes = true, every every_minutes; force: now, regardless of the
    switch — the `reap` command): lists what finished runs of this project left running (reap_candidates), stops at
    most process_max_per_pass of them with their descendants (TERM, then KILL). Record: {at, found, stopped, killed,
    errors, owned, kept_live, kept_recent, kept_other, candidates (dry run: all; otherwise the first 5 targets)}; the
    tick stores it as state["cleanup_procs"]; event "cleanup" (what=processes) when something was found. None when
    not due."""
    c = cfg.cleanup
    if not force and not (c.get("enabled") and c.get("processes")):
        return None
    rec = state.data.get("cleanup_procs") if isinstance(state.data.get("cleanup_procs"), dict) else {}
    last = parse_ts(rec.get("at"))
    if not force and last and (now() - last).total_seconds() < float(c["every_minutes"]) * 60:
        return None
    lister = lister or list_processes
    procs = lister()
    threads = run_threads(cfg)
    found, counts = reap_candidates(cfg, state, procs, threads)
    limit = int(c.get("process_max_per_pass", CLEANUP_DEFAULTS["process_max_per_pass"]))
    targets = reap_targets(cfg, state, procs, found, threads, limit)
    out = {"at": iso(), "found": len(found), "targets": len(targets), "stopped": 0, "killed": 0, "errors": 0, **counts}
    if dry_run:
        out["candidates"] = targets
        return out
    if targets:
        res = kill_processes(targets, lister, killer, sleeper)
        out.update(stopped=res["terminated"] + res["killed"], killed=res["killed"], errors=res["errors"])
    out["candidates"] = [{k: (clip(v, 160) if k == "command" else v) for k, v in t.items()} for t in targets[:5]]
    if found:
        (log or state.event)("cleanup", what="processes", found=len(found), stopped=out["stopped"],
                             killed=out["killed"], errors=out["errors"], kept_live=counts["kept_live"],
                             kept_unknown=counts["kept_unknown"],
                             examples=[f"{t['pid']} {t['reason']} {t['run'] or t['task']}: {clip(t['command'], 100)}"
                                       for t in targets[:3]])
    return out


def reap_line(rec: dict) -> str:
    return f"процессов остановлено {rec.get('stopped', 0)}" + (f" (SIGKILL {rec['killed']})" if rec.get("killed") else "")


def reap_cmd(cfg: Config, dry_run: bool) -> int:
    """lean.py reap [--dry-run]: the reaper's candidates (pid, age, rule a/b/c, run or task, command) and, without
    --dry-run, stops them (the event goes to events.jsonl; the daemon's state is not written)."""
    state = State(cfg.state_dir)
    res = process_reap_pass(cfg, state, force=True, dry_run=True)
    targets = res["candidates"]
    print(f"Найдено осиротевших процессов конвейера: {res['found']} (к остановке с потомками: {len(targets)}, "
          f"лимит {cfg.cleanup.get('process_max_per_pass')}); оставлены: живые запуски {res['kept_live']}, "
          f"моложе {cfg.cleanup.get('process_grace_minutes')} мин {res['kept_recent']}, без доказанного конца запуска {res['kept_unknown']}, "
          f"прочие {res['kept_other']}")
    for t in targets:
        age = t["age"]
        print(f"{t['pid']:>7} {age // 3600:>3}ч{age % 3600 // 60:02d}м {t['reason']}{'+' if t.get('descendant') else ' '} "
              f"{clip(t['run'] or t['task'], 60):<60} {clip(t['command'], 140)}")
    if dry_run or not targets:
        return 0
    res = process_reap_pass(cfg, state, force=True, log=lambda kind, **p: append_event(cfg, kind, **p))
    print(f"Остановлено {res['stopped']} (из них SIGKILL {res['killed']}), ошибок {res['errors']}")
    return 0 if not res["errors"] else 1


def tick(cfg: Config, state: State, board: Board) -> Assessment:
    mark_ticking(cfg, state, now())
    closed: list = []
    try:  # first, and independent of the board: an idle VM closes even while the board is unreachable
        closed = resources_tick(cfg, state)
    except Exception as error:  # noqa: BLE001 - resources are a side duty, never a reason to stop the line
        state.event("error", what="resources", error=f"{type(error).__name__}: {error}")
    try:  # independent of the board: the capacity reading the release gate uses this tick ([capacity])
        capacity_tick(cfg, state)
    except Exception as error:  # noqa: BLE001 - a broken probe command is shown, never a reason to stop the line
        state.event("error", what="capacity", error=f"{type(error).__name__}: {error}")
    data = board.read()
    data = reap(cfg, state, board, data)
    a = assess(data, cfg, state)
    try:  # the production version for this tick's briefs; a failing base_cmd falls back to the board
        state.data["base"] = resolve_base(cfg, state, data, a.bad_releases)
    except Exception as error:  # noqa: BLE001 - the base is advice to workers, never a reason to stop the line
        state.event("error", what="base", error=f"{type(error).__name__}: {error}")
    done = apply(cfg, state, board, data, a)
    try:  # after the line's own work: remove worktrees and branches production already contains ([cleanup])
        cl = cleanup_pass(cfg, state)
        if cl and (cl["worktrees_removed"] or cl["branches_removed"]):
            done.append(f"уборка: копий {cl['worktrees_removed']}, веток {cl['branches_removed']} (уже в продакшне)")
    except Exception as error:  # noqa: BLE001 - cleanup is housekeeping, never a reason to stop the line
        state.event("error", what="cleanup", error=f"{type(error).__name__}: {error}")
    try:  # what finished runs of this project left running ([cleanup] processes): its own record, no production needed
        pr = process_reap_pass(cfg, state)
        if pr is not None:
            state.data["cleanup_procs"] = pr
            if pr["stopped"]:
                done.append(f"уборка: {reap_line(pr)}")
    except Exception as error:  # noqa: BLE001 - housekeeping, never a reason to stop the line
        state.event("error", what="cleanup-processes", error=f"{type(error).__name__}: {error}")
    done += [f"ресурс {x['resource']}: " + ("закрыт после простоя" if x["action"] == "stopped" else
                                            f"не закрылся ({clip(x.get('error') or x.get('rc'), 80)})") for x in closed]
    try:
        publish_news(cfg, state, board, data, a)
    except Exception as error:  # noqa: BLE001 - a publish or feed failure must not stop the line
        state.event("error", what="news", error=f"{type(error).__name__}: {error}")
    write_notes(cfg, state, board, a, done)
    beat = now()
    try:  # the health board is a display: an odd run record or file must not stop the line
        write_agents(cfg, state, board, agent_health(cfg, state, beat, a.tasks, heartbeat=beat), beat)
    except Exception as error:  # noqa: BLE001
        state.event("error", what="agents", error=f"{type(error).__name__}: {error}")
    state.data["last_tick"] = {"at": iso(beat), "revision": data.get("revision"), "metrics": a.metrics,
                               "violations": a.violations, "actions": done}
    state.save()
    return a


def run_loop(cfg: Config, once: bool) -> int:
    state = State(cfg.state_dir)
    state.lock()
    board = Board(cfg.url, cfg.actor)
    state.event("start", project=str(cfg.root), board=cfg.url, enforce=cfg.enforce, once=once)
    stop = {"flag": False}

    def on_signal(signum, _frame):
        stop["flag"] = True
    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    while True:
        try:
            a = tick(cfg, state, board)
            if once:
                print(json.dumps({"metrics": a.metrics, "violations": a.violations,
                                  "actions": state.data["last_tick"]["actions"], "awaiting_release": a.awaiting,
                                  "proposed": a.proposed}, ensure_ascii=False, indent=1))
                return 0
        except LeanError as error:
            state.event("error", what="tick", error=str(error))
            if once:
                print(str(error), file=sys.stderr)
                return 1
        except Exception as error:  # noqa: BLE001 - the daemon must outlive one bad record
            state.event("error", what="tick-unexpected", error=f"{type(error).__name__}: {error}")
            try:
                state.save()
            except OSError:
                pass
            if once:
                print(f"{type(error).__name__}: {error}", file=sys.stderr)
                return 1
        for _ in range(int(cfg.poll_seconds)):
            if stop["flag"]:
                state.event("stop")
                return 0
            time.sleep(1)


# ───────────────────────────── LaunchAgent ───────────────────────────

def agents_dir() -> Path:
    return Path(os.environ.get("LEAN_LAUNCH_AGENTS") or Path.home() / "Library/LaunchAgents")


def plist_paths(cfg: Config) -> dict[str, Path]:
    base = f"local.claude-booster.lean.{cfg.slug}"
    paths = {"lean": agents_dir() / f"{base}.plist"}
    if cfg.adapter == "builtin":
        paths["board"] = agents_dir() / f"{base}.board.plist"
    if (cfg.raw.get("dash") or {}).get("port"):
        paths["dash"] = agents_dir() / f"{base}.dash.plist"
    return paths


def write_plist(label: str, argv: list[str], log: Path, path: Path, cwd: Path, env: dict | None = None) -> None:
    log.parent.mkdir(parents=True, exist_ok=True)
    doc = {"Label": label, "ProgramArguments": argv, "RunAtLoad": True, "KeepAlive": True,
           "WorkingDirectory": str(cwd), "StandardOutPath": str(log), "StandardErrorPath": str(log.with_suffix(".error.log")),
           "EnvironmentVariables": {"PATH": os.environ.get("PATH", "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"), **(env or {})}}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(plistlib.dumps(doc))


def launchctl(*args: str) -> subprocess.CompletedProcess:
    if not shutil.which("launchctl"):
        raise LeanError("LaunchAgent доступен только на macOS; используйте `run` или `start --foreground`.", 2)
    return subprocess.run(["launchctl", *args], capture_output=True, text=True)


def bootstrap(domain: str, plist: Path) -> subprocess.CompletedProcess:
    """launchd refuses a bootstrap right after a bootout of the same label (error 5); retry briefly."""
    res = launchctl("bootstrap", domain, str(plist))
    for _ in range(5):
        if res.returncode in (0, 37):
            break
        time.sleep(1)
        res = launchctl("bootstrap", domain, str(plist))
    return res


def daemon_argv(python: str, cfg: Config) -> list[str]:
    """argv for the technologist LaunchAgent; --config is a top-level option and must precede the subcommand."""
    return [python, "-B", str(Path(__file__).resolve()), "--config", str(cfg.path), "run"]


def start(cfg: Config, foreground: bool) -> int:
    for r in cfg.resources:  # the line runs again: the technologist closes idle resources, not their last holder
        try:
            (resource_dir(cfg, r["name"]) / CLOSE_WHEN_FREE).unlink()
        except OSError:
            pass
    if foreground:
        return run_loop(cfg, once=False)
    python = shutil.which("python3") or sys.executable
    logs = Path.home() / "Library/Logs/claude-booster"
    agent_env = {k: os.environ[k] for k in ("HOME", "XDG_STATE_HOME", "LANG") if os.environ.get(k)}
    paths = plist_paths(cfg)
    domain = f"gui/{os.getuid()}"
    if "board" in paths:
        board_argv = [python, "-B", str(HERE / "lean_board.py"), "--port", str(cfg.port), "--root", str(cfg.root),
                      "--title", cfg.name, "--limits", json.dumps({"in_progress": cfg.limits["in_progress"], "ready": cfg.limits["ready"],
                                                                     "required_probes": list(cfg.probes.get("required") or []),
                                                                     "ignore_workstreams": list(cfg.limits.get("ignore_workstreams") or [])})]
        label = paths["board"].stem
        write_plist(label, board_argv, logs / f"{label}.log", paths["board"], cfg.root, agent_env)
        launchctl("bootout", f"{domain}/{label}")
        res = bootstrap(domain, paths["board"])
        if res.returncode not in (0, 37):  # 37 = already loaded
            raise LeanError(f"launchctl bootstrap доски: {res.stderr.strip() or res.stdout.strip()}")
    if "dash" in paths:
        dash_port = int(cfg.raw["dash"]["port"])
        dash_argv = [python, "-B", str(HERE / "lean_dash.py"), "--config", str(cfg.path), "--port", str(dash_port), "--host", "127.0.0.1"]
        label = paths["dash"].stem
        write_plist(label, dash_argv, logs / f"{label}.log", paths["dash"], cfg.root, agent_env)
        launchctl("bootout", f"{domain}/{label}")
        res = bootstrap(domain, paths["dash"])
        if res.returncode not in (0, 37):
            raise LeanError(f"launchctl bootstrap панели: {res.stderr.strip() or res.stdout.strip()}")
    label = paths["lean"].stem
    write_plist(label, daemon_argv(python, cfg), logs / f"{label}.log", paths["lean"], cfg.root, agent_env)
    launchctl("bootout", f"{domain}/{label}")
    res = bootstrap(domain, paths["lean"])
    if res.returncode not in (0, 37):
        raise LeanError(f"launchctl bootstrap технолога: {res.stderr.strip() or res.stdout.strip()}")
    started = {"started": [p.stem for p in paths.values()], "board": cfg.url, "logs": str(logs), "enforce": cfg.enforce}
    if "dash" in paths:
        started["dash"] = f"http://127.0.0.1:{cfg.raw['dash']['port']}/"
    print(json.dumps(started, ensure_ascii=False))
    return 0


def kill_runs(cfg: Config, run_id: str | None) -> list[str]:
    """Terminate runs this technologist started (identity-checked); never touches foreign processes."""
    state = State(cfg.state_dir)
    killed = []
    for rid, r in state.data["runs"].items():
        if r.get("status") != "running" or (run_id and rid != run_id):
            continue
        if alive(int(r["pid"]), r.get("expect", "")):
            try:
                os.killpg(os.getpgid(int(r["pid"])), signal.SIGTERM)
            except (ProcessLookupError, PermissionError, OSError):
                continue
        r["status"], r["ended_at"], r["why"] = "killed", iso(), "остановлено владельцем"
        killed.append(rid)
    state.save()
    return killed


def stop(cfg: Config, kill: bool = False) -> int:
    stopped = []
    if shutil.which("launchctl"):
        domain = f"gui/{os.getuid()}"
        for name, path in plist_paths(cfg).items():
            res = launchctl("bootout", f"{domain}/{path.stem}")
            stopped.append({"agent": path.stem, "rc": res.returncode})
    killed = kill_runs(cfg, None) if kill else []
    out: dict = {"stopped": stopped, "killed": killed}
    if cfg.resources:  # the line stops: close the shared resources nobody holds (held ones stay up)
        out["resources"] = close_resources_now(cfg)
    print(json.dumps(out, ensure_ascii=False))
    return 0


def status(cfg: Config, as_json: bool) -> int:
    state = State(cfg.state_dir)
    board = Board(cfg.url, cfg.actor)
    info: dict[str, Any] = {"project": str(cfg.root), "board": cfg.url, "adapter": cfg.adapter, "enforce": cfg.enforce,
                            "config": str(cfg.path), "state_dir": str(cfg.state_dir)}
    domain = f"gui/{os.getuid()}"
    info["agents"] = {p.stem: launchctl("print", f"{domain}/{p.stem}").returncode == 0 for p in plist_paths(cfg).values()} if shutil.which("launchctl") else {}
    data: dict = {}
    try:
        data = board.read()
        a = assess(data, cfg, state)
        info["metrics"] = a.metrics
        info["violations"] = a.violations
        info["would"] = [f"{x['type']} {x['task_id']}: {x['why']}" if x.get("task_id") else f"{x['type']}: {x['why']}" for x in a.actions]
        info["asks"] = [f"{q['task_id']} → {q['to']} до {q['due'] or '—'}: {q['need'][:80]}" for q in a.asks]
        info["awaiting_release"] = a.awaiting
        info["proposed"] = a.proposed
        info["standing"] = standing_lines(cfg, a, state)
        info["base"] = state.data.get("base") or {}
    except LeanError as error:
        info["board_error"] = str(error)
    info["runs"] = {k: {kk: v[kk] for kk in ("role", "task_id", "status", "started_at") if kk in v}
                    for k, v in state.data["runs"].items() if v.get("status") == "running"}
    info["last_tick"] = state.data.get("last_tick", {}).get("at")
    rows = agent_health(cfg, state, now(), visible_tasks(data, cfg))
    info["agent_health"] = rows
    if cfg.resources:
        info["resources"] = resource_views(cfg, state)
    if as_json:
        print(json.dumps(info, ensure_ascii=False, indent=1))
        return 0
    print(f"Проект: {info['project']}\nДоска: {info['board']} ({info['adapter']}) · режим: {'исполнение' if cfg.enforce else 'наблюдение'}")
    print("Службы (LaunchAgent): " + (", ".join(f"{k}={'работает' if v else 'нет'}" for k, v in info["agents"].items()) or "нет данных"))
    if "metrics" in info:
        m = info["metrics"]
        print(f"В работе {m['in_progress']}/{cfg.limits['in_progress']} · проверка {m['ready']}/{cfg.limits['ready']} · очередь {m['queue']} · удержание {m['holds']} (ждут людей {m['holds_external']}, на себя {m['self_holds']}) · отложено {m['deferred']}")
        if m.get("target"):
            print(f"{'АНДОН темпа' if m.get('andon_pace') else 'Темп'}: выпущено задач за скользящий час {m.get('released_1h', 0)} "
                  f"(прогонов выпуска {m.get('release_runs_1h', 0)}) · цель {m['target']:g}/ч · {m.get('pace')}")
        for line in info["standing"]:
            print("  · " + line)
        for v in info["violations"]:
            print("  ! " + v)
        for w in info["would"]:
            print("  → " + w)
        for q in info["asks"]:
            print("  ? " + q)
    else:
        print("Доска: " + info.get("board_error", ""))
        if info.get("resources"):
            print("  · " + resource_line(info["resources"]))
    print("Агенты:")
    for row in rows:
        print("  " + health_line(row))
    return 0


def agents_cmd(cfg: Config, as_json: bool) -> int:
    """Print the agent health table (the same rows as outputs/lean/agents.md and the lean-agents note)."""
    state = State(cfg.state_dir)
    tasks = None
    try:
        tasks = visible_tasks(Board(cfg.url, cfg.actor).read(), cfg)
    except LeanError:
        pass  # the board is optional here: card writes only sharpen run activity
    now_ = now()
    rows = agent_health(cfg, state, now_, tasks)
    if as_json:
        print(json.dumps(rows, ensure_ascii=False, indent=1))
    else:
        print(health_markdown(rows, cfg, now_), end="")
    return 0


# ───────────────────────────── init / task / brief / doctor ──────────

def init(args) -> int:
    root = Path(args.root or Path.cwd()).resolve()
    cfg_path = root / CONFIG_REL
    if cfg_path.exists() and not args.force:
        raise LeanError(f"Конфигурация уже есть: {cfg_path} (используйте --force для перезаписи)", 2)
    adapter = "external" if args.board_url else "builtin"
    port = args.port or 18800
    url = args.board_url.rstrip("/") if args.board_url else f"http://127.0.0.1:{port}"
    accounts = args.accounts or []
    if not accounts:
        home = Path.home()
        found = sorted(p for p in home.glob(".codex*") if p.is_dir() and (p / "config.toml").exists())
        accounts = [str(p) for p in found] or ["~/.codex"]

    def toml_list(items):
        return "[" + ", ".join(json.dumps(x, ensure_ascii=False) for x in items) + "]"
    text = f"""# Конвейер Claude Booster · конфигурация проекта
[project]
name = {json.dumps(args.name or root.name, ensure_ascii=False)}
root = {json.dumps(str(root))}

[board]
adapter = "{adapter}"            # external = существующая доска проекта с совместимым API; builtin = доска конвейера
url = "{url}"
port = {port if adapter == "builtin" else 0}
actor = "lean"
executor_aliases = []            # дополнительные имена исполнителя: удержание на них — незавершённая работа, а не вопрос людям
criterion_fields = ["criterion"]  # поля карточки, хотя бы одно из которых должно задавать критерий приёмки (иначе карточка — вопрос автору)
kind_field = "work_kind"         # поле вида работы: change (по умолчанию, к выпуску) | check | doc | ops (одна проверка результата и готово, без выпуска)
enforce = {"true" if args.enforce else "false"}            # false = наблюдение: только заметки lean-status и lean-asks; true = действует
poll_seconds = 30

[enforce]                        # точечные переопределения режима: dispatch, probe, return, gate, park, news, notes, plan, release, decide, close, strategy, rnd
notes = true

[limits]
in_progress = 1                  # карточек в работе одновременно
ready = 2                        # карточек, ждущих проверки
hold_days = 7                    # удержание дольше этого при истёкшем сроке попадает в нарушения
stall_minutes = 45               # исполнитель без записи на доску дольше этого снимается
max_minutes = 180
executor_retries = 1
idle_minutes = 60                # линия стоит дольше этого (ничего в работе, проверке и очереди) — АНДОН в lean-status
escalate_hours = 24              # вопросы людям, просроченные дольше этого, — одно сводное нарушение
agent_quiet_minutes = 5          # агент без активности дольше этого — 🟡 «тихо»; дольше stall_minutes — 🔴 «молчит»
agents_note_minutes = 2          # заметка lean-agents обновляется не чаще этого
agents_recent_hours = 6          # завершённые запуски за это окно видны в lean-agents
release_wait_minutes = 60        # карточка с PASS всех проб ждёт решения о выпуске дольше этого — АНДОН
# plan_after_minutes = 60        # планировщик стартует после стольких минут простоя (по умолчанию = idle_minutes)
plan_cooldown_minutes = 120      # пауза между запусками планировщика
plan_per_day = 4                 # не больше стольких запусков планировщика за сутки
plan_grace_minutes = 30          # предложенная карточка ждёт столько минут после proposed_at: окно, чтобы её отменить
# target_releases_per_hour = 0   # цель темпа: меньше выпусков за час (после часа работы технолога) — «АНДОН темпа»; 0 = выключено
# release_slots = 1              # одновременных выпусков в рабочую среду (выпуски по одному)
# decide_cooldown_minutes = 20   # пауза между запусками агента решений
# decide_per_day = 72            # не больше стольких запусков за сутки; по умолчанию 24*60 / decide_cooldown_minutes

[executors]
kind = "codex"                   # codex | claude | custom
accounts = {toml_list(accounts)}
model = ""
reasoning_effort = ""
extra_args = ["--dangerously-bypass-approvals-and-sandbox", "--skip-git-repo-check"]
cooldown_minutes = 120
pass_env = []                    # имена переменных окружения, которые передаются воркерам сверх PATH/HOME/LANG (секреты не передаются по умолчанию)

[probes]
required = ["ui", "api"]         # какие пробы нужны для выпуска
ui = {json.dumps(args.probe_ui or "", ensure_ascii=False)}            # команда UI-пробы (например, playwright-сценарий); пусто = аудитор проходит сценарий сам
api = {json.dumps(args.probe_api or "", ensure_ascii=False)}           # команда бэкенд-пробы (например, pytest -q tests/smoke)
accounts = []                    # отдельные аккаунты для проб; пусто = те же, по кругу
model = ""                       # модель для проб (пусто = как у исполнителей); пробы читают много, дешёвая модель уместна
reasoning_effort = ""

[news]                           # новость — часть готовности: выпуск без новости — нарушение и карточка-догонялка news-<id>
enabled = true
mode = "in_release"              # in_release — запись в ленте проекта входит в ту же версию (кандидат), её проверяют пробы и
#                                # выпускает выпуск (лента в коде сайта, CHANGELOG.md, content/news/);
#                                # after_release — текст новости публикуется после выпуска: выпускающим (release.mode = executor)
#                                # или командой publish_cmd (внешний блог, Telegram-канал);
#                                # draft — прежний режим: черновик после выпуска, в релиз не входит (не годится для «выпуск с новостью»)
feed_path = ""                   # in_release: файл или папка ленты в репозитории (пример: "CHANGELOG.md", "content/news/")
template = ""                    # шаблон новости; пусто = встроенный, стандарт проекта важнее
publish_cmd = ""                 # команда публикации; один вызов за такт на все новости: LEAN_TASK_IDS, LEAN_NEWS_FILES
#                                # (через перевод строки), LEAN_TASK_ID, LEAN_NEWS_DRAFT (первая), LEAN_CANDIDATE; лимит 120 с
verify_url = ""                  # http(s)-адрес, чей ответ уже содержит текст ленты (RSS, JSON/API ленты, сырой CHANGELOG, канал):
#                                # проверка ищет news_title в теле ответа, JS не выполняет — страница, которую рисует React/Vue,
#                                # не годится (ложный андон). Пусто — подтверждение даёт выпуск или проба на версии
verify_tries = 3                 # неудачных попыток публикации/проверки до андона (повторы через 1, 5, 15 мин)
skip_limit = 5                   # больше стольких news_skip за сутки — нарушение (новость не должна пропадать «под видом» служебного)

[standard]
path = ""                        # одна страница стандарта проекта; пусто = встроенный

[authorizations]
rules = []                       # постоянные решения владельца, попадают в каждый бриф

# [dash]                         # панель потока (lean_dash.py) запускается вместе с технологом
# port = 18790                   # 0 или нет секции — без панели

# [planner]                      # пустая очередь и линия стоит — одноразовый планировщик предлагает следующие карточки
# enabled = false
# sources = ["docs/SPEC.md", "roadmap.md"]   # пути от корня проекта: ТЗ, дорожная карта; нет файла — предупреждение doctor
# max_cards = 2                  # 1..5 карточек за запуск
# tag = "предложено конвейером"  # тег предложенных карточек; поле proposed_by = "<actor>-planner"
# min_queue = 0                  # >0: пополнять очередь, когда в ней меньше стольких карточек (не дожидаясь простоя)

# [release]                      # кто выпускает проверенную карточку (обе пробы PASS)
# mode = "owner"                 # owner — владелец (конвейер только сообщает); executor — одноразовый выпускающий по процедуре
#                                # проекта (окно → переключение → дымовая проверка → откат при сбое); cmd — команда проекта
# cmd = ""                       # для mode = "cmd": получает LEAN_TASK_ID, LEAN_CANDIDATE, LEAN_PROJECT_ROOT, LEAN_BOARD_URL;
#                                # код 0 — released; 75 — окно закрыто, повтор через defer_minutes; иначе удержание у владельца
#                                # с хвостом журнала (пример: "scripts/deploy.sh"); окна соблюдает сама команда
# defer_minutes = 30             # для mode = "cmd": через сколько минут повторить после кода 75
# windows_note = ""              # для mode = "executor": окна выпуска свободным текстом в бриф (пример: "будни 10:00–18:00 МСК")
# base_cmd = ""                  # команда, печатающая версию в рабочей среде (основа для исполнителей и выпуска), 20 с;
#                                # пусто = основа по доске (версия последней выпущенной карточки); продвижения без выпуска,
#                                # которых в ней ещё нет, ждут поверх неё (LEAN_REQUIRED)
# precheck_cmd = ""              # проверка допуска выпуска проекта для кандидата (LEAN_TASK_ID, LEAN_CANDIDATE, LEAN_PROJECT_ROOT,
#                                # LEAN_BASE, LEAN_REQUIRED — требуй каждый коммит как предка кандидата; код 0 — допустим): исполнитель прогоняет её до ready и пишет precheck_candidate; без него
#                                # готовая карточка возвращается исполнителю (пример: "scripts/release_admission.py --dry-run")
# smoke_cmd = ""                 # стандартная дымовая проверка проекта после выпуска (пример: "scripts/post_release_smoke.sh");
#                                # выпускающий не пишет свою проверку, откат — только по её провалу с именем проверки;
#                                # отказ до переключения (допуск, preflight) — release_outcome = "stopped", не откат
# batch = 1                      # для mode = "executor": поезд выпуска — до N (1..10) проверенных карточек одним запуском и одной
#                                # версией; советуем 2–4, если выпуск проекта долгий (репетиция, переключение, дымовая проверка).
#                                # Новая общая версия сначала проходит пробы, выпускается только версия с PASS каждой карточки

# [decider]                      # агент решений: вопросы, адресованные владельцу, решаются в пределах [authorizations]
# enabled = false
# owner_names = []               # как владельца называют в адресатах (blocker_owner, owner, [people]); «владелец» и «автор задачи» — всегда
# batch = 5                      # 1..10 вопросов за запуск; эскалирует только деньги сверх лимитов, необратимые изменения
#                                # данных клиентов или цен, юридические обязательства и реальные платежи

# [strategy]                     # стратег: миссия, видение и стратегия проекта — фильтр на входе (карточка до работы) и на выходе
# enabled = false                # (изменение до выпуска); стратег — одноразовый агент, вердикты на доску пишет конвейер
# path = "docs/STRATEGY.md"      # от корня проекта; разделы «Миссия», «Видение», «Стратегия» (нет раздела — предупреждение doctor)
# batch = 5                      # 1..10 карточек за одну сверку
# strategy_cooldown_minutes = 10 # пауза между запусками стратега
# strategy_per_day = 144         # не больше стольких запусков за сутки; по умолчанию 24*60 / strategy_cooldown_minutes
# exempt_sources = []            # proposed_by / actor, чьи карточки не фильтруются (например, ["владелец"])

# [rnd]                          # R&D-лаборатория параллельно линии: изучает сделанное по уставу, предлагает карточки (ноль вопросов людям)
# enabled = false                # свой бюджет: не берёт слоты исполнителей, проб и выпуска, уступает аккаунты конвейеру
# charter = "docs/RND.md"        # устав от корня проекта; разделы «Миссия», «Метрика», «Исследования» (нумерованный список)
# out_dir = "reports/rnd"        # отчёты <дата>_<тема>.md; прототипы — notebooks_dir; в production ничего не идёт
# notebooks_dir = "notebooks/rnd"
# study_cooldown_minutes = 60    # пауза между исследованиями; study_per_day по умолчанию 24*60 / пауза
# max_minutes = 120              # время одного исследования
# max_cards = 3                  # 0..10 карточек-предложений из одного исследования (тег tag, proposed_by lean-rnd)
# tag = "rnd"

# [kaizen]                       # разбор потерь: остановленный или откатанный выпуск, серия возвратов -> корень и контрмера
# enabled = false                # одноразовый аналитик на аккаунтах исполнителей, вне слотов; карточки идут через стратега
# cooldown_minutes = 60          # пауза между разборами; per_day по умолчанию 24*60 / пауза
# max_cards = 2                  # 0..10 карточек-контрмер за разбор (тег kaizen, proposed_by lean-kaizen)
# returns_threshold = 2          # столько возвратов карточки — случай для разбора (один раз на критерий)
# max_incidents = 5              # случаев в одном разборе
# max_minutes = 60               # время одного разбора
# out_dir = "reports/kaizen"     # отчёты <дата>_<ключ>.md

# [capacity]                     # андон запаса ресурсов: free < min -> новый выпуск не запускается до восстановления
# cmd = ".claude/lean/capacity.sh"  # печатает JSON {{"имя": {{"free": 9.3, "min": 3, "unit": "GB"}}}}; код ≠ 0 — «не проверен»
# every_minutes = 10

# [[agents.watch]]               # интерактивные сеансы Codex, чьё здоровье показывать в lean-agents и outputs/lean/agents.md
# name = "Ведущий сеанс"         # как подписать строку
# codex_session = "00000000-0000-0000-0000-000000000000"  # UUID сеанса: хвост имени rollout-*-<UUID>.jsonl в ~/.codex*/sessions

# [people]                       # люди-адресаты вопросов: имя = [псевдонимы]; вопрос, где человек назван любым из имён
#                                # (целым словом, без учёта регистра), попадает в его раздел asks.md, а с несколькими людьми — к каждому
#                                # склонения не распознаются: «Анне», «Анну» указывайте псевдонимами; самая длинная форма побеждает
#                                # («Анна Ким» не попадёт к человеку с псевдонимом «Анна»); имя исполнителя псевдонимом быть не может
# "Анна Смирнова" = ["Анна", "Смирнова"]
"""
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(text, encoding="utf-8")
    agents_line = f"\n## Конвейер\nПорядок работы, лимиты и выпуск задаёт доска конвейера: {url}/ . Исполнители получают карточку брифом; см. `.claude/lean.toml`.\n"
    agents_md = root / "AGENTS.md"
    if args.agents_md and (not agents_md.exists() or "Конвейер" not in agents_md.read_text(encoding="utf-8", errors="replace")):
        with agents_md.open("a", encoding="utf-8") as fh:
            fh.write(agents_line)
    print(json.dumps({"config": str(cfg_path), "board": url, "adapter": adapter, "enforce": bool(args.enforce),
                      "next": "lean.py start  (или lean.py run --once для одного такта)"}, ensure_ascii=False, indent=1))
    return 0


def add_task(cfg: Config, args) -> int:
    board = Board(cfg.url, args.actor or "владелец")
    tid = args.id or re.sub(r"[^a-z0-9-]+", "-", args.title.lower().encode("ascii", "ignore").decode() or "task").strip("-")[:40] \
        or f"task-{now().strftime('%m%d%H%M')}"
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,95}", tid):
        tid = f"task-{now().strftime('%m%d%H%M%S')}"
    fields = {"title": args.title, "status": "open"}
    if args.criterion:
        fields["criterion"] = args.criterion
    if args.priority:
        fields["priority"] = args.priority
    if args.due:
        fields["due"] = args.due
    if args.tags:
        fields["tags"] = args.tags
    if getattr(args, "kind", None):
        kind = WORK_KIND_ALIASES.get(str(args.kind).strip().casefold())
        if kind is None:
            raise LeanError(f"--kind: допустимо change, check, doc, ops (изменение, проверка, документ, операция), сейчас {args.kind!r}", 2)
        fields[kind_field(cfg)] = kind
    rec = board.write("task", tid, fields, 0)
    print(json.dumps({"task": rec.get("record", rec).get("id", tid), "board": f"{cfg.url}/#task-{tid}"}, ensure_ascii=False))
    return 0


def show_brief(cfg: Config, task_id: str, role: str) -> int:
    board = Board(cfg.url, cfg.actor)
    found = board.task(task_id)
    if not found:
        raise LeanError(f"Карточка {task_id} не найдена")
    t = found["task"]
    state = State(cfg.state_dir)
    base = state.data.get("base") if isinstance(state.data.get("base"), dict) and state.data.get("base") else None
    if base is None:
        try:
            base = resolve_base(cfg, state, board.read())
        except LeanError:
            base = {}
    if role == "executor":
        d_rec = state.data["dispatched"].get(t["id"]) if isinstance(state.data.get("dispatched"), dict) else None
        returned = d_rec.get("returned") if isinstance(d_rec, dict) else None
        try:
            entries = board.read().get("entries", []) if returned else []
        except LeanError:
            entries = []
        print(brief_executor(cfg, t, cfg.actor + "-executor", base, returned, entries))
    elif role == "release":
        cand = str(t.get("candidate") or "<candidate>")
        print(brief_release_cmd(cfg, t, cand, base) if cfg.release["mode"] == "cmd" else brief_release(cfg, t, cand, cfg.actor + "-release", base))
    elif role in PROBE_KINDS:
        cand = str(t.get("candidate") or "<candidate>")
        print(brief_probe(cfg, t, role, cand, probe_audit_id(role, task_id, cand), cfg.actor + "-probe"))
    else:
        print(brief_news(cfg, t, cfg.actor + "-news"))
    return 0


def news_backfill(cfg: Config, since_raw: str) -> int:
    """One-off catch-up: a news card news-<id> (create-only) for every released/done card with released_at at or after
    ``since`` that has no news (news_done) and is not itself a news card. Prints {"created", "existing", "skipped"}."""
    if not news_on(cfg):
        raise LeanError("news-backfill работает при [news] mode = \"in_release\" или \"after_release\" (и enabled = true)", 2)
    since = parse_ts(since_raw)
    if since is None:
        raise LeanError(f"--since: нужна дата ISO 8601, сейчас {since_raw!r}", 2)
    board = Board(cfg.url, cfg.actor)
    # No state write: the running technologist owns state.json (its lock is exclusive). The cards are on the board,
    # and the technologist links each one back (news_link) when it ships; its own catch-up is create-only.
    created, existing, skipped = [], [], []
    for t in visible_tasks(board.read(), cfg):
        if t.get("status") not in {"released", "done"} or str(t.get("news_for") or "").strip():
            continue
        at = parse_ts(str(t.get("released_at") or "").strip())
        if at is None or at < since:
            continue
        if news_done(cfg, t) or str(t.get("news_title") or "").strip():
            skipped.append(t["id"])
            continue
        nid = news_card_id(t["id"])
        if board.task(nid) is not None:
            existing.append(nid)
        else:
            board.write("task", nid, news_catchup_fields(cfg, t), 0)  # create-only: a concurrent card makes this 409
            created.append(nid)
    print(json.dumps({"created": created, "existing": existing, "skipped": skipped}, ensure_ascii=False, indent=1))
    return 0


STRATEGY_AUDIT_BODY_CHARS = 480  # the journal body of lean-strategy: counts, top ids, the report path (boards cap body at 500)


def strategy_audit_body(cards: list, picked: list, findings: list, report: str) -> str:
    """Short journal body of a strategy audit (at most STRATEGY_AUDIT_BODY_CHARS): counts, the first finding ids that
    fit, the report path. The details live in the report file, never in the note."""
    more = f" (ещё {len(picked) - len(cards)} не вошли)" if len(picked) > len(cards) else ""
    head = f"Просмотрено {len(cards)}{more} · противоречат стратегии {len(findings)}."
    tail = f" Подробно: {report}"
    ids = [clip(str(x.get("id") or "?"), 40) for x in findings]
    room = STRATEGY_AUDIT_BODY_CHARS - len(head) - len(tail) - len(" Карточки: ")
    shown: list = []
    for i, x in enumerate(ids):
        left = len(ids) - i - 1
        if len(", ".join(shown + [x])) + (len(f" и ещё {left}") if left else 0) > room:
            break
        shown.append(x)
    listed = (" Карточки: " + ", ".join(shown) + (f" и ещё {len(ids) - len(shown)}" if len(shown) < len(ids) else "")) if ids else ""
    return clip(head + listed + tail, STRATEGY_AUDIT_BODY_CHARS)


def strategy_audit(cfg: Config, since_raw: str, dry_run: bool = False) -> int:
    """Retrospective: the strategist goes over cards released since ``since`` and lists those that contradict the
    mission, vision or strategy with a proposal (delete / rework) — into the journal note ``lean-strategy`` and
    ``outputs/lean/strategy-audit-<time>.md``. No card is changed. ``dry_run`` prints the brief and starts nothing.
    Runs the worker in the foreground (at most limits.max_minutes); never touches state.json, which the running
    technologist owns."""
    since = parse_ts(since_raw)
    if since is None:
        raise LeanError(f"--since: нужна дата ISO 8601, сейчас {since_raw!r}", 2)
    if not cfg.strategy.get("path"):
        raise LeanError("strategy-audit: задайте [strategy] path — документ с разделами «Миссия», «Видение», «Стратегия»", 2)
    doc = strategy_doc(cfg)
    if doc["error"]:
        raise LeanError(f"strategy-audit: {doc['error']}", 2)
    board = Board(cfg.url, cfg.actor)
    picked = []
    for t in visible_tasks(board.read(), cfg):
        if t.get("status") not in {"released", "done"} or release_skipped(t) or strategy_rejected(t) or news_text_card(cfg, t):
            continue
        if result_kind(cfg, t) and not str(t.get("released_at") or "").strip():
            continue
        at = parse_ts(str(t.get("released_at") or "").strip()) or (parse_ts(t.get("updated_at")) if t.get("status") == "released" else None)
        if at is not None and at >= since:
            picked.append((at, t))
    picked.sort(key=lambda x: x[0], reverse=True)
    cards = [t for _, t in picked[:STRATEGY_AUDIT_CARDS]]
    brief = brief_strategy_audit(cfg, doc, cards, max(0, len(picked) - len(cards)), since)
    if dry_run:
        print(brief)
        return 0
    if not cards:
        print(json.dumps({"cards": 0, "findings": 0, "note": "с этой даты выпущенных карточек нет"}, ensure_ascii=False, indent=1))
        return 0
    stamp = now().strftime("%Y%m%d-%H%M%S")
    run_dir = cfg.state_dir / "runs" / f"strategy-audit-{stamp}"
    run_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    brief_path, last_path, out_path = run_dir / "brief.md", run_dir / "last.md", run_dir / "stdout.log"
    brief_path.write_text(brief, encoding="utf-8")
    state = State(cfg.state_dir)  # read only: the account choice; never saved here
    account = pick_account(cfg, state, "strategist")
    argv, env = worker_argv(cfg, "strategist", brief_path, last_path, run_dir)
    env["LEAN_ACCOUNT"] = account
    if argv[0] != "claude":
        env["CODEX_HOME"] = account
    try:
        with out_path.open("ab") as out, brief_path.open("rb") as stdin:
            proc = subprocess.run(argv, stdin=stdin, stdout=out, stderr=subprocess.STDOUT, cwd=str(cfg.root), env=env,
                                  timeout=float(cfg.limits["max_minutes"]) * 60)
        code = proc.returncode
    except subprocess.TimeoutExpired:
        code = None
    except OSError as error:
        raise LeanError(f"Не удалось запустить стратега: {error}")
    answer = worker_answer(run_dir, ("findings",))
    if answer is None:
        raise LeanError(f"strategy-audit: стратег не вернул ответ JSON (код {code}); вывод — {out_path}")
    findings = answer_items(answer, "findings")
    summary = clip(collapse(answer.get("summary")), 300)
    cfg.outputs_dir.mkdir(parents=True, exist_ok=True)
    report = cfg.outputs_dir / f"strategy-audit-{stamp}.md"
    lines = [f"# Стратег · ретроспектива с {iso(since)[:16]}", "", f"Карточек просмотрено: {len(cards)}"
             + (f" (ещё {len(picked) - len(cards)} не вошли)" if len(picked) > len(cards) else "") + f" · противоречат стратегии: {len(findings)}", ""]
    if summary:
        lines += [summary, ""]
    for x in findings:
        lines.append(f"- **{x.get('id')}** — {clip(collapse(x.get('problem')), 320)} → {clip(collapse(x.get('proposal')), 40) or 'переделать'}"
                     + (f": {clip(collapse(x.get('card')), 320)}" if collapse(x.get("card")) else ""))
    report.write_text("\n".join(lines) + "\n", encoding="utf-8")
    rel = str(report.relative_to(cfg.root))
    short = "; ".join(f"{x.get('id')}: {clip(collapse(x.get('problem')), 80)} → {clip(collapse(x.get('proposal')), 20) or 'переделать'}"
                      for x in findings[:5])
    try:
        board.upsert("journal", "lean-strategy", {
            "title": f"Стратег · ретроспектива с {iso(since)[:10]} · {len(findings)} из {len(cards)}", "timing": iso()[:16],
            "body": strategy_audit_body(cards, picked, findings, rel),
            "result": clip((f"Противоречат стратегии {len(findings)} из {len(cards)} выпущенных: {short}" if findings
                            else f"Противоречий стратегии среди {len(cards)} выпущенных карточек не найдено.") + (f" {summary}" if summary else ""), 600),
            "next": clip("Решает владелец: по каждой — удалить или переделать (новая карточка); конвейер сам ничего не менял." if findings
                         else "Действий не нужно.", 320),
            "evidence": [rel]})
    except LeanError as error:  # the report is on disk, the journal is not: a failed write is a failed audit
        raise LeanError(f"strategy-audit: заметка журнала lean-strategy не записана: {error}; отчёт — {rel}", 1)
    print(json.dumps({"cards": len(cards), "findings": len(findings), "journal": "lean-strategy", "file": rel}, ensure_ascii=False, indent=1))
    return 0


def doctor(cfg: Config) -> int:
    report = {"config": str(cfg.path), "root_exists": cfg.root.is_dir(), "board": cfg.url}
    try:
        data = Board(cfg.url, cfg.actor).read()
        report["board_ok"] = True
        report["tasks"] = len(data.get("tasks", []))
    except LeanError as error:
        report["board_ok"] = False
        report["board_error"] = str(error)
    kind = cfg.executors.get("kind", "codex")
    report["worker_kind"] = kind
    report["worker_bin"] = shutil.which("codex" if kind == "codex" else "claude" if kind == "claude" else "sh")
    report["accounts"] = {a: Path(os.path.expanduser(a)).is_dir() for a in cfg.executors.get("accounts") or []}
    report["probes"] = {k: bool(cfg.probes.get(k)) for k in ("ui", "api")}
    report["enforce"] = cfg.enforce
    warnings = []
    if cfg.planner.get("enabled"):
        sources = {src: (cfg.root / src).is_file() for src in cfg.planner.get("sources") or []}
        report["planner"] = {"enabled": True, "sources": sources}
        warnings += [f"planner.sources: файла нет — {src}" for src, ok in sources.items() if not ok]
        if not sources:
            warnings.append("planner.sources пуст: планировщик опирается только на карточки доски и README")
    report["release"] = {"mode": cfg.release["mode"], "slots": cfg.limits["release_slots"], "batch": cfg.release["batch"],
                         "news_per_release": cfg.release["news_per_release"]}
    if cfg.release["news_per_release"] and cfg.release["batch"] < 2:
        warnings.append(f"release.news_per_release = {cfg.release['news_per_release']} при release.batch = 1: пачек нет, лимит "
                        "действует только как правило в брифе выпуска (не выкатывать версию, несущую больше новостей)")
    if cfg.release["mode"] == "executor" and not cfg.authorizations and not cfg.release.get("windows_note"):
        warnings.append("release.mode = executor без [authorizations] и release.windows_note: выпускающий ищет окна только в стандарте проекта")
    if cfg.release["mode"] == "cmd":
        try:
            first = (shlex.split(cfg.release["cmd"]) or [""])[0]
        except ValueError as error:
            first = ""
            warnings.append(f"release.cmd не разбирается как команда оболочки: {error}")
        report["release"]["cmd_found"] = bool(shutil.which(first) or (cfg.root / first).is_file())
        if not report["release"]["cmd_found"]:
            warnings.append(f"release.cmd: «{first}» не найден в PATH и в корне проекта")
    for key in ("precheck_cmd", "smoke_cmd"):
        cmd = str(cfg.release.get(key) or "").strip()
        if not cmd:
            continue
        try:
            first = (shlex.split(cmd) or [""])[0]
        except ValueError as error:
            warnings.append(f"release.{key} не разбирается как команда оболочки: {error}")
            continue
        found = bool(shutil.which(first) or (cfg.root / first).is_file())
        report.setdefault("release", {})[f"{key}_found"] = found
        if not found:
            warnings.append(f"release.{key}: «{first}» не найден в PATH и в корне проекта")
    if cfg.release.get("smoke_cmd") and cfg.release["mode"] != "executor":
        warnings.append(f"release.smoke_cmd задан при release.mode = {cfg.release['mode']}: её называет только бриф агента выпуска "
                        "(mode = \"executor\"); команда выпуска и владелец проверяют сами")
    report["decider"] = {"enabled": cfg.decider["enabled"], "owner_names": cfg.decider["owner_names"]}
    if cfg.decider["enabled"] and not cfg.authorizations:
        warnings.append("decider включён без [authorizations]: агент решений будет почти всё эскалировать")
    if cfg.decider["enabled"] and not cfg.decider["owner_names"]:
        warnings.append("decider.owner_names пуст: решаются только вопросы к «владелец» / «автор задачи»")
    if float(cfg.limits["target_releases_per_hour"]) > 0 and cfg.release["mode"] == "owner":
        warnings.append("limits.target_releases_per_hour задан при release.mode = owner: темп зависит от ручного выпуска")
    if cfg.release["mode"] in {"executor", "cmd"} and not str(cfg.release.get("base_cmd") or "").strip():
        warnings.append("release.base_cmd пуст: основа (версия в рабочей среде) берётся с доски — выпуск мимо конвейера "
                        "(хотфикс, ручной выпуск без release_candidate) сделает её устаревшей; задайте команду, печатающую версию на проде")
    report["news"] = {"enabled": cfg.news["enabled"], "mode": cfg.news["mode"], "feed_path": cfg.news["feed_path"]}
    if cfg.news["enabled"] and cfg.news["mode"] == "draft":
        report["news"]["note"] = ("news.mode = draft: новость — черновик после выпуска, в релиз она не входит (может не появиться совсем); "
                        "для «выпуск с новостью» — mode = \"in_release\" (лента в репозитории) или \"after_release\"")
    if cfg.news["enabled"] and cfg.news["mode"] == "in_release" and cfg.news["feed_path"] and not (cfg.root / cfg.news["feed_path"]).exists():
        warnings.append(f"news.feed_path: нет такого файла или папки — {cfg.news['feed_path']}")
    if cfg.news["enabled"] and cfg.news["mode"] == "in_release" and not news_verifier(cfg):
        warnings.append("news.mode = in_release без проверки на проде (release.mode не executor, нет verify_url и publish_cmd): "
                        "новость считается выпущенной вместе с версией, где её подтвердили пробы")
    for sec, key, cool_key, cool, label in (
            ("strategy", "strategy_per_day", "strategy_cooldown_minutes", cfg.strategy["strategy_cooldown_minutes"], "стратег"),
            ("limits", "decide_per_day", "decide_cooldown_minutes", cfg.limits["decide_cooldown_minutes"], "агент решений")):
        written = (cfg.raw.get(sec) or {}).get(key) if isinstance(cfg.raw.get(sec), dict) else None
        allowed = per_day_for(cool)
        role_on = cfg.strategy["enabled"] if sec == "strategy" else cfg.decider["enabled"]
        if role_on and isinstance(written, int) and not isinstance(written, bool) and written < allowed:
            warnings.append(f"{sec}.{key} = {written} меньше, чем позволяет пауза {sec}.{cool_key} = {float(cool):g} мин "
                            f"({allowed} за сутки): после {written} запусков {label} встанет до конца суток и линия будет "
                            f"ждать с АНДОН — поднимите до {allowed} или удалите ключ (по умолчанию столько, сколько позволяет пауза)")
    st = cfg.strategy
    report["strategy"] = {"enabled": st["enabled"], "path": st["path"], "batch": st["batch"], "exempt_sources": st["exempt_sources"]}
    if st["path"]:
        doc = strategy_doc(cfg)
        report["strategy"].update({"readable": not doc["error"], "missing_sections": doc["missing"]})
        if doc["error"]:
            warnings.append(f"strategy.path: {doc['error']}" + (" — при включённом стратеге выдача и выпуск остановятся" if st["enabled"] else ""))
        elif doc["missing"]:
            warnings.append(f"strategy.path: в {st['path']} нет разделов {', '.join('«' + x + '»' for x in doc['missing'])} "
                            "(заголовок Markdown с этим словом) — стратег судит по неполному документу")
    rd = cfg.rnd
    kz = cfg.kaizen
    report["kaizen"] = {"enabled": kz["enabled"], "out_dir": kz["out_dir"], "max_cards": kz["max_cards"],
                        "returns_threshold": kz["returns_threshold"]}
    if capacity_on(cfg):
        report["capacity"] = {"cmd": cfg.capacity["cmd"], "every_minutes": cfg.capacity["every_minutes"]}
        try:
            proc = subprocess.run(["/bin/sh", "-c", cfg.capacity["cmd"]], cwd=str(cfg.root), capture_output=True, text=True,
                                  timeout=float(cfg.capacity["timeout_seconds"]))
            if proc.returncode != 0:
                raise ValueError(f"код {proc.returncode}: {clip(collapse(proc.stderr or proc.stdout), 160)}")
            report["capacity"]["reading"] = capacity_parse(proc.stdout.strip())
        except (OSError, ValueError, subprocess.TimeoutExpired) as error:
            warnings.append(f"capacity.cmd: {clip(error, 200)} — запас не проверяется, выпуск не придерживается")
    report["rnd"] = {"enabled": rd["enabled"], "charter": rd["charter"], "out_dir": rd["out_dir"],
                     "notebooks_dir": rd["notebooks_dir"], "max_cards": rd["max_cards"]}
    if rd["charter"] or rd["enabled"]:
        ch = rnd_charter(cfg)
        report["rnd"].update({"readable": not ch["error"], "missing_sections": ch["missing"], "studies": len(ch["studies"])})
        tail = " — при включённой лаборатории исследования не запускаются" if rd["enabled"] else ""
        if ch["error"]:
            warnings.append(f"rnd.charter: {ch['error']}{tail}")
        else:
            if ch["missing"]:
                warnings.append(f"rnd.charter: в {rd['charter']} нет разделов {', '.join('«' + x + '»' for x in ch['missing'])} "
                                "(заголовок Markdown с этим словом) — лаборатория работает по неполному уставу")
            if not ch["studies"]:
                warnings.append(f"rnd.charter: в {rd['charter']} нет нумерованного списка исследований под заголовком "
                                "«Исследования» — очередь исследований пуста" + tail)
    if rd["enabled"] and not cfg.strategy.get("enabled"):
        warnings.append("rnd включён без [strategy]: предложения лаборатории проходят только паузу владельца "
                        "(limits.plan_grace_minutes), стратег их не сверяет")
    if cfg.resources:
        report["resources"] = []
        for r in cfg.resources:
            item = {"name": r["name"], "capacity": r["capacity"], "idle_stop_minutes": r["idle_stop_minutes"],
                    "retry_stop_minutes": r["retry_stop_minutes"], "cleanup_minutes": r["cleanup_minutes"]}
            for key in ("start_cmd", "stop_cmd", "check_cmd", "cleanup_cmd"):
                cmd = r[key]
                item[key] = bool(cmd)
                if not cmd:
                    continue
                try:
                    first = (shlex.split(cmd) or [""])[0]
                except ValueError as error:
                    warnings.append(f"resources.{r['name']}.{key} не разбирается как команда оболочки: {error}")
                    continue
                if not (shutil.which(first) or (cfg.root / first).is_file()):
                    warnings.append(f"resources.{r['name']}.{key}: «{first}» не найден в PATH и в корне проекта")
            if r["start_cmd"] and not r["check_cmd"]:
                warnings.append(f"resources.{r['name']}: start_cmd без check_cmd — поднят ли ресурс, видно только по "
                                "последнему запуску из слота; поднятый вручную ресурс будет запущен ещё раз")
            if r["stop_cmd"] and not r["check_cmd"]:
                warnings.append(f"resources.{r['name']}: stop_cmd без check_cmd — технолог закрывает, не проверив, поднят ли ресурс")
            if r["start_cmd"] and not r["stop_cmd"]:
                warnings.append(f"resources.{r['name']}: start_cmd без stop_cmd — поднятый ресурс не закроется после простоя")
            if r["stop_cmd"] and not r["start_cmd"]:
                warnings.append(f"resources.{r['name']}: stop_cmd без start_cmd — закрытый после простоя ресурс слот сам не поднимет")
            if not r["hint"]:
                warnings.append(f"resources.{r['name']}: hint пуст — в брифе не сказано, что запускать через слот")

            report["resources"].append(item)
    report["warnings"] = warnings
    print(json.dumps(report, ensure_ascii=False, indent=1))
    return 0 if report.get("board_ok") and report["worker_bin"] else 1


# ───────────────────────────── CLI ───────────────────────────────────

def slot_main(args, command: list[str] | None) -> int:
    """``slot``: every own failure is 125 (config included), so it never looks like the wrapped command's exit code."""
    try:
        cfg = require_config(args.config)
        if args.status:
            print(json.dumps(slot_status(cfg, args.name), ensure_ascii=False, indent=1))
            return 0
        if command is None:
            raise LeanError("нет команды: lean.py slot <имя> [--timeout МИН] -- <команда …>", SLOT_ERROR_CODE)
        return slot_run(cfg, args.name, command, args.timeout, args.klass or "")
    except LeanError as error:
        print(f"lean slot: {error}", file=sys.stderr, flush=True)
        return SLOT_ERROR_CODE
    except Exception as error:  # noqa: BLE001 - an own crash is still "slot failed", not the command's code
        print(f"lean slot: {type(error).__name__}: {error}", file=sys.stderr, flush=True)
        return SLOT_ERROR_CODE


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    command = None
    if "slot" in argv and "--" in argv and argv.index("slot") < argv.index("--"):
        cut = argv.index("--")  # everything after the first "--" is the wrapped command, untouched by argparse
        argv, command = argv[:cut], argv[cut + 1:]
    ap = argparse.ArgumentParser(prog="lean.py", description="Claude Booster lean: task-to-release conveyor")
    ap.add_argument("--config", help="path to .claude/lean.toml (default: search upwards from cwd)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("init")
    p.add_argument("--root")
    p.add_argument("--name")
    p.add_argument("--board-url", help="existing project board with a compatible /api/workspace, e.g. http://127.0.0.1:PORT")
    p.add_argument("--port", type=int, help="port for the built-in board (default 18800)")
    p.add_argument("--accounts", nargs="*", help="CODEX_HOME folders for executors")
    p.add_argument("--probe-ui")
    p.add_argument("--probe-api")
    p.add_argument("--enforce", action="store_true")
    p.add_argument("--agents-md", action="store_true", help="append a pointer to AGENTS.md")
    p.add_argument("--force", action="store_true")
    p = sub.add_parser("start")
    p.add_argument("--foreground", action="store_true")
    p = sub.add_parser("stop")
    p.add_argument("--kill", action="store_true", help="also terminate executors and probes this technologist started")
    p = sub.add_parser("kill")
    p.add_argument("run_id", nargs="?", help="run id from status; omit to stop all own runs")
    p = sub.add_parser("status")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("agents")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("run")
    p.add_argument("--once", action="store_true")
    p = sub.add_parser("task")
    p.add_argument("title")
    p.add_argument("--id")
    p.add_argument("--criterion")
    p.add_argument("--priority")
    p.add_argument("--due")
    p.add_argument("--tags", nargs="*")
    p.add_argument("--kind", help="вид работы: change (по умолчанию) | check | doc | ops")
    p.add_argument("--actor")
    p = sub.add_parser("brief")
    p.add_argument("task_id")
    p.add_argument("--role", default="executor", choices=["executor", "ui", "api", "result", "news", "release"])
    sub.add_parser("doctor")
    p = sub.add_parser("news-backfill")
    p.add_argument("--since", required=True, help="ISO 8601: catch-up news cards for releases since then")
    p = sub.add_parser("strategy-audit")
    p.add_argument("--since", required=True, help="ISO 8601: released cards since then, checked against [strategy] path")
    p.add_argument("--dry-run", action="store_true", help="print the strategist brief, start nothing")
    p = sub.add_parser("kaizen", help="loss analysis of past incidents: kaizen --replay --since ISO [--dry-run] [--brief]")
    p.add_argument("--replay", action="store_true", help="collect past incidents from events.jsonl and state, run the agent now")
    p.add_argument("--since", help="ISO 8601: incidents at or after this time")
    p.add_argument("--dry-run", action="store_true", help="run the agent, write nothing to the board: cards are only printed")
    p.add_argument("--brief", action="store_true", help="print the brief, start nothing")
    p.add_argument("--max", type=int, help=f"incidents in the run (default {KAIZEN_REPLAY_MAX}, up to {KAIZEN_INCIDENTS_LIMIT})")
    p = sub.add_parser("reap", help="processes finished runs left running: reap [--dry-run] (list only with --dry-run)")
    p.add_argument("--dry-run", action="store_true", help="only list the candidates, stop nothing")
    p = sub.add_parser("slot", help="run a command in a place of a shared [[resources]] entry: slot NAME [--timeout MIN] -- CMD...")
    p.add_argument("name")
    p.add_argument("--timeout", type=float, help=f"minutes to wait for a place (default {SLOT_TIMEOUT_MINUTES}); exit {SLOT_TIMEOUT_CODE}")
    p.add_argument("--status", action="store_true", help="print capacity, holders, queue, up, idle seconds as JSON")
    p.add_argument("--class", dest="klass", choices=list(SLOT_CLASSES),
                   help="queue class (default: role prefix of LEAN_RUN_ID; release > probe > other)")
    try:
        args = ap.parse_args(argv)
    except SystemExit as error:
        if "slot" in argv[:3]:
            return SLOT_ERROR_CODE if error.code else 0
        raise
    if args.cmd == "slot":
        return slot_main(args, command)
    try:
        if args.cmd == "init":
            return init(args)
        cfg = require_config(args.config)
        if args.cmd == "start":
            return start(cfg, args.foreground)
        if args.cmd == "stop":
            return stop(cfg, args.kill)
        if args.cmd == "kill":
            print(json.dumps({"killed": kill_runs(cfg, args.run_id)}, ensure_ascii=False))
            return 0
        if args.cmd == "status":
            return status(cfg, args.json)
        if args.cmd == "agents":
            return agents_cmd(cfg, args.json)
        if args.cmd == "run":
            return run_loop(cfg, args.once)
        if args.cmd == "task":
            return add_task(cfg, args)
        if args.cmd == "brief":
            return show_brief(cfg, args.task_id, args.role)
        if args.cmd == "doctor":
            return doctor(cfg)
        if args.cmd == "news-backfill":
            return news_backfill(cfg, args.since)
        if args.cmd == "strategy-audit":
            return strategy_audit(cfg, args.since, args.dry_run)
        if args.cmd == "reap":
            return reap_cmd(cfg, args.dry_run)
        if args.cmd == "kaizen":
            if not args.replay or not args.since:
                raise LeanError("kaizen: нужен --replay --since <ISO 8601> (живой разбор идёт сам при [kaizen] enabled = true)", 2)
            return kaizen_replay(cfg, args.since, args.dry_run, args.brief, args.max)
    except LeanError as error:
        print(str(error), file=sys.stderr)
        return error.code
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
