"""Tests for ``tools/e2e_host_edge.py`` (pure helpers + in-memory fakes).

No TestClient, Edge HTTPS, UDP socket, serial port or real MCU is touched here:
the recording-cleanup regression tests use only a fake Host client that mutates
an in-memory workspace/recording state, so no real board or network is involved.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tools" / "e2e_host_edge.py"
SPEC = importlib.util.spec_from_file_location("e2e_host_edge_under_test", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
e2e = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(e2e)


def make_sample_payload(keys=("k" * 32, "v" * 32), *, counts=(3, 2)):
    assert len(keys) == len(counts) == 2
    samples = []
    for key, count in zip(keys, counts):
        for index in range(count):
            samples.append({"session_id": "s" * 32, "var_key": key, "value": index,
                            "seq": index, "source_us": 1000 + index * 10})
    series = []
    for key, count in zip(keys, counts):
        series.append({"session_id": "s" * 32, "var_key": key, "name": f"name-{key[:2]}",
                       "type_name": "uint16_t", "count": count, "raw_count": count,
                       "min": 0, "max": count - 1, "mean": (count - 1) / 2,
                       "first_us": 1000, "last_us": 1000 + count * 10,
                       "gap_count": 0, "missing_samples": 0, "downsampled": False})
    samples.sort(key=lambda item: (item["source_us"], item["var_key"]))
    return {"samples": samples, "series": series, "total": sum(counts),
            "raw_total": sum(counts), "page": 1, "page_size": 100, "has_more": False,
            "downsampled": False, "gap_count": 0, "missing_samples": 0,
            "incomplete": False, "corrupt": False}


HOST_KEY = "edge-0123456789abcdef"
MCU_SESSION = "mcu-session-1"
BASELINE_SESSION = "recording-session-baseline"
OUR_SESSION = "recording-session-ours"
OTHER_SESSION = "recording-session-other"
VAR_A = "a" * 32
VAR_B = "b" * 32


class FakeResponse:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload, ensure_ascii=False)

    def json(self):
        return self._payload


def make_record_device(session_id=MCU_SESSION):
    return {"device_id": HOST_KEY, "session_id": session_id, "online": True,
            "transport": "remote", "build_id": "b" * 32, "active_index": "i" * 32,
            "edge_revision": 7, "name": "car-01"}


class FakeRecordHost:
    """In-memory Host double for recording ownership flows (no network/board)."""

    def __init__(self, *, recording=None, session_id=MCU_SESSION):
        self.key = HOST_KEY
        self.selected = HOST_KEY
        self.devices = [make_record_device(session_id)]
        self.recording = dict(recording if recording is not None else {
            "active": False, "device_id": HOST_KEY, "session_id": BASELINE_SESSION,
            "segments": 1, "samples": 10,
        })
        self.posts = []
        self.get_workspace_count = 0
        self.start_handler = None
        self.stop_handler = None

    def active_recording(self, session_id):
        return {"active": True, "device_id": HOST_KEY, "session_id": session_id,
                "segments": 1, "samples": 0, "origin": "manual", "reason": ""}

    def begin_recording(self, session_id=OUR_SESSION):
        self.recording = self.active_recording(session_id)
        return dict(self.recording)

    def end_recording(self, reason="用户停止"):
        previous = self.recording.get("session_id")
        self.recording = {"active": False, "device_id": HOST_KEY,
                          "session_id": previous, "segments": 1, "samples": 5,
                          "origin": "manual", "reason": reason}
        return dict(self.recording)

    def session_detail(self):
        return {"session_id": OUR_SESSION, "status": "completed", "incomplete": False,
                "active": False, "samples": 5, "device_id": HOST_KEY,
                "build_id": "b" * 32, "segment_count": 1,
                "variables": [{"key": VAR_A}, {"key": VAR_B}]}

    def samples_payload(self):
        payload = make_sample_payload((VAR_A, VAR_B), counts=(3, 2))
        for row in payload["samples"]:
            row["session_id"] = OUR_SESSION
        for series in payload["series"]:
            series["session_id"] = OUR_SESSION
        return payload

    def segments_payload(self):
        return {"total": 1, "segments": [{
            "session_id": OUR_SESSION, "ordinal": 1, "name": "segment-000001.mcap",
            "status": "complete", "complete": True, "incomplete": False,
            "corrupt": False, "indexed": True, "size_bytes": 1024,
            "samples": 5, "duration_us": 4000,
        }]}

    def request(self, method, path, params=None, json=None):
        body = dict(json) if isinstance(json, dict) else {}
        if method == "GET" and path == "/api/v1/workspace":
            self.get_workspace_count += 1
            return FakeResponse(200, {
                "type": "snapshot", "selected": self.selected, "revision": 3,
                "recording": dict(self.recording),
                "devices": [dict(item) for item in self.devices],
            })
        if method == "GET" and path == "/api/v1/devices":
            return FakeResponse(200, [dict(item) for item in self.devices])
        if method == "POST" and path == "/api/v1/workspace":
            self.posts.append(body)
            if body.get("action") == "record_start":
                if self.start_handler is not None:
                    return self.start_handler(self, body)
                return FakeResponse(200, self.begin_recording())
            if body.get("action") == "record_stop":
                if self.stop_handler is not None:
                    return self.stop_handler(self, body)
                return FakeResponse(200, self.end_recording())
        if method == "GET" and path == f"/api/v1/history/sessions/{OUR_SESSION}":
            return FakeResponse(200, self.session_detail())
        if method == "GET" and path == "/api/v1/history/sessions":
            return FakeResponse(200, {"sessions": [self.session_detail()], "total": 1})
        if method == "GET" and path == "/api/v1/history/samples":
            return FakeResponse(200, self.samples_payload())
        if method == "GET" and path == "/api/v1/history/segments":
            return FakeResponse(200, self.segments_payload())
        raise AssertionError(f"unexpected Host call: {method} {path}")


class EndpointTests(unittest.TestCase):
    def test_accepts_direct_edge_https_and_canonicalizes(self):
        self.assertEqual(e2e.normalize_edge_endpoint("https://192.168.10.152:8765"),
                         "https://192.168.10.152:8765")
        self.assertEqual(e2e.normalize_edge_endpoint("https://192.168.10.152:8765/"),
                         "https://192.168.10.152:8765")
        self.assertEqual(e2e.normalize_edge_endpoint("https://[fd00::1]:8765/"),
                         "https://[fd00::1]:8765")
        self.assertEqual(e2e.normalize_edge_endpoint("https://edge.example:443"),
                         "https://edge.example:443")

    def test_rejects_plaintext_credentials_paths_and_bad_ports(self):
        bad = [
            "http://192.168.10.152:8765",
            "192.168.10.152:8765",
            "https://user:pass@192.168.10.152:8765",
            "https://192.168.10.152:8765/api/v1",
            "https://192.168.10.152:8765?x=1",
            "https://192.168.10.152:8765#frag",
            "https://192.168.10.152:99999",
            "https://192.168.10.152:0",
            "",
            "   ",
        ]
        for value in bad:
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    e2e.normalize_edge_endpoint(value)


class RecordDurationTests(unittest.TestCase):
    def test_default_zero_is_read_only(self):
        self.assertEqual(e2e.validate_record_seconds(0), 0.0)
        self.assertEqual(e2e.validate_record_seconds(0.0), 0.0)

    def test_accepts_short_window_only(self):
        self.assertEqual(e2e.validate_record_seconds(3), 3.0)
        self.assertEqual(e2e.validate_record_seconds(4), 4.0)
        self.assertEqual(e2e.validate_record_seconds(5), 5.0)

    def test_rejects_negative_subsecond_long_nonfinite_and_bool(self):
        for value in (-1, -0.1, 0.5, 1, 2.9, 5.01, 15, 60, float("nan"), float("inf"), True, "4"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    e2e.validate_record_seconds(value)

    def test_positive_timeouts(self):
        self.assertEqual(e2e.validate_positive_seconds("--wait-seconds", 12), 12.0)
        for value in (0, -1, float("nan"), 121, True, "3"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    e2e.validate_positive_seconds("--wait-seconds", value)


class TokenTests(unittest.TestCase):
    SECRET = "s3cret-token-value-1234567890"

    def test_parse_strips_only_file_newline(self):
        self.assertEqual(e2e.parse_token_text(self.SECRET + "\r\n"), self.SECRET)
        self.assertEqual(e2e.parse_token_text("  " + self.SECRET + "\n"), self.SECRET)

    def test_parse_rejects_empty_multiline_whitespace_non_ascii_and_oversize(self):
        bad = ["", "\n", "two words", "line1\nline2", "abc\tdef", "非ASCII-token", "x" * 257]
        for text in bad:
            with self.subTest(text=text[:12]):
                with self.assertRaises(ValueError) as caught:
                    e2e.parse_token_text(text)
                self.assertNotIn("two words", str(caught.exception))
                self.assertNotIn("line1", str(caught.exception))
                self.assertNotIn("非ASCII", str(caught.exception))

    def test_request_summary_redacts_token_without_mutating_request(self):
        body = {"endpoint": "https://192.168.10.152:8765", "edge_id": "car-01",
                "alias": "e2e", "token": self.SECRET}
        record = e2e.request_record("POST", "/api/v1/edges", body=body)
        self.assertEqual(record["body"]["token"], e2e.REDACTED)
        self.assertEqual(body["token"], self.SECRET)
        self.assertNotIn(self.SECRET, json.dumps(record, ensure_ascii=False))

    def test_recursive_redaction_and_bounded_errors(self):
        payload = {"error": f"Bearer {self.SECRET}", "nested": [{"text": self.SECRET}],
                   "safe": 7}
        redacted = e2e.redact_value(payload, self.SECRET)
        self.assertNotIn(self.SECRET, json.dumps(redacted, ensure_ascii=False))
        self.assertEqual(redacted["safe"], 7)

        small = e2e.bounded_value({"detail": "找不到录制会话"})
        self.assertEqual(small, {"detail": "找不到录制会话"})
        huge = e2e.bounded_value({"rows": ["x" * 5000]}, limit=80)
        self.assertIsInstance(huge, str)
        self.assertIn("<truncated", huge)
        self.assertLess(len(huge), 200)


class EdgeHealthTests(unittest.TestCase):
    def health(self, **overrides):
        payload = {"service": "smartcar-debug", "api_version": 1, "mode": "edge",
                   "edge_id": "car-01", "version": "0.4.3", "paired": True,
                   "tls": True, "mcu_handshake": "v2-direct"}
        payload.update(overrides)
        return payload

    def test_valid_health_returns_compact_evidence(self):
        summary = e2e.validate_edge_health(self.health(), "car-01")
        self.assertEqual(summary, {"edge_id": "car-01", "version": "0.4.3", "paired": True,
                                   "tls": True, "mcu_handshake": "v2-direct"})

    def test_auto_edge_id_when_not_expected(self):
        self.assertEqual(e2e.validate_edge_health(self.health())["edge_id"], "car-01")

    def test_rejects_wrong_service_role_handshake_pairing_and_edge_id(self):
        cases = [
            self.health(service="other"),
            self.health(api_version=2),
            self.health(mode="host"),
            self.health(mcu_handshake="v1"),
            self.health(paired=False),
            self.health(paired=None),
            self.health(edge_id=""),
            self.health(edge_id="car-02"),
            [],
        ]
        for payload in cases:
            with self.subTest(payload=payload):
                with self.assertRaises(ValueError):
                    e2e.validate_edge_health(payload, "car-01")

    def test_pairing_error_does_not_echo_token(self):
        with self.assertRaises(ValueError) as caught:
            e2e.validate_edge_health(self.health(paired=False))
        self.assertIn("paired", str(caught.exception))
        self.assertNotIn("Bearer", str(caught.exception))


class RecordCommandTests(unittest.TestCase):
    def device(self):
        return {"device_id": "edge-0123456789abcdef", "session_id": "a" * 32,
                "edge_revision": 17, "online": True, "build_id": "b" * 32}

    def test_builds_remote_command_with_both_revisions(self):
        device = self.device()
        command = e2e.remote_record_command(2, device, "record_start", "req-1", "client-1")
        self.assertEqual(command, {
            "workspace_id": "default", "action": "record_start",
            "device_id": "edge-0123456789abcdef", "client_id": "client-1",
            "request_id": "req-1", "base_revision": 2, "session_id": "a" * 32,
            "edge_revision": 17,
        })
        self.assertEqual(device["edge_revision"], 17)

    def test_accepts_stop_too(self):
        command = e2e.remote_record_command(0, self.device(), "record_stop", "req-2")
        self.assertEqual(command["action"], "record_stop")
        self.assertEqual(command["base_revision"], 0)

    def test_rejects_other_actions_and_missing_revisions(self):
        for action in ("write", "control", "record", ""):
            with self.subTest(action=action):
                with self.assertRaises(ValueError):
                    e2e.remote_record_command(2, self.device(), action, "req")
        for device, host_revision in [
            (self.device(), True),
            (self.device(), -1),
            ({**self.device(), "session_id": ""}, 2),
            ({**self.device(), "edge_revision": None}, 2),
            ({**self.device(), "device_id": ""}, 2),
            (None, 2),
        ]:
            with self.subTest(device=device, host_revision=host_revision):
                with self.assertRaises(ValueError):
                    e2e.remote_record_command(host_revision, device, "record_start", "req")
        for request_id, client_id in (("", "c"), ("r", ""), ("x" * 101, "c"), ("r", "x" * 101)):
            with self.subTest(request_id=request_id, client_id=client_id):
                with self.assertRaises(ValueError):
                    e2e.remote_record_command(2, self.device(), "record_start", request_id, client_id)


class HistorySelectionTests(unittest.TestCase):
    def session(self, sid, *, variables=2, samples=10, status="completed",
                incomplete=False, active=False, segment_count=1):
        return {"session_id": sid, "status": status, "incomplete": incomplete,
                "active": active, "samples": samples, "segment_count": segment_count,
                "variables": [{"key": f"{sid}-k{index}", "name": f"v{index}"}
                              for index in range(variables)]}

    def test_variable_keys_preserve_order_deduplicate_and_accept_both_shapes(self):
        session = {"variables": [{"key": "k1"}, {"var_key": "k2"}, {"key": "k1"}, "bad", None]}
        self.assertEqual(e2e.session_variable_keys(session), ["k1", "k2"])
        self.assertEqual(e2e.session_variable_keys({"variables": None}), [])
        self.assertEqual(e2e.session_variable_keys(None), [])

    def test_chooses_first_completed_non_active_two_variable_session_with_samples(self):
        active = self.session("active", active=True)
        one_var = self.session("one", variables=1)
        empty = self.session("empty", samples=0)
        wrong_status = self.session("incomplete", status="incomplete")
        no_segments = self.session("noseg", segment_count=0, samples=50)
        good = self.session("good", samples=7)
        older = self.session("older")
        chosen = e2e.choose_history_session([active, one_var, empty, wrong_status,
                                             no_segments, good, older])
        self.assertEqual(chosen["session_id"], "good")

    def test_missing_segment_count_is_tolerated_but_zero_is_not(self):
        no_meta = self.session("no-meta")
        del no_meta["segment_count"]
        self.assertEqual(e2e.choose_history_session([no_meta])["session_id"], "no-meta")
        with self.assertRaises(ValueError):
            e2e.choose_history_session([self.session("zero", segment_count=0)])

    def test_no_usable_session_explains_short_record_prerequisite(self):
        with self.assertRaises(ValueError) as caught:
            e2e.choose_history_session([self.session("one", variables=1)])
        self.assertIn("--record-seconds", str(caught.exception))
        for empty in ([], None, "not-a-list"):
            with self.subTest(empty=empty):
                with self.assertRaises(ValueError):
                    e2e.choose_history_session(empty)


class HistorySeriesTests(unittest.TestCase):
    def setUp(self):
        self.keys = ("a" * 32, "b" * 32)

    def test_exactly_two_expected_series_and_samples_pass(self):
        payload = make_sample_payload(self.keys, counts=(3, 2))
        summary = e2e.validate_history_series(payload, list(self.keys))
        self.assertEqual(summary["requested_var_keys"], list(self.keys))
        self.assertEqual(summary["series_count"], 2)
        self.assertEqual([item["var_key"] for item in summary["series"]], list(self.keys))
        self.assertEqual([item["count"] for item in summary["series"]], [3, 2])
        self.assertEqual(summary["sample_rows"], 5)
        self.assertEqual(summary["sample_var_keys"], sorted(self.keys))
        self.assertEqual(summary["total"], 5)
        self.assertFalse(summary["incomplete"])

    def test_series_order_is_not_significant(self):
        payload = make_sample_payload(tuple(reversed(self.keys)))
        summary = e2e.validate_history_series(payload, list(self.keys))
        self.assertEqual(summary["series_count"], 2)

    def test_one_series_is_rejected(self):
        payload = make_sample_payload(self.keys)
        payload["series"] = payload["series"][:1]
        with self.assertRaises(ValueError) as caught:
            e2e.validate_history_series(payload, list(self.keys))
        self.assertIn("2 个 series", str(caught.exception))

    def test_three_or_missing_series_are_rejected(self):
        payload = make_sample_payload(self.keys)
        extra = dict(payload["series"][0], var_key="c" * 32)
        payload["series"].append(extra)
        with self.assertRaises(ValueError):
            e2e.validate_history_series(payload, list(self.keys))
        del payload["series"]
        with self.assertRaises(ValueError):
            e2e.validate_history_series(payload, list(self.keys))

    def test_wrong_duplicate_or_zero_count_series_are_rejected(self):
        payload = make_sample_payload(self.keys)
        payload["series"][1]["var_key"] = self.keys[0]
        with self.assertRaises(ValueError):
            e2e.validate_history_series(payload, list(self.keys))

        payload = make_sample_payload(self.keys)
        payload["series"][1]["var_key"] = "c" * 32
        with self.assertRaises(ValueError):
            e2e.validate_history_series(payload, list(self.keys))

        for broken in (0, -1, None, True, "3"):
            payload = make_sample_payload(self.keys)
            payload["series"][1]["count"] = broken
            with self.subTest(count=broken):
                with self.assertRaises(ValueError):
                    e2e.validate_history_series(payload, list(self.keys))

    def test_missing_empty_or_foreign_samples_are_rejected(self):
        payload = make_sample_payload(self.keys)
        payload["samples"] = []
        with self.assertRaises(ValueError):
            e2e.validate_history_series(payload, list(self.keys))

        payload = make_sample_payload(self.keys)
        del payload["samples"]
        with self.assertRaises(ValueError):
            e2e.validate_history_series(payload, list(self.keys))

        payload = make_sample_payload(self.keys)
        payload["samples"].append({"session_id": "s" * 32, "var_key": "c" * 32, "value": 1})
        with self.assertRaises(ValueError) as caught:
            e2e.validate_history_series(payload, list(self.keys))
        self.assertIn("未请求", str(caught.exception))

    def test_expectation_must_be_two_distinct_keys(self):
        payload = make_sample_payload(self.keys)
        for expected in ([self.keys[0]], [self.keys[0], self.keys[0]],
                         [self.keys[0], ""], None, "ab"):
            with self.subTest(expected=expected):
                with self.assertRaises(ValueError):
                    e2e.validate_history_series(payload, expected)


class RecorderSummaryTests(unittest.TestCase):
    def test_summary_keeps_stable_fields_only(self):
        state = {"active": False, "device_id": "edge-1", "session_id": "s" * 32,
                 "segments": 1, "samples": 42, "reason": "用户停止", "indexed": True,
                 "history_error": "", "unknown_secret": "do-not-copy"}
        summary = e2e.recorder_summary(state)
        self.assertFalse(summary["active"])
        self.assertEqual(summary["samples"], 42)
        self.assertEqual(summary["reason"], "用户停止")
        self.assertNotIn("unknown_secret", summary)
        self.assertEqual(e2e.recorder_summary("bad"), {"raw": "bad"})


class TemporaryWatchSelectionTests(unittest.TestCase):
    def variable(self, key, name, **overrides):
        item = {"key": key, "name": name, "type_name": "uint32_t", "size": 4,
                "section": "RW_m_data", "readable": True, "writable": True}
        item.update(overrides)
        return item

    def test_prefers_known_ram_counters_in_order(self):
        payload = {"variables": [
            self.variable("a" * 32, "alpha"),
            self.variable("b" * 32, "clock_last"),
            self.variable("c" * 32, "s_now"),
            self.variable("d" * 32, "beta"),
        ]}
        before = json.loads(json.dumps(payload))
        chosen = e2e.choose_temporary_watch_variables(payload)
        self.assertEqual([item["name"] for item in chosen], ["s_now", "clock_last"])
        self.assertEqual([item["var_key"] for item in chosen], ["c" * 32, "b" * 32])
        self.assertEqual({item["selection"] for item in chosen}, {"preferred-counter"})
        self.assertEqual(payload, before)

    def test_skips_arrays_pointers_flash_and_nonreadable_then_falls_back(self):
        payload = {"variables": [
            self.variable("a" * 32, "buf[0]"),
            self.variable("b" * 32, "ptr", type_name="uint8_t *"),
            self.variable("c" * 32, "const_ro", section="ER_m_ram_text", writable=False),
            self.variable("d" * 32, "hidden", readable=False),
            self.variable("e" * 32, "large", size=16),
            self.variable("f" * 32, "zeta"),
            self.variable("0" * 32, "alpha"),
            self.variable("1" * 32, "beta"),
        ]}
        chosen = e2e.choose_temporary_watch_variables(payload)
        self.assertEqual([item["name"] for item in chosen], ["alpha", "beta"])
        self.assertEqual({item["selection"] for item in chosen}, {"readable-rw-scalar"})

    def test_rejects_too_few_candidates_or_bad_index(self):
        payload = {"variables": [self.variable("a" * 32, "only-one")]}
        with self.assertRaises(ValueError):
            e2e.choose_temporary_watch_variables(payload)
        for bad in (None, {}, {"variables": "bad"}, {"variables": []}):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    e2e.choose_temporary_watch_variables(bad)
        for count in (True, 1, 0, "2"):
            with self.subTest(count=count):
                with self.assertRaises(ValueError):
                    e2e.choose_temporary_watch_variables(
                        {"variables": [self.variable("a" * 32, "a"),
                                       self.variable("b" * 32, "b")]}, count=count)


class WorkspaceDigestTests(unittest.TestCase):
    def snapshot(self, **overrides):
        value = {"watch": {"edge-1": {"a" * 32: 20}}, "plots": {}, "favorites": {},
                 "active_scheme": None, "schemes": {}, "groups_revision": 2,
                 "revision": 11, "recording": {"active": False}, "selected": "edge-1"}
        value.update(overrides)
        return value

    def test_digest_ignores_runtime_fields_but_tracks_config(self):
        first = e2e.workspace_config_digest(self.snapshot())
        second = e2e.workspace_config_digest(self.snapshot(
            revision=99, recording={"active": True, "session_id": "s" * 32},
            selected="edge-other",
        ))
        self.assertEqual(first, second)
        changed_watch = e2e.workspace_config_digest(self.snapshot(
            watch={"edge-1": {"a" * 32: 20, "b" * 32: 100}}))
        self.assertNotEqual(first, changed_watch)
        changed_scheme = e2e.workspace_config_digest(self.snapshot(active_scheme="x"))
        self.assertNotEqual(first, changed_scheme)

    def test_digest_rejects_non_mapping(self):
        with self.assertRaises(ValueError):
            e2e.workspace_config_digest(None)


class RecordingStartClaimTests(unittest.TestCase):
    def claim(self, *args, **overrides):
        answer = args[0] if args else {
            "active": True, "device_id": HOST_KEY, "session_id": OUR_SESSION,
        }
        kwargs = {
            "device_key": HOST_KEY, "device_session": MCU_SESSION,
            "client_id": e2e.CLIENT_ID, "request_id": "req-start-1",
            "baseline_session": BASELINE_SESSION,
        }
        kwargs.update(overrides)
        return e2e.record_start_claim(answer, **kwargs)

    def test_confirmed_start_claim_binds_request_device_and_session(self):
        claim = self.claim()
        self.assertEqual(claim, {
            "version": 1,
            "confirmed_active": True,
            "client_id": e2e.CLIENT_ID,
            "request_id": "req-start-1",
            "host_device_id": HOST_KEY,
            "device_session_id": MCU_SESSION,
            "recording_session_id": OUR_SESSION,
            "baseline_session_id": BASELINE_SESSION,
        })
        # The Host may omit device_id; the claim is still bound to the Host key.
        self.assertIsNotNone(self.claim({"active": True, "session_id": OUR_SESSION}))
        # No previous recording session (baseline None) is a valid baseline.
        self.assertIsNone(self.claim(baseline_session=None)["baseline_session_id"])

    def test_ambiguous_or_unbound_answers_have_no_claim(self):
        cases = [
            ({"active": False, "device_id": HOST_KEY, "session_id": OUR_SESSION}, {}),
            ({"active": True, "device_id": HOST_KEY}, {}),
            ({"active": True, "device_id": HOST_KEY, "session_id": ""}, {}),
            ({"active": True, "device_id": HOST_KEY, "session_id": None}, {}),
            ({"active": True, "device_id": HOST_KEY, "session_id": BASELINE_SESSION}, {}),
            ({"active": True, "device_id": "edge-other", "session_id": OUR_SESSION}, {}),
            ({"active": True, "device_id": HOST_KEY, "session_id": OUR_SESSION},
             {"device_session": ""}),
            ({"active": True, "device_id": HOST_KEY, "session_id": OUR_SESSION},
             {"client_id": None}),
            ({"active": True, "device_id": HOST_KEY, "session_id": OUR_SESSION},
             {"request_id": ""}),
            ({"active": True, "device_id": HOST_KEY, "session_id": OUR_SESSION},
             {"baseline_session": 123}),
        ]
        for answer, overrides in cases:
            with self.subTest(answer=answer, overrides=overrides):
                self.assertIsNone(self.claim(answer, **overrides))
        for answer in (None, [], "active", 1, True, {"active": 1, "session_id": OUR_SESSION}):
            with self.subTest(answer=answer):
                self.assertIsNone(self.claim(answer))

    def test_start_failure_ambiguity_classification(self):
        for status in (400, 401, 403, 404, 409, 422, 429):
            with self.subTest(status=status):
                self.assertFalse(e2e.start_failure_is_ambiguous(status))
        for status in (None, 0, 200, 204, 302, 500, 502, 503, 504, True, "500"):
            with self.subTest(status=status):
                self.assertTrue(e2e.start_failure_is_ambiguous(status))


class RecordingStopVerdictTests(unittest.TestCase):
    def setUp(self):
        self.claim = e2e.record_start_claim(
            {"active": True, "device_id": HOST_KEY, "session_id": OUR_SESSION},
            device_key=HOST_KEY, device_session=MCU_SESSION,
            client_id=e2e.CLIENT_ID, request_id="req-start-1",
            baseline_session=BASELINE_SESSION,
        )
        self.assertIsNotNone(self.claim)

    def workspace(self, *, recording=None, selected=HOST_KEY, type_value="snapshot"):
        if recording is None:
            recording = {"active": True, "device_id": HOST_KEY, "session_id": OUR_SESSION}
        return {"type": type_value, "selected": selected, "recording": recording}

    def devices(self, session_id=MCU_SESSION, **overrides):
        device = make_record_device(session_id)
        device.update(overrides)
        return [device]

    def verdict(self, **kwargs):
        claim = kwargs.pop("claim", self.claim)
        workspace = kwargs.pop("workspace", self.workspace())
        devices = kwargs.pop("devices", self.devices())
        key = kwargs.pop("key", HOST_KEY)
        return e2e.recording_stop_verdict(claim, workspace, devices, key)

    def test_stop_is_allowed_only_for_same_active_recording_and_device_session(self):
        verdict = self.verdict()
        self.assertTrue(verdict["allowed"])
        self.assertEqual(verdict["decision"], "stop")
        self.assertEqual(verdict["code"], "owned_current_recording")
        self.assertEqual(verdict["expected_recording_session_id"], OUR_SESSION)
        self.assertEqual(verdict["observed_recording_session_id"], OUR_SESSION)
        self.assertEqual(verdict["expected_device_session_id"], MCU_SESSION)
        self.assertEqual(verdict["observed_device_session_id"], MCU_SESSION)
        # recording.device_id is optional in recorder state.
        optional_device = self.verdict(workspace=self.workspace(recording={
            "active": True, "session_id": OUR_SESSION}))
        self.assertTrue(optional_device["allowed"])

    def test_unowned_or_incomplete_claim_is_refused(self):
        for bad in (None, {}, {"version": 1, "confirmed_active": True}, "claim", []):
            with self.subTest(claim=bad):
                verdict = self.verdict(claim=bad)
                self.assertFalse(verdict["allowed"])
                self.assertEqual(verdict["decision"], "refused")
                self.assertEqual(verdict["code"], "unowned")
        self.assertEqual(self.verdict(claim=dict(self.claim, request_id=""))["code"], "unowned")
        self.assertEqual(
            self.verdict(claim=dict(self.claim, confirmed_active=False))["code"], "unowned")
        self.assertEqual(
            self.verdict(claim=dict(self.claim, client_id="another-client"))["code"],
            "claim_originator_mismatch",
        )
        self.assertEqual(
            self.verdict(claim=dict(self.claim, host_device_id="edge-other"))["code"],
            "claim_device_mismatch",
        )

    def test_inactive_recording_is_a_noop(self):
        verdict = self.verdict(workspace=self.workspace(recording={
            "active": False, "device_id": HOST_KEY, "session_id": OUR_SESSION}))
        self.assertFalse(verdict["allowed"])
        self.assertEqual(verdict["decision"], "noop")
        self.assertEqual(verdict["code"], "not_active")

    def test_replaced_recording_is_refused(self):
        verdict = self.verdict(workspace=self.workspace(recording={
            "active": True, "device_id": HOST_KEY, "session_id": OTHER_SESSION}))
        self.assertFalse(verdict["allowed"])
        self.assertEqual(verdict["decision"], "refused")
        self.assertEqual(verdict["code"], "recording_replaced")
        self.assertEqual(verdict["expected_recording_session_id"], OUR_SESSION)
        self.assertEqual(verdict["observed_recording_session_id"], OTHER_SESSION)

    def test_device_session_change_is_refused(self):
        verdict = self.verdict(devices=self.devices("mcu-session-2"))
        self.assertFalse(verdict["allowed"])
        self.assertEqual(verdict["decision"], "refused")
        self.assertEqual(verdict["code"], "device_session_changed")
        self.assertEqual(verdict["expected_device_session_id"], MCU_SESSION)
        self.assertEqual(verdict["observed_device_session_id"], "mcu-session-2")

    def test_edge_local_recording_device_id_is_evidence_not_a_mismatch(self):
        # Edge recorder state reports its own local device key (e.g. serial-…),
        # not the Host "edge-…" key, so it must not veto a confirmed stop.
        verdict = self.verdict(workspace=self.workspace(recording={
            "active": True, "device_id": "serial-edge-local",
            "session_id": OUR_SESSION}))
        self.assertTrue(verdict["allowed"], verdict)
        self.assertEqual(verdict["code"], "owned_current_recording")
        self.assertEqual(verdict["observed_recording_device_id"], "serial-edge-local")

    def test_unreadable_missing_or_unready_state_is_refused(self):
        cases = [
            ("workspace", None, "workspace_unavailable"),
            ("workspace", {"type": "other", "recording": {}}, "workspace_unavailable"),
            ("workspace", {"type": "snapshot", "selected": HOST_KEY},
             "recording_state_missing"),
            ("workspace", self.workspace(selected="edge-other"), "device_not_selected"),
            ("devices", [], "device_missing"),
            ("devices", self.devices(online=False), "device_unavailable"),
            ("devices", self.devices(transport="local"), "device_unavailable"),
        ]
        for field, value, code in cases:
            with self.subTest(field=field, value=value, code=code):
                verdict = self.verdict(**{field: value})
                self.assertFalse(verdict["allowed"], verdict)
                self.assertEqual(verdict["decision"], "refused", verdict)
                self.assertEqual(verdict["code"], code, verdict)


class RecordingCleanupFlowTests(unittest.TestCase):
    """In-memory fakes only: no TestClient, network, serial port or real MCU."""

    VAR_KEYS = [VAR_A, VAR_B]

    def summary(self):
        return {"checks": {}, "cleanup": {}, "record": None, "temporary_watch": None}

    def start(self, host, *, keepalive=None, record_seconds=0.01):
        state = e2e.RunState()
        summary = self.summary()
        with self.assertRaises(e2e.HarnessFailure) as caught:
            e2e._run_short_record(state, host, host.key, dict(host.devices[0]),
                                  self.VAR_KEYS, record_seconds, 1.0, summary,
                                  keepalive=keepalive)
        return state, summary, caught.exception

    def run_to_completion(self, host):
        state = e2e.RunState()
        summary = self.summary()
        e2e._run_short_record(state, host, host.key, dict(host.devices[0]),
                              self.VAR_KEYS, 0.01, 1.0, summary)
        return state, summary

    @staticmethod
    def actions(host):
        return [item.get("action") for item in host.posts]

    def test_lost_start_response_with_recording_active_never_stops(self):
        host = FakeRecordHost()

        def lost(h, body):
            h.begin_recording(OUR_SESSION)
            raise RuntimeError("simulated lost record_start response")

        host.start_handler = lost
        state, summary, error = self.start(host)
        self.assertEqual(error.phase, "record_start")
        self.assertEqual(self.actions(host), ["record_start"])
        self.assertTrue(host.recording["active"])
        self.assertEqual(host.recording["session_id"], OUR_SESSION)
        cleanup = summary["cleanup"]
        self.assertTrue(cleanup["ambiguous_record_start"])
        self.assertFalse(cleanup["record_stop_attempted"])
        self.assertFalse(cleanup["record_stopped"])
        self.assertNotIn("record_stop", cleanup)
        report = cleanup["record_cleanup"]
        self.assertEqual(report["decision"], "refused")
        self.assertFalse(report["allowed"])
        self.assertEqual(report["code"], "unowned_ambiguous_start")
        self.assertIn("拒绝自动 record_stop", report["message"])
        observation = report["observation"]
        self.assertTrue(observation["readable"])
        self.assertTrue(observation["new_active_recording_observed"])
        self.assertEqual(observation["recording"]["session_id"], OUR_SESSION)
        self.assertEqual(observation["baseline_recording_session_id"], BASELINE_SESSION)
        self.assertIsNone(summary["record"]["start"])

    def test_lost_start_response_then_other_client_recording_never_stops(self):
        host = FakeRecordHost()

        def lost_then_other(h, body):
            h.begin_recording(OUR_SESSION)
            # Another client creates (or replaces with) its own recording after
            # our record_start reply was lost.
            h.recording = h.active_recording(OTHER_SESSION)
            raise RuntimeError("simulated lost record_start response")

        host.start_handler = lost_then_other
        state, summary, error = self.start(host)
        self.assertEqual(error.phase, "record_start")
        self.assertEqual(self.actions(host), ["record_start"])
        self.assertTrue(host.recording["active"])
        self.assertEqual(host.recording["session_id"], OTHER_SESSION)
        report = summary["cleanup"]["record_cleanup"]
        self.assertEqual(report["code"], "unowned_ambiguous_start")
        self.assertEqual(report["observation"]["recording"]["session_id"], OTHER_SESSION)
        self.assertTrue(report["observation"]["new_active_recording_observed"])
        self.assertFalse(summary["cleanup"]["record_stop_attempted"])

    def test_start_active_without_session_id_never_stops(self):
        host = FakeRecordHost()

        def missing_sid(h, body):
            h.begin_recording(OUR_SESSION)
            return FakeResponse(200, {"active": True, "device_id": HOST_KEY})

        host.start_handler = missing_sid
        state, summary, error = self.start(host)
        self.assertEqual(error.phase, "record_start")
        self.assertEqual(self.actions(host), ["record_start"])
        self.assertTrue(host.recording["active"])
        cleanup = summary["cleanup"]
        self.assertTrue(cleanup["ambiguous_record_start"])
        self.assertFalse(cleanup["record_stop_attempted"])
        self.assertEqual(cleanup["record_cleanup"]["decision"], "refused")
        self.assertEqual(cleanup["record_cleanup"]["code"],
                         "start_response_without_ownership")

    def test_malformed_start_response_is_ambiguous_and_never_stops(self):
        host = FakeRecordHost()
        host.start_handler = lambda h, body: FakeResponse(200, ["unexpected"])
        state, summary, error = self.start(host)
        self.assertEqual(error.phase, "record_start")
        self.assertEqual(self.actions(host), ["record_start"])
        cleanup = summary["cleanup"]
        self.assertTrue(cleanup["ambiguous_record_start"])
        self.assertFalse(cleanup["record_stop_attempted"])
        self.assertEqual(cleanup["record_cleanup"]["decision"], "refused")
        self.assertEqual(cleanup["record_cleanup"]["code"], "unowned_ambiguous_start")

    def test_rejected_start_is_not_ambiguous_and_never_stops(self):
        host = FakeRecordHost()
        host.start_handler = lambda h, body: FakeResponse(422, {"detail": "已有录制会话"})
        state, summary, error = self.start(host)
        self.assertEqual(error.phase, "record_start")
        self.assertEqual(self.actions(host), ["record_start"])
        self.assertFalse(host.recording["active"])
        cleanup = summary["cleanup"]
        self.assertNotIn("ambiguous_record_start", cleanup)
        self.assertFalse(cleanup["record_stop_attempted"])
        self.assertFalse(cleanup["record_stopped"])
        self.assertEqual(cleanup["record_cleanup"]["decision"], "not_started")
        self.assertEqual(cleanup["record_cleanup"]["code"], "start_rejected")

    def test_confirmed_start_cleanup_stops_same_recording(self):
        host = FakeRecordHost()

        def interrupted():
            raise e2e.HarnessFailure("temporary_watch_renew",
                                     "simulated keepalive failure")

        state, summary, error = self.start(host, keepalive=interrupted)
        self.assertEqual(error.phase, "temporary_watch_renew")
        self.assertEqual(self.actions(host), ["record_start", "record_stop"])
        stop_command = host.posts[-1]
        self.assertEqual(stop_command["device_id"], HOST_KEY)
        self.assertEqual(stop_command["session_id"], MCU_SESSION)
        self.assertEqual(stop_command["client_id"], e2e.CLIENT_ID)
        self.assertEqual(stop_command["edge_revision"], 7)
        self.assertFalse(host.recording["active"])
        self.assertEqual(host.recording["session_id"], OUR_SESSION)
        ownership = summary["record"]["ownership"]
        self.assertEqual(ownership["recording_session_id"], OUR_SESSION)
        self.assertEqual(ownership["device_session_id"], MCU_SESSION)
        self.assertEqual(ownership["host_device_id"], HOST_KEY)
        self.assertEqual(ownership["client_id"], e2e.CLIENT_ID)
        self.assertEqual(ownership["request_id"], host.posts[0]["request_id"])
        cleanup = summary["cleanup"]
        self.assertTrue(cleanup["record_stop_attempted"])
        self.assertTrue(cleanup["record_stopped"])
        self.assertNotIn("record_stop_error", cleanup)
        self.assertFalse(cleanup["record_stop"]["active"])
        self.assertEqual(cleanup["record_stop"]["session_id"], OUR_SESSION)
        self.assertEqual(cleanup["record_cleanup"]["decision"], "stopped")
        self.assertEqual(cleanup["record_cleanup"]["code"], "owned_current_recording")

    def test_confirmed_start_cleanup_refuses_replaced_recording(self):
        host = FakeRecordHost()

        def replaced():
            host.recording = host.active_recording(OTHER_SESSION)
            raise e2e.HarnessFailure("temporary_watch_renew",
                                     "simulated keepalive failure")

        state, summary, error = self.start(host, keepalive=replaced)
        self.assertEqual(error.phase, "temporary_watch_renew")
        self.assertEqual(self.actions(host), ["record_start"])
        self.assertTrue(host.recording["active"])
        self.assertEqual(host.recording["session_id"], OTHER_SESSION)
        cleanup = summary["cleanup"]
        self.assertFalse(cleanup["record_stop_attempted"])
        self.assertFalse(cleanup["record_stopped"])
        self.assertEqual(cleanup["record_cleanup"]["decision"], "refused")
        self.assertEqual(cleanup["record_cleanup"]["code"], "recording_replaced")
        self.assertEqual(cleanup["record_cleanup"]["observed_recording_session_id"],
                         OTHER_SESSION)
        self.assertEqual(cleanup["record_cleanup"]["expected_recording_session_id"],
                         OUR_SESSION)

    def test_confirmed_start_cleanup_refuses_device_session_change(self):
        host = FakeRecordHost()

        def reset():
            host.devices[0]["session_id"] = "mcu-session-2"
            raise e2e.HarnessFailure("temporary_watch_renew",
                                     "simulated MCU reset/session change")

        state, summary, error = self.start(host, keepalive=reset)
        self.assertEqual(error.phase, "temporary_watch_renew")
        self.assertEqual(self.actions(host), ["record_start"])
        self.assertTrue(host.recording["active"])
        self.assertEqual(host.recording["session_id"], OUR_SESSION)
        cleanup = summary["cleanup"]
        self.assertFalse(cleanup["record_stop_attempted"])
        self.assertFalse(cleanup["record_stopped"])
        self.assertEqual(cleanup["record_cleanup"]["code"], "device_session_changed")
        self.assertEqual(cleanup["record_cleanup"]["observed_device_session_id"],
                         "mcu-session-2")

    def test_cleanup_refuses_when_target_device_state_is_not_stop_safe(self):
        scenarios = [
            ("deselected", lambda h: setattr(h, "selected", "edge-other"),
             "device_not_selected"),
            ("offline", lambda h: h.devices[0].update(online=False), "device_unavailable"),
            ("missing", lambda h: h.devices.clear(), "device_missing"),
        ]
        for name, mutate, code in scenarios:
            with self.subTest(scenario=name):
                host = FakeRecordHost()

                def interrupted(mutate=mutate, host=host):
                    mutate(host)
                    raise e2e.HarnessFailure("temporary_watch_renew",
                                             "simulated target-device change")

                state, summary, error = self.start(host, keepalive=interrupted)
                self.assertEqual(error.phase, "temporary_watch_renew")
                self.assertEqual(self.actions(host), ["record_start"])
                self.assertTrue(host.recording["active"])
                cleanup = summary["cleanup"]
                self.assertFalse(cleanup["record_stop_attempted"])
                self.assertFalse(cleanup["record_stopped"])
                self.assertEqual(cleanup["record_cleanup"]["decision"], "refused")
                self.assertEqual(cleanup["record_cleanup"]["code"], code)

    def test_normal_stop_refuses_replaced_recording_without_post(self):
        host = FakeRecordHost()

        def start_then_replaced(h, body):
            answer = h.begin_recording(OUR_SESSION)
            h.recording = h.active_recording(OTHER_SESSION)
            return FakeResponse(200, answer)

        host.start_handler = start_then_replaced
        state, summary, error = self.start(host)
        self.assertEqual(error.phase, "record_stop")
        self.assertIn("归属守卫拒绝自动 record_stop", error.message)
        self.assertIn("recording_replaced", error.message)
        self.assertEqual(self.actions(host), ["record_start"])
        self.assertTrue(host.recording["active"])
        self.assertEqual(host.recording["session_id"], OTHER_SESSION)
        self.assertIsNone(summary["record"]["stop"])
        self.assertEqual(
            summary["record"]["stop_cleanup"]["record_cleanup"]["code"],
            "recording_replaced",
        )
        cleanup = summary["cleanup"]
        self.assertFalse(cleanup["record_stop_attempted"])
        self.assertFalse(cleanup["record_stopped"])
        self.assertEqual(cleanup["record_cleanup"]["code"], "recording_replaced")

    def test_normal_owned_recording_stops_and_verifies_history(self):
        host = FakeRecordHost()
        state, summary = self.run_to_completion(host)
        self.assertEqual(self.actions(host), ["record_start", "record_stop"])
        self.assertFalse(host.recording["active"])
        self.assertEqual(host.recording["session_id"], OUR_SESSION)
        record = summary["record"]
        self.assertEqual(record["session_id"], OUR_SESSION)
        self.assertEqual(record["ownership"]["recording_session_id"], OUR_SESSION)
        self.assertEqual(record["ownership"]["device_session_id"], MCU_SESSION)
        self.assertEqual(record["ownership"]["request_id"], host.posts[0]["request_id"])
        self.assertFalse(record["stop"]["active"])
        self.assertEqual(record["stop"]["session_id"], OUR_SESSION)
        self.assertTrue(record["stop_cleanup"]["record_stopped"])
        self.assertEqual(record["stop_cleanup"]["record_cleanup"]["decision"], "stopped")
        self.assertEqual(summary["checks"]["history_session"]["session_id"], OUR_SESSION)
        self.assertEqual(summary["checks"]["history_samples"]["series_count"], 2)
        self.assertEqual(summary["checks"]["history_segments"]["complete_count"], 1)
        self.assertEqual(summary["cleanup"], {})

    def test_preflight_existing_recording_is_never_stopped(self):
        host = FakeRecordHost(recording={
            "active": True, "device_id": HOST_KEY, "session_id": OTHER_SESSION})
        state, summary, error = self.start(host)
        self.assertEqual(error.phase, "record_preflight")
        self.assertIn("已有录制会话", error.message)
        self.assertEqual(host.posts, [])
        self.assertTrue(host.recording["active"])
        self.assertEqual(host.recording["session_id"], OTHER_SESSION)
        self.assertEqual(summary["cleanup"], {})

    def test_stop_response_with_different_session_is_reported(self):
        host = FakeRecordHost()

        def wrong_stop(h, body):
            h.recording = {"active": False, "device_id": HOST_KEY,
                           "session_id": OTHER_SESSION}
            return FakeResponse(200, dict(h.recording))

        host.stop_handler = wrong_stop
        host.recording = host.active_recording(OUR_SESSION)
        claim = e2e.record_start_claim(
            {"active": True, "device_id": HOST_KEY, "session_id": OUR_SESSION},
            device_key=HOST_KEY, device_session=MCU_SESSION,
            client_id=e2e.CLIENT_ID, request_id="req-1",
            baseline_session=BASELINE_SESSION,
        )
        state = e2e.RunState()
        target = {}
        with self.assertRaises(e2e.HarnessFailure) as caught:
            e2e._stop_owned_recording(state, host, host.key, claim, target,
                                      phase="record_stop")
        self.assertIn("stop_session_mismatch", caught.exception.message)
        self.assertEqual(target["record_cleanup"]["code"], "stop_session_mismatch")
        self.assertFalse(target["record_stopped"])
        self.assertTrue(target["record_stop_attempted"])
        self.assertEqual(target["record_stop"]["session_id"], OTHER_SESSION)
        self.assertEqual(self.actions(host), ["record_stop"])

    def test_stop_response_that_is_still_active_is_reported(self):
        host = FakeRecordHost()
        host.stop_handler = lambda h, body: FakeResponse(
            200, {"active": True, "device_id": HOST_KEY, "session_id": OUR_SESSION})
        host.recording = host.active_recording(OUR_SESSION)
        claim = e2e.record_start_claim(
            {"active": True, "device_id": HOST_KEY, "session_id": OUR_SESSION},
            device_key=HOST_KEY, device_session=MCU_SESSION,
            client_id=e2e.CLIENT_ID, request_id="req-1",
            baseline_session=BASELINE_SESSION,
        )
        state = e2e.RunState()
        target = {}
        with self.assertRaises(e2e.HarnessFailure) as caught:
            e2e._stop_owned_recording(state, host, host.key, claim, target,
                                      phase="record_stop")
        self.assertIn("stop_not_confirmed", caught.exception.message)
        self.assertEqual(target["record_cleanup"]["code"], "stop_not_confirmed")
        self.assertFalse(target["record_stopped"])
        self.assertTrue(target["record_stop_attempted"])
        self.assertEqual(self.actions(host), ["record_stop"])


if __name__ == "__main__":
    unittest.main()
