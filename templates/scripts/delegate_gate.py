#!/usr/bin/env python3
"""Retired 2026-12-01: delegate_gate is removed (Booster PR #4).

No-op stub kept only for sessions started before the removal: Claude Code and Codex
keep the hook list they loaded at start, and a missing script makes Python exit 2,
which the harness treats as a block. This stub reads the payload, prints nothing and
allows every call. Delete it once no session from before 2026-12-01 21:00 is running.
"""
import sys

try:
    sys.stdin.read()
except Exception:
    pass
sys.exit(0)
