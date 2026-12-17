"""Second-round audit regressions for History HTTP mapping, gaps, anchors, quota and remote proxying.

All tests use temporary directories/SQLite and synthetic MCAP segments.  The
remote proxy test runs two real FastAPI apps (Host + Edge) in-process through
an ``httpx.MockTransport`` that forwards the exact HTTP request to the Edge
``TestClient``; no serial port, board or network socket is touched.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from types import SimpleNamespace
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "gateway") not in sys.path:
    sys.path.insert(0, str(ROOT / "gateway"))

from fastapi.testclient import TestClient  # noqa: E402
import httpx  # noqa: E402

from smartcar_debug.app import create_app, history_forward_params  # noqa: E402
from smartcar_debug.history import History  # noqa: E402
from smartcar_debug.recording import Recorder, Segment  # noqa: E402
from smartcar_debug.remote import RemoteTransport  # noqa: E402
from smartcar_debug.settings import Settings  # noqa: E402
from smartcar_debug.store import Store  # noqa: E402


T0 = 1_700_000_000_000
BUILD = "build-1"
DEVICE = "dev-1"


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


def write_segment(recordings, session_id, ordinal, variables, points, *,
                  build=BUILD, device=DEVICE, started_at=T0, complete=True,
                  truncate=0):
    """Write a synthetic MCAP segment in the existing recorder format."""

    fields = {variable.key: variable for variable in variables}
    path = Path(recordings) / f"{session_id}-{ordinal:04d}.mcap.incomplete"
    info = dict(device=device, session_id="mcu-session", build_id=build,
                index="idx-" + build, epoch="MCU monotonic time in nanoseconds",
                recording_session_id=session_id, started_at_ms=started_at,
                segment_started_at_ms=started_at)
    segment = Segment(path, fields, info)
    for key, sequence, micros, value in points:
        segment.sample(key, sequence, micros, value, 1)
    final = segment.close(complete)
    if truncate:
        data = final.read_bytes()
        final.write_bytes(data[:-truncate])
    return final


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
    path = write_segment(recordings, session_id, 0, variables, samples,
                         build=build, device=device, started_at=started_at)
    history.register_segment(
        session_id, 0, path.name, started_at=started_at,
        started_us=min(point[2] for point in samples),
        size_bytes=path.stat().st_size, samples=len(samples))
    history.finish_segment(
        session_id, 0, size_bytes=path.stat().st_size, samples=len(samples),
        ended_us=max(point[2] for point in samples), complete=True,
        close_reason="stopped")
    if finish:
        history.finish_session(session_id, reason="用户停止", samples=len(samples))
    return path


class AuditHistoryBase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="smartcar-history-audit-")
        self.root = Path(self.temp.name)
        self.store = Store(self.root / "data")
        self.recordings = self.root / "data" / "recordings"
        self.recordings.mkdir(parents=True)
        self.history = History(self.store, self.recordings)

    def tearDown(self):
        self.history.close()
        self.store.db.close()
        self.temp.cleanup()


class FakeBackend:
    def __init__(self):
        self.session = "mcu-session"
        self.build_id = BUILD
        self.boot_id = "boot-1"
        self.online = True


class FakeDevice:
    def __init__(self, key=DEVICE, name="Demo"):
        self.key, self.name = key, name
        self.backend = FakeBackend()
        self.index = {"digest": "idx-" + BUILD}


# -- gap de-duplication -------------------------------------------------------


class GapMergeAuditTests(AuditHistoryBase):
    def test_adjacent_recorded_gaps_and_inferred_gap_count_once(self):
        v1 = make_variable("v1")
        session_id = "a" * 32
        sample_points = [("v1", 1, 1_000_000, 1), ("v1", 2, 1_001_000, 2),
                         ("v1", 3, 1_002_000, 3), ("v1", 10, 1_009_000, 10)]
        seed_history(self.history, session_id, [v1], sample_points)
        # Two adjacent recorded ranges (4-6, 7-9); MCAP inference also reports
        # the whole 4-9 range.  The union is six samples, not 12 or 18.
        self.history.record_gap(session_id, "queue_full", var_key="v1",
                                missing=3, from_seq=4, to_seq=6)
        self.history.record_gap(session_id, "queue_full", var_key="v1",
                                missing=3, from_seq=7, to_seq=9)
        result = self.history.query_samples(session_id=session_id, var_key="v1")
        self.assertEqual(result["gap_count"], 1)
        self.assertEqual(result["missing_samples"], 6)
        self.assertEqual(len(result["gaps"]), 1)
        gap = result["gaps"][0]
        self.assertEqual((gap["from_seq"], gap["to_seq"], gap["missing"]),
                         (4, 9, 6))
        self.assertEqual(gap["source"], "event")
        self.assertEqual(gap["reason"], "queue_full")
        self.assertEqual(gap["reasons"], ["queue_full"])
        self.assertEqual(len(gap["event_ids"]), 2)
        self.assertEqual(gap["event_id"], gap["event_ids"][0])
        statistics = self.history.stats(session_id=session_id)
        self.assertEqual(statistics["gaps"],
                         {"count": 1, "missing_samples": 6})
        self.assertEqual(statistics["variables"]["v1"]["gap_count"], 1)
        self.assertEqual(statistics["variables"]["v1"]["missing_samples"], 6)

    def test_partially_overlapping_recorded_gap_deduplicates_inferred(self):
        v1 = make_variable("v1")
        session_id = "b" * 32
        sample_points = [("v1", 1, 1_000_000, 1), ("v1", 2, 1_001_000, 2),
                         ("v1", 3, 1_002_000, 3), ("v1", 10, 1_009_000, 10)]
        seed_history(self.history, session_id, [v1], sample_points)
        # Recorded 4-7 overlaps inferred 4-9 and is adjacent to it; union 4-9.
        self.history.record_gap(session_id, "queue_full", var_key="v1",
                                missing=4, from_seq=4, to_seq=7)
        result = self.history.query_samples(session_id=session_id, var_key="v1")
        self.assertEqual(len(result["gaps"]), 1)
        self.assertEqual(result["gap_count"], 1)
        self.assertEqual(result["missing_samples"], 6)
        gap = result["gaps"][0]
        self.assertEqual((gap["from_seq"], gap["to_seq"], gap["missing"]),
                         (4, 9, 6))
        self.assertEqual(gap["source"], "event")

    def test_varless_recorded_gaps_merge_with_single_inferred_variable(self):
        v1 = make_variable("v1")
        session_id = "9" * 32
        sample_points = [("v1", 1, 1_000_000, 1), ("v1", 2, 1_001_000, 2),
                         ("v1", 3, 1_002_000, 3), ("v1", 10, 1_009_000, 10)]
        seed_history(self.history, session_id, [v1], sample_points)
        # Legacy/older callers may record the explicit gap without var_key.
        # With one variable in the session it is attributable to that var and
        # must not be counted twice alongside the inferred gap.
        self.history.record_gap(session_id, "queue_full", missing=3,
                                from_seq=4, to_seq=6)
        self.history.record_gap(session_id, "queue_full", missing=3,
                                from_seq=7, to_seq=9)
        result = self.history.query_samples(session_id=session_id)
        self.assertEqual(result["gap_count"], 1)
        self.assertEqual(result["missing_samples"], 6)
        gap = result["gaps"][0]
        self.assertEqual(gap["var_key"], "v1")
        self.assertEqual(gap["source"], "event")
        self.assertEqual((gap["from_seq"], gap["to_seq"], gap["missing"]),
                         (4, 9, 6))

    def test_32bit_wraparound_ranges_merge_and_count_once(self):
        v1 = make_variable("v1")
        session_id = "c" * 32
        sample_points = [("v1", 0xFFFFFFFC, 1_000_000, 1),
                         ("v1", 0xFFFFFFFD, 1_001_000, 2),
                         ("v1", 0xFFFFFFFE, 1_002_000, 3),
                         ("v1", 2, 1_003_000, 4),
                         ("v1", 3, 1_004_000, 5)]
        seed_history(self.history, session_id, [v1], sample_points)
        # Inferred: 0xFFFFFFFF..1 (3 samples).  Recorded: 0xFFFFFFFE..0 plus
        # 1..1 -> union 0xFFFFFFFE..1 = 4 samples.
        self.history.record_gap(session_id, "queue_full", var_key="v1",
                                missing=3, from_seq=0xFFFFFFFE, to_seq=0)
        self.history.record_gap(session_id, "queue_full", var_key="v1",
                                missing=1, from_seq=1, to_seq=1)
        result = self.history.query_samples(session_id=session_id, var_key="v1")
        self.assertEqual(result["gap_count"], 1)
        self.assertEqual(result["missing_samples"], 4)
        gap = result["gaps"][0]
        self.assertEqual((gap["from_seq"], gap["to_seq"], gap["missing"]),
                         (0xFFFFFFFE, 1, 4))
        self.assertEqual(gap["source"], "event")

    def test_inferred_only_wraparound_gap(self):
        v1 = make_variable("v1")
        session_id = "d" * 32
        sample_points = [("v1", 0xFFFFFFFD, 1_000_000, 1),
                         ("v1", 2, 1_001_000, 2)]
        seed_history(self.history, session_id, [v1], sample_points)
        result = self.history.query_samples(session_id=session_id, var_key="v1")
        self.assertEqual(result["gap_count"], 1)
        self.assertEqual(result["missing_samples"], 4)
        gap = result["gaps"][0]
        self.assertEqual(gap["source"], "inferred")
        self.assertEqual((gap["from_seq"], gap["to_seq"], gap["missing"]),
                         (0xFFFFFFFE, 1, 4))

    def test_inconsistent_event_missing_uses_sequence_range(self):
        v1 = make_variable("v1")
        session_id = "e" * 32
        seed_history(self.history, session_id, [v1],
                     [("v1", 1, 1_000_000, 1), ("v1", 2, 1_001_000, 2)])
        # Deliberately inconsistent payload: the 5..7 range is authoritative.
        self.history.record_gap(session_id, "queue_full", var_key="v1",
                                missing=99, from_seq=5, to_seq=7)
        result = self.history.query_samples(session_id=session_id, var_key="v1")
        self.assertEqual(result["gap_count"], 1)
        self.assertEqual(result["missing_samples"], 3)
        self.assertEqual(result["gaps"][0]["missing"], 3)

    def test_gap_without_sequence_range_is_kept_and_counted(self):
        v1 = make_variable("v1")
        session_id = "f" * 32
        seed_history(self.history, session_id, [v1],
                     [("v1", 1, 1_000_000, 1), ("v1", 2, 1_001_000, 2)])
        self.history.record_gap(session_id, "device_stall", missing=2)
        result = self.history.query_samples(session_id=session_id)
        self.assertEqual(result["gap_count"], 1)
        self.assertEqual(result["missing_samples"], 2)
        gap = result["gaps"][0]
        self.assertEqual(gap["reason"], "device_stall")
        self.assertIsNone(gap["from_seq"])
        self.assertEqual(gap["missing"], 2)


# -- unregistered MCAP anchor -------------------------------------------------


class AnchorStabilityAuditTests(AuditHistoryBase):
    def test_unregistered_segment_anchor_does_not_drift_with_filters(self):
        v1 = make_variable("v1", "speed", "app/main.c", 10)
        v2 = make_variable("v2", "yaw", "app/ctrl.c", 20)
        session_id = "1" * 32
        sample_points = []
        for index in range(11):
            micros = 1_000_000 + index * 1_000
            sample_points.append(("v1", index + 1, micros, index))
            sample_points.append(("v2", index + 1, micros, index * 2))
        self.history.start_session(
            session_id, device_id=DEVICE, build_id=BUILD,
            index_digest="idx-" + BUILD, started_at=T0,
            folder=self.recordings, variables=[variable_meta(v1), variable_meta(v2)])
        # Deliberately do NOT register the segment: the session has no
        # source_anchor_us/epoch_anchor_ms row.
        path = write_segment(self.recordings, session_id, 0, [v1, v2],
                             sample_points, started_at=T0)
        segment = self.history.list_segments(session_id=session_id)["segments"][0]
        self.assertFalse(segment["indexed"])
        self.assertEqual(segment["status"], "complete")

        queries = [
            self.history.query_samples(session_id=session_id, order="asc"),
            self.history.query_samples(session_id=session_id, var_key="v1",
                                       from_us=1_005_000, to_us=1_010_000),
            self.history.query_samples(session_id=session_id, var_key="v2",
                                       from_us=1_010_000),
            self.history.query_samples(session_id=session_id, order="asc",
                                       from_ms=T0 + 5, to_ms=T0 + 10),
            self.history.query_samples(session_id=session_id, order="asc",
                                       call_site="app/ctrl.c:20"),
        ]
        observed = {}
        for result in queries:
            self.assertTrue(result["time_estimated"])
            for sample in result["samples"]:
                self.assertTrue(sample["time_estimated"])
                marker = (sample["var_key"], sample["seq"])
                self.assertEqual(sample["time_ms"], T0 + (sample["seq"] - 1))
                if marker in observed:
                    self.assertEqual(observed[marker], sample["time_ms"])
                observed[marker] = sample["time_ms"]
        # The filtered queries returned samples whose absolute time matches
        # the unfiltered query for the same underlying records.
        self.assertEqual(observed[("v1", 11)], T0 + 10)
        self.assertEqual(observed[("v1", 6)], T0 + 5)
        self.assertEqual(observed[("v2", 11)], T0 + 10)
        statistics = self.history.stats(session_id=session_id)
        self.assertTrue(statistics["time_estimated"])
        self.assertEqual(statistics["variables"]["v1"]["first_ms"], T0)
        self.assertEqual(statistics["variables"]["v1"]["last_ms"], T0 + 10)
        self.assertEqual(path.name, f"{session_id}-0000.mcap")

    def test_registered_anchor_is_not_marked_estimated(self):
        v1 = make_variable("v1")
        session_id = "2" * 32
        seed_history(self.history, session_id, [v1],
                     points("v1", [10, 20, 30]))
        result = self.history.query_samples(session_id=session_id, var_key="v1")
        self.assertFalse(result["time_estimated"])
        self.assertTrue(all(item["time_estimated"] is False
                            for item in result["samples"]))
        self.assertEqual([item["time_ms"] for item in result["samples"]],
                         [T0, T0 + 1, T0 + 2])


# -- HTTP error mapping -------------------------------------------------------


class HistoryHttpAuditTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="smartcar-history-http-")
        self.root = Path(self.temp.name)
        self.data = self.root / "host"
        self.env = patch.dict(os.environ, {"SMARTCAR_LOGS": "0"})
        self.env.start()
        self.app = create_app(Settings(mode="host", data_dir=self.data))
        self.client = TestClient(self.app, raise_server_exceptions=False)
        self.client.__enter__()
        self.bench = self.app.state.bench
        self.recordings = Path(self.bench.history.recordings_dir)
        self.recordings.mkdir(parents=True, exist_ok=True)
        self.v1 = make_variable("v1", "speed", "app/main.c", 10)
        self.session_id = "3" * 32
        seed_history(self.bench.history, self.session_id, [self.v1],
                     points("v1", [1, 2, 3]))

    def tearDown(self):
        self.client.__exit__(None, None, None)
        # The app lifespan only closes the connection owned by its portal
        # thread; close the test thread's companion connection before removing
        # the temporary SQLite directory on Windows.
        self.bench.history.close()
        self.env.stop()
        self.temp.cleanup()

    def test_error_status_mapping(self):
        # unknown session -> 404
        for path in (
                f"/api/v1/history/sessions/{'0' * 32}",
                f"/api/v1/history/sessions?session_id={'0' * 32}",
                f"/api/v1/history/segments?session_id={'0' * 32}",
                f"/api/v1/history/samples?session_id={'0' * 32}",
                f"/api/v1/history/events?session_id={'0' * 32}",
                f"/api/v1/history/params?session_id={'0' * 32}",
                f"/api/v1/history/stats?session_id={'0' * 32}"):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 404, (path, response.text))

        # invalid query values -> 422
        for path in (
                "/api/v1/history/sessions?page=0",
                "/api/v1/history/sessions?page_size=0",
                "/api/v1/history/sessions?order=sideways",
                "/api/v1/history/segments?verify=deep",
                "/api/v1/history/sessions?from_ms=20&to_ms=10",
                "/api/v1/history/events?from_ms=20&to_ms=10",
                "/api/v1/history/events?from_us=20&to_us=10",
                "/api/v1/history/params?from_ms=20&to_ms=10",
                "/api/v1/history/samples?max_points=0",
                "/api/v1/history/samples?from_us=20&to_us=10",
                "/api/v1/history/samples?from_ms=20&to_ms=10",
                "/api/v1/history/samples?page=0",
                "/api/v1/history/samples?max_points=no",
                "/api/v1/history/events?page=0",
                "/api/v1/history/params?page=0",
                "/api/v1/history/stats?from_us=20&to_us=10"):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 422, (path, response.text))

        # valid requests still work and return the session
        response = self.client.get("/api/v1/history/sessions")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["total"], 1)
        response = self.client.get(f"/api/v1/history/sessions/{self.session_id}")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["session_id"], self.session_id)
        response = self.client.get("/api/v1/history/samples",
                                   params={"session_id": self.session_id,
                                           "var_key": "v1"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["raw_total"], 3)

    def test_internal_errors_are_500_not_disguised_as_422(self):
        # RuntimeError / sqlite-like failures and unexpected plain ValueError
        # from inside History are internal faults and must surface as 500.
        failures = [
            ("list_sessions", "/api/v1/history/sessions", RuntimeError("boom")),
            ("query_samples", "/api/v1/history/samples", ValueError("internal bug")),
            ("query_events", "/api/v1/history/events", OSError("disk gone")),
        ]
        for method, path, error in failures:
            with patch.object(self.bench.history, method, side_effect=error):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 500, (method, response.text))
                self.assertNotIn("internal bug", response.text)
        # Mapping is restored when the fault goes away.
        self.assertEqual(self.client.get("/api/v1/history/sessions").status_code, 200)


# -- remote proxy serialization / status preservation -------------------------


class HistoryRemoteProxyAuditTests(unittest.TestCase):
    def test_forward_params_turns_lists_back_into_comma_strings(self):
        forwarded = history_forward_params({
            "device_id": "local-alias", "var_keys": ["one", "two"],
            "kinds": ["log", "param"], "page": 1, "from_ms": None,
            "include_incomplete": False, "order": "asc",
        })
        self.assertEqual(forwarded, {
            "var_keys": "one,two", "kinds": "log,param", "page": 1,
            "include_incomplete": False, "order": "asc"})
        self.assertEqual(history_forward_params({"var_keys": [], "kinds": []}), {})

    def test_host_proxy_preserves_edge_csv_filters_and_status_codes(self):
        temp = tempfile.TemporaryDirectory(prefix="smartcar-history-remote-")
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        edge_data, host_data = root / "edge", root / "host"
        env = patch.dict(os.environ, {"SMARTCAR_LOGS": "0"})
        env.start()
        self.addCleanup(env.stop)

        edge_app = create_app(Settings(mode="edge", data_dir=edge_data,
                                       edge_id="edge-test"))
        host_app = create_app(Settings(mode="host", data_dir=host_data))
        v1 = make_variable("v1", "speed", "app/main.c", 10)
        v2 = make_variable("v2", "yaw", "app/ctrl.c", 20)
        edge_session = "4" * 32
        edge_device = "edge-device-1"
        sample_points = (points("v1", [1, 2, 3]) + points("v2", [4, 5, 6]))
        seen = []

        with TestClient(edge_app, raise_server_exceptions=False) as edge_client:
            edge_bench = edge_app.state.bench
            edge_recordings = Path(edge_bench.history.recordings_dir)
            edge_recordings.mkdir(parents=True, exist_ok=True)
            seed_history(edge_bench.history, edge_session, [v1, v2],
                         sample_points, device=edge_device)
            edge_bench.history.record_log(
                edge_session, boot_id="boot-1", revision=1, sequence=1,
                source_us=1_000_000, site=777, text="speed=1")
            edge_bench.history.record_param(
                edge_session, "v1", before=1, requested=2, readback=2,
                result="verified", request_id="req-1")

            def forward(request):
                seen.append((request.method, request.url.path,
                             list(request.url.params.multi_items())))
                prefix = "/api/v1/"
                self.assertTrue(request.url.path.startswith(prefix))
                route = prefix + request.url.path[len(prefix):]
                response = edge_client.request(
                    request.method, route,
                    params=list(request.url.params.multi_items()))
                return httpx.Response(
                    response.status_code, content=response.content,
                    headers={"content-type": response.headers.get(
                        "content-type", "application/json")})

            backend = RemoteTransport("http://edge.test", "远端车",
                                      "edge-test", "", "")
            original_http = backend.http
            backend.http = httpx.AsyncClient(
                transport=httpx.MockTransport(forward),
                base_url="http://edge.test/api/v1/")
            backend.remote = {"device_id": edge_device}
            host_bench = None
            try:
                with TestClient(host_app, raise_server_exceptions=False) as host_client:
                    host_bench = host_app.state.bench
                    host_bench.add_device("edge-key", "远端车", backend)
                    base = {"device_id": "edge-key"}

                    # var_keys must arrive at Edge as one comma-separated value,
                    # not as repeated query keys that Edge would truncate to
                    # the last variable.
                    response = host_client.get(
                        "/api/v1/history/samples",
                        params=dict(base, var_keys="v1,v2", order="asc"))
                    self.assertEqual(response.status_code, 200, response.text)
                    body = response.json()
                    self.assertEqual({item["var_key"] for item in body["samples"]},
                                     {"v1", "v2"})
                    self.assertEqual(body["raw_total"], 6)
                    self.assertEqual(body["series"][0]["var_key"], "v1")
                    self.assertEqual(body["series"][1]["var_key"], "v2")
                    request = [item for item in seen
                               if item[1].endswith("/history/samples")][-1]
                    self.assertEqual(
                        [value for key, value in request[2] if key == "var_keys"],
                        ["v1,v2"])

                    # kinds has the same comma-list problem and must be joined.
                    response = host_client.get(
                        "/api/v1/history/events",
                        params=dict(base, kinds="log,param", order="asc"))
                    self.assertEqual(response.status_code, 200, response.text)
                    kinds = {item["kind"] for item in response.json()["events"]}
                    self.assertEqual(kinds, {"log", "param"})
                    request = [item for item in seen
                               if item[1].endswith("/history/events")][-1]
                    self.assertEqual(
                        [value for key, value in request[2] if key == "kinds"],
                        ["log,param"])

                    # stats var_keys list round-trips too.
                    response = host_client.get(
                        "/api/v1/history/stats",
                        params=dict(base, var_keys="v1,v2"))
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertEqual(set(response.json()["variables"]),
                                     {"v1", "v2"})

                    # Edge 404 must stay 404 (previously it became 409).
                    response = host_client.get(
                        f"/api/v1/history/sessions/{'0' * 32}", params=base)
                    self.assertEqual(response.status_code, 404, response.text)
                    self.assertIn("找不到录制会话", response.json()["detail"])

                    # Edge 422 must stay 422 (not 409 and not swallowed).
                    response = host_client.get(
                        "/api/v1/history/samples",
                        params=dict(base, max_points=0))
                    self.assertEqual(response.status_code, 422, response.text)
                    self.assertIn("max_points", response.json()["detail"])
                    response = host_client.get(
                        "/api/v1/history/sessions", params=dict(base, page=0))
                    self.assertEqual(response.status_code, 422, response.text)

                    # Edge 500 is preserved as a server error, never as 409/422.
                    with patch.object(edge_bench.history, "list_sessions",
                                      side_effect=RuntimeError("edge failed")):
                        response = host_client.get("/api/v1/history/sessions",
                                                   params=base)
                    self.assertEqual(response.status_code, 500, response.text)
                    self.assertNotIn("edge failed", response.text)
            finally:
                # RemoteTransport.close() (run by the Host lifespan shutdown)
                # closes the replacement http client; close the unused original.
                try:
                    asyncio.run(original_http.aclose())
                except RuntimeError:
                    pass
                # Close the test thread's companion SQLite connections so the
                # temporary directories can be removed on Windows.
                edge_bench.history.close()
                if host_bench is not None:
                    host_bench.history.close()


# -- soft quota accounting ----------------------------------------------------


class QuotaAuditTests(AuditHistoryBase):
    def make_recorder(self, quota, **kwargs):
        return Recorder(self.recordings, 0, quota, 60, 1 << 28,
                        history=self.history, **kwargs)

    def test_quota_stop_counts_remaining_batch_as_dropped_and_gap(self):
        v1 = make_variable("v1")
        recorder = self.make_recorder(250)
        recorder.start(FakeDevice(), {"v1": (v1, 1000)})
        recorder.feed([("v1", index + 1, 1_000_000 + index * 1000, index)
                       for index in range(10)], 1)
        recorder.thread.join(5)
        self.assertFalse(recorder.thread.is_alive())
        state = recorder.state()
        self.assertEqual(state["reason"], "已达到录制总配额")
        self.assertEqual(state["quota_mode"], "soft")
        self.assertGreater(state["quota_structure_reserve_bytes"], 0)
        self.assertEqual(state["quota_dropped"], state["dropped"])
        self.assertGreaterEqual(state["samples"], 1)
        self.assertEqual(state["samples"] + state["dropped"], 10)
        self.assertEqual(state["dropped"], 10 - state["samples"])

        session = self.history.list_sessions()["sessions"][0]
        self.assertEqual(session["reason"], "已达到录制总配额")
        self.assertEqual(session["status"], "completed")
        self.assertEqual(session["samples"], state["samples"])
        self.assertEqual(session["dropped"], state["dropped"])
        self.assertEqual(session["meta"]["quota_mode"], "soft")
        self.assertGreater(session["meta"]["quota_structure_reserve_bytes"], 0)
        segment = self.history.list_segments(session_id=session["session_id"])["segments"][0]
        self.assertEqual(segment["status"], "complete")
        self.assertEqual(segment["samples"], state["samples"])

        # Unwritten samples are visible as a quota gap, not silently forgotten.
        result = self.history.query_samples(session_id=session["session_id"])
        self.assertEqual(result["gap_count"], 1)
        self.assertEqual(result["missing_samples"], state["dropped"])
        gap = result["gaps"][0]
        self.assertEqual(gap["reason"], "quota_exhausted")
        self.assertEqual(gap["var_key"], "v1")
        self.assertEqual((gap["from_seq"], gap["to_seq"]),
                         (state["samples"] + 1, 10))

    def test_quota_reserve_keeps_normal_session_within_quota(self):
        v1 = make_variable("v1")
        quota = 3000
        recorder = self.make_recorder(quota)
        recorder.start(FakeDevice(), {"v1": (v1, 1000)})
        recorder.feed([("v1", index + 1, 1_000_000 + index * 1000, index)
                       for index in range(50)], 1)
        recorder.thread.join(5)
        self.assertFalse(recorder.thread.is_alive())
        state = recorder.state()
        self.assertEqual(state["reason"], "已达到录制总配额")
        self.assertGreater(state["dropped"], 0)
        self.assertEqual(state["samples"] + state["dropped"], 50)
        files = self.recordings.glob("*.mcap")
        total_size = sum(path.stat().st_size for path in files)
        self.assertGreater(total_size, 0)
        self.assertLessEqual(total_size, quota)
        session = self.history.list_sessions()["sessions"][0]
        self.assertEqual(session["dropped"], state["dropped"])

    def test_quota_too_small_for_any_segment_still_accounts_all_samples(self):
        v1 = make_variable("v1")
        # total bytes already in the folder >= quota -> no new segment may
        # start; every queued sample is dropped and accounted.
        existing = write_segment(self.recordings, "0" * 32, 0, [v1],
                                 points("v1", [1]))
        self.assertGreaterEqual(existing.stat().st_size, 100)
        recorder = self.make_recorder(100)
        recorder.start(FakeDevice(), {"v1": (v1, 1000)})
        recorder.feed([("v1", index + 1, 1_000_000 + index * 1000, index)
                       for index in range(5)], 1)
        recorder.thread.join(5)
        self.assertFalse(recorder.thread.is_alive())
        state = recorder.state()
        self.assertEqual(state["reason"], "已达到录制总配额")
        self.assertEqual(state["samples"], 0)
        self.assertEqual(state["dropped"], 5)
        self.assertEqual(state["quota_dropped"], 5)
        session = self.history.list_sessions()["sessions"][0]
        self.assertEqual(session["dropped"], 5)
        self.assertEqual(session["samples"], 0)
        self.assertEqual(len(list(self.recordings.glob("*.mcap"))), 1)


if __name__ == "__main__":
    unittest.main()
