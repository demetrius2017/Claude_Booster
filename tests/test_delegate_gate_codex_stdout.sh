#!/usr/bin/env bash
# Regression: the over-budget advisory must not reach Codex stdout.
#
# Codex validates PreToolUse stdout against its own schema and reported the
# top-level {"additionalContext": ...} as "invalid pre-tool-use JSON output" on
# every over-budget call (horizon session 01a2330f, 01.12.2026: 28 failures).
#   T1 Codex payload (turn_id + rollout transcript): stdout empty, exit 0, nudge on stderr
#   T2 Claude Code payload: stdout is the additionalContext JSON, exit 0
#   T3 _is_codex_payload: rollout path alone and turn_id alone are Codex; a Claude path is not

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SCRIPT_DIR="$REPO_ROOT/templates/scripts"
PASS=0
FAIL=0
pass() { echo "PASS: $1"; PASS=$((PASS + 1)); }
fail() { echo "FAIL: $1"; FAIL=$((FAIL + 1)); }

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
PROJ="$TMP/proj"
mkdir -p "$PROJ/.git" "$TMP/home/.claude/logs"

run_gate() {
    # $1 = payload JSON; prints "<stdout>|||<stderr>|||<rc>"
    local out err rc
    set +e
    out=$(printf '%s' "$1" | HOME="$TMP/home" python3 "$SCRIPT_DIR/delegate_gate.py" 2>"$TMP/err")
    rc=$?
    set -e
    err=$(cat "$TMP/err")
    printf '%s|||%s|||%s' "$out" "$err" "$rc"
}

payload() {
    # $1 = session id, $2 = extra JSON fields (with leading comma) or empty
    printf '{"session_id":"%s","hook_event_name":"PreToolUse","tool_name":"Bash","tool_input":{"command":"echo x > out.txt"},"cwd":"%s"%s}' "$1" "$PROJ" "$2"
}

CODEX=$(payload codex-s ',"turn_id":"t1","transcript_path":"/Users/u/.codex/sessions/2026/12/01/rollout-x.jsonl"')
CLAUDE=$(payload claude-s ',"transcript_path":"/Users/u/.claude/projects/p/s.jsonl"')

# Exhaust the per-window budget, then expect the advisory path.
run_gate "$CODEX" >/dev/null
run_gate "$CODEX" >/dev/null
R=$(run_gate "$CODEX")
OUT=${R%%|||*}; REST=${R#*|||}; ERR=${REST%%|||*}; RC=${REST##*|||}
if [[ -z "$OUT" && "$RC" == "0" && "$ERR" == *delegate_gate* ]]; then pass "T1 Codex: stdout empty, nudge on stderr"
else fail "T1 Codex: out=[$OUT] rc=$RC err=[$ERR]"; fi

run_gate "$CLAUDE" >/dev/null
R=$(run_gate "$CLAUDE")
OUT=${R%%|||*}; REST=${R#*|||}; RC=${REST##*|||}
if [[ "$OUT" == *'"additionalContext"'* && "$RC" == "0" ]]; then pass "T2 Claude Code: additionalContext on stdout"
else fail "T2 Claude Code: out=[$OUT] rc=$RC"; fi

T3=$(python3 - "$SCRIPT_DIR" <<'PY'
import sys
sys.path.insert(0, sys.argv[1])
import delegate_gate as g
ok = (g._is_codex_payload({"transcript_path": "/x/.codex-3/sessions/2026/12/01/rollout-a.jsonl"})
      and g._is_codex_payload({"turn_id": "t"})
      and not g._is_codex_payload({"transcript_path": "/x/.claude/projects/p/s.jsonl"})
      and not g._is_codex_payload({}))
print("ok" if ok else "bad")
PY
)
[[ "$T3" == "ok" ]] && pass "T3 _is_codex_payload" || fail "T3 _is_codex_payload: $T3"

echo "passed=$PASS failed=$FAIL"
[[ $FAIL -eq 0 ]]
