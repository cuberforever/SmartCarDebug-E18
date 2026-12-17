"""Automatic retention service for long-running SmartCar recordings.

The pure planner in :mod:`smartcar_debug.retention` decides *which* old
sessions may be removed; this module is the small, conservative executor that
the gateway starts from its lifespan.

Safety contract
---------------

* The planner runs in ``whole_sessions=True`` mode: only sessions that are
  inactive, outside the most recent ``keep_recent_sessions`` sessions,
  ``status="completed"`` with ``incomplete=False`` and a ``stopped_at``
  timestamp, whose every segment is present, complete, healthy and named (and,
  when ``archive_required=True``, confirmed archived), are selected.  A
  selected session is removed as one unit; **its last segment is deleted too**.
* Immediately before touching a session the executor reloads it from History
  and re-checks status, activity, recency, segment set/size/health, the
  recordings folder and every path.  The plan is only a candidate list; stale
  plans are skipped, never forced.
* Files are first moved (same-filesystem ``os.replace``) into a private
  ``.retention-trash`` directory under the recordings root, then all History
  rows are deleted in one SQLite transaction.  If anything fails, the
  transaction is rolled back and the files are moved back, so a target is
  either fully deleted or fully preserved.  A crash between the two phases is
  repaired on the next run by :meth:`RetentionService.recover_trash`.
* Only files named ``<session_id>-<ordinal>.mcap`` that resolve to regular
  files directly inside the configured recordings directory are accepted.
  Absolute paths, ``..`` traversal, separators, symlinks and unknown files
  under the session prefix are rejected.
* ``archive_required=False`` (the deployment default) explicitly allows old,
  unarchived sessions to be deleted.  This is a data-loss trade-off: important
  recordings must be archived on the PC first or protected with
  ``archive_required=True`` / a larger ``keep_recent_sessions``.
* Deletions are audited: structured JSON lines are appended to
  ``<data_dir>/retention-audit.jsonl`` (best effort) and summaries are logged
  to ``smartcar_debug.retention``.  The read-only status is exposed as
  ``GET /api/v1/retention``; no remote delete endpoint exists.
"""

from __future__ import annotations

import asyncio
import copy
from dataclasses import asdict
import json
import logging
import os
from pathlib import Path
import re
import shutil
import sqlite3
import threading
import time
from typing import Any, Callable, Mapping
from uuid import uuid4

from .history import HistoryNotFoundError
from .retention import ArchiveState, RetentionPolicy

__all__ = ["RetentionService", "STATUS_SCHEMA", "TRASH_DIR_NAME", "AUDIT_SCHEMA"]

STATUS_SCHEMA = "smartcar.retention.status.v1"
AUDIT_SCHEMA = "smartcar.retention.audit.v1"
TRASH_SCHEMA = "smartcar.retention.trash.v1"
TRASH_DIR_NAME = ".retention-trash"

_SAFE_SESSION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_SAFE_SEGMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*\.mcap$")


class _Abort(Exception):
    """A safe, expected reason to skip a session mid-deletion."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _default_disk_free(folder: Path) -> int:
    path = Path(folder)
    while not path.exists() and path != path.parent:
        path = path.parent
    return shutil.disk_usage(path).free


def _static_policy(settings) -> dict[str, Any]:
    trigger = float(settings.retention_trigger_ratio)
    warn = min(0.80, trigger)
    high = max(warn, min(0.90, trigger))
    return {
        "quota_bytes": int(settings.record_quota),
        "min_free_bytes": int(settings.retention_min_free_bytes),
        "keep_recent_sessions": int(settings.keep_recent_sessions),
        "max_age_ms": None,
        "warn_ratio": warn,
        "high_ratio": high,
        "critical_ratio": max(high, 1.0),
        "reclaim_ratio": trigger,
        "trigger_ratio": trigger,
        "target_ratio": float(settings.retention_target_ratio),
        "disk_warn_free_bytes": None,
        "target_free_bytes": int(settings.retention_min_free_bytes),
        "archive_grace_ms": 0,
        "allow_damaged_delete": False,
        "archive_required": bool(settings.archive_required),
        "whole_sessions": True,
    }


def _initial_status(settings) -> dict[str, Any]:
    return {
        "schema": STATUS_SCHEMA,
        "enabled": bool(settings.retention_enabled),
        "started": False,
        "running": False,
        "interval_seconds": float(settings.retention_interval_seconds),
        "keep": int(settings.keep_recent_sessions),
        "quota": int(settings.record_quota),
        "archive_required": bool(settings.archive_required),
        "whole_sessions": True,
        "last_run": None,
        "last_run_started": None,
        "last_run_duration_ms": None,
        "runs": 0,
        "failed_runs": 0,
        "triggered": None,
        "triggers": None,
        "eligible": 0,
        "eligible_sessions": [],
        "eligible_bytes": 0,
        "selected": 0,
        "selected_sessions": [],
        "selected_bytes": 0,
        "deleted": 0,
        "deleted_bytes": 0,
        "bytes": 0,
        "last_deleted": 0,
        "last_deleted_bytes": 0,
        "last_bytes": 0,
        "deleted_sessions": [],
        "skipped": [],
        "errors": [],
        "free": None,
        "used": None,
        "ratio": None,
        "alert_level": None,
        "policy": _static_policy(settings),
        "warning_codes": [],
        "warning_count": 0,
        "error": "",
        "audit_error": "",
        "recovered": None,
    }


class RetentionService:
    """Background automatic-retention runner and executor.

    Create it with the shared :class:`~smartcar_debug.history.History` and
    :class:`~smartcar_debug.recording.Recorder`; the gateway's lifespan starts
    :meth:`run` as an asyncio task.  ``run_once`` is synchronous and may also
    be called directly by tests or an operator tool; it never raises for a
    failed run (the failure is reported through the returned status).
    """

    def __init__(self, history, recorder, settings, *, now_ms=None, disk_free=None,
                 archived_provider=None, audit_path=None, logger=None):
        if history is None or recorder is None:
            raise TypeError("RetentionService 需要 History 与 Recorder")
        self.history = history
        self.recorder = recorder
        self.settings = settings
        self.enabled = bool(settings.retention_enabled)
        self.interval = float(settings.retention_interval_seconds)
        self._values = {
            "record_quota": int(settings.record_quota),
            "retention_min_free_bytes": int(settings.retention_min_free_bytes),
            "keep_recent_sessions": int(settings.keep_recent_sessions),
            "retention_trigger_ratio": float(settings.retention_trigger_ratio),
            "retention_target_ratio": float(settings.retention_target_ratio),
            "archive_required": bool(settings.archive_required),
        }
        self.folder = Path(recorder.folder).resolve()
        self.audit_path = (Path(audit_path) if audit_path is not None
                           else Path(settings.data_dir) / "retention-audit.jsonl")
        self._now: Callable[[], int] = now_ms or (lambda: time.time_ns() // 1_000_000)
        self._disk_free: Callable[[Path], int] = disk_free or _default_disk_free
        self._archived_provider = archived_provider
        self._logger = logger or logging.getLogger("smartcar_debug.retention")
        self._run_lock = threading.Lock()
        self._state_lock = threading.RLock()
        self._audit_lock = threading.Lock()
        self._stop = asyncio.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._audit_error = ""
        self._status = _initial_status(settings)

    # -- lifecycle -----------------------------------------------------------

    async def run(self):
        """Run once immediately, then every ``retention_interval_seconds``.

        Stops promptly after :meth:`request_stop`; a run already in progress is
        allowed to finish (and skips remaining sessions once stop is set).
        """

        if not self.enabled:
            return
        self._loop = asyncio.get_running_loop()
        with self._state_lock:
            self._status["started"] = True
        try:
            while not self._stop.is_set():
                try:
                    await asyncio.to_thread(self.run_once)
                except asyncio.CancelledError:
                    raise
                except Exception:  # pragma: no cover - run_once already catches
                    self._logger.exception("retention 后台任务异常")
                if self._stop.is_set():
                    break
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=self.interval)
                except TimeoutError:
                    pass
        finally:
            self._loop = None

    def request_stop(self) -> None:
        """Ask :meth:`run` to stop; safe to call from the event-loop thread."""

        loop = self._loop
        if loop is not None and loop.is_running():
            try:
                loop.call_soon_threadsafe(self._stop.set)
                return
            except RuntimeError:
                pass
        self._stop.set()

    # -- status --------------------------------------------------------------

    @classmethod
    def static_status(cls, settings) -> dict[str, Any]:
        """Status shape used before the lifespan has created the service."""

        return _initial_status(settings)

    def status(self) -> dict[str, Any]:
        """JSON-safe copy of the current status (read-only)."""

        with self._state_lock:
            return copy.deepcopy(self._status)

    def update_policy(self, patch: Mapping[str, Any]) -> dict[str, Any]:
        """Apply a validated runtime retention policy without rewriting settings."""

        if not isinstance(patch, Mapping):
            raise ValueError("保留策略必须是对象")
        aliases = {
            "enabled": "enabled",
            "interval_seconds": "interval_seconds",
            "keep_recent_sessions": "keep_recent_sessions",
            "record_quota": "record_quota",
            "min_free_bytes": "min_free_bytes",
            "trigger_ratio": "trigger_ratio",
            "target_ratio": "target_ratio",
            "archive_required": "archive_required",
        }
        unknown = sorted(set(patch) - set(aliases))
        if unknown:
            raise ValueError("未知保留策略字段：" + "、".join(unknown))
        values = dict(self._values)
        enabled, interval = self.enabled, self.interval
        for raw_name, value in patch.items():
            name = aliases[raw_name]
            if name in {"enabled", "archive_required"}:
                if type(value) is not bool:
                    raise ValueError(f"{raw_name} 必须是布尔值")
                if name == "enabled":
                    enabled = value
                else:
                    values["archive_required"] = value
            elif name == "interval_seconds":
                if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
                    raise ValueError("interval_seconds 必须是正数")
                interval = float(value)
            elif name in {"keep_recent_sessions", "record_quota", "min_free_bytes"}:
                if isinstance(value, bool) or type(value) is not int or value < 0:
                    raise ValueError(f"{raw_name} 必须是非负整数")
                key = {
                    "keep_recent_sessions": "keep_recent_sessions",
                    "record_quota": "record_quota",
                    "min_free_bytes": "retention_min_free_bytes",
                }[name]
                values[key] = value
            else:
                if (isinstance(value, bool) or not isinstance(value, (int, float))
                        or not 0 < float(value) <= 1):
                    raise ValueError(f"{raw_name} 必须在 (0, 1] 内")
                values["retention_trigger_ratio" if name == "trigger_ratio"
                       else "retention_target_ratio"] = float(value)
        if values["retention_target_ratio"] > values["retention_trigger_ratio"]:
            raise ValueError("target_ratio 不能大于 trigger_ratio")
        with self._state_lock:
            self.enabled = enabled
            self.interval = interval
            self._values = values
            self._status.update(
                enabled=self.enabled,
                interval_seconds=self.interval,
                keep=int(values["keep_recent_sessions"]),
                quota=int(values["record_quota"]),
                archive_required=bool(values["archive_required"]),
                policy=asdict(self._policy()),
            )
            return copy.deepcopy(self._status)

    def policy_settings(self) -> dict[str, Any]:
        """Return the effective runtime policy in update_policy() input shape."""

        with self._state_lock:
            return {
                "enabled": self.enabled,
                "interval_seconds": self.interval,
                "keep_recent_sessions": int(self._values["keep_recent_sessions"]),
                "record_quota": int(self._values["record_quota"]),
                "min_free_bytes": int(self._values["retention_min_free_bytes"]),
                "trigger_ratio": float(self._values["retention_trigger_ratio"]),
                "target_ratio": float(self._values["retention_target_ratio"]),
                "archive_required": bool(self._values["archive_required"]),
            }

    # -- one run -------------------------------------------------------------

    def run_once(self) -> dict[str, Any]:
        """Plan and execute one retention pass, returning the fresh status."""

        try:
            return self._run_once()
        finally:
            # ``run_once`` usually runs in a worker thread via asyncio.to_thread;
            # close the History companion connection that thread opened so the
            # SQLite/WAL handles do not outlive the run.
            try:
                self.history.release_thread_connection()
            except Exception:
                pass

    def _run_once(self) -> dict[str, Any]:
        with self._run_lock:
            if not self.enabled:
                return self.status()
            started = int(self._now())
            run_id = f"{started}-{uuid4().hex[:8]}"
            with self._state_lock:
                self._status["running"] = True
            try:
                result = self._execute(run_id, started)
                error = ""
                if result.get("errors"):
                    error = "; ".join(
                        f"{item.get('session_id', '?')}: "
                        f"{item.get('error') or item.get('reason') or 'failed'}"
                        for item in result["errors"]
                    )
                result["error"] = error
            except Exception as exc:
                self._logger.exception("retention 运行失败")
                error = f"{type(exc).__name__}: {exc}"
                result = {
                    "run_id": run_id, "triggered": False, "eligible": 0,
                    "eligible_sessions": [], "eligible_bytes": 0, "selected": 0,
                    "selected_sessions": [], "selected_bytes": 0,
                    "deleted": 0, "deleted_bytes": 0, "deleted_sessions": [],
                    "skipped": [], "errors": [], "error": error,
                }
            finished = int(self._now())
            result["duration_ms"] = max(0, finished - started)
            result["finished_at"] = finished
            self._update_status(result, started, finished, error)
            try:
                self._audit({
                    "schema": AUDIT_SCHEMA,
                    "ts": finished,
                    "event": "run",
                    "ok": not error,
                    "run_id": run_id,
                    "duration_ms": result["duration_ms"],
                    "triggered": bool(result.get("triggered")),
                    "eligible": int(result.get("eligible") or 0),
                    "selected": int(result.get("selected") or 0),
                    "deleted": int(result.get("deleted") or 0),
                    "deleted_bytes": int(result.get("deleted_bytes") or 0),
                    "deleted_sessions": list(result.get("deleted_sessions") or []),
                    "skipped": list(result.get("skipped") or []),
                    "skipped_count": len(result.get("skipped") or []),
                    "errors": list(result.get("errors") or []),
                    "error": error,
                    "free": result.get("free"),
                    "ratio": result.get("ratio"),
                    "warning_codes": list(result.get("warning_codes") or []),
                })
            except Exception:  # pragma: no cover - _audit is best effort
                pass
            with self._state_lock:
                self._status["running"] = False
            return self.status()

    def _execute(self, run_id: str, started: int) -> dict[str, Any]:
        result: dict[str, Any] = {
            "run_id": run_id,
            "triggered": False,
            "eligible": 0,
            "eligible_sessions": [],
            "eligible_bytes": 0,
            "selected": 0,
            "selected_sessions": [],
            "selected_bytes": 0,
            "deleted": 0,
            "deleted_bytes": 0,
            "deleted_sessions": [],
            "skipped": [],
            "errors": [],
        }

        recovery = self.recover_trash()
        if recovery["restored"] or recovery["purged"] or recovery["errors"]:
            result["recovered"] = recovery
            self._audit({
                "schema": AUDIT_SCHEMA, "ts": int(self._now()),
                "event": "trash_recovery", "ok": not recovery["errors"],
                **recovery,
            })

        sessions = self._snapshot()
        free = self._read_free()
        active_ids, _active_session = self._active_ids()
        archived = (self._archived_provider()
                    if self._archived_provider is not None else None)
        policy = self._policy()
        plan = policy.plan(
            sessions, None, archived=archived, active_session_ids=active_ids,
            now_ms=started, disk_free_bytes=free, apply=True)

        whole_eligible = plan.get("whole_eligible") or []
        pending = plan.get("pending_delete") or []
        groups: dict[str, list[dict[str, Any]]] = {}
        order: list[str] = []
        for entry in pending:
            session_id = entry.get("session_id")
            if not isinstance(session_id, str):
                continue
            if session_id not in groups:
                groups[session_id] = []
                order.append(session_id)
            groups[session_id].append(entry)
        plan_policy = dict(plan["policy"])
        plan_policy.setdefault("trigger_ratio", plan_policy.get("reclaim_ratio"))
        warning_codes = sorted({warning.get("code", "")
                                for warning in plan.get("warnings") or []})
        result.update({
            "triggered": bool(
                plan["triggers"].get("quota_pressure")
                or plan["triggers"].get("disk_pressure")
                or plan["triggers"].get("age_expired")),
            "triggers": dict(plan["triggers"]),
            "eligible": len(whole_eligible),
            "eligible_sessions": [item["session_id"] for item in whole_eligible],
            "eligible_bytes": sum(int(item.get("size_bytes") or 0)
                                  for item in whole_eligible),
            "selected": len(order),
            "selected_sessions": list(order),
            "selected_bytes": int(plan.get("estimated_freed_bytes") or 0),
            "free": plan["disk"]["free_bytes"],
            "used": plan["quota"]["used_bytes"],
            "ratio": plan["quota"]["usage_ratio"],
            "alert_level": plan["alert_level"],
            "policy": plan_policy,
            "warning_codes": warning_codes,
            "warning_count": len(plan.get("warnings") or []),
        })
        if not pending:
            return result

        recent_now = self._recent_ids()
        deleted_sessions: list[str] = []
        deleted_bytes = 0
        for session_id in order:
            if self._stop.is_set():
                result["skipped"].append(
                    {"session_id": session_id, "reason": "stopping"})
                continue
            outcome = self._delete_session(session_id, groups[session_id], recent_now)
            if outcome["status"] == "deleted":
                deleted_sessions.append(session_id)
                deleted_bytes += int(outcome.get("bytes") or 0)
                self._audit({
                    "schema": AUDIT_SCHEMA, "ts": int(self._now()),
                    "event": "session_deleted", "ok": True,
                    "run_id": run_id, "session_id": session_id,
                    "files": list(outcome.get("files") or []),
                    "bytes": int(outcome.get("bytes") or 0),
                    "rows": outcome.get("rows") or {},
                    "cleanup_error": outcome.get("cleanup_error") or "",
                    "triggered": bool(result.get("triggered")),
                })
            elif outcome["status"] == "skipped":
                result["skipped"].append(
                    {"session_id": session_id, "reason": outcome["reason"]})
                self._audit({
                    "schema": AUDIT_SCHEMA, "ts": int(self._now()),
                    "event": "session_skipped", "ok": True,
                    "run_id": run_id, "session_id": session_id,
                    "reason": outcome["reason"],
                })
            else:
                result["errors"].append({
                    "session_id": session_id,
                    "reason": outcome.get("reason") or "",
                    "error": outcome.get("error") or "",
                })
                self._audit({
                    "schema": AUDIT_SCHEMA, "ts": int(self._now()),
                    "event": "session_failed", "ok": False,
                    "run_id": run_id, "session_id": session_id,
                    "reason": outcome.get("reason") or "",
                    "error": outcome.get("error") or "",
                })
        result["deleted"] = len(deleted_sessions)
        result["deleted_bytes"] = deleted_bytes
        result["deleted_sessions"] = deleted_sessions
        if deleted_sessions:
            # Report usage/free after this run's deletions rather than the
            # pre-deletion snapshot that triggered them.  ``used`` is derived
            # from accounted segment bytes; ``free`` is re-read from the
            # filesystem when possible.
            quota = int(self._values["record_quota"])
            used = max(0, int(result.get("used") or 0) - deleted_bytes)
            result["used"] = used
            result["ratio"] = used / quota if quota else 0.0
            free_now = self._read_free()
            if free_now is not None:
                result["free"] = free_now
            elif result.get("free") is not None:
                result["free"] = int(result["free"]) + deleted_bytes
        return result

    # -- snapshots and policy ------------------------------------------------

    def _policy(self) -> RetentionPolicy:
        values = self._values
        trigger = float(values["retention_trigger_ratio"])
        warn = min(0.80, trigger)
        high = max(warn, min(0.90, trigger))
        return RetentionPolicy(
            quota_bytes=int(values["record_quota"]),
            min_free_bytes=int(values["retention_min_free_bytes"]),
            keep_recent_sessions=int(values["keep_recent_sessions"]),
            max_age_ms=None,
            warn_ratio=warn,
            high_ratio=high,
            critical_ratio=max(high, 1.0),
            reclaim_ratio=trigger,
            target_ratio=float(values["retention_target_ratio"]),
            archive_grace_ms=0,
            allow_damaged_delete=False,
            archive_required=bool(values["archive_required"]),
            whole_sessions=True,
        )

    def _snapshot(self) -> list[dict[str, Any]]:
        """Read a consistent-enough session list with embedded segments."""

        summaries: list[dict[str, Any]] = []
        page = 1
        while True:
            result = self.history.list_sessions(page=page, page_size=200, order="asc")
            summaries.extend(result.get("sessions") or [])
            if not result.get("has_more"):
                break
            page += 1
        sessions: list[dict[str, Any]] = []
        for item in summaries:
            try:
                sessions.append(self.history.get_session(
                    item["session_id"], include_segments=True))
            except HistoryNotFoundError:
                continue
        return sessions

    def _recent_ids(self) -> set[str]:
        ids: list[str] = []
        page = 1
        while True:
            result = self.history.list_sessions(page=page, page_size=200, order="asc")
            ids.extend(item["session_id"] for item in (result.get("sessions") or []))
            if not result.get("has_more"):
                break
            page += 1
        keep = int(self._values["keep_recent_sessions"])
        return set(ids[-keep:]) if keep > 0 else set()

    def _active_ids(self) -> tuple[set[str], str | None]:
        try:
            active = bool(getattr(self.recorder, "active", False))
        except Exception:
            return set(), None
        session = getattr(self.recorder, "session", None)
        session = session if isinstance(session, str) and session.strip() else None
        return ({session} if active and session else set()), session

    def _recorder_protects(self, session_id: str) -> bool:
        """True when the live recorder is active or its state cannot be read."""

        try:
            if not bool(getattr(self.recorder, "active", False)):
                return False
            live = getattr(self.recorder, "session", None)
            return not live or live == session_id
        except Exception:
            return True

    def _read_free(self) -> int | None:
        try:
            return int(self._disk_free(self.folder))
        except (OSError, TypeError, ValueError):
            return None

    # -- per-session validation and atomic deletion --------------------------

    @staticmethod
    def _outcome(session_id: str, status: str, **extra) -> dict[str, Any]:
        base = {
            "session_id": session_id, "status": status, "reason": "",
            "error": "", "bytes": 0, "files": [], "rows": None,
            "cleanup_error": "",
        }
        base.update(extra)
        return base

    @staticmethod
    def _name_unsafe(session_id: str, name: Any) -> str:
        if not isinstance(name, str) or not name:
            return "missing_name"
        if "\x00" in name or "/" in name or "\\" in name:
            return "path_outside_recordings"
        if name in {".", ".."} or ".." in name or Path(name).is_absolute():
            return "path_outside_recordings"
        if Path(name).name != name:
            return "path_outside_recordings"
        if not name.startswith(session_id + "-"):
            return "path_outside_recordings"
        if not name.endswith(".mcap") or name.endswith(".mcap.incomplete"):
            return "segment_not_complete"
        if not _SAFE_SEGMENT.fullmatch(name):
            return "unsafe_segment_name"
        return ""

    def _archive_confirmed(self, session_id: str, ordinals: list[int]) -> bool:
        if not bool(self._values["archive_required"]):
            return True
        provider = self._archived_provider
        if provider is None:
            return False
        try:
            value = provider()
        except Exception:
            return False
        if value is None:
            return False
        sessions: set[str] = set()
        pairs: set[tuple[str, int]] = set()
        try:
            if isinstance(value, ArchiveState):
                sessions.update(value.sessions)
                pairs.update(value.segments)
            elif isinstance(value, str):
                sessions.add(value)
            elif isinstance(value, Mapping):
                sessions.update(str(item) for item in (value.get("sessions") or ()))
                for item in (value.get("segments") or ()):
                    if isinstance(item, Mapping):
                        pairs.add((str(item["session_id"]), int(item["ordinal"])))
                    elif isinstance(item, (tuple, list)) and len(item) == 2:
                        pairs.add((str(item[0]), int(item[1])))
                    else:
                        return False
            else:
                for item in value:
                    if isinstance(item, str):
                        sessions.add(item)
                    elif isinstance(item, Mapping):
                        pairs.add((str(item["session_id"]), int(item["ordinal"])))
                    elif isinstance(item, (tuple, list)) and len(item) == 2:
                        pairs.add((str(item[0]), int(item[1])))
                    else:
                        return False
        except (KeyError, TypeError, ValueError):
            return False
        if session_id in sessions:
            return True
        return bool(ordinals) and all((session_id, ordinal) in pairs for ordinal in ordinals)

    def _delete_session(self, session_id: str, entries: list[dict[str, Any]],
                        recent_now: set[str]) -> dict[str, Any]:
        def reject(reason: str) -> dict[str, Any]:
            return self._outcome(session_id, "skipped", reason=reason)

        if not isinstance(session_id, str) or not _SAFE_SESSION.fullmatch(session_id) \
                or ".." in session_id:
            return reject("unsafe_session_id")
        if self._stop.is_set():
            return reject("stopping")
        if not self.folder.is_dir():
            return reject("recordings_missing")
        if self._recorder_protects(session_id):
            return reject("active_recording")
        if session_id in recent_now:
            return reject("recent_session")

        try:
            session = self.history.get_session(session_id, include_segments=True)
        except HistoryNotFoundError:
            return reject("session_missing")

        if (str(session.get("status") or "").strip().lower() != "completed"
                or bool(session.get("incomplete"))
                or session.get("stopped_at") is None):
            return reject("not_completed")
        # Re-read the live recorder immediately before any destructive step.
        if self._recorder_protects(session_id):
            return reject("active_recording")
        live_active = False
        try:
            live_active = bool(getattr(self.recorder, "active", False))
        except Exception:
            return reject("active_recording")
        if live_active and self._recorder_protects(session_id):
            return reject("active_recording")

        folder_raw = session.get("folder") or ""
        try:
            folder = Path(folder_raw).resolve() if folder_raw else self.folder
        except OSError:
            return reject("folder_unresolvable")
        if folder != self.folder:
            return reject("folder_outside_recordings")

        fresh = session.get("segments") or []
        if not fresh:
            return reject("no_segments")

        planned_ordinals: set[int] = set()
        planned_names: set[str] = set()
        for entry in entries:
            if entry.get("session_id") != session_id:
                return reject("plan_mismatch")
            ordinal = entry.get("ordinal")
            name = entry.get("name")
            if isinstance(ordinal, bool) or not isinstance(ordinal, int):
                return reject("plan_mismatch")
            if not isinstance(name, str) or not name:
                return reject("plan_mismatch")
            planned_ordinals.add(ordinal)
            planned_names.add(name)
        if len(planned_names) != len(entries):
            return reject("plan_mismatch")
        fresh_by_ordinal: dict[int, dict[str, Any]] = {}
        for seg in fresh:
            ordinal = seg.get("ordinal")
            if isinstance(ordinal, bool) or not isinstance(ordinal, int):
                return reject("segment_ordinal_invalid")
            if ordinal in fresh_by_ordinal:
                return reject("segment_ordinal_duplicate")
            fresh_by_ordinal[ordinal] = seg
        if set(fresh_by_ordinal) != planned_ordinals:
            return reject("plan_stale_segments")
        if {str(seg.get("name") or "") for seg in fresh} != planned_names:
            return reject("plan_stale_segments")

        if not self._archive_confirmed(session_id, sorted(fresh_by_ordinal)):
            return reject("archive_not_confirmed")

        files: list[tuple[str, int]] = []
        total = 0
        expected_names: set[str] = set()
        for ordinal in sorted(fresh_by_ordinal):
            seg = fresh_by_ordinal[ordinal]
            name = seg.get("name")
            unsafe = self._name_unsafe(session_id, name)
            if unsafe:
                return reject(unsafe)
            match = re.fullmatch(
                re.escape(session_id) + r"-(\d+)\.mcap", str(name))
            if not match or int(match.group(1)) != ordinal:
                return reject("segment_name_mismatch")
            if not seg.get("exists") or seg.get("missing"):
                return reject("segment_missing")
            if (seg.get("corrupt") or not seg.get("complete")
                    or seg.get("incomplete")):
                return reject("segment_not_healthy")
            source = self.folder / str(name)
            try:
                if source.is_symlink():
                    return reject("path_outside_recordings")
                stat = source.stat()
                resolved = source.resolve(strict=True)
            except OSError:
                return reject("segment_missing")
            if resolved.parent != self.folder or resolved.name != str(name):
                return reject("path_outside_recordings")
            if not source.is_file():
                return reject("segment_missing")
            expected_names.add(str(name))
            total += int(stat.st_size)
            files.append((str(name), int(stat.st_size)))

        try:
            on_disk = {
                item.name for item in self.folder.glob(session_id + "-*.mcap*")
                if item.is_file() or item.is_symlink()
            }
        except OSError:
            return reject("scan_failed")
        if on_disk != expected_names:
            return reject("unindexed_session_files")
        if self._recorder_protects(session_id):
            return reject("active_recording")
        return self._stage_and_purge(session_id, files, total)

    def _write_manifest(self, trash_dir: Path, manifest: dict[str, Any]) -> None:
        target = trash_dir / "manifest.json"
        temporary = trash_dir / "manifest.json.tmp"
        temporary.write_text(
            json.dumps(manifest, ensure_ascii=False, sort_keys=True),
            encoding="utf-8")
        os.replace(temporary, target)

    def _clear_trash_dir(self, trash_dir: Path) -> None:
        try:
            for name in ("manifest.json.tmp", "manifest.json"):
                try:
                    (trash_dir / name).unlink()
                except FileNotFoundError:
                    pass
        except OSError:
            pass
        try:
            trash_dir.rmdir()
        except OSError:
            pass

    def _stage_and_purge(self, session_id: str, files: list[tuple[str, int]],
                         total: int) -> dict[str, Any]:
        trash_root = self.folder / TRASH_DIR_NAME
        trash_dir = trash_root / f"{session_id}-{uuid4().hex[:10]}"
        manifest = {
            "schema": TRASH_SCHEMA,
            "session_id": session_id,
            "created_ms": int(self._now()),
            "files": [{"name": name, "size": size} for name, size in files],
            "state": "staging",
        }
        moved: list[str] = []
        try:
            trash_dir.mkdir(parents=True, exist_ok=False)
            self._write_manifest(trash_dir, manifest)
            for name, _size in files:
                os.replace(self.folder / name, trash_dir / name)
                moved.append(name)
            manifest["state"] = "purging"
            try:
                self._write_manifest(trash_dir, manifest)
            except OSError:
                pass
            if self._recorder_protects(session_id):
                raise _Abort("active_recording")
            ordinals = []
            for name, _size in files:
                match = re.search(r"-(\d+)\.mcap$", name)
                ordinals.append(int(match.group(1)) if match else -1)
            try:
                outcome = self.history.purge_session(
                    session_id, expected_segment_ordinals=ordinals)
            except sqlite3.Error:
                raise
            if not outcome.get("deleted"):
                raise _Abort(str(outcome.get("reason") or "purge_refused"))
        except _Abort as exc:
            restore_error = self._rollback_move(trash_dir, moved, manifest)
            if restore_error:
                return self._outcome(
                    session_id, "failed", reason="rollback_failed",
                    error=f"{exc.reason}；文件恢复失败：{restore_error}")
            return self._outcome(session_id, "skipped", reason=exc.reason)
        except Exception as exc:
            restore_error = self._rollback_move(trash_dir, moved, manifest)
            message = f"{type(exc).__name__}: {exc}"
            if restore_error:
                message += f"；文件恢复失败：{restore_error}"
            self._logger.warning(
                "retention 删除会话 %s 失败，已回滚文件/数据库：%s",
                session_id, message)
            return self._outcome(session_id, "failed", reason="delete_failed",
                                 error=message)

        # The database transaction committed: the session is gone.  Removing
        # the staged copies is best effort; leftovers stay invisible in the
        # trash directory and are purged by recover_trash() on the next run.
        cleanup_error = ""
        try:
            for name, _size in files:
                try:
                    (trash_dir / name).unlink()
                except FileNotFoundError:
                    pass
        except OSError as exc:
            cleanup_error = f"{type(exc).__name__}: {exc}"
        if not cleanup_error:
            self._clear_trash_dir(trash_dir)
        else:
            manifest["state"] = "cleanup_pending"
            manifest["cleanup_error"] = cleanup_error
            try:
                self._write_manifest(trash_dir, manifest)
            except OSError:
                pass
            self._logger.warning(
                "retention 已删除会话 %s，但清理暂存文件失败：%s",
                session_id, cleanup_error)
        try:
            return self._outcome(
                session_id, "deleted", bytes=total,
                files=[name for name, _size in files],
                rows=outcome.get("rows") or {}, cleanup_error=cleanup_error)
        finally:
            pass

    def _rollback_move(self, trash_dir: Path, moved: list[str],
                       manifest: dict[str, Any]) -> str:
        errors: list[str] = []
        for name in reversed(moved):
            source = trash_dir / name
            target = self.folder / name
            try:
                if target.exists() or target.is_symlink():
                    errors.append(f"{name}: 目标已存在")
                    continue
                os.replace(source, target)
            except OSError as exc:
                errors.append(f"{name}: {exc}")
        if not errors:
            self._clear_trash_dir(trash_dir)
            return ""
        manifest["state"] = "rollback_failed"
        manifest["errors"] = errors
        try:
            self._write_manifest(trash_dir, manifest)
        except OSError:
            pass
        return "；".join(errors)

    # -- crash recovery ------------------------------------------------------

    def recover_trash(self) -> dict[str, list[Any]]:
        """Repair leftovers from a crash between file staging and DB commit.

        Session rows still present in History mean the delete did not commit:
        staged files are moved back.  Rows gone mean the delete committed:
        staged copies are removed.  Anything ambiguous is reported and left
        in place; nothing outside the recordings/trash directory is touched.
        """

        report: dict[str, list[Any]] = {"restored": [], "purged": [], "errors": []}
        trash_root = self.folder / TRASH_DIR_NAME
        if not trash_root.is_dir():
            return report
        for manifest_path in sorted(trash_root.glob("*/manifest.json")):
            trash_dir = manifest_path.parent
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                if not isinstance(manifest, dict):
                    raise ValueError("manifest 不是对象")
                session_id = str(manifest["session_id"])
                entries = manifest["files"]
                if not isinstance(entries, list):
                    raise ValueError("files 不是列表")
            except (OSError, ValueError, KeyError, TypeError) as exc:
                report["errors"].append({
                    "manifest": manifest_path.name, "error": f"manifest 无效：{exc}"})
                continue
            try:
                self.history.get_session(session_id, include_segments=True)
                exists = True
            except HistoryNotFoundError:
                exists = False
            except Exception as exc:
                report["errors"].append({
                    "session_id": session_id, "error": f"无法读取会话：{exc}"})
                continue
            if exists:
                errors = self._restore_trash(trash_dir, session_id, entries)
                if errors:
                    report["errors"].extend(
                        {"session_id": session_id, "error": item} for item in errors)
                    manifest["state"] = "restore_failed"
                    manifest["errors"] = errors
                    try:
                        self._write_manifest(trash_dir, manifest)
                    except OSError:
                        pass
                    continue
                self._clear_trash_dir(trash_dir)
                report["restored"].append(session_id)
            else:
                errors = self._purge_trash(trash_dir, session_id, entries)
                if errors:
                    report["errors"].extend(
                        {"session_id": session_id, "error": item} for item in errors)
                    continue
                self._clear_trash_dir(trash_dir)
                report["purged"].append(session_id)
        try:
            trash_root.rmdir()
        except OSError:
            pass
        return report

    def _trash_file_name(self, trash_dir: Path, session_id: str,
                         entry: Any) -> tuple[str | None, str]:
        name = entry.get("name") if isinstance(entry, Mapping) else None
        unsafe = self._name_unsafe(session_id, name)
        if unsafe:
            return None, unsafe
        source = trash_dir / str(name)
        try:
            if source.is_symlink():
                return None, "path_outside_recordings"
            resolved = source.resolve()
        except OSError:
            return None, "segment_unresolvable"
        if resolved.parent != trash_dir.resolve():
            return None, "path_outside_recordings"
        return str(name), ""

    def _restore_trash(self, trash_dir: Path, session_id: str,
                       entries: list[Any]) -> list[str]:
        errors: list[str] = []
        restored: list[str] = []
        for entry in entries:
            name, unsafe = self._trash_file_name(trash_dir, session_id, entry)
            if unsafe:
                errors.append(f"{entry!r}: {unsafe}")
                continue
            source = trash_dir / name
            target = self.folder / name
            if not source.exists():
                if target.exists():
                    continue
                errors.append(f"{name}: 暂存文件缺失")
                continue
            try:
                if target.exists() or target.is_symlink():
                    errors.append(f"{name}: 目标已存在，未覆盖")
                    continue
                os.replace(source, target)
                restored.append(name)
            except OSError as exc:
                errors.append(f"{name}: {exc}")
        if errors:
            # Roll the already-restored files back into the trash so the next
            # run can retry the whole session atomically.
            for name in reversed(restored):
                try:
                    os.replace(self.folder / name, trash_dir / name)
                except OSError:
                    errors.append(f"{name}: 回退暂存失败")
        return errors

    def _purge_trash(self, trash_dir: Path, session_id: str,
                     entries: list[Any]) -> list[str]:
        errors: list[str] = []
        for entry in entries:
            name, unsafe = self._trash_file_name(trash_dir, session_id, entry)
            if unsafe:
                errors.append(f"{entry!r}: {unsafe}")
                continue
            try:
                (trash_dir / name).unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:
                errors.append(f"{name}: {exc}")
        return errors

    # -- audit and status update --------------------------------------------

    def _audit(self, event: dict[str, Any]) -> bool:
        try:
            self.audit_path.parent.mkdir(parents=True, exist_ok=True)
            with self._audit_lock:
                with self.audit_path.open("a", encoding="utf-8") as stream:
                    stream.write(json.dumps(event, ensure_ascii=False,
                                            sort_keys=True) + "\n")
            self._audit_error = ""
            return True
        except OSError as exc:
            self._audit_error = f"写审计日志失败：{exc}"
            self._logger.warning("retention 审计日志写入失败：%s", exc)
            return False

    def _update_status(self, result: dict[str, Any], started: int,
                       finished: int, error: str) -> None:
        with self._state_lock:
            status = self._status
            deleted_sessions = list(result.get("deleted_sessions") or [])
            deleted_last = len(deleted_sessions)
            deleted_bytes_last = int(result.get("deleted_bytes") or 0)
            status["last_run"] = finished
            status["last_run_started"] = started
            status["last_run_duration_ms"] = result.get("duration_ms")
            status["runs"] = int(status.get("runs") or 0) + 1
            if error:
                status["failed_runs"] = int(status.get("failed_runs") or 0) + 1
            status["error"] = error
            for key in ("triggered", "triggers", "eligible", "eligible_sessions",
                        "eligible_bytes", "selected", "selected_sessions",
                        "selected_bytes", "free", "used", "ratio",
                        "alert_level", "policy", "warning_codes",
                        "warning_count", "recovered"):
                if key in result:
                    status[key] = copy.deepcopy(result[key])
            status["deleted_sessions"] = deleted_sessions
            status["last_deleted"] = deleted_last
            status["last_deleted_bytes"] = deleted_bytes_last
            status["last_bytes"] = deleted_bytes_last
            status["skipped"] = list(result.get("skipped") or [])
            status["errors"] = list(result.get("errors") or [])
            status["deleted"] = int(status.get("deleted") or 0) + deleted_last
            status["deleted_bytes"] = (
                int(status.get("deleted_bytes") or 0) + deleted_bytes_last)
            status["bytes"] = status["deleted_bytes"]
            status["audit_error"] = self._audit_error
            status["started"] = True
