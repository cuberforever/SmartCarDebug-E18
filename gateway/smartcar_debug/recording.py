"""Unindexed MCAP segments with a bounded, independent writer thread.

The on-disk format and the public ``Segment`` / ``Recorder`` API are kept
compatible with the previous implementation.  The transition to V5 P1 adds an
optional :class:`smartcar_debug.history.History` index:

* session start/stop, stop reason and counters are written to SQLite,
* every opened/completed segment is registered with its file name, size,
  MCAP time span, sample count and complete/corrupt flags,
* LOG events received from the device are batch-indexed (queued from the
  caller thread, flushed by the writer thread),
* parameter writes with before/requested/read-back values are recorded,
* queue-full drops are recorded as gap events, and explicit gaps can be
  recorded by the caller,
* the recorder itself never deletes a history file or recording.  Automatic
  cleanup of old, completed sessions is a separate opt-in service
  (:mod:`smartcar_debug.retention_service`, enabled by default and started by
  the application lifespan); it is outside this module.

The recorder itself never deletes recordings and keeps the existing quota /
minimum-free-space stop reasons.  The total ``quota`` is a **soft** limit:
fixed MCAP structure (header/source metadata/schema/channel metadata, plus the
``smartcar-end`` record and footer) is reserved before each sample is written,
so a session that fits its quota does not exceed it.  A brand-new session with
an extremely small quota (smaller than one segment's structure) may still write
one complete segment with at least one sample so the result stays readable;
the state/session metadata expose ``quota_mode="soft"`` and the structure
reserve.  Samples that cannot be written because the quota was reached (the
current sample and the rest of the queued batch) are counted in ``dropped``
and recorded as a ``quota_exhausted`` gap, and the stop reason remains
``已达到录制总配额``.  If no history index is configured the recorder behaves
exactly as before (MCAP only).

The start-time free-space check in :meth:`Recorder.start` stays a synchronous
``ValueError`` and never creates a session.  A session that was accepted can
still fall below ``minimum`` while it is running: the writer re-checks free
space before every sample (so both the start of a batch and the middle of it
are covered).  When the threshold is breached, the sample that could not be
written, the rest of its batch and every queued batch are counted in
``dropped``/``disk_dropped`` and recorded as a ``disk_low`` gap; the stop
reason is ``磁盘剩余空间不足`` and the session is finalized as ``incomplete``.
Write failures (including a disk-full ``OSError``) use the same accounting with
``disk_full``/``write_failed`` gaps, an incomplete segment and session, and the
``写盘失败`` stop reason.  Unwritten samples are therefore never reported as a
clean, zero-drop session.
"""

import errno
import json
import os
from pathlib import Path
from queue import Empty, Full, Queue
import shutil
import struct
import threading
import time
from uuid import uuid4

from .history import History


MAGIC = b"\x89MCAP0\r\n"

QUOTA_MODE = "soft"
QUOTA_REASON = "已达到录制总配额"
LOW_DISK_REASON = "磁盘剩余空间不足"
# Exact bytes appended by Segment.close(complete=True): footer record (9+4) +
# data-end record (9+16) + trailing MAGIC (8).
SEGMENT_FOOTER_BYTES = 13 + 25 + len(MAGIC)
# Reserve for the variable-length ``smartcar-end`` metadata record.
END_METADATA_RESERVE_BYTES = 512


def _segment_structure_reserve(field_count):
    """Conservative bytes reserved for a new segment's structure.

    MCAP requires a header, source metadata, schema and one channel record per
    variable before the first sample.  The estimate deliberately exceeds the
    encoded size for normal metadata so quota checks never under-estimate.
    """

    return 1024 + 512 * max(0, int(field_count))


def string(value):
    data = value.encode("utf-8")
    return struct.pack("<I", len(data)) + data


def meta(values):
    data = b"".join(string(key) + string(str(value)) for key, value in values.items())
    return struct.pack("<I", len(data)) + data


def _now_ms():
    return int(time.time() * 1000)


def _write_drop_reason(exc):
    """Gap reason for an exception raised while writing samples."""

    if isinstance(exc, OSError) and (
            getattr(exc, "errno", None) == errno.ENOSPC
            or getattr(exc, "winerror", None) == 112):
        return "disk_full"
    return "write_failed"


def _variable_payload(variable):
    """Serialize the variable metadata the history index keeps per session."""

    result = {}
    for name in ("key", "name", "file", "line", "unit", "type_name", "encoding",
                 "size", "address", "scope", "section", "writable", "readable"):
        value = getattr(variable, name, None)
        if value is not None:
            result[name] = value
    return result


class Segment:
    def __init__(self, path, fields, info):
        self.path = path
        self.file = path.open("xb")
        self.file.write(MAGIC)
        self.record(1, string("") + string("smartcar-debug"))
        self.record(12, string("smartcar-source") + meta(info))
        self.channels = {}
        self.record(3, struct.pack("<H", 1) + string("smartcar.scalar") + string("jsonschema")
                    + string('{"type":"object","properties":{"value":{"type":["number","null"]},"generation":{"type":"integer"}}}'))
        for index, variable in enumerate(fields.values(), 1):
            self.channels[variable.key] = index
            details = dict(key=variable.key, file=variable.file, type=variable.type_name)
            for name in ("unit", "line", "size", "encoding"):
                value = getattr(variable, name, None)
                if value is not None:
                    details[name] = value
            self.record(4, struct.pack("<HH", index, 1) + string(variable.name) + string("json")
                        + meta(details))

    def record(self, opcode, body):
        self.file.write(struct.pack("<BQ", opcode, len(body)))
        self.file.write(body)

    def sample(self, key, seq, micros, value, generation):
        ns = micros * 1000
        self.record(5, struct.pack("<HIQQ", self.channels[key], seq & 0xFFFFFFFF, ns, ns)
                    + json.dumps(dict(value=value, generation=generation), separators=(",", ":")).encode())

    @staticmethod
    def sample_size(key, seq, micros, value, generation):
        """Exact encoded size of one sample record (including its 9-byte header)."""

        payload = json.dumps(dict(value=value, generation=generation),
                             separators=(",", ":")).encode()
        return 9 + 2 + 4 + 8 + 8 + len(payload)

    def close(self, complete):
        if not self.file.closed:
            try:
                if complete:
                    self.record(15, struct.pack("<I", 0))
                    self.record(2, struct.pack("<QQI", 0, 0, 0))
                    self.file.write(MAGIC)
                    self.file.flush()
                    os.fsync(self.file.fileno())
            finally:
                self.file.close()
        if complete:
            return self.path.rename(self.path.with_suffix(""))
        return self.path


class Recorder:
    def __init__(self, folder, minimum, quota, part_seconds, part_bytes, *,
                 history=None, store=None):
        self.folder = Path(folder)
        self.minimum, self.quota = minimum, quota
        self.part_seconds, self.part_bytes = part_seconds, part_bytes
        self.thread = None
        self.device = None
        self.demand = {}
        self.queue = Queue(maxsize=128)
        self.stop_requested = threading.Event()
        self.session = None
        self.stop_reason = ""
        self.written = 0
        self.dropped = 0
        self.quota_dropped = 0
        self.disk_dropped = 0
        self.segments = 0
        self.free = 0
        # V5 P1 history index (optional; MCAP recording works without it).
        self.store = store
        self.history = history
        self.history_error = ""
        if self.history is None and store is not None:
            try:
                self.history = History(store, self.folder)
            except Exception as exc:  # keep recording even if the index is unavailable
                self.history_error = f"初始化录制历史索引失败：{exc}"
        self.gaps = 0
        self.events = 0
        self.origin = "manual"
        self._session_indexed = False
        self._variables = {}
        self._build_id = None
        self._mcu_session = None
        self._boot_id = None
        self._log_queue = Queue(maxsize=4096)
        self._drop_lock = threading.Lock()
        self._drop_ranges = []
        self._log_dropped = 0
        self._last_progress = 0.0

    @property
    def active(self):
        return self.thread is not None and self.thread.is_alive() and not self.stop_requested.is_set()

    def attach_history(self, history):
        """Attach/replace the history index before a session starts."""

        if not isinstance(history, History):
            raise TypeError("history 必须是 History 对象")
        if self.thread is not None and self.thread.is_alive():
            raise ValueError("录制进行中不能更换历史索引")
        self.history = history
        self.history_error = ""
        return self

    # -- writer lifecycle -----------------------------------------------------

    def start(self, device, demand, *, origin="manual"):
        if self.thread and self.thread.is_alive():
            raise ValueError("已有录制会话")
        self.folder.mkdir(parents=True, exist_ok=True)
        self.free = shutil.disk_usage(self.folder).free
        if self.free < self.minimum:
            raise ValueError(LOW_DISK_REASON)
        backend = getattr(device, "backend", None)
        self.device, self.demand = device.key, dict(demand)
        self.session = uuid4().hex
        self.queue = Queue(maxsize=128)
        self._log_queue = Queue(maxsize=4096)
        self._drop_lock = threading.Lock()
        self._drop_ranges = []
        self._log_dropped = 0
        self._last_progress = 0.0
        self.stop_requested.clear()
        self.stop_reason = ""
        self.written = self.dropped = self.segments = 0
        self.quota_dropped = 0
        self.disk_dropped = 0
        self.gaps = self.events = 0
        self.origin = origin if isinstance(origin, str) and origin else "manual"
        self._variables = {key: variable for key, (variable, _period) in demand.items()}
        self._build_id = getattr(backend, "build_id", None)
        self._mcu_session = getattr(backend, "session", None)
        self._boot_id = getattr(backend, "boot_id", None)
        started_at = _now_ms()
        fields = {key: variable for key, (variable, _period) in demand.items()}
        details = dict(device=device.key, session_id=self._mcu_session,
                       build_id=self._build_id, index=device.index["digest"],
                       epoch="MCU monotonic time in nanoseconds",
                       recording_session_id=self.session, started_at_ms=started_at,
                       origin=self.origin)
        self._start_history(device, fields, started_at)
        self.thread = threading.Thread(target=self._run, args=(fields, details), daemon=True,
                                       name="mcap-writer")
        self.thread.start()

    def _start_history(self, device, fields, started_at):
        self._session_indexed = False
        if self.history is None:
            return
        try:
            self.history.start_session(
                self.session, device_id=device.key, build_id=self._build_id,
                index_digest=device.index["digest"], started_at=started_at,
                folder=self.folder, origin=self.origin,
                variables=[_variable_payload(variable) for variable in fields.values()],
                device_name=getattr(device, "name", None),
                mcu_session_id=self._mcu_session, boot_id=self._boot_id,
                meta={"segment_seconds": self.part_seconds,
                      "segment_bytes": self.part_bytes,
                      "quota_bytes": self.quota,
                      "quota_mode": QUOTA_MODE,
                      "quota_structure_reserve_bytes": (
                          _segment_structure_reserve(len(fields))
                          + SEGMENT_FOOTER_BYTES + END_METADATA_RESERVE_BYTES),
                      "minimum_free_bytes": self.minimum})
        except Exception as exc:
            self.history_error = f"开始录制索引失败：{exc}"
            return
        self._session_indexed = True

    def stop(self, reason):
        self.stop_reason = reason
        self.stop_requested.set()

    def state(self):
        return dict(active=self.active, device_id=self.device, session_id=self.session,
                    segments=self.segments, samples=self.written, dropped=self.dropped,
                    remaining_bytes=self.free, reason=self.stop_reason, gaps=self.gaps,
                    events=self.events, origin=self.origin,
                    indexed=bool(self._session_indexed),
                    history_error=self.history_error,
                    quota=self.quota, quota_mode=QUOTA_MODE,
                    quota_structure_reserve_bytes=(
                        _segment_structure_reserve(len(self.demand))
                        + SEGMENT_FOOTER_BYTES + END_METADATA_RESERVE_BYTES),
                    quota_dropped=self.quota_dropped,
                    disk_dropped=self.disk_dropped)

    def file_list(self):
        return [dict(name=item.name, size=item.stat().st_size, complete=item.suffix == ".mcap")
                for item in sorted(self.folder.glob("*.mcap*")) if item.is_file()]

    # -- data feed ------------------------------------------------------------

    def feed(self, samples, generation):
        if not self.active:
            return
        selected = [item for item in samples if item[0] in self.demand]
        if not selected:
            return
        try:
            self.queue.put_nowait((generation, selected))
        except Full:
            with self._drop_lock:
                self.dropped += len(selected)
                self._drop_ranges.extend(
                    (item[0], item[1], item[2], "queue_full") for item in selected)
                if len(self._drop_ranges) > 200_000:
                    # Keep memory bounded on a sustained overload; the total
                    # ``dropped`` counter still accounts for every sample.
                    del self._drop_ranges[:len(self._drop_ranges) - 200_000]

    def _account_drops(self, samples, reason):
        """Count samples left unwritten for a quota, disk or write failure.

        ``samples`` is the current (not yet written) sample plus the rest of
        its batch or the batches still waiting in the queue.  They are included
        in ``dropped`` and recorded as a gap with ``reason`` by
        :meth:`_flush_drops` so the loss is visible in session statistics
        instead of disappearing.  Quota drops are additionally counted in
        ``quota_dropped``; disk/low-space/write drops in ``disk_dropped``.
        """

        if not samples:
            return 0
        with self._drop_lock:
            self.dropped += len(samples)
            if reason == "quota_exhausted":
                self.quota_dropped += len(samples)
            else:
                self.disk_dropped += len(samples)
            self._drop_ranges.extend(
                (item[0], item[1], item[2], reason) for item in samples)
            if len(self._drop_ranges) > 200_000:
                del self._drop_ranges[:len(self._drop_ranges) - 200_000]
        return len(samples)

    def _account_quota_drops(self, samples):
        """Count samples left unwritten because the recording quota was hit.

        ``samples`` is the current (not yet written) sample plus the rest of
        its batch.  They are included in ``dropped``/``quota_dropped`` and
        recorded as a ``quota_exhausted`` gap by :meth:`_flush_drops` so the
        loss is visible in session statistics instead of disappearing.
        """

        return self._account_drops(samples, "quota_exhausted")

    def _drain_drop_queue(self, reason):
        """Account every batch that was already queued when a stop hit."""

        remaining = []
        while True:
            try:
                _generation, samples = self.queue.get_nowait()
            except Empty:
                break
            remaining.extend(samples)
        if remaining:
            self._account_drops(remaining, reason)

    def _drain_quota_queue(self):
        """Account every batch that was already queued when the quota hit."""

        self._drain_drop_queue("quota_exhausted")

    # -- history index helpers ------------------------------------------------

    def _history_call(self, label, method, *args, **kwargs):
        if not self._session_indexed or self.history is None:
            return None
        try:
            return getattr(self.history, method)(*args, **kwargs)
        except Exception as exc:
            self.history_error = f"{label}失败：{exc}"
            return None

    def _register_segment(self, ordinal, name, started_at, started_us, size_bytes, samples):
        self._history_call("登记录制分段", "register_segment",
                           self.session, ordinal, name, started_at=started_at,
                           started_us=started_us, size_bytes=size_bytes, samples=samples)

    def _finish_segment(self, ordinal, name, started_us, ended_us, ended_at,
                        size_bytes, samples, complete, corrupt, error, close_reason):
        self._history_call("完成录制分段", "finish_segment", self.session, ordinal,
                           name=name, started_us=started_us, ended_us=ended_us,
                           ended_at=ended_at, size_bytes=size_bytes, samples=samples,
                           complete=complete, corrupt=corrupt, error=error,
                           close_reason=close_reason)

    def _progress(self, segment, ordinal, samples, last_us):
        now = time.monotonic()
        if now - self._last_progress < 1.0:
            return
        self._last_progress = now
        if not self._session_indexed:
            return
        self._history_call("更新录制进度", "update_session_progress", self.session,
                           samples=self.written, dropped=self.dropped, gaps=self.gaps,
                           events=self.events)
        if segment is None or segment.file.closed:
            return
        try:
            size = segment.file.tell()
        except (OSError, ValueError):
            size = None
        self._history_call("更新分段进度", "update_segment_progress", self.session,
                           ordinal, size_bytes=size, samples=samples,
                           ended_us=last_us, ended_at=_now_ms())

    def _flush_events(self, force=False):
        if self._log_queue is None:
            return
        items = []
        while True:
            try:
                items.append(self._log_queue.get_nowait())
            except Empty:
                break
            if len(items) >= 500 and not force:
                break
        if not items:
            return
        if not self._session_indexed:
            return
        result = self._history_call("记录 LOG 事件", "record_logs",
                                    self.session, items)
        if result is not None:
            self.events += len(result)
            return
        # A malformed record in the batch must not discard the whole batch.
        if self.history is not None:
            for item in items:
                event = self._history_call("记录 LOG 事件", "record_log",
                                           self.session, **item)
                if event is not None:
                    self.events += 1

    def _flush_drops(self):
        with self._drop_lock:
            ranges, self._drop_ranges = self._drop_ranges, []
            log_dropped, self._log_dropped = self._log_dropped, 0
        if not ranges and not log_dropped:
            return
        if not self._session_indexed:
            return
        if log_dropped:
            event = self._history_call(
                "记录事件队列缺口", "record_gap", self.session,
                "event_queue_full", data={"dropped_events": log_dropped,
                                          "queue": "history_events"})
            if event is not None:
                self.gaps += 1
                self.events += 1
        groups = {}
        for item in ranges:
            key, sequence, micros = item[0], item[1], item[2]
            reason = item[3] if len(item) > 3 else "queue_full"
            groups.setdefault((reason, key), []).append(
                (sequence & 0xFFFFFFFF, micros))
        for (reason, key), points in groups.items():
            points.sort(key=lambda item: (item[1], item[0]))
            current = None
            segments = []
            for sequence, micros in points:
                if current is not None and ((sequence - current[1]) & 0xFFFFFFFF) == 1:
                    current[1] = sequence
                    current[3] = micros
                    continue
                if current is not None:
                    segments.append(current)
                current = [sequence, sequence, micros, micros]
            if current is not None:
                segments.append(current)
            for first, last, first_us, last_us in segments:
                missing = (last - first + 1) & 0xFFFFFFFF
                if reason == "quota_exhausted":
                    text = f"{key}: 达到录制配额，丢弃 {missing} 个样本"
                    queue = "quota"
                elif reason == "disk_low":
                    text = f"{key}: 磁盘剩余空间不足，丢弃 {missing} 个样本"
                    queue = "disk"
                elif reason == "disk_full":
                    text = f"{key}: 磁盘已满，丢弃 {missing} 个样本"
                    queue = "disk"
                elif reason == "write_failed":
                    text = f"{key}: 写盘失败，丢弃 {missing} 个样本"
                    queue = "disk"
                else:
                    text = f"{key}: 写队列满，丢弃 {missing} 个样本"
                    queue = "samples"
                event = self._history_call(
                    "记录样本缺口", "record_gap", self.session, reason,
                    var_key=key, missing=missing, from_seq=first, to_seq=last,
                    from_us=first_us, to_us=last_us, source_us=last_us,
                    text=text,
                    data={"dropped": missing, "total_dropped": self.dropped,
                          "queue": queue})
                if event is not None:
                    self.gaps += 1
                    self.events += 1

    def _finish_history(self, ok):
        if not self._session_indexed or self.history is None:
            return
        reason = self.stop_reason or ("录制结束" if ok else "录制异常")
        try:
            meta = {"quota_dropped": self.quota_dropped,
                    "disk_dropped": self.disk_dropped}
            if self.history_error:
                meta["history_error"] = self.history_error
            self.history.finish_session(
                self.session, reason=reason, stopped_at=_now_ms(),
                samples=self.written, dropped=self.dropped,
                incomplete=not ok, status="completed" if ok else "incomplete",
                meta=meta)
        except Exception as exc:
            self.history_error = f"结束录制索引失败：{exc}"

    # -- writer thread --------------------------------------------------------

    def _close_segment(self, segment, ordinal, started_at, started_us, samples,
                       last_us, total, close_reason, complete=True, error=""):
        try:
            size = segment.file.tell()
        except (OSError, ValueError):
            size = 0
        final = segment.close(complete)
        try:
            size = final.stat().st_size
        except OSError:
            pass
        ended_at = _now_ms()
        self._finish_segment(ordinal, final.name, started_us, last_us, ended_at, size,
                             samples, complete, False, error, close_reason)
        if complete:
            self.segments += 1
            total += size
        return total

    def _check_low_disk(self):
        """Refresh free space and report whether it is below the minimum.

        Called before every sample: this covers both the start of a batch and
        the middle of it, so a runtime threshold breach stops the writer before
        the next sample is attempted.  The start-time rejection in :meth:`start`
        remains a synchronous ``ValueError`` and creates no session.
        """

        self.free = shutil.disk_usage(self.folder).free
        return self.free < self.minimum

    def _run(self, fields, info):
        segment = None
        began = 0.0
        ordinal = 0
        seg_samples = 0
        seg_started_at = 0
        seg_started_us = None
        seg_last_us = None
        total = 0
        opened = 0
        ok = True
        batch = None
        batch_index = 0
        drop_reason = None
        try:
            total = sum(item["size"] for item in self.file_list())
            while True:
                self._flush_events()
                if self.stop_requested.is_set() and self.queue.empty():
                    break
                try:
                    generation, samples = self.queue.get(timeout=0.15)
                except Empty:
                    self._flush_drops()
                    self._progress(segment, ordinal, seg_samples, seg_last_us)
                    continue
                now = time.monotonic()
                batch, batch_index = samples, 0
                disk_stopped = False
                quota_stopped = False
                for index, (key, seq, micros, value) in enumerate(samples):
                    batch_index = index
                    # A batch accepted while there was room may still fall
                    # below the threshold before or while it is written.  Stop
                    # at the first unaffordable sample and account everything
                    # from that sample onward (the rest of this batch plus any
                    # queued batches, drained below).
                    if self._check_low_disk():
                        self.stop(LOW_DISK_REASON)
                        self._account_drops(samples[index:], "disk_low")
                        self._drain_drop_queue("disk_low")
                        drop_reason = "disk_low"
                        batch = None
                        disk_stopped = True
                        break
                    if segment and (now - began >= self.part_seconds
                                    or segment.file.tell() >= self.part_bytes):
                        total = self._close_segment(
                            segment, ordinal, seg_started_at, seg_started_us,
                            seg_samples, seg_last_us, total, "rotated")
                        segment = None
                        seg_samples = 0
                        seg_started_us = None
                        seg_last_us = None
                    sample_bytes = Segment.sample_size(
                        key, seq, micros, value, generation)
                    # A tiny quota that cannot even hold one segment's fixed
                    # structure may still bootstrap one readable segment with
                    # one sample; this is the documented soft-quota exception.
                    bootstrapping = (opened == 0 and self.written == 0
                                     and total == 0 and self.quota > 0)
                    if segment is None:
                        if not bootstrapping:
                            reserve = (_segment_structure_reserve(len(fields))
                                       + SEGMENT_FOOTER_BYTES
                                       + END_METADATA_RESERVE_BYTES)
                            if total + reserve + sample_bytes > self.quota:
                                self.stop(QUOTA_REASON)
                                self._account_quota_drops(samples[index:])
                                batch = None
                                quota_stopped = True
                                break
                        ordinal = self.segments
                        name = f"{self.session}-{ordinal:04d}.mcap.incomplete"
                        seg_started_at = _now_ms()
                        segment_info = dict(info, ordinal=ordinal,
                                            segment_started_at_ms=seg_started_at)
                        segment = Segment(self.folder / name, fields, segment_info)
                        opened += 1
                        seg_started_us = micros
                        seg_last_us = micros
                        seg_samples = 0
                        began = now
                        self._register_segment(ordinal, name, seg_started_at, micros,
                                               segment.file.tell(), 0)
                    projected = (total + segment.file.tell()
                                 + SEGMENT_FOOTER_BYTES
                                 + END_METADATA_RESERVE_BYTES + sample_bytes)
                    if (projected > self.quota
                            and not (bootstrapping and self.written == 0)):
                        self.stop(QUOTA_REASON)
                        self._account_quota_drops(samples[index:])
                        batch = None
                        quota_stopped = True
                        break
                    segment.sample(key, seq, micros, value, generation)
                    self.written += 1
                    seg_samples += 1
                    seg_last_us = micros
                batch = None
                if disk_stopped:
                    ok = False
                    break
                if quota_stopped or self.stop_reason == QUOTA_REASON:
                    self._drain_quota_queue()
                    break
                self._flush_drops()
                self._progress(segment, ordinal, seg_samples, seg_last_us)
            if segment is not None:
                segment.record(12, string("smartcar-end") + meta(dict(
                    dropped=self.dropped, reason=self.stop_reason,
                    samples=seg_samples, ended_at_ms=_now_ms(),
                    recording_session_id=self.session)))
                total = self._close_segment(
                    segment, ordinal, seg_started_at, seg_started_us, seg_samples,
                    seg_last_us, total, "stopped", complete=True)
                segment = None
        except OSError as exc:
            ok = False
            self.stop(f"写盘失败: {exc.strerror or type(exc).__name__}")
            drop_reason = _write_drop_reason(exc)
            # The sample whose write failed, the rest of its batch and any
            # queued batches were not persisted: account every one of them.
            if batch is not None:
                self._account_drops(batch[batch_index:], drop_reason)
                batch = None
            self._drain_drop_queue(drop_reason)
            if segment is not None:
                try:
                    self._close_segment(
                        segment, ordinal, seg_started_at, seg_started_us, seg_samples,
                        seg_last_us, total, "error", complete=False,
                        error=self.stop_reason)
                except OSError:
                    pass
                segment = None
        except Exception as exc:
            ok = False
            self.stop(f"录制内部错误: {type(exc).__name__}: {exc}")
            drop_reason = "write_failed"
            if batch is not None:
                self._account_drops(batch[batch_index:], drop_reason)
                batch = None
            self._drain_drop_queue(drop_reason)
            if segment is not None:
                try:
                    self._close_segment(
                        segment, ordinal, seg_started_at, seg_started_us, seg_samples,
                        seg_last_us, total, "error", complete=False,
                        error=self.stop_reason)
                except Exception:
                    pass
                segment = None
            raise
        finally:
            if segment is not None:
                try:
                    self._close_segment(
                        segment, ordinal, seg_started_at, seg_started_us, seg_samples,
                        seg_last_us, total, "error", complete=False,
                        error="写线程异常结束")
                except Exception:
                    pass
            if self.stop_reason == QUOTA_REASON:
                # Account batches that were queued concurrently with the stop.
                self._drain_quota_queue()
            elif drop_reason is not None:
                # The disk/write failure paths already accounted the current
                # batch; this catches any batch queued just before the stop.
                self._drain_drop_queue(drop_reason)
            self._flush_events(force=True)
            self._flush_drops()
            self._finish_history(ok)
            if self.history is not None:
                self.history.release_thread_connection()

    # -- event hooks used by Workbench / LogService ---------------------------

    @staticmethod
    def _record_payload(record, fields):
        if record is None:
            payload = {}
        elif isinstance(record, dict):
            payload = dict(record)
        elif isinstance(record, (tuple, list)) and len(record) == 7:
            boot_id, revision, sequence, source_us, site, truncated, text = record
            payload = dict(boot_id=boot_id, revision=revision, sequence=sequence,
                           source_us=source_us, site=site, truncated=truncated,
                           text=text)
        else:
            raise ValueError("LOG 记录必须是映射、7 元组或 None")
        payload.update(fields)
        return payload

    def record_log(self, unit, record=None, **fields):
        """Queue one LOG event for indexing.  Returns False when not recording."""

        if (not self.active or not self._session_indexed or self.history is None
                or self.session is None or self._log_queue is None):
            return False
        device_key = getattr(unit, "key", unit)
        if device_key != self.device:
            return False
        backend = getattr(unit, "backend", None)
        if backend is not None:
            if (self._mcu_session is not None
                    and getattr(backend, "session", None) not in (None, self._mcu_session)):
                return False
            if (self._build_id is not None
                    and getattr(backend, "build_id", None) not in (None, self._build_id)):
                return False
        payload = self._record_payload(record, fields)
        boot_id = payload.get("boot_id")
        if self._boot_id is not None and boot_id is not None and boot_id != self._boot_id:
            return False
        item = dict(
            ts_ms=payload.get("ts_ms") or _now_ms(),
            source_us=payload.get("source_us"), site=payload.get("site"),
            site_id=payload.get("site_id"), source=payload.get("source"),
            line=payload.get("line"), file_key=payload.get("file_key"),
            boot_id=boot_id, revision=payload.get("revision"),
            sequence=payload.get("sequence"),
            truncated=bool(payload.get("truncated", False)),
            alarm=bool(payload.get("alarm", False)),
            level=payload.get("level"), text=payload.get("text") or payload.get("body") or "",
            actor=payload.get("actor"), dedupe_key=payload.get("dedupe_key"),
        )
        try:
            self._log_queue.put_nowait(item)
        except Full:
            with self._drop_lock:
                self._log_dropped += 1
            return False
        return True

    def record_event(self, kind, **fields):
        """Record a structured event (session-scoped) while recording."""

        if not self.active or not self._session_indexed or self.history is None:
            return None
        fields = {key: value for key, value in fields.items()
                  if key not in ("session_id", "device_id", "build_id")}
        return self._history_call(
            "记录录制事件", "record_event", kind,
            session_id=self.session, device_id=self.device,
            build_id=self._build_id, **fields)

    def record_gap(self, reason, *, unit=None, **fields):
        """Record an explicit gap while recording (device offline, stall, ...)."""

        if not self.active or not self._session_indexed or self.history is None:
            return None
        if unit is not None and getattr(unit, "key", unit) != self.device:
            return None
        event = self._history_call("记录录制缺口", "record_gap",
                                   self.session, reason, **fields)
        if event is not None:
            self.gaps += 1
            self.events += 1
        return event

    def record_param(self, unit, var_key, **fields):
        """Record a parameter write with before/requested/read-back values."""

        if not self.active or not self._session_indexed or self.history is None:
            return None
        if getattr(unit, "key", unit) != self.device:
            return None
        backend = getattr(unit, "backend", None)
        if backend is not None and self._boot_id is not None:
            boot_id = getattr(backend, "boot_id", None)
            if boot_id is not None and boot_id != self._boot_id:
                return None
        variable = self._variables.get(var_key)
        params = dict(fields)
        aliases = {"value": "requested", "new_value": "requested",
                   "old_value": "before", "readback_value": "readback",
                   "state": "result", "writer": "actor"}
        for source, target in aliases.items():
            if source in params and target not in params:
                params[target] = params.pop(source)
        accepted = {"before", "requested", "readback", "after", "result", "ts_ms",
                    "source_us", "source", "line", "call_site", "actor",
                    "request_id", "data", "dedupe_key", "name"}
        extra = {key: params.pop(key) for key in list(params) if key not in accepted}
        data = params.pop("data", None)
        if extra:
            if data is None:
                data = {}
            if not isinstance(data, dict):
                raise ValueError("data 必须是映射对象")
            data.update(extra)
        if variable is not None:
            params.setdefault("name", getattr(variable, "name", None))
            if "source" not in params and "call_site" not in params:
                params["source"] = getattr(variable, "file", None)
                params["line"] = getattr(variable, "line", None)
        event = self._history_call("记录调参事件", "record_param",
                                   self.session, var_key, data=data, **params)
        if event is not None:
            self.events += 1
        return event
