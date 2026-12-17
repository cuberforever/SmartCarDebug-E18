"""Retention planner prototype: pure planning, safety rules and thresholds.

All tests use in-memory metadata or temporary files.  No test deletes a real
recording, opens a serial port, or touches the user's data directory.
"""

from __future__ import annotations

import copy
import json
import math
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "gateway") not in sys.path:
    sys.path.insert(0, str(ROOT / "gateway"))

from smartcar_debug.retention import (  # noqa: E402
    ALERT_LEVELS,
    ArchiveState,
    DEFAULT_KEEP_RECENT_SESSIONS,
    DEFAULT_MIN_FREE_BYTES,
    DEFAULT_QUOTA_BYTES,
    GIB,
    PLAN_SCHEMA,
    RetentionPolicy,
    RetentionValidationError,
)


NOW = 2_000_000_000_000
DAY = 86_400_000


def make_session(session_id, started_at, **overrides):
    """A History-shaped session mapping with conservative, deletable defaults."""

    item = {
        "session_id": session_id,
        "started_at": started_at,
        "stopped_at": started_at + 10_000,
        "status": "completed",
        "active": False,
        "unfinished": False,
        "incomplete": False,
        "device_id": "dev-1",
        "build_id": "build-1",
        "origin": "manual",
        "samples": 0,
        "dropped": 0,
        "gaps": 0,
        "events": 0,
        "segment_count": 0,
    }
    item.update(overrides)
    return item


def make_seg(session_id, ordinal, size, **overrides):
    """A History-shaped segment mapping; ``size`` is in bytes."""

    item = {
        "session_id": session_id,
        "ordinal": ordinal,
        "name": f"{session_id}-{ordinal:04d}.mcap",
        "size_bytes": size,
        "samples": 0,
        "complete": True,
        "corrupt": False,
        "incomplete": False,
        "missing": False,
        "exists": True,
        "status": "complete",
        "started_at": None,
        "ended_at": None,
        "started_us": None,
        "ended_us": None,
        "close_reason": "",
        "error": "",
        "indexed": True,
    }
    item.update(overrides)
    return item


def make_policy(**overrides):
    """Small-byte policy so quota/disk arithmetic is easy to read."""

    base = {
        "quota_bytes": 1000,
        "min_free_bytes": 100,
        "keep_recent_sessions": 0,
        "now_ms": NOW,
        "disk_free_bytes": 10_000,
    }
    base.update(overrides)
    return RetentionPolicy(**base)


def ids(entries):
    return [(entry["session_id"], entry["ordinal"]) for entry in entries]


def delete_ids(plan):
    return ids(plan["delete_candidates"])


def pending_ids(plan):
    return ids(plan["pending_delete"])


def keep_reasons(plan):
    return {(entry["session_id"], entry["ordinal"]): entry["reasons"]
            for entry in plan["must_keep"]}


def damaged_by_id(plan):
    return {(entry["session_id"], entry["ordinal"]): entry
            for entry in plan["damaged"]}


def retained_ids(plan):
    return ids(plan["retained"])


def warning_codes(plan):
    return {warning["code"] for warning in plan["warnings"]}


def mixed_snapshot(folder=None):
    """Active + recent + two old archived sessions; over a 1000-byte quota.

    used = 1150 (active 150, recent 200, old-a 400, old-b 400), target = 800.
    Eligible/oldest-first: old-b/0 150, old-b/1 150, old-a/0 150, old-a/1 150.
    The first three bring usage to 700; old-a/1 is retained.
    """

    sessions = [
        make_session("s-old-a", NOW - 30 * DAY, archived=True),
        make_session("s-active", NOW - DAY, archived=True, status="recording",
                     active=True, unfinished=True, stopped_at=None),
        make_session("s-old-b", NOW - 40 * DAY, archived=True),
        make_session("s-recent", NOW - 2 * DAY, archived=True),
    ]
    segments = [
        make_seg("s-active", 0, 100, archived=True),
        make_seg("s-active", 1, 50, archived=True,
                 name="s-active-0001.mcap.incomplete", complete=False),
        make_seg("s-recent", 0, 100, archived=True),
        make_seg("s-recent", 1, 100, archived=True),
        make_seg("s-old-a", 0, 150, archived=True),
        make_seg("s-old-a", 1, 150, archived=True),
        make_seg("s-old-a", 2, 100, archived=True),
        make_seg("s-old-b", 0, 150, archived=True),
        make_seg("s-old-b", 1, 150, archived=True),
        make_seg("s-old-b", 2, 100, archived=True),
    ]
    if folder is not None:
        for segment in segments:
            segment["path"] = str(Path(folder) / segment["name"])
    return sessions, segments


class RetentionPolicyValidationTests(unittest.TestCase):
    def test_defaults_match_deployed_recorder_settings(self):
        policy = RetentionPolicy()
        self.assertEqual(policy.quota_bytes, DEFAULT_QUOTA_BYTES)
        self.assertEqual(policy.quota_bytes, 16 * GIB)
        self.assertEqual(policy.min_free_bytes, DEFAULT_MIN_FREE_BYTES)
        self.assertEqual(policy.min_free_bytes, 1 * GIB)
        self.assertEqual(policy.keep_recent_sessions, DEFAULT_KEEP_RECENT_SESSIONS)
        self.assertEqual(policy.keep_recent_sessions, 3)
        self.assertEqual((policy.warn_ratio, policy.high_ratio, policy.critical_ratio),
                         (0.80, 0.90, 1.00))
        self.assertEqual((policy.reclaim_ratio, policy.target_ratio), (1.00, 0.80))
        self.assertFalse(policy.allow_damaged_delete)
        self.assertIsNone(policy.max_age_ms)
        self.assertEqual(policy.archive_grace_ms, 0)
        self.assertEqual(policy.effective_target_free_bytes, policy.min_free_bytes)

    def test_invalid_policy_values_rejected(self):
        cases = {
            "zero quota": {"quota_bytes": 0},
            "bool quota": {"quota_bytes": True},
            "negative min free": {"min_free_bytes": -1},
            "negative recent": {"keep_recent_sessions": -1},
            "zero max age": {"max_age_ms": 0},
            "warn ratio zero": {"warn_ratio": 0},
            "warn above high": {"warn_ratio": 0.95, "high_ratio": 0.90},
            "high above critical": {"high_ratio": 1.01},
            "target above reclaim": {"reclaim_ratio": 0.80, "target_ratio": 0.90},
            "disk warn below min free": {"disk_warn_free_bytes": 99},
            "target free below min free": {"target_free_bytes": 99},
            "allow_damaged not bool": {"allow_damaged_delete": 1},
            "negative now": {"now_ms": -1},
            "negative disk free": {"disk_free_bytes": -1},
            "bool archive grace": {"archive_grace_ms": True},
        }
        for label, overrides in cases.items():
            with self.subTest(label=label):
                with self.assertRaises(RetentionValidationError):
                    make_policy(**overrides)

    def test_invalid_inputs_raise_clear_errors(self):
        policy = make_policy()
        with self.assertRaises(RetentionValidationError):
            policy.plan(apply=1)
        with self.assertRaises(RetentionValidationError):
            policy.plan([{"started_at": NOW}])
        with self.assertRaises(RetentionValidationError):
            policy.plan([make_session("dup", NOW), make_session("dup", NOW - 1)])
        with self.assertRaises(RetentionValidationError):
            policy.plan([make_session("s", NOW)], [
                make_seg("unknown-session", 0, 10)])
        with self.assertRaises(RetentionValidationError):
            policy.plan([make_session("s", NOW)], {"not": "a list"})
        with self.assertRaises(RetentionValidationError):
            policy.plan([make_session("s", NOW)], [{"ordinal": 0, "name": "x.mcap"}])
        with self.assertRaises(RetentionValidationError):
            policy.plan(archived={"unknown-key": []})

    def test_archive_state_and_active_ids_validation(self):
        state = ArchiveState(sessions=["s", "s"], segments=[("s", 0), {"session_id": "s", "ordinal": 1}])
        self.assertEqual(state.sessions, frozenset({"s"}))
        self.assertEqual(state.segments, frozenset({("s", 0), ("s", 1)}))
        with self.assertRaises(RetentionValidationError):
            ArchiveState(segments=[("s", -1)])
        with self.assertRaises(RetentionValidationError):
            make_policy().plan([make_session("s", NOW)], archived=[("s", "bad")])
        with self.assertRaises(RetentionValidationError):
            make_policy().plan([make_session("s", NOW)], active_session_ids={"": "s"})


class EmptyStoreTests(unittest.TestCase):
    def test_empty_store_returns_empty_ok_plan(self):
        policy = make_policy(quota_bytes=16 * GIB, min_free_bytes=1 * GIB,
                             keep_recent_sessions=3, disk_free_bytes=10 * GIB)
        plan = policy.plan([], [])
        self.assertEqual(plan["schema"], PLAN_SCHEMA)
        self.assertEqual(plan["mode"], "dry_run")
        self.assertTrue(plan["dry_run"])
        self.assertFalse(plan["executed"])
        self.assertEqual(plan["now_ms"], NOW)
        self.assertEqual(plan["alert_level"], "ok")
        self.assertEqual(plan["alerts"], [])
        self.assertEqual(plan["quota"]["used_bytes"], 0)
        self.assertEqual(plan["quota"]["usage_ratio"], 0.0)
        self.assertEqual(plan["quota"]["level"], "ok")
        self.assertFalse(plan["quota"]["cleanup_triggered"])
        self.assertEqual(plan["quota"]["target_used_bytes"],
                         math.floor(16 * GIB * 0.8))
        self.assertEqual(plan["disk"]["level"], "ok")
        self.assertEqual(plan["disk"]["free_bytes"], 10 * GIB)
        self.assertEqual(plan["disk"]["shortfall_bytes"], 0)
        for name in ("archive_candidates", "delete_candidates", "pending_delete",
                     "must_keep", "damaged", "retained", "warnings"):
            self.assertEqual(plan[name], [], name)
        self.assertEqual(plan["estimated_freed_bytes"], 0)
        self.assertEqual(plan["projected"]["used_bytes"], 0)
        self.assertEqual(plan["projected"]["free_bytes"], 10 * GIB)
        self.assertTrue(plan["projected"]["target_met"])
        self.assertEqual(plan["projected"]["shortfall_bytes"], 0)
        self.assertTrue(all(value == 0 for value in plan["counts"].values()))
        self.assertEqual(plan["triggers"], {
            "quota_pressure": False, "disk_pressure": False, "age_expired": False})

        applied = policy.plan([], [], apply=True)
        self.assertEqual(applied["mode"], "apply")
        self.assertFalse(applied["dry_run"])
        self.assertFalse(applied["executed"])
        self.assertEqual(applied["pending_delete"], [])

    def test_json_round_trip_on_empty_plan(self):
        plan = make_policy().plan([], [])
        self.assertEqual(json.loads(json.dumps(plan, ensure_ascii=False)), plan)


class QuotaAlertTests(unittest.TestCase):
    def test_quota_alert_tiers(self):
        cases = [
            (799, "ok", None, "ok"),
            (800, "warning", "quota_80", "warning"),
            (899, "warning", "quota_80", "warning"),
            (900, "high", "quota_90", "high"),
            (999, "high", "quota_90", "high"),
            (1000, "critical", "quota_100", "critical"),
            (1100, "critical", "quota_100", "critical"),
        ]
        for size, quota_level, code, plan_level in cases:
            with self.subTest(size=size):
                policy = make_policy(quota_bytes=1000)
                plan = policy.plan(
                    [make_session("s", NOW - DAY)],
                    [make_seg("s", 0, size, archived=True)],
                )
                self.assertEqual(plan["quota"]["used_bytes"], size)
                self.assertEqual(plan["quota"]["usage_ratio"], size / 1000)
                self.assertEqual(plan["quota"]["level"], quota_level)
                self.assertEqual(plan["alert_level"], plan_level)
                if code is None:
                    self.assertEqual(plan["alerts"], [])
                    self.assertFalse(plan["quota"]["cleanup_triggered"])
                else:
                    self.assertEqual(len(plan["alerts"]), 1)
                    alert = plan["alerts"][0]
                    self.assertEqual(alert["code"], code)
                    self.assertEqual(alert["level"], quota_level)
                    self.assertEqual(alert["metric"], "quota_usage")
                    self.assertEqual(alert["value"], size / 1000)
                    if quota_level == "critical":
                        self.assertTrue(plan["quota"]["cleanup_triggered"])
                        self.assertEqual(plan["quota"]["over_quota_bytes"], max(0, size - 1000))

    def test_quota_starts_cleanup_at_reclaim_and_targets_low_water(self):
        policy = make_policy(quota_bytes=1000, target_ratio=0.80)
        # 1100 used; the last segment is always kept, so make old extra segments.
        sessions = [make_session("s", NOW - DAY, archived=True)]
        segments = [
            make_seg("s", 0, 400, archived=True),
            make_seg("s", 1, 400, archived=True),
            make_seg("s", 2, 300, archived=True),
        ]
        plan = policy.plan(sessions, segments)
        self.assertEqual(plan["quota"]["used_bytes"], 1100)
        self.assertEqual(plan["quota"]["target_used_bytes"], 800)
        self.assertEqual(plan["triggers"]["quota_pressure"], True)
        self.assertEqual(delete_ids(plan), [("s", 0)])
        self.assertEqual(plan["estimated_freed_bytes"], 400)
        self.assertEqual(plan["projected"]["used_bytes"], 700)
        self.assertTrue(plan["projected"]["target_met"])
        self.assertEqual(retained_ids(plan), [("s", 1)])
        self.assertIn(("s", 2), keep_reasons(plan))
        self.assertIn("last_segment", keep_reasons(plan)[("s", 2)])

    def test_reclaim_ratio_can_be_lowered_for_early_cleanup(self):
        sessions = [make_session("s", NOW - DAY, archived=True)]
        segments = [
            make_seg("s", 0, 450, archived=True),
            make_seg("s", 1, 450, archived=True),
        ]
        strict = make_policy(quota_bytes=1000).plan(sessions, segments)
        self.assertEqual(strict["quota"]["level"], "high")  # 90 %
        self.assertEqual(delete_ids(strict), [])           # 90% is alert-only
        early = make_policy(quota_bytes=1000, reclaim_ratio=0.90).plan(sessions, segments)
        self.assertEqual(delete_ids(early), [("s", 0)])
        self.assertEqual(early["estimated_freed_bytes"], 450)
        self.assertEqual(early["projected"]["used_bytes"], 450)

    def test_custom_alert_ratios_produce_matching_codes(self):
        policy = make_policy(quota_bytes=1000, warn_ratio=0.70, high_ratio=0.85,
                             critical_ratio=0.95, reclaim_ratio=0.95, target_ratio=0.60)
        expectations = [
            (699, "ok", None),
            (700, "warning", "quota_70"),
            (850, "high", "quota_85"),
            (950, "critical", "quota_95"),
        ]
        for size, level, code in expectations:
            with self.subTest(size=size):
                plan = policy.plan(
                    [make_session("s", NOW - DAY)],
                    [make_seg("s", 0, size, archived=True)],
                )
                self.assertEqual(plan["alert_level"], level)
                if code is None:
                    self.assertEqual(plan["alerts"], [])
                else:
                    self.assertEqual(plan["alerts"][0]["code"], code)

    def test_over_quota_without_candidates_reports_shortfall(self):
        policy = make_policy(quota_bytes=1000, keep_recent_sessions=0)
        sessions = [make_session("s-old", NOW - 3 * DAY)]
        segments = [
            make_seg("s-old", 0, 400),
            make_seg("s-old", 1, 400),
            make_seg("s-old", 2, 400),
        ]
        plan = policy.plan(sessions, segments)
        self.assertEqual(plan["alert_level"], "critical")
        self.assertEqual(plan["alerts"][0]["code"], "quota_100")
        self.assertEqual(delete_ids(plan), [])
        self.assertEqual(pending_ids(plan), [])
        self.assertEqual(plan["estimated_freed_bytes"], 0)
        self.assertFalse(plan["projected"]["target_met"])
        self.assertEqual(plan["projected"]["quota_shortfall_bytes"], 1200 - 800)
        self.assertIn("quota_target_not_met", warning_codes(plan))
        # The planner tells the operator what to archive first, but nothing
        # unarchived is deleted.
        self.assertEqual([entry["session_id"] for entry in plan["archive_candidates"]],
                         ["s-old"])
        candidate = plan["archive_candidates"][0]
        self.assertEqual(candidate["potential_reclaim_bytes"], 800)
        self.assertEqual(candidate["unarchived_ordinals"], [0, 1, 2])
        all_keep = keep_reasons(plan)
        for ordinal in range(3):
            self.assertIn("unarchived", all_keep[("s-old", ordinal)])

        applied = policy.plan(sessions, segments, apply=True)
        self.assertEqual(applied["pending_delete"], [])


class DiskThresholdTests(unittest.TestCase):
    def test_disk_unknown_is_not_alerted(self):
        policy = make_policy(quota_bytes=10_000, disk_free_bytes=None)
        plan = policy.plan([make_session("s", NOW - DAY, archived=True)], [
            make_seg("s", 0, 100, archived=True),
            make_seg("s", 1, 100, archived=True),
        ])
        self.assertEqual(plan["alert_level"], "ok")
        self.assertEqual(plan["disk"]["level"], "unknown")
        self.assertIsNone(plan["disk"]["free_bytes"])
        self.assertFalse(plan["disk"]["cleanup_triggered"])
        self.assertIsNone(plan["projected"]["free_bytes"])
        self.assertEqual(plan["alerts"], [])
        self.assertTrue(plan["projected"]["target_met"])

    def test_disk_boundary_at_exact_min_free_is_ok(self):
        sessions = [make_session("s", NOW - DAY, archived=True)]
        segments = [make_seg("s", i, 100, archived=True) for i in range(3)]
        plan = make_policy(quota_bytes=10_000, min_free_bytes=100,
                           disk_free_bytes=100).plan(sessions, segments)
        self.assertEqual(plan["disk"]["level"], "ok")
        self.assertEqual(plan["alert_level"], "ok")
        self.assertFalse(plan["disk"]["cleanup_triggered"])
        self.assertEqual(delete_ids(plan), [])
        self.assertEqual(retained_ids(plan), [("s", 0), ("s", 1)])
        self.assertEqual(plan["projected"]["free_bytes"], 100)

    def test_disk_warning_line_is_alert_only(self):
        sessions = [make_session("s", NOW - DAY, archived=True)]
        segments = [make_seg("s", i, 100, archived=True) for i in range(3)]
        for free, expected in [(200, "ok"), (199, "warning"), (100, "warning"), (99, "critical")]:
            with self.subTest(free=free):
                policy = make_policy(quota_bytes=10_000, min_free_bytes=100,
                                     disk_warn_free_bytes=200, disk_free_bytes=free)
                plan = policy.plan(sessions, segments)
                self.assertEqual(plan["disk"]["level"], expected)
                self.assertEqual(plan["alert_level"], expected)
                if expected == "warning":
                    self.assertEqual(plan["alerts"][0]["code"], "disk_low")
                    self.assertFalse(plan["disk"]["cleanup_triggered"])
                    self.assertEqual(delete_ids(plan), [])
                    self.assertEqual(retained_ids(plan), [("s", 0), ("s", 1)])
                elif expected == "critical":
                    self.assertEqual(plan["alerts"][0]["code"], "disk_below_min_free")
                    self.assertTrue(plan["disk"]["cleanup_triggered"])
                else:
                    self.assertEqual(plan["alerts"], [])

    def test_disk_pressure_reclaims_oldest_to_min_free(self):
        policy = make_policy(quota_bytes=10_000, min_free_bytes=100,
                             disk_free_bytes=40)
        sessions = [
            make_session("old", NOW - 30_000, archived=True),
            make_session("mid", NOW - 20_000, archived=True),
            make_session("new", NOW - 10_000, archived=True),
        ]
        segments = [
            make_seg("old", 0, 40, archived=True), make_seg("old", 1, 20, archived=True),
            make_seg("mid", 0, 60, archived=True), make_seg("mid", 1, 10, archived=True),
            make_seg("new", 0, 50, archived=True), make_seg("new", 1, 10, archived=True),
        ]
        plan = policy.plan(sessions, segments)
        self.assertEqual(plan["alert_level"], "critical")
        self.assertEqual(plan["alerts"][0]["code"], "disk_below_min_free")
        self.assertFalse(plan["triggers"]["quota_pressure"])
        self.assertTrue(plan["triggers"]["disk_pressure"])
        self.assertEqual(delete_ids(plan), [("old", 0), ("mid", 0)])
        self.assertEqual([entry["reasons"] for entry in plan["delete_candidates"]],
                         [["disk_pressure"], ["disk_pressure"]])
        self.assertEqual(plan["estimated_freed_bytes"], 100)
        self.assertEqual(plan["projected"]["used_bytes"], 90)
        self.assertEqual(plan["projected"]["free_bytes"], 140)
        self.assertEqual(plan["projected"]["disk_shortfall_bytes"], 0)
        self.assertTrue(plan["projected"]["target_met"])
        self.assertEqual(retained_ids(plan), [("new", 0)])
        self.assertEqual(plan["retained"][0]["reason"], "cleanup_target_met")

    def test_disk_target_headroom_is_respected(self):
        policy = make_policy(quota_bytes=10_000, min_free_bytes=100,
                             target_free_bytes=200, disk_free_bytes=40)
        sessions = [
            make_session("old", NOW - 40_000, archived=True),
            make_session("mid", NOW - 30_000, archived=True),
            make_session("new", NOW - 20_000, archived=True),
            make_session("newer", NOW - 10_000, archived=True),
        ]
        segments = [
            make_seg("old", 0, 40, archived=True), make_seg("old", 1, 20, archived=True),
            make_seg("mid", 0, 80, archived=True), make_seg("mid", 1, 10, archived=True),
            make_seg("new", 0, 60, archived=True), make_seg("new", 1, 10, archived=True),
            make_seg("newer", 0, 70, archived=True), make_seg("newer", 1, 10, archived=True),
        ]
        plan = policy.plan(sessions, segments)
        self.assertEqual(plan["disk"]["target_free_bytes"], 200)
        self.assertEqual(plan["policy"]["target_free_bytes"], 200)
        self.assertEqual(delete_ids(plan), [("old", 0), ("mid", 0), ("new", 0)])
        self.assertEqual(plan["estimated_freed_bytes"], 180)
        self.assertEqual(plan["projected"]["free_bytes"], 220)
        self.assertGreaterEqual(plan["projected"]["free_bytes"], 200)
        self.assertEqual(retained_ids(plan), [("newer", 0)])
        self.assertTrue(plan["projected"]["target_met"])

    def test_disk_shortfall_when_candidates_are_insufficient(self):
        policy = make_policy(quota_bytes=10_000, min_free_bytes=100,
                             disk_free_bytes=40)
        sessions = [make_session("s", NOW - DAY, archived=True)]
        segments = [
            make_seg("s", 0, 30, archived=True),
            make_seg("s", 1, 20, archived=True),  # last segment, protected
        ]
        plan = policy.plan(sessions, segments)
        self.assertEqual(delete_ids(plan), [("s", 0)])
        self.assertEqual(plan["estimated_freed_bytes"], 30)
        self.assertEqual(plan["projected"]["free_bytes"], 70)
        self.assertEqual(plan["projected"]["disk_shortfall_bytes"], 30)
        self.assertFalse(plan["projected"]["target_met"])
        self.assertIn("disk_target_not_met", warning_codes(plan))
        self.assertEqual(plan["alert_level"], "critical")


class DryRunApplyAndSafetyTests(unittest.TestCase):
    def test_dry_run_has_candidates_but_no_pending_and_touches_nothing(self):
        with tempfile.TemporaryDirectory(prefix="smartcar-retention-") as temp:
            root = Path(temp)
            sessions, segments = mixed_snapshot(folder=root)
            for segment in segments:
                Path(segment["path"]).write_bytes(b"mcap:" + segment["name"].encode())
            before = {segment["path"]: Path(segment["path"]).read_bytes()
                      for segment in segments}
            snapshot = copy.deepcopy((sessions, segments))

            policy = make_policy(quota_bytes=1000, keep_recent_sessions=2,
                                 disk_free_bytes=10_000)
            plan = policy.plan(sessions, segments)

            self.assertEqual(plan["mode"], "dry_run")
            self.assertTrue(plan["dry_run"])
            self.assertFalse(plan["executed"])
            self.assertEqual(plan["pending_delete"], [])
            self.assertEqual(plan["counts"]["pending_delete"], 0)
            self.assertEqual(delete_ids(plan), [
                ("s-old-b", 0), ("s-old-b", 1), ("s-old-a", 0)])
            self.assertEqual(plan["estimated_freed_bytes"], 450)
            self.assertEqual(plan["quota"]["used_bytes"], 1150)
            self.assertEqual(plan["quota"]["level"], "critical")
            self.assertEqual(plan["alert_level"], "critical")
            self.assertEqual(plan["alerts"][0]["code"], "quota_100")
            self.assertEqual(plan["projected"]["used_bytes"], 700)
            self.assertEqual(plan["projected"]["free_bytes"], 10_450)
            self.assertTrue(plan["projected"]["target_met"])

            reasons = keep_reasons(plan)
            self.assertIn("active_recording", reasons[("s-active", 0)])
            self.assertIn("active_recording", reasons[("s-active", 1)])
            self.assertIn("last_segment", reasons[("s-active", 1)])
            self.assertNotIn("damaged", reasons[("s-active", 1)])
            for ordinal in (0, 1):
                self.assertIn("recent_session", reasons[("s-recent", ordinal)])
            self.assertIn("last_segment", reasons[("s-old-a", 2)])
            self.assertIn("last_segment", reasons[("s-old-b", 2)])
            self.assertNotIn(("s-old-a", 1), reasons)
            self.assertEqual(retained_ids(plan), [("s-old-a", 1)])
            self.assertEqual(plan["retained"][0]["reason"], "cleanup_target_met")
            self.assertEqual(plan["damaged"], [])
            self.assertEqual(plan["archive_candidates"], [])
            self.assertEqual(plan["warnings"], [])

            # No file was opened for writing/deleting; content and existence
            # are unchanged after both dry-run and apply.
            self.assertEqual(
                {path: Path(path).read_bytes() for path in before}, before)
            self.assertEqual((sessions, segments), snapshot)

            applied = policy.plan(sessions, segments, apply=True)
            self.assertEqual(applied["mode"], "apply")
            self.assertFalse(applied["dry_run"])
            self.assertFalse(applied["executed"])
            self.assertEqual(pending_ids(applied), delete_ids(applied))
            self.assertEqual(pending_ids(applied), [
                ("s-old-b", 0), ("s-old-b", 1), ("s-old-a", 0)])
            self.assertEqual([entry["name"] for entry in applied["pending_delete"]], [
                "s-old-b-0000.mcap", "s-old-b-0001.mcap", "s-old-a-0000.mcap"])
            self.assertTrue(all(entry["archived"] for entry in applied["pending_delete"]))
            self.assertTrue(all(entry["reasons"] == ["quota_pressure"]
                                for entry in applied["pending_delete"]))
            self.assertEqual(
                {path: Path(path).read_bytes() for path in before}, before)
            self.assertEqual((sessions, segments), snapshot)

    def test_apply_is_idempotent_and_replanning_after_execution_is_empty(self):
        sessions, segments = mixed_snapshot()
        policy = make_policy(quota_bytes=1000, keep_recent_sessions=2,
                             disk_free_bytes=10_000)
        first = policy.plan(sessions, segments)
        second = policy.plan(sessions, segments)
        self.assertEqual(first, second)
        self.assertEqual(first["pending_delete"], [])

        applied_a = policy.plan(sessions, segments, apply=True)
        applied_b = policy.plan(sessions, segments, apply=True)
        self.assertEqual(applied_a, applied_b)
        self.assertEqual(pending_ids(applied_a), delete_ids(applied_a))
        self.assertEqual(pending_ids(applied_a), delete_ids(first))

        # Simulate an executor removing exactly pending_delete, then re-read
        # metadata.  The next plan has nothing left to delete and is below
        # the quota cleanup trigger.
        removed = set(pending_ids(applied_a))
        remaining = [segment for segment in segments
                     if (segment["session_id"], segment["ordinal"]) not in removed]
        after = policy.plan(sessions, remaining, apply=True)
        self.assertEqual(after["pending_delete"], [])
        self.assertEqual(after["delete_candidates"], [])
        self.assertEqual(after["estimated_freed_bytes"], 0)
        self.assertEqual(after["quota"]["used_bytes"], 700)
        self.assertEqual(after["quota"]["usage_ratio"], 0.7)
        self.assertEqual(after["alert_level"], "ok")
        self.assertFalse(after["triggers"]["quota_pressure"])
        self.assertTrue(after["projected"]["target_met"])
        self.assertEqual(retained_ids(after), [("s-old-a", 1)])

    def test_plan_is_deterministic_and_json_serialisable(self):
        sessions, segments = mixed_snapshot()
        policy = make_policy(quota_bytes=1000, keep_recent_sessions=2)
        plans = [policy.plan(sessions, segments) for _ in range(3)]
        self.assertEqual(plans[0], plans[1])
        self.assertEqual(plans[1], plans[2])
        self.assertEqual(json.loads(json.dumps(plans[0], ensure_ascii=False)), plans[0])
        applied = policy.plan(sessions, segments, apply=True)
        self.assertEqual(json.loads(json.dumps(applied, ensure_ascii=False)), applied)

    def test_shuffled_inputs_produce_the_same_plan(self):
        sessions, segments = mixed_snapshot()
        policy = make_policy(quota_bytes=1000, keep_recent_sessions=2)
        baseline = policy.plan(copy.deepcopy(sessions), copy.deepcopy(segments))
        for label, shuffled_sessions, shuffled_segments in [
            ("reversed", list(reversed(sessions)), list(reversed(segments))),
            ("snapshots copied", copy.deepcopy(sessions), copy.deepcopy(segments)),
        ]:
            with self.subTest(label=label):
                self.assertEqual(
                    policy.plan(shuffled_sessions, shuffled_segments), baseline)


class ArchiveFilteringTests(unittest.TestCase):
    def test_unarchived_segments_are_never_deleted(self):
        policy = make_policy(quota_bytes=1000, keep_recent_sessions=0)
        sessions = [
            make_session("s-unarch", NOW - 300_000),
            make_session("s-arch", NOW - 200_000, archived=True),
        ]
        segments = [
            *[make_seg("s-unarch", i, 300) for i in range(3)],
            *[make_seg("s-arch", i, 300, archived=True) for i in range(3)],
        ]
        plan = policy.plan(sessions, segments)
        self.assertEqual(delete_ids(plan), [("s-arch", 0), ("s-arch", 1)])
        applied = policy.plan(sessions, segments, apply=True)
        self.assertEqual(pending_ids(applied), delete_ids(plan))
        self.assertTrue(all(entry["archived"] for entry in applied["pending_delete"]))
        self.assertNotIn("s-unarch", {sid for sid, _ in pending_ids(applied)})
        self.assertEqual(plan["estimated_freed_bytes"], 600)
        self.assertEqual(plan["projected"]["used_bytes"], 1200)
        self.assertFalse(plan["projected"]["target_met"])
        self.assertEqual(plan["projected"]["quota_shortfall_bytes"], 400)
        self.assertIn("quota_target_not_met", warning_codes(plan))

        reasons = keep_reasons(plan)
        for ordinal in range(3):
            self.assertIn("unarchived", reasons[("s-unarch", ordinal)])
        self.assertIn("last_segment", reasons[("s-arch", 2)])
        self.assertEqual([entry["session_id"] for entry in plan["archive_candidates"]],
                         ["s-unarch"])
        candidate = plan["archive_candidates"][0]
        self.assertEqual(candidate["unarchived_ordinals"], [0, 1, 2])
        self.assertEqual(candidate["potential_reclaim_bytes"], 600)
        self.assertFalse(candidate["partially_archived"])
        self.assertIn("quota_pressure", candidate["reasons"])
        self.assertNotIn("s-arch", [entry["session_id"] for entry in plan["archive_candidates"]])

    def test_external_archive_state_forms_are_equivalent(self):
        policy = make_policy(quota_bytes=250, target_ratio=0.80)
        sessions = [make_session("s", NOW - DAY)]
        segments = [make_seg("s", i, 100) for i in range(3)]
        expected = [("s", 0)]
        forms = {
            "ArchiveState sessions": ArchiveState(sessions={"s"}),
            "ArchiveState iterable": ArchiveState(sessions=["s"]),
            "mapping sessions": {"sessions": ["s"]},
            "bare iterable": ["s"],
            "single string": "s",
        }
        for label, archived in forms.items():
            with self.subTest(label=label):
                plan = policy.plan(sessions, segments, archived=archived)
                self.assertEqual(delete_ids(plan), expected)
                self.assertEqual(plan["estimated_freed_bytes"], 100)
                self.assertEqual(plan["projected"]["used_bytes"], 200)
                self.assertTrue(plan["projected"]["target_met"])
                self.assertEqual(keep_reasons(plan)[("s", 2)], ["last_segment"])
        # Inline fields are equivalent to the external state.
        inline_sessions = [make_session("s", NOW - DAY, archived=True)]
        inline_segments = [make_seg("s", i, 100, archived=True) for i in range(3)]
        self.assertEqual(delete_ids(policy.plan(inline_sessions, inline_segments)), expected)

    def test_segment_level_archive_state_and_partial_candidate(self):
        policy = make_policy(quota_bytes=250, target_ratio=0.80)
        sessions = [make_session("s", NOW - DAY)]
        segments = [make_seg("s", i, 100) for i in range(3)]
        for label, archived in {
            "ArchiveState": ArchiveState(segments={("s", 0), ("s", 1)}),
            "mapping": {"segments": [("s", 0), {"session_id": "s", "ordinal": 1}]},
        }.items():
            with self.subTest(label=label):
                plan = policy.plan(sessions, segments, archived=archived)
                self.assertEqual(delete_ids(plan), [("s", 0)])
                self.assertEqual(retained_ids(plan), [("s", 1)])
                self.assertEqual(keep_reasons(plan)[("s", 2)],
                                 ["last_segment", "unarchived"])
                self.assertEqual([entry["session_id"] for entry in plan["archive_candidates"]],
                                 ["s"])
                candidate = plan["archive_candidates"][0]
                self.assertTrue(candidate["partially_archived"])
                self.assertEqual(candidate["unarchived_ordinals"], [2])
                self.assertEqual(candidate["potential_reclaim_bytes"], 0)
                self.assertEqual(candidate["unarchived_bytes"], 100)

    def test_explicit_segment_false_blocks_session_level_archive(self):
        policy = make_policy(quota_bytes=800, target_ratio=0.80)
        sessions = [make_session("s-part", NOW - 100_000, archived=True)]
        segments = [
            make_seg("s-part", 0, 300, archived=False),
            make_seg("s-part", 1, 300),
            make_seg("s-part", 2, 300),
        ]
        plan = policy.plan(sessions, segments)
        self.assertEqual(delete_ids(plan), [("s-part", 1)])
        reasons = keep_reasons(plan)
        self.assertEqual(reasons[("s-part", 0)], ["unarchived"])
        self.assertIn("last_segment", reasons[("s-part", 2)])
        self.assertEqual(retained_ids(plan), [])
        self.assertEqual([entry["session_id"] for entry in plan["archive_candidates"]],
                         ["s-part"])
        candidate = plan["archive_candidates"][0]
        self.assertEqual(candidate["unarchived_ordinals"], [0])
        self.assertTrue(candidate["partially_archived"])
        self.assertEqual(candidate["potential_reclaim_bytes"], 300)
        applied = policy.plan(sessions, segments, apply=True)
        self.assertEqual(pending_ids(applied), [("s-part", 1)])

    def test_segment_level_archive_wins_over_explicit_false(self):
        policy = make_policy(quota_bytes=250, target_ratio=0.80)
        sessions = [make_session("s", NOW - DAY)]
        segments = [make_seg("s", i, 100, archived=False) for i in range(3)]
        plan = policy.plan(sessions, segments, archived=ArchiveState(segments={("s", 0)}))
        self.assertEqual(delete_ids(plan), [("s", 0)])
        self.assertEqual(keep_reasons(plan)[("s", 1)], ["unarchived"])
        self.assertEqual(keep_reasons(plan)[("s", 2)], ["last_segment", "unarchived"])

    def test_recent_sessions_are_excluded_from_archive_candidates(self):
        policy = make_policy(quota_bytes=10_000, keep_recent_sessions=2)
        sessions = [
            make_session("old-unarch", NOW - 3 * DAY),
            make_session("recent-a", NOW - 2 * DAY),
            make_session("recent-b", NOW - DAY),
        ]
        segments = [make_seg(session["session_id"], 0, 100)
                    for session in sessions]
        plan = policy.plan(sessions, segments)
        self.assertEqual([entry["session_id"] for entry in plan["archive_candidates"]],
                         ["old-unarch"])
        # An active, unarchived session is never an archive candidate either.
        active = make_session("live", NOW + 1000, status="recording", active=True,
                              unfinished=True, stopped_at=None)
        plan = policy.plan([active, *sessions], [make_seg("live", 0, 100), *segments])
        self.assertNotIn("live", [entry["session_id"] for entry in plan["archive_candidates"]])


class RecentSessionTests(unittest.TestCase):
    def _sessions_and_segments(self):
        sessions = [make_session(f"s{i}", NOW - (5 - i) * 100_000, archived=True)
                    for i in range(1, 5)]
        segments = []
        for index in range(1, 5):
            for ordinal in range(3):
                segments.append(make_seg(f"s{index}", ordinal, 100, archived=True))
        return sessions, segments

    def test_keep_recent_sessions_protects_whole_sessions(self):
        sessions, segments = self._sessions_and_segments()
        policy = make_policy(quota_bytes=1000, target_ratio=0.80,
                             keep_recent_sessions=2)
        plan = policy.plan(sessions, segments)
        self.assertEqual(delete_ids(plan), [
            ("s1", 0), ("s1", 1), ("s2", 0), ("s2", 1)])
        self.assertEqual(plan["estimated_freed_bytes"], 400)
        self.assertEqual(plan["projected"]["used_bytes"], 800)
        self.assertTrue(plan["projected"]["target_met"])
        reasons = keep_reasons(plan)
        for session_id in ("s3", "s4"):
            for ordinal in range(3):
                self.assertIn("recent_session", reasons[(session_id, ordinal)])
                self.assertNotIn((session_id, ordinal), delete_ids(plan))
        self.assertIn("last_segment", reasons[("s1", 2)])
        self.assertIn("last_segment", reasons[("s2", 2)])

    def test_keep_recent_sessions_can_block_all_cleanup(self):
        sessions, segments = self._sessions_and_segments()
        policy = make_policy(quota_bytes=1000, target_ratio=0.80,
                             keep_recent_sessions=4)
        plan = policy.plan(sessions, segments)
        self.assertEqual(delete_ids(plan), [])
        self.assertEqual(plan["estimated_freed_bytes"], 0)
        self.assertEqual(plan["projected"]["used_bytes"], 1200)
        self.assertFalse(plan["projected"]["target_met"])
        self.assertEqual(plan["projected"]["quota_shortfall_bytes"], 400)
        self.assertIn("quota_target_not_met", warning_codes(plan))
        reasons = keep_reasons(plan)
        for index in range(1, 5):
            for ordinal in range(3):
                self.assertIn("recent_session", reasons[(f"s{index}", ordinal)])

    def test_recent_window_tie_breaks_by_session_id(self):
        sessions = [
            make_session("a", NOW - 100_000, archived=True),
            make_session("b", NOW - 100_000, archived=True),
        ]
        segments = [
            make_seg("a", 0, 300, archived=True), make_seg("a", 1, 300, archived=True),
            make_seg("b", 0, 300, archived=True), make_seg("b", 1, 300, archived=True),
        ]
        policy = make_policy(quota_bytes=500, target_ratio=0.80, keep_recent_sessions=1)
        plan = policy.plan(sessions, segments)
        reasons = keep_reasons(plan)
        for ordinal in (0, 1):
            self.assertIn("recent_session", reasons[("b", ordinal)])
        self.assertNotIn(("a", 0), reasons)
        self.assertIn("last_segment", reasons[("a", 1)])
        self.assertEqual(delete_ids(plan), [("a", 0)])
        # Same result when input order is swapped.
        swapped = policy.plan(list(reversed(sessions)), list(reversed(segments)))
        self.assertEqual(swapped, plan)


class LastSegmentTests(unittest.TestCase):
    def test_last_segment_is_kept_even_for_single_segment_sessions(self):
        policy = make_policy(quota_bytes=300, target_ratio=0.80,
                             keep_recent_sessions=0)
        sessions = [
            make_session("single", NOW - 500_000, archived=True),
            make_session("multi", NOW - 100_000, archived=True),
        ]
        segments = [
            make_seg("single", 0, 100, archived=True),
            make_seg("multi", 0, 100, archived=True),
            make_seg("multi", 1, 100, archived=True),
            make_seg("multi", 2, 100, archived=True),
        ]
        plan = policy.plan(sessions, segments)
        self.assertEqual(delete_ids(plan), [("multi", 0), ("multi", 1)])
        reasons = keep_reasons(plan)
        self.assertEqual(reasons[("single", 0)], ["last_segment"])
        self.assertEqual(reasons[("multi", 2)], ["last_segment"])
        self.assertEqual(plan["projected"]["used_bytes"], 200)
        self.assertTrue(plan["projected"]["target_met"])
        self.assertNotIn(("single", 0), delete_ids(plan))
        self.assertEqual(pending_ids(policy.plan(sessions, segments, apply=True)),
                         [("multi", 0), ("multi", 1)])

    def test_last_healthy_segment_is_kept_when_last_is_corrupt(self):
        policy = make_policy(quota_bytes=300, target_ratio=0.80,
                             keep_recent_sessions=0)
        sessions = [make_session("s", NOW - DAY, archived=True)]
        segments = [
            make_seg("s", 0, 100, archived=True),
            make_seg("s", 1, 100, archived=True),
            make_seg("s", 2, 100, archived=True, corrupt=True),
        ]
        plan = policy.plan(sessions, segments)
        self.assertEqual(delete_ids(plan), [("s", 0)])
        reasons = keep_reasons(plan)
        self.assertEqual(reasons[("s", 1)], ["last_healthy_segment"])
        self.assertEqual(reasons[("s", 2)], ["last_segment", "damaged"])
        damaged = damaged_by_id(plan)
        self.assertEqual(set(damaged), {("s", 2)})
        self.assertEqual(damaged[("s", 2)]["kind"], "corrupt")
        self.assertEqual(damaged[("s", 2)]["disposition"], "preserve")
        self.assertFalse(damaged[("s", 2)]["selected"])
        self.assertEqual(plan["projected"]["used_bytes"], 200)
        self.assertTrue(plan["projected"]["target_met"])


class ActiveProtectionTests(unittest.TestCase):
    def test_active_recording_is_never_deleted(self):
        policy = make_policy(quota_bytes=300, target_ratio=0.80,
                             keep_recent_sessions=0)
        sessions = [
            make_session("active", NOW - 10 * DAY, archived=True, status="recording",
                         active=True, unfinished=True, stopped_at=None),
            make_session("old", NOW - 5 * DAY, archived=True),
        ]
        segments = [
            make_seg("active", 0, 100, archived=True),
            make_seg("active", 1, 100, archived=True),
            make_seg("active", 2, 100, archived=True,
                     name="active-0002.mcap.incomplete", complete=False),
            make_seg("old", 0, 100, archived=True),
            make_seg("old", 1, 100, archived=True),
            make_seg("old", 2, 100, archived=True),
        ]
        plan = policy.plan(sessions, segments)
        self.assertEqual(delete_ids(plan), [("old", 0), ("old", 1)])
        self.assertEqual(pending_ids(policy.plan(sessions, segments, apply=True)),
                         [("old", 0), ("old", 1)])
        self.assertEqual(plan["counts"]["active_sessions"], 1)
        reasons = keep_reasons(plan)
        for ordinal in range(3):
            self.assertIn("active_recording", reasons[("active", ordinal)])
        self.assertEqual(plan["damaged"], [])
        self.assertEqual(plan["archive_candidates"], [])
        self.assertNotIn("active", {sid for sid, _ in delete_ids(plan)})

    def test_explicit_active_session_ids_protect_a_completed_row(self):
        sessions = [
            make_session("s-live", NOW - 10 * DAY, archived=True),
            make_session("s-dead", NOW - 5 * DAY, archived=True),
        ]
        segments = [
            *[make_seg("s-live", i, 100, archived=True) for i in range(3)],
            *[make_seg("s-dead", i, 100, archived=True) for i in range(3)],
        ]
        policy = make_policy(quota_bytes=300, target_ratio=0.80, keep_recent_sessions=0)
        unprotected = policy.plan(sessions, segments)
        self.assertEqual(delete_ids(unprotected), [
            ("s-live", 0), ("s-live", 1), ("s-dead", 0), ("s-dead", 1)])
        protected = policy.plan(sessions, segments, active_session_ids={"s-live"})
        self.assertEqual(delete_ids(protected), [("s-dead", 0), ("s-dead", 1)])
        reasons = keep_reasons(protected)
        for ordinal in range(3):
            self.assertIn("active_recording", reasons[("s-live", ordinal)])
        self.assertEqual(pending_ids(policy.plan(
            sessions, segments, active_session_ids="s-live", apply=True)),
            [("s-dead", 0), ("s-dead", 1)])
        # Unknown active ids are a warning, not an error or accidental protection.
        ghost = policy.plan(sessions, segments, active_session_ids={"ghost"})
        self.assertIn("active_session_unknown", warning_codes(ghost))
        self.assertEqual(delete_ids(ghost), delete_ids(unprotected))

    def test_ambiguous_session_state_is_treated_as_active(self):
        policy = make_policy(quota_bytes=300, target_ratio=0.80,
                             keep_recent_sessions=0)
        sessions = [
            # No status, active, unfinished or stopped_at: unclear => protect.
            {"session_id": "s-ambiguous", "started_at": NOW - 100_000, "archived": True},
            # Non-terminal unknown status: protect.
            {"session_id": "s-paused", "started_at": NOW - 50_000,
             "status": "paused", "archived": True},
            # stopped_at without a status is enough to be inactive.
            {"session_id": "s-stopped", "started_at": NOW - 200_000,
             "stopped_at": NOW - 150_000, "archived": True},
        ]
        segments = []
        for session in sessions:
            for ordinal in range(2):
                segments.append(make_seg(session["session_id"], ordinal, 100,
                                         archived=True))
        plan = policy.plan(sessions, segments)
        self.assertEqual(delete_ids(plan), [("s-stopped", 0)])
        reasons = keep_reasons(plan)
        for session_id in ("s-ambiguous", "s-paused"):
            for ordinal in range(2):
                self.assertIn("active_recording", reasons[(session_id, ordinal)])
        self.assertIn("last_segment", reasons[("s-stopped", 1)])
        self.assertEqual(plan["counts"]["active_sessions"], 2)

    def test_active_damaged_segment_warns_but_is_not_in_damaged_list(self):
        policy = make_policy(quota_bytes=10_000, keep_recent_sessions=0)
        sessions = [make_session("live", NOW - DAY, archived=True, status="recording",
                                 active=True, unfinished=True, stopped_at=None)]
        segments = [
            make_seg("live", 0, 100, archived=True, corrupt=True),
            make_seg("live", 1, 50, archived=True,
                     name="live-0001.mcap.incomplete", complete=False),
        ]
        plan = policy.plan(sessions, segments)
        self.assertEqual(plan["damaged"], [])
        self.assertEqual(plan["delete_candidates"], [])
        self.assertIn("active_session_damaged", warning_codes(plan))
        reasons = keep_reasons(plan)
        self.assertIn("active_recording", reasons[("live", 0)])
        self.assertIn("active_recording", reasons[("live", 1)])


class DamagedSegmentTests(unittest.TestCase):
    def test_corrupt_incomplete_and_missing_are_kept_by_default(self):
        policy = make_policy(quota_bytes=600, target_ratio=0.80,
                             keep_recent_sessions=0)
        sessions = [make_session("s-dmg", NOW - 100_000, archived=True)]
        segments = [
            make_seg("s-dmg", 0, 200, archived=True),
            make_seg("s-dmg", 1, 200, archived=True, corrupt=True),
            make_seg("s-dmg", 2, 200, archived=True,
                     name="s-dmg-0002.mcap.incomplete", complete=False),
            make_seg("s-dmg", 3, 200, archived=True),
            make_seg("s-dmg", 4, 200, archived=True, missing=True, exists=False),
        ]
        plan = policy.plan(sessions, segments)
        self.assertEqual(plan["quota"]["used_bytes"], 800)  # missing file = 0 bytes
        self.assertEqual(delete_ids(plan), [("s-dmg", 0)])
        self.assertEqual(plan["estimated_freed_bytes"], 200)
        self.assertEqual(plan["projected"]["used_bytes"], 600)
        self.assertEqual(plan["projected"]["quota_shortfall_bytes"], 120)
        self.assertFalse(plan["projected"]["target_met"])
        reasons = keep_reasons(plan)
        self.assertEqual(reasons[("s-dmg", 1)], ["damaged"])
        self.assertEqual(reasons[("s-dmg", 2)], ["damaged"])
        self.assertEqual(reasons[("s-dmg", 3)], ["last_healthy_segment"])
        self.assertEqual(reasons[("s-dmg", 4)], ["last_segment", "missing"])
        damaged = damaged_by_id(plan)
        self.assertEqual(set(damaged), {("s-dmg", 1), ("s-dmg", 2), ("s-dmg", 4)})
        self.assertEqual(damaged[("s-dmg", 1)]["kind"], "corrupt")
        self.assertEqual(damaged[("s-dmg", 2)]["kind"], "incomplete")
        self.assertEqual(damaged[("s-dmg", 2)]["name"], "s-dmg-0002.mcap.incomplete")
        self.assertEqual(damaged[("s-dmg", 4)]["kind"], "missing")
        self.assertEqual(damaged[("s-dmg", 4)]["size_bytes"], 0)
        for entry in damaged.values():
            self.assertFalse(entry["deletable"])
            self.assertFalse(entry["selected"])
        self.assertEqual(damaged[("s-dmg", 4)]["disposition"], "missing")
        self.assertEqual(pending_ids(policy.plan(sessions, segments, apply=True)),
                         [("s-dmg", 0)])

    def test_damaged_delete_opt_in_prefers_healthy_segments(self):
        sessions = [make_session("s-opt", NOW - DAY, archived=True)]
        segments = [
            make_seg("s-opt", 0, 100, archived=True),
            make_seg("s-opt", 1, 100, archived=True, corrupt=True),
            make_seg("s-opt", 2, 100, archived=True),
        ]
        default_policy = make_policy(quota_bytes=200, target_ratio=0.80,
                                     keep_recent_sessions=0)
        default = default_policy.plan(sessions, segments)
        self.assertEqual(delete_ids(default), [("s-opt", 0)])
        self.assertFalse(default["projected"]["target_met"])
        self.assertEqual(damaged_by_id(default)[("s-opt", 1)]["disposition"], "preserve")

        opt_in = make_policy(quota_bytes=200, target_ratio=0.80,
                             keep_recent_sessions=0, allow_damaged_delete=True)
        plan = opt_in.plan(sessions, segments)
        self.assertEqual(delete_ids(plan), [("s-opt", 0), ("s-opt", 1)])
        self.assertEqual(plan["estimated_freed_bytes"], 200)
        self.assertEqual(plan["projected"]["used_bytes"], 100)
        self.assertTrue(plan["projected"]["target_met"])
        damaged = damaged_by_id(plan)
        self.assertEqual(set(damaged), {("s-opt", 1)})
        self.assertTrue(damaged[("s-opt", 1)]["selected"])
        self.assertEqual(damaged[("s-opt", 1)]["disposition"], "delete")
        self.assertEqual(keep_reasons(plan)[("s-opt", 2)], ["last_segment"])
        self.assertEqual(pending_ids(opt_in.plan(sessions, segments, apply=True)),
                         [("s-opt", 0), ("s-opt", 1)])

    def test_missing_files_are_never_selected_even_with_opt_in(self):
        policy = make_policy(quota_bytes=300, target_ratio=0.80,
                             keep_recent_sessions=0, allow_damaged_delete=True)
        sessions = [make_session("s-miss", NOW - DAY, archived=True)]
        segments = [
            make_seg("s-miss", 0, 100, archived=True),
            make_seg("s-miss", 1, 100, archived=True, missing=True, exists=False),
            make_seg("s-miss", 2, 100, archived=True, corrupt=True),
            make_seg("s-miss", 3, 100, archived=True,
                     name="s-miss-0003.mcap.incomplete", complete=False),
            make_seg("s-miss", 4, 100, archived=True),
        ]
        plan = policy.plan(sessions, segments)
        self.assertEqual(plan["quota"]["used_bytes"], 400)
        self.assertEqual(delete_ids(plan), [("s-miss", 0), ("s-miss", 2)])
        self.assertEqual(plan["estimated_freed_bytes"], 200)
        self.assertEqual(plan["projected"]["used_bytes"], 200)
        self.assertTrue(plan["projected"]["target_met"])
        damaged = damaged_by_id(plan)
        self.assertEqual(damaged[("s-miss", 1)]["kind"], "missing")
        self.assertEqual(damaged[("s-miss", 1)]["disposition"], "missing")
        self.assertFalse(damaged[("s-miss", 1)]["deletable"])
        self.assertEqual(damaged[("s-miss", 2)]["disposition"], "delete")
        self.assertEqual(damaged[("s-miss", 3)]["disposition"], "eligible")
        self.assertFalse(damaged[("s-miss", 3)]["selected"])
        self.assertEqual(retained_ids(plan), [("s-miss", 3)])
        self.assertEqual(keep_reasons(plan)[("s-miss", 1)], ["missing"])
        self.assertEqual(keep_reasons(plan)[("s-miss", 4)], ["last_segment"])
        self.assertNotIn(("s-miss", 1), delete_ids(plan))
        self.assertNotIn(("s-miss", 1), pending_ids(policy.plan(
            sessions, segments, apply=True)))

    def test_archived_damaged_segments_are_not_age_deleted_by_default(self):
        segments = [
            make_seg("s", 0, 100, archived=True),
            make_seg("s", 1, 100, archived=True, corrupt=True),
            make_seg("s", 2, 100, archived=True),
        ]
        sessions = [make_session("s", NOW - 3 * DAY, archived=True)]
        default = make_policy(quota_bytes=10_000, max_age_ms=DAY).plan(sessions, segments)
        self.assertEqual(delete_ids(default), [("s", 0)])
        self.assertEqual(default["triggers"]["age_expired"], True)
        damaged = damaged_by_id(default)
        self.assertTrue(damaged[("s", 1)]["age_expired"])
        self.assertEqual(damaged[("s", 1)]["disposition"], "preserve")
        self.assertNotIn(("s", 1), delete_ids(default))

        opt_in = make_policy(quota_bytes=10_000, max_age_ms=DAY,
                             allow_damaged_delete=True).plan(sessions, segments)
        self.assertEqual(delete_ids(opt_in), [("s", 0), ("s", 1)])
        self.assertTrue(damaged_by_id(opt_in)[("s", 1)]["selected"])


class AgeRetentionTests(unittest.TestCase):
    def _snapshot(self):
        sessions = [
            make_session("old-arch", NOW - 8 * DAY, archived=True),
            make_session("young-arch", NOW - 3 * DAY, archived=True),
            make_session("old-unarch", NOW - 9 * DAY),
            make_session("old-single", NOW - 10 * DAY, archived=True),
        ]
        segments = []
        for session_id in ("old-arch", "young-arch", "old-unarch"):
            for ordinal in range(3):
                segments.append(make_seg(session_id, ordinal, 100,
                                         archived=(session_id != "old-unarch")))
        segments.append(make_seg("old-single", 0, 100, archived=True))
        return sessions, segments

    def test_max_age_selects_only_archived_old_non_last_segments(self):
        sessions, segments = self._snapshot()
        policy = make_policy(quota_bytes=10_000, max_age_ms=7 * DAY,
                             keep_recent_sessions=0)
        plan = policy.plan(sessions, segments)
        self.assertEqual(plan["quota"]["used_bytes"], 1000)
        self.assertEqual(plan["alert_level"], "ok")
        self.assertEqual(delete_ids(plan), [("old-arch", 0), ("old-arch", 1)])
        self.assertEqual([entry["reasons"] for entry in plan["delete_candidates"]],
                         [["age_expired"], ["age_expired"]])
        self.assertEqual(plan["estimated_freed_bytes"], 200)
        self.assertEqual(plan["projected"]["used_bytes"], 800)
        self.assertTrue(plan["projected"]["target_met"])
        self.assertEqual(plan["triggers"], {
            "quota_pressure": False, "disk_pressure": False, "age_expired": True})
        self.assertEqual(retained_ids(plan), [("young-arch", 0), ("young-arch", 1)])
        reasons = keep_reasons(plan)
        self.assertIn("last_segment", reasons[("old-arch", 2)])
        self.assertIn("last_segment", reasons[("old-single", 0)])
        for ordinal in range(3):
            self.assertIn("unarchived", reasons[("old-unarch", ordinal)])
        self.assertEqual([entry["session_id"] for entry in plan["archive_candidates"]],
                         ["old-unarch"])
        candidate = plan["archive_candidates"][0]
        self.assertTrue(candidate["age_expired"])
        self.assertIn("age_expired", candidate["reasons"])
        self.assertEqual(candidate["potential_reclaim_bytes"], 200)
        self.assertIn("expired_unarchived_kept", warning_codes(plan))
        self.assertEqual(pending_ids(policy.plan(sessions, segments, apply=True)),
                         [("old-arch", 0), ("old-arch", 1)])

    def test_age_boundary_expires_at_exact_max_age(self):
        policy = make_policy(quota_bytes=10_000, max_age_ms=1000,
                             keep_recent_sessions=0)
        sessions = [
            make_session("edge", NOW - 1000, archived=True),
            make_session("just-under", NOW - 999, archived=True),
        ]
        segments = [
            make_seg("edge", 0, 100, archived=True), make_seg("edge", 1, 100, archived=True),
            make_seg("just-under", 0, 100, archived=True),
            make_seg("just-under", 1, 100, archived=True),
        ]
        plan = policy.plan(sessions, segments)
        self.assertEqual(delete_ids(plan), [("edge", 0)])
        self.assertEqual(retained_ids(plan), [("just-under", 0)])
        self.assertEqual(keep_reasons(plan)[("edge", 1)], ["last_segment"])

    def test_archive_grace_blocks_until_elapsed_or_known(self):
        sessions = [make_session("s", NOW - 10 * DAY, archived=True)]
        segments = [make_seg("s", i, 100, archived=True) for i in range(3)]
        cases = [
            ("elapsed", NOW - 3 * DAY, [("s", 0)]),
            ("within grace", NOW - DAY, []),
            ("unknown archived_at", None, []),
        ]
        for label, archived_at, expected_delete in cases:
            with self.subTest(label=label):
                sessions[0]["archived_at"] = archived_at
                policy = make_policy(quota_bytes=300, target_ratio=0.80,
                                     keep_recent_sessions=0,
                                     archive_grace_ms=2 * DAY)
                plan = policy.plan(sessions, segments)
                self.assertEqual(delete_ids(plan), expected_delete)
                reasons = keep_reasons(plan)
                if label == "within grace":
                    self.assertIn("archive_grace", reasons[("s", 0)])
                    self.assertIn("archive_grace", reasons[("s", 1)])
                    self.assertEqual(delete_ids(plan), [])
                    self.assertFalse(plan["projected"]["target_met"])
                elif label == "unknown archived_at":
                    self.assertIn("archive_grace_unknown", reasons[("s", 0)])
                    self.assertIn("archive_grace_unknown", reasons[("s", 1)])
                    self.assertEqual(plan["projected"]["used_bytes"], 300)
                else:
                    self.assertEqual(plan["projected"]["used_bytes"], 200)
                    self.assertTrue(plan["projected"]["target_met"])

    def test_archive_grace_zero_allows_missing_archived_at(self):
        sessions = [make_session("s", NOW - 10 * DAY, archived=True)]
        segments = [make_seg("s", i, 100, archived=True) for i in range(3)]
        plan = make_policy(quota_bytes=300, target_ratio=0.80,
                           keep_recent_sessions=0, archive_grace_ms=0).plan(sessions, segments)
        self.assertEqual(delete_ids(plan), [("s", 0)])
        self.assertEqual(retained_ids(plan), [("s", 1)])
        self.assertEqual(keep_reasons(plan)[("s", 2)], ["last_segment"])


class AccountingAndCompatibilityTests(unittest.TestCase):
    def test_session_size_fallback_and_size_alias(self):
        sessions = [
            make_session("a", NOW - 2000, archived=True, size_bytes=500),
            make_session("b", NOW - 1000, archived=True, size=300),
            make_session("c", NOW - 500, size_bytes=100),
        ]
        plan = make_policy(quota_bytes=1000, keep_recent_sessions=0).plan(sessions)
        self.assertEqual(plan["quota"]["used_bytes"], 900)
        self.assertEqual(plan["quota"]["usage_ratio"], 0.9)
        self.assertEqual(plan["quota"]["level"], "high")
        self.assertEqual(plan["alert_level"], "high")
        self.assertEqual(plan["delete_candidates"], [])
        self.assertEqual(plan["estimated_freed_bytes"], 0)
        self.assertEqual(plan["projected"]["used_bytes"], 900)
        reasons = keep_reasons(plan)
        for session_id in ("a", "b"):
            self.assertEqual(reasons[(session_id, None)], ["no_segment_metadata"])
        self.assertEqual(reasons[("c", None)], ["unarchived", "no_segment_metadata"])
        self.assertEqual([entry["session_id"] for entry in plan["archive_candidates"]],
                         ["c"])
        candidate = plan["archive_candidates"][0]
        self.assertEqual(candidate["size_bytes"], 100)
        self.assertEqual(candidate["potential_reclaim_bytes"], 0)
        self.assertEqual(candidate["unarchived_segments"], 0)

    def test_session_size_mismatch_uses_larger_estimate(self):
        sessions = [make_session("mixed", NOW - DAY, archived=True, size_bytes=700)]
        segments = [
            make_seg("mixed", 0, 300, archived=True),
            make_seg("mixed", 1, 200, archived=True),
        ]
        plan = make_policy(quota_bytes=600, target_ratio=0.80,
                           keep_recent_sessions=0).plan(sessions, segments)
        self.assertEqual(plan["quota"]["used_bytes"], 700)
        self.assertEqual(plan["quota"]["level"], "critical")
        self.assertEqual(delete_ids(plan), [("mixed", 0)])
        self.assertEqual(plan["estimated_freed_bytes"], 300)
        self.assertEqual(plan["projected"]["used_bytes"], 400)
        self.assertTrue(plan["projected"]["target_met"])
        self.assertIn("session_size_mismatch", warning_codes(plan))
        self.assertEqual(keep_reasons(plan)[("mixed", 1)], ["last_segment"])

    def test_segment_size_alias_and_missing_bytes_excluded(self):
        sessions = [make_session("s", NOW - DAY, archived=True)]
        segments = [
            {"session_id": "s", "ordinal": 0, "name": "s-0000.mcap", "size": 250,
             "complete": True},
            {"session_id": "s", "ordinal": 1, "name": "s-0001.mcap", "size": 50,
             "complete": True},
            {"session_id": "s", "ordinal": 2, "name": "s-0002.mcap", "size_bytes": 999,
             "complete": True, "missing": True, "exists": False},
        ]
        plan = make_policy(quota_bytes=1000, keep_recent_sessions=0).plan(sessions, segments)
        self.assertEqual(plan["quota"]["used_bytes"], 300)
        self.assertEqual(plan["damaged"][0]["kind"], "missing")
        self.assertEqual(plan["damaged"][0]["size_bytes"], 0)
        self.assertEqual(plan["estimated_freed_bytes"], 0)
        self.assertEqual(keep_reasons(plan)[("s", 2)], ["last_segment", "missing"])

    def test_missing_name_is_never_delete_candidate(self):
        sessions = [make_session("s", NOW - DAY, archived=True)]
        segments = [
            make_seg("s", 0, 40, archived=True, name="", status=""),
            make_seg("s", 1, 40, archived=True),
        ]
        plan = make_policy(quota_bytes=50, target_ratio=0.80,
                           keep_recent_sessions=0).plan(sessions, segments)
        self.assertEqual(delete_ids(plan), [])
        self.assertEqual(keep_reasons(plan)[("s", 0)], ["missing_name"])
        self.assertEqual(keep_reasons(plan)[("s", 1)], ["last_segment"])
        self.assertIn("segment_name_missing", warning_codes(plan))
        self.assertEqual(pending_ids(make_policy(
            quota_bytes=50, target_ratio=0.80, keep_recent_sessions=0).plan(
                sessions, segments, apply=True)), [])

    def test_bad_optional_fields_become_warnings_and_safe_defaults(self):
        sessions = [{
            "session_id": "s", "started_at": "not-a-timestamp",
            "status": "completed", "archived": True, "size_bytes": -5,
        }]
        segments = [
            {"session_id": "s", "name": "legacy-0007.mcap", "size_bytes": 100,
             "complete": True},
            {"session_id": "s", "ordinal": 1, "name": "legacy-0001.mcap",
             "size_bytes": "oops", "complete": True},
        ]
        plan = make_policy(quota_bytes=1000, keep_recent_sessions=0).plan(sessions, segments)
        codes = warning_codes(plan)
        for code in ("session_started_at_invalid", "session_started_at_missing",
                     "session_size_invalid", "segment_size_invalid",
                     "segment_ordinal_inferred"):
            self.assertIn(code, codes)
        self.assertEqual(plan["quota"]["used_bytes"], 100)
        self.assertEqual(delete_ids(plan), [])
        # Ordinals were inferred from names: 1 and 7; 7 is the last segment.
        self.assertIn(("s", 7), keep_reasons(plan))
        self.assertEqual(keep_reasons(plan)[("s", 7)], ["last_segment"])
        self.assertIn(("s", 1), retained_ids(plan))
        # An invalid started_at is ignored; with no segment start there is no
        # age, so the session is simply sorted as oldest/no age.
        self.assertFalse(plan["triggers"]["age_expired"])

    def test_real_history_rows_are_compatible(self):
        from smartcar_debug.history import History
        from smartcar_debug.store import Store

        with tempfile.TemporaryDirectory(prefix="smartcar-retention-history-") as temp:
            root = Path(temp)
            store = Store(root / "data")
            recordings = root / "data" / "recordings"
            recordings.mkdir(parents=True)
            history = History(store, recordings)
            try:
                history.start_session(
                    "history-old", device_id="dev-1", build_id="build-1",
                    started_at=NOW - 300_000)
                returned = []
                for ordinal in range(3):
                    history.register_segment(
                        "history-old", ordinal, f"history-old-{ordinal:04d}.mcap",
                        started_at=NOW - 300_000 + ordinal * 1000, started_us=ordinal * 1000,
                        size_bytes=200, samples=1)
                    returned.append(history.finish_segment(
                        "history-old", ordinal, started_us=ordinal * 1000,
                        ended_us=ordinal * 1000 + 500, size_bytes=200, samples=1,
                        complete=True))
                history.finish_session(
                    "history-old", stopped_at=NOW - 100_000, samples=3,
                    incomplete=False, status="completed")
                history.start_session(
                    "history-new", device_id="dev-1", build_id="build-1",
                    started_at=NOW - 50_000)
                history.register_segment(
                    "history-new", 0, "history-new-0000.mcap",
                    started_at=NOW - 50_000, started_us=0, size_bytes=100, samples=1)
                returned.append(history.finish_segment(
                    "history-new", 0, started_us=0, ended_us=500, size_bytes=100,
                    samples=1, complete=True))
                history.finish_session(
                    "history-new", stopped_at=NOW - 10_000, samples=1,
                    incomplete=False, status="completed")

                listed = history.list_sessions(page_size=100)["sessions"]
                self.assertEqual({item["session_id"] for item in listed},
                                 {"history-old", "history-new"})
                # ``list_segments`` verifies files on disk; these rows have no
                # MCAP files, so use the History-shaped rows returned by
                # register/finish (the shape the planner consumes).
                plan = make_policy(quota_bytes=500, target_ratio=0.80,
                                   keep_recent_sessions=1).plan(
                    listed, returned, archived={"sessions": ["history-old"]})
                self.assertEqual(plan["quota"]["used_bytes"], 700)
                self.assertEqual(delete_ids(plan), [
                    ("history-old", 0), ("history-old", 1)])
                self.assertEqual(plan["estimated_freed_bytes"], 400)
                self.assertEqual(plan["projected"]["used_bytes"], 300)
                self.assertTrue(plan["projected"]["target_met"])
                reasons = keep_reasons(plan)
                self.assertIn("recent_session", reasons[("history-new", 0)])
                self.assertIn("last_segment", reasons[("history-old", 2)])
                self.assertEqual(plan["warnings"], [])
            finally:
                history.close()
                store.db.close()

    def test_embedded_segments_match_flat_segments_and_flat_overrides(self):
        embedded = make_session("s", NOW - DAY, archived=True)
        embedded["segments"] = [
            make_seg("s", 0, 200, archived=True),
            make_seg("s", 1, 200, archived=True),
            make_seg("s", 2, 100, archived=True),
        ]
        # 500 used / 400 quota; one 200-byte segment brings the projection to
        # 300 <= 320 (80 % of 400), so only ordinal 0 is selected.
        policy = make_policy(quota_bytes=400, target_ratio=0.80, keep_recent_sessions=0)
        from_embedded = policy.plan([embedded])
        flat_sessions = [make_session("s", NOW - DAY, archived=True)]
        flat_segments = [
            make_seg("s", 0, 200, archived=True),
            make_seg("s", 1, 200, archived=True),
            make_seg("s", 2, 100, archived=True),
        ]
        from_flat = policy.plan(flat_sessions, flat_segments)
        self.assertEqual(from_embedded, from_flat)
        self.assertEqual(delete_ids(from_embedded), [("s", 0)])
        self.assertEqual(from_embedded["quota"]["used_bytes"], 500)

        # Passing both forms is supported: the flat row overrides the embedded
        # row for the same (session_id, ordinal) and is never double counted.
        merged = policy.plan([embedded], flat_segments)
        self.assertEqual(merged, from_flat)
        self.assertEqual(merged["counts"]["segments"], 3)
        self.assertEqual(merged["quota"]["used_bytes"], 500)
        overridden = policy.plan([embedded], [
            make_seg("s", 0, 250, archived=True),
            make_seg("s", 1, 200, archived=True),
            make_seg("s", 2, 100, archived=True),
        ])
        self.assertEqual(overridden["quota"]["used_bytes"], 550)
        self.assertEqual(overridden["counts"]["segments"], 3)


class MiscSafetyTests(unittest.TestCase):
    def test_alert_levels_are_from_the_documented_vocabulary(self):
        self.assertEqual(ALERT_LEVELS, ("ok", "warning", "high", "critical"))
        plan = make_policy().plan([], [])
        self.assertIn(plan["alert_level"], ALERT_LEVELS)

    def test_empty_archive_state_is_no_archive(self):
        sessions = [make_session("s", NOW - DAY)]
        segments = [make_seg("s", i, 100) for i in range(3)]
        plan = make_policy(quota_bytes=250, target_ratio=0.80).plan(
            sessions, segments, archived=ArchiveState())
        self.assertEqual(delete_ids(plan), [])
        self.assertEqual(plan["estimated_freed_bytes"], 0)
        self.assertEqual([entry["session_id"] for entry in plan["archive_candidates"]],
                         ["s"])

    def test_keep_recent_zero_and_large_values(self):
        sessions = [make_session("s1", NOW - 2000, archived=True),
                    make_session("s2", NOW - 1000, archived=True)]
        segments = [make_seg("s1", 0, 300, archived=True), make_seg("s1", 1, 100, archived=True),
                    make_seg("s2", 0, 300, archived=True), make_seg("s2", 1, 100, archived=True)]
        zero = make_policy(quota_bytes=500, target_ratio=0.80,
                           keep_recent_sessions=0).plan(sessions, segments)
        self.assertEqual(delete_ids(zero), [("s1", 0), ("s2", 0)])
        many = make_policy(quota_bytes=500, target_ratio=0.80,
                           keep_recent_sessions=99).plan(sessions, segments)
        self.assertEqual(delete_ids(many), [])
        self.assertIn("quota_target_not_met", warning_codes(many))

    def test_plan_arguments_override_policy_clock_and_disk_free(self):
        policy = make_policy(quota_bytes=10_000, min_free_bytes=100,
                             disk_free_bytes=10_000, now_ms=NOW,
                             max_age_ms=7 * DAY, keep_recent_sessions=0)
        sessions = [make_session("s", NOW, archived=True)]
        segments = [
            make_seg("s", 0, 100, archived=True),
            make_seg("s", 1, 100, archived=True),
        ]
        plan = policy.plan(sessions, segments, now_ms=NOW + 8 * DAY,
                           disk_free_bytes=50)
        self.assertEqual(plan["now_ms"], NOW + 8 * DAY)
        self.assertEqual(plan["disk"]["free_bytes"], 50)
        self.assertEqual(plan["disk"]["level"], "critical")
        self.assertEqual(plan["alert_level"], "critical")
        self.assertEqual(plan["alerts"][0]["code"], "disk_below_min_free")
        self.assertEqual(delete_ids(plan), [("s", 0)])
        self.assertIn("age_expired", plan["delete_candidates"][0]["reasons"])
        self.assertEqual(plan["delete_candidates"][0]["age_ms"], 8 * DAY)


if __name__ == "__main__":
    unittest.main()
