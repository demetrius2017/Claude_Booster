#!/usr/bin/env python3
"""
Purpose:
    PostToolUse hook -- captures per-tool-call latency + token usage into the
    model_metrics table of ~/.claude/rolling_memory.db.

Contract:
    Reads a JSON event from stdin.  Silently exits 0 on: empty stdin,
    malformed JSON, missing required fields, DB error, or env var
    CLAUDE_BOOSTER_SKIP_METRIC_CAPTURE=1.

    For Task/Agent tools: inserts a row with provider=anthropic, timing and
    token data extracted defensively. Duration comes from top-level
    `duration_ms` (CC v2.1.139+, pure tool time excl. hooks/permissions),
    falling back to nested usage paths (tool_response.usage, etc.).
    If no usage data is found anywhere, logs a once-per-UTC-day diagnostic
    sample to ~/.claude/logs/model_metric_capture_sample.jsonl and exits.

    For Bash tools: inserts a row only when the command invokes codex_worker.sh
    or "codex exec -m" with a model in the known allowlist; leading shell
    env-assignment prefixes are stripped before matching so
    CLAUDE_BOOSTER_TASK_CATEGORY=<category> can annotate Codex calls. Uses
    top-level duration_ms when present and valid (NULL when absent), with
    num_turns=1 and per_turn_ms=duration_ms.

CLI:
    echo '<json-event>' | python3 model_metric_capture.py

Limitations:
    Requires sqlite3 (stdlib).  No retry on DB lock -- timeout=2.0 s then silent.

ENV:
    CLAUDE_BOOSTER_SKIP_METRIC_CAPTURE=1  -- skip all processing, exit 0.
    CLAUDE_BOOSTER_METRICS_DB  -- SQLite target override for tests/controlled runs.
    CLAUDE_BOOSTER_TASK_CATEGORY  -- leading-prefix category hint for Codex calls.

Files:
    ~/.claude/rolling_memory.db  -- target SQLite database (model_metrics table).
    ~/.claude/logs/model_metric_capture_sample.jsonl  -- no-usage diagnostic log.
    ~/.claude/logs/.metric_capture_sample_YYYYMMDD  -- daily gate marker.
"""

import json
import os
import re
import sqlite3
import sys
from datetime import datetime
from urllib.parse import quote

DB_PATH = os.path.expanduser("~/.claude/rolling_memory.db")
LOGS_DIR = os.path.expanduser("~/.claude/logs")
SAMPLE_LOG = os.path.join(LOGS_DIR, "model_metric_capture_sample.jsonl")

# Provider name constants -- must match templates/scripts/model_balancer.py
# (kept local to avoid hot-path import of model_balancer on every tool call).
PROVIDER_ANTHROPIC = "anthropic"
PROVIDER_CODEX = "codex-cli"

# Accept versioned GPT IDs without requiring a release-by-release telemetry edit.
# This validates telemetry syntax only; catalog discovery/probes authorize routing.
_CODEX_MODEL_ID = re.compile(r"gpt-[0-9]+(?:\.[0-9]+)*(?:-[a-z0-9]+)*\Z")


def _is_codex_model(model: object) -> bool:
    return isinstance(model, str) and bool(_CODEX_MODEL_ID.fullmatch(model))


_CAPABILITY_FALLBACK_REQUESTED_MODELS = frozenset({"gpt-6-astra", "gpt-5.6-sol"})
_CAPABILITY_FALLBACK_SOURCES = frozenset({"balancer", "policy"})
_CAPABILITY_FALLBACK_CATEGORIES = frozenset({"hard", "lead", "consilium_bio"})

_KNOWN_TASK_CATEGORIES = frozenset({
    "trivial",
    "recon",
    "medium",
    "coding",
    "hard",
    "consilium_bio",
    "audit_external",
    "lead",
    "high_blast_radius",
})

_RE_LEADING_ENV = re.compile(r'^(?:\s*[A-Za-z_][A-Za-z0-9_]*=\S*\s+)+')
_RE_CODEX_CATEGORY = re.compile(r'(?:^|\s)CLAUDE_BOOSTER_TASK_CATEGORY=([a-z_]+)(?:\s|$)')

# Codex command patterns — Group 1 captures the model token.
# Anchor `[/;&|]` matches path separator (full-path invocations like
# ~/.claude/scripts/codex_worker.sh) and shell operators. Model charset
# `[a-zA-Z][a-zA-Z0-9._-]*` stops at shell metacharacters.
# Codex worker invocation patterns (delegate_gate retired 2026-12-01).
_RE_CODEX_WORKER = re.compile(
    r'(?:^|[/;&|])\s*codex_worker\.sh\s+([a-zA-Z][a-zA-Z0-9._-]*)',
)
_RE_CODEX_SANDBOX_WORKER = re.compile(
    r'(?:^|[/;&|])\s*codex_sandbox_worker\.sh\s+([a-zA-Z][a-zA-Z0-9._-]*)',
)
_RE_CODEX_EXEC = re.compile(
    r'(?:^|[/;&|])\s*codex\s+exec\s+(?:[^|;&\n]+?\s)?-m\s+([a-zA-Z][a-zA-Z0-9._-]*)',
)

# ts_utc uses SQL datetime('now') so format matches the comparison bound
# `datetime('now','-14 days')` used by model_balancer._query_metrics.
# Python isoformat() emits "2026-05-12T15:30:00+00:00" which lexically
# diverges from SQLite\'s "2026-05-12 15:30:00" -- same row, different sort.
INSERT_SQL = """
INSERT INTO model_metrics
    (ts_utc, provider, model, task_category, duration_ms, num_turns,
     per_turn_ms, tokens_in, tokens_out, success, session_id, project_root)
VALUES
    (datetime(\'now\'), ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


def _tool_success(event: dict) -> bool:
    """Derive command success from the observed tool result, never assume it."""
    response = event.get("tool_response") or event.get("toolUseResult") or {}
    candidates = (event.get("exit_code"), response.get("exit_code"), response.get("returncode"))
    for value in candidates:
        if isinstance(value, int) and not isinstance(value, bool):
            return value == 0
    return not bool(event.get("is_error") or response.get("is_error"))


def _codex_provenance(event: dict, requested: str) -> dict | None:
    """Return validated sanitized wrapper provenance when present."""
    response = event.get("tool_response") or event.get("toolUseResult") or ""
    # Provenance is a wrapper-owned final stderr trailer. Never inspect stdout,
    # merged model text, or arbitrary nested strings: model output is untrusted.
    stderr = response.get("stderr") if isinstance(response, dict) else None
    if not isinstance(stderr, str):
        return None
    lines = [line for line in stderr.splitlines() if line.strip()]
    marker = "codex_worker: "
    if not lines or not lines[-1].startswith(marker):
        return None
    for line in lines[-1:]:
        try:
            row = json.loads(line[len(marker):])
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(row, dict) or set(row) != {
            "event", "requested_model", "effective_model", "reason", "source",
            "category", "cache_age_seconds", "attempts",
        }:
            continue
        if row.get("event") != "codex_route" or row.get("requested_model") != requested:
            continue
        attempts = row.get("attempts")
        if not isinstance(attempts, list) or not 1 <= len(attempts) <= 2:
            continue
        valid = True
        for attempt in attempts:
            valid = valid and isinstance(attempt, dict) and set(attempt) == {"model", "success", "duration_ms"}
            if not valid:
                break
            valid = valid and _is_codex_model(attempt.get("model"))
            valid = valid and isinstance(attempt.get("success"), bool)
            valid = valid and isinstance(attempt.get("duration_ms"), int) and not isinstance(attempt.get("duration_ms"), bool) and attempt.get("duration_ms") >= 0
        if (
            not valid
            or row.get("source") not in {"explicit", "balancer", "policy"}
            or row.get("category") not in _KNOWN_TASK_CATEGORIES | {"unclassified"}
        ):
            continue
        reason = row.get("reason")
        effective = row.get("effective_model")
        age = row.get("cache_age_seconds")
        coherent_fallback_context = (
            row.get("source") in _CAPABILITY_FALLBACK_SOURCES
            and row.get("category") in _CAPABILITY_FALLBACK_CATEGORIES
        )
        requested_path = (
            reason == "requested" and effective == requested and age is None
            and len(attempts) == 1 and attempts[0]["model"] == requested
        )
        observed_path = (
            requested in _CAPABILITY_FALLBACK_REQUESTED_MODELS
            and coherent_fallback_context
            and reason == "observed_chatgpt_account_unsupported"
            and effective == "gpt-5.6-terra" and age == 0 and len(attempts) == 2
            and attempts[0]["model"] == requested and attempts[0]["success"] is False
            and attempts[1]["model"] == effective
        )
        cached_path = (
            requested in _CAPABILITY_FALLBACK_REQUESTED_MODELS
            and coherent_fallback_context
            and reason == "cached_chatgpt_account_unsupported"
            and effective == "gpt-5.6-terra" and isinstance(age, int) and not isinstance(age, bool)
            and age >= 0 and len(attempts) == 1 and attempts[0]["model"] == effective
        )
        if valid and (requested_path or observed_path or cached_path):
            return row
    return None


def _has_wrapper_trailer(event: dict) -> bool:
    """Report an exact final stderr trailer, including malformed trailers."""
    response = event.get("tool_response") or event.get("toolUseResult") or ""
    stderr = response.get("stderr") if isinstance(response, dict) else None
    lines = [line for line in stderr.splitlines() if line.strip()] if isinstance(stderr, str) else []
    return bool(lines and lines[-1].startswith("codex_worker: "))


def _task_category(subagent_type: str, description: str) -> str:
    """Derive task_category from subagent_type and description."""
    desc = description.lower()
    if subagent_type == "Explore" or "explore" in desc or "recon" in desc:
        return "recon"
    if "worker" in desc or "verifier" in desc:
        return "coding"
    if subagent_type == "Plan" or "plan" in desc:
        return "hard"
    if "audit" in desc or "consilium" in desc:
        return "hard"
    return "medium"


def _get_db_path() -> str:
    """Return the metrics DB path, allowing tests to redirect writes."""
    return os.environ.get("CLAUDE_BOOSTER_METRICS_DB") or DB_PATH


def _sqlite_uri_for_path(path: str) -> str:
    """Build a SQLite file URI without letting special path chars break query args."""
    return f"file:{quote(path, safe='/')}?synchronous=NORMAL"


def _valid_duration_ms(value):
    """Accept integer durations while rejecting bool and all non-int values."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _strip_leading_env(command: str) -> str:
    """Remove leading shell env-assignment tokens from a command string."""
    match = _RE_LEADING_ENV.match(command)
    if not match:
        return command
    return command[match.end():]


def _codex_task_category(command: str) -> str:
    """Read a validated Codex category only from the leading env prefix."""
    match = _RE_LEADING_ENV.match(command)
    if not match:
        return "medium"
    category_match = _RE_CODEX_CATEGORY.search(match.group(0))
    if not category_match:
        return "medium"
    category = category_match.group(1)
    return category if category in _KNOWN_TASK_CATEGORIES else "medium"


def _find_usage(event: dict):
    """
    Try multiple paths for the usage dict in priority order.
    Returns the first dict that contains a non-None 'duration_ms', or None.

    Note: since CC v2.1.139+, top-level `duration_ms` is preferred (checked
    in handle_event before calling this function). This function is the fallback.

    Priority:
        1. event["tool_response"]["usage"]
        2. event["toolUseResult"]["usage"]
        3. event["tool_response"]["toolUseResult"]["usage"]
        4. event["usage"]
    """
    tr = event.get("tool_response") or {}
    tur = event.get("toolUseResult") or {}
    candidates = [
        tr.get("usage"),
        tur.get("usage"),
        (tr.get("toolUseResult") or {}).get("usage"),
        event.get("usage"),
    ]
    for u in candidates:
        if isinstance(u, dict) and u.get("duration_ms") is not None:
            return u
    return None


def _log_no_usage_sample(event: dict) -> None:
    """
    Write a once-per-UTC-day diagnostic sample when no usage data is found.
    Gated by a marker file ~/.claude/logs/.metric_capture_sample_YYYYMMDD.
    Never raises -- all exceptions are swallowed.
    """
    try:
        now = datetime.utcnow()
        today = now.strftime("%Y%m%d")
        marker = os.path.join(LOGS_DIR, f".metric_capture_sample_{today}")
        os.makedirs(LOGS_DIR, exist_ok=True)
        try:
            fd = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.close(fd)
        except FileExistsError:
            return
        tr = event.get("tool_response") or {}
        tur = event.get("toolUseResult") or {}
        sample = {
            "ts": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "event": "no_usage_sample",
            "tool_name": event.get("tool_name", ""),
            "tool_input_keys": sorted((event.get("tool_input") or {}).keys()),
            "tool_response_keys": sorted(tr.keys()),
            "toolUseResult_keys": sorted(tur.keys()),
        }
        with open(SAMPLE_LOG, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(sample) + "\n")
    except Exception:
        pass


def _match_codex_command(command: str):
    """
    Return the model string if command is a valid codex invocation whose model
    is a versioned GPT model ID; return None otherwise.

    Accepted patterns (token-boundary anchored):
        codex_worker.sh <MODEL> [...]
        codex_sandbox_worker.sh <MODEL> [...]
        codex exec [...] -m <MODEL> [...]

    Rejected:
        vim codex_worker.sh, grep codex_worker.sh logs/, heredoc fragments,
        codex --help, codex auth, codex exec without -m,
        codex exec -m <non-gpt-model>.
    """
    for pattern in (_RE_CODEX_WORKER, _RE_CODEX_SANDBOX_WORKER, _RE_CODEX_EXEC):
        m = pattern.search(command)
        if m:
            model = m.group(1)
            return model if _is_codex_model(model) else None
    return None


def _get_project_root() -> str:
    try:
        return os.getcwd()
    except OSError:
        return ""


def handle_event(event: dict) -> bool:
    """
    Process a single parsed event dict.
    Returns True if a row was inserted, False otherwise.
    """
    tool_name = event.get("tool_name", "")
    session_id = event.get("session_id", "")
    project_root = _get_project_root()

    if tool_name in ("Task", "Agent"):
        top_level_duration = event.get("duration_ms")
        usage = _find_usage(event)
        if usage is None and top_level_duration is None:
            # No usage data found in any known location -- log a daily sample
            # for diagnostics and exit cleanly without inserting a row.
            _log_no_usage_sample(event)
            return False

        duration_ms = top_level_duration if top_level_duration is not None else (usage or {}).get("duration_ms")

        usage = usage or {}
        num_turns = usage.get("num_turns", 1) or 1
        tokens_in = usage.get("input_tokens")
        tokens_out = usage.get("output_tokens")

        tool_input = event.get("tool_input") or {}
        model = tool_input.get("model") or "inherit"
        description = tool_input.get("description") or ""
        subagent_type = tool_input.get("subagent_type") or ""

        category = _task_category(subagent_type, description)
        per_turn_ms = int(duration_ms / max(num_turns, 1))

        _insert_row(PROVIDER_ANTHROPIC, model, category,
                    duration_ms, num_turns, per_turn_ms,
                    tokens_in, tokens_out, session_id, project_root)
        return True

    if tool_name == "Bash":
        tool_input = event.get("tool_input") or {}
        command = tool_input.get("command") or ""
        bare = _strip_leading_env(command)
        model = _match_codex_command(bare)
        if model is not None:
            provenance = _codex_provenance(event, model)
            category = _codex_task_category(command)
            if provenance is not None:
                for attempt in provenance["attempts"]:
                    _insert_row(PROVIDER_CODEX, attempt["model"], category,
                                attempt["duration_ms"], 1, attempt["duration_ms"],
                                None, None, session_id, project_root, attempt["success"])
                return True
            if _has_wrapper_trailer(event):
                # A present-but-invalid trailer makes attempt attribution
                # unknowable. Do not synthesize a requested-model metric.
                return False
            duration_ms = _valid_duration_ms(event.get("duration_ms"))
            per_turn_ms = duration_ms if duration_ms is not None else None
            _insert_row(PROVIDER_CODEX, model, category,
                        duration_ms, 1, per_turn_ms,
                        None, None, session_id, project_root, _tool_success(event))
            return True

    return False


def _insert_row(provider, model, task_category,
                duration_ms, num_turns, per_turn_ms,
                tokens_in, tokens_out, session_id, project_root, success=True):
    # isolation_level=None -> autocommit; PRAGMA synchronous=NORMAL trades
    # one fsync per commit for ~3-8ms savings per PostToolUse invocation.
    conn = sqlite3.connect(
        _sqlite_uri_for_path(_get_db_path()),
        timeout=2.0, isolation_level=None, uri=True,
    )
    try:
        conn.execute(INSERT_SQL, (
            provider, model, task_category,
            duration_ms, num_turns, per_turn_ms,
            tokens_in, tokens_out, 1 if success else 0,
            session_id, project_root,
        ))
    finally:
        conn.close()


def main():
    if os.environ.get("CLAUDE_BOOSTER_SKIP_METRIC_CAPTURE") == "1":
        return

    raw = sys.stdin.read()
    if not raw.strip():
        return

    try:
        event = json.loads(raw)
    except json.JSONDecodeError:
        return

    if not isinstance(event, dict):
        return

    try:
        handle_event(event)
    except Exception:
        pass


if __name__ == "__main__":
    main()
