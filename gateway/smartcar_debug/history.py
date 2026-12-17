"""Durable recording-session, segment, event and parameter-change index.

The recorder keeps writing MCAP segments exactly as before.  This module adds
the queryable index the V5 P1 requirement asks for:

* ``history_sessions`` -- one row per recording session (device, firmware,
  build/index digest, start/stop, stop reason, incomplete flag, folder,
  counters, variable metadata, extra meta).
* ``history_segments`` -- one row per MCAP segment (ordinal, file name, size,
  samples, time span, complete/corrupt/error flags).
* ``history_events`` -- LOG events, parameter writes/read-backs, session start
  and stop, explicit or automatic gaps.  Rows are time ordered and carry the
  call site and structured data.
* ``history_param_changes`` -- normalized parameter before/requested/read-back
  values, keyed to the corresponding event.
* ``history_variables`` -- per-session variable metadata so samples can be
  filtered by variable and call site without re-parsing the MCAP channel map.

The module reuses the SQLite database owned by
:class:`smartcar_debug.store.Store` (the same ``gateway.sqlite3`` file and its
WAL journal).  The connection used to create the schema is ``store.db``.
Because SQLite connections are bound to the thread that created them and
``Recorder`` writes from its own thread, other threads transparently open a
short-lived companion connection to the same file with a ``busy_timeout``.
This keeps the gateway's single database while staying thread safe.

Only the standard library is used to read MCAP: a small reader parses the
records written by :mod:`smartcar_debug.recording`.  A damaged or
power-loss-residual segment is still readable up to the damage and is clearly
marked (``incomplete`` / ``corrupt`` / ``missing`` + ``status`` + ``error``).
Sample queries scan the matched MCAP segments on demand; the SQLite index is
session/segment/event level, not per sample.
"""

from __future__ import annotations

from collections import OrderedDict
import json
import math
from pathlib import Path
import re
import sqlite3
import struct
import threading
import time
from typing import Any, Iterable, Mapping, Sequence
from uuid import uuid4


MAGIC = b"\x89MCAP0\r\n"
SCHEMA_VERSION = 1

MAX_RECORD_BYTES = 64 * 1024 * 1024
MAX_SAMPLE_PAGE = 10_000
MAX_POINT_LIMIT = 100_000
MAX_GAP_ITEMS = 2_000
MAX_INFER_GAP = 10_000_000

SESSION_TABLE = "history_sessions"
SEGMENT_TABLE = "history_segments"
EVENT_TABLE = "history_events"
PARAM_TABLE = "history_param_changes"
VARIABLE_TABLE = "history_variables"

EVENT_KINDS = ("log", "param", "gap", "session_start", "session_stop", "note")
PARAM_RESULTS = ("verified", "mismatch", "timeout", "failed", "unknown", "rejected")
SESSION_STATUSES = ("recording", "completed", "stopped", "incomplete", "failed")

SESSION_COLUMNS = (
    "session_id", "device_id", "device_name", "build_id", "index_digest",
    "started_at", "stopped_at", "reason", "status", "incomplete", "folder",
    "origin", "samples", "dropped", "gaps", "events", "segments",
    "source_anchor_us", "epoch_anchor_ms", "variables_json", "meta_json",
    "updated_at",
)
SEGMENT_COLUMNS = (
    "session_id", "ordinal", "name", "started_at", "ended_at", "started_us",
    "ended_us", "size_bytes", "samples", "complete", "corrupt", "error",
    "close_reason", "updated_at",
)
EVENT_COLUMNS = (
    "event_id", "session_id", "device_id", "build_id", "kind", "ts_ms",
    "source_us", "call_site", "source", "line", "file_key", "site_id",
    "var_key", "level", "text", "data_json", "actor", "request_id",
    "dedupe_key", "recorded_at",
)
PARAM_COLUMNS = (
    "change_id", "event_id", "session_id", "device_id", "build_id", "var_key",
    "name", "before_json", "requested_json", "readback_json", "after_json",
    "result", "actor", "request_id", "ts_ms", "data_json",
)
VARIABLE_COLUMNS = (
    "session_id", "var_key", "name", "file", "line", "unit", "type_name",
    "encoding", "size", "address", "scope", "section", "writable", "readable",
    "ordinal",
)

SESSION_SELECT = "SELECT " + ", ".join(SESSION_COLUMNS) + " FROM " + SESSION_TABLE
SEGMENT_SELECT = "SELECT " + ", ".join(SEGMENT_COLUMNS) + " FROM " + SEGMENT_TABLE
EVENT_SELECT = "SELECT " + ", ".join(EVENT_COLUMNS) + " FROM " + EVENT_TABLE
PARAM_SELECT = "SELECT " + ", ".join(PARAM_COLUMNS) + " FROM " + PARAM_TABLE
VARIABLE_SELECT = "SELECT " + ", ".join(VARIABLE_COLUMNS) + " FROM " + VARIABLE_TABLE

SCHEMA = """
CREATE TABLE IF NOT EXISTS history_sessions (
    session_id TEXT PRIMARY KEY,
    device_id TEXT NOT NULL,
    device_name TEXT,
    build_id TEXT NOT NULL,
    index_digest TEXT NOT NULL DEFAULT '',
    started_at INTEGER NOT NULL,
    stopped_at INTEGER,
    reason TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'recording',
    incomplete INTEGER NOT NULL DEFAULT 1,
    folder TEXT NOT NULL DEFAULT '',
    origin TEXT NOT NULL DEFAULT 'manual',
    samples INTEGER NOT NULL DEFAULT 0,
    dropped INTEGER NOT NULL DEFAULT 0,
    gaps INTEGER NOT NULL DEFAULT 0,
    events INTEGER NOT NULL DEFAULT 0,
    segments INTEGER NOT NULL DEFAULT 0,
    source_anchor_us INTEGER,
    epoch_anchor_ms INTEGER,
    variables_json TEXT NOT NULL DEFAULT '[]',
    meta_json TEXT NOT NULL DEFAULT '{}',
    updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS history_sessions_device
    ON history_sessions(device_id, build_id, started_at);
CREATE INDEX IF NOT EXISTS history_sessions_time
    ON history_sessions(started_at);

CREATE TABLE IF NOT EXISTS history_segments (
    session_id TEXT NOT NULL,
    ordinal INTEGER NOT NULL,
    name TEXT NOT NULL,
    started_at INTEGER,
    ended_at INTEGER,
    started_us INTEGER,
    ended_us INTEGER,
    size_bytes INTEGER NOT NULL DEFAULT 0,
    samples INTEGER NOT NULL DEFAULT 0,
    complete INTEGER NOT NULL DEFAULT 0,
    corrupt INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT '',
    close_reason TEXT NOT NULL DEFAULT '',
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (session_id, ordinal)
);
CREATE INDEX IF NOT EXISTS history_segments_session
    ON history_segments(session_id, ordinal);

CREATE TABLE IF NOT EXISTS history_variables (
    session_id TEXT NOT NULL,
    var_key TEXT NOT NULL,
    name TEXT,
    file TEXT,
    line INTEGER,
    unit TEXT,
    type_name TEXT,
    encoding TEXT,
    size INTEGER,
    address INTEGER,
    scope TEXT,
    section TEXT,
    writable INTEGER,
    readable INTEGER,
    ordinal INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (session_id, var_key)
);

CREATE TABLE IF NOT EXISTS history_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    device_id TEXT NOT NULL,
    build_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    ts_ms INTEGER NOT NULL,
    source_us INTEGER,
    call_site TEXT,
    source TEXT,
    line INTEGER,
    file_key INTEGER,
    site_id INTEGER,
    var_key TEXT,
    level TEXT,
    text TEXT,
    data_json TEXT NOT NULL DEFAULT '{}',
    actor TEXT,
    request_id TEXT,
    dedupe_key TEXT UNIQUE,
    recorded_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS history_events_session
    ON history_events(session_id, ts_ms);
CREATE INDEX IF NOT EXISTS history_events_kind
    ON history_events(kind, ts_ms);
CREATE INDEX IF NOT EXISTS history_events_var
    ON history_events(var_key, ts_ms);
CREATE INDEX IF NOT EXISTS history_events_site
    ON history_events(source, line);
CREATE INDEX IF NOT EXISTS history_events_device
    ON history_events(device_id, build_id, ts_ms);

CREATE TABLE IF NOT EXISTS history_param_changes (
    change_id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id INTEGER NOT NULL,
    session_id TEXT NOT NULL,
    device_id TEXT NOT NULL,
    build_id TEXT NOT NULL,
    var_key TEXT NOT NULL,
    name TEXT,
    before_json TEXT,
    requested_json TEXT,
    readback_json TEXT,
    after_json TEXT,
    result TEXT NOT NULL,
    actor TEXT,
    request_id TEXT,
    ts_ms INTEGER NOT NULL,
    data_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS history_param_session
    ON history_param_changes(session_id, ts_ms);
CREATE INDEX IF NOT EXISTS history_param_var
    ON history_param_changes(var_key, ts_ms);
"""

_SEGMENT_NAME = re.compile(r"^(.+)-(\d+)\.mcap(?:\.incomplete)?$")
_LOG_KEY = re.compile(r"logs/index/(.+)$")
_FLOAT = (int, float)

_SEQ_MOD = 1 << 32
_SEQ_MASK = _SEQ_MOD - 1


class HistoryNotFoundError(KeyError):
    """An explicitly requested session/segment does not exist (HTTP 404)."""


class HistoryValidationError(ValueError):
    """A query argument is invalid (HTTP 422).

    Query methods raise this dedicated subclass for caller errors; internal
    failures (SQLite/IO/bugs) stay plain ``ValueError``/other exceptions so the
    HTTP layer can map them to 500 instead of disguising them as 422.
    """


def _now_ms():
    return int(time.time() * 1000)


def _required_text(value, label, limit=255):
    if not isinstance(value, str) or not value.strip():
        raise HistoryValidationError(f"{label} 必须是非空字符串")
    if len(value) > limit:
        raise HistoryValidationError(f"{label} 超过 {limit} 字符限制")
    return value


def _optional_text(value, label, limit=255):
    if value is None:
        return None
    if not isinstance(value, str):
        raise HistoryValidationError(f"{label} 必须是字符串或 null")
    if len(value) > limit:
        raise HistoryValidationError(f"{label} 超过 {limit} 字符限制")
    value = value.strip()
    return value or None


def _optional_int(value, label, *, minimum=0, maximum=None):
    if value is None:
        return None
    if type(value) is bool or not isinstance(value, int):
        raise HistoryValidationError(f"{label} 必须是整数或 null")
    if value < minimum:
        raise HistoryValidationError(f"{label} 不能小于 {minimum}")
    if maximum is not None and value > maximum:
        raise HistoryValidationError(f"{label} 不能大于 {maximum}")
    return value


def _required_int(value, label, *, minimum=0, maximum=None, default=None):
    if value is None:
        if default is not None:
            return default
        raise HistoryValidationError(f"缺少 {label}")
    return _optional_int(value, label, minimum=minimum, maximum=maximum)


def _time_range(from_ms=None, to_ms=None, from_us=None, to_us=None):
    """Normalize and validate one inclusive time window for every history query.

    ``None`` keeps a bound open and ``0`` is a valid bound.  Besides the type
    checks, an inverted window ``from_* > to_*`` is always rejected here so
    list/query/stats entry points cannot silently return empty data instead of
    a validation error (HTTP 422).  The normalized values are returned in
    ``(from_ms, to_ms, from_us, to_us)`` order.
    """

    from_ms = _optional_int(from_ms, "from_ms")
    to_ms = _optional_int(to_ms, "to_ms")
    from_us = _optional_int(from_us, "from_us")
    to_us = _optional_int(to_us, "to_us")
    if from_ms is not None and to_ms is not None and from_ms > to_ms:
        raise HistoryValidationError("from_ms 不能大于 to_ms")
    if from_us is not None and to_us is not None and from_us > to_us:
        raise HistoryValidationError("from_us 不能大于 to_us")
    return from_ms, to_ms, from_us, to_us


def _optional_bool(value, label):
    if value is None:
        return None
    if type(value) is not bool:
        raise HistoryValidationError(f"{label} 必须是布尔值或 null")
    return value


def _normalize_source(value):
    if value is None:
        return None
    text = str(value).strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text or None


def _site_value(value):
    """Parse ``"file:line"`` or ``{"source": ..., "line": ...}``."""

    if value is None:
        return None, None
    if isinstance(value, Mapping):
        source = _normalize_source(value.get("source", value.get("file")))
        line = value.get("line")
        if line is not None:
            line = _optional_int(line, "line", minimum=1, maximum=0xFFFFFFFF)
        return source, line
    if isinstance(value, str):
        text = value.strip().replace("\\", "/")
        if not text:
            return None, None
        head, sep, tail = text.rpartition(":")
        if sep and tail.isdigit():
            return _normalize_source(head), int(tail) or None
        return _normalize_source(text), None
    raise HistoryValidationError("call_site 必须是 'file:line' 字符串或映射")


def _path_matches(candidate, wanted):
    if not candidate or not wanted:
        return False
    candidate = str(candidate).replace("\\", "/").lower()
    wanted = str(wanted).replace("\\", "/").lower()
    return (candidate == wanted or candidate.endswith("/" + wanted)
            or wanted.endswith("/" + candidate))


def _site_matches(sample, meta, source, line):
    file_value = (meta or {}).get("file") or sample.get("file")
    line_value = (meta or {}).get("line")
    if line_value is None:
        line_value = sample.get("line")
    if source is not None and not _path_matches(file_value, source):
        return False
    if line is not None and line_value != line:
        return False
    return True


def _json_value(value, label="value"):
    """Return a strict JSON-compatible value; non-finite floats become null."""

    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).hex()
    if isinstance(value, Mapping):
        result = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise HistoryValidationError(f"{label} 的映射键必须是字符串")
            result[key] = _json_value(item, label)
        return result
    if isinstance(value, (list, tuple)):
        return [_json_value(item, label) for item in value]
    raise HistoryValidationError(f"{label} 含有无法序列化为 JSON 的值：{type(value).__name__}")


def _json_dump(value, label="value"):
    try:
        return json.dumps(_json_value(value, label), ensure_ascii=False,
                          allow_nan=False, separators=(",", ":"), sort_keys=True)
    except ValueError as exc:
        raise HistoryValidationError(f"{label} 含有无法序列化为 JSON 的值") from exc


def _json_load(text, default):
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return default


def _like_value(value):
    return "%" + value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _page_args(page, page_size, default, maximum):
    if page is None:
        page = 1
    if type(page) is not int or page < 1:
        raise HistoryValidationError("page 必须是 ≥1 的整数")
    if page_size is None:
        page_size = default
    if type(page_size) is not int or page_size < 1:
        raise HistoryValidationError("page_size 必须是 ≥1 的整数")
    return page, min(page_size, maximum)


def _order(value, default):
    if value is None:
        return default
    if value not in ("asc", "desc"):
        raise HistoryValidationError("order 只能是 asc 或 desc")
    return value


def _envelope(key, items, total, page, page_size):
    return {key: items, "total": total, "page": page, "page_size": page_size,
            "has_more": page * page_size < total}


def _segment_ordinal(name):
    match = _SEGMENT_NAME.match(str(name))
    return int(match.group(2)) if match else None


def _valid_seq(value):
    return (isinstance(value, int) and not isinstance(value, bool)
            and 0 <= value <= _SEQ_MASK)


def _seq_span(first, last):
    """Count the sequence numbers in an inclusive, 32-bit wrap-aware range."""

    return ((last - first) & _SEQ_MASK) + 1


def _range_within(first, last, seq, slack=0):
    """True when ``seq`` lies in ``[first, last]`` (wrap-aware) plus slack."""

    span = ((last - first) & _SEQ_MASK) + 1
    return ((seq - first) & _SEQ_MASK) < span + slack


def _ranges_touch(one, two):
    """True when two valid sequence ranges overlap or are adjacent."""

    first_a, last_a = one["from_seq"], one["to_seq"]
    first_b, last_b = two["from_seq"], two["to_seq"]
    return (_range_within(first_a, last_a, first_b, 1)
            or _range_within(first_a, last_a, last_b, 1)
            or _range_within(first_b, last_b, first_a, 1)
            or _range_within(first_b, last_b, last_a, 1))


def _gap_sort_key(gap):
    stamp = gap.get("from_us")
    if stamp is None:
        stamp = (gap.get("ts_ms") or 0) * 1000
    first = gap.get("from_seq")
    return (stamp, gap.get("session_id") or "", gap.get("var_key") or "",
            first if isinstance(first, int) and not isinstance(first, bool) else -1)


def _merge_gap_atoms(session_id, var_key, atoms):
    """Union sequence ranges on the 32-bit circle and attach event metadata.

    Recorded and inferred gaps for one ``(session_id, var_key)`` are converted
    to linear intervals in ``[0, 2**32)`` (a wrapped range is split into two),
    merged when overlapping **or adjacent**, and re-joined across the wrap
    boundary.  ``missing`` is the size of the union, so an event gap and the
    sequence gap that describes the same samples are counted exactly once.
    """

    intervals = []
    for atom in atoms:
        first = atom["from_seq"] & _SEQ_MASK
        last = atom["to_seq"] & _SEQ_MASK
        if first <= last:
            intervals.append([first, last, [atom]])
        else:
            intervals.append([first, _SEQ_MASK, [atom]])
            intervals.append([0, last, [atom]])
    intervals.sort(key=lambda item: (item[0], item[1]))
    merged = []
    for start, end, items in intervals:
        if merged and start <= merged[-1][1] + 1:
            merged[-1][1] = max(merged[-1][1], end)
            merged[-1][2].extend(items)
        else:
            merged.append([start, end, list(items)])

    pieces = []
    if len(merged) > 1 and merged[0][0] == 0 and merged[-1][1] == _SEQ_MASK:
        low = merged.pop(0)
        high = merged.pop(-1)
        pieces.append(dict(
            first=high[0], last=low[1],
            missing=(_SEQ_MASK - high[0] + 1) + (low[1] + 1),
            items=high[2] + low[2]))
    for start, end, items in merged:
        pieces.append(dict(first=start, last=end,
                           missing=end - start + 1, items=items))

    result = []
    for piece in pieces:
        seen, unique = set(), []
        for atom in piece["items"]:
            if id(atom) not in seen:
                seen.add(id(atom))
                unique.append(atom)
        events = [atom for atom in unique if atom.get("source") == "event"]
        reasons = []
        for atom in events:
            reason = atom.get("reason") or "gap"
            if reason not in reasons:
                reasons.append(reason)
        event_ids = []
        for atom in events:
            value = atom.get("event_id")
            if value is not None and value not in event_ids:
                event_ids.append(value)
        times = [atom.get("ts_ms") for atom in events
                 if isinstance(atom.get("ts_ms"), int)
                 and not isinstance(atom.get("ts_ms"), bool)]
        from_times = [atom.get("from_us") for atom in unique
                      if isinstance(atom.get("from_us"), int)
                      and not isinstance(atom.get("from_us"), bool)]
        to_times = [atom.get("to_us") for atom in unique
                    if isinstance(atom.get("to_us"), int)
                    and not isinstance(atom.get("to_us"), bool)]
        result.append(dict(
            session_id=session_id, var_key=var_key,
            from_seq=piece["first"] & _SEQ_MASK,
            to_seq=piece["last"] & _SEQ_MASK,
            missing=piece["missing"],
            from_us=min(from_times) if from_times else None,
            to_us=max(to_times) if to_times else None,
            reason=(reasons[0] if len(reasons) == 1
                    else ("+".join(reasons) if reasons else "sequence_gap")),
            reasons=reasons,
            source="event" if events else "inferred",
            event_id=event_ids[0] if event_ids else None,
            event_ids=event_ids,
            ts_ms=min(times) if times else None,
        ))
    return result


def _merge_gaps(recorded, inferred):
    """Deduplicate recorded + inferred gaps per session/var by sequence range."""

    passthrough, groups = [], {}
    inferred_by_session = {}
    for gap in inferred:
        if _valid_seq(gap.get("from_seq")) and _valid_seq(gap.get("to_seq")):
            inferred_by_session.setdefault(gap["session_id"], []).append(gap)
    for gap in recorded:
        if not (_valid_seq(gap.get("from_seq"))
                and _valid_seq(gap.get("to_seq"))):
            # Gaps without an explicit sequence range cannot be unioned; keep
            # them as separate entries (their missing count is still included
            # in missing_samples).
            passthrough.append(gap)
            continue
        var_key = gap.get("var_key")
        if var_key is None:
            # An explicit event gap without var_key is still tied to one
            # variable when exactly one variable's inferred range overlaps or
            # touches it (the common single-variable recording case).
            candidates = {
                other.get("var_key")
                for other in inferred_by_session.get(gap["session_id"], [])
                if other.get("var_key") is not None and _ranges_touch(gap, other)}
            if len(candidates) == 1:
                var_key = next(iter(candidates))
                gap = dict(gap, var_key=var_key, inferred_var=True)
            # Otherwise group only with other var-less ranges of this session;
            # they cannot be attributed to a specific variable safely.
        groups.setdefault((gap["session_id"], var_key), []).append(gap)
    for gap in inferred:
        if _valid_seq(gap.get("from_seq")) and _valid_seq(gap.get("to_seq")):
            groups.setdefault((gap["session_id"], gap["var_key"]), []).append(gap)
        else:
            passthrough.append(gap)
    merged = []
    for (session_id, var_key), atoms in groups.items():
        merged.extend(_merge_gap_atoms(session_id, var_key, atoms))
    merged.extend(passthrough)
    return merged


# ---------------------------------------------------------------------------
# Lightweight MCAP reader
# ---------------------------------------------------------------------------

def _read_string(buffer, pos):
    if pos + 4 > len(buffer):
        raise ValueError("字符串长度字段截断")
    length = struct.unpack_from("<I", buffer, pos)[0]
    pos += 4
    if length > len(buffer) - pos:
        raise ValueError("字符串内容超出记录长度")
    try:
        value = buffer[pos:pos + length].decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("字符串不是有效 UTF-8") from exc
    return value, pos + length


def _read_meta(buffer, pos):
    if pos + 4 > len(buffer):
        raise ValueError("元数据长度字段截断")
    length = struct.unpack_from("<I", buffer, pos)[0]
    pos += 4
    end = pos + length
    if end > len(buffer):
        raise ValueError("元数据内容超出记录长度")
    values = {}
    while pos < end:
        key, pos = _read_string(buffer, pos)
        value, pos = _read_string(buffer, pos)
        if pos > end:
            raise ValueError("元数据项越界")
        values[key] = value
    return values, end


def _parse_channel(body):
    if len(body) < 2:
        raise ValueError("通道记录过短")
    channel_id = struct.unpack_from("<H", body, 0)[0]
    pos = 2
    schema, pos = _read_string(body, pos)
    encoding, pos = _read_string(body, pos)
    text, pos = _read_string(body, pos)
    return dict(id=channel_id, schema=schema, encoding=encoding, schema_text=text)


def _parse_channel_info(body):
    if len(body) < 4:
        raise ValueError("通道路由记录过短")
    channel_id = struct.unpack_from("<H", body, 0)[0]
    pos = 4
    name, pos = _read_string(body, pos)
    encoding, pos = _read_string(body, pos)
    values, pos = _read_meta(body, pos)
    line = values.get("line")
    try:
        line = int(line) if line not in (None, "") else None
    except (TypeError, ValueError):
        line = None
    return dict(id=channel_id, name=name, encoding=encoding, schema_id=struct.unpack_from("<H", body, 2)[0],
                key=values.get("key"), file=values.get("file") or None,
                type_name=values.get("type") or None, unit=values.get("unit") or None,
                line=line, encoding_name=encoding, metadata=values)


def _parse_message(body):
    if len(body) < 22:
        raise ValueError("样本消息过短")
    channel_id, sequence, log_ns, _publish_ns = struct.unpack_from("<HIQQ", body, 0)
    try:
        payload = json.loads(body[22:].decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError("样本 JSON 无效") from exc
    if not isinstance(payload, dict):
        raise ValueError("样本 JSON 不是对象")
    return channel_id, sequence, log_ns // 1000, payload


def _quick_trailer_ok(path):
    try:
        size = path.stat().st_size
        if size < 16:
            return False
        with path.open("rb") as stream:
            head = stream.read(len(MAGIC))
            stream.seek(size - len(MAGIC))
            tail = stream.read(len(MAGIC))
        return head == MAGIC and tail == MAGIC
    except OSError:
        return False


def read_mcap(path, keep_samples=False):
    """Read one MCAP segment written by :mod:`smartcar_debug.recording`.

    Returns a plain dictionary with:

    ``exists`` / ``missing`` / ``complete`` / ``incomplete`` / ``corrupt`` /
    ``status`` / ``error`` -- segment state.  A readable prefix is still
    returned when a residual segment was cut by power loss.
    ``samples`` -- list of sample dictionaries when ``keep_samples=True``.
    ``sample_count`` / ``first_us`` / ``last_us`` -- sample count and MCU time
    span.  ``source`` / ``end`` -- segment metadata records.
    ``channels`` -- channel id -> variable metadata decoded from the MCAP.
    """

    path = Path(path)
    result = {
        "name": path.name, "path": str(path), "exists": False, "missing": False,
        "complete": False, "incomplete": True, "corrupt": False, "status": "missing",
        "error": "", "size_bytes": 0, "sample_count": 0, "first_us": None,
        "last_us": None, "bad_records": 0, "samples": [], "channels": {},
        "header": {}, "source": {}, "end": {}, "schemas": {},
        "recording_session_id": None, "ordinal": None, "segment_started_at_ms": None,
    }
    match = _SEGMENT_NAME.match(path.name)
    if match:
        result["recording_session_id"] = match.group(1)
        result["ordinal"] = int(match.group(2))
    try:
        size = path.stat().st_size
    except OSError:
        result.update(missing=True, error="分段文件不存在")
        return result
    result.update(exists=True, size_bytes=size)
    incomplete_name = path.name.endswith(".mcap.incomplete")
    clean_trailer = False
    saw_footer = False
    saw_data_end = False
    tail_truncated = False
    structural_error = ""
    channels = {}
    samples = []
    source = {}
    end = {}
    header = {}
    schemas = {}
    first_us = None
    last_us = None
    bad = 0

    def fail(message):
        nonlocal structural_error
        if not structural_error:
            structural_error = message

    try:
        with path.open("rb") as stream:
            magic = stream.read(len(MAGIC))
            if magic != MAGIC:
                fail("文件头不是 MCAP 魔数")
            else:
                while True:
                    head = stream.read(9)
                    if not head:
                        break
                    if head == MAGIC:
                        clean_trailer = True
                        break
                    if len(head) < 9:
                        rest = head + stream.read()
                        if rest == MAGIC:
                            clean_trailer = True
                        else:
                            tail_truncated = True
                            fail("记录头截断（文件末尾不足 9 字节）")
                        break
                    opcode = head[0]
                    length = struct.unpack("<Q", head[1:9])[0]
                    remaining = size - stream.tell()
                    if length > remaining:
                        stream.read(remaining)
                        tail_truncated = True
                        fail(f"第 {opcode} 号记录长度 {length} 超出剩余 {remaining} 字节")
                        break
                    if length > MAX_RECORD_BYTES:
                        stream.read(length)
                        fail(f"记录长度异常：{length} 字节")
                        break
                    body = stream.read(length)
                    if len(body) != length:
                        tail_truncated = True
                        fail("记录体截断")
                        break
                    try:
                        if opcode == 1:
                            profile, pos = _read_string(body, 0)
                            library, pos = _read_string(body, pos)
                            header = dict(profile=profile, library=library)
                        elif opcode == 3:
                            channel = _parse_channel(body)
                            schemas[channel["id"]] = channel
                        elif opcode == 4:
                            channel = _parse_channel_info(body)
                            channels[channel["id"]] = channel
                        elif opcode == 5:
                            channel_id, sequence, source_us, payload = _parse_message(body)
                            channel = channels.get(channel_id)
                            if channel is None:
                                bad += 1
                                fail(f"样本消息引用未知通道 {channel_id}")
                                continue
                            generation = payload.get("generation")
                            if type(generation) is not int:
                                generation = None
                            sample = dict(
                                var_key=channel.get("key") or channel.get("name") or f"channel-{channel_id}",
                                name=channel.get("name"), file=channel.get("file"),
                                type_name=channel.get("type_name"), unit=channel.get("unit"),
                                line=channel.get("line"), channel=channel_id,
                                seq=sequence & 0xFFFFFFFF, source_us=source_us,
                                value=payload.get("value"), generation=generation,
                                segment=path.name,
                            )
                            if keep_samples:
                                samples.append(sample)
                            result["sample_count"] += 1
                            first_us = source_us if first_us is None else min(first_us, source_us)
                            last_us = source_us if last_us is None else max(last_us, source_us)
                        elif opcode == 12:
                            name, pos = _read_string(body, 0)
                            values, pos = _read_meta(body, pos)
                            if name == "smartcar-source":
                                source.update(values)
                            elif name == "smartcar-end":
                                end.update(values)
                        elif opcode == 15:
                            saw_footer = True
                        elif opcode == 2:
                            saw_data_end = True
                        # Unknown opcodes are skipped for forward compatibility.
                    except (ValueError, struct.error) as exc:
                        fail(f"记录解析失败：{exc}")
    except OSError as exc:
        fail(f"读取失败：{exc.strerror or type(exc).__name__}")

    finalized = clean_trailer and saw_footer and saw_data_end and not incomplete_name
    corrupt = bool(structural_error)
    if structural_error and tail_truncated and incomplete_name:
        corrupt = False
    if not finalized and structural_error and structural_error != "" and not incomplete_name:
        corrupt = True
    if not clean_trailer and not structural_error:
        structural_error = "分段缺少结束标记（未完成或断电残留）"
    if not finalized and clean_trailer and not (saw_footer and saw_data_end):
        structural_error = structural_error or "分段缺少结束记录"
        if not incomplete_name:
            corrupt = True
    if incomplete_name and not structural_error:
        structural_error = "分段标记为 .mcap.incomplete（未完成）"
    if not finalized and not incomplete_name and not corrupt:
        corrupt = True
    result.update(
        complete=finalized, incomplete=not finalized, corrupt=corrupt,
        error=structural_error, bad_records=bad,
        first_us=first_us, last_us=last_us,
        samples=samples, channels=channels, header=header, source=source,
        end=end, schemas=schemas, size_bytes=size,
    )
    result["recording_session_id"] = source.get("recording_session_id") or result["recording_session_id"]
    ordinal = source.get("ordinal")
    try:
        result["ordinal"] = int(ordinal) if ordinal not in (None, "") else result["ordinal"]
    except (TypeError, ValueError):
        pass
    started_at = source.get("segment_started_at_ms")
    try:
        result["segment_started_at_ms"] = int(started_at) if started_at not in (None, "") else None
    except (TypeError, ValueError):
        result["segment_started_at_ms"] = None
    result["status"] = ("missing" if result["missing"] else "corrupt" if corrupt
                        else "incomplete" if not finalized else "complete")
    return result


# ---------------------------------------------------------------------------
# History index
# ---------------------------------------------------------------------------

class History:
    """Queryable recording history stored alongside the gateway ``Store``."""

    def __init__(self, store, recordings_dir=None):
        db = getattr(store, "db", None)
        if db is None and isinstance(store, sqlite3.Connection):
            db = store
        if not isinstance(db, sqlite3.Connection):
            raise TypeError("History 需要 Store（含 .db）或 sqlite3.Connection")
        self.store = store if hasattr(store, "db") else None
        self.db = db
        self._owner = threading.get_ident()
        self._local = threading.local()
        self._lock = threading.RLock()
        self._db_path = None
        try:
            row = db.execute("PRAGMA database_list").fetchone()
            # rows are (seq, name, file); main is normally the first row.
            for item in db.execute("PRAGMA database_list").fetchall():
                if item[1] == "main" and item[2]:
                    self._db_path = item[2]
                    break
        except sqlite3.Error:
            self._db_path = None
        if recordings_dir is not None:
            self.recordings_dir = Path(recordings_dir).resolve()
        else:
            self.recordings_dir = None
        try:
            db.execute("PRAGMA busy_timeout=5000")
        except sqlite3.Error:
            pass
        self._ensure_schema()

    # -- connection and schema ------------------------------------------------

    def _conn(self):
        if threading.get_ident() == self._owner:
            return self.db
        if not self._db_path:
            raise RuntimeError("History 需要文件型 SQLite 数据库才能跨线程访问")
        conn = getattr(self._local, "connection", None)
        if conn is None:
            conn = sqlite3.connect(self._db_path, timeout=5.0)
            conn.execute("PRAGMA busy_timeout=5000")
            try:
                conn.execute("PRAGMA journal_mode=WAL")
            except sqlite3.Error:
                pass
            self._local.connection = conn
        return conn

    def _ensure_schema(self):
        with self._lock:
            try:
                with self.db:
                    self.db.executescript(SCHEMA)
            except sqlite3.Error as exc:
                raise RuntimeError(f"无法建立录制历史索引表：{exc}") from exc

    def close(self):
        conn = getattr(self._local, "connection", None)
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass
            self._local.connection = None

    def release_thread_connection(self):
        """Close the companion connection owned by the *current* thread.

        ``Recorder`` calls this from its writer thread before exiting so the
        SQLite file is not kept locked after a recording stops.
        """

        self.close()

    # -- low level helpers ----------------------------------------------------

    def _rows(self, sql, params=()):
        with self._lock:
            return self._conn().execute(sql, params).fetchall()

    def _one(self, sql, params=()):
        with self._lock:
            return self._conn().execute(sql, params).fetchone()

    def _session_row(self, session_id):
        row = self._one(SESSION_SELECT + " WHERE session_id=?", (session_id,))
        if row is None:
            raise HistoryNotFoundError(f"找不到录制会话：{session_id}")
        return self._session_dict(row)

    @staticmethod
    def _session_dict(row):
        data = dict(zip(SESSION_COLUMNS, row))
        data["incomplete"] = bool(data["incomplete"])
        data["variables"] = _json_load(data.pop("variables_json"), [])
        data["meta"] = _json_load(data.pop("meta_json"), {})
        data["segment_count"] = data.pop("segments")
        data["active"] = data["status"] == "recording" and data["stopped_at"] is None
        data["unfinished"] = data["status"] == "recording"
        data["complete"] = not data["incomplete"]
        end = data["stopped_at"] if data["stopped_at"] is not None else _now_ms()
        data["duration_ms"] = max(0, end - data["started_at"])
        return data

    @staticmethod
    def _segment_dict(row):
        data = dict(zip(SEGMENT_COLUMNS, row))
        data["complete"] = bool(data["complete"])
        data["corrupt"] = bool(data["corrupt"])
        data["incomplete"] = not data["complete"] or data["name"].endswith(".incomplete")
        return data

    @staticmethod
    def _event_dict(row):
        data = dict(zip(EVENT_COLUMNS, row))
        raw = data.pop("data_json", "{}")
        data.pop("dedupe_key", None)
        data["data"] = _json_load(raw, {})
        return data

    @staticmethod
    def _param_dict(row):
        data = dict(zip(PARAM_COLUMNS, row))
        for name in ("before", "requested", "readback", "after"):
            data[name] = _json_load(data.pop(name + "_json"), None)
        data["data"] = _json_load(data.pop("data_json"), {})
        return data

    @staticmethod
    def _variable_dict(row):
        data = dict(zip(VARIABLE_COLUMNS, row))
        for name in ("writable", "readable"):
            if data[name] is not None:
                data[name] = bool(data[name])
        return data

    # -- sessions -------------------------------------------------------------

    def _session_rows(self, *, device_id=None, build_id=None, session_id=None,
                      status=None, incomplete=None, origin=None, from_ms=None,
                      to_ms=None, order="desc"):
        from_ms, to_ms, _from_us, _to_us = _time_range(from_ms, to_ms)
        clauses, params = [], []
        if session_id is not None:
            clauses.append("session_id=?")
            params.append(_required_text(session_id, "session_id", 128))
        if device_id is not None:
            clauses.append("device_id=?")
            params.append(_required_text(device_id, "device_id", 256))
        if build_id is not None:
            clauses.append("build_id=?")
            params.append(_required_text(build_id, "build_id", 256))
        if status is not None:
            clauses.append("status=?")
            params.append(_required_text(status, "status", 32))
        if incomplete is not None:
            if type(incomplete) is not bool:
                raise HistoryValidationError("incomplete 必须是布尔值")
            clauses.append("incomplete=?")
            params.append(1 if incomplete else 0)
        if origin is not None:
            clauses.append("origin=?")
            params.append(_required_text(origin, "origin", 32))
        if from_ms is not None:
            clauses.append("COALESCE(stopped_at, ?) >= ?")
            params.extend([_now_ms(), from_ms])
        if to_ms is not None:
            clauses.append("started_at <= ?")
            params.append(to_ms)
        direction = "DESC" if _order(order, "desc") == "desc" else "ASC"
        sql = SESSION_SELECT
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += f" ORDER BY started_at {direction}, session_id {direction}"
        rows = self._rows(sql, params)
        if session_id is not None and not rows:
            raise HistoryNotFoundError(f"找不到录制会话：{session_id}")
        return [self._session_dict(row) for row in rows]

    def get_session(self, session_id, *, include_segments=True, recordings_dir=None):
        """Return one session, its variable metadata and (by default) segments."""

        session = self._session_row(_required_text(session_id, "session_id", 128))
        variables = self._load_variables(session["session_id"])
        if variables:
            session["variables"] = list(variables.values())
        if include_segments:
            session["segments"] = self._segment_entries(session, recordings_dir)
        return session

    def list_sessions(self, *, device_id=None, build_id=None, session_id=None,
                      status=None, incomplete=None, origin=None, from_ms=None,
                      to_ms=None, page=1, page_size=20, order="desc"):
        """Page through recording sessions (newest first by default)."""

        page, page_size = _page_args(page, page_size, 20, 200)
        sessions = self._session_rows(
            device_id=device_id, build_id=build_id, session_id=session_id,
            status=status, incomplete=incomplete, origin=origin,
            from_ms=from_ms, to_ms=to_ms, order=order)
        total = len(sessions)
        start = (page - 1) * page_size
        return _envelope("sessions", sessions[start:start + page_size], total, page, page_size)

    def start_session(self, session_id=None, *, device_id, build_id,
                      index_digest="", started_at=None, folder=None,
                      origin="manual", variables=None, meta=None,
                      device_name=None, mcu_session_id=None, boot_id=None):
        """Create a recording session row.  Called by the recorder writer."""

        session_id = _required_text(session_id or uuid4().hex, "session_id", 128)
        device_id = _required_text(device_id, "device_id", 256)
        build_id = _required_text(build_id, "build_id", 256)
        index_digest = _optional_text(index_digest, "index_digest", 128) or ""
        started_at = _required_int(started_at, "started_at", default=_now_ms())
        origin = _required_text(origin, "origin", 32)
        device_name = _optional_text(device_name, "device_name", 256)
        if folder is None:
            folder = str(self.recordings_dir) if self.recordings_dir else ""
        elif isinstance(folder, (str, Path)):
            folder = str(Path(folder).resolve()) if str(folder) else ""
        else:
            raise HistoryValidationError("folder 必须是路径字符串或 null")
        normalized = self._normalize_variables(variables)
        base_meta = _json_value(dict(meta or {}), "meta")
        if not isinstance(base_meta, dict):
            raise HistoryValidationError("meta 必须是映射对象")
        if mcu_session_id is not None:
            base_meta["mcu_session_id"] = _optional_text(mcu_session_id, "mcu_session_id", 256)
        if boot_id is not None:
            base_meta["boot_id"] = _optional_text(boot_id, "boot_id", 256)
        meta_json = _json_dump(base_meta, "meta")
        variables_json = _json_dump(normalized, "variables")
        now = _now_ms()
        conn = self._conn()
        with self._lock:
            with conn:
                try:
                    conn.execute(
                        "INSERT INTO history_sessions (" + ", ".join(SESSION_COLUMNS) + ") "
                        "VALUES (" + ", ".join("?" for _ in SESSION_COLUMNS) + ")",
                        (session_id, device_id, device_name, build_id, index_digest,
                         started_at, None, "", "recording", 1, folder, origin,
                         0, 0, 0, 0, 0, None, None, variables_json, meta_json, now))
                except sqlite3.IntegrityError as exc:
                    raise HistoryValidationError(f"录制会话已存在：{session_id}") from exc
                for ordinal, variable in enumerate(normalized):
                    self._insert_variable(conn, session_id, variable, ordinal)
                event = self._normalize_event(
                    "session_start", session_id=session_id, device_id=device_id,
                    build_id=build_id, ts_ms=started_at, text="录制开始",
                    data={"origin": origin, "device_name": device_name,
                          "index_digest": index_digest,
                          "variable_keys": [item["key"] for item in normalized],
                          **{key: base_meta[key] for key in ("mcu_session_id", "boot_id")
                             if key in base_meta}},
                    dedupe_key=f"session_start:{session_id}")
                self._insert_event(conn, event)
        return self.get_session(session_id)

    def finish_session(self, session_id, *, reason="", stopped_at=None,
                       samples=None, dropped=None, segments=None, gaps=None,
                       events=None, incomplete=None, status=None, meta=None):
        """Finalize a session and append its ``session_stop`` event."""

        session_id = _required_text(session_id, "session_id", 128)
        session = self._session_row(session_id)
        stopped_at = _required_int(stopped_at, "stopped_at", default=_now_ms())
        if stopped_at < session["started_at"]:
            raise HistoryValidationError("stopped_at 不能早于 started_at")
        reason = reason if isinstance(reason, str) else ""
        if len(reason) > 512:
            raise HistoryValidationError("reason 超过 512 字符限制")
        samples = session["samples"] if samples is None else _optional_int(samples, "samples")
        dropped = session["dropped"] if dropped is None else _optional_int(dropped, "dropped")
        if incomplete is None:
            incomplete = self._derive_incomplete(session)
        elif type(incomplete) is not bool:
            raise HistoryValidationError("incomplete 必须是布尔值")
        if status is None:
            status = "incomplete" if incomplete else "completed"
        status = _required_text(status, "status", 32)
        if status not in SESSION_STATUSES:
            raise HistoryValidationError("status 必须是 " + "、".join(SESSION_STATUSES))
        segment_count = self._segment_count(session_id, session)
        merged = dict(session["meta"])
        if meta:
            extra = _json_value(dict(meta), "meta")
            if not isinstance(extra, dict):
                raise HistoryValidationError("meta 必须是映射对象")
            merged.update(extra)
        conn = self._conn()
        with self._lock:
            with conn:
                event = self._normalize_event(
                    "session_stop", session_id=session_id,
                    device_id=session["device_id"], build_id=session["build_id"],
                    ts_ms=stopped_at, text=reason or "录制结束",
                    data={"reason": reason, "samples": samples, "dropped": dropped,
                          "segments": segment_count, "incomplete": incomplete,
                          "status": status, "origin": session["origin"],
                          "duration_ms": max(0, stopped_at - session["started_at"])},
                    dedupe_key=f"session_stop:{session_id}")
                self._insert_event(conn, event)
                conn.execute(
                    "UPDATE history_sessions SET stopped_at=?, reason=?, status=?, "
                    "incomplete=?, samples=?, dropped=?, segments=?, "
                    "gaps=(SELECT COUNT(*) FROM history_events WHERE session_id=? AND kind='gap'), "
                    "events=(SELECT COUNT(*) FROM history_events WHERE session_id=?), "
                    "meta_json=?, updated_at=? WHERE session_id=?",
                    (stopped_at, reason, status, 1 if incomplete else 0, samples,
                     dropped, segment_count, session_id, session_id,
                     _json_dump(merged, "meta"), _now_ms(), session_id))
        return self.get_session(session_id)

    def reconcile_orphaned_sessions(self, *, reason="Edge 重启或断电，录制未正常结束",
                                    stopped_at=None):
        """Finalize sessions left in ``recording`` state by a previous process.

        At Workbench construction there is no active recorder, so any
        ``recording`` row still marked open is orphaned (Edge restarted or lost
        power).  The segment remains an ``.mcap.incomplete`` file; the session
        is closed as ``incomplete`` with a readable stop reason.  A bad board
        clock after reboot must not reject the recovery: never set stopped_at
        before started_at.
        """
        rows = self._rows(
            "SELECT session_id, started_at FROM history_sessions "
            "WHERE status='recording' AND stopped_at IS NULL")
        recovered = []
        now = _now_ms() if stopped_at is None else _optional_int(stopped_at, "stopped_at")
        for session_id, started_at in rows:
            end = max(now, int(started_at or 0))
            try:
                recovered.append(self.finish_session(
                    session_id, reason=reason, stopped_at=end,
                    incomplete=True, status="incomplete"))
            except HistoryValidationError:
                # A malformed legacy row must not prevent the service starting;
                # try to preserve it as incomplete with its own start time.
                try:
                    recovered.append(self.finish_session(
                        session_id, reason=reason, stopped_at=max(1, int(started_at or 1)),
                        incomplete=True, status="incomplete"))
                except HistoryValidationError:
                    continue
        return recovered

    def purge_session(self, session_id, *, expected_segment_ordinals=None):
        """Delete one completed session and every History row that belongs to it.

        This is the database half of the automatic-retention executor; it is
        **not** exposed over HTTP.  The caller must first stage/remove the
        session's MCAP files and then call this method.  All row deletions
        happen in one SQLite transaction (children first), so a failure leaves
        the database untouched.

        Only a session that is still ``completed``, not ``incomplete`` and has
        a ``stopped_at`` timestamp is accepted.  Every segment row must be
        marked complete and not corrupt.  ``expected_segment_ordinals`` adds an
        optimistic-concurrency check: if the current segment set differs from
        the one the retention plan saw, nothing is deleted and
        ``reason="segments_changed"`` is returned.

        Returns ``{"deleted": bool, "session_id": str, "reason": str,
        "rows": {table: count}}``; no exception is raised for a refused
        session (``deleted=False`` and a machine-readable ``reason``).  SQLite
        errors propagate after the transaction has rolled back.
        """

        session_id = _required_text(session_id, "session_id", 128)
        expected: set[int] | None = None
        if expected_segment_ordinals is not None:
            if isinstance(expected_segment_ordinals, (str, bytes)):
                raise HistoryValidationError("expected_segment_ordinals 必须是 ordinal 的可迭代对象")
            expected = set()
            for value in expected_segment_ordinals:
                expected.add(_required_int(value, "expected_segment_ordinals"))
        conn = self._conn()
        with self._lock:
            with conn:
                row = conn.execute(
                    "SELECT status, incomplete, stopped_at FROM history_sessions "
                    "WHERE session_id=?", (session_id,)).fetchone()
                if row is None:
                    return {"deleted": False, "session_id": session_id,
                            "reason": "session_missing", "rows": {}}
                status = str(row[0] or "").strip().lower()
                if status != "completed" or bool(row[1]) or row[2] is None:
                    return {"deleted": False, "session_id": session_id,
                            "reason": "not_completed", "rows": {}}
                segment_rows = conn.execute(
                    "SELECT ordinal, complete, corrupt FROM history_segments "
                    "WHERE session_id=? ORDER BY ordinal", (session_id,)).fetchall()
                ordinals = {int(item[0]) for item in segment_rows}
                if any(not bool(item[1]) or bool(item[2]) for item in segment_rows):
                    return {"deleted": False, "session_id": session_id,
                            "reason": "segments_not_healthy", "rows": {}}
                if expected is not None and ordinals != expected:
                    return {"deleted": False, "session_id": session_id,
                            "reason": "segments_changed", "rows": {}}
                rows = {}
                for table in ("history_param_changes", "history_events",
                              "history_variables", "history_segments"):
                    cursor = conn.execute(
                        f"DELETE FROM {table} WHERE session_id=?", (session_id,))
                    rows[table] = cursor.rowcount
                cursor = conn.execute(
                    "DELETE FROM history_sessions WHERE session_id=?", (session_id,))
                rows["history_sessions"] = cursor.rowcount
                if cursor.rowcount != 1:
                    raise sqlite3.DatabaseError("删除历史会话行失败")
            return {"deleted": True, "session_id": session_id, "reason": "",
                    "rows": rows}

    def _derive_incomplete(self, session):
        rows = self._rows("SELECT complete, name FROM history_segments WHERE session_id=?",
                          (session["session_id"],))
        for complete, name in rows:
            if not complete or str(name).endswith(".incomplete"):
                return True
        folder = self._folder(session)
        if folder is not None:
            try:
                for path in folder.glob(session["session_id"] + "-*.mcap.incomplete"):
                    return True
            except OSError:
                pass
        return False

    def _segment_count(self, session_id, session=None):
        rows = self._rows("SELECT COUNT(*) FROM history_segments WHERE session_id=?", (session_id,))
        count = int(rows[0][0]) if rows else 0
        folder = self._folder(session) if session is not None else None
        if count == 0 and folder is not None:
            try:
                count = len([path for path in folder.glob(session_id + "-*.mcap*")
                             if path.is_file()])
            except OSError:
                count = 0
        return count

    # -- variables ------------------------------------------------------------

    @staticmethod
    def _normalize_variable(item):
        if isinstance(item, Mapping):
            get = item.get
        else:
            get = lambda name: getattr(item, name, None)  # noqa: E731
        key = get("key")
        if not isinstance(key, str) or not key:
            raise HistoryValidationError("变量元数据缺少 key")
        if len(key) > 128:
            raise HistoryValidationError("变量 key 超过 128 字符限制")
        line = get("line")
        line = _optional_int(line, "line", minimum=1, maximum=0xFFFFFFFF)
        size = get("size")
        size = _optional_int(size, "size", minimum=1, maximum=64)
        address = get("address")
        address = _optional_int(address, "address")
        writable = get("writable")
        readable = get("readable")
        return dict(
            key=key,
            name=str(get("name") or key)[:512],
            file=_optional_text(get("file"), "file", 512),
            line=line,
            unit=_optional_text(get("unit"), "unit", 64),
            type_name=_optional_text(get("type_name"), "type_name", 128),
            encoding=_optional_text(get("encoding"), "encoding", 64),
            size=size,
            address=address,
            scope=_optional_text(get("scope"), "scope", 256),
            section=_optional_text(get("section"), "section", 128),
            writable=None if writable is None else bool(writable),
            readable=None if readable is None else bool(readable),
        )

    def _normalize_variables(self, variables):
        if variables is None:
            return []
        if not isinstance(variables, (list, tuple)):
            raise HistoryValidationError("variables 必须是变量元数据列表")
        result, seen = [], set()
        for item in variables:
            variable = self._normalize_variable(item)
            if variable["key"] in seen:
                continue
            seen.add(variable["key"])
            result.append(variable)
        return result

    @staticmethod
    def _insert_variable(conn, session_id, variable, ordinal):
        conn.execute(
            "INSERT OR REPLACE INTO history_variables (" + ", ".join(VARIABLE_COLUMNS) + ") "
            "VALUES (" + ", ".join("?" for _ in VARIABLE_COLUMNS) + ")",
            (session_id, variable["key"], variable["name"], variable["file"],
             variable["line"], variable["unit"], variable["type_name"],
             variable["encoding"], variable["size"], variable["address"],
             variable["scope"], variable["section"],
             None if variable["writable"] is None else int(variable["writable"]),
             None if variable["readable"] is None else int(variable["readable"]),
             ordinal))

    def _load_variables(self, session_id):
        rows = self._rows(VARIABLE_SELECT + " WHERE session_id=? ORDER BY ordinal, var_key",
                          (session_id,))
        result = OrderedDict()
        for row in rows:
            variable = self._variable_dict(row)
            result[variable["var_key"]] = variable
        return result

    # -- segments -------------------------------------------------------------

    def _folder(self, session, recordings_dir=None):
        if recordings_dir is not None:
            return Path(recordings_dir)
        folder = session.get("folder") or ""
        if folder:
            path = Path(folder)
            if path.is_dir():
                return path
        if self.recordings_dir is not None:
            return self.recordings_dir
        return Path(folder) if folder else None

    def _segment_files(self, session_id, folder):
        if folder is None:
            return []
        try:
            items = [path for path in folder.glob(session_id + "-*.mcap*")
                     if path.is_file() and (path.name.endswith(".mcap")
                                            or path.name.endswith(".mcap.incomplete"))]
        except OSError:
            return []
        items.sort(key=lambda path: (_segment_ordinal(path.name) is None,
                                     _segment_ordinal(path.name) or 0, path.name))
        return items

    def _segment_entries(self, session, recordings_dir=None, verify="auto"):
        if verify not in ("off", "auto", "full"):
            raise HistoryValidationError("verify 只能是 off、auto 或 full")
        folder = self._folder(session, recordings_dir)
        files = self._segment_files(session["session_id"], folder)
        rows = {item["ordinal"]: item for item in (
            self._segment_dict(row) for row in self._rows(
                SEGMENT_SELECT + " WHERE session_id=? ORDER BY ordinal",
                (session["session_id"],)))}
        entries, used = [], set()
        for path in files:
            ordinal = _segment_ordinal(path.name)
            if ordinal is not None:
                used.add(ordinal)
            entries.append(self._make_segment_entry(session, path, rows.get(ordinal), ordinal,
                                                    verify, folder))
        for ordinal, row in sorted(rows.items()):
            if ordinal in used:
                continue
            name = row.get("name") or f"{session['session_id']}-{ordinal:04d}.mcap"
            expected = (folder / name) if folder else Path(name)
            entries.append(self._make_segment_entry(session, None, row, ordinal, verify, folder,
                                                    expected))
        entries.sort(key=lambda item: (item["ordinal"] is None, item["ordinal"] or 0, item["name"]))
        return entries

    def _make_segment_entry(self, session, actual, row, ordinal, verify, folder=None,
                            expected=None):
        row = row or {}
        session_id = session["session_id"]
        if ordinal is None:
            ordinal = row.get("ordinal", 0)
        name = actual.name if actual is not None else (
            row.get("name") or f"{session_id}-{int(ordinal or 0):04d}.mcap")
        if actual is not None:
            path = actual
        elif expected is not None:
            path = expected
        elif folder is not None:
            path = folder / name
        else:
            path = Path(name)
        entry = dict(
            session_id=session_id, device_id=session["device_id"],
            build_id=session["build_id"], ordinal=int(ordinal or 0), name=name,
            path=str(path), exists=False, missing=False, complete=False,
            incomplete=True, corrupt=False, status="missing", error="",
            size_bytes=0, samples=0, started_us=None, ended_us=None,
            started_at=row.get("started_at"), ended_at=row.get("ended_at"),
            close_reason=row.get("close_reason", "") or "", indexed=bool(row),
        )
        try:
            stat = path.stat()
        except OSError:
            stat = None
        if stat is None:
            entry.update(missing=True, status="missing",
                         error=row.get("error") or "分段文件不存在")
            return entry
        entry["exists"] = True
        entry["size_bytes"] = stat.st_size
        incomplete_name = name.endswith(".mcap.incomplete")
        parsed = None
        if verify == "full":
            parsed = read_mcap(path, keep_samples=False)
        elif verify == "off":
            if row:
                entry.update(complete=bool(row["complete"]) and not incomplete_name,
                             incomplete=incomplete_name or not row["complete"],
                             corrupt=row["corrupt"], error=row["error"],
                             samples=row["samples"], started_us=row["started_us"],
                             ended_us=row["ended_us"], size_bytes=row["size_bytes"] or stat.st_size)
            else:
                entry.update(complete=not incomplete_name, incomplete=incomplete_name,
                             error="" if not incomplete_name else "分段未完成")
                entry["started_at"] = int(stat.st_mtime * 1000)
        elif incomplete_name:
            if row:
                entry.update(complete=False, incomplete=True, corrupt=bool(row["corrupt"]),
                             error=row["error"] or "分段未完成（.mcap.incomplete）",
                             samples=row["samples"], started_us=row["started_us"],
                             ended_us=row["ended_us"])
            else:
                parsed = read_mcap(path, keep_samples=False)
        elif (row and row["complete"] and not row["corrupt"]
              and (row["size_bytes"] or stat.st_size) == stat.st_size):
            if _quick_trailer_ok(path):
                entry.update(complete=True, incomplete=False, corrupt=False, error="",
                             samples=row["samples"], started_us=row["started_us"],
                             ended_us=row["ended_us"])
            else:
                parsed = read_mcap(path, keep_samples=False)
        else:
            parsed = read_mcap(path, keep_samples=False)
        if parsed is not None:
            entry.update(
                exists=parsed["exists"], missing=parsed["missing"],
                size_bytes=parsed["size_bytes"] or stat.st_size,
                complete=parsed["complete"], incomplete=parsed["incomplete"],
                corrupt=parsed["corrupt"], error=parsed["error"],
                samples=parsed["sample_count"], started_us=parsed["first_us"],
                ended_us=parsed["last_us"],
            )
            if parsed.get("segment_started_at_ms") is not None:
                entry["started_at"] = parsed["segment_started_at_ms"]
        if entry["incomplete"] and not entry["error"]:
            entry["error"] = "分段未完成（缺少结束标记）"
        if entry["corrupt"]:
            entry["status"] = "corrupt"
        elif entry["incomplete"]:
            entry["status"] = "incomplete"
        else:
            entry["status"] = "complete"
        if entry["started_us"] is not None and entry["ended_us"] is not None:
            entry["duration_us"] = max(0, entry["ended_us"] - entry["started_us"])
        else:
            entry["duration_us"] = None
        return entry

    def register_segment(self, session_id, ordinal, name, *, started_at=None,
                         started_us=None, size_bytes=0, samples=0,
                         complete=False, close_reason="", error=""):
        """Insert/refresh a segment row.  Used when a writer opens a segment."""

        session_id = _required_text(session_id, "session_id", 128)
        session = self._session_row(session_id)
        ordinal = _required_int(ordinal, "ordinal")
        name = _required_text(name, "name", 255)
        started_at = _required_int(started_at, "started_at", default=_now_ms())
        started_us = _optional_int(started_us, "started_us")
        size_bytes = _required_int(size_bytes, "size_bytes", default=0)
        samples = _required_int(samples, "samples", default=0)
        if type(complete) is not bool:
            raise HistoryValidationError("complete 必须是布尔值")
        close_reason = _optional_text(close_reason, "close_reason", 128) or ""
        error = _optional_text(error, "error", 512) or ""
        now = _now_ms()
        conn = self._conn()
        with self._lock:
            with conn:
                conn.execute(
                    "INSERT INTO history_segments (" + ", ".join(SEGMENT_COLUMNS) + ") "
                    "VALUES (" + ", ".join("?" for _ in SEGMENT_COLUMNS) + ") "
                    "ON CONFLICT(session_id, ordinal) DO UPDATE SET "
                    "name=excluded.name, started_at=excluded.started_at, "
                    "started_us=excluded.started_us, size_bytes=excluded.size_bytes, "
                    "samples=excluded.samples, complete=excluded.complete, "
                    "corrupt=excluded.corrupt, error=excluded.error, "
                    "close_reason=excluded.close_reason, updated_at=excluded.updated_at",
                    (session_id, ordinal, name, started_at, None, started_us, None,
                     size_bytes, samples, 1 if complete else 0, 0, error,
                     close_reason, now))
                if started_us is not None:
                    conn.execute(
                        "UPDATE history_sessions SET source_anchor_us=?, "
                        "epoch_anchor_ms=COALESCE(epoch_anchor_ms, ?), updated_at=? "
                        "WHERE session_id=? AND source_anchor_us IS NULL",
                        (started_us, started_at, now, session_id))
                conn.execute(
                    "UPDATE history_sessions SET segments=(SELECT COUNT(*) FROM history_segments "
                    "WHERE session_id=?), updated_at=? WHERE session_id=?",
                    (session_id, now, session_id))
                row = conn.execute(SEGMENT_SELECT + " WHERE session_id=? AND ordinal=?",
                                   (session_id, ordinal)).fetchone()
        return self._segment_dict(row)

    def finish_segment(self, session_id, ordinal, *, name=None, started_us=None,
                       ended_us=None, ended_at=None, size_bytes=None, samples=None,
                       complete=True, corrupt=False, error="", close_reason=""):
        """Finalize a segment row after its MCAP file was closed/renamed."""

        session_id = _required_text(session_id, "session_id", 128)
        ordinal = _required_int(ordinal, "ordinal")
        row = self._one(SEGMENT_SELECT + " WHERE session_id=? AND ordinal=?",
                        (session_id, ordinal))
        if row is None:
            raise HistoryNotFoundError(f"找不到录制分段：{session_id}/{ordinal}")
        current = self._segment_dict(row)
        if name is not None:
            name = _required_text(name, "name", 255)
        else:
            name = current["name"]
        if size_bytes is None:
            folder = self._folder(self._session_row(session_id))
            path = (folder / name) if folder else Path(name)
            try:
                size_bytes = path.stat().st_size
            except OSError:
                size_bytes = current["size_bytes"]
        size_bytes = _required_int(size_bytes, "size_bytes", default=0)
        if samples is None:
            samples = current["samples"]
        samples = _required_int(samples, "samples", default=0)
        if started_us is None:
            started_us = current["started_us"]
        if ended_us is None:
            ended_us = current["ended_us"]
        if ended_at is None:
            ended_at = current["ended_at"] or _now_ms()
        if type(complete) is not bool or type(corrupt) is not bool:
            raise HistoryValidationError("complete/corrupt 必须是布尔值")
        error = _optional_text(error, "error", 512)
        close_reason = _optional_text(close_reason, "close_reason", 128) or current["close_reason"]
        conn = self._conn()
        with self._lock:
            with conn:
                conn.execute(
                    "UPDATE history_segments SET name=?, ended_at=?, started_us=?, "
                    "ended_us=?, size_bytes=?, samples=?, complete=?, corrupt=?, "
                    "error=?, close_reason=?, updated_at=? "
                    "WHERE session_id=? AND ordinal=?",
                    (name, ended_at, started_us, ended_us, size_bytes, samples,
                     1 if complete else 0, 1 if corrupt else 0, error or "",
                     close_reason, _now_ms(), session_id, ordinal))
                row = conn.execute(SEGMENT_SELECT + " WHERE session_id=? AND ordinal=?",
                                   (session_id, ordinal)).fetchone()
        return self._segment_dict(row)

    def update_segment_progress(self, session_id, ordinal, *, size_bytes=None,
                                samples=None, ended_us=None, ended_at=None):
        conn = self._conn()
        with self._lock:
            with conn:
                cursor = conn.execute(
                    "UPDATE history_segments SET size_bytes=COALESCE(?, size_bytes), "
                    "samples=COALESCE(?, samples), ended_us=COALESCE(?, ended_us), "
                    "ended_at=COALESCE(?, ended_at), updated_at=? "
                    "WHERE session_id=? AND ordinal=?",
                    (size_bytes, samples, ended_us, ended_at, _now_ms(),
                     session_id, ordinal))
                return cursor.rowcount > 0

    def update_session_progress(self, session_id, *, samples=None, dropped=None,
                                gaps=None, events=None):
        conn = self._conn()
        with self._lock:
            with conn:
                cursor = conn.execute(
                    "UPDATE history_sessions SET samples=COALESCE(?, samples), "
                    "dropped=COALESCE(?, dropped), gaps=COALESCE(?, gaps), "
                    "events=COALESCE(?, events), updated_at=? WHERE session_id=?",
                    (samples, dropped, gaps, events, _now_ms(), session_id))
                return cursor.rowcount > 0

    def list_segments(self, *, session_id=None, device_id=None, build_id=None,
                      from_ms=None, to_ms=None, from_us=None, to_us=None,
                      include_incomplete=True, include_corrupt=True,
                      verify="auto", recordings_dir=None, page=1, page_size=100):
        """Page through MCAP segments and report complete/incomplete/corrupt.

        ``from_ms``/``to_ms`` filter sessions by wall-clock overlap, matching
        :meth:`list_sessions`.  ``from_us``/``to_us`` participate in the same
        range validation (an inverted window raises ``HistoryValidationError``)
        but do not trim individual segments.
        """

        page, page_size = _page_args(page, page_size, 100, 500)
        from_ms, to_ms, _from_us, _to_us = _time_range(from_ms, to_ms, from_us, to_us)
        sessions = self._session_rows(device_id=device_id, build_id=build_id,
                                      session_id=session_id, from_ms=from_ms,
                                      to_ms=to_ms, order="desc")
        entries = []
        for session in sessions:
            for entry in self._segment_entries(session, recordings_dir, verify):
                if not include_incomplete and entry["incomplete"]:
                    continue
                if not include_corrupt and entry["corrupt"]:
                    continue
                entries.append(entry)
        total = len(entries)
        start = (page - 1) * page_size
        return _envelope("segments", entries[start:start + page_size], total, page, page_size)

    # -- events ---------------------------------------------------------------

    def _normalize_event(self, kind, *, session_id, device_id, build_id,
                         ts_ms=None, source_us=None, call_site=None, source=None,
                         line=None, file_key=None, site_id=None, var_key=None,
                         level=None, text=None, data=None, actor=None,
                         request_id=None, dedupe_key=None):
        kind = _required_text(kind, "kind", 64)
        session_id = _required_text(session_id, "session_id", 128)
        device_id = _required_text(device_id, "device_id", 256)
        build_id = _required_text(build_id, "build_id", 256)
        ts_ms = _required_int(ts_ms, "ts_ms", default=_now_ms())
        source_us = _optional_int(source_us, "source_us")
        if call_site is not None:
            parsed_source, parsed_line = _site_value(call_site)
            source = source or parsed_source
            line = line if line is not None else parsed_line
        source = _normalize_source(source)
        line = _optional_int(line, "line", minimum=1, maximum=0xFFFFFFFF)
        file_key = _optional_int(file_key, "file_key")
        site_id = _optional_int(site_id, "site_id")
        var_key = _optional_text(var_key, "var_key", 128)
        level = _optional_text(level, "level", 32)
        if text is not None and not isinstance(text, str):
            raise HistoryValidationError("text 必须是字符串或 null")
        if text is not None and len(text) > 4096:
            text = text[:4096]
        if data is None:
            data = {}
        if not isinstance(data, Mapping):
            raise HistoryValidationError("data 必须是映射对象")
        data_json = _json_dump(dict(data), "data")
        if source is not None and line is not None:
            call_site = f"{source}:{line}"
        else:
            call_site = source
        actor = _optional_text(actor, "actor", 255)
        request_id = _optional_text(request_id, "request_id", 255)
        dedupe_key = _optional_text(dedupe_key, "dedupe_key", 512)
        return dict(
            session_id=session_id, device_id=device_id, build_id=build_id,
            kind=kind, ts_ms=ts_ms, source_us=source_us, call_site=call_site,
            source=source, line=line, file_key=file_key, site_id=site_id,
            var_key=var_key, level=level, text=text, data_json=data_json,
            actor=actor, request_id=request_id, dedupe_key=dedupe_key,
            recorded_at=_now_ms(),
        )

    def _insert_event(self, conn, fields, *, increment=True):
        dedupe = fields.get("dedupe_key")
        if dedupe is not None:
            row = conn.execute(EVENT_SELECT + " WHERE dedupe_key=?", (dedupe,)).fetchone()
            if row is not None:
                return self._event_dict(row), False
        columns = EVENT_COLUMNS[1:]
        cursor = conn.execute(
            "INSERT INTO history_events (" + ", ".join(columns) + ") VALUES ("
            + ", ".join("?" for _ in columns) + ")",
            tuple(fields[name] for name in columns))
        event_id = cursor.lastrowid
        if increment:
            conn.execute(
                "UPDATE history_sessions SET events=events+1, gaps=gaps+?, updated_at=? "
                "WHERE session_id=?",
                (1 if fields["kind"] == "gap" else 0, _now_ms(), fields["session_id"]))
        data = dict(fields)
        raw = data.pop("data_json")
        data["data"] = _json_load(raw, {})
        data.pop("dedupe_key", None)
        data["event_id"] = event_id
        return data, True

    def record_event(self, kind, *, session_id, device_id=None, build_id=None,
                     ts_ms=None, source_us=None, call_site=None, source=None,
                     line=None, file_key=None, site_id=None, var_key=None,
                     level=None, text=None, data=None, actor=None,
                     request_id=None, dedupe_key=None):
        """Append one indexed event to an existing recording session."""

        session_id = _required_text(session_id, "session_id", 128)
        session = self._session_row(session_id)
        fields = self._normalize_event(
            kind, session_id=session_id,
            device_id=device_id or session["device_id"],
            build_id=build_id or session["build_id"], ts_ms=ts_ms,
            source_us=source_us, call_site=call_site, source=source, line=line,
            file_key=file_key, site_id=site_id, var_key=var_key, level=level,
            text=text, data=data, actor=actor, request_id=request_id,
            dedupe_key=dedupe_key)
        conn = self._conn()
        with self._lock:
            with conn:
                event, _created = self._insert_event(conn, fields)
        return event

    def record_gap(self, session_id, reason, *, var_key=None, missing=None, count=None,
                   from_seq=None, to_seq=None, from_us=None, to_us=None,
                   source_us=None, text=None, ts_ms=None, data=None):
        """Record an explicit gap (drop, reconnect, disk stall, ...)."""

        payload = dict(data or {})
        payload["reason"] = _required_text(reason, "reason", 128)
        if var_key is not None:
            payload["var_key"] = _required_text(var_key, "var_key", 128)
        if missing is None and count is not None:
            missing = count
        for name, value in (("missing", missing), ("count", count), ("from_seq", from_seq),
                            ("to_seq", to_seq), ("from_us", from_us), ("to_us", to_us)):
            if value is not None:
                payload[name] = _optional_int(value, name)
        return self.record_event(
            "gap", session_id=session_id, var_key=var_key, source_us=source_us,
            ts_ms=ts_ms, text=text or f"录制缺口：{reason}", data=payload)

    def _log_catalog(self, build_id):
        try:
            row = self._one("SELECT value FROM state WHERE key=?",
                            ("logs/index/" + str(build_id),))
        except sqlite3.Error:
            return []
        if row is None:
            return []
        data = _json_load(row[0], None)
        if isinstance(data, dict):
            return data.get("sites") or []
        if isinstance(data, list):
            return data
        return []

    def record_logs(self, session_id, records):
        """Bulk-index LOG events received from the device while recording."""

        session_id = _required_text(session_id, "session_id", 128)
        session = self._session_row(session_id)
        if isinstance(records, Mapping):
            records = [records]
        if not isinstance(records, (list, tuple)):
            raise HistoryValidationError("records 必须是记录列表")
        catalog = self._log_catalog(session["build_id"])
        by_file_key = {item.get("file_key"): item for item in catalog
                       if isinstance(item, dict)}
        by_id = {item.get("id"): item for item in catalog if isinstance(item, dict)}
        conn = self._conn()
        now = _now_ms()
        results, created = [], 0
        with self._lock:
            with conn:
                for record in records:
                    if not isinstance(record, Mapping):
                        raise HistoryValidationError("LOG 记录必须是映射对象")
                    site = record.get("site")
                    site_info = None
                    if isinstance(site, Mapping):
                        site_info = site
                    elif isinstance(site, int) and not isinstance(site, bool):
                        site_info = by_file_key.get(site)
                    source = record.get("source")
                    line = record.get("line")
                    file_key = record.get("file_key")
                    site_id = record.get("site_id")
                    if isinstance(site_info, Mapping):
                        source = source or site_info.get("source")
                        line = line if line is not None else site_info.get("line")
                        file_key = file_key if file_key is not None else site_info.get("file_key")
                        site_id = site_id if site_id is not None else site_info.get("id")
                    if isinstance(site, int) and not isinstance(site, bool):
                        file_key = file_key if file_key is not None else site
                        if site_info is None and site in by_file_key:
                            source = source or by_file_key[site].get("source")
                            line = line if line is not None else by_file_key[site].get("line")
                            site_id = site_id if site_id is not None else by_file_key[site].get("id")
                    boot_id = record.get("boot_id")
                    revision = record.get("revision")
                    sequence = record.get("sequence")
                    truncated = bool(record.get("truncated", False))
                    alarm = bool(record.get("alarm", False))
                    data = {}
                    for name, value in (("boot_id", boot_id), ("revision", revision),
                                        ("sequence", sequence), ("truncated", truncated),
                                        ("alarm", alarm)):
                        if value is not None and value is not False:
                            data[name] = _json_value(value, name)
                    dedupe = record.get("dedupe_key")
                    if dedupe is None and boot_id is not None and sequence is not None:
                        dedupe = (f"log:{session_id}:{boot_id}:{revision}:{sequence}:"
                                  f"{file_key if file_key is not None else site_id or ''}")
                    fields = self._normalize_event(
                        "log", session_id=session_id,
                        device_id=session["device_id"], build_id=session["build_id"],
                        ts_ms=record.get("ts_ms"), source_us=record.get("source_us"),
                        source=source, line=line, file_key=file_key, site_id=site_id,
                        level="alarm" if alarm else record.get("level"),
                        text=record.get("text") or record.get("body") or "",
                        data=data, actor=record.get("actor"),
                        dedupe_key=dedupe)
                    event, inserted = self._insert_event(conn, fields, increment=False)
                    results.append(event)
                    created += int(inserted)
                if created:
                    conn.execute(
                        "UPDATE history_sessions SET events=events+?, updated_at=? "
                        "WHERE session_id=?", (created, now, session_id))
        return results

    def record_log(self, session_id, **fields):
        records = self.record_logs(session_id, [fields])
        return records[0] if records else None

    def record_param(self, session_id, var_key, *, name=None, before=None,
                     requested=None, readback=None, after=None, result="unknown",
                     device_id=None, build_id=None, ts_ms=None, source_us=None,
                     source=None, line=None, call_site=None, actor=None,
                     request_id=None, data=None, dedupe_key=None):
        """Record one parameter change with before/requested/read-back values."""

        session_id = _required_text(session_id, "session_id", 128)
        var_key = _required_text(var_key, "var_key", 128)
        session = self._session_row(session_id)
        result = _required_text(result, "result", 32)
        values = dict(before=_json_value(before, "before"),
                      requested=_json_value(requested, "requested"),
                      readback=_json_value(readback, "readback"),
                      after=_json_value(readback if after is None else after, "after"))
        payload = dict(values)
        payload.update(dict(name=name, result=result, actor=actor,
                            request_id=request_id))
        if data:
            extra = _json_value(dict(data), "data")
            if not isinstance(extra, dict):
                raise HistoryValidationError("data 必须是映射对象")
            payload.update(extra)
        if dedupe_key is None and request_id is not None:
            dedupe_key = f"param:{session_id}:{request_id}:{var_key}"
        fields = self._normalize_event(
            "param", session_id=session_id,
            device_id=device_id or session["device_id"],
            build_id=build_id or session["build_id"], ts_ms=ts_ms,
            source_us=source_us, call_site=call_site, source=source, line=line,
            var_key=var_key, text=f"{var_key}: 写入 {values['requested']!r}，"
                                  f"读回 {values['readback']!r}（{result}）",
            data=payload, actor=actor, request_id=request_id,
            dedupe_key=dedupe_key)
        conn = self._conn()
        with self._lock:
            with conn:
                event, created = self._insert_event(conn, fields)
                if created:
                    columns = PARAM_COLUMNS[1:]
                    conn.execute(
                        "INSERT INTO history_param_changes (" + ", ".join(columns) + ") "
                        "VALUES (" + ", ".join("?" for _ in columns) + ")",
                        (event["event_id"], session_id, event["device_id"],
                         event["build_id"], var_key, name,
                         _json_dump(values["before"], "before"),
                         _json_dump(values["requested"], "requested"),
                         _json_dump(values["readback"], "readback"),
                         _json_dump(values["after"], "after"), result, actor,
                         request_id, event["ts_ms"], _json_dump(event["data"], "data")))
        return event

    def _event_where(self, *, session_ids=None, device_id=None, build_id=None,
                     kind=None, kinds=None, var_key=None, var_keys=None,
                     source=None, line=None,
                     file_key=None, site_id=None, actor=None, request_id=None,
                     level=None, text=None, text_contains=None, from_ms=None,
                     to_ms=None, from_us=None, to_us=None):
        from_ms, to_ms, from_us, to_us = _time_range(from_ms, to_ms, from_us, to_us)
        clauses, params = [], []
        if session_ids is not None:
            if not session_ids:
                return "1=0", []
            clauses.append("session_id IN (" + ", ".join("?" for _ in session_ids) + ")")
            params.extend(session_ids)
        if device_id is not None:
            clauses.append("device_id=?")
            params.append(_required_text(device_id, "device_id", 256))
        if build_id is not None:
            clauses.append("build_id=?")
            params.append(_required_text(build_id, "build_id", 256))
        if isinstance(kinds, str):
            selected = [kinds]
        else:
            selected = list(kinds) if kinds is not None else ([kind] if kind is not None else [])
        selected = [_required_text(item, "kind", 64) for item in selected]
        if selected:
            clauses.append("kind IN (" + ", ".join("?" for _ in selected) + ")")
            params.extend(selected)
        selected_keys = []
        if var_key is not None:
            selected_keys.append(_required_text(var_key, "var_key", 128))
        if var_keys is not None:
            if not isinstance(var_keys, (list, tuple, set)):
                raise HistoryValidationError("var_keys 必须是字符串列表")
            selected_keys.extend(_required_text(item, "var_keys[]", 128) for item in var_keys)
        if selected_keys:
            selected_keys = list(dict.fromkeys(selected_keys))
            clauses.append("var_key IN (" + ", ".join("?" for _ in selected_keys) + ")")
            params.extend(selected_keys)
        source = _normalize_source(source)
        call_line = _optional_int(line, "line", minimum=1, maximum=0xFFFFFFFF)
        if source is not None:
            clauses.append("(source = ? OR source LIKE ?)")
            params.extend([source, "%/" + source])
        if call_line is not None:
            clauses.append("line=?")
            params.append(_optional_int(call_line, "line", minimum=1, maximum=0xFFFFFFFF))
        if file_key is not None:
            clauses.append("file_key=?")
            params.append(_optional_int(file_key, "file_key"))
        if site_id is not None:
            clauses.append("site_id=?")
            params.append(_optional_int(site_id, "site_id"))
        if actor is not None:
            clauses.append("actor=?")
            params.append(_required_text(actor, "actor", 255))
        if request_id is not None:
            clauses.append("request_id=?")
            params.append(_required_text(request_id, "request_id", 255))
        if level is not None:
            clauses.append("level=?")
            params.append(_required_text(level, "level", 32))
        if text is not None:
            clauses.append("text=?")
            params.append(str(text))
        if text_contains is not None:
            clauses.append("text LIKE ? ESCAPE '\\'")
            params.append(_like_value(str(text_contains)))
        if from_ms is not None:
            clauses.append("ts_ms>=?")
            params.append(from_ms)
        if to_ms is not None:
            clauses.append("ts_ms<=?")
            params.append(to_ms)
        if from_us is not None:
            clauses.append("source_us>=?")
            params.append(from_us)
        if to_us is not None:
            clauses.append("source_us<=?")
            params.append(to_us)
        return " AND ".join(clauses) if clauses else "1=1", params

    def query_events(self, *, device_id=None, build_id=None, session_id=None,
                     kind=None, kinds=None, var_key=None, call_site=None,
                     source=None, line=None, file_key=None, site_id=None,
                     actor=None, request_id=None, level=None, text=None,
                     text_contains=None, from_ms=None, to_ms=None, from_us=None,
                     to_us=None, page=1, page_size=100, order="desc"):
        """Page through the event index, newest first by default."""

        page, page_size = _page_args(page, page_size, 100, 1000)
        from_ms, to_ms, from_us, to_us = _time_range(from_ms, to_ms, from_us, to_us)
        sessions = self._session_rows(device_id=device_id, build_id=build_id,
                                      session_id=session_id, order="asc")
        session_ids = [session["session_id"] for session in sessions]
        if call_site is not None:
            site_source, site_line = _site_value(call_site)
            source = source or site_source
            line = line if line is not None else site_line
        where, params = self._event_where(
            session_ids=session_ids, device_id=device_id, build_id=build_id,
            kind=kind, kinds=kinds, var_key=var_key, source=source, line=line,
            file_key=file_key, site_id=site_id, actor=actor,
            request_id=request_id, level=level, text=text,
            text_contains=text_contains, from_ms=from_ms, to_ms=to_ms,
            from_us=from_us, to_us=to_us)
        total = int(self._one("SELECT COUNT(*) FROM " + EVENT_TABLE + " WHERE " + where,
                              params)[0])
        direction = "DESC" if _order(order, "desc") == "desc" else "ASC"
        rows = self._rows(
            EVENT_SELECT + " WHERE " + where
            + f" ORDER BY ts_ms {direction}, event_id {direction} LIMIT ? OFFSET ?",
            params + [page_size, (page - 1) * page_size])
        return _envelope("events", [self._event_dict(row) for row in rows],
                         total, page, page_size)

    def query_params(self, *, device_id=None, build_id=None, session_id=None,
                     var_key=None, result=None, actor=None, request_id=None,
                     from_ms=None, to_ms=None, page=1, page_size=100, order="desc"):
        """Page through normalized parameter before/requested/read-back rows."""

        page, page_size = _page_args(page, page_size, 100, 1000)
        from_ms, to_ms, _from_us, _to_us = _time_range(from_ms, to_ms)
        sessions = self._session_rows(device_id=device_id, build_id=build_id,
                                      session_id=session_id, order="asc")
        session_ids = [session["session_id"] for session in sessions]
        clauses, params = [], []
        if not session_ids:
            clauses.append("1=0")
        else:
            clauses.append("session_id IN (" + ", ".join("?" for _ in session_ids) + ")")
            params.extend(session_ids)
        if device_id is not None:
            clauses.append("device_id=?")
            params.append(_required_text(device_id, "device_id", 256))
        if build_id is not None:
            clauses.append("build_id=?")
            params.append(_required_text(build_id, "build_id", 256))
        if var_key is not None:
            clauses.append("var_key=?")
            params.append(_required_text(var_key, "var_key", 128))
        if result is not None:
            clauses.append("result=?")
            params.append(_required_text(result, "result", 32))
        if actor is not None:
            clauses.append("actor=?")
            params.append(_required_text(actor, "actor", 255))
        if request_id is not None:
            clauses.append("request_id=?")
            params.append(_required_text(request_id, "request_id", 255))
        if from_ms is not None:
            clauses.append("ts_ms>=?")
            params.append(from_ms)
        if to_ms is not None:
            clauses.append("ts_ms<=?")
            params.append(to_ms)
        where = " AND ".join(clauses) if clauses else "1=1"
        total = int(self._one("SELECT COUNT(*) FROM " + PARAM_TABLE + " WHERE " + where,
                              params)[0])
        direction = "DESC" if _order(order, "desc") == "desc" else "ASC"
        rows = self._rows(
            PARAM_SELECT + " WHERE " + where
            + f" ORDER BY ts_ms {direction}, change_id {direction} LIMIT ? OFFSET ?",
            params + [page_size, (page - 1) * page_size])
        items = []
        for row in rows:
            item = self._param_dict(row)
            items.append(item)
        return _envelope("changes", items, total, page, page_size)

    # -- sample scanning ------------------------------------------------------

    def _normalize_var_keys(self, var_key, var_keys):
        chosen = []
        if var_key is not None:
            chosen.append(_required_text(var_key, "var_key", 128))
        if var_keys is not None:
            if not isinstance(var_keys, (list, tuple, set)):
                raise HistoryValidationError("var_keys 必须是字符串列表")
            chosen.extend(_required_text(item, "var_keys[]", 128) for item in var_keys)
        result = list(dict.fromkeys(chosen))
        return set(result) if result else None

    @staticmethod
    def _session_anchor(session, entries):
        """Resolve a stable wall-clock anchor for one session.

        Registered segments store ``source_anchor_us``/``epoch_anchor_ms`` on
        the session row.  Unregistered (or legacy) MCAP segments have no such
        anchor: derive one from the earliest *raw* segment start across all
        discovered segment entries **before** any variable/time filter is
        applied, and flag it as estimated.  The ``time_ms`` of a given sample
        therefore does not depend on the query's filters.
        """

        anchor_us = session.get("source_anchor_us")
        anchor_ms = session.get("epoch_anchor_ms")
        estimated = anchor_us is None or anchor_ms is None
        if anchor_us is None:
            starts = [entry.get("started_us") for entry in entries
                      if entry.get("started_us") is not None]
            if starts:
                anchor_us = min(starts)
        if anchor_ms is None:
            anchor_ms = session.get("started_at")
        return anchor_us, anchor_ms, estimated

    def _scan(self, *, device_id=None, build_id=None, session_id=None,
              var_key=None, var_keys=None, source=None, line=None,
              from_ms=None, to_ms=None, from_us=None, to_us=None,
              include_incomplete=True, include_corrupt=True, recordings_dir=None):
        requested = self._normalize_var_keys(var_key, var_keys)
        if source is not None:
            source, _ignored = _site_value(source)
        source = _normalize_source(source)
        line = _optional_int(line, "line", minimum=1, maximum=0xFFFFFFFF)
        from_ms, to_ms, from_us, to_us = _time_range(from_ms, to_ms, from_us, to_us)
        if type(include_incomplete) is not bool or type(include_corrupt) is not bool:
            raise HistoryValidationError("include_incomplete/include_corrupt 必须是布尔值")
        sessions = self._session_rows(device_id=device_id, build_id=build_id,
                                      session_id=session_id, order="asc")
        series, metas, anchors = OrderedDict(), {}, {}
        anchor_estimated = {}
        scans, used_session_ids = [], []
        for session in sessions:
            sid = session["session_id"]
            used_session_ids.append(sid)
            variables = self._load_variables(sid)
            entries = self._segment_entries(session, recordings_dir, verify="auto")
            # Fix the anchor before filtering by variable/call-site/time.  A
            # segment that was never registered with the index has no session
            # anchor row; using the first *filtered* sample made time_ms drift
            # whenever the query range changed.
            anchor_us, anchor_ms, estimated = self._session_anchor(session, entries)
            anchors[sid] = (anchor_us, anchor_ms)
            anchor_estimated[sid] = estimated
            for entry in entries:
                summary = dict(
                    session_id=sid, ordinal=entry["ordinal"], name=entry["name"],
                    status=entry["status"], complete=entry["complete"],
                    incomplete=entry["incomplete"], corrupt=entry["corrupt"],
                    missing=entry["missing"], error=entry["error"],
                    size_bytes=entry["size_bytes"], samples=entry["samples"],
                    matched=0, used=False, started_us=entry["started_us"],
                    ended_us=entry["ended_us"], started_at=entry["started_at"],
                    ended_at=entry["ended_at"],
                )
                if not entry["exists"]:
                    scans.append(summary)
                    continue
                if not include_incomplete and entry["incomplete"]:
                    scans.append(summary)
                    continue
                if not include_corrupt and entry["corrupt"]:
                    scans.append(summary)
                    continue
                parsed = read_mcap(Path(entry["path"]), keep_samples=True)
                summary.update(
                    status=parsed["status"], complete=parsed["complete"],
                    incomplete=parsed["incomplete"], corrupt=parsed["corrupt"],
                    missing=parsed["missing"], error=parsed["error"],
                    size_bytes=parsed["size_bytes"], samples=parsed["sample_count"],
                    started_us=parsed["first_us"], ended_us=parsed["last_us"],
                    used=True,
                )
                if anchors[sid][0] is None and parsed["first_us"] is not None:
                    # Fallback for a legacy session row without a stored
                    # anchor and without a usable segment start: still use the
                    # raw (pre-filter) first sample of the whole session.
                    anchors[sid] = (
                        parsed["first_us"],
                        anchors[sid][1] if anchors[sid][1] is not None
                        else session["started_at"])
                    anchor_estimated[sid] = True
                if ((not include_corrupt and parsed["corrupt"])
                        or (not include_incomplete and parsed["incomplete"])):
                    summary["used"] = False
                    scans.append(summary)
                    continue
                for sample in parsed["samples"]:
                    key = sample["var_key"]
                    if requested is not None and key not in requested:
                        continue
                    meta = variables.get(key)
                    if (source is not None or line is not None) and not _site_matches(
                            sample, meta, source, line):
                        continue
                    us = sample["source_us"]
                    if from_us is not None and us < from_us:
                        continue
                    if to_us is not None and us > to_us:
                        continue
                    series.setdefault((sid, key), []).append(
                        (us, sample["seq"], sample["value"], sample["generation"],
                         entry["name"]))
                    if (sid, key) not in metas:
                        if meta is not None:
                            metas[(sid, key)] = meta
                        else:
                            metas[(sid, key)] = dict(
                                key=key, name=sample.get("name"), file=sample.get("file"),
                                line=sample.get("line"), unit=sample.get("unit"),
                                type_name=sample.get("type_name"))
                    summary["matched"] += 1
                scans.append(summary)
        sessions_by_id = {session["session_id"]: session for session in sessions}
        if from_ms is not None or to_ms is not None:
            for key in list(series):
                sid = key[0]
                anchor_us, anchor_ms = anchors.get(sid, (None, None))
                if anchor_us is None or anchor_ms is None:
                    if from_ms is not None or to_ms is not None:
                        del series[key]
                        continue
                points = series[key]
                kept = []
                for point in points:
                    time_ms = anchor_ms + (point[0] - anchor_us) // 1000
                    if from_ms is not None and time_ms < from_ms:
                        continue
                    if to_ms is not None and time_ms > to_ms:
                        continue
                    kept.append(point)
                if kept:
                    series[key] = kept
                else:
                    del series[key]
        for key in series:
            series[key].sort(key=lambda point: (point[0], point[1]))
        gaps = self._recorded_gaps(used_session_ids, requested, from_ms, to_ms,
                                   from_us, to_us)
        inferred, _inferred_missing = self._inferred_gaps(series, requested)
        merged = _merge_gaps(gaps, inferred)
        merged.sort(key=_gap_sort_key)
        missing_total = sum(
            gap["missing"] for gap in merged
            if isinstance(gap.get("missing"), int)
            and not isinstance(gap.get("missing"), bool)
            and gap["missing"] > 0)
        incomplete = any(scan["incomplete"] for scan in scans) or any(
            session.get("incomplete") for session in sessions)
        corrupt = any(scan["corrupt"] for scan in scans)
        return dict(
            sessions=sessions, sessions_by_id=sessions_by_id,
            series=series, metas=metas, anchors=anchors,
            anchor_estimated=anchor_estimated, segments=scans,
            gaps=merged, gap_count=len(merged), missing_samples=missing_total,
            incomplete=incomplete, corrupt=corrupt, requested=requested,
            from_ms=from_ms, to_ms=to_ms, from_us=from_us, to_us=to_us,
            source=source, line=line,
        )

    def _recorded_gaps(self, session_ids, requested, from_ms, to_ms, from_us, to_us):
        if not session_ids:
            return []
        rows = self._rows(
            EVENT_SELECT + " WHERE kind='gap' AND session_id IN ("
            + ", ".join("?" for _ in session_ids) + ") ORDER BY ts_ms, event_id",
            list(session_ids))
        result = []
        for row in rows:
            event = self._event_dict(row)
            data = event.get("data") or {}
            key = event.get("var_key") or data.get("var_key")
            if requested is not None and key not in requested:
                continue
            gap_from_us = data.get("from_us")
            gap_to_us = data.get("to_us")
            if from_ms is not None or to_ms is not None:
                stamp = event.get("ts_ms")
                if from_ms is not None and stamp is not None and stamp < from_ms:
                    continue
                if to_ms is not None and stamp is not None and stamp > to_ms:
                    continue
            if from_us is not None or to_us is not None:
                if gap_from_us is None and gap_to_us is None:
                    source_us = event.get("source_us")
                    if source_us is None:
                        continue
                    if from_us is not None and source_us < from_us:
                        continue
                    if to_us is not None and source_us > to_us:
                        continue
                else:
                    low = gap_from_us if gap_from_us is not None else gap_to_us
                    high = gap_to_us if gap_to_us is not None else gap_from_us
                    if from_us is not None and high < from_us:
                        continue
                    if to_us is not None and low > to_us:
                        continue
            from_seq = data.get("from_seq")
            to_seq = data.get("to_seq")
            missing = data.get("missing")
            if (isinstance(missing, bool) or not isinstance(missing, int)
                    or missing < 0):
                missing = None
            if _valid_seq(from_seq) and _valid_seq(to_seq):
                # The sequence range is authoritative; an inconsistent
                # ``missing`` payload must not inflate/double-count gaps.
                missing = _seq_span(from_seq, to_seq)
            result.append(dict(
                session_id=event["session_id"], var_key=key, from_seq=from_seq,
                to_seq=to_seq, missing=missing,
                from_us=gap_from_us, to_us=gap_to_us,
                reason=data.get("reason") or "gap", source="event",
                event_id=event.get("event_id"), ts_ms=event.get("ts_ms"),
            ))
        return result

    @staticmethod
    def _inferred_gaps(series, requested):
        gaps = []
        missing_total = 0
        for (sid, key), points in series.items():
            if requested is not None and key not in requested:
                continue
            previous = None
            for point in points:
                if previous is not None:
                    expected = (previous[1] + 1) & 0xFFFFFFFF
                    if point[1] != expected:
                        count = (point[1] - previous[1] - 1) & 0xFFFFFFFF
                        if 0 < count <= MAX_INFER_GAP:
                            gap = dict(
                                session_id=sid, var_key=key, from_seq=expected,
                                to_seq=(point[1] - 1) & 0xFFFFFFFF, missing=count,
                                from_us=previous[0], to_us=point[0],
                                reason="sequence_gap", source="inferred",
                                event_id=None, ts_ms=None,
                            )
                            gaps.append(gap)
                            missing_total += count
                previous = point
        gaps.sort(key=lambda item: (item["session_id"], item["from_us"] or 0))
        return gaps, missing_total

    def _collect_series_stats(self, scan):
        result = {}
        series = scan["series"]
        gaps = scan["gaps"]
        for (sid, key), points in series.items():
            values = [point[2] for point in points
                      if isinstance(point[2], _FLOAT) and not isinstance(point[2], bool)
                      and math.isfinite(point[2])]
            meta = scan["metas"].get((sid, key), {})
            session = scan["sessions_by_id"].get(sid, {})
            anchor_us, anchor_ms = scan["anchors"].get(sid, (None, None))
            first_us = points[0][0] if points else None
            last_us = points[-1][0] if points else None
            result[(sid, key)] = dict(
                session_id=sid, device_id=session.get("device_id"),
                build_id=session.get("build_id"), var_key=key,
                name=meta.get("name"), file=meta.get("file"), line=meta.get("line"),
                unit=meta.get("unit"), type_name=meta.get("type_name"),
                count=len(points), raw_count=len(points),
                min=min(values) if values else None,
                max=max(values) if values else None,
                mean=(sum(values) / len(values)) if values else None,
                first_us=first_us, last_us=last_us,
                first_ms=(anchor_ms + (first_us - anchor_us) // 1000)
                if first_us is not None and anchor_us is not None and anchor_ms is not None else None,
                last_ms=(anchor_ms + (last_us - anchor_us) // 1000)
                if last_us is not None and anchor_us is not None and anchor_ms is not None else None,
                gap_count=sum(1 for gap in gaps
                              if gap["session_id"] == sid and gap["var_key"] == key),
                missing_samples=sum(gap["missing"] for gap in gaps
                                    if gap["session_id"] == sid
                                    and gap["var_key"] == key
                                    and isinstance(gap.get("missing"), int)),
            )
        return result

    @staticmethod
    def _downsample(points, limit):
        count = len(points)
        if limit is None or count <= limit:
            return [(point, False, None) for point in points]
        if limit <= 1:
            return [(points[-1], True, "last")]
        chosen = {0: "first", count - 1: "last"}
        interior = count - 2
        budget = limit - 2
        buckets = budget // 2 if budget > 0 and interior > 0 else 0
        for bucket in range(buckets):
            start = 1 + bucket * interior // buckets
            end = 1 + (bucket + 1) * interior // buckets
            if start >= end:
                continue
            numeric = [(index, points[index][2]) for index in range(start, end)
                       if isinstance(points[index][2], _FLOAT)
                       and not isinstance(points[index][2], bool)
                       and math.isfinite(points[index][2])]
            if not numeric:
                chosen.setdefault(start, "min")
                chosen.setdefault(end - 1, "max")
                continue
            minimum = min(numeric, key=lambda item: (item[1], item[0]))
            maximum = max(numeric, key=lambda item: (item[1], -item[0]))
            chosen.setdefault(minimum[0], "min")
            chosen.setdefault(maximum[0], "max")
        if len(chosen) < limit and interior > 0:
            numeric = [(index, points[index][2]) for index in range(1, count - 1)
                       if isinstance(points[index][2], _FLOAT)
                       and not isinstance(points[index][2], bool)
                       and math.isfinite(points[index][2])]
            if numeric:
                minimum = min(numeric, key=lambda item: (item[1], item[0]))
                maximum = max(numeric, key=lambda item: (item[1], -item[0]))
                for candidate in (minimum[0], maximum[0]):
                    if len(chosen) < limit and candidate not in chosen:
                        chosen[candidate] = "min" if candidate == minimum[0] else "max"
        return [(points[index], True, role) for index, role in sorted(chosen.items())]

    def query_samples(self, *, device_id=None, build_id=None, session_id=None,
                      var_key=None, var_keys=None, call_site=None, source=None,
                      line=None, from_ms=None, to_ms=None, from_us=None,
                      to_us=None, max_points=None, include_incomplete=True,
                      include_corrupt=True, recordings_dir=None, page=1,
                      page_size=None, order="asc"):
        """Query MCAP samples with filtering, pagination and min/max downsampling.

        ``max_points`` caps the points returned *per variable series* using a
        min/max bucket reduction that keeps the first/last sample and the
        extremes of every bucket.  ``total`` counts the points in the returned
        (possibly downsampled) representation while ``raw_total`` counts every
        matching raw sample.
        """

        if max_points is not None:
            max_points = _optional_int(max_points, "max_points", minimum=1,
                                       maximum=MAX_POINT_LIMIT)
        page, page_size = _page_args(
            page, page_size, MAX_SAMPLE_PAGE if max_points is not None else 500,
            MAX_SAMPLE_PAGE)
        if call_site is not None:
            site_source, site_line = _site_value(call_site)
            source = source or site_source
            line = line if line is not None else site_line
        scan = self._scan(
            device_id=device_id, build_id=build_id, session_id=session_id,
            var_key=var_key, var_keys=var_keys, source=source, line=line,
            from_ms=from_ms, to_ms=to_ms, from_us=from_us, to_us=to_us,
            include_incomplete=include_incomplete,
            include_corrupt=include_corrupt, recordings_dir=recordings_dir)
        stats = self._collect_series_stats(scan)
        selected = []
        any_downsampled = False
        series_summary = []
        for key, points in scan["series"].items():
            sid, var = key
            item = stats[key]
            anchor_us, anchor_ms = scan["anchors"].get(sid, (None, None))
            time_estimated = bool(scan["anchor_estimated"].get(sid))
            chosen = self._downsample(points, max_points)
            if any(flag for _point, flag, _role in chosen):
                any_downsampled = True
            for point, downsampled, role in chosen:
                time_ms = (anchor_ms + (point[0] - anchor_us) // 1000
                           if anchor_us is not None and anchor_ms is not None else None)
                selected.append(dict(
                    session_id=sid, device_id=item["device_id"],
                    build_id=item["build_id"], var_key=var,
                    name=item["name"], file=item["file"], line=item["line"],
                    seq=point[1], source_us=point[0], time_ms=time_ms,
                    value=point[2], generation=point[3], segment=point[4],
                    downsampled=downsampled, role=role,
                    time_estimated=time_estimated,
                ))
            summary = dict(item, count=len(chosen), downsampled=any(
                flag for _point, flag, _role in chosen))
            series_summary.append(summary)
        if order == "desc":
            selected.sort(key=lambda item: (item["time_ms"] if item["time_ms"] is not None else 0,
                                            item["var_key"], item["seq"]), reverse=True)
        else:
            selected.sort(key=lambda item: (item["time_ms"] if item["time_ms"] is not None else 0,
                                            item["var_key"], item["seq"]))
        total = len(selected)
        start = (page - 1) * page_size
        page_items = selected[start:start + page_size]
        first_us = last_us = first_ms = last_ms = None
        for item in selected:
            if item["source_us"] is not None:
                first_us = item["source_us"] if first_us is None else min(first_us, item["source_us"])
                last_us = item["source_us"] if last_us is None else max(last_us, item["source_us"])
            if item["time_ms"] is not None:
                first_ms = item["time_ms"] if first_ms is None else min(first_ms, item["time_ms"])
                last_ms = item["time_ms"] if last_ms is None else max(last_ms, item["time_ms"])
        gaps = scan["gaps"]
        truncated = len(gaps) > MAX_GAP_ITEMS
        return {
            "samples": page_items,
            "total": total,
            "raw_total": sum(item["raw_count"] for item in series_summary),
            "page": page,
            "page_size": page_size,
            "has_more": page * page_size < total,
            "downsampled": any_downsampled,
            "max_points": max_points,
            "sessions": [session["session_id"] for session in scan["sessions"]],
            "series": series_summary,
            "gaps": gaps[:MAX_GAP_ITEMS],
            "gaps_truncated": truncated,
            "gap_count": scan["gap_count"],
            "missing_samples": scan["missing_samples"],
            "time_estimated": any(scan["anchor_estimated"].get(session["session_id"])
                                  for session in scan["sessions"]),
            "segments": scan["segments"],
            "incomplete": scan["incomplete"],
            "corrupt": scan["corrupt"],
            "range": {"first_us": first_us, "last_us": last_us,
                      "first_ms": first_ms, "last_ms": last_ms},
        }

    def stats(self, *, device_id=None, build_id=None, session_id=None,
              var_key=None, var_keys=None, call_site=None, source=None,
              line=None, from_ms=None, to_ms=None, from_us=None, to_us=None,
              include_incomplete=True, include_corrupt=True,
              recordings_dir=None):
        """Aggregate sessions, segments, samples, gaps, events and parameters."""

        if call_site is not None:
            site_source, site_line = _site_value(call_site)
            source = source or site_source
            line = line if line is not None else site_line
        scan = self._scan(
            device_id=device_id, build_id=build_id, session_id=session_id,
            var_key=var_key, var_keys=var_keys, source=source, line=line,
            from_ms=from_ms, to_ms=to_ms, from_us=from_us, to_us=to_us,
            include_incomplete=include_incomplete,
            include_corrupt=include_corrupt, recordings_dir=recordings_dir)
        session_ids = [session["session_id"] for session in scan["sessions"]]
        series_stats = self._collect_series_stats(scan)
        variables = {}
        for item in series_stats.values():
            key = item["var_key"]
            entry = variables.setdefault(key, dict(
                var_key=key, name=item["name"], file=item["file"],
                line=item["line"], unit=item["unit"], type_name=item["type_name"],
                sessions=[], samples=0, raw_samples=0, min=None, max=None,
                _sum=0.0, _values=0, first_us=None, last_us=None,
                first_ms=None, last_ms=None, gap_count=0, missing_samples=0))
            if item["session_id"] not in entry["sessions"]:
                entry["sessions"].append(item["session_id"])
            entry["samples"] += item["count"]
            entry["raw_samples"] += item["raw_count"]
            if item["min"] is not None:
                entry["min"] = item["min"] if entry["min"] is None else min(entry["min"], item["min"])
            if item["max"] is not None:
                entry["max"] = item["max"] if entry["max"] is None else max(entry["max"], item["max"])
            if item["mean"] is not None:
                entry["_sum"] += item["mean"] * item["count"]
                entry["_values"] += item["count"]
            for low_name, high_name in (("first_us", "last_us"), ("first_ms", "last_ms")):
                low, high = item[low_name], item[high_name]
                if low is not None:
                    entry[low_name] = low if entry[low_name] is None else min(entry[low_name], low)
                if high is not None:
                    entry[high_name] = high if entry[high_name] is None else max(entry[high_name], high)
            entry["gap_count"] += item["gap_count"]
            entry["missing_samples"] += item["missing_samples"]
        for entry in variables.values():
            if entry.pop("_values"):
                entry["mean"] = entry.pop("_sum") / max(1, entry.get("raw_samples", 0))
            else:
                entry.pop("_sum", None)
                entry["mean"] = None
        where, params = self._event_where(
            session_ids=session_ids, device_id=device_id, build_id=build_id,
            var_keys=scan["requested"], source=scan["source"], line=scan["line"],
            from_ms=from_ms, to_ms=to_ms, from_us=from_us, to_us=to_us)
        event_rows = self._rows(
            "SELECT kind, COUNT(*) FROM " + EVENT_TABLE + " WHERE " + where
            + " GROUP BY kind ORDER BY kind", params)
        events_by_kind = {row[0]: int(row[1]) for row in event_rows}
        event_total = sum(events_by_kind.values())
        param_where, param_params = self._event_where(
            session_ids=session_ids, device_id=device_id, build_id=build_id,
            var_keys=scan["requested"], from_ms=from_ms, to_ms=to_ms)
        param_total = int(self._one(
            "SELECT COUNT(*) FROM " + PARAM_TABLE + " WHERE " + param_where,
            param_params)[0])
        recorded_samples = sum(session["samples"] for session in scan["sessions"])
        dropped_samples = sum(session["dropped"] for session in scan["sessions"])
        segment_counts = dict(total=len(scan["segments"]), complete=0, incomplete=0,
                              corrupt=0, missing=0)
        for segment in scan["segments"]:
            if segment["missing"]:
                segment_counts["missing"] += 1
            elif segment["corrupt"]:
                segment_counts["corrupt"] += 1
            elif segment["incomplete"]:
                segment_counts["incomplete"] += 1
            else:
                segment_counts["complete"] += 1
        session_counts = dict(
            total=len(scan["sessions"]),
            active=sum(1 for session in scan["sessions"] if session["active"]),
            incomplete=sum(1 for session in scan["sessions"] if session["incomplete"]),
        )
        return {
            "sessions": session_counts,
            "segments": segment_counts,
            "samples": {
                "count": sum(item["raw_count"] for item in series_stats.values()),
                "recorded": recorded_samples,
                "dropped": dropped_samples,
            },
            "gaps": {"count": scan["gap_count"],
                     "missing_samples": scan["missing_samples"]},
            "time_estimated": any(scan["anchor_estimated"].values()),
            "events": {"total": event_total, "by_kind": events_by_kind},
            "params": {"total": param_total},
            "variables": variables,
            "range": {
                "first_us": min((item["first_us"] for item in series_stats.values()
                                 if item["first_us"] is not None), default=None),
                "last_us": max((item["last_us"] for item in series_stats.values()
                                if item["last_us"] is not None), default=None),
                "first_ms": min((item["first_ms"] for item in series_stats.values()
                                 if item["first_ms"] is not None), default=None),
                "last_ms": max((item["last_ms"] for item in series_stats.values()
                                if item["last_ms"] is not None), default=None),
            },
            "incomplete": scan["incomplete"],
            "corrupt": scan["corrupt"],
        }


__all__ = [
    "History", "HistoryNotFoundError", "HistoryValidationError", "MAGIC",
    "SCHEMA", "SCHEMA_VERSION", "SESSION_TABLE", "SEGMENT_TABLE",
    "EVENT_TABLE", "PARAM_TABLE", "VARIABLE_TABLE", "EVENT_KINDS",
    "PARAM_RESULTS", "SESSION_STATUSES", "read_mcap",
]
