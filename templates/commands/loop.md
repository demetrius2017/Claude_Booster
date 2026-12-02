---
description: Periodic wake-ups whose first pass is a fresh cheap model that asks the main agent a new question each time
argument-hint: 'INTERVAL GOAL… | status | stop'
---

# Loop

A loop tick must not re-run the same narrow check in the main (expensive, long-context) agent: that check sees only
what it already looks for, and an idle system — nothing changes — slips past it. Every tick therefore starts with
`loop_triage.py`: a fresh cheap model (Haiku by default) reads the project's probe output through a lens that rotates
on every tick (idle, loops, questions to people, task logic, false statuses, money, failures) and always asks the main
agent ONE new, concrete question within the goal. It does not judge whether all is well — its job is to shake the main
agent out of its habitual check; its last 8 questions are kept so it does not repeat an angle.

The probe is the project's own anomaly check: `--probe CMD`, or the one-line command in `PROJECT/.claude/loop_probe`.
It should print deviations from normal (idle queues, stuck holds, failed releases, owner asks), not recent changes.

## Claude Code session (this harness)

The waker is the session's own `ScheduleWakeup` (an outside process cannot type into a running Desktop session).
`/loop 20m <goal>` without status/stop means:

1. Schedule the next wake: `ScheduleWakeup(delaySeconds=INTERVAL, prompt="/loop INTERVAL GOAL…")`. Keep the interval
   under the prompt-cache TTL (1 h) so each wake reads the context from cache.
2. On every wake, first run
   `python3 ~/.claude/scripts/loop_triage.py --cwd <project> --goal "<GOAL…>"` (add `--probe` if the project has no
   `.claude/loop_probe`).
3. Work the question fully (it names the object and the first thing to check), answer it to the user in a few
   lines, fix what it uncovers, then reschedule (`noop: true` only if the answer changed nothing). `TRIAGE FAILED` →
   do the full check yourself this tick and say the triage failed.
4. Stop only when the user says so (`stop: true`). There is no wake cap unless the user asks for one.

## Codex thread

An outside scheduler queues a message into exactly one explicit thread; with a triage goal the message is the cheap
model's new question for that wake:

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
