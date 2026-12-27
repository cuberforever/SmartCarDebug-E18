"""Automatic retention: whole-session planner mode, executor, service and API.

All tests use temporary SQLite/History state and temporary recording files.
No serial port, real data directory, board or network is touched.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest
import warnings
from unittest import mock

warnings.filterwarnings(
    "ignore", message=r"Using `httpx` with `starlette\.testclient` is deprecated.*")

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "gateway") not in sys.path:
    sys.path.insert(0, str(ROOT / "gateway"))

from fastapi.testclient import TestClient  # noqa: E402

from smartcar_debug.app import create_app  # noqa: E402
from smartcar_debug.history import MAGIC, History, HistoryNotFoundError  # noqa: E402
from smartcar_debug.recording import Recorder  # noqa: E402
from smartcar_debug.retention import (  # noqa: E402
    ArchiveState,
    RetentionPolicy,
    RetentionValidationError,
)
from smartcar_debug.retention_service import (  # noqa: E402
    AUDIT_SCHEMA,
    STATUS_SCHEMA,
    TRASH_DIR_NAME,
    TRASH_SCHEMA,
    RetentionService,
)
from smartcar_debug.settings import Settings  # noqa: E402
from smartcar_debug.store import Store  # noqa: E402


T0 = 1_900_000_000_000


def mcap_bytes(size: int = 100) -> bytes:
    """A tiny file that passes History's fast MCAP head/tail marker check."""

    if size < 2 * len(MAGIC):
        raise ValueError("size too small")
    return MAGIC + b"\x00" * (size - 2 * len(MAGIC)) + MAGIC


def add_session(history, recordings: Path, session_id: str, started_at: int, *,
                segments: int = 2, seg_size: int = 100, status: str = "completed",
                corrupt=(), missing=(), incomplete=(), events: int = 1,
                params: int = 1) -> str:
    """Create a History session with real temporary MCAP files and rows."""

    recordings = Path(recordings)
    history.start_session(
        session_id, device_id="dev-1", build_id="build-1",
        started_at=started_at, folder=str(recordings))
    for ordinal in range(segments):
        suffix = ".mcap.incomplete" if ordinal in incomplete else ".mcap"
        name = f"{session_id}-{ordinal:04d}{suffix}"
        path = recordings / name
        if ordinal not in missing:
            data = (b"X" * seg_size) if ordinal in corrupt else mcap_bytes(seg_size)
            path.write_bytes(data)
            size = len(data)
        else:
            size = seg_size
        history.register_segment(
            session_id, ordinal, name, started_at=started_at + ordinal * 100,
            size_bytes=size, samples=1)
        history.finish_segment(
            session_id, ordinal, name=name,
            complete=ordinal not in incomplete, corrupt=False,
            size_bytes=size, samples=1,
            ended_at=started_at + ordinal * 100 + 100)
    for index in range(events):
        history.record_event(
            "note", session_id=session_id, ts_ms=started_at + 100 + index,
            text=f"retention test note {index}")
    for index in range(params):
        history.record_param(
            session_id, f"test.var{index}", before=index, requested=index + 1,
            readback=index + 1, result="verified", ts_ms=started_at + 200 + index)
    if status == "completed":
        history.finish_session(
            session_id, reason="done", stopped_at=started_at + 5000,
            incomplete=False, status="completed")
    elif status == "incomplete":
        history.finish_session(
            session_id, reason="unfinished", stopped_at=started_at + 5000,
            incomplete=True, status="incomplete")
    elif status == "stopped":
        history.finish_session(
            session_id, reason="stopped", stopped_at=started_at + 5000,
            incomplete=False, status="stopped")
    elif status != "recording":
        raise ValueError(f"unknown status: {status}")
    return session_id


def table_counts(store) -> dict[str, int]:
    tables = ("history_sessions", "history_segments", "history_events",
              "history_param_changes", "history_variables")
    return {
        table: store.db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        for table in tables
    }


def root_files(recordings: Path) -> set[str]:
    recordings = Path(recordings)
    return {item.name for item in recordings.iterdir() if item.is_file()}


def trash_files(recordings: Path) -> list[Path]:
    trash = Path(recordings) / TRASH_DIR_NAME
    if not trash.is_dir():
        return []
    return [item for item in trash.rglob("*") if item.is_file()]


def audit_events(path: Path) -> list[dict]:
    path = Path(path)
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]


class _ActiveRecorder:
    """Minimal Recorder-like object used to simulate a live writer."""

    def __init__(self, folder: Path, session: str | None, active: bool = True):
        self.folder = Path(folder)
        self.session = session
        self.active = active


class _ServiceCase(unittest.TestCase):
    def setUp(self):
        self._temp = tempfile.TemporaryDirectory(prefix="smartcar-retention-svc-")
        self.root = Path(self._temp.name).resolve()
        self.data = self.root / "data"
        self.data.mkdir()
        self.recordings = self.data / "recordings"
        self.recordings.mkdir()
        self.store = Store(self.data)
        self.history = History(self.store, self.recordings)
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        try:
            self.history.close()
        except Exception:
            pass
        try:
            self.store.db.close()
        except Exception:
            pass
        self._temp.cleanup()

    def settings(self, **overrides) -> Settings:
        base = dict(
            mode="host", data_dir=self.data, record_quota=1000,
            retention_min_free_bytes=0, keep_recent_sessions=2,
            retention_trigger_ratio=0.80, retention_target_ratio=0.70,
            retention_interval_seconds=300, retention_enabled=True,
            archive_required=False)
        base.update(overrides)
        return Settings(**base)

    def service(self, settings: Settings | None = None, **kwargs):
        settings = settings or self.settings()
        if "recorder" in kwargs:
            recorder = kwargs.pop("recorder")
        else:
            recorder = Recorder(
                self.recordings, 0, settings.record_quota, 60, 1 << 20,
                history=self.history)
        return RetentionService(self.history, recorder, settings, **kwargs)


class RetentionServiceQuotaTests(_ServiceCase):
    def test_no_pressure_keeps_everything_even_with_eligible_old_sessions(self):
        for index in range(1, 4):
            add_session(self.history, self.recordings, f"s{index}", T0 + index * 1000)
        settings = self.settings(
            record_quota=1_000_000_000, keep_recent_sessions=1)
        service = self.service(settings)
        before = table_counts(self.store)
        status = service.run_once()

        self.assertEqual(set(before), set(table_counts(self.store)))
        self.assertEqual(before, table_counts(self.store))
        self.assertEqual(len(root_files(self.recordings)), 6)
        self.assertEqual(status["schema"], STATUS_SCHEMA)
        self.assertEqual(status["enabled"], True)
        self.assertEqual(status["eligible"], 2)
        self.assertEqual(status["eligible_sessions"], ["s1", "s2"])
        self.assertEqual(status["eligible_bytes"], 400)
        self.assertEqual(status["selected"], 0)
        self.assertEqual(status["selected_sessions"], [])
        self.assertEqual(status["deleted"], 0)
        self.assertEqual(status["bytes"], 0)
        self.assertEqual(status["last_deleted"], 0)
        self.assertIs(status["triggered"], False)
        self.assertEqual(status["triggers"], {
            "quota_pressure": False, "disk_pressure": False, "age_expired": False})
        self.assertIsInstance(status["last_run"], int)
        self.assertIsInstance(status["free"], int)
        self.assertIsInstance(status["ratio"], float)
        self.assertAlmostEqual(status["ratio"], 600 / 1_000_000_000)
        self.assertEqual(status["used"], 600)
        self.assertEqual(status["quota"], 1_000_000_000)
        self.assertEqual(status["keep"], 1)
        self.assertEqual(status["error"], "")
        self.assertEqual(status["errors"], [])
        self.assertEqual(status["skipped"], [])
        self.assertEqual(status["runs"], 1)
        self.assertEqual(status["failed_runs"], 0)
        self.assertIs(status["running"], False)
        self.assertEqual(status["warning_codes"], [])
        self.assertEqual(status["policy"]["whole_sessions"], True)
        self.assertEqual(status["policy"]["archive_required"], False)
        self.assertEqual(status["policy"]["reclaim_ratio"], 0.80)
        self.assertEqual(status["policy"]["trigger_ratio"], 0.80)
        self.assertEqual(status["policy"]["target_ratio"], 0.70)
        events = audit_events(Path(settings.data_dir) / "retention-audit.jsonl")
        self.assertEqual([event["event"] for event in events], ["run"])
        self.assertEqual(events[0]["schema"], AUDIT_SCHEMA)
        self.assertIs(events[0]["ok"], True)
        self.assertEqual(events[0]["deleted"], 0)
        self.assertNotIn("files", events[0])

    def test_quota_pressure_deletes_oldest_completed_sessions_as_whole_units(self):
        for index in range(1, 6):
            add_session(self.history, self.recordings, f"s{index}", T0 + index * 100_000)
        settings = self.settings(
            record_quota=1000, keep_recent_sessions=2,
            retention_target_ratio=0.70)
        service = self.service(settings)
        audit_path = self.data / "retention-audit.jsonl"
        status = service.run_once()

        self.assertIs(status["triggered"], True)
        self.assertEqual(status["eligible"], 3)
        self.assertEqual(status["eligible_sessions"], ["s1", "s2", "s3"])
        self.assertEqual(status["selected"], 2)
        self.assertEqual(status["selected_sessions"], ["s1", "s2"])
        self.assertEqual(status["deleted"], 2)
        self.assertEqual(status["deleted_sessions"], ["s1", "s2"])
        self.assertEqual(status["last_deleted"], 2)
        self.assertEqual(status["last_deleted_bytes"], 400)
        self.assertEqual(status["last_bytes"], 400)
        self.assertEqual(status["bytes"], 400)
        self.assertEqual(status["deleted_bytes"], 400)
        self.assertEqual(status["error"], "")

        self.assertEqual(root_files(self.recordings), {
            "s3-0000.mcap", "s3-0001.mcap",
            "s4-0000.mcap", "s4-0001.mcap",
            "s5-0000.mcap", "s5-0001.mcap",
        })
        counts = table_counts(self.store)
        self.assertEqual(counts, {
            "history_sessions": 3, "history_segments": 6,
            "history_events": 12, "history_param_changes": 3,
            "history_variables": 0,
        })
        sessions = self.history.list_sessions(page_size=100)["sessions"]
        self.assertEqual({item["session_id"] for item in sessions}, {"s3", "s4", "s5"})
        with self.assertRaises(HistoryNotFoundError):
            self.history.get_session("s1")
        with self.assertRaises(HistoryNotFoundError):
            self.history.get_session("s2")
        self.assertEqual(self.history.query_events(session_id="s3")["total"], 4)
        self.assertEqual(self.history.query_params(session_id="s3")["total"], 1)
        self.assertEqual(self.history.stats()["sessions"]["total"], 3)
        self.assertEqual(trash_files(self.recordings), [])

        events = audit_events(audit_path)
        deleted = [event for event in events if event["event"] == "session_deleted"]
        self.assertEqual([event["session_id"] for event in deleted], ["s1", "s2"])
        self.assertEqual([event["files"] for event in deleted], [
            ["s1-0000.mcap", "s1-0001.mcap"],
            ["s2-0000.mcap", "s2-0001.mcap"],
        ])
        self.assertEqual([event["bytes"] for event in deleted], [200, 200])
        self.assertEqual(deleted[0]["rows"]["history_sessions"], 1)
        self.assertEqual(deleted[0]["rows"]["history_segments"], 2)
        self.assertEqual(deleted[0]["rows"]["history_events"], 4)
        self.assertEqual(deleted[0]["rows"]["history_param_changes"], 1)
        self.assertEqual(deleted[0]["rows"]["history_variables"], 0)
        self.assertEqual(events[-1]["event"], "run")
        self.assertEqual(events[-1]["deleted"], 2)

        # A second run is idempotent: usage is now 60 %, below the trigger.
        again = service.run_once()
        self.assertIs(again["triggered"], False)
        self.assertEqual(again["eligible"], 1)  # s3 is old but under threshold
        self.assertEqual(again["selected"], 0)
        self.assertEqual(again["last_deleted"], 0)
        self.assertEqual(again["deleted_sessions"], [])
        # "deleted"/"bytes" are cumulative; the last run's values are zero.
        self.assertEqual(again["deleted"], 2)
        self.assertEqual(again["bytes"], 400)  # cumulative bytes unchanged
        self.assertEqual(again["last_bytes"], 0)
        self.assertEqual(again["failed_runs"], 0)
        self.assertEqual(again["runs"], 2)
        self.assertEqual(table_counts(self.store)["history_sessions"], 3)
        self.assertEqual(root_files(self.recordings), {
            "s3-0000.mcap", "s3-0001.mcap",
            "s4-0000.mcap", "s4-0001.mcap",
            "s5-0000.mcap", "s5-0001.mcap",
        })

    def test_single_segment_old_sessions_are_deleted_in_whole_session_mode(self):
        for index in range(1, 6):
            add_session(self.history, self.recordings, f"s{index}",
                        T0 + index * 1000, segments=1, seg_size=200,
                        events=0, params=0)
        settings = self.settings(record_quota=1000, keep_recent_sessions=1)
        status = self.service(settings).run_once()

        self.assertEqual(status["deleted_sessions"], ["s1", "s2"])
        self.assertEqual(status["last_deleted"], 2)
        self.assertEqual(status["last_deleted_bytes"], 400)
        # The only (and therefore last) segment of each selected session is
        # removed together with its session row.
        self.assertEqual(root_files(self.recordings), {
            "s3-0000.mcap", "s4-0000.mcap", "s5-0000.mcap"})
        counts = table_counts(self.store)
        self.assertEqual(counts["history_sessions"], 3)
        self.assertEqual(counts["history_segments"], 3)
        self.assertEqual(counts["history_events"], 6)
        self.assertEqual(counts["history_param_changes"], 0)

    def test_recent_sessions_are_never_deleted(self):
        for index in range(1, 6):
            add_session(self.history, self.recordings, f"s{index}", T0 + index * 1000)
        settings = self.settings(
            record_quota=1000, keep_recent_sessions=3,
            retention_target_ratio=0.10)
        status = self.service(settings).run_once()

        self.assertEqual(status["eligible_sessions"], ["s1", "s2"])
        self.assertEqual(status["deleted_sessions"], ["s1", "s2"])
        self.assertEqual(root_files(self.recordings), {
            "s3-0000.mcap", "s3-0001.mcap",
            "s4-0000.mcap", "s4-0001.mcap",
            "s5-0000.mcap", "s5-0001.mcap",
        })
        sessions = self.history.list_sessions(page_size=100)["sessions"]
        self.assertEqual({item["session_id"] for item in sessions}, {"s3", "s4", "s5"})
        self.assertIn("quota_target_not_met", status["warning_codes"])
        self.assertEqual(status["error"], "")

    def test_active_recording_and_orphan_recording_are_protected(self):
        add_session(self.history, self.recordings, "s-active", T0,
                    segments=1, seg_size=100, incomplete=(0,), status="recording")
        for index in range(1, 5):
            add_session(self.history, self.recordings, f"s{index}",
                        T0 + index * 1000, segments=1, seg_size=200)
        settings = self.settings(
            record_quota=800, keep_recent_sessions=1,
            retention_target_ratio=0.10)
        recorder = _ActiveRecorder(self.recordings, "s1", active=True)
        status = self.service(settings, recorder=recorder).run_once()

        # s-active is protected by status=recording; s1 by the live recorder
        # session id; s4 by the recent window.  Only s2 and s3 are removed.
        self.assertEqual(status["eligible_sessions"], ["s2", "s3"])
        self.assertEqual(status["deleted_sessions"], ["s2", "s3"])
        self.assertEqual(root_files(self.recordings), {
            "s-active-0000.mcap.incomplete",
            "s1-0000.mcap", "s4-0000.mcap"})
        sessions = self.history.list_sessions(page_size=100)["sessions"]
        self.assertEqual({item["session_id"] for item in sessions},
                         {"s-active", "s1", "s4"})
        self.assertEqual(self.history.get_session("s-active")["status"], "recording")
        self.assertEqual(status["error"], "")

    def test_incomplete_damaged_and_missing_sessions_are_never_deleted(self):
        add_session(self.history, self.recordings, "incomp", T0 + 1000,
                    segments=1, status="incomplete")
        add_session(self.history, self.recordings, "stopped", T0 + 2000,
                    segments=1, status="stopped")
        add_session(self.history, self.recordings, "corrupt", T0 + 3000,
                    segments=1, corrupt=(0,))
        add_session(self.history, self.recordings, "missing", T0 + 4000,
                    segments=1, missing=(0,))
        add_session(self.history, self.recordings, "incomplete-seg", T0 + 5000,
                    segments=1, incomplete=(0,))
        add_session(self.history, self.recordings, "ok", T0 + 6000,
                    segments=1)
        add_session(self.history, self.recordings, "recent", T0 + 7000,
                    segments=1)
        settings = self.settings(
            record_quota=600, keep_recent_sessions=1,
            retention_target_ratio=0.10)
        status = self.service(settings).run_once()

        self.assertEqual(status["eligible_sessions"], ["ok"])
        self.assertEqual(status["deleted_sessions"], ["ok"])
        remaining = {"incomp", "stopped", "corrupt", "missing",
                     "incomplete-seg", "recent"}
        sessions = self.history.list_sessions(page_size=100)["sessions"]
        self.assertEqual({item["session_id"] for item in sessions}, remaining)
        self.assertEqual(root_files(self.recordings), {
            "incomp-0000.mcap", "stopped-0000.mcap",
            "corrupt-0000.mcap", "incomplete-seg-0000.mcap.incomplete",
            "recent-0000.mcap"})
        self.assertEqual(status["error"], "")
        self.assertEqual(status["skipped"], [])
        self.assertIn("quota_target_not_met", status["warning_codes"])

    def test_disk_pressure_triggers_cleanup(self):
        for index in range(1, 4):
            add_session(self.history, self.recordings, f"s{index}",
                        T0 + index * 1000)
        settings = self.settings(
            record_quota=10 ** 9, retention_min_free_bytes=10 ** 18,
            keep_recent_sessions=1, retention_target_ratio=0.70)
        status = self.service(settings).run_once()

        self.assertIs(status["triggered"], True)
        self.assertEqual(status["triggers"], {
            "quota_pressure": False, "disk_pressure": True, "age_expired": False})
        self.assertEqual(status["deleted_sessions"], ["s1", "s2"])
        self.assertEqual(root_files(self.recordings), {
            "s3-0000.mcap", "s3-0001.mcap"})
        self.assertIn("disk_target_not_met", status["warning_codes"])
        self.assertEqual(status["alert_level"], "critical")
        self.assertEqual(status["error"], "")
        self.assertEqual(status["quota"], 10 ** 9)

    def test_disabled_service_does_nothing(self):
        for index in range(1, 3):
            add_session(self.history, self.recordings, f"s{index}", T0 + index * 1000)
        settings = self.settings(
            record_quota=100, keep_recent_sessions=0,
            retention_enabled=False)
        service = self.service(settings)
        before = table_counts(self.store)
        files_before = root_files(self.recordings)

        status = service.run_once()
        self.assertEqual(status["enabled"], False)
        self.assertIsNone(status["last_run"])
        self.assertEqual(status["deleted"], 0)
        self.assertEqual(status["eligible"], 0)
        self.assertEqual(status["error"], "")
        self.assertEqual(table_counts(self.store), before)
        self.assertEqual(root_files(self.recordings), files_before)
        self.assertFalse((self.data / "retention-audit.jsonl").exists())

        async def run_it():
            await asyncio.wait_for(service.run(), timeout=2)

        asyncio.run(run_it())
        self.assertEqual(table_counts(self.store), before)
        self.assertEqual(root_files(self.recordings), files_before)
        self.assertIsNone(service.status()["last_run"])


class RetentionServiceSafetyTests(_ServiceCase):
    def test_path_traversal_and_absolute_names_are_rejected(self):
        outside = self.data / "outside.mcap"
        outside.write_bytes(mcap_bytes(100))
        outside2 = self.data / "outside2.mcap"
        outside2.write_bytes(mcap_bytes(100))
        for sid, name, target in (
                ("evil", "../outside.mcap", outside),
                ("evil-abs", str(outside2), outside2)):
            self.history.start_session(
                sid, device_id="dev-1", build_id="build-1",
                started_at=T0, folder=str(self.recordings))
            self.history.register_segment(
                sid, 0, name, started_at=T0, size_bytes=target.stat().st_size,
                samples=1)
            self.history.finish_segment(
                sid, 0, name=name, complete=True, corrupt=False,
                size_bytes=target.stat().st_size, samples=1, ended_at=T0 + 100)
            self.history.finish_session(
                sid, reason="done", stopped_at=T0 + 5000,
                incomplete=False, status="completed")
        add_session(self.history, self.recordings, "recent", T0 + 9000,
                    segments=1)
        settings = self.settings(
            record_quota=300, keep_recent_sessions=1,
            retention_target_ratio=0.10)
        service = self.service(settings)
        before = table_counts(self.store)
        status = service.run_once()

        self.assertEqual(status["deleted"], 0)
        self.assertEqual(status["error"], "")
        self.assertEqual(status["eligible_sessions"], ["evil", "evil-abs"])
        self.assertEqual(status["selected_sessions"], ["evil", "evil-abs"])
        self.assertEqual(status["skipped"], [
            {"session_id": "evil", "reason": "path_outside_recordings"},
            {"session_id": "evil-abs", "reason": "path_outside_recordings"},
        ])
        self.assertTrue(outside.exists())
        self.assertTrue(outside2.exists())
        self.assertEqual(outside.read_bytes(), mcap_bytes(100))
        self.assertEqual(table_counts(self.store), before)
        self.assertEqual(root_files(self.recordings), {"recent-0000.mcap"})
        self.assertEqual(trash_files(self.recordings), [])
        events = audit_events(self.data / "retention-audit.jsonl")
        skipped = [event for event in events if event["event"] == "session_skipped"]
        self.assertEqual(len(skipped), 2)
        self.assertTrue(all(event["reason"] == "path_outside_recordings"
                            for event in skipped))

    def test_stale_plan_is_skipped_when_a_new_segment_appears(self):
        add_session(self.history, self.recordings, "s1", T0 + 1000)
        add_session(self.history, self.recordings, "recent", T0 + 2000,
                    segments=1)
        state = {"done": False}

        def provider():
            if not state["done"]:
                state["done"] = True
                name = "s1-0002.mcap"
                (self.recordings / name).write_bytes(mcap_bytes(100))
                self.history.register_segment(
                    "s1", 2, name, started_at=T0 + 1200, size_bytes=100,
                    samples=1)
                self.history.finish_segment(
                    "s1", 2, name=name, complete=True, corrupt=False,
                    size_bytes=100, samples=1, ended_at=T0 + 1300)
            return None

        settings = self.settings(
            record_quota=300, keep_recent_sessions=1,
            retention_target_ratio=0.10)
        service = self.service(settings, archived_provider=provider)
        status = service.run_once()

        self.assertEqual(status["selected_sessions"], ["s1"])
        self.assertEqual(status["deleted"], 0)
        self.assertEqual(status["skipped"], [
            {"session_id": "s1", "reason": "plan_stale_segments"}])
        self.assertEqual(status["error"], "")
        self.assertEqual(root_files(self.recordings), {
            "s1-0000.mcap", "s1-0001.mcap", "s1-0002.mcap", "recent-0000.mcap"})
        self.assertEqual(len(self.history.get_session("s1")["segments"]), 3)
        self.assertEqual(table_counts(self.store)["history_sessions"], 2)
        self.assertEqual(trash_files(self.recordings), [])

    def test_db_failure_rolls_back_files_and_records_error(self):
        for index in range(1, 4):
            add_session(self.history, self.recordings, f"s{index}",
                        T0 + index * 1000)
        settings = self.settings(
            record_quota=600, keep_recent_sessions=1,
            retention_target_ratio=0.10)
        service = self.service(settings)
        before = table_counts(self.store)
        original = {name: (self.recordings / name).read_bytes()
                    for name in root_files(self.recordings)}
        with mock.patch.object(
                self.history, "purge_session",
                side_effect=sqlite3.OperationalError("disk I/O error")):
            status = service.run_once()

        self.assertEqual(status["deleted"], 0)
        self.assertEqual(status["deleted_sessions"], [])
        self.assertEqual(status["failed_runs"], 1)
        self.assertIn("disk I/O error", status["error"])
        self.assertEqual(len(status["errors"]), 2)
        self.assertEqual({item["session_id"] for item in status["errors"]},
                         {"s1", "s2"})
        self.assertEqual(table_counts(self.store), before)
        self.assertEqual(root_files(self.recordings), set(original))
        for name, data in original.items():
            self.assertEqual((self.recordings / name).read_bytes(), data)
        self.assertEqual(trash_files(self.recordings), [])
        events = audit_events(self.data / "retention-audit.jsonl")
        failed = [event for event in events if event["event"] == "session_failed"]
        self.assertEqual({event["session_id"] for event in failed}, {"s1", "s2"})
        self.assertIs(events[-1]["ok"], False)

        # Without the injected failure the next run removes both sessions.
        recovered = service.run_once()
        self.assertEqual(recovered["deleted_sessions"], ["s1", "s2"])
        self.assertEqual(recovered["error"], "")
        self.assertEqual(recovered["failed_runs"], 1)
        self.assertEqual(recovered["deleted"], 2)
        self.assertEqual(root_files(self.recordings), {
            "s3-0000.mcap", "s3-0001.mcap"})

    def test_refused_database_purge_restores_files(self):
        add_session(self.history, self.recordings, "s1", T0 + 1000)
        add_session(self.history, self.recordings, "recent", T0 + 2000,
                    segments=1)
        settings = self.settings(
            record_quota=300, keep_recent_sessions=1,
            retention_target_ratio=0.10)
        service = self.service(settings)
        before = table_counts(self.store)
        with mock.patch.object(
                self.history, "purge_session",
                return_value={"deleted": False, "session_id": "s1",
                              "reason": "segments_changed", "rows": {}}):
            status = service.run_once()

        self.assertEqual(status["deleted"], 0)
        self.assertEqual(status["skipped"], [
            {"session_id": "s1", "reason": "segments_changed"}])
        self.assertEqual(status["error"], "")
        self.assertEqual(table_counts(self.store), before)
        self.assertEqual(root_files(self.recordings), {
            "s1-0000.mcap", "s1-0001.mcap", "recent-0000.mcap"})
        self.assertEqual(trash_files(self.recordings), [])

    def test_partial_file_move_failure_restores_staged_files(self):
        for index in range(1, 4):
            add_session(self.history, self.recordings, f"s{index}",
                        T0 + index * 1000)
        settings = self.settings(
            record_quota=600, keep_recent_sessions=1,
            retention_target_ratio=0.10)
        service = self.service(settings)
        before = table_counts(self.store)
        original = {name: (self.recordings / name).read_bytes()
                    for name in root_files(self.recordings)}
        real_replace = os.replace
        forward_moves: list[str] = []

        def flaky_replace(source, destination):
            source_path, destination_path = Path(source), Path(destination)
            if (TRASH_DIR_NAME in destination_path.parts
                    and source_path.name.endswith(".mcap")):
                forward_moves.append(source_path.name)
                if len(forward_moves) % 2 == 0:
                    raise OSError("simulated move failure")
            return real_replace(source, destination)

        with mock.patch("smartcar_debug.retention_service.os.replace",
                        side_effect=flaky_replace):
            status = service.run_once()

        self.assertEqual(status["deleted"], 0)
        self.assertEqual(len(status["errors"]), 2)
        self.assertTrue(all("simulated move failure" in item["error"]
                            for item in status["errors"]))
        self.assertIn("simulated move failure", status["error"])
        self.assertEqual(table_counts(self.store), before)
        self.assertEqual(root_files(self.recordings), set(original))
        for name, data in original.items():
            self.assertEqual((self.recordings / name).read_bytes(), data)
        self.assertEqual(trash_files(self.recordings), [])

        # Retried without the failure, both sessions are removed cleanly.
        recovered = service.run_once()
        self.assertEqual(recovered["deleted_sessions"], ["s1", "s2"])
        self.assertEqual(recovered["error"], "")
        self.assertEqual(table_counts(self.store)["history_sessions"], 1)

    def test_archive_required_true_only_deletes_confirmed_sessions(self):
        for index in range(1, 5):
            add_session(self.history, self.recordings, f"s{index}",
                        T0 + index * 1000, segments=1, seg_size=200)
        archived: set[str] = set()
        settings = self.settings(
            record_quota=700, keep_recent_sessions=1,
            retention_target_ratio=0.10, archive_required=True)
        service = self.service(
            settings, archived_provider=lambda: ArchiveState(sessions=frozenset(archived)))
        before = table_counts(self.store)

        status = service.run_once()
        self.assertIs(status["triggered"], True)
        self.assertEqual(status["eligible"], 0)
        self.assertEqual(status["deleted"], 0)
        self.assertEqual(table_counts(self.store), before)
        self.assertEqual(status["error"], "")

        archived.add("s2")
        second = service.run_once()
        self.assertEqual(second["eligible_sessions"], ["s2"])
        self.assertEqual(second["deleted_sessions"], ["s2"])
        self.assertEqual(second["deleted"], 1)
        self.assertEqual(second["last_deleted"], 1)
        self.assertEqual(root_files(self.recordings), {
            "s1-0000.mcap", "s3-0000.mcap", "s4-0000.mcap"})
        self.assertIn("quota_target_not_met", second["warning_codes"])

        archived.clear()
        third = service.run_once()
        # 600 / 700 is still above the 80 % trigger, but nothing is archived.
        self.assertIs(third["triggered"], True)
        self.assertEqual(third["eligible"], 0)
        self.assertEqual(third["last_deleted"], 0)
        self.assertEqual(third["deleted"], 1)  # cumulative from the second run
        self.assertEqual(third["deleted_sessions"], [])
        self.assertEqual(third["bytes"], 200)  # cumulative from the second run
        self.assertEqual(third["error"], "")
        self.assertEqual(table_counts(self.store)["history_sessions"], 3)

    def test_archive_required_true_without_provider_never_deletes(self):
        add_session(self.history, self.recordings, "s1", T0 + 1000,
                    segments=1, seg_size=200)
        add_session(self.history, self.recordings, "s2", T0 + 2000,
                    segments=1, seg_size=200)
        settings = self.settings(
            record_quota=300, keep_recent_sessions=0,
            retention_target_ratio=0.10, archive_required=True)
        status = self.service(settings).run_once()
        self.assertIs(status["triggered"], True)
        self.assertEqual(status["eligible"], 0)
        self.assertEqual(status["deleted"], 0)
        self.assertEqual(root_files(self.recordings), {
            "s1-0000.mcap", "s2-0000.mcap"})
        self.assertEqual(status["error"], "")

    def test_trash_recovery_restores_uncommitted_and_purges_committed(self):
        add_session(self.history, self.recordings, "s1", T0 + 1000)
        add_session(self.history, self.recordings, "s2", T0 + 2000)
        trash_root = self.recordings / TRASH_DIR_NAME

        def stage(sid: str) -> None:
            directory = trash_root / f"{sid}-manual"
            directory.mkdir(parents=True)
            entries = []
            for ordinal in range(2):
                name = f"{sid}-{ordinal:04d}.mcap"
                size = (self.recordings / name).stat().st_size
                os.replace(self.recordings / name, directory / name)
                entries.append({"name": name, "size": size})
            manifest = {"schema": TRASH_SCHEMA, "session_id": sid,
                        "created_ms": T0, "files": entries, "state": "purging"}
            (directory / "manifest.json").write_text(
                json.dumps(manifest), encoding="utf-8")

        stage("s1")  # DB rows still exist: delete did not commit
        stage("s2")
        purged = self.history.purge_session("s2")  # DB commit happened
        self.assertTrue(purged["deleted"])
        service = self.service()

        report = service.recover_trash()
        self.assertEqual(report["restored"], ["s1"])
        self.assertEqual(report["purged"], ["s2"])
        self.assertEqual(report["errors"], [])
        self.assertEqual(root_files(self.recordings), {
            "s1-0000.mcap", "s1-0001.mcap"})
        self.assertEqual(trash_files(self.recordings), [])
        self.assertEqual(len(self.history.get_session("s1")["segments"]), 2)
        with self.assertRaises(HistoryNotFoundError):
            self.history.get_session("s2")
        self.assertEqual(table_counts(self.store)["history_sessions"], 1)

    def test_interrupted_run_skips_remaining_sessions(self):
        for index in range(1, 4):
            add_session(self.history, self.recordings, f"s{index}",
                        T0 + index * 1000)
        settings = self.settings(
            record_quota=600, keep_recent_sessions=1,
            retention_target_ratio=0.10)
        service = self.service(settings)
        service._stop.set()
        status = service.run_once()
        self.assertEqual(status["deleted"], 0)
        self.assertEqual(table_counts(self.store)["history_sessions"], 3)
        self.assertTrue(all(item["reason"] == "stopping"
                            for item in status["skipped"]))
        self.assertEqual(status["error"], "")


class HistoryPurgeSessionTests(_ServiceCase):
    def test_purge_session_is_transactional_and_guards_state(self):
        add_session(self.history, self.recordings, "s1", T0 + 1000)
        add_session(self.history, self.recordings, "s2", T0 + 2000)
        before = table_counts(self.store)

        wrong = self.history.purge_session(
            "s1", expected_segment_ordinals=[0])
        self.assertFalse(wrong["deleted"])
        self.assertEqual(wrong["reason"], "segments_changed")
        self.assertEqual(table_counts(self.store), before)
        missing = self.history.purge_session("no-such-session")
        self.assertFalse(missing["deleted"])
        self.assertEqual(missing["reason"], "session_missing")

        result = self.history.purge_session(
            "s1", expected_segment_ordinals=[0, 1])
        self.assertTrue(result["deleted"])
        self.assertEqual(result["rows"], {
            "history_param_changes": 1, "history_events": 4,
            "history_variables": 0, "history_segments": 2,
            "history_sessions": 1,
        })
        with self.assertRaises(HistoryNotFoundError):
            self.history.get_session("s1")
        self.assertEqual(len(self.history.get_session("s2")["segments"]), 2)
        self.assertEqual(self.history.list_sessions()["total"], 1)

        add_session(self.history, self.recordings, "recording", T0 + 3000,
                    status="recording")
        recording = self.history.purge_session("recording")
        self.assertFalse(recording["deleted"])
        self.assertEqual(recording["reason"], "not_completed")
        add_session(self.history, self.recordings, "incomplete", T0 + 4000,
                    status="incomplete")
        incomplete = self.history.purge_session("incomplete")
        self.assertFalse(incomplete["deleted"])
        self.assertEqual(incomplete["reason"], "not_completed")
        add_session(self.history, self.recordings, "bad-seg", T0 + 5000)
        self.store.db.execute(
            "UPDATE history_segments SET corrupt=1, complete=0 "
            "WHERE session_id='bad-seg'")
        self.store.db.commit()
        bad = self.history.purge_session("bad-seg")
        self.assertFalse(bad["deleted"])
        self.assertEqual(bad["reason"], "segments_not_healthy")
        self.assertEqual(self.history.list_sessions()["total"], 4)


class RetentionPeriodicRunTests(_ServiceCase):
    def test_run_once_immediately_then_periodically_and_stop(self):
        for index in range(1, 4):
            add_session(self.history, self.recordings, f"s{index}",
                        T0 + index * 1000, segments=1, seg_size=200)
        settings = self.settings(
            record_quota=600, keep_recent_sessions=1,
            retention_target_ratio=0.10,
            retention_interval_seconds=0.05)
        service = self.service(settings)

        async def scenario():
            task = asyncio.create_task(service.run())
            try:
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    status = service.status()
                    if status["last_run"] is not None and status["runs"] >= 2:
                        break
                    await asyncio.sleep(0.01)
                else:
                    self.fail("retention background task did not run twice")
                self.assertEqual(status["deleted"], 2)
                self.assertEqual(status["error"], "")
                self.assertIs(status["started"], True)
                service.request_stop()
                await asyncio.wait_for(task, timeout=3)
                self.assertIs(service.status()["running"], False)
            finally:
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

        asyncio.run(scenario())
        self.assertEqual(root_files(self.recordings), {"s3-0000.mcap"})
        self.assertEqual(table_counts(self.store)["history_sessions"], 1)


class RetentionPlannerWholeModeTests(unittest.TestCase):
    NOW = 2_000_000_000_000

    @staticmethod
    def session(sid, started, **overrides):
        item = {
            "session_id": sid, "started_at": started, "stopped_at": started + 5000,
            "status": "completed", "active": False, "unfinished": False,
            "incomplete": False, "device_id": "dev-1", "build_id": "build-1",
        }
        item.update(overrides)
        return item

    @staticmethod
    def segment(sid, ordinal, size=100, **overrides):
        item = {
            "session_id": sid, "ordinal": ordinal,
            "name": f"{sid}-{ordinal:04d}.mcap", "size_bytes": size,
            "samples": 0, "complete": True, "corrupt": False,
            "incomplete": False, "missing": False, "exists": True,
            "status": "complete", "started_at": None, "ended_at": None,
        }
        item.update(overrides)
        return item

    def policy(self, **overrides):
        base = dict(
            quota_bytes=1000, min_free_bytes=0, keep_recent_sessions=0,
            now_ms=self.NOW, disk_free_bytes=10 ** 9,
            reclaim_ratio=0.80, target_ratio=0.50,
            whole_sessions=True, archive_required=False)
        base.update(overrides)
        return RetentionPolicy(**base)

    @staticmethod
    def pair_ids(entries):
        return [(entry["session_id"], entry["ordinal"]) for entry in entries]

    def test_defaults_preserve_legacy_and_validation(self):
        default = RetentionPolicy()
        self.assertIs(default.archive_required, True)
        self.assertIs(default.whole_sessions, False)
        with self.assertRaises(RetentionValidationError):
            RetentionPolicy(archive_required=1)
        with self.assertRaises(RetentionValidationError):
            RetentionPolicy(whole_sessions="yes")

    def test_legacy_mode_keeps_single_segment_last_forever(self):
        sessions = [self.session("s1", self.NOW - 10_000)]
        segments = [self.segment("s1", 0, 300)]
        legacy = self.policy(
            whole_sessions=False, archive_required=False, quota_bytes=100)
        plan = legacy.plan(sessions, segments, apply=True)
        self.assertEqual(self.pair_ids(plan["delete_candidates"]), [])
        self.assertEqual(self.pair_ids(plan["pending_delete"]), [])
        self.assertNotIn("whole_eligible", plan)
        whole = self.policy(quota_bytes=100).plan(sessions, segments, apply=True)
        self.assertEqual(self.pair_ids(whole["delete_candidates"]), [("s1", 0)])
        self.assertEqual(self.pair_ids(whole["pending_delete"]), [("s1", 0)])
        self.assertIs(whole["delete_candidates"][0]["whole_session"], True)
        self.assertEqual(whole["counts"]["selected_sessions"], 1)
        self.assertEqual(whole["counts"]["whole_eligible_sessions"], 1)
        self.assertEqual(whole["whole_eligible"][0]["session_id"], "s1")

    def test_whole_mode_selects_old_sessions_as_units_including_last_segment(self):
        sessions = [self.session(f"s{index}", self.NOW - 10_000 + index * 1000)
                    for index in range(1, 4)]
        segments = []
        for index in range(1, 4):
            segments.extend([self.segment(f"s{index}", 0, 300),
                             self.segment(f"s{index}", 1, 300)])
        plan = self.policy(
            quota_bytes=100, keep_recent_sessions=1,
            target_ratio=0.50).plan(sessions, segments, apply=True)
        self.assertEqual(self.pair_ids(plan["delete_candidates"]), [
            ("s1", 0), ("s1", 1), ("s2", 0), ("s2", 1)])
        self.assertEqual(self.pair_ids(plan["pending_delete"]), [
            ("s1", 0), ("s1", 1), ("s2", 0), ("s2", 1)])
        self.assertEqual(plan["estimated_freed_bytes"], 1200)
        self.assertEqual(plan["counts"]["selected_sessions"], 2)
        self.assertEqual(plan["counts"]["whole_eligible_sessions"], 2)
        self.assertEqual([item["session_id"] for item in plan["whole_eligible"]],
                         ["s1", "s2"])
        self.assertEqual(
            {item["session_id"] for item in plan["must_keep"]}, {"s3"})
        self.assertEqual(plan["retained"], [])
        self.assertFalse(plan["executed"])

    def test_whole_mode_guards_incomplete_active_damaged_and_recent(self):
        sessions = [
            self.session("ok", self.NOW - 100_000),
            self.session("flagged-incomplete", self.NOW - 90_000, incomplete=True),
            self.session("stopped", self.NOW - 80_000, status="stopped"),
            self.session("failed", self.NOW - 70_000, status="failed"),
            self.session("recording", self.NOW - 60_000, status="recording",
                         stopped_at=None),
            self.session("active-flag", self.NOW - 50_000, active=True),
            self.session("corrupt", self.NOW - 40_000),
            self.session("missing", self.NOW - 30_000),
            self.session("unnamed", self.NOW - 20_000),
            self.session("recent", self.NOW - 10_000),
        ]
        segments = []
        for entry in sessions:
            sid = entry["session_id"]
            if sid == "corrupt":
                segments.append(self.segment(sid, 0, 100, corrupt=True))
            elif sid == "missing":
                segments.append(self.segment(
                    sid, 0, 100, missing=True, exists=False, complete=False,
                    status="missing"))
            elif sid == "unnamed":
                segments.append(self.segment(sid, 0, 100, name=""))
            else:
                segments.extend([self.segment(sid, 0, 100),
                                 self.segment(sid, 1, 100)])
        plan = self.policy(
            quota_bytes=1000, keep_recent_sessions=1,
            target_ratio=0.10).plan(sessions, segments, apply=True)
        self.assertEqual([item["session_id"] for item in plan["whole_eligible"]],
                         ["ok"])
        self.assertEqual(self.pair_ids(plan["delete_candidates"]),
                         [("ok", 0), ("ok", 1)])
        # None of the protected sessions loses any segment.
        selected_sessions = {entry["session_id"] for entry in plan["delete_candidates"]}
        for entry in sessions:
            if entry["session_id"] != "ok":
                self.assertNotIn(entry["session_id"], selected_sessions)
        self.assertIn("quota_target_not_met",
                      {warning["code"] for warning in plan["warnings"]})
        keep_reasons = {}
        for item in plan["must_keep"]:
            keep_reasons.setdefault(item["session_id"], set()).update(item["reasons"])
        self.assertIn("active_recording", keep_reasons["recording"])
        self.assertIn("active_recording", keep_reasons["active-flag"])
        self.assertIn("recent_session", keep_reasons["recent"])
        self.assertIn("damaged", keep_reasons["corrupt"])
        self.assertIn("missing", keep_reasons["missing"])
        self.assertIn("missing_name", keep_reasons["unnamed"])

    def test_whole_mode_no_pressure_lists_eligible_but_selects_nothing(self):
        sessions = [self.session("s1", self.NOW - 20_000),
                    self.session("s2", self.NOW - 10_000)]
        segments = [self.segment("s1", 0), self.segment("s1", 1),
                    self.segment("s2", 0), self.segment("s2", 1)]
        plan = self.policy(
            quota_bytes=10 ** 9, keep_recent_sessions=0,
            target_ratio=0.50).plan(sessions, segments, apply=True)
        self.assertEqual(self.pair_ids(plan["delete_candidates"]), [])
        self.assertEqual(self.pair_ids(plan["pending_delete"]), [])
        self.assertEqual([item["session_id"] for item in plan["whole_eligible"]],
                         ["s1", "s2"])
        self.assertEqual(plan["counts"]["whole_eligible_sessions"], 2)
        self.assertEqual(plan["counts"]["selected_sessions"], 0)
        self.assertEqual(self.pair_ids(plan["retained"]), [
            ("s1", 0), ("s2", 0)])
        self.assertTrue(all(item["reason"] == "cleanup_not_triggered"
                            for item in plan["retained"]))
        self.assertEqual(plan["triggers"], {
            "quota_pressure": False, "disk_pressure": False, "age_expired": False})

    def test_whole_mode_archive_required_filters_unarchived_sessions(self):
        sessions = [self.session("s1", self.NOW - 30_000),
                    self.session("s2", self.NOW - 20_000),
                    self.session("s3", self.NOW - 10_000)]
        segments = []
        for index in range(1, 4):
            segments.extend([self.segment(f"s{index}", 0, 200),
                             self.segment(f"s{index}", 1, 200)])
        policy = self.policy(
            quota_bytes=500, keep_recent_sessions=0,
            target_ratio=0.50, archive_required=True)
        blocked = policy.plan(sessions, segments, apply=True)
        self.assertEqual(blocked["whole_eligible"], [])
        self.assertEqual(self.pair_ids(blocked["delete_candidates"]), [])
        self.assertIn("unarchived",
                      {reason for item in blocked["must_keep"]
                       for reason in item["reasons"]})
        self.assertIs(blocked["triggers"]["quota_pressure"], True)

        archived = policy.plan(
            sessions, segments, archived=ArchiveState(sessions={"s1", "s2"}),
            apply=True)
        self.assertEqual([item["session_id"] for item in archived["whole_eligible"]],
                         ["s1", "s2"])
        self.assertEqual(self.pair_ids(archived["delete_candidates"]), [
            ("s1", 0), ("s1", 1), ("s2", 0), ("s2", 1)])
        reasons = {item["session_id"]: set(item["reasons"])
                   for item in archived["must_keep"]}
        self.assertIn("unarchived", reasons["s3"])
        self.assertNotIn("s1", reasons)

        # archive_required=False lifts the unarchived block altogether.
        open_policy = self.policy(
            quota_bytes=500, keep_recent_sessions=0,
            target_ratio=0.50, archive_required=False)
        opened = open_policy.plan(sessions, segments, apply=True)
        self.assertEqual([item["session_id"] for item in opened["whole_eligible"]],
                         ["s1", "s2", "s3"])
        self.assertEqual(self.pair_ids(opened["delete_candidates"]), [
            ("s1", 0), ("s1", 1), ("s2", 0), ("s2", 1), ("s3", 0), ("s3", 1)])
        self.assertFalse(any("unarchived" in item["reasons"]
                             for item in opened["must_keep"]))

    def test_partial_selection_keeps_other_sessions_whole(self):
        sessions = [self.session(f"s{index}", self.NOW - 40_000 + index * 1000)
                    for index in range(1, 5)]
        segments = []
        for index in range(1, 5):
            segments.extend([self.segment(f"s{index}", 0, 100),
                             self.segment(f"s{index}", 1, 100)])
        plan = self.policy(
            quota_bytes=1000, keep_recent_sessions=1,
            target_ratio=0.70).plan(sessions, segments, apply=True)
        # used=800, target=700: only s1 (200) is needed -> 600 <= 700.
        self.assertEqual(self.pair_ids(plan["delete_candidates"]), [
            ("s1", 0), ("s1", 1)])
        self.assertEqual(plan["counts"]["selected_sessions"], 1)
        self.assertEqual(self.pair_ids(plan["retained"]),
                         [("s2", 0), ("s3", 0)])
        # It is never allowed to select only some segments of s2/s3: their
        # last segments stay in must_keep and their first segments are only
        # retained until later pressure reaches the whole-session target.
        self.assertTrue(any(item["session_id"] == "s2"
                            and item["ordinal"] == 1
                            and "last_segment" in item["reasons"]
                            for item in plan["must_keep"]))
        self.assertTrue(any(item["session_id"] == "s3"
                            and item["ordinal"] == 1
                            and "last_segment" in item["reasons"]
                            for item in plan["must_keep"]))
        # With a lower target all three eligible old sessions go as units.
        small = self.policy(
            quota_bytes=1000, keep_recent_sessions=1,
            target_ratio=0.10).plan(sessions, segments, apply=True)
        self.assertEqual(self.pair_ids(small["delete_candidates"]), [
            ("s1", 0), ("s1", 1), ("s2", 0), ("s2", 1), ("s3", 0), ("s3", 1)])
        self.assertEqual(small["retained"], [])
        self.assertEqual({item["session_id"] for item in small["must_keep"]},
                         {"s4"})


class RetentionSettingsTests(unittest.TestCase):
    def test_retention_defaults(self):
        settings = Settings()
        self.assertIs(settings.retention_enabled, True)
        self.assertEqual(settings.keep_recent_sessions, 10)
        self.assertEqual(settings.retention_interval_seconds, 300)
        self.assertEqual(settings.retention_trigger_ratio, 0.80)
        self.assertEqual(settings.retention_target_ratio, 0.70)
        self.assertEqual(settings.retention_min_free_bytes, 4 * 1024 ** 3)
        self.assertIs(settings.archive_required, False)
        # Separate from the Recorder's own 1 GiB minimum-free stop threshold.
        self.assertEqual(settings.record_min_free, 1024 ** 3)
        self.assertNotEqual(settings.retention_min_free_bytes,
                            settings.record_min_free)

    def test_toml_retention_table_maps_to_settings(self):
        with tempfile.TemporaryDirectory(prefix="smartcar-retention-toml-") as temp:
            root = Path(temp)
            path = root / "edge.toml"
            path.write_text(
                'mode = "host"\n'
                f'data_dir = "{root.as_posix()}/data"\n'
                "[retention]\n"
                "enabled = false\n"
                "keep_recent_sessions = 5\n"
                "interval_seconds = 30\n"
                "trigger_ratio = 0.90\n"
                "target_ratio = 0.60\n"
                "min_free_bytes = 123456789\n"
                "archive_required = true\n",
                encoding="utf-8")
            settings = Settings.load(path)
            self.assertIs(settings.retention_enabled, False)
            self.assertEqual(settings.keep_recent_sessions, 5)
            self.assertEqual(settings.retention_interval_seconds, 30)
            self.assertEqual(settings.retention_trigger_ratio, 0.90)
            self.assertEqual(settings.retention_target_ratio, 0.60)
            self.assertEqual(settings.retention_min_free_bytes, 123456789)
            self.assertIs(settings.archive_required, True)
            self.assertEqual(settings.data_dir, root / "data")

            bad = root / "bad.toml"
            bad.write_text('mode = "host"\n[retention]\nunknown = 1\n',
                           encoding="utf-8")
            with self.assertRaises(ValueError):
                Settings.load(bad)
            duplicate = root / "dup.toml"
            duplicate.write_text(
                'mode = "host"\nkeep_recent_sessions = 3\n'
                "[retention]\nkeep_recent_sessions = 4\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                Settings.load(duplicate)

    def test_invalid_retention_settings_are_rejected(self):
        for overrides in (
                {"keep_recent_sessions": -1},
                {"keep_recent_sessions": True},
                {"retention_interval_seconds": 0},
                {"retention_interval_seconds": -5},
                {"retention_target_ratio": 0.9, "retention_trigger_ratio": 0.8},
                {"retention_trigger_ratio": 1.5},
                {"retention_target_ratio": 0},
                {"retention_min_free_bytes": -1},
                {"retention_enabled": 1},
                {"archive_required": "yes"}):
            with self.subTest(overrides=overrides):
                with self.assertRaises(ValueError):
                    Settings(**overrides)


class RetentionApiTests(unittest.TestCase):
    def test_status_route_is_read_only_anonymous_and_keeps_capabilities(self):
        with tempfile.TemporaryDirectory(prefix="smartcar-retention-api-") as temp:
            root = Path(temp).resolve()
            data = root / "data"
            recordings = data / "recordings"
            recordings.mkdir(parents=True)
            store = Store(data)
            history = History(store, recordings)
            for index in range(1, 4):
                add_session(history, recordings, f"s{index}",
                            T0 + index * 1000, segments=1, seg_size=100)
            history.close()
            store.db.close()
            settings = Settings(
                mode="host", data_dir=data, demo=False, record_quota=300,
                retention_min_free_bytes=0, keep_recent_sessions=1,
                retention_interval_seconds=60, retention_trigger_ratio=0.80,
                retention_target_ratio=0.50, retention_enabled=True,
                archive_required=False)
            app = create_app(settings)
            with TestClient(app, raise_server_exceptions=False) as client:
                deadline = time.monotonic() + 10
                status = None
                while time.monotonic() < deadline:
                    status = client.get("/api/v1/retention").json()
                    if status.get("last_run") is not None and not status.get("running"):
                        break
                    time.sleep(0.02)
                self.assertIsNotNone(status)
                self.assertIsInstance(status["last_run"], int)
                self.assertEqual(status["enabled"], True)
                self.assertEqual(status["keep"], 1)
                self.assertEqual(status["quota"], 300)
                self.assertEqual(status["deleted"], 2)
                self.assertEqual(status["deleted_sessions"], ["s1", "s2"])
                self.assertEqual(status["last_deleted"], 2)
                self.assertEqual(status["bytes"], 200)
                self.assertEqual(status["last_bytes"], 200)
                self.assertIsInstance(status["free"], int)
                self.assertAlmostEqual(status["ratio"], 1 / 3)
                self.assertIsInstance(status["policy"], dict)
                self.assertIs(status["policy"]["whole_sessions"], True)
                self.assertEqual(status["error"], "")
                self.assertEqual(status["schema"], STATUS_SCHEMA)

                response = client.get("/api/v1/retention")
                self.assertEqual(response.status_code, 200)
                updated = client.post("/api/v1/retention", json={"keep_recent_sessions": 2})
                self.assertEqual(updated.status_code, 200, updated.text)
                self.assertEqual(updated.json()["keep"], 2)
                self.assertEqual(root_files(recordings), {"s3-0000.mcap"})
                events = audit_events(data / "retention-audit.jsonl")
                self.assertTrue(any(event["event"] == "session_deleted"
                                    for event in events))

                health = client.get("/api/v1/health").json()
                links = ["mock"] if settings.demo else ["serial"]
                if settings.mode == "host" and not settings.demo:
                    links.append("uart")
                self.assertEqual(len(health["capabilities"]), 17 + len(links))
                self.assertNotIn("retention", health["capabilities"])
                self.assertEqual(health["capabilities"], [
                    "indexes", *links,
                    "workbench", "workspace" if settings.mode == "host" else "vehicle",
                    "schemes", "groups", "demand", "flash_records", "flash_boot_list",
                    "scheme_export", "scheme_import", "reconnect",
                    "vofa_selection", "managed_recover", "log_groups",
                    "annotations", "triggers", "annotation_ai"])


if __name__ == "__main__":
    unittest.main()
