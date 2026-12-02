#!/usr/bin/env python3
"""Cheap first pass of a loop wake: a fresh, memoryless cheap model decides whether the wake needs the main agent.

Purpose
-------
A loop tick that wakes the main (expensive, long-context) agent only to run the same narrow check misses what the
check does not look at and pays for the whole context every time. Here a cheap model with no history looks at the
project's probe output through a lens that changes on every tick and returns either nothing or one concrete question.

Contract
--------
Input  : ``--cwd PROJECT --goal TEXT`` plus optional ``--probe CMD`` (else the one-line command in
         ``PROJECT/.claude/loop_probe`` when present), ``--model`` (default ``haiku``), ``--timeout`` seconds.
Output : stdout ``NOTHING`` or the question text; exit 0. A failure prints ``TRIAGE FAILED: <why>`` and exits 2,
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


def _state_file(project: Path) -> Path:
    base = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "claude-booster" / "loop-triage"
    base.mkdir(parents=True, exist_ok=True)
    os.chmod(base, 0o700)
    return base / (hashlib.sha256(str(project).encode()).hexdigest()[:24] + ".json")


def _next_lens(project: Path) -> tuple[int, str]:
    path = _state_file(project)
    try:
        count = int(json.loads(path.read_text(encoding="utf-8")).get("count", 0))
    except (OSError, ValueError, AttributeError):
        count = 0
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"count": count + 1}), encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return count % len(LENSES), LENSES[count % len(LENSES)]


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


def _prompt(goal: str, lens: str, probe: str) -> str:
    return (
        "Ты — дешёвый первый проход будильника. У тебя нет истории: смотри на проект свежим взглядом.\n"
        f"Цель петли, заданная владельцем: {goal}\n"
        f"Линза этого прохода (смотри прежде всего через неё): {lens}\n\n"
        "Вывод пробы проекта (отклонения от нормы; «OK» — проба ничего не нашла):\n"
        f"<probe>\n{probe}\n</probe>\n\n"
        "Можешь читать файлы проекта (Read, Grep, Glob), чтобы проверить догадку. Ничего не меняй и не запускай.\n"
        "Реши: нужна ли сейчас работа главного агента. Будить его дорого — только если есть конкретное дело.\n"
        "Ответь ОДНИМ JSON-объектом и ничем больше:\n"
        '{"action": "none"} — всё в порядке или уже решается;\n'
        '{"action": "ask", "question": "..."} — один конкретный вопрос или поручение главному агенту: что именно, '
        "где (идентификатор, файл, карточка), почему это отклонение и что проверить первым. Язык — язык цели.\n"
    )


def _extract(text: str) -> dict:
    decoder = json.JSONDecoder()
    for start in [m.start() for m in re.finditer(r"\{", text)]:
        try:
            value, _ = decoder.raw_decode(text, start)
        except ValueError:
            continue
        if isinstance(value, dict) and value.get("action") in ("none", "ask"):
            return value
    raise ValueError("no {action: none|ask} object in the model answer")


def triage(project: Path, goal: str, probe_cmd: str | None, model: str, timeout: float) -> str:
    claude = os.environ.get("LOOP_TRIAGE_CLAUDE") or shutil.which("claude")
    if not claude:
        raise RuntimeError("claude executable not found")
    _, lens = _next_lens(project)
    probe = _probe(project, probe_cmd, min(timeout / 2, 120))
    command = [claude, "-p", "--model", model, "--output-format", "json",
               "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}', "--setting-sources", "project",
               "--allowedTools", "Read,Grep,Glob"]
    env = {**os.environ, "BOOSTER_HARNESS2_CHILD": "1", "BROWSER": "true"}
    try:
        done = subprocess.run(command, input=_prompt(goal, lens, probe), cwd=project, capture_output=True,
                              text=True, timeout=timeout, env=env)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"model did not answer in {timeout:.0f} s") from exc
    if done.returncode != 0:
        raise RuntimeError(f"claude exit {done.returncode}: {(done.stderr or done.stdout).strip()[:300]}")
    try:
        text = str(json.loads(done.stdout).get("result") or "")
    except ValueError:
        text = done.stdout
    answer = _extract(text)
    if answer["action"] == "none":
        return "NOTHING"
    question = " ".join(str(answer.get("question") or "").split())[:QUESTION_CHARS]
    if not question:
        raise RuntimeError("action ask without a question")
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
