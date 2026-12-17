"""PC-side read-only log session manager for Edge/Host recording history.

This module is the PC-facing layer for *managing* the recording sessions that
already live on an Edge gateway (or on a Host gateway's local recorder).  It
complements :mod:`smartcar_debug.history_sync`:

* :class:`SessionManager` inventories sessions through the existing read-only
  ``/api/v1/history/*``, ``/api/v1/retention`` and ``/api/v1/annotations`` GET
  routes, producing PC-friendly summaries (device, build, status, time range,
  samples/dropped/gaps, segments/MCAP bytes, variables, parameters, LOG event
  counts and annotation summaries).
* :meth:`SessionManager.show_session` returns one session's variables,
  segments and raw statistics.
* :meth:`SessionManager.storage_summary` normalises ``GET /api/v1/retention``
  into quota/free/used/retention/read-only cleanup candidates.
* :meth:`SessionManager.variables_index` lists variables per session or across
  all sessions with annotation fields (中文名/单位/标签) merged in.
* :meth:`SessionManager.export_xlsx` writes a real ``.xlsx`` workbook using
  only the standard library (``zipfile`` + XML; no openpyxl dependency) with
  the sheets ``Sessions``, ``Variables``, ``Segments``, ``Storage`` and
  ``Annotations``.
* :meth:`SessionManager.sync_sessions` reuses :class:`HistorySync` to archive
  selected session MCAP/metadata into a PC directory while keeping the
  existing ``manifest.json`` / SHA-256 / ``sync-report.json`` semantics.

Hard boundaries
---------------
* Everything sent to the Edge/Host is a read-only ``GET``.  Nothing starts,
  stops or rewrites a recording, sends a device/MCU command, or deletes files
  on the Edge.  Cleanup candidates are informational only; actual deletion
  remains the job of Edge auto-retention (``retention_service.py``) or a future
  separately-audited API.
* Token material is accepted only as a parameter (the CLI reads it from a file
  or an environment variable) and is never logged, written to reports or
  echoed in exception text; :meth:`SessionManager.redact` is applied to errors
  and the CLI applies a final pass to all output.
* Host vs Edge: the Host proxies ``/api/v1/history/*`` to a selected remote
  Edge but serves ``/api/v1/recordings/{filename}`` only from its own local
  recorder folder.  Use the Edge directly (with its ``device_id``) for a full
  archive of Edge recordings.  Annotations and retention status are local to
  whichever base URL is queried (the current Host does not proxy them).
* No FastAPI/app/workbench/recorder imports are required.  An injectable HTTP
  client (``request_json(path, params=None) -> dict``) makes offline testing
  straightforward.
"""

from __future__ import annotations

import http.client
import io
import json
import math
import os
from pathlib import Path
import re
import tempfile
import urllib.error
import urllib.parse
from typing import Any, Iterable, Iterator, Mapping, Sequence
from xml.sax.saxutils import escape as _xml_escape
import zipfile

from . import __version__
from . import history_sync as _history_sync
from .history_sync import (
    DEFAULT_BACKOFF,
    DEFAULT_PAGE_SIZES,
    DEFAULT_RETRIES,
    DEFAULT_TIMEOUT,
    HistorySync,
    HistorySyncConfigError,
    HistorySyncError,
    HistorySyncHTTPError,
    HistorySyncPathError,
    HistorySyncProtocolError,
    HistorySyncTransportError,
)


API_PREFIX = "/api/v1"
PATHS = {
    "workspace": API_PREFIX + "/workspace",
    "sessions": API_PREFIX + "/history/sessions",
    "session": API_PREFIX + "/history/sessions/{session_id}",
    "segments": API_PREFIX + "/history/segments",
    "stats": API_PREFIX + "/history/stats",
    "params": API_PREFIX + "/history/params",
    "events": API_PREFIX + "/history/events",
    "retention": API_PREFIX + "/retention",
    "annotations": API_PREFIX + "/annotations",
    "recordings": API_PREFIX + "/recordings/",
}

PAGE_LIMITS = {"sessions": 200, "segments": 500, "events": 1_000, "annotations": 500}
PAGE_SIZES = {
    "sessions": DEFAULT_PAGE_SIZES.get("sessions", 100),
    "segments": DEFAULT_PAGE_SIZES.get("segments", 100),
    "events": DEFAULT_PAGE_SIZES.get("events", 500),
    "annotations": 500,
}
MAX_PAGES = 100_000
MAX_ANNOTATION_ITEMS = 100_000
MAX_XLSX_ROWS_PER_SHEET = 1_048_575  # Excel maximum data rows (excluding header)
MAX_CELL_TEXT = 32_767  # Excel cell text limit

SCHEMA_SESSION = "smartcar.pc_session.session.v1"
SCHEMA_LIST = "smartcar.pc_session.list.v1"
SCHEMA_STORAGE = "smartcar.pc_session.storage.v1"
SCHEMA_SYNC = "smartcar.pc_session.sync.v1"
SCHEMA_EXPORT = "smartcar.pc_session.export_xlsx.v1"

TOKEN_ENV = "SMARTCAR_TOKEN"

_BEARER_TEXT_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{4,}")
_XLSX_BAD_SHEET_CHARS = re.compile(r"[\[\]:*?/\\]")
_XML_INVALID_CHARS = re.compile(
    "[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x84\x86-\x9f\ud800-\udfff\ufffe\uffff]"
)


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class SessionManagerError(Exception):
    """Base class for expected PC session-manager failures (token-safe)."""


class SessionManagerConfigError(SessionManagerError, ValueError):
    """Invalid client/CLI configuration (URL, CA, token, filters, output path)."""


class SessionManagerHTTPError(SessionManagerError):
    """The gateway answered with a non-success HTTP status."""

    def __init__(self, status: int, path: str, *, detail: str = "",
                 method: str = "GET", retryable: bool = False,
                 attempts: int = 1):
        self.status = int(status)
        self.method = method
        self.path = path
        self.detail = detail
        self.retryable = bool(retryable)
        self.attempts = int(attempts)
        message = f"{method} {path} 返回 HTTP {self.status}"
        if detail:
            message += f"：{detail}"
        super().__init__(message)


class SessionManagerTransportError(SessionManagerError):
    """Connection/TLS/timeout failure."""

    def __init__(self, message: str, *, retryable: bool = True):
        self.retryable = bool(retryable)
        super().__init__(message)


class SessionManagerProtocolError(SessionManagerError):
    """Unexpected/malformed response envelope or JSON shape."""


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def redact_secrets(text: Any, token: str = "") -> str:
    """Remove a known token and generic ``Bearer ...`` text from *text*."""

    value = str(text)
    if token:
        value = value.replace(token, "***")
        escaped = json.dumps(token, ensure_ascii=False)[1:-1]
        if escaped and escaped != token:
            value = value.replace(escaped, "***")
    return _BEARER_TEXT_RE.sub("Bearer ***", value)


def _redact_value(value: Any, token: str) -> Any:
    if isinstance(value, str):
        return redact_secrets(value, token)
    if isinstance(value, list):
        return [_redact_value(item, token) for item in value]
    if isinstance(value, tuple):
        return tuple(_redact_value(item, token) for item in value)
    if isinstance(value, Mapping):
        return {
            (key if not isinstance(key, str) else redact_secrets(key, token)):
            _redact_value(item, token)
            for key, item in value.items()
        }
    return value


def _clean_params(params: Mapping[str, Any] | None) -> dict[str, str]:
    """Convert query values to strings the way the FastAPI routes expect."""

    result: dict[str, str] = {}
    for key, value in (params or {}).items():
        if value is None:
            continue
        if isinstance(value, bool):
            result[key] = "true" if value else "false"
        elif isinstance(value, (list, tuple)):
            joined = ",".join(
                str(item) for item in value
                if item is not None and str(item) != ""
            )
            if joined:
                result[key] = joined
        elif isinstance(value, str):
            if value != "":
                result[key] = value
        else:
            result[key] = str(value)
    return result


def _int_or_none(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    return None


def _int_value(value: Any, default: int = 0) -> int:
    parsed = _int_or_none(value)
    return default if parsed is None else parsed


def _number_or_none(value: Any) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def _bool_value(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if type(value) is int:
        return bool(value)
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("true", "1", "yes", "on"):
            return True
        if lowered in ("false", "0", "no", "off", ""):
            return False
    return default


def _ms_to_iso(value: Any) -> str | None:
    """Convert epoch milliseconds to a UTC ISO-8601 string (or ``None``)."""

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    try:
        from datetime import datetime, timezone
        moment = datetime.fromtimestamp(float(value) / 1000.0, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _str_list(value: Any) -> list[str]:
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        return []
    return [str(item) for item in value if item is not None and str(item) != ""]


def _tags_list(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value if isinstance(item, str) and item.strip()]
    return []


def _text_or_none(value: Any) -> str | None:
    if isinstance(value, str):
        text = value.strip()
        return text or None
    return None


def _validate_limit(value: Any, *, label: str = "limit") -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise SessionManagerConfigError(f"{label} 必须是正整数或 None")
    return value


def _validate_order(value: Any) -> str:
    if value not in ("asc", "desc"):
        raise SessionManagerConfigError("order 只能是 asc 或 desc")
    return value


def _validate_bool_or_none(value: Any, label: str) -> bool | None:
    if value is None:
        return None
    if type(value) is not bool:
        raise SessionManagerConfigError(f"{label} 必须是布尔值或 None")
    return value


def _validate_time_ms(value: Any, label: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise SessionManagerConfigError(f"{label} 必须是非负整数毫秒时间戳或 None")
    return value


# ---------------------------------------------------------------------------
# Default HTTP client (stdlib, TLS verification always on, token-safe)
# ---------------------------------------------------------------------------


class GatewayHttpClient:
    """Read-only JSON GET client mirroring :class:`history_sync._Http`.

    Reuses the private, hardened transport plumbing from ``history_sync`` so
    TLS verification, redirect refusal, proxy disabling and token redaction stay
    consistent across the PC tooling.  ``request_json`` returns the decoded
    top-level JSON object and translates transport/HTTP failures into
    :class:`SessionManagerError` subclasses.
    """

    def __init__(self, base_url: str, *, ca_file: Any = None, token: str | None = "",
                 timeout: float = DEFAULT_TIMEOUT, retries: int = DEFAULT_RETRIES,
                 backoff: float = DEFAULT_BACKOFF, allow_insecure_http: bool = False):
        try:
            self._http = _history_sync._Http(
                base_url, ca_file=ca_file, token=token, timeout=timeout,
                retries=retries, backoff=backoff,
                allow_insecure_http=allow_insecure_http,
            )
        except HistorySyncConfigError as exc:
            raise SessionManagerConfigError(str(exc)) from None
        self.base_url = self._http.base_url

    def __repr__(self) -> str:
        return (f"GatewayHttpClient(base_url={self.base_url!r}, "
                f"token={'***' if self._http.token else '<none>'})")

    def redact(self, text: Any) -> str:
        return self._http.redact(text)

    def request_json(self, path: str, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        try:
            return self._http.request_json(path, params)
        except HistorySyncHTTPError as exc:
            detail = self._http.redact(exc.detail)
            raise SessionManagerHTTPError(
                exc.status, exc.path, detail=detail, method=exc.method,
                retryable=exc.retryable, attempts=exc.attempts,
            ) from None
        except HistorySyncTransportError as exc:
            raise SessionManagerTransportError(
                self._http.redact(str(exc)), retryable=exc.retryable) from None
        except HistorySyncProtocolError as exc:
            raise SessionManagerProtocolError(self._http.redact(str(exc))) from None
        except HistorySyncConfigError as exc:
            raise SessionManagerConfigError(str(exc)) from None


# ---------------------------------------------------------------------------
# Normalisation helpers
# ---------------------------------------------------------------------------


def _normalize_annotation(record: Mapping[str, Any]) -> dict[str, Any]:
    updated_at = record.get("updated_at")
    created_at = record.get("created_at")
    tags = _tags_list(record.get("tags"))
    normalized = {
        "build_id": record.get("build_id") if isinstance(record.get("build_id"), str) else "",
        "var_key": record.get("var_key") if isinstance(record.get("var_key"), str) else "",
        "display_name": record.get("display_name") if isinstance(record.get("display_name"), str) else None,
        "description": record.get("description") if isinstance(record.get("description"), str) else None,
        "unit": record.get("unit") if isinstance(record.get("unit"), str) else None,
        "tags": tags,
        "provenance": record.get("provenance") if isinstance(record.get("provenance"), str) else "",
        "confidence": _number_or_none(record.get("confidence")),
        "author": record.get("author") if isinstance(record.get("author"), str) else None,
        "updated_at": updated_at,
        "updated_at_iso": _ms_to_iso(updated_at),
        "created_at": created_at,
        "created_at_iso": _ms_to_iso(created_at),
        "revision": _int_or_none(record.get("revision")),
        "range": record.get("range") if isinstance(record.get("range"), Mapping) else None,
        "enum_labels": record.get("enum_labels")
        if isinstance(record.get("enum_labels"), Mapping) else {},
    }
    return normalized


def _normalize_variable(item: Mapping[str, Any], *, session_id: str, build_id: str,
                        annotation: Mapping[str, Any] | None = None) -> dict[str, Any]:
    key = item.get("var_key")
    if not isinstance(key, str) or not key:
        key = item.get("key")
    if not isinstance(key, str) or not key:
        name_value = item.get("name")
        key = name_value if isinstance(name_value, str) else ""
    name = item.get("name")
    if not isinstance(name, str) or not name:
        name = key
    ann = annotation if isinstance(annotation, Mapping) else {}
    ann_unit = ann.get("unit") if isinstance(ann.get("unit"), str) and ann.get("unit").strip() else None
    raw_unit = item.get("unit") if isinstance(item.get("unit"), str) else None
    unit = ann_unit or raw_unit
    type_name = item.get("type_name")
    if not isinstance(type_name, str) or not type_name:
        fallback_type = item.get("type")
        type_name = fallback_type if isinstance(fallback_type, str) else None
    display_name = ann.get("display_name") if isinstance(ann.get("display_name"), str) else ""
    description = ann.get("description") if isinstance(ann.get("description"), str) else ""
    tags = _tags_list(ann.get("tags"))
    provenance = ann.get("provenance") if isinstance(ann.get("provenance"), str) else ""
    return {
        "session_id": session_id,
        "build_id": build_id,
        "var_key": key,
        "name": name,
        "type_name": type_name,
        "size": _int_or_none(item.get("size")),
        "unit": unit,
        "raw_unit": raw_unit,
        "display_name": display_name,
        "description": description,
        "tags": tags,
        "provenance": provenance,
        "annotation": dict(ann) if ann else None,
        "annotated": bool(ann),
        "file": item.get("file"),
        "line": _int_or_none(item.get("line")),
        "encoding": item.get("encoding"),
        "address": _int_or_none(item.get("address")),
        "scope": item.get("scope"),
        "section": item.get("section"),
        "writable": item.get("writable") if isinstance(item.get("writable"), bool) else None,
        "readable": item.get("readable") if isinstance(item.get("readable"), bool) else None,
    }


def _normalize_segment(item: Mapping[str, Any], *, session_id: str = "",
                       build_id: str = "", device_id: str = "") -> dict[str, Any]:
    name = item.get("name") if isinstance(item.get("name"), str) else ""
    complete = _bool_value(item.get("complete"), False)
    raw_incomplete = item.get("incomplete")
    if isinstance(raw_incomplete, bool):
        incomplete = raw_incomplete
    else:
        incomplete = (not complete) or name.endswith(".incomplete")
    corrupt = _bool_value(item.get("corrupt"), False)
    missing = _bool_value(item.get("missing"), False)
    status = item.get("status")
    if not isinstance(status, str) or not status:
        if missing:
            status = "missing"
        elif corrupt:
            status = "corrupt"
        elif incomplete:
            status = "incomplete"
        else:
            status = "complete"
    if status == "missing":
        missing = True
    started_at = _int_or_none(item.get("started_at"))
    ended_at = _int_or_none(item.get("ended_at"))
    started_us = _int_or_none(item.get("started_us"))
    ended_us = _int_or_none(item.get("ended_us"))
    duration_us = _int_or_none(item.get("duration_us"))
    if duration_us is None and started_us is not None and ended_us is not None:
        duration_us = max(0, ended_us - started_us)
    return {
        "session_id": item.get("session_id") if isinstance(item.get("session_id"), str) and item.get("session_id") else session_id,
        "build_id": item.get("build_id") if isinstance(item.get("build_id"), str) and item.get("build_id") else build_id,
        "device_id": item.get("device_id") if isinstance(item.get("device_id"), str) and item.get("device_id") else device_id,
        "ordinal": _int_or_none(item.get("ordinal")),
        "name": name,
        "status": status,
        "complete": complete,
        "incomplete": incomplete,
        "corrupt": corrupt,
        "missing": missing,
        "exists": item.get("exists") if isinstance(item.get("exists"), bool) else None,
        "size_bytes": _int_value(item.get("size_bytes"), 0),
        "samples": _int_value(item.get("samples"), 0),
        "started_at": started_at,
        "ended_at": ended_at,
        "started_at_iso": _ms_to_iso(started_at),
        "ended_at_iso": _ms_to_iso(ended_at),
        "started_us": started_us,
        "ended_us": ended_us,
        "duration_us": duration_us,
        "close_reason": item.get("close_reason") if isinstance(item.get("close_reason"), str) else "",
        "error": item.get("error") if isinstance(item.get("error"), str) else "",
        "indexed": item.get("indexed") if isinstance(item.get("indexed"), bool) else None,
        # Local path is informational only; PC archiving never writes there
        # through this field (HistorySync owns safe local paths).
        "path": item.get("path") if isinstance(item.get("path"), str) else None,
    }


def _segment_counts(segments: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    complete = sum(1 for item in segments if item.get("status") == "complete")
    incomplete = sum(1 for item in segments if item.get("status") == "incomplete")
    corrupt = sum(1 for item in segments if item.get("status") == "corrupt")
    missing = sum(1 for item in segments if item.get("status") == "missing")
    other = len(segments) - complete - incomplete - corrupt - missing
    if other:
        for item in segments:
            status = item.get("status")
            if status not in ("complete", "incomplete", "corrupt", "missing"):
                if item.get("missing"):
                    missing += 1
                elif item.get("corrupt"):
                    corrupt += 1
                elif item.get("incomplete"):
                    incomplete += 1
                else:
                    complete += 1
    return {
        "total": len(segments),
        "complete": complete,
        "incomplete": incomplete,
        "corrupt": corrupt,
        "missing": missing,
    }


def _site_text(item: Any) -> str:
    if isinstance(item, str):
        return item
    if isinstance(item, Mapping):
        for key in ("call_site", "site", "key", "label", "name"):
            value = item.get(key)
            if isinstance(value, str) and value:
                return value
        source = item.get("source") or item.get("file")
        line = item.get("line")
        if isinstance(source, str) and source:
            return f"{source}:{line}" if line is not None else source
        site_id = item.get("id") if item.get("id") is not None else item.get("site_id")
        if site_id is not None:
            return str(site_id)
    return str(item)


def _log_info(session: Mapping[str, Any], stats: Mapping[str, Any]) -> dict[str, Any]:
    """Best-effort LOG summary from stats event counts and session metadata."""

    stats_events = stats.get("events") if isinstance(stats.get("events"), Mapping) else {}
    by_kind_raw = stats_events.get("by_kind") if isinstance(stats_events.get("by_kind"), Mapping) else None
    event_kinds: dict[str, int] = {}
    if by_kind_raw is not None:
        for key, value in by_kind_raw.items():
            parsed = _int_or_none(value)
            if parsed is not None:
                event_kinds[str(key)] = parsed
    log_event_count: int | None
    if by_kind_raw is not None:
        log_event_count = event_kinds.get("log", 0)
    else:
        log_event_count = None
    sites: list[Any] | None = None
    site_count: int | None = None
    for container in (session, session.get("meta") if isinstance(session.get("meta"), Mapping) else None,
                      stats):
        if not isinstance(container, Mapping):
            continue
        for key in ("log_sites", "log_site_keys"):
            value = container.get(key)
            if isinstance(value, list):
                sites = list(value)
                site_count = len(value)
                break
        if sites is not None:
            break
        for key in ("log_site_count", "log_sites_count"):
            value = _int_or_none(container.get(key))
            if value is not None:
                site_count = max(0, value)
                break
        if site_count is not None:
            break
    available = sites is not None or site_count is not None
    if sites is None:
        sites = []
    if site_count is None:
        site_count = len(sites)
    return {
        "log_event_count": log_event_count,
        "event_kinds": event_kinds,
        "log_sites": sites,
        "log_site_count": site_count,
        "log_sites_available": available,
    }


# ---------------------------------------------------------------------------
# XLSX writer (standard library only: zipfile + XML)
# ---------------------------------------------------------------------------


SESSIONS_HEADERS = [
    "会话ID", "设备ID", "设备名称", "固件构建ID", "状态", "未完成", "活跃", "来源",
    "开始时间(ISO)", "结束时间(ISO)", "时长(毫秒)", "样本数", "丢弃数", "缺口数",
    "分段数", "完整分段数", "未完成分段数", "损坏分段数", "缺失分段数",
    "事件数", "参数变更数", "MCAP总大小(字节)", "变量数", "LOG事件数", "LOG站点数",
    "LOG站点", "标注数", "已标注变量数", "标注标签", "结束原因",
]

VARIABLES_HEADERS = [
    "会话ID", "固件构建ID", "变量键", "变量名", "类型", "大小(字节)", "单位",
    "中文名", "描述", "标签", "标注来源", "源文件", "行号", "作用域", "编码", "地址",
]

SEGMENTS_HEADERS = [
    "会话ID", "固件构建ID", "设备ID", "序号", "分段文件名", "状态", "完整", "未完成",
    "损坏", "缺失", "大小(字节)", "样本数", "开始时间(ISO)", "结束时间(ISO)",
    "持续时间(微秒)", "关闭原因", "错误",
]

STORAGE_HEADERS = ["类别", "项目", "值", "说明"]

ANNOTATIONS_HEADERS = [
    "固件构建ID", "变量键", "中文名", "描述", "单位", "标签", "来源", "置信度",
    "作者", "更新时间(ISO)", "修订号",
]

SHEET_NAMES = ("Sessions", "Variables", "Segments", "Storage", "Annotations")

_STYLES_XML = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
    '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
    '<fonts count="2">'
    '<font><sz val="11"/><name val="Calibri"/></font>'
    '<font><b/><sz val="11"/><name val="Calibri"/></font>'
    '</fonts>'
    '<fills count="2">'
    '<fill><patternFill patternType="none"/></fill>'
    '<fill><patternFill patternType="gray125"/></fill>'
    '</fills>'
    '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
    '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
    '<cellXfs count="2">'
    '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
    '<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/>'
    '</cellXfs>'
    '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>'
    '</styleSheet>'
)


def _xml_safe(text: Any) -> str:
    value = _XML_INVALID_CHARS.sub("", str(text))
    if len(value) > MAX_CELL_TEXT:
        value = value[:MAX_CELL_TEXT]
    return value


def _xml_text(value: Any) -> str:
    return _xml_escape(_xml_safe(value))


def _xml_attr(value: Any) -> str:
    return _xml_escape(_xml_safe(value), {'"': "&quot;", "'": "&apos;"})


def _column_name(index: int) -> str:
    """Return the Excel column letters for a 1-based column index."""

    if index < 1:
        raise ValueError("column index must be >= 1")
    letters = ""
    current = index
    while current:
        current, remainder = divmod(current - 1, 26)
        letters = chr(65 + remainder) + letters
    return letters


def _display_width(value: Any) -> int:
    if value is None:
        return 0
    text = str(value)
    width = 0
    for char in text[:200]:
        width += 2 if ord(char) > 0x2E80 else 1
    return width


def _sheet_xml(headers: Sequence[Any], rows: Sequence[Sequence[Any]]) -> str:
    width_count = max([len(headers)] + [len(row) for row in rows] or [0])
    widths = [0] * width_count
    for col_index, header in enumerate(headers):
        widths[col_index] = max(widths[col_index], _display_width(header))
    for row in rows:
        for col_index, value in enumerate(row):
            widths[col_index] = max(widths[col_index], _display_width(value))
    widths = [max(8, min(60, width + 2)) for width in widths]

    def cell_xml(row_number: int, col_index: int, value: Any, *, header: bool = False) -> str:
        ref = f"{_column_name(col_index + 1)}{row_number}"
        style = ' s="1"' if header else ""
        if isinstance(value, bool):
            return f'<c r="{ref}"{style} t="b"><v>{1 if value else 0}</v></c>'
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            numeric = float(value)
            if not math.isfinite(numeric):
                text = _xml_text(value)
                return f'<c r="{ref}"{style} t="inlineStr"><is><t xml:space="preserve">{text}</t></is></c>'
            if isinstance(value, int):
                number = str(value)
            else:
                number = repr(float(value))
            return f'<c r="{ref}"{style}><v>{number}</v></c>'
        if value is None:
            if header:
                return f'<c r="{ref}"{style}/>'
            return ""
        text = _xml_text(value)
        if text == "" and not header:
            return ""
        return (
            f'<c r="{ref}"{style} t="inlineStr"><is>'
            f'<t xml:space="preserve">{text}</t></is></c>'
        )

    row_parts: list[str] = []
    header_cells = "".join(
        cell_xml(1, index, value, header=True) for index, value in enumerate(headers)
    )
    row_parts.append(f'<row r="1">{header_cells}</row>')
    for row_index, row in enumerate(rows, start=2):
        cells = "".join(
            cell_xml(row_index, col_index, value)
            for col_index, value in enumerate(row)
        )
        if cells:
            row_parts.append(f'<row r="{row_index}">{cells}</row>')
        else:
            row_parts.append(f'<row r="{row_index}"/>')

    cols_xml = ""
    if widths:
        cols_xml = "<cols>" + "".join(
            f'<col min="{index}" max="{index}" width="{width}" customWidth="1"/>'
            for index, width in enumerate(widths, start=1)
        ) + "</cols>"
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<sheetViews><sheetView workbookViewId="0">'
        '<pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/>'
        '</sheetView></sheetViews>'
        f'{cols_xml}'
        '<sheetData>' + "".join(row_parts) + '</sheetData>'
        '</worksheet>'
    )


def _prepare_sheets(
    sheets: Iterable[tuple[str, Sequence[Any], Iterable[Sequence[Any]]]],
) -> list[tuple[str, list[Any], list[list[Any]]]]:
    prepared: list[tuple[str, list[Any], list[list[Any]]]] = []
    seen: set[str] = set()
    for sheet in sheets:
        if not isinstance(sheet, (tuple, list)) or len(sheet) != 3:
            raise SessionManagerConfigError("工作表条目必须是 (名称, 表头, 行列表) 三元组")
        name, headers, rows = sheet
        if not isinstance(name, str) or not name:
            raise SessionManagerConfigError("工作表名称必须是非空字符串")
        if len(name) > 31:
            raise SessionManagerConfigError(f"工作表名称超过 31 字符：{name!r}")
        if _XLSX_BAD_SHEET_CHARS.search(name) or name.startswith("'") or name.endswith("'"):
            raise SessionManagerConfigError(f"工作表名称含非法字符：{name!r}")
        if name.casefold() in seen:
            raise SessionManagerConfigError(f"工作表名称重复：{name!r}")
        seen.add(name.casefold())
        if isinstance(headers, (str, bytes)) or not isinstance(headers, Sequence):
            raise SessionManagerConfigError(f"工作表 {name} 的表头必须是序列")
        header_list = list(headers)
        if len(header_list) > 16_384:
            raise SessionManagerConfigError(f"工作表 {name} 的列数超过 Excel 上限")
        if isinstance(rows, (str, bytes)) or not isinstance(rows, Iterable):
            raise SessionManagerConfigError(f"工作表 {name} 的行必须是可迭代对象")
        row_list: list[list[Any]] = []
        for row in rows:
            if isinstance(row, (str, bytes)) or not isinstance(row, Sequence):
                raise SessionManagerConfigError(f"工作表 {name} 的每一行必须是序列")
            values = list(row)
            if len(values) > 16_384:
                raise SessionManagerConfigError(f"工作表 {name} 的行列数超过 Excel 上限")
            row_list.append(values)
            if len(row_list) > MAX_XLSX_ROWS_PER_SHEET:
                raise SessionManagerConfigError(
                    f"工作表 {name} 的数据行数超过 Excel 上限（{MAX_XLSX_ROWS_PER_SHEET}）")
        prepared.append((name, header_list, row_list))
    if not prepared:
        raise SessionManagerConfigError("至少需要一个工作表")
    return prepared


def build_xlsx_bytes(
    sheets: Iterable[tuple[str, Sequence[Any], Iterable[Sequence[Any]]]],
) -> bytes:
    """Build a minimal valid ``.xlsx`` workbook in memory (stdlib only)."""

    prepared = _prepare_sheets(sheets)
    sheet_names = [name for name, _headers, _rows in prepared]
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        content_types = [
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" '
            'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/styles.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
        ]
        for index in range(1, len(prepared) + 1):
            content_types.append(
                f'<Override PartName="/xl/worksheets/sheet{index}.xml" '
                'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            )
        content_types.append("</Types>")
        archive.writestr("[Content_Types].xml", "".join(content_types))

        archive.writestr(
            "_rels/.rels",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
            'Target="xl/workbook.xml"/>'
            '</Relationships>',
        )

        workbook_sheets = "".join(
            f'<sheet name="{_xml_attr(name)}" sheetId="{index}" r:id="rId{index}"/>'
            for index, name in enumerate(sheet_names, start=1)
        )
        archive.writestr(
            "xl/workbook.xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            f'<sheets>{workbook_sheets}</sheets>'
            '</workbook>',
        )

        workbook_rels = []
        for index in range(1, len(prepared) + 1):
            workbook_rels.append(
                f'<Relationship Id="rId{index}" '
                'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
                f'Target="worksheets/sheet{index}.xml"/>'
            )
        styles_rid = len(prepared) + 1
        workbook_rels.append(
            f'<Relationship Id="rId{styles_rid}" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" '
            'Target="styles.xml"/>'
        )
        archive.writestr(
            "xl/_rels/workbook.xml.rels",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            + "".join(workbook_rels) + '</Relationships>',
        )
        archive.writestr("xl/styles.xml", _STYLES_XML)

        for index, (_name, headers, rows) in enumerate(prepared, start=1):
            archive.writestr(
                f"xl/worksheets/sheet{index}.xml",
                _sheet_xml(headers, rows),
            )
    return buffer.getvalue()


def write_xlsx(
    path: Any,
    sheets: Iterable[tuple[str, Sequence[Any], Iterable[Sequence[Any]]]],
) -> Path:
    """Atomically write a standard-library ``.xlsx`` workbook to *path*."""

    if path is None or (isinstance(path, str) and not path.strip()):
        raise SessionManagerConfigError("xlsx 输出路径不能为空")
    try:
        target = Path(path).expanduser()
    except (OSError, RuntimeError) as exc:
        raise SessionManagerConfigError(f"xlsx 输出路径无效：{exc}") from None
    if target.exists() and target.is_dir():
        raise SessionManagerConfigError("xlsx 输出路径是一个目录")
    data = build_xlsx_bytes(sheets)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise SessionManagerError(f"无法创建 xlsx 输出目录：{exc.strerror or exc}") from None
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            prefix=target.name + ".", suffix=".tmp", dir=str(target.parent),
            delete=False,
        ) as stream:
            temp_path = Path(stream.name)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_path, target)
    except OSError as exc:
        if temp_path is not None:
            try:
                temp_path.unlink()
            except OSError:
                pass
        raise SessionManagerError(f"无法写入 xlsx 文件 {target.name}：{exc.strerror or exc}") from None
    except BaseException:
        if temp_path is not None:
            try:
                temp_path.unlink()
            except OSError:
                pass
        raise
    return target


# ---------------------------------------------------------------------------
# SessionManager
# ---------------------------------------------------------------------------


class SessionManager:
    """Read-only PC inventory/export/archive facade for Edge/Host history.

    Parameters
    ----------
    base_url:
        Gateway root (``http://127.0.0.1:8765`` for a local Host;
        ``https://<edge>:8765`` for a directly queried Edge).  Do not append
        ``/api/v1``.
    device_id:
        Optional default Edge/Host-facing device id filter.  For a Host this
        is the Host workspace key (e.g. ``edge-...``); for a directly queried
        Edge it is the id returned by the Edge workspace snapshot
        (e.g. ``serial-...``).  ``None`` lets the gateway pick its selected /
        default device (Host) or queries all devices (Edge list route).
    ca_file, token, timeout, retries, backoff, allow_insecure_http:
        Forwarded to the hardened JSON transport (same semantics as
        :class:`history_sync.HistorySync`).  TLS verification is never
        disabled; tokens over plain HTTP are refused unless the loopback-only
        test opt-in ``allow_insecure_http=True`` is set.
    client:
        Optional injected HTTP client implementing
        ``request_json(path, params=None) -> dict``.  When supplied, no real
        network transport is created.  Exceptions raised by the client may be
        :class:`SessionManagerError` subclasses, ``HistorySync*`` errors or
        ordinary ``OSError``; they are normalised and redacted by this class.
    history_sync_factory:
        Optional callable replacing :class:`history_sync.HistorySync` during
        :meth:`sync_sessions` (used by offline tests).
    """

    def __init__(self, base_url: str = "http://127.0.0.1:8765", *,
                 device_id: str | None = None, ca_file: Any = None,
                 token: str | None = "", timeout: float = DEFAULT_TIMEOUT,
                 retries: int = DEFAULT_RETRIES, backoff: float = DEFAULT_BACKOFF,
                 allow_insecure_http: bool = False, client: Any = None,
                 history_sync_factory: Any = None):
        if not isinstance(base_url, str) or not base_url.strip():
            raise SessionManagerConfigError("base_url 必须是非空字符串")
        if device_id is not None:
            if not isinstance(device_id, str) or not device_id.strip():
                raise SessionManagerConfigError("device_id 必须是非空字符串或 None")
            device_id = device_id.strip()
        if token is None:
            token = ""
        if not isinstance(token, str):
            raise SessionManagerConfigError("token 必须是字符串")
        if client is None:
            self._client = GatewayHttpClient(
                base_url, ca_file=ca_file, token=token, timeout=timeout,
                retries=retries, backoff=backoff,
                allow_insecure_http=allow_insecure_http,
            )
            self.base_url = self._client.base_url
        else:
            if not callable(getattr(client, "request_json", None)):
                raise SessionManagerConfigError(
                    "注入的 client 必须提供 request_json(path, params=None) 方法")
            self._client = client
            self.base_url = base_url.strip().rstrip("/")
        self.device_id = device_id
        self._token = token
        self._ca_file = ca_file
        self._timeout = timeout
        self._retries = retries
        self._backoff = backoff
        self._allow_insecure_http = allow_insecure_http
        self._history_sync_factory = history_sync_factory or HistorySync

    def __repr__(self) -> str:
        return (f"SessionManager(base_url={self.base_url!r}, device_id={self.device_id!r}, "
                f"token={'***' if self._token else '<none>'})")

    # -- redaction / HTTP plumbing -------------------------------------------

    def redact(self, text: Any) -> str:
        value = redact_secrets(text, self._token)
        client_redact = getattr(self._client, "redact", None)
        if callable(client_redact):
            try:
                value = str(client_redact(value))
            except Exception:
                pass
        return _BEARER_TEXT_RE.sub("Bearer ***", value)

    @staticmethod
    def _redact_exception(exc: SessionManagerError, redact) -> SessionManagerError:
        if isinstance(exc, SessionManagerHTTPError):
            return SessionManagerHTTPError(
                exc.status, exc.path, detail=redact(exc.detail), method=exc.method,
                retryable=exc.retryable, attempts=exc.attempts)
        if isinstance(exc, SessionManagerTransportError):
            return SessionManagerTransportError(redact(str(exc)), retryable=exc.retryable)
        if isinstance(exc, SessionManagerProtocolError):
            return SessionManagerProtocolError(redact(str(exc)))
        if isinstance(exc, SessionManagerConfigError):
            return SessionManagerConfigError(redact(str(exc)))
        return SessionManagerError(redact(str(exc)))

    def _call_json(self, path: str, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        query = _clean_params(params)
        try:
            data = self._client.request_json(path, query)
        except SessionManagerError as exc:
            raise self._redact_exception(exc, self.redact) from None
        except HistorySyncHTTPError as exc:
            raise SessionManagerHTTPError(
                exc.status, exc.path, detail=self.redact(exc.detail),
                method=exc.method, retryable=exc.retryable,
                attempts=exc.attempts) from None
        except HistorySyncTransportError as exc:
            raise SessionManagerTransportError(
                self.redact(str(exc)), retryable=exc.retryable) from None
        except HistorySyncProtocolError as exc:
            raise SessionManagerProtocolError(self.redact(str(exc))) from None
        except HistorySyncConfigError as exc:
            raise SessionManagerConfigError(self.redact(str(exc))) from None
        except (OSError, TimeoutError, urllib.error.URLError,
                http.client.HTTPException) as exc:
            raise SessionManagerTransportError(
                self.redact(f"无法访问 {self.base_url}（GET {path}）："
                            f"{type(exc).__name__}: {exc}")) from None
        if not isinstance(data, dict):
            raise SessionManagerProtocolError(
                self.redact(f"GET {path} 的 JSON 顶层必须是对象"))
        return data

    def _iter_pages(self, path: str, key: str, params: Mapping[str, Any],
                    page_size: int, max_items: int | None = None) -> Iterator[dict[str, Any]]:
        base = dict(params)
        page = 1
        yielded = 0
        while True:
            if page > MAX_PAGES:
                raise SessionManagerProtocolError(
                    self.redact(f"GET {path} 分页超过 {MAX_PAGES} 页，已中止"))
            query = dict(base)
            query["page"] = page
            query["page_size"] = page_size
            envelope = self._call_json(path, query)
            items = envelope.get(key)
            if not isinstance(items, list):
                raise SessionManagerProtocolError(
                    self.redact(f"GET {path} 响应缺少 {key} 列表"))
            for item in items:
                if not isinstance(item, dict):
                    raise SessionManagerProtocolError(
                        self.redact(f"GET {path} 的 {key} 条目不是对象"))
                yield item
                yielded += 1
                if max_items is not None and yielded >= max_items:
                    return
            has_more = envelope.get("has_more")
            if has_more is None:
                total = envelope.get("total")
                if type(total) is not int:
                    raise SessionManagerProtocolError(self.redact(
                        f"GET {path} 既没有 has_more 也没有 total，无法确认分页完整"))
                reported_size = envelope.get("page_size")
                size = (reported_size if type(reported_size) is int and reported_size > 0
                        else page_size)
                has_more = page * size < total
            if not isinstance(has_more, bool):
                raise SessionManagerProtocolError(
                    self.redact(f"GET {path} 的 has_more 不是布尔值"))
            if not has_more:
                break
            if not items:
                raise SessionManagerProtocolError(
                    self.redact(f"GET {path} 声称 has_more=true 但本页为空"))
            page += 1

    # -- annotations ---------------------------------------------------------

    def _fetch_annotations(self, build_id: str | None = None) -> list[dict[str, Any]]:
        records: list[dict[str, Any]] = []
        offset = 0
        page_limit = PAGE_SIZES["annotations"]
        while True:
            if len(records) > MAX_ANNOTATION_ITEMS:
                raise SessionManagerProtocolError("标注列表超过上限，已中止")
            params: dict[str, Any] = {"limit": page_limit, "offset": offset}
            if build_id is not None:
                params["build_id"] = build_id
            envelope = self._call_json(PATHS["annotations"], params)
            raw_items = envelope.get("items")
            if raw_items is None and isinstance(envelope.get("annotations"), list):
                raw_items = envelope.get("annotations")
            if not isinstance(raw_items, list):
                raise SessionManagerProtocolError(
                    self.redact("GET /api/v1/annotations 响应缺少 items 列表"))
            for item in raw_items:
                if not isinstance(item, dict):
                    raise SessionManagerProtocolError(
                        self.redact("GET /api/v1/annotations 的 items 条目不是对象"))
                raw_record = item.get("annotation") if isinstance(item.get("annotation"), dict) else item
                record = _normalize_annotation(raw_record)
                if not record.get("build_id") and build_id is not None:
                    record["build_id"] = build_id
                records.append(record)
            has_more = envelope.get("has_more")
            if has_more is None:
                total = envelope.get("total")
                if type(total) is int:
                    has_more = offset + len(raw_items) < total
                else:
                    has_more = len(raw_items) >= page_limit
            if not isinstance(has_more, bool):
                raise SessionManagerProtocolError(
                    self.redact("GET /api/v1/annotations 的 has_more 不是布尔值"))
            if not has_more:
                break
            if not raw_items:
                raise SessionManagerProtocolError(
                    self.redact("GET /api/v1/annotations 声称 has_more=true 但本页为空"))
            offset += len(raw_items)
        return records

    def list_annotations(self, *, build_id: str | None = None) -> list[dict[str, Any]]:
        """Read annotations (read-only) filtered by *build_id* when supplied."""

        if build_id is not None and (not isinstance(build_id, str) or not build_id.strip()):
            raise SessionManagerConfigError("build_id 必须是非空字符串或 None")
        return self._fetch_annotations(build_id.strip() if isinstance(build_id, str) else None)

    annotations_index = list_annotations

    def _annotations_lookup(self, build_id: str, cache: dict[str, dict[str, Any]],
                            enabled: bool) -> dict[str, Any]:
        key = build_id or ""
        if not enabled or not key:
            return {
                "enabled": bool(enabled), "available": False, "records": [],
                "by_key": {}, "error": "", "skipped": True,
            }
        if key in cache:
            return cache[key]
        try:
            records = self._fetch_annotations(build_id=key)
            by_key: dict[str, dict[str, Any]] = {}
            for record in records:
                var_key = record.get("var_key")
                if isinstance(var_key, str) and var_key:
                    by_key.setdefault(var_key, record)
            entry = {
                "enabled": True, "available": True, "records": records,
                "by_key": by_key, "error": "", "skipped": False,
            }
        except SessionManagerError as exc:
            # Annotations are optional metadata for inventory/export; an old
            # gateway without the route must not make session listing fail.
            entry = {
                "enabled": True, "available": False, "records": [],
                "by_key": {}, "error": self.redact(str(exc)), "skipped": False,
            }
        cache[key] = entry
        return entry

    # -- variables / segments / summaries ------------------------------------

    @staticmethod
    def _variables_from_detail(detail: Mapping[str, Any], session_id: str,
                               annotation_entry: Mapping[str, Any] | None) -> list[dict[str, Any]]:
        build_id = detail.get("build_id") if isinstance(detail.get("build_id"), str) else ""
        raw_variables = detail.get("variables")
        if not isinstance(raw_variables, list):
            raw_variables = []
        by_key = annotation_entry.get("by_key") if isinstance(annotation_entry, Mapping) else {}
        if not isinstance(by_key, Mapping):
            by_key = {}
        rows: list[dict[str, Any]] = []
        for item in raw_variables:
            if not isinstance(item, Mapping):
                continue
            key_value = item.get("var_key") or item.get("key")
            annotation = by_key.get(key_value) if isinstance(key_value, str) else None
            rows.append(_normalize_variable(
                item, session_id=session_id, build_id=build_id, annotation=annotation))
        return rows

    @staticmethod
    def _segments_from_detail(detail: Mapping[str, Any], session_id: str) -> list[dict[str, Any]]:
        raw_segments = detail.get("segments")
        if not isinstance(raw_segments, list):
            raw_segments = []
        build_id = detail.get("build_id") if isinstance(detail.get("build_id"), str) else ""
        device_id = detail.get("device_id") if isinstance(detail.get("device_id"), str) else ""
        rows: list[dict[str, Any]] = []
        for item in raw_segments:
            if not isinstance(item, Mapping):
                continue
            rows.append(_normalize_segment(
                item, session_id=session_id, build_id=build_id, device_id=device_id))
        return rows

    def _summarize_session(self, session: Mapping[str, Any], stats: Mapping[str, Any],
                           segments: Sequence[Mapping[str, Any]],
                           variables: Sequence[Mapping[str, Any]],
                           annotation_entry: Mapping[str, Any] | None,
                           *, include_annotations: bool) -> dict[str, Any]:
        session_id = session.get("session_id") if isinstance(session.get("session_id"), str) else ""
        device_id = session.get("device_id") if isinstance(session.get("device_id"), str) else ""
        build_id = session.get("build_id") if isinstance(session.get("build_id"), str) else ""
        started_at = _int_or_none(session.get("started_at"))
        stopped_at = _int_or_none(session.get("stopped_at"))
        duration_ms = _int_or_none(session.get("duration_ms"))
        if duration_ms is None and started_at is not None and stopped_at is not None:
            duration_ms = max(0, stopped_at - started_at)
        if duration_ms is None:
            duration_ms = 0
        counts = _segment_counts(segments)
        mcap_bytes = sum(_int_value(item.get("size_bytes"), 0) for item in segments)
        stats_samples = stats.get("samples") if isinstance(stats.get("samples"), Mapping) else {}
        stats_gaps = stats.get("gaps") if isinstance(stats.get("gaps"), Mapping) else {}
        stats_events = stats.get("events") if isinstance(stats.get("events"), Mapping) else {}
        stats_params = stats.get("params") if isinstance(stats.get("params"), Mapping) else {}

        samples = _int_or_none(session.get("samples"))
        if samples is None:
            samples = _int_value(stats_samples.get("recorded"), 0)
        dropped = _int_or_none(session.get("dropped"))
        if dropped is None:
            dropped = _int_value(stats_samples.get("dropped"), 0)
        gaps = _int_or_none(session.get("gaps"))
        if gaps is None:
            gaps = _int_value(stats_gaps.get("count"), 0)
        events = _int_or_none(stats_events.get("total"))
        if events is None:
            events = _int_value(session.get("events"), 0)
        params = _int_or_none(stats_params.get("total"))
        if params is None:
            params = _int_value(session.get("params"), 0)
        segment_count = len(segments)
        if not segments:
            segment_count = _int_value(
                session.get("segment_count", session.get("segments")), 0)
        log_info = _log_info(session, stats)

        annotation_summary = {
            "enabled": bool(include_annotations),
            "available": bool(annotation_entry.get("available")) if isinstance(annotation_entry, Mapping) else False,
            "total": len(annotation_entry.get("records") or []) if isinstance(annotation_entry, Mapping) else 0,
            "annotated_variables": 0,
            "tags": [],
            "error": annotation_entry.get("error", "") if isinstance(annotation_entry, Mapping) else "",
        }
        if include_annotations and isinstance(annotation_entry, Mapping) and annotation_entry.get("available"):
            by_key = annotation_entry.get("by_key") or {}
            if not isinstance(by_key, Mapping):
                by_key = {}
            var_keys = {
                item.get("var_key") for item in variables
                if isinstance(item.get("var_key"), str) and item.get("var_key")
            }
            annotated_keys = sorted(key for key in var_keys if key in by_key)
            tags: set[str] = set()
            for key in annotated_keys:
                record = by_key.get(key)
                if isinstance(record, Mapping):
                    for tag in _tags_list(record.get("tags")):
                        tags.add(tag)
            annotation_summary["annotated_variables"] = len(annotated_keys)
            annotation_summary["tags"] = sorted(tags)

        return {
            "session_id": session_id,
            "device_id": device_id,
            "device_name": session.get("device_name") if isinstance(session.get("device_name"), str) else "",
            "build_id": build_id,
            "index_digest": session.get("index_digest") if isinstance(session.get("index_digest"), str) else "",
            "status": session.get("status") if isinstance(session.get("status"), str) else "",
            "incomplete": _bool_value(session.get("incomplete"), False),
            "active": _bool_value(session.get("active"), False),
            "unfinished": _bool_value(session.get("unfinished"), False),
            "origin": session.get("origin") if isinstance(session.get("origin"), str) else "",
            "reason": session.get("reason") if isinstance(session.get("reason"), str) else "",
            "started_at": started_at,
            "stopped_at": stopped_at,
            "started_at_iso": _ms_to_iso(started_at),
            "stopped_at_iso": _ms_to_iso(stopped_at),
            "duration_ms": duration_ms,
            "samples": samples,
            "dropped": dropped,
            "gaps": gaps,
            "segments": segment_count,
            "segment_count": segment_count,
            "segments_complete": counts["complete"],
            "segments_incomplete": counts["incomplete"],
            "segments_corrupt": counts["corrupt"],
            "segments_missing": counts["missing"],
            "events": events,
            "params": params,
            "mcap_bytes": mcap_bytes,
            "variables": [dict(item) for item in variables],
            "variable_count": len(variables),
            "log_event_count": log_info["log_event_count"],
            "event_kinds": log_info["event_kinds"],
            "log_sites": log_info["log_sites"],
            "log_site_count": log_info["log_site_count"],
            "log_sites_available": log_info["log_sites_available"],
            "annotation_summary": annotation_summary,
        }

    def _get_session_detail(self, session_id: str, *, device_id: str | None) -> dict[str, Any]:
        if not isinstance(session_id, str) or not session_id:
            raise SessionManagerConfigError("session_id 必须是非空字符串")
        params: dict[str, Any] = {}
        if device_id:
            params["device_id"] = device_id
        path = PATHS["session"].format(session_id=urllib.parse.quote(session_id, safe=""))
        return self._call_json(path, params)

    def _get_stats(self, session_id: str, *, device_id: str | None) -> dict[str, Any]:
        params: dict[str, Any] = {"session_id": session_id}
        if device_id:
            params["device_id"] = device_id
        return self._call_json(PATHS["stats"], params)

    def _effective_device(self, device_id: str | None) -> str | None:
        if device_id is None:
            return self.device_id
        if device_id == "":
            return None
        if not isinstance(device_id, str) or not device_id.strip():
            raise SessionManagerConfigError("device_id 必须是非空字符串或 None")
        return device_id.strip()

    def _build_bundle(self, *, detail: Mapping[str, Any], stats: Mapping[str, Any],
                      session_hint: Mapping[str, Any] | None,
                      annotation_cache: dict[str, dict[str, Any]],
                      include_annotations: bool) -> dict[str, Any]:
        session: dict[str, Any] = dict(session_hint or {})
        for key, value in detail.items():
            if key in ("segments", "variables"):
                continue
            session[key] = value
        session_id = session.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            hint_id = (session_hint or {}).get("session_id")
            session_id = hint_id if isinstance(hint_id, str) else ""
        build_id = session.get("build_id") if isinstance(session.get("build_id"), str) else ""
        annotation_entry = self._annotations_lookup(
            build_id, annotation_cache, include_annotations)
        segments = self._segments_from_detail(detail, session_id)
        variables = self._variables_from_detail(detail, session_id, annotation_entry)
        summary = self._summarize_session(
            session, stats, segments, variables, annotation_entry,
            include_annotations=include_annotations)
        matched_annotations: list[dict[str, Any]] = []
        if include_annotations and annotation_entry.get("available"):
            by_key = annotation_entry.get("by_key") or {}
            seen_keys: set[str] = set()
            for variable in variables:
                key = variable.get("var_key")
                if isinstance(key, str) and key and key not in seen_keys and key in by_key:
                    seen_keys.add(key)
                    record = by_key[key]
                    if isinstance(record, Mapping):
                        matched_annotations.append(dict(record))
        return {
            "summary": summary,
            "detail": dict(detail),
            "stats": dict(stats),
            "segments": segments,
            "variables": variables,
            "annotation_entry": annotation_entry,
            "matched_annotations": matched_annotations,
        }

    def _iter_session_bundles(self, *, device_id: str | None, build_id: str | None,
                              status: str | None, incomplete: bool | None,
                              from_ms: int | None, to_ms: int | None,
                              limit: int | None, order: str,
                              include_annotations: bool) -> Iterator[dict[str, Any]]:
        effective_device = self._effective_device(device_id)
        query = {
            "device_id": effective_device,
            "build_id": build_id,
            "status": status,
            "incomplete": incomplete,
            "from_ms": from_ms,
            "to_ms": to_ms,
            "order": order,
        }
        annotation_cache: dict[str, dict[str, Any]] = {}
        for item in self._iter_pages(
            PATHS["sessions"], "sessions", query,
            page_size=PAGE_SIZES["sessions"], max_items=limit,
        ):
            session_id = item.get("session_id")
            if not isinstance(session_id, str) or not session_id:
                raise SessionManagerProtocolError(
                    self.redact("GET /api/v1/history/sessions 的会话条目缺少 session_id"))
            detail = self._get_session_detail(session_id, device_id=effective_device)
            stats = self._get_stats(session_id, device_id=effective_device)
            yield self._build_bundle(
                detail=detail, stats=stats, session_hint=item,
                annotation_cache=annotation_cache,
                include_annotations=include_annotations)

    def list_sessions(self, *, device_id: str | None = None, build_id: str | None = None,
                      status: str | None = None, incomplete: bool | None = None,
                      from_ms: int | None = None, to_ms: int | None = None,
                      limit: int | None = None, order: str = "desc",
                      include_annotations: bool = True) -> list[dict[str, Any]]:
        """Return read-only summaries of recording sessions.

        Filters are forwarded to ``GET /api/v1/history/sessions`` and also
        applied server-side: ``device_id``, ``build_id``, ``status``,
        ``incomplete``, ``from_ms``/``to_ms`` and ``limit``.  Each summary
        includes device/build/status/time range, sample/drop/gap/segment/event/
        parameter counts, total MCAP bytes, variable metadata (with annotation
        中文名/单位/标签 merged in) and a best-effort LOG/annotation summary.
        """

        limit = _validate_limit(limit)
        order = _validate_order(order)
        _validate_bool_or_none(incomplete, "incomplete")
        from_ms = _validate_time_ms(from_ms, "from_ms")
        to_ms = _validate_time_ms(to_ms, "to_ms")
        if type(include_annotations) is not bool:
            raise SessionManagerConfigError("include_annotations 必须是布尔值")
        return [
            bundle["summary"]
            for bundle in self._iter_session_bundles(
                device_id=device_id, build_id=build_id, status=status,
                incomplete=incomplete, from_ms=from_ms, to_ms=to_ms,
                limit=limit, order=order,
                include_annotations=include_annotations,
            )
        ]

    def show_session(self, session_id: str, *, device_id: str | None = None,
                     include_annotations: bool = True) -> dict[str, Any]:
        """Return one session's summary, variables, segments and raw stats."""

        if type(include_annotations) is not bool:
            raise SessionManagerConfigError("include_annotations 必须是布尔值")
        if not isinstance(session_id, str) or not session_id:
            raise SessionManagerConfigError("session_id 必须是非空字符串")
        effective_device = self._effective_device(device_id)
        detail = self._get_session_detail(session_id, device_id=effective_device)
        stats = self._get_stats(session_id, device_id=effective_device)
        annotation_cache: dict[str, dict[str, Any]] = {}
        bundle = self._build_bundle(
            detail=detail, stats=stats, session_hint=None,
            annotation_cache=annotation_cache,
            include_annotations=include_annotations)
        summary = dict(bundle["summary"])
        summary["schema"] = SCHEMA_SESSION
        summary["session_id"] = summary.get("session_id") or session_id
        summary["segments"] = [dict(item) for item in bundle["segments"]]
        summary["segment_count"] = len(bundle["segments"])
        summary["variables"] = [dict(item) for item in bundle["variables"]]
        summary["variable_count"] = len(bundle["variables"])
        summary["stats"] = dict(stats)
        if include_annotations:
            summary["annotations"] = [dict(item) for item in bundle["matched_annotations"]]
        return summary

    # -- storage / retention -------------------------------------------------

    def storage_summary(self) -> dict[str, Any]:
        """Return a read-only normalisation of ``GET /api/v1/retention``.

        Includes quota/free/used/usage ratio, retention policy/status and the
        currently eligible whole-session cleanup candidates reported by Edge
        (or Host) auto-retention.  **No deletion is triggered or available**;
        see :attr:`delete_supported` and the note field.
        """

        status = self._call_json(PATHS["retention"])
        policy = status.get("policy") if isinstance(status.get("policy"), Mapping) else {}

        def pick_int(*values: Any) -> int | None:
            for value in values:
                parsed = _int_or_none(value)
                if parsed is not None:
                    return parsed
            return None

        def pick_number(*values: Any) -> int | float | None:
            for value in values:
                parsed = _number_or_none(value)
                if parsed is not None:
                    return parsed
            return None

        quota_bytes = pick_int(status.get("quota"), policy.get("quota_bytes"))
        free_bytes = pick_int(status.get("free"))
        used_bytes = pick_int(status.get("used"))
        usage_ratio = pick_number(status.get("ratio"))
        min_free_bytes = pick_int(policy.get("min_free_bytes"), status.get("min_free_bytes"))
        trigger_ratio = pick_number(policy.get("trigger_ratio"), policy.get("reclaim_ratio"),
                                    status.get("trigger_ratio"))
        target_ratio = pick_number(policy.get("target_ratio"), status.get("target_ratio"))
        keep_recent = pick_int(status.get("keep"), policy.get("keep_recent_sessions"))
        archive_required_raw = status.get("archive_required")
        if not isinstance(archive_required_raw, bool):
            archive_required_raw = policy.get("archive_required")
        archive_required = archive_required_raw if isinstance(archive_required_raw, bool) else None

        eligible_sessions = _str_list(status.get("eligible_sessions"))
        selected_sessions = _str_list(status.get("selected_sessions"))
        selected_set = set(selected_sessions)
        eligible_bytes = pick_int(status.get("eligible_bytes"), 0)
        selected_bytes = pick_int(status.get("selected_bytes"), 0)
        candidates = [
            {
                "session_id": session_id,
                "selected": session_id in selected_set,
                "read_only": True,
                "note": "只读候选：来自自动保留状态，不会在本工具中触发删除",
            }
            for session_id in eligible_sessions
        ]

        retention = {
            key: value for key, value in status.items()
            if key not in ("policy", "eligible_sessions", "selected_sessions")
        }
        for field, source_key in (
            ("enabled", "enabled"), ("started", "started"), ("running", "running"),
            ("interval_seconds", "interval_seconds"), ("keep", "keep"),
            ("quota", "quota"), ("archive_required", "archive_required"),
            ("whole_sessions", "whole_sessions"), ("last_run", "last_run"),
            ("last_run_started", "last_run_started"),
            ("last_run_duration_ms", "last_run_duration_ms"),
            ("runs", "runs"), ("failed_runs", "failed_runs"),
            ("triggered", "triggered"), ("triggers", "triggers"),
            ("eligible", "eligible"), ("eligible_bytes", "eligible_bytes"),
            ("selected", "selected"), ("selected_bytes", "selected_bytes"),
            ("deleted", "deleted"), ("deleted_bytes", "deleted_bytes"),
            ("free", "free"), ("used", "used"), ("ratio", "ratio"),
            ("alert_level", "alert_level"),
            ("warning_codes", "warning_codes"), ("warning_count", "warning_count"),
            ("error", "error"), ("audit_error", "audit_error"),
        ):
            if source_key in status:
                retention[field] = status[source_key]

        return {
            "schema": SCHEMA_STORAGE,
            "read_only": True,
            "delete_supported": False,
            "quota_bytes": quota_bytes,
            "free_bytes": free_bytes,
            "used_bytes": used_bytes,
            "usage_ratio": usage_ratio,
            "min_free_bytes": min_free_bytes,
            "trigger_ratio": trigger_ratio,
            "target_ratio": target_ratio,
            "keep_recent_sessions": keep_recent,
            "archive_required": archive_required,
            "enabled": _bool_value(status.get("enabled"), False) if "enabled" in status else None,
            "last_run": _int_or_none(status.get("last_run")),
            "last_run_iso": _ms_to_iso(status.get("last_run")),
            "last_run_started_iso": _ms_to_iso(status.get("last_run_started")),
            "policy": dict(policy),
            "retention": retention,
            "eligible_sessions": eligible_sessions,
            "eligible_bytes": eligible_bytes,
            "selected_sessions": selected_sessions,
            "selected_bytes": selected_bytes,
            "cleanup_candidates": candidates,
            "note": (
                "只读摘要：配额/空间/保留状态来自 GET /api/v1/retention；"
                "可清理候选仅作展示，本模块不删除 Edge 文件、不触发清理；"
                "实际删除只由 Edge auto-retention 或未来单独审计的 API 处理。"
            ),
        }

    # -- variables index -----------------------------------------------------

    def variables_index(self, *, session_id: str | None = None,
                        device_id: str | None = None, build_id: str | None = None,
                        limit: int | None = None,
                        include_annotations: bool = True) -> list[dict[str, Any]]:
        """List variables for one session or across all sessions.

        Each row carries ``session_id``, ``build_id``, ``var_key``, ``name``,
        ``type_name``, ``size``, resolved ``unit`` and annotation fields
        (``display_name``/中文名, ``description``, ``tags``, ``provenance``).
        """

        limit = _validate_limit(limit)
        if type(include_annotations) is not bool:
            raise SessionManagerConfigError("include_annotations 必须是布尔值")
        if build_id is not None and (not isinstance(build_id, str) or not build_id.strip()):
            raise SessionManagerConfigError("build_id 必须是非空字符串或 None")
        if session_id is not None and (not isinstance(session_id, str) or not session_id):
            raise SessionManagerConfigError("session_id 必须是非空字符串或 None")
        effective_device = self._effective_device(device_id)
        annotation_cache: dict[str, dict[str, Any]] = {}
        rows: list[dict[str, Any]] = []

        if session_id is not None:
            detail = self._get_session_detail(session_id, device_id=effective_device)
            detail_build = detail.get("build_id") if isinstance(detail.get("build_id"), str) else ""
            if build_id is not None and detail_build and detail_build != build_id:
                return []
            ann_entry = self._annotations_lookup(
                detail_build or (build_id or ""), annotation_cache, include_annotations)
            rows = self._variables_from_detail(detail, session_id, ann_entry)
            return rows[:limit] if limit is not None else rows

        query = {
            "device_id": effective_device,
            "build_id": build_id.strip() if isinstance(build_id, str) else None,
            "order": "desc",
        }
        for item in self._iter_pages(
            PATHS["sessions"], "sessions", query,
            page_size=PAGE_SIZES["sessions"],
        ):
            sid = item.get("session_id")
            if not isinstance(sid, str) or not sid:
                raise SessionManagerProtocolError(
                    self.redact("GET /api/v1/history/sessions 的会话条目缺少 session_id"))
            detail = self._get_session_detail(sid, device_id=effective_device)
            detail_build = detail.get("build_id") if isinstance(detail.get("build_id"), str) else ""
            if not detail_build and isinstance(item.get("build_id"), str):
                detail_build = item["build_id"]
            ann_entry = self._annotations_lookup(
                detail_build, annotation_cache, include_annotations)
            rows.extend(self._variables_from_detail(detail, sid, ann_entry))
            if limit is not None and len(rows) >= limit:
                break
        return rows[:limit] if limit is not None else rows

    # -- workspace / sync ----------------------------------------------------

    def resolve_device_id(self, *, name: str | None = None) -> str:
        """Resolve the single device id from ``GET /api/v1/workspace``."""

        if name is not None and (not isinstance(name, str) or not name.strip()):
            raise SessionManagerConfigError("name 必须是非空字符串或 None")
        snapshot = self._call_json(PATHS["workspace"])
        devices = snapshot.get("devices")
        if not isinstance(devices, list):
            raise SessionManagerProtocolError(
                self.redact("GET /api/v1/workspace 响应缺少 devices 列表"))
        candidates: list[str] = []
        for device in devices:
            if not isinstance(device, dict):
                continue
            device_id = device.get("device_id")
            if not isinstance(device_id, str) or not device_id:
                continue
            if name is not None and device.get("name") != name and device.get("alias") != name:
                continue
            candidates.append(device_id)
        if len(candidates) != 1:
            ids = ", ".join(candidates[:8]) or "无"
            if name is not None:
                raise SessionManagerConfigError(
                    f"按名称 {name!r} 匹配到 {len(candidates)} 台设备（{ids}）；请直接指定 device_id")
            raise SessionManagerConfigError(
                f"workspace 中有 {len(candidates)} 台设备（{ids}），无法唯一确定 device_id；"
                "请按 device_name 选择或直接指定 device_id")
        try:
            resolved = _history_sync._safe_component(candidates[0], "device_id")
        except HistorySyncPathError as exc:
            raise SessionManagerConfigError(str(exc)) from None
        return resolved

    def sync_sessions(self, destination: Any, *, device_id: str | None = None,
                      session_ids: Iterable[str] | None = None,
                      build_id: str | None = None, from_ms: int | None = None,
                      to_ms: int | None = None, include_samples: bool = False,
                      include_events: bool = True, include_incomplete: bool = False,
                      include_corrupt: bool = True, refresh_snapshots: bool = False,
                      save_report: bool = True, apply: bool = False,
                      device_name: str | None = None) -> dict[str, Any]:
        """Synchronise selected session MCAP/metadata to a PC archive directory.

        Defaults to a **read-only dry-run** (``apply=False``): it only lists the
        selected sessions and returns a plan; no destination directory, report,
        manifest, temporary file or MCAP is created.  Pass ``apply=True`` to
        run :class:`history_sync.HistorySync` and write the archive using its
        existing manifest/SHA-256/``sync-report.json`` semantics.

        The Edge remains the authority and is never asked to delete anything.
        """

        if type(apply) is not bool:
            raise SessionManagerConfigError("apply 必须是布尔值")
        if type(include_samples) is not bool or type(include_events) is not bool:
            raise SessionManagerConfigError("include_samples/include_events 必须是布尔值")
        if type(include_incomplete) is not bool or type(include_corrupt) is not bool:
            raise SessionManagerConfigError("include_incomplete/include_corrupt 必须是布尔值")
        if type(refresh_snapshots) is not bool or type(save_report) is not bool:
            raise SessionManagerConfigError("refresh_snapshots/save_report 必须是布尔值")
        for label, value in (("from_ms", from_ms), ("to_ms", to_ms)):
            value = _validate_time_ms(value, label)
            if label == "from_ms":
                from_ms = value
            else:
                to_ms = value
        if destination is None or (isinstance(destination, str) and not destination.strip()):
            raise SessionManagerConfigError("destination 必须是非空目录路径")
        try:
            dest_path = Path(destination).expanduser().resolve()
        except (OSError, RuntimeError) as exc:
            raise SessionManagerConfigError(f"destination 无效：{exc}") from None
        if dest_path.exists() and not dest_path.is_dir():
            raise SessionManagerConfigError("destination 已存在但不是目录")
        if not apply and dest_path.exists():
            # Still read-only: an existing directory is fine; only inspect it.
            pass

        wanted: list[str] | None = None
        if session_ids is not None:
            if isinstance(session_ids, str) or isinstance(session_ids, bytes):
                raise SessionManagerConfigError("session_ids 必须是字符串序列，不要直接传字符串")
            wanted = []
            for value in session_ids:
                if not isinstance(value, str) or not value:
                    raise SessionManagerConfigError("session_ids 只能包含非空字符串")
                if value not in wanted:
                    wanted.append(value)

        explicit_device = device_id if device_id is not None else self.device_id
        if explicit_device is not None and (not isinstance(explicit_device, str) or not explicit_device.strip()):
            raise SessionManagerConfigError("device_id 必须是非空字符串或 None")
        if explicit_device is not None:
            explicit_device = explicit_device.strip()

        if not apply:
            resolved_device = explicit_device
            if resolved_device is None:
                resolved_device = self.resolve_device_id(name=device_name)
            sessions = self.list_sessions(
                device_id=resolved_device, build_id=build_id, from_ms=from_ms,
                to_ms=to_ms, include_annotations=False)
            if wanted is not None:
                wanted_set = set(wanted)
                sessions = [item for item in sessions if item.get("session_id") in wanted_set]
                missing_ids = [sid for sid in wanted if sid not in {
                    item.get("session_id") for item in sessions}]
            else:
                missing_ids = []
            planned = [
                {
                    "session_id": item.get("session_id"),
                    "status": item.get("status"),
                    "incomplete": item.get("incomplete"),
                    "started_at_iso": item.get("started_at_iso"),
                    "samples": item.get("samples"),
                    "segments": item.get("segments"),
                    "mcap_bytes": item.get("mcap_bytes"),
                }
                for item in sessions
            ]
            return {
                "schema": SCHEMA_SYNC,
                "mode": "dry-run",
                "dry_run": True,
                "applied": False,
                "ok": True,
                "base_url": self.base_url,
                "device_id": resolved_device,
                "destination": str(dest_path),
                "session_ids": wanted,
                "missing_session_ids": missing_ids,
                "sessions": planned,
                "session_count": len(planned),
                "report": None,
                "report_path": None,
                "delete_supported": False,
                "notes": [
                    "dry-run 只读：不创建目录、不下载 MCAP、不写 manifest.json / sync-report.json；"
                    "使用 --apply 才会真正归档。",
                    "归档由 HistorySync 执行，保留 manifest.json / SHA-256 / sync-report.json 语义；"
                    "不删除 Edge 文件，也不会调用任何删除接口。",
                ],
            }

        resolved_device = explicit_device
        if resolved_device is None:
            resolved_device = self.resolve_device_id(name=device_name)
        try:
            sync = self._history_sync_factory(
                self.base_url,
                device_id=resolved_device,
                destination=dest_path,
                ca_file=(self._ca_file or None),
                token=self._token,
                timeout=self._timeout,
                retries=self._retries,
                backoff=self._backoff,
                include_samples=include_samples,
                include_events=include_events,
                include_incomplete=include_incomplete,
                include_corrupt=include_corrupt,
                allow_insecure_http=self._allow_insecure_http,
            )
            report = sync.sync(
                build_id=build_id,
                session_ids=wanted,
                from_ms=from_ms,
                to_ms=to_ms,
                include_samples=include_samples,
                include_events=include_events,
                include_incomplete=include_incomplete,
                include_corrupt=include_corrupt,
                refresh_snapshots=refresh_snapshots,
                save_report=save_report,
            )
        except HistorySyncConfigError as exc:
            raise SessionManagerConfigError(self.redact(str(exc))) from None
        except HistorySyncError as exc:
            raise SessionManagerError(self.redact(str(exc))) from None
        except (OSError, ValueError, TimeoutError) as exc:
            raise SessionManagerError(
                self.redact(f"{type(exc).__name__}: {exc}")) from None
        report_dict = report.to_dict() if hasattr(report, "to_dict") else dict(report)
        report_ok = bool(getattr(report, "ok", report_dict.get("ok", False)))
        return {
            "schema": SCHEMA_SYNC,
            "mode": "apply",
            "dry_run": False,
            "applied": True,
            "ok": report_ok,
            "base_url": self.base_url,
            "device_id": resolved_device,
            "destination": str(dest_path),
            "session_ids": wanted,
            "report": report_dict,
            "report_path": str(dest_path / "sync-report.json") if save_report else None,
            "delete_supported": False,
            "notes": [
                "归档由 HistorySync 执行，保留 manifest.json / SHA-256 / sync-report.json 语义。",
                "ok 只表示同步流程完成，不是服务端证明；不会删除 Edge 文件。",
            ],
        }

    # -- Excel export --------------------------------------------------------

    def export_xlsx(self, out_path: Any, *, device_id: str | None = None,
                    build_id: str | None = None, status: str | None = None,
                    incomplete: bool | None = None, from_ms: int | None = None,
                    to_ms: int | None = None, limit: int | None = None,
                    order: str = "desc",
                    include_annotations: bool = True) -> dict[str, Any]:
        """Export filtered session inventory to an ``.xlsx`` workbook.

        Sheets: ``Sessions``, ``Variables``, ``Segments``, ``Storage`` and
        ``Annotations``.  Time fields are ISO-8601 UTC strings; headers are
        Chinese.  Empty data still produces a valid workbook with header rows.
        Standard library only (no openpyxl); all Edge/Host requests are GETs.
        """

        limit = _validate_limit(limit)
        order = _validate_order(order)
        _validate_bool_or_none(incomplete, "incomplete")
        from_ms = _validate_time_ms(from_ms, "from_ms")
        to_ms = _validate_time_ms(to_ms, "to_ms")
        if type(include_annotations) is not bool:
            raise SessionManagerConfigError("include_annotations 必须是布尔值")
        if out_path is None or (isinstance(out_path, str) and not out_path.strip()):
            raise SessionManagerConfigError("xlsx 输出路径不能为空")
        try:
            target = Path(out_path).expanduser()
        except (OSError, RuntimeError) as exc:
            raise SessionManagerConfigError(f"xlsx 输出路径无效：{exc}") from None
        if target.exists() and target.is_dir():
            raise SessionManagerConfigError("xlsx 输出路径是一个目录")

        bundles = list(self._iter_session_bundles(
            device_id=device_id, build_id=build_id, status=status,
            incomplete=incomplete, from_ms=from_ms, to_ms=to_ms,
            limit=limit, order=order, include_annotations=include_annotations,
        ))
        storage = self.storage_summary()

        session_rows: list[list[Any]] = []
        variable_rows: list[list[Any]] = []
        segment_rows: list[list[Any]] = []
        for bundle in bundles:
            summary = bundle["summary"]
            annotation_summary = summary.get("annotation_summary") or {}
            session_rows.append([
                summary.get("session_id") or "",
                summary.get("device_id") or "",
                summary.get("device_name") or "",
                summary.get("build_id") or "",
                summary.get("status") or "",
                bool(summary.get("incomplete")),
                bool(summary.get("active")),
                summary.get("origin") or "",
                summary.get("started_at_iso") or "",
                summary.get("stopped_at_iso") or "",
                _int_value(summary.get("duration_ms"), 0),
                _int_value(summary.get("samples"), 0),
                _int_value(summary.get("dropped"), 0),
                _int_value(summary.get("gaps"), 0),
                _int_value(summary.get("segments"), 0),
                _int_value(summary.get("segments_complete"), 0),
                _int_value(summary.get("segments_incomplete"), 0),
                _int_value(summary.get("segments_corrupt"), 0),
                _int_value(summary.get("segments_missing"), 0),
                _int_value(summary.get("events"), 0),
                _int_value(summary.get("params"), 0),
                _int_value(summary.get("mcap_bytes"), 0),
                _int_value(summary.get("variable_count"), 0),
                summary.get("log_event_count")
                if summary.get("log_event_count") is not None else "",
                _int_value(summary.get("log_site_count"), 0),
                ", ".join(_site_text(site) for site in (summary.get("log_sites") or [])),
                _int_value(annotation_summary.get("total"), 0),
                _int_value(annotation_summary.get("annotated_variables"), 0),
                ", ".join(_tags_list(annotation_summary.get("tags"))),
                summary.get("reason") or "",
            ])
            for variable in bundle["variables"]:
                tags = _tags_list(variable.get("tags"))
                variable_rows.append([
                    variable.get("session_id") or summary.get("session_id") or "",
                    variable.get("build_id") or summary.get("build_id") or "",
                    variable.get("var_key") or "",
                    variable.get("name") or "",
                    variable.get("type_name") or "",
                    variable.get("size") if variable.get("size") is not None else "",
                    variable.get("unit") or "",
                    variable.get("display_name") or "",
                    variable.get("description") or "",
                    ", ".join(tags),
                    variable.get("provenance") or "",
                    variable.get("file") or "",
                    variable.get("line") if variable.get("line") is not None else "",
                    variable.get("scope") or "",
                    variable.get("encoding") or "",
                    variable.get("address") if variable.get("address") is not None else "",
                ])
            for segment in bundle["segments"]:
                segment_rows.append([
                    segment.get("session_id") or summary.get("session_id") or "",
                    segment.get("build_id") or summary.get("build_id") or "",
                    segment.get("device_id") or summary.get("device_id") or "",
                    segment.get("ordinal") if segment.get("ordinal") is not None else "",
                    segment.get("name") or "",
                    segment.get("status") or "",
                    bool(segment.get("complete")),
                    bool(segment.get("incomplete")),
                    bool(segment.get("corrupt")),
                    bool(segment.get("missing")),
                    _int_value(segment.get("size_bytes"), 0),
                    _int_value(segment.get("samples"), 0),
                    segment.get("started_at_iso") or "",
                    segment.get("ended_at_iso") or "",
                    segment.get("duration_us") if segment.get("duration_us") is not None else "",
                    segment.get("close_reason") or "",
                    segment.get("error") or "",
                ])

        warnings: list[str] = []
        annotation_records: list[dict[str, Any]] = []
        if include_annotations and bundles:
            seen_annotation_keys: set[tuple[str, str]] = set()
            seen_builds: set[str] = set()
            for bundle in bundles:
                summary = bundle["summary"]
                build = summary.get("build_id") if isinstance(summary.get("build_id"), str) else ""
                if not build:
                    continue
                entry = bundle.get("annotation_entry") or {}
                if not entry.get("available"):
                    message = entry.get("error") or "标注接口不可用"
                    notice = f"build {build} 标注不可用：{message}"
                    if notice not in warnings:
                        warnings.append(notice)
                    continue
                if build in seen_builds:
                    continue
                seen_builds.add(build)
                for record in entry.get("records") or []:
                    if not isinstance(record, Mapping):
                        continue
                    rec_build = record.get("build_id") or build
                    key = (str(rec_build), str(record.get("var_key") or ""))
                    if key in seen_annotation_keys:
                        continue
                    seen_annotation_keys.add(key)
                    annotation_records.append(dict(record))
        annotation_rows = []
        for record in annotation_records:
            annotation_rows.append([
                record.get("build_id") or "",
                record.get("var_key") or "",
                record.get("display_name") or "",
                record.get("description") or "",
                record.get("unit") or "",
                ", ".join(_tags_list(record.get("tags"))),
                record.get("provenance") or "",
                record.get("confidence") if record.get("confidence") is not None else "",
                record.get("author") or "",
                record.get("updated_at_iso") or "",
                record.get("revision") if record.get("revision") is not None else "",
            ])

        storage_rows = self._storage_rows(storage)
        sheets = [
            ("Sessions", SESSIONS_HEADERS, session_rows),
            ("Variables", VARIABLES_HEADERS, variable_rows),
            ("Segments", SEGMENTS_HEADERS, segment_rows),
            ("Storage", STORAGE_HEADERS, storage_rows),
            ("Annotations", ANNOTATIONS_HEADERS, annotation_rows),
        ]
        written_path = write_xlsx(target, sheets)
        return {
            "schema": SCHEMA_EXPORT,
            "format": "xlsx",
            "path": str(written_path),
            "sheets": [
                {"name": name, "columns": len(headers), "rows": len(rows)}
                for name, headers, rows in sheets
            ],
            "sheet_order": list(SHEET_NAMES),
            "session_count": len(bundles),
            "counts": {
                "Sessions": len(session_rows),
                "Variables": len(variable_rows),
                "Segments": len(segment_rows),
                "Storage": len(storage_rows),
                "Annotations": len(annotation_rows),
            },
            "filters": {
                "device_id": self._effective_device(device_id),
                "build_id": build_id,
                "status": status,
                "incomplete": incomplete,
                "from_ms": from_ms,
                "to_ms": to_ms,
                "limit": limit,
                "order": order,
                "include_annotations": include_annotations,
            },
            "warnings": warnings,
            "read_only_edge": True,
            "delete_supported": False,
        }

    @staticmethod
    def _storage_rows(storage: Mapping[str, Any]) -> list[list[Any]]:
        policy = storage.get("policy") if isinstance(storage.get("policy"), Mapping) else {}
        retention = storage.get("retention") if isinstance(storage.get("retention"), Mapping) else {}

        def value_of(*keys: str, source: Mapping[str, Any] = storage) -> Any:
            for key in keys:
                value = source.get(key)
                if value is not None:
                    return value
            return ""

        def bool_text(value: Any) -> Any:
            if isinstance(value, bool):
                return value
            return value

        rows: list[list[Any]] = [
            ["存储", "配额（字节）", value_of("quota_bytes"), "quota_bytes"],
            ["存储", "剩余空间（字节）", value_of("free_bytes"), "free_bytes"],
            ["存储", "已用空间（字节）", value_of("used_bytes"), "used_bytes"],
            ["存储", "使用率", value_of("usage_ratio"), "usage_ratio"],
            ["保留策略", "最小剩余空间（字节）", value_of("min_free_bytes", source=policy)
             if policy.get("min_free_bytes") is not None else value_of("min_free_bytes"), "min_free_bytes"],
            ["保留策略", "触发比例", value_of("trigger_ratio"), "trigger_ratio / reclaim_ratio"],
            ["保留策略", "目标比例", value_of("target_ratio"), "target_ratio"],
            ["保留策略", "保留最近会话数", value_of("keep_recent_sessions"), "keep / keep_recent_sessions"],
            ["保留策略", "归档后才允许删除", value_of("archive_required"), "archive_required"],
            ["保留状态", "自动清理已启用", value_of("enabled"), "enabled"],
            ["保留状态", "后台已启动", value_of("started", source=retention), "started"],
            ["保留状态", "正在运行", value_of("running", source=retention), "running"],
            ["保留状态", "检查间隔（秒）", value_of("interval_seconds", source=retention),
             "interval_seconds"],
            ["保留状态", "运行次数", value_of("runs", source=retention), "runs"],
            ["保留状态", "失败次数", value_of("failed_runs", source=retention), "failed_runs"],
            ["保留状态", "最近运行时间(ISO)", value_of("last_run_iso"),
             "last_run"],
            ["保留状态", "最近一次触发", value_of("triggered", source=retention), "triggered"],
            ["保留状态", "可清理会话数", value_of("eligible", source=retention), "eligible"],
            ["保留状态", "可清理字节数", value_of("eligible_bytes"), "eligible_bytes"],
            ["保留状态", "已选中会话数", value_of("selected", source=retention), "selected"],
            ["保留状态", "已选中字节数", value_of("selected_bytes"), "selected_bytes"],
            ["保留状态", "上次删除会话数", value_of("deleted", source=retention), "deleted"],
            ["保留状态", "上次删除字节数", value_of("deleted_bytes", source=retention),
             "deleted_bytes"],
            ["保留状态", "警告代码", ", ".join(_str_list(retention.get("warning_codes"))),
             "warning_codes"],
            ["保留状态", "错误", value_of("error", source=retention), "error"],
            ["边界", "本工具支持删除", False, "固定为 False；删除仅由 Edge auto-retention 或未来单独 API 处理"],
            ["边界", "说明", storage.get("note") or "", "只读"],
        ]
        for candidate in storage.get("cleanup_candidates") or []:
            if not isinstance(candidate, Mapping):
                continue
            session_id = candidate.get("session_id") or ""
            selected = bool(candidate.get("selected"))
            rows.append([
                "可清理候选（只读）",
                "会话",
                session_id,
                "selected=true（已在自动保留计划中选中）" if selected else "selected=false（仅候选）",
            ])
        return rows


__all__ = [
    "SessionManager", "GatewayHttpClient",
    "SessionManagerError", "SessionManagerConfigError", "SessionManagerHTTPError",
    "SessionManagerTransportError", "SessionManagerProtocolError",
    "write_xlsx", "build_xlsx_bytes", "redact_secrets",
    "SESSIONS_HEADERS", "VARIABLES_HEADERS", "SEGMENTS_HEADERS",
    "STORAGE_HEADERS", "ANNOTATIONS_HEADERS", "SHEET_NAMES",
    "PATHS", "TOKEN_ENV", "SCHEMA_SESSION", "SCHEMA_LIST", "SCHEMA_STORAGE",
    "SCHEMA_SYNC", "SCHEMA_EXPORT",
]
