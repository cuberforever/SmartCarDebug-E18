"""Power-loss / restart recovery for interrupted recordings."""

import json
import tempfile
import unittest
from pathlib import Path

from smartcar_debug.history import History
from smartcar_debug.store import Store


class OrphanRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.data = Path(self.temp.name) / "data"
        self.root = self.data / "recordings"
        (self.root / "session").mkdir(parents=True)
        self.store = Store(self.data)
        self.history = History(self.store, self.root)

    def tearDown(self):
        try:
            self.history.close()
        finally:
            try:
                self.store.db.close()
            except Exception:
                pass
            self.temp.cleanup()

    def _orphan(self, sid="3a3d49cd96ad46b4bbf0f38725298c7d"):
        started = 1_700_000_000_000
        self.history.start_session(sid, device_id="dev-a", build_id="b" * 32,
                                   started_at=started, origin="manual")
        seg = self.root / "session" / f"{sid}-0000.mcap.incomplete"
        seg.write_bytes(b"partial mcap")
        return sid, started

    def test_restart_marks_orphaned_recording_incomplete(self):
        sid, started = self._orphan()
        session = self.history.get_session(sid)
        self.assertEqual(session["status"], "recording")
        recovered = self.history.reconcile_orphaned_sessions(
            stopped_at=started + 5000)
        self.assertEqual(len(recovered), 1)
        after = self.history.get_session(sid)
        self.assertEqual(after["status"], "incomplete")
        self.assertTrue(after["incomplete"])
        self.assertEqual(after["stopped_at"], started + 5000)
        self.assertIn("重启", after["reason"])
        events = self.history.query_events(session_id=sid, kind="session_stop")
        self.assertEqual(events["total"], 1)
        # Idempotent: a second startup must not append a second stop event.
        self.assertEqual(self.history.reconcile_orphaned_sessions(), [])
        self.assertEqual(self.history.query_events(session_id=sid, kind="session_stop")["total"], 1)

    def test_backward_board_clock_does_not_break_recovery(self):
        sid, started = self._orphan()
        # RTC-less board boots with a clock earlier than started_at.
        recovered = self.history.reconcile_orphaned_sessions(stopped_at=started - 3_600_000)
        self.assertEqual(len(recovered), 1)
        after = self.history.get_session(sid)
        self.assertEqual(after["status"], "incomplete")
        self.assertGreaterEqual(after["stopped_at"], started)
        self.assertEqual(after["duration_ms"], 0)

    def test_completed_sessions_are_untouched(self):
        sid, started = self._orphan("aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa")
        self.history.finish_session(sid, reason="用户停止", stopped_at=started + 100,
                                    incomplete=False, status="completed")
        self.assertEqual(self.history.reconcile_orphaned_sessions(stopped_at=started + 200), [])
        after = self.history.get_session(sid)
        self.assertEqual(after["status"], "completed")
        self.assertFalse(after["incomplete"])
        self.assertEqual(after["reason"], "用户停止")


if __name__ == "__main__":
    unittest.main()
