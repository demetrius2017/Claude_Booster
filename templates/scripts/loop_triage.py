#!/usr/bin/env python3
"""Cheap first pass of a loop wake: a fresh cheap model asks the main agent a new question about the loop's goal.

Purpose
-------
A loop tick that re-runs the same narrow check in the main (long-context) agent keeps seeing only what it already
looks for. Here a cheap model with no history of the work looks at the probe output through a lens that changes on
every tick and always asks the main agent ONE new, concrete question within the goal: it does not judge whether all
is well (that judgement is the main agent's). Its last questions are kept so it does not repeat itself.

Contract
--------
Input  : ``--cwd PROJECT --goal TEXT`` plus optional ``--probe CMD`` (else the one-line command in
         ``PROJECT/.claude/loop_probe`` when present), ``--model`` (default ``haiku``), ``--timeout`` seconds.
Output : stdout ``[линза: X] question``; exit 0. A failure prints ``TRIAGE FAILED: <why>`` and exits 2,
         so the caller falls back to its own full check.
Model  : ``claude -p`` without MCP servers, read-only tools (Read, Grep, Glob), project settings only.

ENV / Files
-----------
``LOOP_TRIAGE_CLAUDE`` overrides the claude executable. The lens counter lives in ``$XDG_STATE_HOME`` (or
``~/.local/state``) under ``claude-booster/loop-triage/<sha256(project)>.json``, owner-only.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

LENSES = (
    "Простой: что должно сейчас работать, но стоит? Очередь пуста, исполнители и лаборатория без дела, таймеры не сработали.",
    "Круги: что повторяется без продвижения — возвраты, пересборки, отменённые пробы, одинаковые отчёты подряд.",
    "Вопросы людям: какие вопросы владельцу или людям непонятны, лишние, давно решены или могли быть решены без них.",
    "Логика задач: какие задачи противоречат стратегии или решениям владельца, дублируют друг друга, зависят от отклонённых.",
    "Ложные статусы: что помечено готовым или выпущенным без доказательства, где проба не проверила главное.",
    "Деньги и лимиты: что тратит модельные вызовы или время без пользы — мусорные задачи, лишние проверки.",
    "Сбои: какие ошибки, отказы и падения в выводе пробы ещё не разобраны и повторятся.",
)
PROBE_CHARS = 8000
QUESTION_CHARS = 900
HISTORY = 8


def _state_file(project: Path) -> Path:
    base = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "claude-booster" / "loop-triage"
    base.mkdir(parents=True, exist_ok=True)
    os.chmod(base, 0o700)
    return base / (hashlib.sha256(str(project).encode()).hexdigest()[:24] + ".json")


def _load(project: Path) -> dict:
    try:
        data = json.loads(_state_file(project).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(project: Path, data: dict) -> None:
    path = _state_file(project)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _next_lens(project: Path) -> tuple[int, str, list[str]]:
    data = _load(project)
    count = int(data.get("count", 0)) if str(data.get("count", 0)).isdigit() else 0
    asked = [str(q) for q in data.get("asked", []) if q][-HISTORY:]
    _save(project, {"count": count + 1, "asked": asked})
    return count % len(LENSES), LENSES[count % len(LENSES)], asked


def _remember(project: Path, question: str) -> None:
    data = _load(project)
    data["asked"] = ([str(q) for q in data.get("asked", []) if q] + [question])[-HISTORY:]
    _save(project, data)


def _probe(project: Path, command: str | None, timeout: float) -> str:
    if not command:
        file = project / ".claude" / "loop_probe"
        command = file.read_text(encoding="utf-8").strip() if file.is_file() else ""
    if not command:
        return "(у проекта нет пробы: смотри файлы проекта сам)"
    try:
        done = subprocess.run(command, shell=True, cwd=project, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return f"(проба не уложилась в {timeout:.0f} с: {command})"
    text = (done.stdout or "") + (f"\n[stderr] {done.stderr.strip()[:1500]}" if done.returncode else "")
    return text.strip()[:PROBE_CHARS] or "(проба ничего не вывела)"


def _prompt(goal: str, lens: str, probe: str, asked: list[str]) -> str:
    previous = "\n".join(f"- {q}" for q in asked) or "- (пока не было)"
    return (
        "Ты — будильник главного агента. Главный агент давно в работе и привык смотреть на одно и то же; твоя задача — "
        "раскачать его новым вопросом. Ты не решаешь, всё ли в порядке, и не проверяешь сам: ты спрашиваешь.\n"
        f"Цель петли, заданная владельцем: {goal}\n"
        f"Линза этого прохода (вопрос — через неё): {lens}\n\n"
        "Вывод пробы проекта (отклонения от нормы; «OK» — проба ничего не нашла; это лишь подсказка, не граница):\n"
        f"<probe>\n{probe}\n</probe>\n\n"
        f"Твои прошлые вопросы — не повторяй ни их, ни их угол:\n{previous}\n\n"
        "Можешь читать файлы проекта (Read, Grep, Glob), чтобы найти конкретный предмет: карточку, задачу, исследование, "
        "вопрос людям, файл, запись журнала. Ничего не меняй и не запускай.\n"
        "Задай ОДИН вопрос в пределах цели: конкретный предмет (идентификатор, файл, карточка), что в нём может быть не "
        "так или непонятно и что главному агенту проверить первым. Вопрос должен заставить посмотреть туда, куда он "
        "обычно не смотрит. Язык — язык цели.\n"
        'Ответь ОДНИМ JSON-объектом и ничем больше: {"question": "..."}\n'
    )


def _extract(text: str) -> dict:
    decoder = json.JSONDecoder()
    for start in [m.start() for m in re.finditer(r"\{", text)]:
        try:
            value, _ = decoder.raw_decode(text, start)
        except ValueError:
            continue
        if isinstance(value, dict) and str(value.get("question") or "").strip():
            return value
    raise ValueError("no {question: ...} object in the model answer")


def triage(project: Path, goal: str, probe_cmd: str | None, model: str, timeout: float) -> str:
    claude = os.environ.get("LOOP_TRIAGE_CLAUDE") or shutil.which("claude")
    if not claude:
        raise RuntimeError("claude executable not found")
    _, lens, asked = _next_lens(project)
    probe = _probe(project, probe_cmd, min(timeout / 2, 120))
    command = [claude, "-p", "--model", model, "--output-format", "json",
               "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}', "--setting-sources", "project",
               "--allowedTools", "Read,Grep,Glob"]
    env = {**os.environ, "BOOSTER_HARNESS2_CHILD": "1", "BROWSER": "true"}
    try:
        done = subprocess.run(command, input=_prompt(goal, lens, probe, asked), cwd=project, capture_output=True,
                              text=True, timeout=timeout, env=env)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"model did not answer in {timeout:.0f} s") from exc
    if done.returncode != 0:
        raise RuntimeError(f"claude exit {done.returncode}: {(done.stderr or done.stdout).strip()[:300]}")
    try:
        text = str(json.loads(done.stdout).get("result") or "")
    except ValueError:
        text = done.stdout
    question = " ".join(str(_extract(text)["question"]).split())[:QUESTION_CHARS]
    _remember(project, question)
    return f"[линза: {lens.split(':')[0]}] {question}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--cwd", required=True)
    parser.add_argument("--goal", required=True)
    parser.add_argument("--probe")
    parser.add_argument("--model", default="haiku")
    parser.add_argument("--timeout", type=float, default=240.0)
    args = parser.parse_args(argv)
    project = Path(args.cwd).expanduser().resolve()
    if not project.is_dir() or not args.goal.strip():
        print("TRIAGE FAILED: --cwd must be a directory and --goal non-empty")
        return 2
    try:
        print(triage(project, args.goal.strip(), args.probe, args.model, args.timeout))
    except (RuntimeError, ValueError, OSError) as exc:
        print(f"TRIAGE FAILED: {exc}")
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
