#!/usr/bin/env python3
"""Claude Booster lean setup: the line's functions as an ordered checklist over ``.claude/lean.toml``.

Purpose
-------
The owner configures the conveyor by functions, not by TOML keys. ``FUNCTIONS`` is a data-driven catalogue in
production-chain order (source of work → readiness → work → holds and decisions → check → release → news →
control, plus the master switch observe/enforce). Every function has a plain Russian title, a one-line explanation,
a control (always on, checkbox or radio), a few typed parameters with ranges, the TOML keys it maps to and its
dependencies on other functions. The same catalogue drives the terminal checklist, the JSON API and the
«Настройка линии» page (``lean_setup.html``).

Contract
--------
Input: ``--config <project>/.claude/lean.toml``. Current values are the *effective* values the technologist uses
(``lean.load_config``: defaults included), so the checklist shows what the line really does.
Changes: a request ``{function_id: {"on": bool | "option": str, "params": {name: value}}}`` becomes key changes;
the writer edits only the affected key lines (inside the right table, inserting a key or creating a table when
missing), preserving comments, alignment of trailing comments and every unrelated line. It never reformats the file.
Guards before any write (all must pass, otherwise nothing is written and the reason is returned in Russian):
  1. parameter types and ranges from the catalogue (the loader does not check all of them);
  2. dependency rules between functions (e.g. the release train needs release mode «агент»);
  3. semantic check: ``tomllib`` of the new text equals the old data with exactly the intended changes;
  4. ``lean.load_config`` on a temp copy in the config's own directory (relative paths resolve the same);
  5. on apply: the file on disk still has the hash the preview was built from.
Preview also returns ``summary`` (plain-Russian change list per function, e.g. «Кто выпускает: Агент → Владелец»)
and ``stale`` (comments that may now describe the old value). A trailing comment that quotes the old number as a
standalone number gets the prefix ``(было: N)`` (reused on later edits, dropped when the value returns to N);
other comments, and the comment on a table header after a radio change, are kept and only flagged.
Every error carries ``function`` and ``key`` (when known) so the page shows it under the field.
Write: a timestamped backup ``lean.toml.bak-YYYYmmdd-HHMMSS`` next to the config (last 10 kept), then an atomic
replace (tmp + ``os.replace``, file mode preserved). Optional restart of the technologist: ``lean.py stop`` +
``start`` (detached when hosted inside the dashboard, which ``stop`` itself shuts down).
Features the installed ``lean.py`` lacks are hidden: news modes, ``[release] base_cmd``, ``precheck_cmd``/``smoke_cmd`` and ``[strategy]`` are detected by loading
a synthetic config in a private temp directory (a bogus news mode accepted = news modes unsupported; ``[[resources]]``
known = ``capacity = 0`` refused; ``[rnd]`` known = ``max_cards = -1`` refused).

CLI / Examples
--------------
    python3 lean_setup.py --config .claude/lean.toml show            # ordered checklist with ☑/☐
    python3 lean_setup.py --config .claude/lean.toml --json show
    python3 lean_setup.py --config .claude/lean.toml set planner on max_cards=3 min_queue=2
    python3 lean_setup.py --config .claude/lean.toml set release executor --dry-run
    python3 lean_setup.py --config .claude/lean.toml set train off --restart
    python3 lean_setup.py --config .claude/lean.toml serve --port 18795   # http://127.0.0.1:18795/setup

HTTP (127.0.0.1 only): ``GET /setup`` page, ``GET /api/setup`` catalogue + values, ``POST /api/setup/preview``
(diff + validation), ``POST /api/setup/apply``. POST needs the header ``X-Lean-Setup-Token`` with the token served
inside the page, a JSON body and a loopback Host/Origin (no CORS headers are ever sent): other local pages cannot
change the configuration. A refused preview/apply answers 422 with the same JSON body (``ok: false``, ``errors``).
Project documents (same Host/Origin rules; the save also needs the token): ``GET /api/setup/docs`` →
``{"docs": [{id, title, path, text, sha, sections: [{name, level, body, role}], missing, required, error}]}`` for
``strategy.path`` (mission, vision, strategy; when ``[strategy]`` is on or the path is set) and ``rnd.charter``;
``POST /api/setup/docs/save`` ``{id, text, base_sha}`` → 200 saved (backup ``<doc>.bak-…`` next to it, last 10, atomic
replace, new sha), 409 changed on disk since ``base_sha`` (body has the current document), 422 a required section
missing / empty / over 200 KB, 403 a path resolving outside the project root. No restart: lean rereads both files
on every use.
The page loads its fonts from Google Fonts; offline it falls back to system fonts, nothing else leaves the machine. ``SetupApp.handle(method, path, headers, body, port)`` and ``register(handler_cls, app)``
let ``lean_dash.py`` mount the same page on the dashboard.

Limitations
-----------
Only bare or quoted single keys inside ``[table]`` headers are edited; a key written as a dotted key or inline table
is refused by the semantic check (edit it by hand once). A list value that spanned several lines is rewritten one
item per line; comments inside that list are lost only when the list itself changes (the backup keeps them).
``[[agents.watch]]``, ``[[resources]]`` and ``[people]`` are rewritten as whole entries when changed (comments inside
those entries are lost then; the backup keeps them). «Общие ресурсы» takes the ``[[resources]]`` list as JSON.

ENV / Files
-----------
No environment variables. Reads/writes only the given config, its backups and a short-lived
``.lean_setup-check-*.toml`` next to it during validation, plus the strategy document and R&D charter the config
names (inside the project root) and their backups. Imports ``lean.py`` from this directory.
"""
from __future__ import annotations

import argparse
import copy
import difflib
import hashlib
import importlib.util
import json
import math
import os
import re
import secrets
import subprocess
import sys
import tempfile
import threading
import tomllib
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

HERE = Path(__file__).resolve().parent
PAGE = HERE / "lean_setup.html"
TOKEN_PLACEHOLDER = "__LEAN_SETUP_TOKEN__"
BACKUP_KEEP = 10
BACKUP_INFIX = ".bak-"
CHECK_PREFIX = ".lean_setup-check-"
MAX_BODY = 256 * 1024
DOC_MAX_BYTES = 200 * 1024       # a strategy document or charter edited from the page
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)
NEWS_MODES = ("in_release", "after_release", "draft")
RESOURCE_KEYS = ("name", "capacity", "start_cmd", "stop_cmd", "check_cmd", "idle_stop_minutes", "hint", "cleanup_cmd",
                 "cleanup_minutes", "retry_stop_minutes", "reserve_release")  # file order


class SetupError(RuntimeError):
    """A refusal with a plain Russian message; ``function`` names the catalogue entry when known."""

    def __init__(self, message: str, function: str = "", code: int = 2, key: str = ""):
        super().__init__(message)
        self.function = function
        self.code = code
        self.key = key

    def as_issue(self) -> dict:
        return {"function": self.function, "key": self.key, "message": str(self)}


def _q(value: Any) -> str:
    """A value quoted for a Russian message: «abc», not Python's 'abc'."""
    return f"«{value}»" if isinstance(value, str) else (json.dumps(value, ensure_ascii=False) if value is not None else "—")


# ───────────────────────────── catalogue ─────────────────────────────
# control:
#   always        — the function always works; only parameters
#   toggle_bool   — checkbox bound to a bool key (``key``)
#   toggle_value  — checkbox: on when ``key`` passes ``on_if`` (gt0 | gt1 | nonempty); off writes ``off``
#   toggle_member — checkbox: on when ``member`` is in list ``key``
#   radio         — options, each with ``sets`` (keys it writes) and ``match`` (keys that identify it)
# param: name, key, type (int | number | str | list | set | choice | people | watch), min/max/choices,
#   ``positive`` (> 0), ``readonly``, ``when`` {key: [values]} (shown only then), ``label``, ``hint``.
# requires: dependency rules, each {"if": {key: cond}, "need": {key: cond}, "msg": ...}; cond is a list of allowed
#   values or one of "gt0", "gt1", "nonempty", "empty".

STATIONS = [
    {"id": "source", "n": 1, "title": "Источник работы", "explain": "Откуда линия берёт задачи."},
    {"id": "ready", "n": 2, "title": "Готовность", "explain": "Что карточка должна иметь, прежде чем попасть в работу."},
    {"id": "work", "n": 3, "title": "Работа", "explain": "Кто и сколько делает одновременно."},
    {"id": "holds", "n": 4, "title": "Удержания и решения", "explain": "Что делать с карточками, которые ждут людей."},
    {"id": "check", "n": 5, "title": "Проверка", "explain": "Независимые пробы перед выпуском."},
    {"id": "release", "n": 6, "title": "Выпуск", "explain": "Кто выкатывает проверенную версию."},
    {"id": "news", "n": 7, "title": "Новость", "explain": "Как пользователи узнают о выпуске."},
    {"id": "control", "n": 8, "title": "Контроль", "explain": "Андоны и панель потока."},
    {"id": "rnd", "n": 9, "title": "R&D-лаборатория",
     "explain": "Параллельно линии, вне её потока: изучает сделанное и предлагает, как продукту решать самому."},
]

FUNCTIONS: list[dict] = [
    {"id": "enforce", "station": "master", "title": "Режим линии",
     "explain": "Наблюдение — технолог только пишет заметки; исполнение — запускает исполнителей, пробы и выпуск.",
     "control": "radio", "keys": ["board.enforce"],
     "options": [
         {"value": "observe", "label": "Наблюдение", "explain": "заметки lean-status и вопросы, без действий",
          "sets": {"board.enforce": False}, "match": {"board.enforce": [False]}},
         {"value": "enforce", "label": "Исполнение", "explain": "конвейер действует сам",
          "sets": {"board.enforce": True}, "match": {"board.enforce": [True]}},
     ]},
    # 1 source
    {"id": "board", "station": "source", "title": "Задачи с доски",
     "explain": "Линия берёт карточки с доски проекта по приоритету; эта функция работает всегда.",
     "control": "always", "keys": ["board.adapter", "board.url"],
     "params": [
         {"name": "adapter", "key": "board.adapter", "type": "choice", "choices": ["external", "builtin"],
          "label": "Доска", "readonly": True, "hint": "external — доска проекта, builtin — встроенная"},
         {"name": "url", "key": "board.url", "type": "str", "label": "Адрес доски", "readonly": True},
     ]},
    {"id": "planner", "station": "source", "title": "Планировщик очереди",
     "explain": "Когда очередь пустеет, агент предлагает новые карточки из документов проекта.",
     "control": "toggle_bool", "key": "planner.enabled",
     "keys": ["planner.enabled", "planner.sources", "planner.max_cards", "planner.min_queue", "limits.plan_grace_minutes"],
     "params": [
         {"name": "sources", "key": "planner.sources", "type": "list", "label": "Документы-источники",
          "hint": "пути от корня проекта, по одному в строке"},
         {"name": "max_cards", "key": "planner.max_cards", "type": "int", "min": 1, "max": 5,
          "label": "Карточек за раз"},
         {"name": "min_queue", "key": "planner.min_queue", "type": "int", "min": 0, "max": 20,
          "label": "Пополнять, пока в очереди меньше", "hint": "0 — только когда линия стоит"},
         {"name": "plan_grace_minutes", "key": "limits.plan_grace_minutes", "type": "number", "min": 0,
          "label": "Минут, чтобы удалить ненужное предложение"},
     ],
     "requires": [{"if": {"planner.enabled": [True]}, "need": {"planner.sources": "nonempty"},
                   "msg": "Планировщику нужен хотя бы один документ-источник"}]},
    {"id": "watch", "station": "source", "title": "Наблюдение за чат-сессиями",
     "explain": "Здоровье ваших рабочих чатов Codex видно в записи lean-agents и на панели.",
     "control": "toggle_value", "key": "agents.watch", "on_if": "nonempty", "off": [],
     "keys": ["agents.watch"],
     "params": [
         {"name": "watch", "key": "agents.watch", "type": "watch", "label": "Сессии",
          "hint": "по строке: Имя = UUID сеанса Codex"},
     ]},
    # 2 readiness
    {"id": "criterion", "station": "ready", "title": "Проверка критерия",
     "explain": "В работу идёт только карточка с проверяемым критерием приёмки; остальные ждут уточнения.",
     "control": "always", "keys": ["board.criterion_fields"],
     "params": [
         {"name": "criterion_fields", "key": "board.criterion_fields", "type": "list", "label": "Поля с критерием",
          "hint": "поля карточки, где ищется критерий, по одному в строке"},
     ],
     "requires": [{"need": {"board.criterion_fields": "nonempty"},
                   "msg": "Укажите хотя бы одно поле, где карточка хранит критерий приёмки"}]},
    {"id": "work_kinds", "station": "ready", "title": "Вид работы",
     "explain": "Не всё идёт к выпуску: вид работы решается при постановке карточки. change (изменение, по умолчанию, "
                "если поле пусто) — работа, пробы UI и API, выпуск, новость. check (проверка, репетиция, замер), doc "
                "(документ, исследование, спецификация), ops (операция над инфраструктурой или данными по процедуре "
                "проекта) — работа, одна независимая проверка результата и «Готово»: без выпуска, без новости, не в темпе "
                "выпусков. Вид ставят планировщик, агент решений и исполнитель; русские названия тоже принимаются.",
     "control": "always", "keys": ["board.kind_field"],
     "params": [
         {"name": "kind_field", "key": "board.kind_field", "type": "str", "label": "Поле вида работы", "readonly": True,
          "hint": "значения: change | check | doc | ops (изменение | проверка | документ | операция)"},
     ]},
    {"id": "strategy", "station": "ready", "title": "Стратег на входе",
     "explain": "Каждая новая карточка до работы сверяется с миссией, видением и стратегией проекта: агент-стратег "
                "принимает её, переписывает критерий, чтобы решение делал продукт, или откладывает. Изменение критерия — "
                "повторная сверка. Карточки из «без фильтра» не сверяются.",
     "control": "toggle_bool", "key": "strategy.enabled", "feature": "strategy",
     "keys": ["strategy.enabled", "strategy.path", "strategy.batch", "strategy.exempt_sources",
              "strategy.strategy_cooldown_minutes", "strategy.strategy_per_day"],
     "params": [
         {"name": "path", "key": "strategy.path", "type": "str", "label": "Документ стратегии",
          "hint": "путь от корня проекта; разделы «Миссия», «Видение», «Стратегия»"},
         {"name": "batch", "key": "strategy.batch", "type": "int", "min": 1, "max": 10, "label": "Карточек за сверку"},
         {"name": "exempt_sources", "key": "strategy.exempt_sources", "type": "list", "label": "Без фильтра",
          "hint": "proposed_by или actor карточки, по одному в строке (например, владелец)"},
         {"name": "strategy_cooldown_minutes", "key": "strategy.strategy_cooldown_minutes", "type": "number",
          "positive": True, "max": 1440, "label": "Минут между сверками"},
         {"name": "strategy_per_day", "key": "strategy.strategy_per_day", "type": "int", "min": 1, "max": 1440,
          "label": "Сверок в сутки, не больше", "derived_from": "strategy.strategy_cooldown_minutes",
          "hint": "по умолчанию столько, сколько позволяет пауза: 24·60 / минут между сверками"},
     ],
     "requires": [{"if": {"strategy.enabled": [True]}, "need": {"strategy.path": "nonempty"},
                   "msg": "Стратегу нужен документ проекта с миссией, видением и стратегией"}]},
    # 3 work
    {"id": "executors", "station": "work", "title": "Исполнители",
     "explain": "Одноразовые агенты берут по карточке; при исчерпании лимита аккаунта линия переходит на следующий.",
     "control": "always", "keys": ["executors.kind", "executors.accounts", "limits.in_progress"],
     "params": [
         {"name": "kind", "key": "executors.kind", "type": "choice", "choices": ["codex", "claude", "custom"],
          "label": "Тип исполнителя"},
         {"name": "accounts", "key": "executors.accounts", "type": "list", "label": "Аккаунты",
          "hint": "папки аккаунтов (CODEX_HOME), по одной в строке"},
         {"name": "in_progress", "key": "limits.in_progress", "type": "int", "min": 1, "max": 20,
          "label": "Карточек в работе одновременно"},
     ]},
    {"id": "base_cmd", "station": "work", "title": "База из production",
     "explain": "Перед работой исполнитель получает рабочую копию от текущего выпуска командой проекта.",
     "control": "toggle_value", "key": "release.base_cmd", "on_if": "nonempty", "off": "", "feature": "release.base_cmd",
     "keys": ["release.base_cmd"],
     "params": [{"name": "base_cmd", "key": "release.base_cmd", "type": "str", "label": "Команда базы"}]},
    {"id": "resources", "station": "work", "title": "Общие ресурсы",
     "explain": "Тяжёлое общее (VM, стенд, GPU) — по местам: агенты запускают его только через «lean.py slot», "
                "очередь честная, ресурс поднимается по запросу один раз и закрывается технологом после простоя. "
                "Выключено — раздела [[resources]] нет, линия работает как прежде.",
     "control": "toggle_value", "key": "resources", "on_if": "nonempty", "off": [], "feature": "resources",
     "keys": ["resources"],
     "params": [{"name": "resources", "key": "resources", "type": "resources", "label": "Ресурсы",
                 "hint": "JSON-список: [{\"name\": \"proof-vm\", \"capacity\": 2, \"start_cmd\": \"…\", "
                         "\"stop_cmd\": \"…\", \"check_cmd\": \"…\", \"idle_stop_minutes\": 10, \"hint\": \"что запускать через слот\"}]. "
                         "Необязательно: \"cleanup_cmd\" — очистка остатков умерших запусков (контейнеры с меткой lean.project=$LEAN_PROJECT_ID, "
                         "чей lean.run не из $LEAN_LIVE_RUNS), не чаще \"cleanup_minutes\" (10); \"retry_stop_minutes\" (10) — повтор неудавшегося stop_cmd; \"reserve_release\" (0) — мест, "
                         "которые держатся свободными для выпуска (выпуск в очереди и так идёт первым)"}]},
    # 4 holds and decisions
    {"id": "parking", "station": "holds", "title": "Парковка удержаний",
     "explain": "Карточка, ждущая человека, уходит на удержание с вопросом и не держит место в работе.",
     "control": "always", "keys": ["limits.hold_days"],
     "params": [{"name": "hold_days", "key": "limits.hold_days", "type": "int", "min": 1, "max": 90,
                 "label": "Дней удержания до нарушения"}]},
    {"id": "decider", "station": "holds", "title": "Решения за владельца",
     "explain": "Вопросы владельцу решает агент в пределах постоянных решений; спорное — эскалирует.",
     "control": "toggle_bool", "key": "decider.enabled",
     "keys": ["decider.enabled", "decider.owner_names", "decider.batch"],
     "params": [
         {"name": "owner_names", "key": "decider.owner_names", "type": "list", "label": "Имена владельца",
          "hint": "как владельца называют в вопросах, по одному в строке"},
         {"name": "batch", "key": "decider.batch", "type": "int", "min": 1, "max": 10, "label": "Вопросов за запуск"},
     ]},
    {"id": "people", "station": "holds", "title": "Вопросы людям по адресатам",
     "explain": "Вопросы одному человеку собираются в один раздел asks.md, а не рассыпаны по карточкам.",
     "control": "toggle_value", "key": "people", "on_if": "nonempty", "off": {}, "keys": ["people"],
     "params": [{"name": "people", "key": "people", "type": "people", "label": "Адресаты",
                 "hint": "по строке: Имя Фамилия: форма, форма"}]},
    # 5 check
    {"id": "probe_ui", "station": "check", "title": "Проба интерфейса",
     "explain": "Независимый аудитор проходит сценарий сметчика в интерфейсе на точной версии.",
     "control": "toggle_member", "key": "probes.required", "member": "ui", "order": ["ui", "api"],
     "keys": ["probes.required", "probes.ui"],
     "params": [{"name": "ui", "key": "probes.ui", "type": "str", "label": "Команда пробы",
                 "hint": "пусто — аудитор проходит сценарий сам"}]},
    {"id": "probe_api", "station": "check", "title": "Проба бэкенда",
     "explain": "Независимая проверка API и данных на той же версии.",
     "control": "toggle_member", "key": "probes.required", "member": "api", "order": ["ui", "api"],
     "keys": ["probes.required", "probes.api"],
     "params": [{"name": "api", "key": "probes.api", "type": "str", "label": "Команда пробы",
                 "hint": "например, pytest -q tests/smoke; пусто — аудитор проверяет сам"}]},
    {"id": "probe_capacity", "station": "check", "title": "Пропускная способность проверки",
     "explain": "Сколько проб идёт одновременно и сколько раз карточку можно вернуть в работу.",
     "control": "always", "keys": ["limits.probe_slots", "limits.max_returns"],
     "params": [
         {"name": "probe_slots", "key": "limits.probe_slots", "type": "int", "min": 1, "max": 20,
          "label": "Проб одновременно"},
         {"name": "max_returns", "key": "limits.max_returns", "type": "int", "min": 0, "max": 20,
          "label": "Возвратов до вопроса владельцу"},
     ]},
    # 6 release
    {"id": "release", "station": "release", "title": "Кто выпускает",
     "explain": "После PASS всех обязательных проб версию выкатывает владелец, агент выпуска или команда проекта.",
     "control": "radio", "keys": ["release.mode", "release.cmd", "release.windows_note", "limits.release_slots",
                                  "release.precheck_cmd", "release.smoke_cmd"],
     "options": [
         {"value": "owner", "label": "Владелец", "explain": "конвейер только сообщает, что версия готова",
          "sets": {"release.mode": "owner"}, "match": {"release.mode": ["owner"]}},
         {"value": "executor", "label": "Агент", "explain": "одноразовый агент выпуска по стандарту проекта",
          "sets": {"release.mode": "executor"}, "match": {"release.mode": ["executor"]}},
         {"value": "cmd", "label": "Команда", "explain": "команда выпуска проекта; окна соблюдает она сама",
          "sets": {"release.mode": "cmd", "release.windows_note": ""}, "match": {"release.mode": ["cmd"]}},
     ],
     "params": [
         {"name": "cmd", "key": "release.cmd", "type": "str", "label": "Команда выпуска",
          "when": {"release.mode": ["cmd"]}, "hint": "код выхода 75 — «не сейчас», повтор позже"},
         {"name": "windows_note", "key": "release.windows_note", "type": "str", "label": "Окна выпуска",
          "when": {"release.mode": ["executor", "owner"]}, "max": 600},
         {"name": "release_slots", "key": "limits.release_slots", "type": "int", "min": 1, "max": 5,
          "label": "Выпусков одновременно", "when": {"release.mode": ["executor", "cmd"]}},
         {"name": "precheck_cmd", "key": "release.precheck_cmd", "type": "str", "label": "Проверка допуска выпуска",
          "feature": "release.precheck_cmd",
          "hint": "команда проекта, которая заранее говорит, пропустит ли выпуск эту версию (код 0 — пропустит); "
                  "исполнитель запускает её до сдачи работы, чтобы отказ не всплыл только при выпуске; пусто — не проверять"},
         {"name": "smoke_cmd", "key": "release.smoke_cmd", "type": "str", "label": "Дымовая проверка после выпуска",
          "feature": "release.precheck_cmd", "when": {"release.mode": ["executor"]},
          "hint": "стандартная проверка проекта после выкатки; агент выпуска запускает только её и откатывает "
                  "только при её провале; отказ до переключения — остановка, не откат; пусто — проверка из стандарта "
                  "или README проекта"},
     ],
     "requires": [
         {"if": {"release.mode": ["executor", "cmd"]}, "need": {"probes.required": "nonempty"},
          "msg": "Автоматический выпуск стартует только после PASS обязательных проб: включите хотя бы одну пробу "
                 "или выберите «Владелец»"},
         {"if": {"release.mode": ["cmd"]}, "need": {"release.cmd": "nonempty"},
          "msg": "Для выпуска командой укажите команду выпуска проекта"},
         {"if": {"release.mode": ["cmd"]}, "need": {"release.windows_note": "empty"},
          "msg": "При выпуске командой окна соблюдает сама команда: очистите «Окна выпуска»"},
     ]},
    {"id": "train", "station": "release", "title": "Поезд выпуска",
     "explain": "Несколько проверенных карточек уходят одним выпуском, если процедура выпуска долгая.",
     "control": "toggle_value", "key": "release.batch", "on_if": "gt1", "off": 1, "on_default": 3,
     "keys": ["release.batch", "release.news_per_release"],
     "params": [{"name": "batch", "key": "release.batch", "type": "int", "min": 2, "max": 10,
                 "label": "Карточек в одном выпуске"},
                {"name": "news_per_release", "key": "release.news_per_release", "type": "int", "min": 0, "max": 10,
                 "label": "Новостей в одном выпуске", "feature": "release.news_per_release",
                 "hint": "сколько карточек с новостью (news_title) может уйти одной версией, если процедура выпуска "
                         "допускает только столько новостей за переключение; остальные новости ждут следующего выпуска; "
                         "news_skip не считается; 0 — без ограничения"}],
     "requires": [{"if": {"release.batch": "gt1"}, "need": {"release.mode": ["executor"]},
                   "msg": "Поезду выпуска нужен режим выпуска «Агент»: выключите поезд или смените режим",
                   "hint": "нужен режим выпуска «Агент»"}]},
    {"id": "strategy_release", "station": "release", "title": "Стратег перед выпуском",
     "explain": "Перед выпуском изменения стратег сверяет итог и новость с миссией, видением и стратегией и проверяет, "
                "что новость понятна; несоответствие — удержание владельцу с объяснением, выпуск не начинается. "
                "Включается вместе со стратегом на входе.",
     "control": "toggle_bool", "key": "strategy.enabled", "feature": "strategy", "keys": ["strategy.enabled"],
     "requires": [{"if": {"strategy.enabled": [True]}, "need": {"strategy.path": "nonempty"},
                   "msg": "Стратегу нужен документ проекта: укажите его в «Стратег на входе»"}]},
    # 7 news
    {"id": "news", "station": "news", "title": "Новость выпуска",
     "explain": "Пользователи узнают о каждом выпуске из короткой новости; кто её публикует, зависит от режима.",
     "control": "radio", "feature": "news.mode",
     "keys": ["news.enabled", "news.mode", "news.publish_cmd", "news.verify_url", "news.feed_path"],
     "options": [
         {"value": "in_release", "label": "В составе выпуска",
          "explain": "исполнитель добавляет новость в ленту внутри изменения; пробы её проверяют, выпуск её несёт",
          "sets": {"news.enabled": True, "news.mode": "in_release"},
          "match": {"news.enabled": [True], "news.mode": ["in_release"]}, "feature_mode": True},
         {"value": "after_release", "label": "После выпуска",
          "explain": "исполнитель пишет текст; после выкатки его публикует агент выпуска или команда публикации",
          "sets": {"news.enabled": True, "news.mode": "after_release"},
          "match": {"news.enabled": [True], "news.mode": ["after_release"]}, "feature_mode": True},
         {"value": "draft", "label": "Черновик после выпуска",
          "explain": "после выкатки агент готовит черновик; публикует владелец или команда публикации",
          "sets": {"news.enabled": True, "news.mode": "draft"},
          "match": {"news.enabled": [True], "news.mode": ["draft", None]}, "feature_mode": True, "default": True,
          "legacy": {"sets": {"news.enabled": True}, "match": {"news.enabled": [True]}}},
         {"value": "off", "label": "Без новости", "explain": "выпуск без новости",
          "sets": {"news.enabled": False}, "match": {"news.enabled": [False]}},
     ],
     "params": [
         {"name": "publish_cmd", "key": "news.publish_cmd", "type": "str", "label": "Команда публикации",
          "when": {"news.enabled": [True]}, "hint": "пусто — публикует владелец"},
         {"name": "verify_url", "key": "news.verify_url", "type": "str", "label": "Лента для проверки",
          "when": {"news.enabled": [True]}, "hint": "http(s)-адрес, где должна появиться новость"},
         {"name": "feed_path", "key": "news.feed_path", "type": "str", "label": "Файл ленты в проекте",
          "when": {"news.enabled": [True], "news.mode": ["in_release"]}, "hint": "путь от корня проекта"},
     ],
     "requires": [{"if": {"news.enabled": [True], "news.mode": ["after_release"]},
                   "need": {"release.mode": ["executor"]}, "unless": {"news.publish_cmd": "nonempty"},
                   "msg": "Новость «после выпуска» публикует агент выпуска или команда публикации: выберите выпуск "
                          "«Агент» или укажите команду публикации",
                   "hint": "нужен выпуск «Агент» или команда публикации"}]},
    # 8 control
    {"id": "idle", "station": "control", "title": "Андон простоя",
     "explain": "Красный сигнал, когда линия стоит без работы дольше заданного.",
     "control": "always", "keys": ["limits.idle_minutes"],
     "params": [{"name": "idle_minutes", "key": "limits.idle_minutes", "type": "number", "positive": True,
                 "max": 1440, "label": "Минут простоя до сигнала"}]},
    {"id": "release_wait", "station": "control", "title": "Андон ожидания выпуска",
     "explain": "Сигнал, когда проверенная версия ждёт выпуска дольше заданного.",
     "control": "always", "keys": ["limits.release_wait_minutes"],
     "params": [{"name": "release_wait_minutes", "key": "limits.release_wait_minutes", "type": "number",
                 "positive": True, "max": 1440, "label": "Минут ожидания до сигнала"}]},
    {"id": "pace", "station": "control", "title": "Андон темпа",
     "explain": "Сигнал, когда за последний час выпусков меньше цели.",
     "control": "toggle_value", "key": "limits.target_releases_per_hour", "on_if": "gt0", "off": 0, "on_default": 1,
     "keys": ["limits.target_releases_per_hour"],
     "params": [{"name": "target_releases_per_hour", "key": "limits.target_releases_per_hour", "type": "number",
                 "positive": True, "max": 60, "label": "Выпусков в час, не меньше"}],
     "requires": [{"if": {"limits.target_releases_per_hour": "gt0"}, "need": {"release.mode": ["executor", "cmd"]},
                   "msg": "Андону темпа нужен автоматический выпуск («Агент» или «Команда»): при выпуске владельцем "
                          "конвейер темпом не управляет",
                   "hint": "нужен режим выпуска «Агент» или «Команда»"}]},
    {"id": "dash", "station": "control", "title": "Панель потока",
     "explain": "Страница линии: андон, станции, такт и вопросы людям.",
     "control": "toggle_value", "key": "dash.port", "on_if": "gt0", "off": 0, "on_default": 18790, "keys": ["dash.port"],
     "params": [{"name": "port", "key": "dash.port", "type": "int", "min": 1024, "max": 65535, "label": "Порт панели"}]},
    # 9 R&D lab (a lane parallel to the line)
    {"id": "rnd", "station": "rnd", "title": "R&D-лаборатория",
     "explain": "Одноразовые исследования по уставу лаборатории: где продукт отдаёт решение человеку (спрашивает "
                "сметчика), и какое правило по умолчанию с запасом и правом изменить заменит вопрос. Отчёты и прототипы — "
                "только в своих папках, в production ничего не идёт; доказанные правила становятся карточками (тег, "
                "proposed_by lean-rnd), которые проходят стратега и паузу владельца. Свой бюджет: не занимает слоты "
                "исполнителей, проб и выпуска и уступает аккаунты конвейеру.",
     "control": "toggle_bool", "key": "rnd.enabled", "feature": "rnd",
     "keys": ["rnd.enabled", "rnd.charter", "rnd.out_dir", "rnd.notebooks_dir", "rnd.max_cards", "rnd.tag",
              "rnd.max_minutes", "rnd.study_cooldown_minutes", "rnd.study_per_day"],
     "params": [
         {"name": "charter", "key": "rnd.charter", "type": "str", "label": "Устав лаборатории",
          "hint": "путь от корня проекта; разделы «Миссия», «Метрика», «Исследования» (нумерованный список)"},
         {"name": "out_dir", "key": "rnd.out_dir", "type": "str", "label": "Папка отчётов",
          "hint": "отчёты <дата>_<тема>.md, от корня проекта"},
         {"name": "notebooks_dir", "key": "rnd.notebooks_dir", "type": "str", "label": "Папка прототипов"},
         {"name": "max_cards", "key": "rnd.max_cards", "type": "int", "min": 0, "max": 10,
          "label": "Карточек из одного исследования, не больше"},
         {"name": "tag", "key": "rnd.tag", "type": "str", "label": "Тег карточек"},
         {"name": "max_minutes", "key": "rnd.max_minutes", "type": "number", "positive": True, "max": 1440,
          "label": "Минут на исследование"},
         {"name": "study_cooldown_minutes", "key": "rnd.study_cooldown_minutes", "type": "number", "positive": True,
          "max": 1440, "label": "Минут между исследованиями"},
         {"name": "study_per_day", "key": "rnd.study_per_day", "type": "int", "min": 1, "max": 1440,
          "label": "Исследований в сутки, не больше", "derived_from": "rnd.study_cooldown_minutes",
          "hint": "по умолчанию столько, сколько позволяет пауза: 24·60 / минут между исследованиями"},
     ],
     "requires": [{"if": {"rnd.enabled": [True]}, "need": {"rnd.charter": "nonempty"},
                   "msg": "Лаборатории нужен устав: укажите документ с миссией, метрикой и очередью исследований"}]},
]

FUNC_BY_ID = {f["id"]: f for f in FUNCTIONS}


def catalogue_keys() -> list[str]:
    out: list[str] = []
    for f in FUNCTIONS:
        for k in f.get("keys", []):
            if k not in out:
                out.append(k)
    return out


# ───────────────────────────── lean import & features ────────────────

def load_lean(path: Path | None = None):
    """Import lean.py from this directory (registered in sys.modules first: its dataclasses need it)."""
    path = path or HERE / "lean.py"
    for name in ("lean_for_setup", "lean_for_dash"):
        mod = sys.modules.get(name)
        if mod is not None and Path(getattr(mod, "__file__", "")).resolve() == path.resolve():
            return mod
    name = "lean_for_setup"
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise SetupError(f"не найден {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except SystemExit as error:
        sys.modules.pop(name, None)
        raise SetupError(f"lean.py не загрузился (код {error.code})") from None
    except Exception:
        sys.modules.pop(name, None)
        raise
    return module


def _accepts(lean, text: str) -> bool:
    """True when lean.load_config accepts the synthetic config text (a private temp dir: never near a project)."""
    with tempfile.TemporaryDirectory(prefix="lean-setup-probe-") as tmp:
        cdir = Path(tmp) / ".claude"
        cdir.mkdir()
        path = cdir / "lean.toml"
        path.write_text(text, encoding="utf-8")
        try:
            lean.load_config(path)
            return True
        except Exception:  # noqa: BLE001 — any refusal means "not accepted"
            return False


def detect_features(lean) -> dict:
    """Which optional keys the installed lean.py understands. A bogus news mode accepted = news.mode unknown."""
    base = '[board]\nadapter = "external"\nurl = "http://127.0.0.1:9"\n'
    feats: dict = {"news.mode": [], "release.base_cmd": False, "release.precheck_cmd": False, "strategy": False,
                   "resources": False, "release.news_per_release": False, "rnd": False}
    if not _accepts(lean, base):
        return feats
    if not _accepts(lean, base + '[news]\nmode = "__lean_setup_probe__"\n'):
        contexts = ("", 'publish_cmd = "true"\n', None)  # None: with release.mode = executor (a mode may need it)

        def ok(mode: str) -> bool:
            for extra in contexts:
                rel = '[release]\nmode = "executor"\n' if extra is None else ""
                if _accepts(lean, base + rel + f'[news]\nmode = "{mode}"\n' + (extra or "")):
                    return True
            return False
        feats["news.mode"] = [m for m in NEWS_MODES if ok(m)]
    feats["release.base_cmd"] = _accepts(lean, base + '[release]\nbase_cmd = "true"\n')
    feats["release.precheck_cmd"] = _accepts(lean, base + '[release]\nprecheck_cmd = "true"\nsmoke_cmd = "true"\n')
    # release.news_per_release: a lean that knows the key refuses a negative limit (an older one refuses the key itself).
    feats["release.news_per_release"] = (_accepts(lean, base + '[release]\nnews_per_release = 1\n')
                                          and not _accepts(lean, base + '[release]\nnews_per_release = -1\n'))
    # [strategy]: a lean that knows the table refuses a bogus batch (an older one ignores unknown tables).
    feats["strategy"] = _accepts(lean, base + '[strategy]\nbatch = 5\n') and not _accepts(lean, base + '[strategy]\nbatch = 0\n')
    # [[resources]]: a lean that knows the table refuses capacity = 0 (an older one ignores it).
    res = '[[resources]]\nname = "probe"\ncapacity = {}\n'
    feats["resources"] = _accepts(lean, base + res.format(1)) and not _accepts(lean, base + res.format(0))
    # [rnd]: a lean that knows the table refuses max_cards = -1 (an older one ignores unknown tables).
    feats["rnd"] = _accepts(lean, base + '[rnd]\nmax_cards = 3\n') and not _accepts(lean, base + '[rnd]\nmax_cards = -1\n')
    return feats


def visible_functions(features: dict) -> list[dict]:
    """Catalogue filtered to what the installed lean supports (news options per detected modes)."""
    out = []
    modes = features.get("news.mode") or []
    for f in FUNCTIONS:
        feat = f.get("feature")
        if feat in {"release.base_cmd", "strategy", "resources", "rnd"} and not features.get(feat):
            continue
        hidden = [p for p in f.get("params", []) if p.get("feature") and not features.get(p["feature"])]
        if hidden:  # params of keys the installed lean.py lacks: not shown, not written
            f = copy.deepcopy(f)
            drop = {p["key"] for p in hidden}
            f["params"] = [p for p in f["params"] if p["key"] not in drop]
            f["keys"] = [k for k in f["keys"] if k not in drop]
        if f["id"] == "news":
            f = copy.deepcopy(f)
            opts = []
            for o in f["options"]:
                if o.get("feature_mode"):
                    if modes:
                        if o["value"] in modes:
                            opts.append(o)
                    elif "legacy" in o:
                        opts.append({**o, "sets": o["legacy"]["sets"], "match": o["legacy"]["match"]})
                else:
                    opts.append(o)
            f["options"] = opts
            if not modes:
                f["keys"] = [k for k in f["keys"] if k not in ("news.mode", "news.feed_path")]
                f["params"] = [p for p in f["params"] if p["key"] != "news.feed_path"]
                f["requires"] = []
        out.append(f)
    return out


# ───────────────────────────── values ────────────────────────────────

def effective_values(cfg, raw: dict) -> dict:
    """Effective value of every catalogue key (defaults included) as the technologist sees it."""
    sections = {"limits": cfg.limits, "planner": cfg.planner, "release": cfg.release, "decider": cfg.decider,
                "strategy": getattr(cfg, "strategy", {}), "rnd": getattr(cfg, "rnd", {}),
                "news": cfg.news, "probes": cfg.probes, "executors": cfg.executors,
                "board": cfg.raw.get("board", {}), "dash": cfg.raw.get("dash", {})}
    out: dict = {}
    for key in catalogue_keys():
        if key == "board.enforce":
            out[key] = bool(cfg.enforce)
        elif key == "people":
            people = raw.get("people") or {}
            out[key] = {str(k): list(v) for k, v in people.items()} if isinstance(people, dict) else {}
        elif key == "agents.watch":
            out[key] = [dict(x) for x in (cfg.raw.get("agents") or {}).get("watch", [])]
        elif key == "resources":  # as written in the file (the loader fills defaults the file does not need)
            items = raw.get("resources")
            out[key] = [dict(x) for x in items if isinstance(x, dict)] if isinstance(items, list) else []
        else:
            sec, name = key.split(".", 1)
            val = sections.get(sec, {}).get(name)
            out[key] = copy.deepcopy(val)
    return out


def _num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def same(a: Any, b: Any) -> bool:
    if _num(a) and _num(b):
        return float(a) == float(b)
    return a == b


def cond_ok(value: Any, cond: Any) -> bool:
    if cond == "gt0":
        return _num(value) and value > 0
    if cond == "gt1":
        return _num(value) and value > 1
    if cond == "nonempty":
        return bool(value.strip()) if isinstance(value, str) else bool(value)
    if cond == "empty":
        return not (value.strip() if isinstance(value, str) else value)
    return any(same(value, c) if c is not None else value is None for c in cond)


def function_state(f: dict, vals: dict) -> dict:
    """{"on": bool, "option": str|None} of one function under values ``vals``."""
    ctl = f["control"]
    if ctl == "always":
        return {"on": True, "option": None}
    if ctl == "toggle_bool":
        return {"on": bool(vals.get(f["key"])), "option": None}
    if ctl == "toggle_value":
        return {"on": cond_ok(vals.get(f["key"]), f["on_if"]), "option": None}
    if ctl == "toggle_member":
        return {"on": f["member"] in (vals.get(f["key"]) or []), "option": None}
    for o in f["options"]:
        if all(cond_ok(vals.get(k), c) for k, c in o["match"].items()):
            return {"on": o["value"] != "off", "option": o["value"]}
    return {"on": True, "option": None}


def dependency_issues(funcs: list[dict], vals: dict) -> list[dict]:
    issues = []
    for f in funcs:
        for rule in f.get("requires", []):
            unless = rule.get("unless")
            if unless and all(cond_ok(vals.get(k), c) for k, c in unless.items()):
                continue
            if all(cond_ok(vals.get(k), c) for k, c in rule.get("if", {}).items()) and \
                    not all(cond_ok(vals.get(k), c) for k, c in rule["need"].items()):
                own = {p["key"] for p in f.get("params", [])}
                key = next((k for k, c in rule["need"].items() if k in own and not cond_ok(vals.get(k), c)), "")
                issues.append({"function": f["id"], "key": key, "message": rule["msg"]})
    return issues


# ───────────────────────────── parameter coercion ────────────────────

def _split_items(text: str) -> list[str]:
    return [x.strip() for x in re.split(r"[\n,;]", text) if x.strip()]


def coerce(p: dict, value: Any, fid: str) -> Any:
    """Typed, range-checked parameter value; raises SetupError (function + key) with a Russian message."""
    try:
        return _coerce(p, value, fid)
    except SetupError as error:
        error.key = error.key or p["key"]
        raise


def _coerce(p: dict, value: Any, fid: str) -> Any:
    label = f"«{p.get('label', p['name'])}»"
    t = p["type"]
    if t == "int":
        if isinstance(value, str) and re.fullmatch(r"\s*-?\d+\s*", value):
            value = int(value)
        if type(value) is float and value.is_integer():
            value = int(value)
        if type(value) is not int:
            raise SetupError(f"{label}: нужно целое число, сейчас {_q(value)}", fid)
    elif t == "number":
        if isinstance(value, str):
            try:
                value = float(value.replace(",", "."))
            except ValueError:
                raise SetupError(f"{label}: нужно число, сейчас {_q(value)}", fid) from None
        if not _num(value) or not math.isfinite(value):
            raise SetupError(f"{label}: нужно число, сейчас {_q(value)}", fid)
        if float(value).is_integer():
            value = int(value)
        if p.get("positive") and not value > 0:
            raise SetupError(f"{label}: нужно число больше нуля, сейчас {value}", fid)
    elif t in ("str", "choice"):
        if not isinstance(value, str):
            raise SetupError(f"{label}: нужна строка, сейчас {_q(value)}", fid)
        value = value.strip()
        if "\n" in value or "\r" in value:
            raise SetupError(f"{label}: одна строка без переводов строки", fid)
        if t == "choice" and value not in p["choices"]:
            raise SetupError(f"{label}: одно из {', '.join(p['choices'])}, сейчас {_q(value)}", fid)
        if p.get("max") and len(value) > p["max"]:
            raise SetupError(f"{label}: не длиннее {p['max']} знаков, сейчас {len(value)}", fid)
        return value
    elif t in ("list", "set"):
        if isinstance(value, str):
            value = _split_items(value) if "\n" in value or "," in value or ";" in value else ([value.strip()] if value.strip() else [])
        if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
            raise SetupError(f"{label}: нужен список строк, сейчас {_q(value)}", fid)
        items = []
        for x in (x.strip() for x in value):
            if x and x not in items:
                items.append(x)
        if t == "set":
            bad = [x for x in items if x not in p["choices"]]
            if bad:
                raise SetupError(f"{label}: допустимы {', '.join(p['choices'])}, лишнее {', '.join(bad)}", fid)
            items = [c for c in p["choices"] if c in items]
        return items
    elif t == "people":
        if isinstance(value, str):
            text = value.strip()
            if text.startswith("{"):
                try:
                    value = json.loads(text)
                except json.JSONDecodeError as error:
                    raise SetupError(f"{label}: JSON не разбирается ({error.msg})", fid) from None
            else:
                value = {}
                for line in filter(None, (x.strip() for x in text.splitlines())):
                    name, _, rest = line.partition(":")
                    if not name.strip():
                        raise SetupError(f"{label}: строка «{line}» без имени (формат «Имя: форма, форма»)", fid)
                    value[name.strip()] = [x.strip() for x in rest.split(",") if x.strip()]
        if not isinstance(value, dict) or not all(isinstance(k, str) and k.strip() and isinstance(v, list)
                                                  and all(isinstance(a, str) and a.strip() for a in v)
                                                  for k, v in value.items()):
            raise SetupError(f"{label}: нужен список «Имя: форма, форма»", fid)
        return {re.sub(r"\s+", " ", k.strip()): [re.sub(r"\s+", " ", a.strip()) for a in v] for k, v in value.items()}
    elif t == "watch":
        if isinstance(value, str):
            text = value.strip()
            if text.startswith("["):
                try:
                    value = json.loads(text)
                except json.JSONDecodeError as error:
                    raise SetupError(f"{label}: JSON не разбирается ({error.msg})", fid) from None
            else:
                value = []
                for line in filter(None, (x.strip() for x in text.splitlines())):
                    name, sep, sess = line.rpartition("=")
                    if not sep:
                        raise SetupError(f"{label}: строка «{line}» должна быть «Имя = UUID»", fid)
                    value.append({"name": name.strip(), "codex_session": sess.strip()})
        if not isinstance(value, list) or not all(isinstance(x, dict) for x in value):
            raise SetupError(f"{label}: нужен список «Имя = UUID»", fid)
        out = []
        for x in value:
            name, sess = str(x.get("name", "")).strip(), str(x.get("codex_session", "")).strip().lower()
            if not name or not UUID_RE.fullmatch(sess):
                raise SetupError(f"{label}: «{name or '?'} = {sess or '?'}» — нужно имя и UUID сеанса Codex", fid)
            out.append({"name": name, "codex_session": sess})
        return out
    elif t == "resources":
        if isinstance(value, str):
            text = value.strip()
            if not text:
                value = []
            else:
                try:
                    value = json.loads(text)
                except json.JSONDecodeError as error:
                    raise SetupError(f"{label}: JSON не разбирается ({error.msg})", fid) from None
        if isinstance(value, dict):
            value = [value]
        if not isinstance(value, list) or not all(isinstance(x, dict) for x in value):
            raise SetupError(f"{label}: нужен JSON-список ресурсов [{{\"name\": …, \"capacity\": …}}]", fid)
        out = []
        for x in value:
            extra = [k for k in x if k not in RESOURCE_KEYS]
            if extra:
                raise SetupError(f"{label}: неизвестные поля {', '.join(map(str, extra))} (есть: {', '.join(RESOURCE_KEYS)})", fid)
            if not isinstance(x.get("name"), str) or not x["name"].strip():
                raise SetupError(f"{label}: у каждого ресурса нужно имя (name)", fid)
            item = {}
            for k in RESOURCE_KEYS:  # file order; empty strings are not written (the technologist's default)
                if k not in x or x[k] is None or (isinstance(x[k], str) and not x[k].strip() and k != "name"):
                    continue
                v = x[k]
                if isinstance(v, str):
                    v = v.strip()
                    if "\n" in v or "\r" in v:
                        raise SetupError(f"{label}: {k} — одна строка без переводов строки", fid)
                elif isinstance(v, float) and v.is_integer():
                    v = int(v)
                item[k] = v
            out.append(item)
        return out  # ranges and names are checked by the technologist's own loader (guard 4)
    else:
        raise SetupError(f"неизвестный тип параметра {t}", fid)
    if "min" in p and value < p["min"]:
        raise SetupError(f"{label}: не меньше {p['min']}, сейчас {value}", fid)
    if "max" in p and value > p["max"]:
        raise SetupError(f"{label}: не больше {p['max']}, сейчас {value}", fid)
    return value


# ───────────────────────────── request → key changes ─────────────────

def plan_changes(funcs: list[dict], vals: dict, request: dict) -> dict:
    """Key → new value for a function-level request; unknown/hidden functions and readonly params are refused."""
    if not isinstance(request, dict):
        raise SetupError("запрос должен быть объектом {функция: {...}}")
    by_id = {f["id"]: f for f in funcs}
    for fid in request:
        if fid not in by_id:
            raise SetupError(f"неизвестная или недоступная в этой версии функция «{fid}»", fid)
    changes: dict = {}

    def cur(key):
        return changes[key] if key in changes else vals.get(key)

    for f in funcs:
        if f["id"] not in request:
            continue
        r = request[f["id"]] or {}
        if not isinstance(r, dict):
            raise SetupError(f"{f['title']}: ожидается объект", f["id"])
        pdefs = {p["name"]: p for p in f.get("params", [])}
        pdefs.update({p["key"]: p for p in f.get("params", [])})
        params: dict = {}
        for name, value in (r.get("params") or {}).items():
            p = pdefs.get(name)
            if p is None:
                raise SetupError(f"{f['title']}: неизвестный параметр «{name}»", f["id"])
            if p.get("readonly"):
                if not same(coerce(p, value, f["id"]), vals.get(p["key"])):
                    raise SetupError(f"{f['title']}: «{p.get('label', name)}» здесь не меняется — правьте lean.toml", f["id"])
                continue
            try:
                params[p["key"]] = coerce(p, value, f["id"])
            except SetupError:
                # A derived value (not in the file, computed from its cooldown) sent back unchanged is not an edit: a
                # cooldown under a minute derives more than the field's own maximum, which must not lock the function.
                if p.get("derived_from") and _num(value) and _num(vals.get(p["key"])) and value == vals.get(p["key"]):
                    continue
                raise
        ctl = f["control"]
        on = r.get("on")
        if ctl == "always":
            if on is False:
                raise SetupError(f"«{f['title']}» работает всегда и не выключается", f["id"])
            changes.update(params)
        elif ctl == "toggle_bool":
            if on is None:
                on = bool(cur(f["key"]))
            if not isinstance(on, bool):
                raise SetupError(f"{f['title']}: on должно быть true или false", f["id"])
            changes[f["key"]] = on
            if on:
                changes.update(params)
        elif ctl == "toggle_value":
            key = f["key"]
            if on is None:
                on = cond_ok(cur(key), f["on_if"])
            if on:
                value = params.pop(key, None)
                if value is None:
                    value = cur(key) if cond_ok(cur(key), f["on_if"]) else f.get("on_default")
                if value is None or not cond_ok(value, f["on_if"]):
                    raise SetupError(f"«{f['title']}»: чтобы включить, заполните «{f['params'][0].get('label')}»", f["id"])
                changes[key] = value
                changes.update(params)
            else:
                changes[key] = copy.deepcopy(f["off"])
        elif ctl == "toggle_member":
            key, member = f["key"], f["member"]
            items = list(cur(key) or [])
            if on is None:
                on = member in items
            if on and member not in items:
                items.append(member)
            if not on:
                items = [x for x in items if x != member]
            order = f.get("order", [])
            items = sorted(items, key=lambda x: order.index(x) if x in order else len(order))
            changes[key] = items
            if on:
                changes.update(params)
        elif ctl == "radio":
            opt = r.get("option")
            if opt is None:
                opt = function_state(f, {**vals, **changes})["option"]
            option = next((o for o in f["options"] if o["value"] == opt), None)
            if option is None:
                allowed = ", ".join(o["value"] for o in f["options"])
                raise SetupError(f"«{f['title']}»: вариант «{opt}» недоступен (есть: {allowed})", f["id"])
            changes.update(copy.deepcopy(option["sets"]))
            for k, v in params.items():
                if k in option["sets"] and not same(option["sets"][k], v):
                    continue  # the option itself fixes this key (e.g. cmd clears windows_note)
                changes[k] = v
    return {k: v for k, v in changes.items() if not same(v, vals.get(k))}


# ───────────────────────────── TOML line editor ──────────────────────

HEADER_RE = re.compile(r"^\s*(\[\[?)\s*([^\[\]#]+?)\s*(\]\]?)\s*(#.*)?$")
KEY_RE = re.compile(r"""^(\s*)("(?:[^"\\]|\\.)*"|'[^']*'|[A-Za-z0-9_-]+)(\s*=\s*)(.*)$""")
BARE_KEY_RE = re.compile(r"[A-Za-z0-9_-]+")


def _unquote(k: str) -> str:
    if k.startswith('"'):
        return tomllib.loads(f"k = {k}")["k"]
    if k.startswith("'"):
        return k[1:-1]
    return k


def _header_name(text: str) -> tuple:
    return tuple(_unquote(p.strip()) for p in re.findall(r'"(?:[^"\\]|\\.)*"|\'[^\']*\'|[^.]+', text) if p.strip())


def _parse_value(text: str):
    return tomllib.loads("v = " + text)["v"]


def scan(lines: list[str]) -> list[dict]:
    """Headers and key lines with value extents; lines inside multi-line values are skipped."""
    out: list[dict] = []
    table, array, block = (), False, -1
    i = 0
    while i < len(lines):
        line = lines[i]
        h = HEADER_RE.match(line)
        if h and h.group(1) == h.group(3)[::-1].replace("]", "["):
            table, array, block = _header_name(h.group(2)), h.group(1) == "[[", i
            out.append({"kind": "header", "i": i, "name": table, "array": array})
            i += 1
            continue
        m = KEY_RE.match(line)
        if m:
            rest = m.group(4)
            buf, j = rest, None
            for k in range(i, min(len(lines), i + 2000)):
                if k > i:
                    buf += "\n" + lines[k]
                try:
                    full = _parse_value(buf)
                    j = k
                    break
                except tomllib.TOMLDecodeError:
                    continue
            if j is None:
                i += 1
                continue
            last = buf.rfind("\n") + 1
            value_text, gap, comment = buf, "", ""
            for hm in re.finditer("#", buf[last:]):
                cut = last + hm.start()
                head = buf[:cut]
                try:
                    if _parse_value(head) == full:
                        value_text = head.rstrip()
                        gap, comment = head[len(value_text):], buf[cut:]
                        break
                except tomllib.TOMLDecodeError:
                    continue
            out.append({"kind": "key", "i": i, "j": j, "table": table, "array": array, "block": block,
                        "key": _unquote(m.group(2)), "indent": m.group(1), "keytext": m.group(2), "sep": m.group(3),
                        "value_text": value_text, "gap": gap, "comment": comment})
            i = j + 1
            continue
        i += 1
    return out


def fmt_value(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        return str(int(v)) if v.is_integer() else repr(v)
    if isinstance(v, str):
        return json.dumps(v, ensure_ascii=False)
    if isinstance(v, list):
        return "[" + ", ".join(fmt_value(x) for x in v) + "]"
    raise SetupError(f"значение {v!r} не записывается в lean.toml")


def fmt_key(k: str) -> str:
    return k if BARE_KEY_RE.fullmatch(k) else json.dumps(k, ensure_ascii=False)


WAS_RE = re.compile(r"\(было: ([^)]*)\)\s*")


def _num_text(text: str) -> bool:
    return bool(re.fullmatch(r"-?\d+(\.\d+)?", text.strip()))


def refresh_comment(comment: str, old_text: str, new_text: str) -> str:
    """Trailing comment after a scalar value change.

    A comment that quotes the old number as a standalone number («андон через 15 мин») would contradict the new
    value, so it gets the prefix ``(было: 15)``; an earlier prefix is reused (the comment still describes that
    value) and dropped when the value returns to it. Comments without the number are left as they are (the preview
    flags them as possibly stale instead)."""
    if not comment.startswith("#") or not _num_text(old_text) or not _num_text(new_text):
        return comment
    body = comment[1:].lstrip()
    m = WAS_RE.match(body)
    ref = m.group(1).strip() if m else old_text.strip()
    if m:
        body = body[m.end():]
    if ref == new_text.strip():
        return "# " + body
    if m or re.search(rf"(?<![\d.,]){re.escape(ref)}(?![\d]|[.,]\d)", body):
        return f"# (было: {ref}) {body}"
    return comment


def _render_key(e: dict, value: Any, lines: list[str]) -> list[str]:
    prefix = e["indent"] + e["keytext"] + e["sep"]
    multiline = e["j"] > e["i"] and isinstance(value, list) and value
    if multiline:
        inner = re.match(r"\s*", lines[e["i"] + 1]).group(0) or e["indent"] + "  "
        body = [prefix + "["] + [inner + fmt_value(x) + "," for x in value]
        tail = e["indent"] + "]"
        return body + [tail + ((e["gap"] or " ") + e["comment"] if e["comment"] else "")]
    new = prefix + fmt_value(value)
    if not e["comment"]:
        return [new]
    if e["j"] == e["i"]:
        col = len(prefix) + len(e["value_text"]) + len(e["gap"])
        pad = col - len(new)
        comment = refresh_comment(e["comment"], e["value_text"], fmt_value(value))
        return [new + (" " * pad if pad >= 1 else " ") + comment]
    return [new + " " + e["comment"]]


def set_key(lines: list[str], section: str, key: str, value: Any) -> list[str]:
    entries = scan(lines)
    for e in entries:
        if e["kind"] == "key" and e["table"] == (section,) and not e["array"] and e["key"] == key:
            return lines[:e["i"]] + _render_key(e, value, lines) + lines[e["j"] + 1:]
    header = next((e for e in entries if e["kind"] == "header" and e["name"] == (section,) and not e["array"]), None)
    new_line = fmt_key(key) + " = " + fmt_value(value)
    if header is not None:
        keys = [e for e in entries if e["kind"] == "key" and e["block"] == header["i"]]
        pos = (keys[-1]["j"] + 1) if keys else header["i"] + 1
        indent = keys[-1]["indent"] if keys else ""
        return lines[:pos] + [indent + new_line] + lines[pos:]
    out = list(lines)
    while out and out[-1].strip() == "":
        out.pop()
    return out + ["", f"[{section}]", new_line, ""]


def del_key(lines: list[str], section: str, key: str) -> list[str]:
    for e in scan(lines):
        if e["kind"] == "key" and e["table"] == (section,) and not e["array"] and e["key"] == key:
            return lines[:e["i"]] + lines[e["j"] + 1:]
    return lines


def replace_watch(lines: list[str], items: list[dict]) -> list[str]:
    return replace_tables(lines, ("agents", "watch"), [{"name": x["name"], "codex_session": x["codex_session"]} for x in items])


def replace_tables(lines: list[str], name: tuple, items: list[dict]) -> list[str]:
    """Rewrite every ``[[name]]`` entry as ``items`` (keys in the given order) where the first entry stood."""
    header = "[[" + ".".join(name) + "]]"
    entries = scan(lines)
    heads = [e for e in entries if e["kind"] == "header" and e["array"] and e["name"] == name]
    blocks = []
    for h in heads:
        keys = [e for e in entries if e["kind"] == "key" and e["block"] == h["i"]]
        end = keys[-1]["j"] if keys else h["i"]
        blocks.append((h["i"], end))
    first_header = lines[heads[0]["i"]] if heads else header
    out = list(lines)
    for start, end in reversed(blocks):
        if (start, end) != blocks[0]:
            while start > 0 and out[start - 1].strip() == "":
                start -= 1
        del out[start:end + 1]
        if 0 < start < len(out) and out[start - 1].strip() == "" and out[start].strip() == "":
            del out[start]
    new: list[str] = []
    for k, item in enumerate(items):
        if k:
            new.append("")
        new.append(first_header if k == 0 else header)
        new += [fmt_key(key) + " = " + fmt_value(value) for key, value in item.items()]
    if not new:
        return out
    if blocks:
        pos = blocks[0][0]
        return out[:pos] + new + out[pos:]
    while out and out[-1].strip() == "":
        out.pop()
    return out + [""] + new + [""]


def edit_text(text: str, changes: dict) -> str:
    """Apply key changes as minimal line edits. Keys: 'section.key', 'people' (dict), 'agents.watch' (list)."""
    nl = "\r\n" if "\r\n" in text else "\n"
    lines = text.split(nl)
    old_raw = tomllib.loads(text)
    for key, value in changes.items():
        if key == "agents.watch":
            lines = replace_watch(lines, value)
        elif key == "resources":
            lines = replace_tables(lines, ("resources",), value)
        elif key == "people":
            old = old_raw.get("people") or {}
            for name in old:
                if name not in value:
                    lines = del_key(lines, "people", name)
            for name, aliases in value.items():
                if old.get(name) != aliases:
                    lines = set_key(lines, "people", name, aliases)
        else:
            sec, name = key.split(".", 1)
            lines = set_key(lines, sec, name, value)
    return nl.join(lines)


def expected_data(old: dict, changes: dict) -> dict:
    exp = copy.deepcopy(old)
    for key, value in changes.items():
        if key == "agents.watch":
            if value:
                exp.setdefault("agents", {})["watch"] = copy.deepcopy(value)
            else:
                exp.get("agents", {}).pop("watch", None)
        elif key == "resources":
            if value:
                exp["resources"] = copy.deepcopy(value)
            else:
                exp.pop("resources", None)
        elif key == "people":
            exp["people"] = copy.deepcopy(value)
        else:
            sec, name = key.split(".", 1)
            exp.setdefault(sec, {})[name] = copy.deepcopy(value)
    return exp


def _norm(d: dict) -> dict:
    d = copy.deepcopy(d)
    if d.get("agents") == {}:
        d.pop("agents")
    return d


def _short(v: Any, limit: int = 48) -> str:
    text = _show_value(v)
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def _option_label(f: dict, value: Any) -> str:
    o = next((o for o in f.get("options", []) if o["value"] == value), None)
    return o["label"] if o else "—"


def summarize(funcs: list[dict], vals: dict, changes: dict) -> list[dict]:
    """Plain-Russian change list by function: «Кто выпускает: Агент → Владелец», «Поезд выпуска: выключается (было 3)»."""
    merged = {**vals, **changes}
    out: list[dict] = []
    for f in funcs:
        keys = [k for k in f.get("keys", []) if k in changes]
        if not keys:
            continue
        a, b = function_state(f, vals), function_state(f, merged)
        ctl, main = f["control"], f.get("key")
        toggled = False
        if ctl == "radio" and a["option"] != b["option"]:
            out.append({"function": f["id"], "text": f"{f['title']}: {_option_label(f, a['option'])} → "
                                                       f"{_option_label(f, b['option'])}"})
            toggled = True
        elif ctl not in ("always", "radio") and a["on"] != b["on"]:
            text = f"{f['title']}: {'включается' if b['on'] else 'выключается'}"
            if ctl == "toggle_value":
                text += f" ({_short(merged.get(main))})" if b["on"] else f" (было {_short(vals.get(main))})"
            out.append({"function": f["id"], "text": text})
            toggled = True
        if ctl not in ("always", "radio") and not b["on"]:
            continue  # parameters of a function being switched off do not matter
        for prm in f.get("params", []):
            k = prm["key"]
            if k not in changes or (toggled and k == main):
                continue
            out.append({"function": f["id"], "text": f"{f['title']} · {prm.get('label', prm['name'])}: "
                                                       f"{_short(vals.get(k))} → {_short(changes[k])}"})
    return out


def stale_comments(text: str, funcs: list[dict], vals: dict, changes: dict) -> list[dict]:
    """Comments that may now describe the old value: trailing comments of changed keys and, when a radio option
    changes, the comment on the header of the table it writes. The file keeps them (see ``refresh_comment``)."""
    nl = "\r\n" if "\r\n" in text else "\n"
    entries = scan(text.split(nl))
    out: list[dict] = []
    seen: set = set()
    for key, value in changes.items():
        if key in ("people", "agents.watch") or "." not in key:
            continue
        sec, name = key.split(".", 1)
        e = next((x for x in entries if x["kind"] == "key" and x["table"] == (sec,) and not x["array"]
                  and x["key"] == name), None)
        if e and e["comment"] and key not in seen:
            seen.add(key)
            marked = e["j"] == e["i"] and refresh_comment(e["comment"], e["value_text"], fmt_value(value)) != e["comment"]
            out.append({"key": key, "line": e["i"] + 1, "comment": e["comment"], "marked": marked,
                        "message": f"комментарий у {key} описывал прежнее значение "
                                   + ("— помечен «было»" if marked else "— проверьте его")})
    merged = {**vals, **changes}
    for f in funcs:
        if f["control"] != "radio" or function_state(f, vals)["option"] == function_state(f, merged)["option"]:
            continue
        for sec in sorted({k.split(".", 1)[0] for k in f["keys"] if k in changes and "." in k}):
            h = next((x for x in entries if x["kind"] == "header" and x["name"] == (sec,) and not x["array"]), None)
            if h is None:
                continue
            m = HEADER_RE.match(text.split(nl)[h["i"]])
            comment = (m.group(4) or "") if m else ""
            if comment and ("[" + sec) not in seen:
                seen.add("[" + sec)
                out.append({"key": f"[{sec}]", "line": h["i"] + 1, "comment": comment, "marked": False,
                            "message": f"комментарий к разделу [{sec}] мог устареть после смены «{f['title']}» — проверьте"})
    return out


# ───────────────────────────── setup service ─────────────────────────

def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _key_ref(funcs: list[dict], message: str) -> tuple[str, str]:
    """(function, key) a loader message names; the longest matching key wins (news.feed_path over news)."""
    best = ("", "")
    for f in funcs:
        for k in f.get("keys", []):
            if re.search(rf"(?<![\w.]){re.escape(k)}(?![\w])", message) and len(k) > len(best[1]):
                best = (f["id"], k)
    return best


def _present(raw: dict, key: str) -> bool:
    """True when ``key`` is written in the file (not a loader default)."""
    if key in ("people", "agents.watch", "resources"):
        node = raw.get(key) if key != "agents.watch" else (raw.get("agents") or {}).get("watch")
        return node is not None
    sec, name = key.split(".", 1)
    return isinstance(raw.get(sec), dict) and name in raw[sec]


class Setup:
    """Catalogue + current values + guarded writes for one lean.toml."""

    def __init__(self, config: Path, lean=None, restarter: Callable[[Path], dict] | None = None,
                 features: dict | None = None):
        self.path = Path(config).expanduser().resolve()
        self.lean = lean or load_lean()
        self.features = features if features is not None else detect_features(self.lean)
        self.funcs = visible_functions(self.features)
        self.restarter = restarter or restart_sync
        self.lock = threading.Lock()

    # reading
    def read(self) -> tuple[str, dict, Any, dict]:
        try:
            text = self.path.read_text(encoding="utf-8")
        except OSError as error:
            raise SetupError(f"не читается {self.path}: {error}") from None
        try:
            raw = tomllib.loads(text)
        except tomllib.TOMLDecodeError as error:
            raise SetupError(f"lean.toml не разбирается: {error}") from None
        try:
            cfg = self.lean.load_config(self.path)
        except self.lean.LeanError as error:
            raise SetupError(f"технолог не принимает текущую конфигурацию: {error}") from None
        return text, raw, cfg, effective_values(cfg, raw)

    def snapshot(self) -> dict:
        text, raw, cfg, vals = self.read()
        explicit = [k for k in catalogue_keys() if _present(raw, k)]
        stations = []
        for st in STATIONS:
            stations.append({**st, "functions": [self._fview(f, vals, explicit) for f in self.funcs if f["station"] == st["id"]]})
        master = next((self._fview(f, vals, explicit) for f in self.funcs if f["station"] == "master"), None)
        return {"project": cfg.name, "config": str(self.path), "base_sha": sha(text), "features": self.features,
                "master": master, "stations": stations, "values": vals, "explicit": explicit,
                "issues": dependency_issues(self.funcs, vals)}

    def _fview(self, f: dict, vals: dict, explicit: list | None = None) -> dict:
        view = {k: copy.deepcopy(v) for k, v in f.items() if k not in ("requires",)}
        view.update(function_state(f, vals))
        view["values"] = {p["key"]: vals.get(p["key"]) for p in f.get("params", [])}
        for p in view.get("params", []):
            p["value"] = vals.get(p["key"])
            if p.get("derived_from") and explicit is not None and p["key"] not in explicit:
                # Not written in the file: the technologist derives it from the cooldown, the panel says so.
                cool = vals.get(p["derived_from"])
                p["derived"] = True
                p["hint"] = (f"не задано — по паузе: 24·60 / {cool:g} = {p['value']} за сутки" if _num(cool)
                             else p.get("hint", ""))
        view["requires"] = [{"if": r.get("if", {}), "need": r["need"], "unless": r.get("unless") or {},
                             "hint": r.get("hint") or r["msg"]}
                            for r in f.get("requires", [])]
        return view

    # writing
    def preview(self, request: dict) -> dict:
        text, raw, cfg, vals = self.read()
        out = {"ok": False, "base_sha": sha(text), "errors": [], "warnings": [], "diff": "", "changes": [],
               "summary": [], "stale": [], "new_text": None}
        try:
            changes = plan_changes(self.funcs, vals, request)
        except SetupError as error:
            out["errors"].append(error.as_issue())
            return out
        merged = {**vals, **changes}
        out["changes"] = [{"key": k, "old": vals.get(k), "new": v} for k, v in changes.items()]
        out["summary"] = summarize(self.funcs, vals, changes)
        before = dependency_issues(self.funcs, vals)
        # block only on issues this request introduces; ones the file already has (lean accepted it) are warnings
        out["warnings"] = [i for i in dependency_issues(self.funcs, merged) if i in before]
        out["errors"] = [i for i in dependency_issues(self.funcs, merged) if i not in before]
        if out["errors"]:
            return out
        if not changes:
            out["ok"] = True
            return out
        new = edit_text(text, changes)
        try:
            new_raw = tomllib.loads(new)
        except tomllib.TOMLDecodeError as error:
            out["errors"].append({"function": "", "key": "", "message": f"правка дала неразбираемый TOML ({error}); файл не тронут"})
            return out
        if _norm(new_raw) != _norm(expected_data(raw, changes)):
            out["errors"].append({"function": "", "key": "", "message": "правка изменила бы лишнее (ключ записан нестандартно: "
                                  "точкой или встроенной таблицей) — поправьте эти ключи в lean.toml вручную"})
            return out
        message = self.validate(new)
        if message:
            fid, key = _key_ref(self.funcs, message)
            out["errors"].append({"function": fid, "key": key, "message": message})
            return out
        out["stale"] = stale_comments(text, self.funcs, vals, changes)
        out.update(ok=True, new_text=new,
                   diff="".join(difflib.unified_diff(text.splitlines(True), new.splitlines(True),
                                                     "lean.toml", "lean.toml (новый)", n=1)))
        return out

    def validate(self, text: str) -> str:
        """'' when lean.load_config accepts ``text`` from a temp file beside the config; else the loader's message."""
        fd, tmp = tempfile.mkstemp(prefix=CHECK_PREFIX, suffix=".toml", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
            self.lean.load_config(Path(tmp))
            return ""
        except self.lean.LeanError as error:
            return f"Технолог не примет такую конфигурацию: {error}"
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass

    def apply(self, request: dict, base_sha: str | None = None, restart: bool = False) -> dict:
        with self.lock:
            res = self.preview(request)
            if base_sha and res["base_sha"] != base_sha:
                res["ok"] = False
                res["errors"] = [{"function": "", "key": "", "message": "lean.toml изменился на диске после проверки — обновите страницу"}]
            if not res["ok"]:
                res.pop("new_text", None)
                return res
            new = res.pop("new_text")
            res["written"] = False
            if new is None:
                res["note"] = "изменений нет"
            else:
                res["backup"] = str(self.backup())
                atomic_write(self.path, new)
                res["written"] = True
            if restart:
                res["restart"] = self.restarter(self.path)
            return res

    def backup(self) -> Path:
        return backup_file(self.path)

    def run_restart(self) -> dict:
        return self.restarter(self.path)

    # project documents: strategy (mission, vision, strategy) and the R&D charter
    def _doc_specs(self, cfg) -> list[dict]:
        specs = []
        strat = getattr(cfg, "strategy", None) or {}
        if self.features.get("strategy") and (strat.get("enabled") or str(strat.get("path") or "").strip()):
            specs.append({"id": "strategy", "title": "Миссия, видение, стратегия", "key": "strategy.path",
                          "rel": str(strat.get("path") or "").strip(),
                          "stems": getattr(self.lean, "STRATEGY_STEMS", {}), "check": getattr(self.lean, "strategy_sections", None),
                          "enabled": bool(strat.get("enabled"))})
        rnd = getattr(cfg, "rnd", None) or {}
        if self.features.get("rnd") and str(rnd.get("charter") or "").strip():
            specs.append({"id": "rnd", "title": "Устав R&D", "key": "rnd.charter", "rel": str(rnd["charter"]).strip(),
                          "stems": getattr(self.lean, "RND_STEMS", {}), "check": getattr(self.lean, "rnd_sections", None),
                          "enabled": bool(rnd.get("enabled"))})
        return specs

    @staticmethod
    def _doc_file(cfg, rel: str) -> Path:
        """The document's resolved path inside the project root; SetupError(code 403) for an empty or escaping path."""
        if not rel:
            raise SetupError("путь к документу не задан", code=403)
        root = Path(cfg.root).resolve()
        f = (root / rel).resolve()
        if Path(rel).is_absolute() or not f.is_relative_to(root):
            raise SetupError(f"{rel}: путь вне проекта — документ не читается и не сохраняется отсюда", code=403)
        return f

    def _doc_view(self, cfg, spec: dict) -> dict:
        view = {"id": spec["id"], "title": spec["title"], "key": spec["key"], "path": spec["rel"], "enabled": spec["enabled"],
                "required": list(spec["stems"]), "text": "", "sha": "", "exists": False, "sections": [], "missing": [],
                "error": "", "editable": False}
        try:
            f = self._doc_file(cfg, spec["rel"])
        except SetupError as error:
            view["error"] = str(error)
            return view
        if f.exists():
            try:
                raw = f.read_bytes()
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                view["error"] = f"{spec['rel']}: не UTF-8 — правьте файл вручную"
                return view
            except OSError as error:
                view["error"] = f"{spec['rel']} не читается: {error}"
                return view
            if len(raw) > DOC_MAX_BYTES:
                view["error"] = f"{spec['rel']}: больше {DOC_MAX_BYTES // 1024} КБ — правьте файл вручную"
                return view
            view.update(text=text, sha=sha(text), exists=True)
        view["editable"] = True
        view["sections"] = doc_sections(view["text"], spec["stems"])
        view["missing"] = list(spec["check"](view["text"])) if spec["check"] else []
        return view

    def docs(self) -> dict:
        _, _, cfg, _ = self.read()
        return {"project": cfg.name, "docs": [self._doc_view(cfg, s) for s in self._doc_specs(cfg)],
                "strategy_feature": bool(self.features.get("strategy")), "max_bytes": DOC_MAX_BYTES}

    def save_doc(self, doc_id: str, text: Any, base_sha: Any) -> tuple[int, dict]:
        """(HTTP code, body). 200 saved; 404 unknown id; 403 path outside the project; 409 changed on disk since
        base_sha (body carries the current document); 422 text refused (missing required sections, empty, too big)."""
        if not isinstance(text, str) or not isinstance(base_sha, str):
            return 400, {"ok": False, "error": "нужны поля text и base_sha (строки)"}
        text = text.replace("\r\n", "\n")
        with self.lock:
            _, _, cfg, _ = self.read()
            spec = next((s for s in self._doc_specs(cfg) if s["id"] == doc_id), None)
            if spec is None:
                return 404, {"ok": False, "error": f"документ «{doc_id}» не настроен в lean.toml"}
            try:
                f = self._doc_file(cfg, spec["rel"])
            except SetupError as error:
                return 403, {"ok": False, "error": str(error)}
            current = self._doc_view(cfg, spec)
            if not current["editable"]:
                return 422, {"ok": False, "error": current["error"], "doc": current}
            if current["sha"] != base_sha:
                return 409, {"ok": False, "error": f"{spec['rel']} изменился на диске после открытия — загрузите текущую версию",
                             "doc": current}
            size = len(text.encode("utf-8"))
            if size > DOC_MAX_BYTES:
                return 422, {"ok": False, "error": f"документ больше {DOC_MAX_BYTES // 1024} КБ ({size // 1024} КБ) — сократите"}
            if not text.strip():
                return 422, {"ok": False, "error": "документ пуст — пустой документ останавливает работу, которая на нём держится"}
            missing = list(spec["check"](text)) if spec["check"] else []
            if missing:
                names = ", ".join(f"«{m}»" for m in missing)
                return 422, {"ok": False, "missing": missing,
                             "error": f"нет {'раздела' if len(missing) == 1 else 'разделов'} {names} — нужен заголовок Markdown "
                                      f"с этим словом (например «## {missing[0]}»)"}
            if text == current["text"]:
                return 200, {"ok": True, "written": False, "note": "изменений нет", "doc": current}
            backup = str(backup_file(f)) if f.exists() else ""
            f.parent.mkdir(parents=True, exist_ok=True)
            atomic_write(f, text)
            return 200, {"ok": True, "written": True, "backup": backup, "doc": self._doc_view(cfg, spec)}


def backup_file(path: Path) -> Path:
    """Timestamped copy ``<name>.bak-YYYYmmdd-HHMMSS`` next to ``path``; keeps the last BACKUP_KEEP."""
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    dest = path.with_name(f"{path.name}{BACKUP_INFIX}{stamp}")
    n = 1
    while dest.exists():
        dest = path.with_name(f"{path.name}{BACKUP_INFIX}{stamp}-{n}")
        n += 1
    dest.write_bytes(path.read_bytes())
    rotate_backups(path)
    return dest


HEADING_RE = re.compile(r"^[ \t]{0,3}(#{1,6})[ \t]+(.+?)[ \t]*#*[ \t]*$")


def doc_sections(text: str, stems: dict) -> list[dict]:
    """H1/H2 sections of a Markdown document: [{"name", "level", "body", "role"}]. ``body`` runs to the next H1/H2
    (deeper headings stay inside). ``role`` names the required section the heading stands for (e.g. «Миссия»), or
    «Ценности» (optional); each role goes to one section: an H2 that starts with the word, else the first H2 naming it,
    else an H1 (a title like «# Миссия, видение, стратегия …» does not take the role from «## Миссия — …»)."""
    stems = {**stems, "Ценности": ("ценност", "values")}
    lines, out, fence = (text or "").split("\n"), [], False
    for i, line in enumerate(lines):
        if line.lstrip().startswith(("```", "~~~")):
            fence = not fence
            continue
        m = None if fence else HEADING_RE.match(line)
        if m and len(m.group(1)) <= 2:
            out.append({"name": m.group(2).strip(), "level": len(m.group(1)), "start": i, "role": ""})
    for n, sec in enumerate(out):
        end = out[n + 1]["start"] if n + 1 < len(out) else len(lines)
        sec["body"] = "\n".join(lines[sec.pop("start") + 1:end]).strip("\n")
    for role, words in stems.items():
        pat = re.compile(r"(?<!\w)(?:" + "|".join(words) + ")", re.I)
        cands = [s for s in out if not s["role"] and pat.search(s["name"])]
        lead = [s for s in cands if pat.match(s["name"].lstrip("«\"'* "))]
        h2 = [s for s in cands if s["level"] == 2]
        pick = ([s for s in lead if s["level"] == 2] or h2 or lead or cands or [None])[0]
        if pick is not None:
            pick["role"] = role
    return out


def backups_of(path: Path) -> list[Path]:
    """Backups oldest first (by modification time, then name)."""
    items = [p for p in path.parent.glob(path.name + BACKUP_INFIX + "*") if p.is_file()]
    return sorted(items, key=lambda p: (p.stat().st_mtime_ns, p.name))


def rotate_backups(path: Path, keep: int = BACKUP_KEEP) -> None:
    items = backups_of(path)
    for old in items[:-keep] if len(items) > keep else []:
        try:
            old.unlink()
        except OSError:
            pass


def atomic_write(path: Path, text: str) -> None:
    mode = path.stat().st_mode & 0o7777 if path.exists() else 0o644
    fd, tmp = tempfile.mkstemp(prefix=".lean_setup-write-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def restart_sync(config: Path) -> dict:
    """lean.py stop, then start; returns codes and output tails."""
    steps = []
    for cmd in ("stop", "start"):
        try:
            r = subprocess.run([sys.executable, "-B", str(HERE / "lean.py"), "--config", str(config), cmd],
                               capture_output=True, text=True, timeout=180)
            steps.append({"cmd": cmd, "rc": r.returncode, "out": (r.stdout + r.stderr).strip()[-600:]})
        except (OSError, subprocess.TimeoutExpired) as error:
            steps.append({"cmd": cmd, "rc": -1, "out": str(error)})
        if steps[-1]["rc"] != 0:
            break
    return {"ok": all(s["rc"] == 0 for s in steps), "steps": steps}


def restart_detached(config: Path) -> dict:
    """Restart in a new session: lean.py stop also shuts down the dashboard that may host this page."""
    try:
        subprocess.Popen([sys.executable, "-B", str(Path(__file__).resolve()), "--config", str(config), "restart"],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
        return {"ok": True, "detached": True, "steps": []}
    except OSError as error:
        return {"ok": False, "detached": True, "steps": [{"cmd": "restart", "rc": -1, "out": str(error)}]}


# ───────────────────────────── HTTP ──────────────────────────────────

class SetupApp:
    """Request router for /setup and /api/setup*, mountable on any BaseHTTPRequestHandler server."""

    def __init__(self, setup: Setup, token: str | None = None, page_path: Path = PAGE):
        self.setup = setup
        self.token = token or secrets.token_urlsafe(32)
        self.page_path = page_path

    @staticmethod
    def _json(code: int, obj: Any) -> tuple[int, str, bytes]:
        return code, "application/json; charset=utf-8", json.dumps(obj, ensure_ascii=False).encode("utf-8")

    def _origin_ok(self, headers, port: int) -> bool:
        allowed = {f"127.0.0.1:{port}", f"localhost:{port}"}
        host = (headers.get("Host") or "").strip().lower()
        if host not in allowed:
            return False
        origin = (headers.get("Origin") or "").strip().lower()
        return not origin or origin in {f"http://{h}" for h in allowed}

    def handle(self, method: str, path: str, headers, body: bytes, port: int):
        """(code, content type, body) for setup paths; None for anything else (the host server handles it)."""
        path = path.split("?", 1)[0]
        if path not in {"/setup", "/api/setup", "/api/setup/preview", "/api/setup/apply", "/api/setup/docs",
                        "/api/setup/docs/save"}:
            return None
        if not self._origin_ok(headers, port):
            return self._json(403, {"error": "доступ только с этой машины (127.0.0.1)"})
        if method == "GET" and path == "/setup":
            try:
                page = self.page_path.read_text(encoding="utf-8")
            except OSError as error:
                return 500, "text/html; charset=utf-8", f"<p>Страница настройки не найдена: {error}</p>".encode()
            return 200, "text/html; charset=utf-8", page.replace(TOKEN_PLACEHOLDER, self.token).encode("utf-8")
        if method == "GET" and path == "/api/setup":
            try:
                return self._json(200, self.setup.snapshot())
            except Exception as error:  # noqa: BLE001
                return self._json(500, {"error": str(error)})
        if method == "GET" and path == "/api/setup/docs":
            try:
                return self._json(200, self.setup.docs())
            except Exception as error:  # noqa: BLE001
                return self._json(500, {"error": str(error)})
        if method != "POST" or path in {"/api/setup", "/api/setup/docs"}:
            return self._json(405, {"error": "метод не поддерживается"})
        if not secrets.compare_digest(headers.get("X-Lean-Setup-Token") or "", self.token):
            return self._json(403, {"error": "нет ключа страницы — откройте настройку заново"})
        if "application/json" not in (headers.get("Content-Type") or ""):
            return self._json(415, {"error": "нужен JSON"})
        try:
            data = json.loads(body.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            return self._json(400, {"error": "тело запроса — не JSON"})
        if not isinstance(data, dict):
            return self._json(400, {"error": "тело запроса — объект"})
        if path == "/api/setup/docs/save":
            try:
                code, res = self.setup.save_doc(str(data.get("id") or ""), data.get("text"), data.get("base_sha"))
            except SetupError as error:
                code, res = 422, {"ok": False, "error": str(error)}
            except Exception as error:  # noqa: BLE001
                code, res = 500, {"ok": False, "error": f"внутренняя ошибка настройки: {error}"}
            return self._json(code, res)
        req = data.get("functions") or {}
        try:
            if path == "/api/setup/preview":
                res = self.setup.preview(req)
                res.pop("new_text", None)
            else:
                res = self.setup.apply(req, base_sha=data.get("base_sha"), restart=bool(data.get("restart")))
        except SetupError as error:
            res = {"ok": False, "errors": [error.as_issue()]}
        except Exception as error:  # noqa: BLE001 — the page shows it inline instead of a dropped connection
            return self._json(500, {"ok": False, "error": f"внутренняя ошибка настройки: {error}",
                                    "errors": [{"function": "", "key": "", "message": f"внутренняя ошибка настройки: {error}"}]})
        return self._json(200 if res.get("ok") else 422, res)


def _serve(handler: BaseHTTPRequestHandler, app: SetupApp, method: str) -> bool:
    body = b""
    if method == "POST":
        try:
            length = int(handler.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length < 0 or length > MAX_BODY:
            handler.send_response(413)
            handler.end_headers()
            return True
        body = handler.rfile.read(length)
    res = app.handle(method, handler.path, handler.headers, body, handler.server.server_address[1])
    if res is None:
        return False
    code, ctype, payload = res
    handler.send_response(code)
    handler.send_header("Content-Type", ctype)
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.send_header("X-Frame-Options", "DENY")
    handler.send_header("Referrer-Policy", "no-referrer")
    handler.send_header("Content-Length", str(len(payload)))
    handler.end_headers()
    handler.wfile.write(payload)
    return True


def register(handler_cls: type, app: SetupApp) -> type:
    """A subclass of ``handler_cls`` that serves the setup paths first (for lean_dash.make_handler's class)."""
    class SetupMounted(handler_cls):  # type: ignore[misc, valid-type]
        def do_GET(self):  # noqa: N802
            if not _serve(self, app, "GET"):
                super().do_GET()

        def do_POST(self):  # noqa: N802
            if not _serve(self, app, "POST"):
                parent = getattr(super(), "do_POST", None)
                if parent:
                    parent()
                else:
                    self.send_response(404)
                    self.end_headers()
    return SetupMounted


def mount_for_dash(config: Path, lean=None) -> SetupApp:
    """What lean_dash calls: an app whose restart runs detached (stop shuts the dashboard down too)."""
    return SetupApp(Setup(config, lean=lean, restarter=restart_detached))


def make_server(app: SetupApp, port: int = 0, host: str = "127.0.0.1") -> ThreadingHTTPServer:
    if host not in {"127.0.0.1", "localhost", "::1"}:
        raise SetupError("настройка линии слушает только 127.0.0.1")

    class Base(BaseHTTPRequestHandler):
        server_version = "lean-setup/1"

        def log_message(self, fmt, *args):
            pass

        def do_GET(self):  # noqa: N802
            if self.path.split("?", 1)[0] in {"/", "/index.html"}:
                self.send_response(302)
                self.send_header("Location", "/setup")
                self.end_headers()
                return
            self.send_response(404)
            self.end_headers()

    server = ThreadingHTTPServer((host, port), register(Base, app))
    server.daemon_threads = True
    return server


# ───────────────────────────── CLI ───────────────────────────────────

def _show_value(v: Any) -> str:
    if isinstance(v, bool):
        return "да" if v else "нет"
    if isinstance(v, list):
        if v and isinstance(v[0], dict) and "codex_session" in v[0]:
            return "; ".join(f"{x.get('name')} = {x.get('codex_session')}" for x in v) or "—"
        if v and isinstance(v[0], dict):  # [[resources]]
            return "; ".join(f"{x.get('name')} ×{x.get('capacity', 1)}" for x in v) or "—"
        return ", ".join(map(str, v)) or "—"
    if isinstance(v, dict):
        return "; ".join(f"{k}: {', '.join(a)}" for k, a in v.items()) or "—"
    if v is None or v == "":
        return "—"
    return str(v)


def _visible_param(p: dict, vals: dict) -> bool:
    return all(cond_ok(vals.get(k), c) for k, c in (p.get("when") or {}).items())


def render_show(snap: dict) -> str:
    lines = [f"Настройка линии «{snap['project']}» — {snap['config']}"]
    vals = snap.get("values") or {}

    def func_lines(f: dict, pad: str) -> list[str]:
        out = []
        if f["control"] == "radio":
            opts = "  ".join(("◉ " if o["value"] == f["option"] else "○ ") + o["label"]
                             + (" (по умолчанию)" if o.get("default") else "") for o in f["options"])
            out.append(f"{pad}{f['title']}: {opts}")
        else:
            box = "☑" if f["on"] else "☐"
            tail = " (всегда)" if f["control"] == "always" else ""
            out.append(f"{pad}{box} {f['title']}{tail}")
        out.append(f"{pad}    {f['explain']}")
        if f["on"] or f["control"] == "radio":
            shown = [p for p in f.get("params", []) if _visible_param(p, vals)]
            for p in shown:
                ro = " (только чтение)" if p.get("readonly") else ""
                out.append(f"{pad}    · {p.get('label', p['name'])}: {_show_value(p['value'])}   [{p['key']}]{ro}")
        keys = ", ".join(f.get("keys", []))
        out.append(f"{pad}    ключи: {keys}   · id: {f['id']}")
        return out

    if snap.get("master"):
        lines.append("")
        lines += func_lines(snap["master"], "")
    for st in snap["stations"]:
        lines.append("")
        lines.append(f"{st['n']}. {st['title']} — {st['explain']}")
        for f in st["functions"]:
            lines += func_lines(f, "  ")
    issues = snap.get("issues") or []
    lines.append("")
    if issues:
        lines.append("Зависимости нарушены:")
        lines += [f"  ⚠ {i['message']}  [{i['function']}]" for i in issues]
    else:
        lines.append("Зависимости между функциями соблюдены.")
    return "\n".join(lines)


def parse_set_args(setup: Setup, fid: str, state: str, params: list[str]) -> dict:
    f = next((x for x in setup.funcs if x["id"] == fid), None)
    if f is None:
        ids = ", ".join(x["id"] for x in setup.funcs)
        raise SetupError(f"неизвестная функция «{fid}» (есть: {ids})")
    req: dict = {"params": {}}
    if f["control"] == "radio":
        aliases = {"on": "enforce", "off": "observe"} if fid == "enforce" else {}
        req["option"] = aliases.get(state, state)
    elif state in ("on", "off"):
        req["on"] = state == "on"
    else:
        raise SetupError(f"«{f['title']}»: укажите on или off")
    for item in params:
        name, sep, value = item.partition("=")
        if not sep:
            raise SetupError(f"параметр «{item}»: нужно имя=значение")
        req["params"][name.strip()] = value
    return {fid: req}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="lean_setup.py", description="Настройка линии lean по функциям")
    ap.add_argument("--config", required=True, help="путь к .claude/lean.toml")
    ap.add_argument("--json", action="store_true", help="вывод в JSON")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("show")
    p.add_argument("--json", action="store_true", dest="json_sub", help="вывод в JSON")
    p = sub.add_parser("set")
    p.add_argument("function")
    p.add_argument("state", help="on | off | вариант радиокнопки")
    p.add_argument("params", nargs="*", help="параметр=значение (списки через запятую)")
    p.add_argument("--restart", action="store_true", help="после записи перезапустить технолога (lean.py stop/start)")
    p.add_argument("--dry-run", action="store_true", help="только показать изменения и проверку")
    p.add_argument("--json", action="store_true", dest="json_sub", help="вывод в JSON")
    p = sub.add_parser("serve")
    p.add_argument("--port", type=int, default=0)
    p.add_argument("--host", default="127.0.0.1")
    sub.add_parser("restart", help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    args.json = args.json or getattr(args, "json_sub", False)
    try:
        setup = Setup(Path(args.config))
        if args.cmd == "show":
            snap = setup.snapshot()
            print(json.dumps(snap, ensure_ascii=False, indent=1) if args.json else render_show(snap))
            return 0
        if args.cmd == "set":
            req = parse_set_args(setup, args.function, args.state, args.params)
            res = setup.preview(req) if args.dry_run else setup.apply(req, restart=args.restart)
            res.pop("new_text", None)
            if args.json:
                print(json.dumps(res, ensure_ascii=False, indent=1))
            else:
                for e in res.get("errors", []):
                    print(f"Отказ: {e['message']}", file=sys.stderr)
                for e in res.get("warnings", []):
                    print(f"Внимание (уже было в файле): {e['message']}", file=sys.stderr)
                if res.get("summary"):
                    print("Что изменится:")
                    for item in res["summary"]:
                        print(f"  · {item['text']}")
                for item in res.get("stale", []):
                    print(f"  ⚠ строка {item['line']}: {item['message']}")
                if res.get("diff"):
                    print(res["diff"], end="")
                if res.get("ok"):
                    if args.dry_run:
                        print("Проверка пройдена, файл не изменён (--dry-run)." if res.get("changes") else "Изменений нет.")
                    elif res.get("written"):
                        print(f"Записано. Копия: {res['backup']}")
                    else:
                        print("Изменений нет.")
                    if res.get("restart"):
                        print("Перезапуск технолога: " + ("готово" if res["restart"]["ok"] else "ошибка — " + json.dumps(res["restart"]["steps"], ensure_ascii=False)))
            return 0 if res.get("ok") else 2
        if args.cmd == "restart":
            res = setup.run_restart()
            print(json.dumps(res, ensure_ascii=False))
            return 0 if res["ok"] else 1
        if args.cmd == "serve":
            app = SetupApp(setup)
            server = make_server(app, args.port, args.host)
            host, port = server.server_address[:2]
            print(f"Настройка линии: http://{host}:{port}/setup", flush=True)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass
            finally:
                server.server_close()
            return 0
    except SetupError as error:
        print(f"lean_setup: {error}", file=sys.stderr)
        return error.code
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
