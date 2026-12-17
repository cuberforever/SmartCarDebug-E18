"""Retention planner for long-running SmartCar recordings.

This module is a **pure planner**.  It reads session/segment metadata (the
shapes produced by :mod:`smartcar_debug.history`), computes an auditable plan,
and never opens, renames, truncates or deletes any file.  A plan defaults to
dry-run; ``apply=True`` only fills ``pending_delete`` with the segments a
caller may remove after its own safety checks.  Actually removing files is
deliberately out of scope here; :mod:`smartcar_debug.retention_service` is the
executor that consumes ``pending_delete``.  See
``docs/保留与归档策略设计.md`` for the integration contract and the fields
History/Recorder do not provide yet (``archived_at`` / manifest).

Two opt-in switches extend the original planner without changing its defaults:

* ``archive_required=False`` lifts the "unarchived is never deleted" rule
  (default ``True`` preserves the original guarantee).  The deployment
  service enables this by default so old completed sessions can be reclaimed
  without a PC archive; that is a deliberate data-loss trade-off and must be
  documented for operators.
* ``whole_sessions=True`` switches selection from individual segments to whole
  old sessions.  A session is eligible only when it is inactive, outside the
  recent window, ``status="completed"`` with ``incomplete=False`` and a
  ``stopped_at`` timestamp, every segment is present/complete/healthy with a
  name, and (when ``archive_required``) every segment is archived.  Selecting
  a session removes **all** of its segments, including its last one, so that
  the executor can delete the session's files and History rows as one unit.
  The original segment mode (default) still keeps the last segment of every
  session forever.

Safety rules, in priority order
-------------------------------

* Active/current recordings are never deleted, even if metadata or the
  archive state says they are archived.
* Unarchived data is never deleted.  ``archived`` is an assertion supplied by
  the caller (inline fields or :class:`ArchiveState`); the planner cannot
  verify that an archive copy exists.
* The most recent ``keep_recent_sessions`` sessions are kept in full (all
  their segments).
* The last segment (highest ordinal) of every session is kept.  If the last
  segment is incomplete/corrupt/missing, the newest healthy segment is kept
  as well.
* Damaged segments (incomplete, corrupt, unknown completeness, missing) are
  reported separately and kept by default.  ``allow_damaged_delete=True`` is
  an explicit opt-in for archived, non-protected damaged segments; missing
  files are never candidates.
* Quota/disk pressure and age expiry only select from the remaining eligible
  pool: archived, complete, present, not-active, outside the recent window,
  not a last segment, and past ``archive_grace_ms`` (when configured).

Selection and thresholds
------------------------

* Quota alerts: ``usage_ratio >= warn_ratio`` (warning), ``>= high_ratio``
  (high), ``>= critical_ratio`` (critical).  Defaults are 80/90/100 %.
* Quota cleanup starts when ``usage_ratio >= reclaim_ratio`` (default 100 %)
  and removes the oldest eligible segments until the projected usage is at or
  below ``target_ratio`` (default 80 %) of the quota.  Keeping a low-water
  target avoids deleting one segment on every write just above the hard
  limit.
* Disk cleanup starts when ``disk_free_bytes < min_free_bytes`` (the same
  strict comparison Recorder uses) and removes oldest eligible segments until
  projected free space reaches ``target_free_bytes`` (defaults to
  ``min_free_bytes``).  ``disk_warn_free_bytes`` is an optional early warning
  line; it does not itself start cleanup.
* If ``max_age_ms`` is set, archived eligible segments whose session is at
  least that old (based on session ``started_at``, falling back to the
  earliest segment ``started_at``) are selected even without space pressure.
* ``archive_grace_ms > 0`` requires a known ``archived_at`` and keeps the
  local copy until that many milliseconds have elapsed since archiving.

The planner is deterministic for a fixed snapshot: sessions are ordered by
``(started_at, session_id)``, candidates are oldest-first (healthy before
damaged when damaged deletion is explicitly allowed), and repeated calls do
not mutate inputs or state.  Callers must re-read metadata after executing a
plan and must treat ``pending_delete`` as the only executable list.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import math
import re
import time
from typing import Any, Iterable, Mapping

__all__ = [
    "GIB",
    "DEFAULT_QUOTA_BYTES",
    "DEFAULT_MIN_FREE_BYTES",
    "DEFAULT_KEEP_RECENT_SESSIONS",
    "DEFAULT_WARN_RATIO",
    "DEFAULT_HIGH_RATIO",
    "DEFAULT_CRITICAL_RATIO",
    "DEFAULT_RECLAIM_RATIO",
    "DEFAULT_TARGET_RATIO",
    "PLAN_SCHEMA",
    "ALERT_LEVELS",
    "ArchiveState",
    "RetentionPolicy",
    "RetentionValidationError",
]


GIB = 1024 ** 3
DEFAULT_QUOTA_BYTES = 16 * GIB
DEFAULT_MIN_FREE_BYTES = 1 * GIB
DEFAULT_KEEP_RECENT_SESSIONS = 3
DEFAULT_WARN_RATIO = 0.80
DEFAULT_HIGH_RATIO = 0.90
DEFAULT_CRITICAL_RATIO = 1.00
DEFAULT_RECLAIM_RATIO = 1.00
DEFAULT_TARGET_RATIO = 0.80

PLAN_SCHEMA = "smartcar.retention.plan.v1"
ALERT_LEVELS = ("ok", "warning", "high", "critical")
_LEVEL_RANK = {"ok": 0, "warning": 1, "high": 2, "critical": 3}
_TERMINAL_STATUSES = frozenset({"completed", "stopped", "incomplete", "failed"})
_SEGMENT_ORDINAL = re.compile(r"-(\d+)\.mcap(?:\.incomplete)?$")


class RetentionValidationError(ValueError):
    """Raised for invalid policy values or unusable metadata."""


@dataclass(frozen=True)
class ArchiveState:
    """Archive assertions that are not stored in History rows yet.

    ``sessions`` marks every segment of those sessions archived.  ``segments``
    holds ``(session_id, ordinal)`` pairs for segment-level archival (partial
    sessions).  Inline ``archived`` / ``archived_at`` fields on a session or
    segment are also honoured; see :meth:`RetentionPolicy.plan`.
    """

    sessions: frozenset[str] = frozenset()
    segments: frozenset[tuple[str, int]] = frozenset()

    def __post_init__(self) -> None:
        # Accept any iterable at construction time and freeze it; do not
        # mutate the caller's containers.
        raw_sessions = self.sessions
        if isinstance(raw_sessions, str):
            raw_sessions = [raw_sessions]
        object.__setattr__(
            self, "sessions",
            frozenset(_require_session_id(item) for item in raw_sessions),
        )
        normalized = set()
        for item in self.segments:
            session_id, ordinal = _segment_ref(item)
            normalized.add((session_id, ordinal))
        object.__setattr__(self, "segments", frozenset(normalized))


@dataclass(frozen=True)
class RetentionPolicy:
    """Tunable retention limits and alert thresholds.

    The object defaults to the deployed recorder settings (16 GiB quota,
    1 GiB minimum free, keep the newest 3 sessions) and never touches the
    filesystem.  ``now_ms`` / ``disk_free_bytes`` may be supplied here or as
    overrides to :meth:`plan`; the plan is deterministic when they are fixed.
    """

    quota_bytes: int = DEFAULT_QUOTA_BYTES
    min_free_bytes: int = DEFAULT_MIN_FREE_BYTES
    keep_recent_sessions: int = DEFAULT_KEEP_RECENT_SESSIONS
    max_age_ms: int | None = None
    warn_ratio: float = DEFAULT_WARN_RATIO
    high_ratio: float = DEFAULT_HIGH_RATIO
    critical_ratio: float = DEFAULT_CRITICAL_RATIO
    reclaim_ratio: float = DEFAULT_RECLAIM_RATIO
    target_ratio: float = DEFAULT_TARGET_RATIO
    disk_warn_free_bytes: int | None = None
    target_free_bytes: int | None = None
    archive_grace_ms: int = 0
    allow_damaged_delete: bool = False
    archive_required: bool = True
    whole_sessions: bool = False
    now_ms: int | None = None
    disk_free_bytes: int | None = None

    def __post_init__(self) -> None:
        _require_int("quota_bytes", self.quota_bytes, minimum=1)
        _require_int("min_free_bytes", self.min_free_bytes, minimum=0)
        _require_int("keep_recent_sessions", self.keep_recent_sessions, minimum=0)
        if self.max_age_ms is not None:
            _require_int("max_age_ms", self.max_age_ms, minimum=1)
        _require_int("archive_grace_ms", self.archive_grace_ms, minimum=0)
        _require_ratio("warn_ratio", self.warn_ratio)
        _require_ratio("high_ratio", self.high_ratio)
        _require_ratio("critical_ratio", self.critical_ratio)
        _require_ratio("reclaim_ratio", self.reclaim_ratio)
        _require_ratio("target_ratio", self.target_ratio)
        if not (self.warn_ratio <= self.high_ratio <= self.critical_ratio):
            raise RetentionValidationError(
                "阈值必须满足 warn_ratio <= high_ratio <= critical_ratio")
        if self.target_ratio > self.reclaim_ratio:
            raise RetentionValidationError(
                "target_ratio 不能大于 reclaim_ratio（低水位须不高于清理触发点）")
        if self.disk_warn_free_bytes is not None:
            _require_int("disk_warn_free_bytes", self.disk_warn_free_bytes, minimum=0)
            if self.disk_warn_free_bytes < self.min_free_bytes:
                raise RetentionValidationError(
                    "disk_warn_free_bytes 不能小于 min_free_bytes")
        if self.target_free_bytes is not None:
            _require_int("target_free_bytes", self.target_free_bytes, minimum=0)
            if self.target_free_bytes < self.min_free_bytes:
                raise RetentionValidationError(
                    "target_free_bytes 不能小于 min_free_bytes")
        if not isinstance(self.allow_damaged_delete, bool):
            raise RetentionValidationError("allow_damaged_delete 必须是布尔值")
        if not isinstance(self.archive_required, bool):
            raise RetentionValidationError("archive_required 必须是布尔值")
        if not isinstance(self.whole_sessions, bool):
            raise RetentionValidationError("whole_sessions 必须是布尔值")
        if self.now_ms is not None:
            _require_int("now_ms", self.now_ms, minimum=0)
        if self.disk_free_bytes is not None:
            _require_int("disk_free_bytes", self.disk_free_bytes, minimum=0)

    @property
    def effective_target_free_bytes(self) -> int:
        if self.target_free_bytes is None:
            return self.min_free_bytes
        return self.target_free_bytes

    # -- public planning entry point -----------------------------------------

    def plan(
        self,
        sessions: Iterable[Mapping[str, Any]] = (),
        segments: Iterable[Mapping[str, Any]] | None = None,
        *,
        archived: ArchiveState | Mapping[str, Any] | Iterable[str] | str | None = None,
        active_session_ids: Iterable[str] | str | None = None,
        now_ms: int | None = None,
        disk_free_bytes: int | None = None,
        apply: bool = False,
    ) -> dict[str, Any]:
        """Build a retention plan from a metadata snapshot.

        Parameters
        ----------
        sessions:
            History-shaped session mappings plus, optionally, an embedded
            ``segments`` list (as returned by ``History.get_session``).
        segments:
            Optional flat History-shaped segment list (as returned by
            ``History.list_segments`` or the DB rows).  Explicit entries
            override embedded entries with the same ``(session_id, ordinal)``.
            Every segment's session must appear in ``sessions``.
        archived:
            Optional archive assertions not yet present in History: an
            :class:`ArchiveState`, ``{"sessions": [...], "segments": [...]}``,
            or a bare iterable of archived session ids.  Inline ``archived``
            (bool) and ``archived_at`` (epoch ms) fields are also honoured.
            A segment-level archived assertion wins; an explicit segment-level
            ``archived=False`` blocks session-level archival (partial archive).
        active_session_ids:
            Authoritative live recorder session id(s).  These are protections
            on top of metadata; ``status="recording"`` / ``active=True`` /
            ``unfinished=True`` also protect a session.  Sessions whose state
            is ambiguous (no terminal status, no ``stopped_at``) are treated
            as active conservatively.
        now_ms:
            Clock used for age and grace checks; falls back to the policy then
            to the wall clock.
        disk_free_bytes:
            Current free bytes on the recordings filesystem; falls back to
            the policy.  ``None`` means "unknown": no disk alert and no disk
            cleanup.  The planner never calls ``disk_usage`` itself.
        apply:
            Must be exactly ``True`` to populate ``pending_delete``.  This
            only authorises an executor; the planner never deletes anything
            and always reports ``executed: False``.
        """

        if not isinstance(apply, bool):
            raise RetentionValidationError("apply 必须是布尔值")
        effective_now = now_ms if now_ms is not None else self.now_ms
        if effective_now is None:
            effective_now = time.time_ns() // 1_000_000
        _require_int("now_ms", effective_now, minimum=0)
        effective_free = disk_free_bytes if disk_free_bytes is not None else self.disk_free_bytes
        if effective_free is not None:
            _require_int("disk_free_bytes", effective_free, minimum=0)

        archive_sessions, archive_segments = _coerce_archive_state(archived)
        active_ids = _coerce_active_ids(active_session_ids)
        warnings: list[dict[str, Any]] = []

        # ---- 1. normalise sessions (without segments yet) -------------------
        raw_sessions = list(sessions or ())
        session_map: dict[str, _Session] = {}
        raw_by_session: dict[str, Mapping[str, Any]] = {}
        for index, raw in enumerate(raw_sessions):
            if not isinstance(raw, Mapping):
                raise RetentionValidationError(f"第 {index + 1} 个会话不是映射对象")
            session_id = _require_session_id(raw.get("session_id"))
            if session_id in session_map:
                raise RetentionValidationError(f"会话 session_id 重复：{session_id}")
            parsed = _parse_session(raw, session_id, archive_sessions, active_ids, warnings)
            session_map[session_id] = parsed
            raw_by_session[session_id] = raw

        unknown_active = sorted(active_ids - set(session_map))
        for session_id in unknown_active:
            _warning(
                warnings, "active_session_unknown",
                f"active_session_ids 中的会话 {session_id} 不在 sessions 中，已忽略",
                session_id=session_id,
            )

        # ---- 2. normalise segments and merge embedded + flat lists ----------
        merged: dict[tuple[str, int], _Segment] = {}
        for session_id, sess in session_map.items():
            raw = raw_by_session[session_id]
            embedded = raw.get("segments")
            if embedded is None:
                continue
            if isinstance(embedded, (str, bytes, Mapping)) or not isinstance(embedded, Iterable):
                _warning(
                    warnings, "session_segments_invalid",
                    f"会话 {session_id} 的 segments 不是列表，已忽略",
                    session_id=session_id,
                )
                continue
            seen_embedded: set[int] = set()
            for list_index, raw_segment in enumerate(embedded):
                if not isinstance(raw_segment, Mapping):
                    _warning(
                        warnings, "segment_entry_invalid",
                        f"会话 {session_id} 的 segments 中含非映射条目，已忽略",
                        session_id=session_id,
                    )
                    continue
                ordinal = _segment_ordinal(raw_segment, list_index, session_id, warnings)
                if ordinal in seen_embedded:
                    _warning(
                        warnings, "segment_duplicate",
                        f"会话 {session_id} 的 segments 中序号 {ordinal} 重复，保留首个条目",
                        session_id=session_id, ordinal=ordinal,
                    )
                    continue
                seen_embedded.add(ordinal)
                merged[(session_id, ordinal)] = _parse_segment(
                    raw_segment, session_id, ordinal, warnings)

        if segments is not None:
            if isinstance(segments, (str, bytes, Mapping)) or not isinstance(segments, Iterable):
                raise RetentionValidationError("segments 必须是分段映射的列表")
            seen_explicit: set[tuple[str, int]] = set()
            for list_index, raw_segment in enumerate(segments):
                if not isinstance(raw_segment, Mapping):
                    raise RetentionValidationError(
                        f"第 {list_index + 1} 个分段不是映射对象")
                session_id = raw_segment.get("session_id")
                if not isinstance(session_id, str) or not session_id.strip():
                    raise RetentionValidationError(
                        f"第 {list_index + 1} 个分段缺少有效 session_id")
                session_id = session_id.strip()
                if session_id not in session_map:
                    raise RetentionValidationError(
                        f"分段引用了未知会话：{session_id}（请把该会话一并传入 sessions）")
                ordinal = _segment_ordinal(raw_segment, list_index, session_id, warnings)
                key = (session_id, ordinal)
                if key in seen_explicit:
                    _warning(
                        warnings, "segment_duplicate",
                        f"显式 segments 中 {session_id}/{ordinal} 重复，保留首个条目",
                        session_id=session_id, ordinal=ordinal,
                    )
                    continue
                seen_explicit.add(key)
                # Explicit flat entries override an embedded entry with the
                # same key, so callers can pair a summary session list with
                # detailed segment rows without double counting.
                merged[key] = _parse_segment(raw_segment, session_id, ordinal, warnings)

        for (session_id, _ordinal), seg in merged.items():
            session_map[session_id].segments.append(seg)
        for sess in session_map.values():
            sess.segments.sort(key=lambda item: (item.ordinal, item.name))
            if not sess.segments:
                _warning(
                    warnings, "session_segments_missing",
                    f"会话 {sess.session_id} 没有分段元数据，无法按段估算大小或删除；"
                    "请同时传入 get_session / list_segments 的分段列表",
                    session_id=sess.session_id,
                )

        # ---- 3. effective started_at, archive state, recency / activity -----
        for sess in session_map.values():
            if sess.started_at is None:
                segment_starts = [
                    item.started_at for item in sess.segments if item.started_at is not None
                ]
                sess.effective_started_at = min(segment_starts) if segment_starts else None
            else:
                sess.effective_started_at = sess.started_at
            if sess.effective_started_at is None:
                _warning(
                    warnings, "session_started_at_missing",
                    f"会话 {sess.session_id} 缺少可用的 started_at，不参与按龄清理并按最旧排序",
                    session_id=sess.session_id,
                )
            _apply_segment_archive(sess, archive_segments)

        sessions_sorted = sorted(
            session_map.values(),
            key=lambda sess: (
                sess.effective_started_at is None,
                sess.effective_started_at if sess.effective_started_at is not None else 0,
                sess.session_id,
            ),
        )
        recent_ids: set[str] = set()
        if self.keep_recent_sessions > 0:
            recent_ids = {
                sess.session_id for sess in sessions_sorted[-self.keep_recent_sessions:]
            }

        # Last segment per session, and the newest healthy segment when the
        # last segment is damaged/missing/unnamed.
        last_segment: dict[str, _Segment] = {}
        last_healthy: dict[str, _Segment] = {}
        for sess in sessions_sorted:
            if not sess.segments:
                continue
            last = sess.segments[-1]
            last_segment[sess.session_id] = last
            last_is_healthy = last.damage_kind is None and bool(last.name)
            if not last_is_healthy:
                healthy = [item for item in sess.segments
                           if item.damage_kind is None and bool(item.name)]
                if healthy:
                    last_healthy[sess.session_id] = healthy[-1]

        age_by_session: dict[str, int | None] = {}
        expired_by_session: dict[str, bool] = {}
        for sess in sessions_sorted:
            if sess.effective_started_at is None:
                age = None
                expired = False
            else:
                age = effective_now - sess.effective_started_at
                expired = self.max_age_ms is not None and age >= self.max_age_ms
            age_by_session[sess.session_id] = age
            expired_by_session[sess.session_id] = expired
        age_expired_any = any(
            expired_by_session[sess.session_id] for sess in sessions_sorted if sess.segments
        )

        # ---- 4. hard protection reasons ------------------------------------
        def hard_reasons(sess: _Session, seg: _Segment) -> list[str]:
            reasons: list[str] = []
            if sess.active:
                reasons.append("active_recording")
            if sess.session_id in recent_ids:
                reasons.append("recent_session")
            if last_segment.get(sess.session_id) is seg:
                reasons.append("last_segment")
            if last_healthy.get(sess.session_id) is seg:
                reasons.append("last_healthy_segment")
            if self.archive_required and not seg.archived:
                reasons.append("unarchived")
            if not seg.name:
                reasons.append("missing_name")
            kind = seg.damage_kind
            if kind == "missing":
                reasons.append("missing")
            elif (kind is not None and not self.allow_damaged_delete
                  and not sess.active):
                # Specific corrupt/incomplete/unknown flags are carried on the
                # item itself; "damaged" is the policy reason that keeps it.
                # An active session's in-progress `.mcap.incomplete` is normal,
                # so only `active_recording` (and last-segment etc.) is listed.
                reasons.append("damaged")
            if seg.archived and self.archive_grace_ms > 0:
                if seg.archived_at is None:
                    reasons.append("archive_grace_unknown")
                elif effective_now - seg.archived_at < self.archive_grace_ms:
                    reasons.append("archive_grace")
            return reasons

        def whole_eligible(sess: _Session) -> bool:
            """Whether an old session can be removed as one complete unit."""

            if self.whole_sessions:
                if sess.active or sess.session_id in recent_ids:
                    return False
                if (sess.status != "completed" or sess.incomplete
                        or sess.stopped_at is None):
                    return False
                if not sess.segments:
                    return False
                for seg in sess.segments:
                    if not seg.name or seg.damage_kind is not None:
                        return False
                    if self.archive_required and not seg.archived:
                        return False
                    if seg.archived and self.archive_grace_ms > 0:
                        if (seg.archived_at is None
                                or effective_now - seg.archived_at < self.archive_grace_ms):
                            return False
                return True
            return False

        # ---- 5. account sizes and pressure ---------------------------------
        used_bytes = 0
        for sess in sessions_sorted:
            segment_sum = sum(
                item.size for item in sess.segments if item.damage_kind != "missing"
            )
            if sess.segments:
                declared = sess.declared_size if sess.declared_size is not None else 0
                if (sess.declared_size not in (None, 0)
                        and sess.declared_size != segment_sum):
                    _warning(
                        warnings, "session_size_mismatch",
                        f"会话 {sess.session_id} 声明大小 {sess.declared_size} 与分段合计 "
                        f"{segment_sum} 不一致，配额占用按较大值估算",
                        session_id=sess.session_id,
                    )
                sess.accounted_size = max(declared, segment_sum)
            else:
                sess.accounted_size = sess.declared_size or 0
            used_bytes += sess.accounted_size

        usage_ratio = used_bytes / self.quota_bytes
        quota_level = "ok"
        quota_alert_code: str | None = None
        quota_alert_threshold: float | None = None
        if usage_ratio >= self.critical_ratio:
            quota_level = "critical"
            quota_alert_code = f"quota_{round(self.critical_ratio * 100):g}"
            quota_alert_threshold = self.critical_ratio
        elif usage_ratio >= self.high_ratio:
            quota_level = "high"
            quota_alert_code = f"quota_{round(self.high_ratio * 100):g}"
            quota_alert_threshold = self.high_ratio
        elif usage_ratio >= self.warn_ratio:
            quota_level = "warning"
            quota_alert_code = f"quota_{round(self.warn_ratio * 100):g}"
            quota_alert_threshold = self.warn_ratio
        quota_pressure = usage_ratio >= self.reclaim_ratio
        target_used_bytes = max(0, math.floor(self.quota_bytes * self.target_ratio))

        free_bytes = effective_free
        target_free_bytes = self.effective_target_free_bytes
        disk_level = "unknown"
        disk_alert_code: str | None = None
        disk_pressure = False
        if free_bytes is not None:
            if free_bytes < self.min_free_bytes:
                disk_level = "critical"
                disk_alert_code = "disk_below_min_free"
                disk_pressure = True
            elif (self.disk_warn_free_bytes is not None
                  and free_bytes < self.disk_warn_free_bytes):
                disk_level = "warning"
                disk_alert_code = "disk_low"
            else:
                disk_level = "ok"

        # ---- 6. candidate pool and selection -------------------------------
        eligible: list[tuple[_Session, _Segment]] = []
        for sess in sessions_sorted:
            for seg in sess.segments:
                if not hard_reasons(sess, seg):
                    eligible.append((sess, seg))
        # Healthy first, then damaged (only reachable with the opt-in); within
        # each group oldest session first, then ordinal.  "Prefer archived"
        # is already enforced: every candidate is archived.
        eligible.sort(key=lambda pair: (
            0 if pair[1].damage_kind is None else 1,
            pair[0].effective_started_at is None,
            pair[0].effective_started_at if pair[0].effective_started_at is not None else 0,
            pair[0].session_id,
            pair[1].ordinal,
            pair[1].name,
        ))

        selected_ids: set[int] = set()
        selected_bytes = 0
        whole_eligible_sessions: list[_Session] = []
        selected_whole_session_ids: set[str] = set()
        if self.whole_sessions:
            # Whole-session mode: select entire old completed sessions, oldest
            # first.  The last-segment / last-healthy-segment hard rules are
            # intentionally bypassed only for a session that passes every
            # whole-session check above; the session then leaves as a unit.
            whole_eligible_sessions = [
                sess for sess in sessions_sorted if whole_eligible(sess)
            ]
            for sess in whole_eligible_sessions:
                if not expired_by_session[sess.session_id]:
                    continue
                selected_whole_session_ids.add(sess.session_id)
                selected_ids.update(id(seg) for seg in sess.segments)
                selected_bytes += sum(seg.size for seg in sess.segments)
            if quota_pressure or disk_pressure:
                for sess in whole_eligible_sessions:
                    if sess.session_id in selected_whole_session_ids:
                        continue
                    quota_need = (
                        quota_pressure
                        and (used_bytes - selected_bytes) > target_used_bytes
                    )
                    disk_need = (
                        disk_pressure and free_bytes is not None
                        and (free_bytes + selected_bytes) < target_free_bytes
                    )
                    if not (quota_need or disk_need):
                        break
                    selected_whole_session_ids.add(sess.session_id)
                    selected_ids.update(id(seg) for seg in sess.segments)
                    selected_bytes += sum(seg.size for seg in sess.segments)
            selected = [
                (sess, seg) for sess in sessions_sorted for seg in sess.segments
                if id(seg) in selected_ids
            ]
        else:
            for sess, seg in eligible:
                if expired_by_session[sess.session_id]:
                    selected_ids.add(id(seg))
                    selected_bytes += seg.size
            if quota_pressure or disk_pressure:
                for sess, seg in eligible:
                    if id(seg) in selected_ids:
                        continue
                    quota_need = quota_pressure and (used_bytes - selected_bytes) > target_used_bytes
                    disk_need = (
                        disk_pressure and free_bytes is not None
                        and (free_bytes + selected_bytes) < target_free_bytes
                    )
                    if not (quota_need or disk_need):
                        break
                    selected_ids.add(id(seg))
                    selected_bytes += seg.size

            selected = [pair for pair in eligible if id(pair[1]) in selected_ids]
        freed_bytes = sum(seg.size for _sess, seg in selected)
        projected_used = used_bytes - freed_bytes
        projected_free = None if free_bytes is None else free_bytes + freed_bytes
        quota_shortfall = (
            max(0, projected_used - target_used_bytes) if quota_pressure else 0
        )
        disk_shortfall = (
            max(0, target_free_bytes - projected_free)
            if disk_pressure and projected_free is not None else 0
        )
        shortfall_bytes = max(quota_shortfall, disk_shortfall)
        target_met = shortfall_bytes == 0

        # ---- 7. build plan sections ----------------------------------------
        def segment_common(sess: _Session, seg: _Segment) -> dict[str, Any]:
            return {
                "session_id": sess.session_id,
                "ordinal": seg.ordinal,
                "name": seg.name,
                "size_bytes": seg.size,
                "path": seg.path,
                "session_started_at": sess.effective_started_at,
                "segment_started_at": seg.started_at,
                "age_ms": age_by_session[sess.session_id],
                "age_expired": expired_by_session[sess.session_id],
                "archived": seg.archived,
                "archived_at": seg.archived_at,
                "complete": seg.complete is True,
                "corrupt": seg.corrupt,
                "incomplete": seg.complete is False,
                "missing": seg.missing,
                "damaged": seg.damage_kind is not None,
                "damage_kind": seg.damage_kind,
            }

        def pressure_reasons(sess: _Session) -> list[str]:
            reasons: list[str] = []
            if expired_by_session[sess.session_id]:
                reasons.append("age_expired")
            if quota_pressure:
                reasons.append("quota_pressure")
            if disk_pressure:
                reasons.append("disk_pressure")
            return reasons

        delete_candidates: list[dict[str, Any]] = []
        for priority, (sess, seg) in enumerate(selected):
            entry = segment_common(sess, seg)
            entry["reasons"] = pressure_reasons(sess)
            entry["priority"] = priority
            if self.whole_sessions:
                entry["whole_session"] = True
            delete_candidates.append(entry)

        must_keep: list[dict[str, Any]] = []
        retained: list[dict[str, Any]] = []
        damaged: list[dict[str, Any]] = []
        for sess in sessions_sorted:
            age = age_by_session[sess.session_id]
            expired = expired_by_session[sess.session_id]
            if not sess.segments:
                reasons: list[str] = []
                if sess.active:
                    reasons.append("active_recording")
                if sess.session_id in recent_ids:
                    reasons.append("recent_session")
                if self.archive_required and not sess.archived_declared:
                    reasons.append("unarchived")
                reasons.append("no_segment_metadata")
                must_keep.append({
                    "scope": "session",
                    "session_id": sess.session_id,
                    "ordinal": None,
                    "name": None,
                    "size_bytes": sess.accounted_size,
                    "archived": sess.archived_declared,
                    "archived_at": sess.archived_at,
                    "session_started_at": sess.effective_started_at,
                    "age_ms": age,
                    "age_expired": expired,
                    "reasons": reasons,
                })
                continue
            for seg in sess.segments:
                reasons = hard_reasons(sess, seg)
                selected_here = id(seg) in selected_ids
                if selected_here:
                    if seg.damage_kind is not None:
                        damaged_entry = segment_common(sess, seg)
                        damaged_entry.update(
                            kind=seg.damage_kind,
                            deletable=True,
                            selected=True,
                            disposition="delete",
                            reasons=[],
                        )
                        damaged.append(damaged_entry)
                    continue
                if reasons:
                    keep_entry = segment_common(sess, seg)
                    keep_entry.update(
                        scope="segment",
                        reasons=reasons,
                    )
                    must_keep.append(keep_entry)
                else:
                    retained_entry = segment_common(sess, seg)
                    retained_entry.update(
                        reasons=[],
                        reason=("cleanup_target_met" if (quota_pressure or disk_pressure)
                                else "cleanup_not_triggered"),
                        priority=len(retained),
                    )
                    retained.append(retained_entry)
                # Active sessions are reported via active_recording (and the
                # warning below for corrupt/missing); their normal in-progress
                # `.mcap.incomplete` segment must not be labelled damaged.
                if seg.damage_kind is not None and not sess.active:
                    damaged_entry = segment_common(sess, seg)
                    damaged_entry.update(
                        kind=seg.damage_kind,
                        deletable=not reasons,
                        selected=False,
                        disposition=(
                            "eligible" if not reasons
                            else ("missing" if seg.damage_kind == "missing" else "preserve")
                        ),
                        reasons=list(reasons),
                    )
                    damaged.append(damaged_entry)
            # A corrupt/missing active segment is unusual; surface it without
            # putting the normal in-progress `.mcap.incomplete` into damaged.
            if sess.active:
                for seg in sess.segments:
                    if seg.corrupt or seg.damage_kind == "missing":
                        _warning(
                            warnings, "active_session_damaged",
                            f"活动会话 {sess.session_id} 的分段 {seg.name or seg.ordinal} "
                            "标记为 corrupt/missing；仍受 active 保护，未自动删除",
                            session_id=sess.session_id, ordinal=seg.ordinal,
                        )

        # Archive candidates: inactive, outside the recent window, not fully
        # archived.  Archiving never authorises deletion by itself.
        archive_candidates: list[dict[str, Any]] = []
        for sess in sessions_sorted:
            if sess.active or sess.session_id in recent_ids:
                continue
            if sess.segments:
                fully_archived = all(seg.archived for seg in sess.segments)
            else:
                fully_archived = sess.archived_declared
            if fully_archived:
                continue
            unarchived_segments = [seg for seg in sess.segments if not seg.archived]
            if not sess.segments and sess.archived_declared:
                continue
            unarchived_bytes = sum(seg.size for seg in unarchived_segments)
            potential = 0
            for seg in unarchived_segments:
                blockers = [
                    reason for reason in hard_reasons(sess, seg)
                    if reason not in {"unarchived", "archive_grace", "archive_grace_unknown"}
                ]
                if not blockers:
                    potential += seg.size
            damaged_count = sum(1 for seg in sess.segments if seg.damage_kind is not None)
            trigger_codes = ["outside_recent_window"]
            trigger_codes.extend(pressure_reasons(sess))
            archive_candidates.append({
                "session_id": sess.session_id,
                "started_at": sess.effective_started_at,
                "age_ms": age_by_session[sess.session_id],
                "age_expired": expired_by_session[sess.session_id],
                "archived": False,
                "partially_archived": any(seg.archived for seg in sess.segments),
                "incomplete": bool(
                    sess.incomplete or damaged_count
                ),
                "segments": len(sess.segments),
                "unarchived_segments": len(unarchived_segments),
                "unarchived_ordinals": [seg.ordinal for seg in unarchived_segments],
                "size_bytes": sess.accounted_size,
                "unarchived_bytes": unarchived_bytes,
                "potential_reclaim_bytes": potential,
                "damaged_segments": damaged_count,
                "priority": len(archive_candidates),
                "reasons": trigger_codes,
            })

        # ---- 8. alerts, projected state, mode --------------------------------
        alerts: list[dict[str, Any]] = []
        if quota_alert_code is not None and quota_alert_threshold is not None:
            alerts.append({
                "code": quota_alert_code,
                "level": quota_level,
                "metric": "quota_usage",
                "threshold_ratio": quota_alert_threshold,
                "value": usage_ratio,
                "message": (
                    f"录制配额已使用 {usage_ratio * 100:.1f}%"
                    f"（≥{quota_alert_threshold * 100:.0f}% 阈值）"
                ),
            })
        if disk_alert_code == "disk_below_min_free" and free_bytes is not None:
            alerts.append({
                "code": "disk_below_min_free",
                "level": "critical",
                "metric": "disk_free",
                "threshold_bytes": self.min_free_bytes,
                "value": free_bytes,
                "message": (
                    f"磁盘剩余 {free_bytes} 字节，低于最小保留空间 "
                    f"{self.min_free_bytes} 字节"
                ),
            })
        elif disk_alert_code == "disk_low" and free_bytes is not None:
            alerts.append({
                "code": "disk_low",
                "level": "warning",
                "metric": "disk_free",
                "threshold_bytes": self.disk_warn_free_bytes,
                "value": free_bytes,
                "message": (
                    f"磁盘剩余 {free_bytes} 字节，低于预警线 "
                    f"{self.disk_warn_free_bytes} 字节"
                ),
            })

        level = "ok"
        for candidate_level in (quota_level, "ok" if disk_level == "unknown" else disk_level):
            if _LEVEL_RANK[candidate_level] > _LEVEL_RANK[level]:
                level = candidate_level

        archive_note = "已归档" if self.archive_required else ""
        if quota_shortfall:
            _warning(
                warnings, "quota_target_not_met",
                f"可清理的{archive_note}分段不足：清理后预计 {projected_used} 字节，"
                f"仍高于低水位 {target_used_bytes} 字节，缺口 {quota_shortfall} 字节；"
                + ("请先归档其它会话或人工处置受保护/损坏段"
                   if self.archive_required
                   else "请人工处置受保护/损坏/不完整会话，或调整保留策略"),
            )
        if disk_shortfall:
            _warning(
                warnings, "disk_target_not_met",
                f"可清理的{archive_note}分段不足：清理后预计剩余 {projected_free} 字节，"
                f"仍低于目标 {target_free_bytes} 字节，缺口 {disk_shortfall} 字节",
            )
        if self.archive_required and any(
            expired_by_session[sess.session_id] and not seg.archived
            for sess in sessions_sorted for seg in sess.segments
        ):
            _warning(
                warnings, "expired_unarchived_kept",
                "存在已到保留时长但仍未归档的分段；按“未归档绝不删除”规则保留，"
                "请先完成归档",
            )

        pending_delete: list[dict[str, Any]] = []
        if apply:
            pending_delete = [
                {
                    **entry,
                    "reasons": list(entry["reasons"]),
                }
                for entry in delete_candidates
            ]

        warnings.sort(key=lambda item: (
            item["code"],
            item.get("session_id", ""),
            item.get("ordinal", -1),
            item["message"],
        ))

        plan: dict[str, Any] = {
            "schema": PLAN_SCHEMA,
            "mode": "apply" if apply else "dry_run",
            "dry_run": not apply,
            "executed": False,
            "now_ms": effective_now,
            "alert_level": level,
            "alerts": alerts,
            "triggers": {
                "quota_pressure": quota_pressure,
                "disk_pressure": disk_pressure,
                "age_expired": age_expired_any,
            },
            "policy": {
                "quota_bytes": self.quota_bytes,
                "min_free_bytes": self.min_free_bytes,
                "keep_recent_sessions": self.keep_recent_sessions,
                "max_age_ms": self.max_age_ms,
                "warn_ratio": self.warn_ratio,
                "high_ratio": self.high_ratio,
                "critical_ratio": self.critical_ratio,
                "reclaim_ratio": self.reclaim_ratio,
                "target_ratio": self.target_ratio,
                "disk_warn_free_bytes": self.disk_warn_free_bytes,
                "target_free_bytes": target_free_bytes,
                "archive_grace_ms": self.archive_grace_ms,
                "allow_damaged_delete": self.allow_damaged_delete,
                "archive_required": self.archive_required,
                "whole_sessions": self.whole_sessions,
            },
            "quota": {
                "used_bytes": used_bytes,
                "quota_bytes": self.quota_bytes,
                "usage_ratio": usage_ratio,
                "usage_percent": usage_ratio * 100,
                "level": quota_level,
                "warn_ratio": self.warn_ratio,
                "high_ratio": self.high_ratio,
                "critical_ratio": self.critical_ratio,
                "reclaim_ratio": self.reclaim_ratio,
                "target_ratio": self.target_ratio,
                "target_used_bytes": target_used_bytes,
                "over_quota_bytes": max(0, used_bytes - self.quota_bytes),
                "cleanup_triggered": quota_pressure,
            },
            "disk": {
                "free_bytes": free_bytes,
                "min_free_bytes": self.min_free_bytes,
                "warn_free_bytes": self.disk_warn_free_bytes,
                "target_free_bytes": target_free_bytes,
                "level": disk_level,
                "cleanup_triggered": disk_pressure,
                "shortfall_bytes": (
                    max(0, self.min_free_bytes - free_bytes)
                    if free_bytes is not None else 0
                ),
            },
            "archive_candidates": archive_candidates,
            "delete_candidates": delete_candidates,
            "pending_delete": pending_delete,
            "must_keep": must_keep,
            "damaged": damaged,
            "retained": retained,
            "estimated_freed_bytes": freed_bytes,
            "projected": {
                "used_bytes": projected_used,
                "usage_ratio": projected_used / self.quota_bytes,
                "usage_percent": projected_used / self.quota_bytes * 100,
                "free_bytes": projected_free,
                "freed_bytes": freed_bytes,
                "target_used_bytes": target_used_bytes,
                "target_free_bytes": target_free_bytes,
                "quota_shortfall_bytes": quota_shortfall,
                "disk_shortfall_bytes": disk_shortfall,
                "shortfall_bytes": shortfall_bytes,
                "target_met": target_met,
                "quota_target_met": quota_shortfall == 0,
                "disk_target_met": disk_shortfall == 0,
            },
            "counts": {
                "sessions": len(sessions_sorted),
                "active_sessions": sum(1 for sess in sessions_sorted if sess.active),
                "segments": len(merged),
                "archive_candidates": len(archive_candidates),
                "delete_candidates": len(delete_candidates),
                "pending_delete": len(pending_delete),
                "must_keep": len(must_keep),
                "damaged": len(damaged),
                "retained": len(retained),
            },
            "warnings": warnings,
        }
        if self.whole_sessions:
            plan["counts"]["whole_eligible_sessions"] = len(whole_eligible_sessions)
            plan["counts"]["selected_sessions"] = len(selected_whole_session_ids)
            plan["whole_eligible"] = [
                {
                    "session_id": sess.session_id,
                    "started_at": sess.effective_started_at,
                    "size_bytes": sess.accounted_size,
                    "segments": len(sess.segments),
                    "ordinals": [seg.ordinal for seg in sess.segments],
                }
                for sess in whole_eligible_sessions
            ]
        return plan


# ---------------------------------------------------------------------------
# Input helpers
# ---------------------------------------------------------------------------


@dataclass
class _Session:
    session_id: str
    started_at: int | None
    effective_started_at: int | None
    active: bool
    archived_declared: bool
    archived_at: int | None
    declared_size: int | None
    incomplete: bool
    folder: str | None
    segments: list["_Segment"] = field(default_factory=list)
    accounted_size: int = 0
    status: str = ""
    stopped_at: int | None = None


@dataclass
class _Segment:
    session_id: str
    ordinal: int
    name: str
    size: int
    path: str | None
    started_at: int | None
    complete: bool | None
    corrupt: bool
    missing: bool
    damage_kind: str | None
    raw_archived: bool | None = None
    raw_archived_at: int | None = None
    archived: bool = False
    archived_at: int | None = None


def _require_int(name: str, value: Any, *, minimum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise RetentionValidationError(f"{name} 必须是整数，收到 {value!r}")
    if minimum is not None and value < minimum:
        raise RetentionValidationError(f"{name} 不能小于 {minimum}，收到 {value}")
    return value


def _require_ratio(name: str, value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RetentionValidationError(f"{name} 必须是数值，收到 {value!r}")
    if not math.isfinite(float(value)) or not (0 < float(value) <= 1.0):
        raise RetentionValidationError(f"{name} 必须在 (0, 1] 内，收到 {value!r}")
    return float(value)


def _require_session_id(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise RetentionValidationError(f"session_id 必须是非空字符串，收到 {value!r}")
    return value.strip()


def _to_int(value: Any) -> int | None:
    """Best-effort integer parsing; malformed/boolean values become None."""

    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if math.isfinite(value) else None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return int(text, 10)
        except ValueError:
            return None
    return None


def _to_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    return None


def _warning(
    warnings: list[dict[str, Any]], code: str, message: str, *,
    session_id: str | None = None, ordinal: int | None = None,
) -> None:
    item: dict[str, Any] = {"code": code, "message": message}
    if session_id is not None:
        item["session_id"] = session_id
    if ordinal is not None:
        item["ordinal"] = ordinal
    warnings.append(item)


def _coerce_archive_state(
    archived: ArchiveState | Mapping[str, Any] | Iterable[str] | str | None,
) -> tuple[set[str], set[tuple[str, int]]]:
    sessions: set[str] = set()
    segments: set[tuple[str, int]] = set()
    if archived is None:
        return sessions, segments
    if isinstance(archived, ArchiveState):
        sessions.update(archived.sessions)
        segments.update(archived.segments)
        return sessions, segments
    if isinstance(archived, str):
        sessions.add(_require_session_id(archived))
        return sessions, segments
    if isinstance(archived, Mapping):
        unknown_keys = set(archived) - {"sessions", "segments"}
        if unknown_keys:
            raise RetentionValidationError(
                "archived 映射仅支持 sessions/segments 键，收到多余键："
                + "、".join(sorted(map(str, unknown_keys))))
        for item in archived.get("sessions") or ():
            sessions.add(_require_session_id(item))
        for item in archived.get("segments") or ():
            session_id, ordinal = _segment_ref(item)
            segments.add((session_id, ordinal))
        return sessions, segments
    if not isinstance(archived, Iterable):
        raise RetentionValidationError(
            "archived 必须是 ArchiveState、映射或会话 ID 的可迭代对象")
    for item in archived:
        if isinstance(item, (tuple, list)):
            session_id, ordinal = _segment_ref(item)
            segments.add((session_id, ordinal))
        elif isinstance(item, Mapping):
            session_id, ordinal = _segment_ref(item)
            segments.add((session_id, ordinal))
        else:
            sessions.add(_require_session_id(item))
    return sessions, segments


def _segment_ref(item: Any) -> tuple[str, int]:
    if isinstance(item, Mapping):
        session_id = _require_session_id(item.get("session_id"))
        ordinal = _to_int(item.get("ordinal"))
    elif isinstance(item, (tuple, list)) and len(item) == 2:
        session_id = _require_session_id(item[0])
        ordinal = _to_int(item[1])
    else:
        raise RetentionValidationError(
            f"分段归档引用必须是 (session_id, ordinal) 或带这两个字段的映射，收到 {item!r}")
    if ordinal is None or ordinal < 0:
        raise RetentionValidationError(f"分段归档引用缺少有效 ordinal：{item!r}")
    return session_id, ordinal


def _coerce_active_ids(active_session_ids: Iterable[str] | str | None) -> set[str]:
    if active_session_ids is None:
        return set()
    if isinstance(active_session_ids, str):
        return {_require_session_id(active_session_ids)}
    if isinstance(active_session_ids, (bytes, Mapping)) or not isinstance(
            active_session_ids, Iterable):
        raise RetentionValidationError("active_session_ids 必须是会话 ID 的集合")
    return {_require_session_id(item) for item in active_session_ids}


def _parse_session(
    raw: Mapping[str, Any], session_id: str, archive_sessions: set[str],
    active_ids: set[str], warnings: list[dict[str, Any]],
) -> _Session:
    started_raw = raw.get("started_at")
    started_at = _to_int(started_raw)
    if started_raw is not None and (started_at is None or started_at < 0):
        _warning(
            warnings, "session_started_at_invalid",
            f"会话 {session_id} 的 started_at={started_raw!r} 无效，已忽略",
            session_id=session_id,
        )
        started_at = None

    if "size_bytes" in raw and raw.get("size_bytes") is not None:
        size_raw = raw.get("size_bytes")
    else:
        size_raw = raw.get("size")
    declared_size: int | None = None
    if size_raw is not None:
        parsed_size = _to_int(size_raw)
        if parsed_size is None or parsed_size < 0:
            _warning(
                warnings, "session_size_invalid",
                f"会话 {session_id} 的 size_bytes={size_raw!r} 无效，按 0 估算",
                session_id=session_id,
            )
            declared_size = 0
        else:
            declared_size = parsed_size

    archived_flag = _to_bool(raw.get("archived"))
    if raw.get("archived") is not None and archived_flag is None:
        _warning(
            warnings, "archived_flag_invalid",
            f"会话 {session_id} 的 archived={raw.get('archived')!r} 不是布尔值，已忽略",
            session_id=session_id,
        )
    archived_at_raw = raw.get("archived_at")
    archived_at = _to_int(archived_at_raw)
    if archived_at_raw is not None and (archived_at is None or archived_at < 0):
        _warning(
            warnings, "archived_at_invalid",
            f"会话 {session_id} 的 archived_at={archived_at_raw!r} 无效，已忽略",
            session_id=session_id,
        )
        archived_at = None
    declared_archived = bool(
        archived_flag is True or archived_at is not None or session_id in archive_sessions
    )

    incomplete_flag = _to_bool(raw.get("incomplete"))
    folder_raw = raw.get("folder")
    folder = folder_raw if isinstance(folder_raw, str) and folder_raw else None
    status_raw = raw.get("status")
    status = status_raw.strip().lower() if isinstance(status_raw, str) else ""
    stopped_raw = _to_int(raw.get("stopped_at"))
    stopped_at = stopped_raw if stopped_raw is not None and stopped_raw >= 0 else None

    active = _session_is_active(raw, session_id, active_ids)
    return _Session(
        session_id=session_id,
        started_at=started_at,
        effective_started_at=started_at,
        active=active,
        archived_declared=declared_archived,
        archived_at=archived_at,
        declared_size=declared_size,
        incomplete=incomplete_flag is True,
        folder=folder,
        status=status,
        stopped_at=stopped_at,
    )


def _session_is_active(
    raw: Mapping[str, Any], session_id: str, active_ids: set[str],
) -> bool:
    """Conservative activity detection.

    Explicit live ids and active flags win first.  ``status="recording"`` is
    always protected (a hard-killed process leaves the row in that state, and
    deleting it without reconciliation is exactly the accident this planner
    must avoid).  Only a terminal status or a recorded ``stopped_at`` makes a
    session without explicit flags inactive; unknown shapes stay protected.
    """

    if session_id in active_ids:
        return True
    active_flag = _to_bool(raw.get("active"))
    unfinished_flag = _to_bool(raw.get("unfinished"))
    if active_flag is True or unfinished_flag is True:
        return True
    status_raw = raw.get("status")
    status = ""
    if isinstance(status_raw, str):
        status = status_raw.strip().lower()
    elif status_raw is not None:
        status = str(status_raw).strip().lower()
    if status == "recording":
        return True
    if active_flag is False:
        return False
    if status in _TERMINAL_STATUSES:
        return False
    if status:
        # Unknown non-terminal status: do not risk deleting live data.
        return True
    if raw.get("stopped_at") is not None:
        return False
    return True


def _segment_ordinal(
    raw: Mapping[str, Any], list_index: int, session_id: str,
    warnings: list[dict[str, Any]],
) -> int:
    ordinal = _to_int(raw.get("ordinal"))
    inferred = ordinal is None or ordinal < 0
    if inferred:
        name = raw.get("name")
        if isinstance(name, str):
            match = _SEGMENT_ORDINAL.search(name)
            if match:
                ordinal = int(match.group(1))
        if ordinal is None or ordinal < 0:
            ordinal = list_index
        _warning(
            warnings, "segment_ordinal_inferred",
            f"会话 {session_id} 的分段缺少有效 ordinal，按 {ordinal} 处理",
            session_id=session_id, ordinal=ordinal,
        )
    return int(ordinal)


def _parse_segment(
    raw: Mapping[str, Any], session_id: str, ordinal: int,
    warnings: list[dict[str, Any]],
) -> _Segment:
    name_raw = raw.get("name")
    name = name_raw.strip() if isinstance(name_raw, str) else ""
    path_raw = raw.get("path")
    path = path_raw if isinstance(path_raw, str) and path_raw else None
    started_raw = raw.get("started_at")
    started_at = _to_int(started_raw)

    size_raw = raw.get("size_bytes") if "size_bytes" in raw and raw.get("size_bytes") is not None else raw.get("size")
    parsed_size = _to_int(size_raw)
    if size_raw is None:
        size = 0
    elif parsed_size is None or parsed_size < 0:
        _warning(
            warnings, "segment_size_invalid",
            f"会话 {session_id} 的分段 {ordinal} 大小 {size_raw!r} 无效，按 0 估算",
            session_id=session_id, ordinal=ordinal,
        )
        size = 0
    else:
        size = parsed_size

    status_raw = raw.get("status")
    status = status_raw.strip().lower() if isinstance(status_raw, str) else ""
    missing_flag = _to_bool(raw.get("missing"))
    exists_flag = _to_bool(raw.get("exists"))
    missing = bool(
        missing_flag is True or exists_flag is False or status == "missing"
    )
    corrupt_flag = _to_bool(raw.get("corrupt"))
    corrupt = bool(corrupt_flag is True or status == "corrupt")

    explicit_complete = _to_bool(raw.get("complete"))
    explicit_incomplete = _to_bool(raw.get("incomplete"))
    if status == "incomplete":
        explicit_incomplete = True
    elif status == "complete" and explicit_complete is None and explicit_incomplete is None:
        explicit_complete = True
    name_incomplete = name.endswith(".incomplete")

    complete: bool | None
    if name_incomplete or explicit_incomplete is True:
        complete = False
    elif explicit_complete is not None:
        complete = explicit_complete
    elif explicit_incomplete is False:
        complete = True
    elif name.endswith(".mcap"):
        complete = True
    else:
        complete = None

    if missing:
        # A missing file frees no bytes and is not a complete recording; the
        # original flags are still surfaced in the damaged list.
        size = 0
        complete = False

    if missing:
        damage_kind: str | None = "missing"
    elif corrupt:
        damage_kind = "corrupt"
    elif complete is False:
        damage_kind = "incomplete"
    elif complete is None:
        damage_kind = "unknown"
    else:
        damage_kind = None

    if not name:
        _warning(
            warnings, "segment_name_missing",
            f"会话 {session_id} 的分段 {ordinal} 缺少 name，保守保留、不参与删除",
            session_id=session_id, ordinal=ordinal,
        )

    raw_archived = _to_bool(raw.get("archived"))
    if raw.get("archived") is not None and raw_archived is None:
        _warning(
            warnings, "archived_flag_invalid",
            f"会话 {session_id} 的分段 {ordinal} archived 值无效，已忽略",
            session_id=session_id, ordinal=ordinal,
        )
    archived_at_raw = raw.get("archived_at")
    raw_archived_at = _to_int(archived_at_raw)
    if archived_at_raw is not None and (raw_archived_at is None or raw_archived_at < 0):
        _warning(
            warnings, "archived_at_invalid",
            f"会话 {session_id} 的分段 {ordinal} archived_at 值无效，已忽略",
            session_id=session_id, ordinal=ordinal,
        )
        raw_archived_at = None

    return _Segment(
        session_id=session_id,
        ordinal=int(ordinal),
        name=name,
        size=size,
        path=path,
        started_at=started_at,
        complete=complete,
        corrupt=corrupt,
        missing=missing,
        damage_kind=damage_kind,
        raw_archived=raw_archived,
        raw_archived_at=raw_archived_at,
    )


def _apply_segment_archive(sess: _Session, archive_segments: set[tuple[str, int]]) -> None:
    for seg in sess.segments:
        in_state = (seg.session_id, seg.ordinal) in archive_segments
        if seg.raw_archived is True or seg.raw_archived_at is not None or in_state:
            seg.archived = True
        elif seg.raw_archived is False:
            # An explicit per-segment "not archived" blocks session-level
            # archival: never infer that an unarchived segment is safe to
            # delete just because its siblings/session were archived.
            seg.archived = False
        else:
            seg.archived = sess.archived_declared
        if seg.archived:
            seg.archived_at = (
                seg.raw_archived_at
                if seg.raw_archived_at is not None
                else sess.archived_at
            )
        else:
            seg.archived_at = None
