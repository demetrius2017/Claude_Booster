---
description: Periodic wake-ups whose wording a cheap model rewrites from the goal each time, so the main agent does not habituate
argument-hint: 'INTERVAL GOAL… | status | stop'
---

# Loop

Waking the main agent with the same sentence every time makes it habituate: it re-runs the narrowest check that
satisfies familiar words and stops noticing the rest. A person's message works better because it is new each time.
So every wake's text comes from `loop_triage.py`: a cheap model (Haiku by default, no tools) reads the goal the user
set and restates it — same strategic intent, different words, angle and first step. Ten generic angles rotate (the
owner's eyes, the opposite proof, silence, the skeptic, the newcomer, cost, long-untouched parts, people, tomorrow,
the dullest explanation); the last 8 wordings are kept so none repeats. It knows nothing of the project's domain, so
the loop works in any session.

Optional context: `--probe CMD`, or the one-line command in `PROJECT/.claude/loop_probe`; its short output only helps
make the wording concrete.

## Claude Code session (this harness)

The waker is the session's own `ScheduleWakeup` (an outside process cannot type into a running Desktop session).
`/loop 20m <goal>` without status/stop means:

1. Schedule the next wake: `ScheduleWakeup(delaySeconds=INTERVAL, prompt="/loop INTERVAL GOAL…")`. Keep the interval
   under the prompt-cache TTL (1 h) so each wake reads the context from cache.
2. On every wake, first run
   `python3 ~/.claude/scripts/loop_triage.py --cwd <project> --goal "<GOAL…>"` (add `--probe` if the project has no
   `.claude/loop_probe`).
3. Treat the printed text as the user's new message for this wake: work it fully, answer in a few lines, fix what it
   uncovers, then reschedule (`noop: true` only if nothing changed). `TRIAGE FAILED` → work the plain goal and say the
   rewording failed.
4. Stop only when the user says so (`stop: true`). There is no wake cap unless the user asks for one.

## Codex thread

An outside scheduler queues a message into exactly one explicit thread; with a triage goal the message is the cheap
model's new wording of that goal for each wake:

```sh
python3 ~/.claude/scripts/codex_loop.py start 30m --thread <uuid> --triage-goal "<goal>" [--triage-probe CMD]
python3 ~/.claude/scripts/codex_loop.py status
python3 ~/.claude/scripts/codex_loop.py stop
```

`start` requires `INTERVAL` (`30s`, `30m`, or `2h`) and `--thread`; it never infers the latest thread. Optional flags
are `--message TEXT` (used without a triage goal and as the fallback when the triage fails), `--max-wakes N`
(default 8; skipped wakes count), `--queue-timeout SECONDS`, and `--cwd PATH`. First wake is after one complete
interval. `status` never invokes Codex. `stop` is idempotent; during an in-flight queue it requests a cooperative stop
and lets the bounded queue timeout settle the child.

A queue timeout is terminal locally and is never retried automatically. The remote server may nevertheless have
accepted the wake before the local timeout, so that boundary has at-least-once delivery ambiguity.

State is project-bound outside the repository, owner-only, atomically written, and retained after
completion/failure/stop. A corrupt, insecure, stale-active, or already-live state is a loud blocker rather than
something to overwrite.
