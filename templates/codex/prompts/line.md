---
description: "Конвейер задача→релиз: init | start | stop | status | run --once | task | brief | doctor"
argument-hint: "init [--board-url URL | --port N] | start | stop | status | run --once | task \"текст\" | brief ID | doctor"
---

Use $$booster-command to run command `line`.

Arguments: $ARGUMENTS

Конвейер включён только в проекте с `.claude/line.toml`; иначе скрипт
отвечает кодом 3 и ничего не делает. Все подкоманды идут в
`python3 ~/.claude/scripts/line.py` без изменений. `status` и `run --once`
не запускают Codex сами; исполнителей и пробы порождает технолог по доске.
