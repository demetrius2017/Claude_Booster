#!/usr/bin/env python3
"""Loop wake text: a cheap model restates the loop's goal in new words and from a new angle on every wake.

Purpose
-------
A loop that wakes the main agent with the same sentence every time gets a habituated, shrinking answer: the agent
re-runs the narrowest check that satisfies the familiar words and stops noticing the rest. A person's new message
works better because it is phrased differently each time. Here a cheap model reads the goal the owner set and
rewrites it as a fresh request — same strategic intent, different semantics and angle — never repeating its recent
wordings. It knows nothing about the project's domain, so the loop works in any session.

Contract
--------
Input  : ``--cwd PROJECT --goal TEXT``; optional ``--probe CMD`` (else the one-line command in
         ``PROJECT/.claude/loop_probe`` when present) whose short output is offered as context to make the wording
         concrete; ``--model`` (default ``haiku``), ``--timeout`` seconds.
Output : stdout ``[угол: X] <request text>``; exit 0. A failure prints ``TRIAGE FAILED: <why>`` and exits 2, so the
         caller falls back to the plain goal.
Model  : ``claude -p`` with no tools and no MCP servers, project settings only.

ENV / Files
-----------
``LOOP_TRIAGE_CLAUDE`` overrides the claude executable. The angle counter and the last wordings live in
``$XDG_STATE_HOME`` (or ``~/.local/state``) under ``claude-booster/loop-triage/<sha256(project)>.json``, owner-only.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

# Generic angles: none of them knows the project's domain; each makes the same goal read differently.
ANGLES = (
    "Глазами владельца: что он спросил бы первым, зайдя сейчас, и что его бы расстроило.",
    "Наоборот: что доказало бы, что цель сейчас НЕ выполняется, и где это искать.",
    "Тишина: что должно было произойти за последний час, но не произошло.",
    "Скептик: какое «всё в порядке» могло оказаться неправдой и чем это проверить.",
    "Новичок: что в текущей работе было бы непонятно постороннему человеку и почему.",
    "Цена: на что сейчас уходят время, деньги и внимание без пользы для цели.",
    "Давно не трогали: какая часть цели дольше всего не проверялась.",
    "Люди: кого и о чём сейчас спрашивают, и нужен ли вообще этот вопрос.",
    "Завтра: что из сегодняшнего станет проблемой через сутки, если не заняться этим сейчас.",
    "Простое объяснение: какой самый скучный сбой объяснил бы то, что видно сейчас.",
)
PROBE_CHARS = 3000
TEXT_CHARS = 900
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


def _next_angle(project: Path) -> tuple[str, list[str]]:
    data = _load(project)
    count = int(data["count"]) if str(data.get("count", "")).isdigit() else 0
    asked = [str(q) for q in data.get("asked", []) if q][-HISTORY:]
    _save(project, {"count": count + 1, "asked": asked})
    return ANGLES[count % len(ANGLES)], asked


def _remember(project: Path, text: str) -> None:
    data = _load(project)
    data["asked"] = ([str(q) for q in data.get("asked", []) if q] + [text])[-HISTORY:]
    _save(project, data)


def _probe(project: Path, command: str | None, timeout: float) -> str:
    if not command:
        file = project / ".claude" / "loop_probe"
        command = file.read_text(encoding="utf-8").strip() if file.is_file() else ""
    if not command:
        return ""
    try:
        done = subprocess.run(command, shell=True, cwd=project, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return ""
    return (done.stdout or "").strip()[:PROBE_CHARS]


def _prompt(goal: str, angle: str, probe: str, asked: list[str]) -> str:
    previous = "\n".join(f"- {q[:140]}…" for q in asked) or "- (пока не было)"
    context = f"Свежая сводка проекта (только чтобы сделать формулировку конкретнее):\n<probe>\n{probe}\n</probe>\n\n" \
        if probe else ""
    return (
        "Ты пишешь сообщение-будильник главному агенту, который давно работает над целью ниже. Если будить его одной "
        "и той же фразой, он привыкает, отвечает всё короче и перестаёт замечать важное. Перескажи цель заново: тот же "
        "стратегический смысл, но другими словами, с другой стороны и с другим первым шагом — как написал бы живой "
        "человек, который сегодня думает о ней по-новому. Не выдумывай фактов, не оценивай, всё ли в порядке.\n\n"
        f"Цель, заданная владельцем:\n<goal>\n{goal}\n</goal>\n\n"
        f"Угол этого раза: {angle}\n\n"
        f"{context}"
        f"Начала твоих прошлых формулировок — это НЕ образец. Не продолжай их, не объединяй с ними, не бери их слова, "
        f"примеры и формат ответа; пиши так, будто их не видел, только через угол этого раза:\n{previous}\n\n"
        "Напиши 2–4 предложения: просьба или вопрос главному агенту, с чего начать и что показать в ответе. "
        "Язык — язык цели. Ответь ОДНИМ JSON-объектом и ничем больше: {\"text\": \"...\"}\n"
    )


def _extract(text: str) -> str:
    decoder = json.JSONDecoder()
    for start in [m.start() for m in re.finditer(r"\{", text)]:
        try:
            value, _ = decoder.raw_decode(text, start)
        except ValueError:
            continue
        if isinstance(value, dict) and str(value.get("text") or "").strip():
            return " ".join(str(value["text"]).split())[:TEXT_CHARS]
    raise ValueError("no {text: ...} object in the model answer")


def triage(project: Path, goal: str, probe_cmd: str | None, model: str, timeout: float) -> str:
    claude = os.environ.get("LOOP_TRIAGE_CLAUDE") or shutil.which("claude")
    if not claude:
        raise RuntimeError("claude executable not found")
    angle, asked = _next_angle(project)
    probe = _probe(project, probe_cmd, min(timeout / 2, 120))
    command = [claude, "-p", "--model", model, "--output-format", "json", "--tools", "",
               "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}', "--setting-sources", "project"]
    env = {**os.environ, "BOOSTER_HARNESS2_CHILD": "1", "BROWSER": "true"}
    try:
        done = subprocess.run(command, input=_prompt(goal, angle, probe, asked), cwd=project, capture_output=True,
                              text=True, timeout=timeout, env=env)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"model did not answer in {timeout:.0f} s") from exc
    if done.returncode != 0:
        raise RuntimeError(f"claude exit {done.returncode}: {(done.stderr or done.stdout).strip()[:300]}")
    try:
        text = str(json.loads(done.stdout).get("result") or "")
    except ValueError:
        text = done.stdout
    wording = _extract(text)
    _remember(project, wording)
    return f"[угол: {angle.split(':')[0]}] {wording}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--cwd", required=True)
    parser.add_argument("--goal", required=True)
    parser.add_argument("--probe")
    parser.add_argument("--model", default="haiku")
    parser.add_argument("--timeout", type=float, default=120.0)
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
