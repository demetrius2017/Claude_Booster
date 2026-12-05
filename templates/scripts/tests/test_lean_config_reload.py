#!/usr/bin/env python3
"""lean.py: the running loop re-reads .claude/lean.toml when it changes; `status` warns about config drift.

Run: python3 -m unittest ~/.claude/scripts/tests/test_lean_config_reload.py -v
"""

import importlib.util
import json
import os
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

_LEAN = Path(__file__).resolve().parent.parent / "lean.py"
_spec = importlib.util.spec_from_file_location("lean_under_test", _LEAN)
lean = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = lean  # dataclasses resolve the module by name
_spec.loader.exec_module(lean)

TOML = """[project]
root = "{root}"
[board]
adapter = "external"
url = "http://127.0.0.1:9"
poll_seconds = {poll}
"""


class ConfigReloadBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.env = mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(base / "state")})
        self.env.start()
        self.root = base / "proj"
        (self.root / ".claude").mkdir(parents=True)
        self.path = self.root / ".claude" / "lean.toml"
        self.write(poll=30)
        self.cfg = lean.load_config(self.path)
        self.state = lean.State(self.cfg.state_dir)
        self.out = mock.patch("builtins.print")  # State.event echoes to stdout
        self.printed = self.out.start()

    def tearDown(self):
        self.out.stop()
        self.env.stop()
        self.tmp.cleanup()

    def write(self, poll=30, text=None, bump=0):
        self.path.write_text(text if text is not None else TOML.format(root=self.root, poll=poll), encoding="utf-8")
        st = self.path.stat()  # move mtime forward explicitly: same-second edits must still register
        os.utime(self.path, ns=(st.st_atime_ns, st.st_mtime_ns + bump * 1_000_000_000))

    def events(self, kind=None):
        if not self.state.events.is_file():
            return []
        rows = [json.loads(x) for x in self.state.events.read_text(encoding="utf-8").splitlines() if x.strip()]
        return [r for r in rows if kind is None or r["kind"] == kind]


class MaybeReloadTest(ConfigReloadBase):
    def setUp(self):
        super().setUp()
        self.board = lean.Board(self.cfg.url, self.cfg.actor)
        self.seen = {"sig": lean.config_sig(self.path)}

    def test_unchanged_file_keeps_config(self):
        cfg, board = lean.maybe_reload_config(self.cfg, self.state, self.board, self.seen)
        self.assertIs(cfg, self.cfg)
        self.assertIs(board, self.board)
        self.assertEqual(self.events(), [])

    def test_edit_is_picked_up_and_logged(self):
        self.write(poll=7, bump=2)
        cfg, _ = lean.maybe_reload_config(self.cfg, self.state, self.board, self.seen)
        self.assertEqual(cfg.poll_seconds, 7)
        self.assertEqual([e["path"] for e in self.events("config_reload")], [str(self.path)])
        self.assertEqual(self.state.data["config_loaded"]["sig"], lean.config_sig(self.path))
        again, _ = lean.maybe_reload_config(cfg, self.state, self.board, self.seen)
        self.assertIs(again, cfg)
        self.assertEqual(len(self.events("config_reload")), 1)

    def test_broken_edit_keeps_old_config_and_logs_once(self):
        self.write(text="[board\nbroken = ", bump=2)
        for _ in range(3):
            cfg, _ = lean.maybe_reload_config(self.cfg, self.state, self.board, self.seen)
            self.assertIs(cfg, self.cfg)
        errors = [e for e in self.events("error") if e.get("what") == "config-reload"]
        self.assertEqual(len(errors), 1)
        self.assertEqual(self.events("config_reload"), [])
        self.write(poll=5, bump=4)  # a fixed file loads again
        cfg, _ = lean.maybe_reload_config(self.cfg, self.state, self.board, self.seen)
        self.assertEqual(cfg.poll_seconds, 5)

    def test_board_rebuilt_when_url_changes(self):
        self.write(text=TOML.format(root=self.root, poll=30).replace("127.0.0.1:9", "127.0.0.1:10"), bump=2)
        cfg, board = lean.maybe_reload_config(self.cfg, self.state, self.board, self.seen)
        self.assertIsNot(board, self.board)
        self.assertEqual(cfg.url, "http://127.0.0.1:10")


class RunLoopReloadTest(ConfigReloadBase):
    def test_second_tick_gets_edited_config(self):
        self.write(poll=1)
        cfg = lean.load_config(self.path)
        seen_polls = []

        def fake_tick(c, state, board):
            seen_polls.append(c.poll_seconds)
            if len(seen_polls) == 1:
                self.write(poll=2, bump=2)
                raise lean.LeanError("board down")  # the loop survives a failed tick too
            raise KeyboardInterrupt  # BaseException: leaves the loop (Exception is swallowed by design)

        with mock.patch.object(lean, "tick", fake_tick), mock.patch.object(lean.time, "sleep"), \
                mock.patch.object(lean.signal, "signal"):
            with self.assertRaises(KeyboardInterrupt):
                lean.run_loop(cfg, once=False)
        self.assertEqual(seen_polls, [1, 2])
        self.assertEqual(len(self.events("config_reload")), 1)


class StatusDriftTest(ConfigReloadBase):
    def test_no_warning_when_loaded_version_matches(self):
        lean.mark_config_loaded(self.state, self.cfg, lean.config_sig(self.path))
        self.assertIsNone(lean.config_drift(self.cfg, self.state))

    def test_warning_when_file_changed_after_load(self):
        lean.mark_config_loaded(self.state, self.cfg, lean.config_sig(self.path))
        self.write(poll=9, bump=2)
        self.assertIn("изменена после загрузки", lean.config_drift(self.cfg, self.state))

    def test_old_daemon_falls_back_to_start_event(self):
        self.assertIsNone(lean.config_drift(self.cfg, self.state))  # never started: nothing to compare
        mtime = lean.datetime.fromtimestamp(lean.config_sig(self.path)[0] / 1e9, lean.timezone.utc)
        self.state.events.write_text(json.dumps({"at": lean.iso(mtime + timedelta(seconds=5)), "kind": "start"}) + "\n",
                                     encoding="utf-8")
        self.assertIsNone(lean.config_drift(self.cfg, self.state))
        self.write(poll=9, bump=60)
        self.assertIn("перезапуск", lean.config_drift(self.cfg, self.state))

    def test_status_prints_warning(self):
        lean.mark_config_loaded(self.state, self.cfg, lean.config_sig(self.path))
        self.state.save()
        self.write(poll=9, bump=2)
        with mock.patch.object(lean.Board, "read", side_effect=lean.LeanError("down")), \
                mock.patch.object(lean, "launchctl", return_value=mock.Mock(returncode=1)), \
                mock.patch.object(lean, "agent_health", return_value=[]):
            self.assertEqual(lean.status(self.cfg, as_json=False), 0)
        printed = "\n".join(str(c.args[0]) for c in self.printed.call_args_list if c.args)
        self.assertIn("⚠ конфигурация", printed)


if __name__ == "__main__":
    unittest.main()
