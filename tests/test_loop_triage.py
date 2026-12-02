"""Cheap first pass of a loop wake: verdicts, lens rotation, probe input, failures, and the Codex runner skip."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TRIAGE = ROOT / "templates" / "scripts" / "loop_triage.py"
LOOP = ROOT / "templates" / "scripts" / "codex_loop.py"


def _fake_claude(tmp_path: Path, answer: str, exit_code: int = 0) -> tuple[Path, Path]:
    """A claude stand-in: records argv and stdin, answers like `claude -p --output-format json`."""
    log = tmp_path / "claude-calls.jsonl"
    exe = tmp_path / "bin" / "claude"
    exe.parent.mkdir(exist_ok=True)
    exe.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "prompt = sys.stdin.read()\n"
        "with open(os.environ['FAKE_CLAUDE_LOG'], 'a', encoding='utf-8') as out:\n"
        "    out.write(json.dumps({'argv': sys.argv[1:], 'prompt': prompt}) + '\\n')\n"
        f"print(json.dumps({{'result': {answer!r}}}))\n"
        f"raise SystemExit({exit_code})\n",
        encoding="utf-8",
    )
    exe.chmod(0o755)
    return exe, log


def _env(tmp_path: Path, exe: Path, log: Path) -> dict[str, str]:
    return {**os.environ, "LOOP_TRIAGE_CLAUDE": str(exe), "FAKE_CLAUDE_LOG": str(log),
            "XDG_STATE_HOME": str(tmp_path / "state"), "HOME": str(tmp_path / "home"),
            "PATH": str(exe.parent) + os.pathsep + os.environ["PATH"]}


def _triage(tmp_path: Path, env: dict[str, str], *extra: str) -> subprocess.CompletedProcess[str]:
    project = tmp_path / "project"
    project.mkdir(exist_ok=True)
    return subprocess.run([sys.executable, str(TRIAGE), "--cwd", str(project), "--goal", "check the line", *extra],
                          env=env, text=True, capture_output=True, timeout=30)


def test_none_verdict_prints_nothing_and_model_is_cheap_and_isolated(tmp_path: Path) -> None:
    exe, log = _fake_claude(tmp_path, '{"action": "none"}')
    done = _triage(tmp_path, _env(tmp_path, exe, log), "--probe", "echo LAB IDLE: queue empty")
    assert done.returncode == 0, done.stdout + done.stderr
    assert done.stdout.strip() == "NOTHING"
    call = json.loads(log.read_text(encoding="utf-8").splitlines()[0])
    argv = call["argv"]
    assert argv[argv.index("--model") + 1] == "haiku"
    assert "--strict-mcp-config" in argv and argv[argv.index("--allowedTools") + 1] == "Read,Grep,Glob"
    assert "LAB IDLE: queue empty" in call["prompt"] and "check the line" in call["prompt"]


def test_ask_verdict_returns_the_question_with_its_lens(tmp_path: Path) -> None:
    exe, log = _fake_claude(tmp_path, 'Here: {"action": "ask", "question": "Card X waits for rejected Y - detach?"} done')
    done = _triage(tmp_path, _env(tmp_path, exe, log))
    assert done.returncode == 0
    assert done.stdout.strip().endswith("Card X waits for rejected Y - detach?")
    assert done.stdout.startswith("[линза: ")


def test_lens_rotates_between_ticks(tmp_path: Path) -> None:
    exe, log = _fake_claude(tmp_path, '{"action": "none"}')
    env = _env(tmp_path, exe, log)
    for _ in range(3):
        assert _triage(tmp_path, env).returncode == 0
    lenses = [json.loads(line)["prompt"].split("Линза этого прохода", 1)[1].splitlines()[0]
              for line in log.read_text(encoding="utf-8").splitlines()]
    assert len(set(lenses)) == 3


def test_project_probe_file_is_used_when_no_probe_flag(tmp_path: Path) -> None:
    exe, log = _fake_claude(tmp_path, '{"action": "none"}')
    project = tmp_path / "project"
    (project / ".claude").mkdir(parents=True)
    (project / ".claude" / "loop_probe").write_text("echo FROM-PROJECT-PROBE\n", encoding="utf-8")
    assert _triage(tmp_path, _env(tmp_path, exe, log)).returncode == 0
    assert "FROM-PROJECT-PROBE" in json.loads(log.read_text(encoding="utf-8").splitlines()[0])["prompt"]


def test_failures_exit_2_so_the_caller_falls_back(tmp_path: Path) -> None:
    exe, log = _fake_claude(tmp_path, "no json here")
    bad = _triage(tmp_path, _env(tmp_path, exe, log))
    assert bad.returncode == 2 and bad.stdout.startswith("TRIAGE FAILED")
    exe2, log2 = _fake_claude(tmp_path, '{"action": "none"}', exit_code=7)
    crashed = _triage(tmp_path, _env(tmp_path, exe2, log2))
    assert crashed.returncode == 2 and "exit 7" in crashed.stdout


def _codex_env(tmp_path: Path, answer: str) -> tuple[Path, dict[str, str], Path]:
    exe, clog = _fake_claude(tmp_path, answer)
    codex = exe.parent / "codex"
    qlog = tmp_path / "codex-argv.jsonl"
    codex.write_text("#!/usr/bin/env python3\nimport json, os, sys\n"
                     "open(os.environ['FAKE_CODEX_LOG'], 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n", encoding="utf-8")
    codex.chmod(0o755)
    project = tmp_path / "project"
    project.mkdir(exist_ok=True)
    return project, {**_env(tmp_path, exe, clog), "FAKE_CODEX_LOG": str(qlog)}, qlog


def _wait_terminal(env: dict[str, str], project: Path, timeout: float = 20) -> dict[str, object]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        out = subprocess.run([sys.executable, str(LOOP), "status", "--cwd", str(project)], env=env, text=True,
                             capture_output=True, timeout=10)
        state = json.loads(out.stdout)
        if state["status"] in {"completed", "failed", "stopped"}:
            return state
        time.sleep(0.1)
    raise AssertionError("loop did not finish")


def test_codex_loop_skips_the_queue_when_triage_says_nothing(tmp_path: Path) -> None:
    project, env, qlog = _codex_env(tmp_path, '{"action": "none"}')
    started = subprocess.run([sys.executable, str(LOOP), "start", "1s", "--thread", "t-1", "--max-wakes", "2",
                              "--triage-goal", "watch the line", "--cwd", str(project)],
                             env=env, text=True, capture_output=True, timeout=10)
    assert started.returncode == 0, started.stderr
    state = _wait_terminal(env, project)
    assert state["status"] == "completed" and state["attempts"] == 2
    assert not qlog.exists(), "the Codex thread was woken although the triage found nothing"


def test_codex_loop_queues_the_triage_question(tmp_path: Path) -> None:
    project, env, qlog = _codex_env(tmp_path, '{"action": "ask", "question": "Release R failed: rerun?"}')
    started = subprocess.run([sys.executable, str(LOOP), "start", "1s", "--thread", "t-2", "--max-wakes", "1",
                              "--triage-goal", "watch the line", "--cwd", str(project)],
                             env=env, text=True, capture_output=True, timeout=10)
    assert started.returncode == 0, started.stderr
    _wait_terminal(env, project)
    argv = json.loads(qlog.read_text(encoding="utf-8").splitlines()[0])
    assert argv[:3] == ["queue", "--thread", "t-2"] and argv[4].endswith("Release R failed: rerun?")
