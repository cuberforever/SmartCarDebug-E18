"""Third-round audit regressions: one time-range validation for all History entries.

``from_ms > to_ms`` / ``from_us > to_us`` used to return empty 200 payloads for
sessions/events/params while samples/stats raised.  These tests exercise the
history layer directly (including an empty database and every list/query/stats
entry point) plus the wired HTTP routes that must surface ``HistoryValidationError``
as 422.  Sessions/params only expose millisecond bounds; events/samples/stats
expose both pairs.  ``list_segments`` validates both pairs at the history layer;
its HTTP route is wired separately (app.py).

All fixtures are temporary directories/SQLite files and synthetic MCAP segments;
no serial port, board or network is touched.
"""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "gateway") not in sys.path:
    sys.path.insert(0, str(ROOT / "gateway"))

from fastapi.testclient import TestClient  # noqa: E402

from smartcar_debug.app import create_app  # noqa: E402
from smartcar_debug.history import History, HistoryValidationError  # noqa: E402
from smartcar_debug.recording import Segment  # noqa: E402
from smartcar_debug.settings import Settings  # noqa: E402
from smartcar_debug.store import Store  # noqa: E402


T0 = 1_700_000_000_000
BUILD = "build-1"
DEVICE = "dev-1"
SESSION_ID = "5" * 32
SECOND_SESSION = "6" * 32


# -- synthetic helpers --------------------------------------------------------


def make_variable(key, name=None, file="app/main.c", line=10):
    return SimpleNamespace(
        key=key, name=name or key, file=file, unit="", scope="",
        line=line, address=0x20000000, size=4, encoding="signed",
        type_name="int32_t", section=".data", writable=True, readable=True,
    )


def variable_meta(variable):
    return {name: getattr(variable, name) for name in (
        "key", "name", "file", "line", "unit", "type_name", "encoding",
        "size", "address", "scope", "section", "writable", "readable")}


def points(key, values, *, start_us=1_000_000, step=1_000, seq_start=1):
    return [(key, seq_start + index, start_us + index * step, value)
            for index, value in enumerate(values)]


def seed_history(history, session_id, variables, samples, *, build=BUILD,
                 device=DEVICE, started_at=T0, finish=True):
    """Register a completed session+segment through the public History API."""

    recordings = Path(history.recordings_dir)
    recordings.mkdir(parents=True, exist_ok=True)
    history.start_session(
        session_id, device_id=device, build_id=build,
        index_digest="idx-" + build, started_at=started_at,
        folder=recordings, origin="manual",
        variables=[variable_meta(variable) for variable in variables])
    fields = {variable.key: variable for variable in variables}
    path = recordings / f"{session_id}-0000.mcap.incomplete"
    info = dict(device=device, session_id="mcu-session", build_id=build,
                index="idx-" + build, epoch="MCU monotonic time in nanoseconds",
                recording_session_id=session_id, started_at_ms=started_at,
                segment_started_at_ms=started_at)
    segment = Segment(path, fields, info)
    for key, sequence, micros, value in samples:
        segment.sample(key, sequence, micros, value, 1)
    final = segment.close(True)
    history.register_segment(
        session_id, 0, final.name, started_at=started_at,
        started_us=min(point[2] for point in samples),
        size_bytes=final.stat().st_size, samples=len(samples))
    history.finish_segment(
        session_id, 0, size_bytes=final.stat().st_size, samples=len(samples),
        ended_us=max(point[2] for point in samples), complete=True,
        close_reason="stopped")
    if finish:
        history.finish_session(session_id, reason="用户停止", samples=len(samples))
    return final


def seed_events(history, session_id, *, ts_ms=T0 + 50, source_us=1_000_500):
    history.record_log(session_id, boot_id="boot-1", revision=1, sequence=1,
                       source_us=source_us, ts_ms=ts_ms, text="speed=1")
    history.record_param(session_id, "v1", before=1, requested=2, readback=2,
                         result="verified", request_id="req-1",
                         ts_ms=ts_ms, source_us=source_us)


ALL_ENTRY_POINTS = ("list_sessions", "query_events", "query_params",
                    "list_segments", "query_samples", "stats")
US_ENTRY_POINTS = ("query_events", "list_segments", "query_samples", "stats")


class HistoryTimeRangeBase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="smartcar-history-round3-")
        self.root = Path(self.temp.name)
        self.store = Store(self.root / "data")
        self.recordings = self.root / "data" / "recordings"
        self.recordings.mkdir(parents=True, exist_ok=True)
        self.history = History(self.store, self.recordings)
        self.v1 = make_variable("v1", "speed", "app/main.c", 10)
        seed_history(self.history, SESSION_ID, [self.v1], points("v1", [1, 2, 3]))
        seed_events(self.history, SESSION_ID)

    def tearDown(self):
        self.history.close()
        self.store.db.close()
        self.temp.cleanup()

    def entry_points(self, names=ALL_ENTRY_POINTS):
        return [(name, getattr(self.history, name)) for name in names]


class InvertedRangeTests(HistoryTimeRangeBase):
    def test_inverted_ms_range_raises_for_every_entry_point(self):
        for from_ms, to_ms in ((20, 10), (T0 + 1, T0)):
            for name, function in self.entry_points():
                with self.subTest(entry=name, from_ms=from_ms, to_ms=to_ms):
                    with self.assertRaises(HistoryValidationError) as caught:
                        function(from_ms=from_ms, to_ms=to_ms)
                    self.assertIsInstance(caught.exception, ValueError)
                    self.assertIn("from_ms", str(caught.exception))

    def test_inverted_us_range_raises_for_every_supporting_entry_point(self):
        for from_us, to_us in ((20, 10), (1_000_500, 1_000_400)):
            for name, function in self.entry_points(US_ENTRY_POINTS):
                with self.subTest(entry=name, from_us=from_us, to_us=to_us):
                    with self.assertRaises(HistoryValidationError) as caught:
                        function(from_us=from_us, to_us=to_us)
                    self.assertIsInstance(caught.exception, ValueError)
                    self.assertIn("from_us", str(caught.exception))

    def test_boolean_and_negative_bounds_are_still_rejected(self):
        for name, function in self.entry_points():
            for bad in (True, False, -1, 1.5, "10"):
                with self.subTest(entry=name, bad=bad):
                    with self.assertRaises(HistoryValidationError):
                        function(from_ms=bad, to_ms=100)
        for name, function in self.entry_points(US_ENTRY_POINTS):
            for bad in (True, False, -1, 1.5, "10"):
                with self.subTest(entry=name, bound="from_us", bad=bad):
                    with self.assertRaises(HistoryValidationError):
                        function(from_us=bad, to_us=100)

    def test_bad_range_is_reported_before_session_lookup(self):
        # An inverted window is a caller error (422) even when the requested
        # session does not exist; it must not be masked by the 404 lookup.
        missing = "f" * 32
        for name, function in self.entry_points():
            with self.subTest(entry=name):
                with self.assertRaises(HistoryValidationError):
                    function(session_id=missing, from_ms=20, to_ms=10)


class EmptyHistoryRangeTests(unittest.TestCase):
    """The same validation must fire when the database has no sessions at all."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="smartcar-history-round3-empty-")
        self.root = Path(self.temp.name)
        self.store = Store(self.root / "data")
        self.recordings = self.root / "data" / "recordings"
        self.recordings.mkdir(parents=True, exist_ok=True)
        self.history = History(self.store, self.recordings)

    def tearDown(self):
        self.history.close()
        self.store.db.close()
        self.temp.cleanup()

    def test_inverted_ms_range_raises_without_any_sessions(self):
        for name in ALL_ENTRY_POINTS:
            with self.subTest(entry=name):
                with self.assertRaises(HistoryValidationError):
                    getattr(self.history, name)(from_ms=20, to_ms=10)

    def test_inverted_us_range_raises_without_any_sessions(self):
        for name in US_ENTRY_POINTS:
            with self.subTest(entry=name):
                with self.assertRaises(HistoryValidationError):
                    getattr(self.history, name)(from_us=20, to_us=10)


class ValidRangeTests(HistoryTimeRangeBase):
    def test_equal_and_interval_windows_still_match_data(self):
        history = self.history

        # Equal bounds are valid; "None" keeps a bound open.
        self.assertEqual(history.list_sessions()["total"], 1)
        self.assertEqual(history.list_sessions(from_ms=T0, to_ms=T0)["total"], 1)
        self.assertEqual(history.list_sessions(from_ms=T0 - 500, to_ms=T0 + 500)["total"], 1)
        self.assertEqual(history.list_sessions(from_ms=0, to_ms=None)["total"], 1)
        self.assertEqual(history.list_sessions(from_ms=None, to_ms=T0)["total"], 1)

        # events/params at T0+50; params only expose millisecond bounds.
        self.assertEqual(history.query_events(from_ms=T0 + 50, to_ms=T0 + 50)["total"], 2)
        self.assertEqual(history.query_events(from_ms=T0 + 49, to_ms=T0 + 51)["total"], 2)
        self.assertEqual(history.query_events(from_us=1_000_500, to_us=1_000_500)["total"], 2)
        self.assertEqual(history.query_params(from_ms=T0 + 50, to_ms=T0 + 50)["total"], 1)
        self.assertEqual(history.query_params(from_ms=T0 + 49, to_ms=T0 + 51)["total"], 1)

        # samples at time_ms T0..T0+2 and source_us 1000000..1002000.
        self.assertEqual(history.query_samples(from_ms=T0, to_ms=T0)["raw_total"], 1)
        self.assertEqual(history.query_samples(from_ms=T0, to_ms=T0 + 1)["raw_total"], 2)
        self.assertEqual(history.query_samples(from_us=1_000_000, to_us=1_000_000)["raw_total"], 1)
        self.assertEqual(history.query_samples(from_us=1_000_000, to_us=1_001_000)["raw_total"], 2)
        combined = history.query_samples(
            from_ms=T0, to_ms=T0 + 1, from_us=1_000_000, to_us=1_001_000)
        self.assertEqual(combined["raw_total"], 2)

        # stats uses the same windows for samples, events and params.
        self.assertEqual(history.stats(from_ms=T0, to_ms=T0)["samples"]["count"], 1)
        self.assertEqual(history.stats(from_us=1_000_000, to_us=1_001_000)["samples"]["count"], 2)
        both = history.stats(from_ms=T0, to_ms=T0 + 50,
                             from_us=1_000_000, to_us=1_001_000)
        self.assertEqual(both["samples"]["count"], 2)
        self.assertEqual(both["events"]["total"], 2)
        self.assertEqual(both["params"]["total"], 1)

        # segments: ms filters sessions by overlap; us is validated but does not
        # trim individual segments.
        self.assertEqual(history.list_segments()["total"], 1)
        self.assertEqual(history.list_segments(from_ms=T0, to_ms=T0)["total"], 1)
        self.assertEqual(history.list_segments(from_ms=T0 - 500, to_ms=T0 + 500)["total"], 1)
        self.assertEqual(history.list_segments(from_us=0, to_us=None)["total"], 1)
        self.assertEqual(history.list_segments(from_us=1_000_000, to_us=1_000_100)["total"], 1)

    def test_zero_bounds_are_valid_but_filter_as_numbers(self):
        history = self.history
        # Zero is a real bound, not "missing": nothing starts at/before epoch 0.
        self.assertEqual(history.list_sessions(from_ms=0, to_ms=0)["total"], 0)
        self.assertEqual(history.query_events(from_ms=0, to_ms=0)["total"], 0)
        self.assertEqual(history.query_events(from_us=0, to_us=0)["total"], 0)
        self.assertEqual(history.query_params(from_ms=0, to_ms=0)["total"], 0)
        self.assertEqual(history.query_samples(from_ms=0, to_ms=0)["raw_total"], 0)
        self.assertEqual(history.query_samples(from_us=0, to_us=0)["raw_total"], 0)
        self.assertEqual(history.stats(from_ms=0, to_ms=0)["samples"]["count"], 0)
        self.assertEqual(history.stats(from_us=0, to_us=0)["samples"]["count"], 0)
        self.assertEqual(history.list_segments(from_ms=0, to_ms=0)["total"], 0)
        self.assertEqual(history.list_segments(from_us=0, to_us=0)["total"], 1)

        # A zero lower bound with an open upper bound keeps all data.
        self.assertEqual(history.list_sessions(from_ms=0, to_ms=None)["total"], 1)
        # Lifecycle events (session_start/stop) also live in the event table;
        # restrict to the business events for a stable count.
        self.assertEqual(history.query_events(
            from_ms=0, to_ms=None, kinds=("log", "param"))["total"], 2)
        self.assertEqual(history.query_events(from_us=0, to_us=None)["total"], 2)
        self.assertEqual(history.query_params(from_ms=0, to_ms=None)["total"], 1)
        self.assertEqual(history.query_samples(from_ms=0, to_ms=None)["raw_total"], 3)
        self.assertEqual(history.query_samples(from_us=0, to_us=None)["raw_total"], 3)
        self.assertEqual(history.stats(from_ms=0, to_ms=None)["samples"]["count"], 3)
        self.assertEqual(history.list_segments(from_ms=0, to_ms=None)["total"], 1)

    def test_pagination_and_order_are_preserved_with_ranges(self):
        history = self.history
        seed_history(history, SECOND_SESSION, [self.v1], points("v1", [7, 8, 9]),
                     started_at=T0 + 10_000)
        seed_events(history, SECOND_SESSION, ts_ms=T0 + 10_050, source_us=1_010_500)

        first = history.list_sessions(from_ms=T0, to_ms=T0 + 20_000,
                                      page=1, page_size=1, order="asc")
        self.assertEqual(first["total"], 2)
        self.assertEqual(len(first["sessions"]), 1)
        self.assertTrue(first["has_more"])
        self.assertEqual(first["sessions"][0]["started_at"], T0)
        second = history.list_sessions(from_ms=T0, to_ms=T0 + 20_000,
                                       page=2, page_size=1, order="asc")
        self.assertEqual(second["sessions"][0]["started_at"], T0 + 10_000)
        newest = history.list_sessions(from_ms=T0, to_ms=T0 + 20_000, order="desc")
        self.assertEqual(newest["sessions"][0]["started_at"], T0 + 10_000)

        events = history.query_events(from_ms=T0 + 50, to_ms=T0 + 10_050,
                                      kinds=("log", "param"),
                                      page=1, page_size=1, order="asc")
        self.assertEqual(events["total"], 4)
        self.assertEqual(len(events["events"]), 1)
        self.assertTrue(events["has_more"])
        self.assertEqual(events["events"][0]["ts_ms"], T0 + 50)
        latest = history.query_events(from_ms=T0 + 50, to_ms=T0 + 10_050,
                                      kinds=("log", "param"),
                                      page=1, page_size=10, order="desc")
        self.assertEqual(latest["events"][0]["ts_ms"], T0 + 10_050)

        params = history.query_params(from_ms=T0 + 50, to_ms=T0 + 10_050,
                                      page=1, page_size=1, order="desc")
        self.assertEqual(params["total"], 2)
        self.assertEqual(len(params["changes"]), 1)
        self.assertTrue(params["has_more"])
        self.assertEqual(params["changes"][0]["ts_ms"], T0 + 10_050)

        # Query only the second session's samples via its millisecond window.
        samples = history.query_samples(from_ms=T0 + 10_000, to_ms=T0 + 10_000,
                                        page=1, page_size=1, order="desc")
        self.assertEqual(samples["total"], 1)
        self.assertEqual(samples["raw_total"], 1)
        self.assertEqual(samples["samples"][0]["session_id"], SECOND_SESSION)
        self.assertEqual(samples["samples"][0]["time_ms"], T0 + 10_000)

        # Segments follow the same session overlap filter; page args still apply.
        # The first session spans T0.."now", so both sessions overlap the
        # window; newest-first ordering puts session 2 first.
        segments = history.list_segments(from_ms=T0 + 10_000, to_ms=T0 + 20_000,
                                         page=1, page_size=1)
        self.assertEqual(segments["total"], 2)
        self.assertEqual(len(segments["segments"]), 1)
        self.assertTrue(segments["has_more"])
        self.assertEqual(segments["segments"][0]["session_id"], SECOND_SESSION)

        # Valid ranges do not mask other argument validation.
        with self.assertRaises(HistoryValidationError):
            history.list_sessions(from_ms=T0, to_ms=T0 + 1, page=0)
        with self.assertRaises(HistoryValidationError):
            history.query_events(from_ms=T0, to_ms=T0 + 1, order="sideways")
        with self.assertRaises(HistoryValidationError):
            history.query_params(from_ms=T0, to_ms=T0 + 1, page=0)
        with self.assertRaises(HistoryValidationError):
            history.query_samples(from_ms=T0, to_ms=T0 + 1, max_points=0)
        with self.assertRaises(HistoryValidationError):
            history.list_segments(from_ms=T0, to_ms=T0 + 1, verify="deep")


# -- HTTP mapping -------------------------------------------------------------


class HistoryTimeRangeHttpTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="smartcar-history-round3-http-")
        self.root = Path(self.temp.name)
        self.env = patch.dict(os.environ, {"SMARTCAR_LOGS": "0"})
        self.env.start()
        self.app = create_app(Settings(mode="host", data_dir=self.root / "host"))
        self.client = TestClient(self.app, raise_server_exceptions=False)
        self.client.__enter__()
        self.bench = self.app.state.bench
        self.v1 = make_variable("v1", "speed", "app/main.c", 10)
        seed_history(self.bench.history, SESSION_ID, [self.v1], points("v1", [1, 2, 3]))
        seed_events(self.bench.history, SESSION_ID)

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.bench.history.close()
        self.env.stop()
        self.temp.cleanup()

    def test_inverted_ranges_map_to_422_on_wired_routes(self):
        cases = (
            ("/api/v1/history/sessions?from_ms=20&to_ms=10", "from_ms 不能大于 to_ms"),
            ("/api/v1/history/events?from_ms=20&to_ms=10", "from_ms 不能大于 to_ms"),
            ("/api/v1/history/events?from_us=20&to_us=10", "from_us 不能大于 to_us"),
            ("/api/v1/history/params?from_ms=20&to_ms=10", "from_ms 不能大于 to_ms"),
            ("/api/v1/history/samples?from_ms=20&to_ms=10", "from_ms 不能大于 to_ms"),
            ("/api/v1/history/samples?from_us=20&to_us=10", "from_us 不能大于 to_us"),
            ("/api/v1/history/stats?from_ms=20&to_ms=10", "from_ms 不能大于 to_ms"),
            ("/api/v1/history/stats?from_us=20&to_us=10", "from_us 不能大于 to_us"),
        )
        for path, detail in cases:
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 422, (path, response.text))
                self.assertEqual(response.json().get("detail"), detail)

    def test_equal_intervals_and_zero_bounds_still_return_200(self):
        cases = (
            ("/api/v1/history/sessions?from_ms=0&to_ms=0", 0),
            (f"/api/v1/history/sessions?from_ms={T0}&to_ms={T0}", 1),
            ("/api/v1/history/events?from_ms=0&to_ms=0", 0),
            (f"/api/v1/history/events?from_ms={T0 + 50}&to_ms={T0 + 50}", 2),
            ("/api/v1/history/events?from_us=1000500&to_us=1000500", 2),
            ("/api/v1/history/params?from_ms=0&to_ms=0", 0),
            (f"/api/v1/history/params?from_ms={T0 + 50}&to_ms={T0 + 50}", 1),
            ("/api/v1/history/samples?from_ms=0&to_ms=0", 0),
            (f"/api/v1/history/samples?from_ms={T0}&to_ms={T0 + 1}", 2),
            ("/api/v1/history/samples?from_us=1000000&to_us=1001000", 2),
            ("/api/v1/history/stats?from_ms=0&to_ms=0", 0),
            (f"/api/v1/history/stats?from_ms={T0}&to_ms={T0 + 1}", 2),
        )
        for path, expected in cases:
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200, (path, response.text))
                body = response.json()
                if "/sessions?" in path:
                    self.assertEqual(body["total"], expected)
                elif "/events?" in path:
                    self.assertEqual(body["total"], expected)
                elif "/params?" in path:
                    self.assertEqual(body["total"], expected)
                elif "/samples?" in path:
                    self.assertEqual(body["raw_total"], expected)
                else:
                    self.assertEqual(body["samples"]["count"], expected)


if __name__ == "__main__":
    unittest.main()
