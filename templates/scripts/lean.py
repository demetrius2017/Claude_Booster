#!/usr/bin/env python3
"""Claude Booster lean: the technologist that runs a project's task-to-release conveyor.

Purpose
-------
Turn a project's board into a lean production line. Rules live in mechanics, not
in prose that agents re-read: the technologist watches the board, keeps work in
progress within limits, hands one card at a time to a fresh short-lived
executor, launches independent UI and backend probes when a card is ready,
returns a card to work when a probe fails, blocks a release without passing
probes, parks holds that name neither a human nor a date, reopens holds the
executor placed on itself (once), collects every question to people in one
inbox grouped by addressee with overdue escalation, raises an andon when the
line stands idle longer than ``limits.idle_minutes``, and triggers the release
news. Each executor
starts with a small brief generated from the card, so no long-lived context
accumulates.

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
    lean.py task   TITLE --criterion TEXT [--id ID] [--priority P1] [--due ISO]
    lean.py brief  TASK_ID [--role executor|ui|api|news]   print the brief that would be sent
    lean.py doctor                      check board, codex, accounts, config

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
LEAN_BRIEF, LEAN_LAST, LEAN_RUN_DIR, LEAN_BOARD_URL, LEAN_PROJECT_ROOT, LEAN_ROLE;
to the news publisher: LEAN_TASK_ID, LEAN_NEWS_DRAFT, LEAN_CANDIDATE.
Files: ``<project>/.claude/lean.toml``; state under
``$XDG_STATE_HOME/claude-booster/lean/<sha256(project)>`` (state.json,
events.jsonl, lock, runs/<id>/{brief.md,stdout.log,last.md});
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

    def enforced(self, action: str) -> bool:
        if action == "notes":
            return bool(self.enforce_overrides.get("notes", True))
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
              "plan_grace_minutes": 30}
    limits.update(raw.get("limits", {}))
    limits.setdefault("plan_after_minutes", limits["idle_minutes"])  # default: plan as soon as the idle andon fires
    for key in ("idle_minutes", "escalate_hours", "agent_quiet_minutes", "agents_recent_hours", "release_wait_minutes",
                "plan_after_minutes", "plan_cooldown_minutes"):
        value = limits[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not value > 0:
            raise LeanError(f"limits.{key} должен быть положительным числом, сейчас {value!r}", 2)
    for key in ("agents_note_minutes", "plan_grace_minutes"):
        value = limits[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
            raise LeanError(f"limits.{key} должен быть неотрицательным числом, сейчас {value!r}", 2)
    value = limits["plan_per_day"]
    if type(value) is not int or value < 1:
        raise LeanError(f"limits.plan_per_day должен быть целым числом от 1, сейчас {value!r}", 2)
    aliases = board.get("executor_aliases", [])
    if not isinstance(aliases, list) or not all(isinstance(x, str) and x.strip() for x in aliases):
        raise LeanError(f"board.executor_aliases должен быть списком непустых строк, сейчас {aliases!r}", 2)
    executors = {"kind": "codex", "accounts": [], "model": "", "reasoning_effort": "",
                 "extra_args": ["--dangerously-bypass-approvals-and-sandbox", "--skip-git-repo-check"],
                 "custom_command": "", "cooldown_minutes": 120, "pass_env": []}
    executors.update(raw.get("executors", {}))
    probes = {"ui": "", "api": "", "accounts": [], "kind": "", "custom_command": "", "required": ["ui", "api"],
              "extra_args": None, "model": "", "reasoning_effort": ""}
    probes.update(raw.get("probes", {}))
    if probes.get("extra_args") is None:
        probes["extra_args"] = list(executors.get("extra_args") or [])
    news = {"enabled": True, "publish_cmd": "", "verify_url": "", "template": ""}
    news.update(raw.get("news", {}))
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
    cfg_raw["people"] = load_people(raw.get("people"))
    cfg_raw["agents"] = load_agents(raw.get("agents"))
    exec_match = executor_patterns_for(cfg_raw["board"]["executor_aliases"])[0]
    for name, forms in cfg_raw["people"].items():
        for form in forms:
            if exec_match.match(form):
                raise LeanError(f"people.{name}: «{form}» начинается с имени исполнителя — такой адресат считался бы "
                                "исполнителем; уберите имя из board.executor_aliases или из [people]", 2)
    return Config(
        path=path, root=root, name=project.get("name") or root.name, adapter=adapter, url=url, port=port,
        actor=board.get("actor") or ACTOR_DEFAULT, enforce=bool(board.get("enforce", False)),
        enforce_overrides=raw.get("enforce", {}), poll_seconds=int(board.get("poll_seconds", 30)),
        limits=limits, executors=executors, probes=probes, news=news, standard_text=standard_text,
        authorizations=list(raw.get("authorizations", {}).get("rules", [])), raw=cfg_raw,
        planner=load_planner(raw.get("planner")),
    )


PLANNER_DEFAULTS = {"enabled": False, "sources": [], "max_cards": 2, "tag": "предложено конвейером"}


def load_planner(value: Any) -> dict:
    """[planner]: {enabled, sources, max_cards, tag}. Refuses (code 2) a non-table, unknown keys, a non-bool enabled,
    sources that are not project-relative strings (absolute or escaping the root via ".."), max_cards outside 1..5
    and an empty tag. A missing source file is not an error here: doctor warns, the brief lists it as missing."""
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
        return self._get("/api/workspace")

    def task(self, task_id: str) -> dict | None:
        try:
            return self._get(f"/api/workspace?task={quote(task_id, safe='')}")
        except LeanError as error:
            if "HTTP 404" in str(error):
                return None
            raise

    def write(self, kind: str, key: str, fields: dict, version: int | None = None, actor: str | None = None) -> dict:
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
                     "idle_since": None, "awaiting_release": {}}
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
    ``updated_at`` and the stdout.log mtime. One source for the stall-kill rule and the health indicator."""
    started = parse_ts(r.get("started_at")) or now_
    signals = [started]
    if task and parse_ts(task.get("updated_at")):
        signals.append(parse_ts(task["updated_at"]))
    try:
        signals.append(datetime.fromtimestamp((Path(r["dir"]) / "stdout.log").stat().st_mtime, timezone.utc))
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


def visible_tasks(data: dict, cfg: Config) -> list:
    """Board cards the technologist manages: open/released statuses minus limits.ignore_tasks/ignore_workstreams.
    The one filter for assess() and the agent health board, so the stall-kill rule and the indicator read the same cards."""
    ignore_ids = set(cfg.limits.get("ignore_tasks") or [])
    ignore_streams = set(cfg.limits.get("ignore_workstreams") or [])
    return [t for t in data.get("tasks", []) if (t.get("status") in OPEN_STATUSES or t.get("status") in {"released", "done"})
            and t.get("id") not in ignore_ids and (t.get("workstream") or "") not in ignore_streams]


def assess(data: dict, cfg: Config, state: State) -> Assessment:
    tasks = visible_tasks(data, cfg)
    entries = data.get("entries", [])
    audits = [e for e in entries if e.get("kind") == "audit"]
    by_id = {t["id"]: t for t in tasks}
    now_ = now()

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
            if t.get("status") == "in_progress" and not rec.get("started_at"):
                rec["started_at"] = t.get("updated_at") or iso(now_)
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

    # Probes per task per candidate, attributed by the audit's own fields (the id only names the kind).
    probes_by_task: dict = {}
    for a in audits:
        aid = a.get("id", "")
        if not aid.startswith("probe-"):
            continue
        kind = aid.split("-", 2)[1]
        tid = a.get("task_id") or ""
        cand = str(a.get("candidate") or "").strip()
        if kind in {"ui", "api"} and tid:
            probes_by_task.setdefault(tid, {}).setdefault(cand, {})[kind] = a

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

    # FAIL audits on ready/released cards -> return to work.
    fails = []
    owner_wait: dict = {}  # ready card id -> "release" (all probes PASS) | "probes" (ran, not confirmed): waits for the owner
    for a in audits:
        if a.get("verdict") != "FAIL":
            continue
        t = by_id.get(a.get("task_id") or "")
        if not t or t["status"] not in {"ready", "released"}:
            continue
        key = f"{t['id']}:{a['id']}"
        if key in state.data["returns"]:
            continue
        first_seen = parse_ts(seen.get(t["id"], {}).get("first_seen"))
        audit_at = parse_ts(a.get("updated_at"))
        if first_seen and audit_at and audit_at < first_seen:
            continue  # pre-conveyor audit: history, not a new signal
        returns_so_far = int(state.data["dispatched"].get(t["id"], {}).get("returns", 0))
        if returns_so_far >= int(cfg.limits["max_returns"]):
            cap_key = f"return-cap:{t['id']}:{a['id']}"
            if t["status"] == "ready":
                owner_wait[t["id"]] = "probes"  # repeated FAIL past max_returns: the owner decides, not the line
            if cap_key not in state.data["returns"]:
                actions.append({"type": "probe_blocked", "task_id": t["id"], "key": cap_key, "candidate": t.get("candidate", ""),
                                "why": f"{returns_so_far} возвратов по карточке, FAIL {a['id']} повторился"})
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
    old_awaiting = state.data.get("awaiting_release") if isinstance(state.data.get("awaiting_release"), dict) else {}
    awaiting_now: dict = {}
    for t in sorted(ready, key=prio_key):
        cand = str(t.get("candidate") or "").strip()
        if not cand:
            violations.append(f"{t['id']}: готово к проверке без поля candidate (точная версия)")
            continue
        if re.search(r"\s", cand):
            violations.append(f"{t['id']}: candidate должен быть одним идентификатором (коммит/образ), сейчас проза: {cand[:40]}")
            continue
        have = probes_by_task.get(t["id"], {}).get(cand, {})
        pending = [k for k in required if k not in have]
        running = [r for r in running_probes if r.get("task_id") == t["id"] and r.get("candidate") == cand]
        attempted = state.data["probes"].get(f"{t['id']}:{cand}", [])
        if any(have.get(k, {}).get("verdict") == "FAIL" for k in required) and f"{t['id']}:{have[next(k for k in required if have.get(k, {}).get('verdict') == 'FAIL')]['id']}" in state.data["returns"]:
            key = f"same-candidate:{t['id']}:{cand}"
            owner_wait[t["id"]] = "probes"
            if key not in state.data["returns"]:
                actions.append({"type": "probe_blocked", "task_id": t["id"], "key": key, "candidate": cand,
                                "why": f"карточка снова готова на той же версии {cand} после FAIL"})
            continue
        for k in pending:
            if any(r["role"] == f"probe-{k}" for r in running) or k in attempted:
                continue
            if probe_budget <= 0 or not accounts_ok:
                violations.append(f"{t['id']}: проба {k} ждёт свободного слота проб")
                continue
            probe_budget -= 1
            actions.append({"type": "probe", "task_id": t["id"], "candidate": cand, "probe": k,
                            "why": f"карточка готова на {cand}, проба {k} не проводилась"})
        if required and all(have.get(k, {}).get("verdict") == "PASS" for k in required):
            # Released-awaiting: remembered per task:candidate; release_ok is an action only when first observed.
            key = f"{t['id']}:{cand}"
            owner_wait[t["id"]] = "release"
            prev = old_awaiting.get(key) if isinstance(old_awaiting.get(key), dict) else None
            since = parse_ts((prev or {}).get("since")) or now_
            awaiting_now[key] = {"task_id": t["id"], "candidate": cand, "since": iso(since)}
            if prev is None:
                actions.append({"type": "release_ok", "task_id": t["id"], "candidate": cand,
                                "why": "обе пробы PASS: карточку можно выпускать"})
    state.data["awaiting_release"] = awaiting_now  # a card that left ready or changed candidate is dropped here

    # Released without passing probes -> gate our own cards; only report the others.
    for t in tasks:
        if t["status"] not in {"released", "done"}:
            continue
        cand = str(t.get("candidate") or "").strip()
        have = probes_by_task.get(t["id"], {}).get(cand, {}) if cand else {}
        missing = [k for k in required if have.get(k, {}).get("verdict") != "PASS"]
        observed_release = seen.get(t["id"], {}).get("prev_status") in {"open", "in_progress", "ready", "hold", "not_verified"}
        ours = t["id"] in state.data["dispatched"] or any(k.startswith(f"{t['id']}:") for k in state.data["probes"])
        if required and missing and observed_release:
            key = f"gate:{t['id']}:{cand or 'none'}"
            if key in state.data["returns"]:
                pass
            elif ours and t["status"] == "released":
                actions.append({"type": "gate", "task_id": t["id"], "key": key, "candidate": cand,
                                "why": "выпущено без PASS проб: " + ", ".join(missing) + (" и без candidate" if not cand else "")})
            else:
                violations.append(f"{t['id']}: {t['status']} без PASS проб ({', '.join(missing)}) — карточка вне конвейера, статус не меняю")
        # News after release.
        if t["status"] == "released" and cfg.news.get("enabled", True) and not t.get("news") and t["id"] not in state.data["news"] \
                and observed_release:
            if not required or not missing:
                actions.append({"type": "news", "task_id": t["id"], "candidate": cand, "why": "выпуск без новости"})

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
        if required and attempted >= set(required) and not all(have.get(k, {}).get("verdict") == "PASS" for k in required) \
                and not any(have.get(k, {}).get("verdict") == "FAIL" for k in required):
            unverified = [k for k in required if have.get(k, {}).get("verdict") != "PASS"]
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
    for t in queue:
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
        if str(t.get("proposed_by") or "").endswith("-planner") or pc is not None:
            if pc is not None and not str(t.get("proposed_by") or "").endswith("-planner"):
                violations.append(f"{t['id']}: карточка создана во время запуска планировщика без proposed_by — держу паузу как для предложения")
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
        dispatchable.append(t)
    # Dispatch: free slot -> first queue card, pull not push (no dispatch while the check column is full).
    free = min(lim_ip - len(in_progress), exec_budget)
    if free > 0 and dispatchable and len(ready) >= lim_ready:
        violations.append(f"Очередь ждёт ({len(dispatchable)}): колонка проверки полна ({len(ready)}/{lim_ready})")
    elif free > 0 and dispatchable and accounts_ok:
        t = dispatchable[0]
        actions.append({"type": "dispatch", "task_id": t["id"], "why": f"свободен слот ({len(in_progress)}/{lim_ip}), первая в очереди"})
    elif free <= 0 and dispatchable:
        violations.append(f"Очередь ждёт ({len(dispatchable)}): слот занят {', '.join(x['id'] for x in in_progress) or 'исполнителем'}")
    # Stalled executors.
    for rid, r in state.data["runs"].items():
        if r.get("status") != "running":
            continue
        _last, minutes, hard = run_signals(r, by_id.get(r.get("task_id") or ""), now_)
        if r.get("role") in {"executor", "planner"} and (minutes > float(cfg.limits["stall_minutes"]) or hard > float(cfg.limits["max_minutes"])):
            who = "исполнитель без записи на доску" if r.get("role") == "executor" else "планировщик без вывода"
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

    # Andon: nothing flows (no card in work, no ready card the line still works on, nothing dispatchable, no live run)
    # for longer than idle_minutes. Ready cards waiting only for the owner, planner proposals in their grace window and
    # a live planner run are not flow: the idle clock keeps running (the planner's own guards keep it to one run).
    running_any = any(r.get("status") == "running" and r.get("role") != "planner" for r in state.data["runs"].values())
    flowing_ready = [t for t in ready if t["id"] not in owner_wait]
    # Queue work counts as flow only while it can be pulled: behind a full check column it stands like everything else.
    ready_full = len(ready) >= lim_ready
    pullable = dispatchable if not ready_full else []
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
    probe_waits = sum(1 for v in owner_wait.values() if v == "probes")
    awaiting = []
    for rec in awaiting_now.values():
        since = parse_ts(rec["since"]) or now_
        awaiting.append({**rec, "minutes": max(0, int((now_ - since).total_seconds() // 60)), "since_hm": local_hm(since, now_)})
    awaiting.sort(key=lambda x: (-x["minutes"], x["task_id"]))
    release_wait = float(cfg.limits["release_wait_minutes"])
    overdue_release = [x for x in awaiting if now_ - parse_ts(x["since"]) > timedelta(minutes=release_wait)]
    andon_release = bool(overdue_release)
    head = []
    if andon_release:
        head.append("АНДОН: проверено и ждёт решения о выпуске: "
                    + "; ".join(f"{x['task_id']} с {x['since_hm']} ({x['minutes']} мин)" for x in overdue_release))
    if andon:
        head.append(f"АНДОН: линия стоит {str(idle_minutes // 60) + ' ч' if idle_minutes >= 60 else 'менее часа'} — {'очередь не может двигаться' if dispatchable else 'нет работы в очереди'}; причины: удержаний у людей {hold_asks}, "
                    f"на себя {len(self_holds)}, без критерия {criterion_asks}, отложено {len(deferred)}, ждут вашего решения о выпуске {release_waits}"
                    + (f", ждут решения по пробам {probe_waits}" if probe_waits else "")
                    + (f", предложено и ждёт паузы {len(proposed)}" if proposed else "")
                    + (f", очередь ждёт места в проверке {len(dispatchable)} (колонка {len(ready)}/{lim_ready})" if dispatchable else ""))
    # Planner: an empty line asks a one-off planner to propose next cards from the project's sources.
    planner_why = planner_gate(cfg, state, now_, idle_for, dispatchable, proposed, accounts_ok,
                               f"{len(ready)}/{lim_ready}" if ready_full else "")
    if planner_why is None:
        actions.append({"type": "plan", "why": f"линия стоит {fmt_minutes(idle_for.total_seconds() / 60)}, очередь пуста: "
                                               f"планировщик предложит до {cfg.planner['max_cards']} карточек"})
    if escalation:
        head.append(escalation)
    violations[:0] = head  # the line-level signals stay visible ahead of per-card violations

    # Board throughput: released/done cards by their released_at. A card that only carries updated_at counts by it
    # (for throughput only, never for lead time); a present but unparseable date is unknown and reported.
    released_24h = released_7d = released_unparsed = 0
    for t in tasks:
        if t["status"] not in {"released", "done"}:
            continue
        raw_at = str(t.get("released_at") or "").strip()
        at = parse_ts(raw_at) if raw_at else parse_ts(t.get("updated_at"))
        if at is None or at > now_ + timedelta(hours=1):
            released_unparsed += 1
            continue
        released_24h += (now_ - at) <= timedelta(hours=24)
        released_7d += (now_ - at) <= timedelta(days=7)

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
        "planner": planner_why or "запуск",
    }
    return Assessment(tasks, in_progress, ready, holds, holds_unparked, deferred, queue, asks, violations, actions,
                      probes_by_task, fails, metrics, ask_groups, awaiting, proposed)


def planner_gate(cfg: Config, state: State, now_: datetime, idle_for: timedelta | None, dispatchable: list,
                 proposed: list, accounts_ok: bool, ready_full: str = "") -> str | None:
    """None when a planner run may start now; otherwise why not (shown in metrics["planner"]). One run at a time,
    not before limits.plan_after_minutes of idle, limits.plan_cooldown_minutes after the last run, at most
    limits.plan_per_day runs in 24 h; never while the queue has dispatchable work or proposals in their grace window,
    nor while the check column is full (ready_full = "n/limit"): new cards could not be pulled. A failed start
    (state.data["plan_failures"]) counts like a run for the cooldown and the daily cap."""
    if not cfg.planner.get("enabled"):
        return "выключен"
    runs = [r for r in state.data["runs"].values() if isinstance(r, dict) and r.get("role") == "planner"]
    if any(r.get("status") == "running" for r in runs):
        return "уже работает"
    if ready_full:
        return f"колонка проверки полна ({ready_full}): новые карточки некуда тянуть"
    if dispatchable:
        return "в очереди есть работа"
    if proposed:
        return "предложенные карточки ждут паузы"
    if idle_for is None or idle_for < timedelta(minutes=float(cfg.limits["plan_after_minutes"])):
        return "линия не стоит достаточно долго"
    failures = state.data.get("plan_failures") if isinstance(state.data.get("plan_failures"), list) else []
    starts = [parse_ts(r.get("started_at")) for r in runs] + [parse_ts(f) for f in failures]
    starts = [s for s in starts if s is not None]
    if starts and now_ - max(starts) < timedelta(minutes=float(cfg.limits["plan_cooldown_minutes"])):
        return f"пауза после запуска {local_hm(max(starts), now_)}"
    if sum(1 for s in starts if now_ - s < timedelta(hours=24)) >= int(cfg.limits["plan_per_day"]):
        return f"исчерпан лимит {cfg.limits['plan_per_day']} запусков за сутки"
    if not accounts_ok:
        return "аккаунты на паузе"
    return None


# ───────────────────────────── briefs ────────────────────────────────

def card_block(t: dict) -> str:
    keep = ("id", "title", "status", "priority", "workstream", "criterion", "tags", "owner", "due", "candidate", "result",
            "blocker", "blocker_owner", "hold_resolution", "hold_verdict", "next", "evidence", "version")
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


def brief_executor(cfg: Config, t: dict, actor: str) -> str:
    return f"""# Задание конвейера · исполнитель · карточка {t['id']}
Проект {cfg.name}, корень {cfg.root}. Ты одноразовый исполнитель одной карточки. Когда карточка переведена в ready или hold, работа закончена: завершись.

## Карточка
{card_block(t)}

## Время
Лимит запуска {cfg.limits['max_minutes']} мин. Если {cfg.limits['stall_minutes']} мин нет ни записи на доску, ни вывода, запуск снимается. Записывай промежуточный итог в поле timing карточки при долгих шагах.

## Что сделать
1. Прочитай критерий карточки и её доказательства (только их). Сформулируй в одном абзаце, что изменится для пользователя и как это проверить на конкретном примере.
2. Сделай изменение в коде/данных проекта по правилам репозитория (AGENTS.md проекта). Собери точную версию: коммит, образ или сборку. Это поле candidate.
3. Проверь сам затронутый сценарий на точной версии и сохрани квитанцию с кодом выхода в outputs/lean/{t['id']}/.
4. Запиши на доску: status "ready", candidate, result (что сделано и как проверено), evidence (пути квитанций), next (что проверить пробам). Независимые пробы UI и бэкенда запустит конвейер, не ты.
5. Если не хватает факта или решения человека: status "hold", blocker (чего не хватает), blocker_owner (кто снимает), due (срок). Не придумывай обходную работу.

{authorizations_block(cfg)}
{api_block(cfg, t['id'], actor)}

## Стандарт
{cfg.standard_text}
"""


def probe_audit_id(kind: str, task_id: str, candidate: str) -> str:
    suffix = re.sub(r"[^0-9a-zA-Z._-]", "", candidate)[:24] or "x"
    return f"probe-{kind}-{task_id}-v{suffix}"[:96]


def brief_probe(cfg: Config, t: dict, kind: str, candidate: str, audit_id: str, actor: str) -> str:
    command = cfg.probes.get(kind) or ""
    what = {"ui": "пользовательский интерфейс: открой реальный экран на точной версии и пройди сценарий критерия как пользователь, с сохранением и повторным открытием, где применимо",
            "api": "бэкенд: вызови реальные точки входа, проверь данные, коды ответов и побочные эффекты на точной версии"}[kind]
    cmd = f"\nОбязательная команда пробы (запусти и приложи вывод и код выхода):\n```\n{command}\n```\n" if command else ""
    return f"""# Задание конвейера · независимая проба {kind.upper()} · карточка {t['id']} · версия {candidate}
Проект {cfg.name}, корень {cfg.root}. Ты независимый аудитор. Исполнитель заявил готовность; твоя задача опровергнуть её. Проверяй {what}. Не чини код и не меняй карточку.
{cmd}
## Карточка
{card_block(t)}

## Что сделать
1. Убедись, что проверяешь именно версию {candidate}. Если версия не та или недоступна, вердикт "НЕ ПРОВЕРЕНО" с точным условием.
2. Пройди сценарий критерия и один контрпример (прежнее корректное поведение не сломано). Сохрани квитанцию (вывод, код выхода, скриншот) в outputs/lean/{t['id']}/probe-{kind}/.
3. Запиши ровно одну запись аудита: POST {cfg.url}/api/workspace с JSON
   {{"kind":"audit","id":"{audit_id}","actor":"{actor}","fields":{{"title":"Проба {kind.upper()} · {clip(t.get('title',''),60)}","task_id":"{t['id']}","probe":"{kind}","candidate":"{candidate}","criterion":"<критерий, до 320>","verdict":"PASS|FAIL|НЕ ПРОВЕРЕНО","timing":"<когда, до 160>","result":"<факт, до 600>","body":"<шаги и ожидание, до 1200>","next":"<что исправить или подтвердить, до 320>","evidence":["outputs/lean/{t['id']}/probe-{kind}/..."]}}}}
   FAIL только с воспроизведением: шаги, ожидание, факт. PASS только с квитанцией на точной версии.
"""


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


PLAN_CARDS_LIMIT = 40          # existing cards listed in the planner brief (the rest are counted)
PLAN_CARDS_CHARS = 2200


def brief_planner(cfg: Config, data: dict, a: Assessment, actor: str) -> str:
    """Brief for a one-off planner on an empty line: read the sources, propose up to planner.max_cards open cards."""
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
    return f"""# Задание конвейера · планировщик · пустая очередь
Проект {cfg.name}, корень {cfg.root}. Очередь пуста и линия стоит. Ты одноразовый планировщик: предложи до {pl.get('max_cards', 2)} следующих карточек, которые двигают продукт по источникам ниже, и завершись. Код не меняй.

## Источники (прочитай их)
{chr(10).join(sources) or "- не заданы: опирайся на README проекта"}

## Карточки на доске (не дублируй их смысл)
{chr(10).join(lines) or "- нет"}

## Вопросы людям сейчас
Всего {len(a.asks)}: {asks}

## Правила
1. Каждая карточка — POST {cfg.url}/api/workspace с JSON {{"kind":"task","id":"<новый латинский id>","actor":"{actor}","version":0,"fields":{{"title":"<ясное название>","status":"open","priority":"P1|P2|P3","workstream":"<если очевидно>","criterion":"<до 320: что изменится для пользователя и как проверить>","tags":["{tag}"],"proposed_by":"{actor}","proposed_at":"{stamp}"}}}}. proposed_at — ровно эта строка; version 0 — только создание; занятый id возьми другой.
2. Не больше {pl.get('max_cards', 2)} карточек: лишние конвейер не выдаст и отдаст владельцу. Не дублируй смысл существующих карточек и не меняй другие карточки.
3. Не предлагай работу, которой нужны деньги владельца, окно на рабочем сервере или реальные заявки: такое — вопрос владельцу в заметке lean-plan.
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
    idx = state.data.setdefault("rr", {}).get("all", 0)
    chosen = pool[idx % len(pool)]
    state.data["rr"]["all"] = idx + 1
    return chosen


def worker_argv(cfg: Config, role: str, brief_path: Path, last_path: Path, run_dir: Path) -> tuple[list[str], dict]:
    kind = (cfg.probes.get("kind") if role.startswith("probe") else "") or cfg.executors.get("kind", "codex")
    allowed = set(MIN_ENV) | set(cfg.executors.get("pass_env") or [])
    env = {k: v for k, v in os.environ.items() if k in allowed or k.startswith("LEAN_")}
    env.update({"LEAN_BRIEF": str(brief_path), "LEAN_LAST": str(last_path), "LEAN_RUN_DIR": str(run_dir),
                "LEAN_BOARD_URL": cfg.url, "LEAN_PROJECT_ROOT": str(cfg.root), "LEAN_ROLE": role})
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


def spawn(cfg: Config, state: State, role: str, task: dict, brief: str, **meta) -> str:
    for r in state.data["runs"].values():
        if r.get("status") == "running" and r.get("task_id") == task["id"] and r.get("role") == role:
            raise LeanError(f"Для {task['id']} уже работает {role}")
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
        if argv[0] != "claude":
            env["CODEX_HOME"] = account
        with out_path.open("ab") as out, brief_path.open("rb") as stdin:
            proc = subprocess.Popen(argv, stdin=stdin, stdout=out, stderr=subprocess.STDOUT,
                                    cwd=str(cfg.root), env=env, start_new_session=True)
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


def kill_run(state: State, run_id: str, why: str) -> None:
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
    elif hard > float(cfg.limits["max_minutes"]):  # assess() removes any role past max_minutes
        level, indicator, over = "red", f"🔴 дольше лимита {fmt_minutes(hard)}", True
    if r.get("kill_requested") and pid_ok:
        indicator += " · снимается"
    return {"kind": "run", "id": run_id, "name": r.get("role", "?"), "role": r.get("role", "?"),
            "task_id": r.get("task_id") or "", "account": os.path.basename(str(r.get("account") or "")) or "—",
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


def agents_note(rows: list[dict], now_: datetime | None = None) -> tuple[dict, str]:
    """Journal note lean-agents (fields) and its digest. Lines carry absolute times only, so a throttled note is
    never stale; the message clip shrinks with the number of agents so as many whole lines as possible fit in 500."""
    now_ = now_ or now()
    c = health_counts(rows)
    title = f"Агенты · 🟢 {c['green']} 🟡 {c['yellow']} 🔴 {c['red']}" + (f" ⏸ {c['waiting']}" if c["waiting"] else "") \
        + (f" ⚫ {c['dead']}" if c["dead"] else "") + (f" ⚪ {c['nodata']}" if c["nodata"] else "")
    live = [r for r in rows if r["kind"] in {"run", "watch"}]  # already in urgency order, waiting first
    heads = [" · ".join([note_label(r, now_), r["role"] if r["kind"] == "run" else r["name"]] + ([r["task_id"]] if r.get("task_id") else []))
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
                             for r in rows if r["kind"] != "technologist"], ensure_ascii=False))
    return fields, digest


def write_agents(cfg: Config, state: State, board: Any, rows: list[dict], now_: datetime) -> None:
    """outputs/lean/agents.md every tick; the lean-agents note throttled by limits.agents_note_minutes."""
    cfg.outputs_dir.mkdir(parents=True, exist_ok=True)
    (cfg.outputs_dir / "agents.md").write_text(health_markdown(rows, cfg, now_), encoding="utf-8")
    if not cfg.enforced("notes"):
        return
    fields, digest = agents_note(rows, now_)
    upsert_note(state, board, "lean-agents", fields, float(cfg.limits["agents_note_minutes"]), digest)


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
    for run_id, r in list(state.data["runs"].items()):
        if r.get("status") != "running" or alive(int(r["pid"]), r.get("expect", "")):
            continue
        run_dir = Path(r["dir"])
        out = tail(run_dir / "stdout.log", 4000)
        r["usage"] = codex_usage(run_dir / "stdout.log")
        r["status"] = "killed" if r.get("kill_requested") else "exited"
        r["ended_at"] = iso()
        if QUOTA_RE.search(out):
            until = now() + timedelta(minutes=int(cfg.executors.get("cooldown_minutes", 120)))
            state.data["accounts"][r["account"]] = {"cooldown_until": iso(until), "why": "лимит аккаунта"}
            r["quota"] = True
        tid = r.get("task_id")
        task = next((t for t in data.get("tasks", []) if t["id"] == tid), None)
        effect = ""
        if r["role"] == "executor":
            effect = f"статус {task.get('status')}" if task else "карточка не найдена"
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
                        "title": f"Проба {kind.upper()} · {clip(task.get('title',''),60)}", "task_id": tid, "probe": kind,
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
        r["effect"] = effect
        state.event("exit", run_id=run_id, role=r["role"], task_id=tid, effect=effect, quota=bool(r.get("quota")),
                    tail=clip(out.replace("\n", " ")[-200:], 200))
        # Short receipt on the board (only when the conveyor acts; in observe mode receipts stay in state).
        if cfg.enforced("receipts") if "receipts" in cfg.enforce_overrides else cfg.enforce:
            try:
                board.write("journal", f"lean-run-{run_id}"[:96], {
                    "title": f"Конвейер · {r['role']} · {clip(task.get('title','') if task else (tid or 'пустая очередь'), 50)}",
                    "task_id": tid, "timing": f"{r['started_at'][11:16]}–{r['ended_at'][11:16]}",
                    "result": clip(f"Запуск {r['role']} завершён. Эффект: {effect}. Аккаунт {os.path.basename(r['account'])}."
                                   + (f" Токены: вход {r['usage']['input_tokens']}, выход {r['usage']['output_tokens']}, ходов {r['usage']['turns']}." if r.get("usage", {}).get("turns") else ""), 600),
                    "next": clip("Повтор запланирован." if r.get("retry") else "", 320),
                })
            except LeanError as error:
                state.event("error", what="receipt", error=str(error))
    return current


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


# ───────────────────────────── actions ───────────────────────────────

STATUS_ACTIONS = {"park", "unpark", "return", "gate", "dispatch", "redispatch", "probe_blocked", "reopen"}


def apply(cfg: Config, state: State, board: Board, data: dict, a: Assessment) -> list[str]:
    done = []
    by_id = {t["id"]: t for t in data.get("tasks", [])}
    touched: set = set()
    for act in a.actions:
        kind, tid = act["type"], act.get("task_id")
        t = by_id.get(tid or "")
        subject = tid or act.get("run_id") or ""
        label = f"{kind} {subject}: {act['why']}" if subject else f"{kind}: {act['why']}"
        if kind in STATUS_ACTIONS and tid in touched:
            done.append("отложено до следующего такта · " + label)  # one status write per card per tick
            continue
        enforce = cfg.enforced({"dispatch": "dispatch", "redispatch": "dispatch", "probe": "probe", "return": "return",
                                "gate": "gate", "park": "park", "unpark": "park", "news": "news", "kill": "dispatch",
                                "release_ok": "notes", "probe_blocked": "probe", "reopen": "park", "plan": "plan"}.get(kind, kind))
        if not enforce:
            done.append("наблюдение · " + label)
            continue
        if kind in STATUS_ACTIONS:
            touched.add(tid)
        try:
            if kind == "kill":
                kill_run(state, act["run_id"], act["why"])
            elif kind == "park" and t:
                fields = {"deferred": "yes", "lean_note": clip("Отложено конвейером: " + act["why"] + ". Укажите blocker_owner и due, чтобы вернуть в удержание.", 320)}
                if cfg.adapter == "builtin":
                    fields["status"] = "open"  # the built-in board shows a separate column; a foreign board keeps its status
                rec = board.write("task", tid, fields, t["version"])
                state.data["parked"][tid] = (rec.get("record") or {}).get("version", t["version"] + 1)
            elif kind == "unpark" and t:
                board.write("task", tid, {"deferred": "", "lean_note": ""}, t["version"])
                state.data["parked"].pop(tid, None)
            elif kind == "return" and t:
                audit = next((e for e in data.get("entries", []) if e.get("id") == act["audit_id"]), {})
                board.write("task", tid, {"status": "in_progress",
                                          "blocker": clip(f"Возврат по {act['audit_id']}: {audit.get('result') or audit.get('body')}", 500),
                                          "next": clip(f"Устранить: {audit.get('next') or 'см. аудит'}", 320)}, t["version"])
                state.data["returns"][act["key"]] = iso()
                prev = state.data["dispatched"].get(tid, {})
                state.data["dispatched"][tid] = {"retries": 0, "at": iso(), "needs_retry": True, "returned": act["audit_id"],
                                                 "returns": int(prev.get("returns", 0)) + 1}
                board.write("journal", f"lean-return-{tid}-{now().strftime('%m%d%H%M')}"[:96], {
                    "title": f"Возврат · {clip(t.get('title',''),60)}", "task_id": tid, "timing": iso()[:16],
                    "result": clip(f"Проба {act['audit_id']} дала FAIL. Карточка возвращена в работу.", 600),
                    "next": clip(audit.get("next") or "", 320), "evidence": list(audit.get("evidence") or [])[:5]})
            elif kind == "gate" and t:
                board.write("task", tid, {"status": "ready", "lean_note": clip("Конвейер: выпуск без PASS проб. " + act["why"] + ". Статус возвращён в ready до прохождения проб.", 320)}, t["version"])
                state.data["returns"][act["key"]] = iso()
            elif kind == "probe" and t:
                audit_id = probe_audit_id(act["probe"], tid, act["candidate"])
                brief = brief_probe(cfg, t, act["probe"], act["candidate"], audit_id, cfg.actor + "-probe")
                spawn(cfg, state, f"probe-{act['probe']}", t, brief, candidate=act["candidate"], audit_id=audit_id)
            elif kind == "dispatch" and t:
                fields = {"status": "in_progress", "lean_note": "Конвейер выдал карточку исполнителю."}
                if not str(t.get("lead") or "").strip():
                    fields["lead"] = cfg.actor
                rec = board.write("task", tid, fields, t["version"])
                fresh_task = {**t, **fields, "version": (rec.get("record") or {}).get("version", t["version"] + 1)}
                try:
                    spawn(cfg, state, "executor", fresh_task, brief_executor(cfg, fresh_task, cfg.actor + "-executor"),
                          version_at=fresh_task.get("version"))
                except LeanError as error:
                    board.write("task", tid, {"status": "open", "lean_note": clip(f"Конвейер не смог запустить исполнителя: {error}", 320)},
                                fresh_task["version"])
                    raise
                state.data["dispatched"][tid] = {"retries": 0, "at": iso(), "returns": int(state.data["dispatched"].get(tid, {}).get("returns", 0))}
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
                spawn(cfg, state, "executor", t, brief_executor(cfg, t, cfg.actor + "-executor"), version_at=t.get("version"))
                state.save()
            elif kind == "news" and t:
                spawn(cfg, state, "news", t, brief_news(cfg, t, cfg.actor + "-news"))
                state.data["news"][tid] = iso()
            elif kind == "probe_blocked" and t:
                board.write("task", tid, {"status": "hold", "blocker": clip("Конвейер: " + act["why"] + ". Нужно решение: уточнить команду пробы, версию или снять карточку.", 500),
                                          "blocker_owner": "владелец", "due": iso(now() + timedelta(days=1)), "hold_resolution": "mixed"}, t["version"])
                state.data["returns"][act["key"]] = iso()
            elif kind == "reopen" and t:
                board.write("task", tid, {"status": "open", "hold_resolution": "", "lean_note": "Конвейер: удержание на исполнителе возвращено в очередь как незавершённая работа."}, t["version"])
                state.data["returns"][act["key"]] = iso()
            elif kind == "plan":
                actor = cfg.actor + "-planner"
                try:
                    try:
                        brief = brief_planner(cfg, data, a, actor)
                    except Exception as error:  # noqa: BLE001 - an odd card must not abort the tick before the notes
                        raise LeanError(f"бриф планировщика не собран: {type(error).__name__}: {error}")
                    run_id = spawn(cfg, state, "planner", {"id": "plan"}, brief, task_id="", proposed_by=actor)
                except LeanError:
                    # A failed start counts like a run for the cooldown and the daily cap: no retry on every tick.
                    cutoff = now() - timedelta(hours=24)
                    fails = [f for f in (state.data.get("plan_failures") or []) if (parse_ts(f) or cutoff) > cutoff]
                    state.data["plan_failures"] = fails + [iso()]
                    state.save()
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
            done.append("сделано · " + label)
        except LeanError as error:
            state.event("error", what=kind, task_id=tid, error=str(error))
            done.append("ошибка · " + label + " → " + str(error))
    return done


def publish_news(cfg: Config, state: State, board: Board, data: dict) -> None:
    cmd = cfg.news.get("publish_cmd")
    if not cmd or not cfg.enforced("news"):
        return
    for t in data.get("tasks", []):
        draft = t.get("news_draft")
        if t.get("status") != "released" or not draft or t.get("news"):
            continue
        path = (cfg.root / draft)
        if not path.is_file():
            continue
        env = {**os.environ, "LEAN_TASK_ID": t["id"], "LEAN_NEWS_DRAFT": str(path), "LEAN_CANDIDATE": str(t.get("candidate", ""))}
        proc = subprocess.run(["/bin/sh", "-c", cmd], cwd=str(cfg.root), env=env, capture_output=True, text=True, timeout=600)
        ok = proc.returncode == 0
        verify = cfg.news.get("verify_url")
        if ok and verify:
            try:
                with urlopen(verify, timeout=30) as resp:
                    page = resp.read().decode("utf-8", "replace")
                title = path.read_text(encoding="utf-8").splitlines()[0].lstrip("# ").strip()[:60]
                ok = title[:30] in page
            except (URLError, OSError, IndexError):
                ok = False
        try:
            board.write("task", t["id"], {"news": ("published " if ok else "publish-failed ") + iso()[:16]}, t["version"])
        except LeanError as error:
            state.event("error", what="news-mark", error=str(error))
        state.event("news", task_id=t["id"], ok=ok, rc=proc.returncode, tail=clip(proc.stdout[-200:] + proc.stderr[-200:], 300))


# ───────────────────────────── notes ─────────────────────────────────

def standing_lines(cfg: Config, a: Assessment) -> list[str]:
    """Standing facts shown every tick (release_ok itself is an action only once): cards waiting for the owner's
    release decision, planner proposals in their grace window, the planner's state when it is enabled."""
    out = []
    if a.awaiting:
        out.append("Ждут вашего решения о выпуске: " + "; ".join(
            f"{x['task_id']} ({x['candidate']}) с {x['since_hm']}, {fmt_minutes(x['minutes'])}" for x in a.awaiting))
    for x in a.proposed:
        out.append(f"предложено: {x['task_id']} стартует в {x['starts']}")
    if cfg.planner.get("enabled"):
        out.append(f"Планировщик: {a.metrics.get('planner')}")
    return out


def write_notes(cfg: Config, state: State, board: Board, a: Assessment, done: list[str]) -> None:
    if not cfg.enforced("notes"):
        return
    m = a.metrics
    mode = "режим: исполнение" if cfg.enforce else "режим: наблюдение (без вмешательства)"
    status_lines = [
        f"{mode} · {iso()[:16]}",
        f"В работе {m['in_progress']}/{cfg.limits['in_progress']} · проверка {m['ready']}/{cfg.limits['ready']} · очередь {m['queue']} · удержание {m['holds']} (ждут людей {m['holds_external']}, на себя {m['self_holds']}) · отложено {m['deferred']}",
        *standing_lines(cfg, a),
        f"Выпуски по доске: 24 ч — {m['released_24h']}, 7 дней — {m['released_7d']}"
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
        "lean-status": {"title": ("АНДОН · " + title) if m.get("andon") or m.get("andon_release") else title, "timing": iso()[:16], "body": body_status,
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

def tick(cfg: Config, state: State, board: Board) -> Assessment:
    data = board.read()
    data = reap(cfg, state, board, data)
    a = assess(data, cfg, state)
    done = apply(cfg, state, board, data, a)
    publish_news(cfg, state, board, data)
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
    label = paths["lean"].stem
    write_plist(label, daemon_argv(python, cfg), logs / f"{label}.log", paths["lean"], cfg.root, agent_env)
    launchctl("bootout", f"{domain}/{label}")
    res = bootstrap(domain, paths["lean"])
    if res.returncode not in (0, 37):
        raise LeanError(f"launchctl bootstrap технолога: {res.stderr.strip() or res.stdout.strip()}")
    print(json.dumps({"started": [p.stem for p in paths.values()], "board": cfg.url, "logs": str(logs),
                      "enforce": cfg.enforce}, ensure_ascii=False))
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
    print(json.dumps({"stopped": stopped, "killed": killed}, ensure_ascii=False))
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
        info["standing"] = standing_lines(cfg, a)
    except LeanError as error:
        info["board_error"] = str(error)
    info["runs"] = {k: {kk: v[kk] for kk in ("role", "task_id", "status", "started_at") if kk in v}
                    for k, v in state.data["runs"].items() if v.get("status") == "running"}
    info["last_tick"] = state.data.get("last_tick", {}).get("at")
    rows = agent_health(cfg, state, now(), visible_tasks(data, cfg))
    info["agent_health"] = rows
    if as_json:
        print(json.dumps(info, ensure_ascii=False, indent=1))
        return 0
    print(f"Проект: {info['project']}\nДоска: {info['board']} ({info['adapter']}) · режим: {'исполнение' if cfg.enforce else 'наблюдение'}")
    print("Службы (LaunchAgent): " + (", ".join(f"{k}={'работает' if v else 'нет'}" for k, v in info["agents"].items()) or "нет данных"))
    if "metrics" in info:
        m = info["metrics"]
        print(f"В работе {m['in_progress']}/{cfg.limits['in_progress']} · проверка {m['ready']}/{cfg.limits['ready']} · очередь {m['queue']} · удержание {m['holds']} (ждут людей {m['holds_external']}, на себя {m['self_holds']}) · отложено {m['deferred']}")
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
enforce = {"true" if args.enforce else "false"}            # false = наблюдение: только заметки lean-status и lean-asks; true = действует
poll_seconds = 30

[enforce]                        # точечные переопределения режима: dispatch, probe, return, gate, park, news, notes, plan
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

[news]
enabled = true
publish_cmd = ""                 # команда проекта для публикации; получает LEAN_TASK_ID, LEAN_NEWS_DRAFT, LEAN_CANDIDATE
verify_url = ""                  # лента, где должна появиться новость

[standard]
path = ""                        # одна страница стандарта проекта; пусто = встроенный

[authorizations]
rules = []                       # постоянные решения владельца, попадают в каждый бриф

# [planner]                      # пустая очередь и линия стоит — одноразовый планировщик предлагает следующие карточки
# enabled = false
# sources = ["docs/SPEC.md", "roadmap.md"]   # пути от корня проекта: ТЗ, дорожная карта; нет файла — предупреждение doctor
# max_cards = 2                  # 1..5 карточек за запуск
# tag = "предложено конвейером"  # тег предложенных карточек; поле proposed_by = "<actor>-planner"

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
    rec = board.write("task", tid, fields, 0)
    print(json.dumps({"task": rec.get("record", rec).get("id", tid), "board": f"{cfg.url}/#task-{tid}"}, ensure_ascii=False))
    return 0


def show_brief(cfg: Config, task_id: str, role: str) -> int:
    board = Board(cfg.url, cfg.actor)
    found = board.task(task_id)
    if not found:
        raise LeanError(f"Карточка {task_id} не найдена")
    t = found["task"]
    if role == "executor":
        print(brief_executor(cfg, t, cfg.actor + "-executor"))
    elif role in {"ui", "api"}:
        cand = str(t.get("candidate") or "<candidate>")
        print(brief_probe(cfg, t, role, cand, probe_audit_id(role, task_id, cand), cfg.actor + "-probe"))
    else:
        print(brief_news(cfg, t, cfg.actor + "-news"))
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
    report["warnings"] = warnings
    print(json.dumps(report, ensure_ascii=False, indent=1))
    return 0 if report.get("board_ok") and report["worker_bin"] else 1


# ───────────────────────────── CLI ───────────────────────────────────

def main(argv=None) -> int:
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
    p.add_argument("--actor")
    p = sub.add_parser("brief")
    p.add_argument("task_id")
    p.add_argument("--role", default="executor", choices=["executor", "ui", "api", "news"])
    sub.add_parser("doctor")
    args = ap.parse_args(argv)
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
    except LeanError as error:
        print(str(error), file=sys.stderr)
        return error.code
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
