---
name: "lean"
description: "Конвейер задача→релиз для проекта: init | start | stop | status | run --once | task | brief | doctor. Включён только где есть .claude/lean.toml."
---

# Booster Lean Conveyor

Read the sibling skill `../booster-command/SKILL.md`, then run command `lean`
through that runner.

Invoke as `$lean <args>` (or the legacy `/prompts:lean`). Every subcommand goes
unchanged to `python3 ~/.claude/scripts/lean.py <args>`. Without
`.claude/lean.toml` in the project the script answers with exit code 3 and does
nothing; `init` is the explicit opt-in. `status` and `run --once` never start
Codex themselves: executors and probes are spawned by the technologist from the
board state.
