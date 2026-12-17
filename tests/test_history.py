"""P1 recording history regressions: MCAP index, queries, events and recorder."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "gateway") not in sys.path:
    sys.path.insert(0, str(ROOT / "gateway"))

from smartcar_debug.history import History, read_mcap  # noqa: E402
from smartcar_debug.recording import Recorder, Segment  # noqa: E402
from smartcar_debug.store import Store  # noqa: E402


T0 = 1_700_000_000_000
BUILD = "build-1"
DEVICE = "dev-1"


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


class HistoryTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="smartcar-history-")
        self.root = Path(self.temp.name)
        self.store = Store(self.root / "data")
        self.recordings = self.root / "data" / "recordings"
        self.recordings.mkdir(parents=True)
        self.history = History(self.store, self.recordings)

    def tearDown(self):
        self.history.close()
        self.store.db.close()
        self.temp.cleanup()

    # -- synthetic MCAP helpers ---------------------------------------------

    def write_segment(self, session_id, ordinal, variables, points, *,
                      build=BUILD, device=DEVICE, started_at=T0,
                      complete=True, truncate=0):
        fields = {variable.key: variable for variable in variables}
        path = self.recordings / f"{session_id}-{ordinal:04d}.mcap.incomplete"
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

    def start_session(self, session_id, variables, *, build=BUILD, device=DEVICE,
                      started_at=T0, origin="manual"):
        return self.history.start_session(
            session_id, device_id=device, build_id=build,
            index_digest="idx-" + build, started_at=started_at,
            folder=self.recordings, origin=origin,
            variables=[variable_meta(variable) for variable in variables])

    def add_segment(self, session_id, ordinal, variables, points, *, build=BUILD,
                    device=DEVICE, started_at=T0, complete=True, register=True,
                    finish=True, truncate=0):
        path = self.write_segment(session_id, ordinal, variables, points,
                                  build=build, device=device,
                                  started_at=started_at, complete=complete,
                                  truncate=truncate)
        first = min(point[2] for point in points)
        last = max(point[2] for point in points)
        if register:
            self.history.register_segment(
                session_id, ordinal, path.name, started_at=started_at,
                started_us=first, size_bytes=path.stat().st_size,
                samples=len(points))
        if complete and finish:
            self.history.finish_segment(
                session_id, ordinal, size_bytes=path.stat().st_size,
                samples=len(points), ended_us=last, complete=True,
                close_reason="stopped")
        return path

    def seed(self, session_id, points, variables, *, build=BUILD, device=DEVICE,
             started_at=T0, finish=True):
        self.start_session(session_id, variables, build=build, device=device,
                           started_at=started_at)
        path = self.add_segment(session_id, 0, variables, points, build=build,
                                device=device, started_at=started_at)
        if finish:
            self.history.finish_session(session_id, reason="用户停止",
                                        samples=len(points))
        return path

    @staticmethod
    def points(key, values, *, start_us=1_000_000, step=1_000, seq_start=1):
        return [(key, seq_start + index, start_us + index * step, value)
                for index, value in enumerate(values)]


class ReaderAndSessionTests(HistoryTestCase):
    def test_read_mcap_parses_existing_format(self):
        v1 = make_variable("v1", "speed", "app/main.c", 10)
        v2 = make_variable("v2", "yaw", "app/ctrl.c", 20)
        points = self.points("v1", [1, 2, 3]) + self.points("v2", [4, 5, 6])
        path = self.seed("a" * 32, points, [v1, v2])
        parsed = read_mcap(path, keep_samples=True)
        self.assertTrue(parsed["complete"])
        self.assertFalse(parsed["incomplete"])
        self.assertFalse(parsed["corrupt"])
        self.assertEqual(parsed["sample_count"], 6)
        self.assertEqual(parsed["first_us"], 1_000_000)
        self.assertEqual(parsed["last_us"], 1_002_000)
        self.assertEqual(parsed["source"]["recording_session_id"], "a" * 32)
        self.assertEqual(set(parsed["channels"]), {1, 2})
        self.assertEqual(parsed["channels"][1]["key"], "v1")
        self.assertEqual(parsed["channels"][1]["file"], "app/main.c")
        self.assertEqual(parsed["channels"][1]["line"], 10)

    def test_list_segments_complete_incomplete_corrupt_missing(self):
        v1 = make_variable("v1")
        complete_id = "b" * 32
        residual_id = "c" * 32
        corrupt_id = "d" * 32
        missing_id = "e" * 32
        self.seed(complete_id, self.points("v1", [1, 2]), [v1])
        self.start_session(residual_id, [v1])
        self.add_segment(residual_id, 0, [v1], self.points("v1", [3, 4]),
                         complete=False, finish=False)
        corrupt_path = self.seed(corrupt_id, self.points("v1", [5, 6]), [v1])
        corrupt_path.write_bytes(corrupt_path.read_bytes()[:-9])
        self.start_session(missing_id, [v1])
        self.history.register_segment(missing_id, 0, missing_id + "-0000.mcap",
                                      started_at=T0, started_us=1_000_000,
                                      size_bytes=100, samples=2)
        self.history.finish_session(missing_id, reason="丢失", incomplete=True)

        result = self.history.list_segments()
        by_session = {item["session_id"]: item for item in result["segments"]}
        self.assertEqual(by_session[complete_id]["status"], "complete")
        self.assertEqual(by_session[residual_id]["status"], "incomplete")
        self.assertTrue(by_session[residual_id]["incomplete"])
        self.assertFalse(by_session[residual_id]["corrupt"])
        self.assertEqual(by_session[corrupt_id]["status"], "corrupt")
        self.assertTrue(by_session[corrupt_id]["corrupt"])
        self.assertEqual(by_session[missing_id]["status"], "missing")
        self.assertTrue(by_session[missing_id]["missing"])
        self.assertFalse(by_session[missing_id]["exists"])

    def test_unfinished_session_and_residual_samples(self):
        v1 = make_variable("v1")
        session_id = "f" * 32
        self.start_session(session_id, [v1])
        self.add_segment(session_id, 0, [v1], self.points("v1", [1, 2, 3]),
                         complete=False, finish=False)
        session = self.history.get_session(session_id)
        self.assertEqual(session["status"], "recording")
        self.assertTrue(session["active"])
        self.assertTrue(session["unfinished"])
        self.assertTrue(session["incomplete"])
        both = self.history.query_samples(session_id=session_id)
        self.assertEqual(both["raw_total"], 3)
        self.assertTrue(both["incomplete"])
        only_complete = self.history.query_samples(session_id=session_id,
                                                   include_incomplete=False)
        self.assertEqual(only_complete["raw_total"], 0)

    def test_unknown_session_raises_key_error(self):
        with self.assertRaises(KeyError):
            self.history.get_session("0" * 32)
        with self.assertRaises(KeyError):
            self.history.query_samples(session_id="0" * 32)
        with self.assertRaises(KeyError):
            self.history.query_events(session_id="0" * 32)
        with self.assertRaises(KeyError):
            self.history.stats(session_id="0" * 32)

    def test_no_data_queries(self):
        sessions = self.history.list_sessions()
        self.assertEqual(sessions["sessions"], [])
        self.assertEqual(sessions["total"], 0)
        segments = self.history.list_segments()
        self.assertEqual(segments["segments"], [])
        samples = self.history.query_samples()
        self.assertEqual(samples["samples"], [])
        self.assertEqual(samples["total"], 0)
        self.assertEqual(samples["raw_total"], 0)
        self.assertEqual(samples["gaps"], [])
        events = self.history.query_events()
        self.assertEqual(events["events"], [])
        self.assertEqual(events["total"], 0)
        params = self.history.query_params()
        self.assertEqual(params["changes"], [])
        statistics = self.history.stats()
        self.assertEqual(statistics["sessions"]["total"], 0)
        self.assertEqual(statistics["samples"]["count"], 0)
        self.assertEqual(statistics["events"]["total"], 0)

    def test_unindexed_segment_is_discovered_on_disk(self):
        v1 = make_variable("v1")
        session_id = "1" * 32
        self.start_session(session_id, [v1])
        self.add_segment(session_id, 0, [v1], self.points("v1", [7, 8, 9]),
                         register=False, finish=False)
        segment = self.history.list_segments(session_id=session_id)["segments"][0]
        self.assertFalse(segment["indexed"])
        self.assertEqual(segment["status"], "complete")
        self.assertEqual(segment["samples"], 3)
        samples = self.history.query_samples(session_id=session_id)
        self.assertEqual(samples["raw_total"], 3)
        self.assertEqual([item["value"] for item in samples["samples"]], [7, 8, 9])


class SampleQueryTests(HistoryTestCase):
    def test_filters_variable_and_call_site(self):
        v1 = make_variable("v1", "speed", "app/main.c", 10)
        v2 = make_variable("v2", "yaw", "app/ctrl.c", 20)
        points = self.points("v1", [1, 2, 3]) + self.points("v2", [4, 5, 6])
        session_id = "2" * 32
        self.seed(session_id, points, [v1, v2])
        result = self.history.query_samples(session_id=session_id, var_key="v1")
        self.assertEqual(result["raw_total"], 3)
        self.assertTrue(all(item["var_key"] == "v1" for item in result["samples"]))
        self.assertEqual(result["series"][0]["name"], "speed")
        result = self.history.query_samples(session_id=session_id,
                                            call_site="app/ctrl.c:20")
        self.assertEqual(result["raw_total"], 3)
        self.assertTrue(all(item["var_key"] == "v2" for item in result["samples"]))
        result = self.history.query_samples(session_id=session_id, source="main.c")
        self.assertEqual(result["raw_total"], 3)
        result = self.history.query_samples(session_id=session_id, var_key="v1",
                                            call_site="app/ctrl.c:20")
        self.assertEqual(result["raw_total"], 0)
        with self.assertRaises(ValueError):
            self.history.query_samples(session_id=session_id,
                                       from_ms=T0 + 10, to_ms=T0 + 1)

    def test_time_range_in_ms_and_us(self):
        v1 = make_variable("v1")
        session_id = "3" * 32
        self.seed(session_id, self.points("v1", list(range(10))), [v1])
        by_ms = self.history.query_samples(session_id=session_id, var_key="v1",
                                           from_ms=T0 + 2, to_ms=T0 + 4)
        self.assertEqual([item["value"] for item in by_ms["samples"]], [2, 3, 4])
        by_us = self.history.query_samples(session_id=session_id, var_key="v1",
                                           from_us=1_003_000, to_us=1_006_000)
        self.assertEqual([item["value"] for item in by_us["samples"]], [3, 4, 5, 6])
        combined = self.history.query_samples(session_id=session_id, var_key="v1",
                                              from_ms=T0 + 2, to_ms=T0 + 8,
                                              from_us=1_004_000)
        self.assertEqual([item["value"] for item in combined["samples"]], [4, 5, 6, 7, 8])

    def test_pagination_and_order(self):
        v1 = make_variable("v1")
        session_id = "4" * 32
        self.seed(session_id, self.points("v1", list(range(10))), [v1])
        first = self.history.query_samples(session_id=session_id, page=1, page_size=3)
        self.assertEqual(first["total"], 10)
        self.assertEqual(len(first["samples"]), 3)
        self.assertTrue(first["has_more"])
        self.assertEqual([item["value"] for item in first["samples"]], [0, 1, 2])
        last = self.history.query_samples(session_id=session_id, page=4, page_size=3)
        self.assertEqual([item["value"] for item in last["samples"]], [9])
        self.assertFalse(last["has_more"])
        empty = self.history.query_samples(session_id=session_id, page=9, page_size=3)
        self.assertEqual(empty["samples"], [])
        descending = self.history.query_samples(session_id=session_id, page=1,
                                                page_size=2, order="desc")
        self.assertEqual([item["value"] for item in descending["samples"]], [9, 8])

    def test_downsample_max_points_and_real_samples(self):
        v1 = make_variable("v1")
        session_id = "5" * 32
        values = [0] * 100
        values[0] = 1
        values[50] = 1000
        values[75] = -1000
        values[99] = 2
        self.seed(session_id, self.points("v1", values), [v1])
        raw = self.history.query_samples(session_id=session_id, var_key="v1")
        self.assertEqual(raw["raw_total"], 100)
        self.assertFalse(raw["downsampled"])
        self.assertTrue(all(item["downsampled"] is False for item in raw["samples"]))
        for limit in (1, 2, 3, 5, 10, 20):
            result = self.history.query_samples(session_id=session_id, var_key="v1",
                                                max_points=limit)
            self.assertLessEqual(len(result["samples"]), limit)
            self.assertEqual(result["total"], len(result["samples"]))
            self.assertEqual(result["raw_total"], 100)
            self.assertTrue(result["downsampled"])
            self.assertTrue(all(item["downsampled"] for item in result["samples"]))
            if limit >= 2:
                self.assertEqual(result["samples"][0]["value"], 1)
                self.assertEqual(result["samples"][-1]["value"], 2)
            if limit >= 4:
                returned = [item["value"] for item in result["samples"]]
                self.assertIn(1000, returned)
                self.assertIn(-1000, returned)
        with self.assertRaises(ValueError):
            self.history.query_samples(session_id=session_id, max_points=0)

    def test_inferred_sequence_gap(self):
        v1 = make_variable("v1")
        session_id = "6" * 32
        points = [("v1", 1, 1_000_000, 1), ("v1", 2, 1_001_000, 2),
                  ("v1", 3, 1_002_000, 3), ("v1", 10, 1_009_000, 10),
                  ("v1", 11, 1_010_000, 11)]
        self.seed(session_id, points, [v1])
        result = self.history.query_samples(session_id=session_id, var_key="v1")
        self.assertEqual(result["gap_count"], 1)
        self.assertEqual(result["missing_samples"], 6)
        gap = result["gaps"][0]
        self.assertEqual(gap["source"], "inferred")
        self.assertEqual(gap["from_seq"], 4)
        self.assertEqual(gap["to_seq"], 9)
        self.assertEqual(gap["missing"], 6)

    def test_recorded_gap_deduplicates_inferred_gap(self):
        v1 = make_variable("v1")
        session_id = "7" * 32
        points = [("v1", 1, 1_000_000, 1), ("v1", 2, 1_001_000, 2),
                  ("v1", 3, 1_002_000, 3), ("v1", 10, 1_009_000, 10)]
        self.seed(session_id, points, [v1])
        self.history.record_gap(session_id, "queue_full", var_key="v1", missing=6,
                                from_seq=4, to_seq=9, from_us=1_002_000,
                                to_us=1_009_000, source_us=1_009_000)
        result = self.history.query_samples(session_id=session_id, var_key="v1")
        self.assertEqual(len(result["gaps"]), 1)
        self.assertEqual(result["gaps"][0]["source"], "event")
        self.assertEqual(result["gaps"][0]["reason"], "queue_full")
        self.assertEqual(result["missing_samples"], 6)

    def test_session_listing_filters_and_pagination(self):
        v1 = make_variable("v1")
        self.seed("8" * 32, self.points("v1", [1]), [v1], device="dev-1",
                  build="build-1", started_at=T0)
        self.seed("9" * 32, self.points("v1", [2]), [v1], device="dev-1",
                  build="build-2", started_at=T0 + 1_000)
        self.seed("a" * 32, self.points("v1", [3]), [v1], device="dev-2",
                  build="build-1", started_at=T0 + 2_000)
        result = self.history.list_sessions(device_id="dev-1")
        self.assertEqual(result["total"], 2)
        self.assertTrue(all(item["device_id"] == "dev-1" for item in result["sessions"]))
        result = self.history.list_sessions(build_id="build-1")
        self.assertEqual(result["total"], 2)
        result = self.history.list_sessions(to_ms=T0 + 1_500)
        self.assertEqual(result["total"], 2)
        page = self.history.list_sessions(page=1, page_size=1, order="asc")
        self.assertEqual(len(page["sessions"]), 1)
        self.assertEqual(page["sessions"][0]["started_at"], T0)
        self.assertTrue(page["has_more"])
        result = self.history.list_sessions(incomplete=True)
        self.assertEqual(result["total"], 0)


class EventTests(HistoryTestCase):
    def setUp(self):
        super().setUp()
        self.v1 = make_variable("v1", "speed", "app/main.c", 10)
        self.v2 = make_variable("v2", "yaw", "app/ctrl.c", 20)
        self.session_id = "b" * 32
        self.start_session(self.session_id, [self.v1, self.v2])
        self.store.put("logs/index/" + BUILD, {"sites": [
            dict(id=1, source="app/main.c", line=42, file_key=777, format="speed=%u"),
            dict(id=2, source="app/ctrl.c", line=9, file_key=888, format="yaw=%d"),
        ]})

    def test_log_events_callsite_pagination_and_dedupe(self):
        records = [dict(boot_id="boot-1", revision=1, sequence=index + 1,
                        source_us=1_000_000 + index, site=777 if index % 2 else 888,
                        text=f"value={index}", truncated=False)
                   for index in range(6)]
        self.history.record_logs(self.session_id, records)
        result = self.history.query_events(session_id=self.session_id, kind="log")
        self.assertEqual(result["total"], 6)
        with_site = self.history.query_events(session_id=self.session_id,
                                              call_site="app/main.c:42")
        self.assertEqual(with_site["total"], 3)
        self.assertEqual(with_site["events"][0]["file_key"], 777)
        searched = self.history.query_events(session_id=self.session_id,
                                             text_contains="value=1")
        self.assertEqual(searched["total"], 1)
        page = self.history.query_events(session_id=self.session_id, page=1,
                                         page_size=2)
        self.assertEqual(len(page["events"]), 2)
        self.assertTrue(page["has_more"])
        last = self.history.query_events(session_id=self.session_id, page=3,
                                         page_size=2)
        self.assertEqual(len(last["events"]), 2)
        # Identical LOG frames must not be inserted twice.
        self.history.record_logs(self.session_id, records[:1])
        self.assertEqual(self.history.query_events(session_id=self.session_id,
                                                   kind="log")["total"], 6)

    def test_param_events_and_query_params(self):
        event = self.history.record_param(
            self.session_id, "v1", name="speed", before=10, requested=20,
            readback=20, result="verified", request_id="req-1", actor="local")
        self.assertEqual(event["kind"], "param")
        self.assertEqual(event["data"]["before"], 10)
        duplicate = self.history.record_param(
            self.session_id, "v1", name="speed", before=10, requested=20,
            readback=20, result="verified", request_id="req-1", actor="local")
        self.assertEqual(duplicate["event_id"], event["event_id"])
        self.assertEqual(self.history.query_params(session_id=self.session_id)["total"], 1)
        changes = self.history.query_params(session_id=self.session_id)["changes"]
        self.assertEqual(changes[0]["before"], 10)
        self.assertEqual(changes[0]["requested"], 20)
        self.assertEqual(changes[0]["readback"], 20)
        self.assertEqual(changes[0]["result"], "verified")
        self.assertEqual(self.history.query_params(session_id=self.session_id,
                                                   result="failed")["total"], 0)
        events = self.history.query_events(session_id=self.session_id, kind="param")
        self.assertEqual(events["total"], 1)
        self.assertEqual(events["events"][0]["data"]["requested"], 20)

    def test_session_start_and_stop_events(self):
        self.history.finish_session(self.session_id, reason="用户停止", samples=0)
        session = self.history.get_session(self.session_id)
        self.assertEqual(session["status"], "completed")
        self.assertFalse(session["incomplete"])
        events = self.history.query_events(session_id=self.session_id,
                                           kinds=["session_start", "session_stop"],
                                           order="asc")
        self.assertEqual([item["kind"] for item in events["events"]],
                         ["session_start", "session_stop"])
        self.assertEqual(events["events"][-1]["text"], "用户停止")
        self.assertEqual(events["events"][-1]["data"]["reason"], "用户停止")
        self.assertEqual(session["events"], 2)

    def test_gap_event_query(self):
        self.history.record_gap(self.session_id, "device_disconnected",
                                var_key="v1", missing=4, from_seq=10, to_seq=13,
                                from_us=1_000_000, to_us=1_003_000)
        result = self.history.query_events(session_id=self.session_id, kind="gap")
        self.assertEqual(result["total"], 1)
        event = result["events"][0]
        self.assertEqual(event["var_key"], "v1")
        self.assertEqual(event["data"]["reason"], "device_disconnected")
        self.assertEqual(event["data"]["missing"], 4)
        by_var = self.history.query_events(session_id=self.session_id, var_key="v1")
        self.assertEqual(by_var["total"], 1)


class StatsTests(HistoryTestCase):
    def test_stats_aggregate(self):
        v1 = make_variable("v1", "speed", "app/main.c", 10)
        v2 = make_variable("v2", "yaw", "app/ctrl.c", 20)
        session_id = "c" * 32
        points = self.points("v1", [10, 20, 30, 40]) + self.points("v2", [1, 2, 3, 4])
        self.seed(session_id, points, [v1, v2])
        self.history.record_gap(session_id, "queue_full", var_key="v1", missing=3,
                                from_seq=5, to_seq=7, from_us=1_004_000,
                                to_us=1_006_000)
        self.history.record_log(session_id, boot_id="boot", revision=1, sequence=1,
                                source_us=1_000_000, site=999, text="hello")
        self.history.record_param(session_id, "v1", before=10, requested=20,
                                  readback=20, result="verified", request_id="r")
        statistics = self.history.stats(session_id=session_id)
        self.assertEqual(statistics["sessions"]["total"], 1)
        self.assertEqual(statistics["segments"]["total"], 1)
        self.assertEqual(statistics["segments"]["complete"], 1)
        self.assertEqual(statistics["samples"]["count"], 8)
        self.assertEqual(statistics["samples"]["recorded"], 8)
        self.assertEqual(statistics["gaps"]["count"], 1)
        self.assertEqual(statistics["gaps"]["missing_samples"], 3)
        self.assertEqual(statistics["params"]["total"], 1)
        self.assertEqual(statistics["events"]["by_kind"].get("log"), 1)
        self.assertEqual(statistics["events"]["by_kind"].get("param"), 1)
        self.assertEqual(statistics["variables"]["v1"]["min"], 10)
        self.assertEqual(statistics["variables"]["v1"]["max"], 40)
        self.assertEqual(statistics["variables"]["v1"]["mean"], 25)
        self.assertEqual(statistics["variables"]["v1"]["gap_count"], 1)
        self.assertEqual(statistics["variables"]["v2"]["mean"], 2.5)
        self.assertEqual(statistics["range"]["first_us"], 1_000_000)


# -- Recorder integration -----------------------------------------------------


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


class RecorderIntegrationTests(HistoryTestCase):
    def make_recorder(self, **kwargs):
        return Recorder(self.recordings, 0, 1 << 30, 60, 1 << 28,
                        history=self.history, **kwargs)

    def test_recorder_indexes_session_segments_samples_and_events(self):
        v1 = make_variable("v1", "speed", "app/main.c", 10)
        v2 = make_variable("v2", "yaw", "app/ctrl.c", 20)
        device = FakeDevice()
        self.store.put("logs/index/" + BUILD, {"sites": [
            dict(id=1, source="app/main.c", line=42, file_key=777, format="speed=%u")]})
        recorder = self.make_recorder()
        recorder.start(device, {"v1": (v1, 1000), "v2": (v2, 1000)})
        try:
            for batch in range(4):
                samples = []
                for index in range(5):
                    sequence = batch * 5 + index + 1
                    micros = 1_000_000 + sequence * 1000
                    samples.append(("v1", sequence, micros, sequence * 10))
                    samples.append(("v2", sequence, micros, sequence * 20))
                recorder.feed(samples, 1)
                time.sleep(0.02)
            time.sleep(0.2)
            self.assertTrue(recorder.record_log(device, dict(
                boot_id="boot-1", revision=1, sequence=1, source_us=1_010_000,
                site=777, truncated=False, text="speed=10")))
            self.assertIsNotNone(recorder.record_param(
                device, "v1", before=10, requested=20, readback=20,
                result="verified", request_id="req-1", actor="local"))
            self.assertIsNotNone(recorder.record_gap("device_stall", missing=2))
        finally:
            recorder.stop("用户停止")
            recorder.thread.join(5)
        self.assertFalse(recorder.thread.is_alive())
        state = recorder.state()
        self.assertEqual(state["samples"], 40)
        self.assertEqual(state["dropped"], 0)
        self.assertEqual(state["reason"], "用户停止")
        self.assertTrue(state["indexed"])
        self.assertEqual(state["history_error"], "")
        sessions = self.history.list_sessions()
        self.assertEqual(sessions["total"], 1)
        session = sessions["sessions"][0]
        self.assertEqual(session["status"], "completed")
        self.assertFalse(session["incomplete"])
        self.assertEqual(session["samples"], 40)
        self.assertEqual(session["segment_count"], 1)
        self.assertEqual(len(self.history.list_segments(
            session_id=session["session_id"])["segments"]), 1)
        segment = self.history.list_segments(session_id=session["session_id"])["segments"][0]
        self.assertEqual(segment["status"], "complete")
        self.assertEqual(segment["samples"], 40)
        v1_samples = self.history.query_samples(session_id=session["session_id"],
                                                var_key="v1")
        self.assertEqual(v1_samples["raw_total"], 20)
        event_kinds = {item["kind"] for item in self.history.query_events(
            session_id=session["session_id"])["events"]}
        self.assertTrue({"session_start", "session_stop", "log", "param",
                         "gap"} <= event_kinds)
        self.assertEqual(self.history.query_params(session_id=session["session_id"])["total"], 1)

    def test_recorder_quota_stop_reason_and_clean_segment(self):
        v1 = make_variable("v1")
        device = FakeDevice()
        recorder = Recorder(self.recordings, 0, 250, 60, 1 << 28, history=self.history)
        recorder.start(device, {"v1": (v1, 1000)})
        recorder.feed([("v1", index + 1, 1_000_000 + index * 1000, index)
                       for index in range(10)], 1)
        recorder.thread.join(5)
        self.assertFalse(recorder.thread.is_alive())
        self.assertEqual(recorder.state()["reason"], "已达到录制总配额")
        session = self.history.list_sessions()["sessions"][0]
        self.assertEqual(session["reason"], "已达到录制总配额")
        self.assertEqual(session["status"], "completed")
        segment = self.history.list_segments(session_id=session["session_id"])["segments"][0]
        self.assertEqual(segment["status"], "complete")
        self.assertGreaterEqual(segment["samples"], 1)
        self.assertLess(segment["samples"], 10)

    def test_recorder_without_history_keeps_mcap_compatibility(self):
        v1 = make_variable("v1")
        device = FakeDevice()
        recorder = Recorder(self.recordings, 0, 1 << 30, 60, 1 << 28)
        recorder.start(device, {"v1": (v1, 1000)})
        recorder.feed([("v1", 1, 1_000_000, 11), ("v1", 2, 1_001_000, 12)], 1)
        recorder.stop("用户停止")
        recorder.thread.join(5)
        self.assertFalse(recorder.state()["indexed"])
        files = recorder.file_list()
        self.assertEqual(len(files), 1)
        self.assertTrue(files[0]["complete"])
        parsed = read_mcap(self.recordings / files[0]["name"], keep_samples=True)
        self.assertTrue(parsed["complete"])
        self.assertEqual(parsed["sample_count"], 2)

    def test_recorder_rejects_low_disk(self):
        recorder = Recorder(self.recordings, 10 ** 18, 1 << 30, 60, 1 << 28,
                            history=self.history)
        with self.assertRaises(ValueError):
            recorder.start(FakeDevice(), {"v1": (make_variable("v1"), 1000)})

    def test_record_log_before_start_or_after_stop_is_ignored(self):
        v1 = make_variable("v1")
        device = FakeDevice()
        recorder = self.make_recorder()
        self.assertFalse(recorder.record_log(device, dict(source_us=1, text="x")))
        recorder.start(device, {"v1": (v1, 1000)})
        recorder.feed([("v1", 1, 1_000_000, 1)], 1)
        time.sleep(0.1)
        recorder.stop("用户停止")
        recorder.thread.join(5)
        self.assertFalse(recorder.record_log(device, dict(source_us=2, text="y")))
        self.assertEqual(self.history.query_events(kind="log")["total"], 0)


if __name__ == "__main__":
    unittest.main()
