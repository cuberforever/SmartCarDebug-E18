"""Third-round audit regressions for runtime low-disk and write-failure accounting.

The recorder must distinguish a start-time rejection from a session that fills
its disk after it was accepted.  Every unwritten sample (the current sample,
the rest of its batch and queued batches) has to appear in ``dropped`` and as a
gap event, and the session must not be reported as a clean ``completed`` run.
All tests use temporary directories and SQLite; no board or serial port is
touched.
"""

from __future__ import annotations

import errno
from pathlib import Path
from types import SimpleNamespace
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "gateway") not in sys.path:
    sys.path.insert(0, str(ROOT / "gateway"))

from smartcar_debug.history import History  # noqa: E402
from smartcar_debug.recording import Recorder, Segment  # noqa: E402
from smartcar_debug.store import Store  # noqa: E402


BUILD = "build-1"


def make_variable(key):
    return SimpleNamespace(
        key=key, name=key, file="app/main.c", unit="", scope="",
        line=10, address=0x20000000, size=4, encoding="signed",
        type_name="int32_t", section=".data", writable=True, readable=True,
    )


class FakeBackend:
    def __init__(self):
        self.session = "mcu-session"
        self.build_id = BUILD
        self.boot_id = "boot-1"
        self.online = True


class FakeDevice:
    def __init__(self, key="dev-1", name="Demo"):
        self.key, self.name = key, name
        self.backend = FakeBackend()
        self.index = {"digest": "idx-" + BUILD}


def usage(free):
    """A ``shutil.disk_usage``-shaped result carrying only the free bytes."""

    return SimpleNamespace(total=free, used=0, free=free)


def ten_samples(key="v1", *, start=1):
    return [(key, index + start, 1_000_000 + (index + start) * 1000, index + start)
            for index in range(10)]


class RecordingRound3Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="smartcar-recording-round3-")
        self.root = Path(self.temp.name)
        self.store = Store(self.root / "data")
        self.recordings = self.root / "data" / "recordings"
        self.recordings.mkdir(parents=True)
        self.history = History(self.store, self.recordings)

    def tearDown(self):
        self.history.close()
        self.store.db.close()
        self.temp.cleanup()

    def make_recorder(self, *, minimum=0, quota=1 << 30):
        return Recorder(self.recordings, minimum, quota, 60, 1 << 28,
                        history=self.history)

    def assert_gap(self, session_id, *, reason, missing, first, last, key="v1"):
        result = self.history.query_samples(session_id=session_id)
        self.assertEqual(result["gap_count"], 1, result["gaps"])
        self.assertEqual(result["missing_samples"], missing)
        gap = result["gaps"][0]
        self.assertEqual(gap["reason"], reason)
        self.assertEqual(gap["source"], "event")
        self.assertEqual(gap["var_key"], key)
        self.assertEqual(gap["missing"], missing)
        self.assertEqual((gap["from_seq"], gap["to_seq"]), (first, last))
        return result

    # -- start-time rejection stays synchronous and creates no session ---------

    def test_start_time_low_disk_rejection_is_distinct_from_runtime_low_disk(self):
        v1 = make_variable("v1")
        recorder = self.make_recorder(minimum=4096)
        with patch("smartcar_debug.recording.shutil.disk_usage",
                   return_value=usage(0)):
            with self.assertRaises(ValueError) as caught:
                recorder.start(FakeDevice(), {"v1": (v1, 1000)})
        self.assertIn("磁盘剩余空间不足", str(caught.exception))
        self.assertIsNone(recorder.thread)
        self.assertFalse(recorder.state()["active"])
        self.assertEqual(self.history.list_sessions()["total"], 0)
        self.assertEqual(list(self.recordings.glob("*.mcap*")), [])

    # -- runtime threshold breach ---------------------------------------------

    def test_runtime_low_disk_drops_batch_and_marks_session_incomplete(self):
        v1 = make_variable("v1")
        minimum = 4096
        disk = {"free": 1 << 40}
        recorder = self.make_recorder(minimum=minimum)
        with patch("smartcar_debug.recording.shutil.disk_usage",
                   side_effect=lambda _path: usage(disk["free"])):
            recorder.start(FakeDevice(), {"v1": (v1, 1000)})
            # Start was accepted with plenty of space, then the disk fills up.
            self.assertGreaterEqual(disk["free"], minimum)
            disk["free"] = 0
            recorder.feed(ten_samples(), 1)
            recorder.thread.join(5)
        self.assertFalse(recorder.thread.is_alive())

        state = recorder.state()
        self.assertFalse(state["active"])
        self.assertEqual(state["reason"], "磁盘剩余空间不足")
        self.assertEqual(state["samples"], 0)
        self.assertEqual(state["dropped"], 10)
        self.assertEqual(state["disk_dropped"], 10)
        self.assertEqual(state["quota_dropped"], 0)
        self.assertEqual(state["gaps"], 1)
        self.assertEqual(state["remaining_bytes"], 0)

        sessions = self.history.list_sessions()
        self.assertEqual(sessions["total"], 1)
        session = sessions["sessions"][0]
        self.assertEqual(session["status"], "incomplete")
        self.assertTrue(session["incomplete"])
        self.assertEqual(session["reason"], "磁盘剩余空间不足")
        self.assertEqual(session["samples"], 0)
        self.assertEqual(session["dropped"], 10)
        self.assertEqual(session["gaps"], 1)
        self.assertEqual(session["meta"]["disk_dropped"], 10)
        self.assertEqual(session["meta"]["quota_dropped"], 0)

        self.assert_gap(session["session_id"], reason="disk_low", missing=10,
                        first=1, last=10)
        # No sample was written, so no partial segment was opened.
        self.assertEqual(self.history.list_segments(
            session_id=session["session_id"])["total"], 0)
        self.assertEqual(list(self.recordings.glob("*.mcap*")), [])

    def test_runtime_low_disk_accounts_current_and_queued_batches(self):
        v1 = make_variable("v1")
        armed = threading.Event()
        entered = threading.Event()
        release = threading.Event()

        def fake_usage(_path):
            if armed.is_set():
                entered.set()
                release.wait(5)
                return usage(0)
            return usage(1 << 40)

        recorder = self.make_recorder(minimum=4096)
        with patch("smartcar_debug.recording.shutil.disk_usage",
                   side_effect=fake_usage):
            recorder.start(FakeDevice(), {"v1": (v1, 1000)})
            try:
                armed.set()
                recorder.feed(ten_samples()[:4], 1)
                self.assertTrue(entered.wait(5),
                                "writer did not check free space for the first batch")
                # Queue a second batch while the writer is stopped inside the
                # low-disk check for the first one.
                recorder.feed(ten_samples()[4:], 1)
            finally:
                release.set()
                recorder.thread.join(5)
        self.assertFalse(recorder.thread.is_alive())

        state = recorder.state()
        self.assertEqual(state["reason"], "磁盘剩余空间不足")
        self.assertEqual(state["samples"], 0)
        self.assertEqual(state["dropped"], 10)
        self.assertEqual(state["disk_dropped"], 10)
        self.assertEqual(state["gaps"], 1)

        session = self.history.list_sessions()["sessions"][0]
        self.assertEqual(session["status"], "incomplete")
        self.assertEqual(session["dropped"], 10)
        self.assert_gap(session["session_id"], reason="disk_low", missing=10,
                        first=1, last=10)

    def test_low_disk_detected_mid_batch_keeps_written_samples(self):
        v1 = make_variable("v1")
        original = Segment.sample
        written = {"count": 0}

        def counting_sample(segment, *args, **kwargs):
            result = original(segment, *args, **kwargs)
            written["count"] += 1
            return result

        def fake_usage(_path):
            # After three samples have been persisted the disk falls below the
            # threshold; the fourth and later samples must not be written.
            return usage(0 if written["count"] >= 3 else 1 << 40)

        recorder = self.make_recorder(minimum=4096)
        with patch.object(Segment, "sample", counting_sample), patch(
                "smartcar_debug.recording.shutil.disk_usage",
                side_effect=fake_usage):
            recorder.start(FakeDevice(), {"v1": (v1, 1000)})
            recorder.feed(ten_samples(), 1)
            recorder.thread.join(5)
        self.assertFalse(recorder.thread.is_alive())

        state = recorder.state()
        self.assertEqual(state["reason"], "磁盘剩余空间不足")
        self.assertEqual(state["samples"], 3)
        self.assertEqual(state["dropped"], 7)
        self.assertEqual(state["disk_dropped"], 7)
        self.assertEqual(state["samples"] + state["dropped"], 10)
        self.assertEqual(state["gaps"], 1)

        session = self.history.list_sessions()["sessions"][0]
        self.assertEqual(session["status"], "incomplete")
        self.assertTrue(session["incomplete"])
        self.assertEqual(session["samples"], 3)
        self.assertEqual(session["dropped"], 7)
        self.assert_gap(session["session_id"], reason="disk_low", missing=7,
                        first=4, last=10)
        segments = self.history.list_segments(session_id=session["session_id"])["segments"]
        self.assertEqual(len(segments), 1)
        self.assertEqual(segments[0]["status"], "complete")
        self.assertEqual(segments[0]["samples"], 3)

    def test_low_disk_after_earlier_batch_keeps_completed_segment_but_incomplete_session(self):
        v1 = make_variable("v1")
        disk = {"free": 1 << 40}
        recorder = self.make_recorder(minimum=4096)
        with patch("smartcar_debug.recording.shutil.disk_usage",
                   side_effect=lambda _path: usage(disk["free"])):
            recorder.start(FakeDevice(), {"v1": (v1, 1000)})
            recorder.feed(ten_samples()[:5], 1)
            deadline = time.monotonic() + 5
            while recorder.state()["samples"] < 5 and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(recorder.state()["samples"], 5)
            # The first batch was persisted normally; the disk fills before
            # the next batch arrives.
            disk["free"] = 0
            recorder.feed(ten_samples()[5:], 1)
            recorder.thread.join(5)
        self.assertFalse(recorder.thread.is_alive())

        state = recorder.state()
        self.assertEqual(state["reason"], "磁盘剩余空间不足")
        self.assertEqual(state["samples"], 5)
        self.assertEqual(state["dropped"], 5)
        self.assertEqual(state["disk_dropped"], 5)
        self.assertEqual(state["samples"] + state["dropped"], 10)
        self.assertEqual(state["gaps"], 1)

        session = self.history.list_sessions()["sessions"][0]
        self.assertEqual(session["status"], "incomplete")
        self.assertTrue(session["incomplete"])
        self.assertEqual(session["samples"], 5)
        self.assertEqual(session["dropped"], 5)
        self.assert_gap(session["session_id"], reason="disk_low", missing=5,
                        first=6, last=10)
        # The already-written prefix is retained in a clean, complete segment.
        segments = self.history.list_segments(session_id=session["session_id"])["segments"]
        self.assertEqual(len(segments), 1)
        self.assertEqual(segments[0]["status"], "complete")
        self.assertEqual(segments[0]["samples"], 5)

    # -- write failures / disk full -------------------------------------------

    def test_enospc_write_failure_accounts_all_samples_and_marks_incomplete(self):
        v1 = make_variable("v1")
        failure = OSError(errno.ENOSPC, "No space left on device")
        recorder = self.make_recorder(minimum=0)
        with patch.object(Segment, "sample", side_effect=failure):
            recorder.start(FakeDevice(), {"v1": (v1, 1000)})
            recorder.feed(ten_samples(), 1)
            recorder.thread.join(5)
        self.assertFalse(recorder.thread.is_alive())

        state = recorder.state()
        self.assertTrue(state["reason"].startswith("写盘失败"))
        self.assertIn("No space left on device", state["reason"])
        self.assertEqual(state["samples"], 0)
        self.assertEqual(state["dropped"], 10)
        self.assertEqual(state["disk_dropped"], 10)
        self.assertEqual(state["quota_dropped"], 0)
        self.assertEqual(state["gaps"], 1)

        session = self.history.list_sessions()["sessions"][0]
        self.assertEqual(session["status"], "incomplete")
        self.assertTrue(session["incomplete"])
        self.assertEqual(session["reason"], state["reason"])
        self.assertEqual(session["samples"], 0)
        self.assertEqual(session["dropped"], 10)
        self.assertEqual(session["gaps"], 1)
        self.assert_gap(session["session_id"], reason="disk_full", missing=10,
                        first=1, last=10)

        segments = self.history.list_segments(session_id=session["session_id"])["segments"]
        self.assertEqual(len(segments), 1)
        segment = segments[0]
        self.assertEqual(segment["status"], "incomplete")
        self.assertFalse(segment["complete"])
        self.assertTrue(segment["incomplete"])
        self.assertIn("写盘失败", segment["error"])
        self.assertEqual(segment["samples"], 0)
        self.assertEqual(list(self.recordings.glob("*.mcap")), [])
        self.assertEqual(len(list(self.recordings.glob("*.mcap.incomplete"))), 1)

    def test_write_error_mid_batch_counts_only_unwritten_samples(self):
        v1 = make_variable("v1")
        original = Segment.sample
        calls = {"count": 0}
        failure = OSError(errno.ENOSPC, "No space left on device")

        def failing_sample(segment, *args, **kwargs):
            calls["count"] += 1
            if calls["count"] > 2:
                raise failure
            return original(segment, *args, **kwargs)

        recorder = self.make_recorder(minimum=0)
        with patch.object(Segment, "sample", failing_sample):
            recorder.start(FakeDevice(), {"v1": (v1, 1000)})
            recorder.feed(ten_samples(), 1)
            recorder.thread.join(5)
        self.assertFalse(recorder.thread.is_alive())

        state = recorder.state()
        self.assertTrue(state["reason"].startswith("写盘失败"))
        self.assertEqual(state["samples"], 2)
        self.assertEqual(state["dropped"], 8)
        self.assertEqual(state["disk_dropped"], 8)
        self.assertEqual(state["samples"] + state["dropped"], 10)

        session = self.history.list_sessions()["sessions"][0]
        self.assertEqual(session["status"], "incomplete")
        self.assertEqual(session["samples"], 2)
        self.assertEqual(session["dropped"], 8)
        self.assert_gap(session["session_id"], reason="disk_full", missing=8,
                        first=3, last=10)
        segment = self.history.list_segments(session_id=session["session_id"])["segments"][0]
        self.assertEqual(segment["status"], "incomplete")
        self.assertEqual(segment["samples"], 2)
        self.assertIn("写盘失败", segment["error"])

    def test_generic_write_error_uses_write_failed_gap_reason(self):
        v1 = make_variable("v1")
        failure = OSError(errno.EIO, "Input/output error")
        recorder = self.make_recorder(minimum=0)
        with patch.object(Segment, "sample", side_effect=failure):
            recorder.start(FakeDevice(), {"v1": (v1, 1000)})
            recorder.feed(ten_samples(), 1)
            recorder.thread.join(5)
        self.assertFalse(recorder.thread.is_alive())

        state = recorder.state()
        self.assertTrue(state["reason"].startswith("写盘失败"))
        self.assertEqual(state["samples"], 0)
        self.assertEqual(state["dropped"], 10)
        self.assertEqual(state["disk_dropped"], 10)

        session = self.history.list_sessions()["sessions"][0]
        self.assertEqual(session["status"], "incomplete")
        self.assertEqual(session["reason"], state["reason"])
        self.assertEqual(session["dropped"], 10)
        self.assert_gap(session["session_id"], reason="write_failed", missing=10,
                        first=1, last=10)

    # -- normal path stays clean ----------------------------------------------

    def test_normal_recording_with_nonzero_minimum_stays_completed(self):
        v1 = make_variable("v1")
        recorder = self.make_recorder(minimum=4096)
        with patch("smartcar_debug.recording.shutil.disk_usage",
                   return_value=usage(1 << 40)):
            recorder.start(FakeDevice(), {"v1": (v1, 1000)})
            recorder.feed(ten_samples(), 1)
            recorder.stop("用户停止")
            recorder.thread.join(5)
        self.assertFalse(recorder.thread.is_alive())

        state = recorder.state()
        self.assertEqual(state["reason"], "用户停止")
        self.assertEqual(state["samples"], 10)
        self.assertEqual(state["dropped"], 0)
        self.assertEqual(state["disk_dropped"], 0)
        self.assertEqual(state["quota_dropped"], 0)
        self.assertEqual(state["gaps"], 0)

        session = self.history.list_sessions()["sessions"][0]
        self.assertEqual(session["status"], "completed")
        self.assertFalse(session["incomplete"])
        self.assertEqual(session["samples"], 10)
        self.assertEqual(session["dropped"], 0)
        self.assertEqual(session["gaps"], 0)
        self.assertEqual(self.history.query_samples(
            session_id=session["session_id"])["gap_count"], 0)


if __name__ == "__main__":
    unittest.main()
