#!/usr/bin/env python3
"""Built-in task board for the Claude Booster lean (task-to-release conveyor).

Purpose
-------
Serve one project's board on a loopback port: task cards, focus, journal,
audits and documents, with a small HTML view and a JSON API. The API shape is
the same as an existing project monitor can expose (``/api/workspace``), so the lean conveyor
technologist (``lean.py``) talks to both boards through one client.

Contract
--------
GET  /                      HTML board (columns by status, asks, journal, audits)
GET  /data.json             summary snapshot
GET  /api/workspace         full workspace {tasks, focus, documents, entries, ...}
GET  /api/workspace?view=queue      open tasks + focus
GET  /api/workspace?task=ID         one task + its latest entries
GET  /api/workspace?entry=ID        one journal/audit record
GET  /api/workspace?document=ID     one document
GET  /source?file=REL       evidence file under the project root (docs/, reports/, outputs/)
POST /api/workspace         {"kind","id","fields","actor","version"} -> {"record","changed"}
                            409 on a stale version, 400 on invalid input, 403 off loopback.

Records are ``(kind, id)`` with a monotonically increasing ``version``; every
write is kept in ``history``. Kinds: task, document, journal, audit, focus.
Task statuses: open, in_progress, ready, released, done, hold, not_verified.
A deferred card is ``open`` with ``fields.deferred == "yes"``.

CLI
---
    lean_board.py --port 18800 --root /path/to/project [--data PATH] [--title NAME]

Limitations
-----------
Single-process SQLite; loopback only; no authentication (the host is the user's
own machine). Markdown in bodies is shown as preformatted text.

ENV / Files
-----------
Data defaults to ``<root>/.claude/lean/board.sqlite3`` (owner-only).
"""
from __future__ import annotations

import argparse
import hashlib
import html
import json
import mimetypes
import os
import re
import sqlite3
import sys
from contextlib import contextmanager
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

KINDS = {"task", "document", "journal", "audit", "focus"}
STATUSES = {"released", "ready", "in_progress", "hold", "open", "done", "not_verified"}
VERDICTS = {"PASS", "FAIL", "НЕ ПРОВЕРЕНО"}
TEXT_LIMITS = {
    "task": {"result": 1200, "blocker": 800, "next": 400, "timing": 200, "hold_verdict": 400},
    "journal": {"result": 1200, "body": 4000, "next": 400, "timing": 200},
    "audit": {"result": 1200, "body": 4000, "next": 400, "timing": 200, "criterion": 400},
}
ID_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,95}")
EVIDENCE_DIRS = {"docs", "reports", "outputs"}
READABLE = {".md", ".json", ".log", ".txt", ".png", ".jpg", ".jpeg", ".pdf", ".html"}
MAX_BODY = 2 * 1024 * 1024
COLUMNS = (
    ("queue", "Очередь"), ("in_progress", "В работе"), ("ready", "Проверка"),
    ("released", "Выпущено"), ("done", "Принято"), ("hold", "Ждём людей"),
    ("deferred", "Отложено"), ("not_verified", "Не проверено"),
)
STATUS_LABEL = {"open": "Открыто", "in_progress": "Начато", "ready": "Готово к проверке",
                "released": "Выпущено", "done": "Принято", "hold": "На удержании",
                "not_verified": "Не проверено"}


def now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


class Conflict(ValueError):
    """The record changed since the client read it."""


class Store:
    def __init__(self, path: Path, limits: dict | None = None):
        self.path = path
        self.limits = limits or {}
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.db() as c:
            cols = ("kind TEXT NOT NULL, id TEXT NOT NULL, version INTEGER NOT NULL, actor TEXT NOT NULL, "
                    "updated_at TEXT NOT NULL, fields TEXT NOT NULL")
            c.execute(f"CREATE TABLE IF NOT EXISTS records ({cols}, PRIMARY KEY (kind, id))")
            c.execute(f"CREATE TABLE IF NOT EXISTS history ({cols}, PRIMARY KEY (kind, id, version))")
            c.execute("CREATE TABLE IF NOT EXISTS metadata (name TEXT PRIMARY KEY, value TEXT NOT NULL)")
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass

    @contextmanager
    def db(self):
        c = sqlite3.connect(self.path, timeout=15)
        c.row_factory = sqlite3.Row
        try:
            with c:
                yield c
        finally:
            c.close()

    @staticmethod
    def record(row) -> dict:
        item = json.loads(row["fields"])
        item.update({k: row[k] for k in ("kind", "id", "version", "actor", "updated_at")})
        return item

    def read(self) -> dict:
        with self.db() as c:
            items = [self.record(r) for r in c.execute("SELECT * FROM records ORDER BY updated_at DESC, kind, id")]
        tasks = [i for i in items if i["kind"] == "task"]
        tasks.sort(key=lambda t: (t.get("status") != "hold", int(t.get("order") or 999) if str(t.get("order", "")).lstrip("-").isdigit() else 999, str(t.get("due") or "9999")))
        digest = hashlib.sha256(json.dumps(items, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        return {
            "tasks": tasks,
            "focus": next((i for i in items if i["kind"] == "focus"), {}),
            "documents": {i["id"]: i for i in items if i["kind"] == "document"},
            "entries": [i for i in items if i["kind"] in {"journal", "audit"}],
            "updated_at": items[0]["updated_at"] if items else "",
            "collector": items[0]["actor"] if items else "",
            "revision": digest,
            "generated_at": now(),
        }

    def refuse_rule_violations(self, c, key: str, current: dict, merged: dict) -> None:
        """Conveyor rules the board itself refuses, so a wrong write never lands (mechanics, not a correction loop)."""
        status, prev = merged.get("status"), current.get("status")
        if status == prev:
            return
        cand = str(merged.get("candidate") or "").strip()
        if status in {"ready", "released"} and (not cand or re.search(r"\s", cand)):
            raise ValueError("Статус ready/released требует поле candidate: один идентификатор версии (коммит, образ) без пробелов.")
        required = self.limits.get("required_probes")
        if status == "released" and required:
            rows = c.execute("SELECT fields FROM records WHERE kind = 'audit' AND id LIKE 'probe-%'").fetchall()
            passed = set()
            for row in rows:
                a = json.loads(row["fields"])
                if a.get("task_id") == key and str(a.get("candidate") or "").strip() == cand and a.get("verdict") == "PASS":
                    passed.add(a.get("kind_hint") or "")
            have = {}
            for row in rows:
                a = json.loads(row["fields"])
                if a.get("task_id") == key and str(a.get("candidate") or "").strip() == cand and a.get("verdict") == "PASS":
                    for k in required:
                        if a.get("title", "").lower().startswith(f"проба {k}") or a.get("probe") == k:
                            have[k] = True
            missing = [k for k in required if k not in have]
            if missing:
                raise ValueError("Выпуск без PASS проб на этой версии: " + ", ".join(missing) + ". Сначала пробы, потом released.")
        limit = self.limits.get("in_progress")
        if status == "in_progress" and limit is not None:
            busy = [json.loads(r["fields"]) for r in c.execute("SELECT fields FROM records WHERE kind = 'task' AND id != ?", (key,))]
            ignore = set(self.limits.get("ignore_workstreams") or [])
            count = sum(1 for t in busy if t.get("status") == "in_progress" and (t.get("workstream") or "") not in ignore)
            if count >= int(limit):
                raise ValueError(f"В работе уже {count} карточек при лимите {limit}. Доведите начатое до ready или hold.")

    def write(self, payload) -> tuple[dict, bool]:
        if not isinstance(payload, dict):
            raise ValueError("Ожидается объект JSON.")
        kind, key, fields, actor = (payload.get(k) for k in ("kind", "id", "fields", "actor"))
        if kind not in KINDS or not isinstance(key, str) or not ID_RE.fullmatch(key):
            raise ValueError("Укажите допустимый тип и постоянный ID записи.")
        if kind == "focus" and key != "release":
            raise ValueError("Для текущего выпуска используется ID release.")
        if not isinstance(fields, dict) or not fields or set(fields) & {"id", "kind", "version", "actor", "updated_at"}:
            raise ValueError("Передайте изменяемые поля отдельным объектом fields.")
        for name, value in fields.items():
            if name in {"tags", "evidence"}:
                if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
                    raise ValueError(f"Поле {name} должно быть списком строк.")
            elif name == "order":
                if type(value) is not int:
                    raise ValueError("Порядок должен быть целым числом.")
            elif not isinstance(value, str):
                raise ValueError(f"Поле {name} должно быть строкой.")
        if not isinstance(actor, str) or not 0 < len(actor.strip()) <= 120:
            raise ValueError("Укажите автора изменения.")
        version = payload.get("version")
        if version is not None and (type(version) is not int or version < 0):
            raise ValueError("Версия должна быть неотрицательным целым числом.")
        limits = TEXT_LIMITS.get(kind, {})
        for name, limit in limits.items():
            value = fields.get(name)
            if isinstance(value, str) and len(value) > limit:
                raise ValueError(f"Поле {name}: максимум {limit} символов. Вынесите детали в доказательства.")
        with self.db() as c:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute("SELECT * FROM records WHERE kind = ? AND id = ?", (kind, key)).fetchone()
            current = json.loads(row["fields"]) if row else {}
            merged = {**current, **fields}
            if row and merged == current:
                return self.record(row), False
            if row and version is not None and version != row["version"]:
                raise Conflict(f"Запись {key} обновилась (версия {row['version']}). Перечитайте и повторите.")
            if not row and version not in (0, None):
                raise Conflict(f"Запись {key} отсутствует.")
            if kind == "task":
                if merged.get("status") not in STATUSES or not str(merged.get("title") or "").strip():
                    raise ValueError("Задаче нужны название и допустимый статус.")
                if merged["status"] == "hold" and not str(merged.get("blocker") or "").strip():
                    raise ValueError("Для удержанной задачи опишите блокер.")
                self.refuse_rule_violations(c, key, current, merged)
            elif not str(merged.get("title") or "").strip():
                raise ValueError("Укажите название записи.")
            if kind == "audit" and merged.get("verdict") not in VERDICTS:
                raise ValueError("Допустимые вердикты аудита: PASS, FAIL, НЕ ПРОВЕРЕНО.")
            if kind == "audit" and key.startswith("probe-") and not merged.get("probe"):
                merged["probe"] = key.split("-", 2)[1]
            if kind == "focus" and merged.get("work_task_id"):
                if not c.execute("SELECT 1 FROM records WHERE kind='task' AND id=?", (merged["work_task_id"],)).fetchone():
                    raise ValueError("Текущая рабочая задача отсутствует.")
            revision = row["version"] + 1 if row else 1
            values = (kind, key, revision, actor.strip(), now(), json.dumps(merged, ensure_ascii=False))
            c.execute("INSERT OR REPLACE INTO records VALUES (?, ?, ?, ?, ?, ?)", values)
            c.execute("INSERT INTO history VALUES (?, ?, ?, ?, ?, ?)", values)
            rec = dict(zip(("kind", "id", "version", "actor", "updated_at", "fields"), values))
            return self.record(rec), True


# ─────────────────────────────── HTML ────────────────────────────────

CSS = """
:root{color-scheme:dark;--bg:#121c26;--panel:#192633;--line:#304351;--ink:#f2f7fa;--muted:#b2c2ce;--accent:#89e5d5;font:15px/1.45 system-ui,-apple-system,sans-serif}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink)}a{color:var(--accent)}main{width:min(1500px,96%);margin:auto;padding:28px 0 60px}
h1{font-size:2rem;margin:0 0 4px;letter-spacing:-.04em}h2{font-size:1.1rem;margin:0 0 10px}.muted{color:var(--muted)}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:14px;margin-top:14px}
.cols{display:grid;grid-template-columns:repeat(auto-fit,minmax(230px,1fr));gap:10px;margin-top:14px}
.col{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:10px;min-height:120px}
.col h3{margin:0 0 8px;font-size:.85rem;text-transform:uppercase;letter-spacing:.05em;color:var(--muted)}
.col h3 .n{float:right;color:var(--ink)}.col.over h3{color:#ffc58f}.col.over{border-color:#ffc58f}
.card{border:1px solid var(--line);border-radius:9px;padding:8px;margin-bottom:8px;background:#182531;font-size:.86rem}
.card .t{font-weight:700}.card .m{color:var(--muted);font-size:.78rem;margin-top:3px}.card p{margin:4px 0;white-space:pre-wrap;overflow-wrap:anywhere}
.badge{display:inline-block;border:1px solid var(--line);border-radius:999px;padding:0 7px;font-size:.72rem;color:var(--muted);margin-right:3px}
.p0,.P0{color:#ffc58f}.P1{color:#a9d6ff}
pre{white-space:pre-wrap;overflow-wrap:anywhere;background:var(--bg);padding:10px;border-radius:8px;font-size:.84rem;margin:6px 0}
form.add{display:grid;grid-template-columns:2fr 1fr 1fr 1fr auto;gap:8px;align-items:end}
form.add label{display:flex;flex-direction:column;font-size:.78rem;color:var(--muted);gap:3px}
input,select,textarea,button{font:inherit;color:var(--ink);background:#182531;border:1px solid var(--line);border-radius:7px;padding:8px 10px}
button{color:#09211d;background:var(--accent);font-weight:650;cursor:pointer;border:0}
.entry{border-top:1px solid var(--line);padding:8px 0}.entry .t{font-weight:700}.PASS{color:#96edba}.FAIL{color:#ffc58f}
details summary{cursor:pointer;color:var(--accent)}nav a{margin-right:14px}
.ev{margin:4px 0 0;padding-left:16px}.ev li{overflow-wrap:anywhere}
@media(max-width:800px){form.add{grid-template-columns:1fr}}
"""

JS = r"""
document.addEventListener('submit', async (e) => {
  const f = e.target; if (!f.matches('form[data-kind]')) return; e.preventDefault();
  const data = new FormData(f); const fields = {};
  for (const [k, v] of data.entries()) { if (k.startsWith('f.') && v !== '') fields[k.slice(2)] = v; }
  if (fields.tags) fields.tags = fields.tags.split('\n').map(s => s.trim()).filter(Boolean);
  if (fields.evidence) fields.evidence = fields.evidence.split('\n').map(s => s.trim()).filter(Boolean);
  if (fields.order) fields.order = parseInt(fields.order, 10);
  const body = {kind: f.dataset.kind, id: data.get('id') || f.dataset.id, actor: data.get('actor') || 'владелец', fields};
  if (f.dataset.version) body.version = parseInt(f.dataset.version, 10);
  const r = await fetch('/api/workspace', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
  const out = f.querySelector('output'); const j = await r.json();
  if (!r.ok) { out.textContent = j.error || r.status; return; }
  location.reload();
});
"""


def esc(v) -> str:
    return html.escape(str(v if v is not None else ""))


def age(ts: str) -> str:
    try:
        t = datetime.fromisoformat(ts)
    except (TypeError, ValueError):
        return ""
    delta = datetime.now(t.tzinfo or timezone.utc) - t
    hours = int(delta.total_seconds() // 3600)
    return f"{hours // 24} д {hours % 24} ч" if hours >= 24 else f"{hours} ч"


def card_html(t: dict) -> str:
    badges = "".join(f'<span class="badge {esc(t.get("priority",""))}">{esc(b)}</span>'
                     for b in (t.get("priority"), t.get("workstream"), *(t.get("tags") or [])[:3]) if b)
    ev = "".join(f'<li><a href="/source?file={quote(e, safe="")}">{esc(e.rsplit("/",1)[-1])}</a></li>' if not e.startswith(("http", "/"))
                 else f'<li><a href="{esc(e)}">{esc(e[:60])}</a></li>' for e in (t.get("evidence") or [])[:6])
    parts = [f'<div class="t">{esc(t["title"])}</div><div class="m">{badges}</div>']
    meta = " · ".join(x for x in (t.get("owner"), t.get("due", "")[:16].replace("T", " "), f'{age(t.get("status_since") or t.get("updated_at"))} в статусе') if x)
    parts.append(f'<div class="m">{esc(meta)}</div>')
    if t.get("candidate"):
        parts.append(f'<div class="m">версия {esc(t["candidate"])}</div>')
    if t.get("blocker"):
        parts.append(f'<p><b>Блокер:</b> {esc(t["blocker"])}</p>')
    if t.get("next"):
        parts.append(f'<p><b>Далее:</b> {esc(t["next"])}</p>')
    if t.get("result"):
        parts.append(f'<details><summary>результат</summary><p>{esc(t["result"])}</p></details>')
    if ev:
        parts.append(f'<ul class="ev">{ev}</ul>')
    opts = "".join(f'<option value="{s}"{" selected" if s == t.get("status") else ""}>{STATUS_LABEL[s]}</option>' for s in STATUS_LABEL)
    parts.append(
        f'<details><summary>изменить</summary><form data-kind="task" data-id="{esc(t["id"])}" data-version="{t["version"]}">'
        f'<select name="f.status">{opts}</select> <input name="f.next" placeholder="ближайшее действие"> '
        f'<input name="f.blocker" placeholder="блокер"> <input name="actor" placeholder="кто" value="владелец"> '
        f'<button>Сохранить</button> <output></output></form></details>')
    return f'<div class="card" id="task-{esc(t["id"])}">{"".join(parts)}</div>'


def column_of(t: dict) -> str:
    s = t.get("status")
    if s == "open":
        return "deferred" if str(t.get("deferred", "")).lower() in {"yes", "true", "1"} else "queue"
    return s


def render(data: dict, title: str, limits: dict) -> str:
    cols = {k: [] for k, _ in COLUMNS}
    for t in data["tasks"]:
        cols.setdefault(column_of(t), []).append(t)
    col_html = []
    for key, label in COLUMNS:
        items = cols.get(key, [])
        limit = limits.get(key)
        over = " over" if limit is not None and len(items) > limit else ""
        count = f'{len(items)}{" / " + str(limit) if limit is not None else ""}'
        col_html.append(f'<section class="col{over}"><h3>{label}<span class="n">{count}</span></h3>'
                        + "".join(card_html(t) for t in items) + "</section>")
    entries = sorted(data["entries"], key=lambda e: e.get("updated_at", ""), reverse=True)
    notes = {e["id"]: e for e in entries if e["id"] in {"lean-status", "lean-asks"}}
    panels = []
    for nid, heading in (("lean-asks", "Вопросы людям"), ("lean-status", "Конвейер")):
        e = notes.get(nid)
        if e:
            panels.append(f'<section class="panel"><h2>{heading} <span class="muted">· {esc(e.get("updated_at","")[:16])}</span></h2>'
                          f'<pre>{esc(e.get("body") or e.get("result") or "")}</pre>'
                          f'{"<p class=muted>" + esc(e.get("next")) + "</p>" if e.get("next") else ""}</section>')
    journal = "".join(
        f'<div class="entry"><span class="t {esc(e.get("verdict",""))}">{esc(e.get("verdict",""))} {esc(e["title"])}</span>'
        f' <span class="muted">· {esc(e.get("updated_at","")[:16])} · {esc(e.get("actor",""))} · {esc(e.get("task_id",""))}</span>'
        f'<p class="muted">{esc(e.get("timing",""))}</p><p>{esc(e.get("result") or e.get("body") or "")}</p>'
        f'{"<p><b>Далее:</b> " + esc(e.get("next")) + "</p>" if e.get("next") else ""}</div>'
        for e in entries[:40] if e["id"] not in notes)
    std = data["documents"].get("standard")
    std_html = f'<details class="panel"><summary>Стандарт</summary><pre>{esc(std.get("body",""))}</pre></details>' if std else ""
    focus = data.get("focus") or {}
    return f"""<!doctype html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{esc(title)} — конвейер</title><style>{CSS}</style></head><body><main>
<h1>{esc(title)}</h1><p class="muted">Доска конвейера · {esc(data.get("generated_at","")[:16])} · в фокусе: {esc(focus.get("work_task_id") or "—")}</p>
<nav><a href="/">Доска</a><a href="/api/workspace">JSON</a><a href="/data.json">data.json</a></nav>
<section class="panel"><h2>Новая задача</h2>
<form class="add" data-kind="task"><label>Название<input name="f.title" required></label><label>ID<input name="id" required pattern="[a-zA-Z0-9][a-zA-Z0-9_.-]*"></label>
<label>Приоритет<select name="f.priority"><option value="">—</option><option>P0</option><option>P1</option><option>P2</option><option>P3</option></select></label>
<label>Срок<input name="f.due" placeholder="2026-12-01T16:00+01:00"></label><button>Добавить</button>
<label style="grid-column:1/-1">Критерий приёмки · что изменится для пользователя и как это проверить<textarea name="f.criterion" rows="2"></textarea></label>
<input type="hidden" name="f.status" value="open"><input type="hidden" name="actor" value="владелец"><output></output></form></section>
{"".join(panels)}
<div class="cols">{"".join(col_html)}</div>
<section class="panel"><h2>Журнал и аудиты</h2>{journal or '<p class="muted">Записей нет.</p>'}</section>
{std_html}
</main><script src="/board.js"></script></body></html>"""


# ─────────────────────────────── server ──────────────────────────────

class Handler(BaseHTTPRequestHandler):
    store: Store
    root: Path
    title: str
    limits: dict

    def log_message(self, fmt, *args):  # quiet
        if os.environ.get("LEAN_BOARD_VERBOSE"):
            super().log_message(fmt, *args)

    def respond(self, body: bytes, content_type: str, status: int = 200):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self'; connect-src 'self'; style-src 'unsafe-inline'; img-src 'self'; frame-ancestors 'none'")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def json_response(self, value, status=200):
        self.respond(json.dumps(value, ensure_ascii=False).encode(), "application/json; charset=utf-8", status)

    def loopback_ok(self) -> bool:
        host = (self.headers.get("Host") or "").split(":")[0]
        return host in {"127.0.0.1", "localhost", "[::1]", "::1"}

    def do_HEAD(self):
        self.do_GET()

    def do_POST(self):
        if not self.loopback_ok():
            return self.json_response({"error": "Запись доступна только с локальной машины."}, 403)
        origin = self.headers.get("Origin")
        if origin and urlsplit(origin).hostname not in {"127.0.0.1", "localhost"}:
            return self.json_response({"error": "Запись доступна только из локального монитора."}, 403)
        if urlsplit(self.path).path != "/api/workspace":
            return self.json_response({"error": "Маршрут не найден."}, 404)
        if self.headers.get_content_type() != "application/json":
            return self.json_response({"error": "Ожидается application/json."}, 415)
        try:
            size = int(self.headers.get("Content-Length", ""))
        except ValueError:
            return self.json_response({"error": "Ожидается Content-Length."}, 411)
        if not 0 < size <= MAX_BODY:
            return self.json_response({"error": "Неверный размер запроса."}, 413)
        try:
            payload = json.loads(self.rfile.read(size).decode("utf-8"))
            record, changed = self.store.write(payload)
        except Conflict as error:
            return self.json_response({"error": str(error)}, 409)
        except (ValueError, json.JSONDecodeError) as error:
            return self.json_response({"error": str(error)}, 400)
        self.json_response({"record": record, "changed": changed})

    def do_GET(self):
        try:
            return self.handle_get()
        except Exception as error:  # noqa: BLE001 - one bad record must not take the board down
            return self.json_response({"error": f"Внутренняя ошибка доски: {type(error).__name__}: {error}"}, 500)

    def handle_get(self):
        if not self.loopback_ok():
            return self.respond(b"Loopback address required", "text/plain", 400)
        url = urlsplit(self.path)
        query = parse_qs(url.query)
        if url.path == "/board.js":
            return self.respond(JS.encode(), "text/javascript; charset=utf-8")
        data = self.store.read()
        if url.path == "/":
            return self.respond(render(data, self.title, self.limits).encode(), "text/html; charset=utf-8")
        if url.path == "/data.json":
            return self.json_response({k: v for k, v in data.items() if k not in {"documents", "entries"}})
        if url.path == "/api/workspace":
            if query.get("view") == ["queue"]:
                keys = ("id", "title", "status", "priority", "order", "due", "hold_resolution", "deferred", "candidate")
                return self.json_response({
                    "focus": {k: data["focus"].get(k) for k in ("package_id", "work_task_id", "version")},
                    "tasks": [{k: t[k] for k in keys if k in t} for t in data["tasks"] if t["status"] not in {"done", "released"}],
                    "limits": self.limits,
                })
            if "task" in query:
                task = next((t for t in data["tasks"] if t["id"] == query["task"][0]), None)
                if task is None:
                    return self.json_response({"error": "Задача не найдена."}, 404)
                entries = sorted((e for e in data["entries"] if e.get("task_id") == task["id"]),
                                 key=lambda e: e.get("updated_at", ""), reverse=True)[:6]
                return self.json_response({"task": task, "entries": entries})
            if "entry" in query:
                entry = next((e for e in data["entries"] if e["id"] == query["entry"][0]), None)
                return self.json_response(entry or {"error": "Запись не найдена."}, 200 if entry else 404)
            if "document" in query:
                doc = data["documents"].get(query["document"][0])
                return self.json_response(doc or {"error": "Документ не найден."}, 200 if doc else 404)
            return self.json_response(data)
        if url.path == "/source":
            requested = query.get("file", [""])[0]
            referenced = {e for t in data["tasks"] for e in (t.get("evidence") or [])} | \
                         {e for x in data["entries"] for e in (x.get("evidence") or [])}
            source = (self.root / requested)
            try:
                inside = source.resolve().is_relative_to(self.root.resolve())
            except (OSError, ValueError):
                inside = False
            if (requested.split("/", 1)[0] in EVIDENCE_DIRS and requested in referenced
                    and source.suffix.lower() in READABLE and inside and source.is_file()):
                kind = mimetypes.guess_type(str(source))[0] or "text/plain; charset=utf-8"
                if source.suffix.lower() in {".md", ".txt", ".log", ".json"}:
                    kind = "text/plain; charset=utf-8"
                return self.respond(source.read_bytes(), kind)
            return self.respond(b"Source unavailable", "text/plain", 404)
        self.respond(b"Not found", "text/plain", 404)


def serve(port: int, root: Path, data: Path, title: str, limits: dict) -> None:
    Handler.store = Store(data, limits)
    Handler.root = root
    Handler.title = title
    Handler.limits = limits
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(json.dumps({"board": f"http://127.0.0.1:{port}/", "data": str(data)}, ensure_ascii=False), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Built-in line board")
    ap.add_argument("--port", type=int, required=True)
    ap.add_argument("--root", type=Path, default=Path.cwd())
    ap.add_argument("--data", type=Path)
    ap.add_argument("--title", default=None)
    ap.add_argument("--limits", default="{}", help='JSON, e.g. {"in_progress":1,"ready":2,"required_probes":["ui","api"]}')
    args = ap.parse_args(argv)
    root = args.root.resolve()
    data = args.data or root / ".claude" / "lean" / "board.sqlite3"
    try:
        limits = json.loads(args.limits)
    except json.JSONDecodeError:
        print("limits must be JSON", file=sys.stderr)
        return 2
    serve(args.port, root, data, args.title or root.name, limits)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
